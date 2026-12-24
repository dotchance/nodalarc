# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Event stream — precompute timeline and write/publish events.

Propagates all satellites, computes visibility at each step,
emits ClockTick + TimelinePositionSnapshot every step,
emits VisibilityEvents on state changes.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any, Literal

from nodalarc.body_frames import BodyFrame
from nodalarc.frames import EcefVec3, GeoPosition
from nodalarc.ground_handover import resolve_station_ground_scheduling
from nodalarc.ground_terminals import (
    TerminalPhysicsProfile,
    ground_terminal_interface_indices,
    ground_terminal_type,
    satellite_terminal_index_pools_by_target_body,
    station_ground_terminal_type,
    terminal_physics_profile,
    terminal_physics_profiles,
)
from nodalarc.models.addressing import (
    AssignedPairPools,
    AssignedSpacePair,
)
from nodalarc.models.events import (
    ClockTick,
    EphemerisNodeFixed,
    EphemerisNodeKeplerian,
    EphemerisNodeTLE,
    NodePosition,
    SessionEphemeris,
)
from nodalarc.models.ground_policy import (
    HandoverPolicySpec,
    HysteresisParameters,
    RankingComponent,
    SelectionPolicySpec,
)
from nodalarc.models.link_decisions import UnscheduledPair
from nodalarc.models.session import GroundSchedulingConfig
from nodalarc.ome_inputs import ephemeris_body_frames
from nodalarc.ome_runtime import (
    GroundStationFile,
    OmeAddressing,
    SatelliteNode,
    isl_terminal_for_interface,
    satellite_node_id,
)
from nodalarc.physics import PhysicsContext, advance_mean_elements, body_fixed_from_geodetic
from nodalarc.physics.lighttime import Endpoint
from nodalarc.physics.satellites import orbit_model_for

from ome.direction_checks import PairSignals
from ome.event_diff import (
    PairDecision,
    SpacePairDecision,
    diff_allocated_visibility_events,
)
from ome.ground_visibility_engine import (
    DwellPassState,
    GroundGeometry,
    GroundPassLookahead,
    evaluate_ground_visibility,
)
from ome.isl_engine import (
    IslFeasibilityResult,
    IslTerminalConstraints,
    SpacePair,
    evaluate_space_feasibility,
    isl_direction_reasons,
    pair_limits,
)
from ome.link_allocator import (
    LinkAllocationResult,
    UsablePair,
    allocate_links,
)
from ome.long_delay_signals import (
    NO_SIGNALS,
    DirectionSignal,
    PairSignal,
    advance_long_delay_contacts,
    close_deaf_windows,
    keeps_link,
)
from ome.propagation_engine import (
    PropagatedState,
    SessionPropagatorId,
    build_node_positions,
    element_anchor_epoch_unix,
    propagate_satellites,
    satellite_endpoints,
)
from ome.selection_policies import validate_selection_score_scale_compatibility
from ome.snapshot_builder import LinkSnapshotSource
from ome.snapshot_builder import build_link_state_snapshot as build_link_state_snapshot
from ome.telemetry import (
    SEG_ALLOCATOR,
    SEG_DIFF,
    SEG_ISL,
    SEG_PROPAGATION,
    SEG_SIGNALS,
    SEG_VISIBILITY,
    StepTimings,
)
from ome.types import (
    GroundVisibilityDecision,
    GroundVisibilityDecisionMap,
    LongDelayContacts,
    MbbTeardownState,
    PairStates,
    ReceiveWindows,
)
from ome.visibility import GroundVisibility

logger = logging.getLogger(__name__)

# The names OME gives the terminal pools that ground links draw on. The allocator treats a
# pool's name as opaque; the name is the second half of the capacity text of a refusal
# ("<node>.<pool>"), which is why these two keep their published wording.
GROUND_STATION_POOL = "terminals"


def satellite_ground_pool(reference_body: str) -> str:
    """The pool of a satellite's terminals that serve ground stations on one body."""
    return f"ground_terminals[{reference_body}]"


def ground_terminal_pools(
    *,
    gs_terminal_indices: Mapping[str, Sequence[int]],
    sat_terminal_indices_by_body: Mapping[str, Mapping[str, Sequence[int]]],
) -> dict[str, dict[str, tuple[int, ...]]]:
    """Every node's named terminal pools for ground links: a ground station's one pool, and
    one pool per target body on a satellite."""
    pools: dict[str, dict[str, tuple[int, ...]]] = {
        gs_id: {GROUND_STATION_POOL: tuple(indices)}
        for gs_id, indices in gs_terminal_indices.items()
    }
    for sat_id, by_body in sat_terminal_indices_by_body.items():
        if sat_id in pools:
            raise ValueError(f"Node {sat_id} is both a ground station and a satellite")
        pools[sat_id] = {
            satellite_ground_pool(reference_body): tuple(indices)
            for reference_body, indices in by_body.items()
        }
    return pools


def ground_usable_pairs(
    *,
    visible_per_station: Mapping[str, Sequence[GroundVisibility]],
    gs_reference_bodies: Mapping[str, str],
    stating_nodes: Collection[str],
    pair_pools: Mapping[tuple[str, str], AssignedPairPools] | None,
) -> list[UsablePair]:
    """The allocator's usable pairs for one tick of ground visibility.

    A station that states scheduling chooses by its policy, so the pair carries the station's
    view; a station that states none has no view, and NodalArc's default chooses for it.

    ``pair_pools`` names each pair's link rule and the pool it draws on at each node. ``None``
    is a context built with no link rules (``build_step_context``): its pairs name no rule,
    the station's pool is its every terminal and the satellite's is the one that serves the
    station's body.
    """
    usable: list[UsablePair] = []
    for gs_id, visibles in sorted(visible_per_station.items()):
        if not visibles:
            continue
        reference_body = gs_reference_bodies.get(gs_id)
        if reference_body is None:
            raise ValueError(
                f"Ground station {gs_id} has no reference_body; the pool its satellites "
                "serve it from cannot be named"
            )
        states = gs_id in stating_nodes
        for visibility in visibles:
            sat_id = visibility.sat_id
            station_first = gs_id < sat_id
            pair = (gs_id, sat_id) if station_first else (sat_id, gs_id)
            if pair_pools is None:
                station_pool, satellite_pool = (
                    GROUND_STATION_POOL,
                    satellite_ground_pool(reference_body),
                )
                rule_id = None
                pool_a, pool_b = (
                    (station_pool, satellite_pool)
                    if station_first
                    else (satellite_pool, station_pool)
                )
            else:
                try:
                    stated = pair_pools[pair]
                except KeyError as exc:
                    raise ValueError(
                        f"Ground pair {pair} is usable but the session states no link rule "
                        "and terminal pools for it"
                    ) from exc
                rule_id, pool_a, pool_b = stated
            view = visibility if states else None
            usable.append(
                UsablePair(
                    pair=pair,
                    rule_id=rule_id,
                    pool_a=pool_a,
                    pool_b=pool_b,
                    range_km=visibility.range_km,
                    view_a=view if station_first else None,
                    view_b=None if station_first else view,
                )
            )
    return usable


def space_usable_pairs(
    *,
    pairs: Sequence[AssignedSpacePair],
    feasibility: Mapping[tuple[str, str], IslFeasibilityResult],
    kept: frozenset[tuple[str, str]] = frozenset(),
) -> list[UsablePair]:
    """The allocator's usable pairs for one tick among the pairs between two space nodes whose
    terminals OME assigns: those physics finds usable, and those held that one direction keeps
    (``kept``). Each carries its link rule and the pool it draws on at each
    node. Neither node states scheduling, so the pair carries no view."""
    return [
        UsablePair(
            pair=item.pair,
            rule_id=item.rule_id,
            pool_a=item.end_a.pool,
            pool_b=item.end_b.pool,
            range_km=feasibility[item.pair].range_km,
            view_a=None,
            view_b=None,
        )
        for item in pairs
        if feasibility[item.pair].feasible or item.pair in kept
    ]


