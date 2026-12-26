# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Catalog session resolver.

This module is the single authority that turns the canonical catalog
configuration language into immutable runtime truth.
"""

from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import combinations, product
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from nodalarc.address_blocks import (
    DEFAULT_ROUTE,
    SEGMENT_PREFIX,
    BlockKey,
    IpNetwork,
    address_blocks,
    loopback_range,
    segment_subnets,
)
from nodalarc.bgp_peering import networks_spoken_for, session_ends
from nodalarc.catalog_closure import CatalogReadDocument, CatalogReadView, load_catalog_object
from nodalarc.catalog_refs import CatalogRef
from nodalarc.configuration_yaml import load_configuration_yaml
from nodalarc.link_rule_candidates import generate_declared_link_candidates
from nodalarc.model_validation import ADDRESS_FAMILIES, AddressFamily
from nodalarc.models.catalog import EnvValueFrom, MountRole, Profile, ResolvedEnvEntry
from nodalarc.models.identity import IdentityMode
from nodalarc.models.link_rules import LinkLabel, LinkRule, NodeSelector, TerminalSelector
from nodalarc.models.resolved_session import (
    AddressBlock,
    BoundaryPlace,
    LinkDelayClass,
    OspfInstanceAreas,
    ResolutionSubjectKind,
    ResolvedBodyFacts,
    ResolvedEndpoint,
    ResolvedEphemerisFile,
    ResolvedEthernetSegment,
    ResolvedHostAttachment,
    ResolvedInterfaceAddress,
    ResolvedLinkCandidate,
    ResolvedLinkRule,
    ResolvedNode,
    ResolvedNodeInterfaces,
    ResolvedOrbitFacts,
    ResolvedOriginatedPrefixes,
    ResolvedRoutingDomain,
    ResolvedSegment,
    ResolvedSegmentMember,
    ResolvedSession,
    ResolvedSurfacePosition,
    ResolvedTerminalBlock,
    ResolvedWanInterface,
    SidBlock,
    SourceContext,
    router_node_ids,
)
from nodalarc.models.segment_session import (
    LINK_STATE_PROTOCOLS,
    OSPF_BACKBONE_AREA,
    ROUTING_CAPABILITIES,
    AggregateOf,
    Dispatch,
    RoutingBoundary,
    RoutingDomain,
    RoutingTimers,
    SegmentSessionConfig,
)
from nodalarc.models.segments import GroundOverride, GroundSegment, SegmentClock, SpaceSegment
from nodalarc.models.session import session_epoch_unix
from nodalarc.models.terminal_physics import SatGroundTerminalBoresight, TerminalBoresight
from nodalarc.ome_inputs import coverage_requirement
from nodalarc.physics import PhysicsContext, PhysicsDataError
from nodalarc.physics.coverage import describe_tick_coverage_gap, tick_coverage_gap
from nodalarc.physics.link_delay import link_delay_range_s
from nodalarc.physics.session import node_link_end, session_node_positions, session_physics
from nodalarc.platform_config import get_platform_config
from nodalarc.runtime_naming import validate_runtime_node_id
from nodalarc.runtime_support import (
    FeatureCategory,
    RuntimeSupport,
    UnsupportedFeature,
    UnsupportedFeatureError,
    adapter_renders_routing,
    bfd_spans_mixed_family_peers,
    check_bgp_beside_areas,
    check_link_rates,
    check_peering_routers,
    check_router_domains,
    check_routing_members,
    check_sid_indices,
)
from nodalarc.tle import tle_mean_elements

_NORMALIZE_RE = re.compile(r"[^a-z0-9-]+")


class SessionResolutionError(ValueError):
    """Raised when a catalog session is structurally valid but semantically invalid.

    A raise site that knows which authored object failed may attach its
    persisted object or segment identity so authoring clients can associate the
    refusal with the responsible input. Raise sites without that context remain
    valid unscoped semantic failures. ``code`` is the refusal's typed code, where the
    grammar names one.
    """

    def __init__(
        self,
        message: str,
        *,
        subject_kind: ResolutionSubjectKind | None = None,
        subject_id: str | None = None,
        segment_id: str | None = None,
        node_id: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.subject_kind = subject_kind
        self.subject_id = subject_id
        self.segment_id = segment_id
        self.node_id = node_id
        self.code = code


@dataclass(frozen=True)
class SessionResolution:
    """Resolved catalog session plus the parsed catalog root object."""

    resolved: ResolvedSession
    catalog_session: SegmentSessionConfig
    # The admitted catalog profiles the resolved nodes reference, keyed by
    # reference token. Deployment consumes these; it never reloads them.
    workload_profiles: Mapping[str, Profile] = field(default_factory=dict)


@dataclass(frozen=True)
class _RuntimeNode:
    node: ResolvedNode
    plane: int | None = None
    slot: int | None = None
    body_facts: tuple[ResolvedBodyFacts, ...] = ()
    # The effective profile's adapter name; None when the profile has none.
    # A node is a router exactly when this adapter renders routing.
    profile_adapter: str | None = None
    # Ethernet attachment facts pending allocation: one entry per interface
    # the node's environment joins, (interface_name, site_id, segment_id).
    # A site-installed node carries one entry per bound port; a mounted
    # payload carries exactly one, named by its mount's attach port.
    ethernet_bindings: tuple[tuple[str, str, str], ...] = ()
    # Symbolic origination intent, resolved to concrete prefixes once
    # segment subnets are allocated.
    origination_targets: Any = None


class _ResolutionCatalog:
    """The catalog one resolution reads, each object read, parsed and validated once.

    A resolution loads the same objects again for every node it expands, and
    the closure it reads does not change while it runs. Every caller still gets
    its own mapping (``_load_ref_or_object`` dumps the model per call), so no
    caller's change reaches another. Nothing outlives the resolution.
    """

    def __init__(self, view: CatalogReadView) -> None:
        self._view = view
        self._objects: dict[CatalogRef, tuple[str | None, BaseModel]] = {}

    def read(self, ref: CatalogRef) -> CatalogReadDocument:
        return self._view.read(ref)

    def loaded(self) -> tuple[BaseModel, ...]:
        """Every object this resolution has loaded so far."""
        return tuple(model for _, model in self._objects.values())

    def load(self, ref: CatalogRef) -> tuple[str | None, BaseModel]:
        """The validated object behind ``ref``; a failed load is not remembered."""
        loaded = self._objects.get(ref)
        if loaded is None:
            loaded = load_catalog_object(ref, self._view)
            self._objects[ref] = loaded
        return loaded


def resolve_session(
    raw_session: dict[str, Any],
    *,
    catalog: CatalogReadView,
    runtime_support: RuntimeSupport | None = None,
    source_context: SourceContext | None = None,
) -> ResolvedSession:
    return resolve_session_with_assets(
        raw_session,
        catalog=catalog,
        runtime_support=runtime_support,
        source_context=source_context,
    ).resolved


def resolve_session_with_assets(
    raw_session: dict[str, Any],
    *,
    catalog: CatalogReadView,
    runtime_support: RuntimeSupport | None = None,
    source_context: SourceContext | None = None,
) -> SessionResolution:
    if source_context is not None and not isinstance(source_context, SourceContext):
        raise SessionResolutionError("source_context must be a SourceContext instance")

    context = source_context or SourceContext(origin="resolve_session")
    cfg = SegmentSessionConfig.model_validate(raw_session)
    resolution_catalog = _ResolutionCatalog(catalog)
    # The runtime-support gate is mandatory. Production always runs the one
    # production profile; callers may only widen/narrow it explicitly. A None
    # here must never mean "skip the typed UnsupportedFeature layer".
    support = runtime_support or RuntimeSupport.production()
    _check_runtime_support(cfg, support, resolution_catalog)

    expanded_nodes, segments = _expand_segments(cfg, resolution_catalog)
    _check_catalog_objects(resolution_catalog, support)
    _check_node_workloads(tuple(expanded_nodes), support)
    _check_boundary_references(cfg)
    domain_members = _domain_members(cfg, tuple(expanded_nodes))
    address_plan = _plan_addresses(expanded_nodes, domain_members)
    allocated_nodes, ethernet_segments = _allocate_segment_addressing(
        list(expanded_nodes), address_plan
    )
    runtime_nodes = _apply_addressing(cfg, tuple(allocated_nodes), address_plan)
    _refuse_forwarding_nodes_without_adapter(runtime_nodes)
    routing_domains = tuple(_resolve_routing_domains(cfg, runtime_nodes, domain_members))
    runtime_nodes = _derive_host_attachments(runtime_nodes, routing_domains)
    resolved_nodes = tuple(item.node for item in runtime_nodes)
    _check_ground_scheduling_support(resolved_nodes, support)
    body_facts = _collect_body_facts(runtime_nodes)
    _check_frame_body_support(body_facts, support)
    ephemeris_files = _resolve_ephemeris_files(cfg, resolved_nodes)
    link_rules = tuple(_resolve_link_rule(rule, runtime_nodes) for rule in cfg.link_rules or ())
    resolved_nodes = _aim_satellite_access_terminals(cfg, resolved_nodes, link_rules)
    _validate_routing_boundaries(cfg, routing_domains, link_rules, runtime_nodes)
    sid_blocks = tuple(_allocate_sid_blocks(routing_domains))
    dispatch = _resolve_dispatch(cfg)

    base_resolved = ResolvedSession(
        identity_mode=IdentityMode.SEGMENT_NAMESPACED,
        session=cfg.session,
        segments=segments,
        nodes=resolved_nodes,
        bodies=body_facts,
        link_rules=link_rules,
        routing_domains=routing_domains,
        ethernet_segments=ethernet_segments,
        address_blocks=address_plan.records(),
        sid_blocks=sid_blocks,
        simulation=cfg.simulation,
        routing=cfg.routing,
        dispatch=dispatch,
        addressing=cfg.addressing,
        ephemeris_files=ephemeris_files,
        long_delay_bound_s=get_platform_config().long_delay_bound_s,
        time=cfg.time,
        source_context=context,
    )
    _enforce_declared_candidate_bounds(cfg, base_resolved)
    _validate_access_terminal_bindings(cfg, base_resolved)
    _refuse_selected_multi_user_terminals(cfg, base_resolved)
    _refuse_uncollapsible_access_physics(base_resolved)
    _refuse_unstated_ground_floors(base_resolved)
    _refuse_divergent_ground_masks(base_resolved)
    candidates = tuple(_resolve_link_candidates(base_resolved, cfg))
    _enforce_link_rule_constraints(base_resolved, candidates)
    boundary_places = _resolve_boundary_places(cfg, runtime_nodes, base_resolved, candidates)
    resolved = ResolvedSession(
        identity_mode=base_resolved.identity_mode,
        session=base_resolved.session,
        segments=base_resolved.segments,
        nodes=base_resolved.nodes,
        bodies=base_resolved.bodies,
        link_rules=base_resolved.link_rules,
        link_candidates=candidates,
        routing_domains=base_resolved.routing_domains,
        boundary_places=boundary_places,
        ethernet_segments=base_resolved.ethernet_segments,
        address_blocks=base_resolved.address_blocks,
        sid_blocks=base_resolved.sid_blocks,
        simulation=base_resolved.simulation,
        routing=base_resolved.routing,
        dispatch=dispatch,
        addressing=base_resolved.addressing,
        ephemeris_files=base_resolved.ephemeris_files,
        long_delay_bound_s=base_resolved.long_delay_bound_s,
        time=base_resolved.time,
        source_context=base_resolved.source_context,
    )
    _refuse_scheduling_at_both_nodes(resolved)
    _validate_access_ground_scheduling(resolved)
    _validate_allocator_wide_scheduling(resolved)
    _refuse_caps_beyond_terminals(resolved)
    _refuse_divergent_bfd_on_shared_interfaces(resolved)
    _refuse_ospf_instances_without_a_contiguous_backbone(resolved)
    _refuse_instances_that_would_become_one(resolved)
    _refuse_written_networks_nobody_can_hold(resolved)
    _refuse_bgp_routers_of_two_networks(resolved)
    _refuse_bgp_over_links_a_boundary_leaves_out(resolved)
    _refuse_divergent_bgp_timers_on_one_session(resolved)
    workload_profiles = {
        reference: Profile.model_validate(_load_expected(reference, resolution_catalog, "profile"))
        for reference in sorted({node.profile for node in resolved_nodes})
    }
    _check_profile_env(workload_profiles, resolved_nodes)
    _refuse_bfd_where_peers_mix_families(resolved, workload_profiles)
    _refuse_routing_beyond_adapter_limits(resolved, workload_profiles)
    _require_coverage_of_the_first_tick(resolved, session_physics(resolved))
    return SessionResolution(
        resolved=resolved,
        catalog_session=cfg,
        workload_profiles=workload_profiles,
    )


def _require_coverage_of_the_first_tick(resolved: ResolvedSession, physics: PhysicsContext) -> None:
    """The ephemeris data must cover everything the session's first tick queries: its light
    times, its ground-pass lookahead and its body samples. A session the data cannot start fails
    here, not when its clock reaches the edge of the data."""
    requirement = coverage_requirement(resolved)
    gap = tick_coverage_gap(
        physics,
        session_epoch_unix(resolved.time),
        light_time_bound_s=requirement.light_time_bound_s,
        lookahead_s=requirement.lookahead_s,
    )
    if gap is not None:
        raise SessionResolutionError(
            f"ephemeris data cannot support this session's start time: "
            f"{describe_tick_coverage_gap(gap)}"
        )


def _resolve_dispatch(cfg: SegmentSessionConfig) -> Dispatch:
    if cfg.dispatch is not None:
        return cfg.dispatch
    return Dispatch(latency_authority="ome", max_latency_age_ticks=3)


def load_session_resolution_from_file(
    session_path: str | Path,
    *,
    catalog: CatalogReadView,
    runtime_support: RuntimeSupport | None = None,
    origin: str = "file",
    run_id: str | None = None,
) -> SessionResolution:
    path = Path(session_path)
    raw = load_configuration_yaml(path.read_text(encoding="utf-8"))
    return resolve_session_with_assets(
        raw,
        catalog=catalog,
        runtime_support=runtime_support,
        source_context=SourceContext(origin=origin, session_path=str(path), run_id=run_id),
    )


def _check_runtime_support(
    cfg: SegmentSessionConfig, support: RuntimeSupport, catalog: _ResolutionCatalog
) -> None:
    unsupported = []
    explicit_node_clocks: list[dict[str, Any]] = []
    for segment in cfg.segments:
        if isinstance(segment, GroundSegment):
            kind = "ground_set"
        elif isinstance(segment, SpaceSegment):
            # The segment class does not identify the source wrapper: a
            # SpaceSegment can carry a constellation or space_node_set, and
            # each is a distinct supported feature. The gate must key on the
            # loaded wrapper, not the segment class.
            with _segment_scope(segment.id):
                wrapper, source = _load_ref_or_object(segment.source, catalog)
            kind = wrapper
            if wrapper == "space_node_set":
                explicit_node_clocks.extend(
                    entry["clock"] for entry in source["nodes"] if entry.get("clock") is not None
                )
            # Onboard execution on space placements (bus ports, payload
            # mounts) is structural grammar ahead of the runtime chain.
            space_node_refs: set[str] = set()
            if wrapper == "constellation":
                space_node_refs.add(source["node"])
            elif wrapper == "space_node_set":
                space_node_refs.update(entry["node"] for entry in source["nodes"])
            for node_ref in sorted(space_node_refs):
                with _segment_scope(segment.id):
                    node_document = _load_expected(node_ref, catalog, "node")
                onboard = bool(node_document.get("ethernet")) or bool(node_document.get("payloads"))
                if feature := support.check_payloads(onboard):
                    unsupported.append(feature)
        else:
            kind = "lagrange_point"
        if feature := support.check_segment_kind(kind):
            unsupported.append(feature)
    for domain in cfg.routing.domains if cfg.routing is not None else ():
        if feature := support.check_routing_protocol(domain.protocol):
            unsupported.append(feature)
        if domain.capabilities is not None:
            for capability in ROUTING_CAPABILITIES:
                if getattr(domain.capabilities, capability) is not None and (
                    feature := support.check_routing_capability(domain.protocol, capability)
                ):
                    unsupported.append(feature)
    if cfg.addressing is not None:
        for pool_class in ("loopbacks", "point_to_point", "terrestrial_prefixes"):
            assignments = getattr(cfg.addressing, pool_class) or ()
            if assignments and (feature := support.check_addressing_pool(pool_class)):
                unsupported.append(feature)
            for assignment in assignments:
                allocation = assignment.allocation or "by_node_order"
                if feature := support.check_address_allocation(allocation):
                    unsupported.append(feature)
    for rule in cfg.link_rules or ():
        if feature := support.check_link_topology(rule.topology.mode):
            unsupported.append(feature)
        if rule.constraints is not None:
            for constraint in (
                "max_links_per_node",
                "max_range_km",
                "require_mutual_visibility",
            ):
                if getattr(rule.constraints, constraint) is not None and (
                    feature := support.check_link_constraint(constraint)
                ):
                    unsupported.append(feature)
    for segment in cfg.segments:
        clock = getattr(segment, "clock", None)
        if clock is not None and (feature := support.check_clock_model(clock.model)):
            unsupported.append(feature)
    for clock in explicit_node_clocks:
        if feature := support.check_clock_model(clock["model"]):
            unsupported.append(feature)
    for boundary in (
        cfg.routing.boundaries if cfg.routing is not None and cfg.routing.boundaries else ()
    ):
        if boundary.protocol is None:
            continue
        if feature := support.check_peering_protocol(boundary.protocol):
            unsupported.append(feature)
            continue
        unsupported += [
            support.unsupported_peering_capability(boundary.protocol, capability)
            for capability in ROUTING_CAPABILITIES
            if boundary.capabilities is not None
            and getattr(boundary.capabilities, capability) is not None
        ]
        if boundary.timers is not None and boundary.timers.bfd.enabled:
            unsupported.append(support.unsupported_peering_bfd(boundary.protocol))
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _check_catalog_objects(catalog: _ResolutionCatalog, support: RuntimeSupport) -> None:
    """Gate every catalog object the session reached against the runtime-support
    profile, through the check the Builder's component window also runs.

    The grammar carries propagators and bodies the runtime cannot fly yet (e.g.
    "crtbp" three-body trajectories). Those fail here with a typed reason;
    propagating them through Kepler machinery would emit plausible-looking but
    physically false trajectories.
    """
    unsupported: list[UnsupportedFeature] = []
    seen: set[tuple[str, str]] = set()
    for model in catalog.loaded():
        for feature, _ in support.check_catalog_object(
            model,
            body_id=lambda ref: str(_load_expected(ref, catalog, "body")["id"]),
        ):
            if (feature.category, feature.value) not in seen:
                seen.add((feature.category, feature.value))
                unsupported.append(feature)
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _check_frame_body_support(
    body_facts: tuple[ResolvedBodyFacts, ...],
    support: RuntimeSupport,
) -> None:
    """Gate the bodies whose frames the session uses against the runtime-support profile."""
    unsupported = []
    seen: set[str] = set()
    for facts in body_facts:
        if facts.body_id in seen:
            continue
        seen.add(facts.body_id)
        if feature := support.check_frame_body(facts.body_id):
            unsupported.append(feature)
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _active_bodies(nodes: tuple[ResolvedNode, ...]) -> set[str]:
    active = {
        body
        for node in nodes
        for body in (node.central_body, node.reference_body)
        if body is not None
    }
    if not active:
        raise SessionResolutionError("resolved session contains no active body references")
    return active


def _body_facts_from_catalog(body: dict[str, Any]) -> ResolvedBodyFacts:
    return ResolvedBodyFacts(
        body_id=body["id"],
        display_name=body["display_name"],
        gravitational_parameter_km3_s2=float(body["gravitational_parameter_km3_s2"]),
        mean_radius_km=float(body["mean_radius_km"]),
        equatorial_radius_km=float(body["equatorial_radius_km"]),
        polar_radius_km=float(body["polar_radius_km"]),
        reference=body["reference"],
    )


def _collect_body_facts(runtime_nodes: tuple[_RuntimeNode, ...]) -> tuple[ResolvedBodyFacts, ...]:
    by_id: dict[str, ResolvedBodyFacts] = {}
    for item in runtime_nodes:
        for facts in item.body_facts:
            existing = by_id.get(facts.body_id)
            if existing is not None and existing != facts:
                raise SessionResolutionError(
                    f"body primitive {facts.body_id!r} resolves to conflicting physical facts"
                )
            by_id[facts.body_id] = facts
    if not by_id:
        raise SessionResolutionError("resolved session contains no body primitive facts")
    return tuple(by_id[body_id] for body_id in sorted(by_id))


def _resolve_ephemeris_files(
    cfg: SegmentSessionConfig,
    nodes: tuple[ResolvedNode, ...],
) -> tuple[ResolvedEphemerisFile, ...]:
    """The platform ephemeris files the session's bodies select, verified.

    Building the physics context checks every selected file against its
    pin and the converted datasets against their manifest, and the session
    epoch is checked against each body's data coverage. A session the data
    cannot support fails here, at upload or deploy, and not in a running pod.
    """
    active_bodies = _active_bodies(nodes)
    try:
        context = PhysicsContext(active_bodies)
        epoch_unix = session_epoch_unix(cfg.time)
        for body in sorted(active_bodies):
            context.require_coverage(body, epoch_unix)
    except PhysicsDataError as exc:
        raise SessionResolutionError(f"ephemeris data cannot support this session: {exc}") from exc
    return tuple(
        ResolvedEphemerisFile(file_id=f.file_id, filename=f.filename, sha256=f.sha256)
        for f in context.selected_files
    )


@dataclass
class _SitePlacement:
    """One physical site and every ground segment (placement group) placing it.

    A site is a place, and a place exists once: placing a site in a segment
    enrolls it under that group label, it never mints a second copy of the
    site's routers. Group order is first-placement order.
    """

    site: dict[str, Any]
    segments: list[GroundSegment]


@dataclass(frozen=True)
class _SiteMarker:
    site_id: str


@contextmanager
def _segment_scope(segment_id: str):
    """Address refusals raised while expanding one segment: a wall that
    names no owner lands on the segment being expanded (refusals are
    addressed mail — an unscoped catalog-validation message would otherwise
    surface as raw prose far from the object that caused it)."""
    try:
        yield
    except SessionResolutionError as exc:
        if exc.subject_id or exc.segment_id or exc.node_id:
            raise
        raise SessionResolutionError(
            str(exc),
            subject_kind="segment",
            subject_id=segment_id,
            segment_id=segment_id,
        ) from exc


def _segment_record(
    segment: SpaceSegment | GroundSegment,
    *,
    kind: Literal["space", "ground"],
    source_ref: str,
    source: dict[str, Any],
) -> ResolvedSegment:
    """Record one authored segment with the name an authoring surface shows.

    The name is the segment's own ``display_name``, else the referenced
    constellation, space node set or site set's ``display_name``, else that
    object's id.
    """
    authored = source.get("display_name")
    display_name = (
        segment.display_name
        or (authored if isinstance(authored, str) and authored else None)
        or str(source["id"])
    )
    return ResolvedSegment(
        segment_id=segment.id,
        kind=kind,
        display_name=display_name,
        source_ref=source_ref,
    )


def _expand_segments(
    cfg: SegmentSessionConfig, catalog: _ResolutionCatalog
) -> tuple[tuple[_RuntimeNode, ...], tuple[ResolvedSegment, ...]]:
    """Expand every segment into runtime nodes and record each segment once."""
    ordered: list[_RuntimeNode | _SiteMarker] = []
    placements: dict[str, _SitePlacement] = {}
    segments: list[ResolvedSegment] = []
    for segment in cfg.segments:
        with _segment_scope(segment.id):
            if isinstance(segment, SpaceSegment):
                space_nodes, record = _expand_space_segment(segment, catalog)
                ordered.extend(space_nodes)
                segments.append(record)
            elif isinstance(segment, GroundSegment):
                site_set_ref = str(segment.placement.from_site_set)
                site_set = _load_expected(site_set_ref, catalog, "site_set")
                segments.append(
                    _segment_record(
                        segment, kind="ground", source_ref=site_set_ref, source=site_set
                    )
                )
                sites = tuple(
                    _load_expected(site_ref, catalog, "site") for site_ref in site_set["sites"]
                )
                placed_site_ids = {site["id"] for site in sites}
                unknown_override_sites = sorted(
                    override.match.site
                    for override in segment.overrides or ()
                    if override.match.site not in placed_site_ids
                )
                if unknown_override_sites:
                    raise SessionResolutionError(
                        f"ground segment {segment.id!r} override targets site id(s) absent "
                        f"from its selected site set: {unknown_override_sites}"
                    )
                for site in sites:
                    site_id = site["id"]
                    placement = placements.get(site_id)
                    if placement is None:
                        placements[site_id] = _SitePlacement(site=site, segments=[segment])
                        ordered.append(_SiteMarker(site_id))
                    elif segment.id not in {s.id for s in placement.segments}:
                        placement.segments.append(segment)
            else:
                raise SessionResolutionError(
                    f"segment {segment.id!r} uses runtime-unsupported lagrange placement"
                )
    nodes: list[_RuntimeNode] = []
    for entry in ordered:
        if isinstance(entry, _SiteMarker):
            nodes.extend(_expand_site_placement(placements[entry.site_id], catalog))
        else:
            nodes.append(entry)
    if not nodes:
        raise SessionResolutionError("session resolves to zero runtime nodes")
    return tuple(nodes), tuple(segments)


def _expand_space_segment(
    segment: SpaceSegment, catalog: _ResolutionCatalog
) -> tuple[list[_RuntimeNode], ResolvedSegment]:
    source_ref = str(segment.source)
    wrapper, source = _load_ref_or_object(source_ref, catalog)
    record = _segment_record(segment, kind="space", source_ref=source_ref, source=source)
    if wrapper == "constellation":
        return _expand_constellation_segment(segment, source, catalog), record
    if wrapper == "space_node_set":
        expanded = []
        for source_slot, entry in enumerate(source["nodes"]):
            expanded.extend(
                _space_node_from_entry(
                    segment,
                    entry,
                    catalog,
                    source_slot=source_slot,
                )
            )
        return expanded, record
    raise SessionResolutionError(
        f"space segment {segment.id!r} source must be constellation or space_node_set; "
        f"got {wrapper!r}"
    )


def _expand_constellation_segment(
    segment: SpaceSegment,
    constellation: dict[str, Any],
    catalog: _ResolutionCatalog,
) -> list[_RuntimeNode]:
    node = _load_expected(constellation["node"], catalog, "node")
    orbit = _load_expected(constellation["orbit"], catalog, "orbit")
    body = _load_expected(orbit["central_body"], catalog, "body")
    planes = int(constellation["planes"]["count"])
    slots = int(constellation["slots_per_plane"])
    phase_offset = float(constellation["phasing"].get("phase_offset_deg", 0.0))
    tag_rules = tuple(constellation.get("node_tags") or ())
    profile_ref, profile_level, profile_adapter = _effective_profile(
        described=f"generated nodes in segment {segment.id!r}",
        placed=None,
        segment_profile=segment.profile,
        definition=node.get("profile"),
        catalog=catalog,
        segment_id=segment.id,
        subject_id=str(constellation["node"]),
        node_id=None,
    )
    expanded: list[_RuntimeNode] = []

    for plane in range(planes):
        for slot in range(slots):
            local_id = f"sat-p{plane:02d}s{slot:02d}"
            runtime_id = _runtime_id(segment.id, local_id)
            tags = set(segment.tags or ())
            tags.update(constellation.get("tags") or ())
            tags.update(_node_tags_for(tag_rules, plane=plane, slot=slot, local_id=local_id))
            carrier = _RuntimeNode(
                node=_resolved_space_node(
                    runtime_id=runtime_id,
                    local_id=local_id,
                    segment_id=segment.id,
                    source_node=node,
                    body=body,
                    orbit=_orbit_facts(
                        orbit,
                        body,
                        plane=plane,
                        slot=slot,
                        planes=planes,
                        slots_per_plane=slots,
                        raan_spacing_deg=float(constellation["planes"]["raan_spacing_deg"]),
                        phase_offset_deg=phase_offset,
                    ),
                    tags=tuple(sorted(tags)),
                    catalog=catalog,
                    clock=segment.clock,
                    plane=plane,
                    slot=slot,
                    profile=profile_ref,
                    profile_level=profile_level,
                ),
                plane=plane,
                slot=slot,
                body_facts=(_body_facts_from_catalog(body),),
                profile_adapter=profile_adapter,
                ethernet_bindings=_space_carrier_bindings(node, runtime_id),
                origination_targets=_node_origination_targets(node),
            )
            expanded.append(carrier)
            expanded.extend(
                _expand_space_payload_members(
                    carrier=carrier,
                    source_node=node,
                    segment_profile=segment.profile,
                    catalog=catalog,
                )
            )
    return expanded


def _node_origination_targets(source_node: dict[str, Any]):
    declared = source_node.get("originated_prefixes")
    if not declared:
        return None
    from nodalarc.models.segments import OriginatedPrefixes

    return OriginatedPrefixes.model_validate(declared)


def _space_node_from_entry(
    segment: SpaceSegment,
    entry: dict[str, Any],
    catalog: _ResolutionCatalog,
    *,
    source_slot: int,
) -> list[_RuntimeNode]:
    node = _load_expected(entry["node"], catalog, "node")
    orbit = _load_expected(entry["orbit"], catalog, "orbit") if "orbit" in entry else None
    tle = entry.get("sgp4_tle")
    if orbit is None and tle is None:
        raise UnsupportedFeatureError(
            [
                UnsupportedFeature(
                    category=FeatureCategory.SEGMENT_KIND,
                    value="space_node:state_vector",
                    message=(
                        f"space node {entry['id']!r} uses raw state_vector placement; "
                        "the current runtime propagates orbit-element nodes only"
                    ),
                    support_note="future runtime capability",
                )
            ]
        )
    if tle is not None:
        body = _load_expected(tle["central_body"], catalog, "body")
        orbit_facts = _tle_orbit_facts(entry["id"], tle, body)
        plane = 0
        slot = source_slot
    else:
        body = _load_expected(orbit["central_body"], catalog, "body")
        orbit_facts = _orbit_facts(
            orbit,
            body,
            plane=None,
            slot=None,
            planes=None,
            slots_per_plane=None,
            raan_spacing_deg=0.0,
            phase_offset_deg=0.0,
        )
        plane = None
        slot = None
    local_id = entry["id"]
    profile_ref, profile_level, profile_adapter = _effective_profile(
        described=f"space node {local_id!r} in segment {segment.id!r}",
        placed=entry.get("profile"),
        segment_profile=segment.profile,
        definition=node.get("profile"),
        catalog=catalog,
        segment_id=segment.id,
        subject_id=local_id,
        node_id=_runtime_id(segment.id, local_id),
    )
    tags = tuple(sorted({*(segment.tags or ()), *(entry.get("tags") or ())}))
    entry_clock = (
        SegmentClock.model_validate(entry["clock"]) if entry.get("clock") is not None else None
    )
    runtime_id = _runtime_id(segment.id, local_id)
    carrier = _RuntimeNode(
        node=_resolved_space_node(
            runtime_id=runtime_id,
            local_id=local_id,
            segment_id=segment.id,
            source_node=node,
            body=body,
            orbit=orbit_facts,
            tags=tags,
            catalog=catalog,
            clock=entry_clock or segment.clock,
            plane=plane,
            slot=slot,
            profile=profile_ref,
            profile_level=profile_level,
        ),
        body_facts=(_body_facts_from_catalog(body),),
        profile_adapter=profile_adapter,
        ethernet_bindings=_space_carrier_bindings(node, runtime_id),
        origination_targets=_node_origination_targets(node),
    )
    return [
        carrier,
        *_expand_space_payload_members(
            carrier=carrier,
            source_node=node,
            segment_profile=segment.profile,
            catalog=catalog,
        ),
    ]


def _tle_orbit_facts(
    node_id: str,
    tle: dict[str, Any],
    body: dict[str, Any],
) -> ResolvedOrbitFacts:
    if body["id"] != "earth":
        raise SessionResolutionError(
            f"space node {node_id!r} uses sgp4_tle with central body {body['id']!r}; "
            "SGP4/TLE placement is Earth-only"
        )
    line_1 = tle["line_1"]
    line_2 = tle["line_2"]
    elements = tle_mean_elements(
        line_1,
        line_2,
        gravitational_parameter_km3_s2=float(body["gravitational_parameter_km3_s2"]),
    )
    epoch = datetime.fromtimestamp(elements.epoch_unix, UTC).isoformat().replace("+00:00", "Z")
    return ResolvedOrbitFacts(
        orbit_id=f"{node_id}-sgp4-tle",
        central_body="earth",
        epoch=epoch,
        propagator="sgp4_tle",
        semi_major_axis_km=elements.semi_major_axis_km,
        eccentricity=elements.eccentricity,
        inclination_deg=elements.inclination_deg,
        raan_deg=elements.raan_deg,
        argument_of_perigee_deg=elements.argument_of_perigee_deg,
        mean_anomaly_deg=elements.mean_anomaly_deg,
        tle_line_1=line_1,
        tle_line_2=line_2,
        norad_id=elements.norad_id,
    )


_ALLOCATOR_WIDE_SCHEDULING_FIELDS = (
    "ranking_order",
    "handover_concurrency",
    "mbb_preemption",
    "successor_abort_policy",
    "cross_tenant_displacement",
    "bbm_acquire_timeout_ticks",
)

_REQUIRED_ACCESS_GROUND_SCHEDULING_FIELDS = (
    "selection_policy",
    "handover_policy",
    "handover_mode",
    "mbb_overlap_ticks",
    "mbb_reserve",
    "handover_concurrency",
    "ranking_order",
    "mbb_preemption",
    "successor_abort_policy",
    "cross_tenant_displacement",
    "bbm_acquire_timeout_ticks",
)


def _merge_ground_scheduling(
    site_value: dict[str, Any] | None, base: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Field-level merge: a site's scheduling overrides the placing group's
    apply/override values per field; unset fields inherit. A whole-object
    replace silently dropped group policy the site never mentioned."""
    if site_value is None:
        return base
    if base is None:
        return dict(site_value)
    merged = dict(base)
    merged.update({key: value for key, value in site_value.items() if value is not None})
    return merged


