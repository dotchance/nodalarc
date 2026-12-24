# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Each end of a long-delay link learns of a change at its own time.

The first group drives the contact record alone, with a five minute light time and geometry stated
by hand. The second runs OME's tick on a shipped session around the moment the lunar relay goes
behind the Moon as seen from one geostationary relay, and compares with the signal physics."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from nodalarc.models.link_state import CarrierState, LinkStateSnapshot
from nodalarc.models.session import session_epoch_unix
from nodalarc.physics.lighttime import signals_received_at, signals_sent_at
from nodalarc.platform_config import get_platform_config, init_platform_config
from ome.event_stream import compute_step
from ome.long_delay_signals import (
    DirectionSignal,
    PairSignal,
    advance_long_delay_contacts,
    close_deaf_windows,
    keeps_link,
)
from ome.propagation_engine import satellite_endpoints
from ome.replay_anchor import build_replay_anchor, replay_state_from_anchor
from ome.snapshot_builder import build_link_state_snapshot
from ome.types import LongDelayContacts, ReceiveWindow, ReceiveWindows

from tests.unit.sessions.test_shipped_sessions_contract import _shipped_step_context

NOON = datetime(2027, 2, 19, 12, tzinfo=UTC)
LIGHT_MIN = 5.0
A, B = "node-a", "node-b"
PAIR = (A, B)
ALWAYS = (-1e9, 1e9)


class _Link:
    """A pair five light minutes apart. ``a_sees`` and ``b_sees`` are the minutes after noon
    between which each end has the other in view; a signal is good when its sender has the
    receiver in view as it leaves and the receiver has the sender in view as it arrives."""

    def __init__(self, a_sees=ALWAYS, b_sees=ALWAYS):
        self.sees = {A: a_sees, B: b_sees}
        self.contacts: LongDelayContacts = {}
        self.windows: ReceiveWindows = {}
        self.first = True

    def _good(self, sender: str, receiver: str, left: float) -> bool:
        def inside(node: str, minute: float) -> bool:
            start, end = self.sees[node]
            return start <= minute < end

        return inside(sender, left) and inside(receiver, left + LIGHT_MIN)

    def _direction(self, sender: str, receiver: str, minute: float) -> DirectionSignal:
        return DirectionSignal(
            sent_now=self._good(sender, receiver, minute),
            heard_now=self._good(sender, receiver, minute - LIGHT_MIN),
            heard_light_time_s=LIGHT_MIN * 60.0,
        )

    def signal(self, minute: float) -> PairSignal:
        return PairSignal(self._direction(A, B, minute), self._direction(B, A, minute))

    def tick(self, minute: float, *, held: bool) -> tuple[str, str] | None:
        """Advance to ``minute`` after noon; the signals A to B and B to A, or None."""
        advance_long_delay_contacts(
            self.contacts,
            signals={PAIR: self.signal(minute)},
            associations={PAIR: (0, 0)} if held else {},
            receive_windows=self.windows,
            sim_time=NOON + timedelta(minutes=minute),
            first_tick=self.first,
        )
        self.first = False
        contact = self.contacts.get(PAIR)
        return contact.signals if contact else None

    def release(self, minute: float) -> None:
        """What the allocator leaves when it releases the pair: both terminals still pointed."""
        until = (NOON + timedelta(minutes=minute + LIGHT_MIN)).timestamp()
        self.windows = {(node, 0): ReceiveWindow(until, PAIR, "visibility_lost") for node in (A, B)}


def test_a_node_that_moves_out_of_sight_goes_deaf_at_once_and_its_peer_five_minutes_later():
    """A leaves B's sight at noon. A hears nothing from noon on. B hears A until 12:05. What B
    sends from 11:55 on is lost, and B cannot know."""
    link = _Link(a_sees=(-1e9, 0.0))
    assert link.tick(-10, held=True) == ("open", "open")
    assert link.tick(-6, held=True) == ("open", "open")
    # 11:55: a signal that leaves B now arrives at noon, when A is gone. A still hears B.
    assert link.tick(-5, held=True) == ("open", "draining")
    assert keeps_link(link.signal(-1))
    assert link.tick(-1, held=True) == ("open", "draining")
    # Noon: neither direction works and the pair is released. A is deaf; B still hears A.
    assert not keeps_link(link.signal(0))
    link.release(0)
    assert link.tick(0, held=False) == ("draining", "closed")
    assert link.tick(4, held=False) == ("draining", "closed")
    assert link.tick(5, held=False) is None


