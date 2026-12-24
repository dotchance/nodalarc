# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Whether a link between two space terminals is physically possible at a tick.

The engine takes propagated satellite states and each end's terminal limits and returns
auditable verdicts. It chooses nothing: ``ome.link_allocator`` picks which possible pairs link."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from nodalarc.body_frames import BodyFrame
from nodalarc.frames import CommonVec3, Vec3
from nodalarc.geo import compute_range_km
from nodalarc.physics.geodesy import geodetic_from_body_fixed_batch
from nodalarc.physics.lighttime import SignalEnd

from ome.direction_checks import (
    DirectionEnds,
    EndLimits,
    PairLimits,
    PairSignals,
    SpaceRegard,
    direction_reasons,
    pair_tables,
)
from ome.propagation_engine import PropagatedState


@dataclass(frozen=True)
class IslTerminalConstraints:
    """Physical constraints applied to one end of a link between two space terminals."""

    max_range_km: float
    max_tracking_rate_deg_s: float
    field_of_regard_deg: float
    terminal_type: str


@dataclass(frozen=True)
class IslFeasibilityResult:
    """Auditable physical feasibility result for one ISL candidate pair."""

    pair: tuple[str, str]
    link_type: str
    feasible: bool
    range_km: float
    one_way_a_to_b_ms: float
    one_way_b_to_a_ms: float
    reject_reason: str
    terminal_type: str
    applied_max_range_km: float
    applied_max_tracking_rate_deg_s: float | None
    applied_field_of_regard_deg: float


def _state_vectors(
    state_a: PropagatedState,
    state_b: PropagatedState,
) -> tuple[Vec3 | CommonVec3, Vec3 | CommonVec3, Vec3 | CommonVec3, Vec3 | CommonVec3]:
    """Return position/velocity vectors in the frame appropriate for this pair."""
    if state_a.central_body == state_b.central_body:
        return (
            state_a.position_ecef_km,
            state_a.velocity_ecef_km_s,
            state_b.position_ecef_km,
            state_b.velocity_ecef_km_s,
        )
    return (
        state_a.position_common_km,
        state_a.velocity_common_km_s,
        state_b.position_common_km,
        state_b.velocity_common_km_s,
    )


def _latitudes_deg(end: SignalEnd, body_frames: Mapping[str, BodyFrame]) -> np.ndarray:
    """Geodetic latitude of each end at its own epoch, on its central body."""
    latitudes = np.empty(len(end.body_ids))
    for body_id in set(end.body_ids):
        rows = end.body_ids == body_id
        latitudes[rows], _lon, _alt = geodetic_from_body_fixed_batch(
            end.fixed_km[rows], body_frames[body_id]
        )
    return latitudes


@dataclass(frozen=True)
class _Candidate:
    pair: tuple[str, str]
    link_type: str
    constraints_a: IslTerminalConstraints
    constraints_b: IslTerminalConstraints
    range_km: float
    limits: PairLimits
    applied_tracking_rate: float | None


def _result(
    *,
    pair: tuple[str, str],
    link_type: str,
    range_km: float,
    one_way_ms: tuple[float, float],
    reason: str,
    terminal_type: str,
    max_range_km: float,
    applied_tracking_rate: float | None,
    field_of_regard_deg: float,
) -> IslFeasibilityResult:
    return IslFeasibilityResult(
        pair=pair,
        link_type=link_type,
        feasible=reason == "ok",
        range_km=range_km,
        one_way_a_to_b_ms=one_way_ms[0],
        one_way_b_to_a_ms=one_way_ms[1],
        reject_reason=reason,
        terminal_type=terminal_type,
        applied_max_range_km=max_range_km,
        applied_max_tracking_rate_deg_s=applied_tracking_rate,
        applied_field_of_regard_deg=field_of_regard_deg,
    )


