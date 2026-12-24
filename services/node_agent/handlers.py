# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Node Agent NATS command handler implementations.

Executes kernel operations dispatched by scheduler/dispatcher.py via
NATS request/reply. Uses namespace_ops.py and ground_bridge.py for
all netlink operations (setns-based, no fork).

IMPORTANT — node ID contract:
  Node IDs in Node Agent protobuf messages MUST use the runtime node ID from
  the resolved session manifest, not the sanitized K8s pod name. Host veth
  names are derived from that node ID, and Linux interface names are
  case-sensitive.

Error handling: every per-link operation is wrapped in try/except.
A single failing link does not prevent other links in the batch from
being processed. Failures are logged with full context and returned
in the protobuf response error field.
"""

from __future__ import annotations

import logging
import time as _time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from typing import NamedTuple

from nodalarc.proto import node_agent_pb2
from nodalarc.runtime_naming import (
    MediumNames,
    link_interface_mac,
    medium_host_names,
    terminal_host_name,
    vxlan_tunnel_name,
)
from nodalarc.substrate.queue_sizing import queue_limit_packets

from node_agent import (
    admission,
    ground_bridge,
    kernel_actuator,
    kernel_verifier,
    loss,
    namespace_ops,
    ops_events,
    vxlan,
)
from node_agent.command_contract import (
    CommandContractError,
    RuntimeFence,
    validate_batch_link_down_request,
    validate_batch_link_up_request,
    validate_kernel_inventory_request,
    validate_set_carrier_request,
    validate_set_latency_request,
    worst_error_code,
)
from node_agent.operation_executor import execute_plan
from node_agent.operation_plan import OperationPlan, OperationStep
from node_agent.pid_discovery import NamespaceHandle, verify_handle

log = logging.getLogger(__name__)

# Thread pool for concurrent batch execution within a single NATS command.
# Bounded to avoid resource exhaustion on large batches.
_BATCH_POOL = ThreadPoolExecutor(max_workers=8)


# ---------------------------------------------------------------------------
# PID resolution — Node Agent owns all PIDs, Scheduler never supplies them
# ---------------------------------------------------------------------------


_local_ip: str | None = None


def _discover_local_ip() -> str:
    """Discover this node's InternalIP. Cached after first call.

    Uses HOST_IP env var injected by K8s downward API in the DaemonSet spec.
    This is the node's real IP, not the pod's CNI IP.
    """
    global _local_ip
    if _local_ip is not None:
        return _local_ip
    import os

    _local_ip = os.environ.get("HOST_IP", "")
    if not _local_ip:
        raise RuntimeError("HOST_IP env var is required for VXLAN-capable Node Agent")
    return _local_ip


class PidNotFoundError(Exception):
    """Raised when a node_id has no valid namespace handle."""


def _require_pid(node_id: str, handles: Mapping[str, NamespaceHandle]) -> int:
    """Resolve a node's namespace PID through its validated handle.

    Verifies the handle still names the exact network namespace it was
    created for before every kernel mutation: a recreated sandbox keeps the
    pod but destroys the wired namespace, and mutating a stale or reused
    PID would operate on a namespace this agent never wired.
    """
    handle = handles.get(node_id)
    if handle is None:
        raise PidNotFoundError(
            f"node_id '{node_id}' has no namespace handle — pod not wired or not on this node"
        )
    if not verify_handle(handle):
        raise PidNotFoundError(
            f"node_id '{node_id}' namespace changed since wiring (sandbox replaced) — "
            "rewire required"
        )
    return handle.pid


def _requires_mpls(node_id: str, handles: dict[str, NamespaceHandle]) -> bool:
    """The manifest's MPLS requirement for a node, as bound to its published handle."""
    return handles[node_id].mpls_enable


class _End(NamedTuple):
    """One end of a pass: the node, its pod interface and the host port behind it."""

    node_id: str
    ifname: str
    host_ifname: str


def _pass_ends(entry) -> tuple[_End, _End]:
    """Both ends of an entry's link: the entry's own end, then its peer's. A LOCAL entry of a
    link that is not long-delay acts on both; every other entry acts on its own end and names its
    peer."""
    if not entry.peer_node_id or not entry.peer_interface_name:
        raise ValueError(
            f"link entry {entry.node_id}/{entry.interface_name} names no peer end: the "
            "Scheduler must state both ends"
        )
    return (
        _End(
            entry.node_id,
            entry.interface_name,
            terminal_host_name(entry.node_id, entry.interface_name),
        ),
        _End(
            entry.peer_node_id,
            entry.peer_interface_name,
            terminal_host_name(entry.peer_node_id, entry.peer_interface_name),
        ),
    )


def _iface_key(iface) -> tuple[str, str]:
    return (iface.node_id, iface.interface_name)


@dataclass(frozen=True, slots=True)
class EndSurvey:
    """What one long-delay end carries: its contact ("" when none), whether its admission is
    stopped, the delay in front of it, the peer end its contact names ("node/interface" or ""),
    and whether it has carrier."""

    carried_contact_id: str
    admission_stopped: bool
    receive_latency_ms: float
    carried_peer: str
    carrier: bool


@dataclass(frozen=True)
class EntryOutcome:
    error_code: int = node_agent_pb2.NODE_AGENT_OK
    error_message: str = ""
    verified: bool = True
    dirty_kernel: bool = False
    proof_summary: str = "operation verified"
    proof_evidence: tuple[str, ...] = ()
    # What the end lost, on entries that close it.
    loss: node_agent_pb2.LinkEndLoss | None = None
    # A stage for a contact the end no longer carries: it changed nothing.
    superseded: bool = False
    survey: EndSurvey | None = None

    @property
    def success(self) -> bool:
        return (
            self.error_code == node_agent_pb2.NODE_AGENT_OK
            and not self.error_message
            and self.verified
            and not self.dirty_kernel
        )


def _ok(proof: kernel_verifier.Proof | None = None) -> EntryOutcome:
    if proof is None:
        return EntryOutcome()
    return EntryOutcome(
        verified=proof.verified,
        error_code=(
            node_agent_pb2.NODE_AGENT_OK
            if proof.verified
            else node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED
        ),
        error_message="" if proof.verified else proof.summary,
        dirty_kernel=not proof.verified,
        proof_summary=proof.summary,
        proof_evidence=proof.evidence,
    )


def _fail(
    code: int,
    message: str,
    *,
    verified: bool = False,
    dirty_kernel: bool = False,
    proof: kernel_verifier.Proof | None = None,
) -> EntryOutcome:
    return EntryOutcome(
        error_code=code,
        error_message=message,
        verified=verified,
        dirty_kernel=dirty_kernel,
        proof_summary=proof.summary if proof else message,
        proof_evidence=proof.evidence if proof else (),
    )


def _combine_proofs(summary: str, proofs: list[kernel_verifier.Proof]) -> EntryOutcome:
    failures = [proof for proof in proofs if not proof.verified]
    evidence = tuple(item for proof in proofs for item in proof.evidence)
    if failures:
        # The agent is the component that OBSERVED the divergence; it must
        # say so in its own log, not only in the reply. Without this, a
        # failed proof is invisible on the node where the evidence lives.
        log.warning(
            "Kernel proof failed: %s — %s",
            summary,
            "; ".join(proof.summary for proof in failures),
            extra={"evidence": list(evidence)[:8]},
        )
        return _fail(
            node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED,
            "; ".join(proof.summary for proof in failures),
            dirty_kernel=True,
            proof=kernel_verifier.Proof.fail(summary, *evidence),
        )
    return EntryOutcome(
        proof_summary=summary,
        proof_evidence=evidence,
    )


def _interface_result(iface, outcome: EntryOutcome) -> node_agent_pb2.InterfaceResult:
    if not outcome.success:
        # The agent's own log carries who/what/why for every failed
        # interface outcome: dirty-kernel failures are errors (the kernel
        # now needs recovery), everything else warns. Success is debug-only.
        log.log(
            logging.ERROR if outcome.dirty_kernel else logging.WARNING,
            "%s/%s failed (code=%s%s): %s",
            iface.node_id,
            iface.interface_name,
            outcome.error_code,
            ", dirty_kernel" if outcome.dirty_kernel else "",
            outcome.error_message,
        )
    return node_agent_pb2.InterfaceResult(
        node_id=iface.node_id,
        interface_name=iface.interface_name,
        success=outcome.success,
        error_code=outcome.error_code,
        error_message=outcome.error_message,
        verified=outcome.verified,
        dirty_kernel=outcome.dirty_kernel,
        proof_summary=outcome.proof_summary,
        proof_evidence=list(outcome.proof_evidence),
        loss=outcome.loss,
    )


def _latency_result(entry, outcome: EntryOutcome) -> node_agent_pb2.LatencyResult:
    return node_agent_pb2.LatencyResult(
        node_id=entry.node_id,
        interface_name=entry.interface_name,
        success=outcome.success,
        error_code=outcome.error_code,
        error_message=outcome.error_message,
        verified=outcome.verified,
        dirty_kernel=outcome.dirty_kernel,
        proof_summary=outcome.proof_summary,
        proof_evidence=list(outcome.proof_evidence),
    )


def _aggregate_response_code(outcomes: list[EntryOutcome]) -> int:
    return worst_error_code(outcome.error_code for outcome in outcomes)


def _dirty(outcomes: list[EntryOutcome]) -> bool:
    return any(outcome.dirty_kernel for outcome in outcomes)


def _error_code_name(code: int) -> str:
    try:
        return node_agent_pb2.NodeAgentErrorCode.Name(code)
    except ValueError:
        return str(code)


