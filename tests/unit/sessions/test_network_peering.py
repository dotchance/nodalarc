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
from nodalarc.bgp_peering import as_numbers, bgp_speakers
from nodalarc.catalog_closure import FilesystemCatalogReadView
from nodalarc.catalog_paths import CatalogRoots
from nodalarc.models.resolved_session import (
    HeldRoute,
    ResolvedInterfaceAddress,
    ResolvedSession,
)
from nodalarc.resolve_session import SessionResolutionError, resolve_session
from nodalarc.runtime_support import FeatureCategory, UnsupportedFeatureError
from nodalarc.workloads.adapter import SessionContext

from adapters.registry import adapter_named
from tests.catalog_session_fixtures import shipped_read_view

SESSION = Path("catalog/nodalarc/sessions/earth-leo-heo-geo-luna-reachability.yaml")
THREE_NETWORKS = Path("catalog/nodalarc/sessions/earth-leo-meo-geo-peering.yaml")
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


def _both(one: str, other: str, **boundary: Any) -> dict[str, Any]:
    """A boundary at which two networks announce their blocks to each other."""
    return {
        **boundary,
        "export": [
            {"from": here, "to": there, "prefixes": {"aggregate_of": "originated"}}
            for here, there in ((one, other), (other, one))
        ],
    }


def _teleport(user_root: Path) -> tuple[dict[str, Any], FilesystemCatalogReadView]:
    """The three-network session with one gateway of each network on the site network of a site the
    user made, and the catalog that has it."""
    sites = Path("catalog/nodalarc/sites/earth")
    site = yaml.safe_load((sites / "us/co/earth-us-co-denver.yaml").read_text())
    santiago = yaml.safe_load((sites / "cl/earth-cl-santiago.yaml").read_text())
    geo_gateway = santiago["site"]["nodes"][1]
    site["site"]["id"] = "teleport"
    site["site"]["nodes"].append({**geo_gateway, "id": "gw3"})
    members = ["user:sites/teleport.yaml", "nodalarc:sites/earth/es/earth-es-madrid.yaml"]
    site_set = {"site_set": {"id": "teleports", "display_name": "Teleports", "sites": members}}
    for path, document in (("sites/teleport.yaml", site), ("site-sets/teleports.yaml", site_set)):
        (user_root / path).parent.mkdir(parents=True, exist_ok=True)
        (user_root / path).write_text(yaml.safe_dump(document, sort_keys=False))
    raw = yaml.safe_load(THREE_NETWORKS.read_text())
    raw["segments"] = [s for s in raw["segments"] if s["id"] not in ("meo_ground", "geo_ground")]
    ground = next(s for s in raw["segments"] if s["id"] == "leo_ground")
    ground["placement"]["from_site_set"] = "user:site-sets/teleports.yaml"
    raw["link_rules"] = [
        rule
        for rule in raw["link_rules"]
        if rule["id"] not in ("santiago_geo_access", "meo_to_geo")
    ]
    for rule in raw["link_rules"]:
        for endpoint in rule["endpoints"]:
            for item in endpoint["select"].get("all", ()):
                if item.get("segment") in ("meo_ground", "geo_ground"):
                    item["segment"] = "leo_ground"
    roots = CatalogRoots.from_catalog_root("catalog/nodalarc", user_root=user_root)
    return raw, FilesystemCatalogReadView(roots)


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


def _configuration(resolved: ResolvedSession, context: SessionContext, node_id: str) -> str:
    node = resolved.node_by_id(node_id)
    assert node is not None
    return adapter_named("frr").render_node(node, context).files["frr.conf"].decode()


def _router_configuration(resolved: ResolvedSession, node_id: str) -> list[str]:
    return _configuration(resolved, SessionContext(resolved), node_id).splitlines()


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
    lines = _router_configuration(resolved, meo_gateway)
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


@pytest.mark.parametrize("protocol", ["isis", "ospf", "dtn_bundle"])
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


def test_bgp_finds_its_neighbor_by_address_at_a_site_and_by_interface_on_a_link() -> None:
    """MEO meets Earth's other network at two sites and wherever a MEO satellite links to a GEO
    satellite. A crosslink terminal takes a new far end over time, so the session is with the
    interface, and no router names a peer it may not have."""
    raw = _session(protocol="bgp")
    del raw["routing"]["boundaries"][-1]["at"]
    resolved = _resolve(raw)
    speakers = bgp_speakers(resolved)
    number = as_numbers(resolved)
    networks = _site_networks(resolved)
    for place in resolved.boundary_places:
        if place.segment is not None:
            leo_gateway, meo_gateway = place.node_ids
            [there] = [
                n
                for n in speakers[meo_gateway].neighbors
                if "ipv4" in n.families and n.as_number != number["meo_domain"]
            ]
            assert there.address == networks[place.segment][leo_gateway]
            assert there.as_number == number["earth_domain"]
    in_orbit = [node_id for node_id in speakers if "-sat-" in node_id]
    assert in_orbit
    for node_id in in_orbit:
        speaker = speakers[node_id]
        outside = [n for n in speaker.neighbors if n.as_number != speaker.as_number]
        assert outside
        assert all(n.interface is not None and n.as_number is None for n in outside)


