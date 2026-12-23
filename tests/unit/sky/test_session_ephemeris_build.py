# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Tests for build_session_ephemeris() and epoch_id stamping."""

from __future__ import annotations

from datetime import UTC, datetime

from nodalarc.link_metadata import LinkRuleMetadata
from nodalarc.models.events import (
    EphemerisNodeFixed,
    EphemerisNodeKeplerian,
    EphemerisNodeTLE,
)
from nodalarc.models.ground_policy import HandoverPolicySpec, SelectionPolicySpec
from nodalarc.models.session import GroundSchedulingConfig
from nodalarc.models.terminal_physics import TerminalBoresight
from nodalarc.ome_runtime import (
    GroundStation,
    GroundStationFile,
    GroundTerminal,
    IslTerminal,
    SatelliteNode,
)
from ome.event_stream import build_link_state_snapshot, build_session_ephemeris, build_step_context
from ome.snapshot_builder import LinkSnapshotSource

from tests.conftest import load_runtime_ome_test_inputs
from tests.ome_runtime_fixtures import StaticOmeAddressing
from tests.physics_fixtures import EARTH_TEST_BODY_FRAMES, earth_elements_from_params, physics_for


def _ground_scheduling() -> GroundSchedulingConfig:
    return GroundSchedulingConfig(
        selection_policy=SelectionPolicySpec(name="highest-elevation", params={}),
        handover_policy=HandoverPolicySpec(name="none", params={}),
    )


def _identity(*node_ids: str) -> dict[str, dict[str, object]]:
    """The resolved identity OME hands the ephemeris for every node it names."""
    return {
        node_id: {"segment_id": "earth", "local_node_id": node_id, "namespace": "earth"}
        for node_id in node_ids
    }


def _load_test_ctx():
    """Two independently mutable satellites and one fixed node for ephemeris checks."""
    sats = [
        SatelliteNode(
            plane=0,
            slot=slot,
            elements=earth_elements_from_params(550.0, 53.0, 22.5, 45.0 + slot * 90.0),
            elements_epoch_unix=EPOCH,
            isl_terminal_count=0,
            ground_terminal_count=0,
            node_id=f"sat-p00s{slot:02d}",
            central_body="earth",
            propagator_id="j2-mean-elements",
        )
        for slot in range(2)
    ]
    gs_file = GroundStationFile(
        default_terminals=[
            GroundTerminal(
                type="rf",
                count=1,
                interface_indices=(0,),
                tracking_capacity=1,
                max_range_km=2000.0,
                field_of_regard_deg=120.0,
                max_tracking_rate_deg_s=1.5,
                boresight=TerminalBoresight(mode="local_vertical"),
            )
        ],
        stations=[
            GroundStation(name="gs-test", lat_deg=39.0, lon_deg=-77.0, reference_body="earth")
        ],
        default_selection_policy=SelectionPolicySpec(name="highest-elevation", params={}),
    )
    addressing = StaticOmeAddressing(
        satellite_ids=tuple(sat.node_id for sat in sats),
        ground_station_ids=("gs-test",),
    )

    ctx = build_step_context(
        long_delay_access_pairs=frozenset(),
        assigned_space_pairs=(),
        satellites=sats,
        addressing=addressing,
        gs_file=gs_file,
        neighbors=frozenset(),
        propagator_id="j2-mean-elements",
        ground_scheduling=_ground_scheduling(),
        ground_candidate_satellites_by_gs={"gs-test": ()},
        node_metadata=_identity(*(sat.node_id for sat in sats), "gs-test"),
        body_frames=EARTH_TEST_BODY_FRAMES,
        physics=physics_for("earth"),
    )
    return ctx, sats, gs_file


# Element validity epoch of the constructed satellites.
EPOCH = 1780876800.0  # 2026-06-08T00:00:00 UTC