def _publish_command_event(
    *,
    operation: str,
    envelope: node_agent_pb2.CommandEnvelope,
    outcomes: list[EntryOutcome],
) -> None:
    failed = [outcome for outcome in outcomes if not outcome.success]
    if not failed:
        log.debug(
            "%s applied [operation_id=%s, entries=%d]",
            operation,
            envelope.operation_id,
            len(outcomes),
            extra={
                "code": "COMMAND_APPLIED",
                "details": {
                    "operation_id": envelope.operation_id,
                    "wiring_generation": envelope.wiring_generation,
                    "command_type": operation,
                    "entry_count": len(outcomes),
                },
            },
        )
        return
    dirty = _dirty(outcomes)
    code = _error_code_name(_aggregate_response_code(failed))
    ops_events.publish(
        level="critical" if dirty else "error",
        code="DIRTY_KERNEL" if dirty else "COMMAND_FAILED",
        message=f"{operation} failed",
        session_id=envelope.session_id,
        details={
            "operation_id": envelope.operation_id,
            "wiring_generation": envelope.wiring_generation,
            "command_type": operation,
            "error_code": code,
            "dirty_kernel": dirty,
            "failed_count": len(failed),
            "entry_count": len(outcomes),
            "failures": [
                {
                    "error_code": _error_code_name(outcome.error_code),
                    "error_message": outcome.error_message,
                    "dirty_kernel": outcome.dirty_kernel,
                    "verified": outcome.verified,
                    "proof_summary": outcome.proof_summary,
                }
                for outcome in failed[:20]
            ],
        },
    )


def _batch_down_failure(
    request: node_agent_pb2.BatchLinkDownRequest,
    *,
    code: int,
    message: str,
    dirty_kernel: bool = False,
) -> node_agent_pb2.BatchLinkDownResponse:
    outcome = _fail(code, message, dirty_kernel=dirty_kernel)
    return node_agent_pb2.BatchLinkDownResponse(
        success=False,
        error_code=code,
        error_message=message,
        dirty_kernel=dirty_kernel,
        interfaces_downed=0,
        apply_time_ms=0,
        interface_results=[_interface_result(iface, outcome) for iface in request.interfaces],
    )


def _batch_up_failure(
    request: node_agent_pb2.BatchLinkUpRequest,
    *,
    code: int,
    message: str,
    dirty_kernel: bool = False,
) -> node_agent_pb2.BatchLinkUpResponse:
    outcome = _fail(code, message, dirty_kernel=dirty_kernel)
    return node_agent_pb2.BatchLinkUpResponse(
        success=False,
        error_code=code,
        error_message=message,
        dirty_kernel=dirty_kernel,
        interfaces_upped=0,
        apply_time_ms=0,
        interface_results=[_interface_result(iface, outcome) for iface in request.interfaces],
    )


def _set_latency_failure(
    request: node_agent_pb2.SetLatencyRequest,
    *,
    code: int,
    message: str,
    dirty_kernel: bool = False,
) -> node_agent_pb2.SetLatencyResponse:
    outcome = _fail(code, message, dirty_kernel=dirty_kernel)
    return node_agent_pb2.SetLatencyResponse(
        success=False,
        error_code=code,
        error_message=message,
        dirty_kernel=dirty_kernel,
        entries_updated=0,
        entry_results=[_latency_result(entry, outcome) for entry in request.entries],
    )


# ---------------------------------------------------------------------------
# Per-link operation functions (called concurrently within batches)
# ---------------------------------------------------------------------------


def _end_host_ifname(entry) -> str:
    """The host-side veth through which an entry's own pod interface receives: its terminal's
    host port from wiring, whichever server the peer is on."""
    return terminal_host_name(entry.node_id, entry.interface_name)


def _end_medium(entry) -> MediumNames:
    """The device pair in front of an entry's own terminal, where a long-delay link's packets
    wait on their way to it."""
    return medium_host_names(entry.node_id, entry.interface_name)


def _on(carrier: int) -> bool:
    return carrier == node_agent_pb2.CARRIER_ON


def _carrier(on: bool) -> int:
    return node_agent_pb2.CARRIER_ON if on else node_agent_pb2.CARRIER_OFF


def _prove_carrier(host_ifname: str, *, on: bool) -> kernel_verifier.Proof:
    """Whether the pod interface behind a host port has carrier: the port's own admin state. The
    router's interface shows it only while the router keeps the interface on, so the proof reads
    NodalArc's side."""
    return kernel_verifier.verify_host_interface_state(host_ifname, admin_up=on)


def _long_delay_entry(entry, handles: dict[str, NamespaceHandle]) -> bool:
    """Whether an entry names one end of a long-delay link: the manifest lists its peer among
    the node's long-delay peers. The class is the peer's, link by link."""
    handle = handles.get(entry.node_id)
    return handle is not None and handle.long_delay_access_peer(entry.peer_node_id)


def _superseded(iface: node_agent_pb2.InterfaceDown, inlet: str) -> EntryOutcome | None:
    """The outcome of a stage for a contact this end no longer carries, or None when it carries
    that contact. A stage for an earlier contact changes nothing of the contact the end carries
    now. A close of an end that carries none repeats a close that already ran. A stop of an end
    that carries none cannot be proven: the end's contact is gone from the kernel."""
    carried = namespace_ops.contact_of(inlet)
    if carried == iface.contact_id:
        return None
    end = f"{iface.node_id}/{iface.interface_name}"
    if not carried and iface.stage == node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION:
        return _fail(
            node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED,
            f"{end} carries no contact ({inlet} absent or untagged); the stop of "
            f"contact {iface.contact_id} cannot be proven",
            dirty_kernel=True,
        )
    summary = (
        f"{end} carries contact {carried}, not {iface.contact_id}"
        if carried
        else f"{end} carries no contact: already closed"
    )
    return replace(_ok(kernel_verifier.Proof.ok(summary, f"inlet={inlet}")), superseded=True)


def _since_reported(count: int, reported: int) -> int:
    """What a kernel counter counted since the end last reported it. A counter only grows, so a
    count below the reported value belongs to a counter created after the report (a new
    admission filter, a fresh queue in its medium): all of it is new."""
    return count - reported if count >= reported else count


def _stop_long_delay_admission(
    iface: node_agent_pb2.InterfaceDown, handles: dict[str, NamespaceHandle]
) -> EntryOutcome:
    """STOP_ADMISSION on a long-delay end: its transmitting interface admits nothing more, and
    what waited behind its rate shaper is purged and counted, never transmitted before the
    contact ended. The medium in front of it stays, so packets already on their way to it keep
    arriving. The acknowledgement proves admission stopped and the transmit queue empty."""
    try:
        pid = _require_pid(iface.node_id, handles)
        inlet = _end_medium(iface).inlet
        superseded = _superseded(iface, inlet)
        if superseded is not None:
            return superseded
        tag = namespace_ops.contact_tag(inlet)
        if tag is None:
            raise RuntimeError(f"{inlet} lost its contact tag during the stop")
        admission.stop_admission(pid, iface.interface_name)
        purge = admission.purge_untransmitted(pid, iface.interface_name)
        # The transmit queue's drops are now reported up to the purge, and the purge itself.
        namespace_ops.tag_contact(
            inlet,
            replace(tag, transmit_dropped_reported=purge.dropped_before + purge.purged),
        )
        outcome = _combine_proofs(
            "long-delay admission stopped, untransmitted backlog purged",
            [
                admission.verify_admission_hook(pid, iface.interface_name, stopped=True),
                kernel_verifier.verify_transmit_queue_empty(pid, iface.interface_name),
                kernel_verifier.verify_contact(inlet, iface.contact_id),
            ],
        )
        return replace(
            outcome,
            loss=node_agent_pb2.LinkEndLoss(
                untransmitted_at_stop=purge.purged,
                transmit_dropped=_since_reported(
                    purge.dropped_before, tag.transmit_dropped_reported
                ),
                discarded_exact=True,
            ),
        )
    except Exception as exc:
        msg = f"stop admission failed {iface.node_id}/{iface.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED, msg, dirty_kernel=True)


def _close_long_delay_end(
    iface: node_agent_pb2.InterfaceDown, handles: dict[str, NamespaceHandle]
) -> EntryOutcome:
    """CLOSE on a long-delay end: its carrier goes, the medium in front of it is emptied, and
    what still waited there is counted exactly (both ends stopped admitting before the close, so
    nothing enters it); then the end's link resources go. Reports what the end lost since its
    contact's last report, from the counts its contact tag records."""
    try:
        pid = _require_pid(iface.node_id, handles)
        inlet = _end_medium(iface).inlet
        superseded = _superseded(iface, inlet)
        if superseded is not None:
            return superseded
        tag = namespace_ops.contact_tag(inlet)
        if tag is None:
            raise RuntimeError(f"{inlet} lost its contact tag during the close")
        state = admission.read_admission(pid, iface.interface_name)
        if not state.stopped or state.taken is None:
            # The close counts what the queue holds while nothing enters it; with admission
            # open, packets enter between the count and the reset.
            return _fail(
                node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED,
                f"close of {iface.node_id}/{iface.interface_name}: its admission is not stopped",
                dirty_kernel=True,
            )
        transmit_dropped = loss.QueueDevice(iface.interface_name, pid).counts().dropped
        ground_bridge.set_carrier(_end_host_ifname(iface), on=False)
        device = loss.QueueDevice(inlet, None)
        before = device.counts()
        (discarded,) = loss.counted_reset([device], lambda: ground_bridge.empty_medium(inlet))
        outcome = _combine_proofs("long-delay end closed", _close_long_delay_path(iface, handles))
        return replace(
            outcome,
            loss=node_agent_pb2.LinkEndLoss(
                admission_taken=_since_reported(state.taken, tag.taken_reported),
                queue_dropped=_since_reported(before.dropped, tag.dropped_reported),
                transmit_dropped=_since_reported(transmit_dropped, tag.transmit_dropped_reported),
                discarded_at_close=discarded,
                discarded_exact=True,
            ),
        )
    except Exception as exc:
        msg = f"close failed {iface.node_id}/{iface.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED, msg, dirty_kernel=True)


