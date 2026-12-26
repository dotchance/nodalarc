# Scheduler - Topology Dispatcher

**Location:** `services/scheduler/`
**Deployment:** Kubernetes Deployment (1 replica)
**Entry point:** `services/scheduler/__main__.py`

## Responsibility

The Scheduler bridges the OME's orbital model and the kernel's network interfaces. It translates visibility changes into concrete kernel operations that the Node Agent executes.

At startup, the Scheduler loads the same persisted root session and referenced
ordinary YAML files selected by the active `ConstellationSpec`. Readiness
remains false until the shared loader verifies the files and current deployment
identity. This changes configuration delivery only; desired-topology
reconciliation, Node Agent actuation, and NATS contracts are unchanged.

## Architecture

Three roles on a single asyncio event loop:

1. **Decision Engine** - NATS JetStream callbacks maintain `_desired_links` (Scheduler's unoverridden desired topology derived from OME state and Scheduler safety policy). Produces `DispatchIntent` objects onto the queue.
2. **Control Plane** - scenario command callback (core NATS request/reply) maintains override state (`_override_pairs`, `_override_nodes`). Produces `DispatchIntent` objects onto the queue.
3. **Actuator** - dispatch worker reconciles `_actual_links` toward queued effective desired state. Sole automatic writer of `_actual_links`, sole automatic caller of Node Agent I/O, sole automatic publisher of LinkUp/LinkDown. Explicit operator repair is the only other Node Agent I/O path and is serialized by the same actuation lock.

Communication: decision engine / control plane -> dispatch queue -> actuator.

## Core Data Structures

```python
_desired_links: dict[tuple[str, str], ActiveLinkInfo]  # OME-derived, never filtered by overrides
_actual_links: dict[tuple[str, str], ActiveLinkInfo]   # Node Agent confirmed state
_override_pairs: dict[tuple[str, str], str]            # pair -> reason
_override_nodes: dict[str, str]                        # node_id -> reason
```

## DispatchIntent

Typed queue payload carrying effective desired state (raw desired minus overrides):

```python
@dataclass(frozen=True, slots=True)
class DispatchIntent:
    desired: dict[tuple[str, str], ActiveLinkInfo]
    down_reasons: dict[tuple[str, str], str]
    forced_bbm_pairs: frozenset[tuple[str, str]]
    sim_time: datetime
    source: Literal["ome_event", "snapshot", "scenario", "resume"]
    rebaseline_counts: bool = False
```

`_build_dispatch_intent()` composes raw desired + overrides into an intent. Override-caused removals get reason attribution and forced BBM classification at enqueue time. The actuator never reads override state directly.

## Reconcile Pattern

`_reconcile_links(desired, nc, sim_time, down_reasons, forced_bbm_pairs)` is the **only automatic** method that dispatches to the Node Agent.

```
VisibilityEvents  --> _apply_events_to_desired() --> _build_dispatch_intent() --> queue --> worker --> _reconcile_links()
LinkStateSnapshot --> _build_desired_from_snapshot() --> _build_dispatch_intent() --> queue --> worker --> _reconcile_links()
ScenarioCommand   --> _on_scenario_command() mutates overrides --> _build_dispatch_intent() --> queue --> worker --> _reconcile_links()
```

All schedule-progression paths converge at the dispatch worker, which calls `_reconcile_links`. This function:
1. Computes links to remove: `actual - desired`
2. Computes links to add: `desired - actual`
3. Dispatches fenced `BatchLinkDown` for removals (with `down_reasons`)
4. Dispatches fenced `BatchLinkUp` for additions
5. Updates `_actual_links` and capacity counters only after exact verified ACKs

If the Node Agent reports `dirty_kernel`, a stale generation, or an
unverified success, dispatch fails loudly. The worker records the block reason
and stops processing the affected generation instead of manufacturing active
state. Read-only `KernelInventory` may be issued by the Scheduler to prove
ground actuation state during audit/recovery; it never writes `_actual_links`.
Explicit operator repair uses Node Agent I/O only under operator intent and the
actuation lock, and reconciles to current OME authority.

## Queue Drain

The dispatch worker drains to the latest intent before processing. Special handling:
- `rebaseline_counts`: OR'd across drained intents (side effect must not be lost)
- `forced_bbm_pairs`: latest intent's set only (override state is most recent)

## Locality Determination

For each link pair, the Scheduler determines whether both endpoints are on the same K8s node (LOCAL) or different nodes (CROSS_NODE). This is set per-interface, not per-batch, because a single batch to one Node Agent may contain both types.

- **LOCAL:** host-mediated veth pair with tc mirred redirect
- **CROSS_NODE:** VXLAN tunnel between nodes

## Latency Updates

Live dispatch latency is OME-authoritative. The OME includes `range_km` and two
one-way latencies on `VisibilityEvent` and active `LinkStateSnapshot` links:
`latency_a_to_b_ms`, the light time of a signal `node_a` sends to `node_b` at the
stated sim time, and `latency_b_to_a_ms`, the signal `node_b` sends to `node_a`.
The two differ because both ends move while a signal travels. `range_km` is the
distance between the two ends at that sim time.

The Scheduler preserves those values in `ActiveLinkInfo`, refuses to dispatch
when they are missing, and sends `SetLatency` when an authoritative snapshot or
visibility event changes the desired latency of either direction for an
already-active link.

Each end's netem delay is on its egress interface, so it carries the direction
that end transmits. Substrate compensation subtracts the measured one-way share
of the substrate round trip from each direction. `substrate_rtt_ms` is the
fastest echo between the two servers:

```
substrate_one_way_ms = substrate_rtt_ms / 2
netem_a_to_b_ms = latency_a_to_b_ms - substrate_one_way_ms   (node_a's egress)
netem_b_to_a_ms = latency_b_to_a_ms - substrate_one_way_ms   (node_b's egress)
```

A negative result means the substrate is slower than the emulated link. The
Scheduler does not clamp it: the link is unrepresentable and dispatch stops for
it. A ground station and satellite on the same server share one Node Agent
message, which carries the station's delay in `latency_ms` and the satellite's
in `peer_latency_ms`.

Substrate latency is measured by Node Agents from manifest-required
Kubernetes-node pairs and written to generation-scoped
`nodalarc-substrate-status-<node>` ConfigMaps. The Scheduler validates every
required directional measurement before dispatch and reloads status while
running. Missing, stale, failed, or generation-mismatched cross-node substrate
RTT is unrepresentable and blocks dispatch.
`SessionEphemeris` is consumed for epoch synchronization and edge propagation
contracts; it is not the live Scheduler's latency authority.

## What Each End Hears

A link is two signals, one each way. An end has carrier while it hears the far
end, and what it hears now left the far end one light time ago
(`services/scheduler/hearing.py`). The far end sends while two things hold:

- its router has the interface on, which the Node Agents report
  (`nodalarc.links.{session_id}.interfaces.{node_id}`);
- the link carries that direction, which OME says for each direction of a
  long-delay link.

The Scheduler keeps the time of every change of both, reads them one light time
back, and sends `SetCarrier` to an end when the answer changes. It sets a wake-up
for the next change that is still on its way. So when a router on the Moon link
shuts its interface, its own side is down at once and the far side loses carrier
1.3 s later. A link below the long-delay bound changes at both ends together.

A far interface that no Node Agent has reported is unknown. An end that has
carrier keeps it then, so a restarted Scheduler takes nothing from a working
link. The retained link record holds each end's carrier.

## Scenario Override

Scenario commands are received via core NATS request/reply on a session-scoped subject. Override types:
- **Pair override** (`_override_pairs`): suppresses a specific link
- **Node override** (`_override_nodes`): suppresses all links involving a node

Override-caused removals are forced BBM (escalated to GS-segment level for ground links). Unknown pairs/nodes are accepted as future suppressions.

## Communication with Node Agent

NATS request/reply (not JetStream). Each node has subject `nodalarc.agent.{hostname}`. Messages are protobuf-encoded (`lib/nodalarc/proto/node_agent.proto`).

Every request carries `CommandEnvelope(operation_id, session_id,
wiring_generation, operation_kind, writer_epoch)`. Scheduler builds the session
and generation from the validated wiring manifest identity read at startup.
Node Agent responses must name every requested interface or latency entry, must
have `verified=true` for successes, and must not report `dirty_kernel`.

The writer epoch comes from the session writer Lease (`nodalarc-scheduler-writer`,
coordination.k8s.io). After its startup gates the Scheduler takes the Lease and
uses the Lease's transition count as its epoch. It then renews the Lease every
5 s. The Lease is taken at once when it is free, expired, or held by a
Scheduler of another session. A second Scheduler of the same session waits as
a standby until the holder releases the Lease or stops renewing it for 15 s; a
standby reports not ready. A Scheduler stops commanding for good when a Node
Agent refuses its epoch or when the Lease names another holder. A Scheduler
that could not renew for 10 s stops commanding and exits non-zero; the kubelet
restarts it, and the new process takes the Lease at a higher epoch. Every
Lease write is a compare-and-swap; a write that loses it reads the Lease again.
A Scheduler releases the Lease when it stops, so a successor starts without
waiting.

Request types:
- `BatchLinkUp` - activate a set of links
- `BatchLinkDown` - deactivate a set of links
- `SetLatency` - update tc netem on active links
- `SetCarrier` - an end of an open link starts or stops hearing the far end

Timeout: 60 seconds (accommodates cold-start VXLAN batch).

## Wiring Gate

Startup reads the Operator-generated wiring manifest, validates the
`session_id` and `wiring_generation`, then waits for typed Node Agent wiring
status. A matching node set is not enough: every expected node must be `ready`,
must match the same session/generation, must report all required phases ready,
and must not be dirty.

## What It Subscribes To

| Subject | Type | Purpose |
|---------|------|---------|
| `nodalarc.ome.{session_id}.>` | JetStream | OME visibility + clock events |
| `nodalarc.links.{session_id}.state` | JetStream | Complete link state snapshot |
| `nodalarc.links.{session_id}.interfaces.>` | JetStream | The admin state of every router's link interfaces |
| `nodalarc.session.{session_id}.ephemeris` | JetStream | Orbital elements |
| `nodalarc.scheduler.{session_id}.scenario` | Core NATS | Scenario injection commands |

## What It Publishes

| Subject | Stream | Content |
|---------|--------|---------|
| `nodalarc.links.{session_id}.up` | NODALARC_LINKS | LinkUp confirmation |
| `nodalarc.links.{session_id}.down` | NODALARC_LINKS | LinkDown confirmation |
| `nodalarc.links.{session_id}.latency` | NODALARC_LINKS | LatencyUpdate |
| `nodalarc.links.{session_id}.actual.{scheduler_instance_id}` | NODALARC_LINKS | ActualLinkSnapshot: Scheduler-verified kernel-active pairs with each end's carrier, plus pending actuation clocks |

## Key Files

| File | Content |
|------|---------|
| `dispatcher.py` | `Dispatcher`, `DispatchIntent`, `_reconcile_links`, `_build_dispatch_intent`, `_on_scenario_command`, `ActualLinkSnapshot` publication |
| `__main__.py` | Entry point, session config loading, wiring gate, K8s setup |
| `scenario_handler.py` | `parse_scenario_command` - pure command parsing |
| `pod_locator.py` | `PodLocationMap` - node ID to K3s node + NATS subject |
| `agent_pool.py` | `AgentPool` - NATS client pool for Node Agents |
| `node_agent_client.py` | `NodeAgentClient` - NATS request/reply to one agent |
