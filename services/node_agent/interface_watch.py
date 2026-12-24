# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Hears what the routers on this server do with their own link interfaces.

The admin state of a pod's link interface belongs to the router in the pod. NodalArc owns the
medium between two routers. An interface that is shut stops sending into the medium, so the
router at the far end has to lose the signal, and only the kernel can tell NodalArc it happened.

One netlink socket in the server's namespace hears the link events of every pod
(``NETLINK_LISTEN_ALL_NSID``). Each event names the namespace it comes from by the id the server's
namespace gave it, and carries the interface's flags: ``IFF_UP`` is the admin state, and carrier
is a separate flag that this module does not read. Rejected alternative: watch the host end of
each veth pair, which loses its carrier when the pod end is shut. It says the same thing when the
pod is gone, and it says nothing of an interface whose host end NodalArc holds down.

The socket is read here with ``struct`` in one thread, because every LinkUp and LinkDown on the
server also produces link events, and most of them are dropped after two fields.
"""

from __future__ import annotations

import errno
import logging
import os
import selectors
import socket
import struct
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from nodalarc.models.link_interfaces import LinkInterfaceState, NodeLinkInterfaces
from pyroute2 import IPRoute

from node_agent.kernel_constants import IFF_UP
from node_agent.namespace_ops import _in_namespace
from node_agent.pid_discovery import NamespaceHandle, verify_handle

log = logging.getLogger(__name__)

_SOL_NETLINK = 270
_NETLINK_LISTEN_ALL_NSID = 8
_RTMGRP_LINK = 1
_RTM_NEWLINK = 16
_IFLA_IFNAME = 3
_NLMSG_HEADER = struct.Struct("=IHHII")
# struct ifinfomsg: family, a pad byte, type, index, flags, change.
_IFINFOMSG = struct.Struct("=BxHiII")
_ATTRIBUTE = struct.Struct("=HH")
_RECV_BYTES = 1 << 16
# Room for the events of a whole server's routers starting at once. An overrun is not a loss: the
# kernel reports it, and every followed interface is read again.
_RECEIVE_BUFFER_BYTES = 8 << 20
_RECEIVE_BUFFER_OPTION = 33  # SO_RCVBUFFORCE
# No id for this namespace yet, as RTM_GETNSID reports it.
_NO_NSID = (-1, 0xFFFFFFFF)


@dataclass(frozen=True, slots=True)
class Following:
    """The nodes a watch follows: one wiring pass's namespaces and link interface names."""

    session_id: str
    wiring_generation: str
    handles: Mapping[str, NamespaceHandle]
    interfaces: Mapping[str, tuple[str, ...]]


@dataclass(slots=True)
class _Node:
    handle: NamespaceHandle
    interfaces: dict[str, LinkInterfaceState]


