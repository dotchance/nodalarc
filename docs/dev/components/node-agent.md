# Node Agent - DaemonSet

**Location:** `services/node_agent/`
**Deployment:** DaemonSet (one per labeled K8s node)
**Entry point:** `services/node_agent/__main__.py`
**Privileges:** `hostPID: true`, `hostNetwork: true`, `privileged: true`

## Responsibility

The Node Agent is the only component that touches the Linux kernel's network stack. It receives fenced commands from the Scheduler over NATS request/reply and executes them using pyroute2. It must not report success unless the requested kernel state has been verified.

## Startup Sequence

1. Read topology wiring manifest from ConfigMap
2. Discover all session pod PIDs on this node
3. Wire base infrastructure for every pod:
   - Create host-mediated veth pairs for ISL interfaces
   - Create generated terminal interfaces such as `islX`, `gndX`, and `terr0`
   - Set sysctls (forwarding, rp_filter, MPLS input)
   - Remove default K8s route
4. Write each pod's typed wiring proof onto that pod (annotation
   `nodalarc.io/wiring-status`) with session ID, wiring generation,
   per-phase results, and dirty-kernel state. The same proof is then written
   as `status.json` into the pod's `wiring-status` emptyDir, through the
   host's kubelet pods directory (`KUBELET_PODS_DIR`). The pod's wiring gate
   reads that file. The Operator and the Scheduler read the annotation.
5. Subscribe to NATS for Scheduler requests

**Critical:** Step 5 must happen AFTER the current manifest is validated and the matching wiring status is ready. The Scheduler must not dispatch to a Node Agent that has not completed wiring for the same `session_id` and `wiring_generation`.

## Command Contract

Node Agent protobufs are NATS payloads only. There is no Node Agent gRPC service, hostPort, or `--port` control path.

Every command includes a `CommandEnvelope`:

- `operation_id`
- `session_id`
- `wiring_generation`
- `operation_kind`
- `writer_epoch`

The envelope and all required fields are validated before any kernel mutation. Stale sessions, stale generations, malformed frames, missing PIDs, missing peer identity, missing `HOST_IP`, and unspecified enum zero values fail closed. There is no compatibility shim for old unfenced commands.

The Node Agent watches the Scheduler writer Lease (`nodalarc-scheduler-writer`) and lists it before it serves any command; a Lease it cannot list within 60 s stops it from subscribing (`STARTUP_WRITER_LEASE_UNOBSERVED`). The lowest writer epoch it accepts is the Lease's transition count, or the highest epoch it accepted while the same Lease object exists, whichever is higher. A command with a lower epoch comes from a Scheduler that no longer holds the Lease, and it is refused with `NODE_AGENT_STALE_WRITER` before any kernel mutation. A restarted Node Agent reads the Lease again, so it refuses such a command from its first one.

## Namespace Operations

All kernel operations enter pod network namespaces via `setns()` syscall:

```python
# namespace_ops.py
def _in_namespace(pid: int, fn: Callable):
    """Enter namespace, execute fn, return to host."""
    ns_fd = open(f"/proc/{pid}/ns/net", "r")
    _HOST_NS_FD  # captured once at module load
    setns(ns_fd.fileno(), CLONE_NEWNET)
    try:
        result = fn()
    finally:
        setns(_HOST_NS_FD, CLONE_NEWNET)
    return result
```

**Never use `pyroute2.NetNS()`** - it forks a child process that inherits signal handlers and socket fds. Causes orphaned processes and unreliable restart behavior.

## Link Operations

### BatchLinkUp (LOCAL)

Every link is made the same way, whatever nodes it joins. The wiring pass
creates each terminal's pod interface and its host-side veth once, both admin
DOWN; a LinkUp joins two of them. The router in the pod turns its interface on
from its own configuration. The Node Agent never writes the admin state of a
pod's link interface, so an interface its user shut stays shut.

1. Join the two host-side veths with tc mirred redirects, one per direction
2. Shape each pod-side interface's egress: an HTB class at the terminal's
   transmit rate with a netem child carrying the link delay
3. Shape the host-side veth that feeds each pod-side interface at the
   terminal's receive rate (HTB class, no delay)
4. Set each end's carrier as the entry states it: the host-side veth admin UP
   gives its pod-side interface carrier. An end has none while the far router has
   its interface shut. Carrier comes last, so no packet crosses with the delay of
   an earlier link
