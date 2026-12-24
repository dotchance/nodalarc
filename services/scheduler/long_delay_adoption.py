# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""What a restarted Scheduler adopts of the long-delay contacts in the kernel.

A Scheduler that restarts finds long-delay ends its predecessor opened, stopped or left in the
middle of a stage. Before it publishes its first actual-links baseline it surveys both ends of
every long-delay link through KernelInventory and adopts what they carry:

- both ends carry the same contact with admission open: an open contact, adopted as it stands;
  the first reconcile against OME retimes, stops or reopens it like any open contact;
- any other carried state (a contact draining, an interrupted stop, open or prepare, one end
  already closed, the two ends on different contacts): a recovered contact. Every end that
  carries a contact is stopped, which finishes an interrupted stop and purges and counts what
  waited to be transmitted, and then drains: it closes after the resolver's bound on the link's
  one-way delay, counted from the final stop acknowledgement;
- neither end carries a contact: nothing to adopt.

Rejected alternative: re-preparing every contact OME still names. PREPARE stops admission on an
open contact and refuses packets until OPEN, so an adopted open contact would lose traffic to
the restart alone. The kernel's counters are never reset: every count the Node Agent reports is
what it counted since its last report, so adoption reports nothing twice.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from scheduler.actuation import EndSurvey
from scheduler.desired_state import ActiveLinkInfo, Contact
from scheduler.hearing import SENDING_ALWAYS, LinkHearing

LinkPair = tuple[str, str]


@dataclass(frozen=True)
class AdoptedOpen:
    """Both ends carry ``contact`` with admission open. ``receive_ms`` is each end's receive
    queue delay by node id: what the earlier Scheduler commanded for the direction it receives.
    ``carrier`` is whether each end has carrier, by node id."""

    contact: Contact
    receive_ms: Mapping[str, float]
    carrier: Mapping[str, bool]


@dataclass(frozen=True)
class RecoveredContact:
    """A contact in any other state. ``carried`` maps each end that carries a contact to that
    contact's name; ``contact`` is the oldest of them, the one that ended."""

    contact: Contact
    carried: Mapping[str, str]
    receive_ms: Mapping[str, float]
    carrier: Mapping[str, bool]


def classify_surveyed_pair(
    pair: LinkPair, surveys: Mapping[str, EndSurvey]
) -> AdoptedOpen | RecoveredContact | None:
    """What a restarted Scheduler adopts of ``pair``, from the survey of each end (by node id)."""
    missing = sorted(set(pair) - set(surveys))
    if missing:
        raise ValueError(f"long-delay link {pair} has no survey of {missing}")
    carried = {
        node: surveys[node].carried_contact_id for node in pair if surveys[node].carried_contact_id
    }
    if not carried:
        return None
    receive_ms = {node: surveys[node].receive_latency_ms for node in carried}
    carrier = {node: surveys[node].carrier for node in carried}
    names = set(carried.values())
    if (
        len(carried) == 2
        and len(names) == 1
        and not any(surveys[node].admission_stopped for node in pair)
    ):
        return AdoptedOpen(
            contact=Contact.from_contact_id(names.pop()), receive_ms=receive_ms, carrier=carrier
        )
    contacts = sorted(
        (Contact.from_contact_id(name) for name in names),
        key=lambda contact: (contact.epoch_id, contact.opened_at),
    )
    return RecoveredContact(
        contact=contacts[0], carried=carried, receive_ms=receive_ms, carrier=carrier
    )


def ground_contacts(
    reports: Mapping[tuple[str, str], EndSurvey],
) -> dict[tuple[LinkPair, str], tuple[dict[str, str], dict[str, EndSurvey]]]:
    """The long-delay ground passes the surveyed terminals carry, by (pair, contact): each pass's
    interfaces by node (a carrying end's own, and the peer interface its tag names) and the
    survey of each end that carries that contact. A ground terminal links to a peer chosen per
    pass, so a pass's two ends are found by the contact and the peer each end records."""
    passes: dict[tuple[LinkPair, str], tuple[dict[str, str], dict[str, EndSurvey]]] = {}
    for (node_id, interface), survey in sorted(reports.items()):
        if not survey.carried_contact_id:
            continue
        peer_node, separator, peer_interface = survey.carried_peer.partition("/")
        if not separator or not peer_node or not peer_interface:
            raise ValueError(
                f"{node_id}/{interface} carries contact {survey.carried_contact_id} with no "
                f"peer end ({survey.carried_peer!r})"
            )
        pair = (min(node_id, peer_node), max(node_id, peer_node))
        interfaces, surveys = passes.setdefault((pair, survey.carried_contact_id), ({}, {}))
        if interfaces.get(node_id, interface) != interface:
            raise ValueError(
                f"contact {survey.carried_contact_id} of {pair} names two interfaces of {node_id}"
            )
        interfaces[node_id] = interface
        interfaces.setdefault(peer_node, peer_interface)
        surveys[node_id] = survey
    return passes


def adopted_link_info(
    pair: LinkPair,
    interfaces: tuple[str, str],
    found: AdoptedOpen | RecoveredContact,
) -> ActiveLinkInfo:
    """The link record of an adopted contact. The orbital delays are OME's and unknown until its
    next snapshot; the record holds the delays the kernel queues carry, which the first
    reconcile retimes to OME's. An end that carries no contact has no queue delay (0). When each
    direction was first sent is not in the kernel either: an adopted contact counts as sent long
    ago, and the carrier each end has is what the kernel shows."""
    # node_b's queue delays what node_a transmits (a_to_b), node_a's what node_b transmits.
    a_to_b = found.receive_ms.get(pair[1], 0.0)
    b_to_a = found.receive_ms.get(pair[0], 0.0)
    info = ActiveLinkInfo(
        interface_a=interfaces[0],
        interface_b=interfaces[1],
        latency_a_to_b_ms=a_to_b,
        latency_b_to_a_ms=b_to_a,
        commanded_netem_ms=(a_to_b, b_to_a),
        contact=found.contact,
    )
    info.hearing = LinkHearing(
        sent=(SENDING_ALWAYS, SENDING_ALWAYS),
        carrier=(found.carrier.get(pair[0], False), found.carrier.get(pair[1], False)),
    )
    return info
