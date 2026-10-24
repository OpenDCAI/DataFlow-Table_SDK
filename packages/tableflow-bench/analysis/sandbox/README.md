# Analysis Python Sandbox

For explicitly authorized, trusted evaluation on a host without Docker, an
alternative local-process backend is now available:

```python
entry = InsightEntry(execution_backend="local")
```

Or set `INSIGHT_EXECUTION_BACKEND=local`. This is NOT a security sandbox:
generated code can access host files and the network under the current user's
permissions. Do not use it for untrusted multi-tenant workloads. It has no
automatic fallback from Docker; use `execution_backend="disabled"` to force
execution off regardless of environment configuration.

The local backend keeps the same MCP tool, dataset snapshots, compact results,
traceback feedback and per-attempt call budget. It uses a fresh Python process,
temporary working directory, a credential-free environment allowlist, single
BLAS thread, 4 GiB virtual-address-space limit, CPU/wall-clock deadlines and
bounded output. Process groups are killed on exit/timeout to clean up ordinary
child processes; adversarial code can escape these safeguards. File permissions
on snapshots and environment filtering are not security boundaries. Local
execution does not use Docker's two-slot semaphore: concurrent execution is
bounded by the caller's evaluation worker pool (50 in the current probe).

### Local Reliability Options

Local snapshots now use gzip-compressed pandas table JSON, with a 64 MiB total
compressed limit and 256 MiB decoded serialization limit. Full rows, selected
views, source metadata and snapshot hashes are retained; no truncation/sampling
is used to fit the budget. Session memory limits still apply. The two large
T2R tables (275,644 and 220,225 rows) passed real-process roundtrip checks.
Docker still uses its existing uncompressed 64 MiB snapshot contract below.

The worker normalizes NumPy scalars/arrays and pandas Series to JSON data.
NaN/Infinity become null with counters and example paths in `normalization`;
missing values are never replaced with zero. Non-string-key mappings become
`{"__type__":"keyed_entries","entries":[{"key":...,"value":...}]}` so tuple
keys and integer/string keys remain distinguishable. Arbitrary objects,
DataFrames, cycles, excessive nesting and oversized output remain errors.

`InsightEntry(execution_budget="extended", max_turns=40)` or
`INSIGHT_EXECUTION_BUDGET=extended` enables bounded extra attempts. The default
is still `balanced`. Extended route limits are:

| Route | Soft Tool Limit | Hard Tool Limit | Route Turn Limit |
| --- | ---: | ---: | ---: |
| quick | 6 | 10 | 14 |
| standard | 16 | 24 | 30 |
| expanded | 28 | 40 | 40 |

The outer `max_turns` still caps route turns. Python receives at least six calls
per analysis attempt in extended mode; the default balanced budget remains
three. CPU/wall limits and recovery-attempt rules remain active. Extended is a
cost/latency tradeoff, not unlimited execution or a guarantee of correctness.

The Docker-specific contract and its pending acceptance status follow.

This backend is implemented but has not passed real-container acceptance on
the current evaluation machine: its Docker daemon is unavailable and user
namespaces are disabled. Do not interpret offline/mocked tests as isolation
verification. No model benchmark improvement is claimed.

## Runtime Contract

The backend uses a local Docker daemon at `/var/run/docker.sock`, on the same
machine and filesystem as the SDK. It intentionally ignores user Docker
contexts and remote `DOCKER_HOST` values. A remote daemon cannot access the
local staged snapshot paths; remote execution needs a separate transport.

Build the supplied Dockerfile on an isolated execution worker using a reviewed
Python 3.13 base pinned by digest, then record the resulting immutable image ID:

```bash
docker build \
  --build-arg BASE_IMAGE=python:3.13-slim@sha256:<reviewed-base-digest> \
  -t tableflow-analysis:reviewed packages/tableflow-bench/analysis/sandbox
docker image inspect --format '{{.Id}}' tableflow-analysis:reviewed
```

