# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Contract tests for resolving catalog sessions into runtime truth."""

from __future__ import annotations

import ipaddress
from pathlib import Path

import pytest
import yaml
from nodalarc.catalog_closure import FilesystemCatalogReadView
from nodalarc.catalog_paths import CatalogRoots
from nodalarc.catalog_refs import CatalogRef
from nodalarc.catalog_registry import validate_referenced_configuration_document
from nodalarc.configuration_yaml import load_configuration_yaml
from nodalarc.models.resolved_session import (
    InterfaceRates,
    IsisInstanceAreas,
    OspfInstanceAreas,
)
from nodalarc.resolve_session import (
    SessionResolutionError,
    _derive_link_label,
    load_session_resolution_from_file,
    resolve_session,
)

from tests.catalog_session_fixtures import shipped_read_view

ROOT = Path(__file__).resolve().parents[3]
CATALOG = ROOT / "catalog" / "nodalarc"
SESSIONS = ROOT / "catalog" / "nodalarc" / "sessions"


def _load(name: str = "earth-leo-simple.yaml") -> dict:
    return load_configuration_yaml((SESSIONS / name).read_text(encoding="utf-8"))


def test_all_shipped_catalog_primitives_validate_through_typed_models() -> None:
    paths = sorted(path for path in CATALOG.rglob("*.yaml") if SESSIONS not in path.parents)
    assert paths

    for path in paths:
        ref = CatalogRef(f"nodalarc:{path.relative_to(CATALOG).as_posix()}")
        validate_referenced_configuration_document(
            ref,
            load_configuration_yaml(path.read_text(encoding="utf-8")),
        )


def test_catalog_primitive_models_reject_extra_fields() -> None:
    raw = load_configuration_yaml(
        (CATALOG / "terminals" / "rf" / "rf-ka-leo-access.yaml").read_text(encoding="utf-8")
    )
    raw["terminal"]["driver"] = "frr"

    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        validate_referenced_configuration_document(
            "nodalarc:terminals/rf/rf-ka-leo-access.yaml",
            raw,
        )


@pytest.mark.parametrize("direction", ["transmit", "receive"])
def test_terminal_bandwidth_must_be_usable_in_both_directions(direction: str) -> None:
    raw = load_configuration_yaml(
        (CATALOG / "terminals" / "rf" / "rf-ka-leo-access.yaml").read_text(encoding="utf-8")
    )
    raw["terminal"]["bandwidth_mbps"][direction] = 0

    with pytest.raises(ValueError, match="greater than 0"):
        validate_referenced_configuration_document(
            "nodalarc:terminals/rf/rf-ka-leo-access.yaml",
            raw,
        )


def test_constellation_phasing_mode_matches_the_declared_plane_shape() -> None:
    ring = load_configuration_yaml(
        (CATALOG / "constellations" / "earth" / "leo" / "earth-leo-ring-36.yaml").read_text(
            encoding="utf-8"
        )
    )
    ring["constellation"]["planes"]["count"] = 2
    with pytest.raises(ValueError, match="requires exactly one orbital plane"):
        validate_referenced_configuration_document(
            "nodalarc:constellations/earth/leo/earth-leo-ring-36.yaml",
            ring,
        )

    walker = load_configuration_yaml(
        (
            CATALOG / "constellations" / "earth" / "leo" / "earth-leo-walker-delta-176.yaml"
        ).read_text(encoding="utf-8")
    )
    walker["constellation"]["planes"]["count"] = 1
    with pytest.raises(ValueError, match="requires at least two planes"):
        validate_referenced_configuration_document(
            "nodalarc:constellations/earth/leo/earth-leo-walker-delta-176.yaml",
            walker,
        )


