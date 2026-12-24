# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
import math

import pytest
from nodalarc.proto import node_agent_pb2
from node_agent.command_contract import (
    CommandContractError,
    RuntimeFence,
    WriterEpochFloor,
    validate_batch_link_up_request,
    validate_kernel_inventory_request,
    validate_set_carrier_request,
    validate_set_latency_request,
    worst_error_code,
)
from node_agent.writer_lease_view import LeaseEpoch, WriterLeaseNotObserved


def test_worst_error_code_returns_highest_severity_code() -> None:
    assert (
        worst_error_code(
            [
                node_agent_pb2.NODE_AGENT_INVALID_FIELD,
                node_agent_pb2.NODE_AGENT_OK,
                node_agent_pb2.NODE_AGENT_DIRTY_KERNEL,
                node_agent_pb2.NODE_AGENT_KERNEL_MUTATION_FAILED,
            ]
        )
        == node_agent_pb2.NODE_AGENT_DIRTY_KERNEL
    )


def test_worst_error_code_returns_ok_when_all_entries_ok() -> None:
    assert (
        worst_error_code([node_agent_pb2.NODE_AGENT_OK, node_agent_pb2.NODE_AGENT_OK])
        == node_agent_pb2.NODE_AGENT_OK
    )


_FENCE = RuntimeFence(
    session_id="session-a", wiring_generation="gen-1", writer_floor=WriterEpochFloor(lambda: None)
)


def _envelope(kind: str) -> node_agent_pb2.CommandEnvelope:
    return node_agent_pb2.CommandEnvelope(
        operation_id="op-1",
        session_id=_FENCE.session_id,
        wiring_generation=_FENCE.wiring_generation,
        operation_kind=kind,
        writer_epoch=1,
    )


def _rates(transmit: float, receive: float) -> node_agent_pb2.TerminalRates:
    return node_agent_pb2.TerminalRates(transmit_mbps=transmit, receive_mbps=receive)


def _isl_up(**fields) -> node_agent_pb2.InterfaceUp:
    """One end of a link between two servers."""
    base = {
        "node_id": "leo-sat-0-0",
        "interface_name": "isl0",
        "peer_node_id": "leo-sat-0-1",
        "peer_interface_name": "isl1",
        "locality": node_agent_pb2.LOCALITY_CROSS_NODE,
        "remote_node_ip": "10.0.0.2",
        "vni": 4242,
        "latency_ms": 4.0,
        "rates": _rates(2000.0, 2000.0),
        "stage": node_agent_pb2.LINK_UP_STAGE_OPEN,
        "carrier": node_agent_pb2.CARRIER_ON,
    }
    base.update(fields)
    return node_agent_pb2.InterfaceUp(**base)


def _local_ground_up(**fields) -> node_agent_pb2.InterfaceUp:
    base = {
        "node_id": "earth-gs-a",
        "interface_name": "term0",
        "peer_node_id": "geo-tdrs-0",
        "peer_interface_name": "gnd0",
        "locality": node_agent_pb2.LOCALITY_LOCAL,
        "latency_ms": 120.0,
        "rates": _rates(600.0, 50.0),
        "peer_rates": _rates(50.0, 600.0),
        "stage": node_agent_pb2.LINK_UP_STAGE_OPEN,
        "carrier": node_agent_pb2.CARRIER_ON,
        "peer_carrier": node_agent_pb2.CARRIER_ON,
    }
    base.update(fields)
    return node_agent_pb2.InterfaceUp(**base)


def _link_up(*interfaces: node_agent_pb2.InterfaceUp) -> node_agent_pb2.BatchLinkUpRequest:
    return node_agent_pb2.BatchLinkUpRequest(
        envelope=_envelope("BatchLinkUp"), interfaces=list(interfaces)
    )


def test_link_up_accepts_each_terminal_with_its_own_directional_rates() -> None:
    validate_batch_link_up_request(_link_up(_isl_up(), _local_ground_up()), fence=_FENCE)