The image recipe pins pandas/scipy/scikit-learn; the final image digest, not
the tag, is the deployment identity and also fixes transitive dependencies.
Use a trusted image with no credentials or data baked into its layers and no
declared Docker volumes. The recipe has not been built on this machine.

Set `INSIGHT_SANDBOX_IMAGE` to that `sha256:...` ID or a registry reference
containing `@sha256:...`. Mutable tags are rejected and tools never pull an
image automatically. This configuration enables code execution and should
only be set after the acceptance check below passes on the deployment host.

## Acceptance Without Model Calls

```bash
python packages/tableflow-bench/analysis/scripts/check_analysis_sandbox.py \
  --image sha256:<installed-image-id> \
  --output runs/sandbox-acceptance
```

The output path must not already exist. The check validates derived-column
mean/std, SciPy and sklearn execution, non-root identity, blocked input writes,
blocked external TCP, absence of inherited API credentials, and enforced
wall-clock timeout. It saves the audit bundle and `preflight.json`, exiting
nonzero on failure. These checks are necessary acceptance tests, not a proof
against every container escape or a substitute for host isolation policy.

The optional pytest integration test runs the same real runtime path:

```bash
TABLEFLOW_TEST_SANDBOX_IMAGE=sha256:<installed-image-id> \
  python -m pytest packages/tableflow-bench/analysis/tests/test_analysis_executor.py -q
```

## SDK Use

```python
entry = InsightEntry(sandbox_image="sha256:<installed-image-id>")
```

The environment variable is an alternative. Pass `sandbox_image=""` to
explicitly disable it when the environment variable is present. Without a
configured image the old tool menu and execution behavior remain unchanged.
An explicitly configured but unusable runtime fails before the agent query.

The model first obtains `dataset://` handles using the table tools and calls:

```json
{
  "datasets": {"sales": "dataset://handle"},
  "code": "result = {'mean': float(tables['sales']['revenue'].mean())}"
}
```

`tables` maps aliases to full DataFrames. `df` is additionally available when
only one dataset is supplied. Code must assign a JSON object/array to `result`.
All source files stay unchanged. Filtered views are serialized in full, even
if their displayed previews were truncated. Each call starts a fresh runtime;
intermediate Python variables are not retained across calls. The model can
correct an error using its traceback and rerun the computation, within the
per-attempt budget (default three calls).

## Limits And Auditing

- Non-root UID/GID 65534, no capabilities, no-new-privileges, no network.
- Read-only image root and input bind mount; no host credentials or sockets
  inside the container. Writable 128 MiB tmpfs for scratch work.
- One CPU, 1 GiB memory with no extra swap, 64 PIDs, bounded file descriptors.
- Default 60-second in-container deadline using coreutils `timeout`, up to
  120 seconds through RunConfig; host attach has a further two-second grace.
  Preflight/create/inspect/cleanup have separate bounded control timeouts.
- At most two active execution slots per SDK process, not a cluster-wide cap.
- At most eight bound datasets, 64 MiB serialized inputs, 32 KiB code,
  16 KiB metrics, 64 KiB captured process output.
- Snapshot serialization is pandas table JSON with 15 decimal places for
  floating-point values. This is not bit-exact float or arbitrary-object
  serialization; results requiring greater precision need another format.
- Memory limits protect the container. Host snapshot serialization is still
  subject to the SDK dataset budget and is not an OS-level memory sandbox.
- Every started execution saves code, selected input snapshots, hashes,
  image identity, outcome and bounded output under the run's `executions/`.
  Treat these as private data artifacts; do not add them to the code PR.
- Cleanup targets only the generated execution container name. Cleanup
  failure disables that executor and records the target for operator repair.
  A host crash may leave stopped containers; deployment operators must
  reconcile labeled `tableflow.analysis=true` containers. The in-container
  deadline also stops normal long-running code if the host controller exits.
- `ok=true` proves execution returned a valid result, not analytical
  correctness. The output explicitly says `executed_not_independently_verified`.

Docker policy reference: https://docs.docker.com/engine/containers/run/
