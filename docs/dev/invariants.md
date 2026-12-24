# Architectural Invariants

These are not style preferences.

Each rule here exists because breaking it produced a failure mode that was
expensive to find and easy to reintroduce. If you change code in the Scheduler,
OME, Node Agent, NATS layer, or forwarding plane, read this first. The system
only stays understandable while these boundaries hold.

If a proposed change needs to violate one of these rules, the change is not
ready. Fix the design before touching the code.

## Base Emulation Truth Boundary

NodalArc's base layer builds and proves the emulated world. Its authority is:

- nodes exist
- terminals exist
- bodies, frames, and orbits are correct
- links are physically possible or impossible
- latency, bandwidth, and loss are applied truthfully
- kernel state matches OME/Scheduler authority
- actuation failures are surfaced honestly

That layer is vendor-neutral and routing-stack-neutral. Do not encode Cisco,
FRR, Juniper, SONiC, DTN, DSN, or any other router/protocol implementation as
base session truth.

Generated router configuration is a derived artifact. It may be necessary to
boot an emulated node and let a selected routing stack run, but it must consume
resolved NodalArc facts, not define them. A routing template, captured config
bundle, or per-node router override must never change whether a node exists,
whether a link is physically possible, what latency should be applied, or
whether kernel state is clean.

Session YAML declares the emulated world and the intended interactions between
building blocks. It may reference higher-layer routing configuration artifacts
once that product surface exists. It must not become a raw router configuration
file and must not inline vendor CLI as the source of truth for the emulated
world.

Routing protocol success or failure is an observation above the base layer. If
IS-IS, OSPF, BGP, MPLS, static routing, DTN, or a vendor NOS fails to converge
under truthful link state, latency, bandwidth, and loss, that is a valid
experiment result. Do not hide it with retries, silent local repair, fabricated
routes, or topology shortcuts that a real system would not have.

## Session Type Boundary

Routing-daemon sessions and NodalPath sessions share the OME, Scheduler, and Node Agent wiring. They share nothing in the forwarding plane.

**Routing-daemon sessions (FRR today, future supported NOS/router containers):**
- Each emulated node's assigned routing or NOS stack owns that node's Layer 3
  forwarding state through its normal control-plane mechanisms. Today that is
  usually FRR. Future sessions may mix FRR, Cisco, Juniper, Arista, SONiC,
  custom protocol containers, or other supported stacks in the same emulated
  world.
- Scheduler dispatches BatchLinkUp/Down to Node Agent via NATS request/reply
- Node Agent manipulates kernel interfaces via pyroute2
- Scheduler and Node Agent do not use router-management protocols to make
  topology true. No Node Agent gRPC, NETCONF, RESTCONF, eAPI, vtysh, or
  `GetTopology` path is allowed for base-layer link actuation.
- `scheduler.agent_pool.AgentPool` is allowed: it is the NATS request/reply
  client pool for Node Agents, not a forwarding-plane agent inventory.
- Higher-layer router configuration tooling may use each vendor's normal
  management API to configure that node's assigned router/NOS stack. That is
  not part of the Scheduler/Node Agent actuation path and must not redefine
  NodalArc substrate truth.
- If a routing-daemon code path makes OME visibility, link actuation, or kernel
  truth depend on a vendor routing API, it is wrong. Remove it.

**NodalPath sessions:**
- nodalpath-fwd sidecar owns forwarding state via pyroute2 into policy table 100
- Any co-located routing daemon is observability/support only unless explicitly
  part of the NodalPath sidecar contract. In the current implementation, FRR is
  observability only (zebra + staticd).
- gRPC pushes ForwardingTableUpdates to sidecars
- gRPC exists here and only here

Before writing any Scheduler, Node Agent, or forwarding-plane code: determine which session type it applies to. If the answer is both, the code must not assume either.

## Interface Names are Static

The resolver names the interface of every terminal of every node. The Scheduler reads those names from the resolved session at start (`terminal_interface_names`). They are static for the entire session lifetime. They must never be filtered, modified, or rebuilt from runtime queries.

The OME governs which links are visible, and it names the terminal each link uses at each end. The Scheduler dispatches based on OME events only. Read-only kernel verification (`KernelInventory`) may prove whether Scheduler state still matches Node Agent kernel state; it must never rebuild or mutate the interface names.

## Single Dispatch Path

`_reconcile_links(...)` in the Scheduler is the **only automatic** method that dispatches
link state changes to the Node Agent. There is no other automatic mechanism for creating
or destroying links.

In production, only the dispatch worker calls `_reconcile_links`.

Decision callbacks and control-plane callbacks do not talk to Node Agents. They
mutate their owned state, build a `DispatchIntent`, and put it on the dispatch
queue. The worker drains that queue, reconciles latest effective desired state
against actual state, and then calls `_reconcile_links`.

This invariant keeps the actuator honest. `_actual_links`, capacity counters,
Node Agent I/O, and LinkUp/LinkDown publication for normal schedule progression all stay behind one door. The one deliberate exception is explicit operator repair: it is operator-initiated, tagged with an intervention id, serialized by the same actuation lock, and must reconcile the links one node chooses to current OME authority rather than retry stale work.