def test_a_bgp_peering_changes_only_the_level_of_the_routers_inside_a_network() -> None:
    """The same peering by static routes and by BGP. Only the routers it is between know which.
    The others run IS-IS in one level, because FRR forgets to withdraw what it knew in two."""
    by_static, by_bgp = _resolve(_session()), _resolve(_session(protocol="bgp"))
    border = {node_id for place in by_bgp.boundary_places for node_id in place.node_ids}
    inside = {i for domain in by_bgp.routing_domains for i in domain.node_ids} - border
    assert inside
    static, bgp = SessionContext(by_static), SessionContext(by_bgp)
    for node_id in inside:
        before = _configuration(by_static, static, node_id)
        after = _configuration(by_bgp, bgp, node_id)
        for domain in by_bgp.routing_domains_for(node_id):
            if domain.domain_id != "luna_domain":
                before = before.replace(" is-type level-1-2", " is-type level-2-only", 1)
        assert before == after


def test_a_border_router_announces_its_block_only_while_it_hears_a_router_in_it() -> None:
    """It puts the block together from the networks the network's own protocol tells it. Denver's
    LEO gateway also holds the block itself, for the boundary with the Moon's network. BGP must not
    take it from there, or the gateway would announce a network it has lost."""
    resolved = _resolve(_session(protocol="bgp"))
    exchanges = resolved.router_exchanges()
    holders = 0
    for node_id, speaker in bgp_speakers(resolved).items():
        [block] = resolved.domain_block(speaker.domain_id, beside=None)["ipv4"]
        holders += HeldRoute("ipv4", block) in exchanges[node_id].held
        assert speaker.protocol == "isis"
        assert speaker.aggregates["ipv4"] == speaker.evidence["ipv4"] == (block,)
        assert "static" not in speaker.originates
    assert holders


def test_a_border_router_has_a_source_for_every_part_of_its_block() -> None:
    """One loopback range for the routers of every network: a block then falls into parts, down to
    one router's loopback. That router has it on its own interface, whether or not it still has
    its network, so it announces it and draws no conclusion from it."""
    raw = _session(protocol="bgp")
    every = {"any": [{"segment": segment["id"]} for segment in raw["segments"]]}
    raw["addressing"] = {
        "loopbacks": [
            {
                "id": "all",
                "applies_to": every,
                "ipv4_pool": "10.200.0.0/16",
                "prefix_length": 32,
            }
        ]
    }
    resolved = _resolve(raw)
    alone = 0
    for node_id, speaker in bgp_speakers(resolved).items():
        node = resolved.node_by_id(node_id)
        assert node is not None and node.interfaces is not None
        parts = set(resolved.domain_block(speaker.domain_id, beside=None)["ipv4"])
        as_they_are = {p for networks in speaker.originates.values() for p in networks["ipv4"]}
        assert len(parts) > 1
        assert parts <= set(speaker.aggregates["ipv4"]) | as_they_are
        assert speaker.evidence["ipv4"]
        if node.interfaces.lo0.ipv4 in parts:
            alone += 1
            assert node.interfaces.lo0.ipv4 in speaker.originates["connected"]["ipv4"]
            assert node.interfaces.lo0.ipv4 not in speaker.evidence["ipv4"]
    assert alone


def test_the_border_routers_of_one_network_are_neighbors_of_each_other() -> None:
    speakers = bgp_speakers(_resolve(_session(protocol="bgp")))
    router_id = {
        node_id: {n.address for n in speaker.neighbors if n.as_number == speaker.as_number}
        for node_id, speaker in speakers.items()
    }
    for node_id, inside in router_id.items():
        others = [
            other
            for other, speaker in speakers.items()
            if other != node_id and speaker.as_number == speakers[node_id].as_number
        ]
        assert others and len(inside) == len(others)
        assert all(router_id[other] - inside for other in others)


def test_a_transit_network_passes_on_by_bgp_what_it_learned_without_it() -> None:
    """Earth's network knows the Moon's block from the relays that belong to both, by IS-IS. Its
    border routers bring it into BGP, or MEO would never hear of the Moon."""
    raw = _session(protocol="bgp")
    raw["routing"]["boundaries"][-1]["export"][0]["transit"] = True
    resolved = _resolve(raw)
    number = as_numbers(resolved)
    [moon] = resolved.domain_block("luna_domain", beside="earth_domain")["ipv4"]
    earth_borders = 0
    for speaker in bgp_speakers(resolved).values():
        if speaker.as_number == number["earth_domain"]:
            earth_borders += 1
            assert moon in speaker.originates["isis"]["ipv4"]
        else:
            assert moon in speaker.accepts["earth_domain"]["ipv4"]
    assert earth_borders


