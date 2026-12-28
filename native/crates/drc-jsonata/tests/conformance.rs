//! Differential conformance tests for drc-jsonata.
//!
//! The fixtures under `tests/conformance/` record the outcome of the reference
//! engine drc-jsonata replaces (jsonata-python 0.7.2) for:
//!
//! * every case of the official jsonata-js test suite (`suite.json`, vendored
//!   under the MIT license, see `LICENSE-jsonata-js`), and
//! * every JSONata expression used by this repository, applied to sample
//!   events (`repo_corpus.json`).
//!
//! Each Rust outcome must equal the recorded reference outcome: the same JSON
//! result (compared as compact JSON text, which keeps int/float and big-int
//! distinctions), `undefined`, or the same error code and message. Known,
//! documented differences are listed in [`KNOWN_DIFFERENCES`] with a reason.
//! Set `DRC_JSONATA_CONFORMANCE_VERBOSE=1` to print every mismatch.
//! Regenerate the fixtures with `tests/conformance/generate_fixtures.py`.

use std::collections::BTreeMap;
use std::time::Duration;

use drc_core::Value;
use drc_core::json::{dumps_compact, parse};
use drc_jsonata::{EvalOptions, Expression, JsonataError};

/// Cases whose drc-jsonata outcome intentionally differs from jsonata-python.
/// Each entry is a case id (or id prefix ending in `*`) and the reason.
const KNOWN_DIFFERENCES: &[(&str, &str)] = &[
    (
        "flattening/large[*",
        "jsonata-python exceeds the case's 10 s time limit (D1012); drc-jsonata completes in time",
    ),
    (
        "function-encodeUrl/case002",
        "lone UTF-16 surrogate: drc-jsonata strings are UTF-8, so the escape decodes to U+FFFD",
    ),
    (
        "function-encodeUrlComponent/case002",
        "lone UTF-16 surrogate: drc-jsonata strings are UTF-8, so the escape decodes to U+FFFD",
    ),
    (
        "function-length/case004",
        "surrogate-pair escapes form one character in drc-jsonata, two code points in Python",
    ),
    (
        "function-length/characters[*",
        "surrogate-pair escapes form one character in drc-jsonata, two code points in Python",
    ),
    (
        "function-substring/characters[2]",
        "surrogate-pair escapes form one character in drc-jsonata, two code points in Python",
    ),
    (
        "function-tomillis/parseDateTime[68]",
        "invalid regex built from the picture: same error class, message from the Rust regex engine",
    ),
    (
        "regex/case022",
        "a lazy pattern after an empty match: Python 3.7+ retries for a non-empty match at the same \
         position, drc-jsonata resumes at the next character",
    ),
];

#[derive(Debug, Clone, PartialEq)]
enum Outcome {
    Result(String),
    Undefined,
    Error {
        code: String,
        message: String,
        position: Option<i64>,
    },
    Skip(String),
}

fn reference_outcome(value: &Value) -> Outcome {
    if let Some(reason) = value.get("skip").and_then(Value::as_str) {
        return Outcome::Skip(reason.to_owned());
    }
    if value.get("undefined").is_some() {
        return Outcome::Undefined;
    }
    if let Some(err) = value.get("error") {
        // jsonata-python reports an unknown location as -1.
        let position = match err.get("position") {
            Some(Value::Int(p)) if *p >= 0 => Some(*p),
            _ => None,
        };
        return Outcome::Error {
            code: err
                .get("code")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_owned(),
            message: err
                .get("message")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_owned(),
            position,
        };
    }
    if let Some(digest) = value.get("result_digest").and_then(Value::as_str) {
        let bytes = match value.get("result_bytes") {
            Some(Value::Int(n)) => *n,
            _ => -1,
        };
        return Outcome::Result(format!("<{bytes} bytes, fnv1a64 {digest}>"));
    }
    let result = value.get("result").expect("reference outcome has a result");
    Outcome::Result(dumps_compact(result).expect("reference result serializes"))
}

/// Results above this size are compared by digest (see `generate_fixtures.py`).
const MAX_INLINE_RESULT_BYTES: usize = 65536;

fn fnv1a64(data: &[u8]) -> u64 {
    data.iter().fold(0xcbf2_9ce4_8422_2325_u64, |h, b| {
        (h ^ u64::from(*b)).wrapping_mul(0x0000_0100_0000_01b3)
    })
}

fn result_text(text: String) -> String {
    if text.len() > MAX_INLINE_RESULT_BYTES {
        format!(
            "<{} bytes, fnv1a64 {:016x}>",
            text.len(),
            fnv1a64(text.as_bytes())
        )
    } else {
        text
    }
}

