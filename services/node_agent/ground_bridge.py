# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Host-side link infrastructure: wiring and runtime operations.

The veth pair of every terminal interface, and the tc mirred redirect that joins two of them for
a link. Used by both wiring.py (deploy-time) and handlers.py (runtime).

tc mirred operations use pyroute2 native netlink tc calls (no subprocess).
Namespace operations use _in_namespace() from namespace_ops.py (setns, no fork).
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass

from nodalarc.runtime_naming import MANAGED_HOST_DEVICE_GROUP, terminal_host_name
from pyroute2 import IPRoute
from pyroute2.netlink.rtnl import TC_H_INGRESS

from node_agent import kernel_verifier
from node_agent.namespace_ops import _in_namespace, switch_off_host_ipv6

log = logging.getLogger(__name__)

# One lock per host-side terminal port. Joining and parting two ports holds the locks of both, so
# a parting cannot delete the ingress qdisc a joining of either port just created.
# Rejected alternative: one lock per ground station, which left a space node's port unguarded
# when its two passes ran to two stations, and had no meaning on a link with no station.
_port_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


@contextlib.contextmanager
def _ports_locked(*host_ifnames: str) -> Iterator[None]:
    """Hold the lock of each named host port. The locks are taken in name order, so two
    operations that share a port never wait on each other in a cycle."""
    with contextlib.ExitStack() as stack:
        for name in sorted(set(host_ifnames)):
            stack.enter_context(_port_locks[name])
        yield


# ---------------------------------------------------------------------------
# TC mirred redirect (link_manager.py L734-779)
# ---------------------------------------------------------------------------


def install_redirect_pair(a: str, b: str) -> None:
    """Join two host-side interfaces with mirred redirects both ways, or reuse the proven pair.

    The one installation policy for redirects. Neither interface carries an
    ingress qdisc: install both. Both carry exactly the redirect toward the
    other: reuse. Anything else, whatever occupies the ingress side, is
    refused as `KernelStateConflict` and nothing is deleted or replaced.
    """
    with IPRoute() as ipr:
        indexes = {}
        for name in (a, b):
            found = ipr.link_lookup(ifname=name)
            if not found:
                raise FileNotFoundError(f"tc mirred: interface {name} not found")
            indexes[name] = found[0]
        occupied: dict[str, str] = {}
        for name in (a, b):
            kind = kernel_verifier.ingress_qdisc_kind(indexes[name])
            if kind is not None:
                occupied[name] = kind
        proofs: tuple[kernel_verifier.Proof, ...] = ()
        if len(occupied) == 2:
            proofs = (
                kernel_verifier.prove_mirred_redirect(ipr, a, b),
                kernel_verifier.prove_mirred_redirect(ipr, b, a),
            )
        if kernel_verifier.reuse_or_refuse(
            subject=f"redirect {a}<->{b}",
            absent=not occupied,
            complete=len(occupied) == 2,
            proofs=proofs,
            evidence=tuple(f"{name} ingress ({kind})" for name, kind in occupied.items()),
        ):
            log.info("Redirect pair %s<->%s already installed and proven, reusing", a, b)
            return
    _tc_mirred_redirect(a, b)
    _tc_mirred_redirect(b, a)


def _tc_mirred_redirect(src: str, dst: str) -> None:
    """Install tc ingress + mirred egress redirect from src to dst.

    Create-only: `install_redirect_pair` has established that ``src`` carries
    no ingress qdisc. Uses pyroute2 native netlink tc calls. No subprocess,
    no fork. Operates in the host network namespace (no setns needed).
    """
    ipr = IPRoute()
    try:
        src_idx = ipr.link_lookup(ifname=src)
        if not src_idx:
            raise FileNotFoundError(f"tc mirred: source interface {src} not found")
        dst_idx = ipr.link_lookup(ifname=dst)
        if not dst_idx:
            raise FileNotFoundError(f"tc mirred: destination interface {dst} not found")

        # Add ingress qdisc
        ipr.tc("add", index=src_idx[0], kind="ingress")

        # Add u32 match-all filter with mirred egress redirect action
        try:
            ipr.tc(
                "add-filter",
                kind="u32",
                index=src_idx[0],
                parent=TC_H_INGRESS,
                protocol=3,  # ETH_P_ALL
                target=0x00010000,
                keys=["0x0/0x0+0"],
                action={
                    "kind": "mirred",
                    "direction": "egress",
                    "action": "redirect",
                    "ifindex": dst_idx[0],
                },
            )
        except Exception as exc:
            log.error("tc mirred filter %s->%s failed: %s", src, dst, exc)
            raise
    finally:
        ipr.close()


