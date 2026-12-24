# Testing

## Unit Tests

```bash
make test
```

This runs the Python unit suite and the frontend suite. Both must pass before any commit.

A unit test checks one unit of NodalArc on its own and needs no cluster. The tests are grouped by
concept under `tests/unit`:

| Directory | What it covers |
|-----------|----------------|
| `sky` | Orbits, visibility, link scheduling, latency |
| `sessions` | Session grammar, catalog, resolver |
| `authoring` | Session Builder services |
| `routing` | Router configuration and workload composition |
| `runtime` | Operator, Scheduler and Node Agent logic |
| `observation` | VS-API views, explanations, history, logging |
| `platform` | Make targets, lifecycle scripts, project metadata |
| `tools` | Report, compare and scenario tools |

A unit test gives a unit real inputs and checks what it computes or decides. It does not stand in
for the kernel, Kubernetes, NATS or another service. What NodalArc does with those is tested on a
cluster, where a wrong call fails. A unit test that needs a stand-in is the exception: its docstring
says why the cluster cannot reach the behavior, and the test asserts an outcome, never the calls the
stand-in received.

### Running specific tests

```bash
# One directory
uv run pytest tests/unit/sky -q

# One file
uv run pytest tests/unit/sessions/test_resolve_session.py -v

# Tests matching a pattern
uv run pytest tests/unit -k "handover" -v
```

### Do not use `-x`

Never run pytest with `-x` (stop at first failure). It produces a misleadingly low test count and hides whether other tests also fail. Run the full suite and address all failures.

## Frontend Tests

```bash
cd frontend
npm test
```

The frontend test suite covers React components and rendering logic. It must pass before any commit touching frontend code.

### Contracts the page is held to

Two kinds of generated file tie the frontend to the backend's wire models:

- `make generate-contracts` writes the page's wire types, `frontend/src/generated/vsApi.ts` and
  `frontend/src/builder/generated/builderApi.ts`, from the backend Pydantic models. The page
  imports them, so `npx tsc --noEmit` refuses a page that reads a field the backend does not send
  or compares a wire field with a value the backend does not declare. `make check-contracts`
  fails when they are stale.
- `scripts/gen_builder_shipped_drafts.py` writes `frontend/src/builder/__tests__/fixtures/shipped/`:
  for each shipped session, the parts of the compile result the Builder receives when it opens
  and compiles the session: the canonical session document and the world the backend resolves
  for it. `shippedSessionAnatomy.test.tsx` renders the Builder's anatomy guide from that compile
  result and checks each row against the world.
  `tests/unit/authoring/test_builder_shipped_drafts_fixture.py` fails when these files are stale;
  rerun the script.

`scripts/gen_grammar_remarks.py` writes the remarks in `docs/ops/configuration-grammar.md` from the
descriptions of the grammar models. `tests/unit/authoring/test_grammar_remarks.py` fails when the
two differ, or when the reference leaves out a field; rerun the script.

## Integration Tests

```bash
make test-integration
```

Every integration test runs against a NodalArc cluster. Set `VS_API_HOST` to the VS-API address, or
let the tests find it the way the lifecycle scripts do.

The tests in `tests/integration/operator` use NodalArc the way a user does: the REST API, the state
feed, and the terminal (a router's CLI as `operator`, a host node's own shell). They take their
evidence from the emulated network: the routers' own neighbor tables, packets sent between nodes, and
the reports of the applications a session runs.

`truths.py` holds what must be true of any ready session: the clock runs at the speed shown, the links
shown are the routers' neighbors, the latency shown is the delay packets get, the range shown is the
distance between the positions shown, satellites move at the speed their orbits require, a packet
between two far sites takes at least the shortest path shown, every LAN address shown answers its
router in each address family, every node shown answers its own terminal, the session's applications
carry data no sooner than the shortest path shown allows, and no fault is reported while all of that holds. Each test file covers one thing a user
does and ends by checking every truth:

| File | What a user does |
|------|------------------|
| `test_truth.py` | Looks at the running session |
| `test_access.py` | Opens a terminal on a router or a host, runs commands, traces a path |
| `test_workloads.py` | Downloads a file over QUIC, sends a DTN bundle, sends one with no path and waits for it |
| `test_sessions.py` | Selects, runs and switches sessions |
| `test_time.py` | Pauses, changes speed, seeks |
| `test_topology.py` | Lets the sky move; watches a make-before-break handover; seeks during one |
| `test_authoring.py` | Authors a session with the Builder, a YAML file or forked catalog objects and runs it |
| `test_history.py` | Records a session and reads its link history back |
| `test_resilience.py` | Repairs a ground link that was cut under NodalArc; ends a host's workload from its shell |
| `test_catalog.py` | Runs every shipped session |

Four runs are selected with a marker:

```bash
# Smoke: about three minutes, changes nothing. Run it after an install or a deploy.
uv run pytest tests/integration/operator -m smoke -q

# Every shipped session; replaces the running session once per session (about 45 minutes).
make test-runtime-matrix

# Resilience: cuts a link of the running session on purpose, outside NodalArc's API, and repairs it.
uv run pytest tests/integration/operator -m resilience -q

# Platform: tears the platform down, builds and installs this tree, starts a session, restarts the
# platform, tears it down and installs it again (about ten minutes).
uv run pytest tests/integration/platform -m platform -q
```

The platform run in `tests/integration/platform` uses the make targets a platform operator uses.
After each target it compares what make reported with the cluster (`kubectl get`), with the links
and network namespaces each server holds (read over SSH), and with the truths above.

`make test-integration` runs everything else. `test_sessions.py`, `test_authoring.py` and
`test_history.py` replace the session running on the cluster. Each ends on the session it found.

## What to Test

### For backend changes

1. **Unit tests pass** (`make test`)
2. **Deploy the change** (`make deploy-<service>`)
3. **Verify behavior** in the running system:
   - For OME changes: check logs for event publishing, verify VF receives state
   - For Scheduler changes: verify links appear/disappear correctly, check Node Agent receives commands
   - For Node Agent changes: verify interfaces are wired, check routing adjacencies form
   - For VS-API changes: verify WebSocket data, REST endpoint responses
   - For Operator changes: deploy a new session, verify pod creation and config delivery

### For frontend changes

1. **Frontend tests pass** (`cd frontend && npm test`)
2. **TypeScript compiles** (`cd frontend && npx tsc --noEmit`)
3. **Deploy and test in browser** (`make deploy-vf`, then check http://localhost:3000)
4. **Test the golden path** - the primary feature works
5. **Test edge cases** - empty state, extreme zoom, large constellations
6. **Check for regressions** - other features still work

### For configuration changes

1. **Deploy a session** using the changed config
2. **Verify routing works** - adjacencies form, pings succeed
3. **Verify the visualization** - links appear, positions correct

## Verification Standards

**Never claim tests pass without running them and showing output.**

A code change is not verified until:
- Tests ran successfully (with output showing pass count)
- The change is deployed to the cluster (not just edited locally)
- The behavior is confirmed working (browser, logs, kubectl)

"I edited the code" != "It works."

### Proving a fix

After deploying a change:

```bash
# Verify the image contains your change
sudo KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl exec deploy/nodalarc-scheduler -n nodalarc -- \
  grep "your_unique_string" /app/dispatcher.py

# Verify the behavior changed
sudo KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl logs -l app=nodalarc-scheduler -n nodalarc | \
  grep "expected log output"
```

## Test Quality Rules

- A test states one thing NodalArc promises and shows evidence for it
- Integration tests act through what a user has and take evidence from the emulated network
- Unit tests use real inputs; a stand-in is the exception and the test says why
- Never present old test results as validation of new code
- Never write a test that reports a pass when it could not run
