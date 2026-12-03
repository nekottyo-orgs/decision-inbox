//! `cue-core-adapter`: one JSON request on stdin, one JSON response on stdout.
//!
//! This binary is the only place in `core-rs` that does I/O. It only decodes
//! the request, calls pure `cue-core` functions and serialises the result. No
//! clock, database, subprocess or UUID access happens here either.

use std::io::Read;

use base64::{engine::general_purpose::STANDARD, Engine as _};
use cue_core::{
    check_due_info, parse_check_jsonl, select_due_checks, CheckRow, DueCheck,
};
use serde::Deserialize;
use serde_json::{json, Value};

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

#[derive(Debug, Deserialize)]
struct ParseEventsRequest {
    stdout_b64: String,
}

#[derive(Debug, Deserialize)]
struct RowInput {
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
    tick_started_ts: f64,
    row: RowInput,
}

#[derive(Debug, Deserialize)]
struct SelectDueRequest {
    tick_started_ts: f64,
    #[serde(default)]
    checks: Vec<SelectRowInput>,
}

#[derive(Debug, Deserialize)]
struct SelectRowInput {
    name: String,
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

fn handle(request: Value) -> Result<Value, AdapterError> {
    let op = request
        .get("op")
        .and_then(Value::as_str)
        .ok_or_else(|| AdapterError::new("invalid_request", "missing string field \"op\""))?
        .to_string();

    match op.as_str() {
        "parse_events" => handle_parse_events(request),
        "due_info" => handle_due_info(request),
        "select_due" => handle_select_due(request),
        other => Err(AdapterError::new(
            "unsupported_op",
            format!("unsupported op {other:?}; supported: parse_events, due_info, select_due"),
        )),
    }
}

fn handle_parse_events(request: Value) -> Result<Value, AdapterError> {
    let request: ParseEventsRequest =
        serde_json::from_value(request).map_err(AdapterError::invalid_request)?;
    let raw = STANDARD
        .decode(request.stdout_b64.as_bytes())
        .map_err(|error| AdapterError::new("invalid_base64", error.to_string()))?;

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

fn handle_due_info(request: Value) -> Result<Value, AdapterError> {
    let request: DueInfoRequest =
        serde_json::from_value(request).map_err(AdapterError::invalid_request)?;
    let row = request.row.into_check_row();
    let info = check_due_info(&row, request.tick_started_ts).map_err(|error| {
        AdapterError::new("invalid_timestamp", error.to_string())
    })?;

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

fn handle_select_due(request: Value) -> Result<Value, AdapterError> {
    let request: SelectDueRequest =
        serde_json::from_value(request).map_err(AdapterError::invalid_request)?;
    let rows: Vec<CheckRow> = request
        .checks
        .into_iter()
        .map(SelectRowInput::into_check_row)
        .collect();
    let due = select_due_checks(&rows, request.tick_started_ts)
        .map_err(|error| AdapterError::new("invalid_timestamp", error.to_string()))?;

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
    let mut input = String::new();
    if let Err(error) = std::io::stdin().read_to_string(&mut input) {
        eprintln!("cue-core-adapter: failed to read stdin: {error}");
        std::process::exit(2);
    }

    let request: Value = match serde_json::from_str(&input) {
        Ok(value) => value,
        Err(error) => {
            eprintln!("cue-core-adapter: stdin is not a JSON value: {error}");
            std::process::exit(2);
        }
    };

    match handle(request) {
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

    #[test]
    fn adapter_parses_events_and_reports_invalid_stdout() {
        let stdout = b"{\"title\":\"hello\",\"body\":\"world\"}\n";
        let request = json!({
            "op": "parse_events",
            "stdout_b64": STANDARD.encode(stdout),
        });
        let response = handle(request).unwrap();
        assert_eq!(response["valid"], true);
        assert_eq!(response["events"][0]["title"], "hello");

        let invalid = handle(json!({
            "op": "parse_events",
            "stdout_b64": STANDARD.encode(b"not json"),
        }))
        .unwrap();
        assert_eq!(invalid["valid"], false);
        assert_eq!(invalid["error"]["code"], "invalid_json");
    }

    #[test]
    fn adapter_due_info_and_select_due() {
        let info = handle(json!({
            "op": "due_info",
            "tick_started_ts": 1270.0,
            "row": {
                "interval": 300,
                "last_started": "1970-01-01T00:16:40.000000+00:00",
                "last_actual_started_at": "1970-01-01T00:16:40.000000+00:00",
                "last_outcome": "ok_silent"
            }
        }))
        .unwrap();
        assert_eq!(info["is_due"], true);
        assert_eq!(info["priority_group"], 2);

        let selected = handle(json!({
            "op": "select_due",
            "tick_started_ts": 1000.0,
            "checks": [
                {"name": "a", "interval": 60, "toml_order": 1, "toml_enabled": false},
                {"name": "b", "interval": 60, "toml_order": 2}
            ]
        }))
        .unwrap();
        assert_eq!(selected["count"], 1);
        assert_eq!(selected["due"][0]["name"], "b");
    }

    #[test]
    fn adapter_rejects_unsupported_ops() {
        let error = handle(json!({"op": "commit"})).unwrap_err();
        assert_eq!(error.code, "unsupported_op");
    }
}