def _tc_mirred_remove(ifname: str) -> None:
    """Remove tc ingress qdisc (and all its filters) from an interface.

    Uses pyroute2 native netlink. Idempotent — silently ignores missing qdisc.
    """
    ipr = IPRoute()
    try:
        links = ipr.link_lookup(ifname=ifname)
        if links:
            with contextlib.suppress(Exception):
                ipr.tc("del", index=links[0], kind="ingress")
    finally:
        ipr.close()


def attach_terminal_end(own_host: str, peer_host: str) -> None:
    """Join one end of a long-delay pass on one host: both host ports up, and this end's
    redirect toward its peer (``own_host`` ingress to ``peer_host`` egress). Each end of a
    long-delay pass installs and removes its own direction (``remove_redirect``), so a pass that
    reopens while its other end still drains finds that end's direction in place. A redirect
    already proven toward the peer is reused; any other occupant of the ingress side is refused
    and nothing is replaced."""
    with _ports_locked(own_host, peer_host):
        with IPRoute() as ipr:
            for name in (own_host, peer_host):
                idx = ipr.link_lookup(ifname=name)
                if not idx:
                    raise FileNotFoundError(f"{name} not found")
                ipr.link("set", index=idx[0], state="up")
            kind = kernel_verifier.ingress_qdisc_kind(ipr.link_lookup(ifname=own_host)[0])
            proofs: tuple[kernel_verifier.Proof, ...] = ()
            if kind is not None:
                proofs = (kernel_verifier.prove_mirred_redirect(ipr, own_host, peer_host),)
            reuse = kernel_verifier.reuse_or_refuse(
                subject=f"redirect {own_host}->{peer_host}",
                absent=kind is None,
                complete=kind is not None,
                proofs=proofs,
                evidence=(f"{own_host} ingress ({kind})",) if kind is not None else (),
            )
        if not reuse:
            _tc_mirred_redirect(own_host, peer_host)


def remove_redirect(own_host: str, peer_host: str) -> None:
    """Remove one host port's outgoing redirect: the end of a long-delay pass that closed while
    its peer still drains. The peer's redirect toward it stays until the peer closes.
    Serialized with every attach and detach on either port."""
    with _ports_locked(own_host, peer_host):
        _tc_mirred_remove(own_host)


# ---------------------------------------------------------------------------
# One pass between two terminals on this host, and carrier at each
# ---------------------------------------------------------------------------


def join_terminals(host_a: str, host_b: str) -> None:
    """Install the path of one pass between two terminals on this host: the redirect between
    their two host ports, both ways. Either port serves another peer on its next pass, so the
    path is installed at each LinkUp and removed at each LinkDown. A path is not carrier: the
    routers hear each other once ``set_carrier`` raises the ports.
    """
    with _ports_locked(host_a, host_b):
        install_redirect_pair(host_a, host_b)
    log.debug("Joined %s <-> %s (tc redirect)", host_a, host_b)


def part_terminals(host_a: str, host_b: str) -> None:
    """Remove the path of one pass between two terminals on this host."""
    with _ports_locked(host_a, host_b):
        _tc_mirred_remove(host_a)
        _tc_mirred_remove(host_b)
    log.debug("Parted %s from %s", host_a, host_b)


