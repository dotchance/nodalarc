# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Links come and go as the sky moves, and NodalArc keeps showing the truth afterward.

Change of topology is the normal condition of a session. The test lets the sky move, then asks
the routers and sends the packets again.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from .harness.client import Operator, Terminal
from .harness.cluster import InterfaceChange, interface_changes
from .harness.network import (
    Clock,
    Link,
    Node,
    ReferencePositions,
    ShownNetwork,
    interfaces_with_carrier,
    let_the_sky_move,
    link_interface,
    link_key,
    loopback_of,
    next_change_of_nearest,
    peer_of,
    ping_reply_times_ms,
    recorded_link_events,
    sim_seconds,
    wait_for_handover_overlap,
    watch,
)
from .truths import assert_session_is_truthful, make_before_break_handover_holds_both_links

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1200)]


def test_after_ground_links_change_the_session_still_shows_the_truth(
    operator: Operator, clock: Clock
) -> None:
    changes, started, ended = let_the_sky_move(operator)
    print(f"sky moved from {started} to {ended}: {changes}")
    if not changes:
        pytest.skip(f"no ground link of this session changed between {started} and {ended}")
    assert_session_is_truthful(operator)


# How much later than the light a far end may notice. NodalArc tells its kernel over the cluster's
# network, between other commands to the same server.
FAR_END_LATE_S = 0.25


def _wait_for(
    changes: list[InterfaceChange], happened: Callable[[InterfaceChange], bool]
) -> InterfaceChange:
    deadline = time.monotonic() + 15.0
    while (seen := next(filter(happened, list(changes)), None)) is None:
        assert time.monotonic() < deadline, f"not within 15 s; the kernel said {changes}"
        time.sleep(0.05)
    return seen


def _user_types(
    router: Terminal,
    interface: str,
    command: str,
    near_end: list[InterfaceChange],
    far_end: list[InterfaceChange],
) -> float:
    """Shut an interface or turn it on in its router. Returns how long after it the far end
    lost or got carrier."""
    on = command == "no shutdown"
    router.run(f"configure terminal\ninterface {interface}\n{command}\nend")
    left = _wait_for(near_end, lambda change: change.on is on)
    # Two servers' clocks agree to about a millisecond.
    return _wait_for(far_end, lambda c: c.at > left.at - 0.01 and c.carrier is on).at - left.at


def test_a_shut_interface_stays_shut_and_the_far_end_notices_when_the_light_arrives(
    operator: Operator,
) -> None:
    """A user types `shutdown` in one router, on the longest link of each kind the session shows.
    The far end loses carrier when the last light the near end sent has arrived: at once on a link
    NodalArc treats as short. The interface stays as the user left it. After `no shutdown` the far
    end gets carrier back just as late. Both ends are read from the kernels they run on."""
    shown = watch(operator, 6.0)
    longest: dict[str, Link] = {}
    for link in shown.steady_links().values():
        if all(shown.nodes[node_id]["routing_instances"] for node_id in link_key(link)):
            kind = link["link_type"]
            if link["latency_a_to_b_ms"] >= longest.get(kind, link)["latency_a_to_b_ms"]:
                longest[kind] = link
    if not longest:
        pytest.skip("did not run: the session shows no steady link between two routers")
    wrong: list[str] = []
    for kind, link in sorted(longest.items()):
        near, far = link_key(link)
        at_near, at_far = link_interface(link, near), link_interface(link, far)
        with (
            operator.terminal(near) as router,
            interface_changes(near, at_near) as near_end,
            interface_changes(far, at_far) as far_end,
        ):
            took = {}
            try:
                took["shutdown"] = _user_types(router, at_near, "shutdown", near_end, far_end)
                # Long enough for NodalArc to hear OME twice more about a link it still wants.
                time.sleep(12.0)
                if near_end[-1].on:
                    wrong.append(f"{near} {at_near} did not stay shut: {near_end}")
                now = {link_key(link): link for link in operator.state()["links"]}.get((near, far))
                if now is not None and (
                    now["end_a"]["interface_on"] or now["end_b"]["has_carrier"]
                ):
                    wrong.append(f"{near} is shut and NodalArc shows {now['end_a']} {now['end_b']}")
            finally:
                took["no shutdown"] = _user_types(router, at_near, "no shutdown", near_end, far_end)
        light_s = link["latency_a_to_b_ms"] / 1000 if link["contact_id"] else 0.0
        for command, seconds in took.items():
            found = (
                f"{kind}: `{command}` on {near} {at_near}; {far} {at_far} noticed after "
                f"{seconds * 1000:.0f} ms, and the light takes {light_s * 1000:.0f} ms"
            )
            print(found)
            if not -0.01 <= seconds - light_s <= FAR_END_LATE_S:
                wrong.append(found)
    assert not wrong, "\n".join(wrong)
    assert_session_is_truthful(operator)


def test_a_make_before_break_station_holds_both_links_during_a_handover(
    operator: Operator, clock: Clock
) -> None:
    outcome = make_before_break_handover_holds_both_links(operator)
    if isinstance(outcome, str):
        pytest.skip(f"did not run: {outcome}")
    assert not outcome, "\n".join(outcome)


