# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The Scheduler gives each end of a link carrier while it hears the far end.

The Scheduler under test is the real one, driven the way production drives it: OME's events, clock
ticks, the routers' interface records, the dispatch worker and its own wake-ups, on a real clock.
The Node Agent is a stand-in that proves every command and keeps it with its time. The kernel's
side of each command is checked on a kernel, not here.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import pytest
from nodalarc.models.events import VisibilityEvent
from nodalarc.models.link_interfaces import LinkInterfaceState, NodeLinkInterfaces
from nodalarc.nats_channels import actual_links_subscribe_subject
from nodalarc.proto import node_agent_pb2
from scheduler.dispatcher import Dispatcher
from scheduler.pod_locator import PodLocationMap

from tests.terminal_rate_fixtures import ANY_INTERFACE_RATES

SESSION, GENERATION = "run-carriers", "sha256:" + "a" * 64
NEAR = ("sat-a", "sat-b")
FAR = ("moon", "relay")
# What the moon sends takes 0.4 s to the relay; what the relay sends takes 0.2 s to the moon.
MOON_TO_RELAY_S, RELAY_TO_MOON_S = 0.4, 0.2
NODES = (*NEAR, *FAR)
SIM = datetime(2027, 2, 19, tzinfo=UTC)
ON, OFF = node_agent_pb2.CARRIER_ON, node_agent_pb2.CARRIER_OFF


class _NodeAgent:
    """Proves every command, and keeps each entry with the time it came."""

    def __init__(self) -> None:
        # What a survey finds, by node: the entry's contact, received delay, peer and carrier.
        self.in_kernel: dict[str, dict] = {}
        self.carriers: list[tuple[float, str, int]] = []
        self.opened: list[tuple[float, str, int, int]] = []
        self.stopped: list[tuple[float, str]] = []

    @staticmethod
    def _proven(entries) -> list[node_agent_pb2.InterfaceResult]:
        return [
            node_agent_pb2.InterfaceResult(
                node_id=e.node_id, interface_name=e.interface_name, success=True, verified=True
            )
            for e in entries
        ]

    async def async_batch_link_up(self, request, **_kwargs):
        for e in request.interfaces:
            if e.stage == node_agent_pb2.LINK_UP_STAGE_OPEN:
                self.opened.append((time.monotonic(), e.node_id, e.carrier, e.peer_carrier))
        return node_agent_pb2.BatchLinkUpResponse(
            success=True, interface_results=self._proven(request.interfaces)
        )

    async def async_batch_link_down(self, request, **_kwargs):
        for e in request.interfaces:
            if e.stage == node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION:
                self.stopped.append((time.monotonic(), e.node_id))
        return node_agent_pb2.BatchLinkDownResponse(
            success=True, interface_results=self._proven(request.interfaces)
        )

    async def async_set_latency(self, request, **_kwargs):
        return node_agent_pb2.SetLatencyResponse(
            success=True,
            entry_results=[
                node_agent_pb2.LatencyResult(
                    node_id=e.node_id, interface_name=e.interface_name, success=True, verified=True
                )
                for e in request.entries
            ],
        )

    async def async_set_carrier(self, request, **_kwargs):
        for e in request.entries:
            self.carriers.append((time.monotonic(), e.node_id, e.carrier))
        return node_agent_pb2.SetCarrierResponse(
            success=True, interface_results=self._proven(request.entries)
        )

    async def async_kernel_inventory(self, request, **_kwargs):
        return node_agent_pb2.KernelInventoryResponse(
            success=True,
            entry_results=[
                node_agent_pb2.KernelInventoryEntryResult(
                    node_id=e.node_id,
                    interface_name=e.interface_name,
                    success=True,
                    verified=True,
                    **(self.in_kernel.get(e.node_id, {}) if e.survey else {}),
                )
                for e in request.entries
            ],
        )

    def get_stub(self, _address: str) -> _NodeAgent:
        return self


