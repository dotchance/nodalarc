# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The order of a long-delay contact's commands: open, stop admission, close each end.

A long-delay link (a fixed link the resolver classes long-delay) drains at the end of its
contact. Both transmitters stop admitting at once (STOP_ADMISSION), and every packet already
emitted keeps travelling. Each end then closes on its own (CLOSE), when the last packet sent
toward it has arrived: the proven stop plus the light time of the direction it receives. The
Scheduler keeps the contact in its actual link record from the stop until the last end closes,
and records the teardown only then.

The close time is a time on the Scheduler's monotonic clock. Rejected alternative: closing when
OME's sim time passes the end of the contact plus the light time. netem releases each packet at
its enqueue time plus the delay, on the kernel's monotonic clock, and a delay change does not
retime packets already queued; at 100 times speed a 1,200 s drain spans 12 s of wall time, so a
sim-time close would destroy packets still in flight. OME's predicted reception window and the
kernel queue's drain are different facts.

The light time, not the commanded netem delay, sets the close. On a link between servers the
commanded delay is the light time less the measured substrate latency, and a close after the
netem delay alone would cut the last packets by that latency.

A seek or a scenario command ends a contact at once: its ends close without waiting, and the
packets still in flight are discarded and counted with that cause.

A restarted Scheduler recovers a drain it did not start (``recover_drain``). It does not know
the delays its predecessor commanded, and a delay change never retimes packets already queued,
so each end closes after the longest one-way delay the resolver bounded for the link, counted
from the proof that both transmitters stopped. Rejected alternative: counting from the
restart, which can precede that proof and close a queue while packets are still due.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from scheduler.desired_state import ActiveLinkInfo, Drain, DrainingEnd
from scheduler.hearing import LinkHearing

LinkPair = tuple[str, str]
ForcedCause = Literal["seek", "scenario"]


@dataclass(frozen=True)
class LongDelayPlan:
    """What one reconcile does to the long-delay contacts.

    ``forced``: contacts that end at once, with the cause; every end still open or draining
    closes now. ``stop``: open contacts that ended; both transmitters stop admitting.
    ``open``: desired contacts to open, including one that reopens a draining or renamed
    contact on the same pair. ``relocate``: pairs whose new contact uses other terminals than
    the contact they hold (a ground pair OME gave other terminals): the held contact keeps
    draining on its own terminals as its own record, stopping first if it is open, and the new
    contact opens beside it. ``latency``: open contacts whose delays changed.
    ``halt``: the ends of open contacts that stop sending while their far end still sends, by
    pair, and ``resume`` those that send again. A node that moves out of sight ends the two
    directions one light time apart.
    """

    forced: Mapping[LinkPair, ForcedCause]
    stop: frozenset[LinkPair]
    open: frozenset[LinkPair]
    latency: frozenset[LinkPair]
    halt: Mapping[LinkPair, frozenset[str]]
    resume: Mapping[LinkPair, frozenset[str]]
    relocate: frozenset[LinkPair] = frozenset()

    @property
    def empty(self) -> bool:
        return not (
            self.forced
            or self.stop
            or self.open
            or self.latency
            or self.halt
            or self.resume
            or self.relocate
        )


def plan_long_delay_contacts(
    actual: Mapping[LinkPair, ActiveLinkInfo],
    desired: Mapping[LinkPair, ActiveLinkInfo],
    *,
    epoch_id: int,
    down_reasons: Mapping[LinkPair, str],
    latency_tolerance_ms: float = 1e-9,
) -> LongDelayPlan:
    """Plan the long-delay contacts of one reconcile. ``actual`` and ``desired`` hold the
    long-delay pairs only; every entry carries a contact."""
    forced: dict[LinkPair, ForcedCause] = {}
    stop: set[LinkPair] = set()
    opening: set[LinkPair] = set()
    latency: set[LinkPair] = set()
    halt: dict[LinkPair, frozenset[str]] = {}
    resume: dict[LinkPair, frozenset[str]] = {}
    relocate: set[LinkPair] = set()
    for pair in sorted(set(actual) | set(desired)):
        held = actual.get(pair)
        wanted = desired.get(pair)
        for info in (held, wanted):
            if info is not None and info.contact is None:
                raise ValueError(f"long-delay link {pair} has no contact in the link record")
        if held is not None and held.contact.epoch_id < epoch_id:  # type: ignore[union-attr]
            # A seek ended every contact of the old epoch, draining ones included.
            forced[pair] = "seek"
            if wanted is not None:
                opening.add(pair)
            continue
        if wanted is None:
            if held is None:
                continue
            if pair in down_reasons:
                forced[pair] = "scenario"
            elif held.drain is None:
                stop.add(pair)
            continue
        if (
            held is not None
            and held.contact != wanted.contact
            and terminals(held) != terminals(wanted)
        ):
            relocate.add(pair)
            if held.drain is None:
                stop.add(pair)
            opening.add(pair)
        elif held is None or held.drain is not None or held.contact != wanted.contact:
            opening.add(pair)
        else:
            stopping, resuming = changed_senders(pair, held, wanted)
            if stopping:
                halt[pair] = stopping
            if resuming:
                resume[pair] = resuming
            if retimed(held, wanted, tolerance_ms=latency_tolerance_ms):
                latency.add(pair)
    return LongDelayPlan(
        forced=forced,
        stop=frozenset(stop),
        open=frozenset(opening),
        latency=frozenset(latency),
        halt=halt,
        resume=resume,
        relocate=frozenset(relocate),
    )


