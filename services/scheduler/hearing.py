# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Who hears whom, and from when: the carrier of each end of each link.

A link is two signals, one each way, and the medium between two routers is NodalArc's. What an
end hears now left the far end one light time ago. So an end has carrier now when the far end was
sending into the link one light time ago, and the two ends of a long link learn of a change at
different times.

A far end sends when both hold: its router has the interface on, and the link carries that
direction (OME says so, and the Node Agent opened it). Both are kept here as lists of changes with
the time of each, and ``heard`` reads them one light time back. Shutting an interface for a second
takes the far end's carrier for a second, one light time later. Rejected alternative: one timer
per change, started when the change is seen. Two changes within one light time then need two
timers in order, and a light time that changes in between leaves them wrong.

Below the platform's long-delay bound the light time counts as zero: both ends change together.

Times are the Scheduler's monotonic clock, as the drain of a contact uses it
(``scheduler.contact_drain``): packets in flight wait in the kernel on real time, whatever speed
the session's time runs at.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from nodalarc.models.link_interfaces import NodeLinkInterfaces

# One change: when the sender started or stopped sending, and which.
type Change = tuple[float, bool]

# Before any time the Scheduler can name.
ALWAYS = float("-inf")
SENDING_ALWAYS: tuple[Change, ...] = ((ALWAYS, True),)
NEVER_SENT: tuple[Change, ...] = ((ALWAYS, False),)


def heard(changes: Sequence[Change], *, light_time_s: float, now: float) -> bool | None:
    """What has arrived by ``now`` of a sender's changes: whether it was sending one light time
    ago. None when its state then is not known."""
    state: bool | None = None
    for at, sending in changes:
        if at + light_time_s > now:
            break
        state = sending
    return state


def next_arrival(changes: Iterable[Change], *, light_time_s: float, now: float) -> float | None:
    """When the next change still on its way arrives; None when none is."""
    return next((at + light_time_s for at, _ in changes if at + light_time_s > now), None)


class RouterInterfaces:
    """When each router turned each of its link interfaces on and off, as the Node Agents read it
    from the kernel. ``remember_s`` is the longest light time of any link of the session: a change
    older than that has arrived everywhere."""

    def __init__(self, *, remember_s: float) -> None:
        self._remember_s = remember_s
        self._changes: dict[tuple[str, str], tuple[Change, ...]] = {}

    def changes(self, node_id: str, interface: str) -> tuple[Change, ...]:
        """The interface's changes, oldest first; empty when no Node Agent has reported it."""
        return self._changes.get((node_id, interface), ())

    def note(
        self, state: NodeLinkInterfaces, *, now: float, now_wall: datetime
    ) -> frozenset[tuple[str, str]]:
        """Take one node's record; returns its interfaces that changed.

        A change this Scheduler hears of is timed when it hears of it, so no clock of another
        server enters. The first record of an interface says how long ago it last changed, which
        a restarted Scheduler needs: a change may still be on its way to the far end."""
        changed = set()
        for name, interface in state.interfaces.items():
            key = (state.node_id, name)
            known = self._changes.get(key)
            if known is None:
                age_s = max(0.0, (now_wall - interface.since).total_seconds())
                self._changes[key] = ((now - age_s, interface.admin_up),)
            elif known[-1][1] != interface.admin_up:
                self._changes[key] = self._still_travelling(known, now) + (
                    (now, interface.admin_up),
                )
            else:
                continue
            changed.add(key)
        return frozenset(changed)

    def _still_travelling(self, changes: tuple[Change, ...], now: float) -> tuple[Change, ...]:
        """The changes some link's far end may not have heard yet, and the one before them."""
        first = 0
        for index, (at, _sending) in enumerate(changes):
            if at + self._remember_s <= now:
                first = index
        return changes[first:]


@dataclass(slots=True)
class LinkHearing:
    """An open link's two directions, in the pair's order.

    ``sent[0]`` is when the link carried node_a's sending, which node_b hears; ``sent[1]`` is
    node_b's. ``carrier`` is what the kernel was last proven to give (node_a, node_b)."""

    sent: tuple[tuple[Change, ...], tuple[Change, ...]]
    carrier: tuple[bool, bool]

    @property
    def sending(self) -> tuple[bool, bool]:
        """Whether the link carries what node_a sends, and what node_b sends, now."""
        return (self.sent[0][-1][1], self.sent[1][-1][1])

    def note(self, direction: int, *, sending: bool, at: float) -> None:
        """The link starts or stops carrying one direction."""
        if self.sent[direction][-1][1] == sending:
            return
        changed = (*self.sent[direction], (at, sending))
        self.sent = (changed, self.sent[1]) if direction == 0 else (self.sent[0], changed)


def end_hears(
    *,
    sender_interface: Sequence[Change],
    sent: Sequence[Change],
    light_time_s: float,
    now: float,
) -> bool | None:
    """Whether an end hears the far end: the far router's interface was on one light time ago
    (``sender_interface``), and the link carried what it sent (``sent``). None when neither says
    no and the interface's state then is not known."""
    states = [
        heard(changes, light_time_s=light_time_s, now=now) for changes in (sender_interface, sent)
    ]
    if False in states:
        return False
    return None if None in states else True


def next_change_at(
    *,
    sender_interface: Sequence[Change],
    sent: Sequence[Change],
    light_time_s: float,
    now: float,
) -> float | None:
    """When what an end hears may next change by itself: the next change on its way arrives."""
    return min(
        (
            at
            for changes in (sender_interface, sent)
            if (at := next_arrival(changes, light_time_s=light_time_s, now=now)) is not None
        ),
        default=None,
    )
