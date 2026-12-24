# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""MVP kernel postcondition verification for Node Agent operations."""

from __future__ import annotations

import socket
import struct
from dataclasses import dataclass, field
from typing import Any

from nodalarc.platform_config import get_platform_config
from nodalarc.runtime_naming import vxlan_tunnel_name
from nodalarc.substrate.queue_sizing import queue_limit_packets
from pyroute2.netlink.rtnl import TC_H_INGRESS, TC_H_ROOT

from node_agent.kernel_constants import (
    IFF_UP,
    MPLS_INPUT_ENABLED,
    NETEM_HANDLE,
    NUD_PERMANENT,
    SHAPER_CLASS_HANDLE,
    SHAPER_DEFAULT_CLASS,
    SHAPER_ROOT_HANDLE,
    mpls_input_sysctl,
)
from node_agent.namespace_ops import (
    _in_namespace,
    contact_of,
    host_ipv6_sysctl,
    in_host_namespace,
)
from node_agent.netem_plugin import latency_ns
from node_agent.tc_dump import interface_qdiscs
from node_agent.tc_units import (
    HtbClass,
    delay_ms_to_netem_ns,
    htb_burst_ticks,
    htb_class,
)


@dataclass(frozen=True)
class Proof:
    verified: bool
    summary: str
    evidence: tuple[str, ...] = field(default_factory=tuple)

    @staticmethod
    def ok(summary: str, *evidence: str) -> Proof:
        return Proof(True, summary, tuple(evidence))

    @staticmethod
    def fail(summary: str, *evidence: str) -> Proof:
        return Proof(False, summary, tuple(evidence))


def _link_rows(ipr, ifname: str) -> list[dict[str, Any]]:
    rows = []
    for idx in ipr.link_lookup(ifname=ifname):
        link = ipr.get_links(idx)[0]
        rows.append(
            {
                "ifname": ifname,
                "index": idx,
                "flags": int(link.get("flags", 0)),
                "operstate": link.get_attr("IFLA_OPERSTATE"),
                "raw": repr(link),
            }
        )
    return rows


def verify_pod_interface_exists(pid: int, ifname: str) -> Proof:
    def _op(ipr):
        return _link_rows(ipr, ifname)

    rows = _in_namespace(pid, _op)
    if not rows:
        return Proof.fail(f"pod interface {ifname} missing", f"pid={pid}")
    return Proof.ok(f"pod interface {ifname} exists", f"pid={pid}", rows[0]["raw"])


def verify_link_mac(pid: int, ifname: str, mac: str) -> Proof:
    """A pod interface carries the MAC address every host derives for it."""

    def _op(ipr):
        idx = ipr.link_lookup(ifname=ifname)
        return ipr.get_links(idx[0])[0].get_attr("IFLA_ADDRESS") if idx else None

    observed = _in_namespace(pid, _op)
    if observed is None:
        return Proof.fail(f"pod interface {ifname} missing", f"pid={pid}")
    if observed.lower() != mac.lower():
        return Proof.fail(
            f"MAC address mismatch on {ifname}", f"expected={mac}", f"observed={observed}"
        )
    return Proof.ok(f"MAC address of {ifname} is {mac}", f"pid={pid}")


def verify_static_neighbors(
    pid: int, ifname: str, lladdr: str, addresses: tuple[str, ...]
) -> Proof:
    """Each address is a permanent neighbor entry on the pod interface, at ``lladdr``."""

    def _op(ipr):
        idx = ipr.link_lookup(ifname=ifname)
        if not idx:
            return None
        rows = {}
        for family in (socket.AF_INET, socket.AF_INET6):
            for entry in ipr.get_neighbours(family=family, ifindex=idx[0]):
                rows[entry.get_attr("NDA_DST")] = (entry.get_attr("NDA_LLADDR"), entry["state"])
        return rows

    rows = _in_namespace(pid, _op)
    if rows is None:
        return Proof.fail(f"pod interface {ifname} missing", f"pid={pid}")
    wrong = []
    for address in addresses:
        found = rows.get(address)
        if found is None:
            wrong.append(f"{address}: absent")
            continue
        observed_lladdr, state = found
        if (observed_lladdr or "").lower() != lladdr.lower() or not state & NUD_PERMANENT:
            wrong.append(f"{address}: lladdr={observed_lladdr} state={state:#x}")
    if wrong:
        return Proof.fail(
            f"static neighbors wrong on {ifname}", f"expected lladdr={lladdr}", *wrong
        )
    return Proof.ok(
        f"static neighbors on {ifname}", f"lladdr={lladdr}", *(f"dst={a}" for a in addresses)
    )


def verify_static_neighbors_absent(pid: int, ifname: str, addresses: tuple[str, ...]) -> Proof:
    """No address keeps a permanent neighbor entry on the pod interface: the pins of a
    long-delay access link's last peer are gone."""

    def _op(ipr):
        idx = ipr.link_lookup(ifname=ifname)
        if not idx:
            return None
        rows = {}
        for family in (socket.AF_INET, socket.AF_INET6):
            for entry in ipr.get_neighbours(family=family, ifindex=idx[0]):
                rows[entry.get_attr("NDA_DST")] = entry["state"]
        return rows

    rows = _in_namespace(pid, _op)
    if rows is None:
        return Proof.fail(f"pod interface {ifname} missing", f"pid={pid}")
    pinned = [address for address in addresses if rows.get(address, 0) & NUD_PERMANENT]
    if pinned:
        return Proof.fail(f"static neighbors left on {ifname}", *pinned)
    return Proof.ok(f"no static neighbors on {ifname}", *(f"dst={a}" for a in addresses))


