// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
import { describe, it, expect } from "vitest";
import { groundStationFamily } from "../groundStationFamily";
import type { ActuationNotice, LinkState } from "../../generated/vsApi";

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

function notice(node_id: string, blocking: boolean, reason = "kernel dirty"): ActuationNotice {
  return {
    node_id,
    actuation_state: blocking ? "kernel_dirty" : "clean",
    reason_code: blocking ? "KERNEL_DIRTY" : "ACTUATION_CLEAN",
    message: reason,
    since: null,
    blocking_new_link_up: blocking,
    affected_pairs: [],
    desired_pairs: [],
    actual_pairs: [],
    ome_visible_scheduled_pairs: [],
    recovery_status: {},
    last_event: {},
  };
}

describe("groundStationFamily (default-state snapshot approximation)", () => {
  it("is faulted (with reason) when a blocking actuation notice exists", () => {
    const r = groundStationFamily("gs-1", [link("gs-1", "sat-1")], [notice("gs-1", true, "BatchLinkUp failed")]);
    expect(r.family).toBe("faulted");
    expect(r.reason).toBe("BatchLinkUp failed");
  });

  it("does not let a retained clean actuation notice override actual link state", () => {
    const r = groundStationFamily("gs-1", [link("gs-1", "sat-1")], [notice("gs-1", false)]);
    expect(r.family).toBe("connected");
    expect(r.reason).toBeNull();
  });

  it("is connected when a GS has an active ground link and no notice", () => {
    expect(groundStationFamily("gs-1", [link("sat-2", "gs-1")], []).family).toBe("connected");
  });


  it("says why when the station's only scheduled link does not connect", () => {
    const shut = {
      ...link("gs-1", "sat-1"),
      interface_a: "term0",
      end_a: { interface_on: false, has_carrier: true },
      end_b: { interface_on: true, has_carrier: false },
    };
    const r = groundStationFamily("gs-1", [shut], []);
    expect(r).toEqual({ family: "expected_no_link", reason: "gs-1 has term0 shut." });
    // A second link that connects is enough.
    expect(groundStationFamily("gs-1", [shut, link("gs-1", "sat-2")], []).family).toBe("connected");
  });

  it("is expected_no_link when there is no link and no notice — never eligible_unselected from the snapshot", () => {
    const r = groundStationFamily("gs-1", [link("sat-1", "sat-2")], []);
    expect(r.family).toBe("expected_no_link");
    expect(r.reason).toBeNull();
  });
});
