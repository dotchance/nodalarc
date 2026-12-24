# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Node Agent entry point — async NATS-native actor for netlink operations.

Runs as a DaemonSet on each K3s node. Connects to NATS IMMEDIATELY on
startup, then runs wiring in a thread pool executor. Progress publishes
to NATS in real-time (<10ms to VS-API) instead of through K8s ConfigMap
polling (2-3.5s latency).

Architecture:
  1. Connect to NATS (first act of life)
  2. Run wiring watcher in ThreadPoolExecutor (synchronous kernel work)
     - progress_fn publishes to NATS via loop.call_soon_threadsafe
  3. After first wiring pass: subscribe to request/reply subject
  4. Serve until SIGTERM/SIGINT

One event loop. One NATS connection. No daemon threads. No second loops.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import signal
import socket
import threading
import uuid
from pathlib import Path

import nats
from nodalarc.models.link_interfaces import NodeLinkInterfaces
from nodalarc.nats_channels import (
    NATS_CONNECT_OPTIONS,
    link_interfaces_subject,
    nats_url,
    node_agent_subject,
    wiring_progress_subject,
)
from nodalarc.substrate.manifest_contract import (
    WIRING_MANIFEST_CONFIGMAP,
    WiringManifest,
    decode_wiring_manifest,
)
from nodalarc.substrate.wiring_status import wiring_row

from node_agent import ops_events
from node_agent.command_contract import RuntimeFence, WriterEpochFloor
from node_agent.emulated_lan import emulated_lan_namespace_present
from node_agent.handlers import restore_access_neighbors
from node_agent.interface_watch import Following, InterfaceWatch
from node_agent.proof_delivery import kubelet_pods_dir
from node_agent.reconcile import (
    clean_and_verify_host_state,
    get_actual_nodalarc_interfaces,
    wiring_status_is_current,
)
from node_agent.server import DispatchGate, dispatch
from node_agent.wiring import (
    discover_expected_handles,
    execute_wiring,
    expected_local_nodes,
    write_wiring_status,
)
from node_agent.writer_lease_view import WriterLeaseView

log = logging.getLogger(__name__)

# How long the wiring watcher waits for a manifest change before it re-verifies
# the namespace handles of the manifest it serves.
_STEADY_STATE_CHECK_S = 5.0
# How long the first LIST of the Scheduler writer Lease may take at startup.
_WRITER_LEASE_FIRST_LIST_S = 60.0


def _running_in_k8s() -> bool:
    return bool(os.environ.get("KUBERNETES_SERVICE_HOST") or os.environ.get("NODE_NAME"))


def _require_host_ip_for_vxlan_capable_startup() -> None:
    """Validate the downward-API host IP before accepting any work."""
    if not _running_in_k8s():
        return
    host_ip = os.environ.get("HOST_IP", "").strip()
    if not host_ip:
        ops_events.spool_failure(
            code="STARTUP_HOST_IP_MISSING",
            message="HOST_IP env var is required for VXLAN-capable Node Agent startup",
            details={"node_name": os.environ.get("NODE_NAME", "")},
            session_id="",
        )
        raise RuntimeError("HOST_IP env var is required for VXLAN-capable Node Agent startup")
    try:
        ipaddress.ip_address(host_ip)
    except ValueError as exc:
        ops_events.spool_failure(
            code="STARTUP_HOST_IP_INVALID",
            message=f"HOST_IP env var is not a valid IP address: {host_ip!r}",
            details={"node_name": os.environ.get("NODE_NAME", ""), "host_ip": host_ip},
            session_id="",
        )
        raise RuntimeError(f"HOST_IP env var is not a valid IP address: {host_ip!r}") from exc


def _require_kubelet_pods_dir() -> None:
    """Validate the kubelet pods directory proof delivery writes into, before any work."""
    if not _running_in_k8s():
        return
    try:
        kubelet_pods_dir()
    except RuntimeError as exc:
        ops_events.spool_failure(
            code="STARTUP_KUBELET_PODS_DIR_INVALID",
            message=str(exc),
            details={"node_name": os.environ.get("NODE_NAME", "")},
            session_id="",
        )
        raise


