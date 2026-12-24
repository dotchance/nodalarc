# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""OME visibility event diff engine.

This module owns state-transition detection only. Physics engines decide what
is feasible, schedulers decide what is allocated, and this engine turns the
before/after state into auditable VisibilityEvents. Keeping it pure makes event
ordering and replay contracts testable without running orbital propagation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, cast

from nodalarc.models.events import (
    UnscheduledReason,
    VisibilityEvent,
    VisibilityRejectReason,
)
from nodalarc.models.link_state import SchedulingState, SignalState

from ome.isl_engine import IslFeasibilityResult
from ome.link_allocator import LinkAllocationResult
from ome.long_delay_signals import NO_SIGNALS
from ome.types import PairStates


@dataclass(frozen=True)
class AllocatedEventDiff:
    """Transition result for one OME tick of the links the allocator chooses."""

    events: tuple[VisibilityEvent, ...]
    state: PairStates


class PairDecision(Protocol):
    """What physics found for one candidate pair the allocator may choose, whichever frame its
    ends are in. A ground pair's is its ``GroundVisibilityDecision``; a pair between two space
    nodes has a ``SpacePairDecision``."""

    @property
    def visible(self) -> bool: ...
    @property
    def range_km(self) -> float: ...
    @property
    def latency_a_to_b_ms(self) -> float: ...
    @property
    def latency_b_to_a_ms(self) -> float: ...
    @property
    def elevation_deg(self) -> float | None: ...
    @property
    def reject_reason(self) -> VisibilityRejectReason: ...


@dataclass(frozen=True, slots=True)
class SpacePairDecision:
    """What the space physics found for one pair between two space nodes: the
    feasibility result's facts under the names the allocator's diff reads. A pair between two
    space nodes has no elevation."""

    visible: bool
    range_km: float
    latency_a_to_b_ms: float
    latency_b_to_a_ms: float
    reject_reason: VisibilityRejectReason
    elevation_deg: None = None

    @classmethod
    def from_feasibility(cls, result: IslFeasibilityResult) -> SpacePairDecision:
        return cls(
            visible=result.feasible,
            range_km=result.range_km,
            latency_a_to_b_ms=result.one_way_a_to_b_ms,
            latency_b_to_a_ms=result.one_way_b_to_a_ms,
            reject_reason=cast(VisibilityRejectReason, result.reject_reason),
        )


def diff_allocated_visibility_events(
    *,
    sim_time: datetime,
    visibility_decisions: Mapping[tuple[str, str], PairDecision],
    allocation: LinkAllocationResult,
    previous_state: Mapping[tuple[str, str], tuple[bool, bool, SchedulingState]],
    terminal_types: Mapping[tuple[str, str], str],
    long_delay_pairs: frozenset[tuple[str, str]],
    signals: Mapping[tuple[str, str], tuple[SignalState, SignalState]],
    previous_signals: Mapping[tuple[str, str], tuple[SignalState, SignalState]],
) -> AllocatedEventDiff:
    """Emit VisibilityEvents for changed visibility/allocation state of the pairs the
    allocator chooses among: ground pairs and pairs between two space nodes alike.

    Consumes one typed decision per pair (``PairDecision``) by named field.

    On a long-delay pair a change of either direction's signal is an event too, since each end
    learns of a change at its own time (``ome.long_delay_signals``). ``signals`` and
    ``previous_signals`` hold the pairs with a contact at this tick and the last one.

    Reason propagation: every emitted event carries both
    ``visibility_reject_reason`` (from the typed
    decision) and ``unscheduled_reason`` (from the allocation's
    unscheduled-pair set). Consumers of the event stream can attribute
    transitions without correlating against the decision snapshot.
    """
    state = dict(previous_state)
    events: list[VisibilityEvent] = []

    # Index the allocator's unscheduled-pair attributions by pair so
    # we can propagate the reason onto the visibility event.
    unscheduled_by_pair = {u.pair: u.unscheduled_reason for u in allocation.unscheduled_pairs}

    for pair, decision in visibility_decisions.items():
        scheduled = pair in allocation.scheduled_pairs if decision.visible else False
        sched_state = "teardown" if pair in allocation.pending_teardowns else "active"
        new_state = (decision.visible, scheduled, sched_state)

        previous = state.get(pair, (False, False, "active"))
        directions = signals.get(pair, NO_SIGNALS) if pair in long_delay_pairs else None
        if new_state == previous and (
            directions is None or directions == previous_signals.get(pair, NO_SIGNALS)
        ):
            continue

        state[pair] = new_state
        # A pass between long-delay peers is a contact; it opens on the event that makes
        # the pair visible and scheduled. A later change of the same pass (its teardown state)
        # continues it.
        opens_contact = (
            pair in long_delay_pairs
            and decision.visible
            and scheduled
            and not (previous[0] and previous[1])
        )
        indices = allocation.associations[pair] if scheduled else None
        # unscheduled_reason is set only when the pair is visible AND
        # not scheduled. An invisible pair never reached the allocator.
        # A scheduled pair has no rejection reason. A visible+unscheduled
        # pair MUST have been attributed by the allocator — if not, the
        # producer is wrong and we fail loud rather than emit an event
        # the downstream consumer cannot explain.
        unscheduled_reason: UnscheduledReason | None
        if decision.visible and not scheduled:
            if pair not in unscheduled_by_pair:
                raise ValueError(
                    f"Pair {pair} is visible+unscheduled but the "
                    "allocator did not attribute an unscheduled_reason. "
                    "Every visible pair the allocator did not schedule "
                    "must appear in allocation.unscheduled_pairs — fix the "
                    "allocator attribution rather than emitting an event "
                    "with no scheduling reason."
                )
            unscheduled_reason = unscheduled_by_pair[pair]
        else:
            unscheduled_reason = None
        events.append(
            VisibilityEvent(
                sim_time=sim_time,
                node_a=pair[0],
                node_b=pair[1],
                visible=decision.visible,
                scheduled=scheduled,
                range_km=decision.range_km,
                latency_a_to_b_ms=decision.latency_a_to_b_ms,
                latency_b_to_a_ms=decision.latency_b_to_a_ms,
                elevation_deg=decision.elevation_deg,
                terminal_type=terminal_types[pair],
                terminal_index_a=indices[0] if indices else None,
                terminal_index_b=indices[1] if indices else None,
                scheduling_state=sched_state,
                visibility_reject_reason=decision.reject_reason,
                unscheduled_reason=unscheduled_reason,
                contact_opened_at=sim_time if opens_contact else None,
                signal_a_to_b=directions[0] if directions else None,
                signal_b_to_a=directions[1] if directions else None,
            )
        )

    return AllocatedEventDiff(events=tuple(events), state=state)
