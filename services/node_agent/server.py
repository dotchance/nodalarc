# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Node Agent NATS request dispatch.

Parses binary NATS request messages (type\0payload) and dispatches to
the appropriate handler. The event loop and NATS connection are owned
by __main__.py — this module provides the dispatch function only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import NamedTuple

from google.protobuf.message import DecodeError, Message
from nodalarc.proto import node_agent_pb2

from node_agent import ops_events
from node_agent.command_contract import RuntimeFence
from node_agent.handlers import (
    handle_batch_link_down,
    handle_batch_link_up,
    handle_kernel_inventory,
    handle_set_carrier,
    handle_set_latency,
)
from node_agent.pid_discovery import NamespaceHandle

log = logging.getLogger(__name__)


class DispatchGate:
    """Serialize runtime dispatch against host rewiring.

    The rewire transition owns a strict ordering: stop and drain dispatch,
    publish non-ready status, withdraw handles, rebuild, install handles,
    publish ready, resume. This gate provides the first and last steps:
    ``try_enter``/``leave`` bracket every dispatched request, and ``drain``
    blocks new requests then waits for in-flight ones to finish, so a batch
    can never observe handles or kernel state mid-teardown.
    """

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._draining = False
        self._inflight = 0
        self._idle = threading.Event()
        self._idle.set()

    def try_enter(self) -> bool:
        with self._lock:
            if self._draining:
                return False
            self._inflight += 1
            self._idle.clear()
            return True

    def leave(self) -> None:
        with self._lock:
            self._inflight -= 1
            if self._inflight <= 0:
                self._idle.set()

    def drain(self, timeout_seconds: float = 30.0) -> bool:
        """Refuse new dispatch and wait for in-flight work. True if idle."""
        with self._lock:
            self._draining = True
            if self._inflight <= 0:
                self._idle.set()
        return self._idle.wait(timeout_seconds)

    def resume(self) -> None:
        with self._lock:
            self._draining = False


def _publish_transport_event(
    *,
    code: str,
    message: str,
    fence: RuntimeFence,
    dirty_kernel: bool = False,
) -> None:
    ops_events.publish(
        level="critical" if dirty_kernel else "warning",
        code=code,
        message=message,
        session_id=fence.session_id,
        details={
            "wiring_generation": fence.wiring_generation,
            "dirty_kernel": dirty_kernel,
        },
    )


def _failure(code: int, message: str, *, dirty_kernel: bool = False) -> bytes:
    return node_agent_pb2.CommandFailureResponse(
        success=False,
        error_code=code,
        error_message=message,
        dirty_kernel=dirty_kernel,
    ).SerializeToString()


class _Operation(NamedTuple):
    """One command: the message it arrives as, what handles it, and the reply its caller parses."""

    request: Callable[[], Message]
    handle: Callable[..., Message]
    response: Callable[..., Message]


_OPERATIONS = {
    b"BatchLinkDown": _Operation(
        node_agent_pb2.BatchLinkDownRequest,
        handle_batch_link_down,
        node_agent_pb2.BatchLinkDownResponse,
    ),
    b"BatchLinkUp": _Operation(
        node_agent_pb2.BatchLinkUpRequest, handle_batch_link_up, node_agent_pb2.BatchLinkUpResponse
    ),
    b"SetLatency": _Operation(
        node_agent_pb2.SetLatencyRequest, handle_set_latency, node_agent_pb2.SetLatencyResponse
    ),
    b"SetCarrier": _Operation(
        node_agent_pb2.SetCarrierRequest, handle_set_carrier, node_agent_pb2.SetCarrierResponse
    ),
    b"KernelInventory": _Operation(
        node_agent_pb2.KernelInventoryRequest,
        handle_kernel_inventory,
        node_agent_pb2.KernelInventoryResponse,
    ),
}


def _refusal(
    operation: _Operation, code: int, message: str, *, dirty_kernel: bool = False
) -> bytes:
    """A failure in the operation's own reply: each client parses its operation's type."""
    return operation.response(
        success=False, error_code=code, error_message=message, dirty_kernel=dirty_kernel
    ).SerializeToString()


def dispatch(
    data: bytes,
    handles: dict[str, NamespaceHandle],
    fence: RuntimeFence,
    gate: DispatchGate,
) -> bytes:
    """Dispatch a NATS request to the appropriate handler.

    Message format: type\0payload (null-separated ASCII type + protobuf body).
    Runs in a thread pool executor — handlers use concurrent.futures
    internally for batch parallelism.

    handles must be populated before dispatch is called (wiring gate).
    """
    sep = data.find(b"\x00")
    if sep < 0:
        log.warning("Malformed NATS message: no type separator")
        _publish_transport_event(
            code="COMMAND_REJECTED",
            message="Malformed Node Agent command frame: missing type separator",
            fence=fence,
        )
        return _failure(node_agent_pb2.NODE_AGENT_MALFORMED_FRAME, "missing type separator")

    msg_type = data[:sep]
    payload = data[sep + 1 :]

    operation = _OPERATIONS.get(msg_type)
    if operation is not None:
        if not gate.try_enter():
            return _refusal(
                operation,
                node_agent_pb2.NODE_AGENT_STALE_GENERATION,
                "host rewiring in progress — dispatch refused until ready proof returns",
            )
        try:
            return _run_operation(msg_type.decode(), operation, payload, handles, fence)
        finally:
            gate.leave()

    log.warning("Unknown message type: %s", msg_type)
    _publish_transport_event(
        code="COMMAND_REJECTED",
        message=f"Unknown Node Agent command type: {msg_type.decode(errors='replace')}",
        fence=fence,
    )
    return _failure(
        node_agent_pb2.NODE_AGENT_UNKNOWN_MESSAGE_TYPE,
        f"unknown message type: {msg_type.decode(errors='replace')}",
    )


def _run_operation(
    name: str,
    operation: _Operation,
    payload: bytes,
    handles: dict[str, NamespaceHandle],
    fence: RuntimeFence,
) -> bytes:
    try:
        request = operation.request()
        request.ParseFromString(payload)
        response = operation.handle(request, context=None, handles=handles, fence=fence)
        return response.SerializeToString()
    except DecodeError as exc:
        log.warning("Bad protobuf for %s: %s", name, exc)
        _publish_transport_event(
            code="COMMAND_REJECTED", message=f"Bad protobuf for {name}: {exc}", fence=fence
        )
        return _refusal(operation, node_agent_pb2.NODE_AGENT_BAD_PROTOBUF, f"bad protobuf: {exc}")
    except Exception as exc:
        log.error("Node Agent dispatch failed for %s: %s", name, exc, exc_info=True)
        _publish_transport_event(
            code="DIRTY_KERNEL",
            message=f"{name} dispatch failed: {exc}",
            fence=fence,
            dirty_kernel=True,
        )
        return _refusal(
            operation,
            node_agent_pb2.NODE_AGENT_INTERNAL_ERROR,
            f"dispatch failed: {exc}",
            dirty_kernel=True,
        )