def verify_mpls_input(pid: int, ifname: str) -> Proof:
    """Read a pod interface's MPLS input switch back from the kernel.

    The switch lives under the pod namespace's own sysctl tree, so the read
    happens inside that namespace. An unreadable switch is not evidence of
    anything and fails with the error kept.
    """
    key = mpls_input_sysctl(ifname)
    path = "/proc/sys/" + key.replace(".", "/")

    def _read(_ipr) -> str:
        with open(path, encoding="ascii") as handle:
            return handle.read().strip()

    try:
        observed = _in_namespace(pid, _read)
    except OSError as exc:
        return Proof.fail(
            f"mpls input unreadable on {ifname}",
            f"device={ifname}",
            f"key={key}",
            f"error={exc.strerror or exc}",
        )
    if observed != MPLS_INPUT_ENABLED:
        return Proof.fail(
            f"mpls input disabled on {ifname}",
            f"device={ifname}",
            f"key={key}",
            f"expected={MPLS_INPUT_ENABLED}",
            f"observed={observed}",
        )
    return Proof.ok(
        f"mpls input enabled on {ifname}",
        f"device={ifname}",
        f"key={key}",
        f"observed={observed}",
    )


def prove_host_ipv6_off(ifname: str) -> Proof:
    """A link device in the server namespace has IPv6 switched off
    (``namespace_ops.switch_off_host_ipv6``). The caller's thread is in the server namespace."""
    try:
        value = host_ipv6_sysctl(ifname).read_text().strip()
    except FileNotFoundError:
        return Proof.fail(f"host interface {ifname} has no IPv6 setting here")
    if value != "1":
        return Proof.fail(
            f"host interface {ifname} has IPv6 on", f"device={ifname}", f"disable_ipv6={value}"
        )
    return Proof.ok(f"host interface {ifname} has IPv6 off")


def verify_host_interface_state(ifname: str, *, admin_up: bool | None = None) -> Proof:
    def _op(ipr):
        return _link_rows(ipr, ifname), prove_host_ipv6_off(ifname)

    rows, ipv6 = in_host_namespace(_op)
    if not rows:
        return Proof.fail(f"host interface {ifname} missing")
    if not ipv6.verified:
        return ipv6
    flags = rows[0]["flags"]
    is_up = bool(flags & IFF_UP)
    if admin_up is not None and is_up != admin_up:
        want = "UP" if admin_up else "DOWN"
        got = "UP" if is_up else "DOWN"
        return Proof.fail(
            f"host interface {ifname} admin state mismatch",
            f"expected={want}",
            f"actual={got}",
            rows[0]["raw"],
        )
    return Proof.ok(f"host interface {ifname} state verified", rows[0]["raw"])


def host_interface_is_up(ifname: str) -> bool:
    """The admin state of a host interface now; a missing one is not up."""
    rows = in_host_namespace(lambda ipr: _link_rows(ipr, ifname))
    return bool(rows) and bool(rows[0]["flags"] & IFF_UP)


def verify_host_interface_absent(ifname: str) -> Proof:
    def _op(ipr):
        return _link_rows(ipr, ifname)

    rows = in_host_namespace(_op)
    if rows:
        return Proof.fail(f"host interface {ifname} still exists", rows[0]["raw"])
    return Proof.ok(f"host interface {ifname} absent")


def _qdisc_rows(ipr, ifname: str) -> list[dict[str, Any]]:
    idxs = ipr.link_lookup(ifname=ifname)
    if not idxs:
        raise FileNotFoundError(f"Interface {ifname} not found")
    rows = []
    for qdisc in interface_qdiscs(idxs[0]):
        rows.append(
            {
                "kind": qdisc.get_attr("TCA_KIND"),
                "handle": qdisc["handle"],
                "parent": qdisc["parent"],
                "options": qdisc.get_attr("TCA_OPTIONS"),
                "raw": repr(qdisc),
            }
        )
    return rows