def build_session_ephemeris(
    ctx: StepContext,
    epoch_unix: float,
    epoch_id: int,
) -> SessionEphemeris:
    """Build SessionEphemeris from session context.

    Maps satellites to the ephemeris node type matching the selected
    propagator and ground stations to EphemerisNodeFixed. Published once per
    epoch to NODALARC_SESSION.
    """
    import math

    nodes: dict[str, EphemerisNodeKeplerian | EphemerisNodeTLE | EphemerisNodeFixed] = {}

    def _meta(node_id: str) -> dict[str, object]:
        # Every node the ephemeris names carries its resolved identity.
        raw = ctx.node_metadata[node_id]
        meta: dict[str, object] = {
            key: raw[key] for key in ("segment_id", "local_node_id", "namespace")
        }
        if raw.get("tags") is not None:
            meta["tags"] = raw["tags"]
        return meta

    for sat in ctx.satellites:
        node_id = satellite_node_id(sat, ctx.addressing)
        reference_body = sat.central_body
        if reference_body not in ctx.body_frames:
            raise ValueError(
                f"Session ephemeris missing resolved body primitive facts for satellite "
                f"{node_id!r} central_body={reference_body!r}"
            )
        sat_propagator_id = getattr(sat, "propagator_id", None) or ctx.propagator_id
        if sat_propagator_id == "mixed":
            raise ValueError(
                f"Satellite {node_id} is missing propagator_id in mixed-propagator session"
            )
        if sat_propagator_id == "sgp4-tle":
            if reference_body != "earth":
                raise ValueError(
                    f"Satellite {node_id} uses central_body={reference_body!r}; "
                    "SGP4/TLE ephemeris is Earth-only"
                )
            if sat.tle_line_1 is None or sat.tle_line_2 is None:
                raise ValueError(
                    f"Satellite {node_id} has no TLE lines; cannot build SGP4 ephemeris"
                )
            nodes[node_id] = EphemerisNodeTLE(
                tle_line_1=sat.tle_line_1,
                tle_line_2=sat.tle_line_2,
                plane=sat.plane,
                slot=sat.slot,
                norad_id=sat.norad_id,
                reference_body=reference_body,
                frame_id=reference_body,
                **_meta(node_id),
            )
        else:
            # The wire contract labels these elements as valid at this
            # ephemeris' epoch_unix, and consumers propagate from that
            # instant. Derive them there from the owned working photograph;
            # identity when the epochs align, never a silent relabeling.
            wire_elements = advance_mean_elements(
                sat.elements,
                epoch_unix - element_anchor_epoch_unix(sat, node_id),
                body_frame=ctx.body_frames[reference_body],
                model=orbit_model_for(sat_propagator_id),
            )
            nodes[node_id] = EphemerisNodeKeplerian(
                propagator=sat_propagator_id,
                semi_major_axis_km=wire_elements.semi_major_axis_km,
                eccentricity=wire_elements.eccentricity,
                inclination_deg=math.degrees(wire_elements.inclination_rad),
                raan_deg=math.degrees(wire_elements.raan_rad),
                argument_of_perigee_deg=math.degrees(wire_elements.argument_of_perigee_rad),
                mean_anomaly_deg=math.degrees(wire_elements.mean_anomaly_rad),
                plane=sat.plane,
                slot=sat.slot,
                reference_body=reference_body,
                frame_id=reference_body,
                **_meta(node_id),
            )

    for gs_id, (_ecef, geo) in ctx.gs_positions.items():
        gs_reference_body = ctx.gs_reference_bodies.get(gs_id)
        if gs_reference_body is None:
            raise ValueError(
                f"Session ephemeris missing resolved reference_body for ground node {gs_id!r}"
            )
        if gs_reference_body not in ctx.body_frames:
            raise ValueError(
                f"Session ephemeris missing resolved body primitive facts for ground node "
                f"{gs_id!r} reference_body={gs_reference_body!r}"
            )
        nodes[gs_id] = EphemerisNodeFixed(
            lat_deg=geo.lat_deg,
            lon_deg=geo.lon_deg,
            alt_km=geo.alt_km,
            reference_body=gs_reference_body,
            frame_id=gs_reference_body,
            **_meta(gs_id),
        )

    body_frames = ephemeris_body_frames(ctx.body_frames, ctx.active_bodies, ctx.physics)

    return SessionEphemeris(
        epoch_id=epoch_id,
        sim_time=datetime.fromtimestamp(epoch_unix, tz=UTC),
        epoch_unix=epoch_unix,
        nodes=nodes,
        body_frames=body_frames,
    )


class TimelineEvent:
    """A single event in the precomputed timeline."""

    __slots__ = ("timestamp_s", "event_type", "data")

    def __init__(self, timestamp_s: float, event_type: str, data: Any) -> None:
        self.timestamp_s = timestamp_s
        self.event_type = event_type
        self.data = data


# ---------------------------------------------------------------------------
# Per-step computation — extracted for real-time stepped emission
# ---------------------------------------------------------------------------