def _check_ground_scheduling_support(
    nodes: tuple[ResolvedNode, ...], support: RuntimeSupport
) -> None:
    unsupported: list[UnsupportedFeature] = []
    seen: set[tuple[FeatureCategory, str]] = set()

    def add(feature: UnsupportedFeature | None) -> None:
        if feature is None or (feature.category, feature.value) in seen:
            return
        seen.add((feature.category, feature.value))
        unsupported.append(feature)

    for node in nodes:
        scheduling = node.ground_scheduling
        if scheduling is None:
            continue
        if scheduling.handover_concurrency is not None:
            add(support.check_ground_handover_concurrency(scheduling.handover_concurrency))
        if scheduling.mbb_reserve is not None:
            add(support.check_ground_mbb_reserve(scheduling.mbb_reserve))
        if scheduling.bbm_acquire_timeout_ticks is not None:
            add(
                support.check_ground_bbm_acquire_timeout_ticks(scheduling.bbm_acquire_timeout_ticks)
            )
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _stated_places(node: ResolvedNode, fields: Iterable[str]) -> str:
    """Where a ground node's named scheduling fields were stated, for a refusal."""
    places = dict(node.scheduling_stated_at)
    return ", ".join(
        f"{field} in {places[field]}" if field in places else f"{field} (place not recorded)"
        for field in fields
    )


def _validate_access_ground_scheduling(resolved: ResolvedSession) -> None:
    """A ground node may omit scheduling: NodalArc then chooses its links. A ground node that
    states scheduling states every field, effective after precedence, and its handover mode
    agrees with its overlap and reserve."""
    required_ground_ids = set(resolved.ground_candidate_satellites_by_gs())
    nodes = {node.node_id: node for node in resolved.nodes}
    for node_id in sorted(required_ground_ids):
        node = nodes[node_id]
        scheduling = node.ground_scheduling
        if scheduling is None:
            continue
        stated = [
            field
            for field in _REQUIRED_ACCESS_GROUND_SCHEDULING_FIELDS
            if getattr(scheduling, field) is not None
        ]
        missing = [
            field
            for field in _REQUIRED_ACCESS_GROUND_SCHEDULING_FIELDS
            if getattr(scheduling, field) is None
        ]
        if missing:
            raise SessionResolutionError(
                f"ground station {node_id!r} states scheduling ({_stated_places(node, stated)}) "
                f"but not every field; missing: {', '.join(missing)}. A node that states "
                "scheduling states every field, or states none and NodalArc chooses its links",
                subject_kind="node",
                subject_id=node_id,
                segment_id=node.segment_id,
                node_id=node_id,
            )
        mode = scheduling.handover_mode
        overlap_ticks = scheduling.mbb_overlap_ticks
        reserve = scheduling.mbb_reserve
        if mode is None or overlap_ticks is None or reserve is None:
            raise SessionResolutionError(
                f"ground station {node_id!r} has incomplete handover scheduling"
            )
        places = _stated_places(node, ("handover_mode", "mbb_overlap_ticks", "mbb_reserve"))
        if mode == "bbm":
            if overlap_ticks != 0 or reserve != 0:
                raise SessionResolutionError(
                    f"ground station {node_id!r} uses BBM and requires "
                    f"mbb_overlap_ticks=0 and mbb_reserve=0; it states "
                    f"mbb_overlap_ticks={overlap_ticks} and mbb_reserve={reserve} ({places})"
                )
        elif overlap_ticks <= 0 or reserve <= 0:
            raise SessionResolutionError(
                f"ground station {node_id!r} uses MBB and requires positive "
                f"mbb_overlap_ticks and mbb_reserve; it states "
                f"mbb_overlap_ticks={overlap_ticks} and mbb_reserve={reserve} ({places})"
            )


def _validate_allocator_wide_scheduling(resolved: ResolvedSession) -> None:
    """Allocator-wide scheduling knobs must be uniform across every ground
    node that states scheduling, at resolve time.

    The OME allocator is a single decision-maker for the nodes that
    participate in access candidates. Per-node divergence of these fields has
    no runtime meaning and previously died late at OME-input build.
    """
    baseline: dict[str, Any] | None = None
    baseline_node: ResolvedNode | None = None
    required_ground_ids = set(resolved.ground_candidate_satellites_by_gs())
    for node in resolved.nodes:
        if node.node_id not in required_ground_ids or node.ground_scheduling is None:
            continue
        values = {
            field: getattr(node.ground_scheduling, field)
            for field in _ALLOCATOR_WIDE_SCHEDULING_FIELDS
        }
        if baseline is None or baseline_node is None:
            baseline, baseline_node = values, node
            continue
        diffs = sorted(field for field in values if values[field] != baseline[field])
        if diffs:
            detail = "; ".join(
                f"{field}: {node.node_id!r} states {values[field]!r} "
                f"({_stated_places(node, (field,))}), {baseline_node.node_id!r} states "
                f"{baseline[field]!r} ({_stated_places(baseline_node, (field,))})"
                for field in diffs
            )
            raise SessionResolutionError(
                "allocator-wide scheduling fields must be uniform across the ground nodes "
                f"that state scheduling; {detail}"
            )


def _refuse_caps_beyond_terminals(resolved: ResolvedSession) -> None:
    """``n`` plus a stated make-before-break reserve may not exceed a node's installed
    terminals of the mounts the rule selects there: such a rule cannot run as written. The
    refusal names the rule, the node, the mounts, the numbers and where each was stated."""
    node_by_id = {node.node_id: node for node in resolved.nodes}
    for rule in resolved.link_rules:
        n = getattr(rule.topology, "n", None)
        if not rule.enabled or rule.topology.mode != "visible_candidates" or n is None:
            continue
        for endpoint in rule.endpoints:
            for node_id in endpoint.node_ids:
                node = node_by_id[node_id]
                blocks = [
                    block for block in node.terminal_inventory if endpoint.matches_terminal(block)
                ]
                installed = sum(block.count for block in blocks)
                scheduling = node.ground_scheduling
                reserve = (
                    scheduling.mbb_reserve
                    if scheduling is not None and scheduling.mbb_reserve is not None
                    else 0
                )
                if n + reserve <= installed:
                    continue
                mounts = ", ".join(
                    f"{block.terminal_id!r} ({block.count}, stated in {block.count_stated_at})"
                    for block in blocks
                )
                reserve_text = (
                    f"mbb_reserve {reserve} ({_stated_places(node, ('mbb_reserve',))})"
                    if reserve
                    else "no make-before-break reserve"
                )
                raise SessionResolutionError(
                    f"link rule {rule.rule_id!r} states n={n} (in the rule's topology) and "
                    f"{node_id!r} states {reserve_text}, but the rule's terminals installed on "
                    f"{node_id!r} are {installed}: {mounts}. {n} links plus {reserve} spare "
                    f"cannot be held on {installed} terminals: lower n or the reserve, or "
                    "install more terminals of the mount",
                    subject_kind="link_rule",
                    subject_id=rule.rule_id,
                    segment_id=node.segment_id,
                    node_id=node_id,
                    code="link_rule.cap_exceeds_terminals",
                )


def _refuse_scheduling_at_both_nodes(resolved: ResolvedSession) -> None:
    """A candidate pair with scheduling stated at both of its nodes is defined (each node
    takes its own choices and the pair links only when both took it) and is not built: the
    session is refused through the support gate, naming the rule, each such pair and where
    each node's scheduling is stated."""
    node_by_id = {node.node_id: node for node in resolved.nodes}
    by_rule: dict[str, list[ResolvedLinkCandidate]] = {}
    for candidate in resolved.link_candidates:
        if (
            node_by_id[candidate.node_a].ground_scheduling is not None
            and node_by_id[candidate.node_b].ground_scheduling is not None
        ):
            by_rule.setdefault(candidate.rule_id, []).append(candidate)
    if not by_rule:
        return
    unsupported = []
    for rule_id, candidates in sorted(by_rule.items()):
        shown = candidates[:20]
        pairs = "; ".join(f"{candidate.node_a}<->{candidate.node_b}" for candidate in shown)
        if len(candidates) > len(shown):
            pairs += f"; and {len(candidates) - len(shown)} more"
        stating = sorted({node_id for candidate in candidates for node_id in candidate.pair})
        places = "; ".join(
            f"{node_id}: "
            + (
                ", ".join(
                    sorted({place for _field, place in node_by_id[node_id].scheduling_stated_at})
                )
                or "place not recorded"
            )
            for node_id in stating[:20]
        )
        unsupported.append(
            UnsupportedFeature(
                category=FeatureCategory.GROUND_SCHEDULING,
                value="scheduling_at_both_nodes",
                message=(
                    f"link rule {rule_id!r} has {len(candidates)} candidate pair(s) with "
                    f"scheduling stated at both nodes: {pairs}. Scheduling is stated at: "
                    f"{places}. Remove scheduling from one side of the rule"
                ),
                support_note="future runtime capability",
            )
        )
    raise UnsupportedFeatureError(unsupported)


