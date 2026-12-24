# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Catalog segment grammar."""

from __future__ import annotations

from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from nodalarc.catalog_refs import BodyRef, NodeRef, ProfileRef, SiteSetRef, SpaceSourceRef
from nodalarc.model_validation import (
    AwareTimestamp,
    FiniteFloat,
    Identifier,
    NonNegativeFiniteFloat,
    NonNegativeInteger,
    OriginationTarget,
    PositiveFiniteFloat,
    PositiveInteger,
    RelativeAssetPath,
)

LagrangePoint = Literal["l1", "l2", "l3", "l4", "l5"]


class TagsMixin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    @staticmethod
    def _validate_unique_tags(tags: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if tags is not None and len(set(tags)) != len(tags):
            raise ValueError("tags must not contain duplicates")
        return tags


class SegmentClock(BaseModel):
    """Clock that nodes keep."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: Literal["session", "affine"] = Field(
        default="session",
        description=(
            "`session` follows the session's clock. `affine`, a clock that drifts, is not "
            "supported yet."
        ),
    )
    offset_s: FiniteFloat | None = Field(
        default=None,
        description="How far the clock is ahead at the start, in seconds. Only for `affine`.",
    )
    rate: PositiveFiniteFloat | None = Field(
        default=None,
        description="How fast the clock runs. 1 is right. Only for `affine`.",
    )

    @model_validator(mode="after")
    def _validate_clock(self) -> SegmentClock:
        if self.model == "session":
            if self.offset_s is not None or self.rate is not None:
                raise ValueError("session clock must not set offset_s or rate")
        elif self.rate is None:
            raise ValueError("affine clock requires rate")
        return self


class OriginatedPrefixes(BaseModel):
    """Networks a router announces. Name local networks the router is on, or `default` for a
    default route."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ipv4: tuple[OriginationTarget, ...] | None = Field(
        default=None,
        description="Networks to announce over IPv4.",
    )
    ipv6: tuple[OriginationTarget, ...] | None = Field(
        default=None,
        description=(
            "Networks to announce over IPv6. Naming a local network here also gives it IPv6 "
            "addresses."
        ),
    )

    @model_validator(mode="after")
    def _not_empty(self) -> OriginatedPrefixes:
        if not self.ipv4 and not self.ipv6:
            raise ValueError("originated_prefixes must include ipv4 and/or ipv6")
        return self


class HighestElevationPolicy(BaseModel):
    """Prefer the satellite that stands highest in the sky."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    highest_elevation: dict = Field(
        description="Takes no settings. Write `{}`.",
    )

    @model_validator(mode="after")
    def _empty(self) -> HighestElevationPolicy:
        if self.highest_elevation:
            raise ValueError("highest_elevation policy takes no parameters")
        return self


class LowestElevationPolicy(BaseModel):
    """Prefer the satellite that stands lowest in the sky."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lowest_elevation: dict = Field(
        description="Takes no settings. Write `{}`.",
    )

    @model_validator(mode="after")
    def _empty(self) -> LowestElevationPolicy:
        if self.lowest_elevation:
            raise ValueError("lowest_elevation policy takes no parameters")
        return self


class LongestRemainingPassParams(BaseModel):
    """Settings of `longest_remaining_pass`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lookahead_horizon_ticks: PositiveInteger = Field(
        description="How many ticks ahead NodalArc looks for the end of a pass.",
    )


class LongestRemainingPassPolicy(BaseModel):
    """Prefer the satellite that stays in view longest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    longest_remaining_pass: LongestRemainingPassParams = Field(
        description="How far ahead to look.",
    )


SelectionPolicy = HighestElevationPolicy | LowestElevationPolicy | LongestRemainingPassPolicy


class HysteresisParams(BaseModel):
    """How much better a new satellite must be."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    discount_factor: PositiveFiniteFloat = Field(
        description=(
            "How much better the new satellite must score than the present one. 1.1 is ten percent."
        ),
    )
    mask_fade_range_deg: NonNegativeFiniteFloat = Field(
        description=(
            "Degrees above the lowest allowed elevation in which this advantage shrinks to nothing."
        ),
    )


class HysteresisPolicy(BaseModel):
    """Keep the present satellite until a new one is clearly better."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hysteresis: HysteresisParams = Field(
        description="How much better the new one must be.",
    )


