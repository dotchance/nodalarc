# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Composer tests for DecisionExplanationFacts, grounded in the live Denver scenario."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from nodalarc.explain import compose_gs_explanation
from nodalarc.models.decision_explanation import PendingActuation
from nodalarc.models.link_decisions import (
    GroundLinkDecisionSnapshot,
    GroundPolicyAudit,
    GroundVisibilityDecisionWire,
    UnscheduledPair,
)
from nodalarc.models.link_interfaces import LinkEnd

GS = "gs-denver"


def _decision(
    sat: str,
    *,
    visible: bool,
    range_km: float,
    elevation_deg: float,
    reject_reason: str,
    rejecting_endpoint: str = "none",
    sat_off_nadir_deg: float | None = 0.0,
) -> GroundVisibilityDecisionWire:
    return GroundVisibilityDecisionWire(
        pair=(GS, sat),
        tenant_id="default",
        reference_body="earth",
        visible=visible,
        range_km=range_km,
        # The composer reads no delay; both directions carry the light time of the range.
        latency_a_to_b_ms=range_km / 299.792458,
        latency_b_to_a_ms=range_km / 299.792458,
        elevation_deg=elevation_deg,
        azimuth_deg=180.0 if elevation_deg > -90 else None,
        sat_off_nadir_deg=sat_off_nadir_deg,
        observer_frame="body_local",
        reject_reason=reject_reason,
        rejecting_endpoint=rejecting_endpoint,
        applied_min_elevation_deg=25.0,
        applied_gs_max_range_km=2000.0,
        applied_sat_max_range_km=2000.0,
        applied_gs_field_of_regard_deg=120.0,
        applied_sat_field_of_regard_deg=120.0,
        applied_gs_max_tracking_rate_deg_s=1.5,
        applied_sat_max_tracking_rate_deg_s=1.5,
        applied_gs_boresight_mode="local_vertical",
        applied_sat_boresight_mode="nadir",
        applied_gs_terminal_profile="gs-denver.terminals",
        applied_sat_terminal_profile=f"{sat}.ground_terminals",
    )


def _audit() -> GroundPolicyAudit:
    return GroundPolicyAudit(
        selection_policies={GS: "highest-elevation"},
        selection_policy_params={GS: {}},
        handover_policies={GS: "hysteresis"},
        handover_policy_params={GS: {}},
        ranking_order=("lex_pair",),
        handover_mode="bbm",
        handover_modes={GS: "bbm"},
        mbb_preemption="off",
        successor_abort_policy="hard_release",
        cross_tenant_displacement="off",
        mbb_overlap_ticks=0,
        mbb_overlap_ticks_by_node={GS: 0},
        mbb_reserve=0,
        mbb_reserve_by_node={GS: 0},
        bbm_acquire_timeout_ticks=1,
        ignored_capacity_fields=(),
    )


def _snapshot(
    decisions: list[GroundVisibilityDecisionWire],
    unscheduled: list[UnscheduledPair] | None = None,
) -> GroundLinkDecisionSnapshot:
    return GroundLinkDecisionSnapshot(
        sim_time=datetime(2026, 5, 29, 18, 8, 20, tzinfo=UTC),
        snapshot_seq=516,
        epoch_id=0,
        decisions=tuple(decisions),
        unscheduled_pairs=tuple(unscheduled or ()),
        policy_audit=_audit(),
        allocation_events=(),
    )


UP = LinkEnd(interface_on=True, has_carrier=True)
BOTH_UP = (UP, UP)
DEAF = LinkEnd(interface_on=True, has_carrier=False)
SHUT = LinkEnd(interface_on=False, has_carrier=True)


def _gate(facts, name):
    return next(g for g in facts.ladder if g.gate == name)


def test_connected_pair_passes_every_gate():
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    facts = compose_gs_explanation(
        gs_id=GS,
        snapshot=snap,
        links_in_kernel={(GS, "sat-P00S03"): BOTH_UP},
        actuation_state_by_gs={GS: "clean"},
    )
    assert facts is not None
    assert facts.pair == (GS, "sat-P00S03")
    assert facts.binding_gate is None
    assert facts.actuation.state == "clean"
    assert facts.actuation.kernel_up is True
    assert facts.actuation.diverged is False
    assert _gate(facts, "elevation_mask").state == "pass"
    assert _gate(facts, "actuation_proof").state == "pass"


