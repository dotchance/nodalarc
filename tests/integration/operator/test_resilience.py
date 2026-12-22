# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""When part of the emulated network breaks under NodalArc, it says so and returns to the truth.

Each test breaks one thing outside NodalArc's API, then acts only as the operator. Select these
with `-m resilience`: they damage the running session on purpose and repair it.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from .harness.client import Operator
from .harness.cluster import nodalarc_devices_on
from .harness.faults import (
    cut_ground_terminal,
    give_server_back,
    kill_node,
    message_bus_server,
    session_servers,
    take_server_out,
)
from .harness.network import ShownNetwork, link_interface, link_key, router_neighbors, watch
from .harness.workloads import run_in_shell
from .truths import assert_session_is_truthful, no_fault_is_reported

pytestmark = [pytest.mark.integration, pytest.mark.resilience, pytest.mark.timeout(1800)]


def _station_health(operator: Operator, ground: str) -> list[dict[str, Any]]:
    """What NodalArc shows about one ground station's actuation, per Scheduler."""
    return [
        entry
        for scheduler in operator.get("/api/v1/ops/health")["scheduler_instances"]
        for entry in scheduler["nodes"]
        if entry["node_id"] == ground
    ]


def _wait_until(what: str, seconds: float, reached) -> None:
    deadline = time.monotonic() + seconds
    while not reached():
        assert time.monotonic() < deadline, f"{what} did not happen within {seconds:.0f} s"
        time.sleep(2.0)


@pytest.fixture
def session_deployed_again(operator: Operator) -> Iterator[None]:
    """A test that kills part of the session leaves it damaged whatever its verdict."""
    running = next(session for session in operator.sessions() if session.get("active"))
    yield
    operator.run_session(running)


def _answers(operator: Operator, node_id: str) -> bool:
    try:
        with operator.terminal(node_id) as terminal:
            return run_in_shell(terminal, "true")[0] == 0
    except Exception:  # the socket was refused or closed before a prompt came
        return False


def test_a_workload_a_user_ends_is_not_shown_as_part_of_a_ready_session(
    operator: Operator, session_deployed_again: None
) -> None:
    """A user ends a host's workload from its own shell. NodalArc must stop showing the session
    as ready, or name the node, within the time it takes to notice a pod that stopped."""
    shown = watch(operator, 6.0)
    hosts = sorted(node_id for node_id, node in shown.nodes.items() if node["role"] == "host")
    if not hosts:
        pytest.skip("the running session has no host workload")
    host = hosts[0]
    with operator.terminal(host) as terminal:
        terminal.start("kill 1")
        time.sleep(2.0)
    _wait_until(f"{host} stops answering", 60.0, lambda: not _answers(operator, host))

    def nodalarc_says_so() -> bool:
        state = operator.state()
        return (
            state["session_status"] != "ready"
            or host not in {node["node_id"] for node in state["nodes"]}
            or any(host in fault for fault in no_fault_is_reported(operator))
        )

    _wait_until(f"NodalArc stops showing {host} as part of a ready session", 90.0, nodalarc_says_so)


@pytest.fixture
def session_left_working(operator: Operator, test_passed) -> Iterator[None]:
    """A resilience test that does not pass leaves a damaged session. It is deployed again."""
    running = next(session for session in operator.sessions() if session.get("active"))
    yield
    if not test_passed():
        operator.run_session(running)


def _cut_a_link_that_lasts(operator: Operator) -> tuple[str, str] | None:
    """Cut ground links, highest in the sky first, until NodalArc shows one station as faulted.

    NodalArc audits the kernel about once a minute. A link that the sky ends before the next
    audit takes its fault with it; that cut is not judged and the next link is cut.
    """
    shown = watch(operator, 6.0)
    elevation = {
        tuple(decision["pair"]): decision["elevation_deg"]
        for decision in operator.get("/api/v1/ground-link-decisions")["decisions"]
    }
    candidates = sorted(
        shown.routed_ground_links(),
        key=lambda found: (
            -max(
                elevation.get((found[0], found[1]), -90.0),
                elevation.get((found[1], found[0]), -90.0),
            )
        ),
    )
    for ground, satellite, link in candidates[:4]:
        if any(e["actuation_state"] != "clean" for e in _station_health(operator, ground)):
            continue
        interface = link_interface(link, ground)
        cut = cut_ground_terminal(ground, interface)
        print(f"cut {cut}, the server side of {ground} {interface} (linked to {satellite})")
        deadline = time.monotonic() + 150.0
        while time.monotonic() < deadline:
            if any(
                entry["actuation_state"] == "kernel_dirty"
                for entry in _station_health(operator, ground)
            ):
                return ground, interface
            still_linked = any(
                link_key(shown_link) == link_key(link) and shown_link["state"] == "active"
                for shown_link in operator.state()["links"]
            )
            if not still_linked:
                print(f"the sky ended {ground} <-> {satellite} before the kernel audit; not judged")
                break
            time.sleep(2.0)
        else:
            pytest.fail(
                f"{ground} {interface} was cut 150 s ago, NodalArc still shows the link active "
                f"and shows the station as {_station_health(operator, ground)}"
            )
    return None