async def _switch_off_ipv6_on_link_devices() -> None:
    """Give every link device an earlier Node Agent made the current IPv6 rule before serving
    (``reconcile.switch_off_ipv6_on_managed_devices``). Netlink runs in a worker thread, like
    every other netlink job in this process."""
    from node_agent.reconcile import switch_off_ipv6_on_managed_devices

    switched = await asyncio.to_thread(switch_off_ipv6_on_managed_devices)
    if switched:
        log.info(
            "IPv6 switched off on %d link devices made before this Node Agent: %s",
            len(switched),
            " ".join(switched),
        )


async def _require_exact_purge_counts() -> None:
    """Refuse to start on a kernel that does not count a transmit purge exactly: a long-delay
    stop would report a wrong untransmitted count (``qualification.check_purge_counts``).

    The check runs in a worker thread, like every other netlink job in this process: pyroute2's
    synchronous IPRoute runs its own event loop and refuses a thread whose loop is running."""
    from node_agent.qualification import check_purge_counts

    check = await asyncio.to_thread(check_purge_counts)
    if check.passed:
        log.info("Startup check passed: %s", check.line())
        return
    log.error("Startup check failed: %s", check.line())
    ops_events.spool_failure(
        code="STARTUP_PURGE_COUNT_INEXACT",
        message=check.line(),
        details={"node_name": os.environ.get("NODE_NAME", "")},
        session_id="",
    )
    raise SystemExit(f"Node Agent refused to start: {check.line()}")


def _require_writer_lease_observed(view: WriterLeaseView) -> None:
    if view.wait_listed(0):
        return
    ops_events.publish(
        level="critical",
        code="STARTUP_WRITER_LEASE_UNOBSERVED",
        message=(
            f"Node Agent could not list the Scheduler writer Lease within "
            f"{_WRITER_LEASE_FIRST_LIST_S:.0f} s; refusing NATS command subscription"
        ),
        session_id="",
        details={},
    )
    raise RuntimeError(
        "Scheduler writer Lease unobserved; the writer epoch floor is unknown, "
        "refusing NATS command subscription"
    )


def _require_ready_fence(fence: RuntimeFence) -> None:
    if fence.session_id and fence.wiring_generation:
        return
    ops_events.publish(
        level="critical",
        code="STARTUP_WIRING_IDENTITY_MISSING",
        message="Node Agent has no session_id/wiring_generation; refusing NATS command subscription",
        session_id="",
        details={
            "session_id_present": bool(fence.session_id),
            "wiring_generation_present": bool(fence.wiring_generation),
        },
    )
    raise RuntimeError("Node Agent wiring identity unavailable; refusing NATS command subscription")


