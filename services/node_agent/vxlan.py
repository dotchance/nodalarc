# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The tunnel of a link whose two pods run on different servers.

Each such link gets a VXLAN device of its own on each of its two servers (point to point, no
bridge, no broadcast domain):

    Host namespace:  vx<vni>  <-- tc mirred redirect, both ways -->  t<digest>
                     (the VXLAN endpoint)                            (the terminal's host port)
    Pod namespace:   the terminal's pod interface, the other end of the host port's veth pair

The host port and the pod interface exist from wiring and serve every link the terminal ever
carries. The tunnel lives in the host namespace, because the server's network card and routes are
there, and exists while the link does.

Existing resources under a link's names are never taken over. A creation
finds one of three states: nothing present, so it creates; a complete link
proven to be the requested one, so it reuses it (a Scheduler retry after a
lost acknowledgement); anything partial, conflicting or unprovable, so it
refuses and mutates nothing. The inventory covers the devices and the
ingress side of every host interface the link's redirects occupy.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass

from nodalarc.platform_config import get_platform_config
from nodalarc.runtime_naming import MANAGED_HOST_DEVICE_GROUP, vxlan_tunnel_name

from node_agent import kernel_verifier
from node_agent.ground_bridge import (
    PodEnd,
    _tc_mirred_remove,
    install_redirect_pair,
)
from node_agent.namespace_ops import (
    _get_host_ns_fd,
    _libc,
    _ns_lock,
    set_interface_admin,
    switch_off_host_ipv6,
)

log = logging.getLogger(__name__)

# Clone flag for setns
_CLONE_NEWNET = 0x40000000


@dataclass(frozen=True, slots=True)
class _LinkInventory:
    """What exists under a link's names: host devices and occupied ingress sides."""

    devices: frozenset[str]
    ingress: Mapping[str, str]  # host interface -> kind of the qdisc on its ingress parent

    @property
    def absent(self) -> bool:
        return not self.devices and not self.ingress

    def carries_redirect_side(self, name: str) -> bool:
        return self.ingress.get(name) == "ingress"

    def describe(self) -> tuple[str, ...]:
        """Evidence for a refusal; decides nothing."""
        lines = tuple(sorted(self.devices))
        lines += tuple(f"{name} ingress ({kind})" for name, kind in sorted(self.ingress.items()))
        return lines


def _inventory(ipr, *, devices: tuple[str, ...], ingress_of: tuple[str, ...]) -> _LinkInventory:
    found_devices = frozenset(name for name in devices if ipr.link_lookup(ifname=name))
    ingress: dict[str, str] = {}
    for name in ingress_of:
        found = ipr.link_lookup(ifname=name)
        if not found:
            continue
        kind = kernel_verifier.ingress_qdisc_kind(found[0])
        if kind is not None:
            ingress[name] = kind
    return _LinkInventory(devices=found_devices, ingress=ingress)


def _enter_host_namespace() -> None:
    import ctypes

    ret = _libc.setns(_get_host_ns_fd(), _CLONE_NEWNET)
    if ret != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"setns to host failed: {os.strerror(errno)}")


# ---------------------------------------------------------------------------
# Cross-node pass between two terminal interfaces: VXLAN from the local host port
# ---------------------------------------------------------------------------