def test_link_up_refuses_an_entry_without_terminal_rates() -> None:
    entry = _isl_up()
    entry.ClearField("rates")

    with pytest.raises(CommandContractError, match="requires rates") as refused:
        validate_batch_link_up_request(_link_up(entry), fence=_FENCE)
    assert refused.value.code == node_agent_pb2.NODE_AGENT_INVALID_FIELD


@pytest.mark.parametrize("bad", [0.0, -5.0, math.nan, math.inf])
@pytest.mark.parametrize("direction", ["transmit", "receive"])
def test_link_up_refuses_unusable_rates(direction: str, bad: float) -> None:
    rates = _rates(2000.0, 2000.0)
    setattr(rates, f"{direction}_mbps", bad)

    with pytest.raises(CommandContractError, match="must be finite and > 0"):
        validate_batch_link_up_request(_link_up(_isl_up(rates=rates)), fence=_FENCE)


def test_local_ground_link_up_requires_the_peer_terminal_rates() -> None:
    entry = _local_ground_up()
    entry.ClearField("peer_rates")

    with pytest.raises(CommandContractError, match="requires peer_rates"):
        validate_batch_link_up_request(_link_up(entry), fence=_FENCE)


def test_one_end_of_a_long_delay_ground_pass_carries_its_peers_rates() -> None:
    """An entry that names a contact is one end of a long-delay pass, even when both ends are on
    one server: the peer's transmit rate sizes its receive queue, so it carries the peer's rates,
    and an entry without them is refused."""
    end = _local_ground_up(
        contact_id="0@2027-02-19T00:00:00.000000Z",
        receive_latency_ms=338_346.0,
        latency_ms=0.0,
        stage=node_agent_pb2.LINK_UP_STAGE_PREPARE,
        peer_carrier=node_agent_pb2.CARRIER_UNSPECIFIED,
    )
    end.peer_rates.CopyFrom(_rates(2.0, 0.256))
    validate_batch_link_up_request(_link_up(end), fence=_FENCE)

    end.ClearField("peer_rates")
    with pytest.raises(CommandContractError, match="requires peer_rates"):
        validate_batch_link_up_request(_link_up(end), fence=_FENCE)


def test_a_long_delay_delay_update_carries_its_peers_rates() -> None:
    entry = node_agent_pb2.LatencyEntry(
        node_id="earth-relay-geo",
        interface_name="isl0",
        latency_ms=846_096.0,
        rates=_rates(15.0, 15.0),
        peer_node_id="mars-relays-mto",
        contact_id="1@2027-07-19T10:50:00.000000Z",
        receive_latency_ms=846_212.0,
    )
    request = node_agent_pb2.SetLatencyRequest(envelope=_envelope("SetLatency"), entries=[entry])
    with pytest.raises(CommandContractError, match="requires peer_rates"):
        validate_set_latency_request(request, fence=_FENCE)
    entry.peer_rates.CopyFrom(_rates(2.0, 15.0))
    request = node_agent_pb2.SetLatencyRequest(envelope=_envelope("SetLatency"), entries=[entry])
    validate_set_latency_request(request, fence=_FENCE)

    local = node_agent_pb2.SetLatencyRequest(
        envelope=_envelope("SetLatency"),
        entries=[
            node_agent_pb2.LatencyEntry(
                node_id="leo-sat-p00s01",
                interface_name="isl0",
                latency_ms=4.0,
                rates=_rates(15.0, 15.0),
                peer_node_id="leo-sat-p00s02",
                peer_rates=_rates(15.0, 15.0),
            )
        ],
    )
    with pytest.raises(CommandContractError, match="LOCAL pass entries and long-delay ends"):
        validate_set_latency_request(local, fence=_FENCE)


def test_peer_rates_are_refused_outside_local_ground() -> None:
    with pytest.raises(
        CommandContractError, match="only to LOCAL pass entries and long-delay ends"
    ):
        validate_batch_link_up_request(
            _link_up(_isl_up(peer_rates=_rates(2000.0, 2000.0))), fence=_FENCE
        )


