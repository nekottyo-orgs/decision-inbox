//! `cue-core-adapter`: one JSON request on stdin, one JSON response on stdout.
//!
//! This binary is the only place in `core-rs` that does I/O. It only decodes
//! the request, calls pure `cue-core` functions and serialises the result. No
//! clock, database, subprocess or UUID access happens here either.

use std::io::Read;

use base64::{engine::general_purpose::STANDARD, read::DecoderReader};
use cue_core::{
    check_due_info, commit_check_run, parse_check_jsonl, select_due_checks, CheckRow,
    CommitCheckRunInput, CommitError, DueCheck, DueError, OpenTask, CHECK_STDOUT_LIMIT,
};
use serde::{
    de::{self, IgnoredAny, Visitor},
    Deserialize,
};
use serde_json::{json, Value};

/// Maximum request size accepted on stdin (1 MiB).
///
/// Legitimate requests are small: `parse_events` carries at most
/// `CHECK_STDOUT_LIMIT` (64 KiB) of base64-encoded stdout (~88 KiB),
/// `due_info` carries one row (~1 KiB), and `select_due` carries the
/// configured checks snapshot (typically tens of rows). Capping stdin at
/// 1 MiB leaves ample headroom for large `select_due` snapshots while
/// preventing unbounded memory allocation on malformed input.
const MAX_STDIN_BYTES: usize = 1024 * 1024;

#[derive(Debug)]
struct AdapterError {
    code: &'static str,
    message: String,
}

impl AdapterError {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }

    fn invalid_request(error: serde_json::Error) -> Self {
        Self::new("invalid_request", error.to_string())
    }
}

/// Deserialize a JSON number literal into a finite `f64`.
///
/// Because `cue-core` enables `serde_json`'s `arbitrary_precision` feature in
/// the workspace, deserialising through `serde_json::Value` would accept
/// out-of-range numbers (`1e400` -> `INFINITY`) and the internal
/// `{"$serde_json::private::Number": ...}` representation. Deserialising
/// directly from the JSON text via `f64::deserialize` restricts input to
/// actual JSON number literals in finite `f64` range, and the explicit
/// `is_finite()` guard fails closed if a non-finite float ever appears.
fn deserialize_finite_f64<'de, D>(deserializer: D) -> Result<f64, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let value = f64::deserialize(deserializer)?;
    if !value.is_finite() {
        return Err(serde::de::Error::custom("number must be finite"));
    }
    Ok(value)
}

#[derive(Debug, Deserialize)]
struct RequestHeader {
    #[serde(default)]
    op: Option<String>,
    #[serde(default)]
    schema: Option<IgnoredAny>,
    #[serde(default)]
    run: Option<IgnoredAny>,
}

#[derive(Debug, Deserialize)]
struct DifftestRunCaseRequest {
    schema: i64,
    #[serde(default)]
    tick: Option<DifftestTickInput>,
    run: DifftestRunInput,
    checks: Vec<DifftestCheckInput>,
    open_tasks: Vec<DifftestOpenTaskInput>,
}

#[derive(Debug, Deserialize, Default)]
struct DifftestTickInput {
    #[serde(default)]
    started_at: Option<String>,
}

#[derive(Debug, Deserialize)]
struct DifftestRunInput {
    check_name: String,
    #[serde(default)]
    started_at: Option<String>,
    #[serde(default)]
    finished_at: Option<String>,
    #[serde(default)]
    exit_code: Option<i64>,
    aborted: bool,
    #[serde(default)]
    stdout_excerpt: Option<String>,
    #[serde(default)]
    stderr_excerpt: Option<String>,
    #[serde(default, deserialize_with = "deserialize_clock_anomaly")]
    clock_anomaly: bool,
    #[serde(default)]
    fidelity: DifftestFidelityInput,
}

#[derive(Debug, Deserialize, Default)]
struct DifftestFidelityInput {
    #[serde(default, deserialize_with = "deserialize_timed_out")]
    timed_out: bool,
}

