// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LinkDetail, formatRate } from "../LinkDetail";
import type { LinkState, StateSnapshot } from "../../generated/vsApi";

function link(overrides: Partial<LinkState> = {}): LinkState {
  return {
    node_a: "leo-sat-p00s00",
    node_b: "meo-sat-p00s00",
    state: "active",
    scheduling_state: "active",
    link_type: "isl",
    link_reason: "link_state_snapshot",
    teardown_remaining_ticks: null,
    successor_pair: null,
    contact_id: null,
    latency_a_to_b_ms: 42,
    latency_b_to_a_ms: 42,
    transmit_mbps_a: 1000,
    receive_mbps_a: 1000,
    transmit_mbps_b: 1000,
    receive_mbps_b: 1000,
    range_km: 12000,
    range_sim_time: "2026-06-08T00:04:15Z",
    traffic_load_pct: null,
    interface_a: "isl0",
    interface_b: "isl1",
    end_a: { interface_on: true, has_carrier: true },
    end_b: { interface_on: true, has_carrier: true },
    link_rule_id: "leo-to-meo-relay-candidates",
    topology_mode: "nearest_start",
    endpoint_segments: ["leo", "meo"],
    ...overrides,
  };
}

function snapshot(): StateSnapshot {
  return {
    msg_type: "state_snapshot",
    debug_control: [],
    debug_subscription_open: false,
    sim_time: "2026-01-01T00:00:00Z",
    wall_time: "2026-01-01T00:00:00Z",
    session_id: "test",
    nodes: [],
    links: [],
    draining_directions: [],
    contact_losses: [],
    traced_paths: [],
    recent_events: [],
    routing_stack: "isis-plain",
    constellation_name: "test",
    session_status: "ready",
    session_status_detail: null,
    playback_paused: false,
    playback_pause_reason: null,
    playback_coverage: null,
    playback_speed: 1,
    stale: false,
    history_recording: null,
    playback_achieved: null,
    pacing_degraded: false,
    actuation_notices: [],
    actuation_health: null,
    ops_events: [],
    ops_log_token: "t",
    debug_events: [],
  };
}

describe("LinkDetail", () => {
  beforeEach(() => {
    // The history panel fetches on mount; these tests read only the link facts.
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    cleanup();
  });

  it("draws each direction from its sender's TX to its receiver's RX and highlights the lower", () => {
    render(
      <LinkDetail
        link={link({
          transmit_mbps_a: 5000,
          receive_mbps_a: 5000,
          transmit_mbps_b: 1000,
          receive_mbps_b: 1000,
        })}
        snapshot={snapshot()}
      />,
    );

    const rates = within(screen.getByRole("group", { name: "Terminal rates" }));
    const values = rates.getAllByText(/Gb\/s|Mb\/s/).map((el) => ({
      text: el.textContent,
      limiting: el.getAttribute("data-limiting") === "true",
    }));
    // Row order: A's TX → B's RX, then A's RX ← B's TX.
    expect(values).toEqual([
      { text: "TX5 Gb/s", limiting: false },
      { text: "RX1 Gb/s", limiting: true },
      { text: "RX5 Gb/s", limiting: false },
      { text: "TX1 Gb/s", limiting: true },
    ]);
    expect(rates.getByText("leo-sat-p00s00")).toBeTruthy();
    expect(rates.getByText("meo-sat-p00s00")).toBeTruthy();
    expect(screen.queryByText("leo-sat-p00s00 → meo-sat-p00s00")).toBeNull();
  });

  it("names a long-delay link's class and contact, and a local link's class", () => {
    render(
      <LinkDetail
        link={link({ contact_id: "2@2027-02-19T00:00:00.000000Z" })}
        snapshot={snapshot()}
      />,
    );
    expect(screen.getByText("Class").nextElementSibling?.textContent).toBe(
      "Long-delay, contact 2@2027-02-19T00:00:00.000000Z",
    );
    cleanup();

    render(<LinkDetail link={link()} snapshot={snapshot()} />);
    expect(screen.getByText("Class").nextElementSibling?.textContent).toBe("Local");
  });

  it("says which router shut its interface and what each end hears", () => {
    render(
      <LinkDetail
        link={link({
          end_a: { interface_on: false, has_carrier: true },
          end_b: { interface_on: true, has_carrier: false },
        })}
        snapshot={snapshot()}
      />,
    );
    const value = (label: string) =>
      screen.getByText(label, { selector: ".detail-label" }).nextElementSibling?.textContent;
    expect(value("State")).toBe("SHUT");
    expect(value("Why")).toBe("leo-sat-p00s00 has isl0 shut.");
    expect(value("leo-sat-p00s00 isl0")).toBe("interface shut by its router");
    expect(value("meo-sat-p00s00 isl1")).toBe("interface on, does not hear the far end");
  });

  it("states the sim time its range and latency describe", () => {
    render(
      <LinkDetail
        link={link({
          range_km: 2157.849,
          latency_a_to_b_ms: 7.198,
          latency_b_to_a_ms: 7.198,
          range_sim_time: "2026-06-08T00:04:15Z",
        })}
        snapshot={snapshot()}
      />,
    );

    expect(screen.getByText("2158 km")).toBeTruthy();
    const asOf = screen.getByText("Range as of").closest(".detail-row");
    expect(asOf?.textContent).toContain("2026-06-08 00:04:15 UTC");
  });

  it("shows each direction's latency on its own row", () => {
    // The two directions of a light-second link differ by hundreds of microseconds.
    const shown = link({ latency_a_to_b_ms: 7.198, latency_b_to_a_ms: 1248.504 });
    render(<LinkDetail link={shown} snapshot={snapshot()} />);

    const ahead = screen
      .getByText(`Latency ${shown.node_a} → ${shown.node_b}`)
      .closest(".detail-row");
    const back = screen
      .getByText(`Latency ${shown.node_b} → ${shown.node_a}`)
      .closest(".detail-row");
    expect(ahead?.textContent).toContain("7.2 ms");
    expect(back?.textContent).toContain("1.249 s");
  });

  it("highlights nothing in a direction whose two rates are equal", () => {
    render(<LinkDetail link={link()} snapshot={snapshot()} />);

    const rates = within(screen.getByRole("group", { name: "Terminal rates" }));
    expect(rates.getAllByText(/Gb\/s|Mb\/s/).some((el) => el.hasAttribute("data-limiting"))).toBe(
      false,
    );
  });
});

describe("formatRate", () => {
  it("writes Gb/s from 1000 Mb/s up and Mb/s below, keeping one declared decimal", () => {
    expect([200_000, 5000, 1200, 1000, 600, 23.6, 3].map(formatRate)).toEqual([
      "200 Gb/s",
      "5 Gb/s",
      "1.2 Gb/s",
      "1 Gb/s",
      "600 Mb/s",
      "23.6 Mb/s",
      "3 Mb/s",
    ]);
  });
});