from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class StepContext:
    """Session-constant arguments for compute_step(). Built once, reused every step."""

    satellites: list[SatelliteNode]
    addressing: OmeAddressing
    gs_positions: dict[str, tuple[EcefVec3, GeoPosition]]
    gs_min_elevations: dict[str, float]
    # Every node's named terminal pools, as the link allocator takes them.
    terminal_pools: dict[str, dict[str, tuple[int, ...]]]
    gs_selection_policies: dict[str, SelectionPolicySpec]
    gs_selection_policy_names: dict[str, str]
    gs_handover_policies: dict[str, HandoverPolicySpec]
    gs_service_priorities: dict[str, int]
    ground_ranking_order: tuple[RankingComponent, ...]
    gs_handover_modes: dict[str, Literal["bbm", "mbb"]]
    gs_mbb_overlap_ticks: dict[str, int]
    gs_mbb_reserve: dict[str, int]
    ground_mbb_preemption: str
    ground_successor_abort_policy: str
    ground_cross_tenant_displacement: str
    ground_bbm_acquire_timeout_ticks: int
    ignored_ground_capacity_fields: tuple[str, ...]
    ground_link_model: Literal["geometry_only", "terminal_physics"]
    gs_terminal_profiles: dict[str, TerminalPhysicsProfile]
    sat_ground_terminal_profiles: dict[str, tuple[TerminalPhysicsProfile, ...]]
    # Per-GS tenant scope (Direction 2 — multi-tenant from day one) and
    # reference body (Direction 3 — multi-body from day one). Both
    # already exist on resolved ground-station facts; the StepContext carries them
    # so every visibility decision is tenant- and body-attributable.
    gs_tenant_ids: dict[str, str]
    gs_reference_bodies: dict[str, str]
    ground_candidate_satellites_by_gs: dict[str, tuple[str, ...]]
    # The pairs on terminals assigned per pass that the resolver classed long-delay: each pass
    # between them is a contact.
    long_delay_access_pairs: frozenset[tuple[str, str]]
    # The candidate pairs between two space nodes whose terminals OME assigns per pass.
    assigned_space_pairs: tuple[AssignedSpacePair, ...]
    # The ground stations that state scheduling. Every other station's links are chosen by
    # NodalArc's default.
    stating_nodes: frozenset[str]
    # Each ground pair's link rule and pools; None in a context built with no link rules.
    ground_pair_pools: dict[tuple[str, str], AssignedPairPools] | None
    # The ``n`` each link rule states.
    rule_n: dict[str, int]
    ground_pair_terminal_types: dict[tuple[str, str], str]
    node_metadata: dict[str, dict[str, object]]
    sat_isl_terminal_constraints: dict[str, dict[str, IslTerminalConstraints]]
    propagator_id: SessionPropagatorId
    body_frames: dict[str, BodyFrame]
    physics: PhysicsContext
    active_bodies: frozenset[str] = field(default_factory=frozenset)
    polar_seam_enabled: bool = False
    latitude_threshold_deg: float = 70.0
    ground_policy_lookahead_horizon_ticks: int = 0
    ground_policy_lookahead_horizon_ticks_by_gs: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.active_bodies:
            raise ValueError("StepContext requires active_bodies derived from resolved session")

    @cached_property
    def signal_pairs(self) -> list[tuple[str, str]]:
        """Every ground candidate (station, satellite) and every candidate between two space
        nodes (sorted ends)."""
        ground = [
            (gs_id, sat_id)
            for gs_id, sat_ids in self.ground_candidate_satellites_by_gs.items()
            for sat_id in sat_ids
        ]
        return ground + [item.pair for item in self.assigned_space_pairs]

    @cached_property
    def assigned_space_candidates(self) -> list[SpacePair]:
        """The assigned pairs between two space nodes as the space feasibility check takes
        them: each end's limits are those of the mount its rule selects there."""

        def limits(end) -> IslTerminalConstraints:
            return IslTerminalConstraints(
                max_range_km=end.max_range_km,
                max_tracking_rate_deg_s=end.max_tracking_rate_deg_s,
                field_of_regard_deg=end.field_of_regard_deg,
                terminal_type=end.terminal_type,
            )

        return [
            SpacePair(
                pair=item.pair,
                link_type=item.link_type,
                constraints_a=limits(item.end_a),
                constraints_b=limits(item.end_b),
            )
            for item in self.assigned_space_pairs
        ]

    @cached_property
    def long_delay_space_pairs(self) -> list[SpacePair]:
        """The long-delay pairs between two space nodes."""
        return [
            item
            for item in self.assigned_space_candidates
            if item.pair in self.long_delay_access_pairs
        ]

    @cached_property
    def long_delay_ground_pairs(self) -> list[tuple[str, str]]:
        """The long-delay ground pairs, each as (station, satellite)."""
        return [
            (gs_id, sat_id)
            for gs_id, sat_ids in self.ground_candidate_satellites_by_gs.items()
            for sat_id in sat_ids
            if (min(gs_id, sat_id), max(gs_id, sat_id)) in self.long_delay_access_pairs
        ]

    @cached_property
    def allocated_pair_terminal_types(self) -> dict[tuple[str, str], str]:
        """The terminal type of every pair the allocator chooses among."""
        return {
            **self.ground_pair_terminal_types,
            **{item.pair: item.end_a.terminal_type for item in self.assigned_space_pairs},
        }

    @cached_property
    def home_terminals(self) -> dict[tuple[str, str], tuple[int | None, int | None]]:
        """The home terminal at each node of every pair that has one, in node-pair order."""
        return {
            item.pair: (item.end_a.home_terminal, item.end_b.home_terminal)
            for item in self.assigned_space_pairs
            if item.end_a.home_terminal is not None or item.end_b.home_terminal is not None
        }

    @cached_property
    def allocator_tenant_ids(self) -> dict[str, str]:
        """The tenant of every node that can lead a pair in the allocator: each ground station,
        and each end of an assigned pair between two space nodes."""
        tenants = dict(self.gs_tenant_ids)
        for item in self.assigned_space_pairs:
            for node_id, end in zip(item.pair, (item.end_a, item.end_b), strict=True):
                tenants[node_id] = end.tenant_id
        return tenants

    @cached_property
    def allocator_reference_bodies(self) -> dict[str, str]:
        """The body of every node that can lead a pair in the allocator: a station's reference
        body, a space node's central body."""
        bodies = dict(self.gs_reference_bodies)
        for item in self.assigned_space_pairs:
            for node_id, end in zip(item.pair, (item.end_a, item.end_b), strict=True):
                bodies[node_id] = end.central_body
        return bodies

    @cached_property
    def ground_geometry(self) -> GroundGeometry:
        """Every declared ground candidate's limits, resolved once for the session."""
        return GroundGeometry(
            physics=self.physics,
            body_frames=self.body_frames,
            gs_positions=self.gs_positions,
            gs_min_elevations=self.gs_min_elevations,
            gs_reference_bodies=self.gs_reference_bodies,
            ground_link_model=self.ground_link_model,
            gs_terminal_profiles=self.gs_terminal_profiles,
            sat_ground_terminal_profiles=self.sat_ground_terminal_profiles,
            pairs=[
                (gs_id, sat_id)
                for gs_id, sat_ids in self.ground_candidate_satellites_by_gs.items()
                for sat_id in sat_ids
            ],
        )


@dataclass(frozen=True)
class StepResult:
    """Named result of one OME tick.

    This replaces the former tuple return so callers cannot accidentally mix
    physics output, allocation state, and MBB teardown state by position.

    ``ground_decisions`` carries the typed per-pair visibility decisions
    the OME produced this tick. The OME main loop uses them to build
    ``GroundLinkDecisionSnapshot`` at every snapshot interval — the diagnostic
    companion to ``LinkStateSnapshot``.
    """

    events: list[TimelineEvent]
    positions: dict[str, NodePosition]
    # What physics found for every pair between two space nodes.
    space_feasibility: dict[tuple[str, str], IslFeasibilityResult]
    # The links chosen this tick, on the ground and in space.
    link_allocation: LinkAllocationResult
    ground_decisions: GroundVisibilityDecisionMap
    link_snapshot_source: LinkSnapshotSource
    propagated_states: dict[str, PropagatedState]
    sim_time: datetime
    sim_time_unix: float
    step: int
    # Wall-time attribution for this tick's physics segments. The pacing
    # loop extends it with publish/sleep segments; the perf harness reads
    # the same instrument. Mutable telemetry riding on a frozen result is
    # deliberate: it is derived observability data, not authority state.
    timings: StepTimings = field(default_factory=StepTimings)

    @property
    def associations(self) -> dict[tuple[str, str], tuple[int, int]]:
        return self.link_allocation.associations

    @property
    def ground_unscheduled_pairs(self) -> tuple[UnscheduledPair, ...]:
        """The unscheduled pairs of the ground decision snapshot: those whose decision it
        carries. The snapshot is the surface frame's record; a pair between two space nodes
        states its reason on its VisibilityEvent."""
        return tuple(
            unscheduled
            for unscheduled in self.link_allocation.unscheduled_pairs
            if unscheduled.pair in self.ground_decisions
        )

    @property
    def pending_teardowns(self) -> MbbTeardownState:
        return self.link_allocation.pending_teardowns


@dataclass(frozen=True)
class TimelineWindowResult:
    """Named result for precomputed OME windows.

    Lookahead windows are predictive. They may be useful for proactive
    scheduling, but they are not authoritative dispatch state and must not be
    replayed as if they came from the live pacing loop.
    """

    events: list[TimelineEvent]
    link_state: PairStates
    associations: dict[tuple[str, str], tuple[int, int]]
    pending_teardowns: MbbTeardownState
    receive_windows: ReceiveWindows
    long_delay_contacts: LongDelayContacts
    predictive: bool = False


def _future_capacity_field_paths(terminals: tuple[object, ...], *, base_path: str) -> list[str]:
    paths: list[str] = []
    for idx, terminal in enumerate(terminals):
        for field_name in ("gateway_beam_quota", "user_terminal_beam_quota"):
            if getattr(terminal, field_name, None) is not None:
                paths.append(f"{base_path}[{idx}].{field_name}")
    return paths


def _normalize_handover_policy(policy: HandoverPolicySpec) -> HandoverPolicySpec:
    if policy.name == "none":
        if policy.params:
            raise ValueError("handover_policy.name='none' requires empty params")
        return policy.model_copy(deep=True)
    if policy.name == "hysteresis":
        return HandoverPolicySpec(
            name="hysteresis",
            params=HysteresisParameters(**policy.params).model_dump(),
        )
    raise ValueError(f"Unknown handover_policy.name={policy.name!r}")


def _require_body_frames(body_frames: Mapping[str, BodyFrame] | None) -> dict[str, BodyFrame]:
    if body_frames is None:
        raise ValueError(
            "build_step_context requires resolved body primitive facts; "
            "runtime physics must not use hard-coded body constants"
        )
    if not body_frames:
        raise ValueError("build_step_context received zero resolved body primitive facts")
    return dict(body_frames)


def _resolve_active_bodies_for_context(
    *,
    satellites: list[SatelliteNode],
    gs_reference_bodies: Mapping[str, str],
    active_bodies: frozenset[str] | None,
) -> frozenset[str]:
    required = {sat.central_body for sat in satellites}
    required.update(gs_reference_bodies.values())
    if not required:
        raise ValueError("StepContext cannot derive active_bodies from an empty node set")
    if active_bodies is None:
        return frozenset(required)
    if not active_bodies:
        raise ValueError("StepContext active_bodies cannot be empty")
    missing = sorted(required - set(active_bodies))
    if missing:
        raise ValueError(
            "StepContext active_bodies omits resolved node body/bodies: " + ", ".join(missing)
        )
    return active_bodies


