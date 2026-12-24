# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Compose DecisionExplanationFacts from committed OME/Scheduler truth.

Pure functions over lib models — no VS-API or service imports, so this is
unit-testable in isolation. VS-API wires its session state (latest ground
decision snapshot, active links, per-GS actuation state) into `compose_gs_explanation`.

The composer reports FACTS only (gate states, numbers, divergence). It assigns
no family and writes no human text — the client registry owns meaning. See
lib/nodalarc/models/decision_explanation.py for the responsibility split.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import get_args

from nodalarc.models.decision_explanation import (
    ActuationExplanationReason,
    ActuationFacts,
    BindingReasonCode,
    CandidateFacts,
    DecisionExplanationFacts,
    DecisionReasonCode,
    DecisionSampleState,
    EffectiveEnvelopeFacts,
    EnvelopeBindingSource,
    EnvelopeEndpoint,
    EnvelopeKnob,
    ExplanationProducer,
    FunnelGate,
    GateState,
    GsDecisionTimelineSample,
    LadderGate,
    LinkEndReason,
    PendingActuation,
)
from nodalarc.models.link_decisions import (
    GroundLinkDecisionSnapshot,
    GroundUnscheduledReason,
    GroundVisibilityDecisionWire,
    GroundVisibilityRejectReason,
    UnscheduledPair,
)
from nodalarc.models.link_interfaces import LinkEnd
from nodalarc.models.scheduler_ops import (
    ActuationState,
    is_failing_actuation,
    parse_actuation_state,
)

Pair = tuple[str, str]
# The two ends of a link in the kernel, in the pair's order.
LinkEnds = tuple[LinkEnd, LinkEnd]

# The binding-reason code the composer synthesizes for an actuation_proof binding (not a raw
# ActuationState): a clean roster but OME-desired-and-not-kernel-up is a divergence, not "clean".
_ACTUATION_DIVERGED: ActuationExplanationReason = "actuation_diverged"

# Funnel order is canonical (the order of the FunnelGate Literal); index gives
# before/at/after the binding gate.
FUNNEL_ORDER: tuple[FunnelGate, ...] = get_args(FunnelGate.__value__)
_GATE_INDEX = {g: i for i, g in enumerate(FUNNEL_ORDER)}

# The gate each reason binds at. Every reason OME can state has a gate ("ok" is
# not a rejection), and a reason without one raises where it is looked up.
_REJECT_GATE: dict[GroundVisibilityRejectReason, FunnelGate] = {
    "los_blocked": "line_of_sight",
    "range_exceeded": "range",
    "elevation_below_min": "elevation_mask",
    "field_of_regard": "field_of_regard",
    "tracking_exceeded": "tracking_rate",
}

_UNSCHEDULED_GATE: dict[GroundUnscheduledReason, FunnelGate] = {
    "outranked": "capacity",
    "bbm_no_spare": "capacity",
    "hysteresis_hold": "handover_policy",
    "incumbent_held": "handover_policy",
    "mbb_overlap_locked": "handover_policy",
    "replaced_by_successor": "handover_policy",
    "successor_aborted": "handover_policy",
    "failed_successor": "handover_policy",
    "failed_acquire": "handover_policy",
    "cap_full": "capacity",
    "taken_by_stated_choice": "capacity",
    "not_strictly_nearer": "handover_policy",
    "not_mutual": "selection_policy",
}

if set(_REJECT_GATE) != set(get_args(GroundVisibilityRejectReason.__value__)) - {"ok"}:
    raise RuntimeError("every ground visibility rejection reason needs a funnel gate")
if set(_UNSCHEDULED_GATE) != set(get_args(GroundUnscheduledReason.__value__)):
    raise RuntimeError("every ground unscheduled reason needs a funnel gate")

_GATE_PRODUCER: dict[FunnelGate, ExplanationProducer] = {
    "line_of_sight": "ome_visibility",
    "range": "ome_visibility",
    "elevation_mask": "ome_visibility",
    "field_of_regard": "ome_visibility",
    "tracking_rate": "ome_visibility",
    "selection_policy": "ome_allocator",
    "capacity": "ome_allocator",
    "handover_policy": "ome_allocator",
    "actuation_proof": "scheduler",
    "both_ends_up": "node_agent",
}


def _ordered_pair(pair: tuple[str, str]) -> Pair:
    a, b = pair
    return (a, b) if a <= b else (b, a)


def _min_opt(*values: float | None) -> float | None:
    present = [v for v in values if v is not None]
    return min(present) if present else None