def test_the_deaf_ends_terminal_is_free_at_once_and_the_hearing_ends_is_not():
    link = _Link(a_sees=(-1e9, 0.0))
    link.tick(-10, held=True)
    link.release(0)
    link.tick(0, held=False)
    close_deaf_windows(link.windows, link.contacts, frozenset({PAIR}))
    assert set(link.windows) == {(B, 0)}
    link.tick(5, held=False)
    close_deaf_windows(link.windows, link.contacts, frozenset({PAIR}))
    assert link.windows == {}


def test_a_new_link_is_heard_one_light_time_after_it_opens():
    link = _Link()
    link.tick(-1, held=False)
    assert link.tick(0, held=True) == ("opening", "opening")
    assert link.tick(4.9, held=True) == ("opening", "opening")
    assert link.tick(5, held=True) == ("open", "open")


def test_at_the_start_of_a_session_the_signals_are_already_on_their_way():
    assert _Link().tick(0, held=True) == ("open", "open")
    # A came into view only a minute ago: what it sent before that never set out.
    assert _Link(a_sees=(-1.0, 1e9)).tick(0, held=True) == ("opening", "open")


def test_a_link_released_by_choice_keeps_delivering_what_already_left():
    """Geometry stays good on both sides; OME gives the pair's terminals up at noon."""
    link = _Link()
    link.tick(-10, held=True)
    link.release(0)
    assert link.tick(0, held=False) == ("draining", "draining")
    assert link.tick(4, held=False) == ("draining", "draining")
    assert link.tick(5, held=False) is None


def test_an_end_that_turns_its_terminal_to_another_node_stops_hearing_at_once():
    link = _Link()
    link.tick(-10, held=True)
    link.release(0)
    del link.windows[(A, 0)]
    assert link.tick(1, held=False) == ("draining", "closed")


def test_a_short_break_is_heard_as_a_short_break_one_light_time_later():
    link = _Link()
    link.tick(-10, held=True)
    link.release(0)
    link.tick(0, held=False)
    # Linked again two minutes later, as a new contact, while the first one's signals arrive.
    link.windows = {}
    assert link.tick(2, held=True) == ("open", "open")
    assert link.contacts[PAIR].opened_at == NOON + timedelta(minutes=2)
    assert link.tick(4, held=True) == ("open", "open")
    assert link.tick(6, held=True) == ("opening", "opening")
    assert link.tick(7, held=True) == ("open", "open")


# ---------------------------------------------------------------------------
# The production tick on a real link
# ---------------------------------------------------------------------------

GEO, LUNAR = "geo-relay-sat-p00s00", "luna-relay-sat-p00s00"
MOON_PAIR = (GEO, LUNAR)
# The lunar relay goes out of this relay's sight 19,272 s into the session.
START_S = 19_270.0
STEP_S = 0.1


@pytest.fixture(scope="module")
def moon_set():
    """Every tick of six seconds around the loss, with the one pair the test follows."""
    cfg, ctx = _shipped_step_context(Path("catalog/nodalarc/sessions/earth-luna-dtn.yaml"))
    ctx = dataclasses.replace(
        ctx,
        assigned_space_pairs=tuple(i for i in ctx.assigned_space_pairs if i.pair == MOON_PAIR),
    )
    epoch = session_epoch_unix(cfg.resolved.time) + START_S
    state, associations, teardowns, windows, contacts = {}, {}, {}, {}, {}
    ticks = []
    for step in range(60):
        result = compute_step(
            ctx,
            epoch,
            step,
            STEP_S,
            0.0,
            state,
            associations,
            teardowns,
            receive_windows=windows,
            long_delay_contacts=contacts,
        )
        associations, teardowns = result.associations, result.pending_teardowns
        snapshot = build_link_state_snapshot(
            result.link_snapshot_source,
            terminal_interface_names=cfg.resolved.terminal_interface_names(),
            handover_modes={},
            mbb_overlap_ticks={},
            sim_time=result.sim_time,
            seq=step + 1,
            interval_s=STEP_S,
        )
        ticks.append((result, snapshot, dict(contacts), dict(windows)))
    return ctx, ticks


def _row(snapshot: LinkStateSnapshot):
    return next((x for x in snapshot.links if (x.node_a, x.node_b) == MOON_PAIR), None)


