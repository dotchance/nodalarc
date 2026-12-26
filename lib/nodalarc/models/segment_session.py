# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Top-level catalog session grammar."""

from __future__ import annotations

import ipaddress
import re
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from nodalarc.model_validation import (
    AwareTimestamp,
    Identifier,
    Ipv4Network,
    Ipv6Network,
    NonNegativeInteger,
    PositiveFiniteFloat,
    PositiveInteger,
    StrictBoolean,
)
from nodalarc.models.link_rules import LinkRule, NodeSelector
from nodalarc.models.segments import Segment

type RoutingProtocol = Literal["isis", "ospf", "bgp", "static"]
ROUTING_PROTOCOLS: tuple[RoutingProtocol, ...] = get_args(RoutingProtocol.__value__)
# The link-state interior gateway protocols: the ones divided into areas and
# run with IGP hello, hold and SPF timers.
LINK_STATE_PROTOCOLS: frozenset[RoutingProtocol] = frozenset({"isis", "ospf"})
# A routing domain's capability names: the fields of RoutingCapabilities.
RoutingCapability = Literal["mpls", "segment_routing", "traffic_engineering"]
ROUTING_CAPABILITIES: tuple[RoutingCapability, ...] = get_args(RoutingCapability)
# How two routing domains exchange routes: a routing protocol, or DTN bundles between networks
# that have no IP path between them.
type PeeringProtocol = Literal["static", "isis", "ospf", "bgp", "dtn_bundle"]
PEERING_PROTOCOLS: tuple[PeeringProtocol, ...] = get_args(PeeringProtocol.__value__)


class SessionMeta(BaseModel):
    """Name and description of the session."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: Identifier = Field(
        description="Name of the session. The same as the file's name.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    description: str | None = Field(
        default=None,
        description="What the session is for, in your own words.",
    )


class AddressPoolAssignment(BaseModel):
    """Gives some nodes their addresses from a range you state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: Identifier = Field(
        description="Name of the assignment.",
    )
    applies_to: NodeSelector = Field(
        description="Nodes that get an address.",
    )
    ipv4_pool: Ipv4Network | None = Field(
        default=None,
        description="IPv4 range to take addresses from. State this one, the IPv6 range or both.",
    )
    ipv6_pool: Ipv6Network | None = Field(
        default=None,
        description="IPv6 range to take addresses from.",
    )
    prefix_length: PositiveInteger | None = Field(
        default=None,
        description="Prefix length of each address. Loopback addresses need it.",
    )
    allocation: (
        Literal["by_node_order", "by_attach_index", "by_plane_slot", "by_ground_index"] | None
    ) = Field(
        default=None,
        description=(
            "Order in which nodes get addresses. Only `by_node_order` is supported, and it is what "
            "you get without this field."
        ),
    )

    @model_validator(mode="after")
    def _has_pool(self) -> AddressPoolAssignment:
        if self.ipv4_pool is None and self.ipv6_pool is None:
            raise ValueError("address pool assignment requires ipv4_pool and/or ipv6_pool")
        if self.prefix_length is not None:
            pools = (("ipv4_pool", self.ipv4_pool), ("ipv6_pool", self.ipv6_pool))
            for family, pool in pools:
                if pool is None:
                    continue
                network = ipaddress.ip_network(pool)
                if not network.prefixlen <= self.prefix_length <= network.max_prefixlen:
                    raise ValueError(
                        f"address pool assignment prefix_length {self.prefix_length} "
                        f"is outside {family} {pool}"
                    )
        return self


class Addressing(BaseModel):
    """Address ranges you want nodes to use. NodalArc picks addresses for everything you leave
    out."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    loopbacks: tuple[AddressPoolAssignment, ...] | None = Field(
        default=None,
        description="Ranges for the loopback addresses of nodes.",
    )
    point_to_point: tuple[AddressPoolAssignment, ...] | None = Field(
        default=None,
        description="Ranges for the two ends of links. Not supported yet.",
    )
    terrestrial_prefixes: tuple[AddressPoolAssignment, ...] | None = Field(
        default=None,
        description="Ranges for local networks on the ground. Not supported yet.",
    )


class MplsCapability(BaseModel):
    """Turns on MPLS forwarding in a routing domain. Takes no settings: write `{}`."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class SegmentRoutingCapability(BaseModel):
    """Turns on segment routing in a routing domain."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data_plane: Literal["mpls"] = Field(
        description="How segments travel in packets. Only `mpls` exists.",
    )


class TrafficEngineeringCapability(BaseModel):
    """Turns on traffic engineering information in a routing domain."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data_planes: tuple[Literal["mpls"], ...] | None = Field(
        default=None,
        description="Data planes the information is for. Only `mpls` exists.",
    )