def _end_limits(constraints: IslTerminalConstraints) -> EndLimits:
    """A space terminal's own limits: its field of regard is a band about its local horizontal."""
    return EndLimits(
        SpaceRegard("local_horizontal", constraints.field_of_regard_deg),
        max_range_km=constraints.max_range_km,
        max_tracking_rate_deg_s=constraints.max_tracking_rate_deg_s,
    )


def isl_direction_reasons(
    *,
    signals: PairSignals,
    body_frames: Mapping[str, BodyFrame],
    pairs: Sequence[tuple[str, str]],
    limits: Sequence[PairLimits],
    latitude_threshold_deg: float,
) -> tuple[list[str], list[str]]:
    """Per candidate and direction (a->b, then b->a), "ok" or the first failing constraint, each
    end held to its own terminal's limits."""
    if not pairs:
        return [], []
    forward, backward = signals.directions(pairs)
    a_ends, b_ends, seam = pair_tables(limits)
    reasons = []
    for direction, transmitter, receiver in ((forward, a_ends, b_ends), (backward, b_ends, a_ends)):
        polar = seam & (
            (np.abs(_latitudes_deg(direction.transmitter, body_frames)) > latitude_threshold_deg)
            | (np.abs(_latitudes_deg(direction.receiver, body_frames)) > latitude_threshold_deg)
        )
        verdict = direction_reasons(
            DirectionEnds.from_signals(direction), transmitter, receiver, polar_seam=polar
        )
        reasons.append([str(reason) for reason in verdict.reason])
    return reasons[0], reasons[1]


def isl_pair_reasons(
    *,
    signals: PairSignals,
    body_frames: Mapping[str, BodyFrame],
    pairs: Sequence[tuple[str, str]],
    limits: Sequence[PairLimits],
    latitude_threshold_deg: float,
) -> list[str]:
    """Per candidate, "ok" or the first failing constraint of its two directions (a->b before
    b->a)."""
    ahead, back = isl_direction_reasons(
        signals=signals,
        body_frames=body_frames,
        pairs=pairs,
        limits=limits,
        latitude_threshold_deg=latitude_threshold_deg,
    )
    return [one if one != "ok" else other for one, other in zip(ahead, back, strict=True)]


@dataclass(frozen=True)
class SpacePair:
    """One candidate pair between two space terminals, in node-pair order, with each end's
    limits."""

    pair: tuple[str, str]
    link_type: str
    constraints_a: IslTerminalConstraints
    constraints_b: IslTerminalConstraints


def pair_limits(item: SpacePair, *, polar_seam: bool) -> PairLimits:
    """A candidate's two ends' limits. The polar seam applies between planes of one body."""
    return PairLimits(
        a=_end_limits(item.constraints_a),
        b=_end_limits(item.constraints_b),
        polar_seam=polar_seam and item.link_type == "cross_plane_isl",
    )


