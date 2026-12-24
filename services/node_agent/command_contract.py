# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Node Agent command contract validation.

The Node Agent is a privileged substrate actuator. Validation here is the
fence between untrusted request bytes and kernel mutation.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from nodalarc.proto import node_agent_pb2

from node_agent.writer_lease_view import LeaseEpoch

KIND_BATCH_LINK_DOWN = "BatchLinkDown"
KIND_BATCH_LINK_UP = "BatchLinkUp"
KIND_SET_LATENCY = "SetLatency"
KIND_SET_CARRIER = "SetCarrier"
KIND_KERNEL_INVENTORY = "KernelInventory"


class CommandContractError(ValueError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class WriterEpochFloor:
    """The lowest Scheduler writer epoch this Node Agent accepts.

    The floor is the transition count of the Scheduler writer Lease as last
    observed, which rises each time the Lease changes holder, and never falls
    below the highest epoch this Node Agent accepted while the same Lease
    object exists. A command below the floor comes from a Scheduler that no
    longer holds the Lease. The Lease is observed before this Node Agent
    serves any command, so a restarted Node Agent refuses a stale Scheduler
    from its first command. A recreated Lease (a new object) starts again.
    """

    def __init__(self, lease_epoch: Callable[[], LeaseEpoch | None]) -> None:
        self._lease_epoch = lease_epoch
        self._lock = threading.Lock()
        self._lease_uid: str | None = None
        self._accepted = 0

    def admit(self, session_id: str, wiring_generation: str, writer_epoch: int) -> None:
        """Accept ``writer_epoch`` and raise the floor to it, or refuse a stale writer."""
        lease = self._lease_epoch()
        with self._lock:
            lease_uid = lease.uid if lease is not None else None
            if lease_uid != self._lease_uid:
                self._lease_uid = lease_uid
                self._accepted = 0
            floor = max(self._accepted, lease.transitions if lease is not None else 0)
            if writer_epoch < floor:
                raise CommandContractError(
                    node_agent_pb2.NODE_AGENT_STALE_WRITER,
                    f"stale writer epoch {writer_epoch} for session {session_id!r} "
                    f"generation {wiring_generation!r}; the writer Lease is at epoch {floor}",
                )
            self._accepted = max(self._accepted, writer_epoch)


@dataclass(frozen=True)
class RuntimeFence:
    session_id: str
    wiring_generation: str
    writer_floor: WriterEpochFloor


def validate_envelope(request, *, expected_kind: str, fence: RuntimeFence) -> None:
    if not fence.session_id:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_ENVELOPE,
            "Node Agent has no current session_id; wiring is not ready",
        )
    if not fence.wiring_generation:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_ENVELOPE,
            "Node Agent has no current wiring_generation; wiring is not ready",
        )
    if not request.HasField("envelope"):
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_ENVELOPE,
            "missing command envelope",
        )

    env = request.envelope
    missing = [
        field
        for field in (
            "operation_id",
            "session_id",
            "wiring_generation",
            "operation_kind",
            "writer_epoch",
        )
        if not getattr(env, field)
    ]
    if missing:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_ENVELOPE,
            f"command envelope missing required field(s): {', '.join(missing)}",
        )
    if env.operation_kind != expected_kind:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_ENVELOPE,
            f"command envelope kind {env.operation_kind!r} does not match {expected_kind!r}",
        )
    if env.session_id != fence.session_id:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_STALE_SESSION,
            f"stale session_id {env.session_id!r}; current session_id is {fence.session_id!r}",
        )
    if env.wiring_generation != fence.wiring_generation:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_STALE_GENERATION,
            "stale wiring_generation "
            f"{env.wiring_generation!r}; current generation is {fence.wiring_generation!r}",
        )
    fence.writer_floor.admit(env.session_id, env.wiring_generation, env.writer_epoch)


def _require_nonempty(value: str, field: str) -> None:
    if not value:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            f"missing required field {field}",
        )


def _validate_locality(value: int) -> None:
    if value == node_agent_pb2.LOCALITY_UNSPECIFIED:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            "locality must not be LOCALITY_UNSPECIFIED",
        )


def _validate_common_interface(iface, *, operation: str) -> None:
    _require_nonempty(iface.node_id, "node_id")
    _require_nonempty(iface.interface_name, "interface_name")
    _validate_locality(iface.locality)

    # Every entry names both ends of its link: its own and its peer's.
    _require_nonempty(iface.peer_node_id, "peer_node_id")
    _require_nonempty(iface.peer_interface_name, "peer_interface_name")

    if iface.locality == node_agent_pb2.LOCALITY_CROSS_NODE:
        _require_nonempty(iface.remote_node_ip, "remote_node_ip")
        if iface.vni <= 0:
            raise CommandContractError(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"{operation} CROSS_NODE entry requires vni > 0",
            )


