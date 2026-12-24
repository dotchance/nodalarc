# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Runtime identity and Linux interface naming helpers.

Runtime node IDs reach Kubernetes labels/pod names and Node Agent host
interfaces. This module owns the bounded names so the resolver can validate the
exact identifiers that privileged code will later use. No service should derive
host-interface names by truncating node IDs directly.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from typing import NamedTuple

from nodalarc.vxlan import VNI_MAX, VNI_MIN

K8S_LABEL_VALUE_MAX = 63
LINUX_IFNAME_MAX = 15
_RUNTIME_NODE_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")


def validate_runtime_node_id(node_id: str) -> None:
    """Fail if a runtime node ID cannot safely become a K8s label/pod name."""
    if len(node_id) > K8S_LABEL_VALUE_MAX:
        raise ValueError(
            f"runtime node_id {node_id!r} exceeds Kubernetes label value limit "
            f"({len(node_id)} > {K8S_LABEL_VALUE_MAX})"
        )
    if _RUNTIME_NODE_ID_RE.fullmatch(node_id) is None:
        raise ValueError(
            f"runtime node_id {node_id!r} must be lowercase DNS-label safe "
            "([a-z0-9-], no leading/trailing '-')"
        )


def terminal_host_name(node_id: str, ifname: str) -> str:
    """Host-side veth name of one terminal interface OME assigns per pass.

    The name comes from the terminal alone: the node and the name of its pod interface, as the
    wiring manifest states them. Nothing is read out of the interface name, so the host port of
    a station's terminal and of a space node's terminal are named the same way. Rejected
    alternative: a letter for the kind of node and the number cut from the interface name,
    which tied the host port to whether its node was a ground station or a satellite.
    """
    return _terminal_device("t", node_id, ifname)


class MediumNames(NamedTuple):
    """The two ends of the device pair in front of a terminal that can carry a long-delay link.
    What travels toward the terminal enters at ``inlet``, waits there for the light time, leaves
    at ``outlet`` and reaches the terminal's host port."""

    inlet: str
    outlet: str


def medium_host_names(node_id: str, ifname: str) -> MediumNames:
    """The device pair in front of one terminal, named from the terminal like its host port."""
    return MediumNames(
        inlet=_terminal_device("i", node_id, ifname), outlet=_terminal_device("o", node_id, ifname)
    )


def _terminal_device(kind: str, node_id: str, ifname: str) -> str:
    digest = hashlib.blake2s(f"{node_id}/{ifname}".encode(), digest_size=7).hexdigest()
    name = f"{kind}{digest}"
    if len(name) > LINUX_IFNAME_MAX:
        raise ValueError(f"internal interface-name budget error for {name!r}")
    return name


# The link group (IFLA_GROUP) every host-side device NodalArc creates carries.
# It is the only mark of ownership: host cleanup deletes the group's members
# and nothing else, whatever other devices are named.
MANAGED_HOST_DEVICE_GROUP = 0x4E415243


def vxlan_tunnel_name(vni: int) -> str:
    """The host-side tunnel device of a link between two servers, distinct for every VNI."""
    if isinstance(vni, bool) or not isinstance(vni, int) or not VNI_MIN <= vni <= VNI_MAX:
        raise ValueError(f"VNI out of range {VNI_MIN}..{VNI_MAX}: {vni!r}")
    return f"vx{vni:06x}"


# Every site-LAN bridge name starts with this prefix; the host firewall rule
# for site-LAN transit matches it.
SITE_LAN_BRIDGE_PREFIX = "sl"


def site_lan_bridge_name(vni: int) -> str:
    """Host bridge carrying one site's LAN segment on this host."""
    return f"{SITE_LAN_BRIDGE_PREFIX}{vni:08d}"


def site_lan_vxlan_name(vni: int) -> str:
    """Host VXLAN port joining this host's site-LAN bridge to peer hosts."""
    return f"sv{vni:08d}"


def site_lan_member_host_ifname(vni: int, member_index: int) -> str:
    """Host-side veth end (bridge port) for one site member pod."""
    if not 0 <= member_index <= 99:
        raise ValueError(f"site LAN member index out of range: {member_index}")
    return f"sm{vni:08d}{member_index:02d}"


def site_lan_member_pod_ifname(vni: int, member_index: int) -> str:
    """Transit name for the pod-side veth end before it becomes terr0."""
    if not 0 <= member_index <= 99:
        raise ValueError(f"site LAN member index out of range: {member_index}")
    return f"sp{vni:08d}{member_index:02d}"


def link_interface_mac(node_id: str, ifname: str) -> str:
    """The MAC address of a pod's link interface, the same on every host that computes it.

    Format: 02:XX:XX:XX:XX:XX, the five XX bytes from SHA-256 of ``node_id:ifname``; 02 sets the
    locally-administered bit. Every host derives the far end's address from the wiring manifest
    alone, which a static neighbor entry on a long-delay link needs. The derivation is not unique
    by construction, so a session's addresses are checked with ``duplicate_link_macs`` before it
    is wired.
    """
    digest = hashlib.sha256(f"{node_id}:{ifname}".encode()).digest()
    return f"02:{digest[0]:02x}:{digest[1]:02x}:{digest[2]:02x}:{digest[3]:02x}:{digest[4]:02x}"


def duplicate_link_macs(interfaces: Iterable[tuple[str, str]]) -> list[tuple[str, list[str]]]:
    """Every MAC address two or more of the ``(node_id, ifname)`` link interfaces would share,
    with the interfaces that share it; empty when every address is unique."""
    by_mac: dict[str, list[str]] = {}
    for node_id, ifname in interfaces:
        by_mac.setdefault(link_interface_mac(node_id, ifname), []).append(f"{node_id}/{ifname}")
    return sorted((mac, sorted(owners)) for mac, owners in by_mac.items() if len(owners) > 1)