The Scheduler keeps an actuation state for each node that chooses links. A node chooses a link when it is one of the link's two nodes and states scheduling. When neither node states scheduling, both nodes choose the link. A link the Node Agent could not prove is held at the nodes that choose it, and dispatch goes on for every other node.

A starting Scheduler holds the writer Lease and then, before it sends any command, takes over the record of the Scheduler that last commanded the same session and wiring generation. That record is the retained `ActualLinkSnapshot` at the highest writer epoch. Its links become the new Scheduler's `_actual_links`, and each node that chooses links keeps the actuation state the predecessor retained for it. Such a node with no retained state is unproven and starts in kernel_dirty. The record names the pod sandbox of every node, and the Node Agent pass that wired it, as the predecessor's wiring gate proved them, and the new Scheduler takes over only what sits in wired sandboxes its own wiring gate still proves. One pass wires every pod of its server, so a pod that kept its sandbox loses its links as well. A pod replaced under the same wiring generation (a `make upgrade` that rolls the session images replaces every one) is wired anew by its Node Agent, so no link on it is taken over, and a node that chooses links starts clean on the new wiring proof. When only one end of a link was replaced, the other end still holds its half: the half becomes the stale footprint of each node that chooses the link, and that node starts in kernel_dirty. Long-delay contacts are not taken from the record: the long-delay adoption surveys them in the kernel. The first reconcile then takes down the links OME no longer wants and retimes every link it took over.

One wiring generation is one wiring of the whole session. The Operator compares the server the manifest names for each pod with the server the pod runs on, and publishes a new manifest when they differ. When a server was wired again on its own (one of its pods was replaced or lost its network namespace), the servers at the far ends still hold their halves of its links, so the Operator publishes a new generation and every server wires again. The Operator binds the Scheduler to the wiring the pods prove, replaces the Scheduler when that wiring changes, and does not report the session Ready before the new one is.

## Node Agent Truth Contract

Node Agent commands are fenced by `session_id`, `wiring_generation` and the
Scheduler's `writer_epoch`. Malformed frames, stale generations, missing PIDs,
missing `HOST_IP`, missing peer identity, and protobuf enum zero values fail
before mutation.

One Scheduler commands a session's kernel state at a time. A Scheduler holds
the `nodalarc-scheduler-writer` Lease before it sends any command, and every
command carries the Lease's transition count as its writer epoch. Each Node
Agent watches the Lease and lists it before it serves any command. It refuses a
command whose epoch is below the Lease's transition count as it last observed
it, or below the highest epoch it accepted while the same Lease object exists
(`NODE_AGENT_STALE_WRITER`). The refusal takes effect once the Node Agent's
watch delivers the Lease change, and it survives a Node Agent restart. A
Scheduler that gets that refusal, or finds the Lease naming another holder,
stops commanding for good. A Scheduler that cannot renew the Lease within the
renew deadline stops commanding and exits, and its restart takes the Lease at
a higher epoch.

Node Agent success means the MVP kernel proof passed. Batch replies name every
requested interface, SetLatency replies name every requested entry, and
successful entries have `verified=true`. `KernelInventory` is a read-only proof command used only for actuation verification and recovery; it may prove state clean or dirty, but it must never mutate kernel state and must never create `_actual_links` entries. A cleanup/proof/rollback failure sets `dirty_kernel=true`; the Scheduler must stop dispatch for that generation instead of treating aggregate counts as truth.

Wiring readiness is typed. The Scheduler gate checks manifest session,
manifest generation, expected nodes, required phase status, and dirty-kernel
state. Node-set equality alone is never readiness.

## NATS Subject Centralization

All NATS subjects are defined in `lib/nodalarc/nats_channels.py`. No literal subject strings anywhere else. This ensures:
- You can grep for any subject and find every publisher/subscriber
- Renaming a subject is one edit, not a hunt through 6 services
- Typos in subject strings are caught at import time, not at runtime

## OME Threading Model

The OME uses a producer-consumer threading model:

- **Pacing thread** - synchronous `time.sleep()`, produces events to `queue.Queue`
- **Publisher thread** - asyncio in a separate thread, consumes queue, publishes to NATS

The pacing thread must never be converted to async. `asyncio.sleep()` does not provide wall-clock precision - it yields to the event loop and resumes when "convenient." For orbital mechanics, timing jitter causes visible satellite motion artifacts.

`time.sleep()` is precise to 1ms on Linux. This is why the pacing thread is synchronous.

## No Fork in Namespace Operations

Never use `pyroute2.NetNS()`. It forks a child process that:
- Inherits signal handlers (SIGTERM handler runs in the child)
- Inherits socket file descriptors and NATS connections
- Creates orphaned processes that prevent clean restart

Use `_in_namespace(pid, fn)` from `namespace_ops.py` - a single `setns()` syscall. Enter the namespace, perform the operation, return. No fork, no child process, no fd leakage.

## Node Agent Startup Gate

