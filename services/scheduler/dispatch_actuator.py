# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Scheduler Node Agent dispatch actuator.

The Dispatcher owns event ordering and state mutation. This module owns the
side-effectful boundary to Node Agent BatchLinkUp/Down, SetLatency, and
read-only KernelInventory verification. Proof details are preserved instead of
collapsing Node Agent responses to a bare success set.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from nodalarc.models.link_events import (
    LatencyUpdate,
    LinkDown,
    LinkEndCloseCause,
    LinkEndLoss,
    LinkUp,
)
from nodalarc.models.resolved_session import InterfaceRates
from nodalarc.models.scheduler_ops import ActuationFailureClass
from nodalarc.proto import node_agent_pb2
from nodalarc.vxlan import compute_vni

from scheduler.actuation import (
    ActuationResult,
    AgentCommandResult,
    EndLossCounts,
    InterfaceAck,
    build_actuation_result,
    classify_agent_exception,
    classify_agent_response,
)
from scheduler.contact_drain import recorded_hearing, remaining_ends
from scheduler.desired_state import ActiveLinkInfo, StageLoss
from scheduler.latency_compensator import LatencyCompensation, egress_ms
from scheduler.node_agent_batches import (
    LinkUpBatchPlan,
    build_carrier_batch_plan,
    build_link_down_batch_plan,
    build_link_up_batch_plan,
    carrier_fields,
    link_ends,
    restage_link_up_plan,
    terminal_rates_message,
)

log = logging.getLogger(__name__)


def _log_actuation_latency(
    *,
    operation: str,
    pair_count: int,
    agent_count: int,
    elapsed_ms: float,
    result: ActuationResult,
) -> None:
    """Emit the wall-clock dispatch->ACK latency for one actuator batch.

    This is the raw per-operation actuation latency (BatchLinkUp/Down/SetLatency),
    measured in WALL-CLOCK around the Node Agent RPC round-trip (commit+dispatch ->
    proof), NOT sim-time. Aggregate p50/p95/p99 per operation from debug logs
    during targeted measurement runs to justify or tighten the actuation-latency
    contract (platform scheduler fault-after bound, the in_flight -> faulted bound)
    against real data instead of guessing. Logs at WARNING when the batch had
    failures so a slow/failed actuation is loud, DEBUG otherwise.
    """
    level = logging.WARNING if result.failed_pairs else logging.DEBUG
    log.log(
        level,
        "Actuation latency op=%s pairs=%d agents=%d elapsed_ms=%.1f succeeded=%d failed=%d",
        operation,
        pair_count,
        agent_count,
        elapsed_ms,
        len(result.succeeded_pairs),
        len(result.failed_pairs),
        extra={
            "event": "actuation_latency",
            "operation": operation,
            "pair_count": pair_count,
            "agent_count": agent_count,
            "actuation_latency_ms": elapsed_ms,
            "succeeded": len(result.succeeded_pairs),
            "failed": len(result.failed_pairs),
        },
    )


LinkPair = tuple[str, str]
LatencyCompensationFn = Callable[[str, str, tuple[float, float]], LatencyCompensation]

AuthorityFreshnessValidator = Callable[..., None]
LinkProvenanceBuilder = Callable[..., object]

MAX_NODE_AGENT_INTERFACES_PER_COMMAND = 64


def _chunks(items: list, size: int = MAX_NODE_AGENT_INTERFACES_PER_COMMAND):
    for start in range(0, len(items), size):
        yield start // size, items[start : start + size]


def _chunked_operation_id(base: str, chunk_index: int, chunk_count: int) -> str:
    if chunk_count == 1:
        return base
    return f"{base}-part{chunk_index + 1:03d}of{chunk_count:03d}"


async def _send_chunked_command(
    *,
    addr: str,
    items: list,
    pool: Any,
    operation: str,
    operation_id_base: str,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
    build_request: Callable[[node_agent_pb2.CommandEnvelope, list], Any],
    send: Callable[[Any, Any], Awaitable[Any]],
) -> AgentCommandResult:
    """Send one operation to one agent, chunk by chunk in order, and merge.

    Each chunk is fenced by the same session, wiring generation and writer
    epoch and named by `_chunked_operation_id`. Only the send and the reply's classification
    sit inside the failure boundary: a stub lookup or request construction
    error propagates, and so does cancellation. A chunk classified as failed
    does not stop the chunks after it; every chunk's evidence reaches the
    merged result.
    """
    chunks = list(_chunks(items))
    chunk_results: list[AgentCommandResult] = []
    stub = pool.get_stub(addr)
    for chunk_index, chunk in chunks:
        req = build_request(
            node_agent_pb2.CommandEnvelope(
                operation_id=_chunked_operation_id(operation_id_base, chunk_index, len(chunks)),
                session_id=session_id,
                wiring_generation=wiring_generation,
                writer_epoch=writer_epoch,
                operation_kind=operation,
            ),
            chunk,
        )
        try:
            result = await send(stub, req)
            classified = classify_agent_response(
                result=result,
                requested_interfaces=chunk,
                agent_addr=addr,
                operation=operation,
            )
        except Exception as exc:
            classified = classify_agent_exception(
                exc=exc,
                requested_interfaces=chunk,
                agent_addr=addr,
                operation=operation,
            )
        chunk_results.append(classified)
    return _merge_agent_results(addr=addr, operation=operation, results=chunk_results)


