# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""SessionContext — encapsulates all per-session state for the VS-API.

Each SessionContext owns:
  - Satellite/GS node positions, link state, recent events
  - Almanac state (NodalPath)
  - NATS subscriptions (scoped to session_id)
  - Continuous tracer
  - Playback state
  - Stale detection
  - SQLite DB path

The VS-API holds one _active_context at a time. On session switch,
the old context is stopped (subscriptions closed, state cleared) and
a new one is started. The shared NATS connection outlives all contexts.

This class is the building block for multi-tenant support:
  - Single-user: one _active_context, swapped on switch
  - Option 1 (sidecar): one context per VS-API pod
  - Option 2 (aggregator): dict[session_id, SessionContext]
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import sqlite3
import threading
import time as _time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import nats
from nodalarc.db.queries import (
    get_metadata,
    insert_active_links,
    insert_latency_update,
    insert_link_down,
    insert_link_up,
    insert_ome_lifecycle_event,
    insert_operator_intervention_event,
    insert_snapshot,
    set_metadata,
)
from nodalarc.db.schema import create_tables
from nodalarc.explain import compose_gs_decision_timeline_sample
from nodalarc.models.decision_explanation import (
    GsDecisionReasonCount,
    GsDecisionTimelineFacts,
    PendingActuation,
)
from nodalarc.models.events import (
    OpsEvent,
    PlaybackCoverageLimit,
    PlaybackPauseReason,
    PlaybackState,
    TimeRegime,
)
from nodalarc.models.link_decisions import GroundLinkDecisionSnapshot
from nodalarc.models.link_events import LatencyUpdate, LinkDown, LinkUp
from nodalarc.models.link_interfaces import LinkEnd, NodeLinkInterfaces
from nodalarc.models.link_rules import LinkLabel
from nodalarc.models.link_state import contact_id
from nodalarc.models.ome_lifecycle import MbbTeardownLifecycleDetails
from nodalarc.models.resolved_session import (
    InterfaceRates,
    NodeKind,
    NodeRole,
    ResolvedNode,
    ResolvedSession,
    node_kind_of,
)
from nodalarc.models.scheduler_ops import (
    ActualLinkSnapshot,
    ActuationOpsDetails,
    ActuationState,
    CommandedLink,
    DrainingContact,
    current_actual_links,
    parse_actuation_state,
)
from nodalarc.models.vs_api import (
    AlmanacState,
    BodySamplesFrame,
    ContactLoss,
    DrainingDirection,
    HistoryRecordingState,
    LinkDecisionTrace,
    LinkState,
    NodeAddress,
    NodeRoutingInstance,
    NodeState,
    PublicLinkType,
    RecentEvent,
    SessionEphemerisFrame,
    StampedOpsEvent,
    StateSnapshot,
    TracedPath,
    WallClockMarking,
)
from nodalarc.nats_channels import (
    STREAM_LINK_EVENTS,
    STREAM_MI_EVENTS,
    STREAM_OME_EVENTS,
    STREAM_OPS_EVENTS,
    STREAM_SESSION_EVENTS,
    actual_links_subscribe_subject,
    actuation_state_subscribe_subject,
    almanac_event_subject,
    ground_link_decision_snapshot_subject,
    latency_update_subject,
    link_down_subject,
    link_interfaces_subscribe_subject,
    link_state_snapshot_subject,
    link_up_subject,
    ome_clock_subject,
    ome_heartbeat_subject,
    ops_subscribe_subject,
    playback_state_subject,
    session_body_samples_subject,
    session_ephemeris_subject,
)
from nodalarc.physics import PhysicsContext
from nodalarc.physics.session import session_physics
from nodalarc.platform_config import get_platform_config
from nodalarc.resolve_session import SessionResolution
from nodalarc.time_regime import TimeRegimeRecordGap, regimes_during, representative
from pydantic import ValidationError

from vs_api.history_recorder import HistoryRecorder
from vs_api.ops_log import is_operator_visible_ops_event, stamp_ops_event
from vs_api.resolved_runtime_views import routing_instances_by_node_id, routing_label

log = logging.getLogger(__name__)

STALE_THRESHOLD_S: float = 15.0
GROUND_DECISION_SAMPLE_LIMIT: int = 720
# The ended contacts with losses that the page lists, newest last.
_CONTACT_LOSSES_KEPT: int = 50


# Every state one end of a link can be in. A frame carries two per link, once a second.
_LINK_ENDS = {
    (interface_on, has_carrier): LinkEnd(interface_on=interface_on, has_carrier=has_carrier)
    for interface_on in (None, False, True)
    for has_carrier in (None, False, True)
}


class SessionInactiveError(RuntimeError):
    """A request needs the active session and none is active.

    ``detail`` is public lifecycle text fixed in source, never failure detail.
    """

    def __init__(self, detail: str = "") -> None:
        super().__init__(f"No active session: {detail}" if detail else "No active session")


class SessionClockPendingError(RuntimeError):
    """The session's sim time is needed and its clock has not reported yet."""

    def __init__(self) -> None:
        super().__init__("The session clock has not reported its sim time yet")


def _interfaces_and_carriers(
    links: Iterable[CommandedLink | DrainingContact],
) -> dict[tuple[str, str], tuple[tuple[str, str], tuple[bool, bool]]]:
    """Each link's interfaces, and whether each end hears the far end, by its ordered pair and in
    that order."""
    found = {}
    for link in links:
        first, second = sorted(zip(link.pair, link.interfaces, link.carrier, strict=True))
        found[(first[0], second[0])] = ((first[1], second[1]), (first[2], second[2]))
    return found


