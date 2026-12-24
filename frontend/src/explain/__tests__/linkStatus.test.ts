// Copyright 2024-2026 .chance (dotchance)
// SPDX-License-Identifier: AGPL-3.0-only
// Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
import { describe, expect, it } from "vitest";
import { linkEndText, linkStatus, type LinkEnds } from "../linkStatus";
import type { LinkEnd } from "../../generated/vsApi";

const end = (interface_on: LinkEnd["interface_on"], has_carrier: LinkEnd["has_carrier"]): LinkEnd => ({
  interface_on,
  has_carrier,
});
const status = (end_a: LinkEnd, end_b: LinkEnd) => {
  const link: LinkEnds = {
    node_a: "moon",
    node_b: "relay",
    interface_a: "isl0",
    interface_b: "isl2",
    end_a,
    end_b,
  };
  return linkStatus(link);
};

describe("linkStatus", () => {
  it("connects only when both interfaces are on and both ends hear", () => {
    const states = [null, false, true] as const;
    for (const aOn of states) {
      for (const aHears of states) {
        for (const bOn of states) {
          for (const bHears of states) {
            const all = [aOn, aHears, bOn, bHears].every((value) => value === true);
            const { connected, family, reason } = status(end(aOn, aHears), end(bOn, bHears));
            expect(connected).toBe(all);
            expect(family === "connected").toBe(all);
            expect(reason === null).toBe(all);
          }
        }
      }
    }
  });

  it("names the router that shut its interface before the far end that lost its signal", () => {
    expect(status(end(false, true), end(true, false))).toEqual({
      connected: false,
      family: "expected_no_link",
      label: "SHUT",
      reason: "moon has isl0 shut.",
    });
    expect(status(end(false, false), end(false, false)).reason).toBe(
      "moon has isl0 shut, relay has isl2 shut.",
    );
  });

  it("says a long link's signal is on its way, link not in the kernel, state not reported", () => {
    expect(status(end(true, true), end(true, false))).toMatchObject({
      family: "in_flight",
      label: "NO SIGNAL",
      reason: "relay does not hear moon.",
    });
    expect(status(end(true, null), end(true, null))).toMatchObject({
      family: "in_flight",
      label: "PENDING",
    });
    expect(status(end(null, true), end(true, true))).toMatchObject({
      family: "unknown",
      reason: "The state of moon isl0 has not been reported.",
    });
  });

  it("is never red: a shut interface or a signal on its way is no fault of the system", () => {
    for (const other of [end(false, true), end(true, false), end(true, null), end(null, true)]) {
      expect(status(end(true, true), other).family).not.toBe("faulted");
    }
  });
});

describe("linkEndText", () => {
  it("states the router's interface and what the end hears", () => {
    expect(linkEndText(end(false, true))).toBe("interface shut by its router");
    expect(linkEndText(end(true, true))).toBe("interface on, hears the far end");
    expect(linkEndText(end(true, false))).toBe("interface on, does not hear the far end");
    expect(linkEndText(end(true, null))).toBe("interface on, link not in the kernel yet");
    expect(linkEndText(end(null, true))).toBe("interface not reported, hears the far end");
  });
});