def _site_override_for(segment: GroundSegment, site_id: str) -> GroundOverride | None:
    matches = [override for override in (segment.overrides or ()) if override.match.site == site_id]
    if len(matches) > 1:
        raise SessionResolutionError(
            f"ground segment {segment.id!r} declares {len(matches)} overrides for "
            f"site {site_id!r}; at most one override per site"
        )
    return matches[0] if matches else None


def _effective_site_policy(
    segment: GroundSegment, site_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, tuple[str, ...], str | None]:
    """One placing group's effective (scheduling, originated, tags) for a site, and the place
    its scheduling was stated.

    GroundOverride is the session author's per-site word and wins over the
    group-level apply. Returned scheduling/prefixes are plain dumps so they
    can be compared across placing groups.
    """
    override = _site_override_for(segment, site_id)
    apply = segment.apply
    scheduling = None
    stated_at = None
    if override is not None and override.scheduling is not None:
        scheduling = override.scheduling.model_dump(mode="python")
        stated_at = f"the override for site {site_id!r} in ground segment {segment.id!r}"
    elif apply is not None and apply.scheduling is not None:
        scheduling = apply.scheduling.model_dump(mode="python")
        stated_at = f"apply of ground segment {segment.id!r}"
    originated = None
    if override is not None and override.originated_prefixes is not None:
        originated = override.originated_prefixes.model_dump(mode="python")
    elif apply is not None and apply.originated_prefixes is not None:
        originated = apply.originated_prefixes.model_dump(mode="python")
    tags: list[str] = list(segment.tags or ())
    if apply is not None and apply.tags:
        tags.extend(apply.tags)
    if override is not None and override.tags:
        tags.extend(override.tags)
    return scheduling, originated, tuple(tags), stated_at


def _scheduling_stated_at(
    site_value: dict[str, Any] | None,
    base: dict[str, Any] | None,
    *,
    site_place: str,
    base_place: str | None,
) -> tuple[tuple[str, str], ...]:
    """Where each field of a ground node's merged scheduling was stated: the site node's own
    value wins field by field (``_merge_ground_scheduling``); every other stated field comes
    from the placing group."""
    places: dict[str, str] = {}
    for name, value in (base or {}).items():
        if value is not None and base_place is not None:
            places[name] = base_place
    for name, value in (site_value or {}).items():
        if value is not None:
            places[name] = site_place
    return tuple(sorted(places.items()))


def _expand_site_placement(
    placement: _SitePlacement, catalog: _ResolutionCatalog
) -> list[_RuntimeNode]:
    site = placement.site
    site_id = site["id"]
    groups = tuple(segment.id for segment in placement.segments)

    # Effective per-site policy must agree across every placing group: a site
    # can join several groups, but it cannot run two scheduling policies or
    # originate two different prefix sets. Tags union; everything else is
    # identical-or-reject.
    policies = [_effective_site_policy(segment, site_id) for segment in placement.segments]
    base_scheduling, base_originated, _, base_scheduling_place = policies[0]
    clocks = tuple(segment.clock or SegmentClock() for segment in placement.segments)
    base_clock = clocks[0]
    for index in range(1, len(policies)):
        scheduling, originated, _, _ = policies[index]
        if (
            scheduling != base_scheduling
            or originated != base_originated
            or clocks[index] != base_clock
        ):
            raise SessionResolutionError(
                f"site {site_id!r} is placed by groups {list(groups)!r} with conflicting "
                f"apply/override policy (group {groups[index]!r} differs from {groups[0]!r}); "
                "tags may differ per group, but clock, scheduling, and "
                "originated_prefixes must be identical"
            )
    tags: set[str] = set()
    for _, _, group_tags, _ in policies:
        tags.update(group_tags)
    tags.update(site.get("tags") or ())

    frame = site["frame"]
    if "body_fixed" not in frame:
        frame_kind = next(iter(frame), "<empty>")
        raise UnsupportedFeatureError(
            [
                UnsupportedFeature(
                    category=FeatureCategory.SEGMENT_KIND,
                    value=f"site_frame:{frame_kind}",
                    message=(
                        f"site {site_id!r} uses a {frame_kind!r} frame; placed ground "
                        "nodes require a body_fixed surface frame on the current runtime"
                    ),
                    support_note="future runtime capability",
                )
            ]
        )
    body_ref = frame["body_fixed"]["body"]
    body = _load_expected(body_ref, catalog, "body")
    if site.get("location") is None:
        raise SessionResolutionError(
            f"site {site_id!r} is not body-fixed; runtime support requires "
            "a fixed surface location for placed ground nodes"
        )

    # A shared site is instantiated once; segment profile statements must
    # agree across every placing group, like scheduling and clock.
    declared_segment_profiles = {
        str(placing.profile) for placing in placement.segments if placing.profile is not None
    }
    if len(declared_segment_profiles) > 1:
        raise SessionResolutionError(
            f"site {site_id!r} is placed by ground segments with conflicting "
            f"profile statements: {sorted(declared_segment_profiles)}"
        )
    segment_profile = next(iter(declared_segment_profiles), None)

    expanded: list[_RuntimeNode] = []
    for site_node in site["nodes"]:
        source_node = _load_expected(site_node["node"], catalog, "node")
        # Ground identity is site-anchored: a node's name never depends on
        # which group(s) placed its site. local_node_id keeps the
        # site-qualified form so `node:` selectors stay unique.
        local_id = f"{site_id}-{site_node['id']}"
        runtime_id = _runtime_id(site_id, site_node["id"])
        bindings = _validate_port_bindings(runtime_id, source_node, site_node, site)
        _validate_payload_installations(runtime_id, source_node, site_node)
        node_tags = set(tags)
        node_tags.update(site_node.get("tags") or ())
        scheduling = _merge_ground_scheduling(site_node.get("scheduling"), base_scheduling)
        scheduling_stated_at = _scheduling_stated_at(
            site_node.get("scheduling"),
            base_scheduling,
            site_place=f"site node {site_node['id']!r} of site {site_id!r}",
            base_place=base_scheduling_place,
        )
        # Ground scheduling governs access-contact allocation; a node with
        # no terminal mounts (a processing host) participates in no access
        # rule and holds no scheduling state.
        if not site_node.get("terminals"):
            scheduling = None
            scheduling_stated_at = ()
        originated = _merge_originated_prefixes(
            site_node.get("originated_prefixes"),
            source_node.get("originated_prefixes"),
            base_originated,
        )
        profile_ref, profile_level, profile_adapter = _effective_profile(
            described=f"ground node {runtime_id!r}",
            placed=site_node.get("profile"),
            segment_profile=segment_profile,
            definition=source_node.get("profile"),
            catalog=catalog,
            segment_id=groups[0],
            subject_id=runtime_id,
            node_id=runtime_id,
        )
        expanded.append(
            _RuntimeNode(
                node=ResolvedNode(
                    node_id=runtime_id,
                    local_node_id=local_id,
                    segment_id=groups[0],
                    namespace=_normalize_token(site_id),
                    placement_groups=groups,
                    placement_frame="surface",
                    frame_id=body["id"],
                    reference_body=body["id"],
                    tags=tuple(sorted(node_tags)),
                    tenant_id=site_node.get("tenant_id") or "default",
                    terminal_inventory=tuple(
                        _terminal_blocks_for_site_node(
                            runtime_id,
                            source_node,
                            site_node,
                            catalog,
                            body_id=body["id"],
                        )
                    ),
                    interfaces=None,
                    wan_interfaces=tuple(
                        _wan_interfaces_for_site_node(runtime_id, source_node, site_node)
                    ),
                    surface_position=ResolvedSurfacePosition(
                        body=body["id"],
                        lat_deg=float(site["location"]["lat_deg"]),
                        lon_deg=float(site["location"]["lon_deg"]),
                        alt_m=float(site["location"]["alt_m"]),
                    ),
                    originated_prefixes=None,
                    forwarding=source_node["forwarding"],
                    profile=profile_ref,
                    profile_level=profile_level,
                    service_priority=site_node.get("service_priority"),
                    ground_scheduling=scheduling,
                    scheduling_stated_at=scheduling_stated_at,
                    clock=base_clock,
                ),
                body_facts=(_body_facts_from_catalog(body),),
                profile_adapter=profile_adapter,
                ethernet_bindings=tuple(
                    (port, site_id, segment) for port, segment in sorted(bindings.items())
                ),
                origination_targets=originated,
            )
        )
        expanded.extend(
            _expand_ground_payload_members(
                carrier_local_id=local_id,
                site_id=site_id,
                site=site,
                site_node=site_node,
                source_node=source_node,
                bindings=bindings,
                groups=groups,
                body=body,
                node_tags=node_tags,
                segment_profile=segment_profile,
                base_clock=base_clock,
                catalog=catalog,
            )
        )
    return expanded


def _validate_port_bindings(
    runtime_id: str,
    source_node: dict[str, Any],
    site_node: dict[str, Any],
    site: dict[str, Any],
) -> dict[str, str]:
    """Every Ethernet port the node declares binds to exactly one declared
    site segment; a binding naming an unknown port refuses."""

    declared_ports = [port["id"] for port in source_node.get("ethernet", ())]
    bindings = dict(site_node.get("interfaces") or {})
    unknown_ports = sorted(set(bindings) - set(declared_ports))
    if unknown_ports:
        raise SessionResolutionError(
            f"ground node {runtime_id!r} binds undeclared Ethernet port(s): {unknown_ports}; "
            f"the node definition declares {sorted(declared_ports)}"
        )
    unbound_ports = sorted(set(declared_ports) - set(bindings))
    if unbound_ports:
        raise SessionResolutionError(
            f"ground node {runtime_id!r} leaves declared Ethernet port(s) unbound: "
            f"{unbound_ports}; every declared port binds to one site segment"
        )
    declared_segments = {segment["id"] for segment in site.get("ethernet", ())}
    unknown_segments = sorted(set(bindings.values()) - declared_segments)
    if unknown_segments:
        raise SessionResolutionError(
            f"ground node {runtime_id!r} binds unknown site segment(s): {unknown_segments}"
        )
    return bindings


def _expand_ground_payload_members(
    *,
    carrier_local_id: str,
    site_id: str,
    site: dict[str, Any],
    site_node: dict[str, Any],
    source_node: dict[str, Any],
    bindings: dict[str, str],
    groups: tuple[str, ...],
    body: dict[str, Any],
    node_tags: set[str],
    segment_profile: str | None,
    base_clock: Any,
    catalog: _ResolutionCatalog,
) -> list[_RuntimeNode]:
    """Expand a site-installed node's populated payload mounts into runtime
    members: real environments attached to the segment the mount's port
    binds to, carried by the installing node."""

    members: list[_RuntimeNode] = []
    installations = site_node.get("payloads") or {}
    mounts = {mount["id"]: mount for mount in source_node.get("payloads", ())}
    for mount_id in sorted(installations):
        installation = installations[mount_id]
        mount = mounts[mount_id]
        payload = _load_expected(mount["payload"], catalog, "payload")
        attach = mount["attach"]
        segment = bindings[attach]
        member_tags = set(node_tags)
        member_tags.update(mount.get("tags") or ())
        member_tags.update(installation.get("tags") or ())
        for ordinal in range(1, int(installation["installed_count"]) + 1):
            suffix = mount_id if ordinal == 1 else f"{mount_id}{ordinal}"
            member_local = f"{carrier_local_id}-{suffix}"
            member_runtime_id = _runtime_id(site_id, f"{site_node['id']}-{suffix}")
            profile_ref, profile_level, profile_adapter = _effective_profile(
                described=f"payload member {member_runtime_id!r}",
                placed=mount.get("profile"),
                segment_profile=segment_profile,
                definition=payload.get("profile"),
                catalog=catalog,
                segment_id=groups[0],
                subject_id=member_runtime_id,
                node_id=member_runtime_id,
            )
            members.append(
                _RuntimeNode(
                    node=ResolvedNode(
                        node_id=member_runtime_id,
                        local_node_id=member_local,
                        segment_id=groups[0],
                        namespace=_normalize_token(site_id),
                        placement_groups=groups,
                        placement_frame="surface",
                        frame_id=body["id"],
                        reference_body=body["id"],
                        tags=tuple(sorted(member_tags)),
                        tenant_id=site_node.get("tenant_id") or "default",
                        terminal_inventory=(),
                        interfaces=None,
                        wan_interfaces=(),
                        surface_position=ResolvedSurfacePosition(
                            body=body["id"],
                            lat_deg=float(site["location"]["lat_deg"]),
                            lon_deg=float(site["location"]["lon_deg"]),
                            alt_m=float(site["location"]["alt_m"]),
                        ),
                        originated_prefixes=None,
                        forwarding=payload["forwarding"],
                        profile=profile_ref,
                        profile_level=profile_level,
                        ground_scheduling=None,
                        clock=base_clock,
                    ),
                    body_facts=(_body_facts_from_catalog(body),),
                    profile_adapter=profile_adapter,
                    ethernet_bindings=((attach, site_id, segment),),
                )
            )
    return members


def _space_carrier_bindings(source_node: dict[str, Any], carrier_id: str) -> tuple:
    """A space node's declared ports are the buses it carries: one carrier
    interface per port, each its own segment scoped to this placed copy."""

    return tuple((port["id"], carrier_id, port["id"]) for port in source_node.get("ethernet", ()))


def _resolved_space_node(
    *,
    runtime_id: str,
    local_id: str,
    segment_id: str,
    source_node: dict[str, Any],
    body: dict[str, Any] | None,
    orbit: ResolvedOrbitFacts,
    tags: tuple[str, ...],
    catalog: _ResolutionCatalog,
    plane: int | None,
    slot: int | None,
    profile: str,
    profile_level: str,
    clock: SegmentClock | None = None,
) -> ResolvedNode:
    if body is None:
        raise SessionResolutionError(f"space node {runtime_id!r} has no resolved central body")
    return ResolvedNode(
        node_id=runtime_id,
        local_node_id=local_id,
        segment_id=segment_id,
        namespace=segment_id,
        placement_frame="orbit",
        frame_id=body["id"],
        central_body=body["id"],
        tags=tags,
        terminal_inventory=tuple(
            _terminal_blocks_for_node(
                runtime_id,
                source_node,
                None,
                catalog,
                owner_kind="satellite",
                body_id=body["id"],
            )
        ),
        wan_interfaces=tuple(_wan_interfaces_for_node(runtime_id, source_node)),
        orbit=orbit,
        forwarding=source_node["forwarding"],
        profile=profile,
        profile_level=profile_level,
        plane=plane,
        slot=slot,
        clock=clock or SegmentClock(),
    )


def _orbit_facts(
    orbit: dict[str, Any],
    body: dict[str, Any],
    *,
    plane: int | None,
    slot: int | None,
    planes: int | None,
    slots_per_plane: int | None,
    raan_spacing_deg: float,
    phase_offset_deg: float,
) -> ResolvedOrbitFacts:
    radius_km = float(body["equatorial_radius_km"])
    if orbit.get("elements") is not None:
        semi_major_axis_km = float(orbit["elements"]["semi_major_axis_km"])
        eccentricity = float(orbit["elements"]["eccentricity"])
    else:
        shape = orbit["shape"]
        if "altitude_km" in shape:
            semi_major_axis_km = radius_km + float(shape["altitude_km"])
            eccentricity = 0.0
        else:
            perigee_radius = radius_km + float(shape["perigee_altitude_km"])
            apogee_radius = radius_km + float(shape["apogee_altitude_km"])
            semi_major_axis_km = (perigee_radius + apogee_radius) / 2.0
            eccentricity = (apogee_radius - perigee_radius) / (apogee_radius + perigee_radius)

    orientation = orbit["orientation"]
    phase = orbit["phase"]
    raan_deg = float(orientation["raan_deg"])
    mean_anomaly_deg = float(phase["mean_anomaly_deg"])
    if plane is not None:
        raan_deg += plane * raan_spacing_deg
    if slot is not None and slots_per_plane:
        mean_anomaly_deg += slot * (360.0 / slots_per_plane)
    if plane is not None:
        mean_anomaly_deg += plane * phase_offset_deg
    _ = planes
    return ResolvedOrbitFacts(
        orbit_id=orbit["id"],
        central_body=body["id"],
        epoch=orbit["epoch"],
        propagator=orbit["propagator"],
        semi_major_axis_km=semi_major_axis_km,
        eccentricity=eccentricity,
        inclination_deg=float(orientation["inclination_deg"]),
        raan_deg=raan_deg % 360.0,
        argument_of_perigee_deg=float(orientation["argument_of_perigee_deg"]),
        mean_anomaly_deg=mean_anomaly_deg % 360.0,
    )


def _installed_mount_counts(
    runtime_id: str, source_node: dict[str, Any], installs: dict[str, Any] | None
) -> dict[str, int]:
    """The single derivation of how many terminals each mount has installed.

    ``installs`` is the site placement's terminal map. Absent (space nodes,
    no site customization surface) means the node model's mount counts apply.
    Present means it is exhaustive site truth: a mount without an entry has
    zero installed, each entry requires an explicit installed_count, and an
    entry naming an unknown mount is an authoring error.
    """
    mounts = {mount["id"]: int(mount["count"]) for mount in source_node["terminals"]}
    if installs is None:
        return mounts
    unknown = sorted(set(installs) - set(mounts))
    if unknown:
        raise SessionResolutionError(
            f"node {runtime_id!r} installs terminals for unknown mount(s): {unknown}; "
            f"node model declares {sorted(mounts)}"
        )
    for mount_id, installation in installs.items():
        installed_count = int(installation.get("installed_count", mounts[mount_id]))
        if installed_count > mounts[mount_id]:
            raise SessionResolutionError(
                f"node {runtime_id!r} installs {installed_count} terminals for mount "
                f"{mount_id!r}, but the referenced node model declares {mounts[mount_id]}"
            )
    return {
        mount_id: int((installs.get(mount_id) or {}).get("installed_count", model_count))
        if mount_id in installs
        else 0
        for mount_id, model_count in mounts.items()
    }


def _terminal_blocks_for_node(
    runtime_id: str,
    source_node: dict[str, Any],
    installs: dict[str, Any] | None,
    catalog: _ResolutionCatalog,
    *,
    owner_kind: str,
    body_id: str,
) -> list[ResolvedTerminalBlock]:
    blocks: list[ResolvedTerminalBlock] = []
    counts = _installed_mount_counts(runtime_id, source_node, installs)
    for mount in source_node["terminals"]:
        count = counts[mount["id"]]
        if count == 0:
            # Not installed at this placement — no inventory, no interfaces.
            continue
        terminal = _load_expected(mount["terminal"], catalog, "terminal")
        installed = installs.get(mount["id"], {}) if installs is not None else {}
        capabilities = installed.get("capabilities") or {}
        _validate_terminal_capability_narrowing(
            runtime_id,
            mount["id"],
            terminal,
            capabilities,
        )
        limits = capabilities.get("limits") or terminal["limits"]
        bandwidth = capabilities.get("bandwidth_mbps") or terminal["bandwidth_mbps"]
        boresight = _effective_terminal_boresight(
            runtime_id=runtime_id,
            mount=mount,
            capabilities=capabilities,
            owner_kind=owner_kind,
            body_id=body_id,
        )
        blocks.append(
            ResolvedTerminalBlock(
                terminal_id=mount["id"],
                owner_node_id=runtime_id,
                endpoint_role=mount["role"],
                medium=terminal["medium"],
                source_terminal_id=terminal["id"],
                count=count,
                count_stated_at=(
                    f"the site installation of {runtime_id!r}"
                    if "installed_count" in installed
                    else f"node model {source_node['id']!r}"
                ),
                tracking_capacity=int(
                    capabilities.get("tracking_capacity", terminal["tracking_capacity"])
                ),
                max_range_km=float(capabilities.get("max_range_km", terminal["max_range_km"])),
                min_elevation_deg=float(limits["elevation_deg"]["min"]),
                installed_min_elevation_deg=(
                    float(capabilities["limits"]["elevation_deg"]["min"])
                    if capabilities.get("limits")
                    else None
                ),
                field_of_regard_deg=_field_of_regard_deg(
                    limits,
                    access=mount["role"] == "access",
                ),
                tracking_rate_deg_s=float(limits["max_tracking_rate_deg_s"]),
                transmit_mbps=float(bandwidth["transmit"]),
                receive_mbps=float(bandwidth["receive"]),
                boresight=boresight,
                source_ref=str(mount["terminal"]),
            )
        )
    return blocks


def _validate_terminal_capability_narrowing(
    runtime_id: str,
    mount_id: str,
    terminal: dict[str, Any],
    capabilities: dict[str, Any],
) -> None:
    bandwidth = capabilities.get("bandwidth_mbps")
    if bandwidth is not None:
        for direction in ("transmit", "receive"):
            if float(bandwidth[direction]) > float(terminal["bandwidth_mbps"][direction]):
                raise SessionResolutionError(
                    f"node {runtime_id!r} terminal mount {mount_id!r} {direction} bandwidth "
                    "override exceeds the referenced terminal capability"
                )

    tracking_capacity = capabilities.get("tracking_capacity")
    if tracking_capacity is not None and int(tracking_capacity) > int(
        terminal["tracking_capacity"]
    ):
        raise SessionResolutionError(
            f"node {runtime_id!r} terminal mount {mount_id!r} tracking_capacity override "
            "exceeds the referenced terminal capability"
        )

    max_range_km = capabilities.get("max_range_km")
    if max_range_km is not None and float(max_range_km) > float(terminal["max_range_km"]):
        raise SessionResolutionError(
            f"node {runtime_id!r} terminal mount {mount_id!r} max_range_km override "
            "exceeds the referenced terminal capability"
        )

    limits = capabilities.get("limits")
    if limits is None:
        return
    terminal_limits = terminal["limits"]
    for axis in ("azimuth_deg", "elevation_deg"):
        if float(limits[axis]["min"]) < float(terminal_limits[axis]["min"]):
            raise SessionResolutionError(
                f"node {runtime_id!r} terminal mount {mount_id!r} {axis}.min override "
                "widens the referenced terminal limits"
            )
        if float(limits[axis]["max"]) > float(terminal_limits[axis]["max"]):
            raise SessionResolutionError(
                f"node {runtime_id!r} terminal mount {mount_id!r} {axis}.max override "
                "widens the referenced terminal limits"
            )
    if float(limits["max_tracking_rate_deg_s"]) > float(terminal_limits["max_tracking_rate_deg_s"]):
        raise SessionResolutionError(
            f"node {runtime_id!r} terminal mount {mount_id!r} max_tracking_rate_deg_s "
            "override exceeds the referenced terminal limits"
        )