def evaluate_space_feasibility(
    *,
    pairs: Sequence[SpacePair],
    sat_states: Mapping[str, PropagatedState],
    body_frames: Mapping[str, BodyFrame],
    polar_seam_enabled: bool,
    latitude_threshold_deg: float,
    signals: PairSignals,
) -> dict[tuple[str, str], IslFeasibilityResult]:
    """Evaluate physical feasibility for candidate pairs between two space terminals. The one
    check for every such pair, whatever rule it belongs to.

    Each candidate's two directions are the tick's signals: the transmitter's constraints at
    the tick, the receiver's at arrival, each along its apparent
    direction, and the path against every session body and the Sun. A link is feasible while
    both directions are; the reason is the first failure, a->b before b->a. ``range_km`` is the
    ends' geometric separation at the tick.
    """
    results: dict[tuple[str, str], IslFeasibilityResult] = {}
    candidates: list[_Candidate] = []
    rejected: list[tuple[dict, str, str]] = []

    for item in pairs:
        pair = item.pair
        constraints_a = item.constraints_a
        constraints_b = item.constraints_b
        states = []
        for node_id in pair:
            state = sat_states.get(node_id)
            if state is None:
                raise ValueError(
                    f"ISL feasibility missing propagated state for endpoint {node_id!r} "
                    f"while evaluating {pair[0]!r}->{pair[1]!r}; refusing to convert "
                    "absent physics into a no-link decision"
                )
            states.append(state)
        state_a, state_b = states
        if state_a.central_body not in body_frames or state_b.central_body not in body_frames:
            raise ValueError(
                f"ISL feasibility is missing resolved body primitive facts for "
                f"{state_a.central_body!r} or {state_b.central_body!r}"
            )

        max_range_km = min(constraints_a.max_range_km, constraints_b.max_range_km)
        max_tracking_rate_deg_s = min(
            constraints_a.max_tracking_rate_deg_s,
            constraints_b.max_tracking_rate_deg_s,
        )
        field_of_regard_deg = min(
            constraints_a.field_of_regard_deg,
            constraints_b.field_of_regard_deg,
        )
        # The stricter of the two terminals' rates, as published; each end is checked
        # against its own.
        applied_tracking_rate = max_tracking_rate_deg_s
        pos_a, _vel_a, pos_b, _vel_b = _state_vectors(state_a, state_b)
        range_km = compute_range_km(pos_a, pos_b)
        common: dict[str, Any] = {
            "pair": pair,
            "link_type": item.link_type,
            "range_km": range_km,
            "max_range_km": max_range_km,
            "applied_tracking_rate": applied_tracking_rate,
            "field_of_regard_deg": field_of_regard_deg,
        }

        if constraints_a.terminal_type != constraints_b.terminal_type:
            rejected.append(
                (
                    common,
                    "terminal_type_mismatch",
                    f"{constraints_a.terminal_type}/{constraints_b.terminal_type}",
                )
            )
            continue

        candidates.append(
            _Candidate(
                pair=pair,
                link_type=item.link_type,
                constraints_a=constraints_a,
                constraints_b=constraints_b,
                range_km=range_km,
                limits=pair_limits(
                    item,
                    polar_seam=polar_seam_enabled and state_a.central_body == state_b.central_body,
                ),
                applied_tracking_rate=applied_tracking_rate,
            )
        )

    all_pairs = [common["pair"] for common, _reason, _type in rejected] + [
        candidate.pair for candidate in candidates
    ]
    if not all_pairs:
        return results
    # Each direction's one-way light time of a signal sent at this tick.
    forward, backward = signals.directions(all_pairs)
    one_way = {
        pair: (float(ahead) * 1000.0, float(back) * 1000.0)
        for pair, ahead, back in zip(
            all_pairs, forward.light_time_s, backward.light_time_s, strict=True
        )
    }
    for common, reason, terminal_type in rejected:
        pair = common["pair"]
        results[pair] = _result(
            reason=reason, terminal_type=terminal_type, one_way_ms=one_way[pair], **common
        )
    if not candidates:
        return results
    reasons = isl_pair_reasons(
        signals=signals,
        body_frames=body_frames,
        pairs=[candidate.pair for candidate in candidates],
        limits=[candidate.limits for candidate in candidates],
        latitude_threshold_deg=latitude_threshold_deg,
    )
    for candidate, reason in zip(candidates, reasons, strict=True):
        results[candidate.pair] = _result(
            pair=candidate.pair,
            link_type=candidate.link_type,
            range_km=candidate.range_km,
            one_way_ms=one_way[candidate.pair],
            reason=reason,
            terminal_type=candidate.constraints_a.terminal_type,
            max_range_km=min(
                candidate.constraints_a.max_range_km, candidate.constraints_b.max_range_km
            ),
            applied_tracking_rate=candidate.applied_tracking_rate,
            field_of_regard_deg=min(
                candidate.constraints_a.field_of_regard_deg,
                candidate.constraints_b.field_of_regard_deg,
            ),
        )
    return results