class HardReleasePolicy(BaseModel):
    """Change to any satellite that is better."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hard_release: dict = Field(
        description="Takes no settings. Write `{}`.",
    )

    @model_validator(mode="after")
    def _empty(self) -> HardReleasePolicy:
        if self.hard_release:
            raise ValueError("hard_release policy takes no parameters")
        return self


HandoverPolicy = HysteresisPolicy | HardReleasePolicy

RankingComponent = Literal[
    "service_priority",
    "selection_score",
    "per_gs_rank",
    "satellite_ground_terminal_capacity",
    "lex_pair",
]


class GroundScheduling(BaseModel):
    """How a ground station picks satellites and changes between them. A station that states one
    field must end up with all of them. Without any, NodalArc picks the nearest satellites."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    selection_policy: SelectionPolicy | None = Field(
        default=None,
        description="Which satellite the station prefers.",
    )
    handover_policy: HandoverPolicy | None = Field(
        default=None,
        description="When the station leaves a satellite that still works for a better one.",
    )
    handover_mode: Literal["mbb", "bbm"] | None = Field(
        default=None,
        description=(
            "`mbb` brings the new link up before the old one goes down. `bbm` takes the old one "
            "down first."
        ),
    )
    mbb_overlap_ticks: NonNegativeInteger | None = Field(
        default=None,
        description="How many ticks both links stay up in a handover. At least 1 with `mbb`, 0 with `bbm`.",
    )
    mbb_reserve: NonNegativeInteger | None = Field(
        default=None,
        description="Terminals kept free for a handover. 1 with `mbb`, 0 with `bbm`.",
    )
    handover_concurrency: Literal["one_at_a_time", "all_at_once"] | None = Field(
        default=None,
        description="How many handovers a station makes at once. `all_at_once` is not supported yet.",
    )
    ranking_order: tuple[RankingComponent, ...] | None = Field(
        default=None,
        min_length=1,
        description=(
            "What decides, in order, when stations compete for a satellite. End the list with "
            "`lex_pair`, which settles ties by name. All stations state the same list."
        ),
    )
    mbb_preemption: Literal["off"] | None = Field(
        default=None,
        description=(
            "Whether a much better satellite may cut a running handover short. Only `off` exists."
        ),
    )
    successor_abort_policy: Literal["hard_release", "soft_retain"] | None = Field(
        default=None,
        description=(
            "What happens to the old link when the new satellite is lost during a handover. "
            "`hard_release` ends it, `soft_retain` keeps it if it still works."
        ),
    )
    cross_tenant_displacement: Literal["off"] | None = Field(
        default=None,
        description=(
            "Whether a station may take a satellite from a station of another group. Only `off` "
            "exists."
        ),
    )
    bbm_acquire_timeout_ticks: NonNegativeInteger | None = Field(
        default=None,
        description="How many ticks a `bbm` station waits for the new link. Only 1 is supported.",
    )

    @model_validator(mode="after")
    def _validate_scheduling(self) -> GroundScheduling:
        if self.ranking_order is not None:
            if len(set(self.ranking_order)) != len(self.ranking_order):
                raise ValueError("ranking_order must not contain duplicates")
            if self.ranking_order[-1] != "lex_pair":
                raise ValueError("ranking_order must end with lex_pair")
        return self


class GroundApply(BaseModel):
    """Settings for every ground station of a segment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scheduling: GroundScheduling | None = Field(
        default=None,
        description="How the stations pick and change satellites.",
    )
    originated_prefixes: OriginatedPrefixes | None = Field(
        default=None,
        description="Networks the stations' routers announce.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels that selectors can refer to. All nodes of the segment carry them.",
    )

    @model_validator(mode="after")
    def _unique_tags(self) -> GroundApply:
        TagsMixin._validate_unique_tags(self.tags)
        return self


class GroundOverrideMatch(BaseModel):
    """Which site an override is for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    site: Identifier = Field(
        description="Name of the site.",
    )


class GroundOverride(BaseModel):
    """Settings for one site, in place of the segment's."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    match: GroundOverrideMatch = Field(
        description="Site the override is for.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Further labels for the nodes of this site.",
    )
    scheduling: GroundScheduling | None = Field(
        default=None,
        description="Replaces the segment's scheduling at this site.",
    )
    originated_prefixes: OriginatedPrefixes | None = Field(
        default=None,
        description="Replaces the networks the segment has this site announce.",
    )

    @model_validator(mode="after")
    def _unique_tags(self) -> GroundOverride:
        TagsMixin._validate_unique_tags(self.tags)
        return self


class GroundPlacement(BaseModel):
    """Where the nodes of a ground segment stand."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    from_site_set: SiteSetRef = Field(
        description="Site set whose sites the segment uses.",
    )


class SpaceSegment(BaseModel):
    """A part of the session that is in space: a constellation or a set of satellites."""

    model_config = ConfigDict(frozen=True, extra="forbid", title="Space segment")

    id: Identifier = Field(
        description="Name of the segment. Node names begin with it.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels that selectors can refer to. All nodes of the segment carry them.",
    )
    clock: SegmentClock | None = Field(
        default=None,
        description="Clock of these nodes. Without it, they follow the session's.",
    )
    profile: ProfileRef | None = Field(
        default=None,
        description="Software every node of the segment runs, in place of its model's.",
    )
    source: SpaceSourceRef = Field(
        description="Constellation or space node set that supplies the satellites.",
    )

    @model_validator(mode="after")
    def _unique_tags(self) -> SpaceSegment:
        TagsMixin._validate_unique_tags(self.tags)
        return self


