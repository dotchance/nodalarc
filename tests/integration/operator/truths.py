# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What must be true of any ready session, whatever was done to reach it.

Each function compares something NodalArc shows with what the emulated network itself does, and
returns the disagreements it found. A scenario (a switch, a seek, a repair) ends by calling
`assert_session_is_truthful`; the same checks then guard every way of reaching a running session.
"""

from __future__ import annotations

import ipaddress
import math
import re
import time
import uuid
from datetime import datetime
from typing import Any

import numpy as np
import yaml

from .harness.client import Operator
from .harness.network import (
    Link,
    Node,
    ReferencePositions,
    ShownNetwork,
    link_interface,
    link_key,
    loopback_of,
    next_interfaces,
    peer_of,
    ping_reply_times_ms,
    position_km,
    read_clock,
    router_neighbors,
    routing_on,
    sim_seconds,
    wait_for_handover_overlap,
    watch,
)
from .harness.workloads import (
    BundleFileEndpoint,
    DtnEndpoint,
    HdtnLink,
    HdtnNode,
    QuicClient,
    expect_a_bundle,
    find_hdtn_nodes,
    find_workloads,
    hdtn_links_up,
    received_files,
    run_in_shell,
    send_a_bundle,
    send_a_file,
)

# The light-time acceptance: each direction within 1 microsecond.
LIGHT_TIME_ALLOWANCE_MS = 1e-3
# A reply is late by the time FRR and the kernel spend on it, and the delay NodalArc applies
# follows the moving range in steps. The fastest of several replies is compared, with this margin.
RANGE_ALLOWANCE_KM = 0.05
SPEED_ALLOWANCE_KM_S = 0.05
PROCESSING_ALLOWANCE_MS = 0.5
MOVING_RANGE_ALLOWANCE = 0.03
# No load makes a reply early. The delay applied is at most one step behind the range, and in the
# five seconds between two steps no satellite changes a round trip by more than this (8 km/s).
EARLY_ALLOWANCE_MS = 0.3


def clock_runs_at_the_reported_speed(operator: Operator) -> list[str]:
    clock = read_clock(operator)
    if clock.paused:
        return (
            [] if clock.sim_per_wall is None else ["the session reports paused and sim time moved"]
        )
    if clock.sim_per_wall is None:
        return ["the session reports playing and sim time did not move"]
    print(
        f"clock: {clock.sim_per_wall:.3f} sim seconds per wall second; "
        f"reported speed {clock.reported_speed}; a step every {clock.wall_seconds_per_step:.1f} s"
    )
    if abs(clock.sim_per_wall - clock.reported_speed) > 0.15 * clock.reported_speed:
        return [
            f"the clock runs at {clock.sim_per_wall:.2f}x and NodalArc reports {clock.reported_speed}x"
        ]
    return []


def links_shown_are_the_routers_neighbors(operator: Operator, shown: ShownNetwork) -> list[str]:
    """On each router of a ground link: every link shown is a neighbor, and no neighbor is unshown."""
    routers = sorted(
        {
            name
            for ground, satellite, _ in shown.routed_ground_links()
            for name in (ground, satellite)
        }
    )
    if not routers:
        return ["the session shows no steady ground link that both ends route over"]
    reported = {}
    names = shown.node_by_address()
    for router in routers:
        with operator.terminal(router) as terminal:
            reported[router] = router_neighbors(terminal, shown.nodes[router], names)

    # Links that came or went while the routers were being read are left out of both sides.
    shown = shown.and_now(operator.state())
    disagreements = []
    for router in routers:
        changing = shown.changing_interfaces(router)
        links = {
            link_interface(link, router): peer_of(link, router)
            for link in shown.steady_links().values()
            if router in link_key(link) and shown.routed_peer(link, router)
        }
        neighbors = {
            interface: neighbor
            for interface, neighbor in reported[router].items()
            if not interface.startswith("terr")  # the site LAN is not a link NodalArc schedules
        }
        print(f"neighbors: {router}: shown {links}; router reports {neighbors}")
        if {k: v for k, v in links.items() if k not in changing} != {
            k: v for k, v in neighbors.items() if k not in changing
        }:
            disagreements.append(
                f"{router}: NodalArc shows links {links}; the router's neighbors are {neighbors}"
            )
    return disagreements


def latency_shown_is_the_delay_packets_get(operator: Operator, shown: ShownNetwork) -> list[str]:
    """A ground router pings the satellite it is shown linked to; the round trip is twice the latency.

    The round trip is the latency out plus the latency back; each direction has its own light
    time. The latency shown moves with the range, so it is read just before and just after each ping,
    and the fastest reply has to fall between the two readings. A reply can be late because the
    routers are busy (a session that just started); a delay that is wrong stays wrong. A late
    result is measured once more over three times as many replies before it counts. An early one
    counts at once: it arrived before light could.

    A satellite in a low orbit serves a station for a few minutes, so the links are read again just
    before they are pinged. A station whose link ends during its ping is measured on its next one.
    """
    if not shown.routed_ground_links():
        return ["the session shows no steady ground link that both ends route over"]

    def latency_now(key: tuple[str, str]) -> float | None:
        now = {link_key(link): link for link in operator.state()["links"]}.get(key)
        if now is None or now["state"] != "active":
            return None
        return now["latency_a_to_b_ms"] + now["latency_b_to_a_ms"]

    measured: set[str] = set()
    disagreements = []
    for _ in range(3):
        now, measured_before = watch(operator, 4.0), frozenset(measured)
        if {ground for ground, _, _ in now.routed_ground_links()} <= measured_before:
            break
        for ground, satellite, link in now.routed_ground_links():
            if ground in measured_before:
                continue
            loopback = loopback_of(now.nodes[satellite])
            key = link_key(link)
            with operator.terminal(ground) as terminal:

                def ping(seconds: float) -> tuple[list[float], float, float] | None:
                    before = latency_now(key)
                    replies = ping_reply_times_ms(
                        terminal.run(f"ping {loopback}", interrupt_after=seconds)
                    )
                    after = latency_now(key)
                    if before is None or after is None:
                        return None
                    return replies, min(before, after), max(before, after)

                result = ping(5.0)
                if result is not None and result[0]:
                    replies, low, high = result
                    if (
                        min(replies)
                        > high + PROCESSING_ALLOWANCE_MS + MOVING_RANGE_ALLOWANCE * high
                    ):
                        print(
                            f"delay: {ground} -> {satellite}: round trip {min(replies):.3f} ms is "
                            f"above {high:.3f} ms shown; measuring again over more replies"
                        )
                        result = ping(15.0)
            if result is None:
                print(
                    f"delay: {ground} -> {satellite}: the link ended during the ping; not measured"
                )
                continue
            measured.add(ground)
            replies, low, high = result
            if not replies:
                disagreements.append(
                    f"{ground} -> {satellite} ({loopback}): NodalArc shows the link and the router "
                    f"reports the neighbor; ping gets no reply"
                )
                continue
            allowance = PROCESSING_ALLOWANCE_MS + MOVING_RANGE_ALLOWANCE * high
            print(
                f"delay: {ground} -> {satellite}: round trip {min(replies):.3f} ms; "
                f"shown {low:.3f} to {high:.3f} ms round trip during the ping"
            )
            if not low - EARLY_ALLOWANCE_MS <= min(replies) <= high + allowance:
                disagreements.append(
                    f"{ground} -> {satellite}: round trip {min(replies):.3f} ms; "
                    f"NodalArc shows {low:.3f} to {high:.3f} ms round trip during the ping"
                )
    if not measured:
        disagreements.append("no ground link lasted long enough to be measured, in three tries")
    return disagreements


def range_shown_is_the_distance_between_the_positions_shown(shown: ShownNetwork) -> list[str]:
    """Each link's range is the distance between its ends at the sim time the range describes.

    A link states that time as range_sim_time. The ends' positions at that time come from a
    captured snapshot of exactly that sim time when the feed showed one (same-body pairs), and
    otherwise from the session's ephemeris evaluated at that time. The reported range is compared
    unchanged. A link with no stated time, or ends with no reference position at it, is a
    disagreement.
    """
    reference = None
    disagreements = []
    captured = evaluated = 0
    seen = set()
    shown_at = {
        round(sim_seconds(snapshot), 3): {node["node_id"]: node for node in snapshot["nodes"]}
        for snapshot in shown.snapshots
    }
    for snapshot in shown.snapshots:
        nodes = {node["node_id"]: node for node in snapshot["nodes"]}
        for link in snapshot["links"]:
            key = link_key(link)
            stamp = link.get("range_sim_time")
            if stamp is None:
                disagreements.append(
                    f"{key} at {snapshot['sim_time']}: the range states no sim time"
                )
                continue
            t = round(datetime.fromisoformat(stamp).timestamp(), 3)
            if (key, link["range_km"], t) in seen:
                continue
            seen.add((key, link["range_km"], t))
            frame = shown_at.get(t, {})
            a, b = frame.get(key[0]), frame.get(key[1])
            if a is not None and b is not None and a["reference_body"] == b["reference_body"]:
                apart = math.dist(position_km(a, shown.bodies), position_km(b, shown.bodies))
                captured += 1
            else:
                try:
                    if reference is None:
                        reference = ReferencePositions(shown)
                    ends = [nodes.get(node_id) for node_id in key]
                    if None in ends:
                        raise LookupError(f"the snapshot does not show {key}")
                    apart = float(
                        np.linalg.norm(reference.at(ends[0], t) - reference.at(ends[1], t))
                    )
                except LookupError as exc:
                    disagreements.append(f"{key} at {stamp}: no reference positions ({exc})")
                    continue
                evaluated += 1
            if abs(apart - link["range_km"]) > RANGE_ALLOWANCE_KM:
                disagreements.append(
                    f"{key} at {stamp}: range shown {link['range_km']:.3f} km; "
                    f"its ends were {apart:.3f} km apart then"
                )
    print(
        f"geometry: {captured + evaluated} ranges compared at the sim time they describe "
        f"({captured} with captured positions, {evaluated} evaluated)"
    )
    if captured + evaluated == 0:
        disagreements.append("geometry: the feed showed no range to compare")
    return disagreements


def latency_shown_is_the_light_time_of_each_direction(shown: ShownNetwork) -> list[str]:
    """Each direction's latency is the light time of a signal its sending end transmits at the
    sim time the link states (range_sim_time): the receiving end's position at arrival, both
    from the session's ephemeris and the shown ground positions, iterated in the barycentric
    frame. Allowance: 1 microsecond (the light-time acceptance). A link with no stated time, or
    ends with no reference position, is a disagreement.
    """
    reference = None
    disagreements = []
    compared = 0
    seen = set()
    for snapshot in shown.snapshots:
        nodes = {node["node_id"]: node for node in snapshot["nodes"]}
        for link in snapshot["links"]:
            stamp = link.get("range_sim_time")
            if stamp is None:
                disagreements.append(
                    f"{link['node_a']}<->{link['node_b']}: the latency states no sim time"
                )
                continue
            t = datetime.fromisoformat(stamp).timestamp()
            ends = (link["node_a"], link["node_b"])
            shown_ms = (link["latency_a_to_b_ms"], link["latency_b_to_a_ms"])
            if (ends, shown_ms, round(t, 3)) in seen:
                continue
            seen.add((ends, shown_ms, round(t, 3)))
            try:
                if reference is None:
                    reference = ReferencePositions(shown)
                a, b = nodes.get(ends[0]), nodes.get(ends[1])
                if a is None or b is None:
                    raise LookupError(f"the snapshot does not show {ends}")
                expected = (reference.light_time_ms(a, b, t), reference.light_time_ms(b, a, t))
            except LookupError as exc:
                disagreements.append(f"{ends} at {stamp}: no reference light time ({exc})")
                continue
            compared += 1
            for sender, receiver, got, want in (
                (ends[0], ends[1], shown_ms[0], expected[0]),
                (ends[1], ends[0], shown_ms[1], expected[1]),
            ):
                if abs(got - want) > LIGHT_TIME_ALLOWANCE_MS:
                    disagreements.append(
                        f"{sender} -> {receiver} at {stamp}: latency shown {got:.6f} ms; a signal "
                        f"sent then takes {want:.6f} ms"
                    )
    print(f"light time: {compared} links compared in both directions at the sim time they state")
    if compared == 0:
        disagreements.append("light time: the feed showed no link to compare")
    return disagreements


def satellites_move_at_the_speed_their_orbits_require(shown: ShownNetwork) -> list[str]:
    """Between two snapshots a satellite covers the distance its orbit requires in that sim time.

    The speed on an orbit of semi-major axis a at radius r is sqrt(GM (2/r - 1/a)). Positions are
    shown in the rotating frame of the body, which adds or removes up to the body's surface speed
    at that radius.
    """
    first, last = shown.snapshots[0], shown.snapshots[-1]
    elapsed = sim_seconds(last) - sim_seconds(first)
    if last["playback_paused"] or elapsed <= 0:
        return []
    before = {node["node_id"]: node for node in first["nodes"]}
    disagreements = []
    compared = 0
    for node_id, node in shown.nodes.items():
        orbit = shown.orbits.get(node_id, {})
        if orbit.get("type") != "keplerian" or node_id not in before:
            continue
        body = shown.bodies[node["reference_body"]]
        here = position_km(node, shown.bodies)
        radius = math.hypot(*here)
        orbital = math.sqrt(
            body["gravitational_parameter_km3_s2"] * (2 / radius - 1 / orbit["semi_major_axis_km"])
        )
        frame = shown.angular_speed_rad_s(node["reference_body"]) * radius
        speed = math.dist(here, position_km(before[node_id], shown.bodies)) / elapsed
        compared += 1
        if (
            not max(0.0, orbital - frame) - SPEED_ALLOWANCE_KM_S
            <= speed
            <= orbital + frame + SPEED_ALLOWANCE_KM_S
        ):
            disagreements.append(
                f"{node_id}: moved at {speed:.3f} km/s over {elapsed:.0f} sim seconds; "
                f"its orbit requires {orbital:.3f} km/s (frame rotation up to {frame:.3f})"
            )
    print(f"motion: {compared} satellites compared over {elapsed:.0f} sim seconds")
    return disagreements


def quic_clients_download_from_their_servers(
    operator: Operator, quic_clients: list[QuicClient]
) -> list[str]:
    """Each QUIC client downloads a file from the server the session gives it.

    While NodalArc shows a path between the two, the download completes. The request goes out
    and the file comes back, so it takes at least one round trip of the shortest path shown.
    While NodalArc shows no path, no file arrives.
    """
    disagreements = []
    for client in quic_clients:
        servers = watch(operator, 4.0).node_by_address()
        if client.server_address not in servers:
            disagreements.append(
                f"{client.node_id} is told its server is {client.server_address}; "
                "NodalArc shows no node with that address"
            )
            continue
        server = servers[client.server_address]
        before = watch(operator, 4.0).least_round_trip_ms(client.node_id, server)
        with operator.terminal(client.node_id) as terminal:
            status, printed = run_in_shell(
                terminal,
                f"cd /tmp && picoquicdemo -D -n server {client.server_address} 4433 /1000000",
                timeout=600.0,
            )
        after = watch(operator, 4.0).least_round_trip_ms(client.node_id, server)
        received = re.search(r"Received (\d+) bytes in ([0-9.]+) seconds", printed)
        downloaded = status == 0 and received and "Stream 0 ended after 1000000 bytes" in printed
        print(
            f"quic: {client.node_id} -> {server}: "
            f"{received.group(0) if downloaded else 'no file arrived'}; "
            f"least round trip shown {before} ms before, {after} ms after"
        )
        if before is None and after is None:
            if downloaded:
                disagreements.append(
                    f"{client.node_id} downloaded from {server}; NodalArc shows no path "
                    "between them"
                )
        elif before is None or after is None:
            print("quic: the path came or went during the download; not judged")
        elif not downloaded:
            disagreements.append(
                f"NodalArc shows a path from {client.node_id} to {server}; the download did "
                f"not complete: {printed[-600:]}"
            )
        elif float(received.group(2)) < (
            least_s := min(before, after) / 1000 * (1 - MOVING_RANGE_ALLOWANCE)
        ):
            disagreements.append(
                f"{client.node_id}: the download took {received.group(2)} s; the shortest path "
                f"NodalArc shows needs {least_s:.3f} s for one round trip"
            )
    return disagreements


def dtn_bundles_arrive(operator: Operator, dtn_endpoints: list[DtnEndpoint]) -> list[str]:
    """A bundle sent from each DTN endpoint arrives at each other one.

    While NodalArc shows a path, the bundle arrives, and no sooner than the shortest path shown
    allows. With no path shown the endpoints hold the bundle; its arrival is not judged.
    """
    disagreements = []
    for sender in dtn_endpoints:
        for receiver in dtn_endpoints:
            if sender is receiver:
                continue
            agent = f"optest{uuid.uuid4().hex[:8]}"
            payload = f"bundle-{uuid.uuid4().hex}"
            least = watch(operator, 4.0).least_latency_ms(sender.node_id, receiver.node_id)
            with operator.terminal(receiver.node_id) as inbox:
                expect_a_bundle(inbox, receiver, agent)
                sent = time.monotonic()
                status, printed = send_a_bundle(operator, sender, receiver, agent, payload)
                if status != 0:
                    disagreements.append(f"{sender.node_id} could not send a bundle: {printed}")
                    continue
                try:
                    inbox.wait_for(payload, 300.0 if least is not None else 60.0)
                except AssertionError:
                    if least is None:
                        print(
                            f"dtn: {sender.eid} -> {receiver.eid}: no path shown; the bundle "
                            "is held; not judged"
                        )
                    else:
                        disagreements.append(
                            f"NodalArc shows a path from {sender.node_id} to "
                            f"{receiver.node_id}; a bundle did not arrive in 300 s"
                        )
                    continue
                took_ms = (time.monotonic() - sent) * 1000
                arrived = inbox.finish(20.0)
            print(
                f"dtn: {sender.eid} -> {receiver.eid}: arrived after {took_ms:.0f} ms; "
                f"least latency shown {least} ms"
            )
            if f"Received Bundle from '{sender.eid}" not in arrived:
                disagreements.append(
                    f"{receiver.node_id} received the payload from another sender: {arrived}"
                )
            elif least is not None and took_ms < least * (1 - MOVING_RANGE_ALLOWANCE):
                disagreements.append(
                    f"{sender.eid} -> {receiver.eid}: the bundle arrived after {took_ms:.0f} ms; "
                    f"the shortest path NodalArc shows needs {least:.0f} ms"
                )
    return disagreements


def hdtn_raises_each_link_nodalarc_shows(operator: Operator, shown: ShownNetwork) -> list[str]:
    """Each HDTN node declares up every LTP link whose two ends NodalArc shows a path between.

    HDTN sends over an LTP link only after a ping across it is answered. A ping lost because
    the path did not exist yet (a session that just started) is retried after LTP's timeout,
    2 x (light time + margin), and the retry is answered within that timeout; so a shown path
    is declared up within twice the timeout plus a minute. The wait starts now; a link whose
    ends have no path shown is not judged.
    """
    nodes = find_hdtn_nodes(operator, shown)
    node_of = {node.member: node.node_id for node in nodes}
    waiting: dict[tuple[str, int], tuple[HdtnNode, HdtnLink, float]] = {}
    started = time.monotonic()
    for node in nodes:
        for link in node.links:
            peer = node_of.get(link.peer)
            if peer is None or shown.least_latency_ms(node.node_id, peer) is None:
                print(f"hdtn: {node.member} -> {link.peer}: no path shown; not judged")
                continue
            waiting[(node.node_id, link.index)] = (node, link, started + 2 * link.timeout_s + 60)
    disagreements: list[str] = []
    while waiting:
        for node in {entry[0].node_id: entry[0] for entry in waiting.values()}.values():
            up = hdtn_links_up(operator, node)
            for link in node.links:
                entry = waiting.get((node.node_id, link.index))
                if entry is None:
                    continue
                if link.index in up:
                    del waiting[(node.node_id, link.index)]
                    took = time.monotonic() - started
                    print(
                        f"hdtn: {node.member} -> {link.peer}: link up ({took:.0f} s into the wait)"
                    )
                elif time.monotonic() > entry[2]:
                    del waiting[(node.node_id, link.index)]
                    disagreements.append(
                        f"HDTN at {node.member} ({node.node_id}) has not declared its link to "
                        f"{link.peer} up within {2 * link.timeout_s + 60:.0f} s, while NodalArc "
                        "shows a path between them"
                    )
        if waiting:
            time.sleep(30.0)
    return disagreements


def bundle_files_arrive(operator: Operator, endpoints: list[BundleFileEndpoint]) -> list[str]:
    """A file sent from each HDTN or ION endpoint arrives at each other one.

    Every file is sent first and then awaited, since a path to Mars takes minutes each way.
    While NodalArc shows a path when the file is sent, the file arrives within the least latency
    shown plus 300 s, and no sooner than that latency allows; arrival is read from the
    receiver's clock against the sender's. With no path shown the endpoints hold the file; its
    arrival is not judged.
    """
    disagreements: list[str] = []
    shown = watch(operator, 4.0)
    judged = 0  # pairs NodalArc showed a path for, so their arrival is judged
    waiting: list[
        tuple[BundleFileEndpoint, BundleFileEndpoint, str, float | None, float, float]
    ] = []
    for sender in endpoints:
        for receiver in endpoints:
            if sender is receiver:
                continue
            payload = f"file-{uuid.uuid4().hex}"
            least = shown.least_latency_ms(sender.node_id, receiver.node_id)
            sent_at, accepted, printed = send_a_file(operator, sender, receiver, payload)
            if sent_at is None or not accepted:
                disagreements.append(f"{sender.node_id} could not send a file: {printed}")
                continue
            allowed_s = least / 1000.0 + 300.0 if least is not None else 60.0
            waiting.append(
                (sender, receiver, payload, least, sent_at, time.monotonic() + allowed_s)
            )
    while waiting:
        by_receiver = {entry[1].node_id: entry[1] for entry in waiting}
        found = {node_id: received_files(operator, r) for node_id, r in by_receiver.items()}
        for entry in list(waiting):
            sender, receiver, payload, least, sent_at, deadline = entry
            written_at = found[receiver.node_id].get(payload)
            route = f"{sender.stack}: {sender.member} -> {receiver.member}"
            if written_at is None:
                if time.monotonic() < deadline:
                    continue
                waiting.remove(entry)
                if least is None:
                    print(f"{route}: no path shown; the file is held; not judged")
                else:
                    judged += 1
                    disagreements.append(
                        f"NodalArc shows a path from {sender.node_id} to {receiver.node_id} "
                        f"needing {least:.0f} ms; the file did not arrive within 300 s after it"
                    )
                continue
            waiting.remove(entry)
            judged += least is not None
            took_ms = (written_at - sent_at) * 1000.0
            print(f"{route}: arrived after {took_ms:.0f} ms; least latency shown {least} ms")
            if least is not None and took_ms < least * (1 - MOVING_RANGE_ALLOWANCE):
                disagreements.append(
                    f"{route}: the file arrived after {took_ms:.0f} ms; the shortest path "
                    f"NodalArc shows needs {least:.0f} ms"
                )
        if waiting:
            time.sleep(10.0)
    if judged == 0 and not disagreements:
        disagreements.append(
            "NodalArc showed no path between any two endpoints when their files were sent, so no "
            "arrival was judged"
        )
    return disagreements


def far_sites_answer_no_sooner_than_light(operator: Operator, shown: ShownNetwork) -> list[str]:
    """Between two ground routers of one routing domain, a packet takes at least the path shown.

    One pair per routing domain: the first ground router pings a site address of the last one.
    While NodalArc shows a path between them the ping is answered, and the round trip is at least
    the least latency of any path out plus that of any path back.
    """
    by_domain: dict[tuple[str, str], list[str]] = {}
    for ground, _, link in shown.routed_ground_links():
        domain = routing_on(shown.nodes[ground])[link_interface(link, ground)]
        if ground not in by_domain.setdefault(domain, []):
            by_domain[domain].append(ground)
    disagreements = []
    for (_protocol, domain), grounds in sorted(by_domain.items()):
        source, destination = grounds[0], grounds[-1]
        targets = [
            address["address"].split("/")[0]
            for address in shown.nodes[destination]["addresses"]
            if address["purpose"] == "site_interface" and address["family"] == "ipv4"
        ]
        if source == destination or not targets:
            continue
        before = watch(operator, 4.0).least_round_trip_ms(source, destination)
        # A reply between two sites can take longer than five seconds by way of the Moon, and
        # routers need not use the shortest path.
        listen_s = 5.0 + 2 * (before or 0.0) / 1000
        with operator.terminal(source) as terminal:
            replies = ping_reply_times_ms(
                terminal.run(f"ping {targets[0]}", interrupt_after=listen_s)
            )
        after = watch(operator, 4.0).least_round_trip_ms(source, destination)
        print(
            f"far: {domain}: {source} -> {destination} ({targets[0]}): "
            f"round trips {[round(reply, 1) for reply in replies]} ms; "
            f"least round trip shown {before} ms before, {after} ms after"
        )
        if before is None or after is None:
            continue  # no path shown at one end of the ping: a missing reply is not judged
        if not replies:
            disagreements.append(
                f"{source} -> {destination}: NodalArc shows a path and ping gets no reply"
            )
            continue
        least = min(before, after) * (1 - MOVING_RANGE_ALLOWANCE)
        if min(replies) < least:
            disagreements.append(
                f"{source} -> {destination}: a reply came back in {min(replies):.3f} ms; the "
                f"shortest path NodalArc shows needs {least:.3f} ms for the round trip"
            )
    return disagreements


def lan_addresses_shown_answer(operator: Operator, shown: ShownNetwork) -> list[str]:
    """Every address NodalArc shows on a LAN answers its router, in each address family."""
    disagreements = []
    for lan, members in sorted(shown.lans().items()):
        routers = [name for name in members if shown.nodes[name]["routing_instances"]]
        others = [name for name in members if name not in routers[:1]]
        if not routers or not others:
            continue
        with operator.terminal(routers[0]) as terminal:
            for name in others:
                for address in shown.nodes[name]["addresses"]:
                    if address["purpose"] != "site_interface":
                        continue
                    target = address["address"].split("/")[0]
                    command = (
                        f"ping ipv6 {target}" if address["family"] == "ipv6" else f"ping {target}"
                    )
                    replies = ping_reply_times_ms(terminal.run(command, interrupt_after=3.0))
                    print(f"lan: {routers[0]} -> {name} {target}: {len(replies)} replies")
                    if not replies:
                        disagreements.append(
                            f"{lan}: NodalArc shows {target} on {name}; it does not answer "
                            f"{routers[0]}"
                        )
    return disagreements


def every_node_shown_answers_its_own_terminal(operator: Operator, shown: ShownNetwork) -> list[str]:
    """Each node NodalArc shows as part of a ready session answers on its own command line.

    A router answers with its routing CLI; any other node with its shell. A node that is shown
    and does not answer is one NodalArc counts as running while nothing runs there.
    """
    disagreements = []
    for node_id in sorted(shown.nodes):
        try:
            with operator.terminal(node_id) as terminal:
                if terminal.is_routing_cli:
                    answer = terminal.run("show version")
                    answered = "FRRouting" in answer
                else:
                    status, _ = run_in_shell(terminal, "true")
                    answered = status == 0
        except Exception as error:  # the socket was refused or closed before a prompt came
            disagreements.append(f"{node_id} is shown and its terminal did not open: {error!r}")
            continue
        if not answered:
            disagreements.append(f"{node_id} is shown and its command line did not answer")
    print(
        f"terminals: {len(shown.nodes) - len(disagreements)} of {len(shown.nodes)} nodes answered"
    )
    return disagreements


def no_fault_is_reported(operator: Operator) -> list[str]:
    """A session whose network does what is shown reports no fault.

    This runs with the other truths. When they hold and NodalArc still shows a station faulted,
    either the fault is real and a truth missed it, or NodalArc raises a false alarm.
    """
    state = operator.state()
    faults = [
        f"{entry['node_id']} is shown as {entry['actuation_state']} ({entry['reason_code']})"
        for scheduler in operator.get("/api/v1/ops/health")["scheduler_instances"]
        for entry in scheduler["nodes"]
        if entry["actuation_state"] != "clean"
    ]
    faults += [f"actuation notice: {notice}" for notice in state["actuation_notices"]]
    if state["stale"]:
        faults.append("the state shown is marked stale")
    return faults


def _routed_path(
    operator: Operator, shown: ShownNetwork, source: str, destination: str
) -> list[str]:
    """The routers a packet passes from one router toward another's loopback, by each one's own
    forwarding table. It ends early where a router has no route or the packet would come back."""
    target = loopback_of(shown.nodes[destination])
    by_address = shown.node_by_address()
    peers = {
        (node_id, link_interface(link, node_id)): peer_of(link, node_id)
        for link in shown.latest["links"]
        if link["state"] == "active"
        for node_id in link_key(link)
    }
    path = [source]
    while path[-1] != destination:
        with operator.terminal(path[-1]) as terminal:
            hops = next_interfaces(terminal.run(f"show ip route {target} json"))
        following = [
            peers.get((path[-1], interface)) or by_address.get(address or "")
            for interface, address in hops
        ]
        if not following or following[0] is None or following[0] in path:
            break
        path.append(following[0])
    return path


def _stations_that_reach_each_other(
    operator: Operator, shown: ShownNetwork, stations: list[str], homes: list[str]
) -> tuple[list[str], list[str]] | None:
    """The path there and the path back of the first pair of stations that has both."""
    for station in stations:
        for home in homes:
            there = _routed_path(operator, shown, station, home)
            back = _routed_path(operator, shown, home, station)
            if there[-1] == home and back[-1] == station:
                return there, back
    return None


def each_body_reaches_earth(operator: Operator, *, within_s: float = 900.0) -> list[str]:
    """A ground station of each other body and one on Earth reach each other.

    The routers' own forwarding tables are followed, since a packet takes minutes to Mars. A
    station that sees no relay now has no path, so any station of a body will do, and a link needs
    its light time to come up before the routes can use it.
    """
    ground: dict[str, list[str]] = {}
    for node_id, node in sorted(watch(operator, 4.0).nodes.items()):
        if node["role"] == "router" and node["node_type"] == "ground_station":
            ground.setdefault(node["reference_body"], []).append(node_id)
    earth = ground.pop("earth", [])
    disagreements = []
    for body, stations in sorted(ground.items()) if earth else ():
        deadline = time.monotonic() + within_s
        while (
            paths := _stations_that_reach_each_other(
                operator, watch(operator, 4.0), stations, earth
            )
        ) is None and time.monotonic() < deadline:
            time.sleep(15.0)
        if paths is None:
            disagreements.append(
                f"no ground station on {body} and one on Earth reached each other in "
                f"{within_s:.0f} s"
            )
        else:
            there, back = paths
            print(f"bodies: {' > '.join(there)}; back over {len(back) - 1} hops")
    return disagreements


def assert_session_is_truthful(operator: Operator) -> None:
    """Every truth, on the session as it is now. Reports all disagreements together.

    The workloads the session runs are asked to carry data last.
    """
    shown = watch(operator, 14.0)
    disagreements = [
        *clock_runs_at_the_reported_speed(operator),
        *satellites_move_at_the_speed_their_orbits_require(shown),
        *range_shown_is_the_distance_between_the_positions_shown(shown),
        *latency_shown_is_the_light_time_of_each_direction(shown),
        *links_shown_are_the_routers_neighbors(operator, shown),
        *latency_shown_is_the_delay_packets_get(operator, shown),
        *far_sites_answer_no_sooner_than_light(operator, shown),
        *lan_addresses_shown_answer(operator, shown),
        *every_node_shown_answers_its_own_terminal(operator, shown),
    ]
    quic_clients, dtn_endpoints = find_workloads(operator, shown)
    disagreements += quic_clients_download_from_their_servers(operator, quic_clients)
    disagreements += dtn_bundles_arrive(operator, dtn_endpoints)
    disagreements += no_fault_is_reported(operator)
    assert not disagreements, "NodalArc shows something the network does not do:\n" + "\n".join(
        disagreements
    )


def _declares(document: Any, key: str, value: str) -> bool:
    if isinstance(document, dict):
        return document.get(key) == value or any(
            _declares(item, key, value) for item in document.values()
        )
    if isinstance(document, list):
        return any(_declares(item, key, value) for item in document)
    return False


def make_before_break_handover_holds_both_links(operator: Operator) -> list[str] | str:
    """Make-before-break: the new link is up before the old one goes.

    Runs the session fast until NodalArc shows a station in an overlap, then asks the station's
    own router at 1x: during the overlap it holds a neighbor on the old interface and one on the
    new interface at the same moment. Returns the disagreements, or the reason the check did
    not run.
    """
    running = next(session for session in operator.sessions() if session.get("active"))
    if not _declares(yaml.safe_load(operator.session_yaml(running)), "handover_mode", "mbb"):
        return "the session declares no make-before-break station"
    overlap = wait_for_handover_overlap(operator)
    if overlap is None:
        return "the session declares make-before-break and no overlap began in 50 sim minutes"
    ground, old, successor = overlap
    old_side = (link_interface(old, ground), peer_of(old, ground))
    new_side = (link_interface(successor, ground), peer_of(successor, ground))
    print(
        f"handover: {ground} from {old_side} to {new_side}, "
        f"{old['teardown_remaining_ticks']} ticks of overlap left when seen"
    )
    with operator.terminal(ground) as terminal:
        while True:
            state = operator.state()
            still_overlapping = any(
                link_key(link) == link_key(old) and link["teardown_remaining_ticks"]
                for link in state["links"]
            )
            shown = ShownNetwork([state], {}, {}, {}, None)
            neighbors = router_neighbors(terminal, shown.nodes[ground], shown.node_by_address())
            print(f"handover: overlap shown: {still_overlapping}; router neighbors: {neighbors}")
            if (
                neighbors.get(old_side[0]) == old_side[1]
                and neighbors.get(new_side[0]) == new_side[1]
            ):
                return []
            if not still_overlapping:
                return [
                    f"{ground}: NodalArc showed a make-before-break overlap from {old_side} to "
                    f"{new_side}; the router never held both neighbors at once"
                ]
            time.sleep(1.0)


# Each direction measured from IP timestamps against the delay shown for it: 1 ms truncation at
# each of two stamps, the offset between the two routers' servers' clocks (both disciplined by
# the same LAN NTP server), forwarding time, and the change in delay over one latency update.
DIRECTION_ALLOWANCE_MS = 5.0
# The directions are judged only when the delays shown for them differ by more than this. At
# four times the allowance, a kernel that swapped the two directions, or gave both their mean,
# is off by at least twice the allowance in each direction and fails.
ASYMMETRY_TO_JUDGE_MS = 4 * DIRECTION_ALLOWANCE_MS
MIDNIGHT_MS = 86_400_000


def _host_on(shown: ShownNetwork, router: str) -> str | None:
    """A host node on one of the router's site segments: its site address lies in the router's
    site prefix."""
    prefix = shown.nodes[router].get("prefix")
    if prefix is None:
        return None
    network = ipaddress.ip_network(prefix)
    for node_id, node in sorted(shown.nodes.items()):
        if node["role"] != "host":
            continue
        for address in node["addresses"]:
            if (
                address["purpose"] == "site_interface"
                and address["family"] == "ipv4"
                and ipaddress.ip_interface(address["address"]).ip in network
            ):
                return node_id
    return None


def _site_ipv4(node: Node) -> str:
    return next(
        address["address"].split("/")[0]
        for address in node["addresses"]
        if address["purpose"] == "site_interface" and address["family"] == "ipv4"
    )


def _timestamps_ms(reply: str) -> list[int]:
    """The IP timestamps ping printed for one reply, as ms since midnight UTC: the first is
    absolute, each next one is printed as its difference from the one before."""
    values = [int(value) for value in re.findall(r"^\s+(-?\d+)(?: absolute)?$", reply, re.M)]
    first = re.search(r"TS:\s+(\d+) absolute", reply)
    if first is None:
        return []
    stamps = [int(first.group(1))]
    for delta in values:
        stamps.append(stamps[-1] + delta)
    return [stamp % MIDNIGHT_MS for stamp in stamps]


def _shown_directions(
    operator: Operator, key: tuple[str, str]
) -> tuple[float, float, float, float]:
    """For the link, read now: (sim time its latency states, a to b ms, b to a ms, the state's
    sim time minus its wall time)."""
    state = operator.state()
    link = {link_key(link): link for link in state["links"]}[key]
    stamp = datetime.fromisoformat(link["range_sim_time"]).timestamp()
    offset = (
        datetime.fromisoformat(state["sim_time"]).timestamp()
        - datetime.fromisoformat(state["wall_time"]).timestamp()
    )
    return stamp, link["latency_a_to_b_ms"], link["latency_b_to_a_ms"], offset


def each_direction_of_a_long_delay_link_takes_its_own_delay(
    operator: Operator, shown: ShownNetwork, link: Link
) -> list[str]:
    """A numbered ping across the link records, in IP timestamps, when each router forwards it.

    The ping runs between hosts on the two end routers' site segments. The sending host stamps
    as it sends, each router as it receives, the receiving host as it receives and again as it
    answers, and the sending host as the answer arrives: eight stamps, S a b R R b a S, when the
    request and the reply each cross the link once and pass no other router. Any other count
    means another path, and the reply is not judged. The third stamp minus the second is the
    link's delay from a to b (router a stamps before its transmit delay); the seventh minus the
    sixth is the delay from b to a. Each is compared with the delay NodalArc showed for that
    direction at the sim time the router sent it, interpolated between readings taken before
    the ping and after its replies (the delay changes with the range).
    """
    a, b = link["node_a"], link["node_b"]
    sender, receiver = _host_on(shown, a), _host_on(shown, b)
    if sender is None or receiver is None:
        return [f"{a}<->{b}: no host on each end router's segment to ping between"]
    before = _shown_directions(operator, (a, b))
    wall_before = time.time()
    sim_minus_wall = before[3]

    def sim_of(stamp_ms: int) -> float:
        """The sim time of an IP timestamp (ms since midnight UTC); the session runs at 1x."""
        wall = wall_before - wall_before % 86400.0 + stamp_ms / 1000.0
        if wall < wall_before - 3600.0:
            wall += 86400.0  # stamped after the next midnight
        return wall + sim_minus_wall

    wait_s = int((before[1] + before[2]) / 1000.0) + 120
    with operator.terminal(sender) as terminal:
        _, printed = run_in_shell(
            terminal,
            f"ping -c 3 -i 2 -w {wait_s} -T tsonly {_site_ipv4(shown.nodes[receiver])}",
            timeout=wait_s + 60.0,
        )
    after = _shown_directions(operator, (a, b))

    def shown_at(sim_time: float, index: int) -> float:
        span = after[0] - before[0]
        weight = 0.0 if span <= 0 else (sim_time - before[0]) / span
        return before[index] + weight * (after[index] - before[index])

    disagreements = []
    replies = re.split(r"(?m)^(?=\d+ bytes from )", printed)[1:]
    if not replies:
        return [f"{sender} -> {receiver}: no reply across {a}<->{b} within {wait_s} s: {printed}"]
    for reply in replies:
        seq = re.search(r"icmp_seq=(\d+)", reply)
        stamps = _timestamps_ms(reply)
        if len(stamps) != 8 or "Unrecorded hops" in reply:
            disagreements.append(
                f"{sender} -> {receiver}: reply {seq.group(1) if seq else '?'} recorded "
                f"{len(stamps)} stamps; a path host, {a}, {b}, host records 8: {reply}"
            )
            continue
        forward = (stamps[2] - stamps[1]) % MIDNIGHT_MS
        back = (stamps[6] - stamps[5]) % MIDNIGHT_MS
        expected_forward = shown_at(sim_of(stamps[1]), 1)
        expected_back = shown_at(sim_of(stamps[5]), 2)
        print(
            f"direction: {a}->{b} reply {seq.group(1) if seq else '?'}: a to b {forward} ms "
            f"(shown {expected_forward:.1f}), b to a {back} ms (shown {expected_back:.1f}); "
            f"difference {forward - back} ms (shown {expected_forward - expected_back:.1f})"
        )
        for name, got, want in (
            (f"{a} -> {b}", forward, expected_forward),
            (f"{b} -> {a}", back, expected_back),
        ):
            if abs(got - want) > DIRECTION_ALLOWANCE_MS:
                disagreements.append(
                    f"{name}: the packet took {got} ms; NodalArc shows {want:.1f} ms for it"
                )
    return disagreements
