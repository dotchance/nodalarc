# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Session deployer — renders configs, creates pods and ConfigMaps.

Replicates na_deploy.py Steps 3-5 using the K8s Python client.
Called by kopf handlers in handlers.py.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Any

import kubernetes
from nodalarc.catalog_upload import CatalogUploadSelection
from nodalarc.content_identity import canonical_json_bytes
from nodalarc.cr_runtime_config import ConstellationSpecSpec, load_cr_runtime_config
from nodalarc.kube_watch import list_then_watch, object_uid
from nodalarc.models.resolved_session import ResolvedNode, ResolvedSession
from nodalarc.nats_channels import sanitize_session_id, session_purge_filters
from nodalarc.platform_config import (
    compute_pod_placement,
    get_platform_config,
)
from nodalarc.runtime_config import (
    RUNTIME_DEPLOYMENT_CONTEXT_FILENAME,
    SESSION_YAML_FILENAME,
    ResolvedRuntimeConfig,
    RuntimeConfigProof,
    RuntimeDeploymentContext,
)
from nodalarc.runtime_naming import duplicate_link_macs
from nodalarc.runtime_service_config import (
    CATALOG_UPLOAD_SELECTION_FILENAME,
    SESSION_RUN_ID_FILENAME,
)
from nodalarc.session_identity import require_resolved_session_run_id
from nodalarc.session_nodes import available_session_nodes
from nodalarc.session_validator import validate_session_readiness
from nodalarc.substrate.manifest_contract import POD_OWNER_UID_LABEL, WIRING_MANIFEST_CONFIGMAP
from nodalarc.substrate.queue_budget import (
    QueueMemoryRefused,
    check_queue_budget,
    long_delay_queue_demand,
)
from nodalarc.substrate.routing_requirements import (
    address_family_sysctls,
    routing_kernel_requirements,
)

from nodalarc_operator.session_pods import (
    PodClass,
    SessionPodIdentity,
    SessionPodView,
    SessionWiring,
    canonical_node_id,
    delete_conflicting_pod,
)
from nodalarc_operator.workloads.materializer import (
    build_session_pod,
    session_pod_tolerations,
)
from nodalarc_operator.workloads.preparation import (
    WorkloadPreparationError,
    prepare_session_workloads,
)

log = logging.getLogger(__name__)


# Concurrent API writes when the Operator creates a session's objects.
_API_WRITE_WORKERS = 16
# Pod-creation progress reaches the CR status once per this many pods.
_PROGRESS_EVERY_PODS = 25


class RetryableSessionDependency(RuntimeError):
    """Raised when Kubernetes has not finished deleting a prior runtime object."""