def build_step_context(
    satellites: list[SatelliteNode],
    addressing: OmeAddressing,
    gs_file: GroundStationFile | None,
    propagator_id: SessionPropagatorId,
    ground_scheduling: GroundSchedulingConfig | None = None,
    polar_seam_enabled: bool = False,
    latitude_threshold_deg: float = 70.0,
    ground_link_model: Literal["geometry_only", "terminal_physics"] = "terminal_physics",
    ground_defaults_applied: bool = False,
    ground_candidate_satellites_by_gs: Mapping[str, tuple[str, ...]] | None = None,
    node_metadata: Mapping[str, Mapping[str, object]] | None = None,
    body_frames: Mapping[str, BodyFrame] | None = None,
    physics: PhysicsContext | None = None,
    active_bodies: frozenset[str] | None = None,
    long_delay_access_pairs: frozenset[tuple[str, str]] | None = None,
    assigned_space_pairs: Sequence[AssignedSpacePair] | None = None,
    ground_pair_pools: Mapping[tuple[str, str], AssignedPairPools] | None = None,
    ground_rule_pools: Mapping[str, Mapping[str, Sequence[int]]] | None = None,
    rule_n: Mapping[str, int] | None = None,
) -> StepContext:
    """Build the per-session-constant context for compute_step().

    A session's context states each ground pair's link rule and terminal pools
    (``ground_pair_pools`` with ``ground_rule_pools``) and each rule's ``n`` (``rule_n``). A
    context built from stations and satellites alone states none: its ground pairs name no
    rule, a station's pool is its every terminal and a satellite's pools are by target body.
    """
    if (ground_pair_pools is None) != (ground_rule_pools is None):
        raise ValueError(
            "build_step_context takes each ground pair's rule and pools together with the "
            "pools' terminals, or neither"
        )
    if long_delay_access_pairs is None:
        raise ValueError(
            "build_step_context requires the session's long-delay pairs on assigned terminals "
            "(an empty set when it has none): each pass between them is a contact OME names"
        )
    if assigned_space_pairs is None:
        raise ValueError(
            "build_step_context requires the session's assigned pairs between space nodes (an "
            "empty sequence when it has none): OME chooses among them at every tick"
        )
    resolved_body_frames = _require_body_frames(body_frames)
    if physics is None:
        raise ValueError(
            "build_step_context requires the session's physics context; OME never "
            "places bodies without the platform's ephemeris data"
        )
    node_metadata_map = {node_id: dict(value) for node_id, value in (node_metadata or {}).items()}
    has_ground_stations = gs_file is not None and bool(gs_file.stations)
    if has_ground_stations and ground_scheduling is None:
        raise ValueError(
            "build_step_context requires explicit ground_scheduling when ground stations "
            "exist; NodalArc does not silently choose selection or handover policy"
        )
    ground_scheduling = ground_scheduling or GroundSchedulingConfig()
    sat_isl_terminal_constraints: dict[str, dict[str, IslTerminalConstraints]] = {}
    sat_ground_terminal_types: dict[str, str] = {}
    sat_ground_terminal_profiles: dict[str, tuple[TerminalPhysicsProfile, ...]] = {}
    sat_ground_terminal_indices_by_body: dict[str, dict[str, tuple[int, ...]]] = {}
    ignored_capacity_fields: list[str] = []
    require_ground_physics = ground_link_model == "terminal_physics" and has_ground_stations
    for sat in satellites:
        nid = satellite_node_id(sat, addressing)
        if has_ground_stations:
            sat_ground_terminal_indices_by_body[nid] = (
                satellite_terminal_index_pools_by_target_body(
                    tuple(sat.ground_terminals),
                    total_count=sat.ground_terminal_count,
                )
            )
        if has_ground_stations and sat.ground_terminals:
            ignored_capacity_fields.extend(
                _future_capacity_field_paths(
                    tuple(sat.ground_terminals),
                    base_path=f"satellites.{nid}.ground_terminals",
                )
            )
            sat_ground_terminal_types[nid] = ground_terminal_type(sat.ground_terminals)
            if require_ground_physics:
                sat_ground_terminal_profiles[nid] = terminal_physics_profiles(
                    tuple(sat.ground_terminals),
                    profile_id=f"{nid}.ground_terminals",
                    endpoint="satellite",
                )
        constraints_by_iface: dict[str, IslTerminalConstraints] = {}
        for idx in range(sat.isl_terminal_count):
            iface = f"isl{idx}"
            term = isl_terminal_for_interface(sat.isl_terminals, iface)
            constraints_by_iface[iface] = IslTerminalConstraints(
                max_range_km=float(term.max_range_km),
                max_tracking_rate_deg_s=float(term.max_tracking_rate_deg_s),
                field_of_regard_deg=float(term.field_of_regard_deg),
                terminal_type=str(term.type),
            )
        sat_isl_terminal_constraints[nid] = constraints_by_iface

    gs_positions: dict[str, tuple[EcefVec3, GeoPosition]] = {}
    gs_min_elevations: dict[str, float] = {}
    gs_terminal_indices: dict[str, tuple[int, ...]] = {}
    gs_selection_policies: dict[str, SelectionPolicySpec] = {}
    gs_selection_policy_names: dict[str, str] = {}
    gs_handover_policies: dict[str, HandoverPolicySpec] = {}
    gs_handover_modes: dict[str, Literal["bbm", "mbb"]] = {}
    gs_mbb_overlap_ticks: dict[str, int] = {}
    gs_mbb_reserve: dict[str, int] = {}
    gs_service_priorities: dict[str, int] = {}
    gs_tenant_ids: dict[str, str] = {}
    gs_reference_bodies: dict[str, str] = {}
    declared_ground_candidates: dict[str, tuple[str, ...]] = {}
    gs_terminal_types: dict[str, str] = {}
    gs_terminal_profiles: dict[str, TerminalPhysicsProfile] = {}
    ground_pair_terminal_types: dict[tuple[str, str], str] = {}
    if gs_file:
        ignored_capacity_fields.extend(
            _future_capacity_field_paths(
                tuple(gs_file.default_terminals),
                base_path="ground_stations.default_terminals",
            )
        )
        for _i, station in enumerate(gs_file.stations):
            node_id = addressing.gs_id(station.name)
            geo = GeoPosition(station.lat_deg, station.lon_deg, (station.alt_m or 0) / 1000.0)
            try:
                body_frame = resolved_body_frames[station.reference_body]
            except KeyError as exc:
                raise ValueError(
                    f"Ground station {node_id!r} references body {station.reference_body!r}, "
                    "but resolved body primitive facts are missing"
                ) from exc
            ecef = EcefVec3(body_fixed_from_geodetic(geo, body_frame))
            gs_positions[node_id] = (ecef, geo)
            gs_min_elevations[node_id] = (
                station.min_elevation_deg
                if station.min_elevation_deg is not None
                else gs_file.default_min_elevation_deg
            )
            gs_terminal_types[node_id] = station_ground_terminal_type(gs_file, station)
            effective_terminals = station.terminals or gs_file.default_terminals
            gs_terminal_indices[node_id] = ground_terminal_interface_indices(
                tuple(effective_terminals)
            )
            if station.terminals is not None:
                ignored_capacity_fields.extend(
                    _future_capacity_field_paths(
                        tuple(station.terminals),
                        base_path=f"ground_stations.stations.{station.name}.terminals",
                    )
                )
            if require_ground_physics:
                gs_terminal_profiles[node_id] = terminal_physics_profile(
                    tuple(effective_terminals),
                    profile_id=f"{node_id}.terminals",
                    endpoint="ground",
                )
            gs_service_priorities[node_id] = station.service_priority
            gs_tenant_ids[node_id] = station.tenant_id
            gs_reference_bodies[node_id] = station.reference_body
            if not station.states_scheduling:
                # NodalArc's default chooses this station's links: it has no policy of its
                # own, and takes none from another station or from a default.
                continue
            station_scheduling = resolve_station_ground_scheduling(
                ground_scheduling,
                gs_file,
                station,
                apply_ground_defaults=not ground_defaults_applied,
            ).scheduling
            selection_policy = station_scheduling.selection_policy.model_copy(deep=True)
            handover_policy = _normalize_handover_policy(station_scheduling.handover_policy)
            gs_selection_policies[node_id] = selection_policy
            gs_selection_policy_names[node_id] = selection_policy.name
            gs_handover_policies[node_id] = handover_policy
            gs_handover_modes[node_id] = station_scheduling.handover_mode
            gs_mbb_overlap_ticks[node_id] = (
                station_scheduling.mbb_overlap_ticks
                if station_scheduling.handover_mode == "mbb"
                else 0
            )
            gs_mbb_reserve[node_id] = (
                station_scheduling.mbb_reserve if station_scheduling.handover_mode == "mbb" else 0
            )

        if ground_candidate_satellites_by_gs is None:
            raise ValueError(
                "build_step_context requires a declared ground-link candidate map "
                "when ground stations exist"
            )
        missing = sorted(set(gs_terminal_types) - set(ground_candidate_satellites_by_gs))
        extra = sorted(set(ground_candidate_satellites_by_gs) - set(gs_terminal_types))
        if missing or extra:
            raise ValueError(
                "Ground candidate map does not match ground station universe: "
                f"missing={missing}, extra={extra}"
            )
        for gs_id in sorted(gs_terminal_types):
            candidates = tuple(ground_candidate_satellites_by_gs[gs_id])
            unknown = sorted(set(candidates) - set(sat_ground_terminal_types))
            if unknown:
                raise ValueError(
                    f"Ground station {gs_id} declares unknown access candidate(s): "
                    f"{', '.join(unknown)}"
                )
            declared_ground_candidates[gs_id] = tuple(sorted(candidates))
        for gs_id, gs_type in gs_terminal_types.items():
            for sat_id in declared_ground_candidates[gs_id]:
                sat_type = sat_ground_terminal_types[sat_id]
                if gs_type != sat_type:
                    raise ValueError(
                        f"Ground terminal type mismatch for {gs_id}<->{sat_id}: "
                        f"ground station uses {gs_type!r}, satellite uses {sat_type!r}. "
                        "Mixed terminal types require an explicit compatibility model."
                    )
                pair = (min(gs_id, sat_id), max(gs_id, sat_id))
                ground_pair_terminal_types[pair] = gs_type

    validate_selection_score_scale_compatibility(
        policies=gs_selection_policies,
        ranking_order=tuple(ground_scheduling.ranking_order),
    )

    lookahead_horizon_ticks_by_gs = {
        gs_id: int(policy.params["lookahead_horizon_ticks"])
        for gs_id, policy in gs_selection_policies.items()
        if policy.name == "longest-remaining-pass"
    }
    lookahead_horizon_ticks = (
        max(lookahead_horizon_ticks_by_gs.values()) if lookahead_horizon_ticks_by_gs else 0
    )

    ignored_capacity_tuple = tuple(sorted(set(ignored_capacity_fields)))
    resolved_active_bodies = _resolve_active_bodies_for_context(
        satellites=satellites,
        gs_reference_bodies=gs_reference_bodies,
        active_bodies=active_bodies,
    )

    terminal_pools = ground_terminal_pools(
        gs_terminal_indices=gs_terminal_indices,
        sat_terminal_indices_by_body=sat_ground_terminal_indices_by_body,
    )
    for node_id, rule_pools in (ground_rule_pools or {}).items():
        for pool_name, indices in rule_pools.items():
            terminal_pools.setdefault(node_id, {})[pool_name] = tuple(indices)
    for item in assigned_space_pairs:
        for node_id, end in zip(item.pair, (item.end_a, item.end_b), strict=True):
            if node_id not in sat_isl_terminal_constraints:
                raise ValueError(
                    f"assigned pair {item.pair} of link rule {item.rule_id!r} names "
                    f"{node_id!r}, which is not a space node of this session"
                )
            pool = terminal_pools.setdefault(node_id, {}).setdefault(
                end.pool, tuple(end.terminal_indices)
            )
            if pool != tuple(end.terminal_indices):
                raise ValueError(
                    f"terminal pool {end.pool!r} of {node_id!r} is stated with two sets of "
                    f"terminals: {pool} and {tuple(end.terminal_indices)}"
                )

    return StepContext(
        satellites=satellites,
        addressing=addressing,
        gs_positions=gs_positions,
        gs_min_elevations=gs_min_elevations,
        terminal_pools=terminal_pools,
        gs_selection_policies=gs_selection_policies,
        gs_selection_policy_names=gs_selection_policy_names,
        gs_handover_policies=gs_handover_policies,
        gs_service_priorities=gs_service_priorities,
        ground_ranking_order=tuple(ground_scheduling.ranking_order),
        gs_handover_modes=gs_handover_modes,
        gs_mbb_overlap_ticks=gs_mbb_overlap_ticks,
        gs_mbb_reserve=gs_mbb_reserve,
        ground_mbb_preemption=ground_scheduling.mbb_preemption,
        ground_successor_abort_policy=ground_scheduling.successor_abort_policy,
        ground_cross_tenant_displacement=ground_scheduling.cross_tenant_displacement,
        ground_bbm_acquire_timeout_ticks=ground_scheduling.bbm_acquire_timeout_ticks,
        ignored_ground_capacity_fields=ignored_capacity_tuple,
        ground_link_model=ground_link_model,
        gs_terminal_profiles=gs_terminal_profiles,
        sat_ground_terminal_profiles=sat_ground_terminal_profiles,
        gs_tenant_ids=gs_tenant_ids,
        gs_reference_bodies=gs_reference_bodies,
        ground_candidate_satellites_by_gs=declared_ground_candidates,
        long_delay_access_pairs=frozenset(long_delay_access_pairs),
        assigned_space_pairs=tuple(assigned_space_pairs),
        stating_nodes=frozenset(gs_handover_modes),
        ground_pair_pools=dict(ground_pair_pools) if ground_pair_pools is not None else None,
        rule_n=dict(rule_n or {}),
        ground_pair_terminal_types=ground_pair_terminal_types,
        node_metadata=node_metadata_map,
        sat_isl_terminal_constraints=sat_isl_terminal_constraints,
        propagator_id=propagator_id,
        body_frames=resolved_body_frames,
        physics=physics,
        active_bodies=resolved_active_bodies,
        polar_seam_enabled=polar_seam_enabled,
        latitude_threshold_deg=latitude_threshold_deg,
        ground_policy_lookahead_horizon_ticks=lookahead_horizon_ticks,
        ground_policy_lookahead_horizon_ticks_by_gs=lookahead_horizon_ticks_by_gs,
    )


