# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""No two links or emulated LANs of a session have one tunnel number.

A server refuses a second tunnel with a number it has. Of two such links that meet on a server, one
stays down for the whole session.
"""

from __future__ import annotations

import pytest
import yaml
from nodalarc.resolve_session import resolve_session
from nodalarc.vxlan import VNI_MAX, VNI_MIN, distinct_vnis

from tests.catalog_session_fixtures import SHIPPED_ROOT, shipped_read_view

SESSIONS = sorted(path.stem for path in (SHIPPED_ROOT / "sessions").glob("*.yaml"))


def _numbers(name: str) -> dict[str, int]:
    session = yaml.safe_load((SHIPPED_ROOT / "sessions" / f"{name}.yaml").read_text())
    return resolve_session(session, catalog=shipped_read_view()).tunnel_numbers()


@pytest.mark.parametrize("name", SESSIONS)
def test_every_link_and_lan_of_a_shipped_session_has_a_number_of_its_own(name: str) -> None:
    numbers = _numbers(name)
    assert numbers
    assert len(set(numbers.values())) == len(numbers)
    assert all(VNI_MIN <= number <= VNI_MAX for number in numbers.values())


def test_a_link_changes_its_number_only_for_another_that_has_it() -> None:
    """Some links of the largest walker session hash alike, so this one needs the detection."""
    numbers = _numbers("earth-leo-walker")
    alone = {identity: distinct_vnis([identity])[identity] for identity in numbers}
    moved = {identity for identity in numbers if numbers[identity] != alone[identity]}
    assert moved
    for identity in moved:
        assert [other for other in numbers if numbers[other] == alone[identity]]