async def main() -> None:
    from nodal.logging import configure as _configure_logging

    _configure_logging("nodal.arc.node_agent", nats_level=logging.INFO)

    parser = argparse.ArgumentParser(description="Nodal Arc Node Agent")
    parser.add_argument(
        "--platform-config",
        default="configs/platform.yaml",
        help="Path to platform configuration YAML",
    )
    args = parser.parse_args()

    hostname = socket.gethostname()

    # Init platform config — required for NATS URL and namespace resolution.
    # If this fails, the Node Agent cannot function. Spool durable evidence
    # before re-raising so pre-NATS startup failures are not logs-only.
    from nodalarc.platform_config import init_platform_config

    try:
        init_platform_config(Path(args.platform_config))
    except Exception as exc:
        ops_events.spool_failure(
            code="STARTUP_CONFIG_FAILED",
            message=f"Node Agent platform config failed: {exc}",
            details={"platform_config": args.platform_config},
            session_id="",
        )
        raise

    _require_host_ip_for_vxlan_capable_startup()
    _require_kubelet_pods_dir()
    await _require_exact_purge_counts()
    await _switch_off_ipv6_on_link_devices()

    log.info(
        "Node Agent starting [build=%s, node=%s]",
        os.environ.get("NODAL_BUILD", "dev"),
        hostname,
    )

    # -----------------------------------------------------------------------
    # Connect to NATS FIRST — the Node Agent is a NATS-native actor.
    # This connection is used for wiring progress, request/reply, and
    # substrate monitoring. One connection for the lifetime of the process.
    # -----------------------------------------------------------------------
    try:
        nc = await nats.connect(nats_url(), **NATS_CONNECT_OPTIONS)
    except Exception as exc:
        ops_events.spool_failure(
            code="STARTUP_NATS_FAILED",
            message=f"Node Agent NATS connection failed: {exc}",
            details={"nats_url": nats_url()},
            session_id="",
        )
        raise
    from nodal.logging import connect as _connect_logging

    await _connect_logging(nc)
    progress_subject = wiring_progress_subject(hostname)
    loop = asyncio.get_running_loop()
    await ops_events.init(nc, hostname=hostname, loop=loop)
    log.debug("NATS connected to %s as %s", nats_url(), hostname)

    # Synchronous progress publisher for the wiring thread.
    # The wiring thread is synchronous Python (kernel netlink work).
    # loop.call_soon_threadsafe schedules the async publish on the
    # main event loop without blocking or requiring a second loop.
    def _publish_progress(msg: str) -> None:
        payload = json.dumps({"node": hostname, "message": msg}).encode()
        loop.call_soon_threadsafe(
            lambda p=payload: asyncio.ensure_future(nc.publish(progress_subject, p))
        )

    # -----------------------------------------------------------------------
    # Shared state between wiring and request/reply server
    # -----------------------------------------------------------------------
    from node_agent.pid_discovery import NamespaceHandle

    shared_handles: dict[str, NamespaceHandle] = {}
    dispatch_gate = DispatchGate()
    # The Scheduler writer epoch floor lives as long as this process; every
    # fence built below shares it. It reads the writer Lease, which the wiring
    # watcher observes before the first wiring, so before any command is served.
    from nodalarc.platform_config import get_platform_config

    writer_lease_view = WriterLeaseView(get_platform_config().kubernetes_namespace)
    writer_floor = WriterEpochFloor(writer_lease_view.current)
    current_fence = RuntimeFence(session_id="", wiring_generation="", writer_floor=writer_floor)
    first_wiring_done = asyncio.Event()
    stop = threading.Event()

    # -----------------------------------------------------------------------
    # Interface watch — hears every router on this server turn its link
    # interfaces on and off, and publishes each node's state at every change.
    # -----------------------------------------------------------------------
    interface_states: asyncio.Queue[NodeLinkInterfaces] = asyncio.Queue()
    watch_failures: list[BaseException] = []

    def _interface_state_read(state: NodeLinkInterfaces) -> None:
        loop.call_soon_threadsafe(interface_states.put_nowait, state)

    def _interface_watch_failed(exc: BaseException) -> None:
        watch_failures.append(exc)
        stop.set()

    interface_watch = InterfaceWatch(
        hostname=hostname,
        report=_interface_state_read,
        turned_on=restore_access_neighbors,
        failed=_interface_watch_failed,
    )

    async def _publish_interface_states() -> None:
        # One at a time and acknowledged: a node's states reach the stream in the order they
        # happened, and the last one is what a restarted reader finds. A state that cannot be
        # stored ends this process; the next one reads every interface and publishes it.
        js = nc.jetstream()
        while True:
            state = await interface_states.get()
            await js.publish(
                link_interfaces_subject(state.session_id, state.node_id),
                state.model_dump_json().encode(),
            )

    # -----------------------------------------------------------------------
    # Wiring watcher — runs in thread pool executor (synchronous code).
    # Watches nodalarc-topology-wiring ConfigMap, executes wiring on change.
    # -----------------------------------------------------------------------
    def _wiring_watcher() -> None:
        nonlocal current_fence

        from node_agent import substrate_monitor as _substrate_monitor
        from node_agent.manifest_watch import ManifestWatch

        try:
            import kubernetes.client
            import kubernetes.config

            kubernetes.config.load_incluster_config()
        except Exception:
            log.info("Not running in K8s — wiring watcher disabled")
            loop.call_soon_threadsafe(first_wiring_done.set)
            return

        from nodalarc.platform_config import get_platform_config

        ns = get_platform_config().kubernetes_namespace
        v1 = kubernetes.client.CoreV1Api()
        manifest_watch = ManifestWatch(v1, ns, WIRING_MANIFEST_CONFIGMAP)
        manifest_watch.start()
        writer_lease_view.start(kubernetes.client.CoordinationV1Api())
        if not writer_lease_view.wait_listed(_WRITER_LEASE_FIRST_LIST_S):
            # No command may be admitted without the writer epoch floor: wake
            # main, which refuses to subscribe (_require_writer_lease_observed).
            manifest_watch.stop()
            loop.call_soon_threadsafe(first_wiring_done.set)
            return
        last_resource_version = ""
        # Whether the manifest last wired put members of an emulated LAN on
        # this server, so its emulated_lan namespace must exist.
        expect_emulated_lan = False
        # The observation the loop last acted on; waits resume from it.
        seen_version = 0
        # Whether this server was proven free of NodalArc devices since the
        # manifest was last present. False at start: devices an earlier Node
        # Agent left behind are cleaned with no manifest to announce them.
        cleaned_without_manifest = False

        def _wait(version: int) -> None:
            # Wake on the next manifest change, or after the steady-state
            # interval so the namespace handles are re-verified.
            manifest_watch.wait_for_change(version, _STEADY_STATE_CHECK_S)

        try:
            while not stop.is_set():
                state = manifest_watch.current(timeout=_STEADY_STATE_CHECK_S)
                if state is None:
                    continue
                seen_version = state.version
                try:
                    if not state.present:
                        if not cleaned_without_manifest:
                            log.info("No wiring manifest — cleaning kernel state")
                            # Dispatch stays closed: with no manifest this server
                            # serves no session, and a Scheduler still running
                            # must not create a device after the clean. The next
                            # manifest opens it.
                            cleaned_without_manifest = withdraw_and_clean(
                                dispatch_gate, shared_handles, interface_watch
                            )
                            last_resource_version = ""
                            expect_emulated_lan = False
                        _wait(seen_version)
                        continue
                    cleaned_without_manifest = False

                    cm = state.config_map
                    rv = state.resource_version

                    if rv == last_resource_version:
                        # Steady state: verify the shared handles still name the
                        # namespaces they were created for. A sandbox recreation
                        # invalidates a handle even though the pod persists; the
                        # kernel wiring died with the old namespace, so force a
                        # rewire of the current manifest.
                        stale = [
                            node_id
                            for node_id, handle in shared_handles.items()
                            if not _verify_handle(handle)
                        ]
                        if stale:
                            log.warning(
                                "Namespace handles invalidated for %s — rewiring current manifest",
                                ", ".join(sorted(stale)),
                            )
                            last_resource_version = ""
                            continue
                        # The emulated LANs on this server died with their
                        # namespace (removed by hand, or by anything else):
                        # rebuild them from the current manifest.
                        if expect_emulated_lan and not emulated_lan_namespace_present():
                            log.error(
                                "The emulated_lan namespace is gone — rewiring current manifest"
                            )
                            last_resource_version = ""
                            continue
                        _wait(seen_version)
                        continue

                    # New manifest detected. Handles are NOT withdrawn here:
                    # the transition is owned solely by perform_rewire (or the
                    # no-local/Case B terminal states below), and the fence flip
                    # below already rejects any request from the previous
                    # generation.
                    # The manifest model refuses an empty session_id or
                    # wiring_generation; both scope NATS subjects and fence commands.
                    manifest_model = decode_wiring_manifest(cm.data)
                    nodes = manifest_model.nodes
                    manifest_session_id = manifest_model.session_id
                    wiring_generation = manifest_model.wiring_generation
                    from nodalarc.nats_channels import sanitize_session_id

                    monitor_session_id = sanitize_session_id(manifest_session_id)
                    _substrate_monitor.set_identity(monitor_session_id, wiring_generation)
                    current_fence = RuntimeFence(
                        session_id=monitor_session_id,
                        wiring_generation=wiring_generation,
                        writer_floor=writer_floor,
                    )
                    log.info(
                        "Node Agent session_id=%s generation=%s (from wiring manifest)",
                        monitor_session_id,
                        wiring_generation,
                    )

                    if not nodes:
                        last_resource_version = rv
                        expect_emulated_lan = False
                        _wait(seen_version)
                        continue

                    _substrate_monitor.configure_required_measurements(
                        v1=v1,
                        namespace=ns,
                        hostname=hostname,
                        manifest=manifest_model,
                    )

                    # One validated handle set drives everything below. The
                    # expected-local set comes from the manifest, and discovery
                    # must COMPLETE before any conclusion is drawn or any kernel
                    # state is touched: an incomplete result (including any
                    # transient Kubernetes or CRI failure, or a manifest that
                    # changed underneath it) leaves the existing data plane
                    # untouched and returns to the manifest.
                    expected_local = expected_local_nodes(manifest_model)
                    if not expected_local:
                        # Its pods may have moved to other servers while this one
                        # kept running: the devices of their old links would
                        # answer on the same tunnels as the new ones.
                        log.info("Manifest places no pods on this node — cleaning kernel state")
                        if not withdraw_and_clean(dispatch_gate, shared_handles, interface_watch):
                            _wait(seen_version)
                            continue
                        dispatch_gate.resume()
                        loop.call_soon_threadsafe(first_wiring_done.set)
                        last_resource_version = rv
                        expect_emulated_lan = False
                        _wait(seen_version)
                        continue

                    handles = discover_expected_handles(
                        manifest_model,
                        ns,
                        expected_local,
                        superseded=lambda version=seen_version: manifest_watch.changed_since(
                            version
                        ),
                    )
                    if handles is None:
                        log.warning(
                            "Wiring pending: incomplete handle discovery — existing "
                            "kernel state left untouched; returning to the current manifest"
                        )
                        continue

                    # Case B: every local row names the exact live incarnation
                    # and every manifest node is ready — a true no-op. A session
                    # with emulated LANs also needs its emulated_lan namespace:
                    # current proof with the namespace gone (removed by hand, a
                    # server reboot) is not a verified state, so the rewire path
                    # rebuilds it.
                    local_emulated_lan = _has_local_emulated_lan(manifest_model, expected_local)
                    proven = wiring_status_is_current(v1, ns, manifest_model, handles)
                    if proven and local_emulated_lan and not emulated_lan_namespace_present():
                        log.error(
                            "Every local pod carries current proof but the emulated_lan "
                            "namespace is missing — rewiring"
                        )
                        proven = False
                    if proven:
                        log.info(
                            "Wiring verified — every local pod carries current proof "
                            "(%d local nodes), no-op",
                            len(handles),
                        )
                        if not replace_handles_when_idle(dispatch_gate, shared_handles, handles):
                            _wait(seen_version)
                            continue
                        interface_watch.follow(
                            following(manifest_model, monitor_session_id, handles)
                        )
                        loop.call_soon_threadsafe(first_wiring_done.set)
                        last_resource_version = rv
                        expect_emulated_lan = local_emulated_lan
                        _wait(seen_version)
                        continue

                    rewired = perform_rewire(
                        manifest_model,
                        ns,
                        handles,
                        expected_local,
                        shared_handles,
                        dispatch_gate,
                        interface_watch,
                        progress_fn=_publish_progress,
                    )
                    if rewired is None:
                        # Drain timed out: nothing was mutated and dispatch was
                        # restored. Retry the same manifest.
                        _wait(seen_version)
                        continue
                    interface_watch.follow(following(manifest_model, monitor_session_id, handles))
                    loop.call_soon_threadsafe(first_wiring_done.set)
                    last_resource_version = rv
                    expect_emulated_lan = local_emulated_lan

                except Exception as exc:
                    log.warning("Wiring watcher error: %s", exc)
                    _wait(seen_version)
        finally:
            manifest_watch.stop()

    interface_watch.start()
    interface_publisher = asyncio.create_task(_publish_interface_states())

    def _interface_publisher_done(task: asyncio.Task) -> None:
        if not task.cancelled() and (exc := task.exception()) is not None:
            _interface_watch_failed(exc)

    interface_publisher.add_done_callback(_interface_publisher_done)

    # Start wiring watcher in thread pool.
    wiring_task = loop.run_in_executor(None, _wiring_watcher)
    sub = None
    monitor_task = None
    try:
        # Wait for first wiring pass to complete before accepting requests.
        log.debug("Waiting for wiring to complete before accepting NATS requests...")
        await first_wiring_done.wait()
        log.debug("Wiring ready — %d namespace handles", len(shared_handles))
        _require_writer_lease_observed(writer_lease_view)
        _require_ready_fence(current_fence)

        # NATS subscribes only after the handles and runtime fence are ready.
        agent_subject = node_agent_subject(hostname)

        async def _handle_request(msg):
            try:
                response_bytes = await loop.run_in_executor(
                    None, dispatch, msg.data, shared_handles, current_fence, dispatch_gate
                )
                await msg.respond(response_bytes)
            except Exception as exc:
                log.error("Handler error: %s", exc, exc_info=True)
                from nodalarc.proto import node_agent_pb2

                await msg.respond(
                    node_agent_pb2.CommandFailureResponse(
                        success=False,
                        error_code=node_agent_pb2.NODE_AGENT_INTERNAL_ERROR,
                        error_message=f"handler error: {exc}",
                        dirty_kernel=True,
                    ).SerializeToString()
                )

        sub = await nc.subscribe(agent_subject, cb=_handle_request)
        log.debug("NodeAgent NATS listening on subject %s", agent_subject)

        # Start substrate status refresh monitor.
        from node_agent import substrate_monitor

        substrate_monitor.init(hostname)
        monitor_task = asyncio.create_task(substrate_monitor.monitor_loop(hostname))

        def _monitor_done(task: asyncio.Task) -> None:
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                log.critical(
                    "Substrate monitor stopped unexpectedly: %s",
                    exc,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
                stop.set()

        monitor_task.add_done_callback(_monitor_done)

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)

        await asyncio.to_thread(stop.wait)
        if monitor_task.done():
            monitor_task.result()
        if watch_failures:
            raise RuntimeError("the interface watch failed") from watch_failures[0]
    finally:
        log.info("Shutting down...")
        stop.set()
        if monitor_task is not None:
            monitor_task.cancel()
            await asyncio.gather(monitor_task, return_exceptions=True)
        try:
            # A running wiring pass still publishes progress on this loop.
            # Finish it before closing its NATS connection or the event loop.
            await wiring_task
            await asyncio.to_thread(interface_watch.stop)
            interface_publisher.cancel()
        finally:
            try:
                if sub is not None:
                    await sub.unsubscribe()
            finally:
                await nc.close()
        log.info("Node Agent stopped")


