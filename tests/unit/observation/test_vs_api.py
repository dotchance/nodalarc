# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Unit tests for VS-API — state management via SessionContext and snapshot construction."""

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import get_args

import pytest
import yaml
from nats.aio.msg import Msg
from nodalarc.catalog_closure import FilesystemCatalogReadView
from nodalarc.catalog_paths import CatalogRoots
from nodalarc.catalog_upload import CatalogUpload, encode_catalog_upload
from nodalarc.content_identity import sha256_digest
from nodalarc.db.queries import (
    insert_snapshot,
    query_nearest_snapshot,
)
from nodalarc.db.schema import create_tables
from nodalarc.models.events import (
    EphemerisNodeFixed,
    EphemerisNodeTLE,
    PlaybackRefusalReason,
    SessionEphemeris,
)
from nodalarc.models.resolved_session import InterfaceRates, SourceContext
from nodalarc.models.vs_api import (
    DebugControlAcknowledgedFact,
    LinkDecisionTrace,
    LinkState,
    NodeState,
    StampedOpsEvent,
    StateSnapshot,
)
from nodalarc.prepared_session import (
    PreparedSessionFiles,
    PreparedSessionSource,
    prepare_session_files,
)
from nodalarc.project_info import project_version
from nodalarc.resolve_session import resolve_session_with_assets
from vs_api.session_context import SessionContext, _link_class, _link_key

from tests.asgi_client import ASGITestClient as TestClient
from tests.catalog_session_fixtures import shipped_read_view
from tests.physics_fixtures import EARTH_TEST_EPHEMERIS_BODY_FRAMES, physics_for

ISS_TLE_EPOCH = 1615896900.000275
ISS_TLE_LINE_1 = "1 25544U 98067A   21075.51041667  .00001264  00000-0  29660-4 0  9993"
ISS_TLE_LINE_2 = "2 25544  51.6442  21.5417 0002426  95.1670  21.8444 15.48974333273145"
CATALOG_SESSION = Path("catalog/nodalarc/sessions/earth-leo-heo-geo-luna-reachability.yaml")
SHIPPED_ROOT = Path("catalog/nodalarc")


class _Message:
    """A NATS message as a handler receives it: the payload bytes, and nothing else unless set."""

    data: bytes
    metadata: Msg.Metadata


def _commanded(pairs) -> list:
    """Proven links as an ActualLinkSnapshot lists them; VS-API reads only their pairs."""
    from nodalarc.models.scheduler_ops import CommandedLink

    return [
        CommandedLink(
            pair=list(pair), interfaces=["term0", "gnd0"], netem_ms=[2.0, 2.0], carrier=[True, True]
        )
        for pair in pairs
    ]


def _public_link(node_a: str, node_b: str, *, interface_a: str, interface_b: str):
    from nodalarc.models.vs_api import LinkState

    return LinkState(
        node_a=node_a,
        node_b=node_b,
        state="active",
        link_type="ground",
        link_reason="",
        latency_a_to_b_ms=2.0,
        latency_b_to_a_ms=2.0,
        transmit_mbps_a=100.0,
        receive_mbps_a=100.0,
        transmit_mbps_b=100.0,
        receive_mbps_b=100.0,
        range_km=600.0,
        range_sim_time=datetime(2026, 1, 1, tzinfo=UTC),
        traffic_load_pct=None,
        interface_a=interface_a,
        interface_b=interface_b,
    )


def _ops_event_dict(code: str) -> dict:
    """An ops event as a service publishes it."""
    return {
        "timestamp": "2026-09-24T12:00:00+00:00",
        "session_id": "run-1",
        "source": "scheduler",
        "hostname": "sched-0",
        "level": "error",
        "code": code,
        "message": "",
        "details": None,
    }


def _ops(seq: int, code: str = "E") -> StampedOpsEvent:
    return StampedOpsEvent.model_validate({**_ops_event_dict(code), "seq": seq})


def _frame(
    *ops: StampedOpsEvent,
    at: datetime = datetime(2026, 9, 24, 12, 0, tzinfo=UTC),
    session_status_detail: str | None = None,
) -> StateSnapshot:
    """A state frame as VS-API builds it, with no nodes or links."""
    return StateSnapshot(
        sim_time=at,
        wall_time=at,
        session_id="run-history-0001",
        nodes=[],
        links=[],
        traced_paths=[],
        recent_events=[],
        session_status="ready",
        session_status_detail=session_status_detail,
        history_recording=None,
        ops_events=list(ops),
        ops_log_token="token",
        debug_events=[],
        debug_control=[],
        debug_subscription_open=False,
    )


class TestOpsEventVisibility:
    def test_operator_stream_hides_routine_success_telemetry(self):
        import vs_api.main as m

        events = [
            {
                "level": "info",
                "code": "COMMAND_APPLIED",
                "message": "BatchLinkUp applied",
                "details": {"command_type": "BatchLinkUp"},
            },
            {
                "level": "info",
                "code": "DISPATCH_ACTUATOR",
                "message": "Actuation latency op=SetLatency pairs=323 agents=3 elapsed_ms=624.7 succeeded=323 failed=0",
                "details": None,
            },
            {
                "level": "warning",
                "code": "DISPATCH_ACTUATOR",
                "message": "Actuation latency op=BatchLinkUp pairs=3 agents=2 elapsed_ms=1200.0 succeeded=1 failed=2",
                "details": None,
            },
            {
                "level": "error",
                "code": "COMMAND_FAILED",
                "message": "KernelInventory failed",
                "details": {"command_type": "KernelInventory"},
            },
        ]

        visible = [e for e in events if m.is_operator_visible_ops_event(e)]

        assert visible == events[2:]


class TestLinkClass:
    def test_an_isl_inside_one_segment_is_an_isl(self):
        assert _link_class("isl", ("leo", "leo")) == "isl"

    def test_an_isl_between_two_segments_is_inter_constellation(self):
        assert _link_class("isl", ("leo", "meo")) == "inter_constellation"

    def test_an_inter_body_link_is_an_inter_body_relay(self):
        assert _link_class("inter_body", ("earth-relay", "luna-relay")) == "inter_body_relay"

    def test_an_access_link_is_a_ground_link(self):
        assert _link_class("access", ("ground", "leo")) == "ground"


def _session_yaml_text(name: str = "earth-leo-simple") -> str:
    raw = yaml.safe_load(CATALOG_SESSION.read_text(encoding="utf-8"))
    raw["session"]["name"] = name
    return yaml.dump(raw, sort_keys=False)


@cache
def _runtime_fixture(session_yaml: str, run_id: str) -> tuple[PreparedSessionFiles, CatalogUpload]:
    root_yaml = session_yaml.encode()
    prepared = prepare_session_files(
        root_yaml,
        FilesystemCatalogReadView(CatalogRoots.from_catalog_root(SHIPPED_ROOT)),
        source=PreparedSessionSource(
            logical_id="user:sessions/test-cr-session.yaml",
            origin="test.vs-api.cr",
        ),
        source_revision=sha256_digest(root_yaml),
        available_node_count=1_000_000,
        run_id=run_id or None,
    )
    return prepared, encode_catalog_upload(prepared, upload_id="test-cr-upload")


def _runtime_status_fields(session_yaml: str, run_id: str) -> dict[str, str]:
    prepared, _upload = _runtime_fixture(session_yaml, run_id)
    return {
        "documentDigest": prepared.document_digest,
        "closureDigest": prepared.closure_digest,
        "resolvedSemanticDigest": prepared.resolved_semantic_digest,
        "runtimeRelease": os.environ.get("NODALARC_RELEASE", project_version()),
        "runtimeBuild": os.environ.get("NODAL_BUILD", "dev"),
    }


class _RuntimeConfigMapReader:
    def __init__(self, session_yaml: str, run_id: str) -> None:
        _prepared, upload = _runtime_fixture(session_yaml, run_id)
        self.items = [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": f"test-cr-upload-{index}",
                    "namespace": "nodalarc",
                    "uid": f"uid-{index}",
                    "labels": {"nodalarc.io/catalog-upload": upload.upload_id},
                    "annotations": {"nodalarc.io/catalog-ref": str(entry.ref)},
                },
                "data": {"document.yaml": entry.yaml_bytes.decode()},
            }
            for index, entry in enumerate(upload.catalog_files)
        ]

    def list_namespaced_config_map(
        self,
        namespace: str,
        *,
        label_selector: str,
    ) -> dict[str, list[dict]]:
        assert namespace == "nodalarc"
        assert label_selector == "nodalarc.io/catalog-upload=test-cr-upload"
        return {"items": self.items}


def _constellation_cr(
    *,
    phase: str = "Ready",
    generation: int = 2,
    observed_generation: int = 2,
    ready_pods: int = 43,
    pod_count: int = 43,
    wired_pods: int = 43,
    session_yaml: str | None = None,
    session_run_id: str = "run-test-0001",
    session_name: str | None = "earth-leo-simple",
) -> dict:
    root_yaml = session_yaml if session_yaml is not None else _session_yaml_text()
    status = {
        "phase": phase,
        "observedGeneration": observed_generation,
        "readyPods": ready_pods,
        "podCount": pod_count,
        "wiredPods": wired_pods,
        "sessionRunId": session_run_id,
        **_runtime_status_fields(root_yaml, session_run_id),
    }
    if session_name is not None:
        status["sessionName"] = session_name
    _prepared, upload = _runtime_fixture(root_yaml, session_run_id)
    return {
        "metadata": {
            "generation": generation,
            "namespace": "nodalarc",
            "annotations": {"nodalarc.io/source-id": "nodalarc:sessions/earth-leo-simple.yaml"},
        },
        "spec": {
            "sessionYaml": root_yaml,
            "catalogUpload": upload.selection.model_dump(mode="json"),
            "recordHistory": False,
        },
        "status": status,
    }


def _extract_ready_session(main, cr: dict):
    spec = cr["spec"]
    return main._extract_cr_session(
        cr,
        require_ready=True,
        core_v1=_RuntimeConfigMapReader(
            spec["sessionYaml"],
            str((cr.get("status") or {}).get("sessionRunId") or ""),
        ),
    )


def _make_provenance(**overrides):
    provenance = {
        "geometry_authority": "ome",
        "authority_source": "visibility_event",
        "authority_sim_time": "2026-01-01T00:00:00+00:00",
        "authority_sequence": None,
        "authority_age_ms": 0.0,
        "range_km": 1500.0,
        "orbital_a_to_b_ms": 5.0,
        "orbital_b_to_a_ms": 5.0,
        "substrate_rtt_ms": 0.0,
        "substrate_one_way_ms": 0.0,
        "netem_a_to_b_ms": 5.0,
        "netem_b_to_a_ms": 5.0,
        "rtt_to_one_way_policy": "half-rtt",
    }
    provenance.update(overrides)
    return provenance


# The resolved terminal rates of the ISL both link tests use. Each end is its
# own terminal: sat-P00S00 sends 2000 and sat-P00S01 sends 100.
_ISL_RATES = {
    ("sat-P00S00", "isl0"): InterfaceRates(transmit_mbps=2000.0, receive_mbps=1500.0),
    ("sat-P00S01", "isl1"): InterfaceRates(transmit_mbps=100.0, receive_mbps=2000.0),
}
# The class of the one link a state-only context's session declares.
_ISL_CLASSES = {_link_key("sat-P00S00", "sat-P00S01"): "isl"}


def _make_link_up_event(node_a="sat-P00S00", node_b="sat-P00S01", **overrides):
    """Create a complete LinkUp event dict with all required fields."""
    event = {
        "node_a": node_a,
        "node_b": node_b,
        "interface_a": "isl0",
        "interface_b": "isl1",
        "latency_a_to_b_ms": 5.0,
        "latency_b_to_a_ms": 5.0,
        "range_km": 1500.0,
        "reason": "vis_gained",
        "sim_time": datetime.now(UTC).isoformat(),
        "wall_time": datetime.now(UTC).isoformat(),
        "provenance": _make_provenance(),
    }
    event.update(overrides)
    return event


def _make_link_down_event(node_a="sat-P00S00", node_b="sat-P00S01", **overrides):
    """Create a complete LinkDown event dict with all required fields."""
    event = {
        "node_a": node_a,
        "node_b": node_b,
        "interface_a": "isl0",
        "interface_b": "isl1",
        "reason": "los_blocked",
        "sim_time": datetime.now(UTC).isoformat(),
        "wall_time": datetime.now(UTC).isoformat(),
    }
    event.update(overrides)
    return event


class TestConstellationCRReadiness:
    """VS-API only trusts ready, generation-consistent session CR state."""

    def test_extract_ready_cr_session_accepts_current_ready_generation(self):
        import vs_api.main as m

        ready = _extract_ready_session(m, _constellation_cr())

        assert ready is not None
        assert ready.session_id == "run-test-0001"
        assert ready.session_name == "earth-leo-simple"
        assert ready.generation == 2
        assert ready.session.session.name == "earth-leo-simple"

    def test_extract_ready_cr_session_requires_runtime_identity(self):
        import vs_api.main as m

        with pytest.raises(ValueError, match="sessionRunId"):
            _extract_ready_session(m, _constellation_cr(session_run_id=""))

    def test_extract_ready_cr_session_rejects_observed_generation_mismatch(self):
        import vs_api.main as m

        ready = _extract_ready_session(
            m,
            _constellation_cr(generation=3, observed_generation=2),
        )

        assert ready is None

    def test_generation_current_helper_rejects_stale_error_status(self):
        import vs_api.main as m

        cr = _constellation_cr(phase="Error", generation=3, observed_generation=2)

        assert m.cr_status_observes_current_generation(cr) is False

    def test_generation_current_helper_accepts_current_error_status(self):
        import vs_api.main as m

        cr = _constellation_cr(phase="Error", generation=3, observed_generation=3)

        assert m.cr_status_observes_current_generation(cr) is True

    def test_extract_ready_cr_session_rejects_non_ready_phase(self):
        import vs_api.main as m

        ready = _extract_ready_session(m, _constellation_cr(phase="Wiring"))

        assert ready is None

    def test_extract_ready_cr_session_rejects_incomplete_pod_status(self):
        import vs_api.main as m

        ready = _extract_ready_session(m, _constellation_cr(ready_pods=42, pod_count=43))

        assert ready is None

    @pytest.mark.parametrize(
        ("phase", "shown"),
        [("Creating", "wiring"), ("Wiring", "wiring"), ("Pending", "wiring"), ("Error", "error")],
    )
    def test_a_live_session_that_stops_being_ready_is_not_shown_as_ready(
        self, monkeypatch, phase, shown
    ):
        """The Operator moved a session with a dead container out of Ready, and the page went on
        showing it as ready."""
        import vs_api.main as m
        from vs_api.session_manager import SessionManager

        manager = SessionManager()
        manager._status = "ready"
        monkeypatch.setattr(m, "_session_manager", manager)
        monkeypatch.setattr(m, "_active_context", object())
        cr = _constellation_cr(phase=phase)
        cr["status"]["message"] = "Wired; pods running: 17/18"

        m._show_live_session_not_ready(cr)

        assert (manager.status, manager.status_detail) == (shown, "Wired; pods running: 17/18")

    def test_only_the_live_sessions_own_verdict_changes_what_is_shown(self, monkeypatch):
        import vs_api.main as m
        from vs_api.session_manager import SessionManager

        manager = SessionManager()
        monkeypatch.setattr(m, "_session_manager", manager)
        broken = _constellation_cr(phase="Wiring")
        for status, context, cr in (
            ("switching", object(), broken),  # the switch owns the status until it ends
            ("idle", None, broken),  # no session is on screen
            ("ready", object(), _constellation_cr(phase="Error", observed_generation=1)),
        ):
            manager._status = status
            monkeypatch.setattr(m, "_active_context", context)
            m._show_live_session_not_ready(cr)
            assert manager.status == status

    def test_ready_identity_requires_positive_agreeing_counts(self):
        import vs_api.main as m

        for count in (-1, 0):
            cr = _constellation_cr(ready_pods=count, pod_count=count, wired_pods=count)
            assert m._cr_ready_identity(cr) is None
        assert m._cr_ready_identity(_constellation_cr()) is not None

    def test_extract_ready_cr_session_rejects_incomplete_wiring_status(self):
        import vs_api.main as m

        ready = _extract_ready_session(m, _constellation_cr(wired_pods=42, pod_count=43))

        assert ready is None

    def test_extract_ready_cr_session_requires_status_session_name(self):
        import vs_api.main as m

        with pytest.raises(ValueError, match="sessionName"):
            _extract_ready_session(m, _constellation_cr(session_name=None))

    def test_extract_ready_cr_session_rejects_session_name_mismatch(self):
        import vs_api.main as m

        with pytest.raises(ValueError, match="status.sessionName"):
            _extract_ready_session(m, _constellation_cr(session_name="wrong-name"))

    @pytest.mark.parametrize(
        "field",
        (
            "documentDigest",
            "closureDigest",
            "resolvedSemanticDigest",
            "runtimeRelease",
            "runtimeBuild",
        ),
    )
    def test_extract_ready_cr_session_rejects_runtime_status_mismatch(self, field: str):
        import vs_api.main as m

        cr = _constellation_cr()
        cr["status"][field] = "stale"

        with pytest.raises(ValueError, match=field):
            _extract_ready_session(m, cr)

    @pytest.mark.parametrize(
        ("remove", "match"),
        [
            ("annotations", "nodalarc.io/source-id"),
            ("namespace", "namespace"),
        ],
    )
    def test_extract_ready_cr_session_requires_its_source_id_and_namespace(self, remove, match):
        import vs_api.main as m

        cr = _constellation_cr()
        del cr["metadata"][remove]
        with pytest.raises(ValueError, match=match):
            _extract_ready_session(m, cr)

    def test_extract_ready_cr_session_fails_loudly_without_session_yaml(self):
        import vs_api.main as m

        cr = _constellation_cr()
        cr["spec"]["sessionYaml"] = ""
        with pytest.raises(ValueError, match="sessionYaml"):
            m._extract_cr_session(
                cr,
                require_ready=True,
                core_v1=object(),
            )