def test_a_border_router_s_configuration_states_its_bgp() -> None:
    """Denver's MEO gateway: one neighbor, its own block announced and only Earth's accepted."""
    resolved = _resolve(_session(protocol="bgp"))
    place = next(p for p in resolved.boundary_places if p.segment and "denver" in p.segment[0])
    leo_gateway, meo_gateway = place.node_ids
    address = _site_networks(resolved)[place.segment][leo_gateway]
    [earth] = resolved.domain_block("earth_domain", beside="meo_domain")["ipv4"]
    [meo] = resolved.domain_block("meo_domain", beside="earth_domain")["ipv4"]
    number = as_numbers(resolved)
    lines = _router_configuration(resolved, meo_gateway)
    bgp = lines[lines.index(f"router bgp {number['meo_domain']}") :]
    assert f" neighbor {address} remote-as {number['earth_domain']}" in bgp
    assert "  redistribute isis route-map announce-isis" in bgp
    assert [line for line in lines if line.startswith("ip prefix-list announce-isis ")] == [
        f"ip prefix-list announce-isis permit {meo} le 32"
    ]
    assert f"  aggregate-address {meo}" in bgp
    assert [line for line in lines if line.startswith("ip prefix-list from-earth_domain ")] == [
        f"ip prefix-list from-earth_domain permit {earth}"
    ]
    isis = lines[lines.index("router isis meo_domain") :]
    assert " redistribute ipv4 bgp level-2 route-map into-meo_domain" in isis[: isis.index("exit")]


def test_a_default_route_heard_by_bgp_goes_on_into_the_network() -> None:
    """Earth's network gives MEO a default route and nothing else, so a MEO border router holds
    and announces nothing for the peering but that."""
    raw = _session(protocol="bgp")
    raw["routing"]["boundaries"][-1]["export"][0]["prefixes"] = ["0.0.0.0/0"]
    resolved = _resolve(raw)
    borders = {n for n, s in bgp_speakers(resolved).items() if s.domain_id == "meo_domain"}
    assert borders
    for node_id in borders:
        assert resolved.router_exchanges()[node_id].defaults == (("meo_domain", "ipv4"),)
        lines = _router_configuration(resolved, node_id)
        isis = lines[lines.index("router isis meo_domain") :]
        assert (
            " default-information originate ipv4 level-2 metric 100" in isis[: isis.index("exit")]
        )


def test_a_default_route_passed_on_goes_with_the_network_that_gave_it() -> None:
    """GEO gives MEO a default route and MEO passes it on to LEO. GEO makes it while GEO has its
    network. MEO passes it on as it hears it: a MEO gateway that made one of its own would draw
    LEO's traffic after GEO is gone."""
    raw = yaml.safe_load(THREE_NETWORKS.read_text())
    [to_meo] = [
        export
        for boundary in raw["routing"]["boundaries"]
        for export in boundary["export"]
        if (export["from"], export["to"]) == ("geo_network", "meo_network")
    ]
    to_meo["prefixes"] = ["0.0.0.0/0"]
    resolved = _resolve(raw)
    speakers = bgp_speakers(resolved)
    number = as_numbers(resolved)
    makes = [n for s in speakers.values() for n in s.neighbors if n.defaults]
    assert makes
    for speaker in speakers.values():
        for neighbor in speaker.neighbors:
            if speaker.domain_id == "meo_network" and neighbor.as_number == number["leo_network"]:
                assert not neighbor.defaults
                if "ipv4" in neighbor.families:
                    assert "0.0.0.0/0" in neighbor.announces["ipv4"]


def test_a_router_passes_on_what_it_learned_itself_at_another_kind_of_boundary(
    tmp_path: Path,
) -> None:
    """A teleport with a gateway of LEO, of MEO and of GEO on one site network. LEO's gateway has
    static routes to GEO and speaks BGP to MEO, which LEO passes GEO on to. The static route is on
    the very gateway that has to announce it, and no other router tells it of GEO."""
    raw, view = _teleport(tmp_path)
    raw["routing"]["boundaries"] = [
        _both("geo_network", "leo_network", protocol="static"),
        _both("leo_network", "meo_network", protocol="bgp"),
    ]
    raw["routing"]["boundaries"][1]["export"][0]["transit"] = True
    resolved = resolve_session(raw, catalog=view)
    [geo] = resolved.domain_block("geo_network", beside=None)["ipv4"]
    gateway = "teleport-gw1"
    assert any(route.prefix == geo and route.through for route in _held(resolved, gateway))
    speakers = bgp_speakers(resolved)
    assert geo in speakers[gateway].originates["static"]["ipv4"]
    assert geo in speakers["teleport-gw2"].accepts["leo_network"]["ipv4"]