class InterfaceWatch:
    """Reports the admin state of every link interface on this server, at every change.

    ``report`` gets each node's whole state, in the order the changes happened. ``turned_on``
    gets each interface its router turned on, before the report that says so, and every
    interface found on when the watch starts to follow it, with the handles of the wiring pass
    the interface belongs to. ``failed`` is called once if the watch dies: a Node Agent that no
    longer hears its routers must not go on as if they were silent. All three run in the watch's
    own thread.
    """

    def __init__(
        self,
        *,
        hostname: str,
        report: Callable[[NodeLinkInterfaces], None],
        turned_on: Callable[[str, str, Mapping[str, NamespaceHandle]], None],
        failed: Callable[[BaseException], None],
    ) -> None:
        self._hostname = hostname
        self._report = report
        self._turned_on = turned_on
        self._failed = failed
        self._requested: Following | None = None
        # Held by the watch's thread while it handles changes, and by a caller that changes what
        # the watch follows.
        self._lock = threading.Lock()
        self._wake_read, self._wake_write = os.pipe()
        self._following: Following | None = None
        # Followed nodes by the id the server's namespace gave the pod's.
        self._nodes: dict[int, _Node] = {}
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="interface-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping = True
        os.write(self._wake_write, b"x")
        self._thread.join()

    def follow(self, following: Following) -> None:
        """Follow these nodes from now on, and no others. The watch reads every interface once
        and reports each node, so a reader learns the state without waiting for a change."""
        with self._lock:
            self._requested = following
        os.write(self._wake_write, b"x")

    def unfollow(self) -> None:
        """Follow nothing, and return once the watch has finished with the changes it was
        handling. A wiring pass calls this before it removes the interfaces: the routers run on
        through the pass, and turn each interface on again while the rest is still being built.
        ``follow`` reads them all when the pass is over."""
        with self._lock:
            self._requested = None
            self._following = None
            self._nodes = {}

    def _run(self) -> None:
        try:
            with _link_event_socket() as events, selectors.DefaultSelector() as waiting:
                waiting.register(events, selectors.EVENT_READ)
                waiting.register(self._wake_read, selectors.EVENT_READ)
                while not self._stopping:
                    ready = {key.fileobj for key, _mask in waiting.select()}
                    with self._lock:
                        # Events first: one that is already waiting is older than the read a
                        # request makes, and applied after it would report a change that is over.
                        self._read_events(events)
                        if self._wake_read in ready:
                            os.read(self._wake_read, 4096)
                            self._take_request()
        except BaseException as exc:
            log.critical("The interface watch stopped: %s", exc, exc_info=True)
            self._failed(exc)

    def _take_request(self) -> None:
        following, self._requested = self._requested, None
        if following is None:
            return
        self._following = following
        self._nodes = {}
        for node_id, names in sorted(following.interfaces.items()):
            handle = following.handles[node_id]
            admin_up = _read_admin_states(handle, names)
            if admin_up is None:
                continue
            read_at = datetime.now(UTC)
            node = _Node(
                handle=handle,
                interfaces={
                    name: LinkInterfaceState(admin_up=up, since=read_at)
                    for name, up in admin_up.items()
                },
            )
            self._nodes[_namespace_id(handle.pid)] = node
            for name, up in admin_up.items():
                if up:
                    self._turned_on(node_id, name, following.handles)
            self._publish(node)

    def _read_events(self, events: socket.socket) -> None:
        """Every event waiting on the socket. A node's changes are reported together, except that
        an interface that changes twice is reported in between: the far end loses the signal for
        as long as the interface was off, however short."""
        changed: dict[str, tuple[_Node, set[str]]] = {}
        turned_on: list[tuple[str, str]] = []
        while True:
            try:
                data, ancillary, _flags, _address = events.recvmsg(_RECV_BYTES, 64)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno != errno.ENOBUFS:
                    raise
                log.warning("Link events overran the socket; reading every interface again")
                self._read_again(changed, turned_on)
                continue
            namespace = _sender_namespace(ancillary)
            node = self._nodes.get(namespace) if namespace is not None else None
            if node is None:
                continue
            for name, up in _link_flags(data):
                self._apply(node, name, up, changed, turned_on)
        self._flush(changed, turned_on)

    def _apply(
        self,
        node: _Node,
        name: str,
        up: bool,
        changed: dict[str, tuple[_Node, set[str]]],
        turned_on: list[tuple[str, str]],
    ) -> None:
        if name not in node.interfaces or node.interfaces[name].admin_up == up:
            return
        node_id = node.handle.node_id
        if node_id in changed and name in changed[node_id][1]:
            self._flush(changed, turned_on)
        node.interfaces[name] = LinkInterfaceState(admin_up=up, since=datetime.now(UTC))
        changed.setdefault(node_id, (node, set()))[1].add(name)
        if up:
            turned_on.append((node_id, name))

    def _flush(
        self,
        changed: dict[str, tuple[_Node, set[str]]],
        turned_on: list[tuple[str, str]],
    ) -> None:
        for node_id, name in turned_on:
            self._turned_on(node_id, name, self._followed().handles)
        for node, _names in changed.values():
            self._publish(node)
        turned_on.clear()
        changed.clear()

    def _read_again(
        self,
        changed: dict[str, tuple[_Node, set[str]]],
        turned_on: list[tuple[str, str]],
    ) -> None:
        for node in self._nodes.values():
            admin_up = _read_admin_states(node.handle, tuple(node.interfaces))
            for name, up in (admin_up or {}).items():
                self._apply(node, name, up, changed, turned_on)

    def _followed(self) -> Following:
        if self._following is None:
            raise RuntimeError("the interface watch follows no nodes")
        return self._following

    def _publish(self, node: _Node) -> None:
        following = self._followed()
        self._report(
            NodeLinkInterfaces(
                session_id=following.session_id,
                wiring_generation=following.wiring_generation,
                node_id=node.handle.node_id,
                hostname=self._hostname,
                interfaces=dict(node.interfaces),
            )
        )


