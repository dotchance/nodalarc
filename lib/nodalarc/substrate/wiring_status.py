# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Typed wiring status contract for Node Agent readiness."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator

from nodalarc.substrate.manifest_contract import REQUIRED_WIRING_PHASES, WiringManifest

PhaseState = Literal["pending_pid", "wiring", "ready", "failed", "dirty_kernel"]
RowState = Literal["ready", "wiring"]

# The pod annotation that carries a session pod's wiring proof. The Node Agent
# that wired the pod writes it; the Operator and the Scheduler read it from the
# pod.
WIRING_STATUS_ANNOTATION = "nodalarc.io/wiring-status"

# The pod's own release gate reads the same proof from a file the Node Agent
# writes into the pod's ``wiring-status`` emptyDir volume, straight after the
# annotation. The kubelet has no part in that delivery. A downwardAPI
# projection of the annotation was measured to lag its update by 65 to 86 s
# for about one pod in two hundred: the kubelet refreshed the file only on its
# periodic pod sync.
WIRING_STATUS_VOLUME = "wiring-status"
WIRING_STATUS_FILE = "status.json"


def wiring_status_host_path(kubelet_pods_dir: str, pod_uid: str) -> str:
    """Where a pod's wiring-status emptyDir lives on its host.

    The kubelet creates the directory while setting up the pod's volumes,
    before it creates the pod sandbox, so it exists whenever the pod's
    network namespace does.
    """
    return f"{kubelet_pods_dir}/{pod_uid}/volumes/kubernetes.io~empty-dir/{WIRING_STATUS_VOLUME}"


# The phase clause of the workload release gate, rendered from the same closed
# vocabulary ``ready_for`` applies and shaped like ``WiringPhaseResult``: the
# phases are a list of records carrying only phase, status and error_message,
# exactly the required names, each once, each ready. What the model refuses,
# the clause refuses. The Operator embeds it in the init container's jq
# predicate.
_PHASE_RECORD_JQ = (
    '(type == "object")'
    ' and ((keys - ["error_message", "phase", "status"]) == [])'
    ' and ((.phase | type) == "string")'
    ' and (.status == "ready")'
    ' and ((has("error_message") | not) or ((.error_message | type) == "string"))'
)
READY_PHASE_JQ_CLAUSE = (
    '((.phases | type) == "array")'
    f" and ((.phases | length) == {len(REQUIRED_WIRING_PHASES)})"
    f" and all(.phases[]; {_PHASE_RECORD_JQ})"
    f" and (([.phases[].phase] | sort) == {json.dumps(sorted(REQUIRED_WIRING_PHASES))})"
)


class WiringPhaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phase: str
    status: PhaseState
    error_message: str = ""

    @field_validator("phase")
    @classmethod
    def _known_phase(cls, value: str) -> str:
        if value not in REQUIRED_WIRING_PHASES:
            raise ValueError(f"unknown wiring phase: {value}")
        return value


class NodeWiringStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    session_id: str
    # The raw deployment-run identity, matching the pod label the Operator
    # stamps (and re-stamps on same-CR updates). Release gates compare it
    # verbatim against their own label, so a row written under a previous
    # run can never release a workload in the current one.
    session_run_id: str
    wiring_generation: str
    # The exact pod incarnation this proof was written for. pod_uid is the
    # Kubernetes pod UID; sandbox_id is the CRI sandbox; netns_id is the
    # nsfs inode of the network namespace the Node Agent actually wired.
    # A workload release gate must match its own pod UID and netns inode
    # against these, so a row from a replaced pod or a recreated sandbox
    # can never release a workload it did not wire.
    pod_uid: str
    sandbox_id: str
    netns_id: str
    # The Node Agent pass that wired the pod. One pass wires every pod of its
    # server from nothing, so a pod that was never replaced still loses its
    # links when another pod on its server is. The sandbox alone cannot say so.
    wiring_pass: str
    status: PhaseState
    phases: list[WiringPhaseResult]
    dirty_kernel: bool = False

    @field_validator(
        "node_id",
        "session_id",
        "session_run_id",
        "wiring_generation",
        "pod_uid",
        "sandbox_id",
        "netns_id",
        "wiring_pass",
    )
    @classmethod
    def _nonempty(cls, value: str) -> str:
        if not value:
            raise ValueError("wiring status identity fields must be non-empty")
        return value

    @field_validator("phases")
    @classmethod
    def _unique_phases(cls, value: list[WiringPhaseResult]) -> list[WiringPhaseResult]:
        names = [phase.phase for phase in value]
        if len(names) != len(set(names)):
            repeated = sorted({name for name in names if names.count(name) > 1})
            raise ValueError(f"wiring status phases repeated: {', '.join(repeated)}")
        return value

    @property
    def wired_sandbox(self) -> str:
        """The pod's sandbox as one wiring pass left it. It changes when the pod is replaced
        and when its server is wired again, and in both cases the links its interfaces carried
        are gone."""
        return f"{self.sandbox_id}/{self.wiring_pass}"

    def ready_for(self, manifest: WiringManifest) -> bool:
        """The one readiness rule: this row proves every phase the manifest requires.

        Session and generation must match, the row must be ready and clean,
        and the row's phases must be exactly the manifest's required phases,
        every one ready. Unknown and repeated phase names never reach here;
        they fail validation.
        """
        if self.session_id != manifest.session_id:
            return False
        if self.wiring_generation != manifest.wiring_generation:
            return False
        if self.status != "ready" or self.dirty_kernel:
            return False
        if {phase.phase for phase in self.phases} != set(manifest.required_phases):
            return False
        return all(phase.status == "ready" for phase in self.phases)