def _pin_access_neighbors(
    node_id: str,
    ifname: str,
    peer_node_id: str,
    peer_ifname: str,
    handles: Mapping[str, NamespaceHandle],
) -> list[kernel_verifier.Proof]:
    """On a long-delay pass, pin the peer's addresses to the peer terminal interface's link
    address on this end: address resolution cannot complete across it. The peer is chosen per pass, so the pin is made at each LinkUp. Returns the
    proofs of this end's own link address and the pins; none on a local pass."""
    neighbors = handles[node_id].access_neighbors_for(peer_node_id, peer_ifname)
    if neighbors is None:
        return []
    pid = _require_pid(node_id, handles)
    namespace_ops.install_static_neighbors(pid, ifname, neighbors.lladdr, neighbors.addresses)
    return [
        kernel_verifier.verify_link_mac(pid, ifname, link_interface_mac(node_id, ifname)),
        kernel_verifier.verify_static_neighbors(pid, ifname, neighbors.lladdr, neighbors.addresses),
    ]


def restore_access_neighbors(
    node_id: str, ifname: str, handles: Mapping[str, NamespaceHandle]
) -> None:
    """Pin the peer's addresses again on an interface its router turned on. The kernel drops an
    interface's permanent neighbor entries when it is shut, and turning it on brings none back,
    so a long-delay pass would lose its only way to resolve the peer. The end's contact names
    the peer; an interface with no long-delay contact has no pins."""
    if not handles[node_id].carries_long_delay_access:
        return
    inlet = medium_host_names(node_id, ifname).inlet
    tag = namespace_ops.contact_tag(inlet)
    if tag is None:
        return
    peer_node_id, peer_ifname = tag.peer.split("/")
    _pin_access_neighbors(node_id, ifname, peer_node_id, peer_ifname, handles)
    if namespace_ops.contact_of(inlet) != tag.contact_id:
        # The pass ended meanwhile and removed its own pins before these were made.
        _unpin_access_neighbors(node_id, ifname, peer_node_id, peer_ifname, handles)


def _unpin_access_neighbors(
    node_id: str,
    ifname: str,
    peer_node_id: str,
    peer_ifname: str,
    handles: Mapping[str, NamespaceHandle],
) -> list[kernel_verifier.Proof]:
    """Remove a long-delay pass's pins at its LinkDown, and prove them gone: the interface's
    next pass may link it to another peer."""
    neighbors = handles[node_id].access_neighbors_for(peer_node_id, peer_ifname)
    if neighbors is None:
        return []
    pid = _require_pid(node_id, handles)
    namespace_ops.remove_static_neighbors(pid, ifname, neighbors.addresses)
    return [kernel_verifier.verify_static_neighbors_absent(pid, ifname, neighbors.addresses)]


def _close_long_delay_path(
    iface: node_agent_pb2.InterfaceDown, handles: dict[str, NamespaceHandle]
) -> list[kernel_verifier.Proof]:
    """The teardown of one end of a long-delay pass after its medium was emptied: its outgoing
    direction goes (local: the redirect into the peer's medium; cross-node: the tunnel), the
    contact is cleared and its pins are removed. The peer end keeps draining: what is on its way
    to the peer waits in the peer's own medium."""
    host_ifname = _end_host_ifname(iface)
    if iface.locality == node_agent_pb2.LOCALITY_CROSS_NODE:
        vxlan.detach_cross_node_terminal(host_ifname, iface.vni)
        proofs = [kernel_verifier.verify_vxlan_absent(iface.vni)]
    else:
        ground_bridge.remove_redirect(host_ifname)
        proofs = []
    proofs.append(_prove_carrier(host_ifname, on=False))
    namespace_ops.tag_contact(_end_medium(iface).inlet, None)
    proofs.extend(
        _unpin_access_neighbors(
            iface.node_id,
            iface.interface_name,
            iface.peer_node_id,
            iface.peer_interface_name,
            handles,
        )
    )
    return proofs


def _open_long_delay_end(
    iface: node_agent_pb2.InterfaceUp,
    handles: dict[str, NamespaceHandle],
    fence: RuntimeFence,
) -> EntryOutcome:
    """PREPARE or OPEN of one end of a long-delay pass. PREPARE stops admission before the path
    can forward, joins this end's side of the path (what it sends goes into the peer's medium,
    through the tunnel when the peer is on another host), builds the end's transmit shaping, the
    delay in front of it and its pins, and records the contact. It leaves the end's carrier as it
    is: a contact that reopens in place is still heard. OPEN admits, and gives the end carrier if
    it hears the far end already."""
    try:
        pid = _require_pid(iface.node_id, handles)
        host_ifname = _end_host_ifname(iface)
        medium = _end_medium(iface)
        if iface.stage == node_agent_pb2.LINK_UP_STAGE_OPEN:
            return _open_prepared_contact(pid, host_ifname, medium, iface)
        admission.stop_admission(pid, iface.interface_name)
        if iface.locality == node_agent_pb2.LOCALITY_LOCAL:
            # Each end joins its own direction; the peer end's PREPARE joins the other, and the
            # barrier opens neither before both.
            peer = medium_host_names(iface.peer_node_id, iface.peer_interface_name)
            ground_bridge.install_redirect(host_ifname, peer.inlet)
            path = [kernel_verifier.verify_mirred(host_ifname, peer.inlet)]
        else:
            from node_agent import substrate_monitor

            local_ip = _discover_local_ip()
            substrate_monitor.require_fresh_measurement_for_remote_ip(iface.remote_node_ip)
            vxlan.attach_cross_node_terminal(
                local_host_ifname=host_ifname,
                deliver_to=medium.inlet,
                local_ip=local_ip,
                remote_ip=iface.remote_node_ip,
                vni=iface.vni,
            )
            substrate_monitor.add_peer_ref(
                substrate_monitor.PeerRef(
                    session_id=fence.session_id,
                    wiring_generation=fence.wiring_generation,
                    remote_ip=iface.remote_node_ip,
                    vni=iface.vni,
                    local_ifname=iface.interface_name,
                )
            )
            tunnel = vxlan_tunnel_name(iface.vni)
            path = [
                kernel_verifier.verify_vxlan(
                    iface.vni, local_ip=local_ip, remote_ip=iface.remote_node_ip
                ),
                kernel_verifier.verify_mirred(tunnel, medium.inlet),
                kernel_verifier.verify_mirred(host_ifname, tunnel),
            ]
        path.append(kernel_verifier.verify_mirred(medium.outlet, host_ifname))
        proofs, ended = _prepare_long_delay_contact(pid, host_ifname, medium, iface)
        proofs = [*path, *proofs]
        proofs.extend(
            _pin_access_neighbors(
                iface.node_id,
                iface.interface_name,
                iface.peer_node_id,
                iface.peer_interface_name,
                handles,
            )
        )
        if _requires_mpls(iface.node_id, handles):
            proofs.append(kernel_verifier.verify_mpls_input(pid, iface.interface_name))
        outcome = _combine_proofs("long-delay pass PREPARE verified", proofs)
        return replace(outcome, loss=ended) if ended is not None else outcome
    except Exception as exc:
        msg = f"long-delay pass stage failed {iface.node_id}/{iface.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED, msg, dirty_kernel=True)


def _admit_local_pass(node_id: str, ifname: str, handles: dict[str, NamespaceHandle]) -> None:
    """A local pass on a terminal interface that can carry long-delay passes: the admission hook
    wiring installed (stopped), or a closed long-delay pass left stopped, opens. The shaping the
    local pass applies replaces whatever layout the interface carried."""
    if not handles[node_id].carries_long_delay_access:
        return
    pid = _require_pid(node_id, handles)
    admission.freeze_admission(pid, ifname)
    admission.open_admission(pid, ifname)


def _mpls_proofs(
    ends: tuple[_End, ...], handles: dict[str, NamespaceHandle]
) -> list[kernel_verifier.Proof]:
    """MPLS input on each end's pod interface, by its node's own manifest requirement. An end
    whose pod is on another host is proven there."""
    return [
        kernel_verifier.verify_mpls_input(_require_pid(end.node_id, handles), end.ifname)
        for end in ends
        if end.node_id in handles and _requires_mpls(end.node_id, handles)
    ]


def _local_pass_up_proofs(
    entry: node_agent_pb2.InterfaceUp | node_agent_pb2.KernelInventoryEntry,
    handles: dict[str, NamespaceHandle],
) -> list[kernel_verifier.Proof]:
    """The proof of a local pass that is up, both ends on this host: the carrier each end is
    said to have, the redirect between the two both ways, and each end shaped as its own terminal (the delay and
    transmit rate on its pod interface, the receive rate on its host port). The one list for the
    operation: its LinkUp and its KernelInventory both return it."""
    own, peer = _pass_ends(entry)
    proofs = [
        _prove_carrier(own.host_ifname, on=_on(entry.carrier)),
        _prove_carrier(peer.host_ifname, on=_on(entry.peer_carrier)),
        kernel_verifier.verify_mirred(own.host_ifname, peer.host_ifname),
        kernel_verifier.verify_mirred(peer.host_ifname, own.host_ifname),
    ]
    for end, delay_ms, rates in (
        (own, entry.latency_ms, entry.rates),
        (peer, entry.peer_latency_ms, entry.peer_rates),
    ):
        proofs.append(
            kernel_verifier.verify_qdisc(
                _require_pid(end.node_id, handles),
                end.ifname,
                delay_ms=delay_ms,
                transmit_mbps=rates.transmit_mbps,
            )
        )
        proofs.append(
            kernel_verifier.verify_receive_shaping(end.host_ifname, receive_mbps=rates.receive_mbps)
        )
    proofs.extend(_mpls_proofs((own, peer), handles))
    return proofs