def test_a_seek_in_the_middle_of_a_handover_leaves_the_session_truthful(
    operator: Operator, clock: Clock
) -> None:
    """The user seeks while a station holds its old link and its successor.

    The handover in progress belongs to the time the session left. After the seek every truth
    holds again: no link of the abandoned handover stays shown or stays in a router.
    """
    overlap = wait_for_handover_overlap(operator)
    if overlap is None:
        pytest.skip("did not run: no make-before-break overlap began in 50 sim minutes")
    ground, old, _successor = overlap
    target = datetime.fromtimestamp(sim_seconds(operator.state()), UTC) + timedelta(minutes=10)
    print(
        f"{ground}: seeking to {target.isoformat()} with "
        f"{old['teardown_remaining_ticks']} ticks of overlap left"
    )

    operator.playback("seek", target_sim_time=target.isoformat())
    operator.watch_state(
        60.0,
        until=lambda messages: (
            "links" in messages[-1][1] and sim_seconds(messages[-1][1]) >= target.timestamp()
        ),
    )
    assert_session_is_truthful(operator)


# Sim seconds the session runs after the seek and before the change of nearest, for the old
# link to come up.
_LEAD_S = 20.0
# The change of nearest is read from the ephemeris to the second. OME decides once a tick, the
# Scheduler applies a tick's decisions when the next tick begins, and the feed is built once
# a second.
_CHANGE_ALLOWANCE_S = 8.0


def _relay_and_its_far_candidates(shown: ShownNetwork) -> tuple[str, list[Node]] | None:
    """A router in orbit whose link to a satellite of another body has its terminals assigned
    per pass, and the routers of the far segment it may link to. It is the only router of its
    own segment: of two, one gets the far satellite nearest to both, and the other the next."""
    nodes = shown.nodes

    def routers_of(segment_id: str) -> list[Node]:
        return [
            node
            for node in nodes.values()
            if node["segment_id"] == segment_id
            and node["node_type"] == "satellite"
            and node["role"] == "router"
        ]

    for link in shown.steady_links().values():
        if link["link_type"] != "inter_body_relay" or link["topology_mode"] != "visible_candidates":
            continue
        for relay in link_key(link):
            candidates = routers_of(nodes[peer_of(link, relay)]["segment_id"])
            own = [node["node_id"] for node in routers_of(nodes[relay]["segment_id"])]
            if own == [relay] and len(candidates) > 1:
                return relay, candidates
    return None


def _links_to(snapshot: dict, relay: str, far: set[str]) -> dict[str, Link]:
    """The relay's active links to the far satellites, by the satellite at the far end."""
    return {
        peer_of(link, relay): link
        for link in snapshot["links"]
        if relay in link_key(link) and peer_of(link, relay) in far
    }


def _wall(event: dict) -> datetime:
    return datetime.fromisoformat(event["wall_time"])


