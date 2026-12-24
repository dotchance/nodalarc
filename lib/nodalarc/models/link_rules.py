# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Catalog link-rule grammar.

Link rules declare which resolved node sets may form physical links. They do
not create links directly; OME still computes feasibility from geometry,
terminal limits, and current runtime state.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

from nodalarc.frozen import FrozenDict
from nodalarc.model_validation import (
    FiniteFloat,
    Identifier,
    NonNegativeInteger,
    PositiveFiniteFloat,
    PositiveInteger,
    StrictBoolean,
    TerminalMedium,
)
from nodalarc.models.catalog import MountRole

# The class the resolver derives for a link rule (see _derive_link_label).
type LinkLabel = Literal["access", "isl", "inter_body"]
# The topology modes the grammar declares; each topology class discriminates on one.
type TopologyMode = Literal["visible_candidates", "nearest_start", "explicit_pairs"]
LinkRelation = Literal["intra_segment", "inter_segment", "inter_body"]
LinkMedium = Literal["rf", "optical", "terrestrial", "mixed"]


class NodeSelector(BaseModel):
    """Which nodes something is about: an end of a link rule, a routing domain or an address pool.
    State exactly one field. ``all``, ``any`` and ``not`` combine other selectors."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_by_alias=True,
        validate_by_name=False,
    )

    all: tuple[NodeSelector, ...] | None = Field(
        default=None,
        min_length=1,
        description="Nodes that match every selector in the list.",
    )
    any: tuple[NodeSelector, ...] | None = Field(
        default=None,
        min_length=1,
        description="Nodes that match at least one selector in the list.",
    )
    not_: NodeSelector | None = Field(
        default=None, alias="not", description="Every node that does not match this selector."
    )
    segment: Identifier | None = Field(
        default=None,
        description="Nodes of this segment, or of this placement group inside a segment.",
    )
    tag: Identifier | None = Field(default=None, description="Nodes that carry this tag.")
    node: Identifier | None = Field(
        default=None, description="Nodes with this name inside their segment."
    )
    plane: NonNegativeInteger | None = Field(
        default=None, description="Satellites in this orbital plane. The first plane is 0."
    )
    slot: NonNegativeInteger | None = Field(
        default=None,
        description="Satellites at this position in their orbital plane. The first position is 0.",
    )

    @model_validator(mode="after")
    def _exactly_one_operator(self) -> NodeSelector:
        present = [
            field
            for field in ("all", "any", "not_", "segment", "tag", "node", "plane", "slot")
            if getattr(self, field) is not None
        ]
        if len(present) != 1:
            raise ValueError("node selector must contain exactly one set operator or predicate")
        return self


class TerminalSelector(BaseModel):
    """Which terminals of the selected nodes a link rule uses. State exactly one field. ``all``,
    ``any`` and ``not`` combine other selectors."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_by_alias=True,
        validate_by_name=False,
    )

    all: tuple[TerminalSelector, ...] | None = Field(
        default=None,
        min_length=1,
        description="Terminals that match every selector in the list.",
    )
    any: tuple[TerminalSelector, ...] | None = Field(
        default=None,
        min_length=1,
        description="Terminals that match at least one selector in the list.",
    )
    not_: TerminalSelector | None = Field(
        default=None, alias="not", description="Every terminal that does not match this selector."
    )
    role: MountRole | None = Field(
        default=None,
        description=(
            "Terminals the node model mounts for this use: `access` between ground and space, `isl` "
            "inside a constellation, `crosslink` between constellations, `backbone` between relay "
            "tiers."
        ),
    )
    medium: TerminalMedium | None = Field(
        default=None,
        description="Radio (`rf`) or `optical` terminals. Both ends of a link use the same medium.",
    )
    mount: Identifier | None = Field(
        default=None, description="Terminals of the mount with this name on the node model."
    )

    @model_validator(mode="after")
    def _exactly_one_operator(self) -> TerminalSelector:
        present = [
            field
            for field in ("all", "any", "not_", "role", "medium", "mount")
            if getattr(self, field) is not None
        ]
        if len(present) != 1:
            raise ValueError("terminal selector must contain exactly one set operator or predicate")
        return self


class Endpoint(BaseModel):
    """One end of a link rule: which nodes, and which of their terminals."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    select: NodeSelector = Field(description="Nodes at this end of the link.")
    terminal: TerminalSelector = Field(description="Terminals these nodes use for the link.")
    min_elevation_deg: Annotated[FiniteFloat, Field(ge=0, le=90)] | None = Field(
        default=None,
        description=(
            "How high above the horizon a satellite must stand before a ground station links to "
            "it. Only the ground end of an access rule takes it, and a higher limit of the site "
            "still applies."
        ),
    )


class VisibleCandidatesTopology(BaseModel):
    """Any node of one end may link to any node of the other. Links come and go as nodes move."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["visible_candidates"] = Field(
        description="`visible_candidates`: links come and go as nodes move."
    )
    n: PositiveInteger | None = Field(
        default=None,
        description=(
            "The most links each node holds at once on this rule. Without it, a node holds as many "
            "as its matching terminals allow."
        ),
    )