def _local_pass_down_proofs(
    entry: node_agent_pb2.InterfaceDown | node_agent_pb2.KernelInventoryEntry,
    handles: dict[str, NamespaceHandle],
) -> list[kernel_verifier.Proof]:
    """The proof of a local pass that is down, both ends on this host: no carrier at either end
    and both pod interfaces still present for the next pass. The one list for the
    operation: its LinkDown and its KernelInventory both return it."""
    own, peer = _pass_ends(entry)
    proofs = []
    for end in (own, peer):
        proofs.append(_prove_carrier(end.host_ifname, on=False))
        proofs.append(
            kernel_verifier.verify_pod_interface_exists(
                _require_pid(end.node_id, handles), end.ifname
            )
        )
    proofs.extend(_mpls_proofs((own, peer), handles))
    return proofs


def _cross_end_up_proofs(
    entry: node_agent_pb2.InterfaceUp | node_agent_pb2.KernelInventoryEntry,
    handles: dict[str, NamespaceHandle],
    local_ip: str,
) -> list[kernel_verifier.Proof]:
    """The proof of this host's end of a cross-node pass that is up: the carrier it is said to
    have, the tunnel to the peer host, the redirect between the two both ways, and the end shaped as
    its own terminal. The one list for the operation: its LinkUp and its KernelInventory both
    return it."""
    own, _peer = _pass_ends(entry)
    pid = _require_pid(own.node_id, handles)
    tunnel = vxlan_tunnel_name(entry.vni)
    return [
        _prove_carrier(own.host_ifname, on=_on(entry.carrier)),
        kernel_verifier.verify_vxlan(entry.vni, local_ip=local_ip, remote_ip=entry.remote_node_ip),
        kernel_verifier.verify_mirred(tunnel, own.host_ifname),
        kernel_verifier.verify_mirred(own.host_ifname, tunnel),
        kernel_verifier.verify_qdisc(
            pid,
            own.ifname,
            delay_ms=entry.latency_ms,
            transmit_mbps=entry.rates.transmit_mbps,
        ),
        kernel_verifier.verify_receive_shaping(
            own.host_ifname, receive_mbps=entry.rates.receive_mbps
        ),
        *_mpls_proofs((own,), handles),
    ]


def _cross_end_down_proofs(
    entry: node_agent_pb2.InterfaceDown | node_agent_pb2.KernelInventoryEntry,
    handles: dict[str, NamespaceHandle],
) -> list[kernel_verifier.Proof]:
    """The proof of this host's end of a cross-node pass that is down: the tunnel gone, no
    carrier, and the pod interface still present for the next pass when its pod
    is on this host. The one list for the operation: its LinkDown and its KernelInventory both
    return it."""
    own, _peer = _pass_ends(entry)
    proofs = [
        kernel_verifier.verify_vxlan_absent(entry.vni),
        _prove_carrier(own.host_ifname, on=False),
    ]
    if own.node_id in handles:
        proofs.append(
            kernel_verifier.verify_pod_interface_exists(
                _require_pid(own.node_id, handles), own.ifname
            )
        )
    proofs.extend(_mpls_proofs((own,), handles))
    return proofs


def _unpin_both_ends(
    entry: node_agent_pb2.InterfaceDown, handles: dict[str, NamespaceHandle]
) -> list[kernel_verifier.Proof]:
    """Remove the pins of each end of a pass whose pod is on this host."""
    own, peer = _pass_ends(entry)
    proofs: list[kernel_verifier.Proof] = []
    for end, other in ((own, peer), (peer, own)):
        if end.node_id in handles:
            proofs.extend(
                _unpin_access_neighbors(
                    end.node_id, end.ifname, other.node_id, other.ifname, handles
                )
            )
    return proofs


def _local_pass_down(
    iface: node_agent_pb2.InterfaceDown, handles: dict[str, NamespaceHandle] | None = None
) -> EntryOutcome:
    """End a local pass between two terminal interfaces on this host.

    1. Carrier off at both ends: a routing stack behind either tears its adjacency down
    2. The path between the two host ports removed

    The tc qdiscs on both pod interfaces are left in place: apply_transmit_shaping uses
    replace semantics on the next LinkUp.
    """
    try:
        if handles is None:
            raise ValueError("handles is None — wiring not complete?")
        own, peer = _pass_ends(iface)
        ground_bridge.set_carrier(own.host_ifname, peer.host_ifname, on=False)
        ground_bridge.part_terminals(own.host_ifname, peer.host_ifname)
        return _combine_proofs(
            "LOCAL pass LinkDown verified",
            [*_local_pass_down_proofs(iface, handles), *_unpin_both_ends(iface, handles)],
        )
    except Exception as exc:
        msg = f"Pass down failed {iface.node_id}<->{iface.peer_node_id}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED, msg, dirty_kernel=True)


def _cross_node_pass_down(
    iface: node_agent_pb2.InterfaceDown, handles: dict[str, NamespaceHandle]
) -> EntryOutcome:
    """This host's end of a cross-node pass LinkDown: carrier off, the redirect and the tunnel
    removed, then on a long-delay pass the removal of the pins this end made."""
    try:
        own, _peer = _pass_ends(iface)
        ground_bridge.set_carrier(own.host_ifname, on=False)
        vxlan.detach_cross_node_terminal(own.host_ifname, iface.vni)
        return _combine_proofs(
            "CROSS_NODE pass LinkDown verified",
            [*_cross_end_down_proofs(iface, handles), *_unpin_both_ends(iface, handles)],
        )
    except PidNotFoundError as exc:
        return _fail(node_agent_pb2.NODE_AGENT_PID_NOT_FOUND, str(exc))
    except Exception as exc:
        msg = f"Pass down failed {iface.node_id}/{iface.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED, msg, dirty_kernel=True)


def _local_pass_up(
    iface: node_agent_pb2.InterfaceUp, handles: dict[str, NamespaceHandle] | None = None
) -> EntryOutcome:
    """Bring up a local pass between two terminal interfaces on this host.

    1. The path between the two host ports; a port still joined to another pass is refused
       before anything changes
    2. Each end shaped as its own terminal: pod egress at the terminal's transmit rate with the
       link delay, and the host port feeding the pod at the terminal's receive rate
    3. Carrier, last, so no packet crosses with an earlier link's delay: at each end that hears
       the other, which it does not while the other's router has its interface shut

    Layer 3 neighbor resolution is not performed here: the routing stack and the kernel
    resolve neighbors once carrier is up.
    """
    try:
        if handles is None:
            raise ValueError("handles is None — wiring not complete?")
        own, peer = _pass_ends(iface)
        ground_bridge.join_terminals(own.host_ifname, peer.host_ifname)
        for end, delay_ms, rates in (
            (own, iface.latency_ms, iface.rates),
            (peer, iface.peer_latency_ms, iface.peer_rates),
        ):
            _admit_local_pass(end.node_id, end.ifname, handles)
            namespace_ops.apply_transmit_shaping(
                _require_pid(end.node_id, handles), end.ifname, delay_ms, rates.transmit_mbps
            )
            namespace_ops.apply_receive_shaping(end.host_ifname, rates.receive_mbps)
        ground_bridge.set_carrier(own.host_ifname, on=_on(iface.carrier))
        ground_bridge.set_carrier(peer.host_ifname, on=_on(iface.peer_carrier))
        proofs = [
            *_local_pass_up_proofs(iface, handles),
            *_pin_access_neighbors(own.node_id, own.ifname, peer.node_id, peer.ifname, handles),
            *_pin_access_neighbors(peer.node_id, peer.ifname, own.node_id, own.ifname, handles),
        ]
        return _combine_proofs("LOCAL pass LinkUp verified", proofs)
    except Exception as exc:
        msg = f"Pass up failed {iface.node_id}<->{iface.peer_node_id}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED, msg, dirty_kernel=True)


def _update_long_delay_receive(entry: node_agent_pb2.LatencyEntry) -> EntryOutcome:
    """A long-delay end's delay change: the delay in front of it, and the queue limit sized for
    it. An update for a contact the end no longer carries changes nothing."""
    if not entry.contact_id or not entry.receive_latency_ms > 0:
        return _fail(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            f"long-delay SetLatency of {entry.node_id}/{entry.interface_name} needs its contact "
            "and the received delay",
        )
    medium = _end_medium(entry)
    carried = namespace_ops.contact_of(medium.inlet)
    if carried != entry.contact_id:
        return _ok(
            kernel_verifier.Proof.ok(
                f"{entry.node_id}/{entry.interface_name} carries contact {carried}, not "
                f"{entry.contact_id}: unchanged",
                f"inlet={medium.inlet}",
            )
        )
    limit = _receive_limit(entry)
    plan = OperationPlan(
        operation_id=f"SetLatency:{entry.node_id}:{entry.interface_name}",
        operation_kind="SetLatency",
        target=f"{entry.node_id}/{entry.interface_name}",
        steps=(
            OperationStep(
                name="tc-netem-change-medium",
                action=lambda: namespace_ops.update_medium_delay(
                    medium.inlet, entry.receive_latency_ms, limit
                ),
                verify=lambda: kernel_verifier.verify_medium(
                    *medium, delay_ms=entry.receive_latency_ms, limit=limit
                ),
                dirty_on_failure=True,
            ),
        ),
    )
    result = execute_plan(plan)
    if not result.success:
        return _fail(
            node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED,
            result.error_message,
            dirty_kernel=result.dirty_kernel,
        )
    return _combine_proofs("long-delay SetLatency verified", result.proofs)


def _update_latency_entry(
    entry: node_agent_pb2.LatencyEntry, handles: dict[str, NamespaceHandle] | None = None
) -> EntryOutcome:
    """Update the netem delay and queue limit on a single interface.

    Uses tc "change" — does NOT touch admin state or re-add qdiscs.
    """
    try:
        if handles is None:
            raise ValueError("handles is None — wiring not complete?")
        pm = handles
        pid = _require_pid(entry.node_id, pm)
        if _long_delay_entry(entry, pm):
            return _update_long_delay_receive(entry)
        plan = OperationPlan(
            operation_id=f"SetLatency:{entry.node_id}:{entry.interface_name}",
            operation_kind="SetLatency",
            target=f"{entry.node_id}/{entry.interface_name}",
            steps=(
                OperationStep(
                    name="tc-netem-change",
                    action=lambda: kernel_actuator.update_terminal_delay(
                        pid,
                        entry.interface_name,
                        entry.latency_ms,
                        entry.rates.transmit_mbps,
                    ),
                    verify=lambda: kernel_verifier.verify_qdisc(
                        pid,
                        entry.interface_name,
                        delay_ms=entry.latency_ms,
                        transmit_mbps=entry.rates.transmit_mbps,
                    ),
                    dirty_on_failure=True,
                ),
            ),
        )
        result = execute_plan(plan)
        if not result.success:
            return _fail(
                node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED,
                result.error_message,
                dirty_kernel=result.dirty_kernel,
            )
        return _combine_proofs("SetLatency verified", result.proofs)
    except Exception as exc:
        msg = f"Latency update failed {entry.node_id}/{entry.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED, msg, dirty_kernel=True)


