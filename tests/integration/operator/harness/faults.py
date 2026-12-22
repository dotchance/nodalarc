# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Faults, made the way the world makes them: outside NodalArc's API.

A resilience test breaks one thing on purpose and from then on acts only as the operator. This
module is the only place the tests reach around VS-API. It breaks things. It never reads state
for an assertion and it never repairs.
"""

from __future__ import annotations

import os
import shlex
import subprocess

from nodalarc.runtime_naming import terminal_host_name
from nodalarc.workload_target import NODE_ID_LABEL

KUBECTL = os.environ.get("KUBECTL", "sudo KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl")
NAMESPACE = os.environ.get("NAMESPACE", "nodalarc")


def _kubectl(*arguments: str) -> str:
    done = subprocess.run(
        [*shlex.split(KUBECTL), *arguments], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, f"kubectl {' '.join(arguments)} failed: {done.stderr.strip()}"
    return done.stdout.strip()


def session_servers() -> dict[str, list[str]]:
    """The nodes of the running session on each server, to choose what to break."""
    rows = _kubectl(
        "get", "pods", "-n", NAMESPACE, "-l", NODE_ID_LABEL,
        "-o", "jsonpath={range .items[*]}{.spec.nodeName} {.metadata.name}{\"\\n\"}{end}",
    )  # fmt: skip
    servers: dict[str, list[str]] = {}
    for row in rows.splitlines():
        server, node_id = row.split()
        servers.setdefault(server, []).append(node_id)
    return servers


def message_bus_server() -> str:
    """The server NATS keeps its store on. Taking it out breaks more than the session's nodes."""
    return _kubectl(
        "get", "pods", "-n", NAMESPACE, "-l", "app=nodalarc-nats",
        "-o", "jsonpath={.items[0].spec.nodeName}",
    )  # fmt: skip


def kill_node(node_id: str) -> None:
    """End one node of the running session, as an eviction or a crashed sandbox does."""
    _kubectl(
        "delete", "pods", "-n", NAMESPACE, "-l", f"{NODE_ID_LABEL}={node_id}", "--wait=false"
    )  # fmt: skip


_OUT_OF_SERVICE = "nodalarc.io/test-out-of-service"


def take_server_out(server: str) -> None:
    """Take a server away from NodalArc while it keeps running, as a lost network does: no Node
    Agent runs there, and its session nodes are evicted. Other software on it is left alone."""
    _kubectl("taint", "nodes", server, f"{_OUT_OF_SERVICE}=:NoSchedule", "--overwrite")
    on_server = ("--field-selector", f"spec.nodeName={server}", "--wait=false")
    _kubectl("delete", "pods", "-n", NAMESPACE, "-l", "app=nodalarc-node-agent", *on_server)
    _kubectl("delete", "pods", "-n", NAMESPACE, "-l", NODE_ID_LABEL, *on_server)


def give_server_back(server: str) -> None:
    """End ``take_server_out``. Kubernetes starts the Node Agent there again."""
    _kubectl("taint", "nodes", server, f"{_OUT_OF_SERVICE}:NoSchedule-")


def cut_ground_terminal(ground: str, interface: str) -> str:
    """Take down the server-side interface behind one ground terminal of the running session.

    NodalArc did not command it, so the kernel no longer matches what the Scheduler holds as
    actual. Returns the interface that was taken down.
    """
    host_interface = terminal_host_name(ground, interface)
    server = _kubectl(
        "get", "pods", "-n", NAMESPACE, "-l", f"{NODE_ID_LABEL}={ground}",
        "-o", "jsonpath={.items[0].spec.nodeName}",
    )  # fmt: skip
    node_agent = _kubectl(
        "get", "pods", "-n", NAMESPACE, "-l", "app=nodalarc-node-agent",
        "--field-selector", f"spec.nodeName={server}", "-o", "jsonpath={.items[0].metadata.name}",
    )  # fmt: skip
    # The Node Agent image carries no `ip`; its own netlink library takes the interface down.
    _kubectl(
        "exec", "-n", NAMESPACE, node_agent, "-c", "node-agent", "--", "python3", "-c",
        "import sys; from pyroute2 import IPRoute; ipr = IPRoute(); "
        "ipr.link('set', index=ipr.link_lookup(ifname=sys.argv[1])[0], state='down')",
        host_interface,
    )  # fmt: skip
    return host_interface