def test_a_router_in_two_networks_passes_on_what_it_heard_by_bgp() -> None:
    """Denver's LEO gateway also belongs to LEO-B's OSPF network, and peers with MEO by BGP for
    Earth's other network. It is the one that hears of MEO, so it holds MEO's block as a BGP route
    and brings it into LEO-B from there. The other way round, it has LEO-B's block from OSPF."""
    gateway = "earth-us-co-denver-gw1"
    raw = _session(protocol="bgp")
    only_here = {"all": [{"segment": "leo_a_ground"}, {"node": gateway}]}
    to_meo = raw["routing"]["boundaries"][-1]
    to_meo["at"] = only_here
    to_meo["export"][0]["transit"] = True
    members = raw["routing"]["domains"][0]["selectors"][0]["any"]
    leo_b = [{"segment": "leo_b"}, {"segment": "leo_b_ground"}]
    for member in leo_b:
        members.remove(member)
    raw["routing"]["domains"].append(
        {"id": "leo_b", "protocol": "ospf", "selectors": [{"any": [*leo_b, only_here]}]}
    )
    raw["routing"]["boundaries"].append(_both("leo_b", "earth_domain"))
    raw["routing"]["boundaries"][-1]["export"][1]["transit"] = True
    raw["link_rules"] = [rule for rule in raw["link_rules"] if rule["id"] != "leo_to_heo"]
    resolved = _resolve(raw)
    [meo] = resolved.domain_block("meo_domain", beside=None)["ipv4"]
    [other_leo] = resolved.domain_block("leo_b", beside="earth_domain")["ipv4"]
    exchange = resolved.router_exchanges()[gateway]
    assert meo in exchange.announces["leo_b", "ipv4"]
    assert "bgp" in exchange.sources["leo_b", "ipv4"]
    assert other_leo in bgp_speakers(resolved)[gateway].originates["ospf"]["ipv4"]


def test_a_border_router_s_whole_bgp_configuration() -> None:
    """Santiago's GEO gateway and a MEO satellite of the shipped session, every line. Between them
    they have a neighbor on a site network, neighbors on links, neighbors inside a network and a
    default route to give. This is the configuration the routers were proven with."""
    resolved = _resolve(yaml.safe_load(THREE_NETWORKS.read_text()))
    for node_id, expected in (
        ("earth-cl-santiago-gw2", _SANTIAGO_BGP),
        ("meo-sat-p00s00", _MEO_SATELLITE_BGP),
    ):
        lines = _router_configuration(resolved, node_id)
        start = lines.index("! === bgpd ===") + 1
        end = next(i for i in range(start, len(lines)) if lines[i].startswith("! ==="))
        assert [line for line in lines[start:end] if line] == expected.strip("\n").splitlines()


def test_a_network_an_export_writes_out_enters_bgp_as_well() -> None:
    """MEO announces Denver's MEO satellites' block to nobody but a part of it by name. No router
    of MEO holds a route to exactly that part, so its border routers put it together."""
    raw = _session(protocol="bgp")
    whole = _resolve(raw)
    [meo] = whole.domain_block("meo_domain", beside="earth_domain")["ipv4"]
    part = str(next(ipaddress.ip_network(meo).subnets(new_prefix=20)))
    raw["routing"]["boundaries"][-1]["export"][1]["prefixes"] = [part]
    resolved = _resolve(raw)
    number = as_numbers(resolved)
    for speaker in bgp_speakers(resolved).values():
        if speaker.domain_id == "meo_domain":
            assert part in speaker.aggregates["ipv4"]
            outside = [n for n in speaker.neighbors if n.as_number == number["earth_domain"]]
            assert {n.announces.get("ipv4") for n in outside if "ipv4" in n.families} == {(part,)}
        else:
            assert speaker.accepts["meo_domain"]["ipv4"] == (part,)