class NearestStartTopology(BaseModel):
    """Fixed neighbors, picked by distance when the session starts. Use it inside a constellation
    whose satellites keep their neighbors."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["nearest_start"] = Field(
        description="`nearest_start`: neighbors are picked once, when the session starts."
    )
    n: PositiveInteger = Field(
        description=(
            "The most neighbors each node gets. NodalArc picks the nearest ones at the session's "
            "start and keeps them for the whole session."
        )
    )


class ExplicitPair(BaseModel):
    """Two nodes that may link."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    a: Identifier = Field(description="One node, by its name inside its segment.")
    b: Identifier = Field(description="The other node, by its name inside its segment.")

    @model_validator(mode="after")
    def _no_self_pair(self) -> ExplicitPair:
        if self.a == self.b:
            raise ValueError("explicit link pair endpoints must differ")
        return self


class ExplicitPairsTopology(BaseModel):
    """Pairs you list yourself. No other pair links on the rule."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["explicit_pairs"] = Field(
        description="`explicit_pairs`: only the pairs you list may link."
    )
    pairs: tuple[ExplicitPair, ...] = Field(
        min_length=1, description="Pairs that may link. List each pair once, in either order."
    )

    @model_validator(mode="after")
    def _unique_undirected_pairs(self) -> ExplicitPairsTopology:
        seen: set[frozenset[str]] = set()
        for pair in self.pairs:
            key = frozenset((pair.a, pair.b))
            if key in seen:
                raise ValueError(f"duplicate explicit pair: {sorted(key)}")
            seen.add(key)
        return self


LinkTopology = Annotated[
    VisibleCandidatesTopology | NearestStartTopology | ExplicitPairsTopology,
    Field(discriminator="mode"),
]

if {
    get_args(topology.model_fields["mode"].annotation)[0]
    for topology in get_args(get_args(LinkTopology)[0])
} != set(get_args(TopologyMode.__value__)):
    raise RuntimeError("TopologyMode must list exactly the grammar's topology modes")


class LinkRuleConstraints(BaseModel):
    """Limits on a link rule besides those of its terminals."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_links_per_node: (
        PositiveInteger
        | Annotated[dict[Identifier, PositiveInteger], AfterValidator(FrozenDict)]
        | None
    ) = Field(
        default=None,
        description=(
            "The most pairs this rule may give any node, as one number or one per segment. "
            "NodalArc refuses a session whose rule gives a node more."
        ),
    )
    max_range_km: PositiveFiniteFloat | None = Field(
        default=None,
        description=(
            "The longest link this rule allows. Not supported yet: NodalArc refuses a session that "
            "states it."
        ),
    )
    require_mutual_visibility: StrictBoolean | None = Field(
        default=None,
        description=(
            "Link only nodes that see each other. Not supported yet: NodalArc refuses a session "
            "that states it."
        ),
    )

    @model_validator(mode="after")
    def _validate_per_segment_caps(self) -> LinkRuleConstraints:
        if isinstance(self.max_links_per_node, FrozenDict):
            if not self.max_links_per_node:
                raise ValueError("max_links_per_node map must not be empty")
            for segment_id, value in self.max_links_per_node.items():
                if not isinstance(segment_id, str) or not segment_id:
                    raise ValueError("max_links_per_node segment ids must be non-empty strings")
                if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                    raise ValueError("max_links_per_node values must be positive integers")
        return self


class LinkRule(BaseModel):
    """Which nodes may link to which, and with which terminals. Physics still decides when a link
    is possible."""

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    id: Identifier = Field(description="A name for the rule. Each rule of a session has its own.")
    enabled: StrictBoolean = Field(
        default=True, description="Set it to false to keep a rule in the file without using it."
    )
    endpoints: tuple[Endpoint, Endpoint] = Field(description="The two ends of the link.")
    topology: LinkTopology = Field(
        description="Which nodes of one end may link to which nodes of the other."
    )
    constraints: LinkRuleConstraints | None = Field(
        default=None, description="Further limits on the rule."
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels of your own. NodalArc keeps them and does nothing with them.",
    )

    @model_validator(mode="after")
    def _unique_tags(self) -> LinkRule:
        if self.tags is not None and len(set(self.tags)) != len(self.tags):
            raise ValueError("link rule tags must not contain duplicates")
        return self


NodeSelector.model_rebuild()
TerminalSelector.model_rebuild()
