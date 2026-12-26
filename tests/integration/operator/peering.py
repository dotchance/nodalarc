# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What the border routers of networks that peer by BGP must hold, and what they hold.

The first comes from the links NodalArc shows and from what the session's boundaries say. The second
comes from the routers.
"""

from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass
from itertools import permutations
from typing import Any

import yaml

from .harness.client import Operator
from .harness.network import (
    ShownNetwork,
    link_interface,
    link_key,
    peer_of,
    routed_path,
    routing_on,
    watch,
)

_DEFAULT_ROUTES = ("0.0.0.0/0", "::/0")


@dataclass(frozen=True)
class Telling:
    """What the session lets one network announce to another by BGP."""

    block: bool  # its own address block
    names: bool  # prefixes it writes out
    transit: bool  # what it learned from others
    everywhere: bool  # at every place where their routers meet


@dataclass(frozen=True)
class BorderRouter:
    """A border router as it reports itself."""

    number: int
    network: str
    # Its neighbors by the name it has for them: an interface, or an address. The IPv6 sessions of a
    # site network have names of their own, so both families fit in one table.
    neighbors: dict[str, dict[str, Any]]
    # The IPv4 prefixes of other networks it would use, with the number of the network each is of.
    heard: dict[str, int]

    def up(self, name: str) -> bool:
        return self.neighbors.get(name, {}).get("state") == "Established"

    def inside(self) -> dict[str, dict[str, Any]]:
        return {n: peer for n, peer in self.neighbors.items() if peer["remoteAs"] == self.number}


def _tellings(session: dict[str, Any]) -> dict[tuple[str, str], Telling]:
    said: dict[tuple[str, str], Telling] = {}
    for boundary in (session.get("routing") or {}).get("boundaries") or ():
        if boundary.get("protocol") != "bgp":
            continue
        for export in boundary["export"]:
            pair = (export["from"], export["to"])
            before = said.get(pair, Telling(False, False, False, False))
            block = isinstance(export["prefixes"], dict)
            said[pair] = Telling(
                block=before.block or block,
                names=before.names
                or (not block and any(p not in _DEFAULT_ROUTES for p in export["prefixes"])),
                transit=before.transit or bool(export.get("transit")),
                everywhere=before.everywhere or "at" not in boundary,
            )
    return said


def _read(operator: Operator, shown: ShownNetwork) -> dict[str, BorderRouter]:
    routers: dict[str, BorderRouter] = {}
    for node_id, node in sorted(shown.nodes.items()):
        for instance in node["routing_instances"]:
            if instance["as_number"] is None:
                continue
            with operator.terminal(node_id) as terminal:
                summary = json.loads(terminal.run("show bgp summary json"))
                table = json.loads(terminal.run("show bgp ipv4 unicast json"))
            neighbors: dict[str, dict[str, Any]] = {}
            for family in summary.values():
                neighbors.update(family.get("peers", {}))
            routers[node_id] = BorderRouter(
                instance["as_number"],
                instance["domain_id"],
                neighbors,
                {
                    prefix: int(path["path"].split()[-1])
                    for prefix, paths in table["routes"].items()
                    for path in paths
                    # Its own network's routes have an empty path. A default route is no network.
                    if path.get("bestpath") and path["path"] and prefix not in _DEFAULT_ROUTES
                },
            )
    return routers


def _joined(shown: ShownNetwork) -> dict[tuple[str, str], set[str]]:
    """For each router and routing domain, the routers of that domain it is joined to now, itself
    included, over steady links and site networks on which both run the domain's protocol."""
    parts: dict[tuple[str, str], set[str]] = {}
    runs = {node_id: routing_on(node) for node_id, node in shown.nodes.items()}
    for node_id, on in runs.items():
        for _protocol, domain in on.values():
            parts[node_id, domain] = {node_id}
    pairs = [
        (*link_key(link), runs[link_key(link)[0]][link_interface(link, link_key(link)[0])][1])
        for link in shown.steady_links().values()
        if shown.routed_peer(link, link_key(link)[0])
    ]
    for together in shown.lans().values():
        for one, other in permutations(together, 2):
            shared = {d for _p, d in runs[one].values()} & {d for _p, d in runs[other].values()}
            pairs += [(one, other, domain) for domain in shared]
    for one, other, domain in pairs:
        whole = parts[one, domain] | parts[other, domain]
        for member in whole:
            parts[member, domain] = whole
    return parts


def _meetings(
    shown: ShownNetwork,
    routers: dict[str, BorderRouter],
    tellings: dict[tuple[str, str], Telling],
) -> dict[tuple[str, str], str]:
    """Where a border router has to have a session with one of another network: (router, the name it
    has for the other) to the other. They meet over steady links and on site networks, everywhere or
    where one of them is told to."""
    met: dict[tuple[str, str], str] = {}

    def meet(router: str, name: str, peer: str) -> None:
        if router not in routers or peer not in routers:
            return
        pair = (routers[router].network, routers[peer].network)
        said = tellings.get(pair) or tellings.get(pair[::-1])
        if said and (said.everywhere or name in routers[router].neighbors):
            met[router, name] = peer

    for link in shown.steady_links().values():
        for router in link_key(link):
            meet(router, link_interface(link, router), peer_of(link, router))
    for together in shown.lans().values():
        for router, peer in permutations(together, 2):
            here = {
                ipaddress.ip_interface(item["address"])
                for item in shown.nodes[peer]["addresses"]
                if item["purpose"] == "site_interface"
            }
            mine = {
                ipaddress.ip_interface(item["address"]).network
                for item in shown.nodes[router]["addresses"]
                if item["purpose"] == "site_interface"
            }
            for address in here:
                if address.network in mine:
                    meet(router, str(address.ip), peer)
    return met