def _gate_numbers(
    gate: FunnelGate, d: GroundVisibilityDecisionWire
) -> tuple[float | None, float | None]:
    """(actual, threshold) for a numeric gate, or (None, None)."""
    if gate == "line_of_sight":
        return (d.elevation_deg, 0.0)
    if gate == "range":
        return (d.range_km, _min_opt(d.applied_gs_max_range_km, d.applied_sat_max_range_km))
    if gate == "elevation_mask":
        return (d.elevation_deg, d.applied_min_elevation_deg)
    if gate == "field_of_regard":
        if d.rejecting_endpoint == "satellite" and d.applied_sat_field_of_regard_deg is not None:
            return (d.sat_off_nadir_deg, d.applied_sat_field_of_regard_deg / 2.0)
        if d.rejecting_endpoint == "ground" and d.applied_gs_field_of_regard_deg is not None:
            actual = (
                90.0 - d.elevation_deg if d.applied_gs_boresight_mode == "local_vertical" else None
            )
            return (actual, d.applied_gs_field_of_regard_deg / 2.0)
        for_full = _min_opt(d.applied_gs_field_of_regard_deg, d.applied_sat_field_of_regard_deg)
        threshold = for_full / 2.0 if for_full is not None else None
        if d.applied_gs_boresight_mode == "local_vertical":
            return (90.0 - d.elevation_deg, threshold)
        if d.applied_sat_boresight_mode == "nadir":
            return (d.sat_off_nadir_deg, threshold)
        return (None, threshold)
    if gate == "tracking_rate":
        # Required slew rate is not carried on the decision wire; only the limit is. OME holds
        # each end to its own terminal's limit, so a rung one end rejected shows that end's limit.
        if d.rejecting_endpoint == "satellite":
            return (None, d.applied_sat_max_tracking_rate_deg_s)
        if d.rejecting_endpoint == "ground":
            return (None, d.applied_gs_max_tracking_rate_deg_s)
        return (
            None,
            _min_opt(d.applied_gs_max_tracking_rate_deg_s, d.applied_sat_max_tracking_rate_deg_s),
        )
    return (None, None)


def _gate_applicable(gate: FunnelGate, d: GroundVisibilityDecisionWire) -> bool:
    if gate == "range":
        return d.applied_gs_max_range_km is not None or d.applied_sat_max_range_km is not None
    if gate == "field_of_regard":
        return (
            d.applied_gs_field_of_regard_deg is not None
            or d.applied_sat_field_of_regard_deg is not None
        )
    if gate == "tracking_rate":
        return (
            d.applied_gs_max_tracking_rate_deg_s is not None
            or d.applied_sat_max_tracking_rate_deg_s is not None
        )
    return True


def _build_ladder(
    d: GroundVisibilityDecisionWire,
    *,
    binding_gate: FunnelGate | None,
    binding_reason: BindingReasonCode | None,
    actuation_pass: bool | None,
) -> tuple[LadderGate, ...]:
    """Walk the funnel: before binding = pass, binding = fail, after = not_evaluated.

    A connected pair (binding_gate None, actuation_pass True) passes every gate.
    """
    rows: list[LadderGate] = []
    binding_idx = _GATE_INDEX[binding_gate] if binding_gate is not None else len(FUNNEL_ORDER)
    for gate in FUNNEL_ORDER:
        idx = _GATE_INDEX[gate]
        actual, threshold = _gate_numbers(gate, d)
        producer = _GATE_PRODUCER[gate]
        is_binding = gate == binding_gate
        rejecting = d.rejecting_endpoint if is_binding and producer == "ome_visibility" else None
        reason = binding_reason if is_binding else None

        state: GateState
        if not _gate_applicable(gate, d):
            state = "not_applicable"
        elif is_binding:
            state = "fail"
        elif idx < binding_idx:
            state = "pass"
        elif gate == "actuation_proof" and binding_gate is None and actuation_pass is not None:
            state = "pass" if actuation_pass else "fail"
        else:
            state = "not_evaluated"

        rows.append(
            LadderGate(
                gate=gate,
                state=state,
                actual=actual,
                threshold=threshold,
                rejecting_endpoint=rejecting,
                reason_code=reason,
                producer=producer,
                is_binding=is_binding,
            )
        )
    return tuple(rows)