class RoutingCapabilities(BaseModel):
    """What a routing domain does besides plain IP routing. Only IS-IS and OSPF take it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mpls: MplsCapability | None = Field(
        default=None,
        description="MPLS forwarding.",
    )
    segment_routing: SegmentRoutingCapability | None = Field(
        default=None,
        description="Segment routing.",
    )
    traffic_engineering: TrafficEngineeringCapability | None = Field(
        default=None,
        description="Traffic engineering information.",
    )


RoutingAreaId = Annotated[
    str,
    Field(min_length=1, pattern=r"^[0-9a-f]+(?:\.[0-9a-f]+)*$"),
]


class AreaMapping(BaseModel):
    """Puts satellites or ground stations into one area."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    planes: Annotated[tuple[NonNegativeInteger, ...], Field(min_length=1)] | None = Field(
        default=None,
        description="Orbital planes whose satellites belong to the area. The first plane is 0.",
    )
    ground_stations: (
        Literal["all"] | Annotated[tuple[Identifier, ...], Field(min_length=1)] | None
    ) = Field(
        default=None,
        description="Ground stations that belong to the area, by name, or `all`.",
    )
    area_id: RoutingAreaId = Field(
        description="Number of the area: `49.0001` for IS-IS, `0.0.0.0` for OSPF.",
    )

    @model_validator(mode="after")
    def _targets_something(self) -> AreaMapping:
        if self.planes is None and self.ground_stations is None:
            raise ValueError("area mapping must target planes and/or ground_stations")
        if self.planes is not None:
            if not self.planes:
                raise ValueError("area mapping planes must not be empty")
            if any(plane < 0 for plane in self.planes):
                raise ValueError("area mapping planes must be non-negative")
            if len(set(self.planes)) != len(self.planes):
                raise ValueError("area mapping planes must not contain duplicates")
        if isinstance(self.ground_stations, tuple):
            if not self.ground_stations:
                raise ValueError("area mapping ground_stations must not be empty")
            if len(set(self.ground_stations)) != len(self.ground_stations):
                raise ValueError("area mapping ground_stations must not contain duplicates")
        return self


class AreaAssignment(BaseModel):
    """How routers of a domain are divided into areas. OSPF works with one area only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy: Literal["flat", "per_plane", "stripe", "explicit"] = Field(
        description=(
            "`flat` puts all routers in one area, `per_plane` makes one per orbital plane, "
            "`stripe` one per group of planes. `explicit` uses the areas you list."
        ),
    )
    gs_area_id: RoutingAreaId | None = Field(
        default=None,
        description="Area of ground stations. With `flat`, it is the area of every router.",
    )
    planes_per_stripe: PositiveInteger | None = Field(
        default=None,
        description="How many neighboring planes share an area. Only for `stripe`.",
    )
    assignments: tuple[AreaMapping, ...] | None = Field(
        default=None,
        description="Areas you list yourself. Only for `explicit`.",
    )

    @model_validator(mode="after")
    def _variant_fields(self) -> AreaAssignment:
        if self.strategy in {"flat", "per_plane"}:
            if self.planes_per_stripe is not None or self.assignments is not None:
                raise ValueError(f"{self.strategy} area assignment must not carry variant fields")
        elif self.strategy == "stripe":
            if self.planes_per_stripe is None or self.assignments is not None:
                raise ValueError("stripe area assignment requires planes_per_stripe only")
        elif self.assignments is None or self.planes_per_stripe is not None:
            raise ValueError("explicit area assignment requires assignments only")
        return self


class SpfThrottle(BaseModel):
    """How long a router waits before it computes routes again after a change. Short waits react
    faster, long ones save work while links change often."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    init_delay_ms: NonNegativeInteger = Field(
        default=50,
        description="Wait after the first change.",
    )
    short_delay_ms: NonNegativeInteger = Field(
        default=200,
        description="Wait after further changes that follow soon.",
    )
    long_delay_ms: NonNegativeInteger = Field(
        default=1000,
        description="Wait while changes keep coming.",
    )
    holddown_ms: NonNegativeInteger | None = Field(
        default=None,
        description=(
            "Quiet time after which the router starts again with the first wait. IS-IS only, 2000 "
            "without it."
        ),
    )
    time_to_learn_ms: NonNegativeInteger | None = Field(
        default=None,
        description="Time in which changes count as one event. IS-IS only, 500 without it.",
    )