def _must_hear(
    routers: dict[str, BorderRouter],
    joined: dict[tuple[str, str], set[str]],
    met: dict[tuple[str, str], str],
    tellings: dict[tuple[str, str], Telling],
) -> dict[str, set[str]]:
    """The networks each border router has to hear of. One announces its block while it is joined to
    another router of its network, and passes on what it hears if it is told to. What one border
    router hears, the others it is joined to hear from it."""
    hears: dict[str, set[str]] = {router: set() for router in routers}
    growing = True
    while growing:
        growing = False
        for (router, _name), giver in met.items():
            here, there = routers[router].network, routers[giver].network
            said = tellings.get((there, here))
            if said is None:
                continue
            told = hears[giver] - {here} if said.transit else set()
            if said.block and len(joined[giver, there]) > 1:
                told = told | {there}
            for other in joined[router, here] & routers.keys():
                if not told <= hears[other]:
                    hears[other] |= told
                    growing = True
    return hears


def _address_in(node: dict[str, Any], prefix: str) -> str | None:
    """An address of a node in a prefix, or None."""
    inside = ipaddress.ip_network(prefix)
    for item in node["addresses"]:
        if item["purpose"] in ("router_loopback", "site_interface"):
            if (own := ipaddress.ip_interface(item["address"]).ip) in inside:
                return str(own)
    return None


def _way_into(
    operator: Operator, shown: ShownNetwork, router: str, network: str, prefix: str, met: set[str]
) -> tuple[list[str], list[str] | None]:
    """Up to three routers of a network with an address in a prefix, and the path to the first that
    packets reach by the routers' own forwarding tables. The ones the router meets itself say nothing
    of what is behind them."""
    satellites_first = sorted(
        shown.nodes.items(), key=lambda item: item[1]["node_type"], reverse=True
    )
    goals = [
        (node_id, address)
        for node_id, node in satellites_first
        if node_id not in met
        and any(instance["domain_id"] == network for instance in node["routing_instances"])
        and (address := _address_in(node, prefix)) is not None
    ][:3]
    for goal, address in goals:
        path = routed_path(operator, shown, router, goal, address)
        if path[-1] == goal:
            return [goal for goal, _ in goals], path
    return [goal for goal, _ in goals], None


def _disagreements(operator: Operator, tellings: dict[tuple[str, str], Telling]) -> list[str]:
    shown = watch(operator, 6.0)
    routers = _read(operator, shown)
    shown = shown.and_now(operator.state())
    joined, met = _joined(shown), _meetings(shown, routers, tellings)
    must_hear = _must_hear(routers, joined, met, tellings)
    network_of = {router.number: router.network for router in routers.values()}
    node_of = shown.node_by_address()
    wrong: list[str] = []
    for name, router in routers.items():
        changing = shown.changing_interfaces(name)
        others = {n: peer for (at, n), peer in met.items() if at == name and n not in changing}
        down = {n: peer for n, peer in others.items() if not router.up(n)}
        if down:
            wrong.append(f"{name} meets {down} and has no BGP session with them")
        unshown = [
            n
            for n in router.neighbors
            if router.up(n) and n not in router.inside() and n not in others and n not in changing
        ]
        if unshown:
            wrong.append(f"{name} has BGP sessions at {unshown}, where NodalArc shows nobody")
        # The routers of its own network, each by one address or one of each family.
        colleagues = {node_of.get(n): n for n in router.inside()}
        expected = {n for n in routers if routers[n].network == router.network and n != name}
        if set(colleagues) != expected:
            wrong.append(
                f"{name} has sessions inside its network with {sorted(map(str, colleagues))}"
            )
        apart = [
            n
            for n in router.inside()
            if node_of.get(n) in joined[name, router.network] and not router.up(n)
        ]
        if apart:
            wrong.append(f"{name} is joined to {[node_of[n] for n in apart]} and has no session")
        heard = {network_of[number] for number in router.heard.values()}
        may = {there for (there, _here), said in tellings.items() if said.names}
        print(f"peering: {name}: meets {others}; hears {sorted(heard)}")
        if must_hear[name] - heard or heard - must_hear[name] - may:
            wrong.append(f"{name} hears of {sorted(heard)} and has to of {sorted(must_hear[name])}")
    # One path for each pair of networks: a block can be announced in many parts.
    walked: set[tuple[str, str]] = set()
    for name, router in routers.items():
        met_here = {peer for (at, _n), peer in met.items() if at == name}
        for prefix, number in router.heard.items():
            other = network_of[number]
            if (router.network, other) in walked:
                continue
            tried, path = _way_into(operator, shown, name, other, prefix, met_here)
            if not tried:
                continue
            walked.add((router.network, other))
            print(f"peering: {name} to {prefix} of {other}: {path}")
            if path is None:
                wrong.append(f"{name} hears of {prefix}, and packets reach none of {tried} in it")
    return wrong


def networks_that_peer_by_bgp_hear_what_is_there(operator: Operator) -> list[str]:
    """Border routers have a session with every router of another network they are shown to meet, with
    no other, and with those of their own network they are joined to. Each hears of the networks that
    have a way to tell it, and of no others. Packets reach a router of each network heard of.

    A low satellite passes a station in minutes, and a session takes seconds to follow its link, so
    only what stays wrong counts.
    """
    running = next(session for session in operator.sessions() if session.get("active"))
    tellings = _tellings(yaml.safe_load(operator.session_yaml(running)))
    if not tellings:
        return []
    for _ in range(3):
        if not (wrong := _disagreements(operator, tellings)):
            break
    return wrong
