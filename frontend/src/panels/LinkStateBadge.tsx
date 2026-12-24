// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
/** A link's state in a list: one or two words, and why on hover. */

import type { LinkStatus } from "../explain/linkStatus";

export function LinkStateBadge({ status }: { status: LinkStatus }) {
  return (
    <span
      className={status.connected ? "link-state--up" : "link-state--down"}
      title={status.reason ?? undefined}
    >
      {status.label}
    </span>
  );
}