def _require_env(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        log.error("FATAL: Required environment variable %s is not set", name)
        raise RuntimeError(f"Required environment variable {name} is not set")
    return val


# Module-level K8s API clients — initialized once on first use, reused for
# all calls. Eliminates per-function load_incluster_config() + client
# instantiation that leaks TCP sockets from urllib3 connection pools.
_v1: kubernetes.client.CoreV1Api | None = None
_apps_v1: kubernetes.client.AppsV1Api | None = None


def _get_v1() -> kubernetes.client.CoreV1Api:
    global _v1
    if _v1 is None:
        kubernetes.config.load_incluster_config()
        _v1 = kubernetes.client.CoreV1Api()
    return _v1


def _get_apps_v1() -> kubernetes.client.AppsV1Api:
    global _apps_v1
    if _apps_v1 is None:
        kubernetes.config.load_incluster_config()
        _apps_v1 = kubernetes.client.AppsV1Api()
    return _apps_v1


def _operator_session_config(
    spec: Mapping[str, Any],
    active_session: ResolvedRuntimeConfig | None,
    *,
    namespace: str,
    origin: str,
    run_id: str | None = None,
) -> ResolvedRuntimeConfig:
    """Return a supplied verified result or load one through the sole boundary."""
    parsed = ConstellationSpecSpec.from_cr(spec)
    if active_session is None:
        return load_cr_runtime_config(
            spec,
            core_v1=_get_v1(),
            namespace=namespace,
            source_origin=origin,
            run_id=run_id,
        )
    if not isinstance(active_session, ResolvedRuntimeConfig):
        raise TypeError("active_session must be an ResolvedRuntimeConfig")
    if parsed.session_yaml.encode("utf-8") != active_session.root_yaml:
        raise ValueError("active_session root YAML does not match spec.sessionYaml")
    if parsed.catalog_upload != active_session.selection:
        raise ValueError("active_session upload selection does not match spec.catalogUpload")
    if run_id is not None and active_session.proof.run_id != run_id:
        raise ValueError("active_session runtime identity does not match session_run_id")
    return active_session


def _proof_hash_fields(proof: RuntimeConfigProof) -> dict[str, str | int]:
    return {
        "upload_id": proof.upload_id,
        "document_digest": proof.document_digest,
        "closure_digest": proof.closure_digest,
        "resolved_semantic_digest": proof.resolved_semantic_digest,
        "file_count": proof.file_count,
        "total_bytes": proof.total_bytes,
        "resolved_node_count": proof.resolved_node_count,
    }


def _ensure_immutable_configmap(
    v1: kubernetes.client.CoreV1Api,
    namespace: str,
    config_map: kubernetes.client.V1ConfigMap,
) -> None:
    """Create-or-verify semantics for immutable workload artifact objects.

    An immutable object is never replaced. On 409 the existing object is
    read back and must match on the complete owner-reference projection,
    immutability, and exact contents — anything else (an old CR's object,
    mutated bytes) is a deterministic workload error for this selection.
    """
    name = config_map.metadata.name
    try:
        v1.create_namespaced_config_map(namespace, config_map)
        return
    except kubernetes.client.rest.ApiException as error:
        if error.status != 409:
            raise
    existing = v1.read_namespaced_config_map(name, namespace)
    expected_ref = config_map.metadata.owner_references[0]
    expected_projection = [
        {
            "api_version": str(expected_ref.get("apiVersion") or ""),
            "kind": str(expected_ref.get("kind") or ""),
            "name": str(expected_ref.get("name") or ""),
            "uid": str(expected_ref.get("uid") or ""),
            "block_owner_deletion": bool(expected_ref.get("blockOwnerDeletion") or False),
        }
    ]
    existing_projection = [
        {
            "api_version": str(getattr(ref, "api_version", "") or ""),
            "kind": str(getattr(ref, "kind", "") or ""),
            "name": str(getattr(ref, "name", "") or ""),
            "uid": str(getattr(ref, "uid", "") or ""),
            "block_owner_deletion": bool(getattr(ref, "block_owner_deletion", False) or False),
        }
        for ref in existing.metadata.owner_references or []
    ]
    if existing_projection != expected_projection:
        raise WorkloadPreparationError(
            f"workload artifact ConfigMap {name!r} is owned by "
            f"{existing_projection!r}, not the current CR {expected_projection!r}"
        )
    if existing.immutable is not True:
        raise WorkloadPreparationError(
            f"workload artifact ConfigMap {name!r} exists but is not immutable"
        )
    if (existing.binary_data or {}) != (config_map.binary_data or {}):
        raise WorkloadPreparationError(
            f"workload artifact ConfigMap {name!r} exists with different contents"
        )
    if (existing.data or {}) != (config_map.data or {}):
        raise WorkloadPreparationError(
            f"workload artifact ConfigMap {name!r} exists with unexpected plain data"
        )


def discover_available_nodes() -> list[str]:
    """The Kubernetes nodes that accept session pods."""
    return available_session_nodes(_get_v1(), get_platform_config().kubernetes_namespace)


def _server_allocatable_memory(
    v1: kubernetes.client.CoreV1Api, servers: set[str]
) -> dict[str, int]:
    """The allocatable memory, in bytes, Kubernetes reports for each of ``servers``. A server
    that reports none is left out, and the budget check refuses it."""
    from kubernetes.utils import parse_quantity

    memory: dict[str, int] = {}
    for node in v1.list_node().items:
        name = node.metadata.name
        if name not in servers:
            continue
        allocatable = (node.status.allocatable or {}) if node.status is not None else {}
        quantity = allocatable.get("memory")
        if quantity is not None:
            memory[name] = int(parse_quantity(quantity))
    return memory


def check_long_delay_queue_capacity(
    v1: kubernetes.client.CoreV1Api,
    resolved_session: ResolvedSession,
    placement: Mapping[str, str],
) -> None:
    """The long-delay queue capacity estimate: refuse a session whose long-delay queues would
    exceed a server's budget where ``placement`` puts its pods, the placement computed before pod
    creation or the one observed before wiring (``nodalarc.substrate.queue_budget``). A session
    without long-delay links has nothing to check; local link queues are not part of the
    estimate."""
    config = get_platform_config()
    demand = long_delay_queue_demand(
        resolved_session,
        placement,
        mtu_bytes=config.veth_interface_mtu_bytes,
        bytes_per_buffer=config.queue_memory_bytes_per_buffer,
    )
    if not demand:
        return
    check_queue_budget(
        demand,
        allocatable_bytes=_server_allocatable_memory(v1, set(demand)),
        share=config.queue_memory_server_share,
    )
    for server, server_demand in demand.items():
        log.info(
            "Long-delay queue capacity estimate on %s: %d bytes over %d long-delay ends",
            server,
            server_demand.bytes,
            len(server_demand.interfaces),
        )


def _node_internal_ips(
    v1: kubernetes.client.CoreV1Api,
    required_nodes: set[str],
) -> dict[str, str]:
    """Return InternalIP for every required Kubernetes node."""
    ips: dict[str, str] = {}
    for node in v1.list_node().items:
        name = node.metadata.name
        if name not in required_nodes:
            continue
        for addr in node.status.addresses or []:
            if addr.type == "InternalIP":
                ips[name] = addr.address
                break
    missing = sorted(required_nodes - set(ips))
    if missing:
        raise ValueError("missing InternalIP for Kubernetes nodes: " + ", ".join(missing))
    return ips


def _required_substrate_pairs(
    *,
    nodes: dict[str, dict[str, Any]],
    isl_pairs: set[tuple[str, str]],
    pod_placement: dict[str, str],
    node_ips: dict[str, str],
    site_lans: Mapping[str, dict[str, Any]],
    ground_candidate_satellites_by_gs: Mapping[str, tuple[str, ...]] | None = None,
) -> list[dict[str, Any]]:
    """Collapse every cross-node path the session can use into required
    directional node pairs: possible ISLs, possible ground links, and the
    members of each site LAN."""
    from nodalarc.substrate.measurement_contract import RequiredSubstratePair

    reasons_by_direction: dict[tuple[str, str], set[str]] = {}

    def _add_reason(node_a: str, node_b: str, reason: str) -> None:
        k8s_a = pod_placement[node_a]
        k8s_b = pod_placement[node_b]
        if k8s_a == k8s_b:
            return
        reasons_by_direction.setdefault((k8s_a, k8s_b), set()).add(reason)
        reasons_by_direction.setdefault((k8s_b, k8s_a), set()).add(reason)

    for node_a, node_b in isl_pairs:
        _add_reason(node_a, node_b, "isl")

    for spec in site_lans.values():
        member_ids = sorted({member["node_id"] for member in spec["members"]})
        for index, node_a in enumerate(member_ids):
            for node_b in member_ids[index + 1 :]:
                _add_reason(node_a, node_b, "site_lan")

    all_ground_ids = {
        node_id for node_id, spec in nodes.items() if spec["node_type"] == "ground_station"
    }
    all_satellite_ids = {
        node_id for node_id, spec in nodes.items() if spec["node_type"] == "satellite"
    }
    if ground_candidate_satellites_by_gs is not None:
        unknown_ground = sorted(set(ground_candidate_satellites_by_gs) - all_ground_ids)
        if unknown_ground:
            raise ValueError(
                "substrate candidate map names unknown ground station(s): "
                + ", ".join(unknown_ground)
            )
        ground_ids = sorted(ground_candidate_satellites_by_gs)
    else:
        ground_ids = sorted(all_ground_ids)

    for gs_id in ground_ids:
        candidate_sat_ids = (
            ground_candidate_satellites_by_gs.get(gs_id, ())
            if ground_candidate_satellites_by_gs is not None
            else tuple(sorted(all_satellite_ids))
        )
        if not candidate_sat_ids:
            raise ValueError(f"ground station {gs_id!r} has no substrate candidate satellites")
        unknown_satellites = sorted(set(candidate_sat_ids) - all_satellite_ids)
        if unknown_satellites:
            raise ValueError(
                f"ground station {gs_id!r} declares unknown substrate candidate satellite(s): "
                + ", ".join(unknown_satellites)
            )
        for sat_id in sorted(candidate_sat_ids):
            _add_reason(gs_id, sat_id, "ground")

    pairs = [
        RequiredSubstratePair.build(
            source_node=source,
            source_ip=node_ips[source],
            target_node=target,
            target_ip=node_ips[target],
            reasons=sorted(reasons),
        ).model_dump(mode="json")
        for (source, target), reasons in reasons_by_direction.items()
    ]
    return sorted(pairs, key=lambda pair: pair["directional_key"])


def _platform_placement_policy() -> Any:
    cfg = get_platform_config()
    return {
        "policy": cfg.default_session_pod_placement_policy,
        "planes_per_group": cfg.default_session_pod_planes_per_group,
    }


def _pod_inventory(resolved: ResolvedSession) -> dict[str, dict]:
    """Every resolved node's pod-inventory facts: kind, grid position, site.

    Placement and pod creation read these; they are the same for every
    workload a node runs.
    """
    inventory: dict[str, dict] = {}
    for node in resolved.nodes:
        facts: dict = {
            "node_type": "satellite" if node.placement_frame == "orbit" else "ground_station",
        }
        if node.placement_frame == "surface":
            facts["gs_name"] = node.local_node_id
        if node.plane is not None and node.slot is not None:
            facts.update({"plane": node.plane, "slot": node.slot})
        inventory[node.node_id] = facts
    return inventory


def _static_neighbors(peer: ResolvedNode) -> list[str]:
    """The peer addresses to pin on a long-delay link: the peer's loopbacks, the next hops of
    the routes NodalArc renders over a point-to-point link (unnumbered interfaces borrow the
    loopback; a static boundary installs its routes via the peer loopback)."""
    if peer.interfaces is None:
        raise ValueError(f"long-delay link peer {peer.node_id!r} has no allocated interfaces")
    loopback = peer.interfaces.lo0
    return [
        str(ipaddress.ip_interface(address).ip)
        for address in (loopback.ipv4, loopback.ipv6)
        if address is not None
    ]


def _long_delay_access_peers_by_node(resolved: ResolvedSession) -> dict[str, dict[str, list[str]]]:
    """For each node, the peers it can reach over a long-delay link on terminals assigned per
    pass and the addresses to pin for each: the same loopbacks a fixed long-delay link pins, at
    each LinkUp."""
    nodes = {node.node_id: node for node in resolved.nodes}
    by_node: dict[str, dict[str, list[str]]] = {}
    for candidate in resolved.link_candidates:
        if not candidate.assigned_terminals or candidate.delay_class != "long_delay":
            continue
        for node_id, peer in (
            (candidate.node_a, candidate.node_b),
            (candidate.node_b, candidate.node_a),
        ):
            by_node.setdefault(node_id, {})[peer] = _static_neighbors(nodes[peer])
    return {node_id: dict(sorted(peers.items())) for node_id, peers in by_node.items()}


def _fixed_link_interfaces_by_node(resolved: ResolvedSession) -> dict[str, list[dict[str, Any]]]:
    nodes = {node.node_id: node for node in resolved.nodes}
    by_node: dict[str, list[dict[str, Any]]] = {}
    for candidate in resolved.link_candidates:
        if candidate.assigned_terminals:
            continue
        interface_a, interface_b = candidate.fixed_interfaces
        # Address resolution takes seconds; across a long-delay link it cannot complete, so the
        # Node Agent pins each next hop to the peer's link address. Local links keep resolving.
        long_delay = candidate.delay_class == "long_delay"
        by_node.setdefault(candidate.node_a, []).append(
            {
                "name": interface_a,
                "peer_node": candidate.node_b,
                "peer_iface": interface_b,
                "static_neighbors": _static_neighbors(nodes[candidate.node_b])
                if long_delay
                else [],
                "long_delay": long_delay,
            }
        )
        by_node.setdefault(candidate.node_b, []).append(
            {
                "name": interface_b,
                "peer_node": candidate.node_a,
                "peer_iface": interface_a,
                "static_neighbors": _static_neighbors(nodes[candidate.node_a])
                if long_delay
                else [],
                "long_delay": long_delay,
            }
        )
    return {
        node_id: sorted(
            items, key=lambda item: (item["name"], item["peer_node"], item["peer_iface"])
        )
        for node_id, items in by_node.items()
    }


def _publish_validation_ops_events(results: list, namespace: str, session_id: str) -> None:
    """Publish validation results as OpsEvents via the logging system."""
    for r in results:
        level = logging.ERROR if r.level == "error" else logging.WARNING
        details = {"remediation": r.remediation} if r.remediation else None
        log.log(
            level,
            "Validation: [%s] %s",
            r.code,
            r.message,
            extra={"code": r.code, "details": details},
        )


def ensure_session_configmaps(
    spec: dict,
    name: str,
    namespace: str,
    owner_ref: dict,
    progress_fn: Any | None = None,
    session_run_id: str | None = None,
    active_session: ResolvedRuntimeConfig | None = None,
    deployment_context: RuntimeDeploymentContext | None = None,
    prepared_workloads=None,
) -> dict:
    """Create/update all ConfigMaps and SSH keys for a session.

    Runs the deploy pipeline up to pod creation: resolve the session,
    validate readiness, prepare workloads (adapter-rendered configuration
    included), create ConfigMaps, generate the SSH keypair, compute pod
    placement.

    Idempotent — ConfigMaps use create-or-update, SSH key uses create-or-replace.
    Safe to call repeatedly; only writes what's missing or changed.

    Args:
        spec: The CR's .spec dict.
        name: CR metadata.name.
        namespace: K8s namespace.
        owner_ref: ownerReferences entry for garbage collection.
        progress_fn: Optional callback(message: str) for status updates.

    Returns:
        Context dict with keys: session_id, session_run_id, resolved_session,
        pod_inventory, pod_placement, available_nodes. Passed to
        ensure_session_pods().
    """

    def _progress(msg: str) -> None:
        log.debug(msg)
        if progress_fn:
            progress_fn(msg)

    v1 = _get_v1()

    # Discover available K8s nodes for pod placement.
    _progress("Discovering available K8s nodes")
    available_nodes = discover_available_nodes()
    if not available_nodes:
        import kopf

        raise kopf.PermanentError(
            "No server has a ready Node Agent, so no server can run session pods. "
            "Check the DaemonSet (kubectl get daemonset nodalarc-node-agent) and the Events "
            "of its pods (kubectl describe pods -l app=nodalarc-node-agent): a failed "
            "readiness probe names the requirement the server lacks."
        )

    # --- Step 1: Resolve segment session YAML from the CRD spec ---
    _progress("Resolving segment session configuration")
    operator_session = _operator_session_config(
        spec,
        active_session,
        namespace=namespace,
        origin="operator.deploy",
        run_id=session_run_id,
    )
    resolution = operator_session.resolution
    if not session_run_id:
        raise ValueError("session_run_id is required to create runtime session ConfigMaps")
    if not isinstance(deployment_context, RuntimeDeploymentContext):
        raise TypeError("deployment_context is required to create runtime session ConfigMaps")
    if deployment_context.cr_uid != str(owner_ref.get("uid") or ""):
        raise ValueError("deployment_context CR UID does not match the session owner")
    operator_session.proof.bind_deployment_identity(
        deployment_context,
        pod_uid="operator-context-validation",
    )
    session_id = sanitize_session_id(session_run_id)
    resolved_session = resolution.resolved
    if require_resolved_session_run_id(resolved_session) != session_id:
        raise ValueError("resolved runtime session id does not match operator session_run_id")

    # --- Step 2: Use catalog-resolved runtime truth ---
    _progress("Using resolved catalog runtime definitions")
    satellite_count = sum(1 for node in resolved_session.nodes if node.placement_frame == "orbit")
    ground_count = sum(1 for node in resolved_session.nodes if node.placement_frame == "surface")
    _progress(
        f"Expanded {satellite_count} satellites and {ground_count} ground nodes "
        f"across {len(resolved_session.routing_domains)} routing domain(s)"
    )
    if satellite_count <= 0:
        raise ValueError("No satellites in resolved session")

    # --- Step 3: Pre-deployment readiness validation ---
    # A session that resolves but is unsuitable for deployment (zero-candidate
    # link rules, disconnected routing members, SR index gaps, MBB capacity
    # shortfalls) must fail here, before any ConfigMap or pod exists.
    _progress("Validating session readiness")
    validation_results = validate_session_readiness(
        resolved_session,
        available_node_count=len(available_nodes),
    )
    val_errors = [r for r in validation_results if r.level == "error"]
    if validation_results:
        _publish_validation_ops_events(validation_results, namespace, session_id=session_run_id)
    if val_errors:
        import kopf

        error_msg = "; ".join(f"[{r.code}] {r.message}" for r in val_errors)
        raise kopf.PermanentError(f"Session validation failed: {error_msg}")

    # --- Step 4: Pod inventory per node ---
    pod_inventory = _pod_inventory(resolved_session)

    # --- Step 5: Workload preparation (write-free) ---
    # Admit, render, and compose EVERY node's effective profile before the
    # first Kubernetes write below. Any preparation failure is terminal.
    # The reconciler runs the same preparation before any pod mutation and
    # hands the result in; a direct caller computes it here.
    _progress("Preparing session workloads")
    if prepared_workloads is None:
        prepared_workloads = prepare_session_workloads(
            operator_session.resolution,
            namespace=namespace,
            owner_ref=owner_ref,
        )

    # --- Step 6: immutable workload artifact ConfigMaps ---
    # Rendered configuration travels as plan artifacts inside these objects.
    _progress(f"Creating {len(prepared_workloads.composed)} workload artifact ConfigMaps")
    from concurrent.futures import ThreadPoolExecutor

    artifacts = [
        composed.artifact_config_map
        for composed in prepared_workloads.composed.values()
        if composed.artifact_config_map is not None
    ]
    # Each object is independent; the first failure propagates when its
    # result is read, after the pool has finished every request.
    with ThreadPoolExecutor(max_workers=_API_WRITE_WORKERS) as pool:
        for future in [
            pool.submit(_ensure_immutable_configmap, v1, namespace, config_map)
            for config_map in artifacts
        ]:
            future.result()
    log.info("Ensured %d workload artifact ConfigMaps", len(artifacts))

    # The runtime session ConfigMap that OME and the Scheduler load is NOT
    # written here: it is their start authorization, written only once the
    # session is wired and every workload runs (start_session_services).

    # --- Step 7: Ensure SSH keypair for terminal access ---
    _progress("Ensuring SSH keypair for terminal access")
    _create_terminal_ssh_keys(v1, namespace, owner_ref)

    # --- Step 8: Compute pod placement ---
    placement = _platform_placement_policy()
    _progress(f"Computing pod placement ({placement['policy']} policy)")
    pod_placement = compute_pod_placement(placement, pod_inventory, available_nodes)
    node_counts: dict[str, int] = {}
    for target in pod_placement.values():
        node_counts[target] = node_counts.get(target, 0) + 1
    log.info(
        "Placement policy=%s, %d pods across %d nodes: %s",
        placement["policy"],
        len(pod_placement),
        len(node_counts),
        ", ".join(f"{n}={c}" for n, c in sorted(node_counts.items())),
    )

    # --- Step 9: Long-delay queue capacity estimate on each server of the placement ---
    _progress("Checking the long-delay queue capacity estimate on each server")
    try:
        check_long_delay_queue_capacity(v1, resolved_session, pod_placement)
    except QueueMemoryRefused as exc:
        import kopf

        raise kopf.PermanentError(f"Session refused: {exc}") from exc

    return {
        "session_id": session_id,
        "session_run_id": session_run_id,
        "operator_session": operator_session,
        "deployment_context": deployment_context,
        "resolved_session": resolved_session,
        "pod_inventory": pod_inventory,
        "pod_placement": pod_placement,
        "available_nodes": available_nodes,
        "prepared_workloads": prepared_workloads,
    }


def ensure_session_pods(
    context: dict,
    namespace: str,
    owner_ref: dict,
    pod_identity: SessionPodIdentity,
    progress_fn: Any | None = None,
) -> int:
    """Create ONLY missing session pods from a prepared context.

    Takes the context dict from ensure_session_configmaps(). Checks which
    pods already exist and creates only the missing ones. Returns the total
    expected pod count (not just created count).

    Idempotent — a 409 on create is resolved through the shared session-pod
    classification: a current pod is kept, an ineligible owned pod is deleted
    by its observed UID, a foreign or terminating pod is refused.

    Args:
        context: Dict from ensure_session_configmaps().
        namespace: K8s namespace.
        owner_ref: ownerReferences entry for garbage collection.
        pod_identity: The desired session-pod identity for this reconciliation.
        progress_fn: Optional callback(message: str) for status updates.

    Returns:
        Total expected pod count.
    """

    def _progress(msg: str) -> None:
        log.debug(msg)
        if progress_fn:
            progress_fn(msg)

    pod_inventory = context["pod_inventory"]
    pod_placement = context["pod_placement"]
    session_id = context["session_id"]
    prepared_workloads = context["prepared_workloads"]
    if (
        pod_identity.selection_identity != prepared_workloads.identity
        or pod_identity.run_label != session_id
        or pod_identity.expected_node_ids
        != {canonical_node_id(node_id) for node_id in pod_inventory}
    ):
        raise ValueError("session pod identity does not describe the prepared deployment context")

    v1 = _get_v1()
    total_pods = len(pod_inventory)
    _progress(f"Creating {total_pods} session pods")

    from concurrent.futures import ThreadPoolExecutor, as_completed

    pod_specs: list[dict] = []
    for node_id, facts in pod_inventory.items():
        pod_specs.append(
            {
                "pod_name": node_id.lower(),
                "node_id": node_id,
                "node_type": facts["node_type"],
                "plane": facts.get("plane"),
                "slot": facts.get("slot"),
                "gs_name": facts.get("gs_name"),
                "target_node": pod_placement.get(node_id),
            }
        )

    import threading

    created_pods = 0
    errors = []
    api_failures: list[kubernetes.client.rest.ApiException] = []
    _pod_creation_done = threading.Event()

    # Heartbeat thread: if no pod completes for 10 seconds, update the
    # progress message so the UI knows the system is still working.
    def _heartbeat():
        last_count = 0
        while not _pod_creation_done.wait(timeout=10):
            if created_pods == last_count and created_pods < total_pods:
                _progress(
                    f"Creating session pods: {created_pods}/{total_pods} "
                    f"(K8s scheduling {total_pods - created_pods} remaining — please wait)"
                )
            last_count = created_pods

    heartbeat = threading.Thread(target=_heartbeat, daemon=True)
    heartbeat.start()
    try:
        with ThreadPoolExecutor(max_workers=_API_WRITE_WORKERS) as pool:
            futures = {}
            for ps in pod_specs:
                fut = pool.submit(
                    _create_workload_pod,
                    v1=v1,
                    pod_name=ps["pod_name"],
                    namespace=namespace,
                    node_id=ps["node_id"],
                    node_type=ps["node_type"],
                    plane=ps["plane"],
                    slot=ps["slot"],
                    gs_name=ps["gs_name"],
                    composed=prepared_workloads.composed[ps["node_id"]],
                    target_node=ps["target_node"],
                    owner_ref=owner_ref,
                    pod_identity=pod_identity,
                )
                futures[fut] = ps["node_id"]

            for fut in as_completed(futures):
                node_id = futures[fut]
                try:
                    fut.result()
                    created_pods += 1
                    # One status write per batch of pods, and one for the last.
                    if created_pods % _PROGRESS_EVERY_PODS == 0 or created_pods == total_pods:
                        _progress(f"Creating session pods: {created_pods}/{total_pods}")
                except kubernetes.client.rest.ApiException as exc:
                    api_failures.append(exc)
                    errors.append(f"{node_id}: {exc}")
                    log.error("Pod creation failed for %s: %s", node_id, exc)
                except Exception as exc:
                    errors.append(f"{node_id}: {exc}")
                    log.error("Pod creation failed for %s: %s", node_id, exc)
    finally:
        # Every exit stops progress reporting before the caller publishes a
        # phase: no heartbeat may overwrite it afterwards.
        _pod_creation_done.set()
        heartbeat.join()

    if errors:
        log.error("Pod creation: %d failures out of %d", len(errors), total_pods)
        displayed = "; ".join(errors[:10])
        if len(errors) > 10:
            displayed += f"; ... and {len(errors) - 10} more"
        if len(api_failures) == len(errors):
            # Every failure was a Kubernetes API failure: transient. The
            # typed exception reaches the reconciler, which stays Creating
            # and creates the missing pods on the next tick.
            raise api_failures[0]
        raise RuntimeError(f"Pod creation failed: {displayed}")
    log.info("Created %d session pods (total expected: %d)", created_pods, total_pods)

    return total_pods


def _site_lans_for_manifest(
    resolved: ResolvedSession,
    pod_placement: dict[str, str],
    node_ips: dict[str, str],
) -> dict[str, dict]:
    """Ethernet segments for the wiring manifest: site LANs and carried buses.

    The resolver's segment table is the single source: every segment's
    members carry their in-pod interface name, allocated addresses, and the
    operator-assigned Kubernetes node with its host IP so the Node Agent can
    build per-host bridges and head-end-replicated VXLAN without any
    placement or addressing re-derivation of its own.
    """
    from nodalarc.vxlan import compute_site_vni

    node_by_id = {node.node_id: node for node in resolved.nodes}
    segments: dict[str, dict] = {}
    vni_owner: dict[int, str] = {}
    for segment in resolved.ethernet_segments:
        segment_key = f"{segment.scope_id}-{segment.segment_id}"
        members: list[dict] = []
        for member in segment.members:
            node = node_by_id.get(member.node_id)
            if node is None or node.interfaces is None:
                raise ValueError(
                    f"segment {segment_key!r} member {member.node_id!r} has no resolved interfaces"
                )
            address_set = node.interfaces.ethernet.get(member.interface)
            if address_set is None:
                raise ValueError(
                    f"segment {segment_key!r} member {member.node_id!r} has no "
                    f"resolved address on {member.interface!r}"
                )
            k3s_node = pod_placement.get(member.node_id)
            if not k3s_node:
                raise ValueError(
                    f"segment member {member.node_id!r} has no discovered pod "
                    "placement; segment wiring cannot be derived"
                )
            host_ip = node_ips.get(k3s_node)
            if not host_ip:
                raise ValueError(
                    f"Kubernetes node {k3s_node!r} (hosting {member.node_id!r}) has "
                    "no InternalIP; segment wiring cannot be derived"
                )
            gateways: list[str] = []
            attachment = node.host_attachment
            if attachment is not None and attachment.interface == member.interface:
                gateways = [
                    gateway
                    for gateway in (attachment.gateway_ipv4, attachment.gateway_ipv6)
                    if gateway is not None
                ]
            members.append(
                {
                    "node_id": member.node_id,
                    "interface": member.interface,
                    "addresses": [
                        address
                        for address in (address_set.ipv4, address_set.ipv6)
                        if address is not None
                    ],
                    "gateways": gateways,
                    "k3s_node": k3s_node,
                    "host_ip": host_ip,
                }
            )
        vni = compute_site_vni(segment_key)
        if vni in vni_owner:
            raise ValueError(
                f"segment VNI collision: {segment_key!r} and {vni_owner[vni]!r} both "
                f"hash to VNI {vni}; rename one"
            )
        vni_owner[vni] = segment_key
        segments[segment_key] = {
            "vni": vni,
            "members": sorted(members, key=lambda m: (m["node_id"], m["interface"])),
        }
    return segments


def write_wiring_manifest(
    spec: dict,
    namespace: str,
    owner_ref: dict | None,
    session_run_id: str,
    active_session: ResolvedRuntimeConfig | None,
    platform_hash: str | None,
    pod_placement: Mapping[str, str],
    replaces_generation: str | None = None,
) -> int:
    """Generate and write the topology wiring manifest ConfigMap.

    Called once every current session pod has a provisioned network. The Node
    Agent watches this ConfigMap and executes all data plane wiring operations.
    ``pod_placement`` maps each canonical node id to its Kubernetes node, from
    the reconciliation's session-pod observation.

    A generation is the hash of what the manifest says, so the same session on the same servers
    keeps its generation and its wiring. ``replaces_generation`` asks for a new one although the
    manifest says the same: every server then wires again.

    Returns the number of ISL links in the manifest.
    """

    from nodalarc.nats_channels import sanitize_session_id
    from nodalarc.substrate.manifest_contract import (
        REQUIRED_WIRING_PHASES,
        WIRING_MANIFEST_PAYLOAD_KEY,
        derive_wiring_generation,
        encode_wiring_manifest_payload,
    )

    if not session_run_id:
        raise ValueError("session_run_id is required to write topology wiring manifest")
    operator_session = _operator_session_config(
        spec,
        active_session,
        namespace=namespace,
        origin="operator.wiring_manifest",
        run_id=session_run_id,
    )
    resolution = operator_session.resolution
    resolved_session = resolution.resolved

    v1 = _get_v1()

    # The pods are where Kubernetes put them, which a reconciliation that recreated some of them
    # may not have computed: the long-delay queue capacity estimate is checked again on the
    # observed placement.
    check_long_delay_queue_capacity(v1, resolved_session, pod_placement)

    # A new manifest needs no proof cleanup: each pod's wiring proof names its
    # session and wiring generation, and no proof of another generation is
    # ever read as current.
    # Platform-level sysctls merged with each node's address-family settings
    # and, for a routed node, the kernel requirements of its routing domain.
    base_sysctls = {
        "net.ipv4.conf.all.rp_filter": "0",
        "net.ipv4.conf.default.rp_filter": "0",
        # Unprivileged ICMP echo for every gid: workload containers run with
        # all capabilities dropped and NoNewPrivs, where a file-capability
        # ping cannot even exec. Datagram ICMP sockets need no capability.
        "net.ipv4.ping_group_range": "0 2147483647",
    }
    fixed_interfaces = _fixed_link_interfaces_by_node(resolved_session)
    access_peers = _long_delay_access_peers_by_node(resolved_session)
    # Each node's interfaces whose peer OME assigns per pass, as the resolved session states
    # them. No interface name decides which they are.
    assigned_interfaces = resolved_session.assigned_interfaces_by_node()
    ground_indices = resolved_session.ground_index_by_node_id()

    # Build per-node wiring spec
    nodes: dict[str, Any] = {}

    ground_bridges: dict[str, dict] = {}
    for node in resolved_session.nodes:
        if node.forwarding == "host":
            # A processing node: terr0 attachment plus a default gateway,
            # applied by the Node Agent at wiring. No routing stack, no RF
            # interfaces, no ground bridge.
            if node.host_attachment is None:
                raise ValueError(
                    f"host node {node.node_id!r} has no derived attachment; not wireable"
                )
            nodes[node.node_id] = {
                "node_type": "host",
                "sysctls": {**base_sysctls, **address_family_sysctls(node)},
                "isl_interfaces": [],
                "gnd_interfaces": [],
                "long_delay_access_peers": {},
                "mpls_enable": False,
                "remove_default_route": True,
            }
            continue
        requirements = routing_kernel_requirements(
            resolved_session.routing_domains_for(node.node_id)
        )
        node_sysctls = {
            **base_sysctls,
            **address_family_sysctls(node),
            **requirements.sysctls,
        }
        if node.placement_frame == "orbit":
            # plane/slot are optional grid coordinates — individually
            # placed satellites (GEO longitude slots, state vectors) have
            # neither. The Node Agent never reads them; included only
            # when present so consumers stay on their absent-key paths.
            nodes[node.node_id] = {
                "node_type": "satellite",
                **(
                    {"plane": node.plane, "slot": node.slot}
                    if node.plane is not None and node.slot is not None
                    else {}
                ),
                "sysctls": dict(node_sysctls),
                "isl_interfaces": fixed_interfaces.get(node.node_id, []),
                "gnd_interfaces": [{"name": name} for name in assigned_interfaces[node.node_id]],
                "long_delay_access_peers": access_peers.get(node.node_id, {}),
                "mpls_enable": requirements.mpls_enable,
                "remove_default_route": True,
            }
            continue
        if node.placement_frame == "surface":
            nodes[node.node_id] = {
                "node_type": "ground_station",
                "gs_name": node.local_node_id,
                "gs_index": ground_indices[node.node_id],
                "sysctls": dict(node_sysctls),
                "isl_interfaces": [],
                "gnd_interfaces": [{"name": name} for name in assigned_interfaces[node.node_id]],
                "long_delay_access_peers": access_peers.get(node.node_id, {}),
                "mpls_enable": requirements.mpls_enable,
                "remove_default_route": True,
            }
            ground_bridges[node.node_id] = {}
            continue
        raise ValueError(
            f"unsupported placement frame in wiring manifest: {node.placement_frame!r}"
        )

    # Every link interface's MAC address comes from its node and name on whichever host wires it
    # (a long-delay link's static neighbors name the far end's). The derivation is a hash, so the
    # session's addresses are proven unique here, before anything is wired.
    duplicates = duplicate_link_macs(
        (node_id, iface["name"])
        for node_id, spec in nodes.items()
        for iface in (*spec["isl_interfaces"], *spec["gnd_interfaces"])
    )
    if duplicates:
        raise ValueError(
            "link interface MAC addresses collide: "
            + "; ".join(f"{mac} for {', '.join(owners)}" for mac, owners in duplicates)
        )

    # Count unique ISL links
    isl_pairs: set[tuple[str, str]] = set()
    for candidate in resolved_session.link_candidates:
        if not candidate.assigned_terminals:
            isl_pairs.add((candidate.node_a, candidate.node_b))

    missing_placement = sorted(
        node_id for node_id in nodes if canonical_node_id(node_id) not in pod_placement
    )
    if missing_placement:
        raise ValueError(
            "missing session pod placement for manifest nodes: " + ", ".join(missing_placement[:20])
        )
    for manifest_node_id in nodes:
        nodes[manifest_node_id]["host"] = pod_placement[canonical_node_id(manifest_node_id)]
    k8s_nodes = {nodes[manifest_node_id]["host"] for manifest_node_id in nodes}
    node_ips = _node_internal_ips(v1, k8s_nodes)
    site_lans = _site_lans_for_manifest(resolved_session, pod_placement, node_ips)
    required_substrate_pairs = _required_substrate_pairs(
        nodes=nodes,
        isl_pairs=isl_pairs,
        pod_placement=pod_placement,
        node_ips=node_ips,
        ground_candidate_satellites_by_gs=resolved_session.ground_candidate_satellites_by_gs(),
        site_lans=site_lans,
    )
    try:
        manifest_session_id = sanitize_session_id(session_run_id)
    except Exception as exc:
        log.error(
            "FATAL: Cannot derive runtime session_id from session_run_id=%r: %s",
            session_run_id,
            exc,
        )
        raise

    manifest_owner_uid = str((owner_ref or {}).get("uid") or "")
    if not session_run_id or not manifest_owner_uid:
        raise ValueError(
            "wiring manifest requires the deployment run identity: "
            f"session_run_id={session_run_id!r}, owner_uid={manifest_owner_uid!r}"
        )
    manifest = {
        "session_id": manifest_session_id,
        "session_run_id": session_run_id,
        "owner_uid": manifest_owner_uid,
        "wiring_generation": "",
        "required_phases": list(REQUIRED_WIRING_PHASES),
        "nodes": nodes,
        "ground_bridges": ground_bridges,
        "required_substrate_pairs": required_substrate_pairs,
        "site_lans": site_lans,
        "isl_link_count": len(isl_pairs),
    }
    manifest["wiring_generation"] = derive_wiring_generation(
        {**manifest, "replaces_generation": replaces_generation}
        if replaces_generation
        else manifest
    )

    payload = encode_wiring_manifest_payload(manifest)

    _create_or_update_configmap(
        v1,
        WIRING_MANIFEST_CONFIGMAP,
        namespace,
        {
            WIRING_MANIFEST_PAYLOAD_KEY: payload,
            "session_id": manifest_session_id,
            "platform_hash": platform_hash
            or compute_platform_hash(spec, active_session=operator_session, namespace=namespace),
            "wiring_generation": manifest["wiring_generation"],
            "node_count": str(len(nodes)),
        },
        owner_ref,
    )
    log.info(
        "Wrote topology wiring manifest: %d nodes, %d ISL links, %d substrate pairs "
        "(%d bytes encoded)",
        len(nodes),
        len(isl_pairs),
        len(required_substrate_pairs),
        len(payload),
    )
    return len(isl_pairs)


# The session-scoped platform services. Each loads one session at start and
# serves only that session; a new session needs new pods.
SCHEDULER_APP = "nodalarc-scheduler"
SESSION_SERVICE_APPS: tuple[str, ...] = ("nodalarc-ome", SCHEDULER_APP)
SESSION_SERVICE_SELECTOR = f"app in ({','.join(SESSION_SERVICE_APPS)})"
# The runtime a session-service pod template (and so each of its pods) is
# bound to: the runtime hash the Operator verifies, and the session run it
# belongs to. Absent: the pods are idle and serve no session.
RUNTIME_HASH_ANNOTATION = "nodalarc.io/config-hash"
SESSION_RUN_ANNOTATION = "nodalarc.io/session-run-id"
# The ``SessionWiring`` the Scheduler's pod template is bound to. A Scheduler
# whose wiring is replaced stops commanding and waits to be replaced itself.
# OME reads no wiring and carries no such binding, so simulated time runs on
# through a rewire.
WIRING_ANNOTATION = "nodalarc.io/wiring"
RUNTIME_SESSION_CONFIGMAP = "nodalarc-session"


def roll_session_services(
    namespace: str,
    runtime_hash: str | None,
    session_run_id: str | None,
    wiring: SessionWiring | None,
) -> None:
    """Replace the OME and Scheduler pods with pods bound to one runtime, and the Scheduler
    to one wiring of the session's pods.

    ``None`` for all binds them to no session: the replacement pods start
    idle and wait for a runtime session ConfigMap. Patching the pod-template
    annotations makes the Deployment replace its pods; both Deployments use
    the Recreate strategy, so an old and a new instance never run together.
    Patching the values a template already carries changes nothing.
    """
    if len({value is None for value in (runtime_hash, session_run_id, wiring)}) != 1:
        raise ValueError(
            "a session-service binding names a runtime hash, a run id and a wiring, or none"
        )
    apps_v1 = _get_apps_v1()
    failures: list[str] = []
    deployments = apps_v1.list_namespaced_deployment(
        namespace, label_selector=SESSION_SERVICE_SELECTOR
    )
    for deploy in deployments.items:
        binding = {RUNTIME_HASH_ANNOTATION: runtime_hash, SESSION_RUN_ANNOTATION: session_run_id}
        if deploy.metadata.labels["app"] == SCHEDULER_APP:
            binding[WIRING_ANNOTATION] = None if wiring is None else str(wiring)
        body = {"spec": {"template": {"metadata": {"annotations": binding}}}}
        annotations = dict(getattr(deploy.spec.template.metadata, "annotations", None) or {})
        if all(annotations.get(key) == value for key, value in binding.items()):
            continue
        try:
            apps_v1.patch_namespaced_deployment(deploy.metadata.name, namespace, body)
        except kubernetes.client.rest.ApiException as exc:
            failures.append(f"{deploy.metadata.name}: {exc}")
            continue
        log.info(
            "Session service %s rolled to %s",
            deploy.metadata.name,
            f"run {session_run_id} runtime {runtime_hash[:12]}" if runtime_hash else "idle",
        )
    if failures:
        raise RuntimeError("Failed to roll session service deployment(s): " + "; ".join(failures))


def scheduler_wiring(namespace: str) -> SessionWiring | None:
    """The wiring the Scheduler's Deployment is bound to; None when it serves no session."""
    deployments = _get_apps_v1().list_namespaced_deployment(
        namespace, label_selector=f"app={SCHEDULER_APP}"
    )
    bound = [
        dict(deploy.spec.template.metadata.annotations or {}).get(WIRING_ANNOTATION)
        for deploy in deployments.items
    ]
    if len(bound) != 1:
        raise RuntimeError(f"expected one Scheduler Deployment, found {len(bound)}")
    return SessionWiring.parse(bound[0]) if bound[0] else None


def session_services_on_other_run(namespace: str, session_run_id: str) -> list[str]:
    """Session-service Deployments whose template serves another session run."""
    apps_v1 = _get_apps_v1()
    stale: list[str] = []
    deployments = apps_v1.list_namespaced_deployment(
        namespace, label_selector=SESSION_SERVICE_SELECTOR
    )
    for deploy in deployments.items:
        annotations = dict(getattr(deploy.spec.template.metadata, "annotations", None) or {})
        bound = annotations.get(SESSION_RUN_ANNOTATION) or annotations.get(RUNTIME_HASH_ANNOTATION)
        if bound and annotations.get(SESSION_RUN_ANNOTATION) != session_run_id:
            stale.append(deploy.metadata.name)
    return stale


def retire_session_services(namespace: str) -> None:
    """Take OME and the Scheduler off their session.

    The runtime session ConfigMap goes first, so the idle replacement pods
    cannot mount it; then both Deployments roll to idle pods.
    """
    _delete_configmap_or_absent(_get_v1(), RUNTIME_SESSION_CONFIGMAP, namespace)
    roll_session_services(namespace, None, None, None)


def _pod_serves_a_session(pod: Any) -> bool:
    annotations = dict(getattr(getattr(pod, "metadata", None), "annotations", None) or {})
    return bool(annotations.get(RUNTIME_HASH_ANNOTATION))


def wait_for_session_services_retired(namespace: str, timeout_s: float) -> None:
    """Block until no OME or Scheduler pod bound to a session exists.

    Terminating pods still count: a process that has not exited can still
    publish or dispatch.
    """
    import time

    deadline = time.monotonic() + timeout_s
    serving: dict[str, str] = {}
    for pods in list_then_watch(
        _get_v1().list_namespaced_pod,
        request_seconds=lambda: deadline - time.monotonic(),
        stopped=lambda: time.monotonic() >= deadline,
        key=object_uid,
        namespace=namespace,
        label_selector=SESSION_SERVICE_SELECTOR,
    ):
        serving = {
            uid: pod.metadata.name for uid, pod in pods.items() if _pod_serves_a_session(pod)
        }
        if not serving:
            return
    raise RuntimeError(
        f"session services still running {timeout_s:.0f} s after retirement: "
        + ", ".join(sorted(serving.values()))
    )


def ensure_runtime_session_config(
    namespace: str,
    owner_ref: dict,
    active_session: ResolvedRuntimeConfig,
    deployment_context: RuntimeDeploymentContext,
) -> None:
    """Write the runtime session ConfigMap OME and the Scheduler start from."""
    _create_session_configmaps(
        _get_v1(),
        active_session.resolution.resolved,
        active_session.root_yaml.decode("utf-8"),
        active_session.selection,
        deployment_context,
        namespace,
        owner_ref,
    )


def delete_session_pods(namespace: str, owner_uid: str) -> None:
    """Delete every session pod one ConstellationSpec owns, in one request.

    The owner-UID label scopes the collection to this CR's pods; the API
    server deletes them together, where owner-reference garbage collection
    removed them at its own rate limit.
    """
    if not owner_uid:
        raise ValueError("deleting session pods requires the owner UID")
    _get_v1().delete_collection_namespaced_pod(
        namespace,
        label_selector=f"{POD_OWNER_UID_LABEL}={owner_uid}",
    )


def _pod_runtime_proof(
    v1: kubernetes.client.CoreV1Api,
    *,
    namespace: str,
    pod_name: str,
) -> RuntimeConfigProof:
    response = v1.connect_get_namespaced_pod_proxy_with_path(
        f"{pod_name}:8081",
        namespace,
        "readyz",
        _preload_content=False,
        _request_timeout=5,
    )
    payload = getattr(response, "data", response)
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, Mapping):
        raise ValueError("runtime readiness response is not an object")
    if payload.get("status") != "ready":
        raise ValueError("runtime service did not report ready")
    return RuntimeConfigProof.model_validate(payload.get("proof"), strict=True)


