# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The addresses NodalArc gives a session, one block per body.

Everything on a body or in orbit around it takes its addresses from that body's block: loopbacks
from the first part, Ethernet segments from the rest. One route then covers a whole body for every
router elsewhere. Rejected alternative: one pool for the session in node order, which puts the
addresses of one body between those of another, so that no prefix covers either.
"""

from __future__ import annotations

import ipaddress
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from itertools import islice

from nodalarc.model_validation import AddressFamily

type IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_SPACE: dict[AddressFamily, IpNetwork] = {
    "ipv4": ipaddress.ip_network("10.0.0.0/8"),
    "ipv6": ipaddress.ip_network("fd00:da7a::/32"),
}
_BLOCK_PREFIX: dict[AddressFamily, int] = {"ipv4": 12, "ipv6": 40}
SEGMENT_PREFIX: dict[AddressFamily, int] = {"ipv4": 24, "ipv6": 64}
DEFAULT_ROUTE: dict[AddressFamily, str] = {"ipv4": "0.0.0.0/0", "ipv6": "::/0"}
# IPv4 loopbacks take the first /16 of a block. An IPv6 loopback exists only where the session
# states a range for it, so an IPv6 block holds segments only.
_LOOPBACK_PREFIX = 16


def address_blocks_by_body(bodies: Iterable[str]) -> dict[str, dict[AddressFamily, IpNetwork]]:
    """Each body's block in each address family. Bodies take their blocks in name order."""
    names = sorted(set(bodies))
    by_family = {
        family: list(islice(space.subnets(new_prefix=_BLOCK_PREFIX[family]), len(names)))
        for family, space in _SPACE.items()
    }
    for family, blocks in by_family.items():
        if len(blocks) < len(names):
            raise ValueError(
                f"{_SPACE[family]} holds {len(blocks)} address blocks, and the session has "
                f"{len(names)} bodies"
            )
    return {
        name: {family: blocks[at] for family, blocks in by_family.items()}
        for at, name in enumerate(names)
    }


def loopback_range(block: IpNetwork) -> IpNetwork:
    """The part of a body's IPv4 block that loopbacks come from."""
    return next(iter(block.subnets(new_prefix=_LOOPBACK_PREFIX)))


def segment_subnets(block: IpNetwork, family: AddressFamily) -> Iterator[IpNetwork]:
    """The Ethernet segment subnets of a body's block, in order."""
    first = loopback_range(block) if family == "ipv4" else None
    for subnet in block.subnets(new_prefix=SEGMENT_PREFIX[family]):
        if first is None or not subnet.subnet_of(first):
            yield subnet


class _Ranges:
    """Address ranges, merged and sorted, that answer whether any of them meets a network."""

    def __init__(self, networks: Iterable[IpNetwork]) -> None:
        self._starts: list[int] = []
        self._ends: list[int] = []
        for start, end in sorted(
            (int(network.network_address), int(network.broadcast_address)) for network in networks
        ):
            if self._ends and start <= self._ends[-1] + 1:
                self._ends[-1] = max(self._ends[-1], end)
            else:
                self._starts.append(start)
                self._ends.append(end)

    def meets(self, network: IpNetwork) -> bool:
        at = bisect_right(self._starts, int(network.broadcast_address)) - 1
        return at >= 0 and self._ends[at] >= int(network.network_address)


def shortest_cover(
    own: Iterable[IpNetwork], others: Iterable[IpNetwork], blocks: Iterable[IpNetwork]
) -> tuple[IpNetwork, ...]:
    """The fewest networks inside ``blocks`` that hold every network of ``own`` and nothing of
    ``others``. A block that holds only ``own`` is announced whole; one that others share is split
    until each part belongs to one side."""
    own_ranges, other_ranges = _Ranges(own), _Ranges(others)
    widest: list[IpNetwork] = []
    for block in sorted(set(blocks), key=lambda item: (item.prefixlen, int(item.network_address))):
        if not any(block.subnet_of(kept) for kept in widest):
            widest.append(block)
    cover: list[IpNetwork] = []

    def visit(network: IpNetwork) -> None:
        if not own_ranges.meets(network):
            return
        if not other_ranges.meets(network) or network.prefixlen == network.max_prefixlen:
            cover.append(network)
            return
        for half in network.subnets():
            visit(half)

    for block in sorted(widest, key=lambda item: int(item.network_address)):
        visit(block)
    return tuple(cover)
