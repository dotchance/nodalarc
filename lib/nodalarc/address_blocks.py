# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The addresses NodalArc gives a session: a block per body, and in it a block per network.

Everything on a body or in orbit around it takes its addresses from that body's block, so one route
covers a whole body for every router elsewhere. A network is one routing domain, and each network on
a body has a part of the body's block to itself, so one route covers a network for its neighbors.
Loopbacks come from the first sixteenth of a network's block, Ethernet segments from the rest.
Rejected alternative: one pool for the session in node order, which puts the addresses of one body
or network between those of another, so that no prefix covers either.
"""

from __future__ import annotations

import ipaddress
from bisect import bisect_right
from collections.abc import Collection, Iterable, Iterator, Mapping
from itertools import islice

from nodalarc.model_validation import AddressFamily

type IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
# A body and one routing domain on it. None stands for the nodes that no routing domain reaches.
type BlockKey = tuple[str, str | None]

_SPACE: dict[AddressFamily, IpNetwork] = {
    "ipv4": ipaddress.ip_network("10.0.0.0/8"),
    "ipv6": ipaddress.ip_network("fd00:da7a::/32"),
}
_BLOCK_PREFIX: dict[AddressFamily, int] = {"ipv4": 12, "ipv6": 40}
SEGMENT_PREFIX: dict[AddressFamily, int] = {"ipv4": 24, "ipv6": 64}
DEFAULT_ROUTE: dict[AddressFamily, str] = {"ipv4": "0.0.0.0/0", "ipv6": "::/0"}
# IPv4 loopbacks take the first sixteenth of a block. An IPv6 loopback exists only where the
# session states a range for it, so an IPv6 block holds segments only.
_LOOPBACK_SHARE_BITS = 4


def address_blocks(
    networks_by_body: Mapping[str, Collection[str | None]],
) -> dict[BlockKey, dict[AddressFamily, IpNetwork]]:
    """The block of each network on each body, in each address family.

    Bodies take their blocks in name order. A body's block is cut into equal parts, as few as hold
    its networks (1, 2, 4 and so on), and its networks take them in name order. A network alone on
    its body has the body's whole block.
    """
    names = sorted(networks_by_body)
    blocks: dict[BlockKey, dict[AddressFamily, IpNetwork]] = {}
    for family, space in _SPACE.items():
        of_bodies = list(islice(space.subnets(new_prefix=_BLOCK_PREFIX[family]), len(names)))
        if len(of_bodies) < len(names):
            raise ValueError(
                f"{space} holds {len(of_bodies)} address blocks, and the session has "
                f"{len(names)} bodies"
            )
        for body, of_body in zip(names, of_bodies, strict=True):
            networks = sorted(set(networks_by_body[body]), key=lambda name: name or "")
            parts = of_body.subnets(prefixlen_diff=(len(networks) - 1).bit_length())
            for network, part in zip(networks, parts, strict=False):
                blocks.setdefault((body, network), {})[family] = part
    return blocks


def loopback_range(block: IpNetwork) -> IpNetwork:
    """The part of a network's IPv4 block that loopbacks come from."""
    return next(iter(block.subnets(prefixlen_diff=_LOOPBACK_SHARE_BITS)))


def segment_subnets(block: IpNetwork, family: AddressFamily) -> Iterator[IpNetwork]:
    """The Ethernet segment subnets of a network's block, in order."""
    loopbacks = loopback_range(block) if family == "ipv4" else None
    for subnet in block.subnets(new_prefix=SEGMENT_PREFIX[family]):
        if loopbacks is None or not subnet.overlaps(loopbacks):
            yield subnet


def holds(block: IpNetwork, network: IpNetwork) -> bool:
    """Whether a block holds the whole of a network. One of the other address family is outside."""
    if isinstance(block, ipaddress.IPv4Network):
        return isinstance(network, ipaddress.IPv4Network) and network.subnet_of(block)
    return isinstance(network, ipaddress.IPv6Network) and network.subnet_of(block)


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
