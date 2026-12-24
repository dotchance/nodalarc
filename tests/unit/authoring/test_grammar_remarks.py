# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""The grammar reference states every field of the models, and says of it what they say."""

from __future__ import annotations

import importlib.util
from pathlib import Path

GENERATOR = Path(__file__).resolve().parents[3] / "scripts/gen_grammar_remarks.py"


def test_the_grammar_reference_says_what_the_models_say() -> None:
    spec = importlib.util.spec_from_file_location("gen_grammar_remarks", GENERATOR)
    assert spec is not None and spec.loader is not None
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    document = generator.REFERENCE.read_text(encoding="utf-8")
    assert generator.render(document) == document, (
        "the reference is stale: uv run python scripts/gen_grammar_remarks.py"
    )