class TestBuildSessionEphemeris:
    def test_epoch_matches_the_owned_anchor(self):
        """The shipped session's element epoch and node population reach the wire."""
        session, resolved, gs_file, sats, addressing, space_pairs, candidates = (
            load_runtime_ome_test_inputs(origin="test.session_ephemeris")
        )
        start = datetime.fromisoformat(resolved.time.start_time.replace("Z", "+00:00")).timestamp()
        ctx = build_step_context(
            long_delay_access_pairs=frozenset(),
            assigned_space_pairs=space_pairs,
            satellites=sats,
            addressing=addressing,
            gs_file=gs_file,
            neighbors=frozenset(),
            propagator_id=session.orbit.propagator,
            ground_scheduling=session.scheduling.ground,
            ground_candidate_satellites_by_gs=candidates,
            ground_link_model=session.ground_link_model,
            node_metadata=session.node_metadata,
            body_frames=session.body_frames,
            physics=session.physics,
        )
        for sat in sats:
            assert sat.elements_epoch_unix == start
        eph = build_session_ephemeris(ctx, start, epoch_id=0)
        assert set(eph.nodes) == {sat.node_id for sat in sats} | set(ctx.gs_positions)

    def test_wire_elements_are_advanced_to_a_later_epoch(self):
        """A later wire epoch carries every advanced field, never a relabel.

        All six element fields are asserted, and an eccentric J2 satellite
        joins the real circular population so every secular component
        (RAAN, argument of perigee, mean anomaly) provably changes.
        """
        import math as _math

        from nodalarc.ome_runtime import SatelliteNode, satellite_propagator_id
        from nodalarc.orbital import OrbitalElements
        from nodalarc.physics import advance_mean_elements
        from nodalarc.physics.satellites import orbit_model_for

        ctx, sats, _ = _load_test_ctx()
        eccentric = SatelliteNode(
            plane=9,
            slot=9,
            elements=OrbitalElements(
                semi_major_axis_km=26_600.0,
                eccentricity=0.74,
                inclination_rad=_math.radians(63.4),
                raan_rad=_math.radians(270.0),
                argument_of_perigee_rad=_math.radians(270.0),
                mean_anomaly_rad=_math.radians(10.0),
            ),
            elements_epoch_unix=EPOCH,
            isl_terminal_count=0,
            ground_terminal_count=0,
            node_id="earth-test-sat-p09s09",
            central_body="earth",
            propagator_id="j2-mean-elements",
        )
        probe_sats = [*sats[:3], eccentric]
        ctx.satellites.append(eccentric)
        ctx.node_metadata.update(_identity(eccentric.node_id))
        try:
            shifted = EPOCH + 3600.0
            eph = build_session_ephemeris(ctx, shifted, epoch_id=1)
        finally:
            ctx.satellites.remove(eccentric)

        for sat in probe_sats:
            nid = sat.node_id
            node = eph.nodes[nid]
            expected = advance_mean_elements(
                sat.elements,
                3600.0,
                body_frame=ctx.body_frames[sat.central_body],
                model=orbit_model_for(satellite_propagator_id(sat, ctx.propagator_id)),
            )
            assert node.semi_major_axis_km == expected.semi_major_axis_km
            assert node.eccentricity == expected.eccentricity
            assert abs(_math.radians(node.inclination_deg) - expected.inclination_rad) < 1e-12
            assert abs(_math.radians(node.raan_deg) - expected.raan_rad) < 1e-12
            assert (
                abs(_math.radians(node.argument_of_perigee_deg) - expected.argument_of_perigee_rad)
                < 1e-12
            )
            assert abs(_math.radians(node.mean_anomaly_deg) - expected.mean_anomaly_rad) < 1e-12
            assert node.raan_deg != _math.degrees(sat.elements.raan_rad)
            assert node.mean_anomaly_deg != _math.degrees(sat.elements.mean_anomaly_rad)
            if sat.elements.eccentricity > 0.0:
                assert node.argument_of_perigee_deg != _math.degrees(
                    sat.elements.argument_of_perigee_rad
                )

    def test_satellite_mapped_to_configured_mean_element_propagator(self):
        ctx, sats, _ = _load_test_ctx()
        eph = build_session_ephemeris(ctx, EPOCH, epoch_id=0)
        sat = eph.nodes[sats[0].node_id]
        assert isinstance(sat, EphemerisNodeKeplerian)
        assert sat.type == "keplerian"
        assert sat.plane == 0
        assert sat.slot == 0
        assert sat.semi_major_axis_km > 6500  # must be a valid LEO-size orbit
        assert sat.propagator == ctx.propagator_id

    def test_j2_ephemeris_preserves_propagator_identity(self):
        ctx, sats, gs_file = _load_test_ctx()
        ctx = build_step_context(
            long_delay_access_pairs=frozenset(),
            assigned_space_pairs=(),
            satellites=sats,
            addressing=ctx.addressing,
            gs_file=gs_file,
            neighbors=frozenset(),
            propagator_id="j2-mean-elements",
            ground_scheduling=_ground_scheduling(),
            ground_candidate_satellites_by_gs=ctx.ground_candidate_satellites_by_gs,
            ground_link_model=ctx.ground_link_model,
            node_metadata=ctx.node_metadata,
            body_frames=ctx.body_frames,
            physics=ctx.physics,
        )
        eph = build_session_ephemeris(ctx, EPOCH, epoch_id=0)
        sat = eph.nodes[sats[0].node_id]
        assert isinstance(sat, EphemerisNodeKeplerian)
        assert sat.propagator == "j2-mean-elements"

    def test_mixed_ephemeris_uses_per_satellite_propagator_identity(self):
        ctx, sats, gs_file = _load_test_ctx()
        sats = list(sats)
        sats[0].propagator_id = "two-body"
        for sat in sats[1:]:
            sat.propagator_id = "j2-mean-elements"
        ctx = build_step_context(
            long_delay_access_pairs=frozenset(),
            assigned_space_pairs=(),
            satellites=sats,
            addressing=ctx.addressing,
            gs_file=gs_file,
            neighbors=frozenset(),
            propagator_id="mixed",
            ground_scheduling=_ground_scheduling(),
            ground_candidate_satellites_by_gs=ctx.ground_candidate_satellites_by_gs,
            ground_link_model=ctx.ground_link_model,
            node_metadata=ctx.node_metadata,
            body_frames=ctx.body_frames,
            physics=ctx.physics,
        )

        eph = build_session_ephemeris(ctx, EPOCH, epoch_id=0)

        first = eph.nodes[sats[0].node_id]
        second = eph.nodes[sats[1].node_id]
        assert isinstance(first, EphemerisNodeKeplerian)
        assert isinstance(second, EphemerisNodeKeplerian)
        assert first.propagator == "two-body"
        assert second.propagator == "j2-mean-elements"

    def test_tle_satellite_mapped_to_tle_ephemeris(self):
        node_id = "tle-sat-p00s00"
        sats = [
            SatelliteNode(
                plane=0,
                slot=0,
                elements=earth_elements_from_params(420.0, 51.6, 21.5, 21.8),
                isl_terminal_count=2,
                ground_terminal_count=1,
                node_id=node_id,
                local_node_id="sat-P00S00",
                segment_id="tle",
                central_body="earth",
                isl_terminals=(
                    IslTerminal(
                        type="optical",
                        count=2,
                        max_range_km=5000.0,
                        max_tracking_rate_deg_s=3.0,
                        field_of_regard_deg=360.0,
                    ),
                ),
                tle_line_1=(
                    "1 25544U 98067A   21075.51041667  .00001264  00000-0  29660-4 0  9993"
                ),
                tle_line_2=(
                    "2 25544  51.6442  21.5417 0002426  95.1670  21.8444 15.48974333273145"
                ),
                norad_id=25544,
            )
        ]
        ctx = build_step_context(
            long_delay_access_pairs=frozenset(),
            assigned_space_pairs=(),
            satellites=sats,
            addressing=StaticOmeAddressing(satellite_ids=(node_id,)),
            gs_file=None,
            neighbors=frozenset(),
            propagator_id="sgp4-tle",
            node_metadata={
                node_id: {"segment_id": "tle", "local_node_id": "sat-P00S00", "namespace": "tle"}
            },
            body_frames=EARTH_TEST_BODY_FRAMES,
            physics=physics_for("earth"),
        )

        eph = build_session_ephemeris(ctx, EPOCH, epoch_id=0)
        sat = eph.nodes["tle-sat-p00s00"]
        assert isinstance(sat, EphemerisNodeTLE)
        assert sat.type == "tle"
        assert sat.norad_id == 25544
        assert sat.tle_line_1.startswith("1 25544")

    def test_node_metadata_carried_into_session_ephemeris(self):
        ctx, sats, gs_file = _load_test_ctx()
        sat_id = sats[0].node_id
        gs_id = next(iter(ctx.gs_positions))
        ctx = build_step_context(
            long_delay_access_pairs=frozenset(),
            assigned_space_pairs=(),
            satellites=sats,
            addressing=ctx.addressing,
            gs_file=gs_file,
            neighbors=frozenset(),
            propagator_id=ctx.propagator_id,
            ground_scheduling=_ground_scheduling(),
            ground_candidate_satellites_by_gs=ctx.ground_candidate_satellites_by_gs,
            ground_link_model=ctx.ground_link_model,
            body_frames=ctx.body_frames,
            physics=ctx.physics,
            node_metadata={
                **ctx.node_metadata,
                sat_id: {
                    "segment_id": "leo",
                    "local_node_id": "sat-P00S00",
                    "namespace": "leo",
                    "tags": ("earth", "leo", "access"),
                },
                gs_id: {
                    "segment_id": "ground",
                    "local_node_id": "gs-denver",
                    "namespace": "ground",
                    "tags": ("earth", "ground"),
                },
            },
        )

        eph = build_session_ephemeris(ctx, EPOCH, epoch_id=0)

        sat = eph.nodes[sat_id]
        gs = eph.nodes[gs_id]
        assert isinstance(sat, EphemerisNodeKeplerian)
        assert sat.segment_id == "leo"
        assert sat.local_node_id == "sat-P00S00"
        assert sat.namespace == "leo"
        assert sat.tags == ("earth", "leo", "access")
        assert isinstance(gs, EphemerisNodeFixed)
        assert gs.segment_id == "ground"
        assert gs.local_node_id == "gs-denver"
        assert gs.namespace == "ground"
        assert gs.tags == ("earth", "ground")

    def test_node_count_matches_constellation(self):
        ctx, sats, gs_file = _load_test_ctx()
        eph = build_session_ephemeris(ctx, EPOCH, epoch_id=0)
        expected_sats = len(sats)
        expected_gs = len(gs_file.stations) if gs_file else 0
        assert len(eph.nodes) == expected_sats + expected_gs

    def test_orbital_elements_consistency(self):
        """Elements in ephemeris should match the original satellite elements."""
        ctx, sats, _ = _load_test_ctx()
        eph = build_session_ephemeris(ctx, EPOCH, epoch_id=0)

        import math

        for sat in sats[:3]:
            nid = sat.node_id
            node = eph.nodes[nid]
            assert isinstance(node, EphemerisNodeKeplerian)
            assert abs(node.semi_major_axis_km - sat.elements.semi_major_axis_km) < 0.001
            assert abs(node.eccentricity - sat.elements.eccentricity) < 1e-12
            assert (
                abs(
                    node.argument_of_perigee_deg
                    - math.degrees(sat.elements.argument_of_perigee_rad)
                )
                < 0.001
            )
            assert abs(node.mean_anomaly_deg - math.degrees(sat.elements.mean_anomaly_rad)) < 0.001
            assert abs(node.inclination_deg - math.degrees(sat.elements.inclination_rad)) < 0.001


class TestLinkStateSnapshotEpochId:
    def test_snapshot_carries_declared_link_rule_metadata(self):
        pair = ("leo-sat-p00s00", "meo-sat-p00s00")
        snap = build_link_state_snapshot(
            LinkSnapshotSource(
                isl_state={pair: (True, True)},
                ground_state={},
                associations={},
                pending_teardowns={},
                ranges_km={pair: 2000.0},
                latencies_ms={pair: (6.6713, 6.6716)},
                contacts_opened={},
            ),
            interface_map={pair: ("isl0", "isl1")},
            terminal_interface_names={},
            handover_modes={},
            mbb_overlap_ticks={},
            sim_time=datetime(2025, 1, 1, tzinfo=UTC),
            seq=1,
            interval_s=5.0,
            rule_map={
                pair: LinkRuleMetadata(
                    link_rule_id="leo-to-meo-relay-candidates",
                    topology_mode="nearest_start",
                    endpoint_segments=("leo", "meo"),
                )
            },
        )

        restored = type(snap).model_validate_json(snap.model_dump_json())
        link = restored.links[0]
        assert link.link_rule_id == "leo-to-meo-relay-candidates"
        assert link.topology_mode == "nearest_start"
        assert link.endpoint_segments == ("leo", "meo")
