# C-PERF-3R experimental native copy kernel

Goal: measure the incremental benefit of copying JSON dict/list containers in Rust
with PyO3 while retaining Python scalar objects and exact values.
Non-goals: runtime adoption, a second pipeline, production deployment, new public API,
data migrations, changes to policy, security or delivery semantics.
The experiment runs only in isolated benchmark/test processes, against existing
synthetic Route Processing workloads. No shared database or user data.
Unsupported shapes and excessive depth fall back to the original Python contract;
native errors propagate. A native result is never used by the installed product.
Adoption requires independent correctness and actual transport/DB and operator
qualification, dependency/license/security review, packaging and rollback.

Build as the development account with the pinned Cargo.lock:
```sh
cargo build --release --locked --manifest-path scripts/perf/rust_copy_poc/Cargo.toml
```

## Second candidate: residual projection

Keep Python JSONPath parsing, matching, first-match identity and error
handling. Only the construction of an isolated residual JSON object from
already normalized, concrete selected paths is evaluated natively. The
candidate uses a path trie and preserves original array indexes, untouched
empty containers, key order and scalar identity. Unsupported inputs fall
back to Python; no public contract, persistence, authorization or deployed
runtime changes. Compare residual-only and combined modes independently.