class TestSessionContextNetworkIdentity:
    def test_resolved_link_classes_drive_public_link_types(self):
        ctx = SessionContext(
            "run-test-0001",
            resolution=resolve_session_with_assets(
                yaml.safe_load(CATALOG_SESSION.read_text()),
                source_context=SourceContext(origin="test.vs-api"),
                catalog=shipped_read_view(),
            ),
            source_id="nodalarc:sessions/earth-leo-heo-geo-luna-reachability.yaml",
            history_path=None,
        )

        candidates = {
            candidate.rule_id: candidate
            for candidate in ctx.session_resolution.resolved.link_candidates
        }
        leo_to_heo = candidates["leo_to_heo"]
        geo_to_luna = candidates["geo_to_luna"]

        assert ctx._public_link_type(leo_to_heo.node_a, leo_to_heo.node_b) == "inter_constellation"
        assert ctx._public_link_type(geo_to_luna.node_b, geo_to_luna.node_a) == "inter_body_relay"
        with pytest.raises(ValueError, match="not a link candidate"):
            ctx._public_link_type(leo_to_heo.node_a, geo_to_luna.node_b)

    def test_exposes_loopback_and_site_prefix_addresses(self, tmp_path):
        session_path = tmp_path / "session.yaml"
        session_path.write_text(_session_yaml_text())

        ctx = SessionContext(
            "run-test-0001",
            resolution=resolve_session_with_assets(
                yaml.safe_load(session_path.read_text()),
                source_context=SourceContext(origin="test.vs-api"),
                catalog=shipped_read_view(),
            ),
            source_id="test-session",
            history_path=None,
        )

        resolution = resolve_session_with_assets(
            yaml.safe_load(session_path.read_text()),
            source_context=SourceContext(origin="test.vs-api"),
            catalog=shipped_read_view(),
        )
        node = next(n for n in resolution.resolved.nodes if n.node_id == "earth-us-co-denver-gw1")
        assert node.interfaces is not None
        lo0_ipv4 = node.interfaces.lo0.ipv4
        terr0 = node.interfaces.ethernet["terr0"]
        import ipaddress as _ip

        site_prefix = str(_ip.ip_interface(terr0.ipv4).network)
        addresses = ctx._node_addresses_by_id["earth-us-co-denver-gw1"]
        assert any(
            a.purpose == "router_loopback" and a.family == "ipv4" and a.address == lo0_ipv4
            for a in addresses
        )
        assert any(
            a.purpose == "site_prefix" and a.family == "ipv4" and a.address == site_prefix
            for a in addresses
        )
        assert any(
            a.purpose == "site_interface" and a.address == terr0.ipv4 and a.interface == "terr0"
            for a in addresses
        )
        assert ctx._node_primary_prefix_by_id["earth-us-co-denver-gw1"] == site_prefix

    def test_resolved_static_ground_nodes_survive_partial_ome_ephemeris(self):
        ctx = SessionContext(
            "run-test-0001",
            resolution=resolve_session_with_assets(
                yaml.safe_load(Path("catalog/nodalarc/sessions/earth-leo-simple.yaml").read_text()),
                source_context=SourceContext(origin="test.vs-api"),
                catalog=shipped_read_view(),
            ),
            source_id="nodalarc:sessions/earth-leo-simple.yaml",
            history_path=None,
        )
        inactive_id = "earth-us-co-denver-gw2"
        active_id = "earth-us-co-denver-gw1"

        assert inactive_id in ctx.nodes
        inactive = ctx.nodes[inactive_id]
        assert inactive.node_type == "ground_station"
        assert inactive.lat_deg == pytest.approx(39.7392)
        assert inactive.lon_deg == pytest.approx(-104.9903)
        resolution = resolve_session_with_assets(
            yaml.safe_load(Path("catalog/nodalarc/sessions/earth-leo-simple.yaml").read_text()),
            source_context=SourceContext(origin="test.vs-api"),
            catalog=shipped_read_view(),
        )
        resolved_inactive = next(n for n in resolution.resolved.nodes if n.node_id == inactive_id)
        assert resolved_inactive.interfaces is not None
        import ipaddress as _ip

        expected_prefix = str(
            _ip.ip_interface(resolved_inactive.interfaces.ethernet["terr0"].ipv4).network
        )
        assert inactive.prefix == expected_prefix
        assert any(
            address.purpose == "router_loopback"
            and address.address == resolved_inactive.interfaces.lo0.ipv4
            for address in inactive.addresses
        )

        ctx.cached_ephemeris_obj = SessionEphemeris(
            epoch_id=0,
            sim_time=datetime(2026, 6, 8, tzinfo=UTC),
            epoch_unix=1780876800.0,
            body_frames=EARTH_TEST_EPHEMERIS_BODY_FRAMES,
            nodes={
                active_id: EphemerisNodeFixed(
                    lat_deg=39.7392,
                    lon_deg=-104.9903,
                    alt_km=1.609,
                    segment_id="ground",
                    local_node_id="earth-us-co-denver-gw1",
                    namespace="ground",
                    tags=("leo_gateway",),
                    reference_body="earth",
                    frame_id="earth",
                )
            },
        )

        ctx._propagate_positions_from_time(datetime(2026, 6, 8, tzinfo=UTC).isoformat())

        assert inactive_id in ctx.nodes
        assert ctx.nodes[inactive_id] == inactive
        assert active_id in ctx.nodes


class TestPlaybackRoute:
    """VS-API relays a playback command to OME and answers OME's verdict on it."""

    @staticmethod
    def _relay(monkeypatch, reply):
        from types import SimpleNamespace

        import vs_api.main as m

        class _OmeOnNats:
            async def request(self, subject, payload, timeout):
                return SimpleNamespace(data=reply.model_dump_json().encode())

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_nats_connection", _OmeOnNats())
        monkeypatch.setattr(m, "_active_context", ctx)
        return TestClient(m.app), ctx

    def test_a_command_ome_refuses_answers_its_reason(self, monkeypatch):
        from nodalarc.models.events import PlaybackControlRefused

        client, ctx = self._relay(
            monkeypatch,
            PlaybackControlRefused(reason="seeking", message="Cannot pause during the seek"),
        )

        response = client.post("/api/v1/playback", json={"action": "pause"})

        assert response.status_code == 409
        assert response.json() == {
            "code": "playback.seeking",
            "message": "Cannot pause during the seek",
            "cause_type": None,
        }
        assert ctx.playback_paused is False

    def test_an_accepted_speed_is_the_speed_the_state_reports(self, monkeypatch):
        from nodalarc.models.events import PlaybackControlAccepted, PlaybackState

        client, ctx = self._relay(
            monkeypatch,
            PlaybackControlAccepted(
                state=PlaybackState(
                    epoch_id=3, state="playing", time_regimes=_time_regimes("playing", 10.0)
                )
            ),
        )

        response = client.post("/api/v1/playback", json={"action": "set_speed", "factor": 10.0})

        assert response.status_code == 200
        body = response.json()
        assert {key: body[key] for key in ("epoch_id", "state", "reason", "coverage")} == {
            "epoch_id": 3,
            "state": "playing",
            "reason": None,
            "coverage": None,
        }
        assert body["time_regimes"][-1]["commanded_rate"] == 10.0
        assert (ctx.playback_speed, ctx.playback_paused) == (10.0, False)

    @pytest.mark.parametrize("reason", get_args(PlaybackRefusalReason))
    def test_every_refusal_ome_can_send_answers_its_reason(self, monkeypatch, reason):
        from nodalarc.models.events import PlaybackControlRefused

        client, ctx = self._relay(
            monkeypatch, PlaybackControlRefused(reason=reason, message="refused")
        )

        response = client.post("/api/v1/playback", json={"action": "resume"})

        assert response.status_code in (400, 409)
        assert response.json()["code"] == f"playback.{reason}"

    def test_a_state_paused_at_the_end_of_the_data_reaches_the_page(self, monkeypatch):
        from nodalarc.models.events import (
            PlaybackControlAccepted,
            PlaybackCoverageLimit,
            PlaybackState,
        )

        coverage = PlaybackCoverageLimit(
            body_id="earth",
            usable_from=datetime(2000, 1, 1, 1, 10, tzinfo=UTC),
            usable_until=datetime(2126, 11, 2, 17, 50, tzinfo=UTC),
        )
        client, ctx = self._relay(
            monkeypatch,
            PlaybackControlAccepted(
                state=PlaybackState(
                    epoch_id=3,
                    state="paused",
                    reason="ephemeris_coverage_ended",
                    coverage=coverage,
                    time_regimes=_time_regimes("paused", 1.0),
                )
            ),
        )

        response = client.post("/api/v1/playback", json={"action": "get_status"})

        assert response.status_code == 200
        assert (ctx.playback_paused, ctx.playback_pause_reason, ctx.playback_coverage) == (
            True,
            "ephemeris_coverage_ended",
            coverage,
        )