# ---------------------------------------------------------------------------
# NATS command handler functions (called from server.py)
# ---------------------------------------------------------------------------


def handle_batch_link_down(
    request: node_agent_pb2.BatchLinkDownRequest,
    context=None,
    handles: dict[str, NamespaceHandle] | None = None,
    fence: RuntimeFence | None = None,
) -> node_agent_pb2.BatchLinkDownResponse:
    """Handle BatchLinkDown — per-interface locality."""
    start = _time.monotonic()
    outcomes: dict[tuple[str, str], EntryOutcome] = {}
    downed = 0
    stopped = 0

    if fence is None:
        raise ValueError("RuntimeFence is required")
    try:
        validate_batch_link_down_request(request, fence=fence)
    except CommandContractError as exc:
        ops_events.publish(
            level="warning",
            code="COMMAND_REJECTED",
            message=f"BatchLinkDown rejected: {exc.message}",
            session_id=fence.session_id,
            details={
                "operation_id": request.envelope.operation_id,
                "wiring_generation": fence.wiring_generation,
                "command_type": "BatchLinkDown",
                "error_code": _error_code_name(exc.code),
            },
        )
        return _batch_down_failure(request, code=exc.code, message=exc.message)

    # Submit all operations concurrently — each interface carries its own locality
    futures = {}
    if handles is None:
        raise ValueError("handles is None — wiring not complete?")
    pm = handles
    samples: dict[tuple[str, str], node_agent_pb2.LinkEndLoss] = {}
    for iface in request.interfaces:
        long_delay = _long_delay_entry(iface, pm)
        if long_delay:
            if not iface.contact_id:
                outcomes[_iface_key(iface)] = _fail(
                    node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                    f"long-delay LinkDown of {iface.node_id}/{iface.interface_name} names no "
                    "contact",
                )
                continue
            stage_op = (
                _stop_long_delay_admission
                if iface.stage == node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION
                else _close_long_delay_end
            )
            futures[_BATCH_POOL.submit(stage_op, iface, pm)] = iface
            continue
        if iface.stage == node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION:
            # A local link has no admission hook and no drain: it closes at once.
            outcomes[_iface_key(iface)] = _fail(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"{iface.node_id}/{iface.interface_name} is not a long-delay link end; it closes at once",
            )
            continue
        try:
            sample = _local_queue_sample(iface, pm)
        except Exception as exc:
            # The loss the close reports is part of its result: an end whose queues cannot be
            # read is not closed with an unknown loss.
            msg = (
                f"LinkDown {iface.node_id}/{iface.interface_name}: its queues could not be read "
                f"before the close: {exc}"
            )
            log.error(msg)
            outcomes[_iface_key(iface)] = _fail(node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED, msg)
            continue
        if sample is not None:
            samples[_iface_key(iface)] = sample
        # A cross-node close detaches the tunnel from the terminal's host port.
        close = (
            _cross_node_pass_down
            if iface.locality == node_agent_pb2.LOCALITY_CROSS_NODE
            else _local_pass_down
        )
        futures[_BATCH_POOL.submit(close, iface, pm)] = iface

    # Collect results — wait for ALL before returning ACK
    from node_agent import substrate_monitor

    for fut in as_completed(futures):
        iface = futures[fut]
        try:
            outcome = fut.result(timeout=10)
            if outcome.success and _iface_key(iface) in samples:
                outcome = replace(outcome, loss=samples[_iface_key(iface)])
            if outcome.success and outcome.superseded:
                # A stage for a contact the end no longer carries changed nothing: no count, and
                # the substrate peer stays with the contact the end carries.
                pass
            elif outcome.success and iface.stage == node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION:
                stopped += 1
            elif outcome.success:
                downed += 1
                # Track exact VXLAN peer lifecycle for diagnostics.
                if iface.locality == node_agent_pb2.LOCALITY_CROSS_NODE and iface.remote_node_ip:
                    substrate_monitor.remove_peer_ref(
                        substrate_monitor.PeerRef(
                            session_id=fence.session_id,
                            wiring_generation=fence.wiring_generation,
                            remote_ip=iface.remote_node_ip,
                            vni=iface.vni,
                            local_ifname=iface.interface_name,
                        )
                    )
            outcomes[_iface_key(iface)] = outcome
        except Exception as exc:
            msg = f"Unexpected error for {iface.node_id}/{iface.interface_name}: {exc}"
            outcomes[_iface_key(iface)] = _fail(
                node_agent_pb2.NODE_AGENT_CLEANUP_FAILED,
                msg,
                dirty_kernel=True,
            )

    elapsed = (_time.monotonic() - start) * 1000
    ordered_outcomes = [
        outcomes.get(_iface_key(iface))
        or _fail(
            node_agent_pb2.NODE_AGENT_INTERNAL_ERROR,
            f"not attempted: batch aborted before {iface.node_id}/{iface.interface_name}",
        )
        for iface in request.interfaces
    ]
    errors = [outcome.error_message for outcome in ordered_outcomes if not outcome.success]
    error_msg = "; ".join(errors)
    success = all(outcome.success for outcome in ordered_outcomes)
    if not success:
        ifaces = ", ".join(f"{i.node_id}/{i.interface_name}" for i in request.interfaces)
        log.warning(
            "BatchLinkDown: %d/%d downed (%.1fms) [%s]: %s",
            downed,
            len(request.interfaces),
            elapsed,
            ifaces,
            error_msg,
        )
    else:
        ifaces = ", ".join(f"{i.node_id}/{i.interface_name}" for i in request.interfaces)
        log.debug("BatchLinkDown: %d downed (%.1fms) [%s]", downed, elapsed, ifaces)

    _publish_command_event(
        operation="BatchLinkDown",
        envelope=request.envelope,
        outcomes=ordered_outcomes,
    )
    return node_agent_pb2.BatchLinkDownResponse(
        success=success,
        error_code=_aggregate_response_code(ordered_outcomes),
        error_message=error_msg,
        dirty_kernel=_dirty(ordered_outcomes),
        interfaces_downed=downed,
        admissions_stopped=stopped,
        apply_time_ms=elapsed,
        interface_results=[
            _interface_result(iface, outcome)
            for iface, outcome in zip(request.interfaces, ordered_outcomes, strict=True)
        ],
    )


def _local_queue_sample(
    iface: node_agent_pb2.InterfaceDown, handles: dict[str, NamespaceHandle]
) -> node_agent_pb2.LinkEndLoss | None:
    """What a local link end's delay queues hold just before its LinkDown: a sample, not a
    count. A local link closes at once with no admission stop, so packets keep entering and
    leaving between this read and the reset; the result says so (``discarded_exact`` false).
    The queues are the transmit queues on the pod interfaces the entry closes; an end on another
    host is not sampled here."""
    ends = [(end.node_id, end.ifname) for end in _pass_ends(iface)]
    held = 0
    dropped = 0
    sampled = False
    for node_id, ifname in ends:
        handle = handles.get(node_id)
        if handle is None:
            continue
        counts = loss.QueueDevice(ifname, handle.pid).counts()
        held += counts.held
        dropped += counts.dropped
        sampled = True
    if not sampled:
        return None
    return node_agent_pb2.LinkEndLoss(
        queue_dropped=dropped, discarded_at_close=held, discarded_exact=False
    )


def _receive_limit(entry) -> int:
    """The packet limit of the queue in front of a long-delay end. It delays what the peer
    sends, so it is sized from the peer terminal's configured transmit rate (``peer_rates``) and
    the delay of the direction this end receives. Rejected alternative: this end's own receive
    rate, which sizes the queue for the wrong terminal when the two ends' rates differ."""
    return queue_limit_packets(
        transmit_mbps=entry.peer_rates.transmit_mbps, delay_ms=entry.receive_latency_ms
    )


