# C-PERF Control Runtime Profiling and Python Optimization — 2026-11-23

**Tracker:** [#466](https://github.com/datarelay-labs/datarelay-control/issues/466) · **WBS registration:** [PR #467](https://github.com/datarelay-labs/datarelay-control/pull/467) · **Parent roadmap:** [#354](https://github.com/datarelay-labs/datarelay-control/issues/354).

**Safety:** An isolated development worktree based on PR #467. No edits to active UX #413 worktrees, operator Streams, credentials, live DB, seed EPS, or production deployments. Python 3.12 on dev-drcontrol; fixtures are fully synthetic. This report is not a release qualification or observed customer throughput gain.

## C-PERF-0 — Reproducible source and baseline

- Baseline source tree: `0cdea717db6c53de90b9d809e8862814cde3f76e` (docs-only).
- Candidate code commit: `11c8d6b6bb52f0b640f887101e57d5d3af0aed20`.
- Benchmark: `scripts/perf/cperf_route_cpu.py --iterations 9 --events 50`, cold process per run, JSONPath warmed once per scenario.
- Workloads: 50 synthetic records per batch, small/medium/large message (64/2048/16384 characters), nested arrays/objects, 2^53+ ints, unicode, distinct transforms and policy/route send.
- Real Route Processing functions: `extract_events` then `process_routes` with 1, 2 or 5 routes; simulated successful destination serialization plus SHA-256 receiver checksums.
- Metrics: input EPS, batch latency p50/p95/p99 (9 sample percentiles), user/system CPU, process high-water RSS, GC, successful receiver event counts and error count.
- Important limit: CPU-only, no real DB or remote destination; tiny sample size means p95/p99 and cross-run percent gains are directional, **not** operator-visible guarantees.

## C-PERF-1 — CPU attribution

Reproducible cProfile evidence: baseline 50-record medium/5-route sample (`/home/aella/.local/state/control-cperf-20261123/baseline.prof`). Top cumulative times in the sampled call graph: Route pipeline 0.137 s, mapping 0.075 s, unknown-field residual handling 0.054 s, recursive copying 0.047 s (overlapping inclusive costs). JSONPath matching 0.029 s and enrichment 0.024 s. The existing 1024-entry JSONPath compile cache and batch-local route transform/protection reuse were present before this work. Sensitive Detection and external I/O were not activated by this synthetic sample and remain outside its proof.

## C-PERF-2 — Initial Python change and exploratory A/B (historical; see matched results below)

1. `app/mappers/pass_through.py`: prune only premarked path ancestors instead of descending through unrelated source structures, preserving untouched empty containers.
2. `app/parsers/event_extractor.py`: remove redundant isolation copies before the single normalizing deep copy; source objects remain unmodified and output remains detached.
3. `tests/test_pass_through.py` and `tests/test_event_extractor_copy_once.py`: nested/array/root/error/unicode/large integer and mutation-isolation coverage.
4. `app/mappers/mapper.py` and `app/mappers/pass_through.py`: reuse guarded first JSONPath matches; differential tests check old vs new results, literals, nested selectors, errors and source isolation.

| Payload | Routes | Baseline input EPS | Candidate EPS | Change | Baseline p95 ms | Candidate p95 ms | Receipt hash |
|---|---:|---:|---:|---:|---:|---:|---|
| small | 1 | 2084.73 | 2579.42 | +23.7% | 24.97 | 19.94 | MATCH |
| small | 2 | 834.45 | 1207.92 | +44.8% | 76.20 | 39.12 | MATCH |
| small | 5 | 774.98 | 1107.07 | +42.9% | 72.11 | 47.73 | MATCH |
| medium | 1 | 1839.19 | 2131.88 | +15.9% | 36.38 | 22.12 | MATCH |
| medium | 2 | 977.12 | 1282.81 | +31.3% | 58.60 | 38.83 | MATCH |
| medium | 5 | 791.42 | 879.18 | +11.1% | 65.97 | 57.34 | MATCH |
| large | 1 | 1322.73 | 1335.39 | +1.0% | 38.14 | 43.89 | MATCH |
| large | 2 | 591.68 | 655.12 | +10.7% | 88.21 | 81.94 | MATCH |
| large | 5 | 332.83 | 349.26 | +4.9% | 158.06 | 144.34 | MATCH |

All nine synthetic receipt digests match exactly, with the same event and Route delivery counts. Some large-record p95 samples worsened; there is no blanket performance PASS. See retained machine JSON in `docs/performance/evidence/` for p50/p99, CPU, RSS, GC, errors and digests.

## C-PERF-2 matched A/B after JSONPath first-match reuse (e60d5390)

The initial one-pass reported gains were not stable: a first 31-iteration A/B exposed 3–5% five-Route regressions. The new candidate reuses already evaluated first JSONPath matches in mapping and residual pruning, with guarded fallback for different path lists.

Two alternating baseline/candidate runs, each 31 batches of 50 events for each 1/2/5 Route × small/medium/large workload. Medians across two runs. CPU-only synthetic measurement, not actual customer EPS or SLA.

| Size | Routes | Baseline EPS | New EPS | Change | Baseline p95 | New p95 | Baseline p99 | New p99 | Receipt |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| small | 1 | 2054.47 | 2799.45 | +36.3% | 32.83 | 20.02 | 35.63 | 21.32 | MATCH |
| small | 2 | 1178.27 | 1416.33 | +20.2% | 45.35 | 42.14 | 47.87 | 46.68 | MATCH |
| small | 5 | 944.28 | 1192.08 | +26.2% | 64.29 | 46.39 | 89.07 | 68.86 | MATCH |
| medium | 1 | 2127.84 | 2448.00 | +15.0% | 27.42 | 25.11 | 28.89 | 32.40 | MATCH |
| medium | 2 | 1044.83 | 1265.58 | +21.1% | 54.47 | 44.62 | 56.46 | 45.09 | MATCH |
| medium | 5 | 787.17 | 887.91 | +12.8% | 82.67 | 71.64 | 100.08 | 81.86 | MATCH |
| large | 1 | 1290.48 | 1335.32 | +3.5% | 41.44 | 39.41 | 42.61 | 43.40 | MATCH |
| large | 2 | 591.34 | 675.54 | +14.2% | 108.99 | 78.44 | 118.27 | 103.61 | MATCH |
| large | 5 | 344.41 | 367.20 | +6.6% | 171.26 | 150.97 | 180.83 | 166.12 | MATCH |

All nine median EPS improved +3.5% to +36.3%. Some p99 values worsened; no blanket latency claim. Four machine JSON runs are retained in evidence/ as cperf-e60-paired-*.json.

## C-PERF-3 — Conditional native/Rust evaluation

The external [fast-anything](https://github.com/EL4CTEO/fast-anything) project is MIT-licensed and uses PyO3 for Python. No Rust toolchain was installed on this dev host. The measured hot path involves Python jsonpath-ng AST objects and route/context-sensitive copy/mapping semantics; naive per-field FFI would add conversion costs and a separate platform wheel/rollback dependency. **No Rust port was attempted or deployed:** the conditional native trial has no demonstrated incremental whole-pipeline gain beyond the Python changes, so it remains **NOT ADOPTED** pending a separately demonstrated portable pure-function hotspot with a positive FFI-inclusive A/B.

## C-PERF-4 — Transport and backpressure scope

Dedicated `tests/test_cperf_loopback_route_e2e.py` sends real HTTP loopback requests to a temporary threaded receiver for 1/2/5 route fanout, tests receiver receipts, large integer value fidelity, nested/unicode payloads, route-specific enrichment and unmodified original records. Route 2 introduces controlled receiver delay. The additional `tests/test_cperf_streamrunner_http_e2e.py` runs the actual `StreamRunner → WebhookSender → HTTP Receiver` with real disposable PostgreSQL checkpoint and delivery logs (4/4 PASS): 1/2/5 Route success plus an HTTP 503 destination with PAUSE_STREAM_ON_FAILURE and held checkpoint. The native webhook default sends one POST per event. Full authenticated Browser, Quarantine and Replay acceptance remain separate and NOT PASSED.

## C-PERF-4a — Measured PostgreSQL and native Webhook A/B (2026-11-24)

A source-matched, isolated actual-transport test (`tests/test_cperf_transport_io_perf.py`) executes native `StreamRunner.run` through `WebhookSender`, a live loopback HTTP receiver and a disposable PostgreSQL16 `gdc_pytest` catalog. Destination explicitly uses `BATCH_JSON_ARRAY` (32 events), seven source batches per Route scenario, each with a 4,096-character synthetic message. Receiver introduces 10ms delay for the second Route. It verifies all HTTP receipts, precise checkpoints, and delivery-log row counts. No operator/test seed changes, no shared DB or authentication configuration changes. This test does not exercise RBAC or browser login.

Baseline source `0cdea717`; optimized source `4f78240c`. Three runs of each variant. EPS and p95 are *run-level medians*; 7 samples per run make percentile tails weak estimates. Service/network state, OS caches and host contention are not perfectly controlled.

| Routes | Baseline median EPS | Candidate median EPS | Delta | Baseline p95 ms | Candidate p95 ms | Baseline CPU-user s | Candidate CPU-user s |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | 80.89 | 95.82 | +18.5% | 361.93 | 168.36 | 1.26 | 0.98 |
| 2 | 86.62 | 85.75 | -1.0% | 224.83 | 220.53 | 0.96 | 1.04 |
| 5 | 70.15 | 68.62 | -2.2% | 285.76 | 304.61 | 1.47 | 1.57 |

**Interpretation:** 1-Route median throughput improved, but 2-Route and 5-Route medians declined slightly. These runs do **not** establish a universal whole-system gain for network/DB-bound routes; the CPU-only improvements in C-PERF-2 must not be quoted as customer throughput. The 2/5 Route differences are small relative to run-to-run variance. Do not add Rust/native fast-path or merge for performance alone without representative operator evidence.

**Machine evidence:** `docs/performance/evidence/cperf-http-db-ab-20261124.json`. Every scenario across both variants passed with zero send errors, exact checkpoint, and 224/448/1120 received records for 1/2/5 Route, respectively.

## C-PERF-5 — Regression and acceptance

- Final isolated PostgreSQL affected regression (after first-match reuse): **201 passed, 1 skipped, 0 failed** across 18 Python files (2026-11-23).
- Synthetic route loopback receiver integration: **3/3 passed** for 1/2/5 routes.
- Actual WebhookSender/StreamRunner/PostgreSQL+HTTP receiver: **4/4 passed**, including HTTP 503 checkpoint hold.
- Post-change focused Mapping/extraction/differential test run: **56/56 PASS**.
- Unit regression and route loopback test outputs are retained in `/home/aella/.local/state/control-cperf-20261123/`; update this section after full CI.
- Existing `5–20 EPS` dev lab seeding is unmodified by this patch; dedicated EPS guardrail `test_lab_throughput_config.py`, `test_dev_validation_lab.py`, and `test_visible_e2e_seed.py` passed **43/44 (1 pre-existing skip, 0 failures)** on 2026-11-24.
- Formal BFS 20, two-user FUE 24, official UX57 **not claimed PASSED**; active UX #413 has separate dirty worktrees and is not overwritten.
- Actual StreamRunner+PostgreSQL+Webhook receipt/checkpoint policy is covered in isolated tests. Customer/live network capacity, all replay/quarantine/failover conditions and the authenticated Browser/FUE product surfaces remain unverified.

## C-PERF-5a — Deterministic Mapping differential qualification (2026-11-24)

The reproducible **synthetic-only** `scripts/perf/cperf_mapping_differential.py` harness was run against both source variants using the *same test driver*, Python environment, deterministic seed (`46620261124`), and a pool of 18 JSONPath selectors. Source trees were baseline `0cdea717` (docs-only, before Python optimization) and candidate `2803820a` (optimized). A no-empty mode and a mode that introduces unrelated empty containers each exercised **1,200** randomly combined events with nested arrays/objects, wildcard/negative-index selectors, large integers, unicode, and independent source-selection fallback. The harness also checks that mapping does not mutate input and that modifications to the mapped result do not alias the original source.

- **2,400/2,400 source-matched JSONL records byte-identical; 0 mapping/extraction errors.**
- Normal baseline/candidate SHA-256: `7aa9b54f1fe1cd753cacafed75304f2731652dd0c9a824f778a1caf13d343281`.
- Empty-container baseline/candidate SHA-256: `615a8443d28f54d2a527ff01873079fd7f9874cede44e5fcc35a366dd3425f7a`.
- `--compare-to` makes a candidate run fail on any byte mismatch; its positive/deterministic and intentionally mismatched negative cases plus existing mapping/extraction coverage passed **22/22 focused Pytests**.
- Small metadata evidence: `docs/performance/evidence/cperf-mapping-differential-20261124.json`; raw JSONL retained in dev-drcontrol's existing isolated evidence directory and not added to Git.
- **Limit:** This is a deterministic source-level differential, not a customer-log corpus, actual HTTP/DB throughput gain, formal authenticated Browser, or operator FUE acceptance; the separate 2/5 Route I/O A/B remains inconclusive.

To repeat from two isolated worktrees, use the candidate harness for both executions (so the driver itself is identical) and separately pin `PYTHONPATH` to the baseline or candidate source:

```bash
# $BASE and $CAND are absolute source-worktree paths; $PY is the same venv Python.
(cd "$BASE" && PYTHONPATH="$BASE" "$PY" "$CAND/scripts/perf/cperf_mapping_differential.py" --out /tmp/base.jsonl)
(cd "$CAND" && PYTHONPATH="$CAND" "$PY" scripts/perf/cperf_mapping_differential.py --out /tmp/cand.jsonl --compare-to /tmp/base.jsonl)
# Add --allow-empty to both commands for the second 1,200-case cohort.
```

## C-PERF-6 — Rollback and handoff

Rollback is a normal revert of the two Python optimization commits (`11c8d6b6` and `e60d5390`) or using the previous immutable main-v2 artifact; no database schema, persisted contract, new service, Rust wheel or runtime flag is introduced. Disable by reverting commit, retest extraction and pass-through mapping. Do not deploy to production/merge until active UX user gates and exact-head CI/review are completed.

## C-PERF-3R — Rust copy-kernel experiment (2026-11-29)

Owner explicitly requested direct ChatGPT implementation. Existing PR #468
source baseline: `736175313668ecf6ecb8a9999bcbd4bc54e9201f`. Existing UX
and E2E worktrees, installed runtime and shared database were not changed.
The historical no-toolchain finding is superseded: Rust 1.100.0 and cached
PyO3 0.30.1 built successfully offline with a pinned Cargo.lock.

Fresh optimized-Python cProfile: five medium/5-route batches, 0.553 s
cumulative exercise time, 0.204 s cumulative recursive copy time
(124,500/9,000 calls; inclusive, not a causal speedup prediction).
The isolated `scripts/perf/rust_copy_poc/` trial uses Python objects directly
through safe PyO3 APIs, not JSON encoding/decoding or integer conversion.
It copies exact dict/list containers, retains immutable scalars and falls
back to Python for unsupported types or depth >=64. The existing pipeline,
API and security boundaries are unchanged. The candidate is enabled only
inside an explicitly launched experiment process; it is not installed.

Two runs per variant in Python/Rust/Rust/Python order, 11 batches of 40
events per workload, all nine payload-size/route-count cases. Median
input EPS across the two runs, including native-call overhead:

| Payload | Routes | Optimized Python EPS | Experimental Rust EPS | Delta |
|---|---:|---:|---:|---:|
| small | 1 | 3247.4 | 3726.6 | +14.8% |
| small | 2 | 1397.4 | 1689.4 | +20.9% |
| small | 5 | 1252.7 | 1568.2 | +25.2% |
| medium | 1 | 2642.2 | 3408.4 | +29.0% |
| medium | 2 | 1195.0 | 1498.3 | +25.4% |
| medium | 5 | 983.0 | 1185.0 | +20.6% |
| large | 1 | 1455.8 | 1464.9 | +0.6% |
| large | 2 | 669.5 | 789.2 | +17.9% |
| large | 5 | 388.2 | 393.8 | +1.5% |

All nine receiver digests/counts matched across all four runs. CPU and
latency/RSS/GC metrics, source hashes and raw rows are recorded in
`evidence/cperf-rust-copy-20261129.json`. These short synthetic CPU samples
are directional, not real transport/DB throughput or operator evidence.

- Cargo release build, format check and Clippy -D warnings: PASS.
- Native unittest 4/4, including 2,400 randomized nested-value comparisons,
  scalar precision/identity, non-aliasing, Unicode/surrogates, unsupported
  shapes/depth and cycle error fallback: PASS.
- Experimental native-enabled affected Pytest 24/24 PASS, including
  extraction, residual mapping, match reuse and 1/2/5-route actual HTTP
  loopback receiver scenarios. First collection failed for missing
  Foundation wheel; resolved with the repository-pinned wheel on PYTHONPATH.
- Cargo metadata: 13 dependency packages with declared permissive
  licenses (MIT/Apache-2.0, Unicode-3.0, LLVM exception as applicable);
  full advisory/security and wheel packaging qualification not performed.
- Dedicated PostgreSQL test container creation was blocked by the platform
  safety check; no alternative path or shared database used. Actual
  StreamRunner/DB/HTTP A/B, operator workload, broader policy/replay/
  quarantine/checkpoint verification, and authenticated BFS/FUE remain open.

Disposition: **PoC implemented; NOT ADOPTED**. No native production
dependency, fallback flag, deployment, or release change. Screening gains
are promising for small/medium inputs but large single/five-route gains are
minimal, and representative end-to-end benefit remains unproven. Next:
lawfully qualify the isolated actual StreamRunner + PostgreSQL + HTTP
baseline/candidate with the existing checkpoint/503 scenarios, measure
operator-like workloads and only then decide whether a packaged opt-in
native kernel merits integration. No blanket Rust rewrite.

### C-PERF-3R follow-up — actual transport and PostgreSQL qualification

On source `d82873f80631032b6930ba23e820d3550ddc8ba7`, the previously
blocked dedicated PostgreSQL 16 test container was successfully created
via the same DataRelay MCP endpoint on a fresh owner continue request.
All tests used the isolated container, synthetic payloads and independent
lock directory; no shared catalog, installed runtime or UX changes.

Actual StreamRunner -> native WebhookSender -> HTTP receiver plus PostgreSQL
A/B: Python/Rust/Rust/Python, two completed runs per variant, each with seven
32-event batches and a delayed second route. All 12 scenarios passed; exact
receiver counts, checkpoint and delivery logs matched the expected contract.
The first combined Python invocation hit the MCP 30-second limit and was
excluded from the A/B. One larger policy invocation also timed out; smaller
selected policy tests were completed separately, not reported as full suites.

| Routes | Python median EPS | Rust median EPS | EPS delta | Python CPU s | Rust CPU s |
|---|---:|---:|---:|---:|---:|
| 1 | 89.44 | 96.17 | +7.52% | 1.115 | 0.985 |
| 2 | 85.64 | 98.62 | +15.15% | 1.070 | 0.850 |
| 5 | 73.45 | 76.67 | +4.38% | 1.495 | 1.335 |

The five-route Python trials varied from 67.80 to 79.09 EPS; Rust trials
were 75.98 and 77.35 EPS. Short trial medians are directional, not
statistically robust or a claim of customer throughput. None demonstrates
the proposed 30% resource/latency improvement on the actual DB/HTTP path.
Raw rows include RSS and tail latency in
`evidence/cperf-rust-copy-http-db-20261129.json`.

- Rust-enabled real HTTP/checkpoint tests 4/4 PASS (including 503).
- Selected failover, retry, replay, quarantine and checkpoint recovery
  tests 10/10 PASS; not a full suite.
- Separate instrumented five-route E2E 1/1 PASS, with 1,000 actual calls
  to the compiled native function recorded in cProfile.
- New seed 46620261129, 18 selectors, two 1,200-case mapping/extraction
  cohorts: 2,400/2,400 byte-identical results, zero errors.
- Post-copy CPU profile (five medium/5-route batches): mapping 0.221 s,
  JSONPath match evaluation 0.077 s, selected residual removal 0.044 s,
  nested delivery sanitation 0.045 s, native-copy wrapper 0.029 s
  inclusive out of 0.444 s cumulative exercise. These overlapping
  profiler measurements guide the next bounded candidate, not additive
  savings or throughput claims.

Decision: copy kernel remains **NOT ADOPTED**, because a material
representative full-pipeline gain is not established, despite correct
results and promising synthetic CPU improvement. No native production
dependency or production activation. Next: profile and trial a bounded
mapping/residual-processing kernel without replacing JSONPath AST semantics;
verify separately against optimized Python and only qualify combined
candidates when justified. Packaging/advisory review and actual operator
workload and authenticated Browser/FUE remain open.

### C-PERF-3R — second native candidate: residual projection (2026-11-30)

Existing PR #468, baseline `c5bbe67f44e6a3c55ccac93949521632b20a3089`.
A separate Rust/PyO3 residual projection kernel uses a concrete-path trie
to preserve unselected fields, original array indices, key order and
untouched empty containers. JSONPath parsing, AST matching, first-match
selection and normalization remain Python. The experimental adapter
supports Python, copy-only, residual-only and combined modes; unsupported
inputs fall back to the previous Python implementation. No product runtime
activation or changes to public, persistence, authorization or policy contracts.

Two runs per mode, forward/reverse order, nine synthetic CPU workloads.
All eight runs had matching receipt hashes/counts in every workload.
Combined versus optimized Python median EPS:

| Payload | 1 Route | 2 Routes | 5 Routes |
|---|---:|---:|---:|
| Small | +32.3% | +31.9% | +35.4% |
| Medium | +44.4% | +36.2% | +35.7% |
| Large | +11.4% | +4.8% | +2.2% |

Actual StreamRunner/WebhookSender/HTTP/PostgreSQL comparison, using a fresh
isolated test container: 1/2 Route single repeat per mode, 5 Route two
repeats per mode. Eight completed scenarios passed with expected receipts,
checkpoint and delivery log counts. 1 Route EPS 85.93 -> 85.11; 2 Route
88.62 -> 86.31; 5 Route median 62.93 -> 65.15. Five-route baseline
67.53/58.33 EPS and combined 66.42/63.88 EPS show run variability; these
are small, synthetic local transport measurements, not operator evidence.
The actual transport fixture uses simple mapping. Separate profiled
five-route checkpoint E2E passed and recorded 996 copy and four residual
native calls; the latter count makes this an insufficient representative
residual-heavy workload. Two larger invocations exceeded the MCP 30s
limit and are excluded from completed evidence.

- Release build, format, Clippy PASS.
- Native unit tests 9/9 PASS, including 3,000 randomized residual projections
  against Python and independent array-index, overlapping path, literal
  key, empty container and unsupported-shape assertions.
- New seed 46620261130, 18 JSONPath selectors, two 1,200-case cohorts:
  residual-only and combined each 2,400/2,400 byte-identical, zero errors.
- Combined affected tests 67/67 PASS, including existing JSONPath identity,
  mapping, extraction and actual HTTP loopback fanout.
- Evidence: `evidence/cperf-rust-residual-20261130.json`.

Decision: both kernels remain experimental, NOT ADOPTED. Do not add a
production dependency based on CPU-only gain. Next: representative
mapping-heavy per-route HTTP/DB workload with verified distinct mapping
execution and receiver digests, profile DB/network versus CPU, then decide
whether a third native kernel or Python/I/O optimization is justified.
Full policy regression, packaging/advisory review, operator-scale validation
and same-candidate authenticated BFS/FUE remain unqualified.

### C-PERF-3R — mapping-heavy persisted-route transport qualification

Baseline `83c6a467ba425c41301b38c6eb3a74d9c5134296`.
Added `tests/test_cperf_mapping_heavy_io.py`: distinct persisted mappings and
enrichment per route, 19 JSONPath selectors per mapping, overlapping nested
objects, wildcard/negative-index matching, literal dotted keys, missing values,
large exact integers, Unicode, untouched empty containers, classification and
independent full-receipt assertions. Each run processes five 16-event batches
through the actual StreamRunner, native WebhookSender, real loopback HTTP and
isolated PostgreSQL 16. The source and rate limiters remain synthetic fixtures.

The initial Python test failed because its independent expected output omitted
the existing default INTERNAL classification field. Only the test expectation
was corrected; the product pipeline was not changed.

| Routes | Python EPS | Rust combined EPS | Delta |
|---|---:|---:|---:|
| 1 | 29.52 | 28.89 | -2.14% |
| 2 | 25.59 | 32.24 | +25.99% |
| 5 | 19.41 | 17.85 | -8.01% |

Eight completed unprofiled scenarios (one repeat per mode for 1/2 routes,
two for five routes), plus two separate profiled five-route scenarios, all
passed with byte-equivalent canonical receiver digests, independently checked
full event values, exact receipt counts and checkpoint/delivery logs. Five-route
Python EPS 17.91/20.90 vs Rust 18.97/16.74; variability precludes a robust
improvement claim. Warm-batch median for five routes 447.68 vs 452.94 ms,
and median process CPU 2.856 vs 3.169 s. These are bounded synthetic results,
not operator or production throughput. Profiled runs are excluded from A/B.

Profiled combined run: 16,980 copy and 480 residual native calls, with
all five distinct routes exercised. Python profile: mapping 2.773 s
inclusive, JSONPath compilation 1.483 s (32 cache misses), recursive copy
1.197 s, DB write 1.647 s. Combined profile: mapping 1.718 s, JSONPath
compilation 1.018 s, DB write 1.757 s, WebhookSender 0.683 s. Timings
overlap, profiling overhead and host variance matter; no additive savings
or direct CPU attribution from cumulative wall-clock measurements.

Evidence: `evidence/cperf-rust-mapping-heavy-20261130.json`.
Disposition: both Rust kernels remain NOT ADOPTED. Further native
implementation is conditional on measured benefit. Investigate the
observed cold JSONPath compilation cost (parser construction on cache miss)
and DB write/network overhead rather than assume a third native kernel
solves the bottleneck. No production, shared database, installed runtime
or public API change. Full policy regression, packaging/advisory review,
operator-scale and authenticated BFS/FUE are separate unqualified gates.

### C-PERF-3R follow-up — Python JSONPath parser reuse (2026-11-30)

The mapping-heavy profile identified repeated PLY parser construction on
JSONPath AST cache misses. Retain upstream jsonpath-ng grammar, existing
normalization and the bounded 1,024-entry AST cache. Reuse one lazily created
parser under a lock only for cache misses. Reset the parser after any failed
parse, preserving the exact previous error type/message; do not change
cached AST evaluation, mapping semantics, public API or persistence.
No native dependency or Rust activation.

Cold compilation of 128 distinct expressions, two runs per mode in
fresh/reuse/reuse/fresh order: median 1.4353 -> 0.1098 seconds (~13.1x).
The actual mapping-heavy five-route HTTP/PostgreSQL workload, same candidate
source with baseline _parse_uncached temporarily replaced by upstream parse
in the experiment process, two trials per mode in the same order:
19.72 -> 23.55 input EPS (~19.4%); all four full-receipt comparisons,
400 receipts per run, checkpoint and delivery logs passed with identical
canonical digest. Both variants use Python (no Rust). These small samples
include cold startup and warm batches, and are not operator throughput claims.

- Focused parser reuse, mapping, extraction and pass-through tests 102/102
  PASS, including concurrent distinct cache misses and upstream error parity.
- Independent mapping/extraction comparison (new seed 466202611301),
  2,400/2,400 byte-identical, zero errors.
- Evidence: `evidence/cperf-jsonpath-reuse-20261130.json`.
- Keep parser reuse in Draft PR #468 for full validation; Rust remains
  NOT ADOPTED. Next: inspect DB write stage and network I/O with bounded
  instrumentation, preserve transaction/checkpoint/audit contracts. Full
  same-candidate acceptance and operator workload remain open. No installed
  runtime, shared DB, production or release changes.

### C-PERF — bounded SQL profiling and duplicate route query removal

Baseline `3087459d3ade468114907f940eba05514fba5e34`.
Added opt-in SQL-class/table count and elapsed-time instrumentation to the
existing mapping-heavy HTTP/PG test. No SQL parameters or payload contents
are recorded; listeners are removed in finally. Stage timings encompass
short session work, not just database execution. Added scheduler-style
execution (no caller DB session, release fixture read transaction before
runner invocation) to distinguish actual scheduler persistence boundaries.

Caller-session baseline: 31 delivery_logs SELECTs (0.498s), 10 INSERT
statements (0.218s), 15 routes SELECTs, five batches. Most repeated
delivery_logs SELECTs come from protection metrics with caller DB supplied.
Scheduler-style baseline: only six delivery_logs SELECTs; the 25
caller-session protection reads are not a general scheduler bottleneck.
Final scheduler buffered-write stage took 0.237s across five batches;
schema observation stage 0.248s. These timings overlap and are directional.

Dynamic Routing selected-destination resolution previously queried identical
enabled base-route rows twice, for ID suppression and ordered names.
One ordered query now supplies both; disabled destination handling,
ID/name deduplication, route order and public helper contract are retained.
No persistent cache, transaction change, audit reduction or checkpoint change.

Four actual 5-route HTTP/PG scenarios passed; all 400 receipts per run
matched independent expected values and identical canonical digest, with
checkpoint and delivery log counts intact. In both caller and scheduler
mode, route SELECTs decreased from 15 to 10 across five batches.
Caller single-run EPS 20.25 -> 23.22; scheduler single-run EPS
23.22 -> 25.87. Host variability and single repeats preclude causal EPS
claims. The demonstrated improvement is one fewer query per cycle.
Four focused tests passed (query count, ID/name deduplication, duplicate
delivery prevention and failed dynamic-route checkpoint isolation).
Evidence: `evidence/cperf-db-query-20261130.json`.

Keep this minimal optimization in Draft PR #468. No DB write batching
or transaction-boundary change justified yet. Next: measure network sender
and serialization/payload preparation separately, including scheduler-mode
A/B. Preserve failure/replay/checkpoint guarantees. Rust remains NOT ADOPTED.
No installed runtime or production changes.

### C-PERF — HTTP keep-alive and final native re-screen against optimized Python

Baseline `f6b4ccd3f93e82b78496ffdf6773f422b7969e61`.
The previous mapping-heavy receiver used HTTP/1.0, so it did not prove
TCP connection reuse. Added opt-in HTTP/1.1 with explicit Content-Length,
connection counting, and bounded test-only timing of WebhookSender,
client-pool acquisition, POST and HTTPX JSON encoding. The product sender,
connection pool, timeouts, retry policy and serialization were not changed.

Scheduler-style five-route Python run: HTTP/1.0 used 25 connections for
25 POSTs, HTTP/1.1 used five. With HTTP/1.1, sender time was 0.557s,
pool acquisition (including initial client creation) 0.361s, POST 0.193s,
and JSON encoding 0.032s, over 3.277s elapsed. Timings overlap; encoding
is included in POST. JSON encoding accounted for about 1% of the measured
elapsed time. No material serializer rewrite or shared-client expansion
is justified by this sample. Do not weaken per-destination state isolation.

Re-screened combined native copy/residual against the latest optimized
Python, with real HTTP/1.1, persisted distinct mappings and PostgreSQL,
scheduler-style no caller DB, synthetic source/limiters.

| Routes | Python EPS | Rust combined EPS | EPS delta | Process CPU reduction | Batch p50 reduction |
|---|---:|---:|---:|---:|---:|
| 1 | 42.20 | 45.41 | +7.61% | 11.04% | 15.44% |
| 2 | 37.88 | 40.46 | +6.81% | 11.23% | 20.20% |
| 5 | 24.09 | 27.91 | +15.85% | 16.75% | 19.19% |

Eight HTTP/1.1 scenarios (one pair each for 1/2 routes, two pairs for
five routes), plus one HTTP/1.0 observation, all passed with corresponding
identical full expected receiver payloads, canonical digests, delivery logs
and checkpoints. HTTP/1.1 used exactly one connection per destination
in these runs. Short synthetic samples are not operational capacity
or statistically robust p99 evidence. Max batch time reduction in the
five-route runs was 12.25%, RSS was essentially unchanged.

Added real HTTP/1.1 regression for both single-object and batch-array
payload modes: 503 retry, exact wire bytes and Idempotency-Key retention,
401 terminal response, partial delivery count, original-event immutability,
one reused TCP connection. Selected HTTP/format/pool/retry tests:
19 passed, 38 deselected. Evidence:
`evidence/cperf-http-keepalive-20261130.json`.

Decision: keep optimized Python; the native candidates remain NOT ADOPTED
under the proposed material-gain screen. No production runtime change
in this step. Do not mistake this bounded re-screen for formal acceptance.
Remaining: inspect exact-HEAD CI/review, assess any unresolved performance
findings (including sustained representative workload and release gates),
and reconcile the performance lane with the current owner roadmap.

### C-PERF — bounded sustained scheduler run and recovery qualification

Baseline `67e8f8df7fa8e6539ea22394f8060d7ea11566a2` CI 3/3 SUCCESS
before this test/evidence-only update. New reproducible test
`tests/test_cperf_sustained_scheduler.py` uses five distinct persisted
mappings, actual scheduler-style runner without caller session, HTTP/1.1
and disposable PG. A 20ms delayed second destination provides bounded
receiver latency. Receivers validate all values immediately and retain
only bounded receipt IDs and digests, not payload history. Checkpoint,
delivery counts, duplicate detection, original-event integrity verified.

Initial 24-batch invocation hit the Managed Host 30s command timeout
during cold setup/run; no completed evidence or surviving pytest process.
Completed one 16-batch run per variant (256 inputs, 1,280 receipts each).
These were ~9-second workload observations, **not long-duration soak**.

| Metric | Optimized Python | Combined native experiment |
|---|---:|---:|
| Input EPS | 26.34 | 29.37 |
| Wall seconds | 9.719 | 8.718 |
| Process CPU seconds | 6.624 | 5.816 |
| Warm batch p50 ms | 378.48 | 307.38 |
| Warm maximum batch ms | 645.49 | 537.70 |
| Warm RSS KiB | 194816 | 194804 |
| Final RSS KiB | 197156 | 197148 |
| TCP connections | 5 | 5 |
| Receiver errors | 0 | 0 |

Canonical receipt hashes match. Warm RSS increases about 2.3 MiB in
both runs; this neither proves a leak nor long-run stability. CPU/RSS
include the in-process test receiver. Only 13 warm samples per variant;
nearest-rank p95/p99 equal the maximum and are not robust tail estimates.
Native EPS +11.49%, CPU reduction ~12.20%; no material-gain threshold met.
Four selected recovery tests per variant PASS (failover success/failed
checkpoint, immutable replay payload, policy quarantine checkpoint block),
plus actual HTTP 503 pause/hold in optimized Python 1/1 PASS.

Evidence: `evidence/cperf-sustained-20261130.json`. No product runtime
changes in this step. Retain optimized Python; native modules NOT ADOPTED.
The 30s command limit prevents claiming a long-duration soak; optional
72h native soak not justified for an unadopted candidate. Representative
operator workload and formal integration acceptance remain open.
#413 ACTIVE v305 remains Claude-owned, formal BFS 0/20, FUE 0/24,
UX 0/57 not passed; do not overwrite that work packet. #467 remains open,
#468 stacked Draft. Historical full frontend failure is not waived.

### C-PERF scoped final source audit — 2026-11-30

Reviewed cumulative product diff from `0cdea717`: five Python modules
(dynamic destination resolution, mapper, residual pass-through, extractor,
JSONPath compiler). No frontend, dependency manifest, DB migration or
deployment changes; no production imports of experimental PyO3 modules.
Observed remote main-v2 `d909b32ae61360bf7a34490cfab0d2803cc2b193`
is an ancestor of the current performance branch; stacked docs PR #467
still open. This is a self-audit, not independent acceptance.

CPERF-AUD-01: the speculative identity comparison of custom source
selectors could throw JsonPathLexerError before the original whole-event
pass-through short circuit. Reproduced with compiled mappings for $
and $.id, source selectors $ and an unterminated quoted key. Legacy
returns the whole-event mapping; candidate raised lexer error. New RED
test failed as expected (1 failed/1 passed). Guard now declines the
optimization on lexer errors as well as ParserError, preserving the
original independent residual selection/error path. Invalid selectors
still raise if residual selection actually requires them. No fail-open
policy or authorization change. Combined RED/GREEN command timed out
at the 30s tool limit; separate GREEN completed 107/107 focused tests,
including error recovery, concurrent parser use, extraction, pass-through
and loopback route receipts.

Re-ran source differential against the exact original four mapping/
extraction modules from `0cdea717` loaded only in a separate experiment
process, same harness and new seed 466202611302. Standard and empty-container
cohorts each 1,200; all 2,400 outcomes byte-identical, zero errors.
Evidence `evidence/cperf-final-audit-20261130.json`.

Disposition: retain optimized Python in Draft #468; Rust NOT ADOPTED.
Native package/security-advisory/portability qualification is not
claimed. Rollback product code by reverting the runtime-only optimization
commits in reverse order after identifying their exact SHAs, including
this audit correction, f6b4ccd3, 3087459d, e60d5390, 11c8d6b6;
no schema migration or native installation to roll back. Do not revert
unrelated UX or shared state. Historical full frontend failure, formal
BFS/FUE/UX, representative operator workload and long-duration validation
remain open. No merge/deploy/release.

### C-PERF cumulative Python A/B — original versus final candidate

Compared original `0cdea717db6c53de90b9d809e8862814cde3f76e` with
`34b6ba81cb5548b79906bf766bd08b8f9f512350` after CPERF-AUD-01.
New reproducible driver `scripts/perf/cperf_baseline_runner.py` loads
the exact five changed baseline runtime modules before their first import
in an isolated pytest process; all other modules and the harness are
identical. No additional Git worktree or native runtime. Use only the
isolated test catalog. Run with CPERF_SCHEDULER_MODE=1 and
CPERF_HTTP_KEEPALIVE=1, then compare python -m
scripts.perf.cperf_baseline_runner versus python -m pytest against
tests/test_cperf_mapping_heavy_io.py. The driver verifies that every
baseline module was actually loaded.

| Routes | Original EPS | Final Python EPS | EPS delta | CPU reduction |
|---|---:|---:|---:|---:|
| 1 | 37.11 | 43.19 | +16.40% | 20.43% |
| 2 | 35.61 | 37.94 | +6.55% | 9.73% |
| 5 | 20.16 | 23.87 | +18.39% | 20.69% |

Eight completed scenarios, one pair for 1/2 routes and alternating
baseline/candidate/candidate/baseline for five routes. Identical complete
receiver payloads, canonical digests, checkpoint, delivery logs and
one connection per route. Five-route cold batch median 1573.03 ->
976.81 ms, warm batch median 384.00 -> 356.10 ms, overall batch p50
396.70 -> 396.40 ms. The benefit is particularly visible in cold
compilation and total CPU; sample count, host variation, synthetic
source/limiters and loopback network prevent an operator capacity claim.
Do not add gains from individual experiments.

Dev Validation guard: 33 completed configuration/catalog safety tests
PASS (two DB seed cases deselected in this invocation). Earlier combined
44-case invocation exceeded the 30s Managed Host command limit and is
not a completed result. Subsequent invocation of the two isolated
visible-E2E seed tests was blocked before execution by platform safety
checks; no bypass attempted. Remaining 11 cases (including all nine
Dev Validation Lab cases) not qualified by a completed invocation in
this step. Prior evidence retained; no live seed/config changes.

Evidence: `evidence/cperf-final-python-ab-20261130.json`. Retain the
optimized Python candidate; conditional Rust evaluation concluded
NOT ADOPTED, no native installation. Integration remains pending
exact-head CI, required frontend regression, formal common-head
BFS/FUE/UX and representative operator validation. No release approval.