class BfdConfig(BaseModel):
    """BFD, which finds a dead neighbor faster than routing hellos do."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: StrictBoolean = Field(
        default=False,
        description="Set it to true to use BFD in this domain.",
    )
    detect_multiplier: PositiveInteger = Field(
        default=3,
        description="How many packets in a row must be missing before the neighbor counts as dead.",
    )
    rx_interval_ms: PositiveInteger = Field(
        default=300,
        description="Shortest time between packets this router is ready to receive.",
    )
    tx_interval_ms: PositiveInteger = Field(
        default=300,
        description="Shortest time between packets this router sends.",
    )


class RoutingTimers(BaseModel):
    """Timers of IS-IS or OSPF in one domain."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hello_interval_s: PositiveInteger = Field(
        default=1,
        description="Seconds between two hellos.",
    )
    hold_interval_s: PositiveInteger = Field(
        default=3,
        description=(
            "Seconds without a hello after which a neighbor counts as gone. Longer than the hello "
            "interval."
        ),
    )
    spf: SpfThrottle = Field(
        default=SpfThrottle(),
        description="How long a router waits before it computes routes again.",
    )
    bfd: BfdConfig = Field(
        default=BfdConfig(),
        description="BFD settings.",
    )

    @model_validator(mode="after")
    def _hold_exceeds_hello(self) -> RoutingTimers:
        if self.hold_interval_s <= self.hello_interval_s:
            # A value the session did not state is the grammar default; say so.
            hold = self._stated("hold_interval_s")
            hello = self._stated("hello_interval_s")
            raise ValueError(
                f"hold_interval_s ({hold}) must be greater than hello_interval_s ({hello})"
            )
        return self

    def _stated(self, field_name: str) -> str:
        value = getattr(self, field_name)
        return str(value) if field_name in self.model_fields_set else f"default {value}"