def _shaper_netem(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The netem qdisc the mutator installs: handle 10: under HTB class 1:1."""
    for row in rows:
        if (
            row["kind"] == "netem"
            and row["handle"] == NETEM_HANDLE
            and row["parent"] == SHAPER_CLASS_HANDLE
        ):
            return row
    return None


def _medium_netem(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The netem qdisc in front of a long-delay end: the root of its medium's inlet."""
    for row in rows:
        if row["kind"] == "netem" and row["handle"] == NETEM_HANDLE and row["parent"] == TC_H_ROOT:
            return row
    return None


def _shaper_root_default_class(root: dict[str, Any]) -> int | None:
    """The default class of the HTB shaper root, from its TCA_HTB_INIT options."""
    options = root["options"]
    if options is None:
        return None
    init = options.get_attr("TCA_HTB_INIT")
    if init is None or "defcls" not in init:
        return None
    return init["defcls"]


def _netem_limit(netem: dict[str, Any]) -> int | None:
    """The limit field of netem's TCA_OPTIONS, in packets."""
    options = netem["options"]
    if options is None or "limit" not in options:
        return None
    limit = options["limit"]
    return limit if isinstance(limit, int) else None


def _shaper_class(ipr, ifname: str) -> tuple[HtbClass | None, list[str]]:
    """HTB class 1:1 on an interface as the kernel reports it, with its raw evidence.

    Rates are bytes per second; HTB reports rates of 2**32 bytes per second and
    above in TCA_HTB_RATE64 and TCA_HTB_CEIL64. Bursts are the scheduler ticks
    HTB carries them in.
    """
    idxs = ipr.link_lookup(ifname=ifname)
    if not idxs:
        raise FileNotFoundError(f"Interface {ifname} not found")
    evidence: list[str] = []
    observed: HtbClass | None = None
    for tclass in ipr.get_classes(index=idxs[0]):
        evidence.append(repr(tclass))
        if tclass["handle"] != SHAPER_CLASS_HANDLE or tclass.get_attr("TCA_KIND") != "htb":
            continue
        options = tclass.get_attr("TCA_OPTIONS")
        parms = options.get_attr("TCA_HTB_PARMS")
        rate64 = options.get_attr("TCA_HTB_RATE64")
        ceil64 = options.get_attr("TCA_HTB_CEIL64")
        observed = HtbClass(
            rate=int(rate64) if rate64 else int(parms["rate"]),
            ceil=int(ceil64) if ceil64 else int(parms["ceil"]),
            burst=int(parms["buffer"]),
            cburst=int(parms["cbuffer"]),
            quantum=int(parms["quantum"]),
        )
    return observed, evidence


def _prove_rate(
    rows: list[dict[str, Any]],
    observed: HtbClass | None,
    class_evidence: list[str],
    *,
    where: str,
    rate_mbps: float,
    evidence: list[str],
) -> Proof | None:
    """A failed proof when HTB class 1:1 is not the class commanded for
    ``rate_mbps`` (rate, ceiling, bursts and quantum); else None."""
    roots = [row for row in rows if row["kind"] == "htb" and row["handle"] == SHAPER_ROOT_HANDLE]
    if not roots:
        return Proof.fail(f"missing htb shaper root on {where}", *evidence)
    default_class = _shaper_root_default_class(roots[0])
    if default_class != SHAPER_DEFAULT_CLASS:
        return Proof.fail(
            f"htb shaper root on {where} does not send traffic to its rate class",
            f"expected_default_class={SHAPER_DEFAULT_CLASS}",
            f"actual_default_class={default_class}",
            *evidence,
        )
    if observed is None:
        return Proof.fail(f"missing htb rate class on {where}", *evidence, *class_evidence)
    commanded = htb_class(rate_mbps, get_platform_config().veth_interface_mtu_bytes)
    expected = HtbClass(
        rate=commanded.rate,
        ceil=commanded.ceil,
        burst=htb_burst_ticks(commanded.rate, commanded.burst),
        cburst=htb_burst_ticks(commanded.ceil, commanded.cburst),
        quantum=commanded.quantum,
    )
    for name in HtbClass._fields:
        if getattr(observed, name) != getattr(expected, name):
            return Proof.fail(
                f"htb {name} mismatch on {where}",
                f"expected_{name}={getattr(expected, name)}",
                f"actual_{name}={getattr(observed, name)}",
                *evidence,
                *class_evidence,
            )
    return None


def verify_qdisc(pid: int, ifname: str, *, delay_ms: float, transmit_mbps: float) -> Proof:
    """Prove a pod interface's egress: transmit rate, netem delay and netem queue limit."""

    def _op(ipr):
        rows = _qdisc_rows(ipr, ifname)
        observed, class_evidence = _shaper_class(ipr, ifname)
        return rows, observed, class_evidence

    try:
        rows, observed, class_evidence = _in_namespace(pid, _op)
    except Exception as exc:
        return Proof.fail(f"qdisc proof failed for {ifname}", f"pid={pid}", str(exc))

    evidence = [f"pid={pid}", f"ifname={ifname}", *(row["raw"] for row in rows)]
    if not any(row["kind"] == "htb" and row["handle"] == SHAPER_ROOT_HANDLE for row in rows):
        return Proof.fail(f"missing htb shaper on {ifname}", *evidence)
    limit = queue_limit_packets(transmit_mbps=transmit_mbps, delay_ms=delay_ms)
    failed = _prove_delay_queue(
        _shaper_netem(rows), where=ifname, delay_ms=delay_ms, limit=limit, evidence=evidence
    )
    if failed is not None:
        return failed
    failed = _prove_rate(
        rows,
        observed,
        class_evidence,
        where=ifname,
        rate_mbps=transmit_mbps,
        evidence=evidence,
    )
    if failed is not None:
        return failed

    return Proof.ok(
        f"qdisc verified on {ifname}",
        f"delay_ns={delay_ms_to_netem_ns(delay_ms)}",
        *evidence,
    )


def _prove_delay_queue(
    netem: dict[str, Any] | None,
    *,
    where: str,
    delay_ms: float,
    limit: int,
    evidence: list[str],
) -> Proof | None:
    """A failed proof of a netem delay queue, or None when it holds the commanded delay and
    limit."""
    if netem is None:
        return Proof.fail(f"missing netem qdisc on {where}", *evidence)
    # Netem keeps the delay in nanoseconds and reports it back unchanged in its
    # 64-bit attribute, so the proof compares the commanded nanoseconds exactly.
    expected_delay_ns = delay_ms_to_netem_ns(delay_ms)
    actual_delay_ns = latency_ns(netem["options"])
    if actual_delay_ns is None:
        return Proof.fail(f"cannot read netem delay for {where}", *evidence)
    if actual_delay_ns != expected_delay_ns:
        return Proof.fail(
            f"netem delay mismatch on {where}",
            f"expected_ns={expected_delay_ns}",
            f"actual_ns={actual_delay_ns}",
            *evidence,
        )
    actual_limit = _netem_limit(netem)
    if actual_limit != limit:
        return Proof.fail(
            f"netem limit mismatch on {where}",
            f"expected_packets={limit}",
            f"actual_packets={actual_limit}",
            *evidence,
        )
    return None


# The explicit pfifo leaf of a long-delay transmitter's rate class (namespace_ops).
_TRANSMIT_LEAF_HANDLE = 0x00140000


def verify_long_delay_transmit(
    pid: int, ifname: str, *, transmit_mbps: float, leaf: bool = True
) -> Proof:
    """Prove a long-delay end's transmitting pod interface: the terminal's rate and no delay
    queue (its direction's delay is on the receiving side), and while its contact is prepared or
    open (``leaf``), the rate class's explicit leaf that a stop purges. After a stop the leaf is
    gone."""

    def _op(ipr):
        rows = _qdisc_rows(ipr, ifname)
        observed, class_evidence = _shaper_class(ipr, ifname)
        return rows, observed, class_evidence

    try:
        rows, observed, class_evidence = _in_namespace(pid, _op)
    except Exception as exc:
        return Proof.fail(f"transmit proof failed for {ifname}", f"pid={pid}", str(exc))
    evidence = [f"pid={pid}", f"ifname={ifname}", *(row["raw"] for row in rows)]
    if any(row["kind"] == "netem" for row in rows):
        return Proof.fail(f"a delay queue on long-delay transmitter {ifname}", *evidence)
    failed = _prove_rate(
        rows, observed, class_evidence, where=ifname, rate_mbps=transmit_mbps, evidence=evidence
    )
    if failed is not None:
        return failed
    has_leaf = any(
        row["kind"] == "pfifo"
        and row["handle"] == _TRANSMIT_LEAF_HANDLE
        and row["parent"] == SHAPER_CLASS_HANDLE
        for row in rows
    )
    if has_leaf != leaf:
        return Proof.fail(
            f"long-delay transmitter {ifname} "
            + ("lacks its rate class's leaf" if leaf else "still holds its purged leaf"),
            *evidence,
        )
    return Proof.ok(f"long-delay transmit shaping verified on {ifname}", *evidence)


def verify_transmit_queue_empty(pid: int, ifname: str) -> Proof:
    """Prove a stopped long-delay transmitter holds nothing to transmit: its root qdisc is
    empty."""

    def _op(ipr):
        rows = _qdisc_rows(ipr, ifname)
        return [row for row in rows if row["parent"] == TC_H_ROOT]

    try:
        roots = _in_namespace(pid, _op)
    except Exception as exc:
        return Proof.fail(f"transmit queue proof failed for {ifname}", f"pid={pid}", str(exc))
    evidence = [f"pid={pid}", f"ifname={ifname}", *(row["raw"] for row in roots)]
    if len(roots) != 1:
        return Proof.fail(f"{ifname} has {len(roots)} root qdiscs", *evidence)
    from node_agent import loss

    held = _in_namespace(pid, lambda ipr: loss.root_counts(ipr, ifname)).held
    if held:
        return Proof.fail(f"{ifname} still holds {held} packets to transmit", *evidence)
    return Proof.ok(f"nothing left to transmit on {ifname}", *evidence)


def verify_medium(inlet: str, outlet: str, *, delay_ms: float, limit: int) -> Proof:
    """Prove the medium in front of a long-delay end: both its devices on, and the delay of the
    direction the end receives in a queue of the limit sized for it."""

    def _op(ipr):
        states = [(name, _link_rows(ipr, name)) for name in (inlet, outlet)]
        return states, _qdisc_rows(ipr, inlet)

    try:
        states, rows = in_host_namespace(_op)
    except Exception as exc:
        return Proof.fail(f"medium proof failed for {inlet}", str(exc))
    evidence = [f"inlet={inlet}", f"outlet={outlet}", *(row["raw"] for row in rows)]
    off = [name for name, links in states if not links or not links[0]["flags"] & IFF_UP]
    if off:
        return Proof.fail(f"the medium of {inlet} is not on: {', '.join(off)}", *evidence)
    netem = _medium_netem(rows)
    failed = _prove_delay_queue(
        netem, where=f"host/{inlet}", delay_ms=delay_ms, limit=limit, evidence=evidence
    )
    if failed is not None:
        return failed
    return Proof.ok(
        f"medium verified on host/{inlet}",
        f"delay_ns={delay_ms_to_netem_ns(delay_ms)}",
        f"limit={limit}",
        *evidence,
    )


def medium_delay_ms(inlet: str) -> float:
    """The delay the medium in front of a long-delay end holds, in ms; 0 when it holds none or is
    gone."""

    def _op(ipr):
        if not ipr.link_lookup(ifname=inlet):
            return None
        return _medium_netem(_qdisc_rows(ipr, inlet))

    netem = in_host_namespace(_op)
    if netem is None:
        return 0.0
    delay_ns = latency_ns(netem["options"])
    if delay_ns is None:
        raise RuntimeError(f"cannot read the delay of the medium {inlet}")
    return delay_ns / 1_000_000.0


def verify_contact(inlet: str, contact_id: str) -> Proof:
    """Prove the contact a long-delay end carries."""
    try:
        carried = contact_of(inlet)
    except Exception as exc:
        return Proof.fail(f"contact proof failed for {inlet}", str(exc))
    evidence = (f"inlet={inlet}", f"contact={carried}", f"expected={contact_id}")
    if carried != contact_id:
        return Proof.fail(f"host/{inlet} carries another contact", *evidence)
    return Proof.ok(f"contact verified on host/{inlet}", *evidence)


def verify_receive_shaping(host_ifname: str, *, receive_mbps: float) -> Proof:
    """Prove a pod interface's ingress rate on the host-side veth that feeds it."""

    def _op(ipr):
        rows = _qdisc_rows(ipr, host_ifname)
        observed, class_evidence = _shaper_class(ipr, host_ifname)
        return rows, observed, class_evidence

    try:
        rows, observed, class_evidence = in_host_namespace(_op)
    except Exception as exc:
        return Proof.fail(f"receive shaping proof failed for {host_ifname}", str(exc))
    evidence = [f"host_ifname={host_ifname}", *(row["raw"] for row in rows)]
    failed = _prove_rate(
        rows,
        observed,
        class_evidence,
        where=f"host/{host_ifname}",
        rate_mbps=receive_mbps,
        evidence=evidence,
    )
    if failed is not None:
        return failed
    return Proof.ok(
        f"receive shaping verified on host/{host_ifname}",
        f"receive_mbps={receive_mbps}",
        *evidence,
    )


def linkinfo_attrs(raw_link) -> dict[str, Any]:
    linkinfo = raw_link.get_attr("IFLA_LINKINFO")
    if not linkinfo:
        return {}
    attrs = {}
    for name, value in linkinfo.get("attrs", []):
        attrs[name] = value
    data = attrs.get("IFLA_INFO_DATA")
    if isinstance(data, dict):
        for name, value in data.get("attrs", []):
            attrs[name] = value
    return attrs


# --- Lock-free proof primitives -------------------------------------------
#
# Each primitive proves one fact through an IPRoute the caller already holds
# in the right namespace. They take no lock, so creation can prove an
# existing link while it holds _ns_lock, and the locked verify_* wrappers
# below serve every other caller. One implementation of each proof.

# TCA_MIRRED_PARMS.eaction for "redirect to egress of ifindex".
_TCA_EGRESS_REDIR = 1
# NETNSA_NSID the kernel answers when it has assigned no id to a namespace.
_NETNSID_UNASSIGNED = 0xFFFFFFFF


def link_attrs(ipr, ifname: str):
    """The link message for ``ifname``, or None when it does not exist."""
    idxs = ipr.link_lookup(ifname=ifname)
    if not idxs:
        return None
    return ipr.get_links(idxs[0])[0]


@dataclass(frozen=True, slots=True)
class PodVethEnd:
    """What a pod namespace holds under a link's interface name."""

    ifindex: int
    kind: str | None
    peer_ifindex: int | None
    mtu: int | None


def pod_veth_end(pid: int, ifname: str) -> PodVethEnd | None:
    """Read the pod end of a link before any host-namespace work.

    Entering the pod namespace takes the same non-reentrant lock the host
    work holds, so a caller reads the pod end first and proves it against
    the host device afterwards.
    """

    def _read(ns_ipr):
        link = link_attrs(ns_ipr, ifname)
        if link is None:
            return None
        return PodVethEnd(
            ifindex=int(link["index"]),
            kind=linkinfo_attrs(link).get("IFLA_INFO_KIND"),
            peer_ifindex=link.get_attr("IFLA_LINK"),
            mtu=link.get_attr("IFLA_MTU"),
        )

    return _in_namespace(pid, _read)


def prove_vxlan_device(ipr, vxlan_if: str, *, vni: int, local_ip: str, remote_ip: str) -> Proof:
    """The tunnel device exists and carries exactly the requested endpoints."""
    link = link_attrs(ipr, vxlan_if)
    if link is None:
        return Proof.fail(f"VXLAN {vxlan_if} missing", f"vni={vni}")
    attrs = linkinfo_attrs(link)
    evidence = (f"ifname={vxlan_if}", f"vni={vni}", repr(link))
    if attrs.get("IFLA_INFO_KIND") != "vxlan":
        return Proof.fail(f"{vxlan_if} is not vxlan", *evidence)
    checks = {
        "IFLA_VXLAN_ID": vni,
        "IFLA_VXLAN_LOCAL": local_ip,
        "IFLA_VXLAN_GROUP": remote_ip,
        "IFLA_VXLAN_PORT": get_platform_config().vxlan_udp_port,
    }
    for key, expected in checks.items():
        actual = attrs.get(key)
        if actual != expected:
            return Proof.fail(
                f"VXLAN {vxlan_if} {key} mismatch",
                f"expected={expected}",
                f"actual={actual}",
                *evidence,
            )
    return Proof.ok(f"VXLAN {vxlan_if} verified", *evidence[:2])


def netnsid_of(ipr, ns_fd: int) -> int | None:
    """The id this namespace's kernel view assigns to the namespace behind ``ns_fd``.

    None when the kernel has assigned none, which means no device here has a
    peer in that namespace.
    """
    from pyroute2.netlink import NLM_F_ACK, NLM_F_REQUEST
    from pyroute2.netlink.rtnl import RTM_GETNSID
    from pyroute2.netlink.rtnl.nsidmsg import nsidmsg

    msg = nsidmsg()
    msg["attrs"] = [("NETNSA_FD", ns_fd)]
    msg["header"]["type"] = RTM_GETNSID
    msg["header"]["flags"] = NLM_F_REQUEST | NLM_F_ACK
    for reply in ipr.nlm_request_batch([msg]):
        nsid = reply.get_attr("NETNSA_NSID")
        if nsid is None or nsid == _NETNSID_UNASSIGNED:
            return None
        return int(nsid)
    return None


def prove_veth_peer(ipr, host_ifname: str, *, peer_ns_fd: int, peer_ifindex: int) -> Proof:
    """The host veth's peer is the given interface in the given namespace.

    The kernel names the peer namespace on the link (IFLA_LINK_NETNSID) and
    the peer's index inside it (IFLA_LINK); both must match the namespace
    behind ``peer_ns_fd`` and ``peer_ifindex``. Index numbers alone prove
    nothing, since they are local to each namespace.

    The link is read first: the kernel assigns the peer namespace its id in
    this namespace while reporting the link, so the id lookup follows the dump.
    """
    link = link_attrs(ipr, host_ifname)
    if link is None:
        return Proof.fail(f"veth {host_ifname} missing")
    evidence = (f"ifname={host_ifname}", repr(link))
    if linkinfo_attrs(link).get("IFLA_INFO_KIND") != "veth":
        return Proof.fail(f"{host_ifname} is not veth", *evidence)
    peer_nsid = link.get_attr("IFLA_LINK_NETNSID")
    if peer_nsid is None:
        return Proof.fail(f"veth {host_ifname} peer is not in another namespace", *evidence)
    expected_nsid = netnsid_of(ipr, peer_ns_fd)
    if expected_nsid is None or int(peer_nsid) != expected_nsid:
        return Proof.fail(
            f"veth {host_ifname} peer namespace mismatch",
            f"expected_nsid={expected_nsid}",
            f"actual_nsid={peer_nsid}",
            *evidence,
        )
    if link.get_attr("IFLA_LINK") != peer_ifindex:
        return Proof.fail(
            f"veth {host_ifname} peer index mismatch",
            f"expected_ifindex={peer_ifindex}",
            f"actual_ifindex={link.get_attr('IFLA_LINK')}",
            *evidence,
        )
    return Proof.ok(
        f"veth {host_ifname} peer verified",
        f"peer_nsid={expected_nsid}",
        f"peer_ifindex={peer_ifindex}",
    )


def prove_link_mtu(ipr, ifname: str, *, mtu: int) -> Proof:
    """The interface carries exactly the MTU NodalArc set on it at creation."""
    link = link_attrs(ipr, ifname)
    if link is None:
        return Proof.fail(f"{ifname} missing", f"device={ifname}")
    observed = link.get_attr("IFLA_MTU")
    if observed != mtu:
        return Proof.fail(
            f"{ifname} MTU mismatch",
            f"device={ifname}",
            f"expected={mtu}",
            f"observed={observed}",
        )
    return Proof.ok(f"{ifname} MTU verified", f"device={ifname}", f"mtu={mtu}")


def prove_link_admin_up(ipr, ifname: str) -> Proof:
    """The interface is administratively UP, the state NodalArc set on it at creation.

    Only NodalArc-owned host devices are proven this way; a pod interface's
    administrative state belongs to the workload after creation.
    """
    link = link_attrs(ipr, ifname)
    if link is None:
        return Proof.fail(f"{ifname} missing", f"device={ifname}")
    if not int(link.get("flags", 0)) & IFF_UP:
        return Proof.fail(
            f"{ifname} admin state mismatch", f"device={ifname}", "expected=UP", "observed=DOWN"
        )
    return Proof.ok(f"{ifname} admin UP verified", f"device={ifname}")


class KernelStateConflict(RuntimeError):
    """Kernel state exists under a link's names and is not proven to be that link.

    The refusing step created, deleted and replaced nothing. A caller may
    already have changed state on the way here, and that state is left as it
    stands. The evidence names what exists and which proof failed, so the
    refusal is attributable to the substrate rather than to the link being
    requested.
    """

    def __init__(
        self,
        subject: str,
        present: tuple[str, ...],
        failures: tuple[str, ...],
        failure_evidence: tuple[tuple[str, ...], ...] = (),
    ) -> None:
        """``failures`` are the failed proofs' summaries; ``failure_evidence`` holds
        each one's evidence in the same order, so the values a proof compared
        (device, expected, observed) reach the caller and the outward reply."""
        padded = failure_evidence + ((),) * (len(failures) - len(failure_evidence))
        rendered = [
            f"{summary} [{', '.join(evidence)}]" if evidence else summary
            for summary, evidence in zip(failures, padded, strict=True)
        ]
        super().__init__(
            f"{subject}: existing kernel state is not the requested link "
            f"(present: {', '.join(present)}; failed: {'; '.join(rendered)})"
        )
        self.subject = subject
        self.present = present
        self.failures = failures
        self.failure_evidence = padded


def reuse_or_refuse(
    *,
    subject: str,
    absent: bool,
    complete: bool,
    proofs: tuple[Proof, ...],
    evidence: tuple[str, ...],
) -> bool:
    """The one policy for kernel state found under a link's names.

    Absent: create (False). Complete and every proof verified: reuse (True).
    Partial, conflicting or unprovable: refuse, and nothing is taken over.
    ``evidence`` describes what exists for the refusal; it decides nothing.
    """
    if absent:
        return False
    failed = tuple(proof for proof in proofs if not proof.verified)
    failures = tuple(proof.summary for proof in failed)
    failure_evidence = tuple(proof.evidence for proof in failed)
    if not complete:
        raise KernelStateConflict(
            subject, evidence, ("incomplete link",) + failures, ((),) + failure_evidence
        )
    if failures:
        raise KernelStateConflict(subject, evidence, failures, failure_evidence)
    return True


def ingress_qdisc_kind(ifindex: int) -> str | None:
    """The kind of the qdisc holding an interface's ingress side, None when there is none.

    Both the classic ``ingress`` qdisc and ``clsact`` report the ingress parent. The
    interface is looked up in the calling thread's network namespace.
    """
    for qdisc in interface_qdiscs(ifindex):
        if qdisc["parent"] == TC_H_INGRESS:
            return str(qdisc.get_attr("TCA_KIND"))
    return None


# The u32 option attributes a match-all redirect rule carries, and those
# pyroute2 leaves undecoded (numbered per the kernel's TCA_U32_* enum).
_U32_RULE_ATTRS = frozenset({"TCA_U32_SEL", "TCA_U32_HASH", "TCA_U32_CLASSID", "TCA_U32_ACT"})
_U32_PCNT, _U32_FLAGS, _U32_PAD = 9, 11, 12
_U32_TERMINAL = 1
_ETH_P_ALL_INFO = socket.htons(0x0003)
# The filter-level attribute naming the chain a filter belongs to, which
# pyroute2 leaves undecoded; a four-byte chain index follows the nla header.
_TCA_CHAIN = 11
_TCA_CHAIN_NLA_LENGTH = 8


def _attr_items(node) -> list[tuple[str, Any]]:
    """The attributes of one netlink node; undecoded ones are named by their type number."""
    items: list[tuple[str, Any]] = []
    for name, value in node.get("attrs", []):
        if name == "UNKNOWN":
            items.append((f"UNKNOWN:{value['header']['type']}", value))
        else:
            items.append((name, value))
    return items


def _filter_chain(filt) -> int | None:
    """The chain index the kernel reports for one filter, None when it reports none."""
    for name, value in filt.get("attrs", []):
        if name != "UNKNOWN" or value["header"]["type"] != _TCA_CHAIN:
            continue
        raw = bytes(value.data[value.offset : value.offset + value.length])
        if len(raw) != _TCA_CHAIN_NLA_LENGTH:
            return None
        return struct.unpack("=I", raw[4:8])[0]
    return None


_U32_SELECTOR_OFFSET_FIELDS = ("off", "offshift", "offmask", "offoff", "hoff", "hmask")
_U32_KEY_FIELDS = ("key_mask", "key_val", "key_off", "key_offmask")


def _match_all_terminal(sel) -> bool:
    """The kernel reported exactly the one-key match-all terminal selector NodalArc installs.

    Every selector and key field must be present in the dump. A field the
    netlink reply did not carry is never read as zero, so a selector the
    kernel did not fully report is not a match-all selector.
    """
    if not isinstance(sel, dict):
        return False
    if any(field not in sel for field in ("flags", "nkeys", *_U32_SELECTOR_OFFSET_FIELDS)):
        return False
    if sel["nkeys"] != 1 or not sel["flags"] & _U32_TERMINAL:
        return False
    if any(sel[field] for field in _U32_SELECTOR_OFFSET_FIELDS):
        return False
    keys = sel.get("keys")
    if not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], dict):
        return False
    key = keys[0]
    if any(field not in key for field in _U32_KEY_FIELDS):
        return False
    return not any(key[field] for field in _U32_KEY_FIELDS)