# Every shipped session resolves under the production-default runtime-support
# gate, with no per-session opt-outs. If a session is added or its composition
# changes, this table changes with it — silently shipping an unresolvable or
# shrunken session is the failure mode this exists to catch.
SHIPPED_SESSION_SHAPES = {
    "earth-geo-inmarsat.yaml": (8, 16),
    "earth-geo-tdrs.yaml": (10, 24),
    # 1091: the four rules between orbits (leo_to_heo, meo_to_geo, heo_to_geo, geo_to_luna)
    # are visible_candidates, so each holds every pair its endpoints select: 108, 192, 24
    # and 16 pairs.
    "earth-leo-heo-geo-luna-reachability.yaml": (137, 1091),
    "earth-leo-meo-geo-peering.yaml": (87, 608),
    # 80/153: a full Iridium-class 66-satellite shell (continuous
    # mid-latitude coverage), GEO ring, lunar ELFO relays, one Earth QUIC
    # lab and one lunar QUIC lab, each pairing a routed gateway with a
    # host-forwarding endpoint that joins no routing domain.
    # 86/884: the quic sky with the lunar relay replaced by a DTN relay
    # vehicle carrying a uD3TN store-and-forward host on its payload bus,
    # plus one Earth and one lunar DTN endpoint lab beside the QUIC labs.
    # leo_to_geo and geo_to_luna are visible_candidates: 528 pairs (66 LEO by 8 GEO) and 8
    # pairs (8 GEO by the one lunar relay).
    "earth-luna-dtn.yaml": (86, 884),
    # Same sky and counts as earth-luna-dtn; only the relay composition
    # differs (storage-backed custody contact manager).
    "earth-luna-dtn-custody.yaml": (86, 884),
    "earth-luna-quic.yaml": (81, 817),
    # 18/14: three Mars bases, two low relay orbiters, an areostationary relay,
    # an Earth GEO relay and two optical ground stations, each a router
    # with an HDTN host; 9 UHF pairs (3 bases by 3 relays), 2 relay
    # crosslinks, 2 optical ground links and the trunk.
    "earth-mars-hdtn-relay.yaml": (18, 14),
    # 12/11: the Mars side of earth-mars-hdtn-relay with ION hosts in place of
    # HDTN ones: three bases and three relays, each a router with an ION host;
    # 9 UHF pairs and 2 relay crosslinks.
    "mars-ion-relay-network.yaml": (12, 11),
    # 104/898: earth-luna-dtn (86/884) and earth-mars-hdtn-relay (18/14) in one
    # session; the two compositions share no node and no link rule.
    "earth-luna-mars-dtn.yaml": (104, 898),
    # 43/246: four feeder-class bridge sites added (Djibouti, Singapore,
    # Cape Town, Tokyo — authored ranges cover the 780 km shell at the
    # declared mask) and the ISL rule pinned to the 30 physically visible
    # cross-plane pairs — at this shell's density the ground segment
    # carries inter-chain connectivity (BBM bridge gateways hold steady
    # multi-links; MBB's reserve would forbid bridging).
    "earth-leo-polar.yaml": (47, 354),
    # 45/288: the polar sky plus the six counter-rotating seam pairs (plane 5
    # to plane 0, same slot), a range-transition experiment.
    "earth-leo-polar-seam.yaml": (47, 360),
    # 45/258: the seam-crossing phasing of the same shell with only the six
    # two-slot-offset seam pairs, a tracking-limit experiment.
    "earth-leo-polar-seam-tracking.yaml": (47, 330),
    # 51/540: fourteen sites (Denver carries two routers) and 36 satellites; each site
    # router is an access candidate of every satellite.
    "earth-leo-simple.yaml": (51, 540),
    # 2816 = 2464 + 352: 14 site routers by 176 satellites, and the explicit 352-pair
    # ISL grid (the rule moved from nearest_start, a disconnected graph).
    "earth-leo-walker.yaml": (191, 2816),
    "earth-meo-gps.yaml": (31, 120),
}