def _inventory_entry(**fields) -> node_agent_pb2.KernelInventoryEntry:
    base = {
        "node_id": "earth-gs-a",
        "interface_name": "term0",
        "peer_node_id": "geo-tdrs-0",
        "peer_interface_name": "gnd0",
        "locality": node_agent_pb2.LOCALITY_LOCAL,
    }
    base.update(fields)
    return node_agent_pb2.KernelInventoryEntry(**base)


def _inventory(*entries) -> node_agent_pb2.KernelInventoryRequest:
    return node_agent_pb2.KernelInventoryRequest(
        envelope=_envelope("KernelInventory"), node_id="earth-gs-a", entries=list(entries)
    )


def test_expected_up_inventory_requires_rates_and_expected_down_carries_none() -> None:
    validate_kernel_inventory_request(
        _inventory(
            _inventory_entry(
                expected_admin_up=True,
                latency_ms=120.0,
                rates=_rates(600.0, 50.0),
                peer_rates=_rates(50.0, 600.0),
                carrier=node_agent_pb2.CARRIER_ON,
                peer_carrier=node_agent_pb2.CARRIER_OFF,
            ),
            _inventory_entry(expected_admin_up=False),
        ),
        fence=_FENCE,
    )

    with pytest.raises(CommandContractError, match="requires rates"):
        validate_kernel_inventory_request(
            _inventory(_inventory_entry(expected_admin_up=True, latency_ms=120.0)),
            fence=_FENCE,
        )


def _set_latency_request(rates: node_agent_pb2.TerminalRates | None):
    entry = node_agent_pb2.LatencyEntry(
        node_id="leo-sat-0-0",
        interface_name="isl0",
        latency_ms=4.0,
        peer_node_id="leo-sat-0-1",
    )
    if rates is not None:
        entry.rates.CopyFrom(rates)
    return node_agent_pb2.SetLatencyRequest(envelope=_envelope("SetLatency"), entries=[entry])


@pytest.mark.parametrize("bad", [0.0, -1.0, math.nan, math.inf])
def test_set_latency_requires_the_interface_terminal_rates(bad: float) -> None:
    validate_set_latency_request(_set_latency_request(_rates(2000.0, 2000.0)), fence=_FENCE)
    with pytest.raises(
        CommandContractError, match="rates transmit_mbps and receive_mbps must be finite and > 0"
    ):
        validate_set_latency_request(_set_latency_request(_rates(bad, 2000.0)), fence=_FENCE)
    with pytest.raises(
        CommandContractError, match="rates transmit_mbps and receive_mbps must be finite and > 0"
    ):
        validate_set_latency_request(_set_latency_request(_rates(2000.0, bad)), fence=_FENCE)


def test_set_latency_refuses_an_entry_without_rates() -> None:
    with pytest.raises(CommandContractError, match="SetLatency entry requires rates"):
        validate_set_latency_request(_set_latency_request(None), fence=_FENCE)


# ---------------------------------------------------------------------------
# One Scheduler writes a session: the writer epoch floor
# ---------------------------------------------------------------------------


def _latency_request(epoch: int, *, fence=None):
    fence = fence or _FENCE
    return node_agent_pb2.SetLatencyRequest(
        envelope=node_agent_pb2.CommandEnvelope(
            operation_id="op-1",
            session_id=fence.session_id,
            wiring_generation=fence.wiring_generation,
            operation_kind="SetLatency",
            writer_epoch=epoch,
        )
    )


def _fence() -> RuntimeFence:
    return RuntimeFence(
        session_id="session-a",
        wiring_generation="gen-1",
        writer_floor=WriterEpochFloor(lambda: None),
    )


def test_a_command_without_a_writer_epoch_is_refused() -> None:
    with pytest.raises(CommandContractError, match="writer_epoch") as exc:
        validate_set_latency_request(_latency_request(0, fence=_fence()), fence=_fence())
    assert exc.value.code == node_agent_pb2.NODE_AGENT_INVALID_ENVELOPE