@pytest.mark.parametrize(
    ("station", "satellite", "reason"),
    [
        (SHUT, DEAF, "station_interface_shut"),
        (DEAF, SHUT, "satellite_interface_shut"),
        (UP, DEAF, "signal_on_its_way"),
        (LinkEnd(has_carrier=True), UP, "interface_not_reported"),
    ],
)
def test_a_pair_in_the_kernel_is_connected_only_while_both_its_ends_are_up(
    station, satellite, reason
):
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    # The pair in its canonical order, whichever of the two names sorts first.
    for gs_id, sat in ((GS, "sat-P00S03"),):
        pair = tuple(sorted((gs_id, sat)))
        ends = (station, satellite) if pair[0] == gs_id else (satellite, station)
        facts = compose_gs_explanation(
            gs_id=gs_id,
            snapshot=snap,
            links_in_kernel={pair: ends},
            actuation_state_by_gs={GS: "clean"},
        )
        assert (facts.binding_gate, facts.binding_reason_code) == ("both_ends_up", reason)
        assert facts.actuation.kernel_up and not facts.actuation.diverged
        assert _gate(facts, "actuation_proof").state == "pass"
        row = _gate(facts, "both_ends_up")
        assert (row.state, row.producer, row.is_binding) == ("fail", "node_agent", True)


def test_the_station_card_shows_the_scheduled_pair_that_is_furthest_from_connected():
    pairs = ("sat-up", "sat-shut", "sat-down")
    snap = _snapshot(
        [
            _decision(sat, visible=True, range_km=900.0, elevation_deg=40.0, reject_reason="ok")
            for sat in pairs
        ]
    )
    up, shut, down = (tuple(sorted((GS, sat))) for sat in pairs)
    kernel = {up: BOTH_UP, shut: (DEAF, SHUT) if shut[0] == GS else (SHUT, DEAF)}

    def shown(links_in_kernel):
        return compose_gs_explanation(
            gs_id=GS,
            snapshot=snap,
            links_in_kernel=links_in_kernel,
            actuation_state_by_gs={GS: "clean"},
        )

    assert shown(kernel).pair == down
    in_kernel = shown({**kernel, down: BOTH_UP})
    assert (in_kernel.pair, in_kernel.binding_reason_code) == (shut, "satellite_interface_shut")


def test_denver_gap_is_expected_no_link_with_for_derived_floor():
    # The live gap: nothing above the mask; S02 is closest (14 deg), S05 out of range.
    snap = _snapshot(
        [
            _decision(
                "sat-P00S02",
                visible=False,
                range_km=1567.0,
                elevation_deg=14.0,
                reject_reason="elevation_below_min",
            ),
            _decision(
                "sat-P00S05",
                visible=False,
                range_km=2407.0,
                elevation_deg=3.0,
                reject_reason="range_exceeded",
                rejecting_endpoint="both",
            ),
        ]
    )
    facts = compose_gs_explanation(
        gs_id=GS, snapshot=snap, links_in_kernel={}, actuation_state_by_gs={}
    )
    assert facts is not None
    # Closest-to-visible rejected candidate leads (highest elevation).
    assert facts.pair == (GS, "sat-P00S02")
    assert facts.binding_gate == "elevation_mask"
    assert facts.binding_reason_code == "elevation_below_min"
    assert facts.best_candidate.viable_withheld is False
    # No actuation health available -> honest unknown, never faked clean.
    assert facts.actuation.state == "unknown"
    # OME did not desire this pair and the kernel does not have it — they agree, no divergence.
    assert facts.actuation.ome_desired is False
    assert facts.actuation.diverged is False
    # The Denver insight: FoR (120 deg, vertical) floors elevation at 30, dominating the 25 mask.
    env = facts.envelope
    assert env.configured_min_elevation_deg == 25.0
    assert env.effective_min_elevation_deg == 30.0
    assert env.binding_source == "field_of_regard"
    assert env.dead_knobs == ("min_elevation_deg",)
    # Both terminals' raw constraints are carried; the GS local-vertical FoR floors
    # elevation, the sat nadir terminal does not collapse to one scalar.
    assert env.ground.node_role == "ground"
    assert env.ground.boresight_mode == "local_vertical"
    assert env.ground.field_of_regard_deg == 120.0
    assert env.satellite.boresight_mode == "nadir"
    assert env.satellite.terminal_profile == "sat-P00S02.ground_terminals"
    assert env.binding_endpoint == "none"  # focal fixture's rejecting_endpoint
    # Ladder respects funnel order: LOS before elevation passes, elevation is the fail.
    assert _gate(facts, "line_of_sight").state == "pass"
    assert _gate(facts, "elevation_mask").state == "fail"
    assert _gate(facts, "elevation_mask").is_binding is True
    assert _gate(facts, "field_of_regard").state == "not_evaluated"


