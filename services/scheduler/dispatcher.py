# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Scheduler dispatch loop — event-driven architecture with async queue.

Decision callbacks consume NATS events and produce desired link state
snapshots onto an asyncio.Queue. A background dispatch worker reads from
the queue, diffs desired vs actual, and dispatches to Node Agents.

The decision callbacks NEVER block on Node Agent I/O. The dispatch worker
NEVER blocks the NATS callback pipeline. They communicate through the
queue — the native asyncio primitive for this pattern.

_reconcile_links remains the single path to the Node Agent for link state.
LinkStateSnapshot is applied as replace-not-merge.

INVARIANT: visible=True, scheduled=False for a GS pair MUST remove the
pair from desired state. test_ome_scheduler_contract.py verifies this.

TODO(trust-gap-closure#4): Structured failure telemetry. Every trust-relevant
failure (schema incompatibility, wiring timeout, unrepresentable latency,
missing OME geometry, authority freshness violation) should publish an
OpsFailureEvent to NATS nodalarc.ops.* BEFORE raising/logging. This makes
failures queryable from VS-API /api/v1/ops/events and visible to operator
dashboards. Pre-NATS-connection failures (wiring gate timeout, checkpoint
decode) must buffer to a local file and drain on first connection.

TODO(trust-gap-closure#3): Complete dispatch extraction. The dispatch planner
(dispatch_planner.py) classifies MBB changes but _reconcile_mbb still owns
phase ordering, greedy reservation, and state mutation. The planner should
return a DispatchPlan (ordered sequence of DispatchPhase objects) that the
actuator executes. The Dispatcher should orchestrate, not plan. This makes
the full BBM/MBB phase logic testable without constructing a Dispatcher.

TODO(trust-gap-closure#6): Checkpoint lineage events. When the OME starts
a new lineage (fresh start, stale checkpoint, incompatible checkpoint), it
should publish a dedicated SessionLineageReset event before the first
snapshot or tick. The Scheduler, on receiving the event, clears
_last_snapshot_seq, _actual_links, and _desired_links, and re-enters
SUSPENDED. This prevents sequence regressions from being silent.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import time
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched
from typing import Literal

import nats
from nodalarc.models.events import (
    OPS_LOG_LEVELS,
    OpsEvent,
    OpsLevel,
    PlaybackState,
    SessionEphemeris,
    VisibilityEvent,
)
from nodalarc.models.link_decisions import GroundLinkDecisionSnapshot
from nodalarc.models.link_events import LinkDecisionProvenance, LinkEndLoss
from nodalarc.models.link_interfaces import NodeLinkInterfaces
from nodalarc.models.link_state import LinkStateSnapshot, SchedulingState
from nodalarc.models.resolved_session import InterfaceRates
from nodalarc.models.scheduler_ops import (
    ActualLinkSnapshot,
    ActuationFailureClass,
    ActuationOpsDetails,
    ActuationState,
    DrainingContact,
    DrainingLinkEnd,
    OperatorRepairCommand,
    OperatorRepairResponse,
    PendingActuationPair,
    RecoveryStatus,
    SchedulerOpsCode,
)
from nodalarc.nats_channels import (
    NATS_CONNECT_OPTIONS,
    STREAM_LINK_EVENTS,
    STREAM_OME_EVENTS,
    actual_links_subject,
    actual_links_subscribe_subject,
    actuation_state_subject,
    actuation_state_subscribe_subject,
    ground_link_decision_snapshot_subject,
    latency_update_subject,
    link_down_subject,
    link_interfaces_subscribe_subject,
    link_state_snapshot_subject,
    link_up_subject,
    nats_url,
    ome_all_subject,
    ome_clock_subject,
    ome_visibility_subject,
    ops_event_subject,
    playback_state_subject,
    scenario_inject_subject,
    scheduler_repair_subject,
    scheduling_checkpoint_subject,
    session_ephemeris_subject,
)
from nodalarc.proto import node_agent_pb2
from nodalarc.substrate.measurement_contract import RequiredSubstratePair, SubstrateMeasurement
from pydantic import ValidationError

from scheduler.actuation import (
    ActuationResult,
    EndSurvey,
    NodeActuationState,
    next_verify_time,
)
from scheduler.agent_health import AgentHealthTracker, AgentHealthTransition
from scheduler.agent_pool import AgentPool
from scheduler.contact_drain import (
    LongDelayPlan,
    due_ends,
    end_terminals,
    ends_on,
    next_close_due,
    plan_long_delay_contacts,
    recorded_hearing,
    recover_drain,
    remaining_ends,
    start_drain,
    terminals,
)
from scheduler.desired_state import (
    ActiveLinkInfo,
    desired_link,
    snapshot_row_is_up,
    stated_directions,
)
from scheduler.dispatch_actuator import (
    end_loss_records,
    open_prepared_contacts,
    prepare_long_delay_contacts,
    publish_link_down,
    record_stage_losses,
    resume_sending,
    send_authoritative_latency_updates,
    send_batch_down,
    send_batch_up,
    send_carriers,
    stage_only_records,
    survey_assigned_terminals,
    verify_long_delay_ends,
    verify_pass_kernel_inventory,
)
from scheduler.dispatch_planner import (
    choosing_nodes,
    diff_link_state,
    interface_colliding_downs,
    stage_changes,
)
from scheduler.epoch_sync import EpochSyncState
from scheduler.hearing import (
    NEVER_SENT,
    SENDING_ALWAYS,
    LinkHearing,
    RouterInterfaces,
    end_hears,
    next_change_at,
)
from scheduler.latency_compensator import LatencyCompensation, compensate_latency
from scheduler.long_delay_adoption import (
    AdoptedOpen,
    adopted_link_info,
    classify_surveyed_pair,
    ground_contacts,
)
from scheduler.node_agent_batches import LinkUpBatchPlan
from scheduler.pod_locator import PodLocationMap
from scheduler.predecessor import (
    Takeover,
    commanded_rows,
    footprint_rows,
    inherited_actual_links,
    inherited_node_state,
    predecessor_node_records,
    predecessor_snapshot,
    read_retained,
    rewired_nodes,
    still_in_kernel,
)
from scheduler.substrate_latency import (
    load_substrate_status_documents,
    resolve_substrate_rtt_ms,
    validate_required_substrate_measurements,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DispatchIntent:
    """Typed payload for the dispatch queue.

    Structurally frozen: field reassignment prevented by frozen=True.
    Dict contents are mutable by Python convention — the actuator does
    not mutate them. This is a convention boundary, not a type-level
    guarantee.

    Fields:
        desired: effective desired topology (raw desired minus overrides)
        down_reasons: reason per override-caused removal, captured at
            enqueue time. A removal OME caused carries OME's own reason, which the
            Dispatcher keeps per pair (``_link_down_reason``).
        forced_bbm_pairs: pairs that must use BBM regardless of spare
            capacity. A node that chooses a forced pair breaks first for every
            change it makes in the pass.
        sim_time: captured at enqueue time for LinkUp/LinkDown timestamps.
        source: origin for logging only — does not drive actuator behavior.
        rebaseline_counts: True for snapshot-sourced intents. The dispatch
            worker calls _rebaseline_active_counts() before reconciling.
            OR'd across drained intents to preserve the side effect.
    """

    desired: dict[tuple[str, str], ActiveLinkInfo]
    down_reasons: dict[tuple[str, str], str]
    forced_bbm_pairs: frozenset[tuple[str, str]]
    sim_time: datetime
    source: Literal["ome_event", "snapshot", "scenario", "resume", "drain", "interfaces"]
    rebaseline_counts: bool = False


# How long an orderly stop waits for the reconcile in progress to finish before
# cancelling it. Every Node Agent command is proved per entry, so a cancelled
# reconcile leaves no unproved state behind; the bound keeps a stop well inside
# the pod's termination grace period.
_WORKER_DRAIN_TIMEOUT_S = 10.0

# Links whose delays go out in one step, for each server that runs session pods. A server takes
# about 60 ms for a step, and a change that comes meanwhile waits that long.
LATENCY_UPDATES_PER_SERVER = 8


class DispatcherSuperseded(Exception):
    """The wiring authority moved to a different session/generation.

    Raised instead of the fatal halt when a fence rejection is explained
    by the authoritative lifecycle state (the wiring manifest) having
    moved past this instance — the routine end of a session switch, not
    an actuation fault. The entrypoint exits cleanly on this; the
    Operator's rollout owns replacement.
    """


class Dispatcher:
    """Event-driven topology dispatcher — NATS JetStream transport.

    Architecture: Decision Engine (NATS callbacks) and Actuator (dispatch
    worker) communicate through an asyncio.Queue. The decision callbacks
    compute desired state and put it on the queue. The dispatch worker
    reads desired state, diffs against actual, and dispatches to Node Agents.

    The decision callbacks NEVER await Node Agent I/O. The dispatch worker
    can take as long as it needs without blocking message ingestion.

    _actual_links: what the Node Agents have confirmed as active.
    Written ONLY by the dispatch worker after Node Agent ACK.
    Read by decision callbacks to build desired from actual + deltas.

    In asyncio single-threaded event loop, callbacks and worker never
    execute simultaneously between await points. No lock needed for
    _actual_links access.
    """

    def __init__(
        self,
        terminal_interface_names: Mapping[str, Mapping[int, str]],
        interface_rates: Mapping[tuple[str, str], InterfaceRates],
        pod_locator: PodLocationMap,
        agent_pool: AgentPool,
        session_id: str,
        wiring_generation: str,
        writer_epoch: int,
        wired_sandboxes: Mapping[str, str],
        max_latency_age_s: float,
        required_substrate_pairs: list[RequiredSubstratePair] | None = None,
        substrate_measurements: dict[str, SubstrateMeasurement] | None = None,
        compression_factor: int = 1,
        epsilon_ms: float = 100.0,
        terminal_capacities: Mapping[str, int] | None = None,
        handover_modes: Mapping[str, Literal["bbm", "mbb"]] | None = None,
        tracked_nodes: Collection[str] | None = None,
        rtt_to_one_way_policy: Literal["half-rtt"] = "half-rtt",
        clean_kernel_audit_interval_s: float | None = 60.0,
        now: Callable[[], datetime] | None = None,
        read_lifecycle_identity: Callable[[], tuple[str | None, tuple[str, str] | None]]
        | None = None,
        long_delay_bounds_s: Mapping[tuple[str, str], float] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._now = now if now is not None else lambda: datetime.now(UTC)
        # Drain deadlines are elapsed real time: the kernel releases queued packets on its
        # monotonic clock, at every playback speed and through a pause.
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        if long_delay_bounds_s is None:
            raise ValueError(
                "long_delay_bounds_s is required: the resolved session's long-delay links"
            )
        if terminal_capacities is None:
            log.error("FATAL: Dispatcher created with no terminal_capacities")
            raise ValueError("terminal_capacities is required")
        if handover_modes is None:
            log.error("FATAL: Dispatcher created with no handover_modes")
            raise ValueError("handover_modes is required")
        unmapped = sorted(
            pair
            for pair in long_delay_bounds_s
            if not all(node_id in terminal_capacities for node_id in pair)
        )
        if unmapped:
            raise ValueError(f"long-delay links without terminals at both nodes: {unmapped}")
        # The links the resolver classes long-delay, with the longest one-way delay it
        # bounded for each: their contacts drain at their end, and a restarted Scheduler drains
        # a contact it recovers for that long.
        self._long_delay_bounds_s = dict(long_delay_bounds_s)
        self._long_delay_pairs = frozenset(long_delay_bounds_s)
        # What each router has done with its link interfaces, and when.
        self._routers = RouterInterfaces(
            remember_s=max(self._long_delay_bounds_s.values(), default=0.0)
        )
        # When the ends' carriers were last worked out, on the monotonic clock.
        self._carriers_judged_at = float("-inf")
        # Wakes the dispatch worker when light on its way arrives (``_arm_wakeup``).
        self._light_wakeup: asyncio.Task | None = None
        # Authoritative lifecycle reader: returns (ConstellationSpec
        # status.sessionRunId | None, wiring manifest (session_id,
        # wiring_generation) | None), None meaning absent. Used only to
        # classify fatal actuation failures; None (not wired) keeps every
        # fatal failure fatal.
        self._read_lifecycle_identity = read_lifecycle_identity
        # Each node's terminal interfaces by the terminal index OME assigns
        # (ResolvedSession.terminal_interface_names). Static for the session: it names what can
        # exist, and OME says what does.
        self._terminal_interface_names = terminal_interface_names
        # Each WAN interface's own terminal rates; link shaping applies them
        # per interface, independent of the terminal at the other end.
        self._interface_rates = interface_rates
        self._loc = pod_locator
        self._pool = agent_pool
        if max_latency_age_s <= 0:
            raise ValueError("max_latency_age_s must be > 0")
        self._max_latency_age_s = max_latency_age_s
        self._compression = max(1, compression_factor)
        self._epsilon_ms = epsilon_ms
        if rtt_to_one_way_policy != "half-rtt":
            raise ValueError(f"Unsupported RTT conversion policy: {rtt_to_one_way_policy!r}")
        self._rtt_to_one_way_policy = rtt_to_one_way_policy
        if clean_kernel_audit_interval_s is not None and clean_kernel_audit_interval_s <= 0:
            raise ValueError("clean_kernel_audit_interval_s must be > 0 when set")
        self._clean_kernel_audit_interval_s = clean_kernel_audit_interval_s
        self._last_clean_kernel_audit_at = self._now()
        # What the audit under way has left to ask (``_run_due_clean_kernel_audit``).
        self._audits_left: deque[Callable[..., Awaitable[None]]] = deque()
        self._recoverable_state_heartbeat_interval_s = 60.0
        self._last_recoverable_state_heartbeat_at = self._now()
        without_terminals = sorted(set(handover_modes) - set(terminal_capacities))
        if without_terminals:
            raise ValueError(
                "nodes that state a handover mode but have no terminals OME may assign: "
                f"{without_terminals}"
            )
        invalid_modes = {
            node_id: mode for node_id, mode in handover_modes.items() if mode not in ("bbm", "mbb")
        }
        if invalid_modes:
            raise ValueError(f"Invalid handover modes: {invalid_modes}")
        # How many terminals OME may assign at each node that has any, and the handover mode
        # of each node that states scheduling. A node that states none hands over as its
        # spare terminals allow.
        self._terminal_capacities = dict(terminal_capacities)
        self._handover_modes = dict(handover_modes)
        if tracked_nodes is None:
            log.error("FATAL: Dispatcher created with no tracked_nodes")
            raise ValueError("tracked_nodes is required")
        untracked = sorted(set(tracked_nodes) - set(self._terminal_capacities))
        if untracked:
            raise ValueError(
                f"nodes that choose a link but have no terminals OME may assign: {untracked}"
            )
        # Every node that chooses at least one candidate link of the session. Each has an
        # actuation state, declared at start.
        self._tracked_nodes = frozenset(tracked_nodes)
        self._session_id = session_id
        if not wiring_generation:
            raise ValueError("wiring_generation is required")
        self._wiring_generation = wiring_generation
        # Each session node's wired sandbox as this Scheduler's wiring gate proved it: the network
        # namespaces its record describes (ActualLinkSnapshot.wired_sandboxes).
        self._wired_sandboxes = dict(wired_sandboxes)
        # The transition count of the session writer lease this instance
        # holds; every Node Agent command carries it.
        if writer_epoch < 1:
            raise ValueError(f"writer_epoch must be at least 1, got {writer_epoch}")
        self._writer_epoch = writer_epoch
        # Set when another Scheduler took over the session; run() then raises
        # DispatcherSuperseded once it has shut down.
        self._superseded_reason: str | None = None
        self._hostname = socket.gethostname()
        self._scheduler_instance_id = (
            f"{self._hostname}-{os.getpid()}-{int(self._now().timestamp() * 1000)}"
        )
        self._js = None
        self._nc = None

        # Session-scoped NATS subjects
        self._subj_visibility = ome_visibility_subject(session_id)
        self._subj_clock = ome_clock_subject(session_id)
        self._subj_ome_all = ome_all_subject(session_id)
        self._subj_ephemeris = session_ephemeris_subject(session_id)
        self._subj_playback = playback_state_subject(session_id)
        self._subj_checkpoint = scheduling_checkpoint_subject(session_id)
        self._subj_link_snapshot = link_state_snapshot_subject(session_id)
        self._subj_link_decisions = ground_link_decision_snapshot_subject(session_id)
        self._subj_link_up = link_up_subject(session_id)
        self._subj_link_down = link_down_subject(session_id)
        self._subj_latency = latency_update_subject(session_id)
        self._subj_repair = scheduler_repair_subject(session_id)

        # Decision engine state: what SHOULD be active (based on OME events).
        # Written ONLY by callbacks. Snapshots replace entirely. Events modify
        # incrementally. The queue carries copies to the dispatch worker.
        self._desired_links: dict[tuple[str, str], ActiveLinkInfo] = {}

        # Latest GroundLinkDecisionSnapshot from OME. Stored passively and
        # paired with LinkStateSnapshot to explain divergence from OME authority.
        # Reset to None on each Scheduler start; rebuilt from NATS
        # subscription (Direction 4: state derived from authority, not
        # local invention).
        self._latest_decision_snapshot: GroundLinkDecisionSnapshot | None = None

        # Parallel OME-view dict: the OME's stated truth for each pair
        # the OME has spoken about. Used by the C-A subset invariant
        # repro test to detect divergence from ``_desired_links``.
        #
        # Lifecycle:
        #   - Construction: incremental from VisibilityEvent; full
        #     replacement from LinkStateSnapshot.
        #   - Reset: cleared on Scheduler SUSPENDED → playing
        #     transition; rebuilt from the first post-resume snapshot.
        #   - Memory bound: per-pair, bounded by the constellation's
        #     pair count (configured at session start).
        #   - Multi-replica: each Scheduler replica
        #     computes ``_ome_view`` from its own NATS subscription.
        #     Replicas see the same events and converge to the same
        #     view. The C-A repro asserts per-replica.
        #   - Tuple shape mirrors event_diff's GroundVisibilityState
        #     and LinkStateSnapshot's gs_state for direct comparison:
        #     (visible: bool, scheduled: bool, sched_state: SchedulingState).
        self._ome_view: dict[tuple[str, str], tuple[bool, bool, SchedulingState]] = {}

        # Why OME does not link each pair this Scheduler still holds a link for: OME's own
        # stated reason, kept from the message that carried it until the link's LinkDown is
        # published. Bounded by the links held.
        self._leaving_reasons: dict[tuple[str, str], str] = {}

        # Actuator state: what IS active (confirmed by Node Agent).
        # Written ONLY by the dispatch worker after Node Agent ACK.
        self._actual_links: dict[tuple[str, str], ActiveLinkInfo] = {}
        # Earlier contacts of a ground pair still draining on their own terminals after the
        # pair's next pass opened on others, by (pair, contact id). Each closes on its own.
        self._overlapping: dict[tuple[tuple[str, str], str], ActiveLinkInfo] = {}

        # Scheduler-owned in_flight -> faulted clock: per-pair wall-clock origin of a
        # desired-but-not-kernel-actual pair, captured at fold time. value =
        # (pending_since, epoch_id, snapshot_seq). The Scheduler owns this because it
        # owns actuation (explainability Ownership Boundaries); VS-API used to derive it
        # from when it observed a snapshot — an end-to-end measure that mismatched the
        # actuation bound and reset on VS-API restart. Published on ActualLinkSnapshot.
        self._pending_since: dict[tuple[str, str], tuple[datetime, int, int]] = {}

        # Set when a membership change is detected, cleared only after a SUCCESSFUL
        # publish. A publish that raises (swallowed at the reconcile finally so it never
        # masks the in-flight dispatch exception) leaves this True, so the next reconcile
        # re-publishes even with no further membership change — otherwise a dropped
        # convergence publish would strand a converged pair in VS-API's retained pending
        # set, where it ages past fault_after_ms and falsely renders faulted-red.
        self._actual_links_publish_dirty: bool = False

        # How many links hold an assigned terminal at each node now, for O(1) spare-terminal
        # checks. Re-baselined from _actual_links on every LinkStateSnapshot.
        self._active_count: dict[str, int] = {}

        self._last_latencies: dict[tuple[str, str], tuple[float, float]] = {}
        self._current_sim_time: datetime | None = None
        self._running = False
        # Set by stop(); run() waits on it instead of polling _running.
        self._stop_requested = asyncio.Event()
        self._last_snapshot_seq: int = 0
        self._last_snapshot_sim_time: datetime | None = None
        self._required_substrate_pairs = list(required_substrate_pairs or [])
        self._substrate_by_direction: dict[str, SubstrateMeasurement] = dict(
            substrate_measurements or {}
        )
        self._last_substrate_reload: datetime | None = None
        self._substrate_v1 = None  # cached Kubernetes client (config loaded once)
        self._dispatch_blocked_reason: str | None = None

        # Epoch id of the most recent applied LinkStateSnapshot. Used
        # together with _last_snapshot_seq and _last_snapshot_sim_time
        # to enforce the pairing contract between LinkStateSnapshot and
        # GroundLinkDecisionSnapshot (see paired_decision_snapshot below).
        self._last_snapshot_epoch_id: int = 0

        # Control plane state: scenario overrides. Values are reason strings.
        # Mutated only by _on_scenario_command on the main event loop.
        self._override_pairs: dict[tuple[str, str], str] = {}
        self._override_nodes: dict[str, str] = {}

        # Ground links currently in MBB teardown state (held for overlap).
        # Used by the safety check to identify teardown-expired removals.
        self._teardown_pairs: set[tuple[str, str]] = set()

        # Visibility batching state owned by the Scheduler epoch lifecycle.
        # Reverse seeks can legitimately make master sim_time decrease across
        # epochs; the epoch boundary resets these fields before new-epoch
        # VisibilityEvents are accepted.
        self._pending_visibility_events: list[VisibilityEvent] = []
        self._last_visibility_sim_time: datetime | None = None

        # Epoch synchronization — only active during Tier 2 seek.
        # The Scheduler starts UNSUSPENDED. It receives snapshots and
        # dispatches immediately. SUSPENDED is entered ONLY when the OME
        # publishes PlaybackState(state="seeking"), signaling a sim_time
        # discontinuity that requires fresh ephemeris + snapshot before
        # dispatch can resume safely.
        self._epoch_sync = EpochSyncState()
        self._watchdog_task: asyncio.Task | None = None
        self._scenario_sub = None
        self._repair_sub = None

        # Actuation truth of each node that chooses links. OME authority changes never clear
        # this state; only read-only kernel proof or explicit operator repair can.
        now_value = self._now()
        self._node_actuation: dict[str, NodeActuationState] = {
            node_id: NodeActuationState(node_id=node_id, since=now_value)
            for node_id in sorted(self._tracked_nodes)
        }
        self._stale_link_infos: dict[tuple[str, str], ActiveLinkInfo] = {}
        self._pending_fold_diagnostics: list[dict] = []
        self._active_repair_tasks: set[asyncio.Task] = set()
        self._repair_original_states: dict[str, NodeActuationState] = {}
        self._max_kernel_verify_attempts = 5
        # Re-prove cadence when the prover itself is unreachable (agent
        # restart/rollout). Short and fixed: recovery should land within
        # seconds of the agent answering, and these retries never consume
        # verify attempts.
        self._transport_retry_delay_s = 10
        # Backoff for re-proving against an agent judged DOWN by the
        # sliding-window health tracker - fast retries are for agents
        # expected back in seconds, not for hammering a dead one.
        self._degraded_transport_retry_delay_s = 60
        self._agent_health = AgentHealthTracker()
        # Serializes normal reconciliation and explicit operator repair. The
        # Scheduler must never have two concurrent writers to Node Agent or
        # _actual_links for the same node.
        self._actuation_lock = asyncio.Lock()

        # Queue: decision engine / control plane → actuator (dispatch worker)
        self._dispatch_queue: asyncio.Queue[DispatchIntent | None] = asyncio.Queue()

    # Backward compat: tests that reference _active_links
    @property
    def _active_links(self) -> dict[tuple[str, str], ActiveLinkInfo]:
        return self._actual_links

    @property
    def _suspended(self) -> bool:
        return self._epoch_sync.suspended

    @_suspended.setter
    def _suspended(self, value: bool) -> None:
        self._epoch_sync.suspended = value

    @property
    def _expected_epoch_id(self) -> int:
        return self._epoch_sync.expected_epoch_id

    @_expected_epoch_id.setter
    def _expected_epoch_id(self, value: int) -> None:
        self._epoch_sync.expected_epoch_id = value

    @property
    def _playback_playing_received(self) -> bool:
        return self._epoch_sync.playback_playing_received

    @_playback_playing_received.setter
    def _playback_playing_received(self, value: bool) -> None:
        self._epoch_sync.playback_playing_received = value

    @property
    def _epoch_deps_met(self) -> dict[str, bool]:
        return self._epoch_sync.deps_met

    @_epoch_deps_met.setter
    def _epoch_deps_met(self, value: dict[str, bool]) -> None:
        self._epoch_sync.deps_met = value

    @property
    def _buffered_snapshot(self) -> LinkStateSnapshot | None:
        return self._epoch_sync.buffered_snapshot

    @_buffered_snapshot.setter
    def _buffered_snapshot(self, value: LinkStateSnapshot | None) -> None:
        self._epoch_sync.buffered_snapshot = value

    @property
    def _stale(self) -> bool:
        return self._epoch_sync.stale

    @_stale.setter
    def _stale(self, value: bool) -> None:
        self._epoch_sync.stale = value

    def _rebaseline_active_counts(self) -> None:
        """Re-derive incremental counters from _actual_links (source of truth).

        Called on every LinkStateSnapshot to bound any drift from lost ACKs.
        O(actual_links) — runs at snapshot frequency (every 5 sim-seconds),
        not at tick frequency.
        """
        self._active_count.clear()
        held = [*self._actual_links, *(key[0] for key in self._overlapping)]
        for pair in held:
            for node_id in pair:
                self._active_count[node_id] = self._active_count.get(node_id, 0) + 1

    def _note_ome_statement(
        self, pair: tuple[str, str], *, linked: bool, reason: str | None, keep_existing: bool
    ) -> None:
        """Keep OME's stated reason for not linking a pair while this Scheduler holds a link
        for it. A VisibilityEvent states the pair's change and replaces what is kept. A
        decision snapshot states every pair at once and fills in only what no event stated."""
        if linked or reason is None:
            self._leaving_reasons.pop(pair, None)
        elif pair in self._actual_links or pair in self._desired_links:
            if keep_existing:
                self._leaving_reasons.setdefault(pair, reason)
            else:
                self._leaving_reasons[pair] = reason

    def _link_down_reason(self, pair: tuple[str, str]) -> str:
        """Why a link goes down: OME's stated reason for a pair it no longer wants,
        ``seek`` for a link the session left behind at a seek, or ``terminals_reassigned``
        for a link OME keeps on other terminals.

        ``not_in_ome_snapshot`` says OME's snapshot stopped listing the link before OME's
        reason for it reached this Scheduler. That happens after a Scheduler restart and
        when a snapshot outruns the event of its own tick. Rejected alternative: a fixed
        word such as "vis_lost", which stated a cause OME never gave.
        """
        return self._leaving_reasons.get(pair, "not_in_ome_snapshot")

    def _choosing_nodes(self, pair: tuple[str, str]) -> tuple[str, ...]:
        return choosing_nodes(pair, stating_nodes=self._handover_modes)

    def _spare_terminals(self, node_id: str) -> int:
        return self._terminal_capacities[node_id] - self._active_count.get(node_id, 0)

    def _increment_active_counts(self, pair: tuple[str, str]) -> None:
        """O(1) increment after a successful LinkUp ACK."""
        if pair not in self._actual_links:
            return
        for node_id in pair:
            self._active_count[node_id] = self._active_count.get(node_id, 0) + 1

    def _decrement_active_counts(
        self, pair: tuple[str, str], info: ActiveLinkInfo | None = None
    ) -> None:
        """O(1) decrement after a successful LinkDown ACK."""
        if info is None:
            info = self._actual_links.get(pair)
        if not info:
            return
        for node_id in pair:
            self._active_count[node_id] = max(0, self._active_count.get(node_id, 0) - 1)

    @_active_links.setter
    def _active_links(self, value: dict[tuple[str, str], ActiveLinkInfo]) -> None:
        self._actual_links = value

    def _reset_epoch_local_authority(self) -> None:
        """Clear OME-authority state that cannot cross a seek epoch boundary."""
        self._desired_links.clear()
        self._ome_view.clear()
        self._teardown_pairs.clear()
        self._latest_decision_snapshot = None
        self._leaving_reasons.clear()
        self._pending_visibility_events.clear()
        self._last_visibility_sim_time = None
        self._last_snapshot_sim_time = None
        # The old epoch's desired-but-not-actual pairs are void: their pending_since
        # references a pre-seek desire. _actual_links survives (actuator truth); the
        # first post-seek reconcile re-stamps any still-divergent pair against the new
        # epoch, so the divergence clock never carries a stale-epoch origin.
        self._pending_since.clear()

    def _discard_pending_dispatch_intents(self) -> int:
        """Best-effort cleanup of queued old-epoch intents.

        Correctness does not rely on this queue drain. The dispatch worker's
        suspended-state guard is the invariant that prevents old-epoch intents
        from reaching the actuator; this drain only reduces wasted queue work.
        """
        discarded = 0
        while True:
            try:
                intent = self._dispatch_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if intent is None:
                self._dispatch_queue.put_nowait(None)
                break
            discarded += 1
        return discarded

    def _begin_seek_epoch(self, epoch_id: int) -> bool:
        """Enter seek suspension and reset all Scheduler-owned epoch state."""
        if not self._epoch_sync.begin_seek(epoch_id):
            return False
        self._reset_epoch_local_authority()
        self._last_snapshot_epoch_id = epoch_id
        discarded = self._discard_pending_dispatch_intents()
        if discarded:
            log.info("Discarded %d queued old-epoch dispatch intents on seek", discarded)
        return True

    async def _handle_visibility_event(self, vis: VisibilityEvent) -> None:
        """Apply one OME VisibilityEvent to the Scheduler batching state.

        This is the testable body of the NATS visibility callback. Reverse
        seeks can legitimately move master sim_time backward across epochs,
        but never inside an active epoch; _begin_seek_epoch owns that reset.
        """
        if self._suspended:
            log.debug("Seek suspended — dropping VisibilityEvent for %s/%s", vis.node_a, vis.node_b)
            return

        self._note_ome_statement(
            (vis.node_a, vis.node_b),
            linked=vis.visible and vis.scheduled,
            reason=vis.unscheduled_reason if vis.visible else vis.visibility_reject_reason,
            keep_existing=False,
        )
        snap_sim = vis.sim_time

        # Flush BEFORE appending the new event. When an event from a
        # new tick arrives, all events from the previous tick are
        # complete and ready to dispatch atomically. The new event
        # then starts accumulating for its own tick.
        last_sim_time = self._last_visibility_sim_time
        pending_vis = self._pending_visibility_events
        if last_sim_time is not None and snap_sim != last_sim_time:
            delta_ms = (snap_sim - last_sim_time).total_seconds() * 1000
            if delta_ms < 0:
                raise RuntimeError(
                    "VisibilityEvent sim_time regressed outside an epoch seek: "
                    f"last={last_sim_time.isoformat()} current={snap_sim.isoformat()}"
                )
            if delta_ms > self._epsilon_ms and pending_vis:
                self._apply_events_to_desired(list(pending_vis))
                await self._assert_authority_subset_fail_loud("visibility-batch")
                await self._publish_fold_diagnostics(pending_vis[0].sim_time)
                intent = self._build_dispatch_intent(
                    sim_time=pending_vis[0].sim_time,
                    source="ome_event",
                )
                await self._dispatch_queue.put(intent)
                pending_vis.clear()

        pending_vis.append(vis)
        self._last_visibility_sim_time = snap_sim

    async def _handle_clock_tick_payload(self, data: dict) -> None:
        """Apply one OME ClockTick payload to batching/resume state."""
        tick_epoch_id = data.get("epoch_id")
        if tick_epoch_id is None:
            log.error("ClockTick missing epoch_id: %s", data)
            raise ValueError("ClockTick missing epoch_id")

        if self._suspended:
            if tick_epoch_id == self._expected_epoch_id:
                await self._try_resume_on_clock_tick(data)
            return

        tick_sim_str = data.get("sim_time")
        if not tick_sim_str:
            log.error("ClockTick missing sim_time: %s", data)
            raise ValueError("ClockTick missing sim_time")
        tick_sim_time = datetime.fromisoformat(tick_sim_str)
        self._current_sim_time = tick_sim_time

        # Flush ONLY events from sim_times strictly OLDER than this tick.
        # Events at the same sim_time as this tick may still be in flight
        # on the visibility subject (cross-subject NATS ordering is not
        # guaranteed). Flushing them now would split a tick's events
        # across two dispatch cycles, breaking break-before-make for
        # GS handovers (which emit two events at the same sim_time).
        pending_vis = self._pending_visibility_events
        if pending_vis:
            pending_sim = pending_vis[0].sim_time
            if pending_sim < tick_sim_time:
                self._apply_events_to_desired(list(pending_vis))
                await self._assert_authority_subset_fail_loud("visibility-batch")
                await self._publish_fold_diagnostics(pending_vis[0].sim_time)
                intent = self._build_dispatch_intent(
                    sim_time=pending_vis[0].sim_time,
                    source="ome_event",
                )
                await self._dispatch_queue.put(intent)
                pending_vis.clear()
                self._last_visibility_sim_time = tick_sim_time

    async def _handle_session_ephemeris(self, eph: SessionEphemeris) -> None:
        """Apply one retained/live SessionEphemeris control-plane message."""
        if eph.epoch_id == self._expected_epoch_id:
            self._epoch_sync.mark_ephemeris(eph.epoch_id)
            log.debug(
                "SessionEphemeris epoch_id=%d loaded: %d nodes",
                eph.epoch_id,
                len(eph.nodes),
            )
            await self._check_epoch_resume()
        else:
            log.debug(
                "SessionEphemeris epoch_id=%d ignored (expected %d)",
                eph.epoch_id,
                self._expected_epoch_id,
            )

    async def _handle_playback_state(self, ps: PlaybackState) -> None:
        """Apply one retained/live PlaybackState control-plane message."""
        if ps.state == "seeking" and ps.epoch_id > self._expected_epoch_id:
            # New seek — enter SUSPENDED state and clear old-epoch
            # Scheduler authority. _actual_links is actuator truth and is
            # deliberately preserved for reconciliation on resume.
            self._begin_seek_epoch(ps.epoch_id)
            if self._watchdog_task and not self._watchdog_task.done():
                self._watchdog_task.cancel()
            self._watchdog_task = asyncio.create_task(self._epoch_watchdog(ps.epoch_id))
            log.info("SUSPENDED: seeking epoch_id=%d", ps.epoch_id)
        elif ps.state == "playing" and ps.epoch_id == self._expected_epoch_id:
            self._epoch_sync.mark_playing(ps.epoch_id)
            log.debug("PlaybackState(playing, epoch_id=%d) received", ps.epoch_id)
            await self._check_epoch_resume()
        elif ps.state == "paused":
            log.debug("PlaybackState(paused, epoch_id=%d)", ps.epoch_id)

    async def _handle_link_state_snapshot(self, snapshot: LinkStateSnapshot) -> None:
        """Apply one retained/live authoritative LinkStateSnapshot."""
        if self._suspended:
            if self._epoch_sync.buffer_snapshot(snapshot):
                log.debug(
                    "Buffered LinkStateSnapshot seq=%d epoch_id=%d",
                    snapshot.snapshot_seq,
                    snapshot.epoch_id,
                )
                await self._check_epoch_resume()
            return

        desired = self._build_desired_from_snapshot(snapshot)
        if desired is not None:
            await self._assert_authority_subset_fail_loud("link-state-snapshot")
            intent = self._build_dispatch_intent(
                sim_time=snapshot.sim_time,
                source="snapshot",
                rebaseline_counts=True,
            )
            log.debug(
                "Snapshot seq=%d queued: %d links desired",
                snapshot.snapshot_seq,
                len(intent.desired),
            )
            await self._dispatch_queue.put(intent)

    def _build_dispatch_intent(
        self,
        sim_time: datetime,
        source: Literal["ome_event", "snapshot", "scenario", "resume", "drain", "interfaces"],
        rebaseline_counts: bool = False,
    ) -> DispatchIntent:
        """Build a DispatchIntent from current desired + override state.

        Computes effective desired (raw desired minus overrides), captures
        down_reasons and forced_bbm_pairs for override-caused removals at
        this instant. The actuator uses the returned intent without reading
        _override_pairs or _override_nodes.
        """
        effective = self._effective_desired_links()

        candidates = set(self._desired_links) | set(self._actual_links)

        down_reasons: dict[tuple[str, str], str] = {}
        forced_bbm: set[tuple[str, str]] = set()
        for pair in candidates:
            if pair not in effective:
                reason = self._override_pairs.get(pair)
                if not reason:
                    for nid in pair:
                        reason = self._override_nodes.get(nid)
                        if reason:
                            break
                if reason:
                    down_reasons[pair] = reason
                    forced_bbm.add(pair)

        return DispatchIntent(
            desired=effective,
            down_reasons=down_reasons,
            forced_bbm_pairs=frozenset(forced_bbm),
            sim_time=sim_time,
            source=source,
            rebaseline_counts=rebaseline_counts,
        )

    async def run(self, nc: nats.NATS | None = None, **_kwargs) -> None:
        """Main async dispatch loop — NATS JetStream subscription.

        Starts the dispatch worker as a background task, then subscribes
        to NATS events. Callbacks put desired state on the queue. The
        worker reconciles at its own pace.
        """
        self._running = True
        owns_nc = nc is None
        if nc is None:
            nc = await nats.connect(nats_url(), **NATS_CONNECT_OPTIONS)

        from nodal.logging import connect as _connect_logging

        await _connect_logging(nc)

        self._nc = nc
        self._js = nc.jetstream()
        js = self._js

        # Share NATS connection with agent pool for Node Agent dispatch
        self._pool.set_nc(nc)

        log.debug("Scheduler NATS connected")

        # --- Read retained SchedulingCheckpoint for recovery context ---
        try:
            from nats.js.errors import NotFoundError
            from nodalarc.nats_channels import (
                STREAM_SESSION_EVENTS,
            )
            from nodalarc.scheduling_checkpoint import decode_retained_scheduling_checkpoint

            # One request to the stream: the retained checkpoint, or a definite
            # "none retained" (NotFoundError). No wait for a delivery.
            try:
                ckpt_msg = await js.get_last_msg(STREAM_SESSION_EVENTS, self._subj_checkpoint)
            except NotFoundError:
                ckpt_msg = None
            if ckpt_msg is None:
                log.info("No SchedulingCheckpoint retained (fresh session)")
            else:
                ckpt = decode_retained_scheduling_checkpoint(ckpt_msg.data)
                if ckpt is None:
                    log.info(
                        "Retained SchedulingCheckpoint for session %s is incompatible "
                        "with this build; starting fresh",
                        self._session_id,
                    )
                else:
                    self._current_sim_time = ckpt.sim_time
                    log.info(
                        "Recovered SchedulingCheckpoint: sim_time=%s step=%d epoch_id=%d "
                        "snapshot_seq=%d associations=%d teardowns=%d",
                        ckpt.sim_time.isoformat(),
                        ckpt.step,
                        ckpt.epoch_id,
                        ckpt.snapshot_seq,
                        len(ckpt.associations),
                        len(ckpt.pending_teardowns),
                    )
        except Exception as exc:
            raise RuntimeError(
                "SchedulingCheckpoint recovery failed; refusing to start from unknown state"
            ) from exc

        # Load durable substrate measurement status for cross-node compensation.
        # loop-blocking-ok: startup-only — runs once before the dispatch
        # worker begins serving; nothing shares the loop yet.
        self._reload_substrate_status()
        # What the routers have done with their interfaces so far, before anything is judged by it.
        for data in await read_retained(
            js,
            stream=STREAM_LINK_EVENTS,
            subjects=link_interfaces_subscribe_subject(self._session_id),
        ):
            self._learn_interfaces(data)
        await self._publish_startup_actuation_roster(await self._take_over_from_predecessor())
        # The long-delay contacts an earlier Scheduler left in the kernel are adopted before the
        # first baseline, so it shows what the kernel carries.
        await self._adopt_long_delay_state()
        # Recoverable kernel-actual baseline for this instance: on a fresh start
        # _actual_links is empty (rebuilt by reconcile from OME snapshots), but
        # publishing it now means VS-API recovers an authoritative "this instance
        # has these pairs up" via LAST_PER_SUBJECT even before the first membership
        # change, instead of an absent subject it must guess about.
        await self._publish_actual_links()

        # Scenario injection — core NATS request/reply (not JetStream).
        # Single-owner per session: if Scheduler replicas go above 1, this
        # needs a NATS queue group or leader election. Today replicas=1.
        self._subj_scenario = scenario_inject_subject(self._session_id)
        self._scenario_sub = await nc.subscribe(self._subj_scenario, cb=self._on_scenario_command)
        self._repair_sub = await nc.subscribe(
            self._subj_repair, cb=self._on_operator_repair_command
        )
        log.debug("Scenario subscription active: %s", self._subj_scenario)
        log.debug("Operator repair subscription active: %s", self._subj_repair)

        # Start dispatch worker BEFORE subscriptions — ready to receive work
        worker_task = asyncio.create_task(self._dispatch_worker(nc))
        substrate_refresh_task = asyncio.create_task(self._substrate_refresher())

        # NOTE: No explicit catch-up pull. The SUSPENDED state machine is
        # the single source of startup state. The live LinkStateSnapshot
        # subscription below uses DeliverPolicy.LAST_PER_SUBJECT, which
        # delivers the JetStream-retained snapshot (MaxMsgsPerSubject=1)
        # immediately on subscribe. The _on_link_state_snapshot callback
        # buffers it until the SUSPENDED state machine resumes on the
        # first ClockTick(epoch_id=N) with all dependencies satisfied.

        # --- Callback-driven subscriptions ---
        # Callbacks compute desired state and put it on the dispatch queue.
        # They NEVER await Node Agent I/O. They return in microseconds.
        from nats.js.api import DeliverPolicy

        # CONCURRENCY NOTE: _pending_visibility_events is mutated by
        # _on_visibility and _on_clock_tick, which both yield control at
        # await queue.put(). Safe today because asyncio runs callbacks
        # cooperatively on one thread — no preemption between await points.
        # If this ever moves to a multi-threaded event loop, this batch must
        # be protected by an asyncio.Lock.

        async def _on_visibility(msg):
            data = json.loads(msg.data)
            try:
                vis = VisibilityEvent.model_validate(data)
            except ValidationError as exc:
                log.warning(
                    "Ignoring schema-incompatible retained VisibilityEvent on %s; "
                    "waiting for a current OME event: %s",
                    msg.subject,
                    exc,
                )
                return
            await self._handle_visibility_event(vis)

        async def _on_session_ephemeris(msg):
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
            await self._handle_session_ephemeris(eph)

        async def _on_playback_state(msg):
            try:
                ps = PlaybackState.model_validate_json(msg.data)
            except ValidationError as exc:
                log.warning(
                    "Ignoring schema-incompatible retained PlaybackState on %s; "
                    "waiting for OME to publish current playback state: %s",
                    msg.subject,
                    exc,
                )
                return
            await self._handle_playback_state(ps)

        async def _on_clock_tick(msg):
            data = json.loads(msg.data)
            await self._handle_clock_tick_payload(data)

        async def _on_link_state_snapshot(msg):
            try:
                snapshot = LinkStateSnapshot.model_validate_json(msg.data)
            except ValidationError as exc:
                log.warning(
                    "Ignoring schema-incompatible retained LinkStateSnapshot on %s; "
                    "waiting for OME to publish current snapshot: %s",
                    msg.subject,
                    exc,
                )
                return

            await self._handle_link_state_snapshot(snapshot)

        async def _on_link_interfaces(msg):
            await self._handle_link_interfaces(msg.data)

        async def _on_ground_link_decision_snapshot(msg):
            """Validate and store the latest OME ground-decision snapshot.

            The Scheduler does not mutate desired state from this payload; it
            pairs it with LinkStateSnapshot for authority checks and operator
            diagnostics. Schema mismatch is fail-loud at the payload boundary.
            """
            try:
                decision_snapshot = GroundLinkDecisionSnapshot.model_validate_json(msg.data)
            except ValidationError as exc:
                log.warning(
                    "Ignoring schema-incompatible retained GroundLinkDecisionSnapshot on %s; "
                    "waiting for OME to publish current decision snapshot: %s",
                    msg.subject,
                    exc,
                )
                return

            self._latest_decision_snapshot = decision_snapshot
            # A snapshot older than the newest event states nothing the events have not.
            newest_event = self._last_visibility_sim_time
            if newest_event is None or decision_snapshot.sim_time >= newest_event:
                for decision in decision_snapshot.decisions:
                    if not decision.visible:
                        self._note_ome_statement(
                            decision.pair,
                            linked=False,
                            reason=decision.reject_reason,
                            keep_existing=True,
                        )
                for unscheduled in decision_snapshot.unscheduled_pairs:
                    self._note_ome_statement(
                        unscheduled.pair,
                        linked=False,
                        reason=unscheduled.unscheduled_reason,
                        keep_existing=True,
                    )
            log.debug(
                "GroundLinkDecisionSnapshot seq=%d epoch_id=%d: %d decisions, %d unscheduled",
                decision_snapshot.snapshot_seq,
                decision_snapshot.epoch_id,
                len(decision_snapshot.decisions),
                len(decision_snapshot.unscheduled_pairs),
            )

        subs = []

        subscriptions = [
            (
                self._subj_ephemeris,
                STREAM_SESSION_EVENTS,
                DeliverPolicy.LAST_PER_SUBJECT,
                _on_session_ephemeris,
            ),
            (
                self._subj_playback,
                STREAM_SESSION_EVENTS,
                DeliverPolicy.LAST_PER_SUBJECT,
                _on_playback_state,
            ),
            (
                self._subj_link_snapshot,
                STREAM_LINK_EVENTS,
                DeliverPolicy.LAST_PER_SUBJECT,
                _on_link_state_snapshot,
            ),
            (
                self._subj_link_decisions,
                STREAM_LINK_EVENTS,
                DeliverPolicy.LAST_PER_SUBJECT,
                _on_ground_link_decision_snapshot,
            ),
            (
                link_interfaces_subscribe_subject(self._session_id),
                STREAM_LINK_EVENTS,
                DeliverPolicy.LAST_PER_SUBJECT,
                _on_link_interfaces,
            ),
        ]
        for subj, stream, policy, cb in subscriptions:
            try:
                subs.append(
                    await js.subscribe(
                        subj,
                        stream=stream,
                        ordered_consumer=True,
                        deliver_policy=policy,
                        cb=cb,
                    )
                )
            except Exception as exc:
                log.error("FATAL: Failed to subscribe to %s on stream %s: %s", subj, stream, exc)
                raise

        # Single wildcard consumer for stream-sequence ordering across
        # subjects. Two separate consumers (one per subject) have
        # independent server-side push loops that can interleave:
        # ClockTick(T+1) may arrive before VisibilityEvent(T), splitting
        # a handover's paired events across dispatch cycles.
        async def _on_ome_event(msg):
            if msg.subject == self._subj_visibility:
                await _on_visibility(msg)
            elif msg.subject == self._subj_clock:
                await _on_clock_tick(msg)

        try:
            subs.append(
                await js.subscribe(
                    self._subj_ome_all,
                    stream=STREAM_OME_EVENTS,
                    ordered_consumer=True,
                    deliver_policy=DeliverPolicy.NEW,
                    cb=_on_ome_event,
                )
            )
        except Exception as exc:
            log.error(
                "FATAL: Failed to subscribe to %s on stream %s: %s",
                self._subj_ome_all,
                STREAM_OME_EVENTS,
                exc,
            )
            raise

        log.debug("Scheduler subscriptions active: %d", len(subs))

        # Wait for shutdown — callbacks handle all message processing
        try:
            await self._stop_requested.wait()
        except asyncio.CancelledError:
            log.info("Dispatcher cancelled")
        finally:
            # Stop the dispatch worker
            self._running = False
            if self._light_wakeup is not None:
                self._light_wakeup.cancel()
            substrate_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await substrate_refresh_task
            await self._dispatch_queue.put(None)  # sentinel
            try:
                # The sentinel lands after the reconcile in progress, if any.
                await asyncio.wait_for(worker_task, timeout=_WORKER_DRAIN_TIMEOUT_S)
            except TimeoutError:
                log.warning(
                    "Dispatch worker still inside a reconcile %.0f s after stop; cancelled it",
                    _WORKER_DRAIN_TIMEOUT_S,
                )
            for sub in subs:
                try:
                    await sub.unsubscribe()
                except Exception as exc:
                    log.warning("Unsubscribe failed during shutdown: %s", exc)
            if self._scenario_sub:
                try:
                    await self._scenario_sub.unsubscribe()
                except Exception as exc:
                    log.warning("Scenario unsubscribe failed: %s", exc)
            if self._repair_sub:
                try:
                    await self._repair_sub.unsubscribe()
                except Exception as exc:
                    log.warning("Operator repair unsubscribe failed: %s", exc)
            if owns_nc:
                await nc.close()
            log.info("Dispatcher stopped")
        if self._superseded_reason is not None:
            raise DispatcherSuperseded(self._superseded_reason)

    # ------------------------------------------------------------------
    # C-A subset invariant: _desired_links ⊆ OME's stated truth.
    #
    # Pure-observation helper for the production authority invariant:
    # desired Scheduler links must be a subset of OME's stated truth.
    # ------------------------------------------------------------------

    def paired_decision_snapshot(self) -> GroundLinkDecisionSnapshot | None:
        """Return the latest decision snapshot ONLY if it pairs with
        the latest applied LinkStateSnapshot — else None.

        Decision and state snapshots share stream + retention policy, but
        sharing a stream does NOT prove pairing: NATS delivery is async and per-subject;
        a Scheduler may receive the state snapshot for seq=N before
        the decision snapshot for seq=N (or vice versa), or one may
        be entirely missing during a stream restart.

        Consumers asking "why is this pair not scheduled?" need to
        know whether the diagnostic snapshot they hold actually
        corresponds to the state snapshot they reconciled against.
        This accessor enforces the pairing contract explicitly:
        ``(epoch_id, snapshot_seq, sim_time)`` must match exactly.
        On mismatch (or when one is missing), it returns None and the
        consumer must treat diagnostics as unavailable for the current
        state.

        Multi-replica: each Scheduler replica enforces
        pairing against its own observed snapshots. Replicas may pair
        at slightly different seqs during catch-up; that is correct.
        """
        ds = self._latest_decision_snapshot
        if ds is None:
            return None
        if self._last_snapshot_sim_time is None:
            return None
        if ds.snapshot_seq != self._last_snapshot_seq:
            return None
        if ds.epoch_id != self._last_snapshot_epoch_id:
            return None
        if ds.sim_time != self._last_snapshot_sim_time:
            return None
        return ds

    def authority_subset_violation(self) -> set[tuple[str, str]]:
        """Return pairs in `_desired_links` that `_ome_view` says the
        OME has NOT marked (visible AND scheduled).

        A non-empty result means the Scheduler's desired state diverges
        from the OME's stated truth.

        Pure observation. No state mutation. Multi-replica safe — each
        replica's view is derived from its own NATS subscription.
        """
        violations: set[tuple[str, str]] = set()
        for pair in self._desired_links:
            ome_state = self._ome_view.get(pair)
            if ome_state is None:
                # OME has not spoken about this pair at all — the
                # Scheduler is making it up. This is a violation.
                violations.add(pair)
                continue
            visible, scheduled, _sched_state = ome_state
            if not (visible and scheduled):
                violations.add(pair)
        return violations

    # ------------------------------------------------------------------
    # Actuation trust helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _pair_rows(
        pairs: set[tuple[str, str]] | frozenset[tuple[str, str]] | list[tuple[str, str]],
    ) -> list[list[str]]:
        return [[a, b] for a, b in sorted(pairs)]

    def _actual_pairs_of(self, node_id: str) -> dict[tuple[str, str], ActiveLinkInfo]:
        """The proven links a node chooses."""
        return {
            pair: info
            for pair, info in self._actual_links.items()
            if node_id in self._choosing_nodes(pair)
        }

    def _desired_pairs_of(self, node_id: str) -> dict[tuple[str, str], ActiveLinkInfo]:
        """The links a node chooses, as the Scheduler desires them."""
        effective = self._effective_desired_links()
        return {
            pair: info for pair, info in effective.items() if node_id in self._choosing_nodes(pair)
        }

    def _ome_visible_scheduled_pairs_of(self, node_id: str) -> set[tuple[str, str]]:
        return {
            pair
            for pair, (visible, scheduled, _state) in self._ome_view.items()
            if visible and scheduled and node_id in self._choosing_nodes(pair)
        }

    def _effective_desired_links(self) -> dict[tuple[str, str], ActiveLinkInfo]:
        return {
            pair: info
            for pair, info in self._desired_links.items()
            if pair not in self._override_pairs
            and pair[0] not in self._override_nodes
            and pair[1] not in self._override_nodes
        }

    def _node_state(self, node_id: str) -> NodeActuationState:
        state = self._node_actuation.get(node_id)
        if state is None:
            state = NodeActuationState(node_id=node_id)
            self._node_actuation[node_id] = state
        return state

    def _actuation_details(
        self,
        *,
        node_id: str | None,
        operation: str,
        failure_class: ActuationFailureClass,
        affected_pairs: set[tuple[str, str]] | frozenset[tuple[str, str]] | None = None,
        result: ActuationResult | None = None,
        sim_time: datetime | None = None,
        state_before: NodeActuationState | None = None,
        state_after: NodeActuationState | None = None,
        intervention_id: str | None = None,
        reason: str | None = None,
        remediation: str | None = None,
    ) -> ActuationOpsDetails:
        affected = set(affected_pairs or set())
        before_value = state_before.state.value if state_before else "unknown"
        after_value = state_after.state.value if state_after else before_value
        recovery = state_after.recovery if state_after else RecoveryStatus()
        return ActuationOpsDetails(
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            scheduler_instance_id=self._scheduler_instance_id,
            hostname=self._hostname,
            sim_time=sim_time or self._current_sim_time,
            epoch_id=self._last_snapshot_epoch_id,
            snapshot_seq=self._last_snapshot_seq,
            node_id=node_id,
            operation=operation,
            failure_class=failure_class,
            remediation=remediation,
            affected_pairs=self._pair_rows(affected),
            desired_pairs=self._pair_rows(set(self._desired_pairs_of(node_id))) if node_id else [],
            actual_pairs=self._pair_rows(set(self._actual_pairs_of(node_id))) if node_id else [],
            stale_links=footprint_rows(
                {
                    pair: info
                    for pair, info in self._stale_link_infos.items()
                    if node_id in self._choosing_nodes(pair)
                }
            )
            if node_id
            else [],
            ome_visible_scheduled_pairs=self._pair_rows(
                self._ome_visible_scheduled_pairs_of(node_id)
            )
            if node_id
            else [],
            node_agent_results=result.node_agent_details() if result else [],
            actuation_state_before=before_value,
            actuation_state_after=after_value,
            recovery_status=recovery,
            intervention_id=intervention_id,
            reason=reason,
        )

    async def _publish_scheduler_ops(
        self,
        *,
        code: SchedulerOpsCode,
        message: str,
        level: OpsLevel = "error",
        details: ActuationOpsDetails | None = None,
    ) -> None:
        details_dict = None if details is None else details.model_dump(mode="json")
        event = OpsEvent(
            timestamp=self._now(),
            session_id=self._session_id,
            source="scheduler",
            hostname=self._hostname,
            level=level,
            code=code.value,
            message=message,
            details=details_dict,
        )
        log.log(
            OPS_LOG_LEVELS[level],
            "%s",
            message,
            extra={"code": code.value, "details": details_dict},
        )
        js = getattr(self, "_js", None)
        if js is None:
            return
        await js.publish(
            ops_event_subject(self._session_id, "scheduler", code.value),
            event.model_dump_json().encode(),
        )
        # Each node's actuation STATE is also published to a retained, replace-not-merge
        # subject (MaxMsgsPerSubject=1 on NODALARC_LINKS) so VS-API recovers the full
        # health roster via LAST_PER_SUBJECT on (re)subscribe. The ops event above is
        # the append-only audit log; this is the recoverable current state. Only the
        # per-node state codes are retained — transient/halt codes stay log-only.
        node_id = details_dict.get("node_id") if isinstance(details_dict, dict) else None
        if node_id and code in (
            SchedulerOpsCode.ACTUATION_CLEAN,
            SchedulerOpsCode.ACTUATION_BLOCKED,
            SchedulerOpsCode.KERNEL_DIRTY,
        ):
            await js.publish(
                actuation_state_subject(self._session_id, node_id),
                event.model_dump_json().encode(),
            )

    def _actuation_state_code_for(self, state: NodeActuationState) -> SchedulerOpsCode:
        if state.state == ActuationState.KERNEL_DIRTY:
            return SchedulerOpsCode.KERNEL_DIRTY
        if state.state == ActuationState.ACTUATION_BLOCKED:
            return SchedulerOpsCode.ACTUATION_BLOCKED
        return SchedulerOpsCode.ACTUATION_CLEAN

    async def _publish_recoverable_actuation_state(
        self,
        *,
        node_id: str,
        sim_time: datetime,
        reason: str,
    ) -> None:
        """Publish one node's current actuation state to the retained roster subject only.

        This is not an operator event. It is the replace-not-merge recovery record
        paired with ActualLinkSnapshot so a VS-API restart does not infer health from
        an expired retained subject.
        """
        js = getattr(self, "_js", None)
        if js is None:
            return
        state = self._node_state(node_id)
        details = self._actuation_details(
            node_id=node_id,
            operation="RecoverableStateHeartbeat",
            failure_class=ActuationFailureClass.NONE,
            affected_pairs=state.affected_pairs,
            sim_time=sim_time,
            state_before=state,
            state_after=state,
            reason=reason,
        )
        code = self._actuation_state_code_for(state)
        event = OpsEvent(
            timestamp=self._now(),
            session_id=self._session_id,
            source="scheduler",
            hostname=self._hostname,
            level="debug",
            code=code.value,
            message=f"Node {node_id} actuation state heartbeat: {state.state.value}",
            details=details.model_dump(mode="json"),
        )
        await js.publish(
            actuation_state_subject(self._session_id, node_id),
            event.model_dump_json().encode(),
        )

    async def _publish_recoverable_state_heartbeat(self, *, sim_time: datetime) -> None:
        """Refresh both retained recovery subjects in lockstep.

        ActualLinkSnapshot and per-node actuation state are consumed together by VS-API.
        Refreshing only one side can make a missing actual-kernel source look like a
        clean roster or vice versa, so the heartbeat always writes both surfaces.
        """
        await self._publish_actual_links()
        for node_id in sorted(self._tracked_nodes):
            await self._publish_recoverable_actuation_state(
                node_id=node_id,
                sim_time=sim_time,
                reason="recoverable state heartbeat",
            )

    async def _publish_actual_links(self) -> None:
        """Publish this instance's verified kernel-actual link set as recoverable state.

        ``_actual_links`` is what the Node Agents have CONFIRMED active (verified=true
        proof) — the "kernel actual" truth the link-explainability UX needs to tell a
        scheduled-but-unactuated pair (in_flight/faulted) from a genuinely connected one.
        LinkUp/LinkDown are DeliverPolicy.NEW and do not survive a VS-API resubscribe, so
        this retained, replace-not-merge snapshot (MaxMsgsPerSubject=1 on NODALARC_LINKS,
        recovered via LAST_PER_SUBJECT) is the only recoverable source of kernel-actual
        membership. Edge-triggered by ``_publish_actual_links_if_changed``: a link whose
        record did not change never re-publishes and never flickers in the recovered set.
        """
        js = getattr(self, "_js", None)
        if js is None:
            return
        snapshot = ActualLinkSnapshot(
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            scheduler_instance_id=self._scheduler_instance_id,
            writer_epoch=self._writer_epoch,
            hostname=self._hostname,
            sim_time=self._current_sim_time,
            epoch_id=self._last_snapshot_epoch_id,
            snapshot_seq=self._last_snapshot_seq,
            active_links=commanded_rows(self._actual_links, self._open_pairs()),
            wired_sandboxes=self._wired_sandboxes,
            pending_pairs=self._pending_pair_rows(),
            draining_contacts=self._draining_contact_rows(),
            emitted_at=self._now(),
        )
        await js.publish(
            actual_links_subject(self._session_id, self._scheduler_instance_id),
            snapshot.model_dump_json().encode(),
        )
        # Reached only on a successful publish; a raise above leaves the dirty flag set
        # so the next reconcile retries the publish.
        self._actual_links_publish_dirty = False

    def _open_pairs(self) -> set[tuple[str, str]]:
        """The actual links that carry traffic: every one but the draining long-delay contacts."""
        return {pair for pair, info in self._actual_links.items() if info.drain is None}

    def _link_records(
        self,
    ) -> list[tuple[object, tuple[str, str], ActiveLinkInfo]]:
        """Every link the kernel carries, as (key, pair, record): each pair's current link, by its
        pair, and each earlier contact of a pair still draining on terminals of its own."""
        return [(pair, pair, info) for pair, info in self._actual_links.items()] + [
            (key, key[0], info) for key, info in self._overlapping.items()
        ]

    def _actual_record(self) -> frozenset[tuple[object, ...]]:
        """Each actual link with its interfaces, the delays commanded on it, the carrier each end
        has and the ends it still drains (None while open): what the retained snapshot shows. A successor Scheduler proves
        the kernel against the commanded delays it takes over, so a retime that changes them
        changes the record as a new link, a stop or the close of one end does."""
        return frozenset(
            (
                pair,
                info.interface_a,
                info.interface_b,
                info.commanded_netem_ms,
                recorded_hearing(pair, info).carrier,
                None if info.drain is None else frozenset(end.node_id for end in info.drain.ends),
            )
            for _key, pair, info in self._link_records()
        )

    def _draining_contact_rows(self) -> list[DrainingContact]:
        rows = []
        drains = [
            *self._actual_links.items(),
            *((key[0], info) for key, info in self._overlapping.items()),
        ]
        for pair, info in sorted(drains, key=lambda item: (item[0], str(item[1].contact))):
            if info.drain is None:
                continue
            if info.contact is None:
                raise RuntimeError(f"draining link {pair} has no contact")
            hears, open_ends = recorded_hearing(pair, info).carrier, remaining_ends(pair, info)
            rows.append(
                DrainingContact(
                    pair=[pair[0], pair[1]],
                    interfaces=[info.interface_a, info.interface_b],
                    contact_id=info.contact.contact_id,
                    stopped_at=info.drain.stopped_at,
                    ends=[
                        DrainingLinkEnd(
                            node_id=end.node_id,
                            interface=end.interface,
                            receives_until=end.receives_until,
                        )
                        for end in info.drain.ends
                    ],
                    carrier=[hears[end] and pair[end] in open_ends for end in (0, 1)],
                )
            )
        return rows

    def _pending_pair_rows(self) -> list[PendingActuationPair]:
        """The desired-but-not-kernel-actual pairs as wire records, sorted for replay."""
        return [
            PendingActuationPair(
                pair=[pair[0], pair[1]],
                pending_since=since,
                operation="BatchLinkUp",
                epoch_id=epoch_id,
                snapshot_seq=snapshot_seq,
            )
            for pair, (since, epoch_id, snapshot_seq) in sorted(self._pending_since.items())
        ]

    def _update_pending_since(self, desired: dict[tuple[str, str], ActiveLinkInfo]) -> None:
        """Maintain the in_flight -> faulted clock for desired-but-not-actual pairs.

        A pair the Scheduler desires up but ``_actual_links`` has NOT proven gets a
        wall-clock ``pending_since`` stamped ONCE — the actuation-window origin — and
        clears when the kernel proves it (enters ``_actual_links``) or it leaves desired.
        ``setdefault`` semantics preserve the first stamp across stable ticks so a stuck
        pair's age keeps growing; a converge-then-diverge handover re-stamps fresh. This
        is the divergence timing the bound measures, owned by the actuation owner.
        """
        # A draining contact carries no new traffic: desired again, it is pending until it reopens.
        pending = set(desired) - self._open_pairs()
        for pair in pending:
            if pair not in self._pending_since:
                self._pending_since[pair] = (
                    self._now(),
                    self._last_snapshot_epoch_id,
                    self._last_snapshot_seq,
                )
        for pair in list(self._pending_since):
            if pair not in pending:
                del self._pending_since[pair]

    async def _publish_actual_links_if_changed(
        self,
        actual_before: frozenset[tuple[object, ...]],
        pending_before: frozenset[tuple[str, str]],
    ) -> None:
        """Publish the kernel-actual + pending set only when the record changed.

        The record includes the delays commanded on each link, so a retime that changes them
        re-publishes: a successor Scheduler proves the kernel against those delays. A
        reconcile that changes nothing publishes nothing. The
        pending set is part of the record: a pair that diverges (enters pending) or
        converges (leaves pending) changes the retained snapshot even when ``_actual_links``
        is momentarily unchanged, so both befores gate the trigger. ``pending_since``
        timestamps never mutate once stamped, so comparing the key sets is sufficient.

        A detected change marks the publish dirty; the dirty flag also forces a publish
        when a PRIOR attempt was dropped (swallowed exception), so a lost convergence edge
        self-heals on the next reconcile instead of being lost until the next membership
        change. A stable set with no prior failure is neither changed nor dirty -> no-op.
        """
        if (
            self._actual_record() != actual_before
            or frozenset(self._pending_since) != pending_before
        ):
            self._actual_links_publish_dirty = True
        if self._actual_links_publish_dirty:
            await self._publish_actual_links()

    async def _halt_dispatcher(
        self,
        *,
        reason: str,
        code: SchedulerOpsCode,
        details: ActuationOpsDetails | None = None,
    ) -> None:
        self._dispatch_blocked_reason = reason
        self.stop()
        try:
            await self._publish_scheduler_ops(
                code=code, message=reason, level="critical", details=details
            )
        except Exception as exc:
            log.critical("FATAL: failed to publish scheduler halt OpsEvent: %s", exc)
        with suppress(Exception):
            self._dispatch_queue.put_nowait(None)
        raise RuntimeError(reason)

    async def _assert_authority_subset_fail_loud(self, location: str) -> None:
        violations = self.authority_subset_violation()
        if not violations:
            return
        details = self._actuation_details(
            node_id=None,
            operation=location,
            failure_class=ActuationFailureClass.AUTHORITY_INVARIANT,
            affected_pairs=violations,
            reason="Scheduler desired state is not a subset of OME visible+scheduled authority",
        )
        await self._halt_dispatcher(
            reason=f"C-A authority subset violation at {location}: {sorted(violations)}",
            code=SchedulerOpsCode.AUTHORITY_SUBSET_VIOLATION,
            details=details,
        )

    def _record_stale_infos_of(self, node_id: str, pairs: set[tuple[str, str]]) -> None:
        for pair in pairs:
            info = self._actual_links.get(pair) or self._desired_links.get(pair)
            if info is not None and node_id in self._choosing_nodes(pair):
                self._stale_link_infos[pair] = info

    def _kernel_expected_down_of(
        self, node_id: str, expected_up: dict[tuple[str, str], ActiveLinkInfo]
    ) -> dict[tuple[str, str], ActiveLinkInfo]:
        expected_down = {
            pair: info
            for pair, info in self._actual_pairs_of(node_id).items()
            if pair not in expected_up
        }
        for pair, info in self._stale_link_infos.items():
            if pair not in expected_up and node_id in self._choosing_nodes(pair):
                expected_down[pair] = info
        return expected_down

    async def _send_kernel_inventory(
        self,
        *,
        node_id: str,
        expected_up: dict[tuple[str, str], ActiveLinkInfo],
        expected_down: dict[tuple[str, str], ActiveLinkInfo],
        sim_time: datetime,
    ) -> ActuationResult:
        result = await verify_pass_kernel_inventory(
            node_id=node_id,
            expected_up=expected_up,
            expected_down=expected_down,
            locator=self._loc,
            pool=self._pool,
            sim_iso=sim_time.isoformat(),
            sim_time=sim_time,
            interface_rates=self._interface_rates,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            writer_epoch=self._writer_epoch,
        )
        return result

    async def _record_agent_health(self, result: ActuationResult) -> None:
        """Feed every agent call outcome into the sliding-window health
        tracker and announce transitions. Health is observability only - it
        never mutates actuation state, it tells the operator an agent is
        down (n-of-last-x failures) and when it came back."""
        for agent_result in result.agent_results:
            ok = agent_result.failure_class != ActuationFailureClass.AGENT_UNREACHABLE
            transition = self._agent_health.record(
                agent_result.agent_addr,
                ok=ok,
                reason=str(agent_result.details.get("error_code") or ""),
                now=self._now(),
            )
            if transition is None:
                continue
            summary = self._agent_health.failure_summary(agent_result.agent_addr)
            if transition == AgentHealthTransition.DEGRADED:
                await self._publish_scheduler_ops(
                    code=SchedulerOpsCode.AGENT_DEGRADED,
                    message=(f"Node Agent {agent_result.agent_addr} appears down: {summary}"),
                    level="error",
                    details=self._actuation_details(
                        node_id=None,
                        operation="AgentHealth",
                        failure_class=ActuationFailureClass.AGENT_UNREACHABLE,
                        sim_time=self._current_sim_time,
                        reason=summary,
                        remediation=(
                            f"Node Agent {agent_result.agent_addr} has failed most "
                            "of its recent calls. Check the nodalarc-node-agent "
                            "DaemonSet pod on that Kubernetes node (kubectl get "
                            "pods -l app=nodalarc-node-agent -o wide). Affected "
                            "nodes keep their last proven state and "
                            "re-prove automatically when the agent answers."
                        ),
                    ),
                )
            else:
                await self._publish_scheduler_ops(
                    code=SchedulerOpsCode.AGENT_RECOVERED,
                    message=f"Node Agent {agent_result.agent_addr} is answering again",
                    level="info",
                    details=self._actuation_details(
                        node_id=None,
                        operation="AgentHealth",
                        failure_class=ActuationFailureClass.NONE,
                        sim_time=self._current_sim_time,
                        reason=summary,
                    ),
                )

    async def _mark_node_clean(
        self,
        *,
        node_id: str,
        sim_time: datetime,
        intervention_id: str | None = None,
        reason: str = "read-only kernel proof matched Scheduler authority",
    ) -> None:
        before = self._node_state(node_id)
        after = NodeActuationState(node_id=node_id, since=self._now())
        self._node_actuation[node_id] = after
        self._stale_link_infos = {
            pair: info
            for pair, info in self._stale_link_infos.items()
            if node_id not in self._choosing_nodes(pair)
        }
        details = self._actuation_details(
            node_id=node_id,
            operation="KernelInventory",
            failure_class=ActuationFailureClass.NONE,
            sim_time=sim_time,
            state_before=before,
            state_after=after,
            intervention_id=intervention_id,
            reason=reason,
        )
        await self._publish_scheduler_ops(
            code=SchedulerOpsCode.ACTUATION_CLEAN,
            message=f"Node {node_id} actuation state is clean",
            level="info",
            details=details,
        )

    async def _take_over_from_predecessor(self) -> Takeover | None:
        """Take over the record of the Scheduler that last commanded this wiring generation
        (``scheduler.predecessor``): the links its Node Agents proved up and each node's
        actuation state with its stale footprint, on the pods its wiring gate proved and this
        Scheduler's wiring gate still proves. Runs once the writer Lease is held and before any
        command. None when no Scheduler of this generation published a link record (nothing has
        commanded a local link yet)."""
        js = self._js
        snapshot = predecessor_snapshot(
            await read_retained(
                js,
                stream=STREAM_LINK_EVENTS,
                subjects=actual_links_subscribe_subject(self._session_id),
            ),
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
        )
        if snapshot is None:
            log.info(
                "No Scheduler of generation %s recorded links; none to take over",
                self._wiring_generation,
            )
            return None
        rewired = rewired_nodes(snapshot, self._wired_sandboxes)
        links, halves = inherited_actual_links(
            snapshot,
            terminal_capacities=self._terminal_capacities,
            long_delay_pairs=frozenset(self._long_delay_bounds_s),
            rewired=rewired,
        )
        self._actual_links.update(links)
        self._stale_link_infos.update(halves)
        for pair, info in self._actual_links.items():
            self._last_latencies[pair] = info.latencies_ms
        records = predecessor_node_records(
            await read_retained(
                js,
                stream=STREAM_LINK_EVENTS,
                subjects=actuation_state_subscribe_subject(self._session_id),
            ),
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
        )
        resumed = set()
        unproven = {node_id for pair in halves for node_id in self._choosing_nodes(pair)}
        for node_id, (code, details) in sorted(records.items()):
            if node_id not in self._tracked_nodes:
                raise RuntimeError(
                    f"retained actuation record names {node_id}, which chooses no link of this "
                    "session"
                )
            state, stale = inherited_node_state(node_id, code, details)
            surviving = still_in_kernel(stale, rewired)
            self._stale_link_infos.update(surviving)
            if node_id in rewired:
                # Its own state was the old pod's; what its footprint left elsewhere is unproven.
                if surviving:
                    unproven.add(node_id)
                continue
            if state.state != ActuationState.CLEAN:
                state = replace(
                    state,
                    stale_pairs=frozenset(self._kernel_expected_down_of(node_id, {})),
                )
            self._node_actuation[node_id] = state
            resumed.add(node_id)
        log.info(
            "Took over %d of %d links and %d node records from Scheduler %s (writer epoch "
            "%d); %d pods were wired anew since, leaving %d link halves to prove down",
            len(links),
            len(snapshot.active_links),
            len(resumed),
            snapshot.scheduler_instance_id,
            snapshot.writer_epoch,
            len(rewired),
            len(halves),
        )
        return Takeover(
            predecessor=snapshot.scheduler_instance_id,
            recorded=frozenset(resumed),
            rewired=rewired,
            unproven=frozenset(unproven),
        )

    async def _publish_startup_actuation_roster(self, takeover: Takeover | None) -> None:
        """Publish the state of every node that chooses links, at Scheduler start.

        VS-API derives actuation health from Scheduler OpsEvents. If startup
        does not declare the roster, a missing node can look healthy by omission.
        With no predecessor, the wiring gate is the proof boundary: reaching this
        point means startup verified the generation's managed kernel state, and no
        Scheduler has commanded a link on it. With a predecessor:
        - a node left holding a link half whose other end was wired anew is unproven: it
          enters kernel_dirty and the KernelInventory verify proves the half down;
        - a node whose state the predecessor recorded keeps that state;
        - a node whose pod was wired anew since is clean on this Scheduler's wiring gate,
          as with no predecessor;
        - a node the predecessor left no record for is unproven, as above.
        """
        sim_time = self._current_sim_time or self._now()
        for node_id in sorted(self._tracked_nodes):
            if takeover is None:
                await self._mark_node_clean(
                    node_id=node_id,
                    sim_time=sim_time,
                    reason="scheduler startup roster: wiring gate verified clean kernel state",
                )
                continue
            predecessor = takeover.predecessor
            if node_id in takeover.unproven:
                await self._set_node_nonclean(
                    node_id=node_id,
                    state_name=ActuationState.KERNEL_DIRTY,
                    code=SchedulerOpsCode.KERNEL_DIRTY,
                    operation="SchedulerTakeover",
                    failure_class=ActuationFailureClass.UNKNOWN_OUTCOME,
                    affected_pairs=set(self._kernel_expected_down_of(node_id, {})),
                    result=None,
                    sim_time=sim_time,
                    reason=(
                        f"a pod at one end of a link Scheduler {predecessor} proved for this "
                        "node was wired anew; the other half is unproven until "
                        "KernelInventory proves it down"
                    ),
                )
            elif node_id in takeover.recorded:
                state = self._node_state(node_id)
                await self._publish_scheduler_ops(
                    code=self._actuation_state_code_for(state),
                    message=(
                        f"Node {node_id} actuation state {state.state.value} "
                        f"taken over from Scheduler {predecessor}"
                    ),
                    # A failing state was reported when the predecessor entered it.
                    level="info" if state.state == ActuationState.CLEAN else "warning",
                    details=self._actuation_details(
                        node_id=node_id,
                        operation="SchedulerTakeover",
                        failure_class=ActuationFailureClass.NONE,
                        affected_pairs=state.affected_pairs,
                        sim_time=sim_time,
                        state_before=state,
                        state_after=state,
                        reason=f"state recorded by Scheduler {predecessor}",
                    ),
                )
            elif node_id in takeover.rewired:
                await self._mark_node_clean(
                    node_id=node_id,
                    sim_time=sim_time,
                    reason=(
                        f"its pod was wired anew since Scheduler {predecessor} recorded it; "
                        "this Scheduler's wiring gate verified its kernel state"
                    ),
                )
            else:
                await self._set_node_nonclean(
                    node_id=node_id,
                    state_name=ActuationState.KERNEL_DIRTY,
                    code=SchedulerOpsCode.KERNEL_DIRTY,
                    operation="SchedulerTakeover",
                    failure_class=ActuationFailureClass.UNKNOWN_OUTCOME,
                    affected_pairs=set(self._actual_pairs_of(node_id)),
                    result=None,
                    sim_time=sim_time,
                    reason=(
                        f"Scheduler {predecessor} left no actuation record for this node; "
                        "its kernel is unproven until KernelInventory proves it"
                    ),
                )

    async def _set_node_nonclean(
        self,
        *,
        node_id: str,
        state_name: ActuationState,
        code: SchedulerOpsCode,
        operation: str,
        failure_class: ActuationFailureClass,
        affected_pairs: set[tuple[str, str]],
        result: ActuationResult | None,
        sim_time: datetime,
        intervention_id: str | None = None,
        reason: str | None = None,
    ) -> None:
        before = self._node_state(node_id)
        self._record_stale_infos_of(
            node_id, set(affected_pairs) | set(self._actual_pairs_of(node_id))
        )
        prior_attempts = before.recovery.verify_attempt_count
        recovery = RecoveryStatus(
            verify_attempt_count=prior_attempts,
            last_verify_result=before.recovery.last_verify_result,
            next_verify_after=next_verify_time(max(1, prior_attempts + 1), now=self._now),
            verify_exhausted=False,
            operator_action_required=False,
            active_intervention_id=intervention_id,
        )
        stale = set(self._kernel_expected_down_of(node_id, self._desired_pairs_of(node_id)))
        after = NodeActuationState(
            node_id=node_id,
            state=state_name,
            reason_code=code,
            since=self._now(),
            affected_pairs=frozenset(affected_pairs),
            stale_pairs=frozenset(stale),
            node_agent_results=tuple(result.node_agent_details()) if result else (),
            recovery=recovery,
        )
        self._node_actuation[node_id] = after
        details = self._actuation_details(
            node_id=node_id,
            operation=operation,
            failure_class=failure_class,
            affected_pairs=affected_pairs,
            result=result,
            sim_time=sim_time,
            state_before=before,
            state_after=after,
            intervention_id=intervention_id,
            reason=reason,
            remediation=(
                "New links this node chooses are held back until its kernel "
                "is re-proven. The Scheduler re-verifies automatically on a "
                "backoff; if verification exhausts, trigger operator repair "
                "(POST /api/v1/ops/repair with node_id and reason, or the Repair "
                "action in the UI) to reconcile the node's links to current "
                "authority under a logged intervention id. Per-interface "
                "mismatches are listed in node_agent_results."
            ),
        )
        await self._publish_scheduler_ops(
            code=code,
            message=f"Node {node_id} actuation is {state_name.value}: {operation}",
            level="error",
            details=details,
        )
        state_code = (
            SchedulerOpsCode.KERNEL_DIRTY
            if state_name == ActuationState.KERNEL_DIRTY
            else SchedulerOpsCode.ACTUATION_BLOCKED
        )
        if state_code != code:
            await self._publish_scheduler_ops(
                code=state_code,
                message=f"Node {node_id} entered {state_name.value}",
                level="error",
                details=details,
            )

    async def _stop_if_superseded(self, *, operation: str) -> None:
        """Classify a fatal actuation failure against the lifecycle authority.

        Reads the authority once (no polling, no retries): the
        ConstellationSpec's Operator-stamped sessionRunId — which flips
        before old session pods are torn down, so it covers teardown-window
        failures — and the wiring manifest identity. If either says the
        world has moved past this instance (different identity, or absent),
        publish a non-critical lifecycle event, stop dispatch, and raise
        DispatcherSuperseded for a clean exit. If the authority matches
        this instance — or cannot be read — return, letting the caller's
        fatal halt stand: supersession must be proven, never assumed.
        """
        if self._read_lifecycle_identity is None:
            return
        try:
            cr_run_id, manifest_identity = await asyncio.get_running_loop().run_in_executor(
                None, self._read_lifecycle_identity
            )
        except Exception as exc:
            log.error(
                "Fatal actuation failure during %s but the lifecycle authority "
                "could not be read (%s: %s); halting fatally",
                operation,
                type(exc).__name__,
                exc,
            )
            return
        own = (self._session_id, self._wiring_generation)
        cr_current = cr_run_id == self._session_id
        manifest_current = manifest_identity == own
        if cr_current and manifest_current:
            return
        authority_view = (
            f"ConstellationSpec sessionRunId={cr_run_id or 'absent'}, "
            f"wiring manifest="
            + (
                f"session={manifest_identity[0]} generation={manifest_identity[1]}"
                if manifest_identity is not None
                else "absent"
            )
        )
        reason = (
            f"Superseded during {operation}: lifecycle authority is ({authority_view}); "
            f"this instance is session={own[0]} generation={own[1]}. "
            "Shutting down cleanly."
        )
        # run() raises with this reason even when the caller is a task whose
        # exception nobody reads (the operator-repair path).
        self._superseded_reason = reason
        self._dispatch_blocked_reason = reason
        self.stop()
        with suppress(Exception):
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.SCHEDULER_SUPERSEDED,
                message=reason,
                level="info",
            )
        with suppress(Exception):
            self._dispatch_queue.put_nowait(None)
        raise DispatcherSuperseded(reason)

    async def _stop_as_fenced_writer(self, *, operation: str) -> None:
        """A Node Agent refused this instance's writer epoch: stop for good.

        The refusal proves that a Scheduler holding a higher epoch has
        commanded the session, so no authority read is needed. This is a
        supersession, not a fault.
        """
        reason = (
            f"Superseded during {operation}: a Node Agent refused writer epoch "
            f"{self._writer_epoch} for session={self._session_id} "
            f"generation={self._wiring_generation}; a newer Scheduler commands the session. "
            "Shutting down cleanly."
        )
        self._superseded_reason = reason
        self._dispatch_blocked_reason = reason
        self.stop()
        with suppress(Exception):
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.SCHEDULER_SUPERSEDED,
                message=reason,
                level="info",
            )
        with suppress(Exception):
            self._dispatch_queue.put_nowait(None)
        raise DispatcherSuperseded(reason)

    def _failure_code_for_operation(self, *, operation: str, context: str) -> SchedulerOpsCode:
        if context == "replacement_up":
            return SchedulerOpsCode.REPLACEMENT_LINK_UP_FAILED
        if operation == "BatchLinkUp":
            return SchedulerOpsCode.LINK_UP_FAILED
        if operation == "BatchLinkDown":
            return SchedulerOpsCode.LINK_DOWN_FAILED
        if operation == "SetLatency":
            return SchedulerOpsCode.LATENCY_UPDATE_FAILED
        if operation == "SetCarrier":
            return SchedulerOpsCode.CARRIER_CHANGE_FAILED
        return SchedulerOpsCode.KERNEL_DIRTY

    async def _handle_actuation_result(
        self,
        result: ActuationResult,
        *,
        sim_time: datetime,
        operation_context: str,
        intervention_id: str | None = None,
    ) -> None:
        # Every agent interaction feeds the reachability window, successes
        # included - recovery detection should not wait for the next audit.
        await self._record_agent_health(result)
        if not result.has_failures:
            return
        # A pair whose command reached no answer observed nothing: it keeps its last proven
        # record, the next reconcile sends it again, and the agent health above tells the
        # operator the Node Agent is not answering. It neither halts nor blocks a node.
        observed = {
            pair
            for pair in result.failed_pairs
            if result.pair_results[pair].failure_class != ActuationFailureClass.AGENT_UNREACHABLE
        }
        if result.writer_fenced:
            await self._stop_as_fenced_writer(operation=result.operation)
        if result.fence_failure:
            # A Node Agent refused this Scheduler's session or generation. That
            # has two distinct causes that demand opposite responses: the world
            # authoritatively moved past this instance (a routine session switch
            # after the manifest flips — end quietly), or the refusal came while
            # this instance IS the current world (a real fault — halt fatally).
            # Consult the authority once to tell them apart; raises
            # DispatcherSuperseded when this instance is the stale party.
            await self._stop_if_superseded(operation=result.operation)
            details = self._actuation_details(
                node_id=None,
                operation=result.operation,
                failure_class=ActuationFailureClass.FENCE,
                affected_pairs=result.failed_pairs,
                result=result,
                sim_time=sim_time,
                reason="a refused fence cannot be held at one node",
            )
            await self._halt_dispatcher(
                reason=f"Fatal actuation failure during {result.operation}: {sorted(result.failed_pairs)}",
                code=SchedulerOpsCode.ACTUATION_HALTED,
                details=details,
            )

        # Any other observed failure is held at every node that chooses the link, and proven
        # again there. Dispatch goes on for every other node.
        by_node: dict[str, set[tuple[str, str]]] = {}
        for pair in observed:
            for node_id in self._choosing_nodes(pair):
                by_node.setdefault(node_id, set()).add(pair)

        for node_id, pairs in sorted(by_node.items()):
            failures = [result.pair_results[pair].failure_class for pair in pairs]
            if any(
                f in {ActuationFailureClass.KERNEL_DIRTY, ActuationFailureClass.UNKNOWN_OUTCOME}
                for f in failures
            ):
                state_name = ActuationState.KERNEL_DIRTY
                failure_class = ActuationFailureClass.KERNEL_DIRTY
            else:
                state_name = ActuationState.ACTUATION_BLOCKED
                failure_class = ActuationFailureClass.CLEAN_FAILURE
            await self._set_node_nonclean(
                node_id=node_id,
                state_name=state_name,
                code=self._failure_code_for_operation(
                    operation=result.operation, context=operation_context
                ),
                operation=result.operation,
                failure_class=failure_class,
                affected_pairs=pairs,
                result=result,
                sim_time=sim_time,
                intervention_id=intervention_id,
                reason=operation_context,
            )

    def _filter_blocked_ups(
        self,
        pairs: set[tuple[str, str]],
        *,
        operation: str,
    ) -> set[tuple[str, str]]:
        allowed: set[tuple[str, str]] = set()
        blocked: set[tuple[str, str]] = set()
        for pair in pairs:
            if any(
                self._node_state(node_id).blocking_new_link_up
                for node_id in self._choosing_nodes(pair)
            ):
                blocked.add(pair)
            else:
                allowed.add(pair)
        if blocked:
            log.warning(
                "Suppressed %s at node(s) whose actuation is not clean: %s",
                operation,
                sorted(blocked),
            )
        return allowed

    def _filter_blocked_downs(
        self,
        pairs: set[tuple[str, str]],
        *,
        operation: str,
    ) -> set[tuple[str, str]]:
        """Allow only truthful automatic LinkDown operations.

        actuation_blocked may still use cleanup downs because a clean failure
        means the kernel was not mutated. kernel_dirty and active repair are
        terminal for automatic mutation; only read-only verification or an
        intervention-tagged repair may touch them.
        """
        allowed: set[tuple[str, str]] = set()
        blocked: set[tuple[str, str]] = set()
        for pair in pairs:
            states = [self._node_state(node_id) for node_id in self._choosing_nodes(pair)]
            if any(
                state.recovery.active_intervention_id or state.state == ActuationState.KERNEL_DIRTY
                for state in states
            ):
                blocked.add(pair)
            else:
                allowed.add(pair)
        if blocked:
            log.warning(
                "Suppressed %s at kernel-dirty or repairing node(s): %s",
                operation,
                sorted(blocked),
            )
        return allowed

    async def _verify_node_against_record(
        self,
        *,
        node_id: str,
        sim_time: datetime,
        intervention_id: str | None = None,
    ) -> bool:
        # Recovery proves the kernel against the Scheduler's PROVEN
        # bookkeeping (kernel-actual links plus stale footprints) - the same
        # claim the clean-state audit makes. It must NOT prove against the
        # current OME desire: dirty suppresses dispatch, so desired membership
        # walks away from the frozen kernel (every pass/handover), making
        # recovery structurally impossible and exhaustion guaranteed.
        # Convergence to desire is the reconcile loop's job, and it resumes
        # the moment this proof re-establishes trust.
        expected_up = self._actual_pairs_of(node_id)
        expected_down = self._kernel_expected_down_of(node_id, expected_up)
        state_before = self._node_state(node_id)
        if not expected_up and not expected_down:
            await self._mark_node_clean(
                node_id=node_id,
                sim_time=sim_time,
                intervention_id=intervention_id,
                reason="Scheduler has no known kernel footprint for this node",
            )
            return True
        result = await self._send_kernel_inventory(
            node_id=node_id,
            expected_up=expected_up,
            expected_down=expected_down,
            sim_time=sim_time,
        )
        await self._record_agent_health(result)
        if result.transport_only_failure:
            # The prover was unreachable - nothing was observed, so nothing
            # was disproven. Reschedule the proof on a short fixed delay
            # WITHOUT consuming a verify attempt: exhaustion is a statement
            # about repeated evidence of divergence, and an agent mid-rollout
            # provides none. Recovery is automatic the moment it answers.
            retry_delay_s = (
                self._degraded_transport_retry_delay_s
                if any(
                    self._agent_health.is_degraded(agent_result.agent_addr)
                    for agent_result in result.agent_results
                )
                else self._transport_retry_delay_s
            )
            recovery = RecoveryStatus(
                verify_attempt_count=state_before.recovery.verify_attempt_count,
                last_verify_result="agent_unreachable",
                next_verify_after=self._now() + timedelta(seconds=retry_delay_s),
                verify_exhausted=False,
                operator_action_required=False,
                active_intervention_id=intervention_id,
            )
            after = replace(state_before, recovery=recovery)
            self._node_actuation[node_id] = after
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.KERNEL_VERIFY_ATTEMPTED,
                message=(
                    f"KernelInventory for {node_id} could not reach its Node Agent; "
                    "re-proving automatically"
                ),
                level="warning",
                details=self._actuation_details(
                    node_id=node_id,
                    operation="KernelInventory",
                    failure_class=ActuationFailureClass.AGENT_UNREACHABLE,
                    affected_pairs=result.failed_pairs,
                    result=result,
                    sim_time=sim_time,
                    state_before=state_before,
                    state_after=after,
                    intervention_id=intervention_id,
                    reason="read-only kernel verification: prover unreachable",
                    remediation=(
                        "The Node Agent did not answer - typically a node-agent "
                        "restart or rollout. The Scheduler re-proves automatically "
                        f"every {retry_delay_s}s and clears this "
                        "state as soon as the agent responds with a matching "
                        "kernel. No operator action is needed unless this "
                        "persists after the agent is Running again."
                    ),
                ),
            )
            return False
        details = self._actuation_details(
            node_id=node_id,
            operation="KernelInventory",
            failure_class=ActuationFailureClass.NONE
            if not result.has_failures
            else ActuationFailureClass.KERNEL_DIRTY,
            affected_pairs=result.failed_pairs,
            result=result,
            sim_time=sim_time,
            state_before=state_before,
            state_after=state_before,
            intervention_id=intervention_id,
            reason="read-only kernel verification",
        )
        await self._publish_scheduler_ops(
            code=SchedulerOpsCode.KERNEL_VERIFY_ATTEMPTED,
            message=f"KernelInventory attempted for {node_id}",
            level="info" if not result.has_failures else "warning",
            details=details,
        )
        if not result.has_failures:
            await self._mark_node_clean(
                node_id=node_id, sim_time=sim_time, intervention_id=intervention_id
            )
            return True

        attempts = state_before.recovery.verify_attempt_count + 1
        exhausted = attempts >= self._max_kernel_verify_attempts
        recovery = RecoveryStatus(
            verify_attempt_count=attempts,
            last_verify_result="failed",
            next_verify_after=None if exhausted else next_verify_time(attempts + 1, now=self._now),
            verify_exhausted=exhausted,
            operator_action_required=exhausted,
            active_intervention_id=intervention_id,
        )
        after = NodeActuationState(
            node_id=node_id,
            state=ActuationState.KERNEL_DIRTY,
            reason_code=(
                SchedulerOpsCode.KERNEL_VERIFY_EXHAUSTED
                if exhausted
                else SchedulerOpsCode.KERNEL_DIRTY
            ),
            since=state_before.since,
            affected_pairs=frozenset(result.failed_pairs),
            stale_pairs=state_before.stale_pairs,
            node_agent_results=tuple(result.node_agent_details()),
            recovery=recovery,
        )
        self._node_actuation[node_id] = after
        if exhausted:
            exhausted_details = self._actuation_details(
                node_id=node_id,
                operation="KernelInventory",
                failure_class=ActuationFailureClass.KERNEL_DIRTY,
                affected_pairs=result.failed_pairs,
                result=result,
                sim_time=sim_time,
                state_before=state_before,
                state_after=after,
                intervention_id=intervention_id,
                reason="bounded auto-verify exhausted; operator action required",
                remediation=(
                    "Automatic verification is exhausted: the kernel repeatedly "
                    "disagreed with Scheduler authority. Trigger operator repair "
                    "(POST /api/v1/ops/repair with node_id and reason, or the "
                    "Repair action in the UI). Repair reconciles the node's links "
                    "to current authority once, under a logged intervention id; "
                    "per-interface mismatches are in node_agent_results."
                ),
            )
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.KERNEL_VERIFY_EXHAUSTED,
                message=f"KernelInventory auto-verify exhausted for {node_id}; operator action required",
                level="error",
                details=exhausted_details,
            )
        return False

    async def _audit_clean_node(self, node_id: str, *, sim_time: datetime) -> None:
        """Read-only reconciliation audit of one node, if it is currently believed clean.

        The same non-mutating proof boundary used for dirty recovery audits the
        *clean* claim: every link a node chooses that
        the Scheduler believes the kernel has up must still be provable, and
        every tracked stale footprint must still be provably down. A mismatch does
        not self-heal and does not clear by inference; it transitions the node to
        kernel_dirty with typed ops details so the operator sees the truth.
        """
        state_before = self._node_state(node_id)
        if state_before.state != ActuationState.CLEAN:
            return
        expected_up = self._actual_pairs_of(node_id)
        expected_down = self._kernel_expected_down_of(node_id, expected_up)
        if not expected_up and not expected_down:
            return

        result = await self._send_kernel_inventory(
            node_id=node_id,
            expected_up=expected_up,
            expected_down=expected_down,
            sim_time=sim_time,
        )
        await self._record_agent_health(result)
        if result.transport_only_failure:
            # The prover was unreachable (typically a node-agent rollout):
            # the audit observed nothing, so the proven-clean claim stands
            # and no transition happens. The next periodic audit re-proves.
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.KERNEL_VERIFY_ATTEMPTED,
                message=(
                    f"Clean-state audit for {node_id} could not reach its "
                    "Node Agent; keeping proven-clean state"
                ),
                level="warning",
                details=self._actuation_details(
                    node_id=node_id,
                    operation="KernelInventoryAudit",
                    failure_class=ActuationFailureClass.AGENT_UNREACHABLE,
                    affected_pairs=result.failed_pairs,
                    result=result,
                    sim_time=sim_time,
                    state_before=state_before,
                    state_after=state_before,
                    reason="clean-state audit: prover unreachable, nothing observed",
                    remediation=(
                        "The Node Agent did not answer the audit - typically "
                        "a node-agent restart or rollout. The previously "
                        "proven kernel state is kept and the next periodic "
                        "audit re-proves it. No operator action is needed "
                        "unless this persists after the agent is Running."
                    ),
                ),
            )
            return
        details = self._actuation_details(
            node_id=node_id,
            operation="KernelInventoryAudit",
            failure_class=ActuationFailureClass.NONE
            if not result.has_failures
            else ActuationFailureClass.KERNEL_DIRTY,
            affected_pairs=result.failed_pairs,
            result=result,
            sim_time=sim_time,
            state_before=state_before,
            state_after=state_before,
            reason="clean-state read-only kernel audit",
        )
        await self._publish_scheduler_ops(
            code=SchedulerOpsCode.KERNEL_VERIFY_ATTEMPTED,
            message=f"KernelInventory clean-state audit attempted for {node_id}",
            level="debug" if not result.has_failures else "warning",
            details=details,
        )
        if result.has_failures:
            await self._set_node_nonclean(
                node_id=node_id,
                state_name=ActuationState.KERNEL_DIRTY,
                code=SchedulerOpsCode.KERNEL_DIRTY,
                operation="KernelInventoryAudit",
                failure_class=ActuationFailureClass.KERNEL_DIRTY,
                affected_pairs=set(result.failed_pairs),
                result=result,
                sim_time=sim_time,
                reason="clean-state kernel audit mismatch",
            )

    async def _run_due_clean_kernel_audit(self, *, sim_time: datetime) -> None:
        """Once an interval, ask the Node Agents whether the kernel still has what the Scheduler
        believes it has: one node at a time, and only while no change waits.

        Rejected alternative: ask about every node in one go. The worker was held for seconds,
        and a far end got or lost its carrier that much after the light arrived. An audit beside
        the worker would compare the kernel with a record that is changing. Every pass asks about
        one node at least, so frequent changes slow an audit down and never stop it.
        """
        now = self._now()
        interval_s = self._clean_kernel_audit_interval_s
        if (
            not self._audits_left
            and interval_s is not None
            and now - self._last_clean_kernel_audit_at >= timedelta(seconds=interval_s)
        ):
            self._last_clean_kernel_audit_at = now
            self._audits_left.extend(
                partial(self._audit_clean_node, node_id) for node_id in sorted(self._tracked_nodes)
            )
            self._audits_left.append(self._audit_long_delay_ends)
        while self._audits_left and not self._stop_requested.is_set():
            audit = self._audits_left.popleft()
            async with self._actuation_lock:
                await audit(sim_time=sim_time)
            if not self._dispatch_queue.empty():
                return

    async def _audit_long_delay_ends(self, *, sim_time: datetime) -> None:
        """Read-only proof that every long-delay end in the link record is in the stage the
        Scheduler holds it in: its contact, admission open or stopped, its receive queue. A
        mismatch is held at the nodes that choose the link."""
        ends = {
            pair: remaining_ends(pair, info)
            for pair, info in self._actual_links.items()
            if info.contact is not None
        }
        if not ends:
            return
        proven = await verify_long_delay_ends(
            ends=ends,
            actual_links=self._actual_links,
            locator=self._loc,
            pool=self._pool,
            sim_iso=sim_time.isoformat(),
            interface_rates=self._interface_rates,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            writer_epoch=self._writer_epoch,
        )
        await self._handle_actuation_result(
            proven, sim_time=sim_time, operation_context="long_delay_audit"
        )

    async def _run_due_kernel_verifications(self, *, sim_time: datetime) -> None:
        for node_id, state in list(self._node_actuation.items()):
            if self._stop_requested.is_set():
                return
            next_time = state.recovery.next_verify_after
            if state.state == ActuationState.CLEAN or next_time is None:
                continue
            if state.recovery.verify_exhausted or state.recovery.operator_action_required:
                continue
            if self._now() >= next_time:
                await self._verify_node_against_record(node_id=node_id, sim_time=sim_time)

        now = self._now()
        heartbeat_interval_s = self._recoverable_state_heartbeat_interval_s
        if (now - self._last_recoverable_state_heartbeat_at) >= timedelta(
            seconds=heartbeat_interval_s
        ):
            self._last_recoverable_state_heartbeat_at = now
            await self._publish_recoverable_state_heartbeat(sim_time=sim_time)

    async def _publish_fold_diagnostics(self, sim_time: datetime) -> None:
        diagnostics = self._pending_fold_diagnostics
        self._pending_fold_diagnostics = []
        for item in diagnostics:
            node_id = item.get("node_id")
            pair = tuple(item.get("pair", ()))
            details = self._actuation_details(
                node_id=node_id,
                operation="VisibilityEventFold",
                failure_class=ActuationFailureClass.NONE,
                affected_pairs={pair} if len(pair) == 2 else set(),
                sim_time=sim_time,
                reason=item.get("reason"),
            )
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.OLD_PAIR_DROPPED_WITHOUT_SUCCESSOR,
                message=f"OME release dropped old ground pair {pair} without a confirmed successor",
                level="warning",
                details=details,
            )

    # ------------------------------------------------------------------
    # Decision Engine: build desired state (pure computation, no I/O)
    # ------------------------------------------------------------------

    def _apply_events_to_desired(
        self,
        vis_events: list[VisibilityEvent],
    ) -> dict[tuple[str, str], ActiveLinkInfo]:
        """Apply visibility events to _desired_links and return a copy.

        Modifies _desired_links in place (incremental updates between
        snapshots). Returns a dict copy for the dispatch queue.

        _desired_links is owned by the decision engine (callbacks).
        Snapshots replace it entirely. Events modify it incrementally.
        The dispatch worker never reads _desired_links directly — it
        only receives copies via the queue.
        """
        for vis in vis_events:
            pair = (vis.node_a, vis.node_b)
            if (
                self._last_snapshot_sim_time is not None
                and vis.sim_time <= self._last_snapshot_sim_time
            ):
                log.debug(
                    "Ignoring stale VisibilityEvent for %s at %s; "
                    "LinkStateSnapshot authority is already at %s",
                    pair,
                    vis.sim_time.isoformat(),
                    self._last_snapshot_sim_time.isoformat(),
                )
                continue

            # Update _ome_view: this is OME's stated truth for the pair,
            # independent of Scheduler desired state. A desired link outside
            # this view is a production C-A violation checked after the fold.
            self._ome_view[pair] = (
                vis.visible,
                vis.scheduled,
                vis.scheduling_state,
            )

            if vis.visible and vis.scheduled:
                sched_state = vis.scheduling_state
                if sched_state == "teardown":
                    self._teardown_pairs.add(pair)
                else:
                    self._teardown_pairs.discard(pair)

                if pair not in self._desired_links:
                    _pair, info = desired_link(
                        vis,
                        terminal_interface_names=self._terminal_interface_names,
                        long_delay_pairs=self._long_delay_pairs,
                        # Events of a new epoch reach the Scheduler only after the seek that
                        # started it set this epoch.
                        epoch_id=self._last_snapshot_epoch_id,
                        authority_sim_time=vis.sim_time,
                        authority_source="visibility_event",
                    )
                    self._desired_links[pair] = info
                elif pair in self._long_delay_pairs:
                    # The contact goes on; what changed is one of its directions.
                    self._desired_links[pair].sending, _heard = stated_directions(
                        vis, pair=pair, label="VisibilityEvent"
                    )
            elif not vis.visible:
                self._desired_links.pop(pair, None)
                self._teardown_pairs.discard(pair)
            elif vis.visible and not vis.scheduled:
                if pair in self._teardown_pairs:
                    for node_id in self._choosing_nodes(pair):
                        self._pending_fold_diagnostics.append(
                            {
                                "code": SchedulerOpsCode.OLD_PAIR_DROPPED_WITHOUT_SUCCESSOR.value,
                                "pair": pair,
                                "node_id": node_id,
                                "reason": "OME release event marked teardown pair visible but unscheduled; Scheduler respects OME authority",
                            }
                        )
                self._desired_links.pop(pair, None)
                self._teardown_pairs.discard(pair)

        return dict(self._desired_links)

    def _build_desired_from_snapshot(
        self, snapshot: LinkStateSnapshot
    ) -> dict[tuple[str, str], ActiveLinkInfo] | None:
        """Build desired link state from a LinkStateSnapshot.

        Replaces _desired_links entirely (replace-not-merge). This is the
        authoritative full-state correction from the OME. Any drift in
        _desired_links from missed events is corrected here.

        Returns the desired dict, or None if the snapshot is stale.
        Pure computation. No I/O.
        """
        if snapshot.snapshot_seq <= self._last_snapshot_seq:
            log.debug(
                "Discarding old snapshot seq=%d (current=%d)",
                snapshot.snapshot_seq,
                self._last_snapshot_seq,
            )
            return None

        self._last_snapshot_seq = snapshot.snapshot_seq
        self._last_snapshot_sim_time = snapshot.sim_time
        self._last_snapshot_epoch_id = snapshot.epoch_id
        desired: dict[tuple[str, str], ActiveLinkInfo] = {}
        self._teardown_pairs.clear()

        # Snapshot is replace-not-merge for both _desired_links and
        # _ome_view captures the OME's stated
        # truth derived from the snapshot's carrier and scheduling_state
        # fields, independent of any safety-net override applied later
        # via _apply_events_to_desired. The C-A repro test compares
        # _ome_view to _desired_links to surface divergence.
        new_ome_view: dict[tuple[str, str], tuple[bool, bool, SchedulingState]] = {}

        for link in snapshot.links:
            pair = (link.node_a, link.node_b)
            # Derive (visible, scheduled, sched_state) from the
            # snapshot's CarrierState + scheduling_state metadata.
            # UP → (True, True, sched_state).
            # LOWERLAYERDOWN → (True, False, sched_state).
            # DOWN → (False, False, sched_state).
            from nodalarc.models.link_state import CarrierState as _Carrier

            sched_state = link.scheduling_state
            if link.carrier == _Carrier.UP:
                new_ome_view[pair] = (True, True, sched_state)
            elif link.carrier == _Carrier.LOWERLAYERDOWN:
                new_ome_view[pair] = (True, False, sched_state)
            else:
                new_ome_view[pair] = (False, False, sched_state)

            if not snapshot_row_is_up(link, snapshot_sim_time=snapshot.sim_time):
                continue
            pair, info = desired_link(
                link,
                terminal_interface_names=self._terminal_interface_names,
                long_delay_pairs=self._long_delay_pairs,
                epoch_id=snapshot.epoch_id,
                authority_sim_time=snapshot.sim_time,
                authority_source="link_state_snapshot",
                authority_sequence=snapshot.snapshot_seq,
            )
            desired[pair] = info
            if sched_state == "teardown":
                self._teardown_pairs.add(pair)
            else:
                self._teardown_pairs.discard(pair)

        # Replace _desired_links entirely — snapshot is authoritative.
        # Replace _ome_view entirely for the same reason: it is the OME's
        # stated truth at snapshot time.
        self._desired_links = desired
        self._ome_view = new_ome_view
        self._leaving_reasons = {
            pair: reason
            for pair, reason in self._leaving_reasons.items()
            if pair in self._actual_links
        }

        log.debug("LinkStateSnapshot seq=%d: %d links", snapshot.snapshot_seq, len(desired))
        return desired

    def stop(self) -> None:
        """End the dispatch loop: run() wakes at once and shuts down in order."""
        self._running = False
        self._stop_requested.set()

    def supersede(self, reason: str) -> None:
        """Stop for good because another Scheduler now commands the session.

        run() shuts down in order and then raises DispatcherSuperseded with
        ``reason``.
        """
        log.info("%s", reason)
        self._superseded_reason = reason
        self._dispatch_blocked_reason = reason
        self.stop()

    # ------------------------------------------------------------------
    # Dispatch Worker: background task, I/O at own pace
    # ------------------------------------------------------------------

    async def _dispatch_worker(self, nc) -> None:
        """Background task: reconcile actual state with desired state.

        Reads desired from the queue, diffs against actual, dispatches
        BatchLinkDown/Up to Node Agents, publishes LinkUp/Down events.

        Drains queue to latest desired state before reconciling — ensures
        the worker always operates on current state, not stale intermediates.

        Can take seconds (Node Agent I/O). The decision callbacks continue
        processing NATS events while this worker is busy.
        """
        log.debug("Dispatch worker started")
        while self._running:
            intent = await self._dispatch_queue.get()

            # A stopping dispatcher starts no new reconcile: the session's pods
            # may already be going away, and a reconcile or audit against them
            # would report their removal as kernel faults.
            if intent is None or self._stop_requested.is_set():
                break

            # Correctness boundary for seek: no old-epoch event/snapshot/scenario
            # intent may reach the actuator while suspended. _discard_pending_
            # dispatch_intents() is only an optimization; this guard is the
            # invariant that protects kernel state during epoch replacement.
            if self._suspended and intent.source != "resume":
                log.debug("Dropping %s dispatch intent while seek-suspended", intent.source)
                continue

            # Drain queue to latest intent. rebaseline_counts is OR'd
            # across drained entries — it's a side effect that must not
            # be lost when a snapshot intent is superseded.
            rebaseline = intent.rebaseline_counts
            drained = 0
            while not self._dispatch_queue.empty():
                try:
                    next_intent = self._dispatch_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if next_intent is None:
                    intent = None
                    break
                rebaseline = rebaseline or next_intent.rebaseline_counts
                intent = next_intent
                drained += 1

            if intent is None:
                break

            if drained > 0:
                log.debug("Dispatch worker: drained %d stale entries from queue", drained)

            if rebaseline:
                self._rebaseline_active_counts()

            log.debug(
                "Dispatch worker: processing %s intent with %d links (actual has %d)",
                intent.source,
                len(intent.desired),
                len(self._actual_links),
            )

            try:
                async with self._actuation_lock:
                    await self._reconcile_links(
                        intent.desired,
                        nc,
                        intent.sim_time,
                        intent.down_reasons,
                        intent.forced_bbm_pairs,
                    )
                await self._run_due_clean_kernel_audit(sim_time=intent.sim_time)
            except DispatcherSuperseded:
                # Routine lifecycle end — already logged and published at
                # info by _stop_if_superseded. A critical here would be a
                # false alarm on every session switch.
                raise
            except Exception as exc:
                self._dispatch_blocked_reason = str(exc)
                self.stop()
                log.critical(
                    "Dispatch worker stopped for session=%s generation=%s: %s",
                    self._session_id,
                    self._wiring_generation,
                    exc,
                )
                raise

        log.debug("Dispatch worker stopped")

    # ------------------------------------------------------------------
    # Control Plane: scenario command handling
    # ------------------------------------------------------------------

    def _scenario_known_node_ids(self) -> set[str]:
        """Runtime node IDs accepted by scenario commands.

        Scenario commands are operator/debug controls over the active runtime
        graph. Unknown IDs must fail explicitly; accepting stale fixture names
        would create overrides that silently match nothing.
        """
        nodes: set[str] = set(self._terminal_capacities)
        for maps in (
            self._desired_links,
            self._actual_links,
            self._ome_view,
        ):
            for node_a, node_b in maps:
                nodes.add(node_a)
                nodes.add(node_b)
        return nodes

    def _unknown_scenario_node_ids(self, *node_ids: str) -> list[str]:
        known = self._scenario_known_node_ids()
        return sorted({node_id for node_id in node_ids if node_id not in known})

    async def _on_scenario_command(self, msg) -> None:
        """Handle a scenario injection command (core NATS request/reply).

        Parses the command, mutates override state, and enqueues a
        DispatchIntent. Runs on the main event loop — no thread boundary.
        """
        import json as _json

        from scheduler.scenario_handler import (
            ClearAllOverrides,
            InjectLinkDown,
            InjectSatelliteLoss,
            ReleaseLinkOverride,
            RestoreSatellite,
            parse_scenario_command,
        )

        try:
            cmd = parse_scenario_command(msg.data)
        except ValueError as exc:
            await msg.respond(_json.dumps({"status": "error", "msg": str(exc)}).encode())
            return

        node_ids: tuple[str, ...] = ()
        if isinstance(cmd, (InjectLinkDown, ReleaseLinkOverride)):
            node_ids = (cmd.node_a, cmd.node_b)
        elif isinstance(cmd, (InjectSatelliteLoss, RestoreSatellite)):
            node_ids = (cmd.node,)

        unknown = self._unknown_scenario_node_ids(*node_ids)
        if unknown:
            await msg.respond(
                _json.dumps(
                    {
                        "status": "error",
                        "msg": "unknown scenario node_id(s): " + ", ".join(unknown),
                    }
                ).encode()
            )
            return

        if not self._suspended and self._current_sim_time is None:
            raise RuntimeError(
                "Cannot dispatch scenario override before receiving OME simulation time"
            )

        if isinstance(cmd, InjectLinkDown):
            pair = (min(cmd.node_a, cmd.node_b), max(cmd.node_a, cmd.node_b))
            self._override_pairs[pair] = cmd.reason
        elif isinstance(cmd, InjectSatelliteLoss):
            self._override_nodes[cmd.node] = "satellite_loss"
        elif isinstance(cmd, ReleaseLinkOverride):
            pair = (min(cmd.node_a, cmd.node_b), max(cmd.node_a, cmd.node_b))
            self._override_pairs.pop(pair, None)
        elif isinstance(cmd, RestoreSatellite):
            self._override_nodes.pop(cmd.node, None)
        elif isinstance(cmd, ClearAllOverrides):
            self._override_pairs.clear()
            self._override_nodes.clear()

        if self._suspended:
            await msg.respond(
                _json.dumps(
                    {"status": "accepted", "note": "scheduler suspended, will apply on resume"}
                ).encode()
            )
            return

        sim_time = self._current_sim_time
        intent = self._build_dispatch_intent(sim_time=sim_time, source="scenario")
        await self._dispatch_queue.put(intent)
        await msg.respond(_json.dumps({"status": "accepted"}).encode())

    async def _reject_repair(self, msg, cmd: OperatorRepairCommand | None, message: str) -> None:
        intervention_id = cmd.intervention_id if cmd else ""
        if cmd is not None:
            details = self._actuation_details(
                node_id=cmd.node_id,
                operation="OperatorRepair",
                failure_class=ActuationFailureClass.NONE,
                intervention_id=cmd.intervention_id,
                reason=message,
            )
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.OPERATOR_REPAIR_REJECTED,
                message=message,
                level="warning",
                details=details,
            )
        response = OperatorRepairResponse(
            status="rejected",
            intervention_id=intervention_id,
            message=message,
        )
        await msg.respond(response.model_dump_json().encode())

    async def _on_operator_repair_command(self, msg) -> None:
        try:
            cmd = OperatorRepairCommand.model_validate_json(msg.data)
        except Exception as exc:
            await msg.respond(
                OperatorRepairResponse(
                    status="rejected",
                    intervention_id="",
                    message=f"Invalid operator repair command: {exc}",
                )
                .model_dump_json()
                .encode()
            )
            return

        if cmd.session_id != self._session_id:
            await self._reject_repair(
                msg, cmd, "Repair command session_id does not match this Scheduler"
            )
            return
        if cmd.wiring_generation != self._wiring_generation:
            await self._reject_repair(msg, cmd, "Repair command wiring_generation is stale")
            return
        if cmd.scheduler_instance_id != self._scheduler_instance_id:
            await self._reject_repair(
                msg, cmd, "Repair command targets a different Scheduler instance"
            )
            return
        if cmd.node_id not in self._tracked_nodes:
            await self._reject_repair(
                msg, cmd, f"{cmd.node_id} chooses no link of this session; nothing to repair"
            )
            return
        if self._suspended:
            await self._reject_repair(
                msg, cmd, "Scheduler is seek-suspended; repair requires stable post-seek authority"
            )
            return
        state = self._node_state(cmd.node_id)
        if state.state == ActuationState.CLEAN:
            await self._reject_repair(msg, cmd, f"Node {cmd.node_id} is already clean")
            return
        if state.recovery.active_intervention_id:
            await self._reject_repair(
                msg,
                cmd,
                f"Node {cmd.node_id} already has active intervention {state.recovery.active_intervention_id}",
            )
            return

        self._repair_original_states[cmd.intervention_id] = state
        active_recovery = RecoveryStatus(
            verify_attempt_count=0,
            last_verify_result=state.recovery.last_verify_result,
            next_verify_after=None,
            verify_exhausted=False,
            operator_action_required=False,
            active_intervention_id=cmd.intervention_id,
        )
        active_state = NodeActuationState(
            node_id=cmd.node_id,
            state=state.state,
            reason_code=state.reason_code,
            since=state.since,
            affected_pairs=state.affected_pairs,
            stale_pairs=state.stale_pairs,
            node_agent_results=state.node_agent_results,
            recovery=active_recovery,
        )
        self._node_actuation[cmd.node_id] = active_state

        details = self._actuation_details(
            node_id=cmd.node_id,
            operation="OperatorRepair",
            failure_class=ActuationFailureClass.NONE,
            state_before=state,
            state_after=active_state,
            intervention_id=cmd.intervention_id,
            reason=cmd.reason,
        )
        await self._publish_scheduler_ops(
            code=SchedulerOpsCode.OPERATOR_REPAIR_REQUESTED,
            message=f"Operator repair requested for {cmd.node_id}",
            level="warning",
            details=details,
        )
        await msg.respond(
            OperatorRepairResponse(
                status="accepted",
                intervention_id=cmd.intervention_id,
                message="Repair accepted; Scheduler will reconcile the node's links to current authority once",
            )
            .model_dump_json()
            .encode()
        )
        task = asyncio.create_task(self._run_operator_repair(cmd))
        self._active_repair_tasks.add(task)
        task.add_done_callback(self._active_repair_tasks.discard)

    async def _run_operator_repair(self, cmd: OperatorRepairCommand) -> None:
        async with self._actuation_lock:
            await self._run_operator_repair_locked(cmd)

    async def _run_operator_repair_locked(self, cmd: OperatorRepairCommand) -> None:
        node_id = cmd.node_id
        sim_time = self._current_sim_time or self._now()
        # Repair tears down and rewires _actual_links; capture entry membership so
        # the recoverable kernel-actual set is republished if repair changed it —
        # on success or on a partial-then-failed repair, not just at the next tick.
        actual_before = self._actual_record()
        pending_before = frozenset(self._pending_since)
        before = self._repair_original_states.pop(cmd.intervention_id, self._node_state(node_id))
        active_recovery = RecoveryStatus(
            verify_attempt_count=0,
            last_verify_result=before.recovery.last_verify_result,
            next_verify_after=None,
            verify_exhausted=False,
            operator_action_required=False,
            active_intervention_id=cmd.intervention_id,
        )
        self._node_actuation[node_id] = NodeActuationState(
            node_id=node_id,
            state=before.state,
            reason_code=before.reason_code,
            since=before.since,
            affected_pairs=before.affected_pairs,
            stale_pairs=before.stale_pairs,
            node_agent_results=before.node_agent_results,
            recovery=active_recovery,
        )
        authority = self._desired_pairs_of(node_id)
        teardown = self._actual_pairs_of(node_id)
        for pair in before.stale_pairs:
            info = self._stale_link_infos.get(pair)
            if info is not None and node_id in self._choosing_nodes(pair):
                teardown.setdefault(pair, info)
        start_details = self._actuation_details(
            node_id=node_id,
            operation="OperatorRepair",
            failure_class=ActuationFailureClass.NONE,
            affected_pairs=set(teardown) | set(authority),
            sim_time=sim_time,
            state_before=before,
            state_after=self._node_state(node_id),
            intervention_id=cmd.intervention_id,
            reason=cmd.reason,
        )
        await self._publish_scheduler_ops(
            code=SchedulerOpsCode.OPERATOR_REPAIR_STARTED,
            message=f"Operator repair started for {node_id}",
            level="warning",
            details=start_details,
        )

        try:
            if teardown:
                down_result = await self._send_batch_down(
                    set(teardown),
                    sim_time.isoformat(),
                    sim_time,
                    self._nc,
                    dict.fromkeys(teardown, "operator_repair"),
                )
                await self._handle_actuation_result(
                    down_result,
                    sim_time=sim_time,
                    operation_context="operator_repair_down",
                    intervention_id=cmd.intervention_id,
                )
                for pair in sorted(down_result.succeeded_pairs):
                    info = self._actual_links.pop(pair, None)
                    self._last_latencies.pop(pair, None)
                    self._decrement_active_counts(pair, info)
                if set(teardown) - set(down_result.succeeded_pairs):
                    raise RuntimeError(
                        f"Repair teardown failed for {sorted(set(teardown) - set(down_result.succeeded_pairs))}"
                    )
                down_verify = await self._send_kernel_inventory(
                    node_id=node_id,
                    expected_up={},
                    expected_down=teardown,
                    sim_time=sim_time,
                )
                if down_verify.has_failures:
                    await self._set_node_nonclean(
                        node_id=node_id,
                        state_name=ActuationState.KERNEL_DIRTY,
                        code=SchedulerOpsCode.KERNEL_DIRTY,
                        operation="OperatorRepairDownVerify",
                        failure_class=ActuationFailureClass.KERNEL_DIRTY,
                        affected_pairs=set(down_verify.failed_pairs),
                        result=down_verify,
                        sim_time=sim_time,
                        intervention_id=cmd.intervention_id,
                        reason="repair teardown proof failed",
                    )
                    raise RuntimeError("Repair teardown proof failed")

            if authority:
                up_result = await self._send_batch_up(
                    set(authority), authority, sim_time.isoformat(), sim_time, self._nc
                )
                await self._handle_actuation_result(
                    up_result,
                    sim_time=sim_time,
                    operation_context="operator_repair_up",
                    intervention_id=cmd.intervention_id,
                )
                for pair in sorted(up_result.succeeded_pairs):
                    self._actual_links[pair] = authority[pair]
                    self._last_latencies[pair] = authority[pair].latencies_ms
                    self._increment_active_counts(pair)
                if set(authority) - set(up_result.succeeded_pairs):
                    raise RuntimeError(
                        f"Repair rewire failed for {sorted(set(authority) - set(up_result.succeeded_pairs))}"
                    )

            final_down = self._kernel_expected_down_of(node_id, authority)
            final_verify = (
                await self._send_kernel_inventory(
                    node_id=node_id,
                    expected_up=authority,
                    expected_down=final_down,
                    sim_time=sim_time,
                )
                if authority or final_down
                else None
            )
            if final_verify is not None and final_verify.has_failures:
                await self._set_node_nonclean(
                    node_id=node_id,
                    state_name=ActuationState.KERNEL_DIRTY,
                    code=SchedulerOpsCode.KERNEL_DIRTY,
                    operation="OperatorRepairFinalVerify",
                    failure_class=ActuationFailureClass.KERNEL_DIRTY,
                    affected_pairs=set(final_verify.failed_pairs),
                    result=final_verify,
                    sim_time=sim_time,
                    intervention_id=cmd.intervention_id,
                    reason="repair final proof failed",
                )
                raise RuntimeError("Repair final proof failed")

            await self._mark_node_clean(
                node_id=node_id,
                sim_time=sim_time,
                intervention_id=cmd.intervention_id,
                reason="operator repair matched current Scheduler authority",
            )
            success_details = self._actuation_details(
                node_id=node_id,
                operation="OperatorRepair",
                failure_class=ActuationFailureClass.NONE,
                affected_pairs=set(teardown) | set(authority),
                sim_time=sim_time,
                state_before=before,
                state_after=self._node_state(node_id),
                intervention_id=cmd.intervention_id,
                reason=cmd.reason,
            )
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.OPERATOR_REPAIR_SUCCEEDED,
                message=f"Operator repair succeeded for {node_id}",
                level="info",
                details=success_details,
            )
        except Exception as exc:
            current = self._node_state(node_id)
            failed_recovery = RecoveryStatus(
                verify_attempt_count=0,
                last_verify_result="operator_repair_failed",
                next_verify_after=next_verify_time(1, now=self._now),
                verify_exhausted=False,
                operator_action_required=False,
                active_intervention_id=None,
            )
            self._node_actuation[node_id] = NodeActuationState(
                node_id=node_id,
                state=ActuationState.KERNEL_DIRTY,
                reason_code=SchedulerOpsCode.OPERATOR_REPAIR_FAILED,
                since=current.since,
                affected_pairs=current.affected_pairs,
                stale_pairs=current.stale_pairs,
                node_agent_results=current.node_agent_results,
                recovery=failed_recovery,
            )
            fail_details = self._actuation_details(
                node_id=node_id,
                operation="OperatorRepair",
                failure_class=ActuationFailureClass.KERNEL_DIRTY,
                affected_pairs=set(teardown) | set(authority),
                sim_time=sim_time,
                state_before=before,
                state_after=self._node_state(node_id),
                intervention_id=cmd.intervention_id,
                reason=str(exc),
            )
            await self._publish_scheduler_ops(
                code=SchedulerOpsCode.OPERATOR_REPAIR_FAILED,
                message=f"Operator repair failed for {node_id}: {exc}",
                level="error",
                details=fail_details,
            )

        # Repair changed kernel-actual; recompute the divergence clock against the SAME
        # effective desired the reconcile worker uses (raw desired minus operator
        # overrides), so a deliberately-withheld pair is never stamped pending here and
        # then flashed faulted — the two writers of _pending_since must agree on "desired".
        # A repaired-up pair leaves pending; a still-down one keeps its origin.
        self._update_pending_since(self._effective_desired_links())
        await self._publish_actual_links_if_changed(actual_before, pending_before)

    # ------------------------------------------------------------------
    # Reconcile-based dispatch — single path to Node Agent
    # ------------------------------------------------------------------

    async def _substrate_refresher(self) -> None:
        """Keep substrate measurements fresh OFF the dispatch path.

        The dispatch worker must never block on Kubernetes I/O — an API
        server hiccup would stall link actuation for its tail latency.
        This task refreshes the cached measurements every 10 s in a
        worker thread; _get_substrate_rtt_ms only reads the cache and
        refuses dispatch loudly past the staleness bound. A transient
        refresh failure is logged and retried next cycle — persistent
        failure surfaces as that loud dispatch refusal, never as silently
        stale physics.
        """
        if not self._required_substrate_pairs:
            return
        while self._running:
            await asyncio.sleep(10.0)
            try:
                await asyncio.to_thread(self._reload_substrate_status)
            except Exception as exc:
                log.warning(
                    "Substrate refresh failed (dispatch refuses at the staleness bound): %s",
                    exc,
                )

    def _reload_substrate_status(self) -> None:
        """Load and validate durable substrate status documents.

        Runs at startup (before serving begins) and from the background
        refresher in a worker thread — never inline on the dispatch path:
        a synchronous Kubernetes read inside dispatch stalls link
        actuation for the API server's tail latency, and it used to run
        there every 10 seconds with a freshly constructed client and
        config load each time.
        """
        if not self._required_substrate_pairs:
            log.debug("No required substrate pairs for this session")
            return
        try:
            if self._substrate_v1 is None:
                import kubernetes
                import kubernetes.client
                import kubernetes.config

                try:
                    kubernetes.config.load_incluster_config()
                except kubernetes.config.config_exception.ConfigException:
                    kubernetes.config.load_kube_config()
                self._substrate_v1 = kubernetes.client.CoreV1Api()

            from nodalarc.platform_config import get_platform_config

            ns = get_platform_config().kubernetes_namespace
            documents = load_substrate_status_documents(k8s_v1=self._substrate_v1, namespace=ns)
            now = self._now()
            self._substrate_by_direction = validate_required_substrate_measurements(
                required_pairs=self._required_substrate_pairs,
                documents_by_source=documents,
                session_id=self._session_id,
                wiring_generation=self._wiring_generation,
                now=now,
            )
            self._last_substrate_reload = now
            log.debug(
                "Loaded substrate status: %d/%d directions",
                len(self._substrate_by_direction),
                len(self._required_substrate_pairs),
            )
        except Exception as exc:
            raise RuntimeError(f"Substrate status load failed: {exc}") from exc

    def _get_substrate_rtt_ms(self, node_a: str, node_b: str) -> float:
        """Get measured substrate RTT for a link pair in ms.

        Returns 0.0 only for LOCAL links. CROSS_NODE links require a real
        substrate measurement; otherwise dispatch fails. This prevents the
        emulator from looking healthy while silently ignoring physical
        substrate latency.
        """
        now = self._now()
        if self._required_substrate_pairs and (
            self._last_substrate_reload is None
            or (now - self._last_substrate_reload).total_seconds() > 45.0
        ):
            # The background refresher owns freshness; dispatch only reads.
            # Past the bound the refresher is broken, and refusing loudly
            # beats actuating links with unverified substrate physics.
            raise RuntimeError(
                "substrate measurements stale (>45s) — background refresh is not "
                "delivering; refusing to dispatch with unverified substrate RTT"
            )
        return resolve_substrate_rtt_ms(
            locator=self._loc,
            measurements_by_direction=self._substrate_by_direction,
            node_a=node_a,
            node_b=node_b,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            now=now,
        )

    def _latency_compensation(
        self, node_a: str, node_b: str, orbital_ms: tuple[float, float]
    ) -> LatencyCompensation:
        """Compute auditable netem compensation from OME's per-direction latency (a_to_b,
        b_to_a) and the measured substrate RTT."""
        substrate_rtt_ms = self._get_substrate_rtt_ms(node_a, node_b)
        try:
            return compensate_latency(
                orbital_a_to_b_ms=orbital_ms[0],
                orbital_b_to_a_ms=orbital_ms[1],
                substrate_rtt_ms=substrate_rtt_ms,
                rtt_to_one_way_policy=self._rtt_to_one_way_policy,
            )
        except ValueError as exc:
            raise ValueError(f"Unrepresentable latency for {node_a}<->{node_b}: {exc}") from exc

    @staticmethod
    def _link_provenance(
        info: ActiveLinkInfo,
        compensation: LatencyCompensation,
        applied_sim_time: datetime,
    ) -> LinkDecisionProvenance:
        if info.range_km is None:
            raise ValueError("Cannot build link provenance without OME-authoritative range_km")
        if info.authority_sim_time is None:
            raise ValueError("Cannot build link provenance without OME authority sim_time")
        if info.authority_source is None:
            raise ValueError("Cannot build link provenance without OME authority source")
        authority_age_ms = (applied_sim_time - info.authority_sim_time).total_seconds() * 1000.0
        return LinkDecisionProvenance(
            authority_source=info.authority_source,
            authority_sim_time=info.authority_sim_time,
            authority_sequence=info.authority_sequence,
            authority_age_ms=authority_age_ms,
            range_km=info.range_km,
            orbital_a_to_b_ms=info.latency_a_to_b_ms,
            orbital_b_to_a_ms=info.latency_b_to_a_ms,
            substrate_rtt_ms=compensation.substrate_rtt_ms,
            substrate_one_way_ms=compensation.substrate_one_way_ms,
            netem_a_to_b_ms=compensation.netem_a_to_b_ms,
            netem_b_to_a_ms=compensation.netem_b_to_a_ms,
            rtt_to_one_way_policy=compensation.rtt_to_one_way_policy,
        )

    def _validate_authority_freshness(
        self,
        pair: tuple[str, str],
        info: ActiveLinkInfo,
        dispatch_sim_time: datetime,
        *,
        operation: str,
    ) -> None:
        """Refuse actuation based on stale or missing OME geometry.

        OME is the only geometry authority. The Scheduler may carry that
        authority to Node Agent, but it must not apply a link using geometry
        whose simulation timestamp is missing, in the future, or older than
        the configured budget.
        """
        if info.authority_sim_time is None:
            raise ValueError(
                f"{operation} for {pair} has no OME authority sim_time; "
                "refusing to dispatch with untraceable geometry"
            )
        if info.authority_source is None:
            raise ValueError(
                f"{operation} for {pair} has no OME authority source; "
                "refusing to dispatch with untraceable geometry"
            )
        try:
            age_s = (dispatch_sim_time - info.authority_sim_time).total_seconds()
        except TypeError as exc:
            raise ValueError(
                f"{operation} for {pair} has incompatible simulation timestamps: "
                f"dispatch={dispatch_sim_time!r} authority={info.authority_sim_time!r}"
            ) from exc

        if age_s < -1e-9:
            raise ValueError(
                f"{operation} for {pair} uses future OME geometry: "
                f"authority_sim_time={info.authority_sim_time.isoformat()} "
                f"dispatch_sim_time={dispatch_sim_time.isoformat()}"
            )
        if age_s - self._max_latency_age_s > 1e-9:
            raise ValueError(
                f"{operation} for {pair} uses stale OME geometry: "
                f"age={age_s:.6f}s exceeds max_latency_age_s={self._max_latency_age_s:.6f}s "
                f"(authority_source={info.authority_source}, "
                f"authority_sequence={info.authority_sequence})"
            )

    async def _reconcile_links(
        self,
        desired: dict[tuple[str, str], ActiveLinkInfo],
        nc,
        sim_time: datetime,
        down_reasons: dict[tuple[str, str], str] | None = None,
        forced_bbm_pairs: frozenset[tuple[str, str]] | None = None,
    ) -> None:
        """Reconcile _actual_links toward desired state via Node Agent dispatch.

        THE SINGLE PATH TO THE NODE AGENT FOR LINK STATE.

        Local links change in three batches (``_reconcile_staged``): the downs that must
        go before any up, every up, then the downs of the nodes that made before they
        broke. When no node makes first, that is every down and then every up.
        """
        if down_reasons is None:
            down_reasons = {}
        if forced_bbm_pairs is None:
            forced_bbm_pairs = frozenset()

        # Kernel-actual membership at entry. Captured before any mutation so the
        # finally below publishes the corrected set on EVERY exit — including a stage
        # that popped/added _actual_links and then hit a fatal dispatch failure that
        # raised (via _handle_actuation_result -> _halt_dispatcher). Without the
        # finally, that raise would skip the publish and leave the retained snapshot
        # listing a torn-down pair as still up — the exact masking this fix removes.
        # Mirrors _run_operator_repair_locked, which publishes outside its try/except.
        actual_before = self._actual_record()
        pending_before = frozenset(self._pending_since)
        try:
            await self._run_due_kernel_verifications(sim_time=sim_time)

            # Long-delay contacts follow their own order (stop admission, then close each end
            # when its last packet has arrived); every other link closes and opens as before.
            long_delay = plan_long_delay_contacts(
                {p: i for p, i in self._actual_links.items() if p in self._long_delay_pairs},
                {p: i for p, i in desired.items() if p in self._long_delay_pairs},
                epoch_id=self._last_snapshot_epoch_id,
                down_reasons=down_reasons,
            )
            # A long-delay ground pass opens to a station only while its kernel state is
            # dispatchable, as every ground LinkUp does; stops and closes still run.
            long_delay = replace(
                long_delay,
                open=frozenset(
                    self._filter_blocked_ups(set(long_delay.open), operation="BatchLinkUp")
                ),
            )
            due = {
                pair: ends
                for pair, ends in due_ends(self._actual_links, now_mono=self._monotonic()).items()
                if pair not in long_delay.forced and pair not in long_delay.open
            }
            diff = diff_link_state(
                {p: i for p, i in self._actual_links.items() if p not in self._long_delay_pairs},
                {p: i for p, i in desired.items() if p not in self._long_delay_pairs},
            )
            to_remove = self._filter_blocked_downs(diff.to_remove, operation="BatchLinkDown")
            to_add = self._filter_blocked_ups(diff.to_add, operation="BatchLinkUp")
            # A link OME moved to other terminals comes up on them only in a pass that
            # takes it down on the terminals it holds: a link's record is kept by pair.
            to_add -= diff.reassigned - to_remove
            reassigned = frozenset(diff.reassigned & to_remove)
            if reassigned:
                log.info(
                    "Link(s) OME assigned other terminals go down on the terminals they "
                    "hold, then up on the assigned ones: %s",
                    sorted(reassigned),
                )
                for pair in reassigned:
                    self._leaving_reasons[pair] = "terminals_reassigned"
            to_update_latency = self._filter_blocked_ups(
                diff.to_update_latency, operation="SetLatency"
            )

            # Refresh authority metadata on all active links that appear in the
            # current desired state, BEFORE the no-change early return. The numeric
            # diff gates tc/netem re-application (no point re-applying identical
            # delay), but authority provenance must advance on every accepted snapshot
            # even when physics values are unchanged. Without this, a link stable for
            # 100 ticks retains provenance from tick 1.
            for pair, actual_info in self._actual_links.items():
                desired_info = desired.get(pair)
                if desired_info is None:
                    continue
                if desired_info.authority_sim_time is None:
                    continue
                if (
                    actual_info.authority_sim_time is not None
                    and desired_info.authority_sim_time < actual_info.authority_sim_time
                ):
                    continue
                actual_info.authority_sim_time = desired_info.authority_sim_time
                actual_info.authority_source = desired_info.authority_source
                actual_info.authority_sequence = desired_info.authority_sequence

            if not (to_remove or to_add or to_update_latency or due) and long_delay.empty:
                await self._reconcile_carriers(sim_time=sim_time)
                return

            # Publish-before-await: stamp the in_flight->faulted clock for the pairs we are
            # about to bring up and publish it BEFORE the dispatch awaits. A slow or hung
            # BatchLinkUp / MBB acquire otherwise leaves VS-API with no Scheduler-owned
            # elapsed for the whole duration of the await, and a diverged pair with no
            # elapsed reads as calm in_flight on the client — so a stuck up would never fault
            # at fault_after_ms (the exact masking the divergence clock exists to prevent).
            # Re-baseline the publish guards so the finally republishes only on a
            # dispatch-driven change (converged/torn-down pairs), not the same set twice.
            self._update_pending_since(desired)
            try:
                await self._publish_actual_links_if_changed(actual_before, pending_before)
            except Exception:
                log.exception("Failed to publish pending clock before dispatch awaits")
            actual_before = self._actual_record()
            pending_before = frozenset(self._pending_since)

            sim_iso = sim_time.isoformat()

            if due or not long_delay.empty:
                await self._reconcile_long_delay(
                    long_delay, due, desired, sim_iso, sim_time, nc, down_reasons
                )

            try:
                await self._reconcile_staged(
                    to_remove,
                    to_add,
                    desired,
                    sim_iso,
                    sim_time,
                    nc,
                    down_reasons,
                    # A link moved to other terminals goes down before it comes up.
                    forced_bbm_pairs | reassigned,
                )
            finally:
                # The reason holds for this pass's down alone.
                for pair in reassigned:
                    self._leaving_reasons.pop(pair, None)

            await self._reconcile_carriers(sim_time=sim_time)

            if to_update_latency:
                await self._update_latencies(to_update_latency, desired, sim_time)

            if to_add or to_remove:
                added_str = ", ".join(f"{a}<->{b}" for a, b in sorted(to_add)) if to_add else ""
                removed_str = (
                    ", ".join(f"{a}<->{b}" for a, b in sorted(to_remove)) if to_remove else ""
                )
                parts = []
                if to_add:
                    parts.append(f"up=[{added_str}]")
                if to_remove:
                    parts.append(f"down=[{removed_str}]")
                log.info(
                    "Link state changed [%s, active=%d]",
                    ", ".join(parts),
                    len(self._actual_links),
                )
            else:
                log.debug(
                    "Reconcile: no changes (%d active)",
                    len(self._actual_links),
                )
        finally:
            # Recompute the divergence clock against the desired we just reconciled
            # toward, then edge-publish. Both run in finally so a halt-raise still
            # records pending and publishes the corrected set. A no-op when neither the
            # actual record nor the pending set changed; any committed change is
            # published even on a halt-raise. A
            # publish failure is logged, not raised — it must not mask the in-flight
            # dispatch exception (same guard idiom as _halt_dispatcher).
            self._update_pending_since(desired)
            try:
                await self._publish_actual_links_if_changed(actual_before, pending_before)
            except Exception:
                log.exception("Failed to publish kernel-actual snapshot at reconcile exit")
            self._arm_wakeup()

    # ------------------------------------------------------------------
    # What each end of a link hears
    # ------------------------------------------------------------------

    def _learn_interfaces(self, data: bytes) -> bool:
        """Take one node's record of its link interfaces; whether anything in it is new."""
        state = NodeLinkInterfaces.model_validate_json(data)
        if (state.session_id, state.wiring_generation) != (
            self._session_id,
            self._wiring_generation,
        ):
            return False
        changed = self._routers.note(state, now=self._monotonic(), now_wall=self._now())
        for node_id, interface in sorted(changed):
            log.debug(
                "%s/%s is %s",
                node_id,
                interface,
                "on" if state.interfaces[interface].admin_up else "shut",
            )
        return bool(changed)

    async def _handle_link_interfaces(self, data: bytes) -> None:
        """A router turned link interfaces on or off. The far ends notice one light time later;
        the worker works out which, and when."""
        if not self._learn_interfaces(data):
            return
        if self._suspended or self._current_sim_time is None or not self._dispatch_queue.empty():
            # The reconcile that comes first, after the resume or from the queue, reads the same
            # record. A session's routers turn thousands of interfaces on as they start.
            return
        await self._dispatch_queue.put(
            self._build_dispatch_intent(sim_time=self._current_sim_time, source="interfaces")
        )

    def _hears(
        self, pair: tuple[str, str], info: ActiveLinkInfo, end: int, now: float
    ) -> bool | None:
        """Whether an end (0 or 1, in pair order) hears the far end now (``scheduler.hearing``)."""
        sender = 1 - end
        return end_hears(
            sender_interface=self._routers.changes(pair[sender], terminals(info)[sender]),
            sent=recorded_hearing(pair, info).sent[sender],
            light_time_s=info.light_time_s(sender),
            now=now,
        )

    def _hearing_at_open(
        self, pair: tuple[str, str], info: ActiveLinkInfo, now: float
    ) -> LinkHearing:
        """What the two ends of a link hear as it opens. A direction OME says is heard already
        (every link below the long-delay bound, and every link of a session's or a seek's first
        moment) was sent long ago. Any other starts with what an earlier contact of the pair
        still sends toward the same terminal, or with nothing, and counts as sent once the Node
        Agents opened it."""
        sent = []
        for sender in (0, 1):
            receiver = 1 - sender
            earlier = next(
                (
                    recorded_hearing(pair, held).sent[sender]
                    for _key, held_pair, held in self._link_records()
                    if held_pair == pair and terminals(held)[receiver] == terminals(info)[receiver]
                ),
                NEVER_SENT,
            )
            sent.append(SENDING_ALWAYS if info.already_heard[sender] else earlier)
        info.hearing = LinkHearing(sent=(sent[0], sent[1]), carrier=(False, False))
        info.hearing.carrier = (
            bool(self._hears(pair, info, 0, now)),
            bool(self._hears(pair, info, 1, now)),
        )
        return info.hearing

    async def _reconcile_carriers(self, *, sim_time: datetime) -> None:
        """Give each end of each link the carrier the far end's signal gives it now. An end whose
        far router no Node Agent has reported yet keeps what it has."""
        now = self._carriers_judged_at = self._monotonic()
        current: dict[tuple[str, str], dict[str, bool]] = {}
        batches: list[
            tuple[dict[tuple[str, str], ActiveLinkInfo], dict[tuple[str, str], dict[str, bool]]]
        ] = [(self._actual_links, current)]
        for key, pair, info in self._link_records():
            open_ends = remaining_ends(pair, info)
            has = recorded_hearing(pair, info).carrier
            changes = {
                pair[end]: hears
                for end in (0, 1)
                if pair[end] in open_ends
                and (hears := self._hears(pair, info, end, now)) is not None
                and hears != has[end]
            }
            if not changes:
                continue
            if key == pair:
                current[pair] = changes
            else:
                # One command names one contact of a pair.
                batches.append(({pair: info}, {pair: changes}))
        for links, wanted in batches:
            allowed = (
                self._filter_blocked_ups(set(wanted), operation="SetCarrier") if wanted else set()
            )
            changes_by_pair = {pair: wanted[pair] for pair in sorted(allowed)}
            if not changes_by_pair:
                continue
            result = await send_carriers(
                changes=changes_by_pair,
                links=links,
                locator=self._loc,
                pool=self._pool,
                sim_iso=sim_time.isoformat(),
                session_id=self._session_id,
                wiring_generation=self._wiring_generation,
                writer_epoch=self._writer_epoch,
            )
            await self._handle_actuation_result(
                result, sim_time=sim_time, operation_context="carrier"
            )
            for pair in sorted(result.succeeded_pairs):
                hearing = recorded_hearing(pair, links[pair])
                hearing.carrier = (
                    changes_by_pair[pair].get(pair[0], hearing.carrier[0]),
                    changes_by_pair[pair].get(pair[1], hearing.carrier[1]),
                )
            told = [
                f"{node_id} {'hears' if hears else 'no longer hears'} "
                f"{pair[1] if node_id == pair[0] else pair[0]}"
                for pair in sorted(result.succeeded_pairs)
                for node_id, hears in sorted(changes_by_pair[pair].items())
            ]
            if told:
                log.info("Carrier changed: %s", ", ".join(told))

    def _next_carrier_change(self, since: float) -> float | None:
        """When the first change that was still on its way to a far end at ``since`` arrives.
        Only long links have one: on every other link the far end notices at once."""
        times = [
            at
            for _key, pair, info in self._link_records()
            if info.contact is not None
            for sender in (0, 1)
            if (
                at := next_change_at(
                    sender_interface=self._routers.changes(pair[sender], terminals(info)[sender]),
                    sent=recorded_hearing(pair, info).sent[sender],
                    light_time_s=info.light_time_s(sender),
                    now=since,
                )
            )
            is not None
        ]
        return min(times, default=None)

    async def _update_latencies(
        self,
        pairs: set[tuple[str, str]],
        desired: dict[tuple[str, str], ActiveLinkInfo],
        sim_time: datetime,
    ) -> None:
        """Bring the delays of links that stay up to what OME says now, a few links at a time and
        the most wrong first, and give way to a change that waits. The links left differ from
        OME's statement still, so the next pass goes on with them.

        Rejected alternative: update every link before looking at the queue. Every few seconds
        a link that came, went or lost its far end's signal then waited for all of them.
        """
        # Light that arrives meanwhile is a change that waits.
        self._arm_wakeup()

        def error_ms(pair: tuple[str, str]) -> float:
            held, stated = self._actual_links[pair].latencies_ms, desired[pair].latencies_ms
            return max(abs(held[0] - stated[0]), abs(held[1] - stated[1]))

        at_a_time = LATENCY_UPDATES_PER_SERVER * len(self._loc.all_agent_addrs())
        for links in batched(sorted(pairs, key=error_ms, reverse=True), at_a_time, strict=False):
            result = await self._send_authoritative_latency_updates(set(links), desired, sim_time)
            await self._handle_actuation_result(
                result, sim_time=sim_time, operation_context="latency"
            )
            if not self._dispatch_queue.empty():
                return

    async def _send_authoritative_latency_updates(
        self,
        pairs: set[tuple[str, str]],
        desired: dict[tuple[str, str], ActiveLinkInfo],
        sim_time: datetime,
    ) -> ActuationResult:
        """Apply OME-authoritative latency changes for already-active links."""
        result = await send_authoritative_latency_updates(
            pairs=pairs,
            desired=desired,
            locator=self._loc,
            pool=self._pool,
            js=self._js,
            subj_latency=self._subj_latency,
            sim_time=sim_time,
            latency_compensation=self._latency_compensation,
            validate_authority_freshness=self._validate_authority_freshness,
            link_provenance=self._link_provenance,
            interface_rates=self._interface_rates,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            writer_epoch=self._writer_epoch,
        )
        for pair in result.succeeded_pairs:
            self._actual_links[pair].retime(desired[pair])
            self._last_latencies[pair] = desired[pair].latencies_ms
        return result

    async def _reconcile_staged(
        self,
        to_remove: set[tuple[str, str]],
        to_add: set[tuple[str, str]],
        desired: dict[tuple[str, str], ActiveLinkInfo],
        sim_iso: str,
        sim_time: datetime,
        nc,
        down_reasons: dict[tuple[str, str], str] | None = None,
        forced_bbm_pairs: frozenset[tuple[str, str]] | None = None,
    ) -> None:
        """Dispatch one pass's local downs and ups in the order each choosing node needs.

        First downs: the links nothing is chosen for, and the links of a choosing node that
        must break before it makes (they free terminals).
        Ups: every up, on the terminals free by then.
        Last downs: the old links of each choosing node that made first, once its new
        link is up.

        A choosing node breaks first when any of its changed pairs is forced to.
        """
        if down_reasons is None:
            down_reasons = {}
        if forced_bbm_pairs is None:
            forced_bbm_pairs = frozenset()

        # A node that states break-before-make never holds an old link beside a new one.
        forced_break = set(forced_bbm_pairs)
        for pair in to_remove | to_add:
            if any(
                self._handover_modes.get(node_id) == "bbm" for node_id in self._choosing_nodes(pair)
            ):
                forced_break.add(pair)

        # A release whose kernel interface is reused by a same-pass acquire
        # is physically break-before-make: the acquire-then-release order
        # would tear down the interface state the acquire just created
        # (and proved), leaving bookkeeping asserting a link the kernel no
        # longer has.
        collision_downs = interface_colliding_downs(
            to_remove=to_remove,
            to_add=to_add,
            actual=self._actual_links,
            desired=desired,
        )
        newly_forced = collision_downs - forced_break
        if newly_forced:
            log.info(
                "Forced break-before-make for release(s) whose terminal is reused by a "
                "same-pass acquire: %s",
                sorted(newly_forced),
            )
        forced_break.update(collision_downs)

        staged = stage_changes(
            to_remove=to_remove,
            to_add=to_add,
            choosers=self._choosing_nodes,
            terminal_capacities=self._terminal_capacities,
            active_count=self._active_count,
            forced_break_pairs=frozenset(forced_break),
        )

        # --- First downs: free terminals ---
        # Sorted for deterministic dispatch ordering — two runs with different
        # PYTHONHASHSEED must produce identical link-event sequences.
        first_downs = {pair for pair in to_remove if staged.down_goes_first(pair)}
        # Choosing nodes one of whose first downs failed: their terminals were not freed.
        failed_nodes: set[str] = set()
        if first_downs:
            down_result = await self._send_batch_down(
                first_downs, sim_iso, sim_time, nc, down_reasons
            )
            await self._handle_actuation_result(
                down_result, sim_time=sim_time, operation_context="pre_release_down"
            )
            for pair in sorted(first_downs):
                if pair in down_result.succeeded_pairs:
                    info = self._actual_links.pop(pair, None)
                    self._last_latencies.pop(pair, None)
                    self._decrement_active_counts(pair, info)
                else:
                    failed_nodes.update(staged.choosers[pair])

        # --- Ups ---
        # A node that makes first has its spare terminals already. An up of a node that
        # breaks first takes a terminal only if both its nodes have one free now, after the
        # first downs. Sorted iteration makes the winner deterministic when several ups
        # compete for one terminal.
        acquire_ups: set[tuple[str, str]] = set()
        for pair in sorted(to_add):
            if pair in self._actual_links:
                # A link moved to other terminals whose down on the held ones did not
                # succeed. It stays as the kernel has it.
                continue
            if not staged.up_follows_downs(pair):
                acquire_ups.add(pair)
                continue
            if any(node_id in failed_nodes for node_id in staged.choosers[pair]):
                continue
            if all(self._spare_terminals(node_id) > 0 for node_id in pair):
                acquire_ups.add(pair)
            else:
                log.debug(
                    "Up skipped for now, no spare terminal: %s (spare %s)",
                    pair,
                    {node_id: self._spare_terminals(node_id) for node_id in pair},
                )

        if acquire_ups:
            up_result = await self._send_batch_up(acquire_ups, desired, sim_iso, sim_time, nc)
            await self._handle_actuation_result(
                up_result,
                sim_time=sim_time,
                # An up of a pass that also takes links down replaces one of them.
                operation_context="replacement_up" if to_remove else "link_up",
            )
            added = set(up_result.succeeded_pairs)
            for pair in sorted(added):
                self._actual_links[pair] = desired[pair]
                self._last_latencies[pair] = desired[pair].latencies_ms
                self._increment_active_counts(pair)
        else:
            added = set()

        # --- Last downs: the old links of nodes whose new link is up ---
        last_downs = {
            pair for pair in to_remove - first_downs if staged.down_may_follow(pair, added)
        }
        if last_downs:
            down3_result = await self._send_batch_down(
                last_downs, sim_iso, sim_time, nc, down_reasons
            )
            await self._handle_actuation_result(
                down3_result, sim_time=sim_time, operation_context="final_release_down"
            )
            for pair in sorted(down3_result.succeeded_pairs):
                info = self._actual_links.pop(pair, None)
                self._last_latencies.pop(pair, None)
                self._decrement_active_counts(pair, info)

    async def _send_batch_down(
        self,
        pairs: set[tuple[str, str]],
        sim_iso: str,
        sim_time: datetime,
        nc,
        down_reasons: dict[tuple[str, str], str] | None = None,
    ) -> ActuationResult:
        """Close local links at once. Returns structured proof results."""
        if down_reasons is None:
            down_reasons = {}
        return await send_batch_down(
            pairs=pairs,
            actual_links=self._actual_links,
            locator=self._loc,
            pool=self._pool,
            js=self._js,
            subj_link_down=self._subj_link_down,
            sim_iso=sim_iso,
            sim_time=sim_time,
            down_reasons=down_reasons,
            link_down_reason=self._link_down_reason,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            writer_epoch=self._writer_epoch,
            stage=node_agent_pb2.LINK_DOWN_STAGE_CLOSE,
        )

    async def _send_long_delay_stage(
        self,
        pairs: set[tuple[str, str]],
        *,
        stage: int,
        sim_iso: str,
        sim_time: datetime,
        ends: Mapping[tuple[str, str], frozenset[str]] | None = None,
        contact_ids: Mapping[tuple[str, str], str] | None = None,
        links: Mapping[tuple[str, str], ActiveLinkInfo] | None = None,
    ) -> ActuationResult:
        """One stage of long-delay contacts: STOP_ADMISSION at both ends of each pair (or the
        named ends), or CLOSE of the named ends. ``links`` are the records the stage reaches,
        each pair's current contact unless given. The Dispatcher records the result and the
        teardown."""
        return await send_batch_down(
            pairs=pairs,
            actual_links=self._actual_links if links is None else links,
            locator=self._loc,
            pool=self._pool,
            js=self._js,
            subj_link_down=self._subj_link_down,
            sim_iso=sim_iso,
            sim_time=sim_time,
            down_reasons={},
            link_down_reason=self._link_down_reason,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            writer_epoch=self._writer_epoch,
            stage=stage,
            ends=ends,
            contact_ids=contact_ids,
        )

    async def _reconcile_long_delay(
        self,
        plan: LongDelayPlan,
        due: Mapping[tuple[str, str], frozenset[str]],
        desired: dict[tuple[str, str], ActiveLinkInfo],
        sim_iso: str,
        sim_time: datetime,
        nc,
        down_reasons: Mapping[tuple[str, str], str],
    ) -> None:
        """Move each long-delay contact one step: forced closes, stops, relocations, due closes,
        opens and delay changes, in that order. A failure of any stage is held at the nodes that
        choose the link.

        A pair holds its current contact in ``_actual_links``. A pair whose new contact uses
        other terminals keeps its earlier contact draining on its own terminals as an
        overlapping record (``_overlapping``, by pair and contact); each closes on its own."""
        stop_stage = node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION

        # A seek or a scenario command ends the contact at once. Both transmitters stop first,
        # so nothing enters a queue between its count and its reset; then every end still open
        # or draining closes, and what it held is discarded and counted with the cause. Earlier
        # contacts of the pair still draining end the same way.
        forced_overlap = {
            key: ("seek" if info.contact.epoch_id < self._last_snapshot_epoch_id else "scenario")
            for key, info in self._overlapping.items()
            if info.contact is not None
            and (info.contact.epoch_id < self._last_snapshot_epoch_id or key[0] in down_reasons)
        }
        if plan.forced or forced_overlap:
            open_forced = {pair for pair in plan.forced if self._actual_links[pair].drain is None}
            if open_forced:
                stopped = await self._send_long_delay_stage(
                    open_forced, stage=stop_stage, sim_iso=sim_iso, sim_time=sim_time
                )
                await self._handle_actuation_result(
                    stopped, sim_time=sim_time, operation_context="long_delay_forced_stop"
                )
                for pair in sorted(stopped.succeeded_pairs):
                    record_stage_losses(
                        stopped, pair=pair, info=self._actual_links[pair], stage=stop_stage
                    )
            await self._close_long_delay_ends(
                [
                    (
                        pair,
                        pair,
                        self._actual_links[pair],
                        remaining_ends(pair, self._actual_links[pair]),
                        cause,
                    )
                    for pair, cause in sorted(plan.forced.items())
                ]
                + [
                    (key, key[0], info, remaining_ends(key[0], info), forced_overlap[key])
                    for key, info in sorted(self._overlapping.items())
                    if key in forced_overlap
                ],
                prove=False,
                sim_iso=sim_iso,
                sim_time=sim_time,
                down_reasons=down_reasons,
                context="long_delay_forced_close",
            )

        # A contact OME ended, or one whose pair's next pass moved to other terminals: both
        # transmitters stop admitting, and packets already sent keep arriving. The contact stays
        # in a link record, draining, until its ends close.
        if plan.stop:
            stopped = await self._send_long_delay_stage(
                set(plan.stop), stage=stop_stage, sim_iso=sim_iso, sim_time=sim_time
            )
            await self._handle_actuation_result(
                stopped, sim_time=sim_time, operation_context="long_delay_stop"
            )
            # The stop is proven when the acks arrive; the deadlines count from then, never from
            # before the filters were in place.
            stopped_mono = self._monotonic()
            stopped_wall = self._now()
            for pair in sorted(stopped.succeeded_pairs):
                info = self._actual_links[pair]
                if info.contact is None:
                    raise RuntimeError(f"stopped long-delay link {pair} has no contact")
                record_stage_losses(stopped, pair=pair, info=info, stage=stop_stage)
                self._note_sending(pair, info, frozenset(pair), sending=False, at=stopped_mono)
                info.drain = start_drain(
                    pair,
                    info,
                    now_mono=stopped_mono,
                    now_wall=stopped_wall,
                    reason=self._link_down_reason(pair),
                )
                log.info(
                    "Long-delay contact %s of %s<->%s stopped admitting; ends close at %s",
                    info.contact.contact_id,
                    pair[0],
                    pair[1],
                    ", ".join(
                        f"{end.node_id} {end.receives_until.isoformat()}" for end in info.drain.ends
                    ),
                )

        # One direction of an open contact ends or comes back while the other goes on: a node
        # that moves out of sight stops being received one light time after it goes deaf.
        if plan.halt:
            halted = await self._send_long_delay_stage(
                set(plan.halt), stage=stop_stage, sim_iso=sim_iso, sim_time=sim_time, ends=plan.halt
            )
            await self._handle_actuation_result(
                halted, sim_time=sim_time, operation_context="long_delay_halt"
            )
            halted_mono = self._monotonic()
            for pair in sorted(halted.succeeded_pairs):
                info = self._actual_links[pair]
                record_stage_losses(halted, pair=pair, info=info, stage=stop_stage)
                self._note_sending(pair, info, plan.halt[pair], sending=False, at=halted_mono)
        if plan.resume:
            resumed = await resume_sending(
                ends=plan.resume,
                links=self._actual_links,
                locator=self._loc,
                pool=self._pool,
                sim_iso=sim_iso,
                interface_rates=self._interface_rates,
                session_id=self._session_id,
                wiring_generation=self._wiring_generation,
                writer_epoch=self._writer_epoch,
            )
            await self._handle_actuation_result(
                resumed, sim_time=sim_time, operation_context="long_delay_resume"
            )
            resumed_mono = self._monotonic()
            for pair in sorted(resumed.succeeded_pairs):
                info = self._actual_links[pair]
                record_stage_losses(
                    resumed, pair=pair, info=info, stage=node_agent_pb2.LINK_UP_STAGE_OPEN
                )
                self._note_sending(pair, info, plan.resume[pair], sending=True, at=resumed_mono)

        # The pair's draining contact keeps its own terminals; the new pass opens beside it.
        for pair in sorted(plan.relocate):
            held = self._actual_links.get(pair)
            if held is None or held.drain is None or held.contact is None:
                continue
            self._overlapping[(pair, held.contact.contact_id)] = held
            del self._actual_links[pair]
            self._last_latencies.pop(pair, None)

        # Ends whose last packet has arrived: the Node Agent first proves each is still the
        # draining contact the Scheduler stopped, then closes it and counts what it still held.
        now_mono = self._monotonic()
        overlap_due = due_ends(self._overlapping, now_mono=now_mono)
        due_records = [
            (pair, pair, self._actual_links[pair], ends, "drain_deadline")
            for pair, ends in sorted(due.items())
            if pair in self._actual_links and pair not in plan.relocate
        ] + [
            (key, key[0], self._overlapping[key], ends, "drain_deadline")
            for key, ends in sorted(overlap_due.items())
        ]
        if due_records:
            await self._close_long_delay_ends(
                due_records,
                prove=True,
                sim_iso=sim_iso,
                sim_time=sim_time,
                down_reasons=down_reasons,
                context="long_delay_close",
            )

        # Contacts to open, in two stages. PREPARE builds each end with admission stopped, so no
        # packet crosses before both receive paths delay it; OPEN admits at both ends only once
        # both proved PREPARE. A pair that still drains on the same terminals, or whose contact
        # OME renamed, reopens in place: its queue keeps the packets in flight, which go to this
        # same receiver, and the contact that ended is recorded once the new one is prepared at
        # both ends, before the new contact's LinkUp.
        if plan.open:
            await self._retarget_terminals(
                plan.open, desired, sim_iso=sim_iso, sim_time=sim_time, down_reasons=down_reasons
            )
            opening_mono = self._monotonic()
            for pair in sorted(plan.open):
                self._hearing_at_open(pair, desired[pair], opening_mono)
            ended = {
                pair: self._actual_links[pair] for pair in plan.open if pair in self._actual_links
            }
            up_plan, prepared = await self._prepare_long_delay(
                set(plan.open), desired, sim_iso, sim_time
            )
            await self._handle_actuation_result(
                prepared, sim_time=sim_time, operation_context="long_delay_prepare"
            )
            for pair in sorted(prepared.succeeded_pairs):
                await self._reopen_overlapping_ends(
                    pair, desired[pair], prepared, sim_time=sim_time
                )
                old = ended.get(pair)
                if old is None:
                    continue
                # Only an end that still held the ended contact's queue reports it: an end
                # already closed was prepared fresh, its loss recorded at its close.
                reopened = end_loss_records(prepared, pair=pair, info=old, cause="reopened")
                closed_before = old.drain.closed if old.drain is not None else ()
                reopened += stage_only_records(
                    pair,
                    old,
                    reported=frozenset(loss.node_id for loss in (*closed_before, *reopened)),
                    cause="reopened",
                )
                self._actual_links.pop(pair, None)
                self._last_latencies.pop(pair, None)
                self._decrement_active_counts(pair, old)
                await publish_link_down(
                    js=self._js,
                    subject=self._subj_link_down,
                    pair=pair,
                    info=old,
                    sim_time=sim_time,
                    reason=(
                        old.drain.reason if old.drain is not None else self._link_down_reason(pair)
                    ),
                    losses=closed_before + reopened,
                )
            # The barrier: OPEN goes only to contacts whose two ends both proved PREPARE.
            ready = set(prepared.succeeded_pairs)
            opened = (
                await self._open_prepared(up_plan, ready, desired, sim_iso, sim_time)
                if ready
                else None
            )
            if opened is not None:
                await self._handle_actuation_result(
                    opened, sim_time=sim_time, operation_context="long_delay_open"
                )
            opened_mono = self._monotonic()
            for pair in sorted(opened.succeeded_pairs if opened is not None else ()):
                info = desired[pair]
                self._note_sending(pair, info, frozenset(pair), sending=True, at=opened_mono)
                record_stage_losses(
                    opened, pair=pair, info=info, stage=node_agent_pb2.LINK_UP_STAGE_OPEN
                )
                self._actual_links[pair] = info
                self._last_latencies[pair] = info.latencies_ms
                self._increment_active_counts(pair)

        if plan.latency:
            changed = await self._send_authoritative_latency_updates(
                set(plan.latency), desired, sim_time
            )
            await self._handle_actuation_result(
                changed, sim_time=sim_time, operation_context="long_delay_latency"
            )

    @staticmethod
    def _note_sending(
        pair: tuple[str, str],
        info: ActiveLinkInfo,
        node_ids: frozenset[str],
        *,
        sending: bool,
        at: float,
    ) -> None:
        """The link carries what the named ends send from ``at`` on, or no longer does."""
        for node_id in node_ids:
            recorded_hearing(pair, info).note(pair.index(node_id), sending=sending, at=at)

    async def _close_long_delay_ends(
        self,
        records: list[tuple[object, tuple[str, str], ActiveLinkInfo, frozenset[str], str]],
        *,
        prove: bool,
        sim_iso: str,
        sim_time: datetime,
        down_reasons: Mapping[tuple[str, str], str],
        context: str,
    ) -> None:
        """CLOSE the named ends of long-delay link records, each ``(key, pair, record, ends,
        cause)``: the key is the pair for a pair's current contact, or (pair, contact) for an
        earlier contact still draining. ``prove`` first proves each end in the stage the
        Scheduler holds it in. A record whose last end closes is torn down with its LinkDown.
        Records of one pair close in separate commands: each names its own contact."""
        remaining = list(records)
        while remaining:
            seen: set[tuple[str, str]] = set()
            batch, later = [], []
            for record in remaining:
                (later if record[1] in seen else batch).append(record)
                seen.add(record[1])
            remaining = later
            links = {pair: info for _key, pair, info, _ends, _cause in batch}
            ends = {pair: end_ids for _key, pair, _info, end_ids, _cause in batch}
            if prove:
                proven = await verify_long_delay_ends(
                    ends=ends,
                    actual_links=links,
                    locator=self._loc,
                    pool=self._pool,
                    sim_iso=sim_iso,
                    interface_rates=self._interface_rates,
                    session_id=self._session_id,
                    wiring_generation=self._wiring_generation,
                    writer_epoch=self._writer_epoch,
                )
                await self._handle_actuation_result(
                    proven, sim_time=sim_time, operation_context=f"{context}_proof"
                )
            closed = await self._send_long_delay_stage(
                set(ends),
                stage=node_agent_pb2.LINK_DOWN_STAGE_CLOSE,
                sim_iso=sim_iso,
                sim_time=sim_time,
                ends=ends,
                links=links,
            )
            await self._handle_actuation_result(
                closed, sim_time=sim_time, operation_context=context
            )
            for key, pair, info, end_ids, cause in batch:
                if pair not in closed.succeeded_pairs:
                    continue
                records_now = end_loss_records(closed, pair=pair, info=info, cause=cause)
                if info.drain is not None:
                    info.drain = replace(
                        info.drain,
                        ends=tuple(end for end in info.drain.ends if end.node_id not in end_ids),
                        closed=info.drain.closed + records_now,
                    )
                    if info.drain.ends:
                        continue
                    losses = info.drain.closed
                    reason = info.drain.reason
                else:
                    losses = records_now
                    reason = self._link_down_reason(pair)
                if cause == "seek":
                    reason = "seek"
                elif cause == "scenario":
                    reason = down_reasons[pair]
                await self._tear_down_long_delay_record(
                    key, pair, info, sim_time=sim_time, reason=reason, losses=losses
                )

    async def _tear_down_long_delay_record(
        self,
        key: object,
        pair: tuple[str, str],
        info: ActiveLinkInfo,
        *,
        sim_time: datetime,
        reason: str,
        losses: tuple[LinkEndLoss, ...],
    ) -> None:
        """Every end of a long-delay contact closed: its record goes, its terminals are free, and
        its LinkDown, with what each end lost, is published."""
        if key == pair:
            self._actual_links.pop(pair, None)
            self._last_latencies.pop(pair, None)
        else:
            self._overlapping.pop(key, None)  # type: ignore[arg-type]
        self._decrement_active_counts(pair, info)
        await publish_link_down(
            js=self._js,
            subject=self._subj_link_down,
            pair=pair,
            info=info,
            sim_time=sim_time,
            reason=reason,
            losses=losses,
        )

    async def _retarget_terminals(
        self,
        opening: frozenset[tuple[str, str]],
        desired: Mapping[tuple[str, str], ActiveLinkInfo],
        *,
        sim_iso: str,
        sim_time: datetime,
        down_reasons: Mapping[tuple[str, str], str],
    ) -> None:
        """Before contacts open, close every draining end of another pair on a terminal they
        use: OME pointed that terminal at a new peer before the old peer's last packet arrived,
        so what the end still holds can no longer be received ("retargeted"). A draining end of
        the same pair on such a terminal stays: the same peer takes its terminal back, and the
        new contact's PREPARE reopens that queue in place. A terminal still open for another
        contact is a broken allocation, refused."""
        wanted: dict[tuple[str, str], tuple[str, str]] = {}
        for pair in sorted(opening):
            for node_id, interface in end_terminals(pair, desired[pair]).items():
                wanted[(node_id, interface)] = pair
        records: list[tuple[object, tuple[str, str], ActiveLinkInfo]] = [
            (pair, pair, info) for pair, info in self._actual_links.items()
        ] + [(key, key[0], info) for key, info in self._overlapping.items()]
        retargets = []
        for key, pair, info in sorted(records, key=lambda r: str(r[0])):
            if info.drain is None:
                taken = {
                    terminal
                    for terminal in end_terminals(pair, info).items()
                    if terminal in wanted and wanted[terminal] != pair
                }
                if taken:
                    raise RuntimeError(
                        f"terminals {sorted(taken)} of open contact {pair} are wanted by "
                        f"{sorted({wanted[t] for t in taken})}"
                    )
                continue
            ends = frozenset(
                end.node_id
                for end in info.drain.ends
                if (end.node_id, end.interface) in wanted
                and wanted[(end.node_id, end.interface)] != pair
            )
            if ends:
                retargets.append((key, pair, info, ends, "retargeted"))
        if retargets:
            await self._close_long_delay_ends(
                retargets,
                prove=False,
                sim_iso=sim_iso,
                sim_time=sim_time,
                down_reasons=down_reasons,
                context="long_delay_retarget_close",
            )

    async def _reopen_overlapping_ends(
        self,
        pair: tuple[str, str],
        new: ActiveLinkInfo,
        prepared: ActuationResult,
        *,
        sim_time: datetime,
    ) -> None:
        """An earlier contact of ``pair`` still draining on a terminal its new contact uses: the
        new contact's PREPARE reopened that end's queue in place, and reported what the earlier
        contact lost there. That end leaves the earlier contact's drain; the contact is torn down
        when no end of it remains."""
        wanted = set(end_terminals(pair, new).items())
        for key, info in sorted(self._overlapping.items(), key=lambda item: str(item[0])):
            if key[0] != pair or info.drain is None:
                continue
            ends = ends_on(pair, info, wanted)
            if not ends:
                continue
            reopened = tuple(
                loss
                for loss in end_loss_records(prepared, pair=pair, info=info, cause="reopened")
                if loss.node_id in ends
            )
            info.drain = replace(
                info.drain,
                ends=tuple(end for end in info.drain.ends if end.node_id not in ends),
                closed=info.drain.closed + reopened,
            )
            if not info.drain.ends:
                await self._tear_down_long_delay_record(
                    key,
                    pair,
                    info,
                    sim_time=sim_time,
                    reason=info.drain.reason,
                    losses=info.drain.closed,
                )

    async def _adopt_long_delay_state(self) -> None:
        """Adopt the long-delay contacts the kernel carries (``scheduler.long_delay_adoption``):
        survey every terminal of a node with long-delay peers, keep each consistently open
        contact, and stop and drain every
        other carried contact. A pair's older passes still draining become overlapping
        records. A survey or stop that fails refuses the start: a Scheduler that cannot see the
        kernel's contacts cannot command them."""
        when = self._current_sim_time if self._current_sim_time is not None else self._now()
        sim_iso = when.isoformat()
        adopted: list[tuple[object, tuple[str, str], ActiveLinkInfo, object]] = []

        if self._long_delay_pairs:
            nodes = {node_id for pair in self._long_delay_pairs for node_id in pair}
            terminals = sorted(
                (node_id, interface)
                for node_id in nodes
                for interface in self._terminal_interface_names.get(node_id, {}).values()
            )
            surveyed = await survey_assigned_terminals(
                terminals=terminals,
                locator=self._loc,
                pool=self._pool,
                sim_iso=sim_iso,
                session_id=self._session_id,
                wiring_generation=self._wiring_generation,
                writer_epoch=self._writer_epoch,
            )
            unproven = sorted(set(terminals) - set(surveyed.succeeded_pairs))
            if unproven:
                log.error(
                    "Long-delay terminal survey failed for %s: %s",
                    unproven,
                    surveyed.node_agent_details(),
                )
                raise RuntimeError(
                    f"long-delay terminal survey failed for {unproven}; refusing to start"
                )
            empty = EndSurvey(
                carried_contact_id="",
                admission_stopped=False,
                receive_latency_ms=0.0,
                carried_peer="",
                carrier=False,
            )
            by_pair: dict[tuple[str, str], list[tuple[ActiveLinkInfo, object]]] = {}
            for (pair, name), (interfaces, surveys) in ground_contacts(surveyed.surveys).items():
                if pair not in self._long_delay_pairs:
                    raise RuntimeError(
                        f"a terminal carries contact {name} of {pair}, which the session does not "
                        "class long-delay"
                    )
                found = classify_surveyed_pair(
                    pair, {node_id: surveys.get(node_id, empty) for node_id in pair}
                )
                info = adopted_link_info(pair, (interfaces[pair[0]], interfaces[pair[1]]), found)
                by_pair.setdefault(pair, []).append((info, found))
            for pair, passes in sorted(by_pair.items()):
                passes.sort(key=lambda item: (item[1].contact.epoch_id, item[1].contact.opened_at))
                adopted.append((pair, pair, *passes[-1]))
                for info, found in passes[:-1]:
                    if isinstance(found, AdoptedOpen):
                        raise RuntimeError(
                            f"{pair} carries an open contact {found.contact.contact_id} older than "
                            "another of its contacts"
                        )
                    adopted.append(((pair, found.contact.contact_id), pair, info, found))

        recovered = []
        for key, pair, info, found in adopted:
            if key == pair:
                self._actual_links[pair] = info
                self._last_latencies[pair] = info.latencies_ms
            else:
                self._overlapping[key] = info  # type: ignore[index]
            if isinstance(found, AdoptedOpen):
                log.info(
                    "Adopted open long-delay contact %s of %s<->%s",
                    found.contact.contact_id,
                    pair[0],
                    pair[1],
                )
            else:
                recovered.append((key, pair, info, found))
        if recovered:
            await self._recover_long_delay_contacts(recovered, sim_iso=sim_iso, when=when)
        self._rebaseline_active_counts()
        self._arm_wakeup()

    async def _recover_long_delay_contacts(
        self,
        recovered: list[tuple[object, tuple[str, str], ActiveLinkInfo, object]],
        *,
        sim_iso: str,
        when: datetime,
    ) -> None:
        """Stop every end that carries a recovered contact, naming the contact it carries: an
        interrupted stop finishes, and what waited to be transmitted is purged and counted. Each
        contact then drains from this acknowledgement, the proof that its transmitters stopped.
        Contacts of one pair stop in separate commands: each names its own contact."""
        stop_stage = node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION
        remaining = list(recovered)
        while remaining:
            seen: set[tuple[str, str]] = set()
            batch, later = [], []
            for record in remaining:
                (later if record[1] in seen else batch).append(record)
                seen.add(record[1])
            remaining = later
            links = {pair: info for _key, pair, info, _found in batch}
            stopped = await self._send_long_delay_stage(
                set(links),
                stage=stop_stage,
                sim_iso=sim_iso,
                sim_time=when,
                ends={pair: frozenset(found.carried) for _key, pair, _info, found in batch},
                contact_ids={
                    (node_id, end_terminals(pair, info)[node_id]): name
                    for _key, pair, info, found in batch
                    for node_id, name in found.carried.items()
                },
                links=links,
            )
            unstopped = sorted(set(links) - set(stopped.succeeded_pairs))
            if unstopped:
                log.error(
                    "Stop of recovered long-delay contacts failed for %s: %s",
                    unstopped,
                    stopped.node_agent_details(),
                )
                raise RuntimeError(
                    f"stop of recovered long-delay contacts failed for {unstopped}; refusing to "
                    "start"
                )
            stopped_mono = self._monotonic()
            stopped_wall = self._now()
            for _key, pair, info, found in batch:
                record_stage_losses(stopped, pair=pair, info=info, stage=stop_stage)
                self._note_sending(pair, info, frozenset(pair), sending=False, at=stopped_mono)
                info.drain = recover_drain(
                    pair,
                    info,
                    carried=found.carried,
                    stopped_mono=stopped_mono,
                    stopped_wall=stopped_wall,
                    longest_delay_s=self._long_delay_bounds_s[pair],
                )
                log.info(
                    "Recovered long-delay contact %s of %s<->%s: ends %s stopped, close at %s",
                    found.contact.contact_id,
                    pair[0],
                    pair[1],
                    ", ".join(f"{node} ({name})" for node, name in sorted(found.carried.items())),
                    ", ".join(
                        f"{end.node_id} {end.receives_until.isoformat()}" for end in info.drain.ends
                    ),
                )

    def _arm_wakeup(self) -> None:
        """Wake the dispatch worker when light that is on its way arrives: when the next draining
        end is due to close, or the next end starts or stops hearing its far end. The wake-up
        only queues an intent; the worker acts."""
        if self._light_wakeup is not None:
            self._light_wakeup.cancel()
            self._light_wakeup = None
        dues = [
            due
            for due in (
                next_close_due(self._actual_links),
                next_close_due(self._overlapping),
                # From the moment the carriers were last judged, never from now: a Node Agent can
                # take longer to answer than light takes to arrive, and what arrived meanwhile
                # is due at once.
                self._next_carrier_change(self._carriers_judged_at),
            )
            if due is not None
        ]
        due = min(dues) if dues else None
        if due is None or not self._running:
            return
        self._light_wakeup = asyncio.create_task(self._wake_at(due))

    async def _wake_at(self, due: float) -> None:
        await asyncio.sleep(max(0.0, due - self._monotonic()))
        if self._current_sim_time is None:
            # Links go up only on OME's clock; a change due on one with no clock seen is a
            # broken lifecycle, and dispatch stops on it.
            self._dispatch_blocked_reason = (
                "a change on a long link is due and no ClockTick has arrived"
            )
            log.critical("Dispatch stopped: %s", self._dispatch_blocked_reason)
            self.stop()
            return
        await self._dispatch_queue.put(
            self._build_dispatch_intent(sim_time=self._current_sim_time, source="drain")
        )

    async def _prepare_long_delay(
        self,
        pairs: set[tuple[str, str]],
        desired: dict[tuple[str, str], ActiveLinkInfo],
        sim_iso: str,
        sim_time: datetime,
    ) -> tuple[LinkUpBatchPlan, ActuationResult]:
        """PREPARE long-delay contacts at both ends; nothing is published."""
        return await prepare_long_delay_contacts(
            pairs=pairs,
            desired=desired,
            locator=self._loc,
            pool=self._pool,
            sim_iso=sim_iso,
            sim_time=sim_time,
            latency_compensation=self._latency_compensation,
            validate_authority_freshness=self._validate_authority_freshness,
            interface_rates=self._interface_rates,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            writer_epoch=self._writer_epoch,
        )

    async def _open_prepared(
        self,
        plan: LinkUpBatchPlan,
        pairs: set[tuple[str, str]],
        desired: dict[tuple[str, str], ActiveLinkInfo],
        sim_iso: str,
        sim_time: datetime,
    ) -> ActuationResult:
        """OPEN prepared long-delay contacts and publish LinkUp for each one proven."""
        return await open_prepared_contacts(
            plan=plan,
            pairs=pairs,
            desired=desired,
            pool=self._pool,
            js=self._js,
            subj_link_up=self._subj_link_up,
            sim_iso=sim_iso,
            sim_time=sim_time,
            validate_authority_freshness=self._validate_authority_freshness,
            link_provenance=self._link_provenance,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            writer_epoch=self._writer_epoch,
        )

    async def _send_batch_up(
        self,
        pairs: set[tuple[str, str]],
        desired: dict[tuple[str, str], ActiveLinkInfo],
        sim_iso: str,
        sim_time: datetime,
        nc,
    ) -> ActuationResult:
        """Open local links (BatchLinkUp, OPEN). Returns structured proof results."""
        now = self._monotonic()
        for pair in pairs & set(desired):
            self._hearing_at_open(pair, desired[pair], now)
        return await send_batch_up(
            pairs=pairs,
            desired=desired,
            locator=self._loc,
            pool=self._pool,
            js=self._js,
            subj_link_up=self._subj_link_up,
            sim_iso=sim_iso,
            sim_time=sim_time,
            latency_compensation=self._latency_compensation,
            validate_authority_freshness=self._validate_authority_freshness,
            link_provenance=self._link_provenance,
            interface_rates=self._interface_rates,
            session_id=self._session_id,
            wiring_generation=self._wiring_generation,
            writer_epoch=self._writer_epoch,
        )

    # ------------------------------------------------------------------
    # Epoch synchronization state machine (PRD v0.71)
    # ------------------------------------------------------------------

    async def _check_epoch_resume(self) -> None:
        """Check if all epoch dependencies are met for resume.

        Does NOT resume — resume only happens on ClockTick. This just
        logs readiness for debugging.
        """
        if not self._suspended:
            return
        if self._epoch_sync.ready_for_clock_resume():
            log.info(
                "Epoch %d: all deps met — waiting for first ClockTick to resume",
                self._expected_epoch_id,
            )

    async def _try_resume_on_clock_tick(self, tick_data: dict) -> None:
        """Attempt to resume from SUSPENDED on a ClockTick with matching epoch_id.

        ALL 4 conditions must be true:
        1. PlaybackState(playing, N) received
        2. SessionEphemeris(N) loaded
        3. LinkStateSnapshot(N) buffered
        4. ClockTick(epoch_id=N) received (this call)
        """
        if not self._suspended:
            return

        missing = self._epoch_sync.missing_resume_dependencies()
        if missing:
            log.warning(
                "Seek resume blocked — epoch_id=%d waiting for: %s",
                self._expected_epoch_id,
                ", ".join(missing),
            )
            return

        # All conditions met — RESUME
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()

        buffered_snapshot = self._epoch_sync.resume()

        # Process the triggering ClockTick's sim_time first — needed for intent
        tick_sim_str = tick_data.get("sim_time")
        if not tick_sim_str:
            log.error("ClockTick missing sim_time on seek resume: %s", tick_data)
            raise ValueError("ClockTick missing sim_time")
        self._current_sim_time = datetime.fromisoformat(tick_sim_str)

        # Apply the buffered LinkStateSnapshot
        if buffered_snapshot:
            desired = self._build_desired_from_snapshot(buffered_snapshot)
            if desired is not None:
                # A link the new epoch does not want was left behind by the seek.
                for pair in self._actual_links:
                    if pair not in desired:
                        self._leaving_reasons[pair] = "seek"
                await self._assert_authority_subset_fail_loud("seek-resume-snapshot")
                intent = self._build_dispatch_intent(
                    sim_time=self._current_sim_time,
                    source="resume",
                    rebaseline_counts=True,
                )
                log.info(
                    "Epoch %d resume: applying buffered snapshot seq=%d (%d links)",
                    self._expected_epoch_id,
                    buffered_snapshot.snapshot_seq,
                    len(intent.desired),
                )
                await self._dispatch_queue.put(intent)

        log.info(
            "RESUMED: epoch_id=%d sim_time=%s",
            self._expected_epoch_id,
            self._current_sim_time,
        )

    async def _epoch_watchdog(self, epoch_id: int) -> None:
        """30-second watchdog for seek epoch synchronization.

        If the seek doesn't resume within 30 seconds, the OME failed to
        publish the required epoch dependencies. Kill the process so K8s
        restarts it — a stuck Scheduler is worse than a restarted one.
        """
        try:
            await asyncio.sleep(30)
            if self._epoch_sync.mark_watchdog_timeout(epoch_id):
                deps = self._epoch_deps_met
                log.error(
                    "FATAL: seek epoch_id=%d timed out after 30s — killing process. "
                    "deps: ephemeris=%s snapshot=%s playing=%s",
                    epoch_id,
                    deps["ephemeris"],
                    deps["snapshot"],
                    self._playback_playing_received,
                )
                self.stop()
        except asyncio.CancelledError:
            pass  # Normal — watchdog cancelled on successful resume
