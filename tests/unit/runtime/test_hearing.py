# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What each end of a link hears, and when.

A link is two signals. An end hears now what the far end sent one light time ago. The far end
sends while its router has the interface on and the link carries that direction.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from nodalarc.models.link_interfaces import LinkInterfaceState, NodeLinkInterfaces
from scheduler.hearing import (
    ALWAYS,
    NEVER_SENT,
    SENDING_ALWAYS,
    LinkHearing,
    RouterInterfaces,
    end_hears,
    heard,
    next_change_at,
)

MOON_S = 1.28
WALL = datetime(2027, 2, 19, 12, 0, tzinfo=UTC)
LONG_AGO = WALL - timedelta(hours=1)


def _record(node_id: str, *, since: datetime = WALL, **interfaces: bool) -> NodeLinkInterfaces:
    return NodeLinkInterfaces(
        session_id="run",
        wiring_generation="gen",
        node_id=node_id,
        hostname="server-a",
        interfaces={
            name: LinkInterfaceState(admin_up=up, since=since) for name, up in interfaces.items()
        },
    )


def _hears(routers: RouterInterfaces, sent, *, now: float, light_time_s: float = MOON_S):
    return end_hears(
        sender_interface=routers.changes("relay", "isl0"),
        sent=sent,
        light_time_s=light_time_s,
        now=now,
    )


def test_an_interface_shut_for_a_second_is_lost_for_a_second_one_light_time_later() -> None:
    routers = RouterInterfaces(remember_s=MOON_S)
    routers.note(_record("relay", isl0=True), now=0.0, now_wall=WALL)
    routers.note(_record("relay", isl0=False), now=100.0, now_wall=WALL)
    routers.note(_record("relay", isl0=True), now=101.0, now_wall=WALL)

    heard_at = {t: _hears(routers, SENDING_ALWAYS, now=t) for t in (100.0, 101.27, 101.28, 102.27)}
    assert heard_at == {100.0: True, 101.27: True, 101.28: False, 102.27: False}
    assert _hears(routers, SENDING_ALWAYS, now=102.28) is True


def test_every_change_still_on_its_way_is_waited_for_in_turn() -> None:
    routers = RouterInterfaces(remember_s=MOON_S)
    routers.note(_record("relay", isl0=True), now=0.0, now_wall=WALL)
    for at, up in ((100.0, False), (100.2, True), (100.4, False)):
        routers.note(_record("relay", isl0=up), now=at, now_wall=WALL)
    arrivals = []
    now = 100.5
    while (
        now := next_change_at(
            sender_interface=routers.changes("relay", "isl0"),
            sent=SENDING_ALWAYS,
            light_time_s=MOON_S,
            now=now,
        )
    ) is not None:
        arrivals.append((round(now, 6), _hears(routers, SENDING_ALWAYS, now=now)))
    assert arrivals == [(101.28, False), (101.48, True), (101.68, False)]


def test_a_new_link_is_heard_one_light_time_after_it_is_sent() -> None:
    routers = RouterInterfaces(remember_s=MOON_S)
    routers.note(_record("relay", isl0=True), now=0.0, now_wall=WALL)
    opening = LinkHearing(sent=(NEVER_SENT, NEVER_SENT), carrier=(False, False))
    assert _hears(routers, opening.sent[0], now=50.0) is False
    opening.note(0, sending=True, at=50.0)
    assert _hears(routers, opening.sent[0], now=51.27) is False
    assert _hears(routers, opening.sent[0], now=51.28) is True
    assert opening.sending == (True, False), "the other direction was not opened"


def test_a_link_whose_signals_were_on_their_way_already_is_heard_at_once() -> None:
    """The first moment of a session or of a seek, with routers that have been on for a while."""
    routers = RouterInterfaces(remember_s=MOON_S)
    routers.note(_record("relay", since=LONG_AGO, isl0=True), now=0.0, now_wall=WALL)
    assert _hears(routers, SENDING_ALWAYS, now=0.0) is True