def test_a_node_states_its_body_and_frame():
    """VS-API never sends a node whose body a client would have to assume is Earth."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError) as refused:
        NodeState.model_validate(
            {
                "node_id": "ground-gw1",
                "node_type": "ground_station",
                "lat_deg": 0.0,
                "lon_deg": 0.0,
                "alt_km": 0.0,
                "vel_x_km_s": None,
                "vel_y_km_s": None,
                "vel_z_km_s": None,
                "plane": None,
                "slot": None,
                "routing_instances": [],
                "role": "router",
                "tenant_id": "default",
                "segment_id": "ground",
                "local_node_id": "gw1",
                "namespace": "ground",
            }
        )
    missing = {error["loc"][0] for error in refused.value.errors() if error["type"] == "missing"}
    assert missing == {"reference_body", "frame_id"}


class TestStateSnapshot:
    """Test that SessionContext state manipulation produces correct snapshots."""

    def test_state_endpoint_reports_transition_without_validation_error(self, monkeypatch):
        import vs_api.main as m

        class FakeSessionManager:
            status = "switching"
            status_detail = "Unhandled: leaked /var/run/secrets/nodal token=abc123"

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", None)
        monkeypatch.setattr(m, "_session_manager", FakeSessionManager())

        response = TestClient(m.app).get("/api/v1/state")

        assert response.status_code == 503
        assert response.json() == {
            "code": "session.inactive",
            "message": "No active session: Session switch in progress",
            "cause_type": None,
        }
        assert "abc123" not in response.text
        assert "/var/run/secrets" not in response.text


class TestSnapshotStorage:
    """Test SQLite snapshot storage for historical playback."""

    def test_insert_and_query_snapshot(self):
        conn = sqlite3.connect(":memory:")
        create_tables(conn)
        at = datetime(2025, 1, 1, tzinfo=UTC)
        insert_snapshot(
            conn,
            sim_time=at,
            wall_time=at,
            snapshot_json='{"nodes":[],"links":[]}',
            session_id="run-test",
        )
        result = query_nearest_snapshot(conn, sim_time=at, session_id="run-test")
        assert result is not None
        data = json.loads(result["snapshot_json"])
        assert data["nodes"] == []
        conn.close()

    def test_nearest_snapshot_selection(self):
        conn = sqlite3.connect(":memory:")
        create_tables(conn)
        for minute in (0, 5, 10):
            at = datetime(2025, 1, 1, 0, minute, tzinfo=UTC)
            insert_snapshot(
                conn,
                sim_time=at,
                wall_time=at,
                snapshot_json=json.dumps({"sim_time": at.isoformat()}),
                session_id="run-test",
            )
        # The Z form and the +00:00 form name the same instants.
        asked = datetime.fromisoformat("2025-01-01T00:04:00Z")
        result = query_nearest_snapshot(conn, sim_time=asked, session_id="run-test")
        assert result is not None
        assert json.loads(result["snapshot_json"])["sim_time"] == "2025-01-01T00:05:00+00:00"
        conn.close()

    def test_no_snapshots_returns_none(self):
        conn = sqlite3.connect(":memory:")
        create_tables(conn)
        result = query_nearest_snapshot(
            conn, sim_time=datetime(2025, 1, 1, tzinfo=UTC), session_id="run-test"
        )
        assert result is None
        conn.close()


class TestPauseLiveness:
    """Heartbeats keep staleness honest in BOTH directions: a healthy
    pause (no ClockTicks by design) never reads STALE, while an engine
    that died mid-pause still does — its heartbeats stop too."""

    def _ctx(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        return ctx

    def test_healthy_pause_is_not_stale(self):
        import time as _t

        ctx = self._ctx()
        now = _t.monotonic()
        ctx.last_clock_tick_wall_time = now - 120.0  # ticks stopped at pause
        ctx.last_link_event_wall_time = now - 120.0
        ctx.last_heartbeat_wall_time = now - 1.0  # engine proving liveness
        assert ctx.is_stale() is False

    def test_dead_engine_during_pause_is_stale(self):
        import time as _t

        ctx = self._ctx()
        now = _t.monotonic()
        ctx.last_clock_tick_wall_time = now - 120.0
        ctx.last_link_event_wall_time = now - 120.0
        ctx.last_heartbeat_wall_time = now - 60.0  # heartbeats stopped too
        assert ctx.is_stale() is True

    def test_on_heartbeat_updates_liveness_and_wall_stamp(self):
        import asyncio

        ctx = self._ctx()
        msg = _Message()
        msg.data = json.dumps(
            {"wall_time": "2026-06-11T05:00:00+00:00", "status": "paused"}
        ).encode()
        asyncio.run(ctx._on_heartbeat(msg))
        assert ctx.heartbeat_wall_time == "2026-06-11T05:00:00+00:00"
        assert ctx.last_heartbeat_wall_time > 0.0

    def test_on_heartbeat_missing_wall_time_fails_loud(self):
        import asyncio

        ctx = self._ctx()
        msg = _Message()
        msg.data = json.dumps({"status": "paused"}).encode()
        with pytest.raises(ValueError, match="wall_time"):
            asyncio.run(ctx._on_heartbeat(msg))

    def test_engine_wall_time_prefers_freshest_source(self):
        import time as _t

        ctx = self._ctx()
        assert ctx.engine_wall_time() is None
        now = _t.monotonic()
        # During play: ticks are the freshest engine stamp.
        ctx.tick_wall_time = "2026-06-11T05:00:00+00:00"
        ctx.last_clock_tick_wall_time = now
        ctx.heartbeat_wall_time = "2026-06-11T04:59:00+00:00"
        ctx.last_heartbeat_wall_time = now - 60.0
        assert ctx.engine_wall_time() == "2026-06-11T05:00:00+00:00"
        # During pause: sim freezes, wall advances via heartbeats — the
        # divergence is real and must display.
        ctx.heartbeat_wall_time = "2026-06-11T05:02:00+00:00"
        ctx.last_heartbeat_wall_time = now + 120.0
        assert ctx.engine_wall_time() == "2026-06-11T05:02:00+00:00"


class TestIncrementalOpsFeed:
    """The ops log ships once per connection (seq cursor), and unsent
    increments survive latest-wins frame replacement — re-sending the
    whole 500-entry log every frame measured 96% of a 2.5 MB frame."""

    def test_stamp_assigns_monotonic_seq(self):
        from vs_api.ops_log import stamp_ops_event

        a = stamp_ops_event(_ops_event_dict("A"))
        b = stamp_ops_event(_ops_event_dict("B"))
        assert b.seq > a.seq > 0

    def test_stamp_refuses_an_event_that_is_not_an_ops_event(self):
        from pydantic import ValidationError
        from vs_api.ops_log import stamp_ops_event

        with pytest.raises(ValidationError):
            stamp_ops_event({"code": "A", "level": "info"})

    def test_ops_tail_filters_by_cursor_and_sorts_by_seq(self):
        from types import SimpleNamespace

        from vs_api import main as vs_main
        from vs_api.ops_log import stamp_ops_event

        e1 = stamp_ops_event(_ops_event_dict("E1"))
        e2 = stamp_ops_event(_ops_event_dict("E2"))
        e3 = stamp_ops_event(_ops_event_dict("E3"))
        ctx = SimpleNamespace(session_ops_events=[e2])

        original = list(vs_main._system_ops_events)
        vs_main._system_ops_events.clear()
        vs_main._system_ops_events.extend([e1, e3])
        try:
            full = vs_main._ops_events_tail(ctx)
            assert [e.code for e in full] == ["E1", "E2", "E3"]  # seq order across logs
            after = vs_main._ops_events_tail(ctx, ops_after=e1.seq)
            assert [e.code for e in after] == ["E2", "E3"]
            assert vs_main._ops_events_tail(ctx, ops_after=e3.seq) == []
        finally:
            vs_main._system_ops_events.clear()
            vs_main._system_ops_events.extend(original)

    def test_unsent_frame_increments_survive_replacement(self):
        from vs_api.main import _carry_unsent_increments

        pending = _frame(_ops(5, "LOST?"), session_status_detail="stale-state")
        replacement = _frame(_ops(6, "NEW"), session_status_detail="fresh-state")
        merged = _carry_unsent_increments(pending, replacement)
        # Ops events accumulate; idempotent state is replaced, never carried.
        assert [e.code for e in merged.ops_events] == ["LOST?", "NEW"]
        assert merged.session_status_detail == "fresh-state"

    def test_shipped_frame_replacement_carries_nothing(self):
        from vs_api.main import _carry_unsent_increments

        replacement = _frame()
        assert _carry_unsent_increments(None, replacement) is replacement

    def test_overlay_slices_by_cursor_without_mutating_shared(self):
        from vs_api.main import _overlay_connection_increments, _SharedFrame

        shared = _SharedFrame(frame=_frame(_ops(1), _ops(2), _ops(3)))
        snap, cursor = _overlay_connection_increments(shared, ops_cursor=1)
        assert [e.seq for e in snap.ops_events] == [2, 3]
        assert cursor == 3
        # Shared frame untouched — other connections see the full tail.
        assert len(shared.frame.ops_events) == 3

    def test_overlay_first_frame_ships_full_tail(self):
        from vs_api.main import _overlay_connection_increments, _SharedFrame

        shared = _SharedFrame(frame=_frame(_ops(7), _ops(9)))
        snap, cursor = _overlay_connection_increments(shared, ops_cursor=0)
        assert [e.seq for e in snap.ops_events] == [7, 9]
        assert cursor == 9

    def test_overlay_with_nothing_new_ships_no_events_and_holds_cursor(self):
        from vs_api.main import _overlay_connection_increments, _SharedFrame

        shared = _SharedFrame(frame=_frame(_ops(4)))
        snap, cursor = _overlay_connection_increments(shared, ops_cursor=4)
        assert snap.ops_events == []
        assert cursor == 4


class TestEphemerisPositionPropagation:
    def test_tle_ephemeris_updates_satellite_position(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._physics = physics_for("earth")
        ctx._role_by_node_id = {"sat-P00S00": "router"}
        ctx._kind_by_node_id = {"sat-P00S00": "satellite"}
        ctx._tenant_by_node_id = {"sat-P00S00": "default"}
        ctx.cached_ephemeris_obj = SessionEphemeris(
            epoch_id=0,
            sim_time=datetime.fromtimestamp(ISS_TLE_EPOCH, UTC),
            epoch_unix=ISS_TLE_EPOCH,
            body_frames=EARTH_TEST_EPHEMERIS_BODY_FRAMES,
            nodes={
                "sat-P00S00": EphemerisNodeTLE(
                    tle_line_1=ISS_TLE_LINE_1,
                    tle_line_2=ISS_TLE_LINE_2,
                    plane=0,
                    slot=0,
                    norad_id=25544,
                    segment_id="leo",
                    local_node_id="sat-P00S00",
                    namespace="leo",
                    reference_body="earth",
                    frame_id="earth",
                )
            },
        )

        ctx._propagate_positions_from_time(datetime.fromtimestamp(ISS_TLE_EPOCH, UTC).isoformat())

        node = ctx.nodes["sat-P00S00"]
        assert node.lat_deg == pytest.approx(44.4565, abs=1e-3)
        assert node.lon_deg == pytest.approx(152.9363, abs=1e-3)
        assert node.alt_km > 400.0

    def test_an_ephemeris_node_the_resolved_session_lacks_is_refused(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._role_by_node_id = {}

        with pytest.raises(ValueError, match="names node 'sat-P00S00', which the resolved"):
            ctx._role_of("sat-P00S00")

    def test_ephemeris_metadata_updates_node_state(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._role_by_node_id = {"ground-gs-denver": "router"}
        ctx._kind_by_node_id = {"ground-gs-denver": "ground_station"}
        ctx._tenant_by_node_id = {"ground-gs-denver": "default"}
        ctx.cached_ephemeris_obj = SessionEphemeris(
            epoch_id=0,
            sim_time=datetime(2025, 1, 1, tzinfo=UTC),
            epoch_unix=1735689600.0,
            body_frames=EARTH_TEST_EPHEMERIS_BODY_FRAMES,
            nodes={
                "ground-gs-denver": EphemerisNodeFixed(
                    lat_deg=39.74,
                    lon_deg=-104.99,
                    alt_km=1.61,
                    segment_id="ground",
                    local_node_id="gs-denver",
                    namespace="ground",
                    tags=("earth", "ground", "demo"),
                    reference_body="earth",
                    frame_id="earth",
                )
            },
        )

        ctx._propagate_positions_from_time(datetime(2025, 1, 1, tzinfo=UTC).isoformat())

        node = ctx.nodes["ground-gs-denver"]
        assert node.segment_id == "ground"
        assert node.local_node_id == "gs-denver"
        assert node.namespace == "ground"
        assert node.tags == ("earth", "ground", "demo")


class TestLinkDecisionTraceState:
    """VS-API retains active-link decision traces for auditability."""

    def test_link_up_records_decision_trace(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._interface_rates = _ISL_RATES
        ctx._link_class_by_pair = _ISL_CLASSES

        import asyncio

        # Each direction has its own delay; the link and its trace keep the event's order.
        event = _make_link_up_event(
            latency_a_to_b_ms=5.0,
            latency_b_to_a_ms=5.5,
            provenance=_make_provenance(
                orbital_a_to_b_ms=5.0,
                orbital_b_to_a_ms=5.5,
                substrate_rtt_ms=2.0,
                substrate_one_way_ms=1.0,
                netem_a_to_b_ms=4.0,
                netem_b_to_a_ms=4.5,
            ),
        )
        msg = _Message()
        msg.data = json.dumps(event).encode()

        asyncio.run(ctx._on_link_up(msg))

        key = _link_key("sat-P00S00", "sat-P00S01")
        link = ctx.links[key]
        assert (
            link.transmit_mbps_a,
            link.receive_mbps_a,
            link.transmit_mbps_b,
            link.receive_mbps_b,
        ) == (2000.0, 1500.0, 100.0, 2000.0)
        assert (link.latency_a_to_b_ms, link.latency_b_to_a_ms) == (5.0, 5.5)
        trace = ctx.link_decision_traces[key]
        assert isinstance(trace, LinkDecisionTrace)
        assert trace.geometry_authority == "ome"
        assert trace.authority_source == "visibility_event"
        assert trace.range_km == 1500.0
        assert (trace.orbital_a_to_b_ms, trace.orbital_b_to_a_ms) == (5.0, 5.5)
        assert (trace.netem_a_to_b_ms, trace.netem_b_to_a_ms) == (4.0, 4.5)

    def test_link_up_requires_provenance(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._link_class_by_pair = _ISL_CLASSES

        import asyncio

        event = _make_link_up_event()
        event.pop("provenance")
        msg = _Message()
        msg.data = json.dumps(event).encode()

        with pytest.raises(ValueError, match="provenance"):
            asyncio.run(ctx._on_link_up(msg))

    def test_link_up_rejects_contradictory_provenance(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._link_class_by_pair = _ISL_CLASSES

        import asyncio

        event = _make_link_up_event(
            provenance=_make_provenance(range_km=1499.0),
        )
        msg = _Message()
        msg.data = json.dumps(event).encode()

        with pytest.raises(ValueError, match="range_km disagrees"):
            asyncio.run(ctx._on_link_up(msg))

    def test_snapshot_records_ome_authority_trace(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._interface_rates = _ISL_RATES
        ctx._link_class_by_pair = _ISL_CLASSES

        import asyncio

        msg = _Message()
        msg.data = json.dumps(
            {
                "snapshot_seq": 12,
                "sim_time": "2025-01-01T00:00:00+00:00",
                "interval_s": 1.0,
                "epoch_id": 0,
                "links": [
                    {
                        "node_a": "sat-P00S00",
                        "node_b": "sat-P00S01",
                        "interface_a": "isl0",
                        "interface_b": "isl1",
                        "carrier": "UP",
                        "routing": "UNKNOWN",
                        "range_km": 900.0,
                        "latency_a_to_b_ms": 3.0,
                        "latency_b_to_a_ms": 3.25,
                        "sim_time": "2025-01-01T00:00:00+00:00",
                    }
                ],
            }
        ).encode()

        asyncio.run(ctx._on_link_state_snapshot(msg))

        trace = ctx.link_decision_traces[_link_key("sat-P00S00", "sat-P00S01")]
        assert trace.authority_source == "link_state_snapshot"
        assert trace.authority_sequence == 12
        assert trace.range_km == 900.0
        assert (trace.orbital_a_to_b_ms, trace.orbital_b_to_a_ms) == (3.0, 3.25)
        assert (trace.netem_a_to_b_ms, trace.netem_b_to_a_ms) == (None, None)
        # The range is stamped with the snapshot's sim time.
        link = ctx.links[_link_key("sat-P00S00", "sat-P00S01")]
        assert (link.latency_a_to_b_ms, link.latency_b_to_a_ms) == (3.0, 3.25)
        assert link.range_km == 900.0
        assert link.range_sim_time == datetime(2025, 1, 1, tzinfo=UTC)

    def test_latency_update_refreshes_decision_trace(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._interface_rates = _ISL_RATES
        ctx._link_class_by_pair = _ISL_CLASSES

        import asyncio

        up = _Message()
        up.data = json.dumps(_make_link_up_event()).encode()
        asyncio.run(ctx._on_link_up(up))
        key = _link_key("sat-P00S00", "sat-P00S01")
        # The LinkUp's range is stamped with its provenance's authority time,
        # not the event's dispatch time.
        assert ctx.links[key].range_sim_time == datetime(2026, 1, 1, tzinfo=UTC)

        latency = _Message()
        latency.data = json.dumps(
            {
                "sim_time": datetime.now(UTC).isoformat(),
                "wall_time": datetime.now(UTC).isoformat(),
                "node_a": "sat-P00S00",
                "node_b": "sat-P00S01",
                "latency_a_to_b_ms": 6.0,
                "latency_b_to_a_ms": 6.25,
                "range_km": 1800.0,
                "provenance": _make_provenance(
                    authority_source="link_state_snapshot",
                    authority_sequence=99,
                    authority_sim_time="2026-01-01T00:00:05+00:00",
                    range_km=1800.0,
                    orbital_a_to_b_ms=6.0,
                    orbital_b_to_a_ms=6.25,
                    netem_a_to_b_ms=6.0,
                    netem_b_to_a_ms=6.25,
                ),
            }
        ).encode()

        asyncio.run(ctx._on_latency_update(latency))

        # Value and instant change together.
        assert (ctx.links[key].latency_a_to_b_ms, ctx.links[key].latency_b_to_a_ms) == (6.0, 6.25)
        assert ctx.links[key].range_km == 1800.0
        assert ctx.links[key].range_sim_time == datetime(2026, 1, 1, 0, 0, 5, tzinfo=UTC)
        assert ctx.link_decision_traces[key].authority_sequence == 99
        assert ctx.link_decision_traces[key].range_km == 1800.0

    @pytest.mark.parametrize(
        "update_order",
        [("sat-P00S00", "sat-P00S01"), ("sat-P00S01", "sat-P00S00")],
        ids=["links-order", "reverse-order"],
    )
    def test_latency_update_delays_are_stored_under_their_transmitting_end(self, update_order):
        """A LatencyUpdate may name the link's ends in either order. Whichever it uses, the link
        and its trace keep their own order and store each delay under the end that transmits
        it: a_to_b is node_a's delay, b_to_a is node_b's."""
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._interface_rates = _ISL_RATES
        ctx._link_class_by_pair = _ISL_CLASSES

        import asyncio

        up = _Message()
        up.data = json.dumps(
            _make_link_up_event(
                latency_a_to_b_ms=5.0,
                latency_b_to_a_ms=5.5,
                provenance=_make_provenance(
                    orbital_a_to_b_ms=5.0,
                    orbital_b_to_a_ms=5.5,
                    substrate_rtt_ms=2.0,
                    substrate_one_way_ms=1.0,
                    netem_a_to_b_ms=4.0,
                    netem_b_to_a_ms=4.5,
                ),
            )
        ).encode()
        asyncio.run(ctx._on_link_up(up))
        key = _link_key("sat-P00S00", "sat-P00S01")

        # Each end's own delays, all different, keyed by the end that transmits.
        orbital = {"sat-P00S00": 7.0, "sat-P00S01": 7.5}
        netem = {"sat-P00S00": 6.0, "sat-P00S01": 6.5}
        first, second = update_order
        latency = _Message()
        latency.data = json.dumps(
            {
                "sim_time": datetime.now(UTC).isoformat(),
                "wall_time": datetime.now(UTC).isoformat(),
                "node_a": first,
                "node_b": second,
                "latency_a_to_b_ms": orbital[first],
                "latency_b_to_a_ms": orbital[second],
                "range_km": 2100.0,
                "provenance": _make_provenance(
                    authority_source="link_state_snapshot",
                    authority_sequence=100,
                    authority_sim_time="2026-01-01T00:00:10+00:00",
                    range_km=2100.0,
                    orbital_a_to_b_ms=orbital[first],
                    orbital_b_to_a_ms=orbital[second],
                    substrate_rtt_ms=2.0,
                    substrate_one_way_ms=1.0,
                    netem_a_to_b_ms=netem[first],
                    netem_b_to_a_ms=netem[second],
                ),
            }
        ).encode()
        asyncio.run(ctx._on_latency_update(latency))

        link = ctx.links[key]
        assert (link.node_a, link.node_b) == ("sat-P00S00", "sat-P00S01")
        assert (link.latency_a_to_b_ms, link.latency_b_to_a_ms) == (
            orbital[link.node_a],
            orbital[link.node_b],
        )
        assert link.range_km == 2100.0
        trace = ctx.link_decision_traces[key]
        assert (trace.node_a, trace.node_b) == (link.node_a, link.node_b)
        assert (trace.orbital_a_to_b_ms, trace.orbital_b_to_a_ms) == (
            orbital[trace.node_a],
            orbital[trace.node_b],
        )
        assert (trace.netem_a_to_b_ms, trace.netem_b_to_a_ms) == (
            netem[trace.node_a],
            netem[trace.node_b],
        )
        assert trace.authority_sequence == 100


class TestSubscriberResilience:
    """Test that the NATS subscriber loop survives missing optional streams.

    The NODALARC_MI stream only exists when MI is enabled. The subscriber
    loop must not crash when it fails to subscribe to this stream —
    all other subscriptions (ephemeris, clock, links) must continue
    working. This was a production bug: the MI subscription failure
    killed the entire subscriber task and all working subscriptions,
    causing STALE DATA in the VF.
    """

    def test_snapshot_seq_rejects_stale(self):
        """Snapshots with seq <= last are discarded to prevent jitter."""
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx.last_snapshot_seq = 100

        import asyncio

        msg = _Message()
        msg.data = b'{"snapshot_seq": 50, "sim_time": "2025-01-01T00:00:00+00:00", "links": [], "interval_s": 5.0, "epoch_id": 0}'

        asyncio.run(ctx._on_link_state_snapshot(msg))
        assert ctx.last_snapshot_seq == 100, "Stale snapshot should not update seq"
        assert len(ctx.links) == 0

    def test_snapshot_seq_accepts_newer(self):
        """Snapshots with seq > last are applied."""
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx.last_snapshot_seq = 10

        import asyncio

        msg = _Message()
        msg.data = b'{"snapshot_seq": 11, "sim_time": "2025-01-01T00:00:00+00:00", "links": [], "interval_s": 5.0, "epoch_id": 0}'

        asyncio.run(ctx._on_link_state_snapshot(msg))
        assert ctx.last_snapshot_seq == 11

    def test_snapshot_uses_authoritative_range_and_interfaces(self):
        """VS-API must not derive range from latency or discard interfaces."""
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._interface_rates = _ISL_RATES
        ctx._link_class_by_pair = _ISL_CLASSES

        import asyncio

        msg = _Message()
        msg.data = json.dumps(
            {
                "snapshot_seq": 12,
                "sim_time": "2025-01-01T00:00:00+00:00",
                "interval_s": 1.0,
                "epoch_id": 0,
                "links": [
                    {
                        "node_a": "sat-P00S00",
                        "node_b": "sat-P00S01",
                        "interface_a": "isl0",
                        "interface_b": "isl1",
                        "carrier": "UP",
                        "routing": "UNKNOWN",
                        "range_km": 900.0,
                        "latency_a_to_b_ms": 3.0,
                        "latency_b_to_a_ms": 3.0,
                        "scheduling_state": "teardown",
                        "teardown_remaining_ticks": 7,
                        "successor_pair": ["sat-P00S00", "sat-P00S02"],
                        "sim_time": "2025-01-01T00:00:00+00:00",
                    }
                ],
            }
        ).encode()

        asyncio.run(ctx._on_link_state_snapshot(msg))

        link = ctx.links[_link_key("sat-P00S00", "sat-P00S01")]
        assert link.range_km == 900.0
        assert link.interface_a == "isl0"
        assert link.interface_b == "isl1"
        # Each direction runs at its sending end's terminal transmit rate.
        assert (
            link.transmit_mbps_a,
            link.receive_mbps_a,
            link.transmit_mbps_b,
            link.receive_mbps_b,
        ) == (2000.0, 1500.0, 100.0, 2000.0)
        assert link.scheduling_state == "teardown"
        assert link.teardown_remaining_ticks == 7
        assert link.successor_pair == ("sat-P00S00", "sat-P00S02")
        assert ctx.last_snapshot_seq == 12

    def test_snapshot_link_without_resolved_terminal_rates_is_refused(self):
        """A link end the resolved session gives no terminal is refused loudly."""
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._interface_rates = {("sat-P00S00", "isl0"): _ISL_RATES[("sat-P00S00", "isl0")]}
        ctx._link_class_by_pair = _ISL_CLASSES

        import asyncio

        msg = _Message()
        msg.data = json.dumps(
            {
                "snapshot_seq": 12,
                "sim_time": "2025-01-01T00:00:00+00:00",
                "interval_s": 1.0,
                "epoch_id": 0,
                "links": [
                    {
                        "node_a": "sat-P00S00",
                        "node_b": "sat-P00S01",
                        "interface_a": "isl0",
                        "interface_b": "isl1",
                        "carrier": "UP",
                        "routing": "UNKNOWN",
                        "range_km": 900.0,
                        "latency_a_to_b_ms": 3.0,
                        "latency_b_to_a_ms": 3.0,
                        "scheduling_state": "teardown",
                        "teardown_remaining_ticks": 7,
                        "successor_pair": ["sat-P00S00", "sat-P00S02"],
                        "sim_time": "2025-01-01T00:00:00+00:00",
                    }
                ],
            }
        ).encode()

        with pytest.raises(ValueError, match="sat-P00S01/isl1 has no terminal rates"):
            asyncio.run(ctx._on_link_state_snapshot(msg))
        assert ctx.links == {}

    def test_malformed_snapshot_does_not_advance_sequence_or_replace_state(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx.last_snapshot_seq = 11
        existing_key = _link_key("sat-P00S00", "sat-P00S01")
        ctx.links[existing_key] = LinkState(
            node_a="sat-P00S00",
            node_b="sat-P00S01",
            state="active",
            link_type="isl",
            link_reason="vis_gained",
            latency_a_to_b_ms=5.0,
            latency_b_to_a_ms=5.0,
            transmit_mbps_a=1000.0,
            receive_mbps_a=1000.0,
            transmit_mbps_b=1000.0,
            receive_mbps_b=1000.0,
            range_km=1500.0,
            range_sim_time=datetime(2026, 1, 1, tzinfo=UTC),
            traffic_load_pct=None,
            interface_a="isl0",
            interface_b="isl1",
        )

        import asyncio

        msg = _Message()
        msg.data = json.dumps(
            {
                "snapshot_seq": 12,
                "sim_time": "2025-01-01T00:00:00+00:00",
                "interval_s": 1.0,
                "epoch_id": 0,
                "links": [
                    {
                        "node_a": "sat-P00S00",
                        "node_b": "sat-P00S01",
                        "interface_a": "isl0",
                        "interface_b": "isl1",
                        "carrier": "UP",
                        "routing": "UNKNOWN",
                        "latency_a_to_b_ms": 3.0,
                        "latency_b_to_a_ms": 3.0,
                        "sim_time": "2025-01-01T00:00:00+00:00",
                    }
                ],
            }
        ).encode()

        with pytest.raises(ValueError, match="missing required authoritative field"):
            asyncio.run(ctx._on_link_state_snapshot(msg))

        assert ctx.last_snapshot_seq == 11
        assert ctx.links[existing_key].range_km == 1500.0

    def test_a_link_up_for_a_pair_the_session_does_not_declare_is_refused(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()

        import asyncio

        msg = _Message()
        msg.data = json.dumps(_make_link_up_event()).encode()

        with pytest.raises(ValueError, match="not a link candidate"):
            asyncio.run(ctx._on_link_up(msg))

    def test_ready_requires_ephemeris_and_snapshot(self):
        """is_ready() only returns True when both ephemeris AND snapshot
        have been received — prevents ghost snapshot race."""
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()

        assert not ctx.is_ready()

        ctx._snapshot_received = True
        ctx._check_ready()
        assert not ctx.is_ready(), "Should not be ready without ephemeris"

        ctx._ephemeris_received = True
        ctx._check_ready()
        assert ctx.is_ready(), "Should be ready with both"


# ---------------------------------------------------------------------------
# On-demand debug: what VS-API records about each control request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "said"),
    [
        (b'{"status": "ok", "level": "debug"}', {"outcome": "acknowledged", "level": "debug"}),
        (b'{"status": "error", "error": "no"}', {"outcome": "rejected", "error": "no"}),
        (b'{"status": "ok"}', {"outcome": "failed"}),
        ("no responders", {"outcome": "no_responders"}),
        ("timeout", {"outcome": "timed_out"}),
    ],
)
def test_a_debug_control_request_records_what_came_back(monkeypatch, reply, said):
    import asyncio
    from types import SimpleNamespace

    import nats.errors
    import vs_api.main as m

    class _ServiceOnNats:
        async def request(self, subject, payload, timeout):
            if reply == "no responders":
                raise nats.errors.NoRespondersError
            if reply == "timeout":
                raise nats.errors.TimeoutError
            return SimpleNamespace(data=reply)

    monkeypatch.setattr(m, "_nats_connection", _ServiceOnNats())
    monkeypatch.setattr(m, "_debug_control", {})

    control = asyncio.run(m._send_debug_control("scheduler", "enable"))

    recorded = control.model_dump()
    assert recorded["request"] == "enable"
    assert {key: recorded[key] for key in said} == said
    assert m._debug_control == {"scheduler": control}


# ---------------------------------------------------------------------------
# Operator-facing decision reasons
# ---------------------------------------------------------------------------


def _decision_snapshot_payload() -> dict:
    """Build a minimal GroundLinkDecisionSnapshot payload covering all three
    operator-relevant cases: visible+scheduled, visible+unscheduled,
    invisible. The endpoint must surface each correctly."""
    return {
        "sim_time": "2026-01-01T00:00:00+00:00",
        "snapshot_seq": 42,
        "epoch_id": 0,
        "decisions": [
            {
                "pair": ["gs-den", "sat-a"],
                "tenant_id": "default",
                "reference_body": "earth",
                "visible": True,
                "range_km": 900.0,
                "latency_a_to_b_ms": 3.0,
                "latency_b_to_a_ms": 3.0,
                "elevation_deg": 70.0,
                "azimuth_deg": 180.0,
                "observer_frame": "body_local",
                "sat_off_nadir_deg": None,
                "reject_reason": "ok",
                "applied_min_elevation_deg": 25.0,
                "rejecting_endpoint": "none",
                "applied_gs_max_range_km": None,
                "applied_sat_max_range_km": None,
                "applied_gs_field_of_regard_deg": None,
                "applied_sat_field_of_regard_deg": None,
                "applied_gs_max_tracking_rate_deg_s": None,
                "applied_sat_max_tracking_rate_deg_s": None,
                "applied_gs_boresight_mode": None,
                "applied_sat_boresight_mode": None,
                "applied_gs_terminal_profile": None,
                "applied_sat_terminal_profile": None,
            },
            {
                "pair": ["gs-den", "sat-b"],
                "tenant_id": "default",
                "reference_body": "earth",
                "visible": True,
                "range_km": 1100.0,
                "latency_a_to_b_ms": 3.7,
                "latency_b_to_a_ms": 3.7,
                "elevation_deg": 30.0,
                "azimuth_deg": 90.0,
                "observer_frame": "body_local",
                "sat_off_nadir_deg": None,
                "reject_reason": "ok",
                "applied_min_elevation_deg": 25.0,
                "rejecting_endpoint": "none",
                "applied_gs_max_range_km": None,
                "applied_sat_max_range_km": None,
                "applied_gs_field_of_regard_deg": None,
                "applied_sat_field_of_regard_deg": None,
                "applied_gs_max_tracking_rate_deg_s": None,
                "applied_sat_max_tracking_rate_deg_s": None,
                "applied_gs_boresight_mode": None,
                "applied_sat_boresight_mode": None,
                "applied_gs_terminal_profile": None,
                "applied_sat_terminal_profile": None,
            },
            {
                "pair": ["gs-den", "sat-c"],
                "tenant_id": "default",
                "reference_body": "earth",
                "visible": False,
                "range_km": 5000.0,
                "latency_a_to_b_ms": 16.7,
                "latency_b_to_a_ms": 16.7,
                "elevation_deg": -10.0,
                "azimuth_deg": None,
                "observer_frame": "body_local",
                "sat_off_nadir_deg": None,
                "reject_reason": "elevation_below_min",
                "applied_min_elevation_deg": 25.0,
                "rejecting_endpoint": "none",
                "applied_gs_max_range_km": None,
                "applied_sat_max_range_km": None,
                "applied_gs_field_of_regard_deg": None,
                "applied_sat_field_of_regard_deg": None,
                "applied_gs_max_tracking_rate_deg_s": None,
                "applied_sat_max_tracking_rate_deg_s": None,
                "applied_gs_boresight_mode": None,
                "applied_sat_boresight_mode": None,
                "applied_gs_terminal_profile": None,
                "applied_sat_terminal_profile": None,
            },
        ],
        "unscheduled_pairs": [
            {
                "pair": ["gs-den", "sat-b"],
                "tenant_id": "default",
                "reference_body": "earth",
                "unscheduled_reason": "hysteresis_hold",
                "incumbent_pair": ["gs-den", "sat-a"],
                "capacity_constraint": None,
                "node_id": None,
                "cap": None,
                "held_pairs": None,
                "range_km": None,
                "incumbent_range_km": None,
            }
        ],
        "policy_audit": {
            "selection_policies": {"gs-den": "highest-elevation"},
            "selection_policy_params": {"gs-den": {}},
            "handover_policies": {"gs-den": "hysteresis"},
            "handover_policy_params": {
                "gs-den": {"discount_factor": 1.15, "mask_fade_range_deg": 5.0}
            },
            "ranking_order": ["service_priority", "selection_score", "lex_pair"],
            "handover_mode": "bbm",
            "handover_modes": {"gs-den": "bbm"},
            "mbb_preemption": "off",
            "successor_abort_policy": "hard_release",
            "cross_tenant_displacement": "off",
            "mbb_overlap_ticks": 3,
            "mbb_overlap_ticks_by_node": {"gs-den": 0},
            "mbb_reserve": 0,
            "mbb_reserve_by_node": {"gs-den": 0},
            "bbm_acquire_timeout_ticks": 1,
            "ignored_capacity_fields": [],
        },
        "allocation_events": [],
    }


class TestLinkDecisionSnapshotSubscription:
    """SessionContext subscribes to GroundLinkDecisionSnapshot and retains the
    latest. Older sequence numbers are discarded so an out-of-order
    delivery cannot regress operator-visible state."""

    def test_handler_stores_latest_snapshot(self):
        import asyncio

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()

        msg = _Message()
        msg.data = json.dumps(_decision_snapshot_payload()).encode()

        asyncio.run(ctx._on_ground_link_decision_snapshot(msg))

        snap = ctx.latest_ground_link_decision_snapshot
        assert snap is not None
        assert snap.snapshot_seq == 42
        assert {d.pair for d in snap.decisions} == {
            ("gs-den", "sat-a"),
            ("gs-den", "sat-b"),
            ("gs-den", "sat-c"),
        }
        assert len(snap.unscheduled_pairs) == 1
        assert snap.unscheduled_pairs[0].unscheduled_reason == "hysteresis_hold"

    def test_stale_snapshot_seq_is_discarded(self):
        """A snapshot with seq <= last seq must not regress state.
        Direction 4 (multi-replica) requires deterministic ordering;
        out-of-order delivery is real on JetStream restart."""
        import asyncio

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()

        first = _Message()
        first.data = json.dumps(_decision_snapshot_payload()).encode()
        asyncio.run(ctx._on_ground_link_decision_snapshot(first))

        older = _decision_snapshot_payload()
        older["snapshot_seq"] = 41
        older["unscheduled_pairs"] = []
        old_msg = _Message()
        old_msg.data = json.dumps(older).encode()
        asyncio.run(ctx._on_ground_link_decision_snapshot(old_msg))

        # Retained snapshot is still seq 42 with its original unscheduled pair.
        snap = ctx.latest_ground_link_decision_snapshot
        assert snap.snapshot_seq == 42
        assert len(snap.unscheduled_pairs) == 1


class TestLinkDecisionsEndpoint:
    """`GET /api/v1/ground-link-decisions` exposes the OME's reasons to operators.

    Without an active session: 503. Without a snapshot: 404. The full
    snapshot with no query; with ``node``, the snapshot sliced to the rows
    whose pairs contain that node."""

    def _make_ctx_with_snapshot(self, allocation_events: tuple[dict, ...] = ()):

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        import asyncio

        msg = _Message()
        payload = _decision_snapshot_payload()
        payload["allocation_events"] = list(allocation_events)
        msg.data = json.dumps(payload).encode()
        asyncio.run(ctx._on_ground_link_decision_snapshot(msg))
        return ctx

    def test_refused_when_no_session(self, monkeypatch):
        import vs_api.main as m

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", None)
        r = TestClient(m.app).get("/api/v1/ground-link-decisions")
        assert r.status_code == 503
        assert r.json() == {
            "code": "session.inactive",
            "message": "No active session",
            "cause_type": None,
        }

    def test_returns_404_when_no_snapshot_received(self, monkeypatch):
        import vs_api.main as m

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        monkeypatch.setattr(m, "_active_context", ctx)

        r = TestClient(m.app).get("/api/v1/ground-link-decisions")
        assert r.status_code == 404
        assert "no" in r.json()["error"].lower()

    def test_full_snapshot_returned_without_pair_query(self, monkeypatch):
        import vs_api.main as m

        monkeypatch.setattr(m, "_active_context", self._make_ctx_with_snapshot())

        r = TestClient(m.app).get("/api/v1/ground-link-decisions")
        assert r.status_code == 200
        body = r.json()
        assert body["snapshot_seq"] == 42
        assert len(body["decisions"]) == 3
        assert len(body["unscheduled_pairs"]) == 1
        assert body["unscheduled_pairs"][0]["unscheduled_reason"] == "hysteresis_hold"

    def test_node_slice_returns_every_pair_for_a_ground_station(self, monkeypatch):
        # The candidate-list surface: ?node=<gs> returns the snapshot SLICED to that GS's
        # pairs (same shape as the full snapshot, fewer rows), so a node card never polls
        # and discards the whole GS×satellite cross-product.
        import vs_api.main as m

        monkeypatch.setattr(m, "_active_context", self._make_ctx_with_snapshot())

        r = TestClient(m.app).get("/api/v1/ground-link-decisions", params={"node": "gs-den"})
        assert r.status_code == 200
        body = r.json()
        assert body["snapshot_seq"] == 42
        assert {tuple(d["pair"]) for d in body["decisions"]} == {
            ("gs-den", "sat-a"),
            ("gs-den", "sat-b"),
            ("gs-den", "sat-c"),
        }
        assert [tuple(u["pair"]) for u in body["unscheduled_pairs"]] == [("gs-den", "sat-b")]

    def test_node_slice_returns_only_the_satellites_own_pairs(self, monkeypatch):
        import vs_api.main as m

        monkeypatch.setattr(m, "_active_context", self._make_ctx_with_snapshot())

        r = TestClient(m.app).get("/api/v1/ground-link-decisions", params={"node": "sat-b"})
        assert r.status_code == 200
        body = r.json()
        assert [tuple(d["pair"]) for d in body["decisions"]] == [("gs-den", "sat-b")]
        assert [tuple(u["pair"]) for u in body["unscheduled_pairs"]] == [("gs-den", "sat-b")]

    def test_node_slice_keeps_only_the_allocation_events_of_the_nodes_pairs(self, monkeypatch):
        import vs_api.main as m

        def event(pair, successor=None):
            return {
                "category": "mbb_overlap_started",
                "pair": pair,
                "tenant_id": "default",
                "reference_body": "earth",
                "message": "handover",
                "successor_pair": successor,
                "challenger_pair": None,
                "policy_kind": None,
                "policy_name": None,
            }

        handover = event(["gs-den", "sat-a"], successor=["gs-den", "sat-b"])
        other = event(["gs-den", "sat-c"])
        monkeypatch.setattr(m, "_active_context", self._make_ctx_with_snapshot((handover, other)))

        r = TestClient(m.app).get("/api/v1/ground-link-decisions", params={"node": "sat-b"})

        assert r.status_code == 200
        assert [e["successor_pair"] for e in r.json()["allocation_events"]] == [["gs-den", "sat-b"]]

    def test_node_slice_with_no_candidates_is_200_empty_not_404(self, monkeypatch):
        # A node the snapshot exists but does not cover (e.g. a satellite with no GS
        # visibility this tick) is an honest empty result, NOT the no-snapshot 404.
        import vs_api.main as m

        monkeypatch.setattr(m, "_active_context", self._make_ctx_with_snapshot())

        r = TestClient(m.app).get("/api/v1/ground-link-decisions", params={"node": "sat-zzz"})
        assert r.status_code == 200
        body = r.json()
        assert body["decisions"] == []
        assert body["unscheduled_pairs"] == []

    def test_node_slice_404_when_no_snapshot(self, monkeypatch):
        import vs_api.main as m

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        monkeypatch.setattr(m, "_active_context", ctx)

        r = TestClient(m.app).get("/api/v1/ground-link-decisions", params={"node": "gs-den"})
        assert r.status_code == 404


class TestDecisionTimelineEndpoint:
    """Bounded observed diagnosis samples for one GS."""

    def _make_ctx_with_timeline(self):
        import asyncio

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()

        first = _Message()
        first.data = json.dumps(_decision_snapshot_payload()).encode()
        asyncio.run(ctx._on_ground_link_decision_snapshot(first))

        second_payload = _decision_snapshot_payload()
        second_payload["snapshot_seq"] = 43
        second_payload["sim_time"] = "2026-01-01T00:00:05+00:00"
        second_payload["unscheduled_pairs"].append(
            {
                "pair": ["gs-den", "sat-a"],
                "tenant_id": "default",
                "reference_body": "earth",
                "unscheduled_reason": "outranked",
                "incumbent_pair": None,
                "capacity_constraint": "gs-den:terminals",
                "node_id": "gs-den",
                "cap": None,
                "held_pairs": [["gs-den", "sat-other"]],
                "range_km": None,
                "incumbent_range_km": None,
            }
        )
        second = _Message()
        second.data = json.dumps(second_payload).encode()
        asyncio.run(ctx._on_ground_link_decision_snapshot(second))
        return ctx

    def test_timeline_rolls_up_recent_gs_decisions(self, monkeypatch):
        import vs_api.main as m

        monkeypatch.setattr(m, "_active_context", self._make_ctx_with_timeline())

        r = TestClient(m.app).get("/api/v1/decision-explanation/timeline", params={"gs": "gs-den"})
        assert r.status_code == 200
        body = r.json()
        assert body["gs_id"] == "gs-den"
        assert body["sample_count"] == 2
        assert [sample["state"] for sample in body["samples"]] == [
            "scheduled",
            "eligible_unselected",
        ]
        assert body["samples"][1]["reason_code"] == "outranked"
        assert {c["state"]: c["count"] for c in body["reason_counts"]} == {
            "scheduled": 1,
            "eligible_unselected": 1,
        }

    def test_timeline_limit_returns_latest_samples(self, monkeypatch):
        import vs_api.main as m

        monkeypatch.setattr(m, "_active_context", self._make_ctx_with_timeline())

        r = TestClient(m.app).get(
            "/api/v1/decision-explanation/timeline",
            params={"gs": "gs-den", "limit": 1},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["sample_count"] == 1
        assert body["samples"][0]["snapshot_seq"] == 43
        assert body["reason_counts"] == [
            {"state": "eligible_unselected", "reason_code": "outranked", "count": 1}
        ]

    def test_timeline_resets_on_epoch_change(self, monkeypatch):
        import asyncio

        import vs_api.main as m

        ctx = self._make_ctx_with_timeline()
        next_epoch = _decision_snapshot_payload()
        next_epoch["snapshot_seq"] = 44
        next_epoch["epoch_id"] = 1
        next_epoch["sim_time"] = "2026-01-01T00:00:10+00:00"
        msg = _Message()
        msg.data = json.dumps(next_epoch).encode()
        asyncio.run(ctx._on_ground_link_decision_snapshot(msg))
        monkeypatch.setattr(m, "_active_context", ctx)

        r = TestClient(m.app).get("/api/v1/decision-explanation/timeline", params={"gs": "gs-den"})
        assert r.status_code == 200
        body = r.json()
        assert body["sample_count"] == 1
        assert body["samples"][0]["epoch_id"] == 1

    def test_timeline_404_without_samples(self, monkeypatch):
        import vs_api.main as m

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        monkeypatch.setattr(m, "_active_context", ctx)

        r = TestClient(m.app).get("/api/v1/decision-explanation/timeline", params={"gs": "gs-den"})
        assert r.status_code == 404


class TestActuationHealth:
    def _event(
        self,
        *,
        instance: str,
        node_id: str,
        code: str,
        after: str,
        generation: str = "sha256:" + "a" * 64,
        timestamp: str = "2026-05-27T12:00:00+00:00",
    ) -> dict:
        return {
            "timestamp": timestamp,
            "session_id": "test",
            "source": "scheduler",
            "hostname": instance + "-host",
            "level": "info",
            "code": code,
            "message": f"{node_id} {after}",
            "details": {
                "session_id": "test",
                "wiring_generation": generation,
                "scheduler_instance_id": instance,
                "hostname": instance + "-host",
                "node_id": node_id,
                "operation": "KernelInventory",
                "failure_class": "none",
                "actuation_state_after": after,
                "recovery_status": {},
            },
        }

    def test_startup_clean_roster_replaces_dead_instance_for_same_gs(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        old_dirty = self._event(
            instance="sched-old",
            node_id="gs-den",
            code="KERNEL_DIRTY",
            after="kernel_dirty",
        )
        new_clean = self._event(
            instance="sched-new",
            node_id="gs-den",
            code="ACTUATION_CLEAN",
            after="clean",
            timestamp="2026-05-27T12:00:05+00:00",
        )

        ctx._update_actuation_notice(old_dirty)
        assert ("sched-old", "gs-den") in ctx.actuation_latest_by_node
        ctx._update_actuation_notice(new_clean)

        health = ctx.build_actuation_health()
        assert ("sched-old", "gs-den") not in ctx.actuation_latest_by_node
        assert ctx.actuation_notices_by_key == {}
        assert [inst["scheduler_instance_id"] for inst in health["scheduler_instances"]] == [
            "sched-new"
        ]
        assert health["scheduler_instances"][0]["status"] == "clean"

    def test_a_session_wired_again_shows_only_its_new_schedulers_state(self):
        """The Operator gives the session a new wiring generation and a new Scheduler. What the
        replaced one last said about a node is not shown beside the new one's word."""
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        replaced = {"instance": "sched-old", "node_id": "gs-den", "generation": "sha256:old"}
        ctx._update_actuation_notice(
            self._event(**replaced, code="KERNEL_DIRTY", after="kernel_dirty")
        )
        current = {"instance": "sched-new", "node_id": "gs-den", "generation": "sha256:new"}
        ctx._update_actuation_notice(self._event(**current, code="ACTUATION_CLEAN", after="clean"))

        instances = ctx.build_actuation_health()["scheduler_instances"]
        assert [inst["scheduler_instance_id"] for inst in instances] == ["sched-new"]
        assert ctx.actuation_notices_by_key == {}

    def test_health_reports_worst_state_across_known_ground_stations(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._update_actuation_notice(
            self._event(instance="sched-1", node_id="gs-a", code="ACTUATION_CLEAN", after="clean")
        )
        ctx._update_actuation_notice(
            self._event(
                instance="sched-1",
                node_id="gs-b",
                code="ACTUATION_BLOCKED",
                after="actuation_blocked",
            )
        )
        ctx._update_actuation_notice(
            self._event(
                instance="sched-1", node_id="gs-c", code="KERNEL_DIRTY", after="kernel_dirty"
            )
        )

        health = ctx.build_actuation_health()

        inst = health["scheduler_instances"][0]
        assert inst["status"] == "dirty"
        assert [node["node_id"] for node in inst["nodes"]] == ["gs-a", "gs-b", "gs-c"]
        assert {gs["actuation_state"] for gs in inst["nodes"]} == {
            "clean",
            "actuation_blocked",
            "kernel_dirty",
        }

    def test_retained_actuation_state_recovers_roster_without_log_side_effects(self):
        # Fix for the empty /ops/health: per-GS actuation state is recovered from the
        # retained NODALARC_LINKS subject (LAST_PER_SUBJECT), so the roster rebuilds on
        # subscribe even though the Scheduler's one-time startup clean roster predates
        # the VS-API ops (NEW) subscription. Recovery must not touch the event log.
        import asyncio

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        msg = _Message()
        msg.data = json.dumps(
            self._event(instance="sched-1", node_id="gs-den", code="ACTUATION_CLEAN", after="clean")
        ).encode()

        asyncio.run(ctx._on_actuation_state(msg))

        health = ctx.build_actuation_health()
        inst = health["scheduler_instances"][0]
        assert inst["scheduler_instance_id"] == "sched-1"
        assert inst["status"] == "clean"
        assert [node["node_id"] for node in inst["nodes"]] == ["gs-den"]
        # Retained-state recovery must not append to the append-only ops event log.
        assert len(ctx.session_ops_events) == 0


class TestKernelActualRecovery:
    """The decision-explanation composer reads ``kernel_up`` from the Scheduler's
    recovered ``_actual_links`` (verified kernel truth), NOT the OME
    ``LinkStateSnapshot`` (``ctx.links``, OME's desired/visible model). LinkUp/LinkDown
    are NEW-delivered and don't survive a resubscribe; these guard that the retained
    per-instance kernel-actual subject recovers correctly and that the endpoint uses
    it — otherwise a scheduled-but-unactuated pair masks as connected.
    """

    _EMITTED_AT = datetime(2026, 5, 29, 18, 0, 0, tzinfo=UTC)

    def _deliver(
        self,
        ctx,
        *,
        instance: str,
        pairs,
        emitted_at,
        pending=None,
        generation: str = "gen-1",
        writer_epoch: int = 1,
    ) -> None:
        import asyncio

        from nodalarc.models.scheduler_ops import ActualLinkSnapshot, PendingActuationPair

        msg = _Message()
        msg.data = (
            ActualLinkSnapshot(
                session_id="test",
                wiring_generation=generation,
                scheduler_instance_id=instance,
                writer_epoch=writer_epoch,
                hostname=instance + "-host",
                active_links=_commanded(pairs),
                wired_sandboxes={},
                pending_pairs=[
                    PendingActuationPair(pair=list(p), pending_since=since, operation="BatchLinkUp")
                    for p, since in (pending or [])
                ],
                emitted_at=emitted_at,
            )
            .model_dump_json()
            .encode()
        )
        asyncio.run(ctx._on_actual_links(msg))

    def test_recovers_kernel_actual_pairs_on_subscribe(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        self._deliver(
            ctx,
            instance="sched-1",
            pairs=[("gs-den", "sat-03")],
            emitted_at=self._EMITTED_AT,
        )
        assert set(ctx.links_in_kernel()) == {("gs-den", "sat-03")}

    def test_pairs_canonically_ordered_to_match_composer(self):
        # The composer looks _ordered_pair(focal.pair) up in links_in_kernel; the recovered
        # links must be ordered the same way regardless of wire order.
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        self._deliver(
            ctx,
            instance="sched-1",
            pairs=[("sat-03", "gs-den")],
            emitted_at=self._EMITTED_AT,
        )
        assert set(ctx.links_in_kernel()) == {("gs-den", "sat-03")}

    def test_each_end_of_a_link_is_its_routers_interface_and_its_own_carrier(self):
        """The satellite's router shut gnd0, so the station lost carrier. The Scheduler lists the
        link satellite first, OME's row names the station first: every fact stays with its node."""
        import asyncio

        from nodalarc.models.link_interfaces import (
            LinkEnd,
            LinkInterfaceState,
            NodeLinkInterfaces,
        )
        from nodalarc.models.scheduler_ops import ActualLinkSnapshot, CommandedLink

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        record = _Message()
        record.data = (
            ActualLinkSnapshot(
                session_id="run",
                wiring_generation="gen-1",
                scheduler_instance_id="sched-1",
                writer_epoch=1,
                hostname="host",
                active_links=[
                    CommandedLink(
                        pair=["sat-03", "gs-den"],
                        interfaces=["gnd0", "term0"],
                        netem_ms=[2.0, 2.0],
                        carrier=[True, False],
                    )
                ],
                wired_sandboxes={},
                emitted_at=self._EMITTED_AT,
            )
            .model_dump_json()
            .encode()
        )
        asyncio.run(ctx._on_actual_links(record))
        for node_id, interface, on in (("sat-03", "gnd0", False), ("gs-den", "term0", True)):
            state = _Message()
            state.data = (
                NodeLinkInterfaces(
                    session_id="run",
                    wiring_generation="gen-1",
                    node_id=node_id,
                    hostname="host",
                    interfaces={interface: LinkInterfaceState(admin_up=on, since=self._EMITTED_AT)},
                )
                .model_dump_json()
                .encode()
            )
            asyncio.run(ctx._on_link_interfaces(state))

        station = LinkEnd(interface_on=True, has_carrier=False)
        satellite = LinkEnd(interface_on=False, has_carrier=True)
        assert ctx.links_in_kernel() == {("gs-den", "sat-03"): (station, satellite)}

        def shown(interface_b: str):
            link = _public_link("gs-den", "sat-03", interface_a="term0", interface_b=interface_b)
            ended = ctx.with_ends(link, ctx.links_in_kernel())
            return ended.end_a, ended.end_b

        assert shown("gnd0") == (station, satellite)
        # OME has moved the link to another terminal of the satellite. The kernel still has the
        # old one, so nothing is claimed of the new one, and the station is not up on it either.
        assert shown("gnd1") == (LinkEnd(interface_on=True), LinkEnd())

    def test_restart_supersedes_dead_predecessor_same_generation(self):
        # A restart yields a new instance_id with the SAME wiring generation and a higher
        # writer epoch. The dead predecessor's set must be dropped, not unioned, or a pair it
        # dropped during the gap would linger as falsely-up. The writer epoch decides, so the
        # predecessor's retained set arriving after the successor's does not bring it back.
        for order in (("sched-old", "sched-new"), ("sched-new", "sched-old")):
            ctx = SessionContext.__new__(SessionContext)
            ctx._init_state_only()
            published = {
                "sched-old": (1, [("gs-den", "sat-03")]),
                "sched-new": (2, [("gs-den", "sat-09")]),
            }
            for instance in order:
                epoch, pairs = published[instance]
                self._deliver(
                    ctx,
                    instance=instance,
                    pairs=pairs,
                    emitted_at=self._EMITTED_AT,
                    writer_epoch=epoch,
                )
            assert "sched-old" not in ctx.actual_links_by_instance, order
            assert set(ctx.links_in_kernel()) == {("gs-den", "sat-09")}, order

    def test_a_session_wired_again_shows_no_link_of_its_replaced_wiring(self):
        """A new wiring generation took every link of the old one out of the kernel. The replaced
        Scheduler's retained set, whenever it arrives, must not show them as up."""
        published = {
            "sched-old": ("sha256:old", 1, [("gs-den", "sat-03")]),
            "sched-new": ("sha256:new", 2, [("gs-den", "sat-09")]),
        }
        for order in (("sched-old", "sched-new"), ("sched-new", "sched-old")):
            ctx = SessionContext.__new__(SessionContext)
            ctx._init_state_only()
            for instance in order:
                generation, epoch, pairs = published[instance]
                self._deliver(
                    ctx,
                    instance=instance,
                    pairs=pairs,
                    emitted_at=self._EMITTED_AT,
                    generation=generation,
                    writer_epoch=epoch,
                )
            assert set(ctx.links_in_kernel()) == {("gs-den", "sat-09")}, order

    def _ctx_with_snapshot_and_clean_roster(self):

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        import asyncio

        snap_msg = _Message()
        snap_msg.data = json.dumps(_decision_snapshot_payload()).encode()
        asyncio.run(ctx._on_ground_link_decision_snapshot(snap_msg))
        # Clean actuation roster for gs-den: isolate the kernel-actual source so the
        # roster does not independently force a fault.
        ctx._update_actuation_notice(
            {
                "timestamp": "2026-01-01T00:00:00+00:00",
                "session_id": "test",
                "source": "scheduler",
                "hostname": "sched-1-host",
                "level": "info",
                "code": "ACTUATION_CLEAN",
                "message": "clean",
                "details": {
                    "scheduler_instance_id": "sched-1",
                    "hostname": "sched-1-host",
                    "node_id": "gs-den",
                    "wiring_generation": "gen-1",
                    "actuation_state_after": "clean",
                    "recovery_status": {},
                },
            }
        )
        return ctx

    def test_endpoint_scheduled_pair_without_kernel_actual_is_divergence_not_connected(
        self, monkeypatch
    ):
        # The masking case: gs-den/sat-a is visible+scheduled (OME desires it) and the
        # roster is clean, but NO kernel-actual set has been recovered. The Scheduler's
        # _actual_links is the proof, not OME's snapshot — so this must read as
        # actuation divergence, never a silently-connected pair.
        import vs_api.main as m

        ctx = self._ctx_with_snapshot_and_clean_roster()
        assert ctx.links_in_kernel() == {}
        monkeypatch.setattr(m, "_active_context", ctx)

        r = TestClient(m.app).get("/api/v1/decision-explanation", params={"gs": "gs-den"})
        assert r.status_code == 200
        body = r.json()
        assert body["pair"] == ["gs-den", "sat-a"]
        assert body["binding_gate"] == "actuation_proof"
        assert body["actuation"]["kernel_up"] is False
        assert body["actuation"]["diverged"] is True

    def test_endpoint_connected_only_when_pair_is_in_recovered_kernel_actual(self, monkeypatch):
        # Same snapshot and clean roster as above; the ONLY change is recovering the
        # kernel-actual set containing the pair. The verdict flips to connected, proving
        # the endpoint's kernel_up is driven by recovered _actual_links — a revert to
        # ctx.links (empty here) would leave this diverged and fail the test. Until the two
        # routers' interfaces are reported, a link in the kernel is not called connected.
        import asyncio

        import vs_api.main as m
        from nodalarc.models.link_interfaces import LinkInterfaceState, NodeLinkInterfaces

        ctx = self._ctx_with_snapshot_and_clean_roster()
        self._deliver(
            ctx,
            instance="sched-1",
            pairs=[("gs-den", "sat-a")],
            emitted_at=self._EMITTED_AT,
        )
        monkeypatch.setattr(m, "_active_context", ctx)

        client = TestClient(m.app)
        before = client.get("/api/v1/decision-explanation", params={"gs": "gs-den"}).json()
        assert before["binding_reason_code"] == "interface_not_reported"

        for node_id, interface in (("gs-den", "term0"), ("sat-a", "gnd0")):
            state = _Message()
            state.data = (
                NodeLinkInterfaces(
                    session_id="run",
                    wiring_generation="gen-1",
                    node_id=node_id,
                    hostname="host",
                    interfaces={
                        interface: LinkInterfaceState(admin_up=True, since=self._EMITTED_AT)
                    },
                )
                .model_dump_json()
                .encode()
            )
            asyncio.run(ctx._on_link_interfaces(state))
        r = client.get("/api/v1/decision-explanation", params={"gs": "gs-den"})
        assert r.status_code == 200
        body = r.json()
        assert body["pair"] == ["gs-den", "sat-a"]
        assert body["binding_gate"] is None
        assert body["actuation"]["kernel_up"] is True
        assert body["actuation"]["diverged"] is False

    def test_pending_clock_recovered_then_cleared_on_convergence(self):
        # The divergence clock is Scheduler-owned and arrives ON the retained
        # ActualLinkSnapshot (pending_pairs) — VS-API no longer derives it from observing a
        # ground-decision snapshot. A pending pair shows up in pending_actuation; once it
        # converges (moves into active_pairs) it clears, so the in_flight clock resets only
        # on real convergence.
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        pair = ("gs-den", "sat-a")
        since = datetime(2026, 5, 29, 18, 8, 18, tzinfo=UTC)
        emitted = datetime(2026, 5, 29, 18, 8, 19, tzinfo=UTC)
        self._deliver(
            ctx, instance="sched-1", pairs=[], pending=[(pair, since)], emitted_at=emitted
        )
        recovered = ctx.pending_actuation(datetime(2026, 5, 29, 18, 8, 20, tzinfo=UTC))
        assert pair in recovered
        assert recovered[pair].pending_since == since
        # Convergence: the pair is now kernel-actual and no longer pending.
        self._deliver(ctx, instance="sched-1", pairs=[pair], pending=[], emitted_at=emitted)
        assert ctx.pending_actuation(datetime(2026, 5, 29, 18, 8, 21, tzinfo=UTC)) == {}

    def test_pending_actuation_elapsed_is_skew_free(self):
        # elapsed = (emitted_at - pending_since)[Scheduler-clock delta] +
        # (now - received_at)[VS-API-clock delta]. Each term is single-clock, so a constant
        # offset between the Scheduler clock and the VS-API clock cancels. Proven by
        # shifting BOTH Scheduler-clock stamps (pending_since, emitted_at) by an arbitrary
        # skew and asserting the age is invariant; pending_since is preserved as the
        # Scheduler-owned origin (in the Scheduler's frame).
        from datetime import timedelta

        pair = ("gs-den", "sat-a")
        # VS-API clock (the reference frame), held fixed across skews.
        received = datetime(2026, 5, 29, 18, 0, 1, 200000, tzinfo=UTC)
        now = datetime(2026, 5, 29, 18, 0, 1, 700000, tzinfo=UTC)  # 500 ms after receive
        for skew in (timedelta(0), timedelta(hours=1), timedelta(minutes=-30)):
            ctx = SessionContext.__new__(SessionContext)
            ctx._init_state_only()
            since = datetime(2026, 5, 29, 18, 0, 0, tzinfo=UTC) + skew  # Scheduler clock
            emitted = since + timedelta(milliseconds=1000)  # 1000 ms pending at emit
            ctx.actual_links_by_instance["sched-1"] = {
                "generation": "gen-1",
                "ends": {},
                "pending": {pair: since},
                "emitted_at": emitted,
                "received_at": received,
            }
            recovered = ctx.pending_actuation(now)
            # 1000 ms (Scheduler-side, skew-invariant) + 500 ms (VS-API-side) = 1500 ms.
            assert recovered[pair].actuation_elapsed_ms == 1500.0, f"skew {skew} leaked"
            assert recovered[pair].pending_since == since

    def test_endpoint_emits_divergence_timing_and_contract_bounds(self, monkeypatch):
        # The in_flight -> faulted facts: a diverged pair carries diverged_since +
        # server-computed elapsed + the wall-clock contract bounds, so the client can
        # escalate at fault_after_ms without hardcoding it. The timing is the Scheduler's
        # pending clock, recovered on the retained ActualLinkSnapshot.
        import vs_api.main as m

        ctx = self._ctx_with_snapshot_and_clean_roster()
        since = datetime(2026, 5, 29, 18, 8, 18, tzinfo=UTC)
        emitted = datetime(2026, 5, 29, 18, 8, 18, 500000, tzinfo=UTC)  # 500 ms pending at emit
        self._deliver(
            ctx,
            instance="sched-1",
            pairs=[],
            pending=[(("gs-den", "sat-a"), since)],
            emitted_at=emitted,
        )
        monkeypatch.setattr(m, "_active_context", ctx)

        r = TestClient(m.app).get("/api/v1/decision-explanation", params={"gs": "gs-den"})
        assert r.status_code == 200
        act = r.json()["actuation"]
        assert act["diverged"] is True
        assert act["diverged_since"] is not None
        assert act["actuation_elapsed_ms"] is not None
        assert act["actuation_elapsed_ms"] >= 500.0  # at least the Scheduler-side pending age
        assert act["expected_latency_ms"] == 250.0
        assert act["fault_after_ms"] == 1200.0

    def test_endpoint_pair_inspector_composes_the_requested_pair(self, monkeypatch):
        # ?sat=Y composes that exact pair (node_focus="pair"), not the GS auto-focal.
        import vs_api.main as m

        ctx = self._ctx_with_snapshot_and_clean_roster()
        monkeypatch.setattr(m, "_active_context", ctx)
        client = TestClient(m.app)

        gs_only = client.get("/api/v1/decision-explanation", params={"gs": "gs-den"}).json()
        assert gs_only["node_focus"] == "gs"
        assert gs_only["pair"] == ["gs-den", "sat-a"]  # scheduled focal by precedence

        # The withheld pair sat-b, inspected directly.
        r = client.get("/api/v1/decision-explanation", params={"gs": "gs-den", "sat": "sat-b"})
        assert r.status_code == 200
        body = r.json()
        assert body["node_focus"] == "pair"
        assert body["pair"] == ["gs-den", "sat-b"]
        assert body["binding_gate"] == "handover_policy"  # hysteresis_hold

        # A pair absent from the snapshot -> 404.
        missing = client.get(
            "/api/v1/decision-explanation", params={"gs": "gs-den", "sat": "sat-zzz"}
        )
        assert missing.status_code == 404


def _recorded_context(history_path, *, max_bytes: int = 262_144_000) -> SessionContext:
    from vs_api.history_recorder import HistoryRecorder

    ctx = SessionContext.__new__(SessionContext)
    ctx._init_state_only()
    ctx.session_id = "run-history-0001"
    ctx._interface_rates = _ISL_RATES
    ctx._link_class_by_pair = _ISL_CLASSES
    ctx.history = (
        HistoryRecorder(
            history_path,
            session_id=ctx.session_id,
            max_bytes=max_bytes,
            max_pending_writes=10_000,
        )
        if history_path is not None
        else None
    )
    return ctx


def _recording_error(ctx: SessionContext) -> str | None:
    """The recording's error once every queued write is applied; None for a run not recorded."""
    if ctx.history is None:
        return None
    ctx.history.flush()
    return ctx.history.error


def _time_regimes(state: str, rate: float):
    from nodalarc.models.events import TimeRegime

    return (
        TimeRegime(
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
            cause="start",
            state=state,
            commanded_rate=rate,
            pacing_degraded=False,
        ),
    )


def _message(payload: dict):

    msg = _Message()
    msg.data = json.dumps(payload).encode()
    return msg


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/v1/ops/health", None),
        ("POST", "/api/v1/ops/repair", {"node_id": "gs", "reason": "r"}),
        ("GET", "/api/v1/link-decision-traces", None),
        ("GET", "/api/v1/decision-explanation?gs=gs", None),
        ("GET", "/api/v1/decision-explanation/timeline?gs=gs", None),
        ("GET", "/api/v1/ground-link-decisions", None),
        ("POST", "/api/v1/trace/start", {"src_node": "a", "dst_node": "b"}),
        ("POST", "/api/v1/trace", {"src_node": "a", "dst_node": "b"}),
        ("POST", "/api/v1/trace/stop", None),
        ("GET", "/api/v1/trace/status", None),
        ("GET", "/api/v1/links", None),
    ],
)
def test_every_session_route_refuses_the_same_way_without_a_session(
    monkeypatch, method, path, body
):
    import vs_api.main as m

    monkeypatch.setattr(m, "_API_KEY", "")
    monkeypatch.setattr(m, "_active_context", None)

    response = TestClient(m.app).request(method, path, json=body)

    assert response.status_code == 503
    assert response.json() == {
        "code": "session.inactive",
        "message": "No active session",
        "cause_type": None,
    }