def _prepare_long_delay_contact(
    pid: int, host_ifname: str, medium: MediumNames, iface: node_agent_pb2.InterfaceUp
) -> tuple[list[kernel_verifier.Proof], node_agent_pb2.LinkEndLoss | None]:
    """PREPARE a contact on a long-delay end, with its admission stopped first: the transmitting
    pod interface's rate shaper and explicit leaf, the terminal's receive rate on its host port,
    the received direction's delay in the medium in front of it (sized from the peer terminal's
    transmit rate, ``_receive_limit``), and the contact recorded on that medium.
    Nothing crosses the link until OPEN. Returns the proofs, and on a reopen what the contact
    that ended lost at this end.

    A repeated PREPARE of the contact the end carries changes and reports nothing. A contact that
    reopens while the last one drains keeps the drained packets in the same queue: they were
    sent to this same receiver. The ended contact's loss is what its admission filter took and
    what the queue dropped since the contact's last report; the new contact's tag starts from
    the counts as they stand. On a fresh end, refusals while the end carried no contact belong to
    no contact and are left out."""
    if not iface.contact_id:
        raise ValueError(
            f"long-delay LinkUp of {iface.node_id}/{iface.interface_name} names no contact"
        )
    if not iface.receive_latency_ms > 0:
        raise ValueError(
            f"long-delay LinkUp of {iface.node_id}/{iface.interface_name} has no received delay"
        )
    limit = _receive_limit(iface)
    admission.stop_admission(pid, iface.interface_name)
    taken = admission.read_admission(pid, iface.interface_name).taken
    if taken is None:
        raise RuntimeError(f"admission on {iface.interface_name} did not stop")
    tag = namespace_ops.contact_tag(medium.inlet)
    namespace_ops.apply_long_delay_transmit_shaping(
        pid,
        iface.interface_name,
        iface.rates.transmit_mbps,
    )
    transmit_dropped = loss.QueueDevice(iface.interface_name, pid).counts().dropped
    ended: node_agent_pb2.LinkEndLoss | None = None
    if tag is not None and tag.contact_id != iface.contact_id:
        dropped = loss.QueueDevice(medium.inlet, None).counts().dropped
        ended = node_agent_pb2.LinkEndLoss(
            admission_taken=_since_reported(taken, tag.taken_reported),
            queue_dropped=_since_reported(dropped, tag.dropped_reported),
            transmit_dropped=_since_reported(transmit_dropped, tag.transmit_dropped_reported),
            discarded_exact=True,
        )
    namespace_ops.apply_receive_shaping(host_ifname, iface.rates.receive_mbps)
    namespace_ops.apply_medium_delay(
        medium.inlet, iface.receive_latency_ms, limit, fresh=tag is None
    )
    if tag is None or tag.contact_id != iface.contact_id:
        namespace_ops.tag_contact(
            medium.inlet,
            namespace_ops.ContactTag(
                contact_id=iface.contact_id,
                peer=f"{iface.peer_node_id}/{iface.peer_interface_name}",
                taken_reported=taken,
                dropped_reported=loss.QueueDevice(medium.inlet, None).counts().dropped,
                transmit_dropped_reported=transmit_dropped,
            ),
        )
    return [
        kernel_verifier.verify_pod_interface_exists(pid, iface.interface_name),
        admission.verify_admission_hook(pid, iface.interface_name, stopped=True),
        kernel_verifier.verify_long_delay_transmit(
            pid, iface.interface_name, transmit_mbps=iface.rates.transmit_mbps
        ),
        kernel_verifier.verify_receive_shaping(host_ifname, receive_mbps=iface.rates.receive_mbps),
        kernel_verifier.verify_medium(*medium, delay_ms=iface.receive_latency_ms, limit=limit),
        kernel_verifier.verify_contact(medium.inlet, iface.contact_id),
    ], ended


def _open_prepared_contact(
    pid: int, host_ifname: str, medium: MediumNames, iface: node_agent_pb2.InterfaceUp
) -> EntryOutcome:
    """OPEN a prepared long-delay contact: admit packets on the end, and set its carrier. The end must carry the
    contact with its shaping and medium as PREPARE built them; anything else refuses, so a
    late OPEN never admits onto another contact. Reports what the stopped admission refused
    between PREPARE and OPEN. A repeated OPEN of an open contact changes and reports nothing."""
    tag = namespace_ops.contact_tag(medium.inlet)
    if tag is None or tag.contact_id != iface.contact_id:
        return _fail(
            node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED,
            f"OPEN of {iface.node_id}/{iface.interface_name}: the end carries "
            f"{tag.contact_id if tag else 'no contact'}, not prepared contact {iface.contact_id}",
            dirty_kernel=True,
        )
    # An end that stopped sending while its contact went on purged the transmit queue's leaf; it
    # gets it back here. An end that holds its leaf is left as it is.
    namespace_ops.apply_long_delay_transmit_shaping(
        pid, iface.interface_name, iface.rates.transmit_mbps
    )
    limit = _receive_limit(iface)
    prepared = [
        kernel_verifier.verify_long_delay_transmit(
            pid, iface.interface_name, transmit_mbps=iface.rates.transmit_mbps
        ),
        kernel_verifier.verify_medium(*medium, delay_ms=iface.receive_latency_ms, limit=limit),
    ]
    if not all(proof.verified for proof in prepared):
        return _combine_proofs("prepared contact not found for OPEN", prepared)
    # The admission filter's count is frozen first, so every packet it refused is reported, and
    # reported once: the tag records the count before the filter goes.
    frozen = admission.freeze_admission(pid, iface.interface_name)
    refused = 0
    if frozen is not None:
        refused = _since_reported(frozen, tag.taken_reported)
        namespace_ops.tag_contact(medium.inlet, replace(tag, taken_reported=frozen))
        admission.open_admission(pid, iface.interface_name)
        # The filter and its count are gone; the next stop's filter counts from 0.
        namespace_ops.tag_contact(medium.inlet, replace(tag, taken_reported=0))
    ground_bridge.set_carrier(host_ifname, on=_on(iface.carrier))
    outcome = _combine_proofs(
        "long-delay contact open",
        [
            *prepared,
            _prove_carrier(host_ifname, on=_on(iface.carrier)),
            admission.verify_admission_hook(pid, iface.interface_name, stopped=False),
            kernel_verifier.verify_contact(medium.inlet, iface.contact_id),
        ],
    )
    return replace(
        outcome, loss=node_agent_pb2.LinkEndLoss(admission_taken=refused, discarded_exact=True)
    )


