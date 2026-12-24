// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
/**
 * Links — the batched ISL + ground link renderer. Wraps LinkBatch (the faithful port of
 * link batch in the R3F lifecycle: the batch's LineSegments2 is created lazily and
 * added to this group (a scene-root child, so inter-body endpoints use world-space positions),
 * metadata reconciles on each snapshot, and endpoints are re-resolved + uploaded every frame.
 * The fat-line material resolution tracks the actual canvas size (not the
 * window), so split-pane layouts render correct line widths.
 *
 * Truth gate: a link renders solid only while both its ends are up (`linkStatus`); any other
 * scheduled link is dimmed, so a beam never reads connected while a panel says otherwise.
 *
 * Default useFrame priority (after FrameDriver -2 and Constellation -1) so the endpoint
 * positions it reads from the registry are this frame's.
 */

import { useEffect, useMemo, useRef } from "react";
import * as THREE from "three";
import { useFrame, useThree } from "@react-three/fiber";
import { LinkBatch } from "./linkBatch";
import { getNodeWorldPosition } from "./positions";
import type { LinkState } from "../../generated/vsApi";

interface LinksProps {
  links: readonly LinkState[];
  showIslLinks: boolean;
  showGroundLinks: boolean;
  /** Bump (e.g. constellation name) to drop the whole batch on a session switch — its links map
   *  and buffer slots are session-scoped and must not carry over (legacy clearLinks). */
  resetKey?: string | number;
}

export function Links({
  links,
  showIslLinks,
  showGroundLinks,
  resetKey,
}: LinksProps) {
  const groupRef = useRef<THREE.Group>(null);
  // Keyed on resetKey: a new constellation builds a fresh batch; the [batch] cleanup below
  // disposes the old one (removes its LineSegments2 + clears its links map + buffers).
  const batch = useMemo(() => new LinkBatch(getNodeWorldPosition), [resetKey]);
  const size = useThree((s) => s.size);
  const sizeRef = useRef(size);
  sizeRef.current = size;

  useEffect(() => () => batch.dispose(), [batch]);

  // Data-driven metadata reconcile on each snapshot; also (re)sync the material resolution,
  // covering the case where the batch initialized after the last size change.
  useEffect(() => {
    const g = groupRef.current;
    if (!g) return;
    batch.update(links, g, performance.now());
    batch.setResolution(sizeRef.current.width, sizeRef.current.height);
  }, [batch, links]);

  useEffect(() => {
    batch.setResolution(size.width, size.height);
  }, [batch, size]);

  useFrame(() => {
    batch.animate(showIslLinks, showGroundLinks, performance.now());
  });

  return <group ref={groupRef} />;
}