fn rust_outcome(expr: &str, data: &Value, options: &EvalOptions) -> Outcome {
    let error = |e: JsonataError| Outcome::Error {
        code: e.code,
        message: e.message,
        position: e.position.and_then(|p| i64::try_from(p).ok()),
    };
    let compiled = match Expression::compile(expr) {
        Ok(c) => c,
        Err(e) => return error(e),
    };
    match compiled.evaluate_with(data, options) {
        Ok(None) => Outcome::Undefined,
        Ok(Some(v)) => match dumps_compact(&v) {
            Ok(s) => Outcome::Result(result_text(s)),
            Err(e) => Outcome::Result(format!("<unserializable: {}>", e.0)),
        },
        Err(e) => error(e),
    }
}

/// Functions whose results legitimately differ between runs.
fn is_nondeterministic(expr: &str) -> bool {
    ["$random", "$shuffle", "$now(", "$millis("]
        .iter()
        .any(|f| expr.contains(f))
}

fn known_difference(id: &str) -> Option<&'static str> {
    KNOWN_DIFFERENCES.iter().find_map(|(pattern, reason)| {
        let hit = match pattern.strip_suffix('*') {
            Some(prefix) => id.starts_with(prefix),
            None => id == *pattern,
        };
        hit.then_some(*reason)
    })
}

struct Case {
    id: String,
    expr: String,
    data: Value,
    options: EvalOptions,
    reference: Outcome,
    js: Option<Value>,
}

#[derive(Default)]
struct Tally {
    total: usize,
    matched: usize,
    skipped: Vec<String>,
    slow: Vec<String>,
    known: BTreeMap<&'static str, Vec<String>>,
    position_only: Vec<String>,
    mismatches: Vec<String>,
    js_total: usize,
    js_matched: usize,
}

fn js_matches(js: &Value, outcome: &Outcome) -> bool {
    if let Some(code) = js.get("code") {
        return matches!(outcome, Outcome::Error { code: c, .. } if Some(c.as_str()) == code.as_str());
    }
    if js.get("undefined").is_some() {
        return *outcome == Outcome::Undefined;
    }
    match (js.get("result"), outcome) {
        (Some(expected), Outcome::Result(actual)) => {
            // jsonata-js has a single number type; compare numerically equal JSON.
            let actual = parse(actual).expect("rust result parses");
            json_numeric_eq(expected, &actual)
        }
        _ => false,
    }
}

fn json_numeric_eq(a: &Value, b: &Value) -> bool {
    let num = |v: &Value| match v {
        Value::Int(i) => Some(*i as f64),
        Value::Float(f) => Some(*f),
        Value::BigInt(s) => s.parse::<f64>().ok(),
        _ => None,
    };
    match (a, b) {
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y.iter()).all(|(p, q)| json_numeric_eq(p, q))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len()
                && x.iter()
                    .all(|(k, v)| y.get(k).is_some_and(|w| json_numeric_eq(v, w)))
        }
        _ => match (num(a), num(b)) {
            (Some(p), Some(q)) => p == q,
            _ => a.py_eq(b) && a.type_name() == b.type_name(),
        },
    }
}

fn run_cases(cases: Vec<Case>) -> Tally {
    let workers = std::thread::available_parallelism().map_or(2, |n| n.get().min(4));
    let chunk = cases.len().div_ceil(workers).max(1);
    let results: Vec<(usize, Outcome, Duration)> = std::thread::scope(|scope| {
        let handles: Vec<_> = cases
            .chunks(chunk)
            .enumerate()
            .map(|(ci, part)| {
                scope.spawn(move || {
                    part.iter()
                        .enumerate()
                        .map(|(i, case)| {
                            let started = std::time::Instant::now();
                            let outcome = rust_outcome(&case.expr, &case.data, &case.options);
                            (ci * chunk + i, outcome, started.elapsed())
                        })
                        .collect::<Vec<_>>()
                })
            })
            .collect();
        handles
            .into_iter()
            .flat_map(|h| h.join().expect("worker panicked"))
            .collect()
    });

    let mut tally = Tally::default();
    for (index, rust, elapsed) in results {
        let case = &cases[index];
        if elapsed > Duration::from_secs(5) {
            tally.slow.push(format!("{} took {elapsed:?}", case.id));
        }
        tally.total += 1;
        if let Some(js) = &case.js {
            tally.js_total += 1;
            if js_matches(js, &rust) {
                tally.js_matched += 1;
            }
        }
        if matches!(case.reference, Outcome::Skip(_)) {
            tally
                .skipped
                .push(format!("{}: {}", case.id, summarize(&rust)));
            continue;
        }
        let equal = match (&case.reference, &rust) {
            (Outcome::Result(_), Outcome::Result(_)) if is_nondeterministic(&case.expr) => true,
            (
                Outcome::Error {
                    code: c1,
                    message: m1,
                    position: p1,
                },
                Outcome::Error {
                    code: c2,
                    message: m2,
                    position: p2,
                },
            ) if c1 == c2 && m1 == m2 => {
                if p1 != p2 {
                    tally
                        .position_only
                        .push(format!("{}: python {p1:?} rust {p2:?}", case.id));
                }
                true
            }
            (a, b) => a == b,
        };
        if equal {
            tally.matched += 1;
        } else if let Some(reason) = known_difference(&case.id) {
            tally.known.entry(reason).or_default().push(case.id.clone());
        } else {
            tally.mismatches.push(format!(
                "{}\n    expr: {}\n    python: {:?}\n    rust:   {:?}",
                case.id, case.expr, case.reference, rust
            ));
        }
    }
    tally
}