def _validate_rates_field(entry, field: str, *, operation: str) -> None:
    """One ``TerminalRates`` field is present with finite, positive rates."""
    if not entry.HasField(field):
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            f"{operation} entry requires {field}",
        )
    rates = getattr(entry, field)
    for rate in (rates.transmit_mbps, rates.receive_mbps):
        if not (math.isfinite(rate) and rate > 0):
            raise CommandContractError(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"{operation} {field} transmit_mbps and receive_mbps must be finite and > 0",
            )


def _wires_both_ends(entry) -> bool:
    """A LOCAL entry wires both ends in one operation. An entry naming a contact is one end of a
    long-delay link, whose ends stage on their own in both localities."""
    return entry.locality == node_agent_pb2.LOCALITY_LOCAL and not getattr(entry, "contact_id", "")


def _validate_peer_rates(entry, *, operation: str, wires_both_ends: bool) -> None:
    """A LOCAL entry of a link that is not long-delay wires both ends in one operation
    (``wires_both_ends``). A long-delay end (an entry naming a contact) sizes its receive-side
    queue from the peer terminal's transmit rate. Both carry the peer terminal's ``peer_rates``;
    every other entry carries none."""
    if wires_both_ends or entry.contact_id:
        _validate_rates_field(entry, "peer_rates", operation=operation)
    elif entry.HasField("peer_rates"):
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            f"{operation} peer_rates apply only to LOCAL pass entries and long-delay ends",
        )


def _validate_terminal_rates(entry, *, operation: str) -> None:
    """Each wired terminal carries its own positive transmit and receive rates (``rates``, the
    terminal behind (node_id, interface_name)), and the peer terminal's where the entry needs
    them (``_validate_peer_rates``)."""
    _validate_rates_field(entry, "rates", operation=operation)
    _validate_peer_rates(entry, operation=operation, wires_both_ends=_wires_both_ends(entry))


def _validate_peer_latency(entry, *, operation: str) -> None:
    """A LOCAL entry of a link that is not long-delay wires both ends and carries the peer end's egress
    delay; every other entry wires one end and carries none."""
    local_pass = _wires_both_ends(entry)
    if local_pass and entry.peer_latency_ms < 0:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            f"{operation} peer_latency_ms must be >= 0",
        )
    if not local_pass and entry.peer_latency_ms != 0.0:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            f"{operation} peer_latency_ms applies only to LOCAL pass entries",
        )


def _validate_carrier(entry, *, operation: str) -> None:
    """Every entry says whether its end has carrier. An omitted one would read as "off", and a
    router would be told it hears nothing because nobody said what it hears."""
    if entry.carrier not in (node_agent_pb2.CARRIER_ON, node_agent_pb2.CARRIER_OFF):
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            f"{operation} entry {entry.node_id}/{entry.interface_name} states no carrier",
        )


def _validate_both_carriers(entry, *, operation: str) -> None:
    """An entry that wires both ends says it for each; every other entry says it for its own."""
    _validate_carrier(entry, operation=operation)
    stated = entry.peer_carrier in (node_agent_pb2.CARRIER_ON, node_agent_pb2.CARRIER_OFF)
    if _wires_both_ends(entry) != stated:
        raise CommandContractError(
            node_agent_pb2.NODE_AGENT_INVALID_FIELD,
            f"{operation} peer_carrier belongs to LOCAL pass entries, and to every one of them",
        )


def validate_set_carrier_request(request, *, fence: RuntimeFence) -> None:
    validate_envelope(request, expected_kind=KIND_SET_CARRIER, fence=fence)
    for entry in request.entries:
        _validate_common_interface(entry, operation=KIND_SET_CARRIER)
        _validate_carrier(entry, operation=KIND_SET_CARRIER)


def validate_batch_link_up_request(request, *, fence: RuntimeFence) -> None:
    validate_envelope(request, expected_kind=KIND_BATCH_LINK_UP, fence=fence)
    for iface in request.interfaces:
        _validate_common_interface(iface, operation=KIND_BATCH_LINK_UP)
        if iface.latency_ms < 0:
            raise CommandContractError(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                "latency_ms must be >= 0",
            )
        _validate_peer_latency(iface, operation=KIND_BATCH_LINK_UP)
        _validate_terminal_rates(iface, operation=KIND_BATCH_LINK_UP)
        _validate_both_carriers(iface, operation=KIND_BATCH_LINK_UP)
        # Every entry states what it does: an omitted stage would otherwise open a long-delay end
        # before its peer's receive queue delays what it sends.
        if iface.stage not in (
            node_agent_pb2.LINK_UP_STAGE_PREPARE,
            node_agent_pb2.LINK_UP_STAGE_OPEN,
        ):
            raise CommandContractError(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"BatchLinkUp entry {iface.node_id}/{iface.interface_name} states no stage",
            )