def test_a_cut_ground_link_is_shown_as_a_fault_and_an_operator_repair_restores_the_truth(
    operator: Operator, session_left_working: None
) -> None:
    cut = _cut_a_link_that_lasts(operator)
    if cut is None:
        pytest.skip("did not run: every cut link was ended by the sky before a kernel audit")
    ground, interface = cut
    fault = _station_health(operator, ground)
    print(f"NodalArc shows: {fault}")
    state = operator.state()
    names = ShownNetwork([state], {}, {}, {}, None)
    with operator.terminal(ground) as terminal:
        neighbors = router_neighbors(terminal, names.nodes[ground], names.node_by_address())
    print(f"the router's neighbors while cut: {neighbors}")
    assert interface not in neighbors, (
        f"{ground} {interface} was cut and the router still holds a neighbor on it: {neighbors}"
    )

    intervention = f"operator-test-{uuid.uuid4().hex[:12]}"
    accepted = operator.post(
        "/api/v1/ops/repair",
        {
            "node_id": ground,
            "reason": "operator test: repair a ground link cut on purpose",
            "intervention_id": intervention,
        },
    )
    assert accepted["status"] == "accepted", accepted

    _wait_until(
        f"NodalArc showing {ground} clean after the repair",
        180.0,
        lambda: (
            all(entry["actuation_state"] == "clean" for entry in _station_health(operator, ground))
            and not [n for n in operator.state()["actuation_notices"] if n.get("node_id") == ground]
        ),
    )
    events = [
        event
        for event in operator.get("/api/v1/ops/events", limit=500, source="scheduler")
        if (event.get("details") or {}).get("intervention_id") == intervention
    ]
    codes = [event["code"] for event in events]
    print(f"repair events: {codes}")
    assert "OPERATOR_REPAIR_SUCCEEDED" in codes and "OPERATOR_REPAIR_FAILED" not in codes

    assert_session_is_truthful(operator)


def _session_recovers(operator: Operator) -> None:
    """NodalArc shows that the session is broken, then makes it ready again with nobody acting."""

    def shown() -> str:
        return operator.state()["session_status"]

    _wait_until("NodalArc showing the session as not ready", 120.0, lambda: shown() != "ready")
    _wait_until("the session becoming ready by itself", 420.0, lambda: shown() == "ready")


def test_a_session_recovers_when_one_node_is_replaced(
    operator: Operator, session_left_working: None
) -> None:
    """Replacing one node gets its whole server wired again, so the other nodes on that server
    lose their links too. All of them have to come back."""
    nodes = operator.state()["nodes"]
    satellites = {node["node_id"] for node in nodes if node["node_type"] == "satellite"}
    server, on_server = max(
        session_servers().items(), key=lambda entry: len(satellites.intersection(entry[1]))
    )
    victim = sorted(satellites.intersection(on_server))[0]
    print(f"ending {victim}, one of {len(on_server)} session nodes on {server}")
    kill_node(victim)
    _session_recovers(operator)
    assert_session_is_truthful(operator)


def test_a_session_recovers_when_its_nodes_move_to_other_servers(
    operator: Operator, session_left_working: None
) -> None:
    """A server NodalArc can no longer use loses its session nodes to the servers left. The
    session runs on without it, and when it returns it holds nothing of the links that moved."""
    placed = session_servers()
    movable = sorted(set(placed) - {message_bus_server()})
    if not movable:
        pytest.skip("the session runs on the one server NATS runs on")
    server = movable[-1]
    print(f"taking {server} out; it runs {len(placed[server])} of the session's nodes")
    take_server_out(server)
    try:
        _session_recovers(operator)
        moved = session_servers()
        assert server not in moved, f"{server} was out of service and still runs {moved[server]}"
        assert_session_is_truthful(operator)
    finally:
        give_server_back(server)
    _wait_until(
        f"{server} holding no NodalArc device after its nodes moved away",
        180.0,
        lambda: nodalarc_devices_on(server) == [],
    )
    assert operator.state()["session_status"] == "ready"