fn summarize(outcome: &Outcome) -> String {
    match outcome {
        Outcome::Result(text) if text.len() > 80 => format!("a result of {} bytes", text.len()),
        Outcome::Result(text) => format!("result {text}"),
        Outcome::Undefined => "undefined".to_owned(),
        Outcome::Error { code, message, .. } => format!(
            "error {code}: {}",
            message.chars().take(120).collect::<String>()
        ),
        Outcome::Skip(reason) => reason.clone(),
    }
}

fn report(name: &str, tally: &Tally) {
    let known: usize = tally.known.values().map(Vec::len).sum();
    println!(
        "{name}: {} cases, {} match jsonata-python, {} known differences, {} unexplained, {} skipped \
         (reference engine did not finish)",
        tally.total,
        tally.matched,
        known,
        tally.mismatches.len(),
        tally.skipped.len()
    );
    for s in &tally.skipped {
        println!("  reference did not finish, drc-jsonata gave {s}");
    }
    for s in &tally.slow {
        println!("  slow: {s}");
    }
    if tally.js_total > 0 {
        println!(
            "{name}: {} / {} cases match the jsonata-js expectation",
            tally.js_matched, tally.js_total
        );
    }
    println!(
        "{name}: {} errors match except for the reported position",
        tally.position_only.len()
    );
    for (reason, ids) in &tally.known {
        println!("  known ({}): {reason}: {}", ids.len(), ids.join(", "));
    }
    let verbose = std::env::var_os("DRC_JSONATA_CONFORMANCE_VERBOSE").is_some();
    let shown = if verbose {
        tally.mismatches.len()
    } else {
        tally.mismatches.len().min(40)
    };
    for m in &tally.mismatches[..shown] {
        println!("MISMATCH {m}");
    }
    if verbose {
        for p in &tally.position_only {
            println!("POSITION {p}");
        }
    }
}

fn load(name: &str) -> Value {
    let path = format!("{}/tests/conformance/{name}", env!("CARGO_MANIFEST_DIR"));
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("read {path}: {e}"));
    parse(&text).unwrap_or_else(|e| panic!("parse {path}: {e:?}"))
}

fn options_for(case: &Value) -> EvalOptions {
    let mut options = EvalOptions::default();
    if let Some(Value::Object(bindings)) = case.get("bindings") {
        options.bindings = bindings
            .iter()
            .map(|(k, v)| (k.to_string(), v.clone()))
            .collect();
    }
    if let Some(Value::Int(ms)) = case.get("timelimit") {
        options.timeout = Some(Duration::from_millis(u64::try_from(*ms).unwrap_or(0)));
    }
    if let Some(Value::Int(depth)) = case.get("depth") {
        options.max_depth = usize::try_from(*depth).ok();
    }
    options
}

fn collect(fixture: &Value, datasets: Option<&Value>) -> Vec<Case> {
    let cases = fixture
        .get("cases")
        .and_then(Value::as_array)
        .expect("fixture has cases");
    cases
        .iter()
        .map(|case| {
            let data = match (
                case.get("data"),
                case.get("dataset").and_then(Value::as_str),
            ) {
                (Some(d), _) => d.clone(),
                (None, Some(name)) => datasets
                    .and_then(|d| d.get(name))
                    .cloned()
                    .unwrap_or_else(|| panic!("unknown dataset {name}")),
                (None, None) => Value::Null,
            };
            Case {
                id: case
                    .get("id")
                    .and_then(Value::as_str)
                    .expect("case id")
                    .to_owned(),
                expr: case
                    .get("expr")
                    .and_then(Value::as_str)
                    .expect("case expr")
                    .to_owned(),
                data,
                options: options_for(case),
                reference: reference_outcome(case.get("python").expect("python outcome")),
                js: case.get("js").cloned(),
            }
        })
        .collect()
}

#[test]
fn jsonata_js_suite_matches_jsonata_python() {
    let fixture = load("suite.json");
    let cases = collect(&fixture, fixture.get("datasets"));
    assert!(cases.len() > 1500, "suite fixture is incomplete");
    let tally = run_cases(cases);
    report("jsonata-js suite", &tally);
    assert!(
        tally.mismatches.is_empty(),
        "{} unexplained differences",
        tally.mismatches.len()
    );
}

#[test]
fn repository_expressions_match_jsonata_python() {
    let fixture = load("repo_corpus.json");
    let cases = collect(&fixture, None);
    assert!(!cases.is_empty());
    let tally = run_cases(cases);
    report("repository corpus", &tally);
    assert!(
        tally.mismatches.is_empty(),
        "{} unexplained differences",
        tally.mismatches.len()
    );
}
