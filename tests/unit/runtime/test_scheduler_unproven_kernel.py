# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""NodalArc never reports a link up when the Node Agent could not prove the kernel state.

Why a stand-in: the Node Agent answers `dirty_kernel` when a kernel write or its proof failed part
way. A cluster cannot be put in that state on demand. The stand-in is the Node Agent's reply, built
from the real protobuf messages; the Scheduler under test is the real one, driven the way production
drives it: an OME event, the next clock tick, the dispatch worker.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

from nodalarc.models.events import VisibilityEvent
from nodalarc.nats_channels import (
    actual_links_subscribe_subject,
    actuation_state_subscribe_subject,
    link_up_subject,
)
from nodalarc.proto import node_agent_pb2
from scheduler.dispatcher import Dispatcher
from scheduler.pod_locator import PodLocationMap

from tests.terminal_rate_fixtures import ANY_INTERFACE_RATES

PAIR = ("sat-p00s00", "sat-p00s01")
OTHER_PAIR = ("sat-p01s00", "sat-p01s01")
NODES = (*PAIR, *OTHER_PAIR)
SESSION = "run-unproven-kernel"
SIM_TIME = datetime(2026, 1, 1, tzinfo=UTC)


class _NodeAgent:
    """Answers the way a Node Agent does when its kernel proof of PAIR's link failed and its
    proof of every other link passed."""

    def __init__(self) -> None:
        self.link_up_requests = 0

    async def async_batch_link_up(self, request, **_kwargs):
        self.link_up_requests += 1
        results = [
            node_agent_pb2.InterfaceResult(
                node_id=interface.node_id,
                interface_name=interface.interface_name,
                success=False,
                verified=False,
                dirty_kernel=True,
                error_code=node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED,
                error_message="netem delay did not read back",
            )
            if interface.node_id in PAIR
            else node_agent_pb2.InterfaceResult(
                node_id=interface.node_id,
                interface_name=interface.interface_name,
                success=True,
                verified=True,
            )
            for interface in request.interfaces
        ]
        failed = next((result for result in results if not result.success), None)
        if failed is None:
            return node_agent_pb2.BatchLinkUpResponse(success=True, interface_results=results)
        return node_agent_pb2.BatchLinkUpResponse(
            success=False,
            dirty_kernel=True,
            error_code=failed.error_code,
            error_message=failed.error_message,
            interface_results=results,
        )


class _AgentPool:
    def __init__(self, agent: _NodeAgent) -> None:
        self._agent = agent

    def get_stub(self, _address: str) -> _NodeAgent:
        return self._agent


