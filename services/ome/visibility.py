# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The ground visibility record the allocator ranks. Per-direction geometry and terminal
constraints live in ``ome.direction_checks``."""

from __future__ import annotations

from typing import NamedTuple

from nodalarc.models.link_decisions import (
    GroundVisibilityRejectingEndpoint,
    GroundVisibilityRejectReason,
)


class GroundVisibility(NamedTuple):
    """Ground station to satellite visibility details.

    ``reject_reason`` carries the specific reason a non-visible pair
    failed (``los_blocked``, ``elevation_below_min``, etc.). For a
    visible pair it is ``"ok"``. ``rejecting_endpoint`` identifies the
    endpoint whose terminal-bound constraint rejected the pair. It is
    ``"none"`` for visible pairs and for non-terminal rejections such
    as LOS and elevation mask failures.

    ``remaining_visible_s`` is populated only for policies that
    explicitly require future dwell prediction. ``None`` here means
    "not applicable for this policy"; for ``longest-remaining-pass``
    the producer must populate a non-None value or downstream
    scoring fails loudly.
    """

    sat_id: str
    visible: bool
    elevation_deg: float
    range_km: float
    remaining_visible_s: float | None
    reject_reason: GroundVisibilityRejectReason
    rejecting_endpoint: GroundVisibilityRejectingEndpoint = "none"
    azimuth_deg: float | None = None
    sat_off_nadir_deg: float | None = None