def test_routers_that_share_two_site_networks_have_a_session_on_each() -> None:
    resolved = _resolve(_session(protocol="bgp"))
    place = next(p for p in resolved.boundary_places if p.segment and "denver" in p.segment[0])
    segment = next(
        s for s in resolved.ethernet_segments if (s.scope_id, s.segment_id) == place.segment
    )
    second = segment.model_copy(
        update={
            "segment_id": "lan1",
            "ipv4_subnet": "192.0.2.0/24",
            "ipv6_subnet": None,
            "members": tuple(
                member.model_copy(update={"interface": "terr1"}) for member in segment.members
            ),
        }
    )
    port = {node_id: f"192.0.2.{n}/24" for n, node_id in enumerate(place.node_ids, start=1)}
    doubled = resolved.model_copy(
        update={
            "nodes": tuple(
                node.model_copy(
                    update={
                        "interfaces": node.interfaces.model_copy(
                            update={
                                "ethernet": {
                                    **node.interfaces.ethernet,
                                    "terr1": ResolvedInterfaceAddress(ipv4=port[node.node_id]),
                                }
                            }
                        )
                    }
                )
                if node.node_id in port and node.interfaces is not None
                else node
                for node in resolved.nodes
            ),
            "ethernet_segments": (*resolved.ethernet_segments, second),
            "boundary_places": (
                *resolved.boundary_places,
                place.model_copy(update={"segment": (second.scope_id, second.segment_id)}),
            ),
        }
    )

    def outside(session: ResolvedSession, node_id: str) -> set[str | None]:
        speaker = bgp_speakers(session)[node_id]
        return {n.address for n in speaker.neighbors if n.as_number != speaker.as_number}

    for node_id, peer_id in (place.node_ids, place.node_ids[::-1]):
        before = outside(resolved, node_id)
        assert before
        assert outside(doubled, node_id) == before | {port[peer_id].split("/")[0]}


def test_a_written_out_network_of_the_border_router_itself_is_announced() -> None:
    """LEO writes out Perth's site network, which Perth's gateway has on its own port. No router
    tells it of that network, so it announces what it has."""
    raw = yaml.safe_load(THREE_NETWORKS.read_text())
    perth = "earth-au-perth-gw1"
    [lan] = [
        segment.ipv4_subnet
        for segment in _resolve(raw).ethernet_segments
        if any(member.node_id == perth for member in segment.members)
    ]
    raw["routing"]["boundaries"][0]["export"][0]["prefixes"] = [lan]
    speakers = bgp_speakers(_resolve(raw))
    assert speakers[perth].originates["connected"]["ipv4"] == (lan,)
    denver = speakers["earth-us-co-denver-gw1"]
    assert denver.originates["isis"]["ipv4"] == (lan,)


def test_a_written_out_prefix_beyond_the_network_is_not_put_together() -> None:
    """FRR counts what it heard from others toward an aggregate, so 10.0.0.0/8 would live on MEO's
    routes after LEO is gone."""
    raw = yaml.safe_load(THREE_NETWORKS.read_text())
    raw["routing"]["boundaries"][0]["export"][0]["prefixes"] = ["10.0.0.0/8"]
    resolved = _resolve(raw)
    [block] = resolved.domain_block("leo_network", beside=None)["ipv4"]
    perth = bgp_speakers(resolved)["earth-au-perth-gw1"]
    assert perth.aggregates["ipv4"] == (block,)
    assert perth.originates["isis"]["ipv4"] == ("10.0.0.0/8",)


@pytest.mark.parametrize("hold", [2, 65536])
def test_a_hold_time_bgp_does_not_have_is_refused(hold: int) -> None:
    """A router that is told one refuses its whole configuration."""
    with pytest.raises(ValueError, match="hold interval"):
        _resolve(_session(protocol="bgp", timers={"hold_interval_s": hold}))


def test_at_cannot_leave_out_a_link_that_sessions_would_come_up_on() -> None:
    """GEO as two networks, and MEO meets the first only at one of its two satellites. The other
    MEO satellite speaks BGP on the same terminals, to GEO's second network, and would to the first
    as well."""
    raw = yaml.safe_load(THREE_NETWORKS.read_text())
    slots = {name: [{"slot": s} for s in range(first, 8, 2)] for first, name in enumerate("ab")}
    geo = next(d for d in raw["routing"]["domains"] if d["id"] == "geo_network")
    geo["selectors"] = [
        {"any": [{"all": [{"segment": "geo"}, {"any": slots["a"]}]}, {"tag": "geo"}]}
    ]
    raw["routing"]["domains"].append(
        {
            "id": "geo_two",
            "protocol": "ospf",
            "selectors": [{"all": [{"segment": "geo"}, {"any": slots["b"]}]}],
        }
    )
    raw["link_rules"] = [rule for rule in raw["link_rules"] if rule["id"] != "geo_isl"]
    raw["routing"]["boundaries"].append(
        _both("meo_network", "geo_two", protocol="bgp", at={"segment": "meo"})
    )
    assert _resolve(raw).boundary_places
    raw["routing"]["boundaries"][2]["at"] = {"all": [{"segment": "meo"}, {"node": "sat-p00s00"}]}
    with pytest.raises(SessionResolutionError, match="`at` leaves out a link"):
        _resolve(raw)


def test_a_network_without_a_routing_protocol_announces_its_block_from_every_border() -> None:
    """Nobody inside such a network can tell a router that the block is there, so each border
    router holds it, and drops there what nobody has."""
    raw = _session(protocol="bgp")
    raw["routing"]["domains"][-1]["protocol"] = "static"
    resolved = _resolve(raw)
    [meo] = resolved.domain_block("meo_domain", beside=None)["ipv4"]
    speakers = {n: s for n, s in bgp_speakers(resolved).items() if s.domain_id == "meo_domain"}
    assert speakers
    for node_id, speaker in speakers.items():
        assert speaker.originates["static"]["ipv4"] == speaker.evidence["ipv4"] == (meo,)
        assert not speaker.aggregates["ipv4"]
        assert HeldRoute("ipv4", meo) in resolved.router_exchanges()[node_id].held