def handle_batch_link_up(
    request: node_agent_pb2.BatchLinkUpRequest,
    context=None,
    handles: dict[str, NamespaceHandle] | None = None,
    fence: RuntimeFence | None = None,
) -> node_agent_pb2.BatchLinkUpResponse:
    """Handle BatchLinkUp command.

    Preparation stage (sequential): create VXLAN tunnels for CROSS_NODE interfaces.
    Carrier stage (concurrent): bring host-side veth carrier UP, shape each
      pod interface's egress at its terminal's transmit rate with the link's
      netem delay, and shape the host-side veth that feeds it at the
      terminal's receive rate. ACK as soon as this stage
      is complete — Layer 2 carrier transitions are the Node Agent's
      contract with the Scheduler.

    Layer 3 neighbor resolution (NDP) is NOT performed. Per PRD §13.22.6
    (v0.72 reversal), NDP is owned by FRR (IGP sessions — IS-IS/OSPF hello
    fires NS naturally on carrier-up) and the kernel NDP state machine
    (NodalPath sessions — resolves on first forwarding attempt). The
    previous neighbor-discovery nsenter-ping storm and its `trigger_ndp_and_wait`
    polling loop are deleted: a Layer 2 substrate actuator must not do
    Layer 3 work, the subprocess.run-per-link pattern did not scale, and
    the per-attempt `_ns_lock` contention defeated the entire simultaneity
    goal.
    """
    start = _time.monotonic()
    outcomes: dict[tuple[str, str], EntryOutcome] = {}

    if fence is None:
        raise ValueError("RuntimeFence is required")
    try:
        validate_batch_link_up_request(request, fence=fence)
    except CommandContractError as exc:
        ops_events.publish(
            level="warning",
            code="COMMAND_REJECTED",
            message=f"BatchLinkUp rejected: {exc.message}",
            session_id=fence.session_id,
            details={
                "operation_id": request.envelope.operation_id,
                "wiring_generation": fence.wiring_generation,
                "command_type": "BatchLinkUp",
                "error_code": _error_code_name(exc.code),
            },
        )
        return _batch_up_failure(request, code=exc.code, message=exc.message)

    if handles is None:
        raise ValueError("handles is None — wiring not complete?")
    pm = handles

    # Validate PIDs before mutation. Per-interface locality: a LOCAL pass entry acts on both
    # ends, so it needs both nodes' PIDs. Every other entry acts on node_id's end only.
    for iface in request.interfaces:
        try:
            _require_pid(iface.node_id, pm)
            if iface.locality == node_agent_pb2.LOCALITY_LOCAL:
                _require_pid(iface.peer_node_id, pm)
        except Exception as exc:
            return _batch_up_failure(
                request,
                code=node_agent_pb2.NODE_AGENT_PID_NOT_FOUND,
                message=str(exc),
            )

    # A long-delay end opens in two stages, PREPARE then OPEN; every other end opens at once
    # (OPEN). A wrong stage is refused before any change.
    stage_refused: set[tuple[str, str]] = set()
    for iface in request.interfaces:
        long_delay = _long_delay_entry(iface, pm)
        if not long_delay and iface.stage == node_agent_pb2.LINK_UP_STAGE_PREPARE:
            outcomes[_iface_key(iface)] = _fail(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"{iface.node_id}/{iface.interface_name} is not a long-delay link end; it opens at once",
            )
            stage_refused.add(_iface_key(iface))

    # Preparation stage: Create VXLAN tunnels for CROSS_NODE interfaces.
    # Each interface carries its own locality — only CROSS_NODE interfaces
    # need VXLAN. LOCAL interfaces in the same batch are unaffected. A long-delay end's tunnel
    # is created at PREPARE; its OPEN finds the prepared one. The tunnel is made in the host
    # namespace and joined to the terminal's host port by tc mirred. The pod interface exists
    # from wiring: the same carrier model as a LOCAL link.
    local_ip: str | None = None
    preparation_failed: set[tuple[str, str]] = set(stage_refused)
    for iface in request.interfaces:
        if iface.locality != node_agent_pb2.LOCALITY_CROSS_NODE or _iface_key(iface) in (
            stage_refused
        ):
            continue
        if _long_delay_entry(iface, pm):
            # A long-delay pass end joins its tunnel in its own PREPARE (carrier stage).
            continue
        try:
            if local_ip is None:
                local_ip = _discover_local_ip()
        except Exception as exc:
            outcome = _fail(node_agent_pb2.NODE_AGENT_HOST_IP_MISSING, str(exc))
            outcomes[_iface_key(iface)] = outcome
            preparation_failed.add(_iface_key(iface))
            continue

        try:
            from node_agent import substrate_monitor

            substrate_monitor.require_fresh_measurement_for_remote_ip(iface.remote_node_ip)
        except Exception as exc:
            outcomes[_iface_key(iface)] = _fail(
                node_agent_pb2.NODE_AGENT_DEPENDENCY_MISSING,
                f"Substrate measurement unavailable for {iface.remote_node_ip}: {exc}",
                dirty_kernel=False,
            )
            preparation_failed.add(_iface_key(iface))
            continue

        try:
            host_ifname = _end_host_ifname(iface)
            local_pid = _require_pid(iface.node_id, pm)
            vxlan.attach_cross_node_terminal(
                local_host_ifname=host_ifname,
                deliver_to=host_ifname,
                local_ip=local_ip,
                remote_ip=iface.remote_node_ip,
                vni=iface.vni,
            )
            _admit_local_pass(iface.node_id, iface.interface_name, pm)
            namespace_ops.apply_transmit_shaping(
                local_pid,
                iface.interface_name,
                iface.latency_ms,
                iface.rates.transmit_mbps,
            )
            namespace_ops.apply_receive_shaping(host_ifname, iface.rates.receive_mbps)
            ground_bridge.set_carrier(host_ifname, on=_on(iface.carrier))
            substrate_monitor.add_peer_ref(
                substrate_monitor.PeerRef(
                    session_id=fence.session_id,
                    wiring_generation=fence.wiring_generation,
                    remote_ip=iface.remote_node_ip,
                    vni=iface.vni,
                    local_ifname=iface.interface_name,
                )
            )
            outcomes[_iface_key(iface)] = _combine_proofs(
                "CROSS_NODE pass LinkUp verified",
                [
                    *_cross_end_up_proofs(iface, pm, local_ip),
                    *_pin_access_neighbors(
                        iface.node_id,
                        iface.interface_name,
                        iface.peer_node_id,
                        iface.peer_interface_name,
                        pm,
                    ),
                ],
            )
        except Exception as exc:
            msg = f"VXLAN pass attach failed {iface.node_id}/{iface.interface_name}: {exc}"
            outcomes[_iface_key(iface)] = _fail(
                node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED,
                msg,
                dirty_kernel=True,
            )
            preparation_failed.add(_iface_key(iface))

    # Carrier stage: the path, the shaping, then carrier.
    # - long-delay end: its stage (_open_long_delay_end)
    # - LOCAL link: both ends at once (_local_pass_up)
    # - CROSS_NODE link: attached and shaped above
    carrier_futures = {}
    for iface in request.interfaces:
        if _iface_key(iface) in preparation_failed:
            continue
        if _long_delay_entry(iface, pm):
            carrier_futures[_BATCH_POOL.submit(_open_long_delay_end, iface, pm, fence)] = iface
        elif iface.locality == node_agent_pb2.LOCALITY_LOCAL:
            carrier_futures[_BATCH_POOL.submit(_local_pass_up, iface, pm)] = iface

    # Wait for all carrier-stage work to complete. ACK on completion — Layer 3
    # neighbor resolution happens asynchronously in FRR / kernel NDP
    # (see docstring and PRD §13.22.6).
    for fut in as_completed(carrier_futures):
        iface = carrier_futures[fut]
        try:
            outcomes[_iface_key(iface)] = fut.result(timeout=10)
        except Exception as exc:
            msg = f"Carrier-stage error for {iface.node_id}/{iface.interface_name}: {exc}"
            outcomes[_iface_key(iface)] = _fail(
                node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED,
                msg,
                dirty_kernel=True,
            )

    elapsed = (_time.monotonic() - start) * 1000
    ordered_outcomes = [
        outcomes.get(_iface_key(iface))
        or _fail(
            node_agent_pb2.NODE_AGENT_INTERNAL_ERROR,
            f"not attempted: batch aborted before {iface.node_id}/{iface.interface_name}",
        )
        for iface in request.interfaces
    ]
    errors = [outcome.error_message for outcome in ordered_outcomes if not outcome.success]
    error_msg = "; ".join(errors)
    success = all(outcome.success for outcome in ordered_outcomes)
    upped = sum(outcome.success for outcome in ordered_outcomes)
    if not success:
        ifaces = ", ".join(f"{i.node_id}/{i.interface_name}" for i in request.interfaces)
        log.warning(
            "BatchLinkUp: %d/%d upped (%.1fms) [%s]: %s",
            upped,
            len(request.interfaces),
            elapsed,
            ifaces,
            error_msg,
        )
    else:
        ifaces = ", ".join(f"{i.node_id}/{i.interface_name}" for i in request.interfaces)
        log.debug("BatchLinkUp: %d upped (%.1fms) [%s]", upped, elapsed, ifaces)

    _publish_command_event(
        operation="BatchLinkUp",
        envelope=request.envelope,
        outcomes=ordered_outcomes,
    )
    return node_agent_pb2.BatchLinkUpResponse(
        success=success,
        error_code=_aggregate_response_code(ordered_outcomes),
        error_message=error_msg,
        dirty_kernel=_dirty(ordered_outcomes),
        interfaces_upped=upped,
        apply_time_ms=elapsed,
        interface_results=[
            _interface_result(iface, outcome)
            for iface, outcome in zip(request.interfaces, ordered_outcomes, strict=True)
        ],
    )


def _kernel_inventory_entry_result(
    entry, outcome: EntryOutcome
) -> node_agent_pb2.KernelInventoryEntryResult:
    survey = outcome.survey
    return node_agent_pb2.KernelInventoryEntryResult(
        node_id=entry.node_id,
        interface_name=entry.interface_name,
        success=outcome.success,
        error_code=outcome.error_code,
        error_message=outcome.error_message,
        verified=outcome.verified,
        dirty_kernel=outcome.dirty_kernel,
        proof_summary=outcome.proof_summary,
        proof_evidence=list(outcome.proof_evidence),
        carried_contact_id=survey.carried_contact_id if survey else "",
        admission_stopped=survey.admission_stopped if survey else False,
        receive_latency_ms=survey.receive_latency_ms if survey else 0.0,
        carried_peer=survey.carried_peer if survey else "",
        carrier=_carrier(survey.carrier) if survey else node_agent_pb2.CARRIER_UNSPECIFIED,
    )


def _survey_long_delay_end(
    entry: node_agent_pb2.KernelInventoryEntry,
    handles: dict[str, NamespaceHandle] | None = None,
) -> EntryOutcome:
    """Read-only report of what a long-delay end carries: its contact, whether its admission
    is stopped, the delay in front of it and its carrier. A restarted Scheduler adopts it before it
    dispatches. A cross-node end whose pod interface is gone carries nothing."""
    try:
        if handles is None:
            raise ValueError("handles is None — wiring not complete?")
        pid = _require_pid(entry.node_id, handles)
        # A terminal is surveyed for whatever link it carries: its node must have a long-delay
        # peer, whichever peer the link reaches.
        if not handles[entry.node_id].carries_long_delay_access:
            return _fail(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"{entry.node_id}/{entry.interface_name} is not a long-delay end",
            )
        medium = _end_medium(entry)
        tag = namespace_ops.contact_tag(medium.inlet)
        carried = tag.contact_id if tag is not None else ""
        stopped = False
        if carried:
            stopped = admission.read_admission(pid, entry.interface_name).stopped
        delay_ms = kernel_verifier.medium_delay_ms(medium.inlet) if carried else 0.0
        return replace(
            _ok(
                kernel_verifier.Proof.ok(
                    f"{entry.node_id}/{entry.interface_name} surveyed",
                    f"inlet={medium.inlet}",
                    f"contact={carried or None}",
                    f"admission_stopped={stopped}",
                    f"receive_delay_ms={delay_ms}",
                )
            ),
            survey=EndSurvey(
                carried_contact_id=carried,
                admission_stopped=stopped,
                receive_latency_ms=delay_ms,
                carried_peer=tag.peer if tag is not None else "",
                carrier=kernel_verifier.host_interface_is_up(_end_host_ifname(entry)),
            ),
        )
    except Exception as exc:
        msg = f"long-delay survey failed {entry.node_id}/{entry.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED, msg)


def _verify_long_delay_inventory_entry(
    entry: node_agent_pb2.KernelInventoryEntry,
    handles: dict[str, NamespaceHandle] | None = None,
) -> EntryOutcome:
    """Read-only proof of a long-delay end, in the stage its contact is in: open
    or draining (the contact, admission open or stopped, the rate shaper, the receive rate and
    the delay in front of it), or closed (the end carries no contact)."""
    try:
        if handles is None:
            raise ValueError("handles is None — wiring not complete?")
        pid = _require_pid(entry.node_id, handles)
        if not _long_delay_entry(entry, handles):
            return _fail(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"{entry.node_id}/{entry.interface_name} is not a long-delay end",
            )
        medium = _end_medium(entry)
        if not entry.expected_admin_up:
            carried = namespace_ops.contact_of(medium.inlet)
            if carried == entry.contact_id:
                return _fail(
                    node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED,
                    f"{entry.node_id}/{entry.interface_name} still carries closed contact "
                    f"{entry.contact_id}",
                    dirty_kernel=True,
                )
            return _ok(
                kernel_verifier.Proof.ok(
                    f"{entry.node_id}/{entry.interface_name} closed",
                    f"inlet={medium.inlet}",
                    f"contact={carried}",
                )
            )
        limit = _receive_limit(entry)
        return _combine_proofs(
            "long-delay end verified",
            [
                kernel_verifier.verify_contact(medium.inlet, entry.contact_id),
                _prove_carrier(_end_host_ifname(entry), on=_on(entry.carrier)),
                admission.verify_admission_hook(
                    pid, entry.interface_name, stopped=entry.expected_admission_stopped
                ),
                kernel_verifier.verify_long_delay_transmit(
                    pid,
                    entry.interface_name,
                    transmit_mbps=entry.rates.transmit_mbps,
                    # A stop purged the leaf; an open or prepared contact holds it.
                    leaf=not entry.expected_admission_stopped,
                ),
                kernel_verifier.verify_receive_shaping(
                    _end_host_ifname(entry), receive_mbps=entry.rates.receive_mbps
                ),
                kernel_verifier.verify_medium(
                    *medium, delay_ms=entry.receive_latency_ms, limit=limit
                ),
            ],
        )
    except Exception as exc:
        msg = f"long-delay inventory failed {entry.node_id}/{entry.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED, msg, dirty_kernel=True)


