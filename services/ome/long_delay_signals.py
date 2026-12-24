# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The two signals of a long-delay link, each on its own.

A link is two signals, one each way. What a node hears now left the other node one light time ago,
so the two ends of a long link learn of a change at different times. When a node moves out of
sight, it goes deaf at once, and its peer keeps hearing it until the last light it sent arrives.
Rejected alternative: one open or closed state for the link, which ended both signals when either
one failed and took the far end's signal away a whole light time early.

For each tick and each direction two questions are asked, with the same terminal and geometry
checks:

- Sent now: does a signal that leaves the transmitter at the tick reach the receiver? The
  transmitter is checked at the tick and the receiver at the arrival.
- Heard now: is the signal that arrives at the receiver at the tick good? The receiver is checked
  at the tick and the transmitter at the moment the signal left.

Geometry answers both without history. Whether the transmitter was pointing at the receiver when
the signal left does need history, so each pair carries the spans of time it held its terminals.
A receiver that has turned its terminal to another peer hears nothing of the old one.

Only links whose delay can exceed the platform's long-delay bound are treated this way. On every
other link the light time is not worth telling apart and both ends change together.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import NamedTuple

from nodalarc.models.link_state import SignalState

from ome.types import LongDelayContact, LongDelayContacts, ReceiveWindows, Span

type Pair = tuple[str, str]

# Both directions of a pair that has no contact.
NO_SIGNALS: tuple[SignalState, SignalState] = ("closed", "closed")


class DirectionSignal(NamedTuple):
    """One direction of a pair at a tick, from geometry alone: whether a signal sent now gets
    through, whether the signal arriving now is good, and how long ago that one was sent."""

    sent_now: bool
    heard_now: bool
    heard_light_time_s: float


class PairSignal(NamedTuple):
    """Both directions of a pair at a tick, in node-pair order."""

    a_to_b: DirectionSignal
    b_to_a: DirectionSignal


def keeps_link(signal: PairSignal) -> bool:
    """Whether a link that is held stays held: one working direction is enough. Starting a link
    needs both."""
    return signal.a_to_b.sent_now or signal.b_to_a.sent_now


def _was_linked(contact: LongDelayContact, at_unix: float) -> bool:
    """Whether the pair held its terminals at an instant."""
    return any(
        (start is None or start <= at_unix) and (end is None or at_unix < end)
        for start, end in contact.linked
    )


def _state(*, sending: bool, hearing: bool) -> SignalState:
    if sending:
        return "open" if hearing else "opening"
    return "draining" if hearing else "closed"


def advance_long_delay_contacts(
    contacts: LongDelayContacts,
    *,
    signals: Mapping[Pair, PairSignal],
    associations: Mapping[Pair, tuple[int, int]],
    receive_windows: ReceiveWindows,
    sim_time: datetime,
    first_tick: bool,
) -> None:
    """Bring every long-delay pair's contact to this tick, in place.

    A pair that takes its terminals opens a contact at the tick. On the first tick of a session or
    of a seek the pair is taken to have held them all along, so its signals are already on their
    way and an end hears its peer at once where the geometry allows it. A pair that gave its
    terminals up keeps a record until neither end hears the other.

    A node hears its peer while its terminal points at the peer (it holds the link, or the terminal
    is still receiving from the released peer), the arriving signal is good, and the pair held its
    terminals when the signal left.
    """
    now = sim_time.timestamp()
    receiving = {(node_id, window.old_pair) for (node_id, _i), window in receive_windows.items()}
    for pair, signal in signals.items():
        held = pair in associations
        contact = contacts.get(pair)
        if contact is None and not held:
            continue
        opened_at = contact.opened_at if contact is not None else None
        linked: tuple[Span, ...] = contact.linked if contact is not None else ()
        if held and opened_at is None:
            opened_at = sim_time
            linked = (*linked, (None if first_tick else now, None))
        elif not held and opened_at is not None:
            opened_at = None
            *earlier, (start, _still_held) = linked
            linked = (*earlier, (start, now))
        contact = LongDelayContact(opened_at, linked, NO_SIGNALS)

        def hears(node_id: str, arriving: DirectionSignal, contact=contact, pair=pair, held=held):
            return (
                (held or (node_id, pair) in receiving)
                and arriving.heard_now
                and _was_linked(contact, now - arriving.heard_light_time_s)
            )

        states = (
            _state(sending=held and signal.a_to_b.sent_now, hearing=hears(pair[1], signal.a_to_b)),
            _state(sending=held and signal.b_to_a.sent_now, hearing=hears(pair[0], signal.b_to_a)),
        )
        if not held and states == NO_SIGNALS:
            contacts.pop(pair, None)
            continue
        # A span that ended longer ago than both light times is heard by neither end.
        oldest = now - max(signal.a_to_b.heard_light_time_s, signal.b_to_a.heard_light_time_s)
        contacts[pair] = contact._replace(
            linked=tuple(span for span in contact.linked if span[1] is None or span[1] > oldest),
            signals=states,
        )


def close_deaf_windows(
    receive_windows: ReceiveWindows, contacts: LongDelayContacts, pairs: frozenset[Pair]
) -> None:
    """Free each terminal that points at a released long-delay peer it no longer hears, in place.
    The allocator bounds such a window by the light time from the release, and the peer's signal
    can fail sooner: the node that moved out of sight hears nothing from that moment on."""
    for key, window in list(receive_windows.items()):
        pair = window.old_pair
        if pair not in pairs:
            continue
        contact = contacts.get(pair)
        toward_node = 1 if key[0] == pair[0] else 0
        if contact is None or contact.signals[toward_node] not in ("open", "draining"):
            del receive_windows[key]
