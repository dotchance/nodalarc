// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
/** LinkBatch buffer behaviour: ISL = 16-segment bowed arc, ground = 1 straight segment,
 *  NaN = hidden (inactive / toggled-off / unresolved), classification by link_type. The
 *  injectable position source lets us assert exact buffer contents without a renderer. */

import { describe, it, expect, beforeEach } from "vitest";
import * as THREE from "three";
import { LinkBatch } from "../linkBatch";
import type { LinkState } from "../../../generated/vsApi";

const POS: Record<string, [number, number, number]> = {
  "sat-a": [100, 0, 0],
  "sat-b": [0, 100, 0],
  "ground-gs-x": [70, 70, 10],
};
const getPos = (id: string, t: THREE.Vector3): boolean => {
  const p = POS[id];
  if (p) {
    t.set(p[0], p[1], p[2]);
    return true;
  }
  const dynamic = /^sat-(\d+)$/.exec(id);
  if (!dynamic) return false;
  const idx = Number(dynamic[1]);
  const angle = (idx * Math.PI * 2) / 221;
  t.set(100 * Math.cos(angle), 100 * Math.sin(angle), idx % 17);
  return true;
};

function link(
  node_a: string,
  node_b: string,
  state: LinkState["state"],
  link_type: LinkState["link_type"] = "isl",
): LinkState {
  return {
    node_a,
    node_b,
    state,
    scheduling_state: "active",
    link_type,
    link_reason: null,
    link_rule_id: null,
    topology_mode: null,
    endpoint_segments: null,
    teardown_remaining_ticks: null,
    successor_pair: null,
    contact_id: null,
    latency_a_to_b_ms: 1,
    latency_b_to_a_ms: 1,
    transmit_mbps_a: 1,
    receive_mbps_a: 1,
    transmit_mbps_b: 1,
    receive_mbps_b: 1,
    range_km: 1,
    range_sim_time: "2026-06-08T00:04:15Z",
    traffic_load_pct: null,
    interface_a: "a",
    interface_b: "b",
    end_a: { interface_on: true, has_carrier: true },
    end_b: { interface_on: true, has_carrier: true },
  };
}

function segIsNaN(buf: Float32Array, segIndex: number, segCount: number): boolean {
  const start = segIndex * 6;
  for (let i = start; i < start + segCount * 6; i++) if (!Number.isNaN(buf[i])) return false;
  return true;
}
function segIsFinite(buf: Float32Array, segIndex: number, segCount: number): boolean {
  const start = segIndex * 6;
  for (let i = start; i < start + segCount * 6; i++) if (!Number.isFinite(buf[i])) return false;
  return true;
}

describe("LinkBatch", () => {
  let parent: THREE.Group;
  let batch: LinkBatch;
  beforeEach(() => {
    parent = new THREE.Group();
    batch = new LinkBatch(getPos);
  });

  it("classifies links: ISL = 16 segments, ground link_type = 1 segment", () => {
    batch.update([
      link("sat-a", "sat-b", "active"),
      link("ground-gs-x", "sat-a", "active", "ground"),
    ], parent, 0);
    expect(batch._debugEntry("sat-a", "sat-b")?.segmentCount).toBe(16);
    expect(batch._debugEntry("ground-gs-x", "sat-a")?.segmentCount).toBe(1);
  });

  it("renders an active ISL as finite bowed segments", () => {
    batch.update([link("sat-a", "sat-b", "active")], parent, 0);
    batch.animate(true, true, 0);
    const buf = batch._debugPositions()!;
    const isl = batch._debugEntry("sat-a", "sat-b")!;
    expect(segIsFinite(buf, isl.bufferIndex, 16)).toBe(true);
  });

  it("hides ISL links when showIslLinks is false but keeps ground links", () => {
    batch.update([
      link("sat-a", "sat-b", "active"),
      link("ground-gs-x", "sat-a", "active", "ground"),
    ], parent, 0);
    batch.animate(false, true, 0);
    const buf = batch._debugPositions()!;
    const isl = batch._debugEntry("sat-a", "sat-b")!;
    const gnd = batch._debugEntry("ground-gs-x", "sat-a")!;
    expect(segIsNaN(buf, isl.bufferIndex, 16)).toBe(true);
    expect(segIsFinite(buf, gnd.bufferIndex, 1)).toBe(true);
  });

  it("hides a link whose endpoint position is unresolved", () => {
    batch.update([link("sat-a", "sat-unknown", "active")], parent, 0);
    batch.animate(true, true, 0);
    const buf = batch._debugPositions()!;
    const e = batch._debugEntry("sat-a", "sat-unknown")!;
    expect(segIsNaN(buf, e.bufferIndex, 16)).toBe(true);
  });

  it("renders a link full color only while both its ends are up, and dimmed otherwise", () => {
    const redWith = (ends: Partial<Pick<LinkState, "end_a" | "end_b">>) => {
      batch.update([{ ...link("sat-a", "sat-b", "active"), ...ends }], parent, 0);
      batch.animate(true, true, 0);
      const e = batch._debugEntry("sat-a", "sat-b")!;
      return batch._debugColors()![e.bufferIndex * 6] ?? 0;
    };
    const full = redWith({});
    expect(full).toBeGreaterThan(0);
    for (const end_b of [
      { interface_on: true, has_carrier: null },
      { interface_on: true, has_carrier: false },
      { interface_on: false, has_carrier: true },
      { interface_on: null, has_carrier: true },
    ]) {
      expect(redWith({ end_b })).toBeCloseTo(full * 0.35, 5);
    }
    // The dimming ends with its cause.
    expect(redWith({})).toBeCloseTo(full, 5);
  });

  it("a link that disappears from the snapshot flashes then hides past the fade window", () => {
    batch.update([link("sat-a", "sat-b", "active")], parent, 0);
    batch.animate(true, true, 0);
    // Disappears -> failing at t=1000.
    batch.update([], parent, 1000);
    expect(batch._debugEntry("sat-a", "sat-b")?.state).toBe("failing");
    // Still within hold+fade (1500+1000) -> still drawn.
    batch.animate(true, true, 1000 + 2000);
    expect(segIsFinite(batch._debugPositions()!, batch._debugEntry("sat-a", "sat-b")!.bufferIndex, 16)).toBe(true);
    // Past the fade window -> hidden + inactive.
    batch.animate(true, true, 1000 + 2600);
    expect(batch._debugEntry("sat-a", "sat-b")?.state).toBe("inactive");
    expect(segIsNaN(batch._debugPositions()!, batch._debugEntry("sat-a", "sat-b")!.bufferIndex, 16)).toBe(true);
  });

  it("grows beyond the initial ISL headroom without dropping later links", () => {
    batch.update([], parent, 0);
    const links = Array.from({ length: 220 }, (_, i) =>
      link(`sat-${i}`, `sat-${i + 1}`, "active"),
    );

    batch.update(links, parent, 1000);
    batch.animate(true, true, 1000);

    const first = batch._debugEntry("sat-0", "sat-1")!;
    const last = batch._debugEntry("sat-219", "sat-220")!;
    expect(first.segmentCount).toBe(16);
    expect(last.segmentCount).toBe(16);
    expect(segIsFinite(batch._debugPositions()!, first.bufferIndex, 16)).toBe(true);
    expect(segIsFinite(batch._debugPositions()!, last.bufferIndex, 16)).toBe(true);
  });

});