def test_a_relay_hands_over_to_the_nearer_satellite_of_the_other_body(
    operator: Operator, recorded_session: None, clock: Clock
) -> None:
    """A relay's link to another body's satellites moves to the satellite that comes nearer.

    The session's ephemeris states the second at which another far satellite becomes the
    nearest. The session seeks to just before that second. NodalArc then shows the relay
    linked to the satellite that was nearest, and after the change to the nearer one. The
    recorded history states the order in the kernel: the Scheduler records a LinkUp and a
    LinkDown only once the Node Agent has proven it, and the new link's LinkUp comes before
    the old link's LinkDown. Afterward the relay's own router has carrier on the new
    interface alone, and the relay pings a router of the other routing domain across the
    new link.
    """
    shown = watch(operator, 10.0)
    found = _relay_and_its_far_candidates(shown)
    if found is None:
        pytest.skip(
            "did not run: the session shows no segment with one router in orbit linked to "
            "another body's satellites on terminals assigned per pass"
        )
    relay, candidates = found
    far = {node["node_id"] for node in candidates}
    predicted = next_change_of_nearest(
        ReferencePositions(shown),
        shown.nodes[relay],
        candidates,
        sim_seconds(shown.latest) + 60.0,
        within_s=6 * 3600.0,
    )
    if predicted is None:
        pytest.skip(f"did not run: the satellite nearest to {relay} does not change in 6 hours")
    change, old_far, new_far = predicted
    target = datetime.fromtimestamp(change - _LEAD_S, UTC)
    print(
        f"relay handover: {relay}: nearest changes from {old_far} to {new_far} at "
        f"{datetime.fromtimestamp(change, UTC).isoformat()}; seeking to {target.isoformat()}"
    )

    held: list[tuple[float, dict[str, Link]]] = []

    def handed_over(messages: list[tuple[float, dict]]) -> bool:
        snapshot = messages[-1][1]
        if "links" not in snapshot or sim_seconds(snapshot) < target.timestamp():
            return False
        links = _links_to(snapshot, relay, far)
        held.append((sim_seconds(snapshot), links))
        return set(links) == {new_far} or sim_seconds(snapshot) > change + _CHANGE_ALLOWANCE_S

    operator.playback("seek", target_sim_time=target.isoformat())
    operator.watch_state(_LEAD_S + 2 * _CHANGE_ALLOWANCE_S + 60.0, until=handed_over)

    listed_before: tuple[str, ...] | None = None
    for at, links in held:
        listed = tuple(sorted(links))
        if listed != listed_before:
            print(
                f"relay handover: from {datetime.fromtimestamp(at, UTC).isoformat()} "
                f"NodalArc shows {relay} linked to: {', '.join(listed) or 'no far satellite'}"
            )
            listed_before = listed
    assert held, f"the feed showed no snapshot at or after {target.isoformat()}"
    ended, links = held[-1]
    assert set(links) == {new_far}, (
        f"{relay}: the nearest satellite changed from {old_far} to {new_far} at "
        f"{datetime.fromtimestamp(change, UTC).isoformat()}; by "
        f"{datetime.fromtimestamp(ended, UTC).isoformat()} NodalArc shows it linked to "
        f"{sorted(links) or 'no far satellite'}"
    )
    # Before the change the relay was linked to the satellite that was nearest, and NodalArc
    # showed it linked to no third satellite.
    linked = [set(links) for _, links in held if links]
    assert {old_far} in linked, f"{relay}: NodalArc never showed it linked to {old_far}"
    assert all(peers <= {old_far, new_far} for peers in linked), (
        f"{relay}: NodalArc showed it linked to {linked}"
    )
    old = next(links[old_far] for _, links in held if old_far in links)
    new = links[new_far]
    old_interface, new_interface = link_interface(old, relay), link_interface(new, relay)

    # The order in the kernel, from the recorded history. The old link goes down when the last
    # light sent on it has arrived, after NodalArc stopped showing the link.
    deadline = time.monotonic() + 15.0
    while True:
        events = [
            event
            for event in recorded_link_events(operator)
            if relay in (event["node_a"], event["node_b"])
            and datetime.fromisoformat(event["sim_time"]).timestamp() >= target.timestamp()
        ]
        ups = [
            event
            for event in events
            if event["event_type"] == "LinkUp" and new_far in (event["node_a"], event["node_b"])
        ]
        downs = [
            event
            for event in events
            if event["event_type"] == "LinkDown" and old_far in (event["node_a"], event["node_b"])
        ]
        old_link_ended = ups and any(_wall(down) > _wall(ups[0]) for down in downs)
        if old_link_ended or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    for event in sorted(ups + downs, key=_wall):
        print(
            f"relay handover: recorded {event['event_type']} {event['node_a']} "
            f"{event['interface_a']} <-> {event['node_b']} {event['interface_b']} at sim "
            f"{event['sim_time']}, wall {event['wall_time']}, reason {event['reason']}"
        )
    assert ups, f"{relay}: no LinkUp to {new_far} is recorded after {target.isoformat()}"
    assert downs, f"{relay}: no LinkDown from {old_far} is recorded after {target.isoformat()}"
    assert _wall(ups[0]) < _wall(downs[-1]), (
        f"{relay}: the link to {old_far} went down at {downs[-1]['wall_time']}, before the "
        f"link to {new_far} came up at {ups[0]['wall_time']}"
    )

    both = [old_interface, new_interface]
    with operator.terminal(relay) as terminal:
        up = interfaces_with_carrier(terminal, both)
    print(
        f"relay handover: after the handover {old_interface} was to {old_far}, "
        f"{new_interface} is to {new_far}; carrier on {sorted(up)}"
    )
    assert up == {new_interface}, (
        f"{relay}: after the handover {new_interface} to {new_far} has "
        f"{'carrier' if new_interface in up else 'no carrier'} and {old_interface} to "
        f"{old_far} has {'carrier' if old_interface in up else 'no carrier'}"
    )

    # The satellite the relay left is now one hop beyond the new link.
    destination = loopback_of(shown.nodes[old_far])
    round_trip = new["latency_a_to_b_ms"] + new["latency_b_to_a_ms"]
    # The routing protocol comes up on the new link after several light times. Until then the relay
    # has no route once the old link is gone.
    left_at, replies = time.monotonic(), []
    with operator.terminal(relay) as terminal:
        while not replies and time.monotonic() - left_at < 45.0:
            printed = terminal.run(f"ping {destination}", interrupt_after=8.0)
            replies = ping_reply_times_ms(printed)
    print(
        f"relay handover: {relay} ping {old_far} ({destination}), "
        f"{time.monotonic() - left_at:.0f} s after the handover:\n{printed}"
    )
    assert replies, f"{relay}: ping {old_far} ({destination}) across {new_far} gets no reply"
    assert min(replies) >= round_trip, (
        f"{relay}: ping {old_far} answered in {min(replies):.3f} ms; the link to {new_far} "
        f"alone takes {round_trip:.3f} ms there and back"
    )