class _Session:
    """One Scheduler at work, its Node Agent, and what it published."""

    def __init__(self) -> None:
        self.agent = _NodeAgent()
        self.published: list[tuple[str, dict]] = []
        self.tick = 0
        located = PodLocationMap()
        for node_id in NODES:
            located._node_of[node_id] = "server-a"
        located._agent_addrs["server-a"] = "server-a-agent"
        self.scheduler = Dispatcher(
            terminal_interface_names={node_id: {0: "isl0"} for node_id in NODES},
            interface_rates=ANY_INTERFACE_RATES,
            pod_locator=located,
            agent_pool=self.agent,
            session_id=SESSION,
            wiring_generation=GENERATION,
            writer_epoch=1,
            wired_sandboxes={node_id: f"sandbox-{node_id}" for node_id in NODES},
            max_latency_age_s=100.0,
            terminal_capacities=dict.fromkeys(NODES, 1),
            handover_modes={},
            tracked_nodes=frozenset(NODES),
            long_delay_bounds_s={FAR: 1.0},
        )
        self.scheduler._js = self.scheduler._nc = self

    async def publish(self, subject: str, payload: bytes = b"", *_args, **_kwargs) -> None:
        self.published.append((subject, json.loads(payload) if payload else {}))

    async def __aenter__(self) -> _Session:
        self.scheduler._running = True
        self.worker = asyncio.create_task(self.scheduler._dispatch_worker(self))
        return self

    async def __aexit__(self, *_exc) -> None:
        self.scheduler._running = False
        self.scheduler._dispatch_queue.put_nowait(None)
        if self.scheduler._light_wakeup is not None:
            self.scheduler._light_wakeup.cancel()
        await self.worker

    async def router(self, node_id: str, *, on: bool) -> float:
        """The router turns its interface on or shuts it; returns when."""
        now = time.monotonic()
        await self.scheduler._handle_link_interfaces(
            NodeLinkInterfaces(
                session_id=SESSION,
                wiring_generation=GENERATION,
                node_id=node_id,
                hostname="server-a",
                interfaces={"isl0": LinkInterfaceState(admin_up=on, since=datetime.now(UTC))},
            )
            .model_dump_json()
            .encode()
        )
        return now

    async def ome_says(
        self, pair, *, signals=None, delays_ms=(5.0, 5.0), opens: bool = True
    ) -> None:
        """OME schedules the pair, or on a long link (``opens`` false) says what each direction
        does now, and the clock moves on by one tick."""
        event = VisibilityEvent(
            sim_time=SIM + timedelta(seconds=self.tick),
            node_a=pair[0],
            node_b=pair[1],
            visible=True,
            scheduled=True,
            range_km=1500.0,
            latency_a_to_b_ms=delays_ms[0],
            latency_b_to_a_ms=delays_ms[1],
            elevation_deg=None,
            terminal_type="optical",
            terminal_index_a=0,
            terminal_index_b=0,
            visibility_reject_reason="ok",
            unscheduled_reason=None,
            contact_opened_at=SIM + timedelta(seconds=self.tick) if signals and opens else None,
            signal_a_to_b=signals[0] if signals else None,
            signal_b_to_a=signals[1] if signals else None,
        )
        self.tick += 1
        await self.scheduler._handle_visibility_event(event)
        await self.scheduler._handle_clock_tick_payload(
            {
                "epoch_id": self.scheduler._expected_epoch_id,
                "sim_time": (SIM + timedelta(seconds=self.tick)).isoformat(),
            }
        )

    def shown(self) -> dict[tuple[str, str], tuple[bool, bool]]:
        """Each link and the carrier of its two ends, in the record the page reads."""
        prefix = actual_links_subscribe_subject(SESSION).removesuffix(">")
        last = [message for subject, message in self.published if subject.startswith(prefix)][-1]
        return {tuple(row["pair"]): tuple(row["carrier"]) for row in last["active_links"]}


FAR_DELAYS_MS = (MOON_TO_RELAY_S * 1000, RELAY_TO_MOON_S * 1000)


def test_a_shutdown_on_a_short_link_reaches_the_far_end_at_once_and_only_the_far_end() -> None:
    async def scenario() -> None:
        async with _Session() as session:
            for node_id in NEAR:
                await session.router(node_id, on=True)
            await session.ome_says(NEAR)
            await asyncio.sleep(0.05)
            assert [entry[1:] for entry in session.agent.opened] == [("sat-a", ON, ON)]

            shut = await session.router("sat-a", on=False)
            await asyncio.sleep(0.05)
            ((at, node_id, carrier),) = session.agent.carriers
            assert (node_id, carrier) == ("sat-b", OFF)
            assert at - shut < 0.05
            assert session.shown()[NEAR] == (True, False)

            await session.router("sat-a", on=True)
            await asyncio.sleep(0.05)
            assert [entry[1:] for entry in session.agent.carriers] == [
                ("sat-b", OFF),
                ("sat-b", ON),
            ]
            assert session.shown()[NEAR] == (True, True)

    asyncio.run(scenario())


def test_a_link_that_opens_to_a_shut_interface_gives_the_far_end_no_carrier() -> None:
    async def scenario() -> None:
        async with _Session() as session:
            await session.router("sat-a", on=False)
            await session.router("sat-b", on=True)
            await session.ome_says(NEAR)
            await asyncio.sleep(0.05)
            assert [entry[1:] for entry in session.agent.opened] == [("sat-a", ON, OFF)]
            assert session.shown()[NEAR] == (True, False)

    asyncio.run(scenario())