async def _send_batch_down_to_agent(
    *,
    addr: str,
    interfaces: list[node_agent_pb2.InterfaceDown],
    pool: Any,
    sim_iso: str,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> AgentCommandResult:
    return await _send_chunked_command(
        addr=addr,
        items=interfaces,
        pool=pool,
        operation="BatchLinkDown",
        operation_id_base=f"{sim_iso}-down-{addr}",
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        build_request=lambda envelope, chunk: node_agent_pb2.BatchLinkDownRequest(
            envelope=envelope, target_sim_time=sim_iso, interfaces=chunk
        ),
        send=lambda stub, req: stub.async_batch_link_down(req),
    )


async def _send_batch_up_to_agent(
    *,
    addr: str,
    interfaces: list[node_agent_pb2.InterfaceUp],
    pool: Any,
    sim_iso: str,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
    label: str,
) -> AgentCommandResult:
    return await _send_chunked_command(
        addr=addr,
        items=interfaces,
        pool=pool,
        operation="BatchLinkUp",
        operation_id_base=f"{sim_iso}-{label}-{addr}",
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        build_request=lambda envelope, chunk: node_agent_pb2.BatchLinkUpRequest(
            envelope=envelope, target_sim_time=sim_iso, interfaces=chunk
        ),
        send=lambda stub, req: stub.async_batch_link_up(req),
    )


async def _send_carrier_to_agent(
    *,
    addr: str,
    entries: list[node_agent_pb2.CarrierEntry],
    pool: Any,
    sim_iso: str,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> AgentCommandResult:
    return await _send_chunked_command(
        addr=addr,
        items=entries,
        pool=pool,
        operation="SetCarrier",
        operation_id_base=f"{sim_iso}-carrier-{addr}",
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        build_request=lambda envelope, chunk: node_agent_pb2.SetCarrierRequest(
            envelope=envelope, target_sim_time=sim_iso, entries=chunk
        ),
        send=lambda stub, req: stub.async_set_carrier(req),
    )


async def send_carriers(
    *,
    changes: Mapping[LinkPair, Mapping[str, bool]],
    links: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    pool: Any,
    sim_iso: str,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> ActuationResult:
    """Tell ends of open links that they hear the far end, or no longer do (SetCarrier). The
    links themselves stay as they are, and no event is published: the retained link record
    carries each end's carrier."""
    plan = build_carrier_batch_plan(changes=changes, links=links, locator=locator)
    started = time.monotonic()
    agent_results = list(
        await asyncio.gather(
            *[
                _send_carrier_to_agent(
                    addr=addr,
                    entries=entries,
                    pool=pool,
                    sim_iso=sim_iso,
                    session_id=session_id,
                    wiring_generation=wiring_generation,
                    writer_epoch=writer_epoch,
                )
                for addr, entries in sorted(plan.agent_entries.items())
            ]
        )
    )
    result = build_actuation_result(
        operation="SetCarrier",
        requested_pairs=sorted(changes),
        pair_agent_ifaces=plan.pair_agent_ifaces,
        agent_results=agent_results,
    )
    _log_actuation_latency(
        operation="SetCarrier",
        pair_count=len(changes),
        agent_count=len(plan.agent_entries),
        elapsed_ms=(time.monotonic() - started) * 1000.0,
        result=result,
    )
    return result


async def _send_latency_to_agent(
    *,
    agent_addr: str,
    entries: list[node_agent_pb2.LatencyEntry],
    pool: Any,
    sim_time: datetime,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> AgentCommandResult:
    return await _send_chunked_command(
        addr=agent_addr,
        items=entries,
        pool=pool,
        operation="SetLatency",
        operation_id_base=f"{sim_time.isoformat()}-latency-{agent_addr}",
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        build_request=lambda envelope, chunk: node_agent_pb2.SetLatencyRequest(
            envelope=envelope, entries=chunk
        ),
        send=lambda stub, req: stub.async_set_latency(req),
    )


def _merge_agent_results(
    *, addr: str, operation: str, results: list[AgentCommandResult]
) -> AgentCommandResult:
    if not results:
        return AgentCommandResult(
            agent_addr=addr,
            operation=operation,
            requested=(),
            success_acks=frozenset(),
            failure_class=ActuationFailureClass.NONE,
            dirty_kernel=False,
            unknown_outcome=False,
            fence_failure=False,
            writer_fenced=False,
            details={"agent_addr": addr, "operation": operation, "chunks": []},
        )

    if len(results) == 1:
        # The common case: one chunk. Pass the classified result through
        # verbatim so its failure class and per-interface diagnostics
        # (requested/returned/interface_results) survive to the ops events.
        return results[0]

    # Every failure class a chunk can carry must appear here; a class missing
    # from the precedence silently merges to NONE, which both hides the
    # failure from consumers and defeats transport-only detection.
    precedence = [
        ActuationFailureClass.FENCE,
        ActuationFailureClass.KERNEL_DIRTY,
        ActuationFailureClass.UNKNOWN_OUTCOME,
        ActuationFailureClass.AGENT_UNREACHABLE,
        ActuationFailureClass.CLEAN_FAILURE,
    ]
    failure_class = ActuationFailureClass.NONE
    for candidate in precedence:
        if any(result.failure_class == candidate for result in results):
            failure_class = candidate
            break
    unmerged = {
        result.failure_class
        for result in results
        if result.failure_class != ActuationFailureClass.NONE
        and result.failure_class not in precedence
    }
    if unmerged:
        raise RuntimeError(
            f"_merge_agent_results cannot merge failure classes {sorted(unmerged)}; "
            "extend the precedence list"
        )

    def _concat(key: str) -> list:
        merged: list = []
        for result in results:
            merged.extend(result.details.get(key) or [])
        return merged

    return AgentCommandResult(
        agent_addr=addr,
        operation=operation,
        requested=tuple(item for result in results for item in result.requested),
        success_acks=frozenset().union(*(result.success_acks for result in results)),
        failure_class=failure_class,
        dirty_kernel=any(result.dirty_kernel for result in results),
        unknown_outcome=any(result.unknown_outcome for result in results),
        fence_failure=any(result.fence_failure for result in results),
        writer_fenced=any(result.writer_fenced for result in results),
        details={
            "agent_addr": addr,
            "operation": operation,
            "success": all(bool(result.details.get("success")) for result in results),
            "error_code": next(
                (
                    result.details.get("error_code")
                    for result in results
                    if result.failure_class != ActuationFailureClass.NONE
                ),
                "NODE_AGENT_ERROR_UNSPECIFIED",
            ),
            "error_message": "; ".join(
                msg for result in results if (msg := str(result.details.get("error_message") or ""))
            ),
            "dirty_kernel": any(result.dirty_kernel for result in results),
            "unknown_outcome": any(result.unknown_outcome for result in results),
            "fence_failure": any(result.fence_failure for result in results),
            "writer_fenced": any(result.writer_fenced for result in results),
            "requested": _concat("requested"),
            "returned": _concat("returned"),
            "interface_results": _concat("interface_results"),
            "chunks": [result.details for result in results],
        },
    )


def _pass_inventory_entries_for_pair(
    *,
    pair: LinkPair,
    info: ActiveLinkInfo,
    expected_admin_up: bool,
    locator: Any,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
) -> tuple[dict[str, list[node_agent_pb2.KernelInventoryEntry]], set[InterfaceAck]]:
    node_a, node_b = pair
    locality = locator.link_locality(node_a, node_b)
    cross = locality == node_agent_pb2.LOCALITY_CROSS_NODE
    vni = compute_vni(node_a, node_b, info.interface_a, info.interface_b) if cross else 0
    commanded = (0.0, 0.0)
    if expected_admin_up:
        # Prove the kernel against what was COMMANDED, never against a live
        # recomputation: compensation reads measured substrate RTT, which
        # drifts between dispatch and proof, and that drift is not kernel
        # divergence. A link is only proven up after this Scheduler commanded
        # it, and dispatch records the commanded delay on its info.
        if info.commanded_netem_ms is None:
            raise ValueError(
                f"link {pair} is proven up with no commanded delay; only commanded links are proven"
            )
        commanded = info.commanded_netem_ms

    entries_by_agent: dict[str, list[node_agent_pb2.KernelInventoryEntry]] = {}
    ack_keys: set[InterfaceAck] = set()
    # A local pass is proven by one entry, on the one agent that owns both ends, as its
    # LinkUp wired it; a cross-node pass by one entry at each end.
    both_ends = not cross
    for node_id, iface, peer_node, peer_iface in link_ends(pair, info):
        agent = locator.agent_addr(node_id)
        entry = node_agent_pb2.KernelInventoryEntry(
            node_id=node_id,
            interface_name=iface,
            peer_node_id=peer_node,
            peer_interface_name=peer_iface,
            locality=locality,
            vni=vni,
            remote_node_ip=locator.node_ip(locator.k3s_node(peer_node)) if cross else "",
            latency_ms=egress_ms(pair, node_id, commanded),
            expected_admin_up=expected_admin_up,
            **(
                carrier_fields(pair, info, node_id, both_ends=both_ends)
                if expected_admin_up
                else {}
            ),
        )
        if both_ends:
            entry.peer_latency_ms = egress_ms(pair, peer_node, commanded)
        if expected_admin_up:
            # Each end is proven against its own terminal.
            entry.rates.CopyFrom(terminal_rates_message(interface_rates, node_id, iface))
            if both_ends:
                entry.peer_rates.CopyFrom(
                    terminal_rates_message(interface_rates, peer_node, peer_iface)
                )
        entries_by_agent.setdefault(agent, []).append(entry)
        ack_keys.add((agent, node_id, iface))
        if both_ends:
            break
    return entries_by_agent, ack_keys


async def _send_kernel_inventory_to_agent(
    *,
    addr: str,
    entries: list[node_agent_pb2.KernelInventoryEntry],
    pool: Any,
    sim_iso: str,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
    node_id: str,
) -> AgentCommandResult:
    """Send one agent's KernelInventory entries. ``node_id`` names the node whose local passes
    the entries prove; empty for entries that prove or survey long-delay ends."""
    return await _send_chunked_command(
        addr=addr,
        items=entries,
        pool=pool,
        operation="KernelInventory",
        operation_id_base=f"{sim_iso}-kernel-inventory-{node_id or 'long-delay'}-{addr}",
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        build_request=lambda envelope, chunk: node_agent_pb2.KernelInventoryRequest(
            envelope=envelope, target_sim_time=sim_iso, node_id=node_id, entries=chunk
        ),
        send=lambda stub, req: stub.async_kernel_inventory(req),
    )


@dataclass(frozen=True, slots=True)
class PassInventoryRequests:
    """The KernelInventory requests that prove the links one node chooses, by agent: requests
    naming that node for local passes, requests naming none for long-delay ends."""

    requests: tuple[tuple[str, str, tuple[node_agent_pb2.KernelInventoryEntry, ...]], ...]
    pair_agent_ifaces: dict[LinkPair, set[InterfaceAck]]


def pass_inventory_requests(
    *,
    node_id: str,
    expected_up: Mapping[LinkPair, ActiveLinkInfo],
    expected_down: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
) -> PassInventoryRequests:
    """The proof of each link one node chooses. A local pass is proven against the local pass
    layout (a delay queue on each pod interface). A long-delay pass that is up is proven by the
    long-delay inventory (``long_delay_inventory_entries``): its ends still carrying the contact,
    admission open or stopped, the transmit shaper and the delay in front of each. Rejected alternative: the local proof for every pass, which
    finds no pod-interface queue on a long-delay pass and marks its node dirty."""
    local_by_agent: dict[str, list[node_agent_pb2.KernelInventoryEntry]] = {}
    long_delay_by_agent: dict[str, list[node_agent_pb2.KernelInventoryEntry]] = {}
    pair_agent_ifaces: dict[LinkPair, set[InterfaceAck]] = {}
    for expected_admin_up, pairs in ((True, expected_up), (False, expected_down)):
        for pair, info in pairs.items():
            if expected_admin_up and info.contact is not None:
                agent_entries, ack_keys = long_delay_inventory_entries(
                    pair=pair,
                    info=info,
                    node_ids=remaining_ends(pair, info),
                    locator=locator,
                    interface_rates=interface_rates,
                )
                by_agent = long_delay_by_agent
            else:
                agent_entries, ack_keys = _pass_inventory_entries_for_pair(
                    pair=pair,
                    info=info,
                    expected_admin_up=expected_admin_up,
                    locator=locator,
                    interface_rates=interface_rates,
                )
                by_agent = local_by_agent
            pair_agent_ifaces.setdefault(pair, set()).update(ack_keys)
            for agent, entries in agent_entries.items():
                by_agent.setdefault(agent, []).extend(entries)
    # A request naming the node proves local passes; a request naming none proves
    # long-delay ends, as the long-delay audit sends it.
    requests = [
        (agent_addr, node_id, tuple(entries))
        for agent_addr, entries in sorted(local_by_agent.items())
    ] + [
        (agent_addr, "", tuple(entries))
        for agent_addr, entries in sorted(long_delay_by_agent.items())
    ]
    return PassInventoryRequests(requests=tuple(requests), pair_agent_ifaces=pair_agent_ifaces)


async def verify_pass_kernel_inventory(
    *,
    node_id: str,
    expected_up: Mapping[LinkPair, ActiveLinkInfo],
    expected_down: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    pool: Any,
    sim_iso: str,
    sim_time: datetime,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> ActuationResult:
    """Read-only kernel proof of one node's passes for the Scheduler actuation lifecycle: the
    node's periodic clean-state audit and the re-check of a node that is not clean. Each pass
    gets the proof of its class (``pass_inventory_requests``)."""
    del sim_time  # carried by the public signature for call-site symmetry and future audit fields
    planned = pass_inventory_requests(
        node_id=node_id,
        expected_up=expected_up,
        expected_down=expected_down,
        locator=locator,
        interface_rates=interface_rates,
    )
    pair_agent_ifaces = planned.pair_agent_ifaces
    agent_results: list[AgentCommandResult] = []
    if planned.requests:
        agent_results = list(
            await asyncio.gather(
                *[
                    _send_kernel_inventory_to_agent(
                        addr=agent_addr,
                        entries=list(entries),
                        pool=pool,
                        sim_iso=sim_iso,
                        session_id=session_id,
                        wiring_generation=wiring_generation,
                        writer_epoch=writer_epoch,
                        node_id=request_node_id,
                    )
                    for agent_addr, request_node_id, entries in planned.requests
                ]
            )
        )

    requested = sorted(set(expected_up) | set(expected_down))
    return build_actuation_result(
        operation="KernelInventory",
        requested_pairs=requested,
        pair_agent_ifaces=pair_agent_ifaces,
        agent_results=agent_results,
    )


def _stage_loss(counts: EndLossCounts, *, stage: int, end: str) -> StageLoss:
    """What a long-delay end reported at OPEN or STOP. Each stage reports only its own counts;
    another count from it is a contract the Scheduler does not understand, and it refuses."""
    if stage == node_agent_pb2.LINK_UP_STAGE_OPEN:
        unexpected = counts.queue_dropped or counts.discarded_at_close
        unexpected = unexpected or counts.untransmitted_at_stop or counts.transmit_dropped
        loss = StageLoss(refused_before_open=counts.admission_taken)
    elif stage == node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION:
        unexpected = counts.admission_taken or counts.queue_dropped or counts.discarded_at_close
        loss = StageLoss(
            untransmitted_at_stop=counts.untransmitted_at_stop,
            transmit_dropped=counts.transmit_dropped,
        )
    else:
        raise ValueError(f"stage {stage} is not one whose loss waits for the end's close")
    if unexpected:
        raise ValueError(f"{end} reported counts its stage {stage} does not produce: {counts}")
    return loss


def record_stage_losses(
    result: ActuationResult, *, pair: LinkPair, info: ActiveLinkInfo, stage: int
) -> None:
    """Keep what each end of ``pair`` reported at its contact's OPEN or STOP on the contact's
    record, until the end's close or reopen completes the end's loss."""
    pair_ends = {(pair[0], info.interface_a), (pair[1], info.interface_b)}
    for (node_id, interface), counts in sorted(result.end_losses.items()):
        if (node_id, interface) not in pair_ends:
            continue
        reported = _stage_loss(counts, stage=stage, end=f"{node_id}/{interface}")
        info.stage_losses[node_id] = info.stage_losses.get(node_id, StageLoss()).plus(reported)


def end_loss_records(
    result: ActuationResult,
    *,
    pair: LinkPair,
    info: ActiveLinkInfo,
    cause: LinkEndCloseCause,
) -> tuple[LinkEndLoss, ...]:
    """What each end of ``pair`` that this result closed, or reopened for a new contact, lost
    during ``info``'s contact, with the cause: its close's counts and what it reported at the
    contact's OPEN and STOP. The Node Agent reports every count once, since its last report, so
    the counts add."""
    pair_ends = {(pair[0], info.interface_a), (pair[1], info.interface_b)}
    records = []
    for (node_id, interface), counts in sorted(result.end_losses.items()):
        if (node_id, interface) not in pair_ends:
            continue
        stage = info.stage_losses.get(node_id, StageLoss())
        records.append(
            LinkEndLoss(
                node_id=node_id,
                interface=interface,
                cause=cause,
                refused_before_open=stage.refused_before_open,
                untransmitted_at_stop=stage.untransmitted_at_stop + counts.untransmitted_at_stop,
                admission_taken=counts.admission_taken,
                transmit_dropped=stage.transmit_dropped + counts.transmit_dropped,
                queue_dropped=counts.queue_dropped,
                discarded_at_close=counts.discarded_at_close,
                discarded_exact=counts.discarded_exact,
            )
        )
    return tuple(records)


def stage_only_records(
    pair: LinkPair,
    info: ActiveLinkInfo,
    *,
    reported: frozenset[str],
    cause: LinkEndCloseCause,
) -> tuple[LinkEndLoss, ...]:
    """The record of each end of ``pair`` that reported losses at ``info``'s OPEN or STOP but
    neither closed nor reported again when its next contact was prepared: an end a restarted
    Scheduler stopped that already carried the contact being opened. ``reported`` names the ends
    whose records already exist."""
    interfaces = {pair[0]: info.interface_a, pair[1]: info.interface_b}
    return tuple(
        LinkEndLoss(
            node_id=node_id,
            interface=interfaces[node_id],
            cause=cause,
            refused_before_open=stage.refused_before_open,
            untransmitted_at_stop=stage.untransmitted_at_stop,
            admission_taken=0,
            transmit_dropped=stage.transmit_dropped,
            queue_dropped=0,
            discarded_at_close=0,
            discarded_exact=True,
        )
        for node_id, stage in sorted(info.stage_losses.items())
        if node_id not in reported
    )


async def survey_assigned_terminals(
    *,
    terminals: list[tuple[str, str]],
    locator: Any,
    pool: Any,
    sim_iso: str,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> ActuationResult:
    """Read what each terminal of a node with long-delay peers carries
    (KernelInventory with ``survey``): the contact, its peer end, whether admission is stopped,
    the delay in front of it. The peer of a link is what the survey finds, so each entry names
    its terminal only. Results are keyed by (node id, interface). Changes nothing."""
    entries_by_agent: dict[str, list[node_agent_pb2.KernelInventoryEntry]] = {}
    keys: dict[tuple[str, str], set[InterfaceAck]] = {}
    for node_id, interface in sorted(terminals):
        agent = locator.agent_addr(node_id)
        entries_by_agent.setdefault(agent, []).append(
            node_agent_pb2.KernelInventoryEntry(
                node_id=node_id,
                interface_name=interface,
                locality=node_agent_pb2.LOCALITY_LOCAL,
                survey=True,
            )
        )
        keys[(node_id, interface)] = {(agent, node_id, interface)}
    agent_results: list[AgentCommandResult] = []
    if entries_by_agent:
        agent_results = list(
            await asyncio.gather(
                *[
                    _send_kernel_inventory_to_agent(
                        addr=agent_addr,
                        entries=entries_by_agent[agent_addr],
                        pool=pool,
                        sim_iso=sim_iso,
                        session_id=session_id,
                        wiring_generation=wiring_generation,
                        writer_epoch=writer_epoch,
                        node_id="",
                    )
                    for agent_addr in sorted(entries_by_agent)
                ]
            )
        )
    requested = sorted(keys)
    return build_actuation_result(
        operation="KernelInventory",
        requested_pairs=requested,
        pair_agent_ifaces=keys,
        agent_results=agent_results,
    )


async def publish_link_down(
    *,
    js: Any,
    subject: str,
    pair: LinkPair,
    info: ActiveLinkInfo,
    sim_time: datetime,
    reason: str,
    losses: tuple[LinkEndLoss, ...],
) -> None:
    """Record a link's teardown: every end of its contact closed."""
    event = LinkDown(
        sim_time=sim_time,
        wall_time=datetime.now(UTC),
        node_a=pair[0],
        node_b=pair[1],
        interface_a=info.interface_a,
        interface_b=info.interface_b,
        reason=reason,
        contact_id=info.contact.contact_id if info.contact is not None else None,
        losses=losses,
    )
    await js.publish(subject, event.model_dump_json().encode())


def long_delay_inventory_entries(
    *,
    pair: LinkPair,
    info: ActiveLinkInfo,
    node_ids: frozenset[str],
    locator: Any,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
) -> tuple[dict[str, list[node_agent_pb2.KernelInventoryEntry]], set[InterfaceAck]]:
    """KernelInventory entries proving the named ends of a long-delay contact as the Scheduler
    holds each: whether it sends (admission open or stopped), the carrier it has, the contact
    and the delay in front of it as commanded."""
    if info.contact is None:
        raise ValueError(f"{pair} is a local link; its ends have no contact stage")
    if info.commanded_netem_ms is None:
        raise ValueError(f"long-delay link {pair} has no commanded delay to prove")
    node_a, node_b = pair
    locality = locator.link_locality(node_a, node_b)
    cross = locality == node_agent_pb2.LOCALITY_CROSS_NODE
    vni = compute_vni(node_a, node_b, info.interface_a, info.interface_b) if cross else 0
    entries_by_agent: dict[str, list[node_agent_pb2.KernelInventoryEntry]] = {}
    ack_keys: set[InterfaceAck] = set()
    for nid, ifname, peer_nid, peer_ifname in link_ends(pair, info):
        if nid not in node_ids:
            continue
        agent = locator.agent_addr(nid)
        entry = node_agent_pb2.KernelInventoryEntry(
            node_id=nid,
            interface_name=ifname,
            peer_node_id=peer_nid,
            peer_interface_name=peer_ifname,
            locality=locality,
            vni=vni,
            remote_node_ip=locator.node_ip(locator.k3s_node(peer_nid)) if cross else "",
            expected_admin_up=True,
            contact_id=info.end_contact_id(nid),
            receive_latency_ms=egress_ms(pair, peer_nid, info.commanded_netem_ms),
            expected_admission_stopped=not recorded_hearing(pair, info).sending[pair.index(nid)],
            **carrier_fields(pair, info, nid, both_ends=False),
        )
        entry.rates.CopyFrom(terminal_rates_message(interface_rates, nid, ifname))
        # The peer's transmit rate sizes the queue the proof checks.
        entry.peer_rates.CopyFrom(terminal_rates_message(interface_rates, peer_nid, peer_ifname))
        entries_by_agent.setdefault(agent, []).append(entry)
        ack_keys.add((agent, nid, ifname))
    return entries_by_agent, ack_keys


async def verify_long_delay_ends(
    *,
    ends: Mapping[LinkPair, frozenset[str]],
    actual_links: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    pool: Any,
    sim_iso: str,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> ActuationResult:
    """Read-only proof of long-delay contact ends in the stage the Scheduler holds them in."""
    entries_by_agent: dict[str, list[node_agent_pb2.KernelInventoryEntry]] = {}
    pair_agent_ifaces: dict[LinkPair, set[InterfaceAck]] = {}
    for pair, node_ids in sorted(ends.items()):
        agent_entries, ack_keys = long_delay_inventory_entries(
            pair=pair,
            info=actual_links[pair],
            node_ids=node_ids,
            locator=locator,
            interface_rates=interface_rates,
        )
        pair_agent_ifaces[pair] = ack_keys
        for agent, entries in agent_entries.items():
            entries_by_agent.setdefault(agent, []).extend(entries)
    agent_results: list[AgentCommandResult] = []
    if entries_by_agent:
        agent_results = list(
            await asyncio.gather(
                *[
                    _send_kernel_inventory_to_agent(
                        addr=agent_addr,
                        entries=entries_by_agent[agent_addr],
                        pool=pool,
                        sim_iso=sim_iso,
                        session_id=session_id,
                        wiring_generation=wiring_generation,
                        writer_epoch=writer_epoch,
                        node_id="",
                    )
                    for agent_addr in sorted(entries_by_agent)
                ]
            )
        )
    requested = sorted(ends)
    return build_actuation_result(
        operation="KernelInventory",
        requested_pairs=requested,
        pair_agent_ifaces=pair_agent_ifaces,
        agent_results=agent_results,
    )


async def send_batch_down(
    *,
    pairs: set[LinkPair],
    actual_links: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    pool: Any,
    js: Any,
    subj_link_down: str,
    sim_iso: str,
    sim_time: datetime,
    down_reasons: Mapping[LinkPair, str],
    link_down_reason: Callable[[LinkPair], str],
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
    stage: int,
    ends: Mapping[LinkPair, frozenset[str]] | None = None,
    contact_ids: Mapping[tuple[str, str], str] | None = None,
) -> ActuationResult:
    """Send BatchLinkDown to Node Agents.

    A local link closes at once, and its LinkDown is published here with what each end's queue
    held (a sample). A long-delay contact's stages are recorded by the Dispatcher, which
    publishes its LinkDown when the last end closes.
    """
    sorted_pairs = sorted(pairs)
    plan = build_link_down_batch_plan(
        pairs=sorted_pairs,
        actual_links=actual_links,
        locator=locator,
        stage=stage,
        ends=ends,
        contact_ids=contact_ids,
    )
    agent_results: list[AgentCommandResult] = []
    agent_addrs = list(plan.agent_ifaces.keys())
    dispatch_started = time.monotonic()
    if agent_addrs:
        agent_results = list(
            await asyncio.gather(
                *[
                    _send_batch_down_to_agent(
                        addr=addr,
                        interfaces=plan.agent_ifaces[addr],
                        pool=pool,
                        sim_iso=sim_iso,
                        session_id=session_id,
                        wiring_generation=wiring_generation,
                        writer_epoch=writer_epoch,
                    )
                    for addr in agent_addrs
                ]
            )
        )
    dispatch_elapsed_ms = (time.monotonic() - dispatch_started) * 1000.0

    result = build_actuation_result(
        operation="BatchLinkDown",
        requested_pairs=sorted_pairs,
        pair_agent_ifaces=plan.pair_agent_ifaces,
        agent_results=agent_results,
    )
    if agent_addrs:
        _log_actuation_latency(
            operation="BatchLinkDown",
            pair_count=len(sorted_pairs),
            agent_count=len(agent_addrs),
            elapsed_ms=dispatch_elapsed_ms,
            result=result,
        )

    for pair in sorted(result.succeeded_pairs):
        info = actual_links.get(pair)
        if not info or info.contact is not None:
            continue
        await publish_link_down(
            js=js,
            subject=subj_link_down,
            pair=pair,
            info=info,
            sim_time=sim_time,
            reason=down_reasons.get(pair) or link_down_reason(pair),
            losses=end_loss_records(
                result,
                pair=pair,
                info=info,
                cause="scenario" if pair in down_reasons else "end_of_contact",
            ),
        )
    return result


async def _dispatch_link_up_plan(
    *,
    plan: LinkUpBatchPlan,
    pairs: list[LinkPair],
    desired: Mapping[LinkPair, ActiveLinkInfo],
    pool: Any,
    sim_iso: str,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
    label: str,
) -> ActuationResult:
    """Send one BatchLinkUp plan to its Node Agents and judge every pair on the acks."""
    agent_results: list[AgentCommandResult] = []
    agent_addrs = list(plan.agent_ifaces.keys())
    dispatch_started = time.monotonic()
    if agent_addrs:
        agent_results = list(
            await asyncio.gather(
                *[
                    _send_batch_up_to_agent(
                        addr=addr,
                        interfaces=plan.agent_ifaces[addr],
                        pool=pool,
                        sim_iso=sim_iso,
                        session_id=session_id,
                        wiring_generation=wiring_generation,
                        writer_epoch=writer_epoch,
                        label=label,
                    )
                    for addr in agent_addrs
                ]
            )
        )
    dispatch_elapsed_ms = (time.monotonic() - dispatch_started) * 1000.0

    result = build_actuation_result(
        operation="BatchLinkUp",
        requested_pairs=pairs,
        pair_agent_ifaces=plan.pair_agent_ifaces,
        agent_results=agent_results,
    )
    if agent_addrs:
        _log_actuation_latency(
            operation="BatchLinkUp",
            pair_count=len(pairs),
            agent_count=len(agent_addrs),
            elapsed_ms=dispatch_elapsed_ms,
            result=result,
        )
    return result


async def _publish_link_ups(
    *,
    result: ActuationResult,
    plan: LinkUpBatchPlan,
    desired: Mapping[LinkPair, ActiveLinkInfo],
    js: Any,
    subj_link_up: str,
    sim_time: datetime,
    validate_authority_freshness: AuthorityFreshnessValidator,
    link_provenance: LinkProvenanceBuilder,
) -> None:
    """Publish LinkUp for every pair the Node Agents proved open."""
    now = datetime.now(UTC)
    for pair in sorted(result.succeeded_pairs):
        info = desired[pair]
        validate_authority_freshness(pair, info, sim_time, operation="LinkUp")
        if info.range_km is None:
            raise ValueError(f"ActiveLinkInfo for {pair} is missing OME-authoritative range_km")
        event = LinkUp(
            sim_time=sim_time,
            wall_time=now,
            node_a=pair[0],
            node_b=pair[1],
            interface_a=info.interface_a,
            interface_b=info.interface_b,
            latency_a_to_b_ms=info.latency_a_to_b_ms,
            latency_b_to_a_ms=info.latency_b_to_a_ms,
            range_km=info.range_km,
            reason="vis_gained",
            provenance=link_provenance(info, plan.pair_compensation[pair], sim_time),
            contact_id=info.contact.contact_id if info.contact is not None else None,
        )
        await js.publish(subj_link_up, event.model_dump_json().encode())


async def send_batch_up(
    *,
    pairs: set[LinkPair],
    desired: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    pool: Any,
    js: Any,
    subj_link_up: str,
    sim_iso: str,
    sim_time: datetime,
    latency_compensation: LatencyCompensationFn,
    validate_authority_freshness: AuthorityFreshnessValidator,
    link_provenance: LinkProvenanceBuilder,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> ActuationResult:
    """Open local links in one stage (OPEN) and publish LinkUp for each one proven."""
    sorted_pairs = sorted(pairs)
    for pair in sorted_pairs:
        info = desired.get(pair)
        if info is None:
            raise RuntimeError(f"Dispatch planner requested LinkUp for missing desired pair {pair}")
        validate_authority_freshness(pair, info, sim_time, operation="LinkUp")

    plan = build_link_up_batch_plan(
        pairs=sorted_pairs,
        desired=desired,
        locator=locator,
        compensation_for_pair=latency_compensation,
        interface_rates=interface_rates,
        stage=node_agent_pb2.LINK_UP_STAGE_OPEN,
    )
    result = await _dispatch_link_up_plan(
        plan=plan,
        pairs=sorted_pairs,
        desired=desired,
        pool=pool,
        sim_iso=sim_iso,
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        label="up",
    )
    await _publish_link_ups(
        result=result,
        plan=plan,
        desired=desired,
        js=js,
        subj_link_up=subj_link_up,
        sim_time=sim_time,
        validate_authority_freshness=validate_authority_freshness,
        link_provenance=link_provenance,
    )
    return result


async def prepare_long_delay_contacts(
    *,
    pairs: set[LinkPair],
    desired: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    pool: Any,
    sim_iso: str,
    sim_time: datetime,
    latency_compensation: LatencyCompensationFn,
    validate_authority_freshness: AuthorityFreshnessValidator,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> tuple[LinkUpBatchPlan, ActuationResult]:
    """PREPARE long-delay contacts at both ends: each end builds its shaping, the delay in front
    of it and its neighbours with admission stopped, so nothing crosses the link yet. Publishes nothing; the
    plan returned is the one ``open_prepared_contacts`` admits."""
    sorted_pairs = sorted(pairs)
    for pair in sorted_pairs:
        info = desired.get(pair)
        if info is None or info.contact is None:
            raise RuntimeError(f"PREPARE requested for {pair}, which is no desired contact")
        validate_authority_freshness(pair, info, sim_time, operation="LinkUp")
    plan = build_link_up_batch_plan(
        pairs=sorted_pairs,
        desired=desired,
        locator=locator,
        compensation_for_pair=latency_compensation,
        interface_rates=interface_rates,
        stage=node_agent_pb2.LINK_UP_STAGE_PREPARE,
    )
    result = await _dispatch_link_up_plan(
        plan=plan,
        pairs=sorted_pairs,
        desired=desired,
        pool=pool,
        sim_iso=sim_iso,
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        label="prepare",
    )
    return plan, result


async def open_prepared_contacts(
    *,
    plan: LinkUpBatchPlan,
    pairs: set[LinkPair],
    desired: Mapping[LinkPair, ActiveLinkInfo],
    pool: Any,
    js: Any,
    subj_link_up: str,
    sim_iso: str,
    sim_time: datetime,
    validate_authority_freshness: AuthorityFreshnessValidator,
    link_provenance: LinkProvenanceBuilder,
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> ActuationResult:
    """OPEN contacts both of whose ends PREPARE proved, with the prepared entries, and publish
    LinkUp for each contact whose two ends acknowledged the open."""
    sorted_pairs = sorted(pairs)
    open_plan = restage_link_up_plan(
        plan, pairs=sorted_pairs, stage=node_agent_pb2.LINK_UP_STAGE_OPEN
    )
    result = await _dispatch_link_up_plan(
        plan=open_plan,
        pairs=sorted_pairs,
        desired=desired,
        pool=pool,
        sim_iso=sim_iso,
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        label="open",
    )
    await _publish_link_ups(
        result=result,
        plan=open_plan,
        desired=desired,
        js=js,
        subj_link_up=subj_link_up,
        sim_time=sim_time,
        validate_authority_freshness=validate_authority_freshness,
        link_provenance=link_provenance,
    )
    return result


async def resume_sending(
    *,
    ends: Mapping[LinkPair, frozenset[str]],
    links: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    pool: Any,
    sim_iso: str,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> ActuationResult:
    """OPEN the named ends of open contacts again: they stopped sending while their contact went
    on, and OME says what they send is received once more. Every value is the one the record
    holds as commanded, because the ends were built with it and nothing else changes here."""
    pairs = sorted(ends)

    def as_commanded(
        node_a: str, node_b: str, latencies_ms: tuple[float, float]
    ) -> LatencyCompensation:
        commanded = links[(node_a, node_b)].commanded_netem_ms
        if commanded is None:
            raise ValueError(f"open contact {node_a}<->{node_b} has no commanded delay")
        substrate_ms = latencies_ms[0] - commanded[0]
        return LatencyCompensation(
            orbital_a_to_b_ms=latencies_ms[0],
            orbital_b_to_a_ms=latencies_ms[1],
            substrate_rtt_ms=2.0 * substrate_ms,
            substrate_one_way_ms=substrate_ms,
            netem_a_to_b_ms=commanded[0],
            netem_b_to_a_ms=commanded[1],
            rtt_to_one_way_policy="half-rtt",
        )

    plan = build_link_up_batch_plan(
        pairs=pairs,
        desired=links,
        locator=locator,
        compensation_for_pair=as_commanded,
        interface_rates=interface_rates,
        stage=node_agent_pb2.LINK_UP_STAGE_OPEN,
        ends=ends,
    )
    return await _dispatch_link_up_plan(
        plan=plan,
        pairs=pairs,
        desired=links,
        pool=pool,
        sim_iso=sim_iso,
        session_id=session_id,
        wiring_generation=wiring_generation,
        writer_epoch=writer_epoch,
        label="resume",
    )


async def send_authoritative_latency_updates(
    *,
    pairs: set[LinkPair],
    desired: Mapping[LinkPair, ActiveLinkInfo],
    locator: Any,
    pool: Any,
    js: Any,
    subj_latency: str,
    sim_time: datetime,
    latency_compensation: LatencyCompensationFn,
    validate_authority_freshness: AuthorityFreshnessValidator,
    link_provenance: LinkProvenanceBuilder,
    interface_rates: Mapping[tuple[str, str], InterfaceRates],
    session_id: str,
    wiring_generation: str,
    writer_epoch: int,
) -> ActuationResult:
    """Apply OME-authoritative latency changes for already-active links.

    Each entry carries its interface's own transmit rate: the Node Agent sizes
    the netem queue limit from rate and delay.
    """
    agent_entries: dict[str, list[node_agent_pb2.LatencyEntry]] = {}
    pair_compensation: dict[LinkPair, LatencyCompensation] = {}
    pair_agent_ifaces: dict[LinkPair, set[InterfaceAck]] = {}
    now = datetime.now(UTC)
    sorted_pairs = sorted(pairs)

    def _add_entry(pair_key: LinkPair, agent: str, entry: node_agent_pb2.LatencyEntry) -> None:
        agent_entries.setdefault(agent, []).append(entry)
        pair_agent_ifaces.setdefault(pair_key, set()).add(
            (agent, entry.node_id, entry.interface_name)
        )

    for pair in sorted_pairs:
        info = desired[pair]
        node_a, node_b = pair
        validate_authority_freshness(pair, info, sim_time, operation="LatencyUpdate")
        compensation = latency_compensation(node_a, node_b, info.latencies_ms)
        pair_compensation[pair] = compensation
        # Each end's egress carries the direction it transmits.
        netem = (compensation.netem_a_to_b_ms, compensation.netem_b_to_a_ms)
        # Remember what was COMMANDED: kernel proofs assert against these values.
        info.commanded_netem_ms = netem

        for nid, ifname, peer_nid, peer_ifname in link_ends(pair, info):
            entry = node_agent_pb2.LatencyEntry(
                node_id=nid,
                interface_name=ifname,
                latency_ms=egress_ms(pair, nid, netem),
                rates=terminal_rates_message(interface_rates, nid, ifname),
                peer_node_id=peer_nid,
            )
            if info.contact is not None:
                # A long-delay end's delay queue holds the direction its peer transmits,
                # and the peer's transmit rate sizes it.
                entry.contact_id = info.contact.contact_id
                entry.receive_latency_ms = egress_ms(pair, peer_nid, netem)
                entry.peer_rates.CopyFrom(
                    terminal_rates_message(interface_rates, peer_nid, peer_ifname)
                )
            _add_entry(pair, locator.agent_addr(nid), entry)

    agent_results: list[AgentCommandResult] = []
    dispatch_started = time.monotonic()
    if agent_entries:
        agent_results = list(
            await asyncio.gather(
                *[
                    _send_latency_to_agent(
                        agent_addr=agent_addr,
                        entries=agent_entries[agent_addr],
                        pool=pool,
                        sim_time=sim_time,
                        session_id=session_id,
                        wiring_generation=wiring_generation,
                        writer_epoch=writer_epoch,
                    )
                    for agent_addr in agent_entries
                ]
            )
        )
    dispatch_elapsed_ms = (time.monotonic() - dispatch_started) * 1000.0
    result = build_actuation_result(
        operation="SetLatency",
        requested_pairs=sorted_pairs,
        pair_agent_ifaces=pair_agent_ifaces,
        agent_results=agent_results,
    )
    if agent_entries:
        _log_actuation_latency(
            operation="SetLatency",
            pair_count=len(sorted_pairs),
            agent_count=len(agent_entries),
            elapsed_ms=dispatch_elapsed_ms,
            result=result,
        )

    for pair in sorted(result.succeeded_pairs):
        info = desired[pair]
        if info.range_km is None:
            raise ValueError(f"Desired latency update for {pair} has no range_km")
        event = LatencyUpdate(
            sim_time=sim_time,
            wall_time=now,
            node_a=pair[0],
            node_b=pair[1],
            latency_a_to_b_ms=info.latency_a_to_b_ms,
            latency_b_to_a_ms=info.latency_b_to_a_ms,
            range_km=info.range_km,
            provenance=link_provenance(info, pair_compensation[pair], sim_time),
        )
        await js.publish(subj_latency, event.model_dump_json().encode())
    return result