def test_a_lower_writer_epoch_is_refused_after_a_higher_one() -> None:
    fence = _fence()
    validate_set_latency_request(_latency_request(4, fence=fence), fence=fence)
    validate_set_latency_request(_latency_request(4, fence=fence), fence=fence)
    with pytest.raises(CommandContractError, match="stale writer epoch 3") as exc:
        validate_set_latency_request(_latency_request(3, fence=fence), fence=fence)
    assert exc.value.code == node_agent_pb2.NODE_AGENT_STALE_WRITER
    # A newer writer is accepted and fences out the one before it.
    validate_set_latency_request(_latency_request(5, fence=fence), fence=fence)
    with pytest.raises(CommandContractError, match="stale writer epoch 4"):
        validate_set_latency_request(_latency_request(4, fence=fence), fence=fence)


def test_the_floor_outlives_a_rewire_of_the_same_session() -> None:
    """Each wiring pass builds a new fence; the floor is the process's."""
    floor = WriterEpochFloor(lambda: None)
    first = RuntimeFence(session_id="session-a", wiring_generation="gen-1", writer_floor=floor)
    validate_set_latency_request(_latency_request(6, fence=first), fence=first)
    rewired = RuntimeFence(session_id="session-a", wiring_generation="gen-2", writer_floor=floor)
    with pytest.raises(CommandContractError, match="stale writer epoch 2"):
        validate_set_latency_request(_latency_request(2, fence=rewired), fence=rewired)


def test_a_new_sessions_scheduler_commands_at_the_higher_epoch_it_took() -> None:
    lease = LeaseEpoch(uid="lease-1", transitions=9)
    floor = WriterEpochFloor(lambda: lease)
    old = RuntimeFence(session_id="session-a", wiring_generation="gen-1", writer_floor=floor)
    validate_set_latency_request(_latency_request(9, fence=old), fence=old)
    # The next session's Scheduler took the Lease: one more transition.
    lease = LeaseEpoch(uid="lease-1", transitions=10)
    new = RuntimeFence(session_id="session-b", wiring_generation="gen-1", writer_floor=floor)
    validate_set_latency_request(_latency_request(10, fence=new), fence=new)
    # The old session's writer is refused by the session fence first.
    with pytest.raises(CommandContractError) as exc:
        validate_set_latency_request(_latency_request(9, fence=old), fence=new)
    assert exc.value.code == node_agent_pb2.NODE_AGENT_STALE_SESSION


def test_a_scheduler_below_the_lease_epoch_is_refused_before_its_successor_commands() -> None:
    """The Lease changed holder; its new holder has sent nothing yet. The old
    holder's command is refused on the Lease's word alone."""
    floor = WriterEpochFloor(lambda: LeaseEpoch(uid="lease-1", transitions=6))
    fence = RuntimeFence(session_id="session-a", wiring_generation="gen-1", writer_floor=floor)
    with pytest.raises(CommandContractError, match="stale writer epoch 5") as exc:
        validate_set_latency_request(_latency_request(5, fence=fence), fence=fence)
    assert exc.value.code == node_agent_pb2.NODE_AGENT_STALE_WRITER
    validate_set_latency_request(_latency_request(6, fence=fence), fence=fence)


def test_a_restarted_node_agent_refuses_a_stale_scheduler_from_its_first_command() -> None:
    lease = LeaseEpoch(uid="lease-1", transitions=6)
    before_restart = WriterEpochFloor(lambda: lease)
    fence = RuntimeFence(
        session_id="session-a", wiring_generation="gen-1", writer_floor=before_restart
    )
    validate_set_latency_request(_latency_request(6, fence=fence), fence=fence)
    # A new process holds no memory of accepted epochs, only the Lease.
    restarted = WriterEpochFloor(lambda: lease)
    fence = RuntimeFence(session_id="session-a", wiring_generation="gen-1", writer_floor=restarted)
    with pytest.raises(CommandContractError, match="stale writer epoch 5"):
        validate_set_latency_request(_latency_request(5, fence=fence), fence=fence)