class SessionContext:
    """Per-session state container with NATS subscription lifecycle.

    start(nc, mode) creates JetStream subscriptions on the shared NATS
    connection. stop() unsubscribes all and clears state. The context
    does NOT own or close the NATS connection.
    """

    def __init__(
        self,
        session_id: str,
        *,
        resolution: SessionResolution,
        source_id: str,
        history_path: Path | None,
    ) -> None:
        if not session_id:
            log.error("FATAL: SessionContext created with empty session_id")
            raise ValueError("session_id is required")
        if not isinstance(resolution, SessionResolution):
            raise TypeError("resolution must be a SessionResolution")
        if not source_id:
            raise ValueError("source_id must be non-empty")

        self.session_id = session_id
        self.session_file = ""
        self.session_source_id = source_id
        self.session_resolution = resolution
        resolved = resolution.resolved
        platform = self._platform_config()
        self.routing_stack = routing_label(resolved)
        self.constellation_name = resolved.session.name

        # Load GS elevation map and beam falloff
        self.gs_elevation_map: dict[str, float] = self._load_gs_elevation_map(resolved)
        (
            self._node_addresses_by_id,
            self._node_primary_prefix_by_id,
        ) = self._build_node_network_identity_map(resolution)
        # The routing instances every participant runs; other nodes have none.
        self._routing_instances_by_node_id = routing_instances_by_node_id(resolved)
        self._role_by_node_id = resolved.node_roles()
        self._kind_by_node_id = {
            node.node_id: node_kind_of(node.placement_frame) for node in resolved.nodes
        }
        self._tenant_by_node_id = {node.node_id: node.tenant_id for node in resolved.nodes}
        self._resolved_static_nodes_by_id = self._build_resolved_static_node_states(
            resolved,
            addresses_by_id=self._node_addresses_by_id,
            primary_prefix_by_id=self._node_primary_prefix_by_id,
            min_elevation_by_id=self.gs_elevation_map,
            routing_instances_by_node_id=self._routing_instances_by_node_id,
            role_by_node_id=self._role_by_node_id,
        )
        self._link_class_by_pair = _link_classes_by_pair(resolved)
        self._interface_rates = resolved.interface_terminal_rates()
        self.beam_falloff_exponent: float = platform.vs_api_visual_beam_falloff_exponent

        # Wall-clock actuation-latency contract (platform vs_api_actuation_*) — the
        # in_flight -> faulted bound the explanation composer carries.
        self.actuation_expected_latency_ms: float = platform.vs_api_actuation_expected_latency_ms
        self.actuation_fault_after_ms: float = platform.vs_api_actuation_fault_after_ms

        # This session run's history recording, or None when the run is not
        # recorded. A recording that fails stops and says why in its error,
        # which every history read reports.
        self.history: HistoryRecorder | None = (
            HistoryRecorder(
                history_path,
                session_id=self.session_id,
                max_bytes=platform.vs_api_history_max_bytes,
                max_pending_writes=platform.vs_api_history_queue_max_writes,
            )
            if history_path is not None
            else None
        )

        # Positions for this session come from the ephemeris files its
        # resolution recorded; a VS-API image with other data refuses the
        # session here, as OME does.
        self._physics: PhysicsContext | None = session_physics(resolved)
        self._init_runtime_state()
        self._seed_resolved_static_nodes()

    def _init_runtime_state(self) -> None:
        """Initialize all runtime state fields. Called by __init__ and
        _init_state_only. Single source of truth — adding a field here
        covers both production and test paths.
        """
        self.state_lock = threading.Lock()
        if not hasattr(self, "_node_addresses_by_id"):
            self._node_addresses_by_id = {}
        if not hasattr(self, "_node_primary_prefix_by_id"):
            self._node_primary_prefix_by_id = {}
        if not hasattr(self, "_resolved_static_nodes_by_id"):
            self._resolved_static_nodes_by_id = {}
        if not hasattr(self, "_link_class_by_pair"):
            self._link_class_by_pair = {}
        self.nodes: dict[str, NodeState] = {}
        self.links: dict[str, LinkState] = {}
        self.link_decision_traces: dict[str, LinkDecisionTrace] = {}
        # Latest GroundLinkDecisionSnapshot from the OME — the operator-facing
        # surface for "why isn't pair X scheduled?" Carries
        # visibility_reject_reason for every pair the OME considered
        # plus unscheduled_reason for visible-but-unallocated pairs.
        # None until the first snapshot lands.
        self.latest_ground_link_decision_snapshot: GroundLinkDecisionSnapshot | None = None
        self.ground_decision_samples_by_gs: dict[str, deque] = {}
        self.recent_events: list[RecentEvent] = []
        self.contact_losses: list[ContactLoss] = []
        # OME's time-control record, from its latest PlaybackState; empty until one arrives.
        self.time_regimes: tuple[TimeRegime, ...] = ()
        # The latest judgment of the continuous trace's result, by its start, kept when OME's
        # record no longer reaches back to the start of that result.
        self._trace_wall_clock: tuple[str, WallClockMarking] | None = None
        # Unknown until the session clock reports it; no reader substitutes
        # wall time for it.
        self.sim_time: str | None = None
        self.playback_paused: bool = False
        # OME's own pause at the end of the ephemeris data: its reason and the data's limit.
        self.playback_pause_reason: PlaybackPauseReason | None = None
        self.playback_coverage: PlaybackCoverageLimit | None = None
        self.playback_speed: float = 1.0
        self.playback_achieved: float | None = None
        self.pacing_degraded: bool = False
        # Engine-stamped wall clock from the same ClockTick as sim_time:
        # the two are stamped at one instant, so comparing them shows the
        # TRUE engine sim/wall relationship. Stamping wall at serve time
        # instead would bake delivery latency into the comparison and
        # display a permanent fake 1-2 s lag on a perfect engine.
        self.tick_wall_time: str | None = None
        self.last_clock_tick_wall_time: float = 0.0
        self.last_link_event_wall_time: float = 0.0
        # Heartbeats: engine liveness while paused (no ClockTicks flow
        # then). Keeps staleness honest in both directions and carries
        # the engine wall stamp so the wall display shows the real
        # sim/wall divergence while sim is frozen.
        self.heartbeat_wall_time: str | None = None
        self.last_heartbeat_wall_time: float = 0.0
        self.last_snapshot_seq: int = 0
        self.cached_ephemeris: SessionEphemerisFrame | None = None
        self.cached_body_samples: BodySamplesFrame | None = None
        self.cached_ephemeris_obj: object | None = None
        self.almanac_lock = threading.Lock()
        self.almanac: AlmanacState = AlmanacState()
        self.continuous_tracer = None
        # Serializes starting, stopping and tearing down the continuous trace.
        self.trace_lock = asyncio.Lock()
        self.session_ops_events: deque[StampedOpsEvent] = deque(maxlen=500)
        self.actuation_notices_by_key: dict[tuple[str, str], dict] = {}
        self.actuation_latest_by_node: dict[tuple[str, str], dict] = {}
        # Recoverable kernel-actual + pending state per Scheduler instance, replace-not-
        # merge per instance, from the retained ActualLinkSnapshot. value = {"generation":
        # str, "snapshot": ActualLinkSnapshot, "ends": dict[ordered pair, (interfaces, carriers)
        # in the pair's order], "pending": dict[ordered pair, pending_since], "emitted_at":
        # datetime, "received_at": datetime}. links_in_kernel() turns "ends" into kernel-actual
        # truth (NOT ctx.links, OME's model);
        # pending_actuation() turns "pending" into the Scheduler-owned divergence clock.
        # "received_at" (VS-API wall clock at receipt) + "emitted_at" (Scheduler publish
        # clock) give skew-free divergence age without cross-pod NTP drift.
        self.actual_links_by_instance: dict[str, dict] = {}
        # What each node's router last did with its link interfaces, from the retained records its
        # Node Agent publishes.
        self.router_interfaces: dict[str, NodeLinkInterfaces] = {}
        # Recorded sessions open their link history with the kernel-actual links.
        # _history_baseline_after_seq is the link-stream sequence of the newest
        # LinkUp or LinkDown published before the link-event subscriptions existed;
        # None until those subscriptions exist.
        self._history_baseline_after_seq: int | None = None
        self._history_baseline_recorded = False
        # True once the history file is found to hold this run already: VS-API
        # restarted during the recording, so its links open a resumed block.
        self._history_resumed = False
        self._subscriptions: list = []
        self._subscriber_task: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._ephemeris_received = False
        self._snapshot_received = False
        self._stopped = False

    def _kind_of(self, node_id: str) -> NodeKind:
        """The resolved kind of a node the ephemeris names."""
        kind = self._kind_by_node_id.get(node_id)
        if kind is None:
            raise ValueError(
                f"session ephemeris names node {node_id!r}, which the resolved session does not"
            )
        return kind

    def _tenant_of(self, node_id: str) -> str:
        """The resolved tenant of a node the ephemeris names."""
        tenant = self._tenant_by_node_id.get(node_id)
        if tenant is None:
            raise ValueError(
                f"session ephemeris names node {node_id!r}, which the resolved session does not"
            )
        return tenant

    def _role_of(self, node_id: str) -> NodeRole:
        """The resolved routing role of a node the ephemeris names."""
        role = self._role_by_node_id.get(node_id)
        if role is None:
            raise ValueError(
                f"session ephemeris names node {node_id!r}, which the resolved session does not"
            )
        return role

    def _init_state_only(self) -> None:
        """Initialize for tests that don't need a session config file.
        Sets identity fields to test defaults, then calls the shared
        runtime state initializer.
        """
        self.session_id = "test"
        self.session_file = ""
        self.session_source_id = "test"
        self.session_resolution = None
        self.routing_stack = "test"
        self.constellation_name = "test"
        self.gs_elevation_map = {}
        self._node_addresses_by_id = {}
        self._node_primary_prefix_by_id = {}
        self._resolved_static_nodes_by_id = {}
        self._link_class_by_pair = {}
        self._interface_rates = {}
        self._routing_instances_by_node_id = {}
        self._role_by_node_id = {}
        self._kind_by_node_id = {}
        self._tenant_by_node_id = {}
        self.history = None
        self.beam_falloff_exponent = 2.0
        self.actuation_expected_latency_ms = 250.0
        self.actuation_fault_after_ms = 1200.0
        self._physics = None
        self._init_runtime_state()

    def is_ready(self) -> bool:
        return self._ready.is_set()

    def _check_ready(self) -> None:
        """Set ready only when BOTH ephemeris and snapshot have been received.

        Prevents ghost snapshot race: if a stale snapshot from the
        dying old OME arrives before the new OME publishes its
        ephemeris, we don't declare ready on ghost data.
        """
        if self._ephemeris_received and self._snapshot_received and not self._ready.is_set():
            self._ready.set()
            log.info(
                "SessionContext ready (ephemeris + snapshot): session_id=%s",
                self.session_id,
            )

    async def start(self, nc: nats.NATS, mode: Literal["switch", "recovery"]) -> None:
        """Start NATS subscriptions on the shared connection.

        mode="switch": DeliverPolicy.NEW — only messages published after
            subscription. Avoids stale retained snapshots from previous OME.
        mode="recovery": DeliverPolicy.LAST_PER_SUBJECT — recovers current
            state of an already-running simulation after VS-API restart.
        """
        if self._stopped:
            raise RuntimeError("Cannot start a stopped SessionContext")
        self._record_history("session metadata", self._open_history)

        self._subscriber_task = asyncio.create_task(
            self._subscriber_loop(nc, mode),
            name=f"session-subscriber-{self.session_id}",
        )
        log.info(
            "SessionContext started: session_id=%s mode=%s",
            self.session_id,
            mode,
        )

    async def stop(self) -> None:
        """Stop all NATS subscriptions and clear state.

        Cleanup is in the subscriber task's finally block — cancelling
        the task triggers it. Timeout of 15s prevents hanging if NATS
        is unreachable (9 subscriptions × ~2s each worst case).
        """
        async with self.trace_lock:
            self._stopped = True
            if self.continuous_tracer is not None:
                await self.continuous_tracer.stop()
                self.continuous_tracer = None
        if self._subscriber_task and not self._subscriber_task.done():
            self._subscriber_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._subscriber_task), timeout=15.0)
            except asyncio.CancelledError, TimeoutError:
                log.warning(
                    "SessionContext stop timed out after 15s — %d subscriptions may be orphaned",
                    len(self._subscriptions),
                )
        # The recording ends after its last handler: the queued writes are applied
        # and the file is closed.
        if self.history is not None:
            await asyncio.to_thread(self.history.close)
        # Clear state after subscriptions are gone
        with self.state_lock:
            self.nodes.clear()
            self.links.clear()
            self.recent_events.clear()
        with self.almanac_lock:
            self.almanac = AlmanacState()
        self.session_ops_events.clear()
        log.info(
            "SessionContext stopped: session_id=%s, %d subscriptions cleaned",
            self.session_id,
            len(self._subscriptions),
        )

    def is_stale(self) -> bool:
        """True when NO engine signal has arrived within the threshold.

        Heartbeats count as liveness: a paused engine publishes no
        ClockTicks but proves it is alive once per second, so a healthy
        pause never reads STALE — while an engine that died mid-pause
        still does, because its heartbeats stop too.
        """
        signals = (
            self.last_clock_tick_wall_time,
            self.last_link_event_wall_time,
            self.last_heartbeat_wall_time,
        )
        if all(s == 0.0 for s in signals):
            return False
        return (_time.monotonic() - max(signals)) > STALE_THRESHOLD_S

    async def _subscriber_loop(self, nc: nats.NATS, mode: str) -> None:
        """Main NATS subscription loop. Cleanup in finally block."""
        from nats.js.api import DeliverPolicy

        js = nc.jetstream()
        sid = self.session_id

        # Retained subjects (ephemeris, playback, link snapshot) always use
        # LAST_PER_SUBJECT. These are published once at OME startup and retained
        # in JetStream with MaxMsgsPerSubject=1. In switch mode, the OME restarts
        # before VS-API subscribes — NEW would miss the retained messages.
        state_policy = DeliverPolicy.LAST_PER_SUBJECT

        try:
            # Subscribe to all session-scoped subjects
            self._subscriptions.append(
                await js.subscribe(
                    session_ephemeris_subject(sid),
                    stream=STREAM_SESSION_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=state_policy,
                    cb=self._on_session_ephemeris,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    session_body_samples_subject(sid),
                    stream=STREAM_SESSION_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=state_policy,
                    cb=self._on_body_samples,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    playback_state_subject(sid),
                    stream=STREAM_SESSION_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=state_policy,
                    cb=self._on_playback_state,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    link_state_snapshot_subject(sid),
                    stream=STREAM_LINK_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=state_policy,
                    cb=self._on_link_state_snapshot,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    ground_link_decision_snapshot_subject(sid),
                    stream=STREAM_LINK_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=state_policy,
                    cb=self._on_ground_link_decision_snapshot,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    link_up_subject(sid),
                    stream=STREAM_LINK_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.NEW,
                    cb=self._on_link_up,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    link_down_subject(sid),
                    stream=STREAM_LINK_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.NEW,
                    cb=self._on_link_down,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    latency_update_subject(sid),
                    stream=STREAM_LINK_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.NEW,
                    cb=self._on_latency_update,
                )
            )
            if self.history is not None:
                await self._start_history_baseline(js, self.history)
            self._subscriptions.append(
                await js.subscribe(
                    ome_clock_subject(sid),
                    stream=STREAM_OME_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.NEW,
                    cb=self._on_clock_tick,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    ome_heartbeat_subject(sid),
                    stream=STREAM_OME_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.NEW,
                    cb=self._on_heartbeat,
                )
            )
            try:
                self._subscriptions.append(
                    await js.subscribe(
                        almanac_event_subject(sid),
                        stream=STREAM_MI_EVENTS,
                        ordered_consumer=True,
                        deliver_policy=DeliverPolicy.NEW,
                        cb=self._on_almanac,
                    )
                )
            except Exception as exc:
                log.info("NODALARC_MI stream not available (MI disabled): %s", exc)
            self._subscriptions.append(
                await js.subscribe(
                    ops_subscribe_subject(sid),
                    stream=STREAM_OPS_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.NEW,
                    cb=self._on_session_ops_event,
                )
            )
            # Per-GS actuation STATE on NODALARC_LINKS (MaxMsgsPerSubject=1), recovered
            # via LAST_PER_SUBJECT so the full health roster is rebuilt on (re)subscribe.
            # The ops subscription above (NEW) is the live audit log and misses the
            # Scheduler's one-time startup clean roster; this retained subject closes
            # that recovery gap. Health roster only — no event-log/persist side effects.
            self._subscriptions.append(
                await js.subscribe(
                    actuation_state_subscribe_subject(sid),
                    stream=STREAM_LINK_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.LAST_PER_SUBJECT,
                    cb=self._on_actuation_state,
                )
            )
            # Per-instance kernel-actual link set on NODALARC_LINKS (MaxMsgsPerSubject=1),
            # recovered via LAST_PER_SUBJECT. This is the Scheduler's verified _actual_links
            # ("kernel actual"), the only recoverable source of which pairs the kernel
            # actually has up — LinkUp/LinkDown (NEW) do not survive a resubscribe, so
            # without this the explanation composer falls back to the OME LinkStateSnapshot
            # and masks scheduled-but-unactuated pairs as connected.
            self._subscriptions.append(
                await js.subscribe(
                    link_interfaces_subscribe_subject(sid),
                    stream=STREAM_LINK_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.LAST_PER_SUBJECT,
                    cb=self._on_link_interfaces,
                )
            )
            self._subscriptions.append(
                await js.subscribe(
                    actual_links_subscribe_subject(sid),
                    stream=STREAM_LINK_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.LAST_PER_SUBJECT,
                    cb=self._on_actual_links,
                )
            )

            log.info(
                "SessionContext subscribed: session_id=%s, %d subjects, policy=%s",
                sid,
                len(self._subscriptions),
                mode,
            )

            # Keep alive until cancelled
            while not self._stopped:
                await asyncio.sleep(1)

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.error("SessionContext subscriber error: %s", exc)
            raise
        finally:
            for sub in self._subscriptions:
                try:
                    await asyncio.wait_for(sub.unsubscribe(), timeout=2.0)
                except TimeoutError:
                    log.warning("Unsubscribe timed out for session %s", sid)
                except Exception as exc:
                    log.warning("Failed to unsubscribe: %s", exc)
            self._subscriptions.clear()
            log.info("SessionContext subscriptions cleaned: session_id=%s", sid)

    async def _start_history_baseline(self, js, history: HistoryRecorder) -> None:
        """Find where this recording starts. A failure stops recording, never live state."""
        try:
            self._history_baseline_after_seq = await self._last_link_transition_seq(js)
        except Exception as exc:
            history.stop("failed to find where recording starts", exc)

    async def _last_link_transition_seq(self, js) -> int:
        """Link-stream sequence of the newest LinkUp or LinkDown for this session.

        Called once the LinkUp and LinkDown subscriptions exist: every transition
        at or below this sequence was published before recording began and has no
        row. Zero when the session has published no transition yet.
        """
        from nats.js.errors import NotFoundError

        newest = 0
        for subject in (link_up_subject(self.session_id), link_down_subject(self.session_id)):
            try:
                last = await js.get_last_msg(STREAM_LINK_EVENTS, subject)
            except NotFoundError:
                # The subscription above proved the stream exists, so NotFound means
                # this subject has no message: no transition of this kind yet.
                continue
            newest = max(newest, last.seq)
        return newest

    def _record_history_baseline(
        self, msg, snap: ActualLinkSnapshot, pairs: frozenset[tuple[str, str]]
    ) -> None:
        """Record the kernel-actual links once, when this session's recording starts or resumes.

        LinkUp and LinkDown rows exist only from subscription on. The Scheduler
        publishes its kernel-actual set after the transitions that change it, so
        the first set published after the newest unrecorded transition already
        reflects every unrecorded transition. Every later transition arrives as its
        own row. An earlier set is skipped: it can still list a link whose unrecorded
        LinkDown followed it.
        """
        after_seq = self._history_baseline_after_seq
        if self.history is None or self._history_baseline_recorded or after_seq is None:
            return
        if msg.metadata.sequence.stream <= after_seq:
            return
        self._history_baseline_recorded = True
        if not pairs:
            return

        def write(conn: sqlite3.Connection) -> None:
            if snap.sim_time is None:
                raise ValueError(
                    f"ActualLinkSnapshot from {snap.scheduler_instance_id} has no sim_time"
                )
            insert_active_links(
                conn,
                sorted(pairs),
                session_id=self.session_id,
                sim_time=snap.sim_time,
                wall_time=snap.emitted_at,
                # The writer thread opened the file before this write: a file that
                # already held this run means VS-API restarted during the recording.
                reason="recording_resumed" if self._history_resumed else "recording_start",
            )

        self._record_history("links active where recording starts", write)

    # ------------------------------------------------------------------
    # NATS message handlers
    # ------------------------------------------------------------------

    async def _on_session_ephemeris(self, msg) -> None:
        from nodalarc.models.events import SessionEphemeris

        try:
            eph = SessionEphemeris.model_validate_json(msg.data)
        except ValidationError as exc:
            log.warning(
                "Ignoring schema-incompatible retained SessionEphemeris on %s; "
                "waiting for OME to publish the current ephemeris: %s",
                msg.subject,
                exc,
            )
            return
        self.cached_ephemeris_obj = eph
        self.cached_ephemeris = SessionEphemerisFrame.model_validate(eph.model_dump())
        self._propagate_positions_from_time(eph.sim_time.isoformat())
        if not self._ephemeris_received:
            self._ephemeris_received = True
            log.info("SessionContext ephemeris received: session_id=%s", self.session_id)
            self._check_ready()

    async def _on_body_samples(self, msg) -> None:
        try:
            self.cached_body_samples = BodySamplesFrame.model_validate_json(msg.data)
        except ValidationError as exc:
            log.warning(
                "Ignoring schema-incompatible retained BodySamples on %s; "
                "waiting for OME to publish the current window: %s",
                msg.subject,
                exc,
            )

    async def _on_playback_state(self, msg) -> None:
        playback = PlaybackState.model_validate_json(msg.data)
        with self.state_lock:
            # OME publishes from two threads, so a message can arrive after a newer one. Its
            # current regime started earlier than the one held: it describes the past, and
            # neither its state nor its record replaces the newer ones.
            if (
                self.time_regimes
                and playback.time_regimes[-1].started_at < self.time_regimes[-1].started_at
            ):
                log.debug(
                    "Dropping a PlaybackState whose current regime started at %s, before the "
                    "held one's %s",
                    playback.time_regimes[-1].started_at.isoformat(),
                    self.time_regimes[-1].started_at.isoformat(),
                )
                return
            self.playback_paused = playback.state == "paused"
            self.playback_pause_reason = playback.reason
            self.playback_coverage = playback.coverage
            self.time_regimes = playback.time_regimes

    async def _on_clock_tick(self, msg) -> None:
        data = json.loads(msg.data)
        sim_time_str = data.get("sim_time")
        if not sim_time_str:
            log.error("Malformed ClockTick — missing sim_time: %s", data)
            raise ValueError("ClockTick missing sim_time")
        wall_time_str = data.get("wall_time")
        if not wall_time_str:
            # The model makes wall_time mandatory. Tolerating its absence
            # here would silently re-enable the serve-time fallback and
            # resurrect the fake Sim/Wall lag the same-instant pair fixed.
            log.error("Malformed ClockTick — missing wall_time: %s", data)
            raise ValueError("ClockTick missing wall_time")
        self._propagate_positions_from_time(sim_time_str)
        with self.state_lock:
            self.playback_speed = data.get("compression_ratio", 1.0)
            self.playback_achieved = data.get("achieved_ratio")
            self.pacing_degraded = data.get("pacing_degraded", False)
            self.tick_wall_time = wall_time_str
            self.last_clock_tick_wall_time = _time.monotonic()

    async def _on_heartbeat(self, msg) -> None:
        """Engine liveness during pause — see HeartbeatTick."""
        data = json.loads(msg.data)
        wall_time_str = data.get("wall_time")
        if not wall_time_str:
            log.error("Malformed HeartbeatTick — missing wall_time: %s", data)
            raise ValueError("HeartbeatTick missing wall_time")
        with self.state_lock:
            self.heartbeat_wall_time = wall_time_str
            self.last_heartbeat_wall_time = _time.monotonic()

    def engine_now(self) -> datetime:
        """Now on OME's wall clock: its freshest stamp plus the time since that stamp arrived,
        on this process's monotonic clock. Rejected alternative: this server's wall clock, which
        differs from OME's server's by their clock offset; a measurement judged against OME's
        record of time controls must stand on OME's clock."""
        if self.last_heartbeat_wall_time > self.last_clock_tick_wall_time:
            stamp, received = self.heartbeat_wall_time, self.last_heartbeat_wall_time
        else:
            stamp, received = self.tick_wall_time, self.last_clock_tick_wall_time
        if stamp is None:
            raise SessionClockPendingError()
        return datetime.fromisoformat(stamp) + timedelta(seconds=_time.monotonic() - received)

    def judge_wall_clock(
        self, measured_from: datetime, measured_until: datetime | None
    ) -> WallClockMarking:
        """Whether a wall-clock measurement over the interval ran at the emulated world's speed,
        from OME's time-control record (``nodalarc.time_regime``). A change OME published within
        the NATS delivery time before the interval's end reaches this process after it; the
        continuous trace's result is judged again on every state frame (``rejudged_trace``)."""
        try:
            during = regimes_during(measured_from, measured_until, self.time_regimes)
        except TimeRegimeRecordGap:
            return WallClockMarking(representative=None, regimes=[])
        return WallClockMarking(representative=representative(during), regimes=during)

    def rejudged_trace(self, traced: TracedPath) -> TracedPath:
        """The continuous trace's result judged on OME's latest record. Once the record no longer
        reaches back to the result's start, the last judgment stands. Caller holds
        ``state_lock``."""
        verdict = self.judge_wall_clock(traced.measured_from, traced.measured_until)
        key = f"{traced.src_node}|{traced.dst_node}|{traced.traced_at}"
        if verdict.representative is None and self._trace_wall_clock is not None:
            kept_key, kept = self._trace_wall_clock
            if kept_key == key:
                verdict = kept
        self._trace_wall_clock = (key, verdict)
        return traced.model_copy(update={"wall_clock": verdict})

    def engine_wall_time(self) -> str | None:
        """Freshest engine wall stamp: the last ClockTick's during play,
        the last heartbeat's during pause. Sim freezes during pause while
        wall advances — that divergence is real and must display."""
        if self.last_heartbeat_wall_time > self.last_clock_tick_wall_time:
            return self.heartbeat_wall_time
        return self.tick_wall_time

    async def _on_link_state_snapshot(self, msg) -> None:
        from nodalarc.models.link_state import CarrierState, LinkStateSnapshot

        self.last_link_event_wall_time = _time.monotonic()
        try:
            snapshot = LinkStateSnapshot.model_validate_json(msg.data)
        except Exception as exc:
            log.error("FATAL: Failed to parse LinkStateSnapshot: %s", exc)
            raise

        if snapshot.snapshot_seq <= self.last_snapshot_seq:
            log.warning(
                "Stale snapshot seq=%d (last=%d) — discarding",
                snapshot.snapshot_seq,
                self.last_snapshot_seq,
            )
            return
        new_links: dict[str, LinkState] = {}
        new_traces: dict[str, LinkDecisionTrace] = {}
        for link in snapshot.links:
            if link.carrier == CarrierState.UP:
                missing = [
                    field
                    for field in (
                        "latency_a_to_b_ms",
                        "latency_b_to_a_ms",
                        "range_km",
                        "interface_a",
                        "interface_b",
                    )
                    if getattr(link, field) in (None, "")
                ]
                if missing:
                    raise ValueError(
                        "LinkStateSnapshot active link "
                        f"{link.node_a}<->{link.node_b} is missing required "
                        f"authoritative field(s): {', '.join(missing)}"
                    )
                key = _link_key(link.node_a, link.node_b)
                public_link_type = self._public_link_type(link.node_a, link.node_b)
                terminal_rates = self._link_terminal_rates(
                    link.node_a, link.interface_a, link.node_b, link.interface_b
                )
                new_links[key] = LinkState(
                    node_a=link.node_a,
                    node_b=link.node_b,
                    state="active",
                    link_type=public_link_type,
                    link_reason="",
                    latency_a_to_b_ms=link.latency_a_to_b_ms,
                    latency_b_to_a_ms=link.latency_b_to_a_ms,
                    **terminal_rates,
                    range_km=link.range_km,
                    range_sim_time=snapshot.sim_time,
                    traffic_load_pct=None,
                    interface_a=link.interface_a,
                    interface_b=link.interface_b,
                    link_rule_id=link.link_rule_id,
                    topology_mode=link.topology_mode,
                    endpoint_segments=link.endpoint_segments,
                    scheduling_state=link.scheduling_state,
                    teardown_remaining_ticks=link.teardown_remaining_ticks,
                    successor_pair=link.successor_pair,
                    contact_id=(
                        contact_id(snapshot.epoch_id, link.contact_opened_at)
                        if link.contact_opened_at is not None
                        else None
                    ),
                )
                new_traces[key] = self._trace_from_snapshot_link(
                    link,
                    snapshot,
                    link_type=public_link_type,
                )

        with self.state_lock:
            self.links.clear()
            self.links.update(new_links)
            self.link_decision_traces.clear()
            self.link_decision_traces.update(new_traces)
            self.last_snapshot_seq = snapshot.snapshot_seq

        if not self._snapshot_received:
            self._snapshot_received = True
            log.info(
                "SessionContext first snapshot: session_id=%s, %d links",
                self.session_id,
                len(self.links),
            )
            self._check_ready()

    async def _on_ground_link_decision_snapshot(self, msg) -> None:
        """Retain the latest OME GroundLinkDecisionSnapshot.

        Every pair the OME considered carries a typed
        `visibility_reject_reason` and, for visible-but-unscheduled
        pairs, an `unscheduled_reason`. Operators query the decision
        surface via `/api/v1/ground-link-decisions` to attribute "why isn't
        this link up?" without reading scheduler logs.

        Pairing with `LinkStateSnapshot` is by
        (epoch_id, snapshot_seq, sim_time), NOT by shared stream — see
        `ground_link_decision_snapshot_subject` docstring.
        """
        try:
            snapshot = GroundLinkDecisionSnapshot.model_validate_json(msg.data)
        except Exception as exc:
            log.error("FATAL: Failed to parse GroundLinkDecisionSnapshot: %s", exc)
            raise

        with self.state_lock:
            current = self.latest_ground_link_decision_snapshot
            if current is not None and snapshot.snapshot_seq <= current.snapshot_seq:
                log.warning(
                    "Stale GroundLinkDecisionSnapshot seq=%d (last=%d) — discarding",
                    snapshot.snapshot_seq,
                    current.snapshot_seq,
                )
                return
            if current is not None and snapshot.epoch_id != current.epoch_id:
                self.ground_decision_samples_by_gs.clear()
            self.latest_ground_link_decision_snapshot = snapshot
            gs_ids = sorted(snapshot.policy_audit.selection_policies)
            for gs_id in gs_ids:
                sample = compose_gs_decision_timeline_sample(gs_id=gs_id, snapshot=snapshot)
                if sample is None:
                    continue
                samples = self.ground_decision_samples_by_gs.setdefault(
                    gs_id, deque(maxlen=GROUND_DECISION_SAMPLE_LIMIT)
                )
                if samples and samples[-1].snapshot_seq == sample.snapshot_seq:
                    samples[-1] = sample
                else:
                    samples.append(sample)

    def ground_decision_timeline(
        self, gs_id: str, *, limit: int | None = None
    ) -> GsDecisionTimelineFacts | None:
        """Return the bounded observed decision window for one GS."""
        with self.state_lock:
            samples = tuple(self.ground_decision_samples_by_gs.get(gs_id, ()))
        if limit is not None and limit > 0:
            samples = samples[-limit:]
        if not samples:
            return None

        counts = Counter((sample.state, sample.reason_code) for sample in samples)
        reason_counts = tuple(
            GsDecisionReasonCount(state=state, reason_code=reason, count=count)
            for (state, reason), count in sorted(
                counts.items(), key=lambda item: (-item[1], item[0][0], item[0][1] or "")
            )
        )
        return GsDecisionTimelineFacts(
            gs_id=gs_id,
            sample_count=len(samples),
            window_started_sim_time=samples[0].sim_time,
            window_ended_sim_time=samples[-1].sim_time,
            samples=samples,
            reason_counts=reason_counts,
        )

    def _link_terminal_rates(
        self, node_a: str, interface_a: str, node_b: str, interface_b: str
    ) -> dict[str, float]:
        """Each end's own terminal transmit and receive rates, as link record fields."""
        ends: list[InterfaceRates] = []
        for node_id, interface in ((node_a, interface_a), (node_b, interface_b)):
            rates = self._interface_rates.get((node_id, interface))
            if rates is None:
                log.error(
                    "Active link end %s/%s has no resolved terminal rates", node_id, interface
                )
                raise ValueError(
                    f"active link end {node_id}/{interface} has no terminal rates in the "
                    "resolved session"
                )
            ends.append(rates)
        end_a, end_b = ends
        return {
            "transmit_mbps_a": end_a.transmit_mbps,
            "receive_mbps_a": end_a.receive_mbps,
            "transmit_mbps_b": end_b.transmit_mbps,
            "receive_mbps_b": end_b.receive_mbps,
        }

    def _open_history(self, conn: sqlite3.Connection) -> None:
        """Create or reopen this session's history file; record what it holds once."""
        create_tables(conn)
        if get_metadata(conn, session_id=self.session_id, key="session_name") is not None:
            self._history_resumed = True
            return
        for key, value in (
            ("session_name", self.constellation_name),
            ("routing_stack", self.routing_stack),
            ("source_id", self.session_source_id),
            ("start_time", datetime.now(UTC).isoformat()),
        ):
            set_metadata(conn, session_id=self.session_id, key=key, value=value)

    def history_recording_state(self) -> HistoryRecordingState | None:
        """This run's recording as the snapshot reports it; None when the run is not recorded."""
        if self.history is None:
            return None
        error = self.history.error
        return HistoryRecordingState(state="recording" if error is None else "stopped", error=error)

    def _record_history(self, what: str, write: Callable[[sqlite3.Connection], object]) -> None:
        """Queue one write to this session's history; a session not recorded writes nothing."""
        if self.history is not None:
            self.history.submit(what, write)

    def record_snapshot(self, snapshot: StateSnapshot) -> None:
        """Record one full state snapshot in this session's history."""
        self._record_history(
            "state snapshot",
            lambda conn: insert_snapshot(
                conn,
                session_id=self.session_id,
                sim_time=snapshot.sim_time,
                wall_time=snapshot.wall_time,
                snapshot_json=snapshot.model_dump_json(),
            ),
        )

    @staticmethod
    def _parse_link_event[EventT: (LinkUp, LinkDown, LatencyUpdate)](
        model: type[EventT], msg
    ) -> EventT:
        try:
            return model.model_validate_json(msg.data)
        except ValidationError:
            log.error("Malformed %s: %s", model.__name__, msg.data)
            raise

    async def _on_link_up(self, msg) -> None:
        self.last_link_event_wall_time = _time.monotonic()
        event = self._parse_link_event(LinkUp, msg)
        data = event.model_dump(mode="json")
        node_a, node_b = event.node_a, event.node_b
        key = _link_key(node_a, node_b)
        public_link_type = self._public_link_type(node_a, node_b)
        trace = self._trace_from_link_event(data, link_type=public_link_type)
        terminal_rates = self._link_terminal_rates(
            node_a, data["interface_a"], node_b, data["interface_b"]
        )
        with self.state_lock:
            self.links[key] = LinkState(
                node_a=node_a,
                node_b=node_b,
                state="active",
                link_type=public_link_type,
                link_reason=data["reason"],
                latency_a_to_b_ms=data["latency_a_to_b_ms"],
                latency_b_to_a_ms=data["latency_b_to_a_ms"],
                **terminal_rates,
                range_km=data["range_km"],
                range_sim_time=trace.authority_sim_time,
                traffic_load_pct=None,
                interface_a=data["interface_a"],
                interface_b=data["interface_b"],
                link_rule_id=data.get("link_rule_id"),
                topology_mode=data.get("topology_mode"),
                endpoint_segments=data.get("endpoint_segments"),
                contact_id=event.contact_id,
            )
            self.link_decision_traces[key] = trace
        self._notify_link_change(node_a, node_b, up=True)
        self._add_recent_event(data, "link_up")
        self._record_history(
            "LinkUp", lambda conn: insert_link_up(conn, event, session_id=self.session_id)
        )

    async def _on_link_down(self, msg) -> None:
        self.last_link_event_wall_time = _time.monotonic()
        event = self._parse_link_event(LinkDown, msg)
        data = event.model_dump(mode="json")
        node_a, node_b = event.node_a, event.node_b
        key = _link_key(node_a, node_b)
        with self.state_lock:
            # A long-delay ground pair can hold a newer contact while an earlier one still
            # drains on other terminals: the earlier contact's LinkDown leaves the newer link.
            current = self.links.get(key)
            if (
                event.contact_id is None
                or current is None
                or current.contact_id in (None, event.contact_id)
            ):
                self.links.pop(key, None)
                self.link_decision_traces.pop(key, None)
            if event.losses:
                self.contact_losses.append(
                    ContactLoss(
                        node_a=node_a,
                        node_b=node_b,
                        contact_id=event.contact_id,
                        reason=event.reason,
                        sim_time=event.sim_time,
                        wall_time=event.wall_time,
                        ends=list(event.losses),
                    )
                )
                # The page lists the latest; the history database keeps every LinkDown.
                del self.contact_losses[:-_CONTACT_LOSSES_KEPT]
        self._notify_link_change(node_a, node_b, up=False)
        self._add_recent_event(data, "link_down")
        self._record_history(
            "LinkDown", lambda conn: insert_link_down(conn, event, session_id=self.session_id)
        )

    async def _on_latency_update(self, msg) -> None:
        event = self._parse_link_event(LatencyUpdate, msg)
        data = event.model_dump(mode="json")
        node_a, node_b = event.node_a, event.node_b
        range_km = event.range_km
        if data.get("provenance") is None:
            log.error("Malformed LatencyUpdate — missing provenance: %s", data)
            raise ValueError("LatencyUpdate missing required field: provenance")
        key = _link_key(node_a, node_b)
        with self.state_lock:
            existing = self.links.get(key)
            if existing is not None:
                trace = self._trace_from_latency_update(data)
                a_to_b, b_to_a = _in_order_of(
                    existing.node_a,
                    node_a,
                    (event.latency_a_to_b_ms, event.latency_b_to_a_ms),
                )
                self.links[key] = existing.model_copy(
                    update={
                        "latency_a_to_b_ms": a_to_b,
                        "latency_b_to_a_ms": b_to_a,
                        "range_km": range_km,
                        "range_sim_time": trace.authority_sim_time,
                    }
                )
                self.link_decision_traces[key] = trace
        self._record_history(
            "LatencyUpdate",
            lambda conn: insert_latency_update(conn, event, session_id=self.session_id),
        )

    async def _on_almanac(self, msg) -> None:
        data = json.loads(msg.data)
        event_type = data.get("event_type")
        if not event_type:
            log.error("Malformed AlmanacEvent — missing event_type: %s", data)
            raise ValueError("AlmanacEvent missing event_type")
        with self.almanac_lock:
            self.almanac = self.almanac.model_copy(update={"nodalpath_active": True})
            if event_type == "table_pushed":
                self.almanac = self.almanac.model_copy(
                    update={
                        "last_topology_state_id": data.get("topology_state_id"),
                        "last_push_sim_time": data.get("sim_time"),
                        "last_push_wall_time": data.get("wall_time"),
                        "nodes_succeeded": data.get("nodes_succeeded"),
                        "nodes_failed": data.get("nodes_failed"),
                    }
                )
            elif event_type == "deviation_detected":
                self.almanac = self.almanac.model_copy(
                    update={"deviation_count": self.almanac.deviation_count + 1}
                )
            elif event_type == "recomputation_triggered":
                self.almanac = self.almanac.model_copy(
                    update={"recomputation_count": self.almanac.recomputation_count + 1}
                )

    async def _on_session_ops_event(self, msg) -> None:
        data = json.loads(msg.data)
        with self.state_lock:
            # Notices and persistence process EVERY event; the log window
            # admits only operator-visible ones — routine telemetry must
            # not evict real history from its 500 slots.
            if is_operator_visible_ops_event(data):
                self.session_ops_events.append(stamp_ops_event(data))
            self._update_actuation_notice(data)
        self._persist_operator_intervention(data)
        self._persist_ome_lifecycle_event(data)

    async def _on_actuation_state(self, msg) -> None:
        """Retained per-GS actuation state (LAST_PER_SUBJECT recovery).

        Populates the health roster ONLY. The append-only event log, operator-
        intervention persistence, and lifecycle notices are owned by
        _on_session_ops_event on the ops stream; replaying retained state must not
        re-append log entries or re-persist interventions. _update_actuation_notice
        is idempotent, so a live event arriving on both subjects is harmless.
        """
        data = json.loads(msg.data)
        with self.state_lock:
            self._update_actuation_notice(data)

    async def _on_actual_links(self, msg) -> None:
        """Retained per-instance kernel-actual + pending link set (LAST_PER_SUBJECT recovery).

        The Scheduler's ``_actual_links`` is verified kernel truth — the only
        recoverable source of which pairs the kernel ACTUALLY has up (LinkUp/LinkDown
        are NEW-delivered and don't survive a resubscribe). The same retained snapshot
        carries ``pending_pairs`` (the Scheduler-owned in_flight -> faulted clock) and
        ``emitted_at``, so the divergence timing recovers atomically with the actual set.
        We stamp ``received_at`` on receipt so ``pending_actuation`` can derive divergence
        age skew-free. Of the session's snapshots only the current one is kept, whichever
        wiring generation it names: ``current_actual_links`` picks it by writer epoch, the rule a
        restarted Scheduler uses to take over its predecessor's links. A snapshot of an earlier
        writer is a dead predecessor's and is dropped, so a stale set never over-reports
        kernel-up.
        """
        try:
            snap = ActualLinkSnapshot.model_validate_json(msg.data)
        except ValidationError as exc:
            # Retained LAST_PER_SUBJECT message: a schema-incompatible snapshot from a
            # prior-deploy Scheduler must be tolerated, not crash-looped — wait for the
            # current Scheduler to republish. Mirrors _on_session_ephemeris.
            log.warning(
                "Ignoring schema-incompatible retained ActualLinkSnapshot on %s; "
                "waiting for the Scheduler to republish: %s",
                msg.subject,
                exc,
            )
            return
        instance_id = snap.scheduler_instance_id
        if not instance_id:
            return
        pairs = frozenset(tuple(sorted((link.pair[0], link.pair[1]))) for link in snap.active_links)
        pending = {
            tuple(sorted((pp.pair[0], pp.pair[1]))): pp.pending_since
            for pp in snap.pending_pairs
            if len(pp.pair) == 2
        }
        received_at = datetime.now(UTC)
        with self.state_lock:
            peers = {
                old_instance: rec
                for old_instance, rec in self.actual_links_by_instance.items()
                if old_instance != instance_id
            }
            current = current_actual_links(
                [*(rec["snapshot"] for rec in peers.values()), snap],
                session_id=snap.session_id,
                wiring_generation=None,
            )
            if current is None:
                raise RuntimeError(f"no current snapshot among those including {instance_id}'s own")
            if current is not snap:
                log.info(
                    "Ignoring ActualLinkSnapshot of %s at writer epoch %d: %s is current at %d",
                    instance_id,
                    snap.writer_epoch,
                    current.scheduler_instance_id,
                    current.writer_epoch,
                )
                return
            for old_instance in peers:
                self.actual_links_by_instance.pop(old_instance, None)
            self.actual_links_by_instance[instance_id] = {
                "generation": snap.wiring_generation,
                "snapshot": snap,
                "ends": _interfaces_and_carriers(snap.active_links),
                "ending": _interfaces_and_carriers(snap.draining_contacts),
                "pending": pending,
                "draining": tuple(snap.draining_contacts),
                "emitted_at": snap.emitted_at,
                "received_at": received_at,
            }
        self._record_history_baseline(msg, snap, pairs)

    def links_in_kernel(self) -> dict[tuple[str, str], tuple[LinkEnd, LinkEnd]]:
        """Every link the current session's Scheduler has proven in the kernel, by ordered pair,
        with its two ends in the same order.

        Recoverable kernel truth (the Scheduler's ``_actual_links``), NOT the OME
        ``LinkStateSnapshot``. The union over instances is degenerate under single-owner-per-
        session (dead predecessors are pruned on receipt). Empty until the first
        ``ActualLinkSnapshot`` lands: an unrecovered set reports no kernel links (reads as
        in-flight/divergence), never a masked connected. Caller must hold ``state_lock``.
        """
        links = {}
        for rec in self.actual_links_by_instance.values():
            for pair, (interfaces, carrier) in rec["ends"].items():
                links[pair] = (
                    self._link_end(pair[0], interfaces[0], carrier[0]),
                    self._link_end(pair[1], interfaces[1], carrier[1]),
                )
        return links

    def with_ends(
        self, link: LinkState, in_kernel: Mapping[tuple[str, str], tuple[LinkEnd, LinkEnd]]
    ) -> LinkState:
        """``link`` with what the kernel says of its two ends now. A long link that ended still
        brings an end what was sent before. A pair the kernel holds on other terminals than OME
        names is a link still being moved: its ends have no carrier on these interfaces yet.
        Caller holds ``state_lock``."""
        in_order = link.node_a < link.node_b
        a, b = (link.node_a, link.interface_a), (link.node_b, link.interface_b)
        first, second = (a, b) if in_order else (b, a)
        pair = (first[0], second[0])
        ends = in_kernel.get(pair)
        if ends is None or not self._kernel_uses(pair, (first[1], second[1])):
            hears = self._ending_carrier(pair, (first[1], second[1]))
            ends = (self._link_end(*first, hears[0]), self._link_end(*second, hears[1]))
        end_a, end_b = ends if in_order else (ends[1], ends[0])
        return link.model_copy(update={"end_a": end_a, "end_b": end_b})

    def _kernel_uses(self, pair: tuple[str, str], interfaces: tuple[str, str]) -> bool:
        return any(
            pair in rec["ends"] and rec["ends"][pair][0] == interfaces
            for rec in self.actual_links_by_instance.values()
        )

    def _ending_carrier(
        self, pair: tuple[str, str], interfaces: tuple[str, str]
    ) -> tuple[bool, bool] | tuple[None, None]:
        """Whether each end of a link that ended still hears what was sent before; None for a
        link the kernel does not have on these interfaces."""
        for rec in self.actual_links_by_instance.values():
            held_on, carrier = rec["ending"].get(pair, (None, None))
            if held_on == interfaces:
                return carrier
        return (None, None)

    def _link_end(self, node_id: str, interface: str, carrier: bool | None) -> LinkEnd:
        record = self.router_interfaces.get(node_id)
        state = record.interfaces.get(interface) if record is not None else None
        return _LINK_ENDS[(None if state is None else state.admin_up, carrier)]

    async def _on_link_interfaces(self, msg) -> None:
        """What a node's router does with its link interfaces, as its Node Agent read the kernel.
        Each record replaces the node's last one. Retained, so a restarted VS-API knows every
        node's state from the start."""
        try:
            state = NodeLinkInterfaces.model_validate_json(msg.data)
        except ValidationError as exc:
            log.warning(
                "Ignoring schema-incompatible retained NodeLinkInterfaces on %s; waiting for the "
                "Node Agent to publish again: %s",
                msg.subject,
                exc,
            )
            return
        with self.state_lock:
            self.router_interfaces[state.node_id] = state

    def draining_directions(self) -> list[DrainingDirection]:
        """Each direction of a long-delay link still delivering after its contact ended: every
        draining end of the Scheduler's contacts is the receiver of the direction its peer sent.
        Caller holds ``state_lock``."""
        directions = []
        for rec in self.actual_links_by_instance.values():
            for contact in rec.get("draining", ()):
                node_a, node_b = contact.pair
                interface_of = dict(zip(contact.pair, contact.interfaces, strict=True))
                for end in contact.ends:
                    if end.node_id not in interface_of:
                        raise ValueError(
                            f"draining contact {contact.contact_id} of {node_a}<->{node_b} names "
                            f"an end {end.node_id} that is not on its link"
                        )
                    peer = node_b if end.node_id == node_a else node_a
                    directions.append(
                        DrainingDirection(
                            contact_id=contact.contact_id,
                            transmitter_node_id=peer,
                            transmitter_interface=interface_of[peer],
                            receiver_node_id=end.node_id,
                            receiver_interface=end.interface,
                            stopped_at=contact.stopped_at,
                            last_arrival_at=end.receives_until,
                        )
                    )
        return sorted(directions, key=lambda d: (d.transmitter_node_id, d.receiver_node_id))

    def pending_actuation(self, now: datetime) -> dict[tuple[str, str], PendingActuation]:
        """Scheduler-owned divergence timing for currently-pending pairs, skew-free.

        Caller holds ``state_lock``. ``pending_since`` is the Scheduler's origin (recovered
        from the retained ActualLinkSnapshot, so it survives a VS-API restart — unlike the
        old VS-API-observed onset). ``actuation_elapsed_ms`` is computed as
        ``(emitted_at - pending_since)`` [a Scheduler-clock delta] +
        ``(now - received_at)`` [a VS-API-clock delta]: each term is single-clock, so
        cross-pod NTP skew cancels and only NATS transit (sub-ms) is unaccounted. The union
        over instances is degenerate under single-owner-per-session; on the (degenerate)
        collision the earliest origin wins so the most-pending pair is never masked.
        """
        out: dict[tuple[str, str], PendingActuation] = {}
        for rec in self.actual_links_by_instance.values():
            emitted_at = rec["emitted_at"]
            received_at = rec["received_at"]
            for pair, since in rec.get("pending", {}).items():
                elapsed_ms = (
                    (emitted_at - since).total_seconds() + (now - received_at).total_seconds()
                ) * 1000.0
                existing = out.get(pair)
                if existing is None or since < existing.pending_since:
                    out[pair] = PendingActuation(
                        pending_since=since, actuation_elapsed_ms=max(0.0, elapsed_ms)
                    )
        return out

    def _update_actuation_notice(self, event: dict) -> None:
        if event.get("source") != "scheduler":
            return
        details = event.get("details") or {}
        node_id = details.get("node_id")
        instance_id = details.get("scheduler_instance_id")
        if not node_id or not instance_id:
            return
        after_state = parse_actuation_state(details.get("actuation_state_after"))
        after = after_state.value
        key = (instance_id, node_id)
        if event.get("code") == "ACTUATION_CLEAN":
            # Single Scheduler owner per session. A startup clean roster from a
            # new instance replaces stale per-node health from a dead instance,
            # also when the session was wired again under a new generation since.
            for old_key in list(self.actuation_latest_by_node):
                old_instance, old_node = old_key
                if old_node == node_id and old_instance != instance_id:
                    self.actuation_latest_by_node.pop(old_key, None)
                    self.actuation_notices_by_key.pop(old_key, None)
        self.actuation_latest_by_node[key] = event
        if after == "clean" or event.get("code") == "ACTUATION_CLEAN":
            self.actuation_notices_by_key.pop(key, None)
            return
        recovery = details.get("recovery_status") or {}
        notice = {
            "node_id": node_id,
            "actuation_state": after,
            "reason_code": event["code"],
            "message": event.get("message", ""),
            "since": event.get("timestamp"),
            "blocking_new_link_up": after_state != ActuationState.CLEAN,
            "affected_pairs": details.get("affected_pairs", []),
            "desired_pairs": details.get("desired_pairs", []),
            "actual_pairs": details.get("actual_pairs", []),
            "ome_visible_scheduled_pairs": details.get("ome_visible_scheduled_pairs", []),
            "recovery_status": recovery,
            "last_event": event,
        }
        self.actuation_notices_by_key[key] = notice

    def _persist_operator_intervention(self, event: dict) -> None:
        """Record an ops event that belongs to an operator intervention."""
        if not (event.get("details") or {}).get("intervention_id"):
            return

        def write(conn: sqlite3.Connection) -> None:
            ops = OpsEvent.model_validate(event)
            insert_operator_intervention_event(
                conn,
                ops,
                ActuationOpsDetails.model_validate(ops.details),
                session_id=self.session_id,
            )

        self._record_history("operator intervention event", write)

    def _persist_ome_lifecycle_event(self, event: dict) -> None:
        """Record an OME terminal-lifecycle ops event."""
        if event.get("source") != "ome" or event.get("code") != "MBB_TEARDOWN_TERMINAL":
            return

        def write(conn: sqlite3.Connection) -> None:
            ops = OpsEvent.model_validate(event)
            insert_ome_lifecycle_event(
                conn,
                ops,
                MbbTeardownLifecycleDetails.model_validate(ops.details),
                session_id=self.session_id,
            )

        self._record_history("OME lifecycle event", write)

    def build_actuation_health(self) -> dict:
        by_instance: dict[str, dict] = {}
        latest_items = list(self.actuation_latest_by_node.items())
        for (instance_id, node_id), event in latest_items:
            details = event.get("details") or {}
            hostname = details.get("hostname") or event.get("hostname", "")
            state = parse_actuation_state(details.get("actuation_state_after")).value
            inst = by_instance.setdefault(
                instance_id,
                {
                    "scheduler_instance_id": instance_id,
                    "hostname": hostname,
                    "status": "clean",
                    "nodes": [],
                },
            )
            inst["nodes"].append(
                {
                    "node_id": node_id,
                    "actuation_state": state,
                    "since": event.get("timestamp"),
                    "reason_code": event["code"],
                    "blocking_new_link_up": state != ActuationState.CLEAN.value,
                    "recovery_status": details.get("recovery_status") or {},
                    # The raw event is deliberately NOT embedded: it
                    # duplicated every fact above plus internal payloads
                    # and measured 126 KB on a healthy session of four such nodes,
                    # with no production consumer. Notices carry their
                    # own last_event for the failure path.
                }
            )
        for inst in by_instance.values():
            states = {node["actuation_state"] for node in inst["nodes"]}
            if ActuationState.KERNEL_DIRTY.value in states:
                inst["status"] = "dirty"
            elif ActuationState.ACTUATION_BLOCKED.value in states:
                inst["status"] = "degraded"
            elif ActuationState.UNKNOWN.value in states:
                inst["status"] = "unknown"
            else:
                inst["status"] = "clean"
            inst["nodes"].sort(key=lambda item: item["node_id"])
        latest_events = [event for _key, event in latest_items]
        latest_events.sort(key=lambda item: item.get("timestamp", ""))
        latest = latest_events[-1] if latest_events else {}
        details = latest.get("details") or {}
        return {
            "session_id": self.session_id,
            "wiring_generation": details.get("wiring_generation", ""),
            "scheduler_instances": sorted(
                by_instance.values(), key=lambda item: item["scheduler_instance_id"]
            ),
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _propagate_positions_from_time(self, sim_time_iso: str) -> None:
        """Compute and update all node positions from cached SessionEphemeris.

        Called on each ClockTick. Propagates satellite positions using the
        ephemeris model published by OME. Ground station positions are static.
        """
        from nodalarc.body_frames import BodyFrame
        from nodalarc.frames import GeoPosition
        from nodalarc.models.events import (
            EphemerisNodeFixed,
            EphemerisNodeKeplerian,
            EphemerisNodeTLE,
        )
        from nodalarc.orbital import OrbitalElements
        from nodalarc.physics.satellites import (
            SatelliteStates,
            analytic_satellite_states,
            orbit_model_for,
            tle_satellite_states,
        )

        if self.cached_ephemeris_obj is None:
            return

        try:
            sim_time_unix = datetime.fromisoformat(sim_time_iso).timestamp()
        except ValueError, TypeError:
            return

        ephemeris = self.cached_ephemeris_obj

        def body_frame_for(node_id: str, body_id: str) -> BodyFrame:
            frame = ephemeris.body_frames.get(body_id)
            if frame is None:
                raise ValueError(
                    f"Ephemeris node {node_id!r} references body "
                    f"{body_id!r}, but SessionEphemeris has no body frame"
                )
            return BodyFrame(
                name=frame.body_id,
                mean_radius_km=frame.mean_radius_km,
                equatorial_radius_km=frame.equatorial_radius_km,
                polar_radius_km=frame.polar_radius_km,
                gravitational_parameter_km3_s2=frame.gravitational_parameter_km3_s2,
                j2=frame.j2,
            )

        # The published elements are valid at the ephemeris epoch. VS-API turns
        # them into positions with the shared physics module, the same code OME
        # runs, one batch per central body and orbit model.
        groups: dict[tuple[str, str], list[tuple[str, OrbitalElements]]] = {}
        for node_id, node in ephemeris.nodes.items():
            if isinstance(node, EphemerisNodeKeplerian):
                groups.setdefault(
                    (node.reference_body, orbit_model_for(node.propagator)), []
                ).append(
                    (
                        node_id,
                        OrbitalElements(
                            semi_major_axis_km=node.semi_major_axis_km,
                            inclination_rad=math.radians(node.inclination_deg),
                            raan_rad=math.radians(node.raan_deg),
                            mean_anomaly_rad=math.radians(node.mean_anomaly_deg),
                            eccentricity=node.eccentricity,
                            argument_of_perigee_rad=math.radians(node.argument_of_perigee_deg),
                        ),
                    )
                )
        tle_members = [
            (node_id, node)
            for node_id, node in ephemeris.nodes.items()
            if isinstance(node, EphemerisNodeTLE)
        ]
        for node_id, node in tle_members:
            if node.reference_body != "earth":
                raise ValueError(
                    f"Ephemeris node {node_id!r} uses TLE propagation with "
                    f"reference_body={node.reference_body!r}; SGP4/TLE is Earth-only"
                )

        computed: dict[str, tuple[GeoPosition, tuple[float, float, float]]] = {}

        def record(member_ids: list[str], states: SatelliteStates) -> None:
            for row, member_id in enumerate(member_ids):
                velocity = states.velocity_fixed_km_s[row]
                computed[member_id] = (
                    states.geodetic[row],
                    (float(velocity[0]), float(velocity[1]), float(velocity[2])),
                )

        dt = sim_time_unix - ephemeris.epoch_unix
        physics = self._physics
        if (groups or tle_members) and physics is None:
            raise ValueError(
                "SessionEphemeris names satellites but this context has no session physics"
            )
        if physics is not None:
            for (body_id, model), members in groups.items():
                states = analytic_satellite_states(
                    physics,
                    body_frame=body_frame_for(members[0][0], body_id),
                    model=model,
                    elements=[elements for _node_id, elements in members],
                    phases_s=[dt] * len(members),
                    master_sim_time_unix=sim_time_unix,
                )
                record([member_id for member_id, _elements in members], states)
            if tle_members:
                states = tle_satellite_states(
                    physics,
                    body_frame=body_frame_for(tle_members[0][0], "earth"),
                    tles=[(node.tle_line_1, node.tle_line_2) for _node_id, node in tle_members],
                    master_sim_time_unix=sim_time_unix,
                )
                record([node_id for node_id, _node in tle_members], states)

        with self.state_lock:
            self.sim_time = sim_time_iso

            for node_id, node in ephemeris.nodes.items():
                if isinstance(node, (EphemerisNodeKeplerian, EphemerisNodeTLE)):
                    geo, (vel_x, vel_y, vel_z) = computed[node_id]

                    existing = self.nodes.get(node_id)
                    prefix = self._node_primary_prefix_by_id.get(
                        node_id, existing.prefix if existing else None
                    )
                    addresses = self._node_addresses_by_id.get(
                        node_id, existing.addresses if existing else ()
                    )
                    self.nodes[node_id] = NodeState(
                        node_id=node_id,
                        node_type=self._kind_of(node_id),
                        lat_deg=geo.lat_deg,
                        lon_deg=geo.lon_deg,
                        alt_km=geo.alt_km,
                        vel_x_km_s=vel_x,
                        vel_y_km_s=vel_y,
                        vel_z_km_s=vel_z,
                        plane=node.plane,
                        slot=node.slot,
                        routing_instances=self._routing_instances_by_node_id.get(node_id, ()),
                        role=self._role_of(node_id),
                        prefix=prefix,
                        addresses=addresses,
                        beam_falloff_exponent=self.beam_falloff_exponent,
                        reference_body=node.reference_body,
                        frame_id=node.frame_id,
                        tenant_id=self._tenant_of(node_id),
                        segment_id=node.segment_id,
                        local_node_id=node.local_node_id,
                        namespace=node.namespace,
                        tags=tuple(node.tags),
                    )

                elif isinstance(node, EphemerisNodeFixed):
                    existing = self.nodes.get(node_id)
                    prefix = self._node_primary_prefix_by_id.get(
                        node_id, existing.prefix if existing else None
                    )
                    addresses = self._node_addresses_by_id.get(
                        node_id, existing.addresses if existing else ()
                    )
                    self.nodes[node_id] = NodeState(
                        node_id=node_id,
                        node_type=self._kind_of(node_id),
                        lat_deg=node.lat_deg,
                        lon_deg=node.lon_deg,
                        alt_km=node.alt_km,
                        vel_x_km_s=0.0,
                        vel_y_km_s=0.0,
                        vel_z_km_s=0.0,
                        plane=None,
                        slot=None,
                        routing_instances=self._routing_instances_by_node_id.get(node_id, ()),
                        role=self._role_of(node_id),
                        prefix=prefix,
                        addresses=addresses,
                        min_elevation_deg=self.gs_elevation_map.get(node_id),
                        reference_body=node.reference_body,
                        frame_id=node.frame_id,
                        tenant_id=self._tenant_of(node_id),
                        segment_id=node.segment_id,
                        local_node_id=node.local_node_id,
                        namespace=node.namespace,
                        tags=tuple(node.tags),
                    )

    def _add_recent_event(self, event_data: dict, event_type: str) -> None:
        sim_time_raw = event_data.get("sim_time")
        if sim_time_raw is None:
            log.error("Malformed event — missing sim_time: %s", event_data)
            raise ValueError(f"Event missing sim_time: {event_type}")
        sim_time_dt = (
            datetime.fromisoformat(sim_time_raw) if isinstance(sim_time_raw, str) else sim_time_raw
        )
        node_id = event_data.get("node_id") or event_data.get("node_a")
        if not node_id:
            log.error("Malformed event — missing node_id: %s", event_data)
            raise ValueError(f"Event missing node_id: {event_type}")
        event = RecentEvent(
            sim_time=sim_time_dt,
            node_id=node_id,
            event_type=event_type,
            summary=event_data.get("reason", ""),
        )
        with self.state_lock:
            self.recent_events.append(event)
            if len(self.recent_events) > 50:
                del self.recent_events[:-50]

    def _notify_link_change(self, node_a: str, node_b: str, *, up: bool) -> None:
        if self.continuous_tracer is not None:
            self.continuous_tracer.notify_link_change(node_a, node_b, up=up)

    @property
    def stopped(self) -> bool:
        """Whether this context has begun tearing down."""
        return self._stopped

    def read_sim_time(self) -> str:
        """This session's current sim time; refused until the session clock reports it."""
        with self.state_lock:
            sim_time = self.sim_time
        if sim_time is None:
            raise SessionClockPendingError
        return sim_time

    def record_path_change(
        self, src: str, dst: str, old_hops: list[str], new_hops: list[str]
    ) -> None:
        """Add a PATH_CHANGE recent event for the traced pair."""

        def shown(hops: list[str]) -> str:
            text = " -> ".join(hops[:4])
            return f"{text} ({len(hops)} hops)" if len(hops) > 4 else text

        self._add_recent_event(
            {
                "sim_time": self.read_sim_time(),
                "node_id": src,
                "reason": f"Path {src} -> {dst}: {shown(old_hops)} => {shown(new_hops)}",
            },
            "PATH_CHANGE",
        )

    def _public_link_type(self, node_a: str, node_b: str) -> PublicLinkType:
        """The class the page shows for a link, from the session's own candidate for the pair.

        No message states a link's class. The resolved session does: a link exists only as a
        candidate of one link rule, and the rule's kind and the two endpoint segments decide
        the class. A link no candidate names is refused here; showing it under a guessed class
        would display a link the session never declared.
        """
        link_class = self._link_class_by_pair.get(_link_key(node_a, node_b))
        if link_class is None:
            raise ValueError(
                f"link {node_a}<->{node_b} is not a link candidate of the resolved session"
            )
        return link_class

    @staticmethod
    def _trace_from_snapshot_link(link, snapshot, *, link_type: str) -> LinkDecisionTrace:
        """Build an OME-authority trace from a full-state snapshot link.

        A snapshot proves OME geometry at a specific simulation time. It does
        not prove the Node Agent's applied netem value, so substrate fields are
        explicitly null instead of invented.
        """
        return LinkDecisionTrace(
            node_a=link.node_a,
            node_b=link.node_b,
            link_type=link_type,
            state="active",
            interface_a=link.interface_a,
            interface_b=link.interface_b,
            reason="link_state_snapshot",
            geometry_authority="ome",
            authority_source="link_state_snapshot",
            authority_sim_time=snapshot.sim_time,
            authority_sequence=snapshot.snapshot_seq,
            authority_age_ms=0.0,
            range_km=link.range_km,
            orbital_a_to_b_ms=link.latency_a_to_b_ms,
            orbital_b_to_a_ms=link.latency_b_to_a_ms,
            substrate_rtt_ms=None,
            substrate_one_way_ms=None,
            netem_a_to_b_ms=None,
            netem_b_to_a_ms=None,
            rtt_to_one_way_policy=None,
            link_rule_id=link.link_rule_id,
            topology_mode=link.topology_mode,
            endpoint_segments=link.endpoint_segments,
        )

    @staticmethod
    def _require_provenance(data: dict, event_type: str) -> dict:
        provenance = data.get("provenance")
        if not isinstance(provenance, dict):
            log.error("Malformed %s — provenance must be an object: %s", event_type, data)
            raise ValueError(f"{event_type} provenance must be an object")
        required = (
            "geometry_authority",
            "authority_source",
            "authority_sim_time",
            "authority_sequence",
            "authority_age_ms",
            "range_km",
            "orbital_a_to_b_ms",
            "orbital_b_to_a_ms",
            "substrate_rtt_ms",
            "substrate_one_way_ms",
            "netem_a_to_b_ms",
            "netem_b_to_a_ms",
            "rtt_to_one_way_policy",
        )
        missing = [field for field in required if field not in provenance]
        if missing:
            raise ValueError(f"{event_type} provenance missing field(s): {', '.join(missing)}")
        return provenance

    @staticmethod
    def _assert_provenance_matches_event(data: dict, provenance: dict, event_type: str) -> None:
        if abs(float(data["range_km"]) - float(provenance["range_km"])) > 1e-9:
            raise ValueError(
                f"{event_type} range_km disagrees with provenance: "
                f"event={data['range_km']} provenance={provenance['range_km']}"
            )
        for direction in ("a_to_b", "b_to_a"):
            event_ms = float(data[f"latency_{direction}_ms"])
            orbital_ms = float(provenance[f"orbital_{direction}_ms"])
            if abs(event_ms - orbital_ms) > 1e-9:
                raise ValueError(
                    f"{event_type} latency_{direction}_ms disagrees with provenance "
                    f"orbital_{direction}_ms: event={event_ms} provenance={orbital_ms}"
                )

    def _trace_from_link_event(self, data: dict, *, link_type: str) -> LinkDecisionTrace:
        provenance = self._require_provenance(data, "LinkUp")
        self._assert_provenance_matches_event(data, provenance, "LinkUp")
        return LinkDecisionTrace(
            node_a=data["node_a"],
            node_b=data["node_b"],
            link_type=link_type,
            state="active",
            interface_a=data["interface_a"],
            interface_b=data["interface_b"],
            reason=data["reason"],
            geometry_authority=provenance["geometry_authority"],
            authority_source=provenance["authority_source"],
            authority_sim_time=provenance["authority_sim_time"],
            authority_sequence=provenance["authority_sequence"],
            authority_age_ms=provenance["authority_age_ms"],
            range_km=provenance["range_km"],
            orbital_a_to_b_ms=provenance["orbital_a_to_b_ms"],
            orbital_b_to_a_ms=provenance["orbital_b_to_a_ms"],
            substrate_rtt_ms=provenance["substrate_rtt_ms"],
            substrate_one_way_ms=provenance["substrate_one_way_ms"],
            netem_a_to_b_ms=provenance["netem_a_to_b_ms"],
            netem_b_to_a_ms=provenance["netem_b_to_a_ms"],
            rtt_to_one_way_policy=provenance["rtt_to_one_way_policy"],
            link_rule_id=data.get("link_rule_id"),
            topology_mode=data.get("topology_mode"),
            endpoint_segments=data.get("endpoint_segments"),
        )

    def _trace_from_latency_update(self, data: dict) -> LinkDecisionTrace:
        provenance = self._require_provenance(data, "LatencyUpdate")
        self._assert_provenance_matches_event(data, provenance, "LatencyUpdate")
        key = _link_key(data["node_a"], data["node_b"])
        existing = self.link_decision_traces.get(key)
        if existing is None:
            raise ValueError(
                f"LatencyUpdate for {data['node_a']}<->{data['node_b']} has no existing "
                "LinkDecisionTrace"
            )
        orbital = _in_order_of(
            existing.node_a,
            data["node_a"],
            (provenance["orbital_a_to_b_ms"], provenance["orbital_b_to_a_ms"]),
        )
        netem = _in_order_of(
            existing.node_a,
            data["node_a"],
            (provenance["netem_a_to_b_ms"], provenance["netem_b_to_a_ms"]),
        )
        return LinkDecisionTrace(
            node_a=existing.node_a,
            node_b=existing.node_b,
            link_type=existing.link_type,
            state="active",
            interface_a=existing.interface_a,
            interface_b=existing.interface_b,
            reason="latency_update",
            geometry_authority=provenance["geometry_authority"],
            authority_source=provenance["authority_source"],
            authority_sim_time=provenance["authority_sim_time"],
            authority_sequence=provenance["authority_sequence"],
            authority_age_ms=provenance["authority_age_ms"],
            range_km=provenance["range_km"],
            orbital_a_to_b_ms=orbital[0],
            orbital_b_to_a_ms=orbital[1],
            substrate_rtt_ms=provenance["substrate_rtt_ms"],
            substrate_one_way_ms=provenance["substrate_one_way_ms"],
            netem_a_to_b_ms=netem[0],
            netem_b_to_a_ms=netem[1],
            rtt_to_one_way_policy=provenance["rtt_to_one_way_policy"],
            link_rule_id=existing.link_rule_id,
            topology_mode=existing.topology_mode,
            endpoint_segments=existing.endpoint_segments,
        )

    @staticmethod
    def _platform_config():
        return get_platform_config()

    @staticmethod
    def _load_gs_elevation_map(resolved) -> dict[str, float]:
        # Single owner: the resolved session derives the effective mask; the
        # display layer never re-derives what the allocator enforces.
        return resolved.effective_ground_min_elevation_by_gs()

    def _node_addr(
        *,
        purpose: Literal["router_loopback", "site_interface", "site_prefix"],
        address: str,
        interface: str | None = None,
        metric: int | None = None,
    ) -> NodeAddress:
        net = ipaddress.ip_network(address, strict=False)
        family = "ipv4" if net.version == 4 else "ipv6"
        return NodeAddress(
            purpose=purpose,
            family=family,
            address=address,
            interface=interface,
            metric=metric,
        )

    @classmethod
    def _build_node_network_identity_map(
        cls, resolution
    ) -> tuple[dict[str, tuple[NodeAddress, ...]], dict[str, str]]:
        """Build configured network identities for the node detail panels.

        These are configured addresses, not reachability claims. A route table or
        live probe is still authoritative for whether one node can reach another.
        """

        addresses_by_id: dict[str, tuple[NodeAddress, ...]] = {}
        primary_prefix_by_id: dict[str, str] = {}
        for node in resolution.resolved.nodes:
            node_addresses: list[NodeAddress] = []
            if node.interfaces is not None:
                for address in (node.interfaces.lo0.ipv4, node.interfaces.lo0.ipv6):
                    if address is None:
                        continue
                    node_addresses.append(
                        cls._node_addr(
                            purpose="router_loopback",
                            address=address,
                            interface="lo0",
                        )
                    )
                for interface_name, segment in sorted(node.interfaces.ethernet.items()):
                    for address in (segment.ipv4, segment.ipv6):
                        if address is None:
                            continue
                        node_addresses.append(
                            cls._node_addr(
                                purpose="site_interface",
                                address=address,
                                interface=interface_name,
                            )
                        )
            primary_prefix: str | None = None
            if node.originated_prefixes is not None:
                for prefix in (
                    *(node.originated_prefixes.ipv4 or ()),
                    *(node.originated_prefixes.ipv6 or ()),
                ):
                    net = ipaddress.ip_network(prefix, strict=False)
                    if net.prefixlen == 0:
                        continue
                    node_addresses.append(
                        cls._node_addr(
                            purpose="site_prefix",
                            address=prefix,
                        )
                    )
                    if primary_prefix is None and net.version == 4:
                        primary_prefix = prefix
            addresses_by_id[node.node_id] = tuple(node_addresses)
            if primary_prefix is not None:
                primary_prefix_by_id[node.node_id] = primary_prefix

        return addresses_by_id, primary_prefix_by_id

    @staticmethod
    def _build_resolved_static_node_states(
        resolved,
        *,
        addresses_by_id: dict[str, tuple[NodeAddress, ...]],
        primary_prefix_by_id: dict[str, str],
        min_elevation_by_id: dict[str, float],
        routing_instances_by_node_id: dict[str, tuple[NodeRoutingInstance, ...]],
        role_by_node_id: dict[str, NodeRole],
    ) -> dict[str, NodeState]:
        """Build VS-API state for resolved body-fixed nodes.

        OME publishes ephemeris only for the nodes it must schedule or propagate.
        The resolver is still authoritative for the deployed node roster, so
        body-fixed ground routers that do not participate in an access rule must
        be present in VS-API state even when OME has no ephemeris entry for them.
        """

        return {
            node.node_id: SessionContext._resolved_static_node_state(
                node,
                addresses=addresses_by_id.get(node.node_id, ()),
                prefix=primary_prefix_by_id.get(node.node_id),
                min_elevation_deg=min_elevation_by_id.get(node.node_id),
                routing_instances=routing_instances_by_node_id.get(node.node_id, ()),
                role=role_by_node_id[node.node_id],
            )
            for node in resolved.nodes
            if node.placement_frame == "surface"
        }

    @staticmethod
    def _resolved_static_node_state(
        node: ResolvedNode,
        *,
        addresses: tuple[NodeAddress, ...],
        prefix: str | None,
        min_elevation_deg: float | None,
        routing_instances: tuple[NodeRoutingInstance, ...],
        role: NodeRole,
    ) -> NodeState:
        if node.surface_position is None or node.reference_body is None:
            raise ValueError(f"resolved ground node {node.node_id!r} is missing fixed position")
        return NodeState(
            node_id=node.node_id,
            node_type=node_kind_of(node.placement_frame),
            lat_deg=node.surface_position.lat_deg,
            lon_deg=node.surface_position.lon_deg,
            alt_km=node.surface_position.alt_m / 1000.0,
            vel_x_km_s=0.0,
            vel_y_km_s=0.0,
            vel_z_km_s=0.0,
            plane=None,
            slot=None,
            routing_instances=routing_instances,
            role=role,
            prefix=prefix,
            addresses=addresses,
            min_elevation_deg=min_elevation_deg,
            reference_body=node.reference_body,
            frame_id=node.frame_id,
            tenant_id=node.tenant_id,
            segment_id=node.segment_id,
            local_node_id=node.local_node_id,
            namespace=node.namespace,
            tags=tuple(node.tags),
        )

    def _seed_resolved_static_nodes(self) -> None:
        if not self._resolved_static_nodes_by_id:
            return
        with self.state_lock:
            for node_id, node_state in self._resolved_static_nodes_by_id.items():
                self.nodes.setdefault(node_id, node_state)


# ------------------------------------------------------------------
# Module-level utilities (no state, pure functions)
# ------------------------------------------------------------------


def _in_order_of[T](target_node_a: str, source_node_a: str, values: tuple[T, T]) -> tuple[T, T]:
    """A pair of per-direction values given in a source's node order, in a target's order: the
    same order when both name the same first node, swapped when they do not. Each value belongs
    to its transmitting end."""
    return values if target_node_a == source_node_a else (values[1], values[0])


def _link_key(node_a: str, node_b: str) -> str:
    return f"{min(node_a, node_b)}:{max(node_a, node_b)}"


def _link_class(kind: LinkLabel, endpoint_segments: tuple[str, str]) -> PublicLinkType:
    """The class the page shows for a link of one rule kind between two segments."""
    if kind == "access":
        return "ground"
    if kind == "inter_body":
        return "inter_body_relay"
    segment_a, segment_b = endpoint_segments
    return "isl" if segment_a == segment_b else "inter_constellation"


def _link_classes_by_pair(resolved: ResolvedSession) -> dict[str, PublicLinkType]:
    """Each candidate pair's class. Two rules that give one pair different classes are refused."""
    classes: dict[str, PublicLinkType] = {}
    for candidate in resolved.link_candidates:
        key = _link_key(candidate.node_a, candidate.node_b)
        link_class = _link_class(candidate.kind, candidate.endpoint_segments)
        if classes.setdefault(key, link_class) != link_class:
            raise ValueError(
                f"link {candidate.node_a}<->{candidate.node_b} is a candidate of rules of "
                f"different classes: {classes[key]!r} and {link_class!r}"
            )
    return classes