def perform_rewire(
    manifest_model: WiringManifest,
    namespace: str,
    handles: dict,
    expected_local: set[str],
    shared_handles: dict,
    dispatch_gate,
    interface_watch: InterfaceWatch,
    progress_fn=None,
) -> dict:
    """The one rewire transition, in its only legal order.

    stop/drain dispatch -> publish non-ready -> unfollow the interfaces and
    withdraw handles -> rebuild -> install handles -> publish ready -> resume
    dispatch. A dispatched batch can therefore never run against half-torn
    kernel state, the interface watch never acts on it, and ready proof is
    never visible while the host is being rebuilt. The caller follows the new
    interfaces afterward.

    A drain timeout mutates NOTHING: dispatch is restored and None is
    returned so the caller retries later — an in-flight mutation must never
    overlap a rebuild. Failure paths (failed wiring, failed ready-status
    write) leave dispatch CLOSED and handles withdrawn and raise; dispatch
    resumes only after ready status is successfully published.
    """
    if not dispatch_gate.drain():
        log.warning(
            "Dispatch drain timed out — an operation is still running; "
            "mutating nothing and retrying later"
        )
        dispatch_gate.resume()
        return None
    # Every proof of this pass names it. The pass removes every link of every
    # pod on this server, whichever pod it was started for, and the name is how
    # the Scheduler and the Operator learn that.
    wiring_pass = uuid.uuid4().hex
    try:
        write_wiring_status(
            {
                node_id: wiring_row(
                    node_id,
                    manifest_model,
                    pod_uid=handles[node_id].pod_uid,
                    sandbox_id=handles[node_id].sandbox_id,
                    netns_id=handles[node_id].netns_id,
                    wiring_pass=wiring_pass,
                    state="wiring",
                )
                for node_id in expected_local
            },
            handles,
            namespace=namespace,
        )
        interface_watch.unfollow()
        shared_handles.clear()

        actual = get_actual_nodalarc_interfaces()
        if not actual:
            log.info("No kernel state — wiring from scratch (%d nodes)", len(manifest_model.nodes))
        else:
            log.warning(
                "Kernel state diverged (%d interfaces) — cleaning and re-wiring",
                len(actual),
            )
        # The one host clean of this rewire, in both cases; it sends no delete
        # when the device group is empty.
        report = clean_and_verify_host_state()
        if not report.clean:
            # Wiring from scratch over residue, a failed delete or an
            # unverified host is refused; the failure path below keeps
            # dispatch closed and the watcher retries the manifest.
            log.error(
                "Host cleanup did not verify clean; not wiring over residue: %s",
                report.model_dump_json(),
            )
            raise RuntimeError(
                "host cleanup did not verify clean; not wiring over residue: "
                f"failed={list(report.failed)} remaining={list(report.remaining)} "
                f"verification_completed={report.verification_completed} "
                f"enumeration_error={report.enumeration_error!r} "
                f"verification_error={report.verification_error!r}"
            )
        log.info("Cleaned %d stale kernel interfaces", len(report.removed))

        statuses = execute_wiring(
            manifest_model,
            namespace=namespace,
            handles=handles,
            wiring_pass=wiring_pass,
            progress_fn=progress_fn,
        )

        ready_count = sum(1 for s in statuses.values() if s.status == "ready")
        failed_count = len(statuses) - ready_count
        log.info("Wiring complete: %d ready, %d failed", ready_count, failed_count)

        if failed_count:
            write_wiring_status(statuses, handles, namespace=namespace)
            raise RuntimeError(
                f"wiring failed for {failed_count} local node(s); not accepting requests"
            )

        shared_handles.update(handles)
        try:
            write_wiring_status(statuses, handles, namespace=namespace)
        except Exception:
            shared_handles.clear()
            raise
    except BaseException:
        # A destructive rewire failure leaves dispatch CLOSED and handles
        # withdrawn: the host may hold partial kernel state, and no runtime
        # mutation may run until a later pass publishes honest ready proof.
        log.error("Rewire failed — dispatch stays closed until a later pass succeeds")
        raise
    dispatch_gate.resume()
    return statuses