def test_a_router_speaks_bgp_for_one_network() -> None:
    """Denver's LEO gateway in a third domain as well, which also peers there."""
    raw = _session(protocol="bgp")
    raw["routing"]["domains"].append(
        {"id": "third", "protocol": "ospf", "selectors": [SITE_GATEWAYS]}
    )
    raw["routing"]["domains"][-1]["selectors"] = [{"all": [SITE_GATEWAYS, {"not": {"tag": "meo"}}]}]
    boundary = raw["routing"]["boundaries"][-1]
    raw["routing"]["boundaries"].append(
        {
            **boundary,
            "export": [
                {"from": "third", "to": "meo_domain", "prefixes": {"aggregate_of": "originated"}}
            ],
        }
    )
    with pytest.raises(SessionResolutionError, match="speak BGP for the routing domains"):
        _resolve(raw)


def test_boundaries_that_share_a_session_state_the_same_timers() -> None:
    """Two boundaries between the same networks: one session each way, so one set of timers."""
    raw = _session(protocol="bgp", timers={"hello_interval_s": 2, "hold_interval_s": 6})
    second = {**raw["routing"]["boundaries"][-1]}
    raw["routing"]["boundaries"].append(second)
    assert _resolve(raw)
    second["timers"] = {"hello_interval_s": 3, "hold_interval_s": 9}
    with pytest.raises(SessionResolutionError, match="state different timers"):
        _resolve(raw)


def test_bfd_between_networks_is_refused_and_never_ignored() -> None:
    with pytest.raises(UnsupportedFeatureError) as refused:
        _resolve(_session(protocol="bgp", timers={"bfd": {"enabled": True}}))
    [feature] = refused.value.features
    assert (feature.category, feature.value) == (FeatureCategory.ROUTING_TIMER, "bgp:bfd")


def test_two_networks_of_one_protocol_never_run_it_on_one_link() -> None:
    """LEO-B and the HEO relays as a network of their own. A HEO relay links to LEO-B and to GEO
    with the same terminals, and GEO's terminals also link to MEO, so IS-IS would run at both ends
    of a link from HEO to GEO and make the two networks one. OSPF hears nothing of IS-IS."""
    raw = yaml.safe_load(SESSION.read_text())
    own = [{"segment": name} for name in ("leo_b", "leo_b_ground", "heo_relay", "heo_ground")]
    members = raw["routing"]["domains"][0]["selectors"][0]["any"]
    for member in own:
        members.remove(member)
    raw["routing"]["domains"].append(
        {"id": "polar_domain", "protocol": "isis", "selectors": [{"any": own}]}
    )
    raw["routing"]["boundaries"].append(
        {
            "protocol": "bgp",
            "export": [
                {"from": here, "to": there, "prefixes": {"aggregate_of": "originated"}}
                for here, there in (
                    ("earth_domain", "polar_domain"),
                    ("polar_domain", "earth_domain"),
                )
            ],
        }
    )
    with pytest.raises(SessionResolutionError, match="would become neighbors") as refused:
        _resolve(raw)
    assert "heo" in str(refused.value) and "geo" in str(refused.value)
    raw["routing"]["domains"][-1]["protocol"] = "ospf"
    assert _resolve(raw).boundary_places


def test_two_ospf_networks_with_different_timers_ignore_each_other() -> None:
    """An OSPF router drops a hello whose interval differs from its own, so the two stay two."""
    raw = yaml.safe_load(SESSION.read_text())
    own = [{"segment": name} for name in ("leo_b", "leo_b_ground", "heo_relay", "heo_ground")]
    earth, moon = raw["routing"]["domains"]
    for member in own:
        earth["selectors"][0]["any"].remove(member)
    earth["protocol"], moon["protocol"] = "ospf", "isis"
    del earth["capabilities"]
    polar = {"id": "polar_domain", "protocol": "ospf", "selectors": [{"any": own}]}
    raw["routing"]["domains"].append(polar)
    raw["routing"]["boundaries"].append(_both("earth_domain", "polar_domain", protocol="bgp"))
    with pytest.raises(SessionResolutionError, match="would become neighbors"):
        _resolve(raw)
    polar["timers"] = {"hello_interval_s": 2, "hold_interval_s": 8}
    assert _resolve(raw).boundary_places


