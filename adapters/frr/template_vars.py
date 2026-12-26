# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""FRR template inputs for one router of a resolved session.

Router-wide facts (identity, loopbacks, interface addresses, static routes,
BFD profiles, LDP interfaces) sit at the top level. Everything a routing
domain decides (its protocol instance, area, timers, capabilities,
interfaces, origination and redistribution) sits in one entry per domain
the router participates in; the resolved session assigns each interface to
its domains.
"""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING, Any

from nodalarc.model_validation import ADDRESS_FAMILIES
from nodalarc.models.resolved_session import (
    IsisInstanceAreas,
    OspfInstanceAreas,
    RouterExchange,
)
from nodalarc.workloads.adapter import AdapterRenderRefusal

from adapters.frr.stack import LOG_FILE, SRLB
from adapters.frr.support import FRR_MAXIMUM_IGP_METRIC, FRR_REFERENCE_BANDWIDTH_MBPS, FRR_SRGB

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nodalarc.bgp_peering import BgpSpeaker
    from nodalarc.model_validation import AddressFamily
    from nodalarc.models.resolved_session import (
        InstanceAreas,
        ResolvedNode,
        ResolvedRoutingDomain,
        ResolvedSession,
    )
    from nodalarc.workloads.adapter import SessionContext

_MINIMUM_IGP_METRIC = 1
# IGP metric of an access (ground) link.
_ACCESS_LINK_METRIC = 10
# IGP metric of an Ethernet segment interface.
_SEGMENT_METRIC = 10
# FRR's name for the routes of a protocol where it differs from the domain's: OSPFv3 carries an
# OSPF domain's IPv6 routes.
_REDISTRIBUTED_AS = {("ospf", "ipv6"): "ospf6"}
# How long bgpd waits for a neighbor to answer before it starts over. It gives up the attempt it is
# making when this runs out, so the wait has to outlast a round trip to the farthest neighbor. Two
# border routers of one network can be half a constellation apart: 2.7 s was measured around a ring
# of 24 satellites at 20,000 km, and with a wait of 1 s they never connected.
_BGP_CONNECT_RETRY_S = 10
# Metric of an originated default route.
_DEFAULT_ROUTE_METRIC = 100
# Share of a terminal's transmit rate advertised as reservable, and as
# unreserved at every priority, in MPLS-TE link parameters.
_TE_RESERVABLE_FRACTION = 0.98


def build_template_vars_from_resolved(
    context: SessionContext,
    node: ResolvedNode,
    *,
    domains: tuple[ResolvedRoutingDomain, ...],
    sid_by_domain: Mapping[str, Mapping[str, int]],
) -> dict[str, Any]:
    """Build one router's FRR template inputs from the resolved runtime view.

    Whole-session maps come from ``context``, derived once for every node of
    the preparation.
    """
    resolved = context.resolved
    if node.interfaces is None:
        raise AdapterRenderRefusal(f"resolved node {node.node_id!r} has no interface addresses")
    interfaces_by_domain = context.domain_interfaces(node.node_id)
    areas_by_domain = {
        areas.domain_id: areas for areas in context.instance_areas_by_node.get(node.node_id, ())
    }
    links = _wan_links(context, node)
    segments = _segment_facts(node)
    te_interfaces = {
        name
        for domain in domains
        if "traffic_engineering" in domain.capabilities
        for name in interfaces_by_domain[domain.domain_id]
    }
    exchange = context.router_exchanges.get(node.node_id, RouterExchange())
    protocol_of = {domain.domain_id: domain.protocol for domain in domains}
    speaker = context.bgp_speakers.get(node.node_id)
    result: dict[str, Any] = {
        "hostname": node.node_id,
        "log_file": LOG_FILE,
        "system_id": _isis_system_id(resolved, node),
        # The families the session gives the node, in grammar order. A family
        # the node does not carry is neither addressed, enabled nor routed.
        "address_families": tuple(
            family for family in ADDRESS_FAMILIES if family in node.address_families
        ),
        "ipv4_loopback": _ip_from_interface(node.interfaces.lo0.ipv4, field="lo0.ipv4"),
        # An IPv6 loopback exists only where the session declares one.
        "ipv6_loopback": (
            _ip_from_interface(node.interfaces.lo0.ipv6, field="lo0.ipv6")
            if node.interfaces.lo0.ipv6 is not None
            else None
        ),
        "srgb_start": FRR_SRGB[0],
        "srgb_end": FRR_SRGB[1],
        "srlb_start": SRLB[0],
        "srlb_end": SRLB[1],
        "wan_interfaces": [
            {
                "name": name,
                "te": _te_link_params(node, name) if name in te_interfaces else None,
            }
            for name in links
        ],
        "segment_interfaces": [
            {"name": name, "addresses": segment["addresses"]} for name, segment in segments.items()
        ],
        # The routes the router holds for the session's boundaries. FRR takes an interface, an
        # address or Null0 in one place, and Null0 is its discard.
        "held_routes": [
            {
                "prefix": route.prefix,
                "via": route.interface or route.through or "Null0",
                "family": route.family,
            }
            for route in exchange.held
        ],
        "route_filters": [
            {"name": _filter_name(into, family), "family": family, "prefixes": prefixes}
            for (into, family), prefixes in exchange.announces.items()
            if protocol_of[into] in FRR_MAXIMUM_IGP_METRIC
        ],
        "bgp": _bgp_facts(speaker) if speaker is not None else None,
        "default_route_families": _default_route_families(node),
        "bfd_profiles": [
            {
                "name": domain.domain_id,
                "detect_multiplier": domain.timers.bfd.detect_multiplier,
                "rx_interval": domain.timers.bfd.rx_interval_ms,
                "tx_interval": domain.timers.bfd.tx_interval_ms,
            }
            for domain in domains
            if domain.timers.bfd.enabled
        ],
        "ldp_interfaces": sorted(
            {
                name
                for domain in domains
                if "mpls" in domain.capabilities and "segment_routing" not in domain.capabilities
                for name in interfaces_by_domain[domain.domain_id]
                if name in links
            }
        ),
        "domains": [
            _domain_facts(
                resolved,
                node,
                domain,
                areas=areas_by_domain.get(domain.domain_id),
                interfaces=interfaces_by_domain[domain.domain_id],
                links=links,
                segments=segments,
                exchange=exchange,
                sid_by_domain=sid_by_domain,
                isis_level=isis_level(context, domain.domain_id),
            )
            for domain in domains
        ],
    }
    return result


def isis_level(context: SessionContext, domain_id: str) -> str:
    """The IS-IS levels the routers of a domain run: both, or Level 2 alone when some of them pass
    the domain's networks on to BGP.

    When a network that isisd knows in both levels goes away in both, isisd does not tell zebra
    (FRRouting pull request 25069). The kernel drops the route with its link, but zebra still hands
    it to BGP, and a border router that has lost its domain would keep announcing it. In one level
    there is no second copy. A domain split into areas needs both, so FRR_SUPPORT refuses BGP
    beside areas.
    """
    by_bgp = any(speaker.domain_id == domain_id for speaker in context.bgp_speakers.values())
    return "level-2-only" if by_bgp else "level-1-2"


def _domain_facts(
    resolved: ResolvedSession,
    node: ResolvedNode,
    domain: ResolvedRoutingDomain,
    *,
    areas: InstanceAreas | None,
    interfaces: tuple[str, ...],
    links: dict[str, dict[str, Any]],
    segments: dict[str, dict[str, Any]],
    exchange: RouterExchange,
    sid_by_domain: Mapping[str, Mapping[str, int]],
    isis_level: str,
) -> dict[str, Any]:
    """One instance's part of the router: its instance and its interfaces.

    A fixed link in the instance runs the IGP at a metric from its own
    terminal's transmit rate; an access link at the access metric. Every
    area comes from the resolved session: an IS-IS router's area addresses,
    and the area of each OSPF interface and of the loopback. A segment joins
    the IGP in each family whose prefix the router originates, actively
    where another participant of the instance shares the segment and
    passively otherwise. The router originates its prefixes and default
    routes into every instance it participates in. For the session's routing
    boundaries it redistributes into an instance exactly the prefixes it
    announces there, and a default route while it holds one.
    """
    is_igp = domain.protocol in FRR_MAXIMUM_IGP_METRIC
    isis_areas = areas if isinstance(areas, IsisInstanceAreas) else None
    ospf_areas = areas if isinstance(areas, OspfInstanceAreas) else None
    if is_igp and areas is None:
        raise AdapterRenderRefusal(
            f"router {node.node_id!r} has no resolved areas in {domain.protocol} instance "
            f"{domain.domain_id!r}"
        )
    bfd_enabled = domain.timers.bfd.enabled
    sr_enabled = "segment_routing" in domain.capabilities
    node_sid_index = None
    if sr_enabled:
        domain_sids = sid_by_domain.get(domain.domain_id)
        node_sid_index = None if domain_sids is None else domain_sids.get(node.node_id)
        if node_sid_index is None:
            raise AdapterRenderRefusal(
                f"segment routing domain {domain.domain_id!r} has no resolved SID index "
                f"for {node.node_id!r}"
            )
    facts: dict[str, Any] = {
        "domain_id": domain.domain_id,
        "protocol": domain.protocol,
        "area_addresses": isis_areas.area_addresses if isis_areas is not None else (),
        "isis_level": isis_level,
        "loopback_area": ospf_areas.loopback_area if ospf_areas is not None else None,
        "bfd_profile": domain.domain_id if bfd_enabled else None,
        "sr_enabled": sr_enabled,
        "te_enabled": "traffic_engineering" in domain.capabilities,
        "node_sid_index": node_sid_index,
        "default_route_metric": _DEFAULT_ROUTE_METRIC,
        "redistribute": [
            {
                "family": family,
                "protocol": _REDISTRIBUTED_AS.get((source, family), source),
                "filter": _filter_name(into, family),
            }
            for (into, family), sources in exchange.sources.items()
            if into == domain.domain_id
            for source in sources
        ],
        "passed_default_families": tuple(
            family for into, family in exchange.defaults if into == domain.domain_id
        ),
        **_timer_template_facts(domain),
    }
    wan: list[dict[str, Any]] = []
    for name in interfaces:
        link = links.get(name)
        if link is None:
            continue
        entry: dict[str, Any] = {
            "name": name,
            "bfd": bfd_enabled,
            # IPv6 runs on an interface that reaches a peer carrying it.
            "ipv6": "ipv6" in node.address_families and link["reaches_ipv6"],
        }
        if is_igp:
            entry["metric"] = (
                _ACCESS_LINK_METRIC if link["access"] else _igp_metric(node, name, domain.protocol)
            )
        if ospf_areas is not None:
            entry["ospf_area"] = ospf_areas.interface_areas[name]
        wan.append(entry)
    facts["interfaces"] = wan
    facts["segments"] = [
        {
            "name": name,
            "ospf_area": ospf_areas.interface_areas[name] if ospf_areas is not None else None,
            "metric": _SEGMENT_METRIC,
            "igp_families": segments[name]["igp_families"],
            "igp_active": _segment_has_participant(resolved, node, domain, name),
            "bfd": bfd_enabled
            and bool(segments[name]["igp_families"])
            and _segment_has_participant(resolved, node, domain, name),
        }
        for name in interfaces
        if name in segments
    ]
    return facts


def _igp_metric(node: ResolvedNode, interface: str, protocol: str) -> int:
    """The IGP metric of a WAN interface that is no access interface, from its own
    terminal's transmit rate.

    A metric above what the protocol accepts is refused rather than clipped.
    """
    transmit = node.wan_terminal(interface).transmit_mbps
    metric = max(_MINIMUM_IGP_METRIC, int(FRR_REFERENCE_BANDWIDTH_MBPS / transmit))
    maximum = FRR_MAXIMUM_IGP_METRIC[protocol]
    if metric > maximum:
        raise AdapterRenderRefusal(
            f"node {node.node_id!r} interface {interface!r} transmits {transmit} Mb/s, "
            f"so its {protocol} metric {metric} exceeds the protocol maximum {maximum}"
        )
    return metric


def _te_link_params(node: ResolvedNode, interface: str) -> dict[str, str]:
    """MPLS-TE bandwidth for one WAN interface, from its own terminal.

    Maximum bandwidth is the terminal's transmit rate. FRR takes bytes per
    second.
    """
    transmit_mbps = node.wan_terminal(interface).transmit_mbps
    max_bw = transmit_mbps * 1_000_000 / 8
    return {
        "max_bw": f"{max_bw:g}",
        "reservable_bw": f"{max_bw * _TE_RESERVABLE_FRACTION:g}",
    }


def _wan_links(context: SessionContext, node: ResolvedNode) -> dict[str, dict[str, Any]]:
    """Every WAN interface the node's FRR configuration names, once each.

    Every interface that can carry a link, in WAN order. ``reaches_ipv6`` marks an
    interface some possible peer of which carries IPv6. ``access`` marks an
    interface of an access mount, which takes the access link metric. Every
    other interface takes its metric from its own terminal's transmit rate.
    Rejected alternative: the access metric for every interface whose peer OME
    chooses, which gave a crosslink a different metric when its rule changed mode.
    """
    carries_ipv6 = {
        other.node_id for other in context.nodes_by_id.values() if "ipv6" in other.address_families
    }
    peers = context.wan_interface_peers
    return {
        name: {
            "access": node.wan_terminal(name).endpoint_role == "access",
            "reaches_ipv6": bool(peers.get((node.node_id, name), frozenset()) & carries_ipv6),
        }
        for name in (wan.name for wan in node.wan_interfaces)
        if (node.node_id, name) in peers
    }


def _segment_has_participant(
    resolved: ResolvedSession,
    node: ResolvedNode,
    domain: ResolvedRoutingDomain,
    interface: str,
) -> bool:
    """Whether another participant of ``domain`` shares this interface's segment."""
    for segment in resolved.ethernet_segments:
        if not any(
            member.node_id == node.node_id and member.interface == interface
            for member in segment.members
        ):
            continue
        return any(
            member.node_id != node.node_id and member.node_id in domain.node_ids
            for member in segment.members
        )
    return False


