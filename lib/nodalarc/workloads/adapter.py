# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The workload adapter contract: neutral per-node facts in, native config out.

Core owns this contract and the selection of an adapter per node; it never
learns what any technology *is*. An adapter translates one resolved node into
the exact files, environment, and arguments its image consumes, and the image's
own ENTRYPOINT is always preserved: ``files`` mount, ``env`` sets, ``args``
append. That is what lets a vendor NOS, a DTN daemon, or a plain application run
unmodified — they boot themselves and read the config we place, rather than a
startup script we run in their place.

An adapter reads the whole resolved session through ``SessionContext`` so it can
resolve a *peer's* substrate address (a client needs its server; a DTN node
needs its contact). The relationship is authored config; the address is resolved
from substrate truth. The author says who; the platform says where.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from nodalarc.bgp_peering import BgpSpeaker, bgp_speakers
from nodalarc.model_validation import ADDRESS_FAMILIES, AddressFamily
from nodalarc.models.segment_session import (
    PEERING_PROTOCOLS,
    ROUTING_CAPABILITIES,
    ROUTING_PROTOCOLS,
    PeeringProtocol,
    RoutingCapability,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nodalarc.models.resolved_session import (
        InstanceAreas,
        ResolvedNode,
        ResolvedSession,
        RouterExchange,
    )


@dataclass(frozen=True, slots=True)
class AdapterNodeConfig:
    """One node's native configuration, in the three shapes an image accepts.

    ``files`` are native config documents, delivered to the adapter-declared
    mount path (reusing the profile's plan-artifact slot); mount-relative file
    name maps to exact bytes. ``env`` are per-node environment variables.
    ``args`` are appended to the image's ENTRYPOINT, or ``None`` to leave the
    image's own argument vector untouched. The ENTRYPOINT is never replaced.
    """

    files: Mapping[str, bytes] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    args: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        files = MappingProxyType(dict(self.files))
        for name, content in files.items():
            if not isinstance(name, str) or not name:
                raise ValueError("adapter file names must be non-empty strings")
            if not isinstance(content, bytes):
                raise TypeError(f"adapter file {name!r} content must be bytes")
        object.__setattr__(self, "files", files)

        env = MappingProxyType(dict(self.env))
        for key, value in env.items():
            if not isinstance(key, str) or not key:
                raise ValueError("adapter env names must be non-empty strings")
            if not isinstance(value, str):
                raise TypeError(f"adapter env {key!r} value must be a string")
        object.__setattr__(self, "env", env)

        if self.args is not None:
            args = tuple(self.args)
            if any(not isinstance(element, str) or not element for element in args):
                raise ValueError("adapter args must be non-empty strings")
            object.__setattr__(self, "args", args)


def _check_bounds(name: str, bounds: tuple[int, int]) -> None:
    low, high = bounds
    if not 1 <= low <= high:
        raise ValueError(f"{name} bounds must satisfy 1 <= low <= high; got {bounds}")


@dataclass(frozen=True, slots=True)
class BfdSupport:
    """The BFD timer values an adapter renders, as inclusive bounds.

    Field names match the session grammar's ``timers.bfd`` fields, so the
    common support check compares each authored value with the bound of the
    same name. ``mixed_family_peers`` is true when the adapter's BFD runs on an
    interface whose possible peers mix IPv6 and IPv4-only nodes; an adapter
    that does not say so is refused there.
    """

    detect_multiplier: tuple[int, int]
    rx_interval_ms: tuple[int, int]
    tx_interval_ms: tuple[int, int]
    mixed_family_peers: bool = False

    def __post_init__(self) -> None:
        _check_bounds("detect_multiplier", self.detect_multiplier)
        _check_bounds("rx_interval_ms", self.rx_interval_ms)
        _check_bounds("tx_interval_ms", self.tx_interval_ms)


@dataclass(frozen=True, slots=True)
class RoutingProtocolSupport:
    """What an adapter renders for one routing-domain protocol.

    ``capabilities`` are the domain capability names the adapter renders for
    the protocol. ``bfd`` is None when the adapter renders no BFD for it.
    ``address_families`` are the IP address families the adapter routes
    with the protocol; every declaration names them. ``domains_per_router``
    is the most domains of the protocol the adapter renders on one router,
    or None when it renders any number. ``link_rate_floor_mbps`` is the
    transmit rate at or below which the adapter has no metric for a fixed
    link the protocol runs over, or None when it renders every rate; every
    declaration names it. ``sid_index_capacity`` is the largest prefix-SID
    index the adapter renders, declared exactly when it renders segment
    routing. ``bgp_beside_areas`` says whether a domain that the protocol
    splits into areas can exchange routes with another domain by BGP.
    """

    capabilities: frozenset[RoutingCapability] = frozenset()
    bfd: BfdSupport | None = None
    address_families: frozenset[AddressFamily] = field(kw_only=True)
    domains_per_router: int | None = field(kw_only=True)
    link_rate_floor_mbps: float | None = field(kw_only=True)
    sid_index_capacity: int | None = field(default=None, kw_only=True)
    bgp_beside_areas: bool = field(default=True, kw_only=True)

    def __post_init__(self) -> None:
        if self.domains_per_router is not None and self.domains_per_router < 1:
            raise ValueError(
                "routing support must render at least one domain per router; "
                f"got {self.domains_per_router}"
            )
        if self.link_rate_floor_mbps is not None and not (
            math.isfinite(self.link_rate_floor_mbps) and self.link_rate_floor_mbps >= 0
        ):
            raise ValueError(
                "routing support must declare a finite, non-negative link rate floor; "
                f"got {self.link_rate_floor_mbps}"
            )
        renders_segment_routing = "segment_routing" in self.capabilities
        if renders_segment_routing != (self.sid_index_capacity is not None):
            raise ValueError(
                "routing support declares a prefix-SID index capacity exactly when it "
                "renders segment routing"
            )
        if self.sid_index_capacity is not None and self.sid_index_capacity < 1:
            raise ValueError(
                "routing support must render at least one prefix-SID index; "
                f"got {self.sid_index_capacity}"
            )
        unknown_capabilities = sorted(set(self.capabilities) - set(ROUTING_CAPABILITIES))
        if unknown_capabilities:
            raise ValueError(
                f"routing support declares capabilities outside the grammar {unknown_capabilities}"
            )
        families = frozenset(self.address_families)
        if not families:
            raise ValueError("routing support must declare the address families it routes")
        unknown = sorted(families - frozenset(ADDRESS_FAMILIES))
        if unknown:
            raise ValueError(f"routing support declares unknown address families {unknown}")
        object.__setattr__(self, "address_families", families)


@dataclass(frozen=True, slots=True)
class AdapterSupport:
    """An adapter's declaration of the session features it renders.

    ``routing`` maps each routing-domain protocol the adapter renders to what
    it renders for that protocol; an empty mapping declares a non-routing
    adapter. ``peering`` names the protocols it renders between two routing
    domains. The declaration is plain data: reading it loads no template and
    imports no rendering dependency, so every service that resolves sessions
    can read it.
    """

    routing: Mapping[str, RoutingProtocolSupport] = field(default_factory=dict)
    peering: frozenset[PeeringProtocol] = frozenset()

    def __post_init__(self) -> None:
        unknown = sorted(set(self.peering) - set(PEERING_PROTOCOLS))
        if unknown:
            raise ValueError(f"adapter declares peering protocols outside the grammar {unknown}")
        routing = MappingProxyType(dict(self.routing))
        for protocol, support in routing.items():
            if protocol not in ROUTING_PROTOCOLS:
                raise ValueError(
                    f"adapter declares routing protocol {protocol!r} outside the grammar"
                )
            if not isinstance(support, RoutingProtocolSupport):
                raise TypeError(f"adapter routing support for {protocol!r} has the wrong type")
        object.__setattr__(self, "routing", routing)


@dataclass(frozen=True, slots=True)
class SessionContext:
    """Read access to the whole resolved session for one adapter invocation.

    Technology-blind: it carries the resolved runtime view and nothing an
    adapter could not read from it. Peer resolution (a client's server, a DTN
    contact) reads other nodes' resolved addresses from here.

    One context serves every node of one preparation. The whole-session maps
    a per-node render reads are derived here once, so rendering every node of
    a session stays linear in its size; each is exactly the resolved
    session's own derivation.
    """

    resolved: ResolvedSession
    nodes_by_id: Mapping[str, ResolvedNode] = field(init=False)
    domain_interfaces_by_node: Mapping[str, Mapping[str, tuple[str, ...]]] = field(init=False)
    instance_areas_by_node: Mapping[str, tuple[InstanceAreas, ...]] = field(init=False)
    wan_interface_peers: Mapping[tuple[str, str], frozenset[str]] = field(init=False)
    router_exchanges: Mapping[str, RouterExchange] = field(init=False)
    bgp_speakers: Mapping[str, BgpSpeaker] = field(init=False)

    def __post_init__(self) -> None:
        resolved = self.resolved
        derived = {
            "nodes_by_id": {node.node_id: node for node in resolved.nodes},
            "domain_interfaces_by_node": resolved.domain_interfaces_by_node(),
            "instance_areas_by_node": resolved.instance_areas_by_node(),
            "wan_interface_peers": resolved.wan_interface_peers(),
            "router_exchanges": resolved.router_exchanges(),
            "bgp_speakers": bgp_speakers(resolved),
        }
        for name, value in derived.items():
            object.__setattr__(self, name, MappingProxyType(value))

    def node(self, node_id: str) -> ResolvedNode:
        """The resolved node for ``node_id``, or a loud failure if absent."""
        found = self.nodes_by_id.get(node_id)
        if found is None:
            raise ValueError(f"session context has no resolved node {node_id!r}")
        return found

    def domain_interfaces(self, node_id: str) -> Mapping[str, tuple[str, ...]]:
        """``ResolvedSession.domain_interfaces`` from the context's one derivation."""
        if node_id not in self.nodes_by_id:
            raise ValueError(f"no resolved node {node_id!r}")
        return self.domain_interfaces_by_node.get(node_id, {})


class AdapterRenderRefusal(Exception):
    """An adapter cannot render a resolved node.

    ``render_node`` raises it with the reason, and the session fails with
    that reason.
    """


@runtime_checkable
class WorkloadAdapter(Protocol):
    """Translate one resolved node into its image's native configuration.

    ``name`` is the adapter's identity: the value a profile's ``adapter:``
    field carries. The explicit registry keys on it. ``support`` declares the
    session features the adapter renders; runtime support reads it to gate
    sessions and to derive router populations. ``render_node`` is pure:
    resolved facts in, native config out, no I/O and no Kubernetes calls. It
    raises ``AdapterRenderRefusal`` when it cannot render the node.
    """

    name: str
    support: AdapterSupport

    def render_node(
        self,
        resolved_node: ResolvedNode,
        session_context: SessionContext,
    ) -> AdapterNodeConfig: ...