The Node Agent's NATS server must not subscribe to requests until the wiring thread has fully populated `pid_map`. If it subscribes early, the Scheduler dispatches link operations to a Node Agent that doesn't know where pods are.

Share the pid_map from wiring - never rediscover PIDs during request handling. Missing node_id = return error immediately.

## Stream Creation Ownership

The OME init container creates all NATS JetStream streams before any other pod starts. Application code never creates streams at runtime. This ensures:
- Stream configuration is consistent (retention, limits, subjects)
- No race between stream creation and first publish
- Downstream consumers can assume streams exist

## LinkStateSnapshot Replace-Not-Merge

`LinkStateSnapshot` on `NODALARC_LINKS` uses `MaxMsgsPerSubject=1`. Only the latest snapshot is retained. The Scheduler reconciles against this complete snapshot - if the OME says a link exists, the Scheduler activates it. If the OME doesn't mention a link, the Scheduler deactivates it.

There is no delta/merge logic. The snapshot IS the desired state. This eliminates accumulation bugs at orbital window boundaries.

## Snapshot Sequence Monotonicity

`snapshot_seq` is monotonically increasing and never resets. The Scheduler uses it to detect stale/out-of-order snapshots. If `seq <= current`, discard. This holds across seeks, epoch transitions, and OME restarts.

## Master Sim Time on the Wire

All wire-format `sim_time` fields carry **master sim_time** - the OME's pacing clock - never entity-local time. This holds for `VisibilityEvent`, `GroundLinkDecisionSnapshot`, `LinkStateSnapshot`, `ClockTick`, every NATS payload, every SQLite persistence record.

Per-entity local time is a **computed view**. A future `entity_local_time(master_time, clock_config)` helper will derive a node's proper time from master sim_time plus its `NodeClockConfig` (per-individual-entity clock skew from oscillator drift, relativistic proper-time delta across bodies, ground-ranging sync events). Each entity carries its own clock characteristics; the delta is a function of master_time + per-entity config, never a stored accumulator.

Consumers that need entity-local time call the helper. The wire never carries it as the primary timestamp.

Today master sim_time equals entity-local for every node. That equivalence is a current implementation accident, not a property to lean on:

- Where new code touches time, name the parameter `master_sim_time` (or `master_sim_time_unix`), not bare `sim_time`. A future rename is then mechanical.
- The propagator's time input is "the time this entity's physics integrates against," not "the global sim time."
- Seek operates on master clock only. Per-entity time is computed, not stored - no per-entity state to reset on seek, in either direction.
- Per-entity drift must be deterministic from `(master_time, entity_clock_config)`. No tick-accumulator state on entity records. Arbitrary forward/reverse seek depends on this.
- No per-entity `epoch_id`. Master epoch is the only epoch.

This invariant exists so a future per-entity clock model is a localized addition - a new helper, a new model - not a wire-format archaeology project across every consumer.

## Link Carrier Model

The carrier of every link interface (`islX`, `gndX`, `termX`) is driven by host-side veth state:

- LinkUp: bring host-side veths UP -> carrier arrives on the pod interface -> FRR forms adjacency
- LinkDown: bring host-side veths DOWN -> carrier drops on the pod interface -> FRR tears adjacency immediately
- SetCarrier: one end's host-side veth changes while the link stays, when that end starts or stops hearing the far end

A link is two signals. An end has carrier while it hears the far end, and it hears now what the far end sent one light time ago. The two ends of a long-delay link therefore change at different times. What happens at one end (its router shuts the interface, or it moves out of sight) is noticed at the far end one light time later, and packets already on their way arrive.

FRR detects carrier loss without waiting for hold timers. This is the fastest convergence path.

The admin state of a pod's link interface belongs to the router in the pod: its configuration and its user's commands set it. The Node Agent creates the interface admin DOWN and never writes its admin state afterwards. An interface its user shut stays shut through every pass and every rewire. A shut interface is not a failure, and no proof reads the pod side's admin state.

## rp_filter on Every Session Pod

`rp_filter=0` is set on every session pod during wiring. The Operator writes `net.ipv4.conf.all.rp_filter=0` and `net.ipv4.conf.default.rp_filter=0` into each node's `sysctls` in the wiring manifest. The Node Agent writes them into the pod's network namespace before it creates any ISL or ground interface. The pod spec carries no sysctls. Without it, IS-IS/OSPF multicast hellos fail reverse-path filtering silently - routing appears broken with no errors in any log.

## No Eliminated Patterns

The following were removed after causing bugs. Do not reintroduce:

- `FullStateSnapshot` - replaced by `LinkStateSnapshot`
- `_pending_vis` - visibility event buffering caused ordering bugs
- `_ome_catchup()` - catch-up logic was unreliable across epoch boundaries
- `_dedup_threshold` - replaced by `snapshot_seq` monotonic ordering
- 15-second watchdog - replaced by queue timeout + SystemExit
- ZMQ (anything) - fully removed, NATS-only
- `_dispatch_ups` / `_dispatch_downs` - replaced by `_reconcile_links`
