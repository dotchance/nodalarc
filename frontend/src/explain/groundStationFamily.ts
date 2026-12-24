// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
/**
 * Default-state ground-station family — the canonical {@link Family} for a GS glyph on the globe
 * when NOTHING is selected, derived from the snapshot alone (active links + actuation notices),
 * with no per-GS decision fetch. This is the snapshot APPROXIMATION the spec's "Globe Default
 * State" calls for: faulted / degraded come from the Scheduler actuation notices; connected from
 * a ground link both of whose ends are up; a scheduled link that is not up says why; everything
 * else shows as expected_no_link (slate).
 *
 * The PRECISE family — and the expected-no-link vs eligible-unselected distinction — comes from
 * the decision-explanation on SELECT (the node card / on-select overlay via deriveFamily), not
 * from the snapshot. This function deliberately does NOT claim that finer distinction: it never
 * returns eligible_unselected, because the snapshot cannot tell "no viable candidate" from "viable
 * but unselected" without the decision. Pure; unit-tested.
 */
import type { Family } from "./families";
import { linkStatus } from "./linkStatus";
import type { ActuationNotice, ActuationState, LinkState } from "../generated/vsApi";

/** The family an actuation state implies; a clean state implies none, so the glyph
 *  follows the link snapshot. */
const ACTUATION_FAMILY: Record<ActuationState, Family | null> = {
  clean: null,
  actuation_blocked: "faulted",
  kernel_dirty: "faulted",
  unknown: "unknown",
};

export interface GsFamily {
  family: Family;
  /** Short cause for the tooltip caption (the actuation fault message), or null. */
  reason: string | null;
}

export function groundStationFamily(
  gsId: string,
  links: readonly LinkState[],
  actuationNotices: readonly ActuationNotice[],
): GsFamily {
  const notice = actuationNotices.find((n) => n.node_id === gsId);
  if (notice) {
    const reason = notice.message;
    if (notice.blocking_new_link_up) return { family: "faulted", reason };
    const family = ACTUATION_FAMILY[notice.actuation_state];
    if (family !== null) return { family, reason };
    // A retained clean heartbeat is health metadata, not a visual state. Fall through to the
    // actual link snapshot so clean notices cannot manufacture an in-flight/degraded glyph.
  }
  // One link that connects is enough. Without one, the first scheduled link says why not.
  const own = links
    .filter((l) => l.state === "active" && (l.node_a === gsId || l.node_b === gsId))
    .map(linkStatus);
  const best = own.find((status) => status.connected) ?? own[0];
  return best
    ? { family: best.family, reason: best.reason }
    : { family: "expected_no_link", reason: null };
}