class _Published:
    """Records what the Scheduler publishes: the events the page and VS-API read."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, dict]] = []

    async def publish(self, subject: str, payload: bytes = b"", *_args, **_kwargs) -> None:
        self.messages.append((subject, json.loads(payload) if payload else {}))


def _scheduler(agent: _NodeAgent, published: _Published) -> Dispatcher:
    located = PodLocationMap()
    for node_id in NODES:
        located._node_of[node_id] = "server-a"
    located._agent_addrs["server-a"] = "server-a-agent"
    scheduler = Dispatcher(
        terminal_interface_names={node_id: {0: "isl0", 1: "isl1"} for node_id in NODES},
        interface_rates=ANY_INTERFACE_RATES,
        pod_locator=located,
        agent_pool=_AgentPool(agent),
        session_id=SESSION,
        wiring_generation="sha256:" + "a" * 64,
        writer_epoch=1,
        wired_sandboxes={node_id: f"sandbox-{node_id}" for node_id in (*NODES, "gs-a")},
        max_latency_age_s=1.0,
        # The session also declares one ground station; it plays no part here.
        terminal_capacities={"gs-a": 1, **dict.fromkeys(NODES, 2)},
        handover_modes={"gs-a": "bbm"},
        tracked_nodes=frozenset({"gs-a", *NODES}),
        long_delay_bounds_s={},
    )
    scheduler._js = published
    scheduler._nc = published
    return scheduler


def _link_scheduled(pair: tuple[str, str], tick: int) -> VisibilityEvent:
    return VisibilityEvent(
        sim_time=SIM_TIME + timedelta(seconds=tick),
        node_a=pair[0],
        node_b=pair[1],
        visible=True,
        scheduled=True,
        range_km=500.0,
        latency_a_to_b_ms=1.6678204759907602,
        latency_b_to_a_ms=1.6678204759907602,
        elevation_deg=45.0,
        terminal_type="optical",
        terminal_index_a=0,
        terminal_index_b=1,
        visibility_reject_reason="ok",
        unscheduled_reason=None,
    )


class NoRespondersError(Exception):
    """What the NATS client raises when no Node Agent is subscribed to the subject."""


class _RestartingNodeAgent:
    """A Node Agent mid-restart: it subscribes only after re-verifying its server's wiring, so the
    first request finds nobody listening. Once subscribed it answers with verified proof."""

    def __init__(self) -> None:
        self.link_up_requests = 0

    async def async_batch_link_up(self, request, **_kwargs):
        self.link_up_requests += 1
        if self.link_up_requests == 1:
            raise NoRespondersError("nats: no responders available for request")
        return node_agent_pb2.BatchLinkUpResponse(
            success=True,
            interface_results=[
                node_agent_pb2.InterfaceResult(
                    node_id=interface.node_id,
                    interface_name=interface.interface_name,
                    success=True,
                    verified=True,
                )
                for interface in request.interfaces
            ],
        )


async def _schedule_and_dispatch(
    scheduler: Dispatcher, agent, tick: int, pair: tuple[str, str] = PAIR
) -> None:
    """OME schedules the link at the tick; the dispatch worker reconciles toward it."""
    scheduler._running = True
    worker = asyncio.create_task(scheduler._dispatch_worker(scheduler._nc))
    requests_before = agent.link_up_requests
    await scheduler._handle_visibility_event(_link_scheduled(pair, tick))
    await scheduler._handle_clock_tick_payload(
        {
            "epoch_id": scheduler._expected_epoch_id,
            "sim_time": (SIM_TIME + timedelta(seconds=tick + 1)).isoformat(),
        }
    )
    for _ in range(200):
        if agent.link_up_requests > requests_before and scheduler._dispatch_queue.empty():
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    scheduler._dispatch_queue.put_nowait(None)
    await worker


def test_a_link_whose_node_agent_did_not_answer_is_sent_again_and_never_halts() -> None:
    agent, published = _RestartingNodeAgent(), _Published()
    scheduler = _scheduler(agent, published)

    def announced_up() -> list[str]:
        return [s for s, _ in published.messages if s == link_up_subject(SESSION)]

    async def scenario() -> None:
        await _schedule_and_dispatch(scheduler, agent, tick=0)
        assert agent.link_up_requests == 1
        assert scheduler._dispatch_blocked_reason is None, "a Node Agent restart halted dispatch"
        assert PAIR not in scheduler._actual_links, "a link nobody proved is held as actual"
        assert not announced_up(), "a link nobody proved was announced up"

        await _schedule_and_dispatch(scheduler, agent, tick=1)
        assert agent.link_up_requests == 2, "the link was not sent again"
        assert PAIR in scheduler._actual_links, "the link the Node Agent proved is not held"
        assert announced_up(), "the proven link was not announced up"

    asyncio.run(scenario())


def test_a_link_the_node_agent_could_not_prove_is_never_reported_up_and_holds_only_its_nodes() -> (
    None
):
    """The failed link's two nodes are held until their kernel is proven again. A link between
    two other nodes comes up as if nothing had failed."""
    agent, published = _NodeAgent(), _Published()
    scheduler = _scheduler(agent, published)

    async def scenario() -> None:
        await _schedule_and_dispatch(scheduler, agent, tick=0)
        assert agent.link_up_requests == 1
        await _schedule_and_dispatch(scheduler, agent, tick=1, pair=OTHER_PAIR)

    asyncio.run(scenario())

    assert agent.link_up_requests == 2, "the unproven link was commanded again before its proof"
    assert set(scheduler._actual_links) == {OTHER_PAIR}, "an unproven link is held as actual"
    announced_up = [
        (message["node_a"], message["node_b"])
        for subject, message in published.messages
        if subject == link_up_subject(SESSION)
    ]
    assert announced_up == [OTHER_PAIR], "an unproven link was announced as up"
    shown_active = {
        tuple(row["pair"])
        for subject, message in published.messages
        if subject.startswith(actual_links_subscribe_subject(SESSION).rstrip(">*"))
        for row in message["active_links"]
    }
    assert shown_active == {OTHER_PAIR}, "an unproven link was published as kernel-actual"
    retained_states = {
        message["details"]["node_id"]: message["details"]["actuation_state_after"]
        for subject, message in published.messages
        if subject.startswith(actuation_state_subscribe_subject(SESSION).removesuffix(">"))
    }
    assert retained_states == dict.fromkeys(PAIR, "kernel_dirty")
    assert scheduler._dispatch_blocked_reason is None, "one unproven link stopped every other link"