def _build_link_snapshot_source(
    *,
    long_delay_contacts: LongDelayContacts,
    decisions: Mapping[tuple[str, str], PairDecision],
    allocation: LinkAllocationResult,
    long_delay_pairs: frozenset[tuple[str, str]],
    receive_windows: ReceiveWindows,
) -> LinkSnapshotSource:
    """Derive authoritative snapshot state from current tick facts.

    This does not inspect emitted VisibilityEvents or event-diff transition
    state. Snapshots are committed state; events are deltas after state.
    """
    link_state: dict[tuple[str, str], tuple[bool, bool]] = {}
    latencies_ms: dict[tuple[str, str], tuple[float, float]] = {}
    ranges_km: dict[tuple[str, str], float] = {}
    forwarding_pairs = (
        set(allocation.scheduled_pairs)
        | set(allocation.pending_teardowns)
        | {unscheduled.pair for unscheduled in allocation.unscheduled_pairs}
    )
    for pair in sorted(forwarding_pairs):
        decision = decisions.get(pair)
        if decision is None:
            raise ValueError(
                "Cannot build authoritative LinkStateSnapshot source for pair "
                f"{pair}: the allocator referenced a pair physics gave no decision for"
            )
        scheduled = pair in allocation.scheduled_pairs
        if not decision.visible:
            raise ValueError(
                "Cannot build authoritative LinkStateSnapshot source for pair "
                f"{pair}: allocator referenced an invisible pair"
            )
        if scheduled and pair not in allocation.associations:
            raise ValueError(
                "Cannot build authoritative LinkStateSnapshot source for scheduled "
                f"pair {pair}: missing terminal association"
            )
        link_state[pair] = (decision.visible, scheduled)
        latencies_ms[pair] = (decision.latency_a_to_b_ms, decision.latency_b_to_a_ms)
        ranges_km[pair] = decision.range_km

    return LinkSnapshotSource(
        link_state=link_state,
        associations=dict(allocation.associations),
        pending_teardowns=dict(allocation.pending_teardowns),
        ranges_km=ranges_km,
        latencies_ms=latencies_ms,
        # Copies: the pacing loop changes the contacts and the windows in place on the next
        # tick, and the snapshot is built later on the publisher thread.
        contacts_opened={
            pair: contact.opened_at
            for pair, contact in long_delay_contacts.items()
            if contact.opened_at is not None
        },
        signals={
            pair: (long_delay_contacts[pair].signals if pair in long_delay_contacts else NO_SIGNALS)
            for pair in sorted(long_delay_pairs)
            if pair in link_state or pair in long_delay_contacts
        },
        receiving_terminals={
            (node_id, window.old_pair): index
            for (node_id, index), window in receive_windows.items()
            if window.old_pair in long_delay_contacts
        },
    )