def test_a_network_split_into_areas_does_not_peer_by_bgp() -> None:
    """Its routers need both IS-IS levels, and FRR then keeps the routes of a network it lost."""
    raw = _session(protocol="bgp")
    raw["routing"]["domains"][-1]["area_assignment"] = {"strategy": "per_plane"}
    with pytest.raises(UnsupportedFeatureError) as refused:
        _resolve(raw)
    assert {feature.value for feature in refused.value.features} == {"frr:bgp:isis_areas"}


def test_a_boundary_that_meets_nowhere_is_refused() -> None:
    with pytest.raises(SessionResolutionError, match="where `at` says they meet"):
        _resolve(_session(at={"segment": "luna_ground"}))


_SANTIAGO_BGP = """
bgp as-path access-list from-leo_network permit ^64513_
bgp as-path access-list own-network permit ^$
route-map inside deny 10
 match as-path own-network
exit
route-map inside permit 20
exit
route-map bgp-next-hop permit 10
 match source-protocol isis
exit
route-map bgp-next-hop permit 20
 match source-protocol connected
exit
ip nht bgp route-map bgp-next-hop
ip prefix-list has-own-network permit 10.0.0.0/14
route-map has-own-network permit 10
 match ip address prefix-list has-own-network
exit
ip prefix-list announce-isis permit 10.0.0.0/14 le 32
route-map announce-isis permit 10
 match ip address prefix-list announce-isis
exit
ip prefix-list from-leo_network permit 10.4.0.0/14
route-map accept permit 10
 match as-path from-leo_network
 match ip address prefix-list from-leo_network
exit
route-map accept deny 65535
exit
route-map to-10.4.66.1 deny 65535
exit
route-map bgp-next-hop-ipv6 permit 10
 match source-protocol isis
exit
route-map bgp-next-hop-ipv6 permit 20
 match source-protocol connected
exit
ipv6 nht bgp route-map bgp-next-hop-ipv6
ipv6 prefix-list announce-isis-ipv6 permit fd00:da7a::/42 le 128
route-map announce-isis-ipv6 permit 10
 match ipv6 address prefix-list announce-isis-ipv6
exit
ipv6 prefix-list from-leo_network-ipv6 permit fd00:da7a:40::/42
route-map accept-ipv6 permit 10
 match as-path from-leo_network
 match ipv6 address prefix-list from-leo_network-ipv6
exit
route-map accept-ipv6 deny 65535
exit
route-map to-fd00:da7a:40:2::1-ipv6 deny 65535
exit
router bgp 64512
 bgp router-id 10.0.0.1
 no bgp default ipv4-unicast
 neighbor 10.4.66.1 remote-as 64513
 neighbor 10.4.66.1 timers 1 3
 neighbor 10.4.66.1 timers connect 10
 neighbor fd00:da7a:40:2::1 remote-as 64513
 neighbor fd00:da7a:40:2::1 timers 1 3
 neighbor fd00:da7a:40:2::1 timers connect 10
 neighbor 10.0.0.5 remote-as 64512
 neighbor 10.0.0.5 update-source lo
 neighbor 10.0.0.5 timers 10 30
 neighbor 10.0.0.5 timers connect 10
 neighbor 10.0.0.6 remote-as 64512
 neighbor 10.0.0.6 update-source lo
 neighbor 10.0.0.6 timers 10 30
 neighbor 10.0.0.6 timers connect 10
 neighbor 10.0.0.7 remote-as 64512
 neighbor 10.0.0.7 update-source lo
 neighbor 10.0.0.7 timers 10 30
 neighbor 10.0.0.7 timers connect 10
 neighbor 10.0.0.8 remote-as 64512
 neighbor 10.0.0.8 update-source lo
 neighbor 10.0.0.8 timers 10 30
 neighbor 10.0.0.8 timers connect 10
 neighbor 10.0.0.9 remote-as 64512
 neighbor 10.0.0.9 update-source lo
 neighbor 10.0.0.9 timers 10 30
 neighbor 10.0.0.9 timers connect 10
 neighbor 10.0.0.10 remote-as 64512
 neighbor 10.0.0.10 update-source lo
 neighbor 10.0.0.10 timers 10 30
 neighbor 10.0.0.10 timers connect 10
 neighbor 10.0.0.11 remote-as 64512
 neighbor 10.0.0.11 update-source lo
 neighbor 10.0.0.11 timers 10 30
 neighbor 10.0.0.11 timers connect 10
 neighbor 10.0.0.12 remote-as 64512
 neighbor 10.0.0.12 update-source lo
 neighbor 10.0.0.12 timers 10 30
 neighbor 10.0.0.12 timers connect 10
 address-family ipv4 unicast
  distance bgp 20 255 200
  redistribute isis route-map announce-isis
  aggregate-address 10.0.0.0/14
  neighbor 10.4.66.1 activate
  neighbor 10.4.66.1 route-map accept in
  neighbor 10.4.66.1 route-map to-10.4.66.1 out
  neighbor 10.4.66.1 default-originate route-map has-own-network
  neighbor 10.0.0.5 activate
  neighbor 10.0.0.5 next-hop-self
  neighbor 10.0.0.5 route-map inside out
  neighbor 10.0.0.6 activate
  neighbor 10.0.0.6 next-hop-self
  neighbor 10.0.0.6 route-map inside out
  neighbor 10.0.0.7 activate
  neighbor 10.0.0.7 next-hop-self
  neighbor 10.0.0.7 route-map inside out
  neighbor 10.0.0.8 activate
  neighbor 10.0.0.8 next-hop-self
  neighbor 10.0.0.8 route-map inside out
  neighbor 10.0.0.9 activate
  neighbor 10.0.0.9 next-hop-self
  neighbor 10.0.0.9 route-map inside out
  neighbor 10.0.0.10 activate
  neighbor 10.0.0.10 next-hop-self
  neighbor 10.0.0.10 route-map inside out
  neighbor 10.0.0.11 activate
  neighbor 10.0.0.11 next-hop-self
  neighbor 10.0.0.11 route-map inside out
  neighbor 10.0.0.12 activate
  neighbor 10.0.0.12 next-hop-self
  neighbor 10.0.0.12 route-map inside out
 exit-address-family
 address-family ipv6 unicast
  distance bgp 20 255 200
  redistribute isis route-map announce-isis-ipv6
  aggregate-address fd00:da7a::/42
  neighbor fd00:da7a:40:2::1 activate
  neighbor fd00:da7a:40:2::1 route-map accept-ipv6 in
  neighbor fd00:da7a:40:2::1 route-map to-fd00:da7a:40:2::1-ipv6 out
 exit-address-family
exit
"""