def test_each_end_of_a_real_moon_link_hears_until_the_last_signal_arrives(moon_set):
    ctx, ticks = moon_set
    endpoints = satellite_endpoints(
        satellites=ctx.satellites,
        addressing=ctx.addressing,
        propagator_id=ctx.propagator_id,
        body_frames=ctx.body_frames,
    )
    at = np.array([result.sim_time.timestamp() for result, *_ in ticks])

    def clear(function, sender: str, receiver: str) -> np.ndarray:
        signals = function(
            ctx.physics,
            ctx.body_frames,
            [endpoints[sender]] * len(at),
            [endpoints[receiver]] * len(at),
            at,
        )
        return ~signals.occluded.any(axis=1)

    rows = [_row(snapshot) for _result, snapshot, *_ in ticks]
    hears = {
        LUNAR: [bool(row) and row.signal_a_to_b in ("open", "draining") for row in rows],
        GEO: [bool(row) and row.signal_b_to_a in ("open", "draining") for row in rows],
    }
    assert hears[LUNAR] == clear(signals_received_at, GEO, LUNAR).tolist()
    assert hears[GEO] == clear(signals_received_at, LUNAR, GEO).tolist()
    last = {node: at[heard.index(False) - 1] for node, heard in hears.items()}
    # The lunar relay goes deaf first; the geostationary one about a light time later.
    assert 1.2 < last[GEO] - last[LUNAR] < 1.5

    # The pair holds its terminals while a signal sent now still gets through one way.
    either = clear(signals_sent_at, GEO, LUNAR) | clear(signals_sent_at, LUNAR, GEO)
    held = [MOON_PAIR in result.associations for result, *_ in ticks]
    assert held == either.tolist()


def test_the_snapshot_and_the_events_tell_each_directions_change(moon_set):
    _ctx, ticks = moon_set
    told = []
    for result, snapshot, *_ in ticks:
        for item in result.events:
            if item.event_type == "VisibilityEvent" and item.data.node_b == LUNAR:
                told.append((item.data.signal_a_to_b, item.data.signal_b_to_a))
        # What was built is what a reader of the wire gets.
        wire = snapshot.model_dump_json()
        assert LinkStateSnapshot.model_validate_json(wire).model_dump_json() == wire
    assert told == [
        ("open", "open"),
        ("draining", "open"),
        ("closed", "open"),
        ("closed", "draining"),
        ("closed", "closed"),
    ]
    released = next(
        _row(snapshot)
        for result, snapshot, *_ in ticks
        if MOON_PAIR not in result.associations and _row(snapshot)
    )
    # The released link carries nothing new. Only the end that still hears names its interface.
    assert released.carrier == CarrierState.DOWN
    assert released.interface_a and not released.interface_b


def test_a_restart_in_the_middle_keeps_what_is_on_its_way(moon_set):
    _ctx, ticks = moon_set
    draining = next(
        (contacts, windows)
        for result, _snapshot, contacts, windows in ticks
        if MOON_PAIR in contacts and MOON_PAIR not in result.associations
    )
    contacts, windows = draining
    anchor = build_replay_anchor(
        epoch_id=0,
        step=1,
        link_state={},
        associations={},
        teardowns={},
        receive_windows=windows,
        long_delay_contacts=contacts,
        written_at=0.0,
    )
    restored = replay_state_from_anchor(type(anchor).model_validate_json(anchor.model_dump_json()))
    assert restored[-1] == contacts
    assert restored[-2] == windows


def test_a_ground_link_over_the_bound_follows_the_same_rule():
    """The platform's bound is a setting. Under 0.1 s the links from the ground to geostationary
    satellites are long-delay, and each direction is judged on its own there too."""
    shipped = get_platform_config()
    init_platform_config(shipped.model_copy(update={"long_delay_bound_s": 0.1}))
    try:
        cfg, ctx = _shipped_step_context(Path("catalog/nodalarc/sessions/earth-geo-tdrs.yaml"))
    finally:
        init_platform_config(shipped)
    ground = {(min(pair), max(pair)) for pair in ctx.long_delay_ground_pairs}
    assert ground
    contacts: LongDelayContacts = {}
    result = compute_step(
        ctx,
        session_epoch_unix(cfg.resolved.time),
        0,
        1.0,
        0.0,
        {},
        receive_windows={},
        long_delay_contacts=contacts,
    )
    linked = ground & set(result.associations)
    assert linked
    # The satellites stand still over the ground, so every linked pair hears both ways at once.
    assert {contacts[pair].signals for pair in linked} == {("open", "open")}
    rows = {(x.node_a, x.node_b): x for x in _snapshot_of(cfg, result).links}
    assert all(rows[pair].signal_a_to_b == "open" for pair in linked)
    # An ordinary link states no signals.
    assert all(
        row.signal_a_to_b is None
        for pair, row in rows.items()
        if pair not in ctx.long_delay_access_pairs
    )


def _snapshot_of(cfg, result) -> LinkStateSnapshot:
    return build_link_state_snapshot(
        result.link_snapshot_source,
        terminal_interface_names=cfg.resolved.terminal_interface_names(),
        handover_modes={},
        mbb_overlap_ticks={},
        sim_time=result.sim_time,
        seq=1,
        interval_s=1.0,
    )