def validate_batch_link_down_request(request, *, fence: RuntimeFence) -> None:
    validate_envelope(request, expected_kind=KIND_BATCH_LINK_DOWN, fence=fence)
    for iface in request.interfaces:
        _validate_common_interface(iface, operation=KIND_BATCH_LINK_DOWN)
        # Every entry states what it does: an omitted stage would otherwise read as a close, and
        # a close of a long-delay end discards packets still on their way.
        if iface.stage not in (
            node_agent_pb2.LINK_DOWN_STAGE_STOP_ADMISSION,
            node_agent_pb2.LINK_DOWN_STAGE_CLOSE,
        ):
            raise CommandContractError(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"BatchLinkDown entry {iface.node_id}/{iface.interface_name} states no stage",
            )


def validate_set_latency_request(request, *, fence: RuntimeFence) -> None:
    validate_envelope(request, expected_kind=KIND_SET_LATENCY, fence=fence)
    for entry in request.entries:
        _require_nonempty(entry.node_id, "node_id")
        _require_nonempty(entry.interface_name, "interface_name")
        if entry.latency_ms < 0:
            raise CommandContractError(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                "latency_ms must be >= 0",
            )
        _validate_rates_field(entry, "rates", operation=KIND_SET_LATENCY)
        _validate_peer_rates(entry, operation=KIND_SET_LATENCY, wires_both_ends=False)
        # Whether an end is long-delay is a fact of its peer.
        _require_nonempty(entry.peer_node_id, "peer_node_id")


def _validate_long_delay_inventory(request) -> None:
    """A KernelInventory request naming no node audits long-delay ends: each
    entry names one end, the contact it must carry, and when up the received delay, its rates
    and whether its admission must be stopped."""
    for entry in request.entries:
        _require_nonempty(entry.node_id, "node_id")
        _require_nonempty(entry.interface_name, "interface_name")
        _validate_locality(entry.locality)
        if not entry.survey:
            # A survey names the end only: the peer is what the survey reports.
            _require_nonempty(entry.peer_node_id, "peer_node_id")
            _require_nonempty(entry.peer_interface_name, "peer_interface_name")
        if entry.locality == node_agent_pb2.LOCALITY_CROSS_NODE and entry.vni <= 0:
            raise CommandContractError(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                "KernelInventory CROSS_NODE entry requires vni > 0",
            )
        if entry.survey:
            # A survey reports what the end carries; it names no contact and proves nothing.
            continue
        _require_nonempty(entry.contact_id, "contact_id")
        if entry.expected_admin_up:
            if not entry.receive_latency_ms > 0:
                raise CommandContractError(
                    node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                    "an expected-up long-delay end needs receive_latency_ms > 0",
                )
            _validate_terminal_rates(entry, operation=KIND_KERNEL_INVENTORY)
            _validate_both_carriers(entry, operation=KIND_KERNEL_INVENTORY)


def validate_kernel_inventory_request(request, *, fence: RuntimeFence) -> None:
    validate_envelope(request, expected_kind=KIND_KERNEL_INVENTORY, fence=fence)
    if not request.node_id:
        _validate_long_delay_inventory(request)
        return
    for entry in request.entries:
        _require_nonempty(entry.node_id, "node_id")
        _require_nonempty(entry.interface_name, "interface_name")
        _validate_locality(entry.locality)
        _require_nonempty(entry.peer_node_id, "peer_node_id")
        _require_nonempty(entry.peer_interface_name, "peer_interface_name")
        if request.node_id not in (entry.node_id, entry.peer_node_id):
            raise CommandContractError(
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                f"entry {entry.node_id}<->{entry.peer_node_id} is not a pass of the request's "
                f"node {request.node_id!r}",
            )
        if entry.expected_admin_up:
            if entry.latency_ms < 0:
                raise CommandContractError(
                    node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                    "latency_ms must be >= 0 for expected-up verification",
                )
            _validate_terminal_rates(entry, operation=KIND_KERNEL_INVENTORY)
            _validate_both_carriers(entry, operation=KIND_KERNEL_INVENTORY)
        _validate_peer_latency(entry, operation=KIND_KERNEL_INVENTORY)
        if entry.locality == node_agent_pb2.LOCALITY_CROSS_NODE:
            if entry.vni <= 0:
                raise CommandContractError(
                    node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                    "KernelInventory CROSS_NODE entry requires vni > 0",
                )
            _require_nonempty(entry.remote_node_ip, "remote_node_ip")


def envelope(
    *,
    operation_id: str,
    session_id: str,
    wiring_generation: str,
    operation_kind: str,
    writer_epoch: int,
) -> node_agent_pb2.CommandEnvelope:
    return node_agent_pb2.CommandEnvelope(
        operation_id=operation_id,
        session_id=session_id,
        wiring_generation=wiring_generation,
        operation_kind=operation_kind,
        writer_epoch=writer_epoch,
    )


def worst_error_code(codes: Iterable[int]) -> int:
    non_ok = [code for code in codes if code != node_agent_pb2.NODE_AGENT_OK]
    return max(non_ok) if non_ok else node_agent_pb2.NODE_AGENT_OK