def test_viable_but_withheld_dominates_and_is_flagged():
    visible_unsched = _decision(
        "sat-P00S04", visible=True, range_km=900.0, elevation_deg=40.0, reject_reason="ok"
    )
    snap = _snapshot(
        [visible_unsched],
        unscheduled=[
            UnscheduledPair(
                pair=(GS, "sat-P00S04"),
                tenant_id="default",
                reference_body="earth",
                unscheduled_reason="outranked",
                incumbent_pair=None,
                capacity_constraint="gs-denver.terminals",
                node_id=GS,
                cap=None,
                held_pairs=((GS, "sat-other"),),
                range_km=None,
                incumbent_range_km=None,
            )
        ],
    )
    facts = compose_gs_explanation(
        gs_id=GS, snapshot=snap, links_in_kernel={}, actuation_state_by_gs={GS: "clean"}
    )
    assert facts is not None
    assert facts.best_candidate.viable_withheld is True
    assert facts.binding_gate == "capacity"
    assert facts.binding_reason_code == "outranked"
    # Physics gates pass; the binding stop is capacity, in the allocator layer.
    assert _gate(facts, "elevation_mask").state == "pass"
    assert _gate(facts, "capacity").state == "fail"
    assert _gate(facts, "capacity").producer == "ome_allocator"


def test_scheduled_but_not_up_is_divergence_with_actuation_state():
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    facts = compose_gs_explanation(
        gs_id=GS,
        snapshot=snap,
        links_in_kernel={},  # OME desired it, kernel does NOT have it
        actuation_state_by_gs={GS: "kernel_dirty"},
    )
    assert facts is not None
    assert facts.actuation.ome_desired is True
    assert facts.actuation.kernel_up is False
    assert facts.actuation.diverged is True
    assert facts.binding_gate == "actuation_proof"
    assert facts.actuation.state == "kernel_dirty"
    assert _gate(facts, "actuation_proof").state == "fail"


def test_no_decision_for_gs_returns_none():
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    assert (
        compose_gs_explanation(
            gs_id="gs-tokyo", snapshot=snap, links_in_kernel={}, actuation_state_by_gs={}
        )
        is None
    )


def test_dirty_roster_overrides_snapshot_up():
    # The OME link snapshot shows the pair up, but the Scheduler roster reports the GS
    # kernel-dirty. The card must read faulted, not connected — the snapshot is OME's
    # model, the roster is the actuation truth. Guards the masking bug.
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    facts = compose_gs_explanation(
        gs_id=GS,
        snapshot=snap,
        links_in_kernel={(GS, "sat-P00S03"): BOTH_UP},  # OME snapshot: up
        actuation_state_by_gs={GS: "kernel_dirty"},  # Scheduler roster: dirty
    )
    assert facts is not None
    assert facts.binding_gate == "actuation_proof"
    assert facts.actuation.state == "kernel_dirty"
    assert _gate(facts, "actuation_proof").state == "fail"


def test_divergence_carries_elapsed_and_contract_bounds():
    # A scheduled-but-not-actual pair is diverged; the actuation facts must carry how
    # long (server-computed, skew-free) plus the wall-clock contract bounds, so the
    # client can flip in_flight -> faulted at fault_after_ms without hardcoding it.
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    pair = tuple(sorted((GS, "sat-P00S03")))
    onset = datetime(2026, 5, 29, 18, 8, 18, tzinfo=UTC)
    facts = compose_gs_explanation(
        gs_id=GS,
        snapshot=snap,
        links_in_kernel={},  # OME desires it, kernel does NOT have it -> diverged
        actuation_state_by_gs={GS: "clean"},
        # VS-API supplies the Scheduler-owned origin + skew-free elapsed; the composer
        # copies them through and never reads a clock.
        pending_by_pair={pair: PendingActuation(pending_since=onset, actuation_elapsed_ms=500.0)},
        expected_latency_ms=250.0,
        fault_after_ms=1200.0,
    )
    assert facts.actuation.diverged is True
    assert facts.actuation.diverged_since == onset
    assert facts.actuation.actuation_elapsed_ms == 500.0
    assert facts.actuation.expected_latency_ms == 250.0
    assert facts.actuation.fault_after_ms == 1200.0


