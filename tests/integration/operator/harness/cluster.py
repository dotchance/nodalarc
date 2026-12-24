# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What a server's kernel holds of NodalArc, for the facts the product does not show.

NodalArc shows the links a session has. A server whose session nodes moved away has none, so
nothing in the product tells whether the devices of its old links are gone. NodalArc shows what an
interface is, and not to the millisecond when the kernel changed it.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import NamedTuple

from nodalarc.workload_target import NODE_ID_LABEL

from .faults import KUBECTL, NAMESPACE, _kubectl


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


class InterfaceChange(NamedTuple):
    """An interface after one change: when the kernel said so, whether its owner has it on, and
    whether it has carrier."""

    at: float
    on: bool
    carrier: bool


# Runs in a Node Agent, which sees every process of its server. It enters the pod's network
# namespace and prints each link event the kernel sends there. It ends by itself.
_WATCH_INTERFACE = """
import json, os, signal, sys, time
from pyroute2 import IPRoute
from pyroute2.netlink.rtnl.ifinfmsg import IFF_LOWER_UP, IFF_UP

pod, interface, seconds = sys.argv[1].replace("-", "_"), sys.argv[2], int(sys.argv[3])
signal.alarm(seconds)
def runs_in_the_pod(pid):
    try:
        return pod in open(f"/proc/{pid}/cgroup").read().replace("-", "_")
    except OSError:
        return False
pid = next(pid for pid in filter(str.isdigit, os.listdir("/proc")) if runs_in_the_pod(pid))
os.setns(os.open(f"/proc/{pid}/ns/net", os.O_RDONLY), os.CLONE_NEWNET)
with IPRoute() as kernel:
    kernel.bind()
    print("watching", flush=True)
    while True:
        for event in kernel.get():
            if event["event"] == "RTM_NEWLINK" and event.get_attr("IFLA_IFNAME") == interface:
                on, carrier = (bool(event["flags"] & flag) for flag in (IFF_UP, IFF_LOWER_UP))
                print(json.dumps([time.time(), on, carrier]), flush=True)
"""


@contextmanager
def interface_changes(
    node_id: str, interface: str, *, seconds: int = 90
) -> Iterator[list[InterfaceChange]]:
    """Every change of a node's interface while the block runs, from the link events of the kernel
    it runs on. The list grows as they come."""
    pod_uid, server = _kubectl(
        "get", "pods", "-n", NAMESPACE, "-l", f"{NODE_ID_LABEL}={node_id}",
        "-o", "jsonpath={.items[0].metadata.uid} {.items[0].spec.nodeName}",
    ).split()  # fmt: skip
    node_agent = _kubectl(
        "get", "pods", "-n", NAMESPACE, "-l", "app=nodalarc-node-agent",
        "--field-selector", f"spec.nodeName={server}", "-o", "jsonpath={.items[0].metadata.name}",
    )  # fmt: skip
    watcher = subprocess.Popen(
        [
            *shlex.split(KUBECTL), "exec", "-n", NAMESPACE, node_agent, "-c", "node-agent", "--",
            "python3", "-c", _WATCH_INTERFACE, pod_uid, interface, str(seconds),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )  # fmt: skip
    assert watcher.stdout is not None
    changes: list[InterfaceChange] = []
    try:
        assert watcher.stdout.readline().strip() == "watching", (
            f"nothing watches {node_id} {interface}"
        )
        reader = threading.Thread(
            target=lambda: changes.extend(
                InterfaceChange(*json.loads(line)) for line in watcher.stdout
            ),
            daemon=True,
        )
        reader.start()
        yield changes
    finally:
        # Terminated, not killed: kubectl may run under sudo, which hands only the first on to it.
        watcher.terminate()
        watcher.wait()