_MEO_SATELLITE_BGP = """
bgp as-path access-list from-geo_network permit ^64512_
bgp as-path access-list own-network permit ^$
route-map inside deny 10
 match as-path own-network
exit
route-map inside permit 20
exit
route-map bgp-next-hop permit 10
 match source-protocol ospf
exit
route-map bgp-next-hop permit 20
 match source-protocol connected
exit
ip nht bgp route-map bgp-next-hop
ip prefix-list announce-ospf permit 10.8.0.0/14 le 32
route-map announce-ospf permit 10
 match ip address prefix-list announce-ospf
exit
ip prefix-list from-geo_network permit 10.0.0.0/14
route-map accept permit 10
 match as-path from-geo_network
 match ip address prefix-list from-geo_network
exit
route-map accept deny 65535
exit
ip prefix-list to-isl2 permit 10.8.0.0/14
ip prefix-list to-isl2 permit 10.4.0.0/14
route-map to-isl2 permit 10
 match ip address prefix-list to-isl2
exit
route-map to-isl2 deny 65535
exit
ip prefix-list to-isl3 permit 10.8.0.0/14
ip prefix-list to-isl3 permit 10.4.0.0/14
route-map to-isl3 permit 10
 match ip address prefix-list to-isl3
exit
route-map to-isl3 deny 65535
exit
router bgp 64514
 bgp router-id 10.8.0.5
 no bgp default ipv4-unicast
 neighbor isl2 interface remote-as external
 neighbor isl2 timers 1 3
 neighbor isl2 timers connect 10
 neighbor isl3 interface remote-as external
 neighbor isl3 timers 1 3
 neighbor isl3 timers connect 10
 neighbor 10.8.0.1 remote-as 64514
 neighbor 10.8.0.1 update-source lo
 neighbor 10.8.0.1 timers 10 30
 neighbor 10.8.0.1 timers connect 10
 neighbor 10.8.0.4 remote-as 64514
 neighbor 10.8.0.4 update-source lo
 neighbor 10.8.0.4 timers 10 30
 neighbor 10.8.0.4 timers connect 10
 neighbor 10.8.0.17 remote-as 64514
 neighbor 10.8.0.17 update-source lo
 neighbor 10.8.0.17 timers 10 30
 neighbor 10.8.0.17 timers connect 10
 address-family ipv4 unicast
  distance bgp 20 255 200
  redistribute ospf route-map announce-ospf
  aggregate-address 10.8.0.0/14
  neighbor isl2 activate
  neighbor isl2 route-map accept in
  neighbor isl2 route-map to-isl2 out
  neighbor isl3 activate
  neighbor isl3 route-map accept in
  neighbor isl3 route-map to-isl3 out
  neighbor 10.8.0.1 activate
  neighbor 10.8.0.1 next-hop-self
  neighbor 10.8.0.1 route-map inside out
  neighbor 10.8.0.4 activate
  neighbor 10.8.0.4 next-hop-self
  neighbor 10.8.0.4 route-map inside out
  neighbor 10.8.0.17 activate
  neighbor 10.8.0.17 next-hop-self
  neighbor 10.8.0.17 route-map inside out
 exit-address-family
exit
"""