def _single_redirect_to(act, dst_index: int) -> bool:
    """``act`` carries exactly one action: mirred, egress redirect to ``dst_index``."""
    entries = _attr_items(act)
    if len(entries) != 1 or not entries[0][0].startswith("TCA_ACT_PRIO_"):
        return False
    action = dict(_attr_items(entries[0][1]))
    if action.get("TCA_ACT_KIND") != "mirred":
        return False
    options = action.get("TCA_ACT_OPTIONS")
    if options is None:
        return False
    parms = [value for name, value in _attr_items(options) if name == "TCA_MIRRED_PARMS"]
    return len(parms) == 1 and (parms[0].get("eaction"), parms[0].get("ifindex")) == (
        _TCA_EGRESS_REDIR,
        dst_index,
    )


def _classify_ingress_filter(filt, dst_index: int) -> str:
    """Name what one ingress filter entry is, in the terms of the configuration NodalArc creates.

    ``u32-root`` and ``u32-table`` are the two entries a u32 dump lists beside
    its rules; ``redirect`` is the one rule; anything else is named by what it
    is and contests the path. Ingress traffic enters chain 0, so an entry in
    any other chain, or in no reported chain, never carries it.
    """
    chain = _filter_chain(filt)
    if chain != 0:
        return "chain-unknown" if chain is None else f"chain-{chain}"
    kind = dict(filt.get("attrs", [])).get("TCA_KIND")
    if kind != "u32":
        return f"{kind}-filter"
    options = dict(filt.get("attrs", [])).get("TCA_OPTIONS")
    if options is None:
        return "u32-root" if filt["handle"] == 0 else "u32-entry"
    names = [name for name, _ in _attr_items(options)]
    if names == ["TCA_U32_DIVISOR"]:
        return "u32-table"
    if (filt["info"] & 0xFFFF) != _ETH_P_ALL_INFO:
        return "u32-rule:protocol"
    extra = [
        name
        for name in names
        if name not in _U32_RULE_ATTRS
        and name not in (f"UNKNOWN:{_U32_PCNT}", f"UNKNOWN:{_U32_FLAGS}", f"UNKNOWN:{_U32_PAD}")
    ]
    if extra:
        return "u32-rule:" + ",".join(extra)
    attrs = dict(_attr_items(options))
    if not _match_all_terminal(attrs.get("TCA_U32_SEL")):
        return "u32-rule:selector"
    if "TCA_U32_ACT" not in attrs or not _single_redirect_to(attrs["TCA_U32_ACT"], dst_index):
        return "u32-rule:action"
    return "redirect"


