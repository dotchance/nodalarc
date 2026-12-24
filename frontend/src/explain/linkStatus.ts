// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
/**
 * What a link is right now, from what the kernel says of its two ends.
 *
 * A listed link is one OME schedules. It connects its two nodes only while both its ends are up:
 * each router has its interface on, and each end hears the other. This is the one place the page
 * decides that, so a beam, a badge, a count and a panel never disagree.
 */
import type { Family } from "./families";
import type { LinkEnd, LinkState } from "../generated/vsApi";

export type LinkEnds = Pick<LinkState, "node_a" | "node_b" | "interface_a" | "interface_b" | "end_a" | "end_b">;

export interface LinkStatus {
  /** Both ends are up. */
  connected: boolean;
  family: Family;
  /** One or two words for a list. */
  label: string;
  /** Why the link does not connect its nodes; null when it does. */
  reason: string | null;
}

interface NamedEnd {
  node: string;
  peer: string;
  interfaceName: string;
  end: LinkEnd;
}

function namedEnds(link: LinkEnds): readonly [NamedEnd, NamedEnd] {
  return [
    { node: link.node_a, peer: link.node_b, interfaceName: link.interface_a, end: link.end_a },
    { node: link.node_b, peer: link.node_a, interfaceName: link.interface_b, end: link.end_b },
  ];
}

export function linkStatus(link: LinkEnds): LinkStatus {
  const ends = namedEnds(link);
  const shut = ends.filter(({ end }) => end.interface_on === false);
  if (shut.length > 0) {
    return {
      connected: false,
      family: "expected_no_link",
      label: "SHUT",
      reason: shut.map((e) => `${e.node} has ${e.interfaceName} shut`).join(", ") + ".",
    };
  }
  if (ends.some(({ end }) => end.has_carrier === null)) {
    return {
      connected: false,
      family: "in_flight",
      label: "PENDING",
      reason: "The link is not in the kernel yet.",
    };
  }
  const silent = ends.find(({ end }) => end.interface_on === null);
  if (silent) {
    return {
      connected: false,
      family: "unknown",
      label: "UNKNOWN",
      reason: `The state of ${silent.node} ${silent.interfaceName} has not been reported.`,
    };
  }
  const deaf = ends.filter(({ end }) => end.has_carrier === false);
  if (deaf.length > 0) {
    return {
      connected: false,
      family: "in_flight",
      label: "NO SIGNAL",
      reason: deaf.map((e) => `${e.node} does not hear ${e.peer}`).join(", ") + ".",
    };
  }
  return { connected: true, family: "connected", label: "UP", reason: null };
}

/** One end in words: what its router does with the interface, then what the end hears. */
export function linkEndText(end: LinkEnd): string {
  if (end.interface_on === false) return "interface shut by its router";
  const heard =
    end.has_carrier === null
      ? "link not in the kernel yet"
      : end.has_carrier
        ? "hears the far end"
        : "does not hear the far end";
  return end.interface_on === null ? `interface not reported, ${heard}` : `interface on, ${heard}`;
}