def _validate_payload_installations(
    runtime_id: str,
    source_node: dict[str, Any],
    site_node: dict[str, Any],
) -> None:
    mounts = {mount["id"]: int(mount["count"]) for mount in source_node.get("payloads", ())}
    installations = site_node.get("payloads") or {}
    unknown = sorted(set(installations) - set(mounts))
    if unknown:
        raise SessionResolutionError(
            f"node {runtime_id!r} installs payloads for unknown mount(s): {unknown}; "
            f"node model declares {sorted(mounts)}"
        )
    for mount_id, installation in installations.items():
        installed_count = int(installation["installed_count"])
        if installed_count > mounts[mount_id]:
            raise SessionResolutionError(
                f"node {runtime_id!r} installs {installed_count} payloads for mount "
                f"{mount_id!r}, but the referenced node model declares {mounts[mount_id]}"
            )


def _expand_space_payload_members(
    *,
    carrier: _RuntimeNode,
    source_node: dict[str, Any],
    segment_profile: str | None,
    catalog: _ResolutionCatalog,
) -> list[_RuntimeNode]:
    """Expand a space carrier's payload mounts into runtime members.

    Every mount is fully populated on a space placement (there is no
    installation map in space, exactly as space terminals install at their
    declared counts). Members ride the carrier: same segment, same orbit
    facts, same plane and slot, attached to the bus segment the mount's
    port names, with carrier-qualified identity.
    """

    members: list[_RuntimeNode] = []
    node = carrier.node
    for mount in sorted(source_node.get("payloads", ()), key=lambda entry: entry["id"]):
        payload = _load_expected(mount["payload"], catalog, "payload")
        attach = mount["attach"]
        for ordinal in range(1, int(mount["count"]) + 1):
            suffix = mount["id"] if ordinal == 1 else f"{mount['id']}{ordinal}"
            member_local = f"{node.local_node_id}-{suffix}"
            member_runtime_id = _runtime_id(node.segment_id, member_local)
            profile_ref, profile_level, profile_adapter = _effective_profile(
                described=f"payload member {member_runtime_id!r}",
                placed=mount.get("profile"),
                segment_profile=segment_profile,
                definition=payload.get("profile"),
                catalog=catalog,
                segment_id=node.segment_id,
                subject_id=member_runtime_id,
                node_id=member_runtime_id,
            )
            member_tags = set(node.tags)
            member_tags.update(mount.get("tags") or ())
            members.append(
                _RuntimeNode(
                    node=ResolvedNode(
                        node_id=member_runtime_id,
                        local_node_id=member_local,
                        segment_id=node.segment_id,
                        namespace=node.node_id,
                        placement_frame=node.placement_frame,
                        frame_id=node.frame_id,
                        central_body=node.central_body,
                        tags=tuple(sorted(member_tags)),
                        terminal_inventory=(),
                        wan_interfaces=(),
                        orbit=node.orbit,
                        forwarding=payload["forwarding"],
                        profile=profile_ref,
                        profile_level=profile_level,
                        plane=node.plane,
                        slot=node.slot,
                        clock=node.clock,
                    ),
                    plane=carrier.plane,
                    slot=carrier.slot,
                    body_facts=carrier.body_facts,
                    profile_adapter=profile_adapter,
                    ethernet_bindings=((attach, node.node_id, attach),),
                )
            )
    return members


def _ground_terminal_boresight(value: dict[str, Any]) -> TerminalBoresight:
    mode = value["mode"]
    if mode == "local_vertical":
        return TerminalBoresight(mode=mode)
    if mode == "configured_topocentric":
        return TerminalBoresight(
            mode=mode,
            configured_az_deg=float(value["azimuth_deg"]),
            configured_el_deg=float(value["elevation_deg"]),
        )
    azimuth = value["azimuth_deg"]
    elevation = value["elevation_deg"]
    return TerminalBoresight(
        mode=mode,
        min_az_deg=float(azimuth["min"]),
        max_az_deg=float(azimuth["max"]),
        min_el_deg=float(elevation["min"]),
        max_el_deg=float(elevation["max"]),
    )


def _effective_terminal_boresight(
    *,
    runtime_id: str,
    mount: dict[str, Any],
    capabilities: dict[str, Any],
    owner_kind: str,
    body_id: str,
) -> TerminalBoresight | SatGroundTerminalBoresight | None:
    declared = mount.get("boresight")
    installed = capabilities.get("boresight")
    if mount["role"] != "access":
        if declared is not None or installed is not None:
            raise SessionResolutionError(
                f"node {runtime_id!r} non-access terminal mount {mount['id']!r} "
                "must not declare an access boresight"
            )
        return None
    if declared is None and owner_kind == "satellite":
        raise SessionResolutionError(
            f"satellite {runtime_id!r} access terminal mount {mount['id']!r} "
            "requires a spacecraft boresight"
        )
    if owner_kind == "ground_station":
        if declared is not None:
            raise SessionResolutionError(
                f"ground node {runtime_id!r} access terminal mount {mount['id']!r} "
                "must declare boresight on the site installation, not the node mount"
            )
        if installed is None:
            raise SessionResolutionError(
                f"ground node {runtime_id!r} access terminal mount {mount['id']!r} "
                "requires a site installation boresight"
            )
        return _ground_terminal_boresight(installed)
    if installed is not None:
        raise SessionResolutionError(
            f"satellite {runtime_id!r} access terminal mount {mount['id']!r} "
            "must not use a ground installation boresight"
        )
    return SatGroundTerminalBoresight(target_body=body_id, mode=declared["mode"])


def _field_of_regard_deg(limits: dict[str, Any], *, access: bool) -> float:
    az = limits["azimuth_deg"]
    el = limits["elevation_deg"]
    az_span = abs(float(az["max"]) - float(az["min"]))
    el_min = float(el["min"])
    el_span = abs(float(el["max"]) - el_min)
    result = max(0.0, 2.0 * (90.0 - el_min)) if az_span >= 360.0 else max(az_span, el_span)
    return min(180.0 if access else 360.0, result)


def _terminal_blocks_for_site_node(
    runtime_id: str,
    source_node: dict[str, Any],
    site_node: dict[str, Any],
    catalog: _ResolutionCatalog,
    *,
    body_id: str,
) -> list[ResolvedTerminalBlock]:
    return _terminal_blocks_for_node(
        runtime_id,
        source_node,
        site_node["terminals"],
        catalog,
        owner_kind="ground_station",
        body_id=body_id,
    )


def _wan_interfaces_for_node(
    runtime_id: str, source_node: dict[str, Any]
) -> list[ResolvedWanInterface]:
    interfaces: list[ResolvedWanInterface] = []
    isl_index = 0
    gnd_index = 0
    counts = _installed_mount_counts(runtime_id, source_node, None)
    for mount in source_node["terminals"]:
        for _ in range(counts[mount["id"]]):
            if mount["role"] == "access":
                name = f"gnd{gnd_index}"
                gnd_index += 1
            else:
                name = f"isl{isl_index}"
                isl_index += 1
            interfaces.append(
                ResolvedWanInterface(
                    name=name,
                    owner_node_id=runtime_id,
                    terminal_id=mount["id"],
                )
            )
    return interfaces


def _wan_interfaces_for_site_node(
    runtime_id: str, source_node: dict[str, Any], site_node: dict[str, Any]
) -> list[ResolvedWanInterface]:
    interfaces: list[ResolvedWanInterface] = []
    index = 0
    counts = _installed_mount_counts(runtime_id, source_node, site_node["terminals"])
    for mount in source_node["terminals"]:
        for _ in range(counts[mount["id"]]):
            interfaces.append(
                ResolvedWanInterface(
                    name=f"term{index}",
                    owner_node_id=runtime_id,
                    terminal_id=mount["id"],
                )
            )
            index += 1
    return interfaces


# A segment's allocation key: (site id or carrier runtime id, segment id).
_SegmentKey = tuple[str, str]
# The routing domain of a session that states no routing.
_DEFAULT_DOMAIN = "default_domain"


def _origination_entries(
    item: _RuntimeNode, family: AddressFamily
) -> tuple[_SegmentKey | None, ...]:
    """One node's origination targets in one family, in authored order.

    A segment name becomes the allocation key of the segment the node joins
    under that name; ``default`` becomes None, the default route. A name
    the node does not join refuses.
    """
    targets = item.origination_targets
    names = getattr(targets, family) if targets is not None else None
    joined = {segment: (site_id, segment) for _, site_id, segment in item.ethernet_bindings}
    entries: list[_SegmentKey | None] = []
    for name in names or ():
        if name == "default":
            entries.append(None)
            continue
        key = joined.get(name)
        if key is None:
            raise SessionResolutionError(
                f"node {item.node.node_id!r} originates segment {name!r}, but is not "
                "bound or attached to it"
            )
        entries.append(key)
    return tuple(entries)


def _segment_order(item: _RuntimeNode) -> tuple[int, str]:
    """The order of a segment's members: routed environments before hosts, each by node id."""
    return (0 if item.node.forwarding == "routed" else 1, item.node.node_id)


@dataclass(frozen=True)
class _AddressPlan:
    """The address block every node and every Ethernet segment draws from."""

    blocks: Mapping[BlockKey, Mapping[AddressFamily, IpNetwork]]
    of_node: Mapping[str, BlockKey]
    of_segment: Mapping[_SegmentKey, BlockKey]

    def records(self) -> tuple[AddressBlock, ...]:
        return tuple(
            AddressBlock(body=body, domain_id=domain_id, ipv4=str(of["ipv4"]), ipv6=str(of["ipv6"]))
            for (body, domain_id), of in self.blocks.items()
        )

    def name(self, key: BlockKey) -> str:
        """How an error names a block."""
        body, domain_id = key
        return body if domain_id is None else f"{domain_id} on {body}"


def _plan_addresses(
    nodes: Sequence[_RuntimeNode], domain_members: Mapping[str, tuple[str, ...]]
) -> _AddressPlan:
    """Which network each node draws its addresses from, and the blocks that follow.

    A router draws from its routing domain. A router in several takes the first of them that has a
    router of its own on the same body: a Moon relay that the Earth's domain selects too belongs
    to the Moon. A segment draws from the domain of its first router, and a node in no domain,
    such as a host, from that of its segment.
    """
    domains_of: dict[str, list[str]] = {}
    for domain_id, members in domain_members.items():
        for node_id in members:
            domains_of.setdefault(node_id, []).append(domain_id)
    at_home = {
        (domains[0], item.node.body)
        for item in nodes
        if len(domains := domains_of.get(item.node.node_id, [])) == 1
    }
    network_of: dict[str, str | None] = {}
    members_of: dict[_SegmentKey, list[_RuntimeNode]] = {}
    for item in nodes:
        domains = domains_of.get(item.node.node_id, [])
        home = [domain_id for domain_id in domains if (domain_id, item.node.body) in at_home]
        network_of[item.node.node_id] = next(iter(home or domains), None)
        for _, site_id, segment in item.ethernet_bindings:
            members_of.setdefault((site_id, segment), []).append(item)
    of_segment: dict[_SegmentKey, BlockKey] = {}
    for key, members in members_of.items():
        ordered = sorted(members, key=_segment_order)
        networks = (network_of[item.node.node_id] for item in ordered)
        network = next((name for name in networks if name is not None), None)
        of_segment[key] = (ordered[0].node.body, network)
    of_node: dict[str, BlockKey] = {}
    for item in nodes:
        network = network_of[item.node.node_id]
        if network is None:
            attached = (of_segment[(site_id, name)] for _, site_id, name in item.ethernet_bindings)
            network = next((name for _, name in attached if name is not None), None)
        of_node[item.node.node_id] = (item.node.body, network)
    networks_by_body: dict[str, set[str | None]] = {}
    for body, network in (*of_node.values(), *of_segment.values()):
        networks_by_body.setdefault(body, set()).add(network)
    return _AddressPlan(address_blocks(networks_by_body), of_node, of_segment)


def _allocate_segment_addressing(
    nodes: list[_RuntimeNode], plan: _AddressPlan
) -> tuple[list[_RuntimeNode], tuple[ResolvedEthernetSegment, ...]]:
    """Allocate every Ethernet segment subnet and member address.

    Everything comes from the block of the segment's or the node's network
    (``_plan_addresses``). Deterministic by stable ids: a block's segments
    order by (site, segment id) and receive consecutive subnets; within a
    segment, routed environments order before hosts, each class
    sorted by node id, and receive consecutive host addresses. Every segment
    is IPv4. A segment is IPv6 exactly when a member originates it into
    IPv6: only then does it receive an IPv6 subnet and each member an IPv6
    address. Ground-placed environments receive an IPv4 loopback; an IPv6
    loopback exists only where an addressing assignment declares one.
    Symbolic origination resolves against the allocated subnets for every
    node that declares it.
    """
    segment_keys = sorted(plan.of_segment)
    ipv6_keys = {
        key for item in nodes for key in _origination_entries(item, "ipv6") if key is not None
    }
    subnet_by_key: dict[_SegmentKey, dict[AddressFamily, Any]] = {key: {} for key in segment_keys}
    for family in ADDRESS_FAMILIES:
        subnets = {
            block: segment_subnets(by_family[family], family)
            for block, by_family in plan.blocks.items()
        }
        for key in segment_keys:
            if family == "ipv6" and key not in ipv6_keys:
                continue
            block = plan.of_segment[key]
            try:
                subnet_by_key[key][family] = next(subnets[block])
            except StopIteration:
                raise SessionResolutionError(
                    f"the {family} address block of {plan.name(block)}, "
                    f"{plan.blocks[block][family]}, has no network left for segment "
                    f"{key[0]}/{key[1]}"
                ) from None

    members_by_key: dict[_SegmentKey, list[_RuntimeNode]] = {}
    for item in nodes:
        for _, site_id, segment in item.ethernet_bindings:
            members_by_key.setdefault((site_id, segment), []).append(item)

    address_by_node_segment: dict[tuple[str, _SegmentKey], ResolvedInterfaceAddress] = {}
    for key, members in members_by_key.items():
        hosts = {family: subnet.hosts() for family, subnet in subnet_by_key[key].items()}
        for item in sorted(members, key=_segment_order):
            try:
                allocated = {
                    family: f"{next(family_hosts)}/{SEGMENT_PREFIX[family]}"
                    for family, family_hosts in hosts.items()
                }
            except StopIteration:
                raise SessionResolutionError(
                    f"segment {key[0]}/{key[1]} has more members than its allocated subnet holds"
                ) from None
            address_by_node_segment[(item.node.node_id, key)] = ResolvedInterfaceAddress(
                **allocated
            )

    lo_ipv4 = _free_loopbacks(nodes, plan)

    next_nodes: list[_RuntimeNode] = []
    for item in sorted(nodes, key=lambda entry: entry.node.node_id):
        update: dict[str, Any] = {}
        if item.ethernet_bindings:
            update["interfaces"] = ResolvedNodeInterfaces(
                lo0=ResolvedInterfaceAddress(
                    ipv4=f"{next(lo_ipv4[plan.of_node[item.node.node_id]])}/32"
                ),
                ethernet={
                    interface: address_by_node_segment[(item.node.node_id, (site_id, segment))]
                    for interface, site_id, segment in item.ethernet_bindings
                },
            )
        originated = _resolve_origination(item, subnet_by_key)
        if originated is not None:
            update["originated_prefixes"] = originated
        next_nodes.append(
            replace(item, node=item.node.model_copy(update=update)) if update else item
        )
    order = {item.node.node_id: index for index, item in enumerate(nodes)}
    next_nodes.sort(key=lambda entry: order[entry.node.node_id])

    segment_records = tuple(
        ResolvedEthernetSegment(
            scope_id=key[0],
            segment_id=key[1],
            ipv4_subnet=str(subnet_by_key[key]["ipv4"]),
            ipv6_subnet=(str(subnet_by_key[key]["ipv6"]) if "ipv6" in subnet_by_key[key] else None),
            members=tuple(
                ResolvedSegmentMember(node_id=item.node.node_id, interface=interface)
                for item in sorted(members_by_key[key], key=_segment_order)
                for interface, site_id, segment in item.ethernet_bindings
                if (site_id, segment) == key
            ),
        )
        for key in segment_keys
    )
    return next_nodes, segment_records


def _resolve_origination(
    item: _RuntimeNode,
    subnet_by_key: dict[_SegmentKey, dict[AddressFamily, Any]],
) -> ResolvedOriginatedPrefixes | None:
    """One node's origination as literal prefixes, repeats collapsed."""
    resolved: dict[AddressFamily, list[str]] = {}
    for family in ADDRESS_FAMILIES:
        prefixes: list[str] = []
        for key in _origination_entries(item, family):
            prefix = DEFAULT_ROUTE[family] if key is None else str(subnet_by_key[key][family])
            if prefix not in prefixes:
                prefixes.append(prefix)
        if prefixes:
            resolved[family] = prefixes
    if not resolved:
        return None
    return ResolvedOriginatedPrefixes.model_validate(resolved)


def _apply_addressing(
    cfg: SegmentSessionConfig,
    runtime_nodes: tuple[_RuntimeNode, ...],
    plan: _AddressPlan,
) -> tuple[_RuntimeNode, ...]:
    nodes = list(runtime_nodes)
    if cfg.addressing is not None and cfg.addressing.loopbacks:
        for assignment in cfg.addressing.loopbacks:
            selected = _eval_node_selector(assignment.applies_to, tuple(nodes))
            if not selected:
                raise SessionResolutionError(
                    f"address pool assignment {assignment.id!r} matched zero nodes"
                )
            # An explicit assignment owns the families it pools: every
            # selected node's pooled family is allocated from the pool,
            # replacing any resolver default. Addresses already present
            # elsewhere in the session are excluded from the pool walk so
            # no router identity is minted twice.
            reserved_ipv4, reserved_ipv6 = _existing_loopback_addresses(
                [
                    item
                    for item in nodes
                    if item.node.node_id not in {sel.node.node_id for sel in selected}
                ]
            )
            by_id = {item.node.node_id: item for item in selected}
            ipv4_ids = list(by_id) if assignment.ipv4_pool is not None else []
            ipv6_ids = list(by_id) if assignment.ipv6_pool is not None else []
            ipv4_by_id = dict(
                zip(
                    ipv4_ids,
                    _allocate_pool_addresses(
                        assignment.ipv4_pool,
                        assignment.prefix_length,
                        count=len(ipv4_ids),
                        assignment_id=assignment.id,
                        reserved=reserved_ipv4,
                    ),
                    strict=True,
                )
                if ipv4_ids
                else ()
            )
            ipv6_by_id = dict(
                zip(
                    ipv6_ids,
                    _allocate_pool_addresses(
                        assignment.ipv6_pool,
                        assignment.prefix_length,
                        count=len(ipv6_ids),
                        assignment_id=assignment.id,
                        reserved=reserved_ipv6,
                    ),
                    strict=True,
                )
                if ipv6_ids
                else ()
            )
            allocated = {
                node_id: ResolvedInterfaceAddress(
                    ipv4=ipv4_by_id.get(node_id), ipv6=ipv6_by_id.get(node_id)
                )
                for node_id in by_id
                if node_id in ipv4_by_id or node_id in ipv6_by_id
            }
            next_nodes: list[_RuntimeNode] = []
            for item in nodes:
                loopback = allocated.get(item.node.node_id)
                if loopback is None:
                    next_nodes.append(item)
                    continue
                current = item.node.interfaces
                if current is not None:
                    merged_lo0 = _merge_loopback_assignment(
                        current.lo0,
                        loopback,
                        ipv4_pool=assignment.ipv4_pool,
                        ipv6_pool=assignment.ipv6_pool,
                    )
                    next_nodes.append(
                        replace(
                            item,
                            node=item.node.model_copy(
                                update={
                                    "interfaces": current.model_copy(update={"lo0": merged_lo0})
                                }
                            ),
                        )
                    )
                    continue
                next_nodes.append(
                    replace(
                        item,
                        node=item.node.model_copy(
                            update={"interfaces": ResolvedNodeInterfaces(lo0=loopback)}
                        ),
                    )
                )
            nodes = next_nodes

    nodes = _apply_default_generated_space_loopbacks(nodes, plan)

    missing = sorted(
        item.node.node_id
        for item in nodes
        if item.node.forwarding == "routed" and item.node.interfaces is None
    )
    if missing:
        raise SessionResolutionError(
            f"routed nodes require lo0 addressing from placement or addressing.loopbacks: {missing}"
        )
    return tuple(nodes)


