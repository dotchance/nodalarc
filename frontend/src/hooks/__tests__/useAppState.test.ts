// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, act } from "@testing-library/react";

const { useAppState } = await import("../useAppState");

function makeInputs(overrides?: Record<string, unknown>) {
  return {
    snapshot: null,
    clearSelection: vi.fn(),
    sessionTransitioning: false,
    switching: false,
    ...overrides,
  };
}

function makeSnapshot(overrides?: Record<string, unknown>) {
  return {
    sim_time: "2026-01-01T00:00:00Z",
    wall_time: "2026-01-01T00:00:00Z",
    session_id: "run-test-0001",
    nodes: [],
    links: [],
    traced_paths: [],
    recent_events: [],
    routing_stack: "isis",
    constellation_name: "test",
    session_status: "ready",
    session_status_detail: null,
    playback_paused: false,
    playback_pause_reason: null,
    playback_coverage: null,
    playback_speed: 1.0,
    stale: false,
    ...overrides,
  };
}

describe("useAppState", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  // --- Session Lifecycle ---

  it("catalog visible before any deploy", () => {
    const { result } = renderHook(() => useAppState(makeInputs()));
    expect(result.current.showCatalog).toBe(true);
    expect(result.current.hasEverDeployed).toBe(false);
  });

  it("catalog hides when session becomes active", () => {
    const { result, rerender } = renderHook(
      (props) => useAppState(props),
      { initialProps: makeInputs() },
    );
    expect(result.current.showCatalog).toBe(true);
    rerender(makeInputs({ snapshot: makeSnapshot({ session_status: "ready" }) }));
    expect(result.current.showCatalog).toBe(false);
    expect(result.current.hasEverDeployed).toBe(true);
  });

  it("transitioning closes CLI drawer", () => {
    const clearSelection = vi.fn();
    const { result, rerender } = renderHook(
      (props) => useAppState(props),
      { initialProps: makeInputs({ clearSelection }) },
    );
    act(() => result.current.setCliDrawerOpen(true));
    expect(result.current.cliDrawerOpen).toBe(true);
    rerender(makeInputs({ sessionTransitioning: true, clearSelection }));
    expect(result.current.cliDrawerOpen).toBe(false);
  });

  it("transitioning clears selection", () => {
    const clearSelection = vi.fn();
    const { rerender } = renderHook(
      (props) => useAppState(props),
      { initialProps: makeInputs({ clearSelection }) },
    );
    rerender(makeInputs({ sessionTransitioning: true, clearSelection }));
    expect(clearSelection).toHaveBeenCalled();
  });

  it("entering the builder closes every live overlay and the catalog, keeps selection", () => {
    const clearSelection = vi.fn();
    const { result } = renderHook(() => useAppState(makeInputs({ clearSelection })));
    act(() => {
      result.current.setCliDrawerOpen(true);
      result.current.setLogPanelOpen(true);
      result.current.setFilterOpen(true);
    });
    expect(result.current.showCatalog).toBe(true); // open by default
    act(() => result.current.setViewMode("builder"));
    expect(result.current.filterOpen).toBe(false);
    expect(result.current.cliDrawerOpen).toBe(false);
    expect(result.current.logPanelOpen).toBe(false);
    expect(result.current.showCatalog).toBe(false);
    // Selection is preserved — the live NodePopover is render-gated in the
    // builder, never cleared, so returning to the live view keeps it.
    expect(clearSelection).not.toHaveBeenCalled();
  });

  // --- Display Defaults ---

  it("reference frame persists to localStorage", () => {
    const { result } = renderHook(() => useAppState(makeInputs()));
    act(() => result.current.toggleReferenceFrame());
    expect(localStorage.getItem("nodalarc.referenceFrame")).toBe("earth-fixed");
  });

  it("reference frame restores from localStorage", () => {
    localStorage.setItem("nodalarc.referenceFrame", "earth-fixed");
    const { result } = renderHook(() => useAppState(makeInputs()));
    expect(result.current.referenceFrame).toBe("earth-fixed");
  });

  // --- State Transitions ---

  it("null snapshot does not crash derived state", () => {
    const { result } = renderHook(() => useAppState(makeInputs({ snapshot: null })));
    expect(result.current.sessionStatus).toBeNull();
    expect(result.current.hasActiveSession).toBe(false);
    expect(result.current.activeSessionName).toBeNull();
    expect(result.current.simTimeAdvanced).toBe(false);
  });

  it("a session that breaks while on screen stays in view and gives the reason", () => {
    const onScreen = { nodes: [{ node_id: "sat-a" }] };
    const broken = {
      ...onScreen,
      session_status: "wiring",
      session_status_detail: "Wired; pods running: 17/18; gw1/dtn OOMKilled (exit 137)",
    };
    const { result, rerender } = renderHook((props) => useAppState(props), {
      initialProps: makeInputs({ snapshot: makeSnapshot(onScreen) }),
    });
    expect(result.current.liveSessionFault).toBeNull();

    rerender(makeInputs({ snapshot: makeSnapshot(broken) }));
    expect(result.current.liveSessionFault).toContain("OOMKilled");
    expect(result.current.firstWiring).toBe(false);

    rerender(makeInputs({ snapshot: makeSnapshot({ ...broken, session_status: "error" }) }));
    expect(result.current.liveSessionFault).toContain("OOMKilled");

    rerender(makeInputs({ snapshot: makeSnapshot(onScreen) }));
    expect(result.current.liveSessionFault).toBeNull();
  });

  it("a session wired for the first time covers the empty view", () => {
    const { result } = renderHook(() =>
      useAppState(makeInputs({ snapshot: makeSnapshot({ session_status: "wiring" }) })),
    );
    expect(result.current.firstWiring).toBe(true);
    expect(result.current.liveSessionFault).toBeNull();
  });

  it("switching + active session cleans up state", () => {
    const clearSelection = vi.fn();
    const { result, rerender } = renderHook(
      (props) => useAppState(props),
      { initialProps: makeInputs({
          snapshot: makeSnapshot({ session_status: "ready" }),
          clearSelection,
        }),
      },
    );
    act(() => result.current.setCliDrawerOpen(true));
    rerender(makeInputs({ sessionTransitioning: true, switching: true, clearSelection }));
    expect(result.current.cliDrawerOpen).toBe(false);
    expect(clearSelection).toHaveBeenCalled();
  });
});