def _effective_envelope(d: GroundVisibilityDecisionWire) -> EffectiveEnvelopeFacts:
    configured = d.applied_min_elevation_deg
    gs_for = d.applied_gs_field_of_regard_deg
    for_floor: float | None = None
    if d.applied_gs_boresight_mode == "local_vertical" and gs_for is not None:
        for_floor = 90.0 - gs_for / 2.0

    binding_source: EnvelopeBindingSource
    dead_knobs: tuple[EnvelopeKnob, ...]
    if for_floor is not None and for_floor > configured:
        effective = for_floor
        binding_source = "field_of_regard"
        dead_knobs = ("min_elevation_deg",)
    else:
        effective = configured
        binding_source = "min_elevation_mask"
        dead_knobs = ()

    return EffectiveEnvelopeFacts(
        reference_body=d.reference_body,
        configured_min_elevation_deg=configured,
        effective_min_elevation_deg=effective,
        binding_source=binding_source,
        dead_knobs=dead_knobs,
        max_range_km=_min_opt(d.applied_gs_max_range_km, d.applied_sat_max_range_km),
        ground=EnvelopeEndpoint(
            node_role="ground",
            terminal_profile=d.applied_gs_terminal_profile,
            boresight_mode=d.applied_gs_boresight_mode,
            field_of_regard_deg=d.applied_gs_field_of_regard_deg,
            max_tracking_rate_deg_s=d.applied_gs_max_tracking_rate_deg_s,
            max_range_km=d.applied_gs_max_range_km,
        ),
        satellite=EnvelopeEndpoint(
            node_role="satellite",
            terminal_profile=d.applied_sat_terminal_profile,
            boresight_mode=d.applied_sat_boresight_mode,
            field_of_regard_deg=d.applied_sat_field_of_regard_deg,
            max_tracking_rate_deg_s=d.applied_sat_max_tracking_rate_deg_s,
            max_range_km=d.applied_sat_max_range_km,
        ),
        binding_endpoint=d.rejecting_endpoint,
    )


def _missing_at_an_end(gs_id: str, pair: Pair, ends: LinkEnds) -> LinkEndReason | None:
    """Why a pair the kernel has is not connected, or None when both its ends are up. A shut
    interface is named first: it is also why the far end has no carrier."""
    station, satellite = ends if pair[0] == gs_id else (ends[1], ends[0])
    if station.interface_on is False:
        return "station_interface_shut"
    if satellite.interface_on is False:
        return "satellite_interface_shut"
    if None in (station.interface_on, satellite.interface_on):
        return "interface_not_reported"
    return None if station.up and satellite.up else "signal_on_its_way"