def _apply_default_generated_space_loopbacks(
    nodes: list[_RuntimeNode], plan: _AddressPlan
) -> list[_RuntimeNode]:
    """Assign resolver-owned IPv4 loopbacks to generated routed space nodes.

    Placed ground routers get their loopback from the site placement.
    Generated constellation nodes have no site placement, but a router
    needs one stable IPv4 loopback for its unnumbered WAN interfaces and
    its routing identity. A routed satellite that no assignment gives an
    IPv4 loopback receives one here, deterministically in resolved node
    order, beside any IPv6 loopback an assignment declared. No IPv6
    loopback is ever assigned here. Missing placement data for non-space
    nodes is not masked.
    """

    lo_ipv4 = _free_loopbacks(nodes, plan)

    next_nodes: list[_RuntimeNode] = []
    for item in nodes:
        node = item.node
        interfaces = node.interfaces
        if (
            node.forwarding != "routed"
            or node.placement_frame != "orbit"
            or (interfaces is not None and interfaces.lo0.ipv4 is not None)
        ):
            next_nodes.append(item)
            continue
        ipv4 = f"{next(lo_ipv4[plan.of_node[node.node_id]])}/32"
        if interfaces is None:
            interfaces = ResolvedNodeInterfaces(lo0=ResolvedInterfaceAddress(ipv4=ipv4))
        else:
            interfaces = interfaces.model_copy(
                update={"lo0": interfaces.lo0.model_copy(update={"ipv4": ipv4})}
            )
        next_nodes.append(replace(item, node=node.model_copy(update={"interfaces": interfaces})))
    return next_nodes


def _existing_loopback_addresses(
    nodes: list[_RuntimeNode],
) -> tuple[set[ipaddress.IPv4Address], set[ipaddress.IPv6Address]]:
    ipv4: set[ipaddress.IPv4Address] = set()
    ipv6: set[ipaddress.IPv6Address] = set()
    for item in nodes:
        interfaces = item.node.interfaces
        if interfaces is None:
            continue
        if interfaces.lo0.ipv4 is not None:
            ipv4.add(ipaddress.ip_interface(interfaces.lo0.ipv4).ip)
        if interfaces.lo0.ipv6 is not None:
            ipv6.add(ipaddress.ip_interface(interfaces.lo0.ipv6).ip)
    return ipv4, ipv6


def _free_loopbacks(
    nodes: list[_RuntimeNode], plan: _AddressPlan
) -> dict[BlockKey, Iterator[ipaddress.IPv4Address]]:
    """The IPv4 loopbacks each address block still has, given what the nodes already hold."""
    held, _ = _existing_loopback_addresses(nodes)

    def free(key: BlockKey, addresses: ipaddress.IPv4Network) -> Iterator[ipaddress.IPv4Address]:
        for address in addresses.hosts():
            if address not in held:
                yield address
        raise SessionResolutionError(
            f"the loopbacks of {plan.name(key)}, {addresses}, are all taken"
        )

    return {key: free(key, loopback_range(of["ipv4"])) for key, of in plan.blocks.items()}


def _merge_loopback_assignment(
    current: ResolvedInterfaceAddress,
    allocated: ResolvedInterfaceAddress,
    *,
    ipv4_pool: str | None,
    ipv6_pool: str | None,
) -> ResolvedInterfaceAddress:
    """An explicit assignment owns the families it pools.

    Every loopback in the session is resolver-allocated; a family the
    assignment pools replaces what the node holds, and a family it does
    not pool keeps it.
    """
    return ResolvedInterfaceAddress(
        ipv4=allocated.ipv4 if ipv4_pool is not None else current.ipv4,
        ipv6=allocated.ipv6 if ipv6_pool is not None else current.ipv6,
    )


def _allocate_pool_addresses(
    pool: str,
    prefix_length: int | None,
    *,
    count: int,
    assignment_id: str,
    reserved: set[ipaddress.IPv4Address] | set[ipaddress.IPv6Address] = frozenset(),
) -> list[str]:
    if prefix_length is None:
        raise SessionResolutionError(
            f"address pool assignment {assignment_id!r} requires prefix_length"
        )
    network = ipaddress.ip_network(pool, strict=False)
    max_prefix = network.max_prefixlen
    if prefix_length < network.prefixlen or prefix_length > max_prefix:
        raise SessionResolutionError(
            f"address pool assignment {assignment_id!r} prefix_length {prefix_length} "
            f"is outside pool {pool}"
        )
    subnet_size = 1 << (max_prefix - prefix_length)
    available = network.num_addresses // subnet_size
    start = int(network.network_address)
    if prefix_length == max_prefix and network.num_addresses > 2:
        start += 1
        available -= 2
    addresses: list[str] = []
    offset = 0
    while len(addresses) < count:
        if offset >= available:
            raise SessionResolutionError(
                f"address pool assignment {assignment_id!r} needs {count} address(es), "
                f"but pool {pool}/{prefix_length} has only "
                f"{len(addresses)} free after reserved/authored addresses"
            )
        address = ipaddress.ip_address(start + offset * subnet_size)
        offset += 1
        if address not in network:
            raise SessionResolutionError(
                f"address pool assignment {assignment_id!r} allocated {address} outside {pool}"
            )
        if address in reserved:
            continue
        addresses.append(f"{address}/{prefix_length}")
    return addresses


def _merge_originated_prefixes(*sources):
    """Combine symbolic origination intent from any authoring levels.

    Sources are dicts or None; entries combine additively and repeats
    collapse at resolution.
    """
    from nodalarc.models.segments import OriginatedPrefixes

    data: dict[str, list[str]] = {}
    for source in reversed(sources):
        if not source:
            continue
        for family in ADDRESS_FAMILIES:
            if source.get(family):
                data.setdefault(family, []).extend(source[family])
    if not data:
        return None
    return OriginatedPrefixes.model_validate(data)


def _resolve_link_rule(rule: LinkRule, runtime_nodes: tuple[_RuntimeNode, ...]) -> ResolvedLinkRule:
    endpoints: list[ResolvedEndpoint] = []
    endpoint_nodes: list[tuple[ResolvedNode, ...]] = []
    for endpoint in rule.endpoints:
        terminal_role = endpoint_terminal_role(endpoint.terminal)
        terminal_medium = _endpoint_terminal_medium(endpoint.terminal)
        terminal_mount = _endpoint_terminal_mount(endpoint.terminal)
        selected = _eval_node_selector(endpoint.select, runtime_nodes)
        if not selected:
            raise SessionResolutionError(f"link rule {rule.id!r} selector matched zero nodes")
        matching_blocks = {
            item.node.node_id: tuple(
                block
                for block in item.node.terminal_inventory
                if _terminal_matches(block, endpoint.terminal)
            )
            for item in selected
        }
        compatible = [item for item in selected if matching_blocks[item.node.node_id]]
        if not compatible:
            raise SessionResolutionError(
                f"link rule {rule.id!r} terminal selector matched zero compatible mounts"
            )
        distinct_mounts = sorted(
            {
                block.terminal_id
                for item in compatible
                for block in matching_blocks[item.node.node_id]
            }
        )
        if terminal_mount is None and len(distinct_mounts) > 1:
            raise SessionResolutionError(
                f"link rule {rule.id!r} terminal selector matches multiple terminal mounts "
                f"{distinct_mounts}; select one exact mount"
            )
        matched_media = sorted(
            {block.medium for item in compatible for block in matching_blocks[item.node.node_id]}
        )
        if len(matched_media) != 1:
            raise SessionResolutionError(
                f"link rule {rule.id!r} terminal selector matches multiple terminal media "
                f"{matched_media}; select one compatible medium"
            )
        terminal_medium = matched_media[0]
        # Endpoint coherence: every selected node must share at least one
        # segment label. A node's labels are its segment plus its placement
        # groups — a shared site legitimately answers for every group that
        # placed it, so a {segment: leo_b_ground} endpoint may include a site
        # whose primary segment is leo_a_ground.
        label_sets = [{item.node.segment_id, *item.node.placement_groups} for item in compatible]
        common_labels = set.intersection(*label_sets)
        if not common_labels:
            spanned = sorted({item.node.segment_id for item in compatible})
            raise SessionResolutionError(
                f"link rule {rule.id!r} endpoint selector spans unrelated segments: {spanned}"
            )
        primary_segments = {item.node.segment_id for item in compatible}
        endpoint_segment = next(
            iter(sorted(common_labels & primary_segments) or sorted(common_labels))
        )
        endpoints.append(
            ResolvedEndpoint(
                segment_id=endpoint_segment,
                terminal_role=terminal_role,
                terminal_medium=terminal_medium,
                terminal_id=terminal_mount,
                min_elevation_deg=endpoint.min_elevation_deg,
                node_ids=tuple(item.node.node_id for item in compatible),
            )
        )
        endpoint_nodes.append(tuple(item.node for item in compatible))
    if endpoints[0].terminal_medium != endpoints[1].terminal_medium:
        raise SessionResolutionError(
            f"link rule {rule.id!r} selects incompatible terminal media: "
            f"endpoint 0={endpoints[0].terminal_medium!r}, "
            f"endpoint 1={endpoints[1].terminal_medium!r}"
        )
    kind = _derive_link_label(rule.id, endpoints, endpoint_nodes)
    for endpoint_index, (authored, nodes) in enumerate(
        zip(rule.endpoints, endpoint_nodes, strict=True)
    ):
        if authored.min_elevation_deg is None:
            continue
        if kind != "access":
            raise SessionResolutionError(
                f"link rule {rule.id!r} endpoint {endpoint_index} declares min_elevation_deg, "
                "but the field is valid only on the ground endpoint of an access rule"
            )
        non_ground = sorted(node.node_id for node in nodes if node.placement_frame != "surface")
        if non_ground:
            raise SessionResolutionError(
                f"link rule {rule.id!r} endpoint {endpoint_index} declares min_elevation_deg "
                f"for non-ground node(s): {non_ground}; the field is valid only on the ground "
                "endpoint of an access rule"
            )
    return ResolvedLinkRule(
        rule_id=rule.id,
        kind=kind,
        enabled=rule.enabled,
        endpoints=(endpoints[0], endpoints[1]),
        topology=rule.topology,
        constraints=rule.constraints,
        tags=tuple(rule.tags or ()),
    )


def _check_node_workloads(
    runtime_nodes: tuple[_RuntimeNode, ...],
    support: RuntimeSupport,
) -> None:
    """Refuse a node whose workload adapter the runtime does not register.

    Its forwarding class is its node definition's, gated with that object.
    """
    unsupported: list[UnsupportedFeature] = []
    for item in runtime_nodes:
        adapter = item.profile_adapter
        if adapter is not None and (feature := support.check_workload_adapter(adapter)):
            unsupported.append(feature)
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _refuse_forwarding_nodes_without_adapter(runtime_nodes: tuple[_RuntimeNode, ...]) -> None:
    """A node that forwards between subnets needs its loopback and WAN links
    configured by its engine. The profile's adapter renders those resolved
    facts for the engine to apply; a profile with no adapter has no engine
    that can, so its links would come up carrying nothing. A host on a LAN is
    different: the Node Agent gives it its address and default route.
    """
    unsupported = [
        UnsupportedFeature(
            category=FeatureCategory.WORKLOAD_ADAPTER,
            value=f"{item.node.node_id}:{item.node.profile}",
            message=(
                f"node {item.node.node_id!r} forwards between subnets, but its profile "
                f"{item.node.profile!r} names no adapter to configure its loopback and "
                "WAN links"
            ),
            support_note="future runtime capability",
        )
        for item in runtime_nodes
        if item.node.forwarding == "routed" and item.profile_adapter is None
    ]
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _routing_adapters(runtime_nodes: tuple[_RuntimeNode, ...]) -> dict[str, str]:
    """Each node whose profile's adapter renders routing, with that adapter."""
    return {
        item.node.node_id: adapter
        for item in runtime_nodes
        if (adapter := item.profile_adapter) is not None and adapter_renders_routing(adapter)
    }


def _check_domain_members(
    domain: ResolvedRoutingDomain,
    routers: list[_RuntimeNode],
    adapters: dict[str, str],
) -> None:
    """Refuse a domain whose selected routers' adapters cannot render it.

    Each router is checked against its own adapter's declaration, with the
    address families the session gives it; a union across adapters cannot
    establish one node's support.
    """
    by_adapter: dict[str, dict[str, frozenset[AddressFamily]]] = {}
    for item in routers:
        by_adapter.setdefault(adapters[item.node.node_id], {})[item.node.node_id] = (
            item.node.address_families
        )
    unsupported = [
        feature
        for adapter, members in sorted(by_adapter.items())
        for feature in check_routing_members(
            domain_id=domain.domain_id,
            protocol=domain.protocol,
            capabilities=domain.capabilities,
            bfd=domain.timers.bfd,
            adapter=adapter,
            members=members,
        )
    ]
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _domain_members(
    cfg: SegmentSessionConfig, runtime_nodes: tuple[_RuntimeNode, ...]
) -> dict[str, tuple[str, ...]]:
    """The participants of each routing domain, in declared order of the domains.

    A routing domain's participants are the nodes it selects whose profile's
    adapter renders routing: they run the domain's protocol. A selected node
    that runs no routing is inside the domain without participating.
    Participation alone does not make a router; a router also forwards
    between subnets.
    """
    adapters = _routing_adapters(runtime_nodes)
    if cfg.routing is None:
        # With routing omitted, the default domain holds the nodes that run a
        # routing workload. A session in which no node does runs no routing at
        # all.
        return {_DEFAULT_DOMAIN: tuple(sorted(adapters))} if adapters else {}
    members: dict[str, tuple[str, ...]] = {}
    for domain in cfg.routing.domains:
        selected_ids: set[str] = set()
        for selector in domain.selectors:
            selected_ids.update(
                item.node.node_id for item in _eval_node_selector(selector, runtime_nodes)
            )
        if not selected_ids:
            raise SessionResolutionError(f"routing domain {domain.id!r} matched zero nodes")
        members[domain.id] = tuple(sorted(selected_ids & set(adapters)))
        if not members[domain.id]:
            raise SessionResolutionError(
                f"routing domain {domain.id!r} selects no node that runs a routing workload"
            )
    return members


def _resolve_routing_domains(
    cfg: SegmentSessionConfig,
    runtime_nodes: tuple[_RuntimeNode, ...],
    members: Mapping[str, tuple[str, ...]],
) -> list[ResolvedRoutingDomain]:
    """The session's routing domains. Each participant's adapter must render its domains."""
    adapters = _routing_adapters(runtime_nodes)
    if cfg.routing is None:
        if not members:
            return []
        default_domain = ResolvedRoutingDomain(
            domain_id=_DEFAULT_DOMAIN,
            protocol="isis",
            timers=_effective_routing_timers("isis", None),
            node_ids=members[_DEFAULT_DOMAIN],
            capabilities=(),
            area_assignment=None,
        )
        _check_domain_members(
            default_domain,
            [item for item in runtime_nodes if item.node.node_id in adapters],
            adapters,
        )
        return [default_domain]
    domains: list[ResolvedRoutingDomain] = []
    for domain in cfg.routing.domains:
        capabilities = [
            capability
            for capability in ROUTING_CAPABILITIES
            if domain.capabilities is not None
            and getattr(domain.capabilities, capability) is not None
        ]
        member_ids = set(members[domain.id])
        participants = [item for item in runtime_nodes if item.node.node_id in member_ids]
        _validate_area_assignment(domain, tuple(item.node for item in participants))
        resolved_domain = ResolvedRoutingDomain(
            domain_id=domain.id,
            protocol=domain.protocol,
            timers=_effective_routing_timers(domain.protocol, domain.timers),
            node_ids=members[domain.id],
            capabilities=tuple(capabilities),
            area_assignment=domain.area_assignment,
        )
        _check_domain_members(resolved_domain, participants, adapters)
        domains.append(resolved_domain)
    _validate_routing_domain_partition(domains, runtime_nodes)
    _check_router_domains(domains, runtime_nodes, adapters)
    return domains


def _check_router_domains(
    domains: list[ResolvedRoutingDomain],
    runtime_nodes: tuple[_RuntimeNode, ...],
    adapters: dict[str, str],
) -> None:
    """Refuse a router in more domains of a protocol than its adapter renders."""
    memberships: dict[str, list[tuple[str, str]]] = {}
    for domain in domains:
        for node_id in domain.node_ids:
            memberships.setdefault(node_id, []).append((domain.domain_id, domain.protocol))
    by_adapter: dict[str, dict[str, tuple[tuple[str, str], ...]]] = {}
    for item in runtime_nodes:
        if item.node.node_id in memberships:
            by_adapter.setdefault(adapters[item.node.node_id], {})[item.node.node_id] = tuple(
                memberships[item.node.node_id]
            )
    unsupported = [
        feature
        for adapter, routers in sorted(by_adapter.items())
        for feature in check_router_domains(adapter=adapter, routers=routers)
    ]
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _validate_area_assignment(
    domain: RoutingDomain,
    selected_nodes: tuple[ResolvedNode, ...],
) -> None:
    assignment = domain.area_assignment
    if assignment is None or assignment.strategy == "flat":
        return

    satellites = tuple(node for node in selected_nodes if node.placement_frame == "orbit")
    if assignment.strategy in {"per_plane", "stripe"} and not satellites:
        raise SessionResolutionError(
            f"{assignment.strategy} area assignment in domain {domain.id!r} requires "
            "at least one selected satellite"
        )
    unaddressable_satellites = sorted(node.node_id for node in satellites if node.plane is None)
    if unaddressable_satellites:
        raise SessionResolutionError(
            f"{assignment.strategy} area assignment in domain {domain.id!r} cannot target "
            "satellite(s) "
            f"without a resolved plane: {unaddressable_satellites}"
        )
    selected_planes = {node.plane for node in satellites if node.plane is not None}

    if assignment.strategy in {"per_plane", "stripe"}:
        if assignment.strategy == "per_plane":
            highest_area_index = max(selected_planes) + 1
        else:
            planes_per_stripe = assignment.planes_per_stripe
            if planes_per_stripe is None:
                raise SessionResolutionError(
                    f"stripe area assignment in domain {domain.id!r} declares no planes_per_stripe"
                )
            highest_area_index = max(selected_planes) // planes_per_stripe + 1
        maximum = 255 if domain.protocol == "ospf" else 9999
        if highest_area_index > maximum:
            raise SessionResolutionError(
                f"{assignment.strategy} area assignment in domain {domain.id!r} derives "
                f"area index {highest_area_index}, exceeding the {domain.protocol} "
                f"derived-area limit {maximum}"
            )
        return

    if assignment.strategy != "explicit":
        raise SessionResolutionError(
            f"unsupported area assignment strategy {assignment.strategy!r}"
        )

    ground_by_local_id = {
        node.local_node_id: node for node in selected_nodes if node.placement_frame == "surface"
    }
    plane_owner: dict[int, str] = {}
    ground_owner: dict[str, str] = {}
    for mapping in assignment.assignments or ():
        for plane in mapping.planes or ():
            if plane not in selected_planes:
                raise SessionResolutionError(
                    f"explicit area assignment in domain {domain.id!r} targets plane {plane}, "
                    "but that plane is not selected into the domain"
                )
            if existing := plane_owner.get(plane):
                raise SessionResolutionError(
                    f"explicit area assignment in domain {domain.id!r} maps plane {plane} "
                    f"more than once ({existing!r}, {mapping.area_id!r})"
                )
            plane_owner[plane] = mapping.area_id

        ground_targets = mapping.ground_stations
        if ground_targets is None:
            continue
        if ground_targets == "all":
            target_ids = tuple(ground_by_local_id)
            if not target_ids:
                raise SessionResolutionError(
                    f"explicit area assignment in domain {domain.id!r} targets all ground "
                    "stations, but the domain contains none"
                )
        else:
            unknown = sorted(set(ground_targets) - set(ground_by_local_id))
            if unknown:
                raise SessionResolutionError(
                    f"explicit area assignment in domain {domain.id!r} targets unknown ground "
                    f"station local_node_id value(s): {unknown}"
                )
            target_ids = ground_targets
        for local_node_id in target_ids:
            if existing := ground_owner.get(local_node_id):
                raise SessionResolutionError(
                    f"explicit area assignment in domain {domain.id!r} maps ground station "
                    f"{local_node_id!r} more than once ({existing!r}, {mapping.area_id!r})"
                )
            ground_owner[local_node_id] = mapping.area_id

    missing_planes = sorted(selected_planes - set(plane_owner))
    if missing_planes:
        raise SessionResolutionError(
            f"explicit area assignment in domain {domain.id!r} has no mapping for "
            f"selected plane(s): {missing_planes}"
        )


def _effective_routing_timers(
    protocol: str,
    timers: RoutingTimers | None,
) -> RoutingTimers:
    effective = timers or RoutingTimers()
    if protocol != "isis":
        return effective
    spf = effective.spf
    return effective.model_copy(
        update={
            "spf": spf.model_copy(
                update={
                    "holddown_ms": 2000 if spf.holddown_ms is None else spf.holddown_ms,
                    "time_to_learn_ms": (
                        500 if spf.time_to_learn_ms is None else spf.time_to_learn_ms
                    ),
                }
            )
        }
    )