#[derive(Debug, Deserialize)]
struct DifftestCheckInput {
    name: String,
    #[serde(default)]
    skill: String,
    fault_threshold: i64,
    fault_count: i64,
}

#[derive(Debug, Deserialize)]
struct DifftestOpenTaskInput {
    #[serde(default)]
    task_id: Option<String>,
    #[serde(default)]
    check_name: Option<String>,
    kind: String,
    #[serde(default)]
    dedup_key: String,
    #[serde(default = "default_todo")]
    lane: String,
}

fn default_todo() -> String {
    "todo".to_string()
}

fn deserialize_timed_out<'de, D>(deserializer: D) -> Result<bool, D::Error>
where
    D: serde::Deserializer<'de>,
{
    struct TimedOutVisitor;

    impl<'de> Visitor<'de> for TimedOutVisitor {
        type Value = bool;

        fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
            formatter.write_str("a boolean, null, or \"inferred\"")
        }

        fn visit_bool<E: de::Error>(self, value: bool) -> Result<Self::Value, E> {
            Ok(value)
        }

        fn visit_unit<E: de::Error>(self) -> Result<Self::Value, E> {
            Ok(false)
        }

        fn visit_str<E: de::Error>(self, value: &str) -> Result<Self::Value, E> {
            if value == "inferred" {
                Ok(true)
            } else {
                Err(de::Error::invalid_value(
                    de::Unexpected::Str(value),
                    &self,
                ))
            }
        }
    }

    deserializer.deserialize_any(TimedOutVisitor)
}

fn deserialize_clock_anomaly<'de, D>(deserializer: D) -> Result<bool, D::Error>
where
    D: serde::Deserializer<'de>,
{
    struct ClockAnomalyVisitor;

    impl<'de> Visitor<'de> for ClockAnomalyVisitor {
        type Value = bool;

        fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
            formatter.write_str("a boolean or 0/1 integer")
        }

        fn visit_bool<E: de::Error>(self, value: bool) -> Result<Self::Value, E> {
            Ok(value)
        }

        fn visit_u64<E: de::Error>(self, value: u64) -> Result<Self::Value, E> {
            match value {
                0 => Ok(false),
                1 => Ok(true),
                _ => Err(de::Error::invalid_value(
                    de::Unexpected::Unsigned(value),
                    &self,
                )),
            }
        }

        fn visit_i64<E: de::Error>(self, value: i64) -> Result<Self::Value, E> {
            match value {
                0 => Ok(false),
                1 => Ok(true),
                _ => Err(de::Error::invalid_value(
                    de::Unexpected::Signed(value),
                    &self,
                )),
            }
        }
    }

    deserializer.deserialize_any(ClockAnomalyVisitor)
}

#[derive(Debug, Deserialize)]
struct ParseEventsRequest {
    stdout_b64: String,
}

#[derive(Debug, Deserialize)]
struct RowInput {
    #[serde(deserialize_with = "deserialize_finite_f64")]
    interval: f64,
    #[serde(default)]
    last_started: Option<String>,
    #[serde(default)]
    last_actual_started_at: Option<String>,
    #[serde(default)]
    last_outcome: Option<String>,
}

#[derive(Debug, Deserialize)]
struct DueInfoRequest {
    #[serde(deserialize_with = "deserialize_finite_f64")]
    tick_started_ts: f64,
    row: RowInput,
}

#[derive(Debug, Deserialize)]
struct SelectDueRequest {
    #[serde(deserialize_with = "deserialize_finite_f64")]
    tick_started_ts: f64,
    #[serde(default)]
    checks: Vec<SelectRowInput>,
}

#[derive(Debug, Deserialize)]
struct SelectRowInput {
    name: String,
    #[serde(deserialize_with = "deserialize_finite_f64")]
    interval: f64,
    #[serde(default)]
    last_started: Option<String>,
    #[serde(default)]
    last_actual_started_at: Option<String>,
    #[serde(default)]
    last_outcome: Option<String>,
    #[serde(default)]
    toml_order: i64,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default = "default_true")]
    toml_enabled: bool,
}

fn default_true() -> bool {
    true
}