def _timer_template_facts(domain: ResolvedRoutingDomain) -> dict[str, Any]:
    """Map resolved per-domain timers onto the protocol's FRR vocabulary.

    The resolver always populates ``timers`` with effective values, so every
    emitted fact is concrete — templates carry no timer fallbacks.
    """
    timers = domain.timers
    facts: dict[str, Any] = {
        "bfd_detect_multiplier": timers.bfd.detect_multiplier,
        "bfd_rx_interval": timers.bfd.rx_interval_ms,
        "bfd_tx_interval": timers.bfd.tx_interval_ms,
    }
    if domain.protocol == "isis":
        facts.update(
            {
                "isis_hello_interval": timers.hello_interval_s,
                "isis_hello_multiplier": max(
                    2, -(-timers.hold_interval_s // timers.hello_interval_s)
                ),
                "spf_init_delay": timers.spf.init_delay_ms,
                "spf_short_delay": timers.spf.short_delay_ms,
                "spf_long_delay": timers.spf.long_delay_ms,
                "spf_holddown": timers.spf.holddown_ms,
                "spf_time_to_learn": timers.spf.time_to_learn_ms,
            }
        )
    elif domain.protocol == "ospf":
        facts.update(
            {
                "ospf_hello_interval": timers.hello_interval_s,
                "ospf_dead_interval": timers.hold_interval_s,
                "ospf_spf_delay": timers.spf.init_delay_ms,
                "ospf_spf_initial_hold": timers.spf.short_delay_ms,
                "ospf_spf_max_hold": timers.spf.long_delay_ms,
            }
        )
    return facts


def _isis_system_id(resolved: ResolvedSession, node: ResolvedNode) -> str:
    """Globally-unique IS-IS system ID from the resolver-owned node index.

    Plane/slot restart at zero per segment, so they are never identity. The
    resolution-order node index is unique across the whole session; templates
    consume the formatted value verbatim and derive nothing.

    The id space starts at one, not zero: the all-zero system id is reserved
    in IS-IS, and FRR floods an LSP from such a router while remote SPF never
    installs its prefixes, leaving the node reachable only by direct
    neighbors.
    """
    value = resolved.node_index_by_node_id()[node.node_id] + 1
    return f"0000.{(value >> 16) & 0xFFFF:04x}.{value & 0xFFFF:04x}"


def _filter_name(domain_id: str, family: AddressFamily) -> str:
    """The prefix list and route map that say what this router brings into an instance."""
    return _in_family(f"into-{domain_id}", family)


def _in_family(name: str, family: AddressFamily) -> str:
    """The name of a filter in one address family: FRR's IPv4 and IPv6 filters are separate."""
    return name if family == "ipv4" else f"{name}-{family}"


def _bgp_facts(speaker: BgpSpeaker) -> dict[str, Any]:
    """A border router's BGP sessions, and per address family what it announces and accepts."""
    sessions = [
        {
            "name": neighbor.interface or neighbor.address,
            "interface": neighbor.interface is not None,
            "as_number": neighbor.as_number,
            "inside": neighbor.as_number == speaker.as_number,
            "keepalive_s": neighbor.timers.hello_interval_s,
            "hold_s": neighbor.timers.hold_interval_s,
        }
        for neighbor in speaker.neighbors
    ]
    families = []
    for family in ADDRESS_FAMILIES:
        if not any(family in neighbor.families for neighbor in speaker.neighbors):
            continue
        families.append(
            {
                "family": family,
                "next_hop_filter": _in_family("bgp-next-hop", family),
                # In a domain without IS-IS or OSPF no route leads to another router of it. The
                # static routes it has are discards.
                "next_hop_sources": (
                    *(
                        (_REDISTRIBUTED_AS.get((speaker.protocol, family), speaker.protocol),)
                        if speaker.protocol in FRR_MAXIMUM_IGP_METRIC
                        else ()
                    ),
                    "connected",
                ),
                "evidence": speaker.evidence[family],
                "evidence_filter": _in_family("has-own-network", family),
                "aggregates": speaker.aggregates[family],
                "originates": [
                    {
                        "source": _REDISTRIBUTED_AS.get((source, family), source),
                        "filter": _in_family(f"announce-{source}", family),
                        "prefixes": prefixes,
                    }
                    for source, prefixes in _brought_into_bgp(speaker, family).items()
                ],
                "accept_filter": _in_family("accept", family),
                "senders": [
                    {
                        "domain_id": domain_id,
                        "filter": _in_family(f"from-{domain_id}", family),
                        "prefixes": heard[family],
                    }
                    for domain_id, heard in speaker.accepts.items()
                    if heard.get(family)
                ],
                "sessions": [
                    {
                        **session,
                        "filter": _in_family(f"to-{session['name']}", family),
                        "prefixes": neighbor.announces.get(family, ()),
                        "default": family in neighbor.defaults,
                    }
                    for session, neighbor in zip(sessions, speaker.neighbors, strict=True)
                    if family in neighbor.families
                ],
            }
        )
    return {
        "as_number": speaker.as_number,
        "connect_retry_s": _BGP_CONNECT_RETRY_S,
        "sessions": sessions,
        "senders": [
            {"domain_id": domain_id, "as_number": speaker.as_numbers[domain_id]}
            for domain_id in speaker.accepts
        ],
        "families": families,
    }


def _brought_into_bgp(speaker: BgpSpeaker, family: AddressFamily) -> dict[str, list[str]]:
    """The prefix-list entries of what a border router brings into BGP, by where it holds it from.
    bgpd puts an aggregate together from the networks inside it that it knows itself."""
    longest = 32 if family == "ipv4" else 128
    entries: dict[str, list[str]] = {
        speaker.protocol: [f"{prefix} le {longest}" for prefix in speaker.aggregates[family]]
    }
    for source, networks in speaker.originates.items():
        entries.setdefault(source, []).extend(networks[family])
    return {source: prefixes for source, prefixes in entries.items() if prefixes}


def _segment_facts(node: ResolvedNode) -> dict[str, dict[str, Any]]:
    """The router's Ethernet segment interfaces: addresses and IGP families.

    A segment joins the IGP in each family whose allocated prefix the node
    originates. An originated prefix that no segment of the node carries is
    refused: FRR renders connected segment prefixes and default routes.
    """
    if node.interfaces is None or not node.interfaces.ethernet:
        return {}
    originated: dict[str, set[str]] = {family: set() for family in ADDRESS_FAMILIES}
    if node.originated_prefixes is not None:
        for family in ADDRESS_FAMILIES:
            for prefix in getattr(node.originated_prefixes, family) or ():
                network = ipaddress.ip_network(prefix, strict=False)
                if network.prefixlen != 0:
                    originated[family].add(str(network))
    facts: dict[str, dict[str, Any]] = {}
    covered: set[tuple[str, str]] = set()
    for name, segment in sorted(node.interfaces.ethernet.items()):
        addresses: list[dict[str, str]] = []
        igp_families: list[str] = []
        for family in ADDRESS_FAMILIES:
            value = getattr(segment, family)
            if value is None:
                continue
            addresses.append({"family": family, "address": value})
            network = str(ipaddress.ip_interface(value).network)
            if network in originated[family]:
                igp_families.append(family)
                covered.add((family, network))
        facts[name] = {"addresses": addresses, "igp_families": tuple(igp_families)}
    uncovered = sorted(
        network
        for family, networks in originated.items()
        for network in networks
        if (family, network) not in covered
    )
    if uncovered:
        raise AdapterRenderRefusal(
            f"node {node.node_id!r} originates non-connected prefix(es) {uncovered}; "
            "FRR rendering supports connected segment prefixes and default routes"
        )
    return facts


def _default_route_families(node: ResolvedNode) -> tuple[str, ...]:
    """The families in which the node originates a default route."""
    if node.originated_prefixes is None:
        return ()
    return tuple(
        family
        for family in ADDRESS_FAMILIES
        if any(
            ipaddress.ip_network(prefix, strict=False).prefixlen == 0
            for prefix in getattr(node.originated_prefixes, family) or ()
        )
    )


def _ip_from_interface(value: str | None, *, field: str) -> str:
    if value is None:
        raise AdapterRenderRefusal(f"required interface address is missing: {field}")
    return str(ipaddress.ip_interface(value).ip)