def _long_delay_pair_signals(
    ctx: StepContext,
    *,
    endpoints: Mapping[str, Endpoint],
    sent: PairSignals,
    sat_states: Mapping[str, PropagatedState],
    sim_time_unix: float,
) -> dict[tuple[str, str], PairSignal]:
    """Both directions of every long-delay pair at a tick, from geometry alone: the signal sent
    now (the tick's own, ``sent``) and the signal arriving now, each against both ends' limits."""
    ground, space = ctx.long_delay_ground_pairs, ctx.long_delay_space_pairs
    if not ground and not space:
        return {}
    arriving = PairSignals.received_at(
        ctx.physics,
        ctx.body_frames,
        endpoints,
        [*ground, *(item.pair for item in space)],
        sim_time_unix,
    )
    found: dict[tuple[str, str], PairSignal] = {}

    sent_up, sent_down = ctx.ground_geometry.open_directions(ground, *sent.directions(ground))
    arriving_up, arriving_down = arriving.directions(ground)
    heard_up, heard_down = ctx.ground_geometry.open_directions(ground, arriving_up, arriving_down)
    for row, (gs_id, sat_id) in enumerate(ground):
        up = DirectionSignal(sent_up[row], heard_up[row], float(arriving_up.light_time_s[row]))
        down = DirectionSignal(
            sent_down[row], heard_down[row], float(arriving_down.light_time_s[row])
        )
        if gs_id < sat_id:
            found[(gs_id, sat_id)] = PairSignal(a_to_b=up, b_to_a=down)
        else:
            found[(sat_id, gs_id)] = PairSignal(a_to_b=down, b_to_a=up)

    pairs = [item.pair for item in space]
    limits = [
        pair_limits(
            item,
            polar_seam=ctx.polar_seam_enabled
            and sat_states[item.pair[0]].central_body == sat_states[item.pair[1]].central_body,
        )
        for item in space
    ]
    (sent_ab, sent_ba), (heard_ab, heard_ba) = (
        isl_direction_reasons(
            signals=signals,
            body_frames=ctx.body_frames,
            pairs=pairs,
            limits=limits,
            latitude_threshold_deg=ctx.latitude_threshold_deg,
        )
        for signals in (sent, arriving)
    )
    arriving_ab, arriving_ba = arriving.directions(pairs)
    for row, item in enumerate(space):
        # Two terminals of different types never hear each other.
        matched = item.constraints_a.terminal_type == item.constraints_b.terminal_type
        found[item.pair] = PairSignal(
            a_to_b=DirectionSignal(
                matched and sent_ab[row] == "ok",
                matched and heard_ab[row] == "ok",
                float(arriving_ab.light_time_s[row]),
            ),
            b_to_a=DirectionSignal(
                matched and sent_ba[row] == "ok",
                matched and heard_ba[row] == "ok",
                float(arriving_ba.light_time_s[row]),
            ),
        )
    return found


def _keep_working_directions(
    decisions: dict[tuple[str, str], PairDecision],
    *,
    held: Mapping[tuple[str, str], tuple[int, int]],
    signals: Mapping[tuple[str, str], PairSignal],
) -> frozenset[tuple[str, str]]:
    """The held long-delay pairs that one direction alone keeps, marked usable in ``decisions``
    in place. Physics refuses such a pair a new link, since that needs both directions."""
    kept = frozenset(
        pair
        for pair in held
        if pair in signals and not decisions[pair].visible and keeps_link(signals[pair])
    )
    for pair in kept:
        decision = decisions[pair]
        if isinstance(decision, GroundVisibilityDecision):
            decisions[pair] = replace(
                decision, visible=True, reject_reason="ok", rejecting_endpoint="none"
            )
        else:
            assert isinstance(decision, SpacePairDecision)
            decisions[pair] = replace(decision, visible=True, reject_reason="ok")
    return kept


def _with_kept_ground_views(
    visible_per_station: Mapping[str, Sequence[GroundVisibility]],
    *,
    kept: frozenset[tuple[str, str]],
    decisions: Mapping[tuple[str, str], PairDecision],
) -> dict[str, list[GroundVisibility]]:
    """Each station's usable satellites, with those that one direction alone keeps. Such a
    satellite has no time left in its pass."""
    views = {gs_id: list(visible) for gs_id, visible in visible_per_station.items()}
    for pair in sorted(kept):
        decision = decisions[pair]
        if not isinstance(decision, GroundVisibilityDecision):
            continue
        gs_id = pair[0] if pair[0] in views else pair[1]
        views[gs_id].append(
            GroundVisibility(
                sat_id=pair[1] if pair[0] == gs_id else pair[0],
                visible=True,
                elevation_deg=decision.elevation_deg,
                range_km=decision.range_km,
                remaining_visible_s=0.0,
                reject_reason="ok",
                azimuth_deg=decision.azimuth_deg,
                sat_off_nadir_deg=decision.sat_off_nadir_deg,
            )
        )
    return views