def _verify_kernel_inventory_entry(
    entry: node_agent_pb2.KernelInventoryEntry,
    handles: dict[str, NamespaceHandle] | None = None,
) -> EntryOutcome:
    """Read-only proof of one pass for actuation recovery: the proof list its LinkUp returned
    when the pass is expected up, the list its LinkDown returned when it is expected down."""
    try:
        if handles is None:
            raise ValueError("handles is None — wiring not complete?")
        _require_pid(entry.node_id, handles)
        local = entry.locality == node_agent_pb2.LOCALITY_LOCAL
        if entry.expected_admin_up:
            proofs = (
                _local_pass_up_proofs(entry, handles)
                if local
                else _cross_end_up_proofs(entry, handles, _discover_local_ip())
            )
            return _combine_proofs("KernelInventory expected-up verified", proofs)
        proofs = (
            _local_pass_down_proofs(entry, handles)
            if local
            else _cross_end_down_proofs(entry, handles)
        )
        return _combine_proofs("KernelInventory expected-down verified", proofs)
    except Exception as exc:
        msg = f"KernelInventory failed {entry.node_id}/{entry.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED, msg, dirty_kernel=True)


def handle_kernel_inventory(
    request: node_agent_pb2.KernelInventoryRequest,
    context=None,
    handles: dict[str, NamespaceHandle] | None = None,
    fence: RuntimeFence | None = None,
) -> node_agent_pb2.KernelInventoryResponse:
    """Handle read-only KernelInventory verification."""
    start = _time.monotonic()
    if fence is None:
        raise ValueError("RuntimeFence is required")
    try:
        validate_kernel_inventory_request(request, fence=fence)
    except CommandContractError as exc:
        ops_events.publish(
            level="warning",
            code="COMMAND_REJECTED",
            message=f"KernelInventory rejected: {exc.message}",
            session_id=fence.session_id,
            details={
                "operation_id": request.envelope.operation_id,
                "wiring_generation": fence.wiring_generation,
                "command_type": "KernelInventory",
                "error_code": _error_code_name(exc.code),
            },
        )
        return node_agent_pb2.KernelInventoryResponse(
            success=False,
            error_code=exc.code,
            error_message=exc.message,
            dirty_kernel=False,
        )

    if handles is None:
        raise ValueError("handles is None — wiring not complete?")

    # A request naming no node proves long-delay ends, as the contract reads it
    # (``validate_kernel_inventory_request``); a request naming a node proves that node's links
    # that are not long-delay.
    def prover(entry: node_agent_pb2.KernelInventoryEntry):
        if entry.survey:
            return _survey_long_delay_end
        if not request.node_id:
            return _verify_long_delay_inventory_entry
        return _verify_kernel_inventory_entry

    futures = {
        _BATCH_POOL.submit(prover(entry), entry, handles): entry for entry in request.entries
    }
    outcomes: dict[tuple[str, str], EntryOutcome] = {}
    for fut in as_completed(futures):
        entry = futures[fut]
        try:
            outcomes[_iface_key(entry)] = fut.result(timeout=10)
        except Exception as exc:
            outcomes[_iface_key(entry)] = _fail(
                node_agent_pb2.NODE_AGENT_KERNEL_PROOF_FAILED,
                f"KernelInventory exception for {entry.node_id}/{entry.interface_name}: {exc}",
                dirty_kernel=True,
            )

    ordered_outcomes = [
        outcomes.get(_iface_key(entry))
        or _fail(
            node_agent_pb2.NODE_AGENT_INTERNAL_ERROR,
            f"not attempted: batch aborted before {entry.node_id}/{entry.interface_name}",
            dirty_kernel=True,
        )
        for entry in request.entries
    ]
    elapsed = (_time.monotonic() - start) * 1000
    errors = [outcome.error_message for outcome in ordered_outcomes if not outcome.success]
    error_msg = "; ".join(errors)
    success = all(outcome.success for outcome in ordered_outcomes)
    _publish_command_event(
        operation="KernelInventory",
        envelope=request.envelope,
        outcomes=ordered_outcomes,
    )
    return node_agent_pb2.KernelInventoryResponse(
        success=success,
        error_code=_aggregate_response_code(ordered_outcomes),
        error_message=error_msg,
        dirty_kernel=_dirty(ordered_outcomes),
        entries_verified=sum(1 for outcome in ordered_outcomes if outcome.success),
        apply_time_ms=elapsed,
        entry_results=[
            _kernel_inventory_entry_result(entry, outcome)
            for entry, outcome in zip(request.entries, ordered_outcomes, strict=True)
        ],
    )


def _set_end_carrier(
    entry: node_agent_pb2.CarrierEntry, handles: dict[str, NamespaceHandle]
) -> EntryOutcome:
    """One end of an open link starts or stops hearing the far end. The link must be there: a
    command that arrives after its link went down changes nothing and fails its proof, because
    carrier with no link would tell the router it hears somebody."""
    try:
        _require_pid(entry.node_id, handles)
        host_ifname = _end_host_ifname(entry)
        if _long_delay_entry(entry, handles):
            link = kernel_verifier.verify_contact(_end_medium(entry).inlet, entry.contact_id)
        elif entry.locality == node_agent_pb2.LOCALITY_LOCAL:
            _own, peer = _pass_ends(entry)
            link = kernel_verifier.verify_mirred(host_ifname, peer.host_ifname)
        else:
            link = kernel_verifier.verify_mirred(host_ifname, vxlan_tunnel_name(entry.vni))
        if not link.verified:
            return _combine_proofs("carrier left as it is: the link is not there", [link])
        ground_bridge.set_carrier(host_ifname, on=_on(entry.carrier))
        return _combine_proofs(
            "carrier set", [link, _prove_carrier(host_ifname, on=_on(entry.carrier))]
        )
    except PidNotFoundError as exc:
        return _fail(node_agent_pb2.NODE_AGENT_PID_NOT_FOUND, str(exc))
    except Exception as exc:
        msg = f"carrier change failed {entry.node_id}/{entry.interface_name}: {exc}"
        log.warning(msg)
        return _fail(node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED, msg, dirty_kernel=True)


def handle_set_carrier(
    request: node_agent_pb2.SetCarrierRequest,
    context=None,
    handles: dict[str, NamespaceHandle] | None = None,
    fence: RuntimeFence | None = None,
) -> node_agent_pb2.SetCarrierResponse:
    """Handle SetCarrier: each entry's end hears the far end from now on, or no longer does."""
    if fence is None:
        raise ValueError("RuntimeFence is required")
    try:
        validate_set_carrier_request(request, fence=fence)
    except CommandContractError as exc:
        ops_events.publish(
            level="warning",
            code="COMMAND_REJECTED",
            message=f"SetCarrier rejected: {exc.message}",
            session_id=fence.session_id,
            details={
                "operation_id": request.envelope.operation_id,
                "wiring_generation": fence.wiring_generation,
                "command_type": "SetCarrier",
                "error_code": _error_code_name(exc.code),
            },
        )
        return node_agent_pb2.SetCarrierResponse(
            success=False, error_code=exc.code, error_message=exc.message, dirty_kernel=False
        )
    if handles is None:
        raise ValueError("handles is None — wiring not complete?")
    outcomes = list(
        _BATCH_POOL.map(lambda entry: _set_end_carrier(entry, handles), request.entries)
    )
    _publish_command_event(operation="SetCarrier", envelope=request.envelope, outcomes=outcomes)
    return node_agent_pb2.SetCarrierResponse(
        success=all(outcome.success for outcome in outcomes),
        error_code=_aggregate_response_code(outcomes),
        error_message="; ".join(o.error_message for o in outcomes if not o.success),
        dirty_kernel=_dirty(outcomes),
        interface_results=[
            _interface_result(entry, outcome)
            for entry, outcome in zip(request.entries, outcomes, strict=True)
        ],
    )


def handle_set_latency(
    request: node_agent_pb2.SetLatencyRequest,
    context=None,
    handles: dict[str, NamespaceHandle] | None = None,
    fence: RuntimeFence | None = None,
) -> node_agent_pb2.SetLatencyResponse:
    """Handle SetLatency command.

    Updates tc netem delay on existing qdisc chains. Does NOT change
    admin state, re-add qdiscs, or touch anything other than the netem
    delay parameter.
    """
    if fence is None:
        raise ValueError("RuntimeFence is required")
    try:
        validate_set_latency_request(request, fence=fence)
    except CommandContractError as exc:
        ops_events.publish(
            level="warning",
            code="COMMAND_REJECTED",
            message=f"SetLatency rejected: {exc.message}",
            session_id=fence.session_id,
            details={
                "operation_id": request.envelope.operation_id,
                "wiring_generation": fence.wiring_generation,
                "command_type": "SetLatency",
                "error_code": _error_code_name(exc.code),
            },
        )
        return _set_latency_failure(request, code=exc.code, message=exc.message)

    outcomes: list[EntryOutcome] = []
    updated = 0

    for entry in request.entries:
        outcome = _update_latency_entry(entry, handles)
        outcomes.append(outcome)
        if outcome.success:
            updated += 1

    errors = [outcome.error_message for outcome in outcomes if not outcome.success]
    error_msg = "; ".join(errors)
    success = all(outcome.success for outcome in outcomes)
    _publish_command_event(
        operation="SetLatency",
        envelope=request.envelope,
        outcomes=outcomes,
    )
    return node_agent_pb2.SetLatencyResponse(
        success=success,
        error_code=_aggregate_response_code(outcomes),
        error_message=error_msg,
        dirty_kernel=_dirty(outcomes),
        entries_updated=updated,
        entry_results=[
            _latency_result(entry, outcome)
            for entry, outcome in zip(request.entries, outcomes, strict=True)
        ],
    )