def check_platform_runtime_ready(
    namespace: str,
    runtime_hash: str,
    expected_content_proof: RuntimeConfigProof,
    deployment_context: RuntimeDeploymentContext,
    wiring: SessionWiring,
) -> tuple[bool, str]:
    """Accept only current OME/Scheduler pods proving this CR generation, and only a Scheduler
    bound to the wiring the session's pods carry now."""
    if not runtime_hash:
        raise ValueError("runtime_hash is required")
    if expected_content_proof.deployment_identity_bound:
        raise ValueError("expected_content_proof must be pre-deployment evidence")
    if not isinstance(deployment_context, RuntimeDeploymentContext):
        raise TypeError("deployment_context must be a RuntimeDeploymentContext")
    apps_v1 = _get_apps_v1()
    v1 = _get_v1()
    for label, service, origin in (
        ("app=nodalarc-ome", "OME", "ome"),
        ("app=nodalarc-scheduler", "Scheduler", "scheduler"),
    ):
        deployments = apps_v1.list_namespaced_deployment(namespace, label_selector=label)
        items = list(getattr(deployments, "items", None) or [])
        if len(items) != 1:
            return False, f"Waiting for exactly one {service} Deployment"
        deployment = items[0]
        metadata = deployment.metadata
        spec = deployment.spec
        status = deployment.status
        annotations = dict(getattr(spec.template.metadata, "annotations", None) or {})
        if annotations.get(RUNTIME_HASH_ANNOTATION) != runtime_hash:
            return False, f"Waiting for {service} runtime template update"
        if service == "Scheduler" and annotations.get(WIRING_ANNOTATION) != str(wiring):
            return False, "Waiting for a Scheduler bound to the current wiring"
        generation = int(getattr(metadata, "generation", 0) or 0)
        observed_generation = int(getattr(status, "observed_generation", 0) or 0)
        if generation <= 0 or observed_generation < generation:
            return False, f"Waiting for {service} rollout observation"
        desired = int(getattr(spec, "replicas", 1) or 1)
        replicas = int(getattr(status, "replicas", 0) or 0)
        updated = int(getattr(status, "updated_replicas", 0) or 0)
        ready = int(getattr(status, "ready_replicas", 0) or 0)
        available = int(getattr(status, "available_replicas", 0) or 0)
        unavailable = int(getattr(status, "unavailable_replicas", 0) or 0)
        terminating = int(getattr(status, "terminating_replicas", 0) or 0)
        if (
            replicas != desired
            or updated != desired
            or ready != desired
            or available != desired
            or unavailable != 0
            or terminating != 0
        ):
            return False, f"Waiting for {service} proof-gated readiness ({ready}/{desired})"
        pods = v1.list_namespaced_pod(namespace, label_selector=label)
        current_pods = []
        for pod in list(getattr(pods, "items", None) or []):
            pod_metadata = getattr(pod, "metadata", None)
            pod_annotations = dict(getattr(pod_metadata, "annotations", None) or {})
            if getattr(pod_metadata, "deletion_timestamp", None) is not None:
                return False, f"Waiting for retired {service} runtime pod deletion"
            if pod_annotations.get(RUNTIME_HASH_ANNOTATION) != runtime_hash:
                return False, f"Waiting for retired {service} runtime pod replacement"
            if service == "Scheduler" and pod_annotations.get(WIRING_ANNOTATION) != str(wiring):
                return False, "Waiting for the Scheduler of the previous wiring to be replaced"
            current_pods.append(pod)
        if len(current_pods) != desired:
            return (
                False,
                f"Waiting for {service} current runtime pods ({len(current_pods)}/{desired})",
            )
        for pod in current_pods:
            pod_metadata = getattr(pod, "metadata", None)
            pod_name = str(getattr(pod_metadata, "name", "") or "")
            pod_uid = str(getattr(pod_metadata, "uid", "") or "")
            if not pod_name or not pod_uid:
                return False, f"Waiting for {service} pod identity"
            expected = RuntimeConfigProof.model_validate(
                {
                    **expected_content_proof.model_dump(mode="json"),
                    "source_origin": origin,
                },
                strict=True,
            ).bind_deployment_identity(deployment_context, pod_uid=pod_uid)
            try:
                observed = _pod_runtime_proof(
                    v1,
                    namespace=namespace,
                    pod_name=pod_name,
                )
            except Exception as exc:
                return False, f"Waiting for {service} runtime proof ({type(exc).__name__})"
            if observed != expected:
                return False, f"Waiting for {service} runtime proof to match current deployment"
    return True, "OME and Scheduler runtime configuration verified"