def _derive_host_attachments(
    runtime_nodes: tuple[_RuntimeNode, ...],
    routing_domains: tuple[ResolvedRoutingDomain, ...],
) -> tuple[_RuntimeNode, ...]:
    """Derive substrate attachment facts for host-forwarding nodes.

    A host node attaches to the segment its allocated Ethernet address
    names; its gateway is a router holding an address on that same subnet:
    a node that forwards between subnets (``routed``) and participates in a
    routing domain. With more than one router on the segment the lowest node
    id is the gateway, deterministically. On an IPv6 segment the host's
    IPv6 address and the same gateway's IPv6 address on the segment join
    the attachment. Host attachment is substrate configuration derived
    from allocation and routing participation; nothing here is a protocol
    decision.
    """
    routers = router_node_ids(tuple(item.node for item in runtime_nodes), routing_domains)
    router_segment_ports: list[tuple[str, Any, ResolvedInterfaceAddress]] = []
    for item in runtime_nodes:
        node = item.node
        if node.node_id not in routers or node.interfaces is None:
            continue
        for address in node.interfaces.ethernet.values():
            if address.ipv4:
                router_segment_ports.append(
                    (node.node_id, ipaddress.ip_interface(address.ipv4), address)
                )
    router_segment_ports.sort(key=lambda entry: entry[0])

    next_nodes: list[_RuntimeNode] = []
    for item in runtime_nodes:
        node = item.node
        if node.forwarding != "host":
            next_nodes.append(item)
            continue
        ethernet = dict(node.interfaces.ethernet) if node.interfaces is not None else {}
        attach_entry = next(
            ((name, address) for name, address in sorted(ethernet.items()) if address.ipv4),
            None,
        )
        if attach_entry is None:
            if node.placement_frame == "surface":
                raise SessionResolutionError(
                    f"host node {node.node_id!r} requires segment addressing from placement"
                )
            # A host-forwarding space node is valid structural grammar with
            # no derivable segment attachment; it resolves without one, and
            # any consumer that needs attachment facts refuses it there.
            next_nodes.append(item)
            continue
        interface_name, host_address = attach_entry
        host_port = ipaddress.ip_interface(host_address.ipv4)
        gateway = next(
            (
                (gateway_id, gateway_port, gateway_address)
                for gateway_id, gateway_port, gateway_address in router_segment_ports
                if gateway_port.network == host_port.network
            ),
            None,
        )
        if gateway is None:
            raise SessionResolutionError(
                f"host node {node.node_id!r} has no router on its segment {host_port.network}"
            )
        gateway_id, gateway_port, gateway_address = gateway
        gateway_ipv6 = None
        if host_address.ipv6 is not None:
            if gateway_address.ipv6 is None:
                raise SessionResolutionError(
                    f"host node {node.node_id!r} is IPv6 on segment {host_port.network}, "
                    f"but its gateway {gateway_id!r} holds no IPv6 address there"
                )
            gateway_ipv6 = str(ipaddress.ip_interface(gateway_address.ipv6).ip)
        attached = node.model_copy(
            update={
                "host_attachment": ResolvedHostAttachment(
                    interface=interface_name,
                    ipv4=str(host_port),
                    gateway_ipv4=str(gateway_port.ip),
                    ipv6=host_address.ipv6,
                    gateway_ipv6=gateway_ipv6,
                    gateway_node_id=gateway_id,
                )
            }
        )
        next_nodes.append(replace(item, node=attached))
    return tuple(next_nodes)


def _validate_routing_domain_partition(
    domains: list[ResolvedRoutingDomain],
    runtime_nodes: tuple[_RuntimeNode, ...],
) -> None:
    """Every node running a routing workload participates in a routing domain.

    A node whose profile's adapter renders routing and that no domain selects
    would run a routing stack with nothing to render. A router may
    participate in any number of domains.
    """
    participants = {node_id for domain in domains for node_id in domain.node_ids}
    missing = sorted(
        item.node.node_id
        for item in runtime_nodes
        if adapter_renders_routing(item.profile_adapter) and item.node.node_id not in participants
    )
    if missing:
        raise SessionResolutionError(
            f"every routing workload must participate in a routing domain; "
            f"{len(missing)} node{'s run' if len(missing) != 1 else ' runs'} routing in no domain "
            f"(e.g. {', '.join(missing[:3])})"
        )


def _refuse_divergent_bfd_on_shared_interfaces(resolved: ResolvedSession) -> None:
    """Refuse an interface whose domains declare different BFD timers.

    Single-hop BFD selects a session by source address, destination address
    and interface (RFC 5881), so every routing protocol on an interface
    shares one BFD session with each neighbor. The domains that enable BFD on
    one interface of a router must declare the same BFD timers.
    """
    domains_by_id = {domain.domain_id: domain for domain in resolved.routing_domains}
    conflicts: list[str] = []
    for node_id, interfaces_by_domain in resolved.domain_interfaces_by_node().items():
        bfd_domains: dict[str, list[str]] = {}
        for domain_id, interfaces in interfaces_by_domain.items():
            if domains_by_id[domain_id].timers.bfd.enabled:
                for interface in interfaces:
                    bfd_domains.setdefault(interface, []).append(domain_id)
        for interface, domain_ids in sorted(bfd_domains.items()):
            if len({domains_by_id[domain_id].timers.bfd for domain_id in domain_ids}) > 1:
                conflicts.append(f"{node_id} {interface} ({', '.join(domain_ids)})")
    if conflicts:
        shown = "; ".join(conflicts[:5])
        more = f" and {len(conflicts) - 5} more" if len(conflicts) > 5 else ""
        raise SessionResolutionError(
            f"routing domains declare different BFD timers on shared interfaces: {shown}{more}; "
            "every protocol on an interface shares one BFD session with each neighbor, so "
            "domains enabling BFD on one interface must declare the same BFD timers"
        )


def _refuse_instances_that_would_become_one(resolved: ResolvedSession) -> None:
    """Refuse two IS-IS instances, or two OSPF instances, whose routers would find each other.

    An interface that can carry a link inside its instance runs the instance's protocol, also while
    it carries a link to a router of another instance. When that router's interface does the same,
    the two become neighbors and the two instances one. So they do on an Ethernet segment with two
    routers of each. OSPF routers ignore each other when their timers or areas differ; IS-IS routers
    do not.
    """
    domains = {
        domain.domain_id: domain
        for domain in resolved.routing_domains
        if domain.protocol in LINK_STATE_PROTOCOLS
    }
    runs: dict[tuple[str, str], set[str]] = {}
    for node_id, names_by_domain in resolved.domain_interfaces_by_node().items():
        for domain_id, names in names_by_domain.items():
            for name in names if domain_id in domains else ():
                runs.setdefault((node_id, name), set()).add(domain_id)

    nodes = {node.node_id: node for node in resolved.nodes}

    def heard_by(domain_id: str) -> tuple[object, ...]:
        """What a router compares before it takes another as a neighbor."""
        domain = domains[domain_id]
        if domain.protocol != "ospf":
            return (domain.protocol,)
        timers = domain.timers
        area = domain.area_id_for(nodes[domain.node_ids[0]])
        return (domain.protocol, timers.hello_interval_s, timers.hold_interval_s, area)

    def refuse(one: str, other: str, where: str) -> None:
        if one != other and heard_by(one) == heard_by(other):
            raise SessionResolutionError(
                f"routing domains {one!r} and {other!r} both run {domains[one].protocol} {where}, "
                "where their routers would become neighbors and the two domains one; give the link "
                "rule or the site network that joins them interfaces that carry nothing else"
            )

    for pair, ends in resolved.candidate_interfaces().items():
        first, second = (
            sorted({d for name in names for d in runs.get((node_id, name), ())})
            for node_id, names in zip(pair, ends, strict=True)
        )
        for one, other in product(first, second):
            refuse(one, other, f"on a terminal that can link {pair[0]!r} to {pair[1]!r}")
    for segment in resolved.ethernet_segments:
        here = {member.node_id for member in segment.members}
        active = sorted(d for d in domains if len(here.intersection(domains[d].node_ids)) > 1)
        for one, other in combinations(active, 2):
            refuse(one, other, f"on Ethernet segment {segment.scope_id}/{segment.segment_id}")


def _refuse_routing_beyond_adapter_limits(
    resolved: ResolvedSession, workload_profiles: Mapping[str, Profile]
) -> None:
    """Refuse links of fixed pairs and prefix-SID indices outside what each router's
    adapter declares it renders.

    Each domain member's home interfaces in the domain are checked against its
    own adapter's link rate floor for the domain's protocol, at the transmit
    rate of the member's terminal on the link, and a segment-routing
    domain's indices against the member's adapter's capacity.
    """
    nodes = {node.node_id: node for node in resolved.nodes}
    home_interfaces: dict[str, set[str]] = {}
    for candidate in resolved.link_candidates:
        for node_id, home in zip(candidate.pair, candidate.home_interfaces, strict=True):
            if home is not None:
                home_interfaces.setdefault(node_id, set()).add(home)
    interfaces_by_node = resolved.domain_interfaces_by_node()
    sid_indices = resolved.sid_index_by_domain()
    unsupported: list[UnsupportedFeature] = []
    for domain in resolved.routing_domains:
        links: dict[str, dict[tuple[str, str], float]] = {}
        indices: dict[str, dict[str, int]] = {}
        for node_id in domain.node_ids:
            node = nodes[node_id]
            adapter = workload_profiles[node.profile].adapter
            if adapter is None:
                raise SessionResolutionError(
                    f"routing domain {domain.domain_id!r} participant {node_id!r} runs no adapter"
                )
            for interface in interfaces_by_node.get(node_id, {}).get(domain.domain_id, ()):
                if interface in home_interfaces.get(node_id, ()):
                    links.setdefault(adapter, {})[(node_id, interface)] = node.wan_terminal(
                        interface
                    ).transmit_mbps
            if "segment_routing" in domain.capabilities:
                indices.setdefault(adapter, {})[node_id] = sid_indices[domain.domain_id][node_id]
        for adapter, adapter_links in sorted(links.items()):
            unsupported.extend(
                check_link_rates(
                    domain_id=domain.domain_id,
                    protocol=domain.protocol,
                    adapter=adapter,
                    links=adapter_links,
                )
            )
        for adapter, adapter_indices in sorted(indices.items()):
            unsupported.extend(
                check_sid_indices(
                    domain_id=domain.domain_id,
                    protocol=domain.protocol,
                    adapter=adapter,
                    indices=adapter_indices,
                )
            )
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _refuse_bfd_where_peers_mix_families(
    resolved: ResolvedSession, workload_profiles: Mapping[str, Profile]
) -> None:
    """Refuse BFD on a router interface that reaches both IPv6 and IPv4-only
    peers, where the router's adapter declares its BFD cannot run there.

    A router carrying IPv6 routes it on an interface that reaches an IPv6 peer,
    and some engines start BFD on such an interface only toward peers that
    carry IPv6. The interface would then keep an adjacency to its IPv4-only
    peers with no BFD session behind it.
    """
    nodes = {node.node_id: node for node in resolved.nodes}
    domains = {domain.domain_id: domain for domain in resolved.routing_domains}
    peers = resolved.wan_interface_peers()
    mixed: dict[tuple[str, str, str], list[str]] = {}
    for node_id, interfaces_by_domain in resolved.domain_interfaces_by_node().items():
        node = nodes[node_id]
        adapter = workload_profiles[node.profile].adapter
        if "ipv6" not in node.address_families or adapter is None:
            continue
        for domain_id, interfaces in interfaces_by_domain.items():
            domain = domains[domain_id]
            if not domain.timers.bfd.enabled or bfd_spans_mixed_family_peers(
                adapter, domain.protocol
            ):
                continue
            for interface in interfaces:
                reach = {
                    "ipv6" in nodes[peer].address_families
                    for peer in peers.get((node_id, interface), ())
                }
                if len(reach) > 1:
                    mixed.setdefault((domain_id, domain.protocol, adapter), []).append(
                        f"{node_id} {interface}"
                    )
    if mixed:
        raise UnsupportedFeatureError(
            [
                UnsupportedFeature(
                    category=FeatureCategory.ROUTING_TIMER,
                    value=f"{protocol}:bfd",
                    message=(
                        f"routing domain {domain_id!r} enables BFD on interfaces that reach "
                        f"both IPv6 and IPv4-only peers ({', '.join(sorted(where)[:5])}"
                        f"{' and more' if len(where) > 5 else ''}); adapter {adapter!r} "
                        f"starts {protocol} BFD there only toward peers that carry IPv6"
                    ),
                )
                for (domain_id, protocol, adapter), where in sorted(mixed.items())
            ]
        )


def _refuse_ospf_instances_without_a_contiguous_backbone(resolved: ResolvedSession) -> None:
    """Refuse an OSPF instance whose areas cannot attach to one backbone.

    An OSPF instance with more than one area needs the backbone area
    0.0.0.0, contiguous over the instance's possible adjacencies, and an
    area border router joining every other area to it. An instance with one
    area needs neither. Links that come and go with geometry after
    resolution are the experiment's to show.
    """
    ospf_domains = [domain for domain in resolved.routing_domains if domain.protocol == "ospf"]
    if not ospf_domains:
        return
    areas_by_node = {
        (node_id, areas.domain_id): areas
        for node_id, node_areas in resolved.instance_areas_by_node().items()
        for areas in node_areas
        if isinstance(areas, OspfInstanceAreas)
    }
    links_by_domain = resolved.instance_links()
    problems: list[str] = []
    for domain in ospf_domains:
        routers = {
            node_id: areas_by_node[(node_id, domain.domain_id)] for node_id in domain.node_ids
        }
        instance_areas = sorted({area for areas in routers.values() for area in areas.areas})
        if len(instance_areas) <= 1:
            continue
        if OSPF_BACKBONE_AREA not in instance_areas:
            problems.append(
                f"OSPF instance {domain.domain_id!r} has areas {instance_areas} and no backbone "
                f"area {OSPF_BACKBONE_AREA}"
            )
            continue
        unattached = [
            area
            for area in instance_areas
            if area != OSPF_BACKBONE_AREA
            and not any(
                OSPF_BACKBONE_AREA in areas.areas and area in areas.areas
                for areas in routers.values()
            )
        ]
        if unattached:
            problems.append(
                f"OSPF instance {domain.domain_id!r} has no area border router joining area(s) "
                f"{unattached} to the backbone area {OSPF_BACKBONE_AREA}; a router joins two "
                "areas only through interfaces in both"
            )
        backbone = {
            node_id for node_id, areas in routers.items() if OSPF_BACKBONE_AREA in areas.areas
        }
        neighbors: dict[str, set[str]] = {node_id: set() for node_id in backbone}
        for link in links_by_domain[domain.domain_id]:
            a_in_backbone = any(
                routers[link.node_a].interface_areas[name] == OSPF_BACKBONE_AREA
                for name in link.interfaces_a
            )
            b_in_backbone = any(
                routers[link.node_b].interface_areas[name] == OSPF_BACKBONE_AREA
                for name in link.interfaces_b
            )
            if a_in_backbone and b_in_backbone:
                neighbors[link.node_a].add(link.node_b)
                neighbors[link.node_b].add(link.node_a)
        parts: list[list[str]] = []
        unvisited = set(backbone)
        while unvisited:
            start = min(unvisited)
            unvisited.discard(start)
            part, frontier = {start}, [start]
            while frontier:
                for neighbor in neighbors[frontier.pop()]:
                    if neighbor in unvisited:
                        unvisited.discard(neighbor)
                        part.add(neighbor)
                        frontier.append(neighbor)
            parts.append(sorted(part))
        if len(parts) > 1:
            shown = "; ".join(
                f"{len(part)} router(s), e.g. {', '.join(part[:3])}"
                for part in sorted(parts, key=len, reverse=True)
            )
            problems.append(
                f"the backbone area {OSPF_BACKBONE_AREA} of OSPF instance {domain.domain_id!r} "
                f"splits into {len(parts)} parts over the possible links: {shown}"
            )
    if problems:
        raise SessionResolutionError("; ".join(problems))


def _terminal_selectors_by_rule(
    cfg: SegmentSessionConfig,
) -> dict[str, tuple[TerminalSelector, TerminalSelector]]:
    return {
        rule.id: (rule.endpoints[0].terminal, rule.endpoints[1].terminal)
        for rule in cfg.link_rules or ()
    }


def _refuse_uncollapsible_access_physics(resolved: ResolvedSession) -> None:
    """Terminal-physics sessions must collapse per-endpoint profiles now.

    OME collapses each station's and each satellite's selected access
    terminals into one physics profile per endpoint. A composition that
    cannot collapse used to resolve and then die inside build_step_context;
    the same collapse runs here, at resolve time, so the refusal is typed
    and reaches deployment, builder preview, and automation alike.
    """
    # Mirror the OME input builder's default: absent simulation blocks run
    # terminal_physics.
    ground_link_model = (
        resolved.simulation.ground_link_model
        if resolved.simulation is not None
        else "terminal_physics"
    )
    if ground_link_model != "terminal_physics":
        return
    from nodalarc.ground_terminals import terminal_physics_profile, terminal_physics_profiles
    from nodalarc.ome_inputs import _ground_terminal, _satellite_ground_terminal

    selected = resolved.selected_access_terminals_by_node()
    unsupported: list[UnsupportedFeature] = []
    for node in resolved.nodes:
        entries = selected.get(node.node_id) or ()
        if not entries:
            continue
        try:
            if node.placement_frame == "surface":
                terminal_physics_profile(
                    tuple(_ground_terminal(entry) for entry in entries),
                    profile_id=f"{node.node_id}.terminals",
                    endpoint="ground",
                )
            elif node.placement_frame == "orbit":
                terminal_physics_profiles(
                    tuple(_satellite_ground_terminal(entry) for entry in entries),
                    profile_id=f"{node.node_id}.ground_terminals",
                    endpoint="satellite",
                )
        except ValueError as error:
            unsupported.append(
                UnsupportedFeature(
                    category=FeatureCategory.TERMINAL_CAPABILITY,
                    value="heterogeneous_access_physics",
                    message=(
                        f"access terminal selection on {node.node_id!r} cannot be "
                        f"collapsed into one physics profile: {error}"
                    ),
                    support_note="future runtime capability",
                )
            )
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _refuse_unstated_ground_floors(resolved: ResolvedSession) -> None:
    """A ground station in an access rule needs an elevation floor that its
    installation or the rule states. The floor is a fact of the installation
    (terrain, regulation, the operator's mask); a terminal's catalog pointing
    range describes the hardware wherever it is mounted and is never one.
    """
    selected = resolved.selected_access_terminals_by_node()
    node_by_id = {node.node_id: node for node in resolved.nodes}
    for rule in resolved.link_rules:
        if rule.kind != "access" or not rule.enabled:
            continue
        for endpoint in rule.endpoints:
            if endpoint.min_elevation_deg is not None:
                continue
            for node_id in endpoint.node_ids:
                if node_by_id[node_id].placement_frame != "surface":
                    continue
                if any(
                    endpoint.matches_terminal(item.block)
                    and item.block.installed_min_elevation_deg is not None
                    for item in selected[node_id]
                ):
                    continue
                raise SessionResolutionError(
                    f"ground station {node_id!r} in access rule {rule.rule_id!r} states no "
                    "elevation floor; set min_elevation_deg on the rule's ground endpoint, "
                    "or an elevation limit on the terminal its site installs",
                    subject_kind="link_rule",
                    subject_id=rule.rule_id,
                    segment_id=endpoint.segment_id,
                    node_id=node_id,
                )


def _refuse_divergent_ground_masks(resolved: ResolvedSession) -> None:
    """Access rules that give one station different elevation masks are
    refused. The masks describe different link populations; max-combining
    them silently suppressed candidates the laxer rule declared. Until
    masks are carried per rule and candidate, the composition is
    unsupported.
    """
    unsupported: list[UnsupportedFeature] = []
    for node_id, by_rule in sorted(resolved.ground_min_elevation_by_gs_and_rule().items()):
        if len(set(by_rule.values())) <= 1:
            continue
        detail = ", ".join(f"{rule_id}={mask:g}" for rule_id, mask in sorted(by_rule.items()))
        unsupported.append(
            UnsupportedFeature(
                category=FeatureCategory.LINK_CONSTRAINT,
                value="per_rule_min_elevation",
                message=(
                    f"ground station {node_id!r} receives divergent effective "
                    f"elevation masks from its access rules ({detail}); the "
                    "current runtime applies one mask per station"
                ),
                support_note="future runtime capability",
            )
        )
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _refuse_selected_multi_user_terminals(
    cfg: SegmentSessionConfig, resolved: ResolvedSession
) -> None:
    """A terminal block a link rule selects must be allocatable as declared.

    The runtime allocates one link per terminal interface; a selected block
    declaring tracking_capacity above one would admit links against beams
    the kernel never wires. Mounted-but-unselected blocks stay legal: they
    are inventory, not link behavior, so a multi-user asset remains valid
    on the shelf and in a node model while no rule selects it.
    """
    selectors = _terminal_selectors_by_rule(cfg)
    node_by_id = {node.node_id: node for node in resolved.nodes}
    unsupported: list[UnsupportedFeature] = []
    seen: set[tuple[str, str]] = set()
    for rule in resolved.link_rules:
        if not rule.enabled:
            continue
        for endpoint, selector in zip(rule.endpoints, selectors[rule.rule_id], strict=True):
            for node_id in endpoint.node_ids:
                for block in node_by_id[node_id].terminal_inventory:
                    if block.tracking_capacity <= 1:
                        continue
                    if not _terminal_matches(block, selector):
                        continue
                    key = (node_id, block.terminal_id)
                    if key in seen:
                        continue
                    seen.add(key)
                    unsupported.append(
                        UnsupportedFeature(
                            category=FeatureCategory.TERMINAL_CAPABILITY,
                            value="tracking_capacity",
                            message=(
                                f"link rule {rule.rule_id!r} selects terminal mount "
                                f"{block.terminal_id!r} on {node_id!r} declaring "
                                f"tracking_capacity {block.tracking_capacity}; the "
                                "current runtime allocates one link per terminal "
                                "interface and cannot honor multi-user tracking"
                            ),
                            support_note="future runtime capability",
                        )
                    )
    if unsupported:
        raise UnsupportedFeatureError(unsupported)


