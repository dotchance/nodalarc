# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""BGP between routing domains: what its border routers have to agree on.

A session says which networks exchange routes and what each announces. The resolved session holds
where their routers meet. From these this module derives what two routers need to know to do it by
BGP, whatever makes they are: autonomous system numbers, who is whose neighbor, and what each
announces and accepts. A router adapter renders it as its own router's configuration. Nothing here
changes a node, a link or an address.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from ipaddress import ip_interface, ip_network
from typing import Literal

from nodalarc.address_blocks import DEFAULT_ROUTE, holds
from nodalarc.model_validation import ADDRESS_FAMILIES, AddressFamily
from nodalarc.models.resolved_session import (
    BoundaryPlace,
    ResolvedNode,
    ResolvedSession,
    loopback_address,
)
from nodalarc.models.segment_session import (
    AggregateOf,
    ExportRule,
    RoutingProtocol,
    RoutingTimers,
)

# The private 16-bit autonomous system numbers (RFC 6996).
_AS_NUMBERS = range(64512, 65535)
# Between border routers of one network. The network's own protocol says at once when one of them is
# out of reach, so these sessions need no fast timers, which every pair of routers would pay for.
_INSIDE_TIMERS = RoutingTimers(hello_interval_s=10, hold_interval_s=30)

# Where a router holds a route from: a routing protocol, or its own interface.
type RouteSource = RoutingProtocol | Literal["connected"]
type _Networks = Mapping[AddressFamily, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class BgpNeighbor:
    """One BGP session of a border router.

    It is with the router at ``address``, or with whichever router is at the far end of
    ``interface``: a link that OME moves finds its new neighbor there. ``as_number`` is the
    neighbor's, and equals the router's own inside its network. It is None on an interface, whose
    far end can belong to one network now and to another later.

    ``announces`` holds what the router announces there as it has it, a default route it learned
    from another network included. ``defaults`` holds the families in which it announces a default
    route of its own network. Both are empty inside the network, where a router passes on
    everything it has learned from other networks. What is the network's own every border router
    knows by itself.
    """

    timers: RoutingTimers
    families: tuple[AddressFamily, ...]
    address: str | None = None
    interface: str | None = None
    as_number: int | None = None
    announces: _Networks = field(default_factory=dict)
    defaults: tuple[AddressFamily, ...] = ()


@dataclass(frozen=True, slots=True)
class BgpSpeaker:
    """What a border router needs to exchange routes with other networks by BGP.

    ``domain_id`` is the network it speaks for and ``protocol`` the one that network runs inside.
    The router announces the network's block, or a part of it that an export writes out, while it
    holds a network in it from ``protocol``: ``aggregates`` are the prefixes it puts together from
    longer ones. A router that has lost its
    network then stops announcing it, and one that still reaches a single other router of it does
    not. A default route goes out while it holds one of ``evidence``: the prefixes of the block it
    has only while it has its network. ``originates`` holds the networks it announces as they are,
    by where it holds them from. ``accepts`` holds what each other network's exports let it hear,
    by that network's domain, whose number ``as_numbers`` states.
    """

    domain_id: str
    as_number: int
    protocol: RoutingProtocol
    neighbors: tuple[BgpNeighbor, ...]
    aggregates: _Networks
    evidence: _Networks
    originates: Mapping[RouteSource, _Networks]
    accepts: Mapping[str, _Networks]
    as_numbers: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class BgpSessionEnd:
    """One router's end of a session with another network: at its ``interface`` of a link, or
    toward the router ``peer_id`` on the Ethernet segment ``segment`` they share."""

    node_id: str
    interface: str | None = None
    peer_id: str | None = None
    segment: tuple[str, str] | None = None


def as_numbers(resolved: ResolvedSession) -> dict[str, int]:
    """The autonomous system number of each routing domain: private numbers in name order."""
    names = sorted(domain.domain_id for domain in resolved.routing_domains)
    if len(names) > len(_AS_NUMBERS):
        raise ValueError(
            f"the session has {len(names)} routing domains and BGP {len(_AS_NUMBERS)} private "
            "autonomous system numbers"
        )
    return dict(zip(names, _AS_NUMBERS, strict=False))


def networks_spoken_for(resolved: ResolvedSession) -> dict[str, frozenset[str]]:
    """The networks each border router speaks BGP for. A router has one autonomous system number,
    so the resolver refuses a session that gives a router two networks."""
    networks: dict[str, set[str]] = {}
    for place in _bgp_places(resolved):
        for node_id, domain_id in zip(place.node_ids, place.domain_ids, strict=True):
            networks.setdefault(node_id, set()).add(domain_id)
    return {node_id: frozenset(domain_ids) for node_id, domain_ids in networks.items()}


def session_ends(resolved: ResolvedSession) -> dict[BgpSessionEnd, frozenset[int]]:
    """Every session end between two networks, with the positions of the boundaries it serves.

    Two border routers that share an Ethernet segment are neighbors by their addresses there. Over
    a link the neighbor is the interface: which router is at the far end can change, and with it
    the network, so one end can serve several boundaries. The resolver refuses boundaries that
    state different timers for one end.
    """
    carried = resolved.candidate_interfaces()
    ends: dict[BgpSessionEnd, set[int]] = {}
    for place in _bgp_places(resolved):
        pair = place.node_ids
        for node_id, peer_id in (pair, pair[::-1]):
            if place.segment is not None:
                own = [BgpSessionEnd(node_id, peer_id=peer_id, segment=place.segment)]
            else:
                link = pair if pair in carried else pair[::-1]
                names = carried[link][link.index(node_id)]
                own = [BgpSessionEnd(node_id, interface=name) for name in names]
            for end in own:
                ends.setdefault(end, set()).add(place.boundary)
    return {end: frozenset(boundaries) for end, boundaries in ends.items()}


def bgp_speakers(resolved: ResolvedSession) -> dict[str, BgpSpeaker]:
    """The BGP sessions and filters of every router where two networks meet by BGP.

    A router announces at an interface what any network it can reach there may hear, and each
    router keeps of what it hears only what the sender's exports allow.

    The border routers of one network are also neighbors of each other. They then agree on the best
    way out, only the routers that have it bring it into the network, and what one learns keeps the
    path it came by when another passes it on. Rejected alternative: leaving it to the network's
    own routing protocol, which forgets that path, so that two networks can each send a packet to
    the other.
    """
    spoken_for = networks_spoken_for(resolved)
    if not spoken_for:
        return {}
    facts = _Facts(
        resolved=resolved,
        nodes={node.node_id: node for node in resolved.nodes},
        network_of={node_id: next(iter(names)) for node_id, names in sorted(spoken_for.items())},
        numbers=as_numbers(resolved),
        exports=resolved.exports(),
        announced=resolved.announcements(),
        protocols={domain.domain_id: domain.protocol for domain in resolved.routing_domains},
        blocks={
            name: resolved.domain_networks_in_block(name, beside=None)
            for name in {name for names in spoken_for.values() for name in names}
        },
        brought=resolved.brought_in(),
    )
    outside: dict[str, list[BgpNeighbor]] = {node_id: [] for node_id in facts.network_of}
    for end, boundaries in session_ends(resolved).items():
        outside[end.node_id] += facts.outside(end, boundaries)
    return {
        node_id: BgpSpeaker(
            domain_id=network,
            as_number=facts.numbers[network],
            protocol=facts.protocols[network],
            neighbors=(*outside[node_id], *facts.inside(node_id)),
            aggregates=facts.aggregates(node_id),
            evidence=facts.evidence(node_id),
            originates=facts.originates(node_id),
            accepts=facts.accepts(node_id),
            as_numbers=facts.numbers,
        )
        for node_id, network in facts.network_of.items()
    }


def _bgp_places(resolved: ResolvedSession) -> tuple[BoundaryPlace, ...]:
    return tuple(
        place
        for place in resolved.boundary_places
        if resolved.boundary(place.boundary).protocol == "bgp"
    )


def _is_default(prefix: str) -> bool:
    return prefix in DEFAULT_ROUTE.values()


def _loopback(node: ResolvedNode, family: AddressFamily) -> str | None:
    return loopback_address(node, family) if family in node.address_families else None


@dataclass(frozen=True, slots=True)
class _Facts:
    """What every speaker of one session is derived from, worked out once."""

    resolved: ResolvedSession
    nodes: Mapping[str, ResolvedNode]
    network_of: Mapping[str, str]
    numbers: Mapping[str, int]
    exports: Mapping[tuple[int, int], ExportRule]
    announced: Mapping[tuple[int, int], _Networks]
    protocols: Mapping[str, RoutingProtocol]
    # Each prefix of a network's address block, with the network's own networks in it.
    blocks: Mapping[str, Mapping[AddressFamily, Mapping[str, tuple[str, ...]]]]
    # What each router brings into a network at its own boundaries, and the protocols it has it by.
    brought: Mapping[tuple[str, str, AddressFamily], Mapping[str, tuple[RoutingProtocol, ...]]]

    def families(self, node_id: str) -> tuple[AddressFamily, ...]:
        carried = self.nodes[node_id].address_families
        return tuple(family for family in ADDRESS_FAMILIES if family in carried)

    def carried_by(
        self, node_id: str, networks: Mapping[AddressFamily, Iterable[str]]
    ) -> _Networks:
        """The networks of the families a router carries, repeats collapsed."""
        return {
            family: tuple(dict.fromkeys(networks.get(family, ())))
            for family in self.families(node_id)
        }

    def outside(self, end: BgpSessionEnd, boundaries: frozenset[int]) -> list[BgpNeighbor]:
        """A router's neighbors in other networks at one session end."""
        said: dict[AddressFamily, list[str]] = {family: [] for family in ADDRESS_FAMILIES}
        own_defaults: set[AddressFamily] = set()
        for position, export in self.exports.items():
            if position[0] in boundaries and export.from_ == self.network_of[end.node_id]:
                stated = () if isinstance(export.prefixes, AggregateOf) else export.prefixes
                own_defaults |= {f for f in ADDRESS_FAMILIES if DEFAULT_ROUTE[f] in stated}
                for family, prefixes in self.announced[position].items():
                    said[family] += (p for p in prefixes if p not in stated or not _is_default(p))
        networks = self.carried_by(end.node_id, said)
        defaults = tuple(family for family in networks if family in own_defaults)
        timers = self.resolved.boundary(min(boundaries)).timers or RoutingTimers()
        if end.peer_id is None or end.segment is None:
            families = self.families(end.node_id)
            return [
                BgpNeighbor(
                    timers,
                    families,
                    interface=end.interface,
                    announces=networks,
                    defaults=defaults,
                )
            ]
        found: list[BgpNeighbor] = []
        for family in self.families(end.node_id):
            address = self.resolved.segment_address(self.nodes[end.peer_id], end.segment, family)
            if address is not None:
                found.append(
                    BgpNeighbor(
                        timers,
                        (family,),
                        address=address,
                        as_number=self.numbers[self.network_of[end.peer_id]],
                        announces={family: networks[family]},
                        defaults=(family,) if family in defaults else (),
                    )
                )
        return found

    def inside(self, node_id: str) -> list[BgpNeighbor]:
        """A router's neighbors in its own network: every other border router, loopback to
        loopback."""
        network = self.network_of[node_id]
        return [
            BgpNeighbor(_INSIDE_TIMERS, (family,), address=address, as_number=self.numbers[network])
            for other_id, other_network in self.network_of.items()
            if other_network == network and other_id != node_id
            for family in self.families(node_id)
            if _loopback(self.nodes[node_id], family) is not None
            and (address := _loopback(self.nodes[other_id], family)) is not None
        ]

    def own_networks(self, node_id: str, family: AddressFamily) -> frozenset[str]:
        """The networks a router holds on its own interfaces: its loopback and its segments."""
        interfaces = self.nodes[node_id].interfaces
        if interfaces is None:
            return frozenset()
        return frozenset(
            str(ip_interface(address).network)
            for holder in (interfaces.lo0, *interfaces.ethernet.values())
            if (address := getattr(holder, family)) is not None
        )

    def aggregates(self, node_id: str) -> _Networks:
        """What the router puts together: the prefixes of its network's block, and the ones in it
        that the network's exports write out, that are no network themselves. Where no router can
        tell another of the network there is nothing to put together, and each holds them all.

        A written-out prefix that reaches beyond the block is not put together: a route from
        another network in it would keep it alive after this one is lost.
        """
        network = self.network_of[node_id]
        if not self.resolved.hears_its_own(network):
            return self.carried_by(node_id, {})
        return self.carried_by(
            node_id,
            {
                family: [
                    prefix
                    for prefix, inside in (
                        *self.blocks[network][family].items(),
                        *self.written_out(network, family).items(),
                    )
                    if inside not in (None, (prefix,)) and ip_network(prefix).num_addresses > 1
                ]
                for family in ADDRESS_FAMILIES
            },
        )

    def written_out(self, network: str, family: AddressFamily) -> dict[str, tuple[str, ...] | None]:
        """What the BGP exports of a network write out, a default route aside, with the network's
        own networks in it. None for a prefix that is not in the network's block."""
        parts = self.blocks[network][family]
        written: dict[str, tuple[str, ...] | None] = {}
        for position, export in self.exports.items():
            if (
                export.from_ != network
                or self.resolved.boundary(position[0]).protocol != "bgp"
                or isinstance(export.prefixes, AggregateOf)
            ):
                continue
            for prefix in export.prefixes:
                if (":" in prefix) != (family == "ipv6") or _is_default(prefix):
                    continue
                part = ip_network(prefix)
                around = [own for own in parts if holds(ip_network(own), part)]
                written[prefix] = (
                    tuple(n for own in around for n in parts[own] if holds(part, ip_network(n)))
                    if around
                    else None
                )
        return written

    def evidence(self, node_id: str) -> _Networks:
        """The prefixes of the block that say the router has its network: those with a network of
        another router in them. Where no router can tell another of the network, all do."""
        network = self.network_of[node_id]
        heard = self.resolved.hears_its_own(network)
        return self.carried_by(
            node_id,
            {
                family: [
                    prefix
                    for prefix, inside in parts.items()
                    if not heard or not self.own_networks(node_id, family).issuperset(inside)
                ]
                for family, parts in self.blocks[network].items()
            },
        )

    def originates(self, node_id: str) -> dict[RouteSource, _Networks]:
        """What a border router announces as it holds it, by where it holds it from.

        A session can state one range for the loopbacks of several networks, and a prefix of a
        block then holds as little as one router's loopback or its site network. The router itself
        has those on its own interfaces, every other router from the network's protocol. Where no
        router can tell another of the network, each holds its prefixes as static routes.

        What the network learned from another without BGP comes from the network's protocol, and at
        the router that brought it in from where that router has it.
        """
        network = self.network_of[node_id]
        inside_protocol = self.protocols[network]
        heard = self.resolved.hears_its_own(network)
        held: dict[RouteSource, dict[AddressFamily, list[str]]] = {}

        def add(source: RouteSource, family: AddressFamily, prefixes: Iterable[str]) -> None:
            held.setdefault(source, {}).setdefault(family, []).extend(prefixes)

        for family in ADDRESS_FAMILIES:
            mine = self.own_networks(node_id, family)
            for prefix, inside in (
                *self.blocks[network][family].items(),
                *self.written_out(network, family).items(),
            ):
                if prefix in mine:
                    add("connected", family, [prefix])
                elif not heard:
                    add("static", family, [prefix])
                elif inside and mine.issuperset(inside):
                    add("connected", family, inside)
                elif inside in (None, (prefix,)):
                    add(inside_protocol, family, [prefix])
            for prefix, ways in self.brought.get((node_id, network, family), {}).items():
                for way in ways:
                    if way != "bgp":
                        add(way, family, [prefix])
        for position, export in self.exports.items():
            if export.to == network and self.resolved.boundary(position[0]).protocol != "bgp":
                for family, prefixes in self.announced[position].items():
                    add(inside_protocol, family, prefixes)
        return {source: self.carried_by(node_id, networks) for source, networks in held.items()}

    def accepts(self, node_id: str) -> dict[str, _Networks]:
        """What each other network's exports let a border router hear at the places it is at."""
        here = {place.boundary for place in _bgp_places(self.resolved) if node_id in place.node_ids}
        heard: dict[str, dict[AddressFamily, list[str]]] = {}
        for position, export in self.exports.items():
            if position[0] in here and export.to == self.network_of[node_id]:
                for family, prefixes in self.announced[position].items():
                    heard.setdefault(export.from_, {}).setdefault(family, []).extend(prefixes)
        return {
            domain_id: self.carried_by(node_id, networks) for domain_id, networks in heard.items()
        }