def teardown_session(namespace: str, session_ids: Sequence[str]) -> None:
    """Purge every deployed run id, then delete the session's records.

    The caller has already retired the session services, so no OME or
    Scheduler instance can publish under these run ids after the purge.
    ``session_ids`` are the run ids the caller proved from the owned
    resources (``owned_session_run_ids``); an empty sequence means nothing
    was deployed and only the record sweep runs.
    """
    v1 = _get_v1()
    log.info("Teardown run ids: %s", ", ".join(session_ids) or "(none)")

    # Purge retained runtime state before deleting the ConfigMaps that can be
    # used to rediscover the session identity on retry. If NATS is unavailable,
    # the delete finalizer must be retryable with the same run ids.
    for session_id in session_ids:
        purge_session_runtime_state(namespace, session_id)

    for cm_name in [
        RUNTIME_SESSION_CONFIGMAP,
        WIRING_MANIFEST_CONFIGMAP,
    ]:
        _delete_configmap_or_absent(v1, cm_name, namespace)
    # The terminal keypair has a fixed name. Left to garbage collection, it
    # outlives the CR and the next session waits for it to disappear.
    try:
        v1.delete_namespaced_secret(TERMINAL_SSH_KEY_RESOURCE_NAME, namespace)
    except kubernetes.client.rest.ApiException as exc:
        if exc.status != 404:
            log.error(
                "Failed to delete Secret %s during teardown: %s",
                TERMINAL_SSH_KEY_RESOURCE_NAME,
                exc,
            )
            raise