def test_every_shipped_catalog_session_resolves_to_runtime_truth() -> None:
    paths = sorted(SESSIONS.glob("*.yaml"))
    assert [path.name for path in paths] == sorted(SHIPPED_SESSION_SHAPES)

    for path in paths:
        resolution = load_session_resolution_from_file(path, catalog=shipped_read_view())
        resolved = resolution.resolved
        expected_nodes, expected_candidates = SHIPPED_SESSION_SHAPES[path.name]
        assert len(resolved.nodes) == expected_nodes, path.name
        assert len(resolved.link_candidates) == expected_candidates, path.name

        # Loopback identity: unique per family across the whole session.
        for family in ("ipv4", "ipv6"):
            seen: dict[str, str] = {}
            for node in resolved.nodes:
                if node.interfaces is None:
                    continue
                value = getattr(node.interfaces.lo0, family)
                if value is None:
                    continue
                address = value.split("/")[0]
                assert address not in seen, (
                    f"{path.name}: duplicate lo0 {family} {address} on "
                    f"{seen[address]} and {node.node_id}"
                )
                seen[address] = node.node_id

        sr_domains = [
            domain
            for domain in resolved.routing_domains
            if "segment_routing" in domain.capabilities
        ]
        assert {domain.domain_id for domain in sr_domains} == {
            block.domain_id for block in resolved.sid_blocks
        }
        assert all(
            0 < sid <= 8000
            for indices in resolved.sid_index_by_domain().values()
            for sid in indices.values()
        )
        assert all(
            node.interfaces is not None and node.interfaces.lo0 is not None
            for node in resolved.nodes
            if node.forwarding == "routed"
        )
        assert all(
            node.orbit is not None for node in resolved.nodes if node.placement_frame == "orbit"
        )
        assert all(
            node.surface_position is not None
            for node in resolved.nodes
            if node.placement_frame == "surface"
        )


def test_catalog_resolver_materializes_runtime_domains_and_link_candidates() -> None:
    resolved = resolve_session(
        _load("earth-leo-heo-geo-luna-reachability.yaml"), catalog=shipped_read_view()
    )

    assert {(domain.domain_id, domain.protocol) for domain in resolved.routing_domains} == {
        ("earth_domain", "isis"),
        ("luna_domain", "ospf"),
    }
    assert resolved.link_candidates
    assert all(candidate.node_a != candidate.node_b for candidate in resolved.link_candidates)
    fixed_candidates = [
        candidate
        for candidate in resolved.link_candidates
        if candidate.kind != "access" and candidate.topology_mode != "visible_candidates"
    ]
    assert fixed_candidates
    assert all(all(candidate.home_interfaces) for candidate in fixed_candidates)

    access_candidates = [
        candidate for candidate in resolved.link_candidates if candidate.kind == "access"
    ]
    assert access_candidates
    assert resolved.ground_candidate_satellites_by_gs()
    assert all(candidate.home_interfaces == (None, None) for candidate in access_candidates)


def test_link_classes_follow_resolved_body_relationships() -> None:
    resolved = resolve_session(
        _load("earth-leo-heo-geo-luna-reachability.yaml"), catalog=shipped_read_view()
    )
    rules = {rule.rule_id: rule for rule in resolved.link_rules}
    nodes = {node.node_id: node for node in resolved.nodes}

    assert rules["leo_a_access"].kind == "access"
    for rule_id in ("leo_to_heo", "meo_to_geo", "heo_to_geo"):
        rule = rules[rule_id]
        assert rule.kind == "isl"
        assert rule.endpoints[0].segment_id != rule.endpoints[1].segment_id
        assert {
            nodes[node_id].central_body
            for endpoint in rule.endpoints
            for node_id in endpoint.node_ids
        } == {"earth"}

    inter_body = rules["geo_to_luna"]
    assert inter_body.kind == "inter_body"
    assert {
        nodes[node_id].central_body
        for endpoint in inter_body.endpoints
        for node_id in endpoint.node_ids
    } == {"earth", "luna"}


def test_link_class_rejects_mixed_same_body_and_cross_body_pairs() -> None:
    resolved = resolve_session(
        _load("earth-leo-heo-geo-luna-reachability.yaml"), catalog=shipped_read_view()
    )
    rule = next(rule for rule in resolved.link_rules if rule.rule_id == "geo_to_luna")
    nodes = {node.node_id: node for node in resolved.nodes}
    earth_nodes = tuple(nodes[node_id] for node_id in rule.endpoints[0].node_ids)
    luna_nodes = tuple(nodes[node_id] for node_id in rule.endpoints[1].node_ids)

    with pytest.raises(SessionResolutionError, match="mixes same-body and cross-body"):
        _derive_link_label(
            "mixed_body_rule",
            list(rule.endpoints),
            [earth_nodes, earth_nodes + luna_nodes],
        )


def test_catalog_resolver_preserves_eccentric_orbit_facts() -> None:
    resolved = resolve_session(
        _load("earth-leo-heo-geo-luna-reachability.yaml"), catalog=shipped_read_view()
    )

    heo_nodes = [node for node in resolved.nodes if node.segment_id == "heo_relay"]
    assert heo_nodes
    eccentricities = {round(node.orbit.eccentricity, 3) for node in heo_nodes if node.orbit}
    assert eccentricities == {0.737}