def test_a_recreated_lease_starts_its_count_again() -> None:
    lease = LeaseEpoch(uid="lease-1", transitions=9)
    floor = WriterEpochFloor(lambda: lease)
    fence = RuntimeFence(session_id="session-a", wiring_generation="gen-1", writer_floor=floor)
    validate_set_latency_request(_latency_request(9, fence=fence), fence=fence)
    lease = LeaseEpoch(uid="lease-2", transitions=1)
    validate_set_latency_request(_latency_request(1, fence=fence), fence=fence)


def test_no_command_is_admitted_before_the_lease_was_observed() -> None:
    def _unobserved():
        raise WriterLeaseNotObserved("the Lease has not been observed yet")

    fence = RuntimeFence(
        session_id="session-a",
        wiring_generation="gen-1",
        writer_floor=WriterEpochFloor(_unobserved),
    )
    with pytest.raises(WriterLeaseNotObserved):
        validate_set_latency_request(_latency_request(1, fence=fence), fence=fence)


# A LOCAL ground entry wires both ends and carries the peer end's egress delay in
# peer_latency_ms (>= 0); every other entry wires one end and must leave it at zero.


def _cross_node_ground_up(**fields) -> node_agent_pb2.InterfaceUp:
    entry = _local_ground_up(
        locality=node_agent_pb2.LOCALITY_CROSS_NODE, remote_node_ip="10.0.0.2", vni=4242, **fields
    )
    entry.ClearField("peer_rates")
    entry.ClearField("peer_carrier")
    return entry


def _local_inventory_up(**fields) -> node_agent_pb2.KernelInventoryEntry:
    return _inventory_entry(
        expected_admin_up=True,
        latency_ms=120.0,
        rates=_rates(600.0, 50.0),
        peer_rates=_rates(50.0, 600.0),
        carrier=node_agent_pb2.CARRIER_ON,
        peer_carrier=node_agent_pb2.CARRIER_ON,
        **fields,
    )


def _cross_node_inventory_up(**fields) -> node_agent_pb2.KernelInventoryEntry:
    return _inventory_entry(
        expected_admin_up=True,
        latency_ms=120.0,
        rates=_rates(600.0, 50.0),
        carrier=node_agent_pb2.CARRIER_ON,
        locality=node_agent_pb2.LOCALITY_CROSS_NODE,
        vni=4242,
        remote_node_ip="10.0.0.2",
        **fields,
    )


def _check_peer_delay(validate, request, *, local_ground: bool, peer_latency_ms: float) -> None:
    """Admitted when zero, or non-negative on a LOCAL ground entry; refused otherwise."""
    if peer_latency_ms == 0.0 or (local_ground and peer_latency_ms > 0.0):
        validate(request, fence=_FENCE)
        return
    reason = "must be >= 0" if local_ground else "applies only to LOCAL pass entries"
    with pytest.raises(CommandContractError, match=f"peer_latency_ms {reason}") as refused:
        validate(request, fence=_FENCE)
    assert refused.value.code == node_agent_pb2.NODE_AGENT_INVALID_FIELD


@pytest.mark.parametrize("peer_latency_ms", [0.0, 5.0, -5.0])
@pytest.mark.parametrize(
    ("make_entry", "local_ground"),
    [
        (_isl_up, False),
        (_local_ground_up, True),
        (_cross_node_ground_up, False),
    ],
    ids=["isl-cross-node", "ground-local", "ground-cross-node"],
)
def test_link_up_admits_a_peer_delay_only_on_a_local_ground_entry(
    make_entry, local_ground, peer_latency_ms
) -> None:
    _check_peer_delay(
        validate_batch_link_up_request,
        _link_up(make_entry(peer_latency_ms=peer_latency_ms)),
        local_ground=local_ground,
        peer_latency_ms=peer_latency_ms,
    )


def _local_inventory_down(**fields) -> node_agent_pb2.KernelInventoryEntry:
    return _inventory_entry(expected_admin_up=False, **fields)


def _cross_node_inventory_down(**fields) -> node_agent_pb2.KernelInventoryEntry:
    return _inventory_entry(
        expected_admin_up=False,
        locality=node_agent_pb2.LOCALITY_CROSS_NODE,
        vni=4242,
        remote_node_ip="10.0.0.2",
        **fields,
    )