def compute_step(
    ctx: StepContext,
    epoch_unix: float,
    step: int,
    step_seconds: float,
    timestamp_offset: float,
    link_state: PairStates,
    current_associations: dict[tuple[str, str], tuple[int, int]] | None = None,
    mbb_pending_teardowns: MbbTeardownState | None = None,
    dwell_state: dict[tuple[str, str], DwellPassState] | None = None,
    receive_windows: ReceiveWindows | None = None,
    long_delay_contacts: LongDelayContacts | None = None,
) -> StepResult:
    """Compute one step of the timeline. Mutates link_state in place.

    dwell_state is the rolling pass-frontier memo for longest-remaining-pass
    stations, mutated in place like link_state and reset wherever
    it resets. Callers that do not thread it still get identical results,
    at full-horizon re-walk cost per tick.

    receive_windows holds the ground terminals still receiving from a peer the allocator
    released, mutated in place and reset wherever link_state resets. It is allocator
    state: a caller that runs more than one tick threads it, or terminals look free while they
    still receive. A single-tick caller passes None and starts from no reception.

    long_delay_contacts holds each long-delay pair's contact (``ome.long_delay_signals``), mutated in
    place and reset wherever link_state resets. A caller that passes None starts from no contacts, so
    the long-delay links up at this tick open their contacts at it.

    Returns a StepResult with named physics, scheduling, and allocation fields.

    Pure computation — no I/O, no wall-time awareness.
    This is the Physicist role.
    """
    if current_associations is None:
        current_associations = {}
    if mbb_pending_teardowns is None:
        mbb_pending_teardowns = {}
    if long_delay_contacts is None:
        long_delay_contacts = {}
    timings = StepTimings()
    dt = step * step_seconds
    timestamp_s = dt + timestamp_offset
    sim_time = datetime.fromtimestamp(epoch_unix + dt, tz=UTC)

    # 1. Propagate all satellite states using the session-selected engine.
    with timings.measure(SEG_PROPAGATION):
        body_states = ctx.physics.body_states(ctx.active_bodies, epoch_unix + dt)
        sat_states = propagate_satellites(
            satellites=ctx.satellites,
            addressing=ctx.addressing,
            epoch_unix=epoch_unix,
            dt=dt,
            propagator_id=ctx.propagator_id,
            body_states=body_states,
            body_frames=ctx.body_frames,
            physics=ctx.physics,
        )

    # 2. Build positions dict (for LinkStateSnapshot latency) and ClockTick
    positions = build_node_positions(sat_states, ctx.gs_positions)
    clock_tick = ClockTick(
        sim_time=sim_time,
        wall_time=sim_time,  # Placeholder — Pacemaker overrides with real wall_time at emission
        compression_ratio=1.0,  # Placeholder — Pacemaker overrides at emission
    )
    events: list[TimelineEvent] = [
        TimelineEvent(timestamp_s, "ClockTick", clock_tick),
    ]

    # 3. Signals for both directions of every candidate, sent at this tick
    #    from the endpoints propagation used for the tick's states, in one call.
    node_order = [satellite_node_id(sat, ctx.addressing) for sat in ctx.satellites]
    signal_endpoints = {
        **satellite_endpoints(
            satellites=ctx.satellites,
            addressing=ctx.addressing,
            propagator_id=ctx.propagator_id,
            body_frames=ctx.body_frames,
        ),
        **ctx.ground_geometry.station_endpoints,
    }
    with timings.measure(SEG_SIGNALS):
        tick_signals = PairSignals.sent_at(
            ctx.physics, ctx.body_frames, signal_endpoints, ctx.signal_pairs, epoch_unix + dt
        )

    # 4. What physics finds for every ground candidate.
    with timings.measure(SEG_VISIBILITY):
        ground_visibility = evaluate_ground_visibility(
            timings=timings,
            satellite_ids=node_order,
            sat_states=sat_states,
            gs_positions=ctx.gs_positions,
            gs_min_elevations=ctx.gs_min_elevations,
            gs_tenant_ids=ctx.gs_tenant_ids,
            gs_reference_bodies=ctx.gs_reference_bodies,
            body_frames=ctx.body_frames,
            gs_selection_policy_names=ctx.gs_selection_policy_names,
            pass_lookahead=(
                GroundPassLookahead(
                    epoch_unix=epoch_unix,
                    step=step,
                    step_seconds=step_seconds,
                    horizon_ticks=ctx.ground_policy_lookahead_horizon_ticks,
                    horizon_ticks_by_gs=ctx.ground_policy_lookahead_horizon_ticks_by_gs,
                    geometry=ctx.ground_geometry,
                    endpoints=signal_endpoints,
                )
                if "longest-remaining-pass" in set(ctx.gs_selection_policy_names.values())
                else None
            ),
            ground_link_model=ctx.ground_link_model,
            gs_terminal_profiles=ctx.gs_terminal_profiles,
            sat_ground_terminal_profiles=ctx.sat_ground_terminal_profiles,
            candidate_satellite_ids_by_gs=ctx.ground_candidate_satellites_by_gs,
            dwell_state=dwell_state,
            geometry=ctx.ground_geometry,
            signals=tick_signals,
            station_positions_common=ctx.ground_geometry.station_positions_common(epoch_unix + dt),
        )

    # 5. What physics finds for every candidate between two space nodes.
    with timings.measure(SEG_ISL):
        space_feasibility = evaluate_space_feasibility(
            pairs=ctx.assigned_space_candidates,
            sat_states=sat_states,
            body_frames=ctx.body_frames,
            polar_seam_enabled=ctx.polar_seam_enabled,
            latitude_threshold_deg=ctx.latitude_threshold_deg,
            signals=tick_signals,
        )
    # What physics found for every pair, in either frame.
    allocated_decisions: dict[tuple[str, str], PairDecision] = {
        **ground_visibility.decisions,
        **{
            pair: SpacePairDecision.from_feasibility(result)
            for pair, result in space_feasibility.items()
        },
    }

    # What each direction of every long-delay pair does by itself. A held pair stays usable while
    # one direction works; a new link needs both.
    with timings.measure(SEG_SIGNALS):
        long_delay_signals = _long_delay_pair_signals(
            ctx,
            endpoints=signal_endpoints,
            sent=tick_signals,
            sat_states=sat_states,
            sim_time_unix=epoch_unix + dt,
        )
    kept = _keep_working_directions(
        allocated_decisions, held=current_associations, signals=long_delay_signals
    )

    # 6. Scored, hysteresis-aware link allocation of every usable pair on assigned terminals.
    # A ground station that states scheduling chooses by its policy. NodalArc's default
    # chooses for every other station and among the pairs between two space nodes.
    with timings.measure(SEG_ALLOCATOR):
        link_allocation = allocate_links(
            step=step,
            usable=[
                *ground_usable_pairs(
                    visible_per_station=_with_kept_ground_views(
                        ground_visibility.visible_per_station,
                        kept=kept,
                        decisions=allocated_decisions,
                    ),
                    gs_reference_bodies=ctx.gs_reference_bodies,
                    stating_nodes=ctx.stating_nodes,
                    pair_pools=ctx.ground_pair_pools,
                ),
                *space_usable_pairs(
                    pairs=ctx.assigned_space_pairs, feasibility=space_feasibility, kept=kept
                ),
            ],
            current_associations=current_associations,
            pending_teardowns=mbb_pending_teardowns,
            terminal_pools=ctx.terminal_pools,
            home_terminals=ctx.home_terminals,
            stating_nodes=ctx.stating_nodes,
            rule_n=ctx.rule_n,
            selection_policies=ctx.gs_selection_policies,
            min_elevations=ctx.gs_min_elevations,
            handover_policies=ctx.gs_handover_policies,
            service_priorities=ctx.gs_service_priorities,
            tenant_ids=ctx.allocator_tenant_ids,
            reference_bodies=ctx.allocator_reference_bodies,
            ranking_order=ctx.ground_ranking_order,
            handover_modes=ctx.gs_handover_modes,
            mbb_overlap_ticks=ctx.gs_mbb_overlap_ticks,
            mbb_reserve=ctx.gs_mbb_reserve,
            mbb_preemption=ctx.ground_mbb_preemption,
            successor_abort_policy=ctx.ground_successor_abort_policy,
            cross_tenant_displacement=ctx.ground_cross_tenant_displacement,
            bbm_acquire_timeout_ticks=ctx.ground_bbm_acquire_timeout_ticks,
            ignored_capacity_fields=ctx.ignored_ground_capacity_fields,
            sim_time_unix=epoch_unix + dt,
            pair_delays_ms={
                pair: (decision.latency_a_to_b_ms, decision.latency_b_to_a_ms)
                for pair, decision in allocated_decisions.items()
            },
            receive_windows=receive_windows if receive_windows is not None else {},
        )
    if receive_windows is None:
        receive_windows = {}
    receive_windows.clear()
    receive_windows.update(link_allocation.receive_windows or {})
    previous_signals = {pair: contact.signals for pair, contact in long_delay_contacts.items()}
    advance_long_delay_contacts(
        long_delay_contacts,
        signals=long_delay_signals,
        associations=link_allocation.associations,
        receive_windows=receive_windows,
        sim_time=sim_time,
        # A session or a seek that starts at this tick, and not a window that continues one.
        first_tick=step == 0 and not current_associations,
    )
    close_deaf_windows(receive_windows, long_delay_contacts, ctx.long_delay_access_pairs)
    # 7. Emit visibility events on state changes of the allocated pairs (triple state).
    with timings.measure(SEG_DIFF):
        link_diff = diff_allocated_visibility_events(
            sim_time=sim_time,
            visibility_decisions=allocated_decisions,
            allocation=link_allocation,
            previous_state=link_state,
            terminal_types=ctx.allocated_pair_terminal_types,
            long_delay_pairs=ctx.long_delay_access_pairs,
            signals={pair: contact.signals for pair, contact in long_delay_contacts.items()},
            previous_signals=previous_signals,
        )
        link_state.clear()
        link_state.update(link_diff.state)
        events.extend(
            TimelineEvent(timestamp_s, "VisibilityEvent", event) for event in link_diff.events
        )

        link_snapshot_source = _build_link_snapshot_source(
            long_delay_contacts=long_delay_contacts,
            decisions=allocated_decisions,
            allocation=link_allocation,
            long_delay_pairs=ctx.long_delay_access_pairs,
            receive_windows=receive_windows,
        )

    return StepResult(
        events=events,
        positions=positions,
        space_feasibility=space_feasibility,
        link_allocation=link_allocation,
        ground_decisions=ground_visibility.decisions,
        link_snapshot_source=link_snapshot_source,
        propagated_states=sat_states,
        sim_time=sim_time,
        sim_time_unix=epoch_unix + dt,
        step=step,
        timings=timings,
    )