def prove_mirred_redirect(ipr, src_ifname: str, dst_ifname: str) -> Proof:
    """``src`` carries exactly the ingress redirect NodalArc installs toward ``dst``.

    An ``ingress`` qdisc; in chain 0, one u32 rule at protocol all whose
    selector matches every packet and whose only action is a mirred egress
    redirect to ``dst``, the u32 root entry and one hash-table node; nothing
    else in any chain. Any other qdisc, chain, filter, selector, protocol or
    action leaves the path contested, which is never a complete match.
    """
    src = ipr.link_lookup(ifname=src_ifname)
    dst = ipr.link_lookup(ifname=dst_ifname)
    if not src:
        return Proof.fail(f"mirred proof failed {src_ifname}->{dst_ifname}", "missing-src")
    if not dst:
        return Proof.fail(f"mirred proof failed {src_ifname}->{dst_ifname}", "missing-dst")
    dst_index = dst[0]
    try:
        qdisc_kind = ingress_qdisc_kind(src[0])
        filters = list(ipr.get_filters(index=src[0], parent=TC_H_INGRESS))
    except Exception as exc:
        return Proof.fail(f"mirred proof failed {src_ifname}->{dst_ifname}", f"tc-read-error:{exc}")
    joined = "\n".join(repr(filt) for filt in filters)
    if qdisc_kind is None:
        return Proof.fail(f"missing ingress qdisc {src_ifname}", joined)
    if qdisc_kind != "ingress":
        return Proof.fail(
            f"mirred path contested {src_ifname}->{dst_ifname}", f"qdisc={qdisc_kind}", joined
        )
    observed = sorted(_classify_ingress_filter(filt, dst_index) for filt in filters)
    if observed == ["u32-root", "u32-table"] or not filters:
        return Proof.fail(f"missing mirred redirect {src_ifname}->{dst_ifname}", joined)
    if observed != ["redirect", "u32-root", "u32-table"]:
        return Proof.fail(
            f"mirred path contested {src_ifname}->{dst_ifname}",
            f"expected_ifindex={dst_index}",
            f"observed={observed}",
            joined,
        )
    return Proof.ok(
        f"mirred verified {src_ifname}->{dst_ifname}",
        f"dst_ifindex={dst_index}",
        joined,
    )


# --- Locked wrappers for callers that hold no namespace -------------------


def verify_vxlan(vni: int, *, local_ip: str, remote_ip: str) -> Proof:
    return in_host_namespace(
        lambda ipr: prove_vxlan_device(
            ipr, vxlan_tunnel_name(vni), vni=vni, local_ip=local_ip, remote_ip=remote_ip
        )
    )


def verify_vxlan_absent(vni: int) -> Proof:
    tunnel = vxlan_tunnel_name(vni)
    proof = verify_host_interface_absent(tunnel)
    if not proof.verified:
        return Proof.fail("VXLAN cleanup proof failed", *proof.evidence)
    return Proof.ok(f"VXLAN VNI {vni} cleaned", tunnel)


def verify_mirred(src_ifname: str, dst_ifname: str) -> Proof:
    return in_host_namespace(lambda ipr: prove_mirred_redirect(ipr, src_ifname, dst_ifname))