def attach_cross_node_terminal(
    local_host_ifname: str,
    local_ip: str,
    remote_ip: str,
    vni: int,
    pod_end: PodEnd | None = None,
) -> None:
    """Connect this host's end of a cross-node pass, or reuse the proven one.

    The host port of the local terminal interface exists from wiring. A dedicated VXLAN
    carries it to the peer host and tc mirred redirects join the two, both ways. The
    inventory covers the tunnel and the ingress side of both interfaces, so an occupied
    local interface is refused before anything is created. The pod interface comes up
    when its admin state follows the link (``pod_end``).
    """
    from pyroute2 import IPRoute

    tunnel = vxlan_tunnel_name(vni)
    # The tunnel carries the emulated interface's full MTU, like the veths it joins.
    mtu = get_platform_config().veth_interface_mtu_bytes

    with _ns_lock:
        _enter_host_namespace()
        with IPRoute() as ipr:
            if not ipr.link_lookup(ifname=local_host_ifname):
                raise FileNotFoundError(f"cross-node terminal: {local_host_ifname} not found")
            found = _inventory(ipr, devices=(tunnel,), ingress_of=(tunnel, local_host_ifname))
            complete = (
                tunnel in found.devices
                and found.carries_redirect_side(tunnel)
                and found.carries_redirect_side(local_host_ifname)
            )
            proofs: tuple[kernel_verifier.Proof, ...] = ()
            if complete:
                proofs = (
                    kernel_verifier.prove_vxlan_device(
                        ipr, tunnel, vni=vni, local_ip=local_ip, remote_ip=remote_ip
                    ),
                    kernel_verifier.prove_link_mtu(ipr, tunnel, mtu=mtu),
                    kernel_verifier.prove_mirred_redirect(ipr, tunnel, local_host_ifname),
                    kernel_verifier.prove_mirred_redirect(ipr, local_host_ifname, tunnel),
                    # Host-side admin UP on the tunnel and the local host interface,
                    # the state creation sets below. Nothing host-side is configured
                    # on reuse; the pod interface's bring-UP further down runs on both
                    # paths.
                    kernel_verifier.prove_link_admin_up(ipr, tunnel),
                    kernel_verifier.prove_link_admin_up(ipr, local_host_ifname),
                    kernel_verifier.prove_host_ipv6_off(tunnel),
                    kernel_verifier.prove_host_ipv6_off(local_host_ifname),
                )
            reuse = kernel_verifier.reuse_or_refuse(
                subject=f"VNI {vni}",
                absent=found.absent,
                complete=complete,
                proofs=proofs,
                evidence=found.describe(),
            )
            if reuse:
                log.info(
                    "Cross-node terminal VNI=%d already complete and proven, reusing [%s]",
                    vni,
                    " ".join(found.describe()),
                )
            else:
                # Create VXLAN interface
                ipr.link(
                    "add",
                    ifname=tunnel,
                    kind="vxlan",
                    vxlan_id=vni,
                    vxlan_local=local_ip,
                    vxlan_group=remote_ip,
                    vxlan_port=get_platform_config().vxlan_udp_port,
                    vxlan_learning=False,
                    mtu=mtu,
                    group=MANAGED_HOST_DEVICE_GROUP,
                )
                switch_off_host_ipv6(tunnel)

                # Bring VXLAN and local host interface UP
                for name in (tunnel, local_host_ifname):
                    links = ipr.link_lookup(ifname=name)
                    if links:
                        ipr.link("set", index=links[0], state="up")
        if not reuse:
            # Bidirectional tc mirred redirect: VXLAN ↔ host-side interface
            install_redirect_pair(tunnel, local_host_ifname)

    if pod_end is not None:
        set_interface_admin(*pod_end, up=True)

    log.debug(
        "Attached cross-node terminal: %s ↔ VXLAN VNI=%d (%s→%s)",
        local_host_ifname,
        vni,
        local_ip,
        remote_ip,
    )


def detach_cross_node_terminal(
    local_host_ifname: str,
    vni: int,
    pod_end: PodEnd | None = None,
) -> None:
    """Disconnect this host's end of a cross-node pass.

    Brings the pod interface DOWN when its admin state follows the link (``pod_end``), removes
    the tc mirred redirect, brings the host port DOWN and destroys the VXLAN.
    """
    tunnel = vxlan_tunnel_name(vni)

    if pod_end is not None:
        try:
            set_interface_admin(*pod_end, up=False, must_exist=False)
        except Exception as exc:
            log.warning("Failed to down %s in ns(%d): %s", pod_end[1], pod_end[0], exc)
            raise

    with _ns_lock:
        _enter_host_namespace()
        try:
            # Remove tc mirred
            _tc_mirred_remove(tunnel)
            _tc_mirred_remove(local_host_ifname)

            from pyroute2 import IPRoute

            ipr = IPRoute()
            try:
                # Bring the host port DOWN (carrier drops on the pod interface)
                links = ipr.link_lookup(ifname=local_host_ifname)
                if links:
                    ipr.link("set", index=links[0], state="down")

                # Delete VXLAN
                links = ipr.link_lookup(ifname=tunnel)
                if links:
                    ipr.link("del", index=links[0])
            finally:
                ipr.close()
        except Exception as exc:
            log.warning("Cross-node terminal detach failed (VNI=%d): %s", vni, exc)
            raise

    log.debug("Detached cross-node terminal: %s, VNI=%d", local_host_ifname, vni)
