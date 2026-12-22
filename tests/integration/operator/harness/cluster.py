# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What the cluster says, for the two facts the product does not show.

NodalArc shows the links a session has. A server whose session nodes moved away has none, so
nothing in the product tells whether the devices of its old links are gone. VS-API shows that a
session became ready and not that the Operator has since found it broken, so a test that breaks a
session reads the Operator's verdict here.
"""

from __future__ import annotations

import json

from nodalarc.cr_runtime_config import CR_GROUP, CR_NAME, CR_PLURAL

from .faults import NAMESPACE, _kubectl


def session_phase() -> str:
    """The Operator's verdict on the running session: Ready, or the step it is working on."""
    return _kubectl(
        "get", f"{CR_PLURAL}.{CR_GROUP}", CR_NAME, "-n", NAMESPACE, "-o", "jsonpath={.status.phase}"
    )  # fmt: skip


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