def _link_event_socket() -> socket.socket:
    """A socket that gets the link events of every namespace the server's namespace has an id for."""
    events = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE)
    try:
        events.setsockopt(socket.SOL_SOCKET, _RECEIVE_BUFFER_OPTION, _RECEIVE_BUFFER_BYTES)
        events.setsockopt(_SOL_NETLINK, _NETLINK_LISTEN_ALL_NSID, 1)
        events.bind((0, _RTMGRP_LINK))
        events.setblocking(False)
    except BaseException:
        events.close()
        raise
    return events


def _namespace_id(pid: int) -> int:
    """The id the server's namespace has for a pod's, given one if it has none."""
    with IPRoute() as ipr:
        nsid = ipr.get_netnsid(pid=pid)["nsid"]
        if nsid in _NO_NSID:
            ipr.set_netnsid(pid=pid)
            nsid = ipr.get_netnsid(pid=pid)["nsid"]
    if nsid in _NO_NSID:
        raise RuntimeError(f"the kernel gave the namespace of process {pid} no id")
    return int(nsid)


def _read_admin_states(handle: NamespaceHandle, names: Iterable[str]) -> dict[str, bool] | None:
    """The admin state of each named interface now. None when the pod's namespace is gone: its
    handle is stale, and the wiring pass that replaces it is followed next."""
    if not verify_handle(handle):
        log.warning("%s: its namespace is gone; its interfaces are not followed", handle.node_id)
        return None

    def _read(ipr: IPRoute) -> dict[str, bool]:
        return {
            link.get_attr("IFLA_IFNAME"): bool(link["flags"] & IFF_UP) for link in ipr.get_links()
        }

    links = _in_namespace(handle.pid, _read)
    missing = sorted(name for name in names if name not in links)
    if missing:
        raise RuntimeError(f"{handle.node_id} has no link interface {', '.join(missing)}")
    return {name: links[name] for name in names}


def _sender_namespace(ancillary: list[tuple[int, int, bytes]]) -> int | None:
    """The id of the namespace an event comes from; None for the server's own."""
    for level, kind, data in ancillary:
        if level == _SOL_NETLINK and kind == _NETLINK_LISTEN_ALL_NSID:
            return struct.unpack("=i", data[:4])[0]
    return None


def _link_flags(data: bytes) -> Iterator[tuple[str, bool]]:
    """Each interface a datagram of link events names, and whether it is admin up."""
    offset = 0
    while offset + _NLMSG_HEADER.size <= len(data):
        length, kind, _flags, _sequence, _port = _NLMSG_HEADER.unpack_from(data, offset)
        if length < _NLMSG_HEADER.size:
            raise ValueError(f"malformed netlink message of {length} bytes")
        body = offset + _NLMSG_HEADER.size
        end = offset + length
        offset += (length + 3) & ~3
        if kind != _RTM_NEWLINK:
            continue
        family, _type, _index, flags, _change = _IFINFOMSG.unpack_from(data, body)
        if family != socket.AF_UNSPEC:
            continue
        name = _attribute(data, body + _IFINFOMSG.size, end, _IFLA_IFNAME)
        if name is not None:
            yield name.rstrip(b"\0").decode(), bool(flags & IFF_UP)


def _attribute(data: bytes, start: int, end: int, wanted: int) -> bytes | None:
    while start + _ATTRIBUTE.size <= end:
        length, kind = _ATTRIBUTE.unpack_from(data, start)
        if length < _ATTRIBUTE.size:
            raise ValueError(f"malformed netlink attribute of {length} bytes")
        if kind == wanted:
            return data[start + _ATTRIBUTE.size : start + length]
        start += (length + 3) & ~3
    return None
