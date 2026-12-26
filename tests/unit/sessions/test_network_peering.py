# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Networks that peer: where two routing domains meet, and what each announces to the other.

The shipped reachability session, with its MEO satellites and their gateways as a network of their
own. Perth and Denver each hold a LEO gateway and a MEO gateway on one site network, and MEO
satellites also link to GEO satellites, whichever is nearest.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

import pytest
import yaml
from nodalarc.models.resolved_session import HeldRoute, ResolvedSession
from nodalarc.resolve_session import SessionResolutionError, resolve_session
from nodalarc.runtime_support import FeatureCategory, UnsupportedFeatureError
from nodalarc.workloads.adapter import SessionContext

from adapters.registry import adapter_named
from tests.catalog_session_fixtures import shipped_read_view

SESSION = Path("catalog/nodalarc/sessions/earth-leo-heo-geo-luna-reachability.yaml")
MEO_GATEWAYS = {"all": [{"segment": "leo_a_ground"}, {"tag": "meo"}]}
SITE_GATEWAYS = {"segment": "leo_a_ground"}


def _session(**boundary: Any) -> dict[str, Any]:
    """The session with MEO as a network of its own, peering with Earth's other network."""
    raw = yaml.safe_load(SESSION.read_text())
    earth = raw["routing"]["domains"][0]
    members = earth["selectors"][0]["any"]
    members.remove({"segment": "meo"})
    members.remove({"segment": "leo_a_ground"})
    members.append({"all": [{"segment": "leo_a_ground"}, {"not": {"tag": "meo"}}]})
    raw["routing"]["domains"].append(
        {
            "id": "meo_domain",
            "protocol": "isis",
            "selectors": [{"any": [{"segment": "meo"}, MEO_GATEWAYS]}],
        }
    )
    raw["routing"]["boundaries"].append(
        {
            "protocol": "static",
            "at": SITE_GATEWAYS,
            "export": [
                {"from": here, "to": there, "prefixes": {"aggregate_of": "originated"}}
                for here, there in (("earth_domain", "meo_domain"), ("meo_domain", "earth_domain"))
            ],
            **boundary,
        }
    )
    return raw


def _resolve(raw: dict[str, Any]) -> ResolvedSession:
    return resolve_session(raw, catalog=shipped_read_view())


def _site_networks(resolved: ResolvedSession) -> dict[tuple[str, str], dict[str, str]]:
    """Each router's IPv4 address on each site network it shares with another router."""
    nodes = {node.node_id: node for node in resolved.nodes}
    return {
        (segment.scope_id, segment.segment_id): {
            member.node_id: str(
                ipaddress.ip_interface(
                    nodes[member.node_id].interfaces.ethernet[member.interface].ipv4
                ).ip
            )
            for member in segment.members
        }
        for segment in resolved.ethernet_segments
    }


def _held(resolved: ResolvedSession, node_id: str) -> set[HeldRoute]:
    return {route for route in resolved.router_exchanges()[node_id].held if route.family == "ipv4"}


def test_two_networks_peer_over_the_site_networks_their_routers_share() -> None:
    """At Perth and at Denver each gateway routes to the other network through the other gateway's
    address there, and brings that network's block into its own."""
    resolved = _resolve(_session())
    networks = _site_networks(resolved)
    places = [place for place in resolved.boundary_places if place.segment is not None]
    assert {place.segment[0].rsplit("-", 1)[-1] for place in places} == {"perth", "denver"}
    [earth] = resolved.domain_block("earth_domain", beside="meo_domain")["ipv4"]
    [meo] = resolved.domain_block("meo_domain", beside="earth_domain")["ipv4"]
    assert not ipaddress.ip_network(earth).overlaps(ipaddress.ip_network(meo))
    exchanges = resolved.router_exchanges()
    for place in places:
        leo_gateway, meo_gateway = place.node_ids
        at = networks[place.segment]
        assert HeldRoute("ipv4", earth, through=at[leo_gateway]) in _held(resolved, meo_gateway)
        assert HeldRoute("ipv4", meo, through=at[meo_gateway]) in _held(resolved, leo_gateway)
        assert exchanges[meo_gateway].announces["meo_domain", "ipv4"] == (earth,)
        assert meo in exchanges[leo_gateway].announces["earth_domain", "ipv4"]
        # Each gateway runs its own network's IS-IS on the site network, for the hosts there.
        for gateway, domain_id in ((leo_gateway, "earth_domain"), (meo_gateway, "meo_domain")):
            assert set(resolved.domain_interfaces(gateway)) == {domain_id}


