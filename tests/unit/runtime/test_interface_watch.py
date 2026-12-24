# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What the Node Agent hears of a router's own interfaces.

The link events are built with pyroute2's encoder, which is a separate implementation of the
kernel's format from the reader under test.
"""

from __future__ import annotations

import struct
from datetime import UTC, datetime

import pytest
from nodalarc.models.link_interfaces import LinkInterfaceState
from nodalarc.substrate.manifest_contract import WiringManifest
from node_agent.__main__ import following
from node_agent.interface_watch import Following, InterfaceWatch, _link_flags, _Node
from node_agent.pid_discovery import NamespaceHandle
from pyroute2.netlink.rtnl import RTM_DELLINK, RTM_NEWLINK
from pyroute2.netlink.rtnl.ifinfmsg import IFF_LOWER_UP, IFF_RUNNING, IFF_UP, ifinfmsg

from tests.unit.runtime.test_site_lan_wiring import _manifest_data

AF_BRIDGE = 7
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


def _event(name: str, flags: int, *, kind: int = RTM_NEWLINK, family: int = 0) -> bytes:
    message = ifinfmsg()
    message["header"]["type"] = kind
    message["family"] = family
    message["index"] = 7
    message["flags"] = flags
    message["attrs"] = [("IFLA_MTU", 8800), ("IFLA_IFNAME", name)]
    message.encode()
    return bytes(message.data)


@pytest.mark.parametrize(
    ("flags", "admin_up"),
    [
        (IFF_UP, True),
        (IFF_UP | IFF_LOWER_UP | IFF_RUNNING, True),
        (0, False),
        (IFF_LOWER_UP, False),
    ],
    ids=["on without carrier", "on with carrier", "off", "off with carrier"],
)
def test_the_admin_state_is_read_apart_from_carrier(flags: int, admin_up: bool) -> None:
    assert list(_link_flags(_event("gnd0", flags))) == [("gnd0", admin_up)]


def test_every_interface_of_a_datagram_is_read_and_other_messages_say_nothing() -> None:
    datagram = (
        _event("isl0", IFF_UP)
        + _event("isl1", IFF_UP, kind=RTM_DELLINK)
        + _event("isl2", IFF_UP, family=AF_BRIDGE)
        + _event("terminal-15chr", 0)
    )
    assert list(_link_flags(datagram)) == [("isl0", True), ("terminal-15chr", False)]


class _WaitingEvents:
    """The watch's socket with several events already waiting. A live kernel queues them only
    when the watch is behind, which cannot be asked for."""

    def __init__(self, *datagrams: bytes, namespace: int) -> None:
        self._waiting = list(datagrams)
        self._ancillary = [(270, 8, struct.pack("=i", namespace))]

    def recvmsg(self, _size: int, _ancillary_size: int):
        if not self._waiting:
            raise BlockingIOError
        return self._waiting.pop(0), self._ancillary, 0, None


def test_an_interface_that_changed_twice_while_the_watch_was_behind_is_reported_each_time() -> None:
    """The far end loses the signal for as long as the interface was off, so a turn off and on
    that waited in one read is two reports, in order. Changes of other interfaces of the node
    join the report they fall in."""
    reports, turned_on = [], []
    watch = InterfaceWatch(
        hostname="server-a",
        report=lambda state: reports.append(
            {name: interface.admin_up for name, interface in state.interfaces.items()}
        ),
        turned_on=lambda node_id, name: turned_on.append((node_id, name)),
        failed=pytest.fail,
    )
    handle = NamespaceHandle(
        node_id="sat-a",
        pod_name="sat-a",
        pod_uid="uid",
        sandbox_id="sandbox",
        pid=1,
        netns_id="1",
        mpls_enable=False,
        long_delay_access_peers=(),
    )
    watch._following = Following("run", "generation", {"sat-a": handle}, {})
    watch._nodes = {
        4: _Node(
            handle=handle,
            interfaces={
                "isl0": LinkInterfaceState(admin_up=True, since=LONG_AGO),
                "isl1": LinkInterfaceState(admin_up=False, since=LONG_AGO),
            },
        )
    }

    watch._read_events(
        _WaitingEvents(
            _event("isl0", 0),
            _event("isl1", IFF_UP),
            _event("isl0", IFF_UP),
            _event("eth9", IFF_UP),
            namespace=4,
        )
    )

    assert reports == [{"isl0": False, "isl1": True}, {"isl0": True, "isl1": True}]
    assert turned_on == [("sat-a", "isl1"), ("sat-a", "isl0")]

    watch._read_events(_WaitingEvents(_event("isl0", 0), namespace=5))
    assert len(reports) == 2, "an event of a namespace the watch does not follow was reported"


def test_the_watch_follows_every_link_interface_the_manifest_gives_a_local_node() -> None:
    """After a wiring pass the watch gets its interface names from the manifest the pass wired:
    those of the nodes whose pods are on this server, and of no other node."""
    data = _manifest_data()
    data["nodes"]["site-a-gw1"]["gnd_interfaces"].append({"name": "term1"})
    manifest = WiringManifest.model_validate(data)
    with_links = {"site-a-gw1": ("term0", "term1")}
    local = {"site-a-gw1": object()}

    followed = following(manifest, "run-1", local)
    assert followed.interfaces == with_links
    assert (followed.session_id, followed.wiring_generation) == (
        "run-1",
        manifest.wiring_generation,
    )
    assert following(manifest, "run-1", {}).interfaces == {}
