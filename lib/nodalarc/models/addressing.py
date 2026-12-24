# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What OME needs of each candidate pair: its rule, its terminal pools and its ends."""

from __future__ import annotations

from typing import Literal, NamedTuple

# How the planes of two satellites relate; it never leaves OME.
IslPlaneRelation = Literal["intra_plane_isl", "cross_plane_isl"]


class AssignedSpaceEnd(NamedTuple):
    """One end of a candidate pair between two space nodes whose terminals OME assigns per
    pass: the node's terminal pool the pair draws on, and what the allocator and the space
    physics need of that end."""

    # The pool's name at the node, and the node's terminal indices in it.
    pool: str
    terminal_indices: tuple[int, ...]
    # The terminal the pair takes whenever it is free, or None.
    home_terminal: int | None
    # The limits of the home terminal, or of the pool's one mount.
    terminal_type: str
    max_range_km: float
    max_tracking_rate_deg_s: float
    field_of_regard_deg: float
    # The node's tenant and the body it orbits: a pair no node states scheduling for is
    # attributed to its first node's.
    tenant_id: str
    central_body: str


class AssignedPairPools(NamedTuple):
    """The link rule of a candidate pair on assigned terminals and the terminal pool the pair
    draws on at each node, in node-pair order."""

    rule_id: str
    pool_a: str
    pool_b: str


class AssignedSpacePair(NamedTuple):
    """One candidate pair between two space nodes whose terminals OME assigns per pass, in
    node-pair order."""

    pair: tuple[str, str]
    rule_id: str
    link_type: IslPlaneRelation
    end_a: AssignedSpaceEnd
    end_b: AssignedSpaceEnd