# ---------------------------------------------------------------------------
# Batch window precomputation — used by lookahead thread and offline tools
# ---------------------------------------------------------------------------


def precompute_timeline_window_from_context(
    ctx: StepContext,
    epoch_unix: float,
    duration_s: float,
    step_seconds: float = 1.0,
    initial_link_state: PairStates | None = None,
    initial_associations: dict[tuple[str, str], tuple[int, int]] | None = None,
    initial_pending_teardowns: MbbTeardownState | None = None,
    initial_receive_windows: ReceiveWindows | None = None,
    initial_long_delay_contacts: LongDelayContacts | None = None,
    timestamp_offset: float = 0.0,
    predictive: bool = False,
) -> TimelineWindowResult:
    """Precompute a single window using an already-normalized StepContext.

    This is the path used by live lookahead. Passing the live StepContext makes
    propagation, visibility, allocation, hysteresis, and MBB parameters
    identical by construction instead of relying on a duplicate argument list.

    Returns named boundary state so callers can carry the result into the next
    window without tuple-position coupling.
    """
    link_state: PairStates = dict(initial_link_state or {})
    associations: dict[tuple[str, str], tuple[int, int]] = (
        dict(initial_associations) if initial_associations else {}
    )
    pending_teardowns: MbbTeardownState = (
        dict(initial_pending_teardowns) if initial_pending_teardowns else {}
    )
    dwell_state: dict[tuple[str, str], DwellPassState] = {}
    receive_windows: ReceiveWindows = dict(initial_receive_windows or {})
    long_delay_contacts: LongDelayContacts = dict(initial_long_delay_contacts or {})

    events: list[TimelineEvent] = []
    steps = int(duration_s / step_seconds)
    for s in range(steps + 1):
        result = compute_step(
            ctx,
            epoch_unix,
            s,
            step_seconds,
            timestamp_offset,
            link_state,
            associations,
            pending_teardowns,
            dwell_state=dwell_state,
            receive_windows=receive_windows,
            long_delay_contacts=long_delay_contacts,
        )
        events.extend(result.events)
        associations = result.associations
        pending_teardowns = result.pending_teardowns

    return TimelineWindowResult(
        events=events,
        link_state=link_state,
        associations=associations,
        pending_teardowns=pending_teardowns,
        receive_windows=receive_windows,
        long_delay_contacts=long_delay_contacts,
        predictive=predictive,
    )


def precompute_timeline_window(
    satellites: list[SatelliteNode],
    addressing: OmeAddressing,
    gs_file: GroundStationFile | None,
    epoch_unix: float,
    duration_s: float,
    propagator_id: SessionPropagatorId,
    step_seconds: float = 1.0,
    ground_scheduling: GroundSchedulingConfig | None = None,
    polar_seam_enabled: bool = False,
    latitude_threshold_deg: float = 70.0,
    ground_link_model: Literal["geometry_only", "terminal_physics"] = "terminal_physics",
    ground_defaults_applied: bool = False,
    ground_candidate_satellites_by_gs: Mapping[str, tuple[str, ...]] | None = None,
    initial_link_state: PairStates | None = None,
    initial_associations: dict[tuple[str, str], tuple[int, int]] | None = None,
    initial_pending_teardowns: MbbTeardownState | None = None,
    initial_receive_windows: ReceiveWindows | None = None,
    timestamp_offset: float = 0.0,
    predictive: bool = False,
    physics: PhysicsContext | None = None,
    body_frames: Mapping[str, BodyFrame] | None = None,
    active_bodies: frozenset[str] | None = None,
    long_delay_access_pairs: frozenset[tuple[str, str]] | None = None,
    assigned_space_pairs: Sequence[AssignedSpacePair] | None = None,
    ground_pair_pools: Mapping[tuple[str, str], AssignedPairPools] | None = None,
    ground_rule_pools: Mapping[str, Mapping[str, Sequence[int]]] | None = None,
    rule_n: Mapping[str, int] | None = None,
) -> TimelineWindowResult:
    """Precompute a single window of the timeline (batch mode).

    Offline callers provide raw session inputs; this wrapper normalizes them
    into a StepContext once, then delegates to the same context-based engine
    used by live lookahead.
    """
    ctx = build_step_context(
        satellites=satellites,
        addressing=addressing,
        gs_file=gs_file,
        propagator_id=propagator_id,
        ground_scheduling=ground_scheduling,
        polar_seam_enabled=polar_seam_enabled,
        latitude_threshold_deg=latitude_threshold_deg,
        ground_link_model=ground_link_model,
        ground_defaults_applied=ground_defaults_applied,
        ground_candidate_satellites_by_gs=ground_candidate_satellites_by_gs,
        body_frames=_require_body_frames(body_frames),
        physics=physics,
        active_bodies=active_bodies,
        long_delay_access_pairs=long_delay_access_pairs,
        assigned_space_pairs=assigned_space_pairs,
        ground_pair_pools=ground_pair_pools,
        ground_rule_pools=ground_rule_pools,
        rule_n=rule_n,
    )
    return precompute_timeline_window_from_context(
        ctx,
        epoch_unix=epoch_unix,
        duration_s=duration_s,
        step_seconds=step_seconds,
        initial_link_state=initial_link_state,
        initial_associations=initial_associations,
        initial_pending_teardowns=initial_pending_teardowns,
        initial_receive_windows=initial_receive_windows,
        timestamp_offset=timestamp_offset,
        predictive=predictive,
    )


def precompute_timeline(
    satellites: list[SatelliteNode],
    addressing: OmeAddressing,
    gs_file: GroundStationFile | None,
    epoch_unix: float,
    duration_s: float,
    propagator_id: SessionPropagatorId,
    step_seconds: float = 1.0,
    ground_scheduling: GroundSchedulingConfig | None = None,
    polar_seam_enabled: bool = False,
    latitude_threshold_deg: float = 70.0,
    ground_link_model: Literal["geometry_only", "terminal_physics"] = "terminal_physics",
    ground_defaults_applied: bool = False,
    ground_candidate_satellites_by_gs: Mapping[str, tuple[str, ...]] | None = None,
    physics: PhysicsContext | None = None,
    body_frames: Mapping[str, BodyFrame] | None = None,
    active_bodies: frozenset[str] | None = None,
    long_delay_access_pairs: frozenset[tuple[str, str]] | None = None,
    assigned_space_pairs: Sequence[AssignedSpacePair] | None = None,
    ground_pair_pools: Mapping[tuple[str, str], AssignedPairPools] | None = None,
    ground_rule_pools: Mapping[str, Mapping[str, Sequence[int]]] | None = None,
    rule_n: Mapping[str, int] | None = None,
) -> list[TimelineEvent]:
    """Single-window convenience wrapper.

    Returns only events, discarding boundary state.
    """
    result = precompute_timeline_window(
        satellites=satellites,
        addressing=addressing,
        gs_file=gs_file,
        epoch_unix=epoch_unix,
        duration_s=duration_s,
        propagator_id=propagator_id,
        step_seconds=step_seconds,
        ground_scheduling=ground_scheduling,
        polar_seam_enabled=polar_seam_enabled,
        latitude_threshold_deg=latitude_threshold_deg,
        ground_link_model=ground_link_model,
        ground_defaults_applied=ground_defaults_applied,
        ground_candidate_satellites_by_gs=ground_candidate_satellites_by_gs,
        body_frames=_require_body_frames(body_frames),
        physics=physics,
        active_bodies=active_bodies,
        long_delay_access_pairs=long_delay_access_pairs,
        assigned_space_pairs=assigned_space_pairs,
        ground_pair_pools=ground_pair_pools,
        ground_rule_pools=ground_rule_pools,
        rule_n=rule_n,
    )
    return result.events


def write_timeline_jsonl(events: list[TimelineEvent], output_path: Path) -> None:
    """Write timeline events to JSON Lines file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        for event in events:
            record = {
                "timestamp_s": event.timestamp_s,
                "event_type": event.event_type,
                "data": event.data.model_dump(mode="json"),
            }
            f.write(json.dumps(record) + "\n")
    logger.info(f"Wrote {len(events)} events to {output_path}")


def read_timeline_jsonl(path: Path) -> list[dict]:
    """Read timeline events from JSON Lines file."""
    events = []
    with open(path) as f:
        for line in f:
            if line.strip():
                events.append(json.loads(line))
    return events