class RoutingDomain(BaseModel):
    """Routers that run one routing protocol together."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: Identifier = Field(
        description="Name of the domain.",
    )
    protocol: RoutingProtocol = Field(
        description="`isis`, `ospf` or `static`. `bgp` is not supported yet.",
    )
    capabilities: RoutingCapabilities | None = Field(
        default=None,
        description="MPLS, segment routing and traffic engineering.",
    )
    selectors: tuple[NodeSelector, ...] = Field(
        min_length=1,
        description="Nodes of the domain. A node that matches any selector belongs to it.",
    )
    area_assignment: AreaAssignment | None = Field(
        default=None,
        description="How the routers are divided into areas. Only for IS-IS and OSPF.",
    )
    timers: RoutingTimers | None = Field(
        default=None,
        description="Protocol timers. Only for IS-IS and OSPF.",
    )

    @model_validator(mode="after")
    def _protocol_specific_fields(self) -> RoutingDomain:
        if self.area_assignment is not None and self.protocol not in LINK_STATE_PROTOCOLS:
            raise ValueError(
                f"routing domain {self.id!r} declares area_assignment on protocol "
                f"{self.protocol!r}; routing areas apply to isis/ospf domains only"
            )
        if self.area_assignment is not None:
            area_ids = [
                *(value for value in (self.area_assignment.gs_area_id,) if value is not None),
                *(mapping.area_id for mapping in self.area_assignment.assignments or ()),
            ]
            for area_id in area_ids:
                _validate_protocol_area_id(self.protocol, area_id)
        _validate_timers(f"routing domain {self.id!r}", self.protocol, self.timers)
        return self


# OSPF's backbone area. Every other area of an OSPF instance attaches to it
# through an area border router, and it is contiguous.
OSPF_BACKBONE_AREA = "0.0.0.0"


def _validate_protocol_area_id(protocol: str, area_id: str) -> None:
    if protocol == "ospf":
        try:
            parsed = ipaddress.IPv4Address(area_id)
        except ipaddress.AddressValueError as exc:
            raise ValueError(
                f"OSPF area_id {area_id!r} must be a canonical dotted IPv4 address"
            ) from exc
        if str(parsed) != area_id:
            raise ValueError(f"OSPF area_id {area_id!r} must be a canonical dotted IPv4 address")
        return
    if protocol == "isis" and re.fullmatch(r"[0-9a-f]{2}(?:\.[0-9a-f]{4}){0,6}", area_id) is None:
        raise ValueError(
            f"IS-IS area_id {area_id!r} must be a canonical lowercase hex dotted area token"
        )


# Seconds. BGP refuses a hold time under three and carries it in 16 bits (RFC 4271).
_BGP_HOLD_TIMES_S = (3, 65535)


def _validate_timers(owner: str, protocol: str, timers: RoutingTimers | None) -> None:
    """Timers a protocol does not have are refused, in a domain and between two domains alike."""
    if timers is None:
        return
    if protocol == "bgp":
        if "spf" in timers.model_fields_set:
            raise ValueError(f"{owner} declares SPF timers on protocol 'bgp', which has none")
        if not _BGP_HOLD_TIMES_S[0] <= timers.hold_interval_s <= _BGP_HOLD_TIMES_S[1]:
            raise ValueError(
                f"{owner} declares a hold interval of {timers.hold_interval_s} s on protocol "
                f"'bgp', which takes {_BGP_HOLD_TIMES_S[0]} to {_BGP_HOLD_TIMES_S[1]} s"
            )
        return
    if protocol not in LINK_STATE_PROTOCOLS:
        raise ValueError(
            f"{owner} declares timers on protocol {protocol!r}; IGP timers apply to isis/ospf only"
        )
    if protocol == "ospf":
        unsupported = [
            field
            for field in ("holddown_ms", "time_to_learn_ms")
            if getattr(timers.spf, field) is not None
        ]
        if unsupported:
            raise ValueError(
                f"{owner} declares IS-IS-only SPF field(s) for OSPF: {', '.join(unsupported)}"
            )


class AggregateOf(BaseModel):
    """Announces a domain's addresses as one route."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    aggregate_of: Literal["originated"] = Field(
        description=(
            "Only `originated` exists: the address block that the routers of the `from` domain "
            "take their addresses from."
        ),
    )


class ExportRule(BaseModel):
    """What one routing domain announces to another."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    from_: Identifier = Field(
        alias="from",
        description="Domain whose networks are announced.",
    )
    to: Identifier = Field(
        description="Domain that gets the routes.",
    )
    prefixes: tuple[Ipv4Network | Ipv6Network, ...] | AggregateOf = Field(
        description=(
            "What to announce: the domain's address block, or networks you write. `0.0.0.0/0` is "
            "a default route."
        ),
    )
    transit: StrictBoolean | None = Field(
        default=None,
        description=(
            "Set it to true to also announce what the `from` domain has learned from other domains."
        ),
    )


class RoutingBoundary(BaseModel):
    """Lets two routing domains reach each other."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    protocol: PeeringProtocol | None = Field(
        default=None,
        description=(
            "How the two domains exchange routes where their routers share a site network or a "
            "link: `static` uses static routes and `bgp` external BGP. `isis`, `ospf` and "
            "`dtn_bundle` are not supported yet. Without it, the domains meet at the routers that "
            "belong to both."
        ),
    )
    capabilities: RoutingCapabilities | None = Field(
        default=None,
        description="MPLS, segment routing and traffic engineering between the two domains.",
    )
    timers: RoutingTimers | None = Field(
        default=None,
        description="Protocol timers. Only for IS-IS, OSPF and BGP.",
    )
    at: NodeSelector | None = Field(
        default=None,
        description=(
            "Routers where the domains meet. One end of a link is enough. Without it, they meet "
            "everywhere they can."
        ),
    )
    export: tuple[ExportRule, ...] = Field(
        min_length=1,
        description="What each domain announces to the other.",
    )

    @model_validator(mode="after")
    def _protocol_specific_fields(self) -> RoutingBoundary:
        if self.protocol is None:
            stated = [
                name for name in ("capabilities", "timers") if getattr(self, name) is not None
            ]
            if stated:
                raise ValueError(f"a routing boundary states {stated[0]} without a protocol")
            return self
        _validate_timers("a routing boundary", self.protocol, self.timers)
        return self