def _aim_satellite_access_terminals(
    cfg: SegmentSessionConfig,
    nodes: tuple[ResolvedNode, ...],
    link_rules: tuple[ResolvedLinkRule, ...],
) -> tuple[ResolvedNode, ...]:
    """Point each satellite access terminal at the body of the ground stations it serves.

    A satellite access mount declares a nadir boresight; the body that nadir refers to is the body
    of the stations whose access rules select the terminal. A relay can carry one access terminal
    for lunar stations and another for Earth stations, each selected by its own rule. One terminal
    points one way, so a terminal that rules pair with stations on two bodies is refused. A
    terminal no access rule selects keeps the satellite's own body.
    """
    selectors = _terminal_selectors_by_rule(cfg)
    node_by_id = {node.node_id: node for node in nodes}
    targets: dict[tuple[str, str], dict[str, set[str]]] = {}
    for rule in link_rules:
        if rule.kind != "access" or not rule.enabled:
            continue
        sides = list(zip(rule.endpoints, selectors[rule.rule_id], strict=True))
        for (endpoint, selector), (other, _other_selector) in (
            (sides[0], sides[1]),
            (sides[1], sides[0]),
        ):
            station_bodies = {
                node_by_id[node_id].reference_body
                for node_id in other.node_ids
                if node_by_id[node_id].placement_frame == "surface"
            }
            for node_id in endpoint.node_ids:
                node = node_by_id[node_id]
                if node.placement_frame != "orbit":
                    continue
                for block in node.terminal_inventory:
                    if block.endpoint_role == "access" and _terminal_matches(block, selector):
                        by_body = targets.setdefault((node_id, block.terminal_id), {})
                        for body in station_bodies:
                            if body is not None:
                                by_body.setdefault(body, set()).add(rule.rule_id)
    for (node_id, terminal_id), by_body in sorted(targets.items()):
        if len(by_body) > 1:
            pairs = "; ".join(
                f"{body} through {', '.join(sorted(rules))}"
                for body, rules in sorted(by_body.items())
            )
            raise SessionResolutionError(
                f"satellite {node_id!r} access terminal {terminal_id!r} is paired with ground "
                f"stations on {len(by_body)} bodies ({pairs}); one terminal points at one body, "
                "so give each body its own access terminal and select it by mount",
                subject_kind="link_rule",
                subject_id=sorted(next(iter(by_body.values())))[0],
                node_id=node_id,
            )
    aimed: list[ResolvedNode] = []
    for node in nodes:
        blocks = []
        changed = False
        for block in node.terminal_inventory:
            by_body = targets.get((node.node_id, block.terminal_id))
            if by_body and isinstance(block.boresight, SatGroundTerminalBoresight):
                (body,) = by_body
                if block.boresight.target_body != body:
                    block = block.model_copy(
                        update={
                            "boresight": SatGroundTerminalBoresight(
                                target_body=body, mode=block.boresight.mode
                            )
                        }
                    )
                    changed = True
            blocks.append(block)
        aimed.append(
            node.model_copy(update={"terminal_inventory": tuple(blocks)}) if changed else node
        )
    return tuple(aimed)


def _validate_access_terminal_bindings(
    cfg: SegmentSessionConfig, resolved: ResolvedSession
) -> None:
    """A terminal mount whose node chooses by policy binds to at most one enabled rule.

    Terminal compatibility is authored, never inferred: the rule's terminal
    selector is the binding declaration, and one terminal serving two
    constellations is an authoring ambiguity a node's own policy must never be
    asked to arbitrate. A node that states no scheduling is not bound: its
    terminals serve whichever peer NodalArc's default assigns.
    """
    selectors = _terminal_selectors_by_rule(cfg)
    node_by_id = {node.node_id: node for node in resolved.nodes}
    bound: dict[tuple[str, str], str] = {}
    for rule in resolved.link_rules:
        if rule.kind != "access" or not rule.enabled:
            continue
        for endpoint, selector in zip(rule.endpoints, selectors[rule.rule_id], strict=True):
            for node_id in endpoint.node_ids:
                node = node_by_id[node_id]
                # A node that chooses by its own policy chooses per rule: its mount serves
                # one rule. A node that states no scheduling is chosen for by NodalArc's
                # default, which shares a mount's terminals among every rule drawing on it.
                if node.ground_scheduling is None:
                    continue
                for block in node.terminal_inventory:
                    if not _terminal_matches(block, selector):
                        continue
                    key = (node_id, block.terminal_id)
                    owner = bound.get(key)
                    if owner is not None and owner != rule.rule_id:
                        raise SessionResolutionError(
                            f"ground terminal {block.terminal_id!r} on {node_id!r} is "
                            f"bound by access rules {owner!r} and {rule.rule_id!r}; "
                            "terminal bindings must be disjoint — one terminal serves "
                            "one constellation"
                        )
                    bound[key] = rule.rule_id


def _home_candidates(
    node: ResolvedNode, rule: ResolvedLinkRule, rule_selectors: tuple, node_id: str
) -> list[str]:
    """The interfaces on ``node`` that can be home to a pair of ``rule``: those whose owning
    terminal block matches the rule's terminal selector on the side(s) that include the node, and
    is not an access mount."""
    side_selectors = [
        selector
        for endpoint, selector in zip(rule.endpoints, rule_selectors, strict=True)
        if node_id in endpoint.node_ids
    ]
    blocks_by_id = {block.terminal_id: block for block in node.terminal_inventory}
    return [
        iface.name
        for iface in node.wan_interfaces
        if iface.terminal_id in blocks_by_id
        and blocks_by_id[iface.terminal_id].endpoint_role != "access"
        and any(
            _terminal_matches(blocks_by_id[iface.terminal_id], selector)
            for selector in side_selectors
        )
    ]


def _resolve_link_candidates(
    resolved: ResolvedSession, cfg: SegmentSessionConfig
) -> list[ResolvedLinkCandidate]:
    pair_rank = _pair_rank_map(resolved)
    declared = generate_declared_link_candidates(resolved, pair_rank=pair_rank)
    candidates: list[ResolvedLinkCandidate] = []
    node_by_id = {node.node_id: node for node in resolved.nodes}
    selectors = _terminal_selectors_by_rule(cfg)
    rules_by_id = {rule.rule_id: rule for rule in resolved.link_rules}
    bodies = {facts.body_id: facts for facts in resolved.bodies}
    used_ifaces: dict[str, set[str]] = {}

    def _home(node_id: str, rule_id: str) -> str | None:
        """The next interface of the rule's mounts at the node that is home to no pair yet; None
        when every one is taken, so the pair competes for whatever terminal is free."""
        used = used_ifaces.setdefault(node_id, set())
        for name in _home_candidates(
            node_by_id[node_id], rules_by_id[rule_id], selectors[rule_id], node_id
        ):
            if name not in used:
                used.add(name)
                return name
        return None

    for candidate in declared:
        node_a, node_b = candidate.pair
        left = node_by_id[node_a]
        right = node_by_id[node_b]
        if candidate.kind == "access":
            _validate_access_candidate_endpoints(left, right, candidate.rule_id)
        home_a = home_b = None
        if candidate.kind != "access" and candidate.topology_mode != "visible_candidates":
            home_a = _home(node_a, candidate.rule_id)
            home_b = _home(node_b, candidate.rule_id)
        role_a, role_b = _candidate_side_roles(
            candidate, node_a, node_b, rules_by_id[candidate.rule_id]
        )
        delay_class, longest_delay_s = _candidate_delay(
            candidate.rule_id,
            (left, role_a),
            (right, role_b),
            bodies,
            resolved.long_delay_bound_s,
        )
        candidates.append(
            ResolvedLinkCandidate(
                rule_id=candidate.rule_id,
                kind=candidate.kind,
                terminal_roles=(role_a, role_b),
                terminal_medium=candidate.terminal_medium,
                node_a=node_a,
                node_b=node_b,
                home_interface_a=home_a,
                home_interface_b=home_b,
                topology_mode=candidate.topology_mode,
                priority=candidate.priority,
                endpoint_segments=candidate.endpoint_segments,
                delay_class=delay_class,
                longest_delay_s=longest_delay_s,
            )
        )
    _refuse_open_rules_on_several_space_mounts(resolved, candidates)
    _enforce_candidate_limits(candidates, resolved)
    return candidates


def _refuse_open_rules_on_several_space_mounts(
    resolved: ResolvedSession, candidates: list[ResolvedLinkCandidate]
) -> None:
    """A pair between space nodes that has no home interface at a node takes any free terminal
    of its rule's mount there: that mount's limits are the limits of the node's end. A rule
    that gives a node such a pair and matches several of its mounts states no single limits, and
    is refused naming the node and the mounts. A pair with a home interface has the limits of
    the home's mount. (An access rule's mounts are read by the surface physics, which has its
    own checks.)"""
    node_by_id = {node.node_id: node for node in resolved.nodes}
    mounts_by_rule = resolved.assigned_rule_mounts()
    for candidate in candidates:
        if candidate.kind == "access":
            continue
        for node_id, home in zip(candidate.pair, candidate.home_interfaces, strict=True):
            mounts = sorted(mounts_by_rule[(candidate.rule_id, node_id)])
            if home is None and len(mounts) > 1:
                raise SessionResolutionError(
                    f"link rule {candidate.rule_id!r} selects terminal mounts {mounts} on "
                    f"{node_id!r} and gives it a pair with no terminal of its own; such a pair "
                    "takes its terminal from one mount: name the mount in the endpoint's "
                    "terminal selector",
                    subject_kind="link_rule",
                    subject_id=candidate.rule_id,
                    segment_id=node_by_id[node_id].segment_id,
                    node_id=node_id,
                )


def _largest_terminal_range_km(node: ResolvedNode, role: MountRole, rule_id: str) -> float:
    """The largest range of any terminal ``node`` carries in ``role``: the farthest a link of
    that role can reach from the node, whichever of those terminals holds it."""
    ranges = [
        block.max_range_km for block in node.terminal_inventory if block.endpoint_role == role
    ]
    if not ranges:
        raise SessionResolutionError(
            f"link rule {rule_id!r} pairs {node.node_id!r} as a {role} endpoint, but it carries "
            f"no {role} terminal",
            subject_kind="link_rule",
            subject_id=rule_id,
            segment_id=node.segment_id,
            node_id=node.node_id,
        )
    return max(ranges)


def _candidate_delay(
    rule_id: str,
    end_a: tuple[ResolvedNode, MountRole],
    end_b: tuple[ResolvedNode, MountRole],
    bodies: Mapping[str, ResolvedBodyFacts],
    bound_s: float,
) -> tuple[LinkDelayClass, float]:
    """A candidate's link class, and the longest one-way delay it can have.

    The delay is bounded once, from the endpoints' bodies, orbit sizes and site radii, the two
    bodies' separation over the shipped data's whole coverage, and the farthest the endpoints'
    terminals reach; a session declares no end time, so its own interval cannot bound it. A
    candidate that can ever be over the bound is a long-delay link for the whole session, at
    short range too, so its class never changes. At a short delay the long-delay treatment gives
    the same result with a shorter wait. Rejected alternative: refusing a candidate whose delays
    fall on both sides of the bound. An installation could then set the bound only at values no
    link of its sessions crosses: at 0.25 s that refused every session with a geostationary ring.
    """
    (left, role_a), (right, role_b) = end_a, end_b
    terminal_reach_km = min(
        _largest_terminal_range_km(left, role_a, rule_id),
        _largest_terminal_range_km(right, role_b, rule_id),
    )
    _shortest_s, longest_s = link_delay_range_s(
        node_link_end(left, bodies), node_link_end(right, bodies), range_limit_km=terminal_reach_km
    )
    return ("local" if longest_s <= bound_s else "long_delay"), longest_s


def _enforce_declared_candidate_bounds(
    cfg: SegmentSessionConfig, resolved: ResolvedSession
) -> None:
    """Bound the candidate graph before materializing it.

    Multi-segment sessions must declare candidate_limits — an all-by-all rule
    over composed segments is exactly the case the budget exists for, and an
    absent budget must not mean an absent bound. Static mode-aware per-rule and
    aggregate upper bounds are checked against the declared budget before any
    pair, interface, or rank is built.
    """
    limits = cfg.simulation.candidate_limits if cfg.simulation is not None else None
    if limits is None:
        if len(cfg.segments) > 1 and resolved.link_rules:
            raise SessionResolutionError(
                "multi-segment sessions with link rules must declare simulation.candidate_limits"
            )
        return
    aggregate_bound = 0
    for rule in resolved.link_rules:
        if not rule.enabled:
            continue
        left, right = rule.endpoints
        mode = rule.topology.mode
        if mode == "visible_candidates":
            bound = len(left.node_ids) * len(right.node_ids)
        elif mode == "nearest_start":
            bound = max(len(left.node_ids), len(right.node_ids)) * (rule.topology.n or 1)
        elif mode == "explicit_pairs":
            bound = len(rule.topology.pairs or ())
        else:
            raise SessionResolutionError(
                f"link rule {rule.rule_id!r} has unknown topology mode {mode!r}"
            )
        aggregate_bound += bound
        if bound > limits.max_pairs_per_rule:
            raise SessionResolutionError(
                f"link rule {rule.rule_id!r} declares a static candidate upper bound of "
                f"{bound} pairs ({mode}), exceeding "
                f"simulation.candidate_limits.max_pairs_per_rule={limits.max_pairs_per_rule} "
                "before materialization"
            )
    if aggregate_bound > limits.max_pairs_per_tick:
        raise SessionResolutionError(
            "enabled link rules declare a static aggregate candidate upper bound of "
            f"{aggregate_bound} pairs, exceeding "
            "simulation.candidate_limits.max_pairs_per_tick="
            f"{limits.max_pairs_per_tick} before materialization"
        )


def _enforce_candidate_limits(
    candidates: list[ResolvedLinkCandidate],
    resolved: ResolvedSession,
) -> None:
    limits = resolved.simulation.candidate_limits if resolved.simulation is not None else None
    if limits is None:
        return
    counts_by_rule: dict[str, int] = {}
    for candidate in candidates:
        counts_by_rule[candidate.rule_id] = counts_by_rule.get(candidate.rule_id, 0) + 1
    oversized = {
        rule_id: count
        for rule_id, count in counts_by_rule.items()
        if count > limits.max_pairs_per_rule
    }
    if oversized:
        details = ", ".join(f"{rule_id}={count}" for rule_id, count in sorted(oversized.items()))
        raise SessionResolutionError(
            "declared link candidates exceed simulation.candidate_limits.max_pairs_per_rule "
            f"({limits.max_pairs_per_rule}): {details}"
        )
    total = len(candidates)
    if total > limits.max_pairs_per_tick:
        raise SessionResolutionError(
            "declared link candidates exceed simulation.candidate_limits.max_pairs_per_tick "
            f"({limits.max_pairs_per_tick}): {total}"
        )


def _validate_access_candidate_endpoints(
    left: ResolvedNode, right: ResolvedNode, rule_id: str
) -> None:
    """An access candidate joins one ground station and one satellite, on the same body or on
    two bodies (a station and an orbiter of another body). Two stations on two bodies are a direct
    surface-to-surface link, which the runtime does not support."""
    left_ground = left.placement_frame == "surface"
    right_ground = right.placement_frame == "surface"
    if left_ground and right_ground and left.reference_body != right.reference_body:
        raise UnsupportedFeatureError(
            [
                UnsupportedFeature(
                    category=FeatureCategory.LINK_TOPOLOGY,
                    value="surface_to_surface_cross_body",
                    message=(
                        f"link rule {rule_id!r} joins ground stations on {left.reference_body} "
                        f"and {right.reference_body} ({left.node_id}<->{right.node_id}); a "
                        "direct link between the surfaces of two bodies is not supported; relay "
                        "through an orbiter"
                    ),
                )
            ]
        )
    if left_ground == right_ground:
        raise SessionResolutionError(
            f"access candidate requires exactly one ground station endpoint: "
            f"{left.node_id}<->{right.node_id}"
        )


def _candidate_side_roles(
    candidate: Any,
    node_a: str,
    node_b: str,
    rule: ResolvedLinkRule,
) -> tuple[str, str]:
    """Map endpoint-ordered terminal roles onto the candidate's pair order."""

    def _role_for(node_id: str) -> str:
        for endpoint, role in zip(rule.endpoints, candidate.terminal_roles, strict=True):
            if node_id in endpoint.node_ids:
                return role
        raise SessionResolutionError(
            f"candidate node {node_id!r} belongs to neither endpoint of rule {rule.rule_id!r}"
        )

    return _role_for(node_a), _role_for(node_b)


# Pair distances are ranked to the millimetre. A Walker constellation has many
# pairs at exactly the same distance by symmetry; floating-point noise below a
# millimetre would otherwise decide those ties, and nearest-N's degree-capped
# greedy selection carries one arbitrary choice into the next, so a change of
# arithmetic changed the selected links. Rounded ties fall to the
# deterministic node-key order.
_RANK_DECIMALS_KM = 6


def _pair_rank_map(resolved: ResolvedSession) -> dict[tuple[str, str], float]:
    """Distance at the session epoch for every declared pair, for nearest-N ranking.

    Positions come from the shared physics module in the common frame, so a
    ground-to-space pair and a pair on two different bodies rank by their real
    separation. Ranking by positions in mixed frames (inertial orbits at their
    own epochs, Earth-fixed TLE states and body-fixed surface points without
    body origins), as the resolver once did, compared distances that did not
    exist.
    """
    positions = session_node_positions(
        resolved, session_physics(resolved), session_epoch_unix(resolved.time)
    )
    ranks: dict[tuple[str, str], float] = {}
    for rule in resolved.link_rules:
        for a in rule.endpoints[0].node_ids:
            for b in rule.endpoints[1].node_ids:
                if a == b:
                    continue
                pair = (a, b) if a < b else (b, a)
                ranks[pair] = round(math.dist(positions[a], positions[b]), _RANK_DECIMALS_KM)
    return ranks


def _eval_node_selector(
    selector: NodeSelector, runtime_nodes: tuple[_RuntimeNode, ...]
) -> list[_RuntimeNode]:
    universe = list(runtime_nodes)
    if selector.all is not None:
        current = {item.node.node_id for item in universe}
        for child in selector.all:
            current &= {item.node.node_id for item in _eval_node_selector(child, runtime_nodes)}
        return [item for item in universe if item.node.node_id in current]
    if selector.any is not None:
        current: set[str] = set()
        for child in selector.any:
            current |= {item.node.node_id for item in _eval_node_selector(child, runtime_nodes)}
        return [item for item in universe if item.node.node_id in current]
    if selector.not_ is not None:
        excluded = {item.node.node_id for item in _eval_node_selector(selector.not_, runtime_nodes)}
        return [item for item in universe if item.node.node_id not in excluded]
    if selector.segment is not None:
        return [
            item
            for item in universe
            if item.node.segment_id == selector.segment
            or selector.segment in item.node.placement_groups
        ]
    if selector.tag is not None:
        return [item for item in universe if selector.tag in item.node.tags]
    if selector.node is not None:
        return [item for item in universe if item.node.local_node_id == selector.node]
    if selector.plane is not None:
        return [item for item in universe if item.plane == selector.plane]
    if selector.slot is not None:
        return [item for item in universe if item.slot == selector.slot]
    raise AssertionError("unreachable node selector")


def _terminal_matches(block: ResolvedTerminalBlock, selector: TerminalSelector) -> bool:
    if selector.all is not None:
        return all(_terminal_matches(block, child) for child in selector.all)
    if selector.any is not None:
        return any(_terminal_matches(block, child) for child in selector.any)
    if selector.not_ is not None:
        return not _terminal_matches(block, selector.not_)
    if selector.role is not None:
        return block.endpoint_role == selector.role
    if selector.medium is not None:
        return block.medium == selector.medium
    if selector.mount is not None:
        return block.terminal_id == selector.mount
    raise AssertionError("unreachable terminal selector")


def _collect_terminal_leaves(selector: TerminalSelector, attr: str) -> set[str]:
    """Collect positive leaf values for one selector attribute.

    ``not`` subtrees are exclusions — a role inside a negation is not the
    endpoint's role and must not be collected.
    """
    values: set[str] = set()
    leaf = getattr(selector, attr)
    if leaf is not None:
        values.add(leaf)
    for child in (selector.all or ()) + (selector.any or ()):
        values.update(_collect_terminal_leaves(child, attr))
    return values


def endpoint_terminal_role(selector: TerminalSelector) -> str:
    """The one role a link endpoint's terminal selector names outside every ``not``.

    A rule with an endpoint whose role is ``access`` is an access rule.
    """
    roles = _collect_terminal_leaves(selector, "role")
    if len(roles) != 1:
        raise SessionResolutionError(
            "link endpoint terminal selector must name exactly one role; "
            f"got {sorted(roles) or 'none'}"
        )
    return next(iter(roles))


def _endpoint_terminal_medium(selector: TerminalSelector) -> str | None:
    mediums = _collect_terminal_leaves(selector, "medium")
    if len(mediums) > 1:
        raise SessionResolutionError(
            f"link endpoint terminal selector names multiple mediums: {sorted(mediums)}"
        )
    return next(iter(mediums)) if mediums else None


def _endpoint_terminal_mount(selector: TerminalSelector) -> str | None:
    """Return the mount required by every positive selector branch, if any."""
    if selector.mount is not None:
        return selector.mount
    if selector.not_ is not None or selector.role is not None or selector.medium is not None:
        return None
    if selector.all is not None:
        required = {
            mount
            for child in selector.all
            if (mount := _endpoint_terminal_mount(child)) is not None
        }
        if len(required) > 1:
            raise SessionResolutionError(
                f"link endpoint terminal selector requires conflicting mounts: {sorted(required)}"
            )
        return next(iter(required)) if required else None
    if selector.any is not None:
        required = tuple(_endpoint_terminal_mount(child) for child in selector.any)
        if (
            required
            and required[0] is not None
            and all(mount == required[0] for mount in required[1:])
        ):
            return required[0]
        return None
    raise AssertionError("unreachable terminal selector")


def _link_class_body(node: ResolvedNode) -> str:
    body = node.central_body or node.reference_body
    if body is None:
        raise SessionResolutionError(
            f"cannot derive link class for node {node.node_id!r}: no resolved body"
        )
    return body