def test_a_gateway_s_router_configuration_states_the_peering() -> None:
    """Denver's MEO gateway: a static route to the other network through the LEO gateway's address
    on the site network, brought into its own IS-IS by a filter that holds that one network."""
    resolved = _resolve(_session())
    place = next(
        place
        for place in resolved.boundary_places
        if place.segment is not None and "denver" in place.segment[0]
    )
    leo_gateway, meo_gateway = place.node_ids
    [earth] = resolved.domain_block("earth_domain", beside="meo_domain")["ipv4"]
    address = _site_networks(resolved)[place.segment][leo_gateway]
    node = resolved.node_by_id(meo_gateway)
    assert node is not None
    files = adapter_named("frr").render_node(node, SessionContext(resolved)).files
    lines = files["frr.conf"].decode().splitlines()
    assert f"ip route {earth} {address}" in lines
    assert [line for line in lines if line.startswith("ip prefix-list into-meo_domain ")] == [
        f"ip prefix-list into-meo_domain permit {earth}"
    ]
    isis = lines[lines.index("router isis meo_domain") :]
    assert (
        " redistribute ipv4 static level-2 route-map into-meo_domain" in isis[: isis.index("exit")]
    )


def test_at_keeps_the_places_with_a_chosen_router_at_either_end() -> None:
    everywhere = {place.segment for place in _resolve(_session()).boundary_places if place.segment}
    denver = next(segment for segment in everywhere if "denver" in segment[0])
    for gateway in ("gw1", "gw2"):
        resolved = _resolve(_session())
        [name] = {
            node.local_node_id
            for node in resolved.nodes
            if node.node_id in _site_networks(resolved)[denver] and node.node_id.endswith(gateway)
        }
        chosen = _resolve(_session(at={"node": name}))
        assert [place.segment for place in chosen.boundary_places if place.segment] == [denver]


def test_only_a_transit_export_passes_on_what_a_network_learned() -> None:
    """Earth's network knows the Moon's block. MEO hears of it only when Earth's network is a
    transit network toward MEO, and never hears its own block back."""
    raw = _session()
    exports = raw["routing"]["boundaries"][-1]["export"]
    for transit in (False, True):
        exports[0]["transit"] = transit
        resolved = _resolve(raw)
        [earth] = resolved.domain_block("earth_domain", beside="meo_domain")["ipv4"]
        [moon] = resolved.domain_block("luna_domain", beside="earth_domain")["ipv4"]
        gateways = [place.node_ids[1] for place in resolved.boundary_places if place.segment]
        for gateway in gateways:
            routes = {route.prefix for route in _held(resolved, gateway) if route.through}
            assert routes == ({earth, moon} if transit else {earth})


def test_a_static_route_needs_a_far_end_that_stays_the_same() -> None:
    """Without `at`, the two networks would also meet where a MEO satellite links to whichever GEO
    satellite is nearest. No interface there leads to one router for good."""
    raw = _session()
    del raw["routing"]["boundaries"][-1]["at"]
    with pytest.raises(SessionResolutionError, match="the router at the far end changes") as error:
        _resolve(raw)
    assert "meo_to_geo" in str(error.value)


@pytest.mark.parametrize("protocol", ["isis", "ospf", "bgp", "dtn_bundle"])
def test_a_protocol_the_runtime_does_not_run_between_networks_is_refused_by_name(protocol) -> None:
    with pytest.raises(UnsupportedFeatureError) as refused:
        _resolve(_session(protocol=protocol))
    [feature] = refused.value.features
    assert (feature.category, feature.value) == (FeatureCategory.PEERING_PROTOCOL, protocol)


def test_a_capability_between_networks_is_refused_and_never_ignored() -> None:
    with pytest.raises(UnsupportedFeatureError) as refused:
        _resolve(_session(capabilities={"mpls": {}}))
    [feature] = refused.value.features
    assert (feature.category, feature.value) == (FeatureCategory.ROUTING_CAPABILITY, "static:mpls")


def test_a_boundary_that_meets_nowhere_is_refused() -> None:
    with pytest.raises(SessionResolutionError, match="where `at` says they meet"):
        _resolve(_session(at={"segment": "luna_ground"}))