class Routing(BaseModel):
    """Which routers run which protocol. Without it, every router runs IS-IS in one domain."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    domains: tuple[RoutingDomain, ...] = Field(
        min_length=1,
        description="Routing domains of the session.",
    )
    boundaries: tuple[RoutingBoundary, ...] | None = Field(
        default=None,
        description="Which domains reach each other, and how.",
    )

    @model_validator(mode="after")
    def _unique_domains(self) -> Routing:
        ids = [domain.id for domain in self.domains]
        if len(set(ids)) != len(ids):
            raise ValueError("routing domain ids must be unique")
        return self


class CandidateLimits(BaseModel):
    """Most pairs of nodes that link rules may produce. It protects you from a rule that selects
    far more than you meant."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_pairs_per_rule: PositiveInteger = Field(
        description="Most pairs one rule may produce.",
    )
    max_pairs_per_tick: PositiveInteger = Field(
        description="Most pairs all rules together may produce.",
    )


class Simulation(BaseModel):
    """How NodalArc works out the session's links."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    candidate_limits: CandidateLimits | None = Field(
        default=None,
        description=(
            "Most pairs of nodes that link rules may produce. A session with several segments and "
            "a link rule needs it."
        ),
    )
    ground_link_model: Literal["geometry_only", "terminal_physics"] = Field(
        default="terminal_physics",
        description=(
            "`terminal_physics` applies every limit of a terminal. `geometry_only` ignores them "
            "and asks only whether the satellite is in view, high enough."
        ),
    )
    acknowledge_geometry_only: StrictBoolean = Field(
        default=False,
        description=(
            "Set it to true when you choose `geometry_only`, to say you know that terminal limits "
            "are ignored."
        ),
    )

    @model_validator(mode="after")
    def _geometry_only_is_explicit(self) -> Simulation:
        if self.ground_link_model == "geometry_only" and not self.acknowledge_geometry_only:
            raise ValueError(
                "simulation.ground_link_model='geometry_only' requires "
                "acknowledge_geometry_only: true"
            )
        if self.ground_link_model == "terminal_physics" and self.acknowledge_geometry_only:
            raise ValueError("simulation.acknowledge_geometry_only applies only to geometry_only")
        return self


class TimeConfig(BaseModel):
    """When the session starts, and how its clock runs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_time: AwareTimestamp = Field(
        description="Date and time at which simulated time starts.",
    )
    step_seconds: PositiveFiniteFloat = Field(
        description="Simulated seconds between two looks at the geometry.",
    )
    compression: PositiveFiniteFloat = Field(
        description=(
            "How fast simulated time runs when the session starts. 1 is real time, 10 is ten times "
            "faster."
        ),
    )


class Dispatch(BaseModel):
    """How links get their delay."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    latency_authority: Literal["ome"] = Field(
        description="Only `ome` exists: delays come from the computed geometry.",
    )
    max_latency_age_ticks: PositiveInteger = Field(
        description="How many ticks old a computed delay may be when it is applied. 3 without this block.",
    )


class SegmentSessionConfig(BaseModel):
    """A session: what is in it, what may link, how it routes and when it starts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session: SessionMeta = Field(
        description="Name and description.",
    )
    segments: tuple[Segment, ...] = Field(
        min_length=1,
        description="Satellites and ground sites of the session.",
    )
    link_rules: tuple[LinkRule, ...] | None = Field(
        default=None,
        description="Which nodes may link to which.",
    )
    addressing: Addressing | None = Field(
        default=None,
        description="Address ranges you want nodes to use.",
    )
    routing: Routing | None = Field(
        default=None,
        description="Which routers run which protocol. Without it, every router runs IS-IS in one domain.",
    )
    simulation: Simulation | None = Field(
        default=None,
        description="How NodalArc works out the links.",
    )
    time: TimeConfig = Field(
        description="When the session starts, and how its clock runs.",
    )
    dispatch: Dispatch | None = Field(
        default=None,
        description="How links get their delay.",
    )

    @model_validator(mode="after")
    def _unique_ids(self) -> SegmentSessionConfig:
        segment_ids = [segment.id for segment in self.segments]
        if len(set(segment_ids)) != len(segment_ids):
            raise ValueError("segment ids must be unique")
        if self.link_rules is not None:
            rule_ids = [rule.id for rule in self.link_rules]
            if len(set(rule_ids)) != len(rule_ids):
                raise ValueError("link rule ids must be unique")
        return self
