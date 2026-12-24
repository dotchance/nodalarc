# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Runtime naming contract tests."""

import pytest
from nodalarc.runtime_naming import (
    medium_host_names,
    terminal_host_name,
    validate_runtime_node_id,
    vxlan_tunnel_name,
)
from nodalarc.vxlan import VNI_MAX, VNI_MIN


def test_host_interface_names_are_bounded_and_terminal_distinct():
    node_id = "space-sat-p00s00"
    names = {
        terminal_host_name(node_id, "isl0"),
        terminal_host_name(node_id, "isl1"),
        terminal_host_name(node_id, "gnd0"),
        terminal_host_name(node_id, "gnd1"),
        terminal_host_name("ground-gs-denver", "term0"),
        terminal_host_name("ground-gs-denver", "term1"),
        *medium_host_names(node_id, "isl0"),
        *medium_host_names("ground-gs-denver", "term0"),
    }
    assert len(names) == 10
    assert all(len(name) <= 15 for name in names)


def test_runtime_node_id_rejects_kubernetes_unsafe_values():
    with pytest.raises(ValueError, match="lowercase DNS-label safe"):
        validate_runtime_node_id("space-SAT-p00s00")
    with pytest.raises(ValueError, match="Kubernetes label value limit"):
        validate_runtime_node_id("n" * 64)


def test_vxlan_tunnel_names_are_distinct_over_the_whole_vni_space():
    # VNI 100000 shared a name with VNI 1 under the retired rule.
    names = [vxlan_tunnel_name(vni) for vni in (1, 100000, VNI_MAX)]

    assert names[0] == "vx000001"
    assert len(set(names)) == 3
    assert all(len(name) <= 15 for name in names)


@pytest.mark.parametrize("vni", [0, VNI_MIN - 1, VNI_MAX + 1, True, "7", 1.0])
def test_vxlan_tunnel_names_refuse_values_outside_the_vni_space(vni):
    with pytest.raises((ValueError, TypeError)):
        vxlan_tunnel_name(vni)