def changed_senders(
    pair: LinkPair, held: ActiveLinkInfo, wanted: ActiveLinkInfo
) -> tuple[frozenset[str], frozenset[str]]:
    """The ends of an open contact OME says no longer send, and those that send again."""
    now = recorded_hearing(pair, held).sending
    return (
        frozenset(pair[end] for end in (0, 1) if now[end] and not wanted.sending[end]),
        frozenset(pair[end] for end in (0, 1) if wanted.sending[end] and not now[end]),
    )


def recorded_hearing(pair: LinkPair, info: ActiveLinkInfo) -> LinkHearing:
    """Since when each direction of an actual link is sent, and the carrier each end has."""
    if info.hearing is None:
        raise ValueError(f"the record of link {pair} does not say since when it is sent")
    return info.hearing


def retimed(held: ActiveLinkInfo, wanted: ActiveLinkInfo, *, tolerance_ms: float) -> bool:
    """Whether OME's geometry for a link differs from what its record holds."""
    return (
        abs(held.latency_a_to_b_ms - wanted.latency_a_to_b_ms) > tolerance_ms
        or abs(held.latency_b_to_a_ms - wanted.latency_b_to_a_ms) > tolerance_ms
        or held.range_km != wanted.range_km
    )


def terminals(info: ActiveLinkInfo) -> tuple[str, str]:
    """The interfaces a link record's contact uses, in pair order."""
    return (info.interface_a, info.interface_b)


def end_terminals(pair: LinkPair, info: ActiveLinkInfo) -> dict[str, str]:
    """Each end's interface, by node id."""
    return {pair[0]: info.interface_a, pair[1]: info.interface_b}


def draining_terminals(pair: LinkPair, info: ActiveLinkInfo) -> set[tuple[str, str]]:
    """The (node id, interface) of every end of a record that still drains."""
    if info.drain is None:
        return set()
    return {(end.node_id, end.interface) for end in info.drain.ends}


def ends_on(pair: LinkPair, info: ActiveLinkInfo, wanted: set[tuple[str, str]]) -> frozenset[str]:
    """The draining ends of a record on any of the ``wanted`` terminals, by node id."""
    if info.drain is None:
        return frozenset()
    return frozenset(
        end.node_id for end in info.drain.ends if (end.node_id, end.interface) in wanted
    )


def start_drain(
    pair: LinkPair,
    info: ActiveLinkInfo,
    *,
    now_mono: float,
    now_wall: datetime,
    reason: str,
) -> Drain:
    """The drain of a contact neither of whose ends sends any more. Each end closes one light
    time after its peer's proven stop, which the record's ``hearing`` holds. The two stops can lie
    apart: when a node moves out of sight, one direction ends a light time before the other."""
    sent = recorded_hearing(pair, info).sent
    ends = []
    for end, interface in enumerate(terminals(info)):
        sender = 1 - end
        stopped_mono, still_sending = sent[sender][-1]
        if still_sending:
            raise ValueError(f"{pair[sender]} still sends into {pair}; its contact cannot drain")
        close_due = stopped_mono + info.light_time_s(sender)
        ends.append(
            DrainingEnd(
                node_id=pair[end],
                interface=interface,
                close_due=close_due,
                receives_until=now_wall + timedelta(seconds=close_due - now_mono),
                contact_id=info.end_contact_id(pair[end]),
            )
        )
    return Drain(stopped_at=now_wall, reason=reason, ends=tuple(ends))


# The LinkDown reason of a contact a restarted Scheduler found and drained.
RECOVERED_REASON = "scheduler_restart"


def recover_drain(
    pair: LinkPair,
    info: ActiveLinkInfo,
    *,
    carried: Mapping[str, str],
    stopped_mono: float,
    stopped_wall: datetime,
    longest_delay_s: float,
) -> Drain:
    """The drain of a contact a restarted Scheduler found, once every end in ``carried`` (node
    id -> the contact its kernel carries) proved admission stopped at ``stopped_mono``. Each
    end closes after ``longest_delay_s``, the resolver's bound on the link's one-way delay,
    which covers a packet queued under any delay the earlier Scheduler commanded."""
    interfaces = {pair[0]: info.interface_a, pair[1]: info.interface_b}
    if not carried or not set(carried) <= set(pair):
        raise ValueError(
            f"a recovered drain of {pair} needs ends of the pair, got {sorted(carried)}"
        )
    ends = tuple(
        DrainingEnd(
            node_id=node_id,
            interface=interfaces[node_id],
            close_due=stopped_mono + longest_delay_s,
            receives_until=stopped_wall + timedelta(seconds=longest_delay_s),
            contact_id=carried[node_id],
        )
        for node_id in pair
        if node_id in carried
    )
    return Drain(stopped_at=stopped_wall, reason=RECOVERED_REASON, ends=ends)


def due_ends(
    actual: Mapping[LinkPair, ActiveLinkInfo], *, now_mono: float
) -> dict[LinkPair, frozenset[str]]:
    """The draining ends whose last packet has arrived by ``now_mono``, by pair."""
    due: dict[LinkPair, frozenset[str]] = {}
    for pair, info in sorted(actual.items()):
        if info.drain is None:
            continue
        ready = frozenset(end.node_id for end in info.drain.ends if end.close_due <= now_mono)
        if ready:
            due[pair] = ready
    return due


def next_close_due(actual: Mapping[LinkPair, ActiveLinkInfo]) -> float | None:
    """The earliest close of any draining end, on the Scheduler's monotonic clock."""
    return min(
        (end.close_due for info in actual.values() if info.drain for end in info.drain.ends),
        default=None,
    )


def remaining_ends(pair: LinkPair, info: ActiveLinkInfo) -> frozenset[str]:
    """The ends of a contact not yet closed: both while open, the draining ones while draining."""
    if info.drain is None:
        return frozenset(pair)
    return frozenset(end.node_id for end in info.drain.ends)