def test_connected_pair_has_no_divergence_timing_but_keeps_bounds():
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    pair = tuple(sorted((GS, "sat-P00S03")))
    facts = compose_gs_explanation(
        gs_id=GS,
        snapshot=snap,
        links_in_kernel={pair: BOTH_UP},  # kernel HAS it -> connected, not diverged
        actuation_state_by_gs={GS: "clean"},
        pending_by_pair={
            pair: PendingActuation(
                pending_since=datetime(2026, 5, 29, tzinfo=UTC), actuation_elapsed_ms=3_600_000.0
            )
        },
        expected_latency_ms=250.0,
        fault_after_ms=1200.0,
    )
    assert facts.actuation.diverged is False
    # No stale pending timing bleeds into a connected pair.
    assert facts.actuation.diverged_since is None
    assert facts.actuation.actuation_elapsed_ms is None
    # The contract bounds are always available to the client.
    assert facts.actuation.fault_after_ms == 1200.0


def test_clean_divergence_uses_a_divergence_reason_not_clean():
    # Finding #1: a scheduled pair OME wants, roster clean, kernel not up is a divergence.
    # binding_reason must NOT be "clean" (the registry renders that "the link is proven" —
    # backwards once the divergence escalates to faulted).
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    facts = compose_gs_explanation(
        gs_id=GS, snapshot=snap, links_in_kernel={}, actuation_state_by_gs={GS: "clean"}
    )
    assert facts.binding_gate == "actuation_proof"
    assert facts.actuation.state == "clean"
    assert facts.actuation.diverged is True
    assert facts.binding_reason_code == "actuation_diverged"
    assert facts.binding_reason_code != "clean"


def test_gs_card_surfaces_a_diverged_scheduled_pair_over_a_connected_one():
    # Finding #3: two scheduled pairs, first up, second diverged. The GS focal must be
    # the diverged one — never hide a faulting pair behind a connected first entry.
    snap = _snapshot(
        [
            _decision(
                "sat-up", visible=True, range_km=900.0, elevation_deg=40.0, reject_reason="ok"
            ),
            _decision(
                "sat-down", visible=True, range_km=950.0, elevation_deg=35.0, reject_reason="ok"
            ),
        ]
    )
    facts = compose_gs_explanation(
        gs_id=GS,
        snapshot=snap,
        links_in_kernel={tuple(sorted((GS, "sat-up"))): BOTH_UP},
        actuation_state_by_gs={GS: "clean"},
    )
    assert facts.pair == tuple(sorted((GS, "sat-down")))
    assert facts.binding_gate == "actuation_proof"
    assert facts.actuation.diverged is True


def test_pair_inspector_composes_the_requested_pair_not_the_auto_focal():
    # Under one GS: a visible-but-withheld pair (capacity) and a physically rejected
    # pair (range). The GS card auto-selects the withheld one by precedence; the pair
    # inspector composes whichever pair is requested — node_focus="pair".
    snap = _snapshot(
        [
            _decision(
                "sat-vis", visible=True, range_km=900.0, elevation_deg=40.0, reject_reason="ok"
            ),
            _decision(
                "sat-rej",
                visible=False,
                range_km=2407.0,
                elevation_deg=3.0,
                reject_reason="range_exceeded",
                rejecting_endpoint="both",
            ),
        ],
        unscheduled=[
            UnscheduledPair(
                pair=(GS, "sat-vis"),
                tenant_id="default",
                reference_body="earth",
                unscheduled_reason="outranked",
                incumbent_pair=None,
                capacity_constraint="gs-denver.terminals",
                node_id=GS,
                cap=None,
                held_pairs=((GS, "sat-other"),),
                range_km=None,
                incumbent_range_km=None,
            )
        ],
    )
    gs_facts = compose_gs_explanation(
        gs_id=GS, snapshot=snap, links_in_kernel={}, actuation_state_by_gs={}
    )
    assert gs_facts.node_focus == "gs"
    assert gs_facts.pair == tuple(sorted((GS, "sat-vis")))
    assert gs_facts.binding_gate == "capacity"

    pair_facts = compose_gs_explanation(
        gs_id=GS,
        snapshot=snap,
        links_in_kernel={},
        actuation_state_by_gs={},
        focal_pair=tuple(sorted((GS, "sat-rej"))),
    )
    assert pair_facts.node_focus == "pair"
    assert pair_facts.pair == tuple(sorted((GS, "sat-rej")))
    assert pair_facts.binding_gate == "range"
    assert pair_facts.binding_reason_code == "range_exceeded"