impl RowInput {
    fn into_check_row(self) -> CheckRow {
        CheckRow {
            name: String::new(),
            interval: self.interval,
            last_started: self.last_started,
            last_actual_started_at: self.last_actual_started_at,
            last_outcome: self.last_outcome,
            toml_order: 0,
            enabled: true,
            toml_enabled: true,
        }
    }
}

impl SelectRowInput {
    fn into_check_row(self) -> CheckRow {
        CheckRow {
            name: self.name,
            interval: self.interval,
            last_started: self.last_started,
            last_actual_started_at: self.last_actual_started_at,
            last_outcome: self.last_outcome,
            toml_order: self.toml_order,
            enabled: self.enabled,
            toml_enabled: self.toml_enabled,
        }
    }
}

fn read_bounded<R: Read>(reader: R, limit: usize) -> Result<String, String> {
    let mut buf = Vec::new();
    reader
        .take(limit.saturating_add(1) as u64)
        .read_to_end(&mut buf)
        .map_err(|error| format!("failed to read stdin: {error}"))?;
    if buf.len() > limit {
        return Err(format!("stdin exceeds {limit} byte limit"));
    }
    String::from_utf8(buf).map_err(|error| format!("stdin is not valid UTF-8: {error}"))
}

fn handle_json(input: &str) -> Result<Result<Value, AdapterError>, serde_json::Error> {
    // First validate that stdin is syntactically valid JSON without materialising
    // a `serde_json::Value` tree (which under `arbitrary_precision` turns
    // `{"$serde_json::private::Number": ...}` into numbers).
    serde_json::from_str::<IgnoredAny>(input)?;
    Ok(handle_str(input))
}

fn handle_str(input: &str) -> Result<Value, AdapterError> {
    let header: RequestHeader =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;

    if let Some(op) = header.op {
        return match op.as_str() {
            "parse_events" => handle_parse_events(input),
            "due_info" => handle_due_info(input),
            "select_due" => handle_select_due(input),
            other => Err(AdapterError::new(
                "unsupported_op",
                format!("unsupported op {other:?}; supported: parse_events, due_info, select_due"),
            )),
        };
    }

    if header.schema.is_some() || header.run.is_some() {
        return handle_difftest_run(input);
    }

    Err(AdapterError::new(
        "invalid_request",
        "missing string field \"op\" or difftest run case fields",
    ))
}

fn decode_stdout_b64_bounded(stdout_b64: &str) -> Result<Vec<u8>, AdapterError> {
    // Decode at most `CHECK_STDOUT_LIMIT + 1` bytes so oversized `stdout_b64`
    // inputs are rejected as `stdout_too_large` without allocating/decoding the
    // entire payload.
    let estimated = (stdout_b64.len() / 4 * 3 + 3).min(CHECK_STDOUT_LIMIT + 1);
    let mut raw = Vec::with_capacity(estimated);
    DecoderReader::new(stdout_b64.as_bytes(), &STANDARD)
        .take((CHECK_STDOUT_LIMIT + 1) as u64)
        .read_to_end(&mut raw)
        .map_err(|error| AdapterError::new("invalid_base64", error.to_string()))?;
    Ok(raw)
}

fn handle_parse_events(input: &str) -> Result<Value, AdapterError> {
    let request: ParseEventsRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let raw = decode_stdout_b64_bounded(&request.stdout_b64)?;

    match parse_check_jsonl(&raw) {
        Ok(events) => Ok(json!({
            "ok": true,
            "op": "parse_events",
            "valid": true,
            "count": events.len(),
            "events": events
                .iter()
                .map(|event| json!({
                    "dedup_key": event.dedup_key,
                    "title": event.title,
                    "body": event.body,
                }))
                .collect::<Vec<_>>(),
        })),
        Err(error) => Ok(json!({
            "ok": true,
            "op": "parse_events",
            "valid": false,
            "error": {
                "code": error.code(),
                "message": error.to_string(),
            },
        })),
    }
}

