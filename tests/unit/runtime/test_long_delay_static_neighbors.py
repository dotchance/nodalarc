# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Static neighbors on long-delay links: what the manifest asks of each link end, and the link
addresses both ends agree on."""

from __future__ import annotations

import ipaddress

import pytest
from nodalarc.configuration_yaml import load_configuration_yaml
from nodalarc.resolve_session import resolve_session
from nodalarc.runtime_naming import duplicate_link_macs, link_interface_mac
from nodalarc.substrate.manifest_contract import NodeSpec
from nodalarc_operator.session_deployer import _long_delay_access_peers_by_node
from node_agent.pid_discovery import NamespaceHandle, manifest_facts

from tests.catalog_session_fixtures import SHIPPED_ROOT, shipped_read_view

SESSION = SHIPPED_ROOT / "sessions" / "earth-mars-hdtn-relay.yaml"


@pytest.fixture(scope="module")
def resolved():
    return resolve_session(
        load_configuration_yaml(SESSION.read_bytes()), catalog=shipped_read_view()
    )


def _loopbacks(resolved, node_id: str) -> list[str]:
    [lo0] = [node.interfaces.lo0 for node in resolved.nodes if node.node_id == node_id]
    return [str(ipaddress.ip_interface(a).ip) for a in (lo0.ipv4, lo0.ipv6) if a is not None]


def test_a_long_delay_link_end_pins_the_peer_loopbacks_and_a_local_one_pins_nothing(
    resolved,
) -> None:
    earth, mars = "earth-relay-geo", "mars-relays-mto"
    assert {c.pair for c in resolved.link_candidates if c.delay_class == "long_delay"} == {
        (earth, mars)
    }

    assert _long_delay_access_peers_by_node(resolved) == {
        earth: {mars: _loopbacks(resolved, mars)},
        mars: {earth: _loopbacks(resolved, earth)},
    }


def test_two_link_interfaces_with_one_derived_address_are_found() -> None:
    """The derivation hashes node and name into 40 bits, so two interfaces can share an address;
    the pair below does (found by search)."""
    collide = [("node-681474", "isl0"), ("node-1809922", "isl0")]
    assert link_interface_mac(*collide[0]) == link_interface_mac(*collide[1]) == "02:c0:d8:c5:f7:7b"

    assert duplicate_link_macs([*collide, ("node-1", "isl0")]) == [
        ("02:c0:d8:c5:f7:7b", ["node-1809922/isl0", "node-681474/isl0"])
    ]
    assert duplicate_link_macs([("node-1", "isl0"), ("node-1", "isl1")]) == []


def test_each_end_pins_the_address_the_far_host_gives_the_far_interface(resolved) -> None:
    """The Node Agent on one host derives the far end's link address from the far node and the
    interface the link uses there; the far host gives that interface the same address."""
    earth, mars = "earth-relay-geo", "mars-relays-mto"
    [trunk] = [c for c in resolved.link_candidates if c.delay_class == "long_delay"]
    far_interface = dict(zip(trunk.pair, trunk.home_interfaces, strict=True))[earth]
    facts = manifest_facts(
        NodeSpec.model_validate(
            {
                "node_type": "satellite",
                "host": "node01",
                "sysctls": {"net.ipv4.conf.all.rp_filter": "0"},
                "isl_interfaces": [],
                "gnd_interfaces": [
                    {"name": name} for name in resolved.assigned_interfaces_by_node()[mars]
                ],
                "long_delay_access_peers": _long_delay_access_peers_by_node(resolved)[mars],
                "mpls_enable": False,
                "remove_default_route": True,
            }
        )
    )
    handle = NamespaceHandle(
        node_id=mars,
        pod_name=mars,
        pod_uid="uid",
        sandbox_id="sandbox",
        pid=1,
        netns_id="1",
        mpls_enable=facts.mpls_enable,
        static_neighbors=facts.static_neighbors,
        long_delay_interfaces=facts.long_delay_interfaces,
        long_delay_access_peers=facts.long_delay_access_peers,
        terminal_admin_follows_link=facts.terminal_admin_follows_link,
    )

    pinned = handle.access_neighbors_for(earth, far_interface)
    assert pinned.lladdr == link_interface_mac(earth, far_interface)
    assert pinned.addresses == tuple(_loopbacks(resolved, earth))
    # A peer reached over a local link resolves addresses as usual.
    assert handle.access_neighbors_for("mars-gale-dtn-base-gw1", "term0") is None