def test_pair_inspector_returns_none_for_a_pair_absent_from_the_snapshot():
    snap = _snapshot(
        [
            _decision(
                "sat-P00S03", visible=True, range_km=960.0, elevation_deg=31.6, reject_reason="ok"
            )
        ]
    )
    assert (
        compose_gs_explanation(
            gs_id=GS,
            snapshot=snap,
            links_in_kernel={},
            actuation_state_by_gs={},
            focal_pair=tuple(sorted((GS, "sat-absent"))),
        )
        is None
    )


def test_envelope_binding_endpoint_targets_the_satellite_terminal():
    # Finding #5: when the SATELLITE terminal is the rejecting endpoint, the envelope
    # names binding_endpoint=satellite and carries the sat terminal's constraints, so
    # the "what to change" lever points at the sat, not the GS.
    snap = _snapshot(
        [
            _decision(
                "sat-P00S05",
                visible=False,
                range_km=2407.0,
                elevation_deg=3.0,
                reject_reason="range_exceeded",
                rejecting_endpoint="satellite",
            ),
        ]
    )
    facts = compose_gs_explanation(
        gs_id=GS, snapshot=snap, links_in_kernel={}, actuation_state_by_gs={}
    )
    env = facts.envelope
    assert env.binding_endpoint == "satellite"
    assert env.satellite.node_role == "satellite"
    assert env.satellite.terminal_profile == "sat-P00S05.ground_terminals"
    assert env.satellite.max_range_km == 2000.0
    assert env.ground.terminal_profile == "gs-denver.terminals"


def test_satellite_field_of_regard_margin_uses_satellite_off_nadir_angle():
    snap = _snapshot(
        [
            _decision(
                "sat-P00S05",
                visible=False,
                range_km=1200.0,
                elevation_deg=42.0,
                reject_reason="field_of_regard",
                rejecting_endpoint="satellite",
                sat_off_nadir_deg=68.0,
            ),
        ]
    )

    facts = compose_gs_explanation(
        gs_id=GS, snapshot=snap, links_in_kernel={}, actuation_state_by_gs={}
    )

    row = _gate(facts, "field_of_regard")
    assert row.actual == 68.0
    assert row.threshold == 60.0
    assert facts.rejecting_endpoint == "satellite"


def test_closest_rejected_ranks_by_funnel_depth_not_raw_elevation():
    # sat-hi: higher elevation but range-bound (stopped at the range gate).
    # sat-lo: lower elevation but elevation-bound (got past range, stopped at elevation).
    # The pair that got further through the funnel is closest to connecting, so sat-lo
    # leads despite sat-hi's higher elevation.
    snap = _snapshot(
        [
            _decision(
                "sat-hi",
                visible=False,
                range_km=2500.0,
                elevation_deg=40.0,
                reject_reason="range_exceeded",
                rejecting_endpoint="both",
            ),
            _decision(
                "sat-lo",
                visible=False,
                range_km=1200.0,
                elevation_deg=20.0,
                reject_reason="elevation_below_min",
            ),
        ]
    )
    facts = compose_gs_explanation(
        gs_id=GS, snapshot=snap, links_in_kernel={}, actuation_state_by_gs={}
    )
    assert facts is not None
    assert facts.pair == (GS, "sat-lo")
    assert facts.binding_reason_code == "elevation_below_min"


def test_a_tracking_rejection_shows_the_limit_of_the_end_that_exceeded_it():
    """OME holds each end to its own tracking limit; the binding rung names that end's limit, not
    the smaller of the two."""
    for rejecting, limit in (("satellite", 0.001), ("ground", 1.0)):
        decision = _decision(
            "sat-P00S03",
            visible=False,
            range_km=960.0,
            elevation_deg=31.6,
            reject_reason="tracking_exceeded",
            rejecting_endpoint=rejecting,
        ).model_copy(
            update={
                "applied_gs_max_tracking_rate_deg_s": 1.0,
                "applied_sat_max_tracking_rate_deg_s": 0.001,
            }
        )
        facts = compose_gs_explanation(
            gs_id=GS,
            snapshot=_snapshot([decision]),
            links_in_kernel={},
            actuation_state_by_gs={},
        )
        assert facts is not None
        assert facts.binding_gate == "tracking_rate"
        assert _gate(facts, "tracking_rate").threshold == limit, rejecting