fn map_due_error(error: DueError) -> AdapterError {
    match error {
        DueError::InvalidTimestamp(_) => AdapterError::new("invalid_timestamp", error.to_string()),
        DueError::NonFiniteNumber { .. } => AdapterError::new("invalid_request", error.to_string()),
    }
}

fn handle_due_info(input: &str) -> Result<Value, AdapterError> {
    let request: DueInfoRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let row = request.row.into_check_row();
    let info = check_due_info(&row, request.tick_started_ts).map_err(map_due_error)?;

    Ok(json!({
        "ok": true,
        "op": "due_info",
        "is_due": info.is_due,
        "priority_group": info.priority_group,
        "clock_anomaly": info.clock_anomaly,
        "last_started_ts": info.last_started_ts,
        "last_actual_started_at_ts": info.last_actual_started_at_ts,
    }))
}

fn handle_select_due(input: &str) -> Result<Value, AdapterError> {
    let request: SelectDueRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let rows: Vec<CheckRow> = request
        .checks
        .into_iter()
        .map(SelectRowInput::into_check_row)
        .collect();
    let due = select_due_checks(&rows, request.tick_started_ts).map_err(map_due_error)?;

    Ok(json!({
        "ok": true,
        "op": "select_due",
        "count": due.len(),
        "due": due.iter().map(due_check_json).collect::<Vec<_>>(),
    }))
}

fn due_check_json(row: &DueCheck) -> Value {
    json!({
        "name": row.name,
        "interval": row.interval,
        "toml_order": row.toml_order,
        "priority_group": row.priority_group,
        "clock_anomaly": row.clock_anomaly,
        "last_started": row.last_started,
        "last_actual_started_at": row.last_actual_started_at,
        "last_outcome": row.last_outcome,
        "last_started_ts": row.last_started_ts,
        "last_actual_started_at_ts": row.last_actual_started_at_ts,
    })
}

fn map_commit_error(error: CommitError) -> AdapterError {
    AdapterError::new(error.code(), error.to_string())
}

fn handle_difftest_run(input: &str) -> Result<Value, AdapterError> {
    let request: DifftestRunCaseRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    if request.schema != 1 {
        return Err(AdapterError::new(
            "unsupported_schema",
            format!("unsupported schema {}; expected 1", request.schema),
        ));
    }

    let mut matching_checks = request
        .checks
        .iter()
        .filter(|check| check.name == request.run.check_name);
    let check = matching_checks.next().ok_or_else(|| {
        AdapterError::new(
            "unknown_check",
            format!(
                "check {:?} not found in checks snapshot",
                request.run.check_name
            ),
        )
    })?;
    if matching_checks.next().is_some() {
        return Err(AdapterError::new(
            "invalid_request",
            format!(
                "duplicate check {:?} in checks snapshot",
                request.run.check_name
            ),
        ));
    }

    let fault_threshold = u64::try_from(check.fault_threshold)
        .ok()
        .filter(|&v| v >= 1)
        .ok_or_else(|| {
            AdapterError::new(
                "invalid_request",
                format!("fault_threshold must be >= 1, got {}", check.fault_threshold),
            )
        })?;
    let current_fault_count = u64::try_from(check.fault_count).map_err(|_| {
        AdapterError::new(
            "invalid_request",
            format!("fault_count must be >= 0, got {}", check.fault_count),
        )
    })?;

    let open_tasks: Vec<OpenTask> = request
        .open_tasks
        .into_iter()
        .map(|task| OpenTask {
            task_id: task.task_id,
            check_name: task.check_name.unwrap_or_default(),
            kind: task.kind,
            dedup_key: task.dedup_key,
            lane: task.lane,
        })
        .collect();

    let actual_started = request.run.started_at.as_deref().unwrap_or("");
    let tick_started = request
        .tick
        .as_ref()
        .and_then(|tick| tick.started_at.as_deref())
        .unwrap_or(actual_started);
    let finished = request.run.finished_at.as_deref().unwrap_or("");
    let stdout = request.run.stdout_excerpt.as_deref().unwrap_or("");
    let stderr = request.run.stderr_excerpt.as_deref().unwrap_or("");

    let decision = commit_check_run(&CommitCheckRunInput {
        check_name: &request.run.check_name,
        skill: &check.skill,
        fault_threshold,
        current_fault_count,
        clock_anomaly: request.run.clock_anomaly,
        tick_started_iso: tick_started,
        actual_started_iso: actual_started,
        finished_iso: finished,
        exit_code: request.run.exit_code,
        raw_stdout: stdout.as_bytes(),
        raw_stderr: stderr.as_bytes(),
        timed_out: request.run.fidelity.timed_out,
        aborted: request.run.aborted,
        open_tasks: &open_tasks,
    })
    .map_err(map_commit_error)?;

    let events: Vec<Value> = decision
        .events
        .iter()
        .map(|event| {
            let mut obj = serde_json::Map::new();
            obj.insert("dedup_key".to_string(), json!(event.dedup_key));
            obj.insert("outcome".to_string(), json!(event.outcome.as_str()));
            if let Some(suppressed_by) = &event.suppressed_by {
                obj.insert("suppressed_by".to_string(), json!(suppressed_by));
            }
            Value::Object(obj)
        })
        .collect();

    let tasks_created: Vec<Value> = decision
        .tasks_created
        .iter()
        .map(|task| {
            json!({
                "kind": task.kind.as_str(),
                "dedup_key": task.dedup_key,
                "title": task.title,
                "request": task.request,
                "lane": task.lane,
                "task_kind": task.task_kind,
                "done_when": task.done_when,
                "skill": task.skill,
                "needs_wake": task.needs_wake,
            })
        })
        .collect();

    Ok(json!({
        "outcome": decision.outcome.as_str(),
        "events": events,
        "events_deferred": decision.events_deferred,
        "tasks_created": tasks_created,
        "fault_task_created": decision.fault_task_created,
    }))
}

