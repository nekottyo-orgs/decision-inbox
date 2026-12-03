//! `cue-core-adapter`: one JSON request on stdin, one JSON response on stdout.
//!
//! This binary is the only place in `core-rs` that does I/O. It only decodes
//! the request, calls pure `cue-core` functions and serialises the result. No
//! clock, database, subprocess or UUID access happens here either.

use std::io::Read;

use base64::{engine::general_purpose::STANDARD, read::DecoderReader};
use cue_core::{
    check_due_info, parse_check_jsonl, select_due_checks, CheckRow, DueCheck, DueError,
    CHECK_STDOUT_LIMIT,
};
use serde::{de::IgnoredAny, Deserialize};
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
struct OpHeader {
    #[serde(default)]
    op: Option<String>,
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
    let op = serde_json::from_str::<OpHeader>(input)
        .ok()
        .and_then(|header| header.op)
        .ok_or_else(|| AdapterError::new("invalid_request", "missing string field \"op\""))?;

    match op.as_str() {
        "parse_events" => handle_parse_events(input),
        "due_info" => handle_due_info(input),
        "select_due" => handle_select_due(input),
        other => Err(AdapterError::new(
            "unsupported_op",
            format!("unsupported op {other:?}; supported: parse_events, due_info, select_due"),
        )),
    }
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
}