@pytest.mark.parametrize("peer_latency_ms", [0.0, 5.0, -5.0])
@pytest.mark.parametrize(
    ("make_entry", "local_ground"),
    [
        (_local_inventory_up, True),
        (_cross_node_inventory_up, False),
        (_local_inventory_down, True),
        (_cross_node_inventory_down, False),
    ],
    ids=["ground-local-up", "ground-cross-node-up", "ground-local-down", "ground-cross-node-down"],
)
def test_inventory_admits_a_peer_delay_only_on_a_local_entry(
    make_entry, local_ground, peer_latency_ms
) -> None:
    """KernelInventory carries ground entries only; expected-down entries follow the same rule."""
    _check_peer_delay(
        validate_kernel_inventory_request,
        _inventory(make_entry(peer_latency_ms=peer_latency_ms)),
        local_ground=local_ground,
        peer_latency_ms=peer_latency_ms,
    )


def test_a_link_up_entry_without_a_stage_is_refused():
    with pytest.raises(CommandContractError, match="states no stage"):
        validate_batch_link_up_request(
            _link_up(_isl_up(stage=node_agent_pb2.LINK_UP_STAGE_UNSPECIFIED)), fence=_FENCE
        )


# Whether an end hears the far end is stated for each end, always.


def test_a_link_up_or_a_proof_that_does_not_state_each_ends_carrier_is_refused() -> None:
    silent = _isl_up(carrier=node_agent_pb2.CARRIER_UNSPECIFIED)
    with pytest.raises(CommandContractError, match="leo-sat-0-0/isl0 states no carrier"):
        validate_batch_link_up_request(_link_up(silent), fence=_FENCE)
    half = _local_ground_up(peer_carrier=node_agent_pb2.CARRIER_UNSPECIFIED)
    with pytest.raises(CommandContractError, match="to every one of them"):
        validate_batch_link_up_request(_link_up(half), fence=_FENCE)
    foreign = _isl_up(peer_carrier=node_agent_pb2.CARRIER_ON)
    with pytest.raises(CommandContractError, match="belongs to LOCAL pass entries"):
        validate_batch_link_up_request(_link_up(foreign), fence=_FENCE)
    proof = _local_inventory_up()
    proof.ClearField("carrier")
    with pytest.raises(CommandContractError, match="earth-gs-a/term0 states no carrier"):
        validate_kernel_inventory_request(_inventory(proof), fence=_FENCE)


def _carrier_entry(**fields) -> node_agent_pb2.CarrierEntry:
    base = {
        "node_id": "earth-gs-a",
        "interface_name": "term0",
        "peer_node_id": "geo-tdrs-0",
        "peer_interface_name": "gnd0",
        "locality": node_agent_pb2.LOCALITY_LOCAL,
        "carrier": node_agent_pb2.CARRIER_OFF,
    }
    return node_agent_pb2.CarrierEntry(**{**base, **fields})


def _set_carrier(*entries) -> node_agent_pb2.SetCarrierRequest:
    return node_agent_pb2.SetCarrierRequest(envelope=_envelope("SetCarrier"), entries=list(entries))


def test_a_carrier_change_names_its_link_and_says_which_way() -> None:
    validate_set_carrier_request(_set_carrier(_carrier_entry()), fence=_FENCE)
    with pytest.raises(CommandContractError, match="states no carrier"):
        validate_set_carrier_request(
            _set_carrier(_carrier_entry(carrier=node_agent_pb2.CARRIER_UNSPECIFIED)), fence=_FENCE
        )
    with pytest.raises(CommandContractError, match="peer_node_id"):
        validate_set_carrier_request(_set_carrier(_carrier_entry(peer_node_id="")), fence=_FENCE)
    with pytest.raises(CommandContractError, match="requires vni > 0"):
        validate_set_carrier_request(
            _set_carrier(
                _carrier_entry(
                    locality=node_agent_pb2.LOCALITY_CROSS_NODE, remote_node_ip="10.0.0.2"
                )
            ),
            fence=_FENCE,
        )