def test_an_interface_that_is_shut_is_not_heard_however_long_the_link_has_been_open() -> None:
    routers = RouterInterfaces(remember_s=MOON_S)
    routers.note(_record("relay", since=LONG_AGO, isl0=False), now=0.0, now_wall=WALL)
    assert _hears(routers, SENDING_ALWAYS, now=0.0) is False


def test_an_interface_nobody_has_reported_leaves_the_far_end_unknown_not_deaf() -> None:
    """A restarted Scheduler must not take carrier from links that work because it has not read
    the routers' states yet. A link that carries nothing is deaf whatever the router does."""
    routers = RouterInterfaces(remember_s=MOON_S)
    assert _hears(routers, SENDING_ALWAYS, now=0.0) is None
    assert _hears(routers, NEVER_SENT, now=0.0) is False


def test_below_the_long_delay_bound_the_far_end_notices_at_once() -> None:
    routers = RouterInterfaces(remember_s=0.0)
    routers.note(_record("relay", isl0=True), now=0.0, now_wall=WALL)
    routers.note(_record("relay", isl0=False), now=100.0, now_wall=WALL)
    assert _hears(routers, SENDING_ALWAYS, now=100.0, light_time_s=0.0) is False
    assert (
        next_change_at(
            sender_interface=routers.changes("relay", "isl0"),
            sent=SENDING_ALWAYS,
            light_time_s=0.0,
            now=100.0,
        )
        is None
    )


def test_a_restarted_scheduler_places_a_recent_shutdown_in_time() -> None:
    """The first record a Scheduler reads says how long ago each interface changed. The far end
    of an interface shut 0.3 s ago hears it for another light time less 0.3 s. Until the change
    arrives nothing says what came before it, so the end keeps what it has."""
    routers = RouterInterfaces(remember_s=MOON_S)
    routers.note(
        _record("relay", isl0=False, since=WALL),
        now=1000.0,
        now_wall=WALL + timedelta(seconds=0.3),
    )
    assert _hears(routers, SENDING_ALWAYS, now=1000.0) is None
    assert _hears(routers, SENDING_ALWAYS, now=1000.97) is None
    assert _hears(routers, SENDING_ALWAYS, now=1000.99) is False


def test_a_change_the_scheduler_hears_of_is_timed_by_its_own_clock() -> None:
    """Another server's clock may be off. Only the first record of an interface is placed by it."""
    routers = RouterInterfaces(remember_s=MOON_S)
    routers.note(_record("relay", isl0=True), now=0.0, now_wall=WALL)
    changed = routers.note(
        _record("relay", isl0=False, since=WALL - timedelta(hours=1)), now=100.0, now_wall=WALL
    )
    assert changed == {("relay", "isl0")}
    assert routers.changes("relay", "isl0")[-1] == (100.0, False)


def test_a_record_that_says_nothing_new_changes_nothing() -> None:
    routers = RouterInterfaces(remember_s=MOON_S)
    routers.note(_record("relay", isl0=True, isl1=False), now=0.0, now_wall=WALL)
    assert routers.note(_record("relay", isl0=True, isl1=True), now=5.0, now_wall=WALL) == {
        ("relay", "isl1")
    }
    assert routers.changes("relay", "isl0") == ((0.0, True),)


def test_only_changes_some_far_end_may_not_have_heard_are_kept() -> None:
    routers = RouterInterfaces(remember_s=MOON_S)
    up = True
    for second in range(500):
        routers.note(_record("relay", isl0=up), now=float(second), now_wall=WALL)
        up = not up
    kept = routers.changes("relay", "isl0")
    assert len(kept) <= 4
    # Reading back one light time still finds the state that was true then.
    assert heard(kept, light_time_s=MOON_S, now=499.0) is ((497 % 2) == 0)
    assert kept[0][0] != ALWAYS
