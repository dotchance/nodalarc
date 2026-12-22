# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Which servers may be given session pods."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import kubernetes.client
from nodalarc.session_nodes import available_session_nodes


def _node_agent(server: str, *, ready: bool = True, leaving: bool = False):
    return kubernetes.client.V1Pod(
        metadata=kubernetes.client.V1ObjectMeta(
            name=f"node-agent-{server}",
            deletion_timestamp=datetime(2026, 1, 1, tzinfo=UTC) if leaving else None,
        ),
        spec=kubernetes.client.V1PodSpec(node_name=server, containers=[]),
        status=kubernetes.client.V1PodStatus(
            conditions=[
                kubernetes.client.V1PodCondition(type="Ready", status="True" if ready else "False")
            ]
        ),
    )


def test_a_server_whose_node_agent_is_shutting_down_gets_no_session_pod() -> None:
    """A pod shutting down still reports Ready. The Operator put 31 routers back on a server that
    was leaving, and nothing there could wire them."""
    pods = [
        _node_agent("node01"),
        _node_agent("node02", ready=False),
        _node_agent("node03", leaving=True),
    ]
    api = SimpleNamespace(
        list_namespaced_pod=lambda namespace, label_selector: SimpleNamespace(items=pods)
    )
    assert available_session_nodes(api, "nodalarc") == ["node01"]
