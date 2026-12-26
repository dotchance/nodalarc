# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""ICMP echo from the Node Agent's own process, in the calling thread.

The substrate monitor measures round-trip time to peer hosts and proves that
the host path carries whole packets of the size emulated links need. Both
send ICMP echo requests on a raw socket in the host network namespace (the
Node Agent runs on the host network) and wait for the matching replies.
Fragmentation is forbidden, so a request larger than any hop's MTU never
returns: the host refuses it locally (``EMSGSIZE``) or a router on the path
drops it.

The kernel stamps each reply when it arrives, and a round trip ends at that
stamp. Rejected alternative: reading the clock here once the reply is read. A
Node Agent that is wiring pods runs many threads, a thread waits up to 5 ms for
its turn, and a round trip of 0.1 ms was measured as 5.1 ms.
"""

from __future__ import annotations

import ipaddress
import itertools
import os
import select
import socket
import struct
import time
from dataclasses import dataclass

# ICMP echo overhead on the wire: IP header plus the 8-byte ICMP header.
ECHO_OVERHEAD_BYTES = {4: 20 + 8, 6: 40 + 8}
_ECHO_REQUEST = {4: 8, 6: 128}
_ECHO_REPLY = {4: 0, 6: 129}
# Forbid fragmentation: IP_MTU_DISCOVER / IPV6_MTU_DISCOVER set to *_PMTUDISC_DO.
_PMTUDISC_OPTION = {4: (socket.IPPROTO_IP, 10), 6: (socket.IPPROTO_IPV6, 23)}
_PMTUDISC_DO = 2
# SO_TIMESTAMPNS (asm-generic/socket.h): every packet read carries its arrival time on the
# system clock, as a struct timespec in a control message of the same number.
_SO_TIMESTAMPNS = 35
_TIMESPEC = struct.Struct("@ll")
# Echo identifiers for concurrent probes in this process never repeat within
# 65536 probes, so one probe never counts another probe's replies.
_identifiers = itertools.count((os.getpid() << 4) & 0xFFFF)


def _checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


def _arrival_ns(control: list[tuple[int, int, bytes]]) -> int:
    """When the kernel received the packet, in nanoseconds of the system clock."""
    for level, kind, data in control:
        if level == socket.SOL_SOCKET and kind == _SO_TIMESTAMPNS:
            seconds, nanoseconds = _TIMESPEC.unpack(data)
            return seconds * 1_000_000_000 + nanoseconds
    raise RuntimeError("the kernel delivered an ICMP packet without its arrival time")


@dataclass(frozen=True, slots=True)
class EchoResult:
    """The echoes sent to one target and what came back."""

    target_ip: str
    packet_bytes: int
    sent: int
    rtts_ms: tuple[float, ...]
    error: str = ""

    @property
    def received(self) -> int:
        return len(self.rtts_ms)

    def summary(self) -> str:
        text = f"{self.sent} sent, {self.received} received, {self.packet_bytes}-byte packets"
        return f"{text}; {self.error}" if self.error else text


def echo(
    target_ip: str,
    *,
    packet_bytes: int,
    count: int,
    interval_s: float,
    timeout_s: float,
) -> EchoResult:
    """Send ``count`` unfragmentable echoes of ``packet_bytes`` to ``target_ip``.

    ``packet_bytes`` is the whole IP packet. Requests go out ``interval_s``
    apart; each reply is matched by identifier and sequence. Replies are
    awaited until ``timeout_s`` after the last request. A local refusal ends
    the probe with the kernel's error; nothing is raised.
    """
    if count < 1:
        raise ValueError("an echo probe sends at least one request")
    version = ipaddress.ip_address(target_ip).version
    family = socket.AF_INET if version == 4 else socket.AF_INET6
    protocol = socket.IPPROTO_ICMP if version == 4 else socket.IPPROTO_ICMPV6
    payload_bytes = packet_bytes - ECHO_OVERHEAD_BYTES[version]
    if payload_bytes < 8:
        raise ValueError(f"{packet_bytes}-byte packets leave no room for an echo payload")
    identifier = next(_identifiers) & 0xFFFF
    sent_at: dict[int, int] = {}
    rtts: list[float] = []
    error = ""
    with socket.socket(family, socket.SOCK_RAW, protocol) as sock:
        level, option = _PMTUDISC_OPTION[version]
        sock.setsockopt(level, option, _PMTUDISC_DO)
        sock.setsockopt(socket.SOL_SOCKET, _SO_TIMESTAMPNS, 1)
        sock.setblocking(False)
        deadline = None
        next_send = time.monotonic()
        sequence = 0
        while True:
            now = time.monotonic()
            if sequence < count and now >= next_send:
                payload = os.urandom(payload_bytes)
                header = struct.pack("!BBHHH", _ECHO_REQUEST[version], 0, 0, identifier, sequence)
                message = header + payload
                if version == 4:
                    message = (
                        header[:2] + struct.pack("!H", _checksum(message)) + header[4:] + payload
                    )
                # The kernel fills in the ICMPv6 checksum on raw ICMPv6 sockets.
                sent_at[sequence] = time.time_ns()
                try:
                    sock.sendto(message, (target_ip, 0))
                except OSError as exc:
                    error = f"send refused: {exc.strerror or exc}"
                    break
                sequence += 1
                next_send = now + interval_s
                if sequence == count:
                    deadline = time.monotonic() + timeout_s
            if deadline is not None and (now >= deadline or len(rtts) == count):
                break
            wake = deadline if sequence == count else next_send
            ready, _, _ = select.select([sock], [], [], max(0.0, wake - time.monotonic()))
            if not ready:
                continue
            while True:
                try:
                    data, control, _flags, (source, *_rest) = sock.recvmsg(
                        65535, socket.CMSG_SPACE(_TIMESPEC.size)
                    )
                except BlockingIOError:
                    break
                if source != target_ip:
                    continue
                offset = (data[0] & 0x0F) * 4 if version == 4 else 0
                if len(data) < offset + 8:
                    continue
                kind, _code, _sum, reply_id, reply_seq = struct.unpack_from("!BBHHH", data, offset)
                if kind != _ECHO_REPLY[version] or reply_id != identifier:
                    continue
                start = sent_at.pop(reply_seq, None)
                if start is not None:
                    rtts.append((_arrival_ns(control) - start) / 1e6)
    return EchoResult(
        target_ip=target_ip,
        packet_bytes=packet_bytes,
        sent=sequence,
        rtts_ms=tuple(rtts),
        error=error,
    )
