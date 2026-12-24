# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Write each field's description from the models into the grammar reference, as EBNF remarks.

`docs/ops/configuration-grammar.md` states the grammar in EBNF. A remark above each key says what
the field is for, in the words the Builder shows. The words have one home, the models, so a remark
is never written by hand: this script drops every remark and writes them again.

Usage: uv run python scripts/gen_grammar_remarks.py
"""

from __future__ import annotations

import inspect
import re
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import get_args

from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from nodalarc.models import catalog, link_rules, segment_session, segments  # noqa: E402

REFERENCE = ROOT / "docs/ops/configuration-grammar.md"
WIDTH = 100
MODELS: dict[str, type[BaseModel]] = {
    name: model
    for module in (segments, catalog, link_rules, segment_session)
    for name, model in vars(module).items()
    if inspect.isclass(model)
    and issubclass(model, BaseModel)
    and model.__module__ == module.__name__
}
# Productions whose name differs from their model's.
MODEL_OF = {
    "BodyFixedFrame": "BodyFixedFrameWrapper",
    "EphemerisAnchorFrame": "EphemerisAnchorFrameWrapper",
    "Session": "SegmentSessionConfig",
    "ResourceAmounts": "ProfileResourceAmounts",
}
# Keys of a plain mapping inside a field. The field's own description covers them.
UNDESCRIBED_KEYS = {("ExternalEphemerisLagrange", "path")}
_PRODUCTION = re.compile(r"^([A-Za-z0-9]+)\s*= ")
_KEY = re.compile(r'^(\s*)(?:[A-Za-z0-9]+\s*= MappingBegin, )?(?:\[ )?"([a-z0-9_]+)",')


def _models_in(annotation: object) -> Iterator[type[BaseModel]]:
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
        yield annotation
    for argument in get_args(annotation):
        yield from _models_in(argument)


def _description(model: type[BaseModel], key: str) -> str | None:
    """What a model says of a key, or a model written out inside it in the same production."""
    for candidate in (
        model,
        *(m for field in model.model_fields.values() for m in _models_in(field.annotation)),
    ):
        for name, field in candidate.model_fields.items():
            if (field.alias or name) == key:
                return field.description
    return None


def _remark(text: str, indent: str) -> list[str]:
    return textwrap.wrap(
        f"(* {' '.join(text.split())} *)",
        WIDTH,
        initial_indent=indent,
        subsequent_indent=indent + "   ",
        break_on_hyphens=False,
    )


def render(document: str) -> str:
    """The document with its remarks written from the models. Refuses a key the model does not
    have, and a field of the model that its production leaves out."""
    out: list[str] = []
    stated: set[str] = set()
    in_grammar = in_remark = False
    model: type[BaseModel] | None = None
    for line in document.split("\n"):
        if line.startswith("```"):
            in_grammar, model = line == "```ebnf", None
        elif in_grammar:
            in_remark = in_remark or line.lstrip().startswith("(*")
            if in_remark:
                in_remark = not line.rstrip().endswith("*)")
                continue
            production = _PRODUCTION.match(line)
            if production is not None:
                name = production[1]
                model, stated = MODELS.get(MODEL_OF.get(name, name)), set()
                if model is not None:
                    out += _remark(model.__doc__ or "", "")
            if model is not None and (key := _KEY.match(line)) is not None:
                description = _description(model, key[2])
                if description is not None:
                    out += _remark(description, key[1])
                    stated.add(key[2])
                elif (model.__name__, key[2]) not in UNDESCRIBED_KEYS:
                    raise ValueError(f"{model.__name__} has no described field {key[2]!r}")
            if line.rstrip().endswith(";"):
                if model is not None:
                    left_out = {
                        field.alias or name for name, field in model.model_fields.items()
                    } - stated
                    if left_out:
                        raise ValueError(f"the reference leaves out {sorted(left_out)} of {model}")
                model = None
        out.append(line)
    return "\n".join(out)


if __name__ == "__main__":
    REFERENCE.write_text(render(REFERENCE.read_text(encoding="utf-8")), encoding="utf-8")
    print(f"wrote {REFERENCE.relative_to(ROOT)}")
