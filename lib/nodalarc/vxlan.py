# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""VXLAN functions shared by the Operator, the Scheduler and the Node Agent.

Pure computation — no I/O, no pyroute2, no kernel operations.
"""

from __future__ import annotations

import hashlib
import ipaddress
from collections.abc import Collection
from itertools import count

# The 24-bit VXLAN identifier space; 0 and 16777215 are reserved.
VNI_MIN = 1
VNI_MAX = 16777214
# Bytes VXLAN wraps around an inner IP packet besides the outer IP header:
# the inner Ethernet header (14), UDP (8) and VXLAN (8).
_VXLAN_ENCAPSULATION_BYTES = 14 + 8 + 8
_OUTER_IP_HEADER_BYTES = {4: 20, 6: 40}


def host_path_mtu_for(inner_mtu: int, outer_ip: str) -> int:
    """The host path MTU that carries a VXLAN link's largest inner packet whole.

    Emulated interfaces keep their full MTU wherever their pods run, so the
    host network carries the encapsulation: 50 bytes over IPv4 hosts, 70 over
    IPv6 hosts.
    """
    version = ipaddress.ip_address(outer_ip).version
    return inner_mtu + _VXLAN_ENCAPSULATION_BYTES + _OUTER_IP_HEADER_BYTES[version]


def link_identity(pair: tuple[str, str], interface_a: str, interface_b: str) -> str:
    """What the tunnel number of a link is a hash of: its two ends, in one order whichever of
    them is named first."""
    (node_a, at_a), (node_b, at_b) = sorted(zip(pair, (interface_a, interface_b), strict=True))
    return f"link:{node_a}:{at_a}:{node_b}:{at_b}"


def lan_identity(segment_key: str) -> str:
    """What the tunnel number of an emulated LAN is a hash of."""
    return f"lan:{segment_key}"


def distinct_vnis(identities: Collection[str]) -> dict[str, int]:
    """A VXLAN number for each identity, no two alike.

    A number is a hash of its identity. 24 bits are few: among the 12,000 links that a session of
    176 satellites can bring up, some four pairs hash alike. Two such links that met on one server
    could not both have a tunnel, and one of them stayed down. So a hash that is taken is hashed
    again, with the number of the attempt, until it is free. Identities are taken in sorted order:
    every process that reads the same session gets the same numbers, and nothing is stored.

    Rejected alternative: the place of a link in an ordered list. One more satellite would then
    give almost every link another number.
    """
    if len(identities) > VNI_MAX:
        raise ValueError(f"{len(identities)} tunnels need more numbers than VXLAN has ({VNI_MAX})")
    numbers: dict[str, int] = {}
    taken: set[int] = set()
    for identity in sorted(identities):
        for attempt in count():
            digest = hashlib.sha256(f"{attempt}:{identity}".encode()).digest()
            number = int.from_bytes(digest) % VNI_MAX + VNI_MIN
            if number not in taken:
                break
        taken.add(number)
        numbers[identity] = number
    return numbers