def test_generated_space_nodes_get_deterministic_runtime_loopbacks() -> None:
    resolved = resolve_session(_load(), catalog=shipped_read_view())

    satellites = [node for node in resolved.nodes if node.placement_frame == "orbit"]
    assert satellites
    assert all(node.interfaces is not None for node in satellites)
    # Ground environments take the first loopbacks of their body's block
    # (sorted by node id in the segment-allocation pass), so the first
    # satellites follow the fifteen simple-session ground routers.
    assert [node.interfaces.lo0.ipv4 for node in satellites[:3] if node.interfaces] == [
        "10.0.0.16/32",
        "10.0.0.17/32",
        "10.0.0.18/32",
    ]
    # The session declares no IPv6 loopback, so no node holds one.
    assert all(node.interfaces.lo0.ipv6 is None for node in satellites if node.interfaces)


def test_session_without_routing_gets_one_default_runtime_domain() -> None:
    resolved = resolve_session(_load(), catalog=shipped_read_view())

    assert len(resolved.routing_domains) == 1
    domain = resolved.routing_domains[0]
    assert domain.domain_id == "default_domain"
    assert domain.protocol == "isis"
    assert set(domain.node_ids) == {node.node_id for node in resolved.nodes}


def test_session_without_dispatch_gets_resolved_runtime_dispatch_truth() -> None:
    raw = _load()
    raw.pop("dispatch", None)

    resolved = resolve_session(raw, catalog=shipped_read_view())

    assert resolved.dispatch is not None
    assert resolved.dispatch.latency_authority == "ome"
    assert resolved.dispatch.max_latency_age_ticks == 3


def test_explicit_routing_domains_must_cover_every_node() -> None:
    raw = _load()
    raw["routing"] = {
        "domains": [
            {
                "id": "leo_domain",
                "protocol": "isis",
                "selectors": [{"segment": "leo"}],
            }
        ]
    }

    with pytest.raises(
        SessionResolutionError, match="every routing workload must participate in a routing domain"
    ):
        resolve_session(raw, catalog=shipped_read_view())


def test_a_router_participates_in_every_domain_that_selects_it() -> None:
    raw = _load()
    raw["routing"] = {
        "domains": [
            {
                "id": "orbital",
                "protocol": "isis",
                "selectors": [{"any": [{"segment": "leo"}, {"segment": "ground"}]}],
            },
            {
                "id": "terrestrial",
                "protocol": "ospf",
                "selectors": [{"segment": "ground"}],
            },
        ]
    }

    resolved = resolve_session(raw, catalog=shipped_read_view())

    router = next(node for node in resolved.nodes if node.placement_frame == "surface")
    satellite = next(node for node in resolved.nodes if node.placement_frame == "orbit")
    assert [d.domain_id for d in resolved.routing_domains_for(router.node_id)] == [
        "orbital",
        "terrestrial",
    ]
    assert [d.domain_id for d in resolved.routing_domains_for(satellite.node_id)] == ["orbital"]
    # Each interface belongs to the instances its router shares with the
    # other end; the site LAN has no other participant, so it joins both.
    assert router.interfaces is not None
    lan = tuple(sorted(router.interfaces.ethernet))
    access = tuple(wan.name for wan in router.wan_interfaces)
    assert lan and access
    assert resolved.domain_interfaces(router.node_id) == {
        "orbital": tuple(sorted(access + lan)),
        "terrestrial": lan,
    }
    assert set(resolved.domain_interfaces(satellite.node_id)) == {"orbital"}
    # IS-IS areas are the router's area addresses; OSPF areas belong to its
    # interfaces, each in the router's area.
    areas = resolved.instance_areas_by_node()
    assert areas[router.node_id] == (
        IsisInstanceAreas("orbital", ("49.0001",)),
        OspfInstanceAreas(
            "terrestrial", loopback_area="0.0.0.0", interface_areas=dict.fromkeys(lan, "0.0.0.0")
        ),
    )
    assert areas[satellite.node_id] == (IsisInstanceAreas("orbital", ("49.0001",)),)