5. For a long-delay link (a peer in the node's `long_delay_access_peers`):
   install a permanent neighbor entry for each listed peer address at the
   peer interface's MAC address, and prove both those entries and this end's
   own MAC address. Address resolution cannot complete across a light-minute
   delay. Every pod link interface carries the MAC address
   `runtime_naming.link_interface_mac(node, interface)` on whichever host
   wires it, so each end derives the other's; the Operator refuses a session
   in which two link interfaces would share one.

Each end of a link is shaped from its own terminal. A terminal that transmits
at 2 Mbit/s and receives at 100 Mbit/s keeps those two rates regardless of the
terminal at the other end. The `rates` field of each `InterfaceUp` entry
carries them; a LOCAL entry wires both ends and also carries
`peer_rates`. The queue in front of a long-delay end delays what its peer sends, so
every long-delay `InterfaceUp`, `LatencyEntry` and `KernelInventoryEntry` also
carries the peer terminal's `peer_rates`, and the queue's packet limit follows
the peer's transmit rate times the received delay. HTB carries 64-bit byte
rates, so terminals above 34 Gbit/s are shaped at their declared rate.

### Where The Packets Of A Long Link Wait

A packet that left the sender belongs to neither router. On a long-delay link it
waits in a device pair of NodalArc's own, in the server's namespace, in front of
the terminal it travels to (`ground_bridge.create_medium`). The wiring pass makes
one pair for each terminal that can carry a long-delay link, and the pair stays
up.

```
sending pod isl0 -> its host port -> [tunnel to the other server] -> inlet
inlet (netem: the light time) -> outlet -> receiving host port -> receiving pod isl0
```

Each redirect between two devices is a tc mirred redirect. The receiving terminal's
server always holds the pair, so the path is the same whether or not the two
pods share a server. A router that shuts its interface touches no packet on its
way. A packet that arrives while the receiving interface is shut is lost there.
The inlet also carries the name of the contact its queue belongs to, as its
interface alias.

A link below the long-delay bound has no such pair. Its delay is a queue on the
sending pod interface, and the packets in it are lost when that interface is
shut.

### Devices In The Server Namespace

Every link device the Node Agent creates in the server namespace (each
host-side veth end and each link's VXLAN device) has IPv6 switched off
(`net.ipv6.conf.<device>.disable_ipv6 = 1`) before it comes up, and the
host-side proofs check it. These devices carry emulated frames only, moved
between them by tc redirects below the server's IP stack. With IPv6 on, the
server's own IPv6 stack sends MLD reports and neighbor solicitations out of
them into the emulated link, frames no emulated node sent. The pod-side
interfaces keep IPv6, and a VXLAN tunnel's outer packets leave from the
server's own address, so a cross-server link works over an IPv4 or an IPv6
server network. The emulated LAN namespace keeps IPv6 off on its bridges and
ports for the same reason.

### BatchLinkUp (CROSS_NODE)

Each server makes its own end: attach a VXLAN interface to the terminal's
already-wired host-side veth with tc mirred, shape the terminal (transmit on
the pod interface, receive on its host-side veth), set the carrier the entry
states, and verify VXLAN, mirred, and qdisc state before ACK.

### BatchLinkDown

1. Bring each host-side veth admin DOWN -> carrier drops on the pod side
2. Remove the tc mirred redirects
3. For a link between two servers: remove the VXLAN interface

The pod interfaces and the host-side veths stay; the next LinkUp uses them.

### SetCarrier

One end of an open link starts or stops hearing the far end: its host-side veth
goes admin UP or DOWN, and nothing else changes. The link has to be there. An
entry whose link has gone, or whose long-delay end carries another contact,
changes nothing and fails its proof. Carrier with no link would tell the router
that it hears somebody.

### SetLatency

Update the netem delay beneath an existing shaper; the rate class is
unchanged. Each entry carries the interface's transmit rate, because the netem
queue limit follows rate and delay. For a delay under 274.9 s the iproute2
equivalent is:
```
tc qdisc change dev isl0 parent 1:1 handle 10: netem delay {latency}s limit {packets}
```

The Node Agent writes every delay in nanoseconds in netem's 64-bit attribute
`TCA_NETEM_LATENCY64`, and its proof reads that attribute back and compares it
with the commanded nanoseconds exactly. The 32-bit delay field of netem's
options counts scheduler ticks and stops at 274.9 s; above that it reports its
largest value. iproute2 6.1's `tc` refuses a delay of 275 s or more and prints
275 s for every longer delay, so a long delay is read with pyroute2 through the
Node Agent's netem plugin (`services/node_agent/netem_plugin.py`).

Netem holds every packet for the link delay, so its limit is the packets the
link carries in flight at the transmit rate, counted at 1500 bytes, plus a
1000-packet buffer. Traffic beyond that is dropped, as it would be on a real
link.

The response contains one `LatencyResult` per requested entry. Aggregate
success is true only when every entry succeeded and was verified.

## Interface Watch

The router in a pod owns the admin state of its link interfaces. The Node Agent
has to know when a router turns one off or on, because an interface that is
shut stops sending into the medium. One netlink socket in the server's namespace
hears the link events of every pod on the server
(`services/node_agent/interface_watch.py`). Each change goes out as one retained
record that lists the admin state of all the node's link interfaces
(`NodeLinkInterfaces`, on `nodalarc.links.{session_id}.interfaces.{node_id}`). The
records keep the order of the changes, and an interface that goes off and on
is reported both times.

The kernel drops an interface's permanent neighbor entries when it is shut. The
watch makes the entries of a long-delay link again when the router turns the
interface on.

If the watch fails, the Node Agent exits. The next one reads every interface and
publishes every node's record again.

## Proof And Dirty Kernel

Batch operations are not advertised as atomic Linux transactions. The honest contract is:

1. validate the whole request before mutation
2. execute entries in deterministic order
3. return one result per requested entry
4. set aggregate success only when every entry succeeded
5. set `dirty_kernel=true` when cleanup, rollback, or proof fails

MVP proof verifies the postcondition that would make an ACK false if absent:
pod interface existence, host state, VXLAN identity, mirred redirects, netem
delay, the HTB transmit rate on the pod interface, the HTB receive rate on its
host-side veth, and cleanup after LinkDown. `SetLatency` runs through the
operation plan executor and fails if qdisc proof does not match the requested
delay.

## Ground Station Bridge

Ground stations use a host-side bridge with tc mirred redirect. During a handoff:

1. Bring the old satellite's and the station's host-side veths DOWN (carrier
   drops on both terminal interfaces)
2. Remove the mirred rules between them
3. Add mirred rules between the new satellite's host-side veth and the
   station's
4. Bring both UP (carrier arrives on both terminal interfaces)

FRR detects carrier loss immediately (no hold timer), tears adjacency, forms new one.

## Substrate Monitoring

The `substrate_monitor` measures physical latency for the manifest-required
Kubernetes-node pairs owned by this Node Agent:

- Required pairs come from `required_substrate_pairs` in the typed wiring
  manifest.
- `HOST_IP` must match the manifest source IP before measurement starts.
- RTT is measured with 50 ICMP echoes in one second on the K8s management
  network. The kernel stamps each reply when it arrives, so the measurement does
  not depend on how busy the Node Agent is.
- The Scheduler subtracts the round trip of the fastest echo. Every packet takes
  at least that long, so none arrives before its light time.
- Results are written to `nodalarc-substrate-status-<source-node>` ConfigMaps.
- The status document is scoped by `session_id` and `wiring_generation` and
  includes sample counts, min/median/max RTT, status, and `stale_after`.
- Failed measurements are written as evidence and then fail startup or refresh.

Exact VXLAN peer refs remain as lifecycle diagnostics only. They do not trigger
measurement, publish dispatch inputs, or act as substrate truth.

## Ops Evidence

The Node Agent publishes structured OpsEvents for startup dependency failures,
manifest validation failures, command rejections, command failures, proof
failures, and dirty-kernel state. Failures that happen before NATS is available
are written to `/var/lib/nodalarc/node-agent/ops-events.jsonl` and drained after
the first NATS connection.

## Statelessness

The Node Agent is stateless across restarts. On startup, it diffs desired state (from wiring manifest) against actual kernel state:

- No kernel state -> wire from scratch (Case A)
- Kernel matches desired -> no-op (Case B)
- Kernel mismatched -> cleanup then wire from scratch (Case C)

## Key Files

| File | Content |
|------|---------|
| `__main__.py` | Entry point, NATS subscription, startup gate |
| `handlers.py` | BatchLinkUp/Down/SetCarrier/SetLatency/KernelInventory request handlers |
| `command_contract.py` | Envelope, enum, identity, and required-field validation |
| `manifest_contract.py` / `wiring_status.py` | Typed wiring manifest and readiness status |
| `operation_plan.py` / `operation_executor.py` | Deterministic planned execution and rollback evidence |
| `kernel_verifier.py` | MVP kernel proof helpers, including read-only KernelInventory proof |
| `namespace_ops.py` | `setns()`-based namespace entry, `_HOST_NS_FD` |
| `vxlan.py` | VXLAN tunnel creation/destruction |
| `wiring.py` | Initial pod interface wiring from manifest |
| `substrate_monitor.py` | Manifest-required inter-node substrate measurement |