def test_each_end_of_a_long_link_hears_the_other_after_its_own_light_time() -> None:
    async def scenario() -> None:
        async with _Session() as session:
            for node_id in FAR:
                await session.router(node_id, on=True)
            await session.ome_says(FAR, signals=("opening", "opening"), delays_ms=FAR_DELAYS_MS)
            await asyncio.sleep(0.05)
            opened = max(at for at, *_ in session.agent.opened)
            assert {entry[1]: entry[2] for entry in session.agent.opened} == {
                "moon": OFF,
                "relay": OFF,
            }
            await asyncio.sleep(0.5)
            (moon_at, *moon), (relay_at, *relay) = session.agent.carriers
            assert (moon, relay) == (["moon", ON], ["relay", ON])
            assert moon_at - opened == pytest.approx(RELAY_TO_MOON_S, abs=0.05)
            assert relay_at - opened == pytest.approx(MOON_TO_RELAY_S, abs=0.05)
            assert session.shown()[FAR] == (True, True)

            # The moon's router shuts its interface for 0.1 s.
            session.agent.carriers.clear()
            shut = await session.router("moon", on=False)
            await asyncio.sleep(0.1)
            back = await session.router("moon", on=True)
            assert session.agent.carriers == [], "the relay noticed before the light arrived"
            await asyncio.sleep(0.5)
            (off_at, *off), (on_at, *on) = session.agent.carriers
            assert (off, on) == (["relay", OFF], ["relay", ON])
            assert off_at - shut == pytest.approx(MOON_TO_RELAY_S, abs=0.05)
            assert on_at - back == pytest.approx(MOON_TO_RELAY_S, abs=0.05)

    asyncio.run(scenario())


def test_the_first_moment_of_a_session_has_the_signals_on_their_way_already() -> None:
    async def scenario() -> None:
        async with _Session() as session:
            for node_id in FAR:
                await session.router(node_id, on=True)
            # The routers have been on for longer than any light time.
            await asyncio.sleep(MOON_TO_RELAY_S + 0.05)
            await session.ome_says(FAR, signals=("open", "open"), delays_ms=FAR_DELAYS_MS)
            await asyncio.sleep(0.05)
            assert {entry[1]: entry[2] for entry in session.agent.opened} == {
                "moon": ON,
                "relay": ON,
            }
            assert session.agent.carriers == []

    asyncio.run(scenario())


def test_one_direction_ends_and_the_other_goes_on() -> None:
    """The moon goes out of sight. OME says first that what the relay sends will not be received.
    The relay stops sending and still hears the moon; the moon goes deaf one light time later."""

    async def scenario() -> None:
        async with _Session() as session:
            for node_id in FAR:
                await session.router(node_id, on=True)
            await asyncio.sleep(MOON_TO_RELAY_S + 0.05)
            await session.ome_says(FAR, signals=("open", "open"), delays_ms=FAR_DELAYS_MS)
            await asyncio.sleep(0.05)
            await session.ome_says(
                FAR, signals=("open", "draining"), delays_ms=FAR_DELAYS_MS, opens=False
            )
            await asyncio.sleep(0.05)
            ((stopped_at, node_id),) = session.agent.stopped
            assert node_id == "relay"
            assert session.agent.carriers == []
            await asyncio.sleep(RELAY_TO_MOON_S)
            ((deaf_at, *deaf),) = session.agent.carriers
            assert deaf == ["moon", OFF]
            assert deaf_at - stopped_at == pytest.approx(RELAY_TO_MOON_S, abs=0.05)
            assert session.shown()[FAR] == (False, True)

    asyncio.run(scenario())


def _open_in_the_kernel(agent: _NodeAgent) -> None:
    """The far link as an earlier Scheduler left it: one open contact, both ends with carrier."""
    contact = "0@2027-02-19T00:00:00.000000Z"
    for node_id, peer, delay_ms in (
        ("moon", "relay/isl0", RELAY_TO_MOON_S * 1000),
        ("relay", "moon/isl0", MOON_TO_RELAY_S * 1000),
    ):
        agent.in_kernel[node_id] = {
            "carried_contact_id": contact,
            "receive_latency_ms": delay_ms,
            "carried_peer": peer,
            "carrier": ON,
        }


@pytest.mark.parametrize("relay_on", [True, False], ids=["nothing changed", "a router shut"])
def test_a_restarted_scheduler_goes_on_from_what_the_kernel_has(relay_on: bool) -> None:
    """It takes nothing from a link that works, whatever it has not read yet. It then acts on
    what a router did while no Scheduler was there."""

    async def scenario() -> None:
        session = _Session()
        _open_in_the_kernel(session.agent)
        await session.scheduler._adopt_long_delay_state()
        await session.scheduler._publish_actual_links()
        async with session:
            await session.ome_says(FAR, signals=("open", "open"), delays_ms=FAR_DELAYS_MS)
            await asyncio.sleep(0.05)
            assert session.shown()[FAR] == (True, True)

            await session.router("moon", on=True)
            await session.router("relay", on=relay_on)
            await asyncio.sleep(0.05)
            assert session.agent.carriers == [], "acted before the light could have arrived"
            await asyncio.sleep(MOON_TO_RELAY_S)
            expected = [] if relay_on else [("moon", OFF)]
            assert [entry[1:] for entry in session.agent.carriers] == expected
            assert session.shown()[FAR] == (relay_on, True)
            assert session.agent.opened == session.agent.stopped == [], "the contact was reopened"

    asyncio.run(scenario())
