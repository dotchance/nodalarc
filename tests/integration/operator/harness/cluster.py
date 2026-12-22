# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What a server's kernel holds of NodalArc, for the one fact the product does not show.

NodalArc shows the links a session has. A server whose session nodes moved away has none, so
nothing in the product tells whether the devices of its old links are gone.
"""

from __future__ import annotations

import json

from .faults import NAMESPACE, _kubectl


def nodalarc_devices_on(server: str) -> list[str] | None:
    """NodalArc's network devices on one server; None while no Node Agent runs there to ask."""
    node_agent = _kubectl(
        "get", "pods", "-n", NAMESPACE, "-l", "app=nodalarc-node-agent",
        "--field-selector", f"spec.nodeName={server},status.phase=Running",
        "-o", "jsonpath={.items[*].metadata.name}",
    )  # fmt: skip
    if not node_agent:
        return None
    found = _kubectl(
        "exec", "-n", NAMESPACE, node_agent.split()[0], "-c", "node-agent", "--", "python3", "-c",
        "import json; from node_agent.reconcile import get_actual_nodalarc_interfaces as found; "
        "print(json.dumps(sorted(found())))",
    )  # fmt: skip
    return json.loads(found.splitlines()[-1])