def compose_gs_explanation(
    *,
    gs_id: str,
    snapshot: GroundLinkDecisionSnapshot,
    links_in_kernel: Mapping[Pair, LinkEnds],
    actuation_state_by_gs: Mapping[str, ActuationState | str],
    pending_by_pair: Mapping[Pair, PendingActuation] | None = None,
    expected_latency_ms: float | None = None,
    fault_after_ms: float | None = None,
    focal_pair: Pair | None = None,
) -> DecisionExplanationFacts | None:
    """Compose the explanation facts for one ground station, or one specific pair.

    Returns None if the snapshot covers no decision for this GS (the caller should
    404), or — when ``focal_pair`` is given — no decision for that exact pair. With
    ``focal_pair`` the facts describe that pair (``node_focus="pair"``, the Per-Pair
    Inspector); without it the GS card auto-selects by precedence: scheduled (one that is
    not up before a connected one) > visible-but-withheld > closest-to-visible rejected.

    ``links_in_kernel`` holds the two ends of every pair the Scheduler has proven in the
    kernel. Such a pair is connected only while both its ends are up.

    ``pending_by_pair`` carries the Scheduler-owned divergence timing (origin +
    skew-free elapsed) for each desired-but-not-kernel-actual pair, so the client can
    escalate in_flight -> faulted past ``fault_after_ms``. All three timing/bound args are
    optional; absent them the actuation facts simply omit the timing/bounds.
    """
    decisions = [d for d in snapshot.decisions if gs_id in d.pair]
    if not decisions:
        return None

    unscheduled: dict[Pair, UnscheduledPair] = {
        _ordered_pair(u.pair): u for u in snapshot.unscheduled_pairs if gs_id in u.pair
    }
    visible = [d for d in decisions if d.visible]
    scheduled = [d for d in visible if _ordered_pair(d.pair) not in unscheduled]
    withheld = [d for d in visible if _ordered_pair(d.pair) in unscheduled]

    actuation_state = parse_actuation_state(actuation_state_by_gs.get(gs_id))
    reference_body = decisions[0].reference_body
    tenant_id = decisions[0].tenant_id

    focal: GroundVisibilityDecisionWire
    binding_gate: FunnelGate | None
    binding_reason: BindingReasonCode | None
    viable_withheld: bool
    ome_desired: bool
    kernel_up: bool
    actuation_pass: bool | None

    def _category(d: GroundVisibilityDecisionWire) -> str:
        op = _ordered_pair(d.pair)
        if d.visible and op not in unscheduled:
            return "scheduled"
        if d.visible:
            return "withheld"
        return "rejected"

    # Focal-pair SELECTION: a pair inspector composes for exactly the requested pair;
    # the GS card auto-selects by precedence (scheduled > withheld > closest rejected).
    # The branch BODIES below are identical either way — only which pair is focal differs.
    if focal_pair is not None:
        target = next((d for d in decisions if _ordered_pair(d.pair) == focal_pair), None)
        if target is None:
            return None
        focal = target
        category = _category(focal)
    elif scheduled:
        # Surface the WORST scheduled pair: a diverged (not-yet-kernel-up) one over a
        # connected one, so a multi-terminal GS never hides a faulting pair behind a
        # connected first entry. (Roster dirty/blocked is GS-level, applies to all.)
        def _shortfall(d: GroundVisibilityDecisionWire) -> int:
            ends = links_in_kernel.get(_ordered_pair(d.pair))
            if ends is None:
                return 0
            return 1 if _missing_at_an_end(gs_id, _ordered_pair(d.pair), ends) else 2

        focal = min(scheduled, key=_shortfall)
        category = "scheduled"
    elif withheld:
        focal = withheld[0]
        category = "withheld"
    else:
        # Closest-to-connecting rejected pair: the one that got FURTHEST through the
        # funnel (binding-gate depth), tie-broken by elevation. Raw elevation alone is
        # wrong: a high satellite can be badly range/FoR-bound while a lower one is a
        # degree under its binding gate.
        def _reject_depth(d: GroundVisibilityDecisionWire) -> int:
            return _GATE_INDEX[_REJECT_GATE[d.reject_reason]]

        focal = max(decisions, key=lambda d: (_reject_depth(d), d.elevation_deg))
        category = "rejected"

    if category == "scheduled":
        # OME wants this pair up. The per-GS actuation ROSTER (recoverable Scheduler
        # truth) decides clean vs fault — NOT the OME link snapshot, which is OME's
        # model of forwarding state, not kernel proof. A GS the Scheduler reports
        # dirty/blocked is faulted even when the snapshot shows the pair up; otherwise
        # an unactuated link would mask as connected — the divergence this UX exists to
        # reveal. (Per-pair recoverable actual-kernel state is a separate follow-on; the
        # roster already catches the dirty/blocked masking case.)
        ends = links_in_kernel.get(_ordered_pair(focal.pair))
        kernel_up = ends is not None
        ome_desired = True
        viable_withheld = False
        if is_failing_actuation(actuation_state):
            binding_gate = "actuation_proof"
            binding_reason = actuation_state
            actuation_pass = False
        elif ends is None:
            # OME desires it and the roster is not failing, but the kernel does not have
            # it: a real divergence. NOT binding_reason="clean" — that renders "the link
            # is proven", backwards for a red state. Emit an explicit divergence code; the
            # client escalates in_flight -> faulted on its wall-clock age.
            binding_gate = "actuation_proof"
            binding_reason = _ACTUATION_DIVERGED
            actuation_pass = False
        else:
            # In the kernel and roster not failing. Not connected while one end lacks something
            # of its own (its router's interface, the far end's signal). Otherwise connected
            # when the roster is clean; when
            # the roster is unknown the client renders "unknown" (proven up but health
            # unconfirmed), never silently clean — driven by actuation.state, not a gate.
            binding_reason = _missing_at_an_end(gs_id, _ordered_pair(focal.pair), ends)
            binding_gate = "both_ends_up" if binding_reason is not None else None
            actuation_pass = True
    elif category == "withheld":
        # Connectivity was available but policy/capacity withheld it (the message to surface).
        u = unscheduled[_ordered_pair(focal.pair)]
        binding_gate = _UNSCHEDULED_GATE[u.unscheduled_reason]
        binding_reason = u.unscheduled_reason
        viable_withheld = True
        ome_desired = False
        kernel_up = _ordered_pair(focal.pair) in links_in_kernel
        actuation_pass = None
    else:
        # Physically rejected (not visible) — the closest-to-connecting near-miss.
        binding_gate = _REJECT_GATE[focal.reject_reason]
        binding_reason = focal.reject_reason
        viable_withheld = False
        ome_desired = False
        kernel_up = False
        actuation_pass = None

    ladder = _build_ladder(
        focal,
        binding_gate=binding_gate,
        binding_reason=binding_reason,
        actuation_pass=actuation_pass,
    )

    diverged = ome_desired and not kernel_up

    diverged_since: datetime | None = None
    actuation_elapsed_ms: float | None = None
    if diverged and pending_by_pair is not None:
        pending = pending_by_pair.get(_ordered_pair(focal.pair))
        if pending is not None:
            diverged_since = pending.pending_since
            actuation_elapsed_ms = pending.actuation_elapsed_ms

    return DecisionExplanationFacts(
        gs_id=gs_id,
        pair=_ordered_pair(focal.pair),
        node_focus="pair" if focal_pair is not None else "gs",
        reference_body=reference_body,
        tenant_id=tenant_id,
        binding_gate=binding_gate,
        binding_reason_code=binding_reason,
        rejecting_endpoint=focal.rejecting_endpoint
        if binding_gate in _REJECT_GATE.values()
        else None,
        ladder=ladder,
        envelope=_effective_envelope(focal),
        best_candidate=CandidateFacts(
            pair=_ordered_pair(focal.pair),
            binding_gate=binding_gate,
            binding_reason_code=binding_reason,
            rejecting_endpoint=focal.rejecting_endpoint,
            range_km=focal.range_km,
            elevation_deg=focal.elevation_deg,
            viable_withheld=viable_withheld,
        ),
        actuation=ActuationFacts(
            state=actuation_state,
            ome_desired=ome_desired,
            kernel_up=kernel_up,
            diverged=diverged,
            diverged_since=diverged_since,
            actuation_elapsed_ms=actuation_elapsed_ms,
            expected_latency_ms=expected_latency_ms,
            fault_after_ms=fault_after_ms,
        ),
        sim_time=snapshot.sim_time,
        snapshot_seq=snapshot.snapshot_seq,
        epoch_id=snapshot.epoch_id,
    )