def _delete_configmap_or_absent(v1: kubernetes.client.CoreV1Api, name: str, namespace: str) -> None:
    """Delete one ConfigMap; absence is fine, any other API failure propagates.

    Teardown runs under the delete finalizer: a failed delete that is only
    logged would let the finalizer release with cleanup incomplete.
    """
    try:
        v1.delete_namespaced_config_map(name, namespace)
        log.debug("Deleted ConfigMap %s", name)
    except kubernetes.client.rest.ApiException as exc:
        if exc.status == 404:
            return
        log.error("Failed to delete ConfigMap %s during teardown: %s", name, exc)
        raise


def _is_missing_stream_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return "stream not found" in text or "stream not found" in repr(exc).lower()


def purge_session_runtime_state(namespace: str, session_id: str) -> None:
    """Purge retained JetStream messages for a fresh session lineage.

    This is required cleanup. If NATS cannot confirm the purge, the operator
    must fail the session transition instead of letting OME or Scheduler start
    against retained state from an earlier run.
    """
    try:
        import asyncio

        import nats
        from nodalarc.nats_channels import (
            NATS_CONNECT_OPTIONS,
            nats_url,
        )

        async def _purge():
            nc = await nats.connect(nats_url(), **NATS_CONNECT_OPTIONS)
            try:
                js = nc.jetstream()
                failures: list[str] = []
                for stream, subject_filter in session_purge_filters(session_id):
                    try:
                        await js.purge_stream(stream, subject=subject_filter)
                        log.debug("Purged %s in %s: %s", stream, namespace, subject_filter)
                    except Exception as exc:
                        if _is_missing_stream_error(exc):
                            log.debug(
                                "Skipping absent JetStream stream %s while purging %s",
                                stream,
                                subject_filter,
                            )
                            continue
                        failures.append(f"{stream} {subject_filter}: {exc}")
                if failures:
                    raise RuntimeError("; ".join(failures))
            finally:
                await nc.close()

        asyncio.run(_purge())
    except Exception as exc:
        log.error("FATAL: Failed to purge JetStream session subjects for %s: %s", session_id, exc)
        raise


