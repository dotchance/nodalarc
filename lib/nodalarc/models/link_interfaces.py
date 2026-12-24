# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What each router does with its own link interfaces, as its kernel holds it."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class LinkInterfaceState(BaseModel):
    """One link interface: whether its router has it on, and since when. ``since`` is when the
    Node Agent saw it change, or when it first read it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    admin_up: bool
    since: datetime


class NodeLinkInterfaces(BaseModel):
    """The admin state of every link interface of one node.

    The router in the pod sets it, from its configuration and from its user's commands
    (``shutdown``, ``no shutdown``). NodalArc only reads it. The Node Agent that hosts the pod
    publishes a new record at every change, and each record replaces the one before.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    wiring_generation: str
    node_id: str
    # The server whose Node Agent read the kernel.
    hostname: str
    interfaces: dict[str, LinkInterfaceState]


class LinkEnd(BaseModel):
    """One end of a link, as the kernel has it now. The end is up when both are true.

    ``interface_on`` is whether the end's router has the interface on; None until the router's Node
    Agent has reported it. ``has_carrier`` is whether NodalArc gives the interface carrier, which it
    does while the end hears the far end; None while the link is not in the kernel."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    interface_on: bool | None = None
    has_carrier: bool | None = None

    @property
    def up(self) -> bool:
        return self.interface_on is True and self.has_carrier is True