def compose_gs_decision_timeline_sample(
    *, gs_id: str, snapshot: GroundLinkDecisionSnapshot
) -> GsDecisionTimelineSample | None:
    """Summarize one committed OME decision snapshot for a GS.

    The sample intentionally records only the binding observed decision for this
    tick: scheduled if any pair is scheduled, otherwise viable-but-withheld,
    otherwise the closest rejected candidate. It is a bounded diagnosis feed,
    not a replay store for the full GS×satellite decision matrix.
    """
    decisions = [d for d in snapshot.decisions if gs_id in d.pair]
    if not decisions:
        return None

    unscheduled: dict[Pair, UnscheduledPair] = {
        _ordered_pair(u.pair): u for u in snapshot.unscheduled_pairs if gs_id in u.pair
    }
    visible = [d for d in decisions if d.visible]
    scheduled = [d for d in visible if _ordered_pair(d.pair) not in unscheduled]
    withheld = [d for d in visible if _ordered_pair(d.pair) in unscheduled]

    state: DecisionSampleState
    binding_gate: FunnelGate | None
    reason_code: DecisionReasonCode | None
    if scheduled:
        focal = scheduled[0]
        state = "scheduled"
        binding_gate = None
        reason_code = None
        rejecting_endpoint = None
    elif withheld:
        focal = withheld[0]
        u = unscheduled[_ordered_pair(focal.pair)]
        state = "eligible_unselected"
        binding_gate = _UNSCHEDULED_GATE[u.unscheduled_reason]
        reason_code = u.unscheduled_reason
        rejecting_endpoint = None
    else:

        def _reject_depth(d: GroundVisibilityDecisionWire) -> int:
            return _GATE_INDEX[_REJECT_GATE[d.reject_reason]]

        focal = max(decisions, key=lambda d: (_reject_depth(d), d.elevation_deg))
        state = "expected_no_link"
        binding_gate = _REJECT_GATE[focal.reject_reason]
        reason_code = focal.reject_reason
        rejecting_endpoint = focal.rejecting_endpoint

    return GsDecisionTimelineSample(
        gs_id=gs_id,
        sim_time=snapshot.sim_time,
        snapshot_seq=snapshot.snapshot_seq,
        epoch_id=snapshot.epoch_id,
        state=state,
        pair=_ordered_pair(focal.pair),
        binding_gate=binding_gate,
        reason_code=reason_code,
        rejecting_endpoint=rejecting_endpoint,
        range_km=focal.range_km,
        elevation_deg=focal.elevation_deg,
    )