def test_a_router_in_more_domains_of_a_protocol_than_its_adapter_renders_is_refused() -> None:
    from nodalarc.runtime_support import FeatureCategory, UnsupportedFeatureError

    raw = _load()
    raw["routing"] = {
        "domains": [
            {
                "id": "all_domain",
                "protocol": "isis",
                "selectors": [{"any": [{"segment": "leo"}, {"segment": "ground"}]}],
            },
            {
                "id": "leo_domain",
                "protocol": "isis",
                "selectors": [{"segment": "leo"}],
            },
        ]
    }

    with pytest.raises(UnsupportedFeatureError) as refused:
        resolve_session(raw, catalog=shipped_read_view())

    [feature] = refused.value.features
    assert feature.category == FeatureCategory.ROUTER_DOMAINS
    assert feature.value == "isis:all_domain,leo_domain"
    assert "participate in isis domains ['all_domain', 'leo_domain']" in feature.message
    assert "workload adapter 'frr' renders 1 isis domain(s) per router" in feature.message


def test_placed_ground_nodes_get_deterministic_allocated_loopbacks(tmp_path: Path) -> None:
    # Loopback authority is the resolver everywhere; a placed ground node
    # always receives a deterministic allocated lo0.
    raw = _load()
    site = load_configuration_yaml(
        (CATALOG / "sites" / "earth" / "us" / "earth-us-hawthorne.yaml").read_text(encoding="utf-8")
    )

    user_root = tmp_path / "user"
    site_path = user_root / "sites" / "earth" / "us" / "earth-us-hawthorne.yaml"
    site_path.parent.mkdir(parents=True)
    site_path.write_text(yaml.safe_dump(site, sort_keys=False), encoding="utf-8")
    site_set_path = user_root / "site-sets" / "broken-site-set.yaml"
    site_set_path.parent.mkdir(parents=True)
    site_set_path.write_text(
        yaml.safe_dump(
            {
                "site_set": {
                    "id": "broken-site-set",
                    "sites": ["user:sites/earth/us/earth-us-hawthorne.yaml"],
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    raw["segments"][1]["placement"]["from_site_set"] = "user:site-sets/broken-site-set.yaml"
    roots = CatalogRoots.from_catalog_root(CATALOG, user_root=user_root)

    resolution = resolve_session(raw, catalog=FilesystemCatalogReadView(roots))
    ground = [
        node
        for node in resolution.nodes
        if node.placement_frame == "surface" and node.namespace == "earth-us-hawthorne"
    ]
    assert ground
    for node in ground:
        assert node.interfaces is not None
        assert node.interfaces.lo0.ipv4 is not None
        # No addressing assignment declares an IPv6 loopback.
        assert node.interfaces.lo0.ipv6 is None

    again = resolve_session(raw, catalog=FilesystemCatalogReadView(roots))
    assert {
        node.node_id: node.interfaces.lo0.ipv4
        for node in resolution.nodes
        if node.interfaces is not None
    } == {
        node.node_id: node.interfaces.lo0.ipv4
        for node in again.nodes
        if node.interfaces is not None
    }


def test_terminal_install_count_drives_derived_unnumbered_wan_interfaces() -> None:
    resolved = resolve_session(
        _load("earth-leo-heo-geo-luna-reachability.yaml"), catalog=shipped_read_view()
    )
    ground = next(node for node in resolved.nodes if node.placement_frame == "surface")
    access = next(block for block in ground.terminal_inventory if block.terminal_id == "access_ka")

    assert access.count == len(ground.wan_interfaces)
    assert {iface.borrows for iface in ground.wan_interfaces} == {"lo0"}
    assert {iface.name for iface in ground.wan_interfaces} == {
        f"term{index}" for index in range(access.count)
    }


def test_segment_apply_originated_prefixes_merge_with_site_node_intent() -> None:
    """The sites state their local networks; the segment adds a default route."""
    raw = _load("earth-leo-heo-geo-luna-reachability.yaml")
    segment = next(item for item in raw["segments"] if item["id"] == "leo_a_ground")
    segment.setdefault("apply", {})["originated_prefixes"] = {"ipv4": ["default"]}
    resolved = resolve_session(raw, catalog=shipped_read_view())

    leo_a_ground = [
        node
        for node in resolved.nodes
        if node.segment_id == "leo_a_ground" and node.originated_prefixes is not None
    ]
    assert leo_a_ground
    for node in leo_a_ground:
        assert "0.0.0.0/0" in node.originated_prefixes.ipv4
        assert any(prefix != "0.0.0.0/0" for prefix in node.originated_prefixes.ipv4)


def test_each_wan_interface_carries_its_own_terminal_rates() -> None:
    """Shaping authority is per terminal and per direction.

    The shipped TDRS session pairs 50/600 Mbit/s relay terminals with ground
    terminals that transmit 600 and receive 50. Each interface keeps its own
    terminal's rates; neither end inherits the other's or a pair minimum.
    """
    resolved = resolve_session(_load("earth-geo-tdrs.yaml"), catalog=shipped_read_view())
    rates = resolved.interface_terminal_rates()

    wan_interfaces = {
        (node.node_id, wan.name) for node in resolved.nodes for wan in node.wan_interfaces
    }
    assert set(rates) == wan_interfaces

    frames = {node.node_id: node.placement_frame for node in resolved.nodes}
    satellite_rates = {value for (node_id, _), value in rates.items() if frames[node_id] == "orbit"}
    ground_rates = {value for (node_id, _), value in rates.items() if frames[node_id] == "surface"}
    assert InterfaceRates(transmit_mbps=50.0, receive_mbps=600.0) in satellite_rates
    assert InterfaceRates(transmit_mbps=600.0, receive_mbps=50.0) in ground_rates


def _simple_with_isis_areas(area_assignment: dict) -> dict:
    raw = _load()
    raw["routing"] = {
        "domains": [
            {
                "id": "orbital",
                "protocol": "isis",
                "selectors": [{"any": [{"segment": "leo"}, {"segment": "ground"}]}],
                "area_assignment": area_assignment,
            }
        ]
    }
    return raw


def test_isis_routers_on_links_between_two_areas_are_area_border_routers() -> None:
    resolved = resolve_session(
        _simple_with_isis_areas(
            {
                "strategy": "explicit",
                "assignments": [
                    {"planes": [0], "area_id": "49.0001"},
                    {"ground_stations": "all", "area_id": "49.0002"},
                ],
            }
        ),
        catalog=shipped_read_view(),
    )

    # Every access link joins a satellite in 49.0001 to a ground router in
    # 49.0002. Denver's second router has no access link and shares its LAN
    # with a router of its own area.
    with_access_links = {
        node_id
        for candidate in resolved.link_candidates
        if candidate.kind == "access"
        for node_id in (candidate.node_a, candidate.node_b)
    }
    borders = resolved.area_border_instances_by_node()
    assert set(borders) == with_access_links
    assert set(borders.values()) == {("orbital",)}
    assert "earth-us-co-denver-gw2" not in borders


def test_one_isis_area_has_no_area_border_routers() -> None:
    resolved = resolve_session(
        _simple_with_isis_areas({"strategy": "flat"}), catalog=shipped_read_view()
    )

    assert resolved.area_border_instances_by_node() == {}


def _interfaces_of_mount(resolved, node_id: str, mount: str) -> set[str]:
    node = resolved.node_by_id(node_id)
    assert node is not None
    return {wan.name for wan in node.wan_interfaces if wan.terminal_id == mount}


def test_a_link_a_static_boundary_crosses_gives_no_interface_a_routing_instance() -> None:
    """The Mars session joins its two IS-IS domains by static routes over the trunk. The
    trunk interface at each end carries that link alone, so it runs no instance, and no
    instance has a link between the two ends."""
    resolved = resolve_session(_load("earth-mars-hdtn-relay.yaml"), catalog=shipped_read_view())
    ends = {(item.node_id, item.export.to) for item in resolved.boundary_imports()}
    assert len(ends) == 2
    for node_id, domain_id in ends:
        trunk = _interfaces_of_mount(resolved, node_id, "trunk")
        assert trunk
        domains = resolved.domain_interfaces(node_id)
        assert set(domains) == {domain_id}
        assert domains[domain_id] and not trunk & set(domains[domain_id])
    trunk_ends = {node_id for node_id, _domain_id in ends}
    for links in resolved.instance_links().values():
        assert not [link for link in links if {link.node_a, link.node_b} == trunk_ends]


def test_a_router_in_two_domains_runs_each_toward_the_routers_that_share_it() -> None:
    """A Moon relay runs Earth's IS-IS toward the GEO relays, the Moon's OSPF toward the ground,
    and both toward the other Moon relay, which is in both domains as well."""
    resolved = resolve_session(
        _load("earth-leo-heo-geo-luna-reachability.yaml"), catalog=shipped_read_view()
    )
    relay = "luna-relay-sat-p00s00"
    domains = {name: set(held) for name, held in resolved.domain_interfaces(relay).items()}
    assert set(domains) == {"earth_domain", "luna_domain"}
    toward_earth = _interfaces_of_mount(resolved, relay, "relay_optical")
    toward_ground = _interfaces_of_mount(resolved, relay, "access_s")
    assert toward_earth and toward_earth <= domains["earth_domain"] - domains["luna_domain"]
    assert toward_ground and toward_ground <= domains["luna_domain"] - domains["earth_domain"]
    assert domains["earth_domain"] & domains["luna_domain"]


def test_an_assigned_interface_reaches_the_peers_of_the_rules_that_draw_on_its_mount() -> None:
    """A GEO relay of earth-luna-dtn carries an access mount and a crosslink mount, each
    drawn on by its own rules. An interface of one mount does not reach the peers of the
    other."""
    resolved = resolve_session(_load("earth-luna-dtn.yaml"), catalog=shipped_read_view())
    geo = "geo-relay-sat-p00s00"
    peers = resolved.wan_interface_peers()
    frames = {node.node_id: node.placement_frame for node in resolved.nodes}

    for name in _interfaces_of_mount(resolved, geo, "access_ka"):
        assert peers[(geo, name)]
        assert {frames[peer] for peer in peers[(geo, name)]} == {"surface"}
    for name in _interfaces_of_mount(resolved, geo, "relay_optical"):
        assert "luna-relay-sat-p00s00" in peers[(geo, name)]
        assert {frames[peer] for peer in peers[(geo, name)]} == {"orbit"}


def test_an_access_interface_no_rule_draws_on_reaches_no_node_and_runs_no_instance() -> None:
    """earth-geo-tdrs installs an access mount on its satellites that no link rule selects.
    No link can come up on its interfaces: they reach no node and belong to no instance."""
    resolved = resolve_session(_load("earth-geo-tdrs.yaml"), catalog=shipped_read_view())
    drawn_on = {
        (node_id, mount)
        for (_rule_id, node_id), mounts in resolved.assigned_rule_mounts().items()
        for mount in mounts
    }
    unused = [
        (node.node_id, wan.name)
        for node in resolved.nodes
        if node.placement_frame == "orbit"
        for wan in node.wan_interfaces
        if node.wan_terminal(wan.name).endpoint_role == "access"
        and (node.node_id, wan.terminal_id) not in drawn_on
    ]
    assert unused
    peers = resolved.wan_interface_peers()
    for node_id, name in unused:
        assert peers[(node_id, name)] == frozenset()
        assert all(name not in names for names in resolved.domain_interfaces(node_id).values())


def test_routers_that_bring_routes_into_an_instance_are_as_boundary_routers() -> None:
    """The routers on the ground bring their body's block into their own instance, and a Moon
    relay passes the Moon's block to Earth and a default to the Moon."""
    resolved = resolve_session(
        _load("earth-leo-heo-geo-luna-reachability.yaml"), catalog=shipped_read_view()
    )
    own = {"earth": ("earth_domain",), "luna": ("luna_domain",)}
    assert resolved.as_boundary_instances_by_node() == {
        node.node_id: own[node.body]
        if node.placement_frame == "surface"
        else ("earth_domain", "luna_domain")
        for node in resolved.nodes
        if node.placement_frame == "surface" or node.segment_id == "luna_relay"
    }


def test_each_body_has_one_address_block_and_each_network_on_it_a_part_of_it() -> None:
    """The three-body session: loopbacks, site networks and spacecraft buses alike. The Earth and
    the deep-space network share Earth, so each is one route, inside Earth's."""
    resolved = resolve_session(_load("earth-luna-mars-dtn.yaml"), catalog=shipped_read_view())
    blocks = {
        "earth": ipaddress.ip_network("10.0.0.0/12"),
        "luna": ipaddress.ip_network("10.16.0.0/12"),
        "mars": ipaddress.ip_network("10.32.0.0/12"),
    }
    assert {node.body for node in resolved.nodes} == set(blocks)
    for node in resolved.nodes:
        assert node.interfaces is not None
        for address in (node.interfaces.lo0, *node.interfaces.ethernet.values()):
            assert ipaddress.ip_interface(address.ipv4).ip in blocks[node.body], node.node_id
    assert resolved.domain_block("mars_domain", beside="deep_space_domain")["ipv4"] == (
        "10.32.0.0/12",
    )
    # The Moon relay is in the Moon's network and in Earth's, and draws from the Moon's.
    assert resolved.domain_block("deep_space_domain", beside="earth_domain")["ipv4"] == (
        "10.0.0.0/13",
    )
    assert resolved.domain_block("earth_domain", beside="luna_domain")["ipv4"] == ("10.8.0.0/13",)
    assert resolved.domain_block("luna_domain", beside="earth_domain")["ipv4"] == ("10.16.0.0/12",)
    router_of = {
        member.node_id: segment.members[0].node_id
        for segment in resolved.ethernet_segments
        for member in segment.members
    }
    part = {
        node_id: ipaddress.ip_network(block)
        for name, block in (("deep_space_domain", "10.0.0.0/13"), ("earth_domain", "10.8.0.0/13"))
        for node_id in next(d.node_ids for d in resolved.routing_domains if d.domain_id == name)
    }
    for node in resolved.nodes:
        if node.body == "earth":
            assert node.interfaces is not None
            own = part[node.node_id if node.node_id in part else router_of[node.node_id]]
            for address in (node.interfaces.lo0, *node.interfaces.ethernet.values()):
                assert ipaddress.ip_interface(address.ipv4).ip in own, node.node_id


@pytest.mark.parametrize("path", sorted(SESSIONS.glob("*.yaml")), ids=lambda path: path.stem)
def test_no_router_drops_a_network_that_another_router_is_on(path: Path) -> None:
    """A router announces its body's block and drops what matches nothing more specific. A block
    that two domains share is announced in pieces, and a drop route for a piece that is one
    station's own network would take that station's traffic."""
    resolved = resolve_session(_load(path.name), catalog=shipped_read_view())
    real = {segment.ipv4_subnet for segment in resolved.ethernet_segments}
    real |= {segment.ipv6_subnet for segment in resolved.ethernet_segments}
    for node in resolved.nodes:
        assert node.interfaces is not None
        real |= {node.interfaces.lo0.ipv4, node.interfaces.lo0.ipv6}
    for node_id, exchange in resolved.router_exchanges().items():
        dropped = {
            route.prefix
            for route in exchange.held
            if route.interface is None and route.through is None
        }
        assert not dropped & real, node_id


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            lambda routing: routing["domains"][0]["selectors"][0]["any"].remove(
                {"segment": "luna_relay"}
            ),
            "no router belongs to both 'earth_domain' and 'luna_domain'",
        ),
        (
            lambda routing: routing["domains"][1].update(protocol="static", area_assignment=None),
            "runs static, which carries no routes",
        ),
        (
            lambda routing: routing["domains"][0]["selectors"][0]["any"].append(
                {"segment": "luna_ground"}
            ),
            "every router of 'luna_domain' also belongs to 'earth_domain'",
        ),
    ],
    ids=["no shared router", "a domain without a protocol", "nothing of its own"],
)
def test_domains_that_cannot_meet_at_a_router_are_refused(change, message) -> None:
    raw = _load("earth-luna-quic.yaml")
    change(raw["routing"])
    with pytest.raises(SessionResolutionError, match=message):
        resolve_session(raw, catalog=shipped_read_view())


def test_node_roles_follow_forwarding_and_participation() -> None:
    resolved = resolve_session(_load("earth-luna-quic.yaml"), catalog=shipped_read_view())

    roles = resolved.node_roles()
    participants = {node_id for domain in resolved.routing_domains for node_id in domain.node_ids}
    for node in resolved.nodes:
        if node.forwarding == "host":
            assert roles[node.node_id] == "host"
        else:
            assert node.node_id in participants
            assert roles[node.node_id] == "router"
    assert "host" in roles.values()