def following(manifest: WiringManifest, session_id: str, handles: dict) -> Following:
    """What the interface watch follows after a wiring pass: the link interfaces the manifest
    gives each local node."""
    return Following(
        session_id=session_id,
        wiring_generation=manifest.wiring_generation,
        handles=dict(handles),
        interfaces={
            node_id: tuple(interface.name for interface in manifest.nodes[node_id].gnd_interfaces)
            for node_id in handles
            if manifest.nodes[node_id].gnd_interfaces
        },
    )


def withdraw_and_clean(
    dispatch_gate, shared_handles: dict, interface_watch: InterfaceWatch
) -> bool:
    """Leave a server that wires no pod without a handle and without a NodalArc device.

    Dispatch is drained first, so no command in progress creates a device
    after the clean, and it is left closed: the caller opens it when commands
    may be answered again. False means the server is not proven clean and the
    caller must retry. A drain timeout touches nothing and restores dispatch.
    """
    if not dispatch_gate.drain():
        log.warning("Dispatch drain timed out — host cleanup deferred; retrying")
        dispatch_gate.resume()
        return False
    interface_watch.unfollow()
    shared_handles.clear()
    report = clean_and_verify_host_state()
    if not report.clean:
        log.error(
            "Host cleanup did not verify clean; dispatch stays closed, retrying on the next pass: %s",
            report.model_dump_json(),
        )
        return False
    log.info("Host cleanup verified clean: removed=%s", list(report.removed))
    return True


def replace_handles_when_idle(dispatch_gate, shared_handles: dict, new_handles: dict) -> bool:
    """Swap the shared handle map only when dispatch is fully drained.

    Wiring that is already current replaces the handle map without a rebuild,
    and the same rule applies as everywhere else: a request in flight must
    never observe a half-swapped map. On a drain timeout nothing is touched,
    dispatch is restored, and False is returned — the caller must not advance
    and must retry.
    """
    if not dispatch_gate.drain():
        log.warning("Dispatch drain timed out — handle swap deferred; retrying")
        dispatch_gate.resume()
        return False
    shared_handles.clear()
    shared_handles.update(new_handles)
    dispatch_gate.resume()
    return True


def _has_local_emulated_lan(manifest, expected_local: set[str]) -> bool:
    """Whether the manifest puts a member of any emulated LAN on this server."""
    return any(
        member.node_id in expected_local
        for spec in manifest.site_lans.values()
        for member in spec.members
    )


def _verify_handle(handle) -> bool:
    """Whether a shared handle still names the namespace it was created for."""
    from node_agent.pid_discovery import verify_handle

    return verify_handle(handle)


if __name__ == "__main__":
    asyncio.run(main())