def wiring_row(
    node_id: str,
    manifest: WiringManifest,
    *,
    pod_uid: str,
    sandbox_id: str,
    netns_id: str,
    wiring_pass: str,
    state: RowState,
) -> NodeWiringStatus:
    """A complete row for one node in one of its two whole states.

    ``ready``: every required phase proved, published after wiring succeeds.
    ``wiring``: every required phase pending, published before a destructive
    host rebuild so any earlier ready proof is invalidated, the Scheduler
    fails closed and the Operator returns the session to Wiring until every
    phase and the status write succeed again.
    """
    if state not in ("ready", "wiring"):
        raise ValueError(f"wiring_row state must be ready or wiring, got {state!r}")
    phase_state: PhaseState = "ready" if state == "ready" else "pending_pid"
    return NodeWiringStatus(
        node_id=node_id,
        session_id=manifest.session_id,
        session_run_id=manifest.session_run_id,
        wiring_generation=manifest.wiring_generation,
        pod_uid=pod_uid,
        sandbox_id=sandbox_id,
        netns_id=netns_id,
        wiring_pass=wiring_pass,
        status=state,
        phases=[
            WiringPhaseResult(phase=phase, status=phase_state) for phase in REQUIRED_WIRING_PHASES
        ],
        dirty_kernel=False,
    )


def failed_status(
    node_id: str,
    manifest: WiringManifest,
    *,
    pod_uid: str,
    sandbox_id: str,
    netns_id: str,
    wiring_pass: str,
    phase: str,
    error_message: str,
    dirty_kernel: bool = False,
) -> NodeWiringStatus:
    phases = []
    if phase not in REQUIRED_WIRING_PHASES:
        raise ValueError(f"unknown wiring failure phase: {phase}")
    failed_index = REQUIRED_WIRING_PHASES.index(phase)
    for required in REQUIRED_WIRING_PHASES:
        phase_index = REQUIRED_WIRING_PHASES.index(required)
        if required == phase:
            phase_status: PhaseState = "dirty_kernel" if dirty_kernel else "failed"
        elif phase_index < failed_index:
            phase_status = "ready"
        else:
            phase_status = "pending_pid"
        phases.append(
            WiringPhaseResult(
                phase=required,
                status=phase_status,
                error_message=error_message if required == phase else "",
            )
        )
    return NodeWiringStatus(
        node_id=node_id,
        session_id=manifest.session_id,
        session_run_id=manifest.session_run_id,
        wiring_generation=manifest.wiring_generation,
        pod_uid=pod_uid,
        sandbox_id=sandbox_id,
        netns_id=netns_id,
        wiring_pass=wiring_pass,
        status="dirty_kernel" if dirty_kernel else "failed",
        phases=phases,
        dirty_kernel=dirty_kernel,
    )


def encode_status(status: NodeWiringStatus) -> str:
    return status.model_dump_json()


def decode_status(value: str) -> NodeWiringStatus:
    return NodeWiringStatus.model_validate(json.loads(value))


def failed_status_summary(
    statuses: Mapping[str, NodeWiringStatus],
    *,
    node_ids: Iterable[str] | None = None,
    limit: int = 10,
) -> str:
    """Summarize failed or dirty wiring status with the first concrete cause."""
    candidates = set(node_ids) if node_ids is not None else set(statuses)
    failed = sorted(
        node_id
        for node_id in candidates
        if (status := statuses.get(node_id)) is not None
        and (status.status in {"failed", "dirty_kernel"} or status.dirty_kernel)
    )
    if not failed:
        return ""

    displayed = ", ".join(failed[:limit])
    if len(failed) > limit:
        displayed += f" ... and {len(failed) - limit} more"

    first = failed[0]
    detail = ""
    for phase in statuses[first].phases:
        if phase.status in {"failed", "dirty_kernel"} or phase.error_message:
            reason = phase.error_message or phase.status
            detail = f"; first failure: {first} {phase.phase}: {reason}"
            break

    return f"wiring failed for nodes: {displayed}{detail}"


def pod_wiring_status(pod: Any) -> NodeWiringStatus | None:
    """The wiring proof one pod carries, or None when none has been written.

    A malformed proof raises: an unreadable proof is never read as absent.
    """
    metadata = getattr(pod, "metadata", None)
    annotations = dict(getattr(metadata, "annotations", None) or {})
    value = annotations.get(WIRING_STATUS_ANNOTATION)
    if not value:
        return None
    return decode_status(value)


def pod_wiring_statuses(pods: Iterable[Any], *, node_id_label: str) -> dict[str, NodeWiringStatus]:
    """Every wiring proof the given pods carry, keyed by the pod's node-id label.

    A proof naming another node than the pod that carries it, or two pods
    claiming one node, is refused.
    """
    statuses: dict[str, NodeWiringStatus] = {}
    for pod in pods:
        status = pod_wiring_status(pod)
        if status is None:
            continue
        labels = dict(getattr(getattr(pod, "metadata", None), "labels", None) or {})
        node_id = str(labels.get(node_id_label) or "")
        if status.node_id != node_id:
            raise ValueError(
                f"pod labelled {node_id!r} carries a wiring proof for {status.node_id!r}"
            )
        if node_id in statuses:
            raise ValueError(f"more than one pod carries a wiring proof for {node_id!r}")
        statuses[node_id] = status
    return statuses