def check_wiring_complete(namespace: str, view: SessionPodView) -> tuple[bool, int, str | None]:
    """Check whether Node Agent wiring is complete for the observed session pods.

    Reads the wiring manifest, then judges the wiring proof each current pod
    in ``view`` carries: a proof counts only when it is ready for the active
    session and wiring generation and names that exact pod.

    Returns (complete, wired_count, progress_msg) where:
      - complete: True if every manifest node's pod carries ready proof
      - wired_count: number of current-generation ready proofs
      - progress_msg: a global progress message, or None

    Raises on a malformed, dirty, failed, or impossible proof.

    Pure query — no side effects.
    """
    from nodalarc.substrate.manifest_contract import (
        WiringManifestPayloadError,
        decode_wiring_manifest,
    )
    from nodalarc.substrate.wiring_status import decode_status, failed_status_summary

    v1 = _get_v1()
    manifest_cm = v1.read_namespaced_config_map(WIRING_MANIFEST_CONFIGMAP, namespace)
    try:
        manifest = decode_wiring_manifest(manifest_cm.data)
    except WiringManifestPayloadError as exc:
        if exc.stage == "missing":
            raise ValueError("topology wiring manifest payload is missing") from exc
        raise ValueError(f"topology wiring manifest payload is invalid: {exc}") from exc
    except ValueError as exc:
        raise ValueError(f"topology wiring manifest payload is invalid: {exc}") from exc

    expected_count = view.identity.expected_count
    if len(manifest.nodes) != expected_count:
        raise ValueError(
            f"topology wiring manifest has {len(manifest.nodes)} nodes, expected {expected_count}"
        )

    statuses = {}
    for pod in view.current:
        if pod.wiring_proof is None:
            continue
        status = decode_status(pod.wiring_proof)
        if canonical_node_id(status.node_id) != pod.node_id:
            raise ValueError(
                f"pod {pod.name!r} for node {pod.node_id!r} carries proof for {status.node_id!r}"
            )
        if status.pod_uid != pod.uid:
            raise ValueError(
                f"pod {pod.name!r} uid={pod.uid} carries proof for pod uid {status.pod_uid}"
            )
        statuses[status.node_id] = status
    if not statuses:
        return False, 0, None

    unknown = set(statuses) - set(manifest.nodes)
    if unknown:
        raise ValueError("wiring proof names unknown nodes: " + ", ".join(sorted(unknown)[:10]))

    current = {
        node_id: status
        for node_id, status in statuses.items()
        if status.session_id == manifest.session_id
        and status.wiring_generation == manifest.wiring_generation
    }
    failed = failed_status_summary(current, node_ids=manifest.nodes)
    if failed:
        raise ValueError(failed)

    ready_count = sum(
        1
        for node_id in manifest.nodes
        if (status := current.get(node_id)) is not None and status.ready_for(manifest)
    )
    return ready_count == expected_count, ready_count, None