def _derive_link_label(
    rule_id: str,
    endpoints: list[ResolvedEndpoint],
    endpoint_nodes: list[tuple[ResolvedNode, ...]],
) -> LinkLabel:
    left, right = endpoints
    # An access-role endpoint makes the rule an access rule regardless of
    # segment arrangement — labeling it "isl" sends it down the wrong
    # interface/candidate path with a misleading failure.
    if left.terminal_role == "access" or right.terminal_role == "access":
        return "access"

    left_bodies = {_link_class_body(node) for node in endpoint_nodes[0]}
    right_bodies = {_link_class_body(node) for node in endpoint_nodes[1]}
    body_relations = {
        left_body == right_body for left_body in left_bodies for right_body in right_bodies
    }
    if body_relations == {True}:
        return "isl"
    if body_relations == {False}:
        return "inter_body"
    raise SessionResolutionError(
        f"link rule {rule_id!r} mixes same-body and cross-body endpoint pairs; "
        "split it into body-specific rules so one derived link class applies"
    )


def _constraint_limit_for_node(limit: Any, node: ResolvedNode) -> int:
    if isinstance(limit, int):
        return limit
    labels = {node.segment_id, *node.placement_groups}
    matches = [value for segment_id, value in limit.items() if segment_id in labels]
    if not matches:
        raise SessionResolutionError(
            f"link_rule max_links_per_node map has no entry for segment(s) {sorted(labels)!r}"
        )
    return int(min(matches))


def _enforce_link_rule_constraints(resolved: ResolvedSession, candidates: tuple[Any, ...]) -> None:
    """Enforce the runtime-supported subset of link-rule constraints.

    ``max_links_per_node`` is a static graph constraint, enforceable here.
    Unsupported dynamic constraints are refused by runtime-support preflight.
    """
    nodes = {node.node_id: node for node in resolved.nodes}
    degree: dict[tuple[str, str], int] = {}
    for candidate in candidates:
        for node_id in (candidate.node_a, candidate.node_b):
            key = (candidate.rule_id, node_id)
            degree[key] = degree.get(key, 0) + 1

    for rule in resolved.link_rules:
        constraints = rule.constraints
        if constraints is None:
            continue
        if constraints.max_links_per_node is None:
            continue
        if not isinstance(constraints.max_links_per_node, int):
            selected_node_ids = {
                node_id for endpoint in rule.endpoints for node_id in endpoint.node_ids
            }
            for node_id in sorted(selected_node_ids):
                _constraint_limit_for_node(
                    constraints.max_links_per_node,
                    nodes[node_id],
                )
        for (rule_id, node_id), count in sorted(degree.items()):
            if rule_id != rule.rule_id:
                continue
            limit = _constraint_limit_for_node(constraints.max_links_per_node, nodes[node_id])
            if count > limit:
                raise SessionResolutionError(
                    f"link_rule {rule.rule_id!r} declares {count} candidate links for "
                    f"{node_id!r}, exceeding max_links_per_node={limit}"
                )


def _boundary_name(index: int, boundary: RoutingBoundary) -> str:
    """How an error names a boundary, which has no id of its own."""
    export = boundary.export[0]
    return f"routing boundary {index} between {export.from_!r} and {export.to!r}"


def _check_boundary_references(cfg: SegmentSessionConfig) -> None:
    """Every routing domain a boundary's exports name is declared by the session.

    The check reads the declared names only, so it runs before domain
    participation resolves. A boundary left naming a removed domain is
    refused as that boundary, before the routers the removal left in no
    domain are counted.
    """
    if cfg.routing is None:
        return
    domain_ids = {domain.id for domain in cfg.routing.domains}
    for boundary_index, boundary in enumerate(cfg.routing.boundaries or ()):
        name = f"routing boundary {boundary_index}"
        for export_index, export in enumerate(boundary.export):
            for field_name, domain_id in (("from", export.from_), ("to", export.to)):
                if domain_id not in domain_ids:
                    raise SessionResolutionError(
                        f"{name} export {export_index} {field_name!r} names undeclared routing "
                        f"domain {domain_id!r}"
                    )


def _validate_routing_boundaries(
    cfg: SegmentSessionConfig,
    domains: tuple[ResolvedRoutingDomain, ...],
    link_rules: tuple[ResolvedLinkRule, ...],
    runtime_nodes: tuple[_RuntimeNode, ...],
) -> None:
    """Domain separation must be real. ``_check_boundary_references`` has already found every
    domain a boundary names, and ``_resolve_boundary_places`` finds where its two domains meet.

    1. The exports of a boundary join exactly two domains, and without a
       protocol the two have a router in common.
    2. A non-access rule that can connect two routers sharing no routing
       domain needs a boundary with a protocol between a domain of each. A
       link between such routers belongs to no domain, so without a boundary
       the session declares no way for routes to cross it. Two routers
       sharing a domain run that domain over the link.
    """
    domains_of_node: dict[str, frozenset[str]] = {}
    for domain in domains:
        for node_id in domain.node_ids:
            domains_of_node[node_id] = domains_of_node.get(node_id, frozenset()) | {
                domain.domain_id
            }
    by_id = {domain.domain_id: domain for domain in domains}
    joined: set[frozenset[str]] = set()
    declared = cfg.routing.boundaries or () if cfg.routing is not None else ()
    for index, boundary in enumerate(declared):
        name = _boundary_name(index, boundary)
        for export in boundary.export:
            if export.from_ == export.to:
                raise SessionResolutionError(
                    f"{name} export from/to must differ; got {export.from_!r}"
                )
        pair = {domain_id for export in boundary.export for domain_id in (export.from_, export.to)}
        if len(pair) != 2:
            raise SessionResolutionError(
                f"{name} exports between domains {sorted(pair)}; a boundary joins exactly two "
                "domains"
            )
        if boundary.protocol is not None:
            joined.add(frozenset(pair))
            continue
        first, second = (by_id[domain_id] for domain_id in sorted(pair))
        at = _shared_routers(boundary, first, second, runtime_nodes)
        _check_shared_routers(name, [first, second], at)

    for rule in link_rules:
        if rule.kind == "access" or not rule.enabled:
            continue
        # The distinct domain sets on each side; routers outside every domain
        # take no part.
        left, right = (
            {
                domains_of_node[node_id]
                for node_id in endpoint.node_ids
                if node_id in domains_of_node
            }
            for endpoint in rule.endpoints
        )
        for left_domains in sorted(left, key=sorted):
            for right_domains in sorted(right, key=sorted):
                if left_domains & right_domains or any(
                    pair & left_domains and pair & right_domains for pair in joined
                ):
                    continue
                raise SessionResolutionError(
                    f"link rule {rule.rule_id!r} joins routing domains "
                    f"{sorted(left_domains | right_domains)} without a routing boundary; "
                    "declare a boundary with a protocol between them or keep the rule inside "
                    "shared domains"
                )


def _resolve_boundary_places(
    cfg: SegmentSessionConfig,
    runtime_nodes: tuple[_RuntimeNode, ...],
    resolved: ResolvedSession,
    candidates: tuple[ResolvedLinkCandidate, ...],
) -> tuple[BoundaryPlace, ...]:
    """Every place where the two domains of each routing boundary meet.

    Without a protocol a place is a router in both domains. With one it is a router of each, neither
    in both, that share an Ethernet segment or that a link rule can join. ``at`` keeps the places
    with a selected router at either end. A boundary with no place is an error, since its exports
    would reach nobody.
    """
    if cfg.routing is None:
        return ()
    adapters = _routing_adapters(runtime_nodes)
    domains = {domain.domain_id: domain for domain in resolved.routing_domains}
    nodes = {node.node_id: node for node in resolved.nodes}
    places: list[BoundaryPlace] = []
    unsupported: list[UnsupportedFeature] = []
    for index, boundary in enumerate(cfg.routing.boundaries or ()):
        name = _boundary_name(index, boundary)
        pair = (boundary.export[0].from_, boundary.export[0].to)
        if boundary.protocol is None:
            at = _shared_routers(boundary, domains[pair[0]], domains[pair[1]], runtime_nodes)
            places += [
                BoundaryPlace(boundary=index, domain_ids=pair, node_ids=(node_id, node_id))
                for node_id in at
            ]
            continue
        first, second = (frozenset(domains[domain_id].node_ids) for domain_id in pair)
        chosen = _chosen_routers(boundary, runtime_nodes)
        met: list[tuple[tuple[str, str], dict[str, Any]]] = [
            ((one.node_id, other.node_id), {"segment": (segment.scope_id, segment.segment_id)})
            for segment in resolved.ethernet_segments
            for one, other in combinations(segment.members, 2)
        ]
        met += [(candidate.pair, {"rule_id": candidate.rule_id}) for candidate in candidates]
        own: list[BoundaryPlace] = []
        for (one, other), where in met:
            ends = (one, other) if one in first - second else (other, one)
            if (
                ends[0] in first - second
                and ends[1] in second - first
                and (chosen is None or chosen & set(ends))
            ):
                own.append(BoundaryPlace(boundary=index, domain_ids=pair, node_ids=ends, **where))
        if not own:
            raise SessionResolutionError(
                f"{name}: no router of one shares a site network or a link with a router of the "
                "other" + (" where `at` says they meet" if chosen is not None else "")
            )
        if boundary.protocol == "static":
            _refuse_static_routes_to_a_changing_peer(name, own, candidates)
        unsupported += check_peering_routers(
            boundary=name,
            protocol=boundary.protocol,
            routers={node_id: adapters[node_id] for place in own for node_id in place.node_ids},
        )
        if boundary.protocol == "bgp":
            for side, domain_id in enumerate(pair):
                domain = domains[domain_id]
                if domain.protocol in LINK_STATE_PROTOCOLS:
                    unsupported += check_bgp_beside_areas(
                        boundary=name,
                        domain_id=domain_id,
                        protocol=domain.protocol,
                        areas=len({domain.area_id_for(nodes[n]) for n in domain.node_ids}),
                        adapters=(adapters[place.node_ids[side]] for place in own),
                    )
        places += own
    if unsupported:
        raise UnsupportedFeatureError(unsupported)
    return tuple(places)


def _chosen_routers(
    boundary: RoutingBoundary, runtime_nodes: tuple[_RuntimeNode, ...]
) -> frozenset[str] | None:
    """The nodes a boundary's ``at`` selects, or None when it says nothing."""
    if boundary.at is None:
        return None
    return frozenset(item.node.node_id for item in _eval_node_selector(boundary.at, runtime_nodes))


def _shared_routers(
    boundary: RoutingBoundary,
    first: ResolvedRoutingDomain,
    second: ResolvedRoutingDomain,
    runtime_nodes: tuple[_RuntimeNode, ...],
) -> list[str]:
    """The routers in both domains at which a boundary without a protocol says they meet."""
    shared = frozenset(first.node_ids) & frozenset(second.node_ids)
    chosen = _chosen_routers(boundary, runtime_nodes)
    return sorted(shared if chosen is None else shared & chosen)


def _refuse_static_routes_to_a_changing_peer(
    name: str, places: list[BoundaryPlace], candidates: tuple[ResolvedLinkCandidate, ...]
) -> None:
    """A static route names one next hop. On a link whose terminals take other peers over time no
    interface leads to one router for good, so a static route there can never be used."""
    open_pairs = {
        frozenset(candidate.pair) for candidate in candidates if None in candidate.home_interfaces
    }
    for place in places:
        if place.rule_id is not None and frozenset(place.node_ids) in open_pairs:
            raise SessionResolutionError(
                f"{name} holds static routes over link rule {place.rule_id!r}, which gives "
                f"{place.node_ids[0]!r} and {place.node_ids[1]!r} no terminals of their own; the "
                "router at the far end changes, and a static route needs one that stays. Say where "
                "the domains meet with `at`, or choose another protocol",
                subject_kind="link_rule",
                subject_id=place.rule_id,
            )


def _refuse_written_networks_nobody_can_hold(resolved: ResolvedSession) -> None:
    """A network an export writes out is of a family its router can carry. A domain's block has
    no route in a family the router does not carry; a written network there is an error."""
    declared = resolved.routing.boundaries or () if resolved.routing is not None else ()
    for item in resolved.boundary_imports():
        if isinstance(item.export.prefixes, AggregateOf):
            continue
        for family in ADDRESS_FAMILIES:
            written = [p for p in item.export.prefixes if (":" in p) == (family == "ipv6")]
            if written and not resolved.carries_boundary(item, family):
                toward = f" toward {item.peer_id!r}" if item.peer_id is not None else ""
                index = item.position[0]
                raise SessionResolutionError(
                    f"{_boundary_name(index, declared[index])} exports "
                    f"{', '.join(written)} to {item.node_id!r}{toward}, which carries no {family}"
                )


def _refuse_bgp_routers_of_two_networks(resolved: ResolvedSession) -> None:
    """A router that belongs to two domains cannot speak BGP for both: it has one autonomous
    system number, and its neighbors know its network by it."""
    for node_id, domain_ids in networks_spoken_for(resolved).items():
        if len(domain_ids) > 1:
            raise SessionResolutionError(
                f"router {node_id!r} would speak BGP for the routing domains "
                f"{sorted(domain_ids)}, and a router speaks it for one; say with `at` which "
                "routers each boundary meets at, or leave the router in one domain",
                subject_kind="node",
                subject_id=node_id,
            )


def _refuse_bgp_over_links_a_boundary_leaves_out(resolved: ResolvedSession) -> None:
    """A BGP session over a link is with whichever router is at the far end. Where two routers have
    such sessions for places of their own, a link between them is one too, so `at` cannot leave
    that link out."""
    network_of = {
        node_id: next(iter(domain_ids))
        for node_id, domain_ids in networks_spoken_for(resolved).items()
    }
    ends = {(end.node_id, end.interface) for end in session_ends(resolved) if end.interface}
    chosen = {frozenset(place.node_ids) for place in resolved.boundary_places}
    for pair, names in resolved.candidate_interfaces().items():
        networks = {network_of.get(node_id) for node_id in pair}
        if None in networks or len(networks) < 2 or frozenset(pair) in chosen:
            continue
        if all(
            ends & {(node_id, name) for name in own}
            for node_id, own in zip(pair, names, strict=True)
        ):
            raise SessionResolutionError(
                f"`at` leaves out a link between {pair[0]!r} and {pair[1]!r}, but both speak BGP "
                "to other routers on the terminals that would carry it, and a session over a link "
                "takes whichever router is at the far end; choose both routers, or give the links "
                "that `at` keeps terminals of their own",
                subject_kind="node",
                subject_id=pair[0],
            )


def _refuse_divergent_bgp_timers_on_one_session(resolved: ResolvedSession) -> None:
    """Boundaries whose networks a router can meet at one interface share its one BGP session
    there, so they state the same timers."""
    for end, positions in session_ends(resolved).items():
        stated = {resolved.boundary(at).timers or RoutingTimers() for at in positions}
        if len(stated) > 1:
            where = f"interface {end.interface!r}" if end.interface else f"router {end.peer_id!r}"
            raise SessionResolutionError(
                f"routing boundaries {sorted(positions)} share the BGP session of "
                f"{end.node_id!r} at {where} and state different timers"
            )


def _check_shared_routers(name: str, pair: list[ResolvedRoutingDomain], at: list[str]) -> None:
    """Two domains can meet at their shared routers ``at``: there is one, each domain has a router
    outside the other, and each runs a protocol that carries the routes further."""
    first, second = pair
    shared = set(first.node_ids) & set(second.node_ids)
    if not at:
        raise SessionResolutionError(
            f"{name}: no router "
            + ("that `at` selects " if shared else "")
            + f"belongs to both {first.domain_id!r} and {second.domain_id!r}; "
            "select one into both domains, or state the `protocol` that their routers exchange "
            "routes with where they share a site network or a link"
        )
    for domain in pair:
        if domain.protocol not in LINK_STATE_PROTOCOLS:
            raise SessionResolutionError(
                f"{name}: domain {domain.domain_id!r} runs {domain.protocol}, which carries no "
                "routes from one router to the next; its two domains run IS-IS or OSPF"
            )
        if set(domain.node_ids) <= shared:
            other = second if domain is first else first
            raise SessionResolutionError(
                f"{name}: every router of {domain.domain_id!r} also belongs to "
                f"{other.domain_id!r}, so there is nothing of its own to announce"
            )


def _allocate_sid_blocks(domains: tuple[ResolvedRoutingDomain, ...]) -> list[SidBlock]:
    blocks: list[SidBlock] = []
    base = 1
    for domain in sorted(domains, key=lambda item: item.domain_id):
        if "segment_routing" not in domain.capabilities:
            continue
        count = len(domain.node_ids)
        blocks.append(
            SidBlock(
                domain_id=domain.domain_id,
                node_ids=tuple(sorted(domain.node_ids)),
                sid_start=base,
                sid_end=base + count - 1,
            )
        )
        base += max(count, 1)
    return blocks


def _node_tags_for(
    rules: tuple[dict[str, Any], ...], *, plane: int, slot: int, local_id: str
) -> set[str]:
    tags: set[str] = set()
    for rule in rules:
        if "planes" in rule and plane not in rule["planes"]:
            continue
        if "slots" in rule and slot not in rule["slots"]:
            continue
        if "node_ids" in rule and local_id not in rule["node_ids"]:
            continue
        tags.add(rule["tag"])
    return tags


def _runtime_id(segment_id: str, local_id: str) -> str:
    node_id = f"{_normalize_token(segment_id)}-{_normalize_token(local_id)}"
    validate_runtime_node_id(node_id)
    return node_id


def _normalize_token(value: str) -> str:
    token = _NORMALIZE_RE.sub("-", value.strip().lower()).strip("-")
    if not token:
        raise SessionResolutionError(f"cannot normalize empty runtime token from {value!r}")
    return token


def _load_ref_or_object(value: str, catalog: _ResolutionCatalog) -> tuple[str, dict[str, Any]]:
    """Load one wrapped catalog object through the read view as a plain mapping.

    ``CatalogReadError`` propagates unchanged: the view could not supply the
    bytes, and the caller decides how to report the missing dependency.
    """
    if not isinstance(value, str):
        raise SessionResolutionError(f"expected catalog reference, got {type(value)!r}")
    ref = value if isinstance(value, CatalogRef) else CatalogRef(value)
    try:
        wrapper, model = catalog.load(ref)
    except (ValidationError, ValueError, TypeError) as exc:
        raise SessionResolutionError(f"invalid catalog object: {exc}") from exc
    if wrapper is None:
        raise SessionResolutionError(f"expected wrapped catalog object, got session {ref!r}")
    return wrapper, model.model_dump(mode="python", by_alias=True, exclude_none=True)


def resolve_env_value(
    value_from: EnvValueFrom,
    nodes: tuple[ResolvedNode, ...],
) -> str:
    """The address, by interface name and family, of the single tagged node."""

    matches = [node for node in nodes if value_from.tag in node.tags]
    if not matches:
        raise SessionResolutionError(f"env value_from tag {value_from.tag!r} matches no node")
    if len(matches) > 1:
        examples = ", ".join(sorted(node.node_id for node in matches)[:3])
        raise SessionResolutionError(
            f"env value_from tag {value_from.tag!r} matches {len(matches)} nodes "
            f"(e.g. {examples}); exactly one is required"
        )
    node = matches[0]
    interfaces: dict[str, Any] = {}
    if node.interfaces is not None:
        interfaces["lo0"] = node.interfaces.lo0
        interfaces.update(node.interfaces.ethernet)
    interface = interfaces.get(value_from.interface)
    if interface is None:
        raise SessionResolutionError(
            f"env value_from tag {value_from.tag!r} matched node {node.node_id!r}, "
            f"which has no interface {value_from.interface!r}"
        )
    address = getattr(interface, value_from.family, None)
    if address is None:
        raise SessionResolutionError(
            f"env value_from: interface {value_from.interface!r} on node "
            f"{node.node_id!r} has no {value_from.family} address"
        )
    return str(ipaddress.ip_interface(address).ip)


def _check_profile_env(
    workload_profiles: Mapping[str, Profile],
    resolved_nodes: tuple[ResolvedNode, ...],
) -> None:
    for reference, profile in sorted(workload_profiles.items()):
        entries = (
            *profile.env,
            *(entry for sidecar in profile.sidecars for entry in sidecar.env),
        )
        for entry in entries:
            if not isinstance(entry, ResolvedEnvEntry):
                continue
            try:
                resolve_env_value(entry.value_from, resolved_nodes)
            except SessionResolutionError as error:
                raise SessionResolutionError(
                    f"profile {reference} env {entry.name!r}: {error}"
                ) from error


def _effective_profile(
    *,
    described: str,
    placed: Any,
    segment_profile: Any,
    definition: Any,
    catalog: _ResolutionCatalog,
    segment_id: str,
    subject_id: str,
    node_id: str | None,
) -> tuple[str, str, str | None]:
    """The most specific authored profile statement wins; absence is a refusal."""

    if placed is not None:
        reference, level = str(placed), "node"
    elif segment_profile is not None:
        reference, level = str(segment_profile), "segment"
    elif definition is not None:
        reference, level = str(definition), "node_definition"
    else:
        raise SessionResolutionError(
            f"{described} has no workload profile at any level: none on the placed "
            "entry, none on the segment, and none on the node definition. There is "
            "no default workload; state what the node runs.",
            subject_kind="node",
            subject_id=subject_id,
            segment_id=segment_id,
            node_id=node_id,
        )
    profile_body = _load_expected(reference, catalog, "profile")
    return reference, level, profile_body.get("adapter")


def _load_expected(ref: str, catalog: _ResolutionCatalog, expected_wrapper: str) -> dict[str, Any]:
    wrapper, body = _load_ref_or_object(ref, catalog)
    if wrapper != expected_wrapper:
        raise SessionResolutionError(
            f"expected catalog object {expected_wrapper!r}, got {wrapper!r}"
        )
    return body
