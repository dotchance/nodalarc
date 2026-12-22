// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
/** Application UI state machine extracted from App.tsx for testability.
 *
 *  Owns view/display toggles, catalog visibility, CLI drawer state,
 *  and session transition side effects. Takes external inputs (snapshot,
 *  selection, sessionTransitioning) and returns computed state + actions.
 */

import { useState, useCallback, useEffect, useRef } from "react";
import type { ViewMode, ColorMode, GlobeMode, ReferenceFrame } from "../types";
import type { StateSnapshot } from "../generated/vsApi";

const REFERENCE_FRAME_STORAGE_KEY = "nodalarc.referenceFrame";

interface AppStateInputs {
  snapshot: StateSnapshot | null;
  clearSelection: () => void;
  sessionTransitioning: boolean;
  switching: boolean;
}

export function useAppState(inputs: AppStateInputs) {
  const { snapshot, clearSelection, sessionTransitioning, switching } = inputs;

  // --- Catalog / session launcher ---
  const [showCatalog, setShowCatalog] = useState(true);
  const [hasEverDeployed, setHasEverDeployed] = useState(false);

  const sessionStatus = snapshot?.session_status ?? null;
  const hasActiveSession =
    sessionStatus === "ready" ||
    sessionStatus === "switching" ||
    sessionStatus === "wiring";
  const activeSessionName = snapshot?.constellation_name ?? null;

  // A session is on screen once its nodes are. Before that, wiring covers the
  // view: there is nothing to look at yet. After that, the Operator can still
  // find the session broken, for seconds (a server is wired again) or for good
  // (a container died). The view stays usable and says so.
  const sessionOnScreen = (snapshot?.nodes.length ?? 0) > 0;
  const firstWiring = sessionStatus === "wiring" && !sessionOnScreen;
  const liveSessionFault =
    sessionOnScreen && (sessionStatus === "wiring" || sessionStatus === "error")
      ? snapshot?.session_status_detail || "The Operator gave no reason"
      : null;

  useEffect(() => {
    if (hasActiveSession && !hasEverDeployed) {
      setHasEverDeployed(true);
      setShowCatalog(false);
    }
  }, [hasActiveSession, hasEverDeployed]);

  const openCatalog = useCallback(() => setShowCatalog(true), []);
  const closeCatalog = useCallback(() => {
    if (showCatalog && hasEverDeployed) setShowCatalog(false);
  }, [showCatalog, hasEverDeployed]);

  // --- View / display toggles ---
  const [viewMode, setViewMode] = useState<ViewMode>("globe");
  // Regime taxonomy is the default visual identity; area/plane are analysis modes.
  const [colorMode, setColorMode] = useState<ColorMode>("regime");
  // The IS-IS or OSPF instance area coloring shows; null shows the first.
  const [areaInstanceId, setAreaInstanceId] = useState<string | null>(null);
  const [showGroundLinks, setShowGroundLinks] = useState(true);
  const [showIslLinks, setShowIslLinks] = useState(true);
  const [showSatPaths, setShowSatPaths] = useState(false);
  const [showGroundTracks, setShowGroundTracks] = useState(false);
  const [showTrails, setShowTrails] = useState(true);
  const [globeMode, setGlobeMode] = useState<GlobeMode>("blue-marble");
  const [referenceFrame, setReferenceFrame] = useState<ReferenceFrame>(() => {
    const saved = localStorage.getItem(REFERENCE_FRAME_STORAGE_KEY);
    return saved === "earth-fixed" ? "earth-fixed" : "earth-inertial";
  });

  useEffect(() => {
    localStorage.setItem(REFERENCE_FRAME_STORAGE_KEY, referenceFrame);
  }, [referenceFrame]);

  const toggleReferenceFrame = useCallback(() => {
    setReferenceFrame((f) =>
      f === "earth-fixed" ? "earth-inertial" : "earth-fixed",
    );
  }, []);

  const toggleView = useCallback(() => {
    setViewMode((prev) => (prev === "globe" ? "topology" : "globe"));
  }, []);

  // --- CLI drawer ---
  const [cliDrawerOpen, setCliDrawerOpen] = useState(false);
  const [logPanelOpen, setLogPanelOpen] = useState(false);
  const [filterOpen, setFilterOpen] = useState(false);

  useEffect(() => {
    if (sessionTransitioning) {
      setCliDrawerOpen(false);
      clearSelection();
    }
  }, [sessionTransitioning, clearSelection]);

  // Entering the builder closes every live overlay and the session catalog —
  // the builder has its own surfaces and none of these belong over it.
  // Selection is deliberately NOT cleared: the live NodePopover is render-gated
  // in the builder, so returning to the live view keeps the user's selection.
  useEffect(() => {
    if (viewMode === "builder") {
      setFilterOpen(false);
      setCliDrawerOpen(false);
      setLogPanelOpen(false);
      setShowCatalog(false);
    }
  }, [viewMode]);

  // --- Sim time tracking ---
  const firstSimTimeRef = useRef<string | null>(null);
  const [simTimeAdvanced, setSimTimeAdvanced] = useState(false);

  useEffect(() => {
    if (switching || !snapshot || snapshot.nodes.length === 0) {
      firstSimTimeRef.current = null;
      setSimTimeAdvanced(false);
      return;
    }
    if (firstSimTimeRef.current === null) {
      firstSimTimeRef.current = snapshot.sim_time;
      return;
    }
    if (!simTimeAdvanced && snapshot.sim_time !== firstSimTimeRef.current) {
      setSimTimeAdvanced(true);
    }
  }, [snapshot, switching, simTimeAdvanced]);

  // --- Follow node ---
  const [followNode, setFollowNode] = useState(false);

  return {
    // Catalog
    showCatalog,
    hasEverDeployed,
    setHasEverDeployed,
    setShowCatalog,
    openCatalog,
    closeCatalog,
    hasActiveSession,
    activeSessionName,
    sessionStatus,
    firstWiring,
    liveSessionFault,

    // View / display
    viewMode,
    setViewMode,
    colorMode,
    setColorMode,
    areaInstanceId,
    setAreaInstanceId,
    showGroundLinks,
    setShowGroundLinks,
    showIslLinks,
    setShowIslLinks,
    showSatPaths,
    showGroundTracks,
    setShowSatPaths,
    setShowGroundTracks,
    showTrails,
    setShowTrails,
    globeMode,
    setGlobeMode,
    referenceFrame,
    toggleReferenceFrame,
    toggleView,

    // Panels
    cliDrawerOpen,
    setCliDrawerOpen,
    logPanelOpen,
    setLogPanelOpen,
    filterOpen,
    setFilterOpen,

    // Misc
    simTimeAdvanced,
    followNode,
    setFollowNode,
  };
}
