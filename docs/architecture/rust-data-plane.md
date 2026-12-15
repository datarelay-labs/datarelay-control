# Rust Data Plane

**Role:** Derived architecture explanation of the runtime data plane. It does not create product scope; authority is the Product Charter, the Master WBS C-PERF entry (amended 2026-11-27) and the current specs listed in [`source-of-truth-index.md`](source-of-truth-index.md).
**Status:** Implemented on the Rust data-plane feature branch; pending review and CI. Not merged, not deployed, not released.
**Decision:** Owner instruction of 2026-11-27 (roadmap #354, tracker #466): migrate the CPU-heavy runtime data plane from Python to Rust as an actual migration, with no dual runtime path. This supersedes the earlier "conditional fast-anything/Rust PoC" framing.

## 1. Python / Rust split

| Layer | Language | Owns |
|---|---|---|
| Control plane | Python | API, UI integration, configuration resolution and validation, RBAC, governance, persistence (DB, identity vault), logging, HMAC key derivation, scheduling (`stream_runner`), Route orchestration (`route_stage`), delivery transport I/O |
| Data plane | Rust | Every stage that reads or rewrites event payloads: ingest decoding, extraction, mapping, transforms, enrichment, expressions, sensitive detection, protection, AI-policy payload conditions, classification stamping, delivery formatting, route bookkeeping, schema path walking |

The delivery model is unchanged: **One Stream → Many Routes → Many Destinations**, Route Processing only. There is no Python fallback and no flag that selects an engine; rollback is a previous release image, as for any other runtime change.

The native code is first-party and built from this repository. It is not package-supplied executable content, so the Product Charter rule against executing Marketplace package code in-process does not apply.

## 2. Crate map (`native/`)

Cargo workspace, toolchain pinned in `native/rust-toolchain.toml` (Rust 1.100.0), `unsafe_code = "deny"` workspace-wide.

| Crate | Responsibility |
|---|---|
| `drc-core` | `Value` model (exact integers including big integers, copy-on-write containers, opaque handles for non-JSON Python objects) and a JSON codec that produces CPython-identical output |
| `drc-jsonpath` | JSONPath compatible with the jsonpath-ng dialect persisted in mapping configuration (compile-time validation with the same grammar rules) |
| `drc-jsonata` | Full JSONata engine following jsonata-python 0.7.2 / jsonata-js 2.x semantics; vendored conformance suite |
| `drc-regex` | Python `re`-compatible regex translated onto `fancy-regex`, with a backtracking limit |
| `drc-plane` | Event extraction, basic/advanced field mapping, field transform rules, full-event regex/JSONata mapping, unknown-field pass-through, enrichment (static, calculated, lookup, conditional, normalize, jsonata, regex_extract; override policies), safe expression language, payload safety |
| `drc-protect` | Protection paths and modes (mask, partial, HMAC-SHA256 hash, tokenization, drop), sensitive-data detection (path rules, pattern rules, findings), AI-policy regex/keyword conditions |
| `drc-py` | PyO3 0.30 `abi3-py312` extension `datarelay_dataplane._native`: bindings, delivery formatters (message prefix, compact event JSON, RFC 5424 messages, webhook bodies), route bookkeeping (delivery fingerprints, checkpoint anchor, classification stamping, dedup keys, transport metadata, batch copies), JSON/NDJSON ingest decoding, schema observation path walking |

Packaging: `datarelay-dataplane` wheel built by maturin from `native/crates/drc-py`.

## 3. Boundary rules

- **Single import point.** Application code imports the extension only through `app/runtime/dataplane.py`. No other module imports `datarelay_dataplane`.
- **One crossing per batch.** Runtime stages pass a whole event batch plus the resolved Route-stage configuration in one call and receive processed events (and per-event results/warnings) back.
- **Opaque round-trip.** Values outside the JSON data model (for example `datetime`, `Decimal`, `bytes`, tuples, scalar subclasses, strings containing lone surrogates) become opaque handles in a per-call side table and come back as the *same* Python object.
- **Error mapping.** At import, `app/runtime/dataplane.py` calls `configure_errors(ParserError, MappingError, EnrichmentError)` (`app/runtime/errors.py`). Rust failures are raised as:

  | Rust error kind | Python exception |
  |---|---|
  | Parser | `ParserError` |
  | Mapping | `MappingError` |
  | Enrichment | `EnrichmentError` |
  | Value (invalid argument) | `ValueError` |
  | Boundary conversion (non-string dict key, foreign opaque handle) | `TypeError` |
  | Nesting deeper than 1000 levels | `RecursionError` |

  Existing `except ParserError` / `except MappingError` / `except EnrichmentError` handlers therefore keep their behavior. If `configure_errors` was never called, failures surface as `RuntimeError`.
- **Validation uses the same compilers.** Configuration validation (Python) compiles regex, JSONata and enrichment expressions with the Rust compilers (`validate_regex`, `validate_jsonata`, `expression_syntax_error`, ...), so a configuration that validates is one the runtime can execute.

## 4. Python callers

| Python module | Native functions used |
|---|---|
| `app/runners/stream_runner.py`, `app/runtime/preview_service.py`, `app/runtime/pipeline_debug_service.py`, `app/runtime/stream_configuration_service.py`, `app/runtime/response_analysis.py`, `app/templates/inference/engine.py` | `extract_events` (preview also `BasicMapping`, `find_values`) |
| `app/runners/route_stage.py` | `shallow_copy_events`, `copy_transport_metadata` |
| `app/runners/stream_dedup.py` | `extract_dedup_keys`, `copy_json_value` |
| `app/mappers/mapper.py` | `BasicMapping`, `map_batch_with_results`, `map_batch_full_with_results`, `map_batch_full_strict`, `map_batch_transform_strict`, `map_event_with_transforms`, `extract_events`, `copy_json_value` |
| `app/mappers/full_event_mapping.py` | `apply_full_event_mapping`, `apply_full_event_regex_mapping`, `apply_full_event_jsonata_mapping`, `apply_field_transform_rules`, `evaluate_field_transform_rule` |
| `app/enrichers/rule_executor.py` | `enrich_batch`, `enrich_event`, `enrich_trace` |
| `app/enrichers/expression_evaluator.py` | `evaluate_calculated_expression`, `evaluate_condition_expression`, `evaluate_operator_expression`, `expression_syntax_error` |
| `app/enrichers/rule_validation.py`, `app/enrichers/field_paths.py` | `is_valid_field_path`, `get_field_value`, `has_field_value` and validation compilers |
| `app/enrichers/payload_safety.py` | `sanitize_delivery_event` |
| `app/sensitive_detection/path_rules.py`, `pattern_rules.py` | `SensitiveDetector`, `leaf_segment`, `evaluate_pattern_rules`, `email_pattern_match`, `pem_pattern_match` |
| `app/protection/engine.py`, `app/protection/modes.py` | `protect_events`, `parse_protection_path`, `collect_tokenization_targets`, `full_mask_value`, `partial_mask_value`, `hash_mask_value` |
| `app/protection/policy_engine.py` | `match_ai_policy_conditions` |
| `app/classification/field_keys.py` | `classification_level_values`, `stamp_classification_level` |
| `app/checkpoints/route_delivery_state.py` | `checkpoint_anchor`, `event_fingerprints` |
| `app/formatters/message_prefix.py`, `syslog_formatter.py`, `rfc5425_format.py` | `resolve_message_prefix`, `format_delivery_lines`, `compact_event_json`, `rfc5424_messages` |
| `app/delivery/webhook_sender.py` | `webhook_prefixed_body`, `json_dumps_bytes` |
| `app/pollers/http_poller.py`, `app/runners/webhook_receiver.py`, `app/runners/ai_proxy_receiver.py`, `app/sources/adapters/s3_object_polling.py`, `remote_file_polling.py` | `json_loads`, `json_loads_many` |
| `app/schema_observation/path_walker.py`, `occurrence_tracking.py` | `collect_event_field_paths`, `collect_field_paths`, `field_occurrences` |
| `app/http/shared_request_builder.py`, `app/runtime/incremental_fetch.py`, `app/schema_drift_policy/path_resolve.py`, `app/connectors/session_login_template.py`, `app/runtime/copy_utils.py` | `find_values`, `extract_one`, `copy_json_value` |

The authoritative list of exported functions is `__all__` in `app/runtime/dataplane.py`.

Removed Python implementations: `app/parsers/jsonpath_parser.py`, `app/parsers/event_extractor.py`, `app/mappers/pass_through.py`, `app/enrichers/lookup_tables.py`, `app/protection/field_drop.py`, `app/protection/field_path_parser.py`, and the Python bodies of the replaced functions. `jsonata-python` and `jsonpath-ng` are no longer runtime requirements.

## 5. Security properties

- **Memory safety.** `unsafe_code` is denied across the workspace.
- **Route isolation.** Events are copy-on-write trees; one Route's mapping, enrichment or protection never mutates another Route's events or checkpoint copies.
- **Protection fails closed.** Ambiguous legacy dotted protection paths are refused rather than guessed. Key material stays in Python: the control plane derives the per-stream HMAC key and owns identity-vault persistence; Rust only applies the keyed hash/tokenization.
- **AI-policy conditions fail closed.** A regex condition that exhausts the backtracking budget counts as a match, so the strictest configured action still applies.
- **Bounded regex.** `drc-regex` stops at 1,000,000 backtracking steps per search; field transforms report `REGEX_EVALUATION_LIMIT` instead of hanging (Python `re` had no limit).
- **Bounded JSONata.** Each evaluation has a wall-clock timeout (`D1012`, default 10 s), an optional depth limit (`D1011`) and a stack guard that reports runaway recursion as `RecursionError` instead of overflowing the thread stack.
- **Bounded nesting.** Conversion and the value codec reject containers nested deeper than 1000 levels.

## 6. Build and test

See [`docs/development/native-dataplane-build.md`](../development/native-dataplane-build.md) for prerequisites, install paths (requirements, Docker builder stage, offline package), commands and CI. Summary:

- `pip install -r requirements.txt` builds the extension from `./native/crates/drc-py` (needs rustup for source installs).
- `docker/Dockerfile.api` and `docker/Dockerfile.pytest-runner` build the wheel in a Rust stage; the runtime image has no toolchain.
- `bash scripts/native/check-workspace.sh` (fmt, clippy `-D warnings`, tests), `bash scripts/native/build-wheel.sh --smoke`, `python3 scripts/native/license-inventory.py --check`.
- CI: `.github/workflows/native-dataplane.yml`; release-gate scenarios `RUST-NATIVE-WORKSPACE` and `RUST-NATIVE-DATAPLANE-PACKAGING` in `.engineering/tests.yaml`.
- Native Linux runtime E2E: `e2e/native-runtime/run-native-runtime-e2e.sh` (scenario `E2E-NATIVE-RUNTIME`) runs the product from a venv with the wheel installed, against its own PostgreSQL cluster, and verifies delivered bytes on every route; `--compare-with` diffs against a run of the pre-migration code.
- Production and customer installs target Native Linux (Python venv + `datarelay-dataplane` wheel). The Docker builder stages are kept for development and CI only; production Docker images and offline Docker packaging were not part of this verification and are not being extended.

## 7. Known behavior differences

Intentional and documented; everything else is expected to match the replaced Python behavior.

| Area | Previous Python behavior | Rust data plane |
|---|---|---|
| Regex compile errors | Python `re` error text | Error text comes from the Rust regex engine |
| Pathological regex | Could run unbounded | Backtracking limit → `REGEX_EVALUATION_LIMIT`; fails closed in AI policy |
| JSONata string functions with lone UTF-16 surrogates | Python strings kept lone surrogates | Lone surrogates become U+FFFD |
| Non-string dict keys in event payloads | Handled per stage by Python code | `TypeError` (`event keys must be strings`) at the boundary |
| Regex Unicode classes | Python `re` Unicode tables | `\w`/`\s` differ for a few code points (for example U+0345); `\B` can match an empty string |
| Regex with IGNORECASE or ASCII flags | `\N{name}` escapes accepted | `\N{name}` escapes are rejected (as are the Rust-only `\p{}`, `\k<>` and `(?<name>` forms); case folding follows CPython 3.12 tables |
| Regex IGNORECASE character sets with characters outside the BMP | Depended on the CPython 3.12 patch release: 3.12.0-3.12.7 (Ubuntu 24.04 ships 3.12.3) never matched an upper-case non-BMP literal in a multi-item set (`[\U00010400x]` did not match U+10400) and, with the ASCII flag, matched ranges reaching past the BMP by Unicode upper case; 3.12.8+ (`python:3.12-bookworm`) and 3.13.1+ fixed both (gh-126505) | The corrected 3.12.8+/3.13.1+ semantics on every runtime |

## 8. Verification results

> To be filled in from exact-HEAD evidence. Do not report results from another HEAD, a skipped run or a microbenchmark as PASS.

| Check | Exact HEAD | Result | Evidence |
|---|---|---|---|
| `RUST-NATIVE-WORKSPACE` (fmt, clippy, cargo test) | _TBD_ | _TBD_ | _TBD_ |
| `RUST-NATIVE-DATAPLANE-PACKAGING` (wheel, smoke import, licenses) | _TBD_ | _TBD_ | _TBD_ |
| JSONata conformance suite | _TBD_ | _TBD_ | _TBD_ |
| Backend full test (`./scripts/test/run-backend-full.sh`) | _TBD_ | _TBD_ | _TBD_ |
| CI `native-dataplane.yml` / `docker-validate.yml` | _TBD_ | _TBD_ | _TBD_ |
| C-PERF-4 throughput/resource before/after (EPS, p50/p95/p99, CPU per event, memory) | _TBD_ | _TBD_ | _TBD_ |
| Browser Feature Scenario Reconciliation / Full User E2E | _TBD_ | _TBD_ | _TBD_ |