def set_carrier(*host_ifnames: str, on: bool) -> None:
    """Give the pod interface behind each host port carrier, or take it away: the one lever the
    Node Agent has on a router's link interface.

    A host port is NodalArc's end of the veth pair. Admin UP gives its pod interface carrier
    (LOWER_UP); admin DOWN takes it away (LOWERLAYERDOWN), and a routing stack behind it tears
    its adjacency down at once. The pod interface's own admin state belongs to the router: its
    configuration and its user's commands set it, and the Node Agent never writes it. Rejected
    alternative: switch a satellite's pod interface on for each pass and off after it, which
    turned an interface back on that the user had shut.

    A missing port is an error when carrier goes on. When it goes off, the ports that exist lose
    it, and the operation's proof reports the one that does not.
    """
    with _ports_locked(*host_ifnames), IPRoute() as ipr:
        for name in host_ifnames:
            found = ipr.link_lookup(ifname=name)
            if found:
                ipr.link("set", index=found[0], state="up" if on else "down")
            elif on:
                raise FileNotFoundError(f"{name} not found")
    log.debug("%s carrier %s", ", ".join(host_ifnames), "on" if on else "off")


# ---------------------------------------------------------------------------
# Wiring-time infrastructure creation (moved from link_ops.py)
#
# These functions create the veth pairs at session start. They use
# _in_namespace() for pod-side work (setns, not fork) and pyroute2 IPRoute()
# for host-side work.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PodVeth:
    """One pod-side interface and its host end, with the creator's decision.

    ``created`` is True when this call made the pair and False when an
    existing pair was left as found. The caller configures what was created
    and only verifies what already existed.
    """

    host_name: str
    ifname: str
    created: bool


def create_terminal_veth(
    node_id: str,
    pid: int,
    ifname: str,
    mtu: int | None = None,
) -> PodVeth:
    """Create the veth pair of one terminal interface OME assigns per pass. Idempotent.

    The host end (``terminal_host_name``) stays in the host namespace, admin DOWN. The pod end
    moves into the pod's namespace as ``ifname``, admin DOWN, and the router in the pod turns it
    on from its own configuration. Rejected alternative: create it UP, which leaves an interface
    the user shut running after the Node Agent wires a server again. No redirect is installed:
    the interface has no peer until its first pass.

    Returns the pair with ``created`` saying whether this call made it.
    """
    if mtu is None:
        from nodalarc.platform_config import get_platform_config

        mtu = get_platform_config().veth_interface_mtu_bytes

    host_name = terminal_host_name(node_id, ifname)

    with IPRoute() as ipr:
        if ipr.link_lookup(ifname=host_name):
            log.debug("Terminal host port %s already exists", host_name)
            return PodVeth(host_name, ifname, created=False)

        def _check_iface(ns_ipr: IPRoute) -> bool:
            return bool(ns_ipr.link_lookup(ifname=ifname))

        if _in_namespace(pid, _check_iface):
            log.debug("%s already exists in ns(%s) of %s", ifname, pid, node_id)
            return PodVeth(host_name, ifname, created=False)

        _create_veth_into_pod(ipr, host_name, ifname, pid, mtu)

    log.debug("Created terminal veth %s <-> %s in ns(%s) of %s", host_name, ifname, pid, node_id)
    return PodVeth(host_name, ifname, created=True)


def _create_veth_into_pod(
    ipr: IPRoute, host_name: str, pod_ifname: str, pid: int, mtu: int
) -> None:
    """Create a veth pair whose peer lands, named and sized, in a pod namespace.

    One RTM_NEWLINK: the host end gets ``host_name``, the peer gets
    ``pod_ifname`` inside the network namespace of ``pid``, and both ends get
    ``mtu``. The host end joins the managed device group and has IPv6 switched
    off (``switch_off_host_ipv6``). Both ends start admin DOWN. A name already
    taken on either side fails the request (EEXIST) and creates nothing.
    """
    ipr.link(
        "add",
        ifname=host_name,
        kind="veth",
        mtu=mtu,
        group=MANAGED_HOST_DEVICE_GROUP,
        peer={"ifname": pod_ifname, "net_ns_pid": pid, "mtu": mtu},
    )
    switch_off_host_ipv6(host_name)