class TestContinuousTraceSession:
    """The live trace belongs to its session context."""

    def test_a_path_change_is_a_recent_event_at_session_sim_time(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx.sim_time = "2026-06-08T00:10:00+00:00"

        ctx.record_path_change("gs-a", "gs-b", ["gs-a", "sat-1", "gs-b"], ["gs-a", "sat-2", "gs-b"])

        event = ctx.recent_events[-1]
        assert (event.event_type, event.node_id) == ("PATH_CHANGE", "gs-a")
        assert event.summary == "Path gs-a -> gs-b: gs-a -> sat-1 -> gs-b => gs-a -> sat-2 -> gs-b"
        assert event.sim_time.isoformat() == "2026-06-08T00:10:00+00:00"

    @staticmethod
    def _session_with_untraceable_nodes(monkeypatch):
        import vs_api.main as m
        from vs_api.path_tracer import PathTracer

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx.nodes = {"site-host": object(), "gs-b": object()}
        ctx.sim_time = "2026-06-08T00:00:00+00:00"
        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", ctx)
        monkeypatch.setattr(
            m,
            "_create_path_tracer",
            lambda context: PathTracer(
                node_registry={},
                namespace="nodalarc",
                core_v1=lambda: None,
                read_sim_time=context.read_sim_time,
                read_engine_now=context.engine_now,
                judge_wall_clock=context.judge_wall_clock,
            ),
        )
        return m, ctx

    @pytest.mark.parametrize("path", ["/api/v1/trace/start", "/api/v1/trace"])
    def test_both_trace_routes_refuse_a_node_they_cannot_trace(self, monkeypatch, path):
        m, ctx = self._session_with_untraceable_nodes(monkeypatch)

        response = TestClient(m.app).post(path, json={"src_node": "site-host", "dst_node": "gs-b"})

        assert response.status_code == 400
        assert response.json() == {
            "code": "trace.untraceable_node",
            "message": "site-host has no loopback address to trace",
            "cause_type": None,
        }
        assert ctx.continuous_tracer is None

    @pytest.mark.parametrize("path", ["/api/v1/trace/start", "/api/v1/trace"])
    def test_both_trace_routes_refuse_an_unknown_node(self, monkeypatch, path):
        m, _ctx = self._session_with_untraceable_nodes(monkeypatch)

        response = TestClient(m.app).post(path, json={"src_node": "site-host", "dst_node": "ghost"})

        assert response.status_code == 404
        assert response.json() == {
            "code": "trace.unknown_node",
            "message": "Unknown node: ghost",
            "cause_type": None,
        }

    @pytest.mark.parametrize("path", ["/api/v1/trace/start", "/api/v1/trace"])
    def test_both_trace_routes_refuse_a_request_without_both_nodes(self, monkeypatch, path):
        m, _ctx = self._session_with_untraceable_nodes(monkeypatch)

        response = TestClient(m.app).post(path, json={"src_node": "site-host"})

        assert response.status_code == 422
        assert [error["loc"] for error in response.json()["detail"]] == [["body", "dst_node"]]

    @pytest.mark.parametrize("path", ["/api/v1/trace/start", "/api/v1/trace"])
    def test_both_trace_routes_wait_for_the_session_clock(self, monkeypatch, path):
        m, ctx = self._session_with_untraceable_nodes(monkeypatch)
        ctx.sim_time = None

        response = TestClient(m.app).post(path, json={"src_node": "site-host", "dst_node": "gs-b"})

        assert response.status_code == 503
        assert response.json() == {
            "code": "session.clock_pending",
            "message": "The session clock has not reported its sim time yet",
            "cause_type": None,
        }
        assert ctx.continuous_tracer is None

    def test_a_one_shot_trace_is_refused_while_another_runs(self, monkeypatch):
        import asyncio

        m, _ctx = self._session_with_untraceable_nodes(monkeypatch)
        monkeypatch.setattr(m, "_one_shot_trace_lock", asyncio.Lock())

        async def held() -> None:
            await m._one_shot_trace_lock.acquire()

        asyncio.run(held())
        response = TestClient(m.app).post(
            "/api/v1/trace", json={"src_node": "site-host", "dst_node": "gs-b"}
        )

        assert response.status_code == 409
        assert response.json() == {
            "code": "trace.busy",
            "message": "A one-shot trace is already running; try again when it finishes",
            "cause_type": None,
        }

    def test_a_context_being_torn_down_takes_no_new_trace(self, monkeypatch):
        m, ctx = self._session_with_untraceable_nodes(monkeypatch)
        ctx._stopped = True

        response = TestClient(m.app).post(
            "/api/v1/trace/start", json={"src_node": "site-host", "dst_node": "gs-b"}
        )

        assert response.status_code == 503
        assert response.json()["code"] == "session.inactive"
        assert ctx.continuous_tracer is None


def test_tearing_down_a_context_stops_its_trace_and_marks_it_stopped():
    import asyncio

    ctx = SessionContext.__new__(SessionContext)
    ctx._init_state_only()
    stopped: list = []

    class _Tracer:
        async def stop(self) -> None:
            stopped.append(True)

    ctx.continuous_tracer = _Tracer()
    asyncio.run(ctx.stop())

    assert stopped == [True]
    assert ctx.continuous_tracer is None
    assert ctx.stopped


def test_a_running_trace_has_no_stop_reason():
    from nodalarc.models.vs_api import TracedPath

    with pytest.raises(ValueError, match="a stop reason only once it stopped"):
        TracedPath(
            continuous_trace=True,
            src_node="gs-a",
            dst_node="gs-b",
            hops=["gs-a"],
            hop_rtts=[None],
            state="running",
            rtt_ms=None,
            error=None,
            reverse_hops=["gs-b"],
            reverse_hop_rtts=[None],
            reverse_state="running",
            reverse_rtt_ms=None,
            reverse_error=None,
            asymmetry_detected=None,
            tracing=True,
            traced_at="2026-09-24T00:00:00+00:00",
            sim_time="2026-06-08T00:00:00+00:00",
            stop_reason="time_limit",
            measured_from=datetime(2026, 9, 24, tzinfo=UTC),
            measured_until=None,
            wall_clock={"representative": None, "regimes": []},
        )


def test_no_snapshot_is_built_before_the_session_clock_reports(monkeypatch):
    import vs_api.main as m

    ctx = SessionContext.__new__(SessionContext)
    ctx._init_state_only()
    monkeypatch.setattr(m, "_active_context", ctx)

    assert ctx.sim_time is None
    assert m._build_snapshot() is None


class TestRuntimeSessionBootstrap:
    """A runtime session CR that cannot be read is retried or shown, never hidden."""

    @staticmethod
    def _manager():
        from types import SimpleNamespace

        return SimpleNamespace(_status="idle", status_detail="")

    def test_a_transport_failure_is_retried_and_changes_no_status(self):
        import kubernetes.client
        import vs_api.main as m

        manager = self._manager()

        m._report_cr_bootstrap_failure(kubernetes.client.rest.ApiException(status=503), manager)

        assert (manager._status, manager.status_detail) == ("idle", "")

    def test_a_refused_cr_is_a_session_error_with_its_reason(self):
        import vs_api.main as m

        manager = self._manager()

        m._report_cr_bootstrap_failure(
            m.CRSessionRefusal("ConstellationSpec metadata has no namespace"), manager
        )

        assert (manager._status, manager.status_detail) == (
            "error",
            "ConstellationSpec metadata has no namespace",
        )

    def test_any_other_failure_is_a_session_error_naming_the_log(self):
        import vs_api.main as m

        manager = self._manager()

        m._report_cr_bootstrap_failure(RuntimeError("secret internals"), manager)

        assert (manager._status, manager.status_detail) == (
            "error",
            "The runtime session could not be activated; see the VS-API log",
        )


class TestSessionHistory:
    """A session run deployed with recording keeps one history file; others keep none."""

    def test_recorded_session_writes_metadata_and_typed_link_events_to_its_file(self, tmp_path):
        import asyncio
        import sqlite3

        from nodalarc.db.queries import get_metadata, query_link_events, recorded_session_id

        path = tmp_path / "history" / "run-history-0001.db"
        ctx = _recorded_context(path)
        ctx._record_history("session metadata", ctx._open_history)

        asyncio.run(ctx._on_link_up(_message(_make_link_up_event())))
        asyncio.run(ctx._on_link_down(_message(_make_link_down_event())))

        assert _recording_error(ctx) is None
        conn = sqlite3.connect(path)
        try:
            assert recorded_session_id(conn) == "run-history-0001"
            assert get_metadata(conn, session_id="run-history-0001", key="session_name") == "test"
            events = query_link_events(conn, session_id="run-history-0001")
        finally:
            conn.close()
        assert [e["event_type"] for e in events] == ["LinkUp", "LinkDown"]
        assert {e["session_id"] for e in events} == {"run-history-0001"}

    def test_session_not_recorded_writes_nothing(self, tmp_path):
        import asyncio

        ctx = _recorded_context(None)
        asyncio.run(ctx._on_link_up(_message(_make_link_up_event())))

        assert _recording_error(ctx) is None
        assert list(tmp_path.iterdir()) == []

    def test_history_reads_refuse_when_the_session_is_not_recorded(self, monkeypatch):
        import vs_api.main as m

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", _recorded_context(None))

        response = TestClient(m.app).get("/api/v1/links")

        assert response.status_code == 409
        assert response.json() == {
            "code": "history.not_recorded",
            "message": "History recording is off for this session",
            "cause_type": None,
        }

    def test_a_failed_write_stops_recording_and_every_read_reports_it(self, tmp_path, monkeypatch):
        import asyncio

        import vs_api.main as m

        blocker = tmp_path / "history"
        blocker.write_text("a file where the history directory belongs")
        ctx = _recorded_context(blocker / "run-history-0001.db")

        asyncio.run(ctx._on_link_up(_message(_make_link_up_event())))
        assert _recording_error(ctx) == "failed to record LinkUp"

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", ctx)
        response = TestClient(m.app).get("/api/v1/links")
        assert response.status_code == 503
        assert response.json()["code"] == "history.failed"

    def test_recorded_session_serves_its_link_history_by_node(self, tmp_path, monkeypatch):
        import asyncio

        import vs_api.main as m

        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        ctx._interface_rates = {
            **_ISL_RATES,
            ("sat-P00S05", "isl0"): InterfaceRates(transmit_mbps=2000.0, receive_mbps=2000.0),
            ("sat-P00S06", "isl1"): InterfaceRates(transmit_mbps=2000.0, receive_mbps=2000.0),
        }
        ctx._link_class_by_pair = {**_ISL_CLASSES, _link_key("sat-P00S05", "sat-P00S06"): "isl"}
        ctx._record_history("session metadata", ctx._open_history)
        asyncio.run(ctx._on_link_up(_message(_make_link_up_event())))
        asyncio.run(
            ctx._on_link_up(_message(_make_link_up_event(node_a="sat-P00S05", node_b="sat-P00S06")))
        )
        assert _recording_error(ctx) is None

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", ctx)
        response = TestClient(m.app).get("/api/v1/links", params={"node": "sat-P00S00"})

        assert response.status_code == 200
        page = response.json()
        assert [(e["node_a"], e["event_type"]) for e in page["events"]] == [
            ("sat-P00S00", "LinkUp")
        ]
        assert (page["returned"], page["total"], page["next_cursor"], page["retained_from"]) == (
            1,
            1,
            None,
            None,
        )

    _BASELINE_SIM_TIME = datetime(2026, 9, 23, 12, 0, 5, tzinfo=UTC)

    def _deliver_actual_links(self, ctx, *, stream_seq: int, pairs, sim_time=_BASELINE_SIM_TIME):
        import asyncio

        from nodalarc.models.scheduler_ops import ActualLinkSnapshot

        msg = _Message()
        msg.metadata = Msg.Metadata(
            sequence=Msg.Metadata.SequencePair(consumer=stream_seq, stream=stream_seq),
            num_pending=0,
            num_delivered=1,
            timestamp=datetime(2026, 9, 23, 12, 0, 6, tzinfo=UTC),
            stream="NODALARC_LINKS",
            consumer="vs-api",
        )
        msg.data = (
            ActualLinkSnapshot(
                session_id=ctx.session_id,
                wiring_generation="gen-1",
                scheduler_instance_id="sched-1",
                writer_epoch=1,
                hostname="sched-1-host",
                sim_time=sim_time,
                active_links=_commanded(pairs),
                wired_sandboxes={},
                emitted_at=datetime(2026, 9, 23, 12, 0, 6, tzinfo=UTC),
            )
            .model_dump_json()
            .encode()
        )
        asyncio.run(ctx._on_actual_links(msg))

    @staticmethod
    def _link_rows(path) -> list[tuple]:
        import sqlite3

        from nodalarc.db.queries import query_link_events

        conn = sqlite3.connect(path)
        try:
            events = query_link_events(conn, session_id="run-history-0001")
        finally:
            conn.close()
        return [
            (e["event_type"], e["reason"], e["node_a"], e["node_b"], e["sim_time"]) for e in events
        ]

    def test_recording_opens_with_the_kernel_actual_links_published_after_the_fence(self, tmp_path):
        path = tmp_path / "run-history-0001.db"
        ctx = _recorded_context(path)
        ctx._record_history("session metadata", ctx._open_history)
        ctx._history_baseline_after_seq = 40

        # Published before the newest unrecorded transition: it can still list a
        # link whose LinkDown followed it, so it opens nothing.
        self._deliver_actual_links(ctx, stream_seq=39, pairs=[("sat-a", "sat-b")])
        ctx.history.flush()
        assert self._link_rows(path) == []

        self._deliver_actual_links(
            ctx, stream_seq=41, pairs=[("sat-c", "sat-d"), ("gs-x", "sat-a")]
        )
        # Later kernel-actual sets change nothing: transitions arrive as their own rows.
        self._deliver_actual_links(ctx, stream_seq=45, pairs=[("sat-e", "sat-f")])

        sim_time = self._BASELINE_SIM_TIME.isoformat()
        assert _recording_error(ctx) is None
        assert self._link_rows(path) == [
            ("LinkActive", "recording_start", "gs-x", "sat-a", sim_time),
            ("LinkActive", "recording_start", "sat-c", "sat-d", sim_time),
        ]

    def test_no_baseline_before_the_link_event_subscriptions_exist(self, tmp_path):
        path = tmp_path / "run-history-0001.db"
        ctx = _recorded_context(path)
        ctx._record_history("session metadata", ctx._open_history)

        self._deliver_actual_links(ctx, stream_seq=41, pairs=[("sat-c", "sat-d")])

        ctx.history.flush()
        assert self._link_rows(path) == []

    def test_unrecorded_session_writes_no_baseline(self, tmp_path):
        ctx = _recorded_context(None)
        ctx._history_baseline_after_seq = 0

        self._deliver_actual_links(ctx, stream_seq=41, pairs=[("sat-c", "sat-d")])

        assert list(tmp_path.iterdir()) == []

    def test_a_baseline_without_sim_time_stops_recording(self, tmp_path):
        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        ctx._history_baseline_after_seq = 0

        self._deliver_actual_links(ctx, stream_seq=1, pairs=[("sat-c", "sat-d")], sim_time=None)

        assert _recording_error(ctx) == "failed to record links active where recording starts"

    @pytest.mark.parametrize("record_history", [True, False])
    def test_the_cr_spec_decides_whether_a_run_is_recorded(self, monkeypatch, record_history):
        import vs_api.main as m

        cr = _constellation_cr()
        cr["spec"]["recordHistory"] = record_history
        identity = _extract_ready_session(m, cr)

        assert identity.record_history is record_history
        path = m._history_path(identity)
        if record_history:
            assert path == Path(m.get_platform_config().session_data_root) / "history" / (
                f"{identity.session_id}.db"
            )
        else:
            assert path is None

    @staticmethod
    def _recorded_link_rows(tmp_path) -> SessionContext:
        """A recorded session holding 450 link rows: three links at 150 instants."""
        from datetime import timedelta

        from nodalarc.db.queries import insert_active_links

        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        ctx._record_history("session metadata", ctx._open_history)
        start = datetime(2026, 9, 24, 12, 0, tzinfo=UTC)

        def write(conn):
            for step in range(150):
                at = start + timedelta(seconds=step)
                insert_active_links(
                    conn,
                    [("sat-a", "sat-b"), ("sat-a", "sat-c"), ("sat-d", "sat-e")],
                    session_id=ctx.session_id,
                    sim_time=at,
                    wall_time=at,
                    reason="recording_start",
                )

        ctx._record_history("link rows", write)
        assert _recording_error(ctx) is None
        return ctx

    def test_link_history_pages_hold_at_most_200_and_follow_the_cursor(self, tmp_path, monkeypatch):
        import vs_api.main as m

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", self._recorded_link_rows(tmp_path))
        client = TestClient(m.app)

        pages, params = [], {}
        while True:
            response = client.get("/api/v1/links", params=params)
            assert response.status_code == 200
            pages.append(response.json())
            if pages[-1]["next_cursor"] is None:
                break
            params = {"cursor": pages[-1]["next_cursor"]}

        assert [(page["returned"], page["total"]) for page in pages] == [
            (200, 450),
            (200, 450),
            (50, 450),
        ]
        events = [event for page in pages for event in page["events"]]
        positions = [(event["sim_time"], event["id"]) for event in events]
        assert positions == sorted(positions)
        assert len({event["id"] for event in events}) == 450

    def test_one_links_newest_events_come_first_and_the_next_page_continues_older(
        self, tmp_path, monkeypatch
    ):
        import vs_api.main as m

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", self._recorded_link_rows(tmp_path))
        client = TestClient(m.app)
        params = {"node": "sat-b", "peer": "sat-a", "order": "newest_first", "limit": 20}

        first = client.get("/api/v1/links", params=params).json()
        second = client.get(
            "/api/v1/links", params={**params, "cursor": first["next_cursor"]}
        ).json()

        assert (first["returned"], first["total"]) == (20, 150)
        assert {(e["node_a"], e["node_b"]) for e in first["events"]} == {("sat-a", "sat-b")}
        first_times = [event["sim_time"] for event in first["events"]]
        assert first_times[0] == "2026-09-24T12:02:29+00:00"
        assert first_times == sorted(first_times, reverse=True)
        assert second["events"][0]["sim_time"] == "2026-09-24T12:02:09+00:00"

    @pytest.mark.parametrize(
        ("params", "status", "code"),
        [
            ({"limit": 201}, 422, None),
            ({"limit": 0}, 422, None),
            ({"peer": "sat-a"}, 400, "history.peer_without_node"),
            ({"cursor": "not-a-cursor"}, 400, "history.invalid_cursor"),
        ],
    )
    def test_link_history_refuses_what_it_cannot_page(
        self, tmp_path, monkeypatch, params, status, code
    ):
        import vs_api.main as m

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", self._recorded_link_rows(tmp_path))

        response = TestClient(m.app).get("/api/v1/links", params=params)

        assert response.status_code == status
        if code is not None:
            assert response.json()["code"] == code

    def test_the_recorder_keeps_history_within_its_budget_oldest_first(self, tmp_path, monkeypatch):
        from datetime import timedelta

        import vs_api.main as m
        from nodalarc.db.retention import used_bytes

        # A 64 KiB write-ahead log leaves the rows 400 000 bytes of the budget.
        monkeypatch.setattr("vs_api.history_recorder._WAL_SIZE_LIMIT_BYTES", 65_536)
        ctx = _recorded_context(
            tmp_path / "history" / "run-history-0001.db", max_bytes=400_000 + 65_536
        )
        ctx._record_history("session metadata", ctx._open_history)
        start = datetime(2026, 9, 24, 12, 0, tzinfo=UTC)
        for step in range(60):
            at = start + timedelta(seconds=10 * step)
            ctx.record_snapshot(_frame(session_status_detail="x" * 20_000, at=at))

        assert _recording_error(ctx) is None
        conn = sqlite3.connect(ctx.history.path)
        try:
            assert used_bytes(conn) <= 400_000
            kept = [row[0] for row in conn.execute("SELECT sim_time FROM snapshots ORDER BY id")]
        finally:
            conn.close()
        assert kept[-1] == (start + timedelta(seconds=590)).isoformat()
        assert kept[0] > start.isoformat()

        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", ctx)
        assert TestClient(m.app).get("/api/v1/links").json()["retained_from"] is not None

    @pytest.mark.parametrize(
        ("path", "message"),
        [
            ("/api/v1/metrics/convergence", "VS-API does not record convergence events"),
            ("/api/v1/metrics/flows/flow-1", "VS-API does not record probe results"),
        ],
    )
    def test_metrics_routes_refuse_data_no_component_records(self, monkeypatch, path, message):
        import vs_api.main as m

        monkeypatch.setattr(m, "_API_KEY", "")

        response = TestClient(m.app).get(path)

        assert response.status_code == 501
        assert response.json() == {
            "code": "history.not_collected",
            "message": message,
            "cause_type": None,
        }

    def test_a_recording_resumed_after_a_restart_opens_its_links_as_resumed(self, tmp_path):
        path = tmp_path / "run-history-0001.db"
        first = _recorded_context(path)
        first._record_history("session metadata", first._open_history)
        first.history.close()

        # VS-API restarted: a new context opens the same run's file.
        resumed = _recorded_context(path)
        resumed._record_history("session metadata", resumed._open_history)
        resumed._history_baseline_after_seq = 0
        self._deliver_actual_links(resumed, stream_seq=1, pairs=[("sat-a", "sat-b")])

        assert _recording_error(resumed) is None
        assert self._link_rows(path) == [
            (
                "LinkActive",
                "recording_resumed",
                "sat-a",
                "sat-b",
                self._BASELINE_SIM_TIME.isoformat(),
            )
        ]

    def test_live_handlers_do_not_wait_for_the_disk(self, tmp_path):
        import asyncio
        import threading

        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        ctx._record_history("session metadata", ctx._open_history)
        writing, release = threading.Event(), threading.Event()
        finished: list[str] = []

        def slow_write(conn) -> None:
            writing.set()
            release.wait(timeout=10)
            finished.append("slow write")

        ctx._record_history("a slow write", slow_write)
        assert writing.wait(timeout=10)

        # The writer is held on the slow write; the live handler completes before it.
        asyncio.run(ctx._on_link_up(_message(_make_link_up_event())))
        assert _link_key("sat-P00S00", "sat-P00S01") in ctx.links
        assert finished == []

        release.set()
        assert _recording_error(ctx) is None
        assert [row[0] for row in self._link_rows(ctx.history.path)] == ["LinkUp"]

    def test_a_recording_that_cannot_keep_up_stops_and_says_why(self, tmp_path):
        import threading

        from vs_api.history_recorder import HistoryRecorder

        recorder = HistoryRecorder(
            tmp_path / "run-history-0001.db",
            session_id="run-history-0001",
            max_bytes=262_144_000,
            max_pending_writes=1,
        )
        writing, release = threading.Event(), threading.Event()
        applied: list[str] = []

        def blocking(conn) -> None:
            writing.set()
            release.wait(timeout=10)
            applied.append("first")

        recorder.submit("first", blocking)
        assert writing.wait(timeout=10)
        recorder.submit("second", lambda conn: applied.append("second"))
        recorder.submit("third", lambda conn: applied.append("third"))

        assert recorder.error == "failed to record third: 1 writes were already waiting"
        release.set()
        recorder.flush()
        assert applied == ["first"]
        recorder.close()

    def test_the_snapshot_reports_the_recording_state(self, tmp_path):
        from nodalarc.models.vs_api import HistoryRecordingState

        assert _recorded_context(None).history_recording_state() is None

        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        assert ctx.history_recording_state() == HistoryRecordingState(state="recording", error=None)

        ctx.history.stop("failed to record LinkUp", None)
        assert ctx.history_recording_state() == HistoryRecordingState(
            state="stopped", error="failed to record LinkUp"
        )

    def test_debug_events_carry_the_seq_ops_events_carry(self, monkeypatch, caplog):
        import asyncio
        from collections import deque

        import vs_api.main as m
        from vs_api.ops_log import stamp_ops_event

        monkeypatch.setattr(m, "_debug_events", deque(maxlen=500))
        before = stamp_ops_event(_ops_event_dict("BEFORE")).seq
        for code in ("FIRST", "SECOND"):
            msg = _Message()
            msg.data = json.dumps({**_ops_event_dict(code), "level": "debug"}).encode()
            asyncio.run(m._on_debug_event(msg))
        after = stamp_ops_event(_ops_event_dict("AFTER")).seq

        # One seq space with the ops events: each debug event gets its own arrival seq.
        assert [(event.code, event.seq) for event in m._debug_events] == [
            ("FIRST", before + 1),
            ("SECOND", before + 2),
        ]
        assert after == before + 3

        # A message that is not an ops event is refused at ingestion and logged.
        malformed = _Message()
        malformed.data = b'{"code": "NO_SOURCE"}'
        with caplog.at_level("ERROR"):
            asyncio.run(m._on_debug_event(malformed))
        assert len(m._debug_events) == 2
        assert "NODALARC_DEBUG message is not an ops event" in caplog.text

    def test_both_state_routes_serve_the_frame_vs_api_built(self, tmp_path, monkeypatch):
        from types import SimpleNamespace

        import vs_api.main as m

        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        ctx._record_history("session metadata", ctx._open_history)
        ctx.sim_time = "2026-09-24T12:00:00+00:00"
        debug_event = StampedOpsEvent.model_validate(
            {**_ops_event_dict("TICK"), "level": "debug", "seq": 7}
        )
        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", ctx)
        monkeypatch.setattr(
            m, "_session_manager", SimpleNamespace(status="ready", status_detail=None)
        )
        enabled = DebugControlAcknowledgedFact(
            source="scheduler",
            request_seq=1,
            request="enable",
            outcome="acknowledged",
            level="debug",
        )
        monkeypatch.setattr(m, "_debug_sources", {"scheduler"})
        monkeypatch.setattr(m, "_debug_control", {"scheduler": enabled})
        monkeypatch.setattr(m, "_debug_events", [debug_event])
        client = TestClient(m.app)

        live = client.get("/api/v1/state")

        assert live.status_code == 200
        frame = StateSnapshot.model_validate(live.json())
        assert frame.msg_type == "state_snapshot"
        assert frame.debug_events == [debug_event]
        assert frame.debug_control == [enabled]

        ctx.record_snapshot(m._build_snapshot())
        assert _recording_error(ctx) is None
        recorded = client.get("/api/v1/state/2026-09-24T12:00:00+00:00")

        assert recorded.status_code == 200
        assert StateSnapshot.model_validate(recorded.json()).debug_events == [debug_event]

    @pytest.mark.parametrize(
        "path",
        ["/api/v1/links?start=2026-09-24T12:00:00", "/api/v1/state/2026-09-24T12:00:00"],
    )
    def test_history_times_must_name_their_zone(self, tmp_path, monkeypatch, path):
        import vs_api.main as m

        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        ctx._record_history("session metadata", ctx._open_history)
        assert _recording_error(ctx) is None
        monkeypatch.setattr(m, "_API_KEY", "")
        monkeypatch.setattr(m, "_active_context", ctx)

        response = TestClient(m.app).get(path)

        assert response.status_code == 400
        assert response.json()["code"] == "history.time_without_zone"

    def test_an_intervention_event_the_model_refuses_stops_the_recording(self, tmp_path):
        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        ctx._record_history("session metadata", ctx._open_history)

        ctx._persist_operator_intervention(
            {
                "timestamp": "2026-09-24T12:00:00+00:00",
                "session_id": "run-history-0001",
                "source": "scheduler",
                "hostname": "sched-host",
                "level": "warning",
                "code": "OPERATOR_REPAIR_REQUESTED",
                "message": "operator repair",
                "details": {"intervention_id": "repair-1"},
            }
        )

        assert _recording_error(ctx) == "failed to record operator intervention event"

    def test_the_recorder_cuts_its_write_ahead_log_back_after_checkpoints(
        self, tmp_path, monkeypatch
    ):
        from datetime import timedelta

        monkeypatch.setattr("vs_api.history_recorder._WAL_SIZE_LIMIT_BYTES", 65_536)
        ctx = _recorded_context(tmp_path / "run-history-0001.db")
        ctx._record_history("session metadata", ctx._open_history)
        start = datetime(2026, 9, 24, 12, 0, tzinfo=UTC)
        # About 6 MB of writes: SQLite checkpoints every 1000 pages (4 MiB).
        for step in range(600):
            at = start + timedelta(seconds=step)
            ctx.record_snapshot(_frame(session_status_detail="x" * 10_000, at=at))

        assert _recording_error(ctx) is None
        wal = ctx.history.path.with_name(ctx.history.path.name + "-wal")
        # Without the limit the log keeps its 4 MiB high-water size after a checkpoint.
        assert wal.stat().st_size < 4 * 1024 * 1024


def test_a_playback_speed_that_is_not_a_number_is_refused_before_ome(monkeypatch):
    import vs_api.main as m

    monkeypatch.setattr(m, "_API_KEY", "")
    monkeypatch.setattr(m, "_nats_connection", None)

    response = TestClient(m.app).post(
        "/api/v1/playback",
        content='{"action": "set_speed", "factor": Infinity}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422


def test_a_debug_control_request_with_no_nats_connection_records_a_failure(monkeypatch):
    import asyncio

    import vs_api.main as m

    monkeypatch.setattr(m, "_nats_connection", None)
    monkeypatch.setattr(m, "_debug_control", {})

    control = asyncio.run(m._send_debug_control("ome", "enable"))

    assert control.outcome == "failed"
    assert m._debug_control == {"ome": control}


class TestLongDelayContacts:
    """VS-API serves each draining direction and each ended contact's losses as the Scheduler
    and the Node Agents reported them."""

    _STOPPED = datetime(2027, 2, 19, 0, 0, 0, tzinfo=UTC)

    def test_each_draining_end_is_the_receiver_of_its_peers_direction(self):
        import asyncio

        from nodalarc.models.scheduler_ops import (
            ActualLinkSnapshot,
            DrainingContact,
            DrainingLinkEnd,
        )

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        # The Earth end's receive deadline passed and it closed; the Mars end still receives.
        mars_last = self._STOPPED + timedelta(milliseconds=1_113_442.7)
        msg = _Message()
        msg.data = (
            ActualLinkSnapshot(
                session_id="test",
                wiring_generation="gen-1",
                scheduler_instance_id="sched-1",
                writer_epoch=1,
                hostname="sched-1-host",
                active_links=[],
                wired_sandboxes={},
                draining_contacts=[
                    DrainingContact(
                        pair=["earth-relay", "mars-relay"],
                        interfaces=["isl3", "isl0"],
                        contact_id="0@2027-02-18T12:00:00.000000Z",
                        stopped_at=self._STOPPED,
                        ends=[
                            DrainingLinkEnd(
                                node_id="mars-relay", interface="isl0", receives_until=mars_last
                            )
                        ],
                        carrier=[False, True],
                    )
                ],
                emitted_at=self._STOPPED,
            )
            .model_dump_json()
            .encode()
        )
        asyncio.run(ctx._on_actual_links(msg))

        (direction,) = ctx.draining_directions()
        assert (direction.transmitter_node_id, direction.transmitter_interface) == (
            "earth-relay",
            "isl3",
        )
        assert (direction.receiver_node_id, direction.receiver_interface) == ("mars-relay", "isl0")
        assert direction.last_arrival_at == mars_last
        # A draining contact carries no new traffic: it is not kernel-actual.
        assert ctx.links_in_kernel() == {}
        # OME lists the link until its last end closes, and the page shows what each end hears.
        # A link of the pair on other terminals is a later one, and not there yet.
        for interface_b, heard in (("isl0", (False, True)), ("isl1", (None, None))):
            shown = ctx.with_ends(
                _public_link(
                    "earth-relay", "mars-relay", interface_a="isl3", interface_b=interface_b
                ),
                ctx.links_in_kernel(),
            )
            assert (shown.end_a.has_carrier, shown.end_b.has_carrier) == heard

    def test_a_contact_that_ended_with_losses_is_listed_with_each_ends_cause(self):
        import asyncio

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ends = [
            {
                "node_id": "earth-relay",
                "interface": "isl3",
                "cause": "drain_deadline",
                "refused_before_open": 12,
                "untransmitted_at_stop": 135,
                "admission_taken": 412,
                "transmit_dropped": 4,
                "queue_dropped": 3,
                "discarded_at_close": 0,
                "discarded_exact": True,
            }
        ]
        asyncio.run(
            ctx._on_link_down(
                _message(
                    _make_link_down_event(
                        "earth-relay",
                        "mars-relay",
                        contact_id="0@2027-02-18T12:00:00.000000Z",
                        losses=ends,
                    )
                )
            )
        )
        asyncio.run(ctx._on_link_down(_message(_make_link_down_event())))

        (contact,) = ctx.contact_losses
        assert contact.contact_id == "0@2027-02-18T12:00:00.000000Z"
        assert [end.model_dump() for end in contact.ends] == ends

    def test_an_earlier_contacts_linkdown_leaves_the_pairs_newer_link(self):
        """A ground pair's earlier contact can still drain on its own terminals after the pair's
        next pass opened on others: that contact's LinkDown records its losses and leaves the
        open link in place; the open contact's own LinkDown removes it."""
        import asyncio

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        ctx._interface_rates = {
            ("dss-43", "isl0"): InterfaceRates(transmit_mbps=20.0, receive_mbps=2.0),
            ("mars-orbiter", "isl1"): InterfaceRates(transmit_mbps=2.0, receive_mbps=20.0),
        }
        ctx._link_class_by_pair = {_link_key("dss-43", "mars-orbiter"): "inter_body_relay"}
        older, newer = "0@2027-02-18T12:00:00.000000Z", "0@2027-02-18T12:20:00.000000Z"
        asyncio.run(
            ctx._on_link_up(
                _message(_make_link_up_event("dss-43", "mars-orbiter", contact_id=newer))
            )
        )
        asyncio.run(
            ctx._on_link_down(
                _message(_make_link_down_event("dss-43", "mars-orbiter", contact_id=older))
            )
        )
        assert ctx.links[_link_key("dss-43", "mars-orbiter")].contact_id == newer
        asyncio.run(
            ctx._on_link_down(
                _message(_make_link_down_event("dss-43", "mars-orbiter", contact_id=newer))
            )
        )
        assert _link_key("dss-43", "mars-orbiter") not in ctx.links


class TestWallClockJudgment:
    """VS-API judges the continuous trace's round trips against OME's time-control record,
    on OME's clock, over the whole measurement."""

    _T0 = datetime(2027, 2, 19, 12, 0, tzinfo=UTC)

    def _regime(self, seconds, cause, *, state="playing", rate=1.0):
        from nodalarc.models.events import TimeRegime

        return TimeRegime(
            started_at=self._T0 + timedelta(seconds=seconds),
            cause=cause,
            state=state,
            commanded_rate=rate,
            pacing_degraded=False,
        )

    def _playback(self, ctx, *regimes):
        import asyncio

        from nodalarc.models.events import PlaybackState

        msg = _Message()
        msg.data = (
            PlaybackState(epoch_id=0, state=regimes[-1].state, time_regimes=regimes)
            .model_dump_json()
            .encode()
        )
        asyncio.run(ctx._on_playback_state(msg))

    def _trace(self, start_s, end_s):
        from nodalarc.models.vs_api import TracedPath

        return TracedPath(
            continuous_trace=True,
            src_node="gs-a",
            dst_node="gs-b",
            hops=["gs-a", "gs-b"],
            hop_rtts=[None, 12.0],
            state="reached",
            rtt_ms=12.0,
            error=None,
            reverse_hops=["gs-b", "gs-a"],
            reverse_hop_rtts=[None, 12.1],
            reverse_state="reached",
            reverse_rtt_ms=12.1,
            reverse_error=None,
            asymmetry_detected=False,
            tracing=True,
            traced_at="2027-02-19T12:01:30+00:00",
            sim_time="2027-02-19T12:01:30+00:00",
            measured_from=self._T0 + timedelta(seconds=start_s),
            measured_until=self._T0 + timedelta(seconds=end_s),
            wall_clock={"representative": True, "regimes": []},
        )

    def test_a_change_learned_after_the_trace_ended_still_marks_it_and_the_mark_stays(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        self._playback(ctx, self._regime(0, "start"))
        traced = self._trace(90, 95)
        assert ctx.rejudged_trace(traced).wall_clock.representative is True

        # OME's record reports a speed change at 93 s, inside the trace, after it was judged.
        self._playback(ctx, self._regime(0, "start"), self._regime(93, "speed", rate=10.0))
        marked = ctx.rejudged_trace(traced).wall_clock
        assert marked.representative is False
        assert [regime.cause for regime in marked.regimes] == ["start", "speed"]

        # The record moved past the trace's start: the judgment it last had stands.
        self._playback(ctx, self._regime(700, "speed", rate=1.0))
        assert ctx.rejudged_trace(traced).wall_clock == marked

    def test_no_record_yet_leaves_the_judgment_unknown(self):
        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        verdict = ctx.judge_wall_clock(self._T0, self._T0 + timedelta(seconds=4))
        assert verdict.representative is None

    def test_measurements_stand_on_omes_clock(self):
        import time as _time

        ctx = SessionContext.__new__(SessionContext)
        ctx._init_state_only()
        # OME stamped this tick 2 s ago by this process's monotonic clock.
        ctx.tick_wall_time = self._T0.isoformat()
        ctx.last_clock_tick_wall_time = _time.monotonic() - 2.0
        now = ctx.engine_now()
        assert self._T0 + timedelta(seconds=2) <= now < self._T0 + timedelta(seconds=3)


def test_a_playback_state_that_arrives_after_a_newer_one_changes_nothing():
    """OME's pacing thread queues its playback states while the control handler publishes at
    once, so an older one can arrive last; the state and the record stay the newer ones."""
    import asyncio

    from nodalarc.models.events import PlaybackState, TimeRegime

    def _message_of(*regimes):
        msg = _Message()
        msg.data = (
            PlaybackState(epoch_id=0, state=regimes[-1].state, time_regimes=regimes)
            .model_dump_json()
            .encode()
        )
        return msg

    t0 = datetime(2027, 2, 19, tzinfo=UTC)
    start = TimeRegime(
        started_at=t0, cause="start", state="playing", commanded_rate=1.0, pacing_degraded=False
    )
    recovered = start.model_copy(
        update={"started_at": t0 + timedelta(seconds=1), "cause": "pacing_recovered"}
    )
    fast = start.model_copy(
        update={"started_at": t0 + timedelta(seconds=2), "cause": "speed", "commanded_rate": 100.0}
    )
    ctx = SessionContext.__new__(SessionContext)
    ctx._init_state_only()
    asyncio.run(ctx._on_playback_state(_message_of(start, recovered, fast)))
    asyncio.run(ctx._on_playback_state(_message_of(start, recovered)))

    assert ctx.time_regimes[-1].commanded_rate == 100.0