def _canonical_hash_value(value: Any) -> Any:
    """Convert resolved runtime objects into deterministic JSON primitives."""
    if hasattr(value, "model_dump"):
        return _canonical_hash_value(value.model_dump(mode="json"))
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _canonical_hash_value(getattr(value, field.name)) for field in fields(value)
        }
    if hasattr(value, "_asdict"):
        return {str(k): _canonical_hash_value(v) for k, v in value._asdict().items()}
    if isinstance(value, Mapping):
        return {str(k): _canonical_hash_value(v) for k, v in sorted(value.items())}
    if isinstance(value, set | frozenset):
        items = [_canonical_hash_value(v) for v in value]
        return sorted(
            items, key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":"))
        )
    if isinstance(value, tuple | list):
        return [_canonical_hash_value(v) for v in value]
    return value


def compute_platform_hash(
    spec: dict,
    *,
    active_session: ResolvedRuntimeConfig | None = None,
    namespace: str = "nodalarc",
) -> str:
    """Hash resolved runtime truth for service restart detection.

    OME and Scheduler load session truth at startup. Any
    user-authored YAML field or referenced catalog asset that can affect runtime
    computation must therefore change this hash and trigger a platform-pod
    restart. Hashing the raw segment YAML is insufficient because a session can
    referenced orbit, node, terminal, constellation, site, or site-set files whose
    contents can change while the reference string stays fixed.

    The only excluded fields are operator-owned runtime lineage/context
    (``session.run_id`` and ``source_context``). Everything else comes from the
    resolver-owned runtime model and resolved assets.

    restart_platform_pods uses this hash as a Deployment annotation. A changed
    hash triggers a rolling restart so OME/Scheduler pick up the new session
    configuration and publish to the correct NATS subjects.

    Returns a hex digest string (SHA-256).
    """
    operator_session = _operator_session_config(
        spec,
        active_session,
        namespace=namespace,
        origin="operator.platform_hash",
    )
    canonical_obj = {
        # The resolved model carries every node's effective profile, so a
        # changed workload statement invalidates cached-session reuse exactly
        # like changed session truth.
        "resolved": operator_session.resolution.resolved.model_dump(
            mode="json",
            exclude={"source_context": True},
        ),
        "runtime_config": _proof_hash_fields(operator_session.proof),
    }
    canonical = json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def compute_runtime_hash(
    platform_hash: str,
    session_run_id: str,
    proof: RuntimeConfigProof | None = None,
    deployment_context: RuntimeDeploymentContext | None = None,
) -> str:
    """Hash platform config plus immutable runtime lineage for pod restarts."""
    if not platform_hash:
        raise ValueError("platform_hash is required")
    if not session_run_id:
        raise ValueError("session_run_id is required")
    payload: dict[str, Any] = {
        "platform_hash": platform_hash,
        "session_run_id": session_run_id,
    }
    if proof is not None:
        payload["runtime_config"] = _proof_hash_fields(proof)
    if deployment_context is not None:
        if deployment_context.session_run_id != session_run_id:
            raise ValueError("deployment_context has the wrong session run ID")
        payload["deployment_context"] = deployment_context.model_dump(mode="json")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


