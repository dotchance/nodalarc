# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Link records as the Scheduler holds them once a link is in the kernel."""

from __future__ import annotations

from scheduler.desired_state import ActiveLinkInfo
from scheduler.hearing import SENDING_ALWAYS, LinkHearing


def in_kernel(info: ActiveLinkInfo, *, carrier: tuple[bool, bool] = (True, True)) -> ActiveLinkInfo:
    """``info`` as an actual link both of whose ends have been sending for a long time."""
    info.hearing = LinkHearing(sent=(SENDING_ALWAYS, SENDING_ALWAYS), carrier=carrier)
    return info


def stopped(info: ActiveLinkInfo, *, at: float, ends: tuple[int, ...] = (0, 1)) -> ActiveLinkInfo:
    """``info`` with the named ends (0 and 1, in pair order) no longer sending since ``at``."""
    assert info.hearing is not None
    for end in ends:
        info.hearing.note(end, sending=False, at=at)
    return info