class GroundSegment(BaseModel):
    """A part of the session that is on the ground: the sites of a site set."""

    model_config = ConfigDict(frozen=True, extra="forbid", title="Ground segment")

    id: Identifier = Field(
        description="Name of the segment.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels that selectors can refer to. All nodes of the segment carry them.",
    )
    clock: SegmentClock | None = Field(
        default=None,
        description="Clock of these nodes. Without it, they follow the session's.",
    )
    profile: ProfileRef | None = Field(
        default=None,
        description="Software every node of the segment runs, in place of its model's.",
    )
    placement: GroundPlacement = Field(
        description="Where the nodes stand.",
    )
    apply: GroundApply | None = Field(
        default=None,
        description="Settings for every station of the segment.",
    )
    overrides: tuple[GroundOverride, ...] | None = Field(
        default=None,
        description="Settings for single sites, in place of the segment's.",
    )

    @model_validator(mode="after")
    def _validate_ground(self) -> GroundSegment:
        TagsMixin._validate_unique_tags(self.tags)
        if self.overrides is not None:
            seen: set[str] = set()
            for override in self.overrides:
                site = override.match.site
                if site in seen:
                    raise ValueError(f"duplicate ground override for site {site!r}")
                seen.add(site)
        return self


class StateVector(BaseModel):
    """Position and speed at one moment."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    epoch: AwareTimestamp = Field(
        description="Moment at which position and speed hold.",
    )
    frame: Identifier = Field(
        description="Coordinate frame of the numbers.",
    )
    position_km: tuple[FiniteFloat, FiniteFloat, FiniteFloat] = Field(
        description="Position as x, y and z.",
    )
    velocity_km_s: tuple[FiniteFloat, FiniteFloat, FiniteFloat] = Field(
        description="Speed as x, y and z.",
    )


class ConfiguredStateLagrange(BaseModel):
    """A place near a Lagrange point, given as a position and a speed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    configured_state: StateVector = Field(
        description="Position and speed at one moment.",
    )


class ApproximateLagrange(BaseModel):
    """A place at the Lagrange point itself."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lagrange_approximation: dict = Field(
        description="Takes no settings. Write `{}`.",
    )

    @model_validator(mode="after")
    def _empty(self) -> ApproximateLagrange:
        if self.lagrange_approximation:
            raise ValueError("lagrange_approximation takes no parameters")
        return self


class ExternalEphemerisLagrange(BaseModel):
    """A path near a Lagrange point, read from a file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    external_ephemeris: dict[str, RelativeAssetPath] = Field(
        description="Path of the file, as `path`.",
    )

    @model_validator(mode="after")
    def _path_only(self) -> ExternalEphemerisLagrange:
        if set(self.external_ephemeris) != {"path"}:
            raise ValueError("external_ephemeris requires only path")
        return self


LagrangeEphemeris = ConfiguredStateLagrange | ApproximateLagrange | ExternalEphemerisLagrange


class LagrangeFrameBody(BaseModel):
    """Which Lagrange point, of which two bodies."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    primary_body: BodyRef = Field(
        description="Heavier body of the pair.",
    )
    secondary_body: BodyRef = Field(
        description="Lighter body of the pair.",
    )
    point: LagrangePoint = Field(
        description="Lagrange point, `l1` to `l5`.",
    )
    ephemeris: LagrangeEphemeris = Field(
        description="How the node moves near the point.",
    )


class LagrangeFrame(BaseModel):
    """Ties a node to a Lagrange point."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lagrange: LagrangeFrameBody = Field(
        description="Which point, and how the node moves near it.",
    )


class LagrangeSegment(BaseModel):
    """A node at a Lagrange point. Not supported yet: NodalArc refuses a session that has one."""

    model_config = ConfigDict(frozen=True, extra="forbid", title="Lagrange segment")

    id: Identifier = Field(
        description="Name of the segment.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels that selectors can refer to. All nodes of the segment carry them.",
    )
    clock: SegmentClock | None = Field(
        default=None,
        description="Clock of these nodes. Without it, they follow the session's.",
    )
    profile: ProfileRef | None = Field(
        default=None,
        description="Software every node of the segment runs, in place of its model's.",
    )
    node: NodeRef = Field(
        description="Node model placed there.",
    )
    frame: LagrangeFrame = Field(
        description="Lagrange point the node is at.",
    )

    @model_validator(mode="after")
    def _unique_tags(self) -> LagrangeSegment:
        TagsMixin._validate_unique_tags(self.tags)
        return self


Segment = SpaceSegment | GroundSegment | LagrangeSegment