# ---------------------------------------------------------------------------
# SSH terminal access
# ---------------------------------------------------------------------------

TERMINAL_SSH_KEY_RESOURCE_NAME = "nodalarc-terminal-keys"


def _create_terminal_ssh_keys(
    v1: kubernetes.client.CoreV1Api,
    namespace: str,
    owner_ref: dict | None,
) -> None:
    """Ensure an ED25519 SSH keypair exists in a K8s Secret.

    The public key is mounted into session pods for SSH authorized_keys.
    The private key is read by the VS-API to SSH into pods for terminal proxy.
    Owner reference ties the Secret lifecycle to the ConstellationSpec CR —
    teardown deletes the Secret automatically.

    This function is intentionally create-if-missing. Reconciliation may refresh
    ConfigMaps for an already-running session, and that must not rotate terminal
    credentials underneath existing pods.
    """
    import subprocess
    import tempfile

    try:
        existing = v1.read_namespaced_secret(TERMINAL_SSH_KEY_RESOURCE_NAME, namespace)
        if _terminal_secret_reusable(existing, owner_ref):
            log.debug(
                "Terminal SSH keypair already exists (Secret: %s)", TERMINAL_SSH_KEY_RESOURCE_NAME
            )
            return
        raise RetryableSessionDependency(
            f"Existing {TERMINAL_SSH_KEY_RESOURCE_NAME} Secret is not owned by the current "
            "ConstellationSpec or is already deleting; waiting for Kubernetes garbage collection"
        )
    except kubernetes.client.rest.ApiException as e:
        if e.status != 404:
            raise

    with tempfile.TemporaryDirectory() as tmpdir:
        key_path = f"{tmpdir}/id_ed25519"
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-f", key_path, "-N", "", "-q"],
            check=True,
        )
        private_key = Path(key_path).read_text()
        public_key = Path(f"{key_path}.pub").read_text().strip()

    body = kubernetes.client.V1Secret(
        metadata=kubernetes.client.V1ObjectMeta(
            name=TERMINAL_SSH_KEY_RESOURCE_NAME,
            namespace=namespace,
            labels={"nodalarc.io/managed-by": "operator"},
            owner_references=[owner_ref] if owner_ref else None,
        ),
        string_data={
            "id_ed25519": private_key,
            "id_ed25519.pub": public_key,
        },
    )
    try:
        v1.create_namespaced_secret(namespace, body)
        log.info("Terminal SSH keypair created (Secret: %s)", TERMINAL_SSH_KEY_RESOURCE_NAME)
    except kubernetes.client.rest.ApiException as e:
        if e.status == 409:
            log.debug(
                "Terminal SSH keypair already exists after create race (Secret: %s)",
                TERMINAL_SSH_KEY_RESOURCE_NAME,
            )
        else:
            raise


def _terminal_secret_reusable(secret: Any, owner_ref: dict | None) -> bool:
    """Return True when an existing terminal Secret belongs to this CR.

    Reusing a still-owned Secret avoids rotating SSH keys during an ordinary
    reconcile. Reusing a Secret owned by a deleted/replaced CR is not safe: the
    Kubernetes garbage collector can remove it after new pods have already
    mounted the key.
    """
    metadata = getattr(secret, "metadata", None)
    if metadata is None:
        return False
    if getattr(metadata, "deletion_timestamp", None):
        return False
    if owner_ref is None:
        return True

    expected_uid = str(owner_ref.get("uid") or "")
    expected_name = str(owner_ref.get("name") or "")
    if not expected_uid or not expected_name:
        return False

    for ref in getattr(metadata, "owner_references", None) or []:
        ref_uid = str(getattr(ref, "uid", "") or "")
        ref_name = str(getattr(ref, "name", "") or "")
        if ref_uid == expected_uid and ref_name == expected_name:
            return True
    return False


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


# _spec_to_session_yaml and _build_area_assignment removed.
# The CRD carries spec.sessionFile — the Operator reads it directly.


def _create_or_update_configmap(
    v1: kubernetes.client.CoreV1Api,
    name: str,
    namespace: str,
    data: dict[str, str],
    owner_ref: dict | None,
) -> None:
    """Create or update a ConfigMap."""
    labels = {"nodalarc.io/managed-by": "operator"}

    body = kubernetes.client.V1ConfigMap(
        metadata=kubernetes.client.V1ObjectMeta(
            name=name,
            namespace=namespace,
            labels=labels,
            owner_references=[owner_ref] if owner_ref else None,
        ),
        data=data,
    )
    try:
        v1.create_namespaced_config_map(namespace, body)
    except kubernetes.client.rest.ApiException as e:
        if e.status == 409:  # Already exists — update
            v1.replace_namespaced_config_map(name, namespace, body)
        else:
            raise


def _create_session_configmaps(
    v1: kubernetes.client.CoreV1Api,
    resolved: ResolvedSession,
    session_yaml: str,
    catalog_upload: CatalogUploadSelection,
    deployment_context: RuntimeDeploymentContext,
    namespace: str,
    owner_ref: dict,
) -> None:
    """Create session-level ConfigMaps with segment session YAML."""
    data = build_runtime_session_config_data(
        resolved,
        session_yaml,
        catalog_upload,
        deployment_context,
    )
    _create_or_update_configmap(
        v1,
        RUNTIME_SESSION_CONFIGMAP,
        namespace,
        data,
        owner_ref,
    )
    log.debug("Created session-level ConfigMap")


def build_runtime_session_config_data(
    resolved: ResolvedSession,
    session_yaml: str,
    catalog_upload: CatalogUploadSelection,
    deployment_context: RuntimeDeploymentContext,
) -> dict[str, str]:
    """Return the exact mounted runtime inputs for one deployment identity."""
    if not isinstance(catalog_upload, CatalogUploadSelection):
        raise TypeError("catalog_upload must be a CatalogUploadSelection")
    session_run_id = require_resolved_session_run_id(resolved)
    mismatches = deployment_context.mounted_input_mismatches(
        run_id=session_run_id,
        selection=catalog_upload,
        root_yaml=session_yaml.encode("utf-8"),
    )
    if mismatches:
        raise ValueError(
            "deployment_context differs from the runtime session inputs: " + ", ".join(mismatches)
        )
    return {
        SESSION_YAML_FILENAME: session_yaml,
        SESSION_RUN_ID_FILENAME: session_run_id,
        CATALOG_UPLOAD_SELECTION_FILENAME: canonical_json_bytes(
            catalog_upload.model_dump(mode="json")
        ).decode("utf-8"),
        RUNTIME_DEPLOYMENT_CONTEXT_FILENAME: canonical_json_bytes(
            deployment_context.model_dump(mode="json")
        ).decode("utf-8"),
    }


def _create_pod_with_conflict_check(
    v1: kubernetes.client.CoreV1Api,
    pod: kubernetes.client.V1Pod,
    namespace: str,
    pod_name: str,
    pod_identity: SessionPodIdentity,
) -> None:
    """The one create/409 path every session pod uses."""
    try:
        v1.create_namespaced_pod(namespace, pod)
    except kubernetes.client.rest.ApiException as e:
        if e.status != 409:
            raise
        existing = v1.read_namespaced_pod(pod_name, namespace)
        if pod_identity.classify(existing) is PodClass.CURRENT:
            log.info("Pod %s already exists with the desired workload and run", pod_name)
            return
        deletion = delete_conflicting_pod(v1, namespace, existing, pod_identity)
        log.info(
            "Existing pod %s blocks creation: its run, owner or workload differs from "
            "the desired session; deletion %s, reconciliation reobserves",
            pod_name,
            deletion.outcome,
        )


def _create_workload_pod(
    v1: kubernetes.client.CoreV1Api,
    pod_name: str,
    namespace: str,
    node_id: str,
    node_type: str,
    plane: int | None,
    slot: int | None,
    gs_name: str | None,
    composed: Any,
    owner_ref: dict,
    pod_identity: SessionPodIdentity,
    target_node: str | None = None,
) -> None:
    """Create one explicitly selected workload pod.

    The composition was produced before any write; this function only
    assembles through the shared materializer and creates through the same
    conflict path as the built-in producer.
    """
    extra_labels: dict[str, str] = {}
    if plane is not None:
        extra_labels["nodalarc.io/plane"] = str(plane)
    if slot is not None:
        extra_labels["nodalarc.io/slot"] = str(slot)
    if gs_name:
        extra_labels["nodalarc.io/gs-name"] = gs_name
    pod = build_session_pod(
        pod_name=pod_name,
        namespace=namespace,
        node_id=node_id,
        role=node_type.replace("_", "-"),
        session_id=pod_identity.run_label,
        owner_ref=owner_ref,
        composition=composed.composition,
        selection_identity=pod_identity.selection_identity,
        tolerations=session_pod_tolerations(),
        terminal_access=composed.terminal_access,
        target_node=target_node,
        extra_labels=extra_labels,
    )
    _create_pod_with_conflict_check(v1, pod, namespace, pod_name, pod_identity)
