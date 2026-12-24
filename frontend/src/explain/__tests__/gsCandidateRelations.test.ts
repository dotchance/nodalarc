// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
import { describe, it, expect } from "vitest";
import { gsCandidateRelations } from "../gsCandidateRelations";
import type { GroundLinkDecisionSnapshot, LinkState } from "../../generated/vsApi";

function link(a: string, b: string): LinkState {
  return {
    node_a: a,
    node_b: b,
    state: "active",
    link_type: "ground",
    link_reason: null,
    latency_a_to_b_ms: 0,
    latency_b_to_a_ms: 0,
    transmit_mbps_a: 0,
    receive_mbps_a: 0,
    transmit_mbps_b: 0,
    receive_mbps_b: 0,
    range_km: 0,
    traffic_load_pct: null,
    interface_a: "",
    interface_b: "",
    end_a: { interface_on: true, has_carrier: true },
    end_b: { interface_on: true, has_carrier: true },
  } as LinkState;
}

const decisions: GroundLinkDecisionSnapshot = {
  // intentionally generic shape; only the fields the classifier reads matter
  decisions: [{ pair: ["gs-1", "sat-rej"], reject_reason: "elevation_below_min" }],
  unscheduled_pairs: [{ pair: ["sat-elig", "gs-1"], unscheduled_reason: "outranked" }],
} as unknown as GroundLinkDecisionSnapshot;

describe("gsCandidateRelations (single source: globe agrees with the card)", () => {
  it("marks an active-linked sat connected (and connected wins over a decision)", () => {
    const rel = gsCandidateRelations("gs-1", decisions, [link("gs-1", "sat-conn")]);
    expect(rel.get("sat-conn")?.family).toBe("connected");
  });

  it("a scheduled sat whose link does not connect says why instead of connected", () => {
    const pending = {
      ...link("gs-1", "sat-conn"),
      end_a: { interface_on: true, has_carrier: null },
      end_b: { interface_on: true, has_carrier: null },
    };
    expect(gsCandidateRelations("gs-1", decisions, [pending]).get("sat-conn")).toEqual({
      family: "in_flight",
      reason: "The link is not in the kernel yet.",
    });
  });

  it("marks an unscheduled (withheld) sat eligible (not selected)", () => {
    const rel = gsCandidateRelations("gs-1", decisions, []);
    expect(rel.get("sat-elig")?.family).toBe("eligible_unselected");
  });

  it("connected wins over a withheld/rejected classification for the same sat", () => {
    const d: GroundLinkDecisionSnapshot = {
      decisions: [{ pair: ["gs-1", "sat-x"], reject_reason: "elevation_below_min" }],
      unscheduled_pairs: [],
    } as unknown as GroundLinkDecisionSnapshot;
    const rel = gsCandidateRelations("gs-1", d, [link("sat-x", "gs-1")]);
    expect(rel.get("sat-x")?.family).toBe("connected");
  });

  it("a sat in no decision and no link is absent (far/irrelevant)", () => {
    const rel = gsCandidateRelations("gs-1", decisions, []);
    expect(rel.has("sat-unrelated")).toBe(false);
  });
});