fn main() {
    let input = match read_bounded(std::io::stdin().lock(), MAX_STDIN_BYTES) {
        Ok(text) => text,
        Err(message) => {
            eprintln!("cue-core-adapter: {message}");
            std::process::exit(2);
        }
    };

    let result = match handle_json(&input) {
        Ok(result) => result,
        Err(error) => {
            eprintln!("cue-core-adapter: stdin is not a JSON value: {error}");
            std::process::exit(2);
        }
    };

    match result {
        Ok(response) => {
            println!("{}", serde_json::to_string(&response).expect("JSON is serialisable"));
        }
        Err(error) => {
            eprintln!("cue-core-adapter: {}: {}", error.code, error.message);
            let response = json!({
                "ok": false,
                "error": {
                    "code": error.code,
                    "message": error.message,
                },
            });
            println!("{}", serde_json::to_string(&response).expect("JSON is serialisable"));
            std::process::exit(1);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::Engine as _;

    fn run_str(input: &str) -> Result<Value, AdapterError> {
        handle_json(input).expect("test input must be valid JSON")
    }

    #[test]
    fn adapter_parses_events_and_reports_invalid_stdout() {
        let stdout = b"{\"title\":\"hello\",\"body\":\"world\"}\n";
        let request = json!({
            "op": "parse_events",
            "stdout_b64": STANDARD.encode(stdout),
        })
        .to_string();
        let response = run_str(&request).unwrap();
        assert_eq!(response["valid"], true);
        assert_eq!(response["events"][0]["title"], "hello");

        let invalid = run_str(
            &json!({
                "op": "parse_events",
                "stdout_b64": STANDARD.encode(b"not json"),
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(invalid["valid"], false);
        assert_eq!(invalid["error"]["code"], "invalid_json");
    }

    #[test]
    fn adapter_due_info_and_select_due() {
        let info = run_str(
            &json!({
                "op": "due_info",
                "tick_started_ts": 1270.0,
                "row": {
                    "interval": 300,
                    "last_started": "1970-01-01T00:16:40.000000+00:00",
                    "last_actual_started_at": "1970-01-01T00:16:40.000000+00:00",
                    "last_outcome": "ok_silent"
                }
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(info["is_due"], true);
        assert_eq!(info["priority_group"], 2);

        let selected = run_str(
            &json!({
                "op": "select_due",
                "tick_started_ts": 1000.0,
                "checks": [
                    {"name": "a", "interval": 60, "toml_order": 1, "toml_enabled": false},
                    {"name": "b", "interval": 60, "toml_order": 2}
                ]
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(selected["count"], 1);
        assert_eq!(selected["due"][0]["name"], "b");
    }

    #[test]
    fn adapter_due_info_preserves_float_roundtrip_precision_for_clock_anomaly() {
        // Without serde_json's `float_roundtrip` feature, 1700000000.0000039
        // rounds to 1700000000.000004 (matching the parsed history timestamp)
        // instead of the nearest IEEE-754 f64 below it, hiding the clock anomaly.
        let info = run_str(
            r#"{
                "op": "due_info",
                "tick_started_ts": 1700000000.0000039,
                "row": {
                    "interval": 60,
                    "last_started": "2023-11-14T22:13:20.000004Z",
                    "last_actual_started_at": "2023-11-14T22:13:20.000004Z",
                    "last_outcome": "ok_silent"
                }
            }"#,
        )
        .unwrap();
        assert_eq!(info["is_due"], true);
        assert_eq!(info["priority_group"], 1);
        assert_eq!(info["clock_anomaly"], true);
    }

    #[test]
    fn adapter_rejects_unsupported_ops() {
        let error = run_str(r#"{"op":"commit"}"#).unwrap_err();
        assert_eq!(error.code, "unsupported_op");
    }

    #[test]
    fn adapter_rejects_out_of_range_numbers_and_private_number_objects() {
        let cases = [
            r#"{"op":"due_info","tick_started_ts":1e400,"row":{"interval":300}}"#,
            r#"{"op":"due_info","tick_started_ts":-1e400,"row":{"interval":300}}"#,
            r#"{"op":"due_info","tick_started_ts":1270.0,"row":{"interval":1e400}}"#,
            r#"{"op":"due_info","tick_started_ts":{"$serde_json::private::Number":"1270.0"},"row":{"interval":300}}"#,
            r#"{"op":"due_info","tick_started_ts":1270.0,"row":{"interval":{"$serde_json::private::Number":"300"}}}"#,
            r#"{"op":"select_due","tick_started_ts":1e400,"checks":[]}"#,
            r#"{"op":"select_due","tick_started_ts":1000.0,"checks":[{"name":"a","interval":1e400}]}"#,
            r#"{"op":"select_due","tick_started_ts":1000.0,"checks":[{"name":"a","interval":{"$serde_json::private::Number":"60"}}]}"#,
        ];
        for raw in cases {
            let error = run_str(raw).unwrap_err();
            assert_eq!(
                error.code, "invalid_request",
                "expected invalid_request for {raw}, got {error:?}"
            );
        }
    }

    #[test]
    fn adapter_rejects_oversized_stdin() {
        let exact = "x".repeat(MAX_STDIN_BYTES);
        assert_eq!(read_bounded(exact.as_bytes(), MAX_STDIN_BYTES).unwrap().len(), MAX_STDIN_BYTES);

        let too_large = "x".repeat(MAX_STDIN_BYTES + 1);
        let error = read_bounded(too_large.as_bytes(), MAX_STDIN_BYTES).unwrap_err();
        assert!(error.contains("exceeds"));
    }

    #[test]
    fn adapter_bounds_base64_decode_to_stdout_limit() {
        let oversized = vec![b'a'; CHECK_STDOUT_LIMIT + 10_000];
        let mut b64 = STANDARD.encode(&oversized);
        // Append invalid base64 past the 64 KiB boundary: bounded decoding
        // stops at CHECK_STDOUT_LIMIT + 1 bytes and reports stdout_too_large
        // without decoding the entire payload.
        b64.push_str("!!!!");
        let response = run_str(
            &json!({
                "op": "parse_events",
                "stdout_b64": b64,
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(response["valid"], false);
        assert_eq!(response["error"]["code"], "stdout_too_large");

        // Invalid base64 within the limit still reports invalid_base64.
        let bad_b64 = run_str(r#"{"op":"parse_events","stdout_b64":"!!!!"}"#).unwrap_err();
        assert_eq!(bad_b64.code, "invalid_base64");
    }

    fn base_difftest_case() -> Value {
        json!({
            "schema": 1,
            "tick": {
                "tick_id": 1,
                "started_at": "2023-11-14T22:13:20.000000+00:00",
                "finished_at": "2023-11-14T22:13:25.000000+00:00",
                "status": "ok"
            },
            "run": {
                "tick_id": 1,
                "run_id": 10,
                "check_name": "c1",
                "started_at": "2023-11-14T22:13:21.000000+00:00",
                "finished_at": "2023-11-14T22:13:22.000000+00:00",
                "exit_code": 0,
                "aborted": false,
                "stdout_excerpt": "",
                "stderr_excerpt": "",
                "clock_anomaly": 0,
                "fidelity": {
                    "stdout_maybe_truncated": false,
                    "stdout_maybe_lossy": false,
                    "timed_out": false
                }
            },
            "checks": [
                {
                    "name": "c1",
                    "skill": "ev-skill",
                    "fault_threshold": 3,
                    "fault_count": 0
                }
            ],
            "open_tasks": [],
            "stagnation": null
        })
    }

    #[test]
    fn adapter_difftest_run_case_handles_mixed_events_and_faults() {
        let mut case = base_difftest_case();
        case["run"]["stdout_excerpt"] = json!(concat!(
            "{\"key\":\"k1\",\"title\":\"suppressed\",\"body\":\"b1\"}\n",
            "{\"key\":\"k2\",\"title\":\"new\",\"body\":\"b2\"}\n"
        ));
        case["open_tasks"] = json!([
            {
                "task_id": "t1",
                "check_name": "c1",
                "kind": "event",
                "dedup_key": "k1",
                "skill": "ev-skill",
                "lane": "todo"
            }
        ]);

        let resp = run_str(&case.to_string()).unwrap();
        assert_eq!(resp["outcome"], "mixed");
        assert_eq!(resp["events_deferred"], 0);
        assert_eq!(resp["fault_task_created"], false);
        assert_eq!(
            resp["events"],
            json!([
                {"dedup_key": "k1", "outcome": "suppressed", "suppressed_by": "k1"},
                {"dedup_key": "k2", "outcome": "fired"}
            ])
        );
        assert_eq!(
            resp["tasks_created"],
            json!([
                {
                    "kind": "event",
                    "dedup_key": "k2",
                    "title": "new",
                    "request": "b2",
                    "lane": "todo",
                    "task_kind": "monitor",
                    "done_when": "skill:ev-skill の手順で対応し完了する",
                    "skill": "ev-skill",
                    "needs_wake": 1
                }
            ])
        );
    }

    #[test]
    fn adapter_difftest_run_case_handles_inferred_timeout_aborted_and_null_exit() {
        let mut timeout_case = base_difftest_case();
        timeout_case["run"]["fidelity"]["timed_out"] = json!("inferred");
        timeout_case["run"]["aborted"] = json!(true);
        timeout_case["run"]["exit_code"] = Value::Null;
        timeout_case["checks"][0]["fault_count"] = json!(2);
        let resp_to = run_str(&timeout_case.to_string()).unwrap();
        assert_eq!(resp_to["outcome"], "failed_timeout");
        assert_eq!(resp_to["fault_task_created"], true);
        assert_eq!(resp_to["tasks_created"][0]["kind"], "fault");
        assert!(resp_to["tasks_created"][0]["request"]
            .as_str()
            .unwrap()
            .contains("exit_code=None"));

        let mut aborted_case = base_difftest_case();
        aborted_case["run"]["aborted"] = json!(true);
        aborted_case["run"]["exit_code"] = Value::Null;
        aborted_case["checks"][0]["fault_threshold"] = json!(1);
        let resp_ab = run_str(&aborted_case.to_string()).unwrap();
        assert_eq!(resp_ab["outcome"], "aborted");
        assert_eq!(resp_ab["fault_task_created"], false);
        assert_eq!(resp_ab["tasks_created"], json!([]));

        let mut null_exit_case = base_difftest_case();
        null_exit_case["run"]["exit_code"] = Value::Null;
        null_exit_case["run"]["stderr_excerpt"] = json!("spawn failed");
        null_exit_case["checks"][0]["fault_threshold"] = json!(1);
        let resp_ex = run_str(&null_exit_case.to_string()).unwrap();
        assert_eq!(resp_ex["outcome"], "failed_exit");
        assert_eq!(resp_ex["fault_task_created"], true);
        assert_eq!(
            resp_ex["tasks_created"][0]["request"],
            "check=c1 outcome=failed_exit exit_code=None\nspawn failed"
        );
    }

    #[test]
    fn adapter_difftest_run_case_rejects_malformed_inputs_fail_closed() {
        let base = base_difftest_case();

        let mut bad_schema = base.clone();
        bad_schema["schema"] = json!(2);
        assert_eq!(run_str(&bad_schema.to_string()).unwrap_err().code, "unsupported_schema");

        let mut missing_check = base.clone();
        missing_check["checks"] = json!([]);
        assert_eq!(run_str(&missing_check.to_string()).unwrap_err().code, "unknown_check");

        let mut dup_check = base.clone();
        dup_check["checks"] = json!([base["checks"][0], base["checks"][0]]);
        assert_eq!(run_str(&dup_check.to_string()).unwrap_err().code, "invalid_request");

        let mut zero_thresh = base.clone();
        zero_thresh["checks"][0]["fault_threshold"] = json!(0);
        assert_eq!(run_str(&zero_thresh.to_string()).unwrap_err().code, "invalid_request");

        let mut neg_fc = base.clone();
        neg_fc["checks"][0]["fault_count"] = json!(-1);
        assert_eq!(run_str(&neg_fc.to_string()).unwrap_err().code, "invalid_request");

        let mut bad_timed_out = base.clone();
        bad_timed_out["run"]["fidelity"]["timed_out"] = json!("maybe");
        assert_eq!(run_str(&bad_timed_out.to_string()).unwrap_err().code, "invalid_request");

        let mut bad_clock = base.clone();
        bad_clock["run"]["clock_anomaly"] = json!(2);
        assert_eq!(run_str(&bad_clock.to_string()).unwrap_err().code, "invalid_request");

        let mut missing_aborted = base.clone();
        missing_aborted["run"].as_object_mut().unwrap().remove("aborted");
        assert_eq!(run_str(&missing_aborted.to_string()).unwrap_err().code, "invalid_request");

        let mut missing_open_tasks = base.clone();
        missing_open_tasks.as_object_mut().unwrap().remove("open_tasks");
        assert_eq!(run_str(&missing_open_tasks.to_string()).unwrap_err().code, "invalid_request");

        let raw_cases = [
            r#"{}"#,
            r#"{"op":123}"#,
            r#"{"schema":1,"run":{"check_name":"c1","aborted":false,"exit_code":{"$serde_json::private::Number":"0"}},"checks":[{"name":"c1","skill":"s","fault_threshold":1,"fault_count":0}],"open_tasks":[]}"#,
            r#"{"schema":1,"run":{"check_name":"c1","aborted":false,"exit_code":1.5},"checks":[{"name":"c1","skill":"s","fault_threshold":1,"fault_count":0}],"open_tasks":[]}"#,
            r#"{"schema":1,"run":{"check_name":"c1","aborted":false,"exit_code":0},"checks":[{"name":"c1","skill":"s","fault_threshold":{"$serde_json::private::Number":"1"},"fault_count":0}],"open_tasks":[]}"#,
        ];
        for raw in raw_cases {
            let err = run_str(raw).unwrap_err();
            assert_eq!(err.code, "invalid_request", "expected invalid_request for {raw}");
        }
    }
}
