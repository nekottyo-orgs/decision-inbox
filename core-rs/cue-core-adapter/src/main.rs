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
    de::{self, IgnoredAny, MapAccess, Visitor},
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

fn set_field<T, E: de::Error>(
    slot: &mut Option<T>,
    value: T,
    name: &'static str,
) -> Result<(), E> {
    if slot.is_some() {
        return Err(de::Error::duplicate_field(name));
    }
    *slot = Some(value);
    Ok(())
}

/// Implement `Deserialize` accepting JSON objects (`visit_map`) only, rejecting
/// positional JSON arrays (struct-from-sequence) and unknown-type primitives.
macro_rules! impl_map_deserialize {
    (
        $ty:ident, $expecting:literal {
            $( $field:ident : $fty:ty $( => $parse_ty:ty )? = $mode:ident $( ( $default:expr ) )? ),* $(,)?
        }
    ) => {
        impl<'de> Deserialize<'de> for $ty {
            fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
            where
                D: serde::Deserializer<'de>,
            {
                struct StructVisitor;

                impl<'de> Visitor<'de> for StructVisitor {
                    type Value = $ty;

                    fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
                        formatter.write_str($expecting)
                    }

                    fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
                    where
                        A: MapAccess<'de>,
                    {
                        $(
                            let mut $field: impl_map_deserialize!(@slot $fty $( => $parse_ty )?, $mode) = None;
                        )*
                        while let Some(key) = map.next_key::<String>()? {
                            match key.as_str() {
                                $(
                                    stringify!($field) => {
                                        let val = map.next_value::<impl_map_deserialize!(@val $fty $( => $parse_ty )?)>()?;
                                        set_field(&mut $field, val, stringify!($field))?;
                                    }
                                )*
                                _ => {
                                    map.next_value::<IgnoredAny>()?;
                                }
                            }
                        }
                        Ok($ty {
                            $(
                                $field: impl_map_deserialize!(@finish $field, $mode $( ( $default ) )?),
                            )*
                        })
                    }
                }

                deserializer.deserialize_map(StructVisitor)
            }
        }
    };
    (@slot $fty:ty => $parse_ty:ty, required) => { Option<$parse_ty> };
    (@slot $fty:ty, required) => { Option<$fty> };
    (@slot $fty:ty => $parse_ty:ty, default) => { Option<$parse_ty> };
    (@slot $fty:ty, default) => { Option<$fty> };
    (@slot $fty:ty => $parse_ty:ty, optional) => { Option<Option<$parse_ty>> };
    (@slot $fty:ty, optional) => { Option<$fty> };
    (@val $fty:ty => $parse_ty:ty) => { $parse_ty };
    (@val $fty:ty) => { $fty };
    (@finish $field:ident, required) => {
        $field.ok_or_else(|| de::Error::missing_field(stringify!($field)))?.into()
    };
    (@finish $field:ident, default ( $default:expr )) => {
        $field.map(Into::into).unwrap_or_else(|| $default)
    };
    (@finish $field:ident, optional) => {
        $field.flatten().map(Into::into)
    };
}

struct FiniteF64(f64);

impl From<FiniteF64> for f64 {
    fn from(value: FiniteF64) -> Self {
        value.0
    }
}

impl<'de> Deserialize<'de> for FiniteF64 {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        deserialize_finite_f64(deserializer).map(Self)
    }
}

struct ClockAnomaly(bool);

impl From<ClockAnomaly> for bool {
    fn from(value: ClockAnomaly) -> Self {
        value.0
    }
}

impl<'de> Deserialize<'de> for ClockAnomaly {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        deserialize_clock_anomaly(deserializer).map(Self)
    }
}

struct TimedOut(bool);

impl From<TimedOut> for bool {
    fn from(value: TimedOut) -> Self {
        value.0
    }
}

impl<'de> Deserialize<'de> for TimedOut {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        deserialize_timed_out(deserializer).map(Self)
    }
}

#[derive(Debug)]
struct RequestHeader {
    op: Option<String>,
    schema: Option<IgnoredAny>,
    run: Option<IgnoredAny>,
}

impl_map_deserialize!(RequestHeader, "a JSON object" {
    op: Option<String> = optional,
    schema: Option<IgnoredAny> = optional,
    run: Option<IgnoredAny> = optional,
});

#[derive(Debug)]
struct DifftestRunCaseRequest {
    schema: i64,
    tick: Option<DifftestTickInput>,
    run: DifftestRunInput,
    checks: Vec<DifftestCheckInput>,
    open_tasks: Vec<DifftestOpenTaskInput>,
}

impl_map_deserialize!(DifftestRunCaseRequest, "a difftest run case object" {
    schema: i64 = required,
    tick: Option<DifftestTickInput> = optional,
    run: DifftestRunInput = required,
    checks: Vec<DifftestCheckInput> = required,
    open_tasks: Vec<DifftestOpenTaskInput> = required,
});

#[derive(Debug, Default)]
struct DifftestTickInput {
    started_at: Option<String>,
}

impl_map_deserialize!(DifftestTickInput, "a tick object" {
    started_at: Option<String> = optional,
});

#[derive(Debug)]
struct DifftestRunInput {
    check_name: String,
    started_at: String,
    finished_at: String,
    exit_code: Option<i64>,
    aborted: bool,
    stdout_excerpt: String,
    stderr_excerpt: String,
    clock_anomaly: bool,
    fidelity: DifftestFidelityInput,
}

impl_map_deserialize!(DifftestRunInput, "a run object" {
    check_name: String = required,
    started_at: String = required,
    finished_at: String = required,
    exit_code: Option<i64> = required,
    aborted: bool = required,
    stdout_excerpt: String = required,
    stderr_excerpt: String = required,
    clock_anomaly: bool => ClockAnomaly = default(false),
    fidelity: DifftestFidelityInput = default(DifftestFidelityInput::default()),
});

#[derive(Debug, Default)]
struct DifftestFidelityInput {
    timed_out: bool,
}

impl_map_deserialize!(DifftestFidelityInput, "a fidelity object" {
    timed_out: bool => TimedOut = default(false),
});

#[derive(Debug)]
struct DifftestCheckInput {
    name: String,
    skill: String,
    fault_threshold: i64,
    fault_count: i64,
}

impl_map_deserialize!(DifftestCheckInput, "a check object" {
    name: String = required,
    skill: String = required,
    fault_threshold: i64 = required,
    fault_count: i64 = required,
});

#[derive(Debug)]
struct DifftestOpenTaskInput {
    task_id: Option<String>,
    check_name: String,
    kind: String,
    dedup_key: String,
    lane: String,
}

impl_map_deserialize!(DifftestOpenTaskInput, "an open task object" {
    task_id: Option<String> = optional,
    check_name: String = required,
    kind: String = required,
    dedup_key: String = required,
    lane: String = required,
});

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

#[derive(Debug)]
struct ParseEventsRequest {
    stdout_b64: String,
}

impl_map_deserialize!(ParseEventsRequest, "a parse_events request object" {
    stdout_b64: String = required,
});

#[derive(Debug)]
struct RowInput {
    interval: f64,
    last_started: Option<String>,
    last_actual_started_at: Option<String>,
    last_outcome: Option<String>,
}

impl_map_deserialize!(RowInput, "a row object" {
    interval: f64 => FiniteF64 = required,
    last_started: Option<String> = optional,
    last_actual_started_at: Option<String> = optional,
    last_outcome: Option<String> = optional,
});

#[derive(Debug)]
struct DueInfoRequest {
    tick_started_ts: f64,
    row: RowInput,
}

impl_map_deserialize!(DueInfoRequest, "a due_info request object" {
    tick_started_ts: f64 => FiniteF64 = required,
    row: RowInput = required,
});

#[derive(Debug)]
struct SelectDueRequest {
    tick_started_ts: f64,
    checks: Vec<SelectRowInput>,
}

impl_map_deserialize!(SelectDueRequest, "a select_due request object" {
    tick_started_ts: f64 => FiniteF64 = required,
    checks: Vec<SelectRowInput> = default(Vec::new()),
});

#[derive(Debug)]
struct SelectRowInput {
    name: String,
    interval: f64,
    last_started: Option<String>,
    last_actual_started_at: Option<String>,
    last_outcome: Option<String>,
    toml_order: i64,
    enabled: bool,
    toml_enabled: bool,
}

impl_map_deserialize!(SelectRowInput, "a select_due check object" {
    name: String = required,
    interval: f64 => FiniteF64 = required,
    last_started: Option<String> = optional,
    last_actual_started_at: Option<String> = optional,
    last_outcome: Option<String> = optional,
    toml_order: i64 = default(0),
    enabled: bool = default(true),
    toml_enabled: bool = default(true),
});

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
            check_name: task.check_name,
            kind: task.kind,
            dedup_key: task.dedup_key,
            lane: task.lane,
        })
        .collect();

    let actual_started = request.run.started_at.as_str();
    let tick_started = request
        .tick
        .as_ref()
        .and_then(|tick| tick.started_at.as_deref())
        .unwrap_or(actual_started);

    let decision = commit_check_run(&CommitCheckRunInput {
        check_name: &request.run.check_name,
        skill: &check.skill,
        fault_threshold,
        current_fault_count,
        clock_anomaly: request.run.clock_anomaly,
        tick_started_iso: tick_started,
        actual_started_iso: actual_started,
        finished_iso: &request.run.finished_at,
        exit_code: request.run.exit_code,
        raw_stdout: request.run.stdout_excerpt.as_bytes(),
        raw_stderr: request.run.stderr_excerpt.as_bytes(),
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

        // M1: required fields must fail closed when omitted (no silent defaults).
        let mut missing_skill = base.clone();
        missing_skill["checks"][0].as_object_mut().unwrap().remove("skill");
        assert_eq!(run_str(&missing_skill.to_string()).unwrap_err().code, "invalid_request");

        let open_task_template = json!({
            "task_id": "t1",
            "check_name": "c1",
            "kind": "event",
            "dedup_key": "k1",
            "lane": "todo",
        });
        for field in ["dedup_key", "check_name", "lane"] {
            let mut missing_task_field = base.clone();
            let mut task = open_task_template.clone();
            task.as_object_mut().unwrap().remove(field);
            missing_task_field["open_tasks"] = json!([task]);
            let err = run_str(&missing_task_field.to_string()).unwrap_err();
            assert_eq!(err.code, "invalid_request", "missing open_task.{field} should be rejected");
        }

        for field in [
            "stdout_excerpt",
            "stderr_excerpt",
            "exit_code",
            "started_at",
            "finished_at",
        ] {
            let mut missing_run_field = base.clone();
            missing_run_field["run"].as_object_mut().unwrap().remove(field);
            let err = run_str(&missing_run_field.to_string()).unwrap_err();
            assert_eq!(err.code, "invalid_request", "missing run.{field} should be rejected");
        }

        // Null is rejected for NOT NULL run fields (only exit_code is nullable).
        for field in ["started_at", "finished_at", "stdout_excerpt", "stderr_excerpt"] {
            let mut null_run_field = base.clone();
            null_run_field["run"][field] = Value::Null;
            let err = run_str(&null_run_field.to_string()).unwrap_err();
            assert_eq!(err.code, "invalid_request", "null run.{field} should be rejected");
        }

        // M1 boundary: explicit empty strings for skill / dedup_key and explicit null exit_code remain valid.
        let mut empty_strings = base.clone();
        empty_strings["checks"][0]["skill"] = json!("");
        empty_strings["open_tasks"] = json!([{
            "task_id": "t1",
            "check_name": "c1",
            "kind": "event",
            "dedup_key": "",
            "lane": "todo",
        }]);
        assert_eq!(run_str(&empty_strings.to_string()).unwrap()["outcome"], "ok_silent");

        // M2: positional arrays (struct-from-sequence) must be rejected at every level.
        let mut checks_array_item = base.clone();
        checks_array_item["checks"] = json!([["c1", "ev-skill", 3, 0]]);
        assert_eq!(run_str(&checks_array_item.to_string()).unwrap_err().code, "invalid_request");

        let mut run_array = base.clone();
        run_array["run"] = json!(["c1", "2023-11-14T22:13:21.000000+00:00", "2023-11-14T22:13:22.000000+00:00", 0, false, "", ""]);
        assert_eq!(run_str(&run_array.to_string()).unwrap_err().code, "invalid_request");

        let mut fidelity_array = base.clone();
        fidelity_array["run"]["fidelity"] = json!([true]);
        assert_eq!(run_str(&fidelity_array.to_string()).unwrap_err().code, "invalid_request");

        let mut open_tasks_array_item = base.clone();
        open_tasks_array_item["open_tasks"] = json!([["t1", "c1", "event", "k1", "todo"]]);
        assert_eq!(run_str(&open_tasks_array_item.to_string()).unwrap_err().code, "invalid_request");

        let mut tick_array = base.clone();
        tick_array["tick"] = json!(["2023-11-14T22:13:20.000000+00:00"]);
        assert_eq!(run_str(&tick_array.to_string()).unwrap_err().code, "invalid_request");

        let raw_cases = [
            r#"{}"#,
            r#"[]"#,
            r#"[1]"#,
            r#"{"op":123}"#,
            r#"{"op":"due_info","tick_started_ts":1000.0,"row":[300]}"#,
            r#"{"op":"select_due","tick_started_ts":1000.0,"checks":[["a",60]]}"#,
            r#"{"schema":1,"run":{"check_name":"c1","started_at":"2023-11-14T22:13:21.000000+00:00","finished_at":"2023-11-14T22:13:22.000000+00:00","exit_code":{"$serde_json::private::Number":"0"},"aborted":false,"stdout_excerpt":"","stderr_excerpt":""},"checks":[{"name":"c1","skill":"s","fault_threshold":1,"fault_count":0}],"open_tasks":[]}"#,
            r#"{"schema":1,"run":{"check_name":"c1","started_at":"2023-11-14T22:13:21.000000+00:00","finished_at":"2023-11-14T22:13:22.000000+00:00","exit_code":1.5,"aborted":false,"stdout_excerpt":"","stderr_excerpt":""},"checks":[{"name":"c1","skill":"s","fault_threshold":1,"fault_count":0}],"open_tasks":[]}"#,
            r#"{"schema":1,"run":{"check_name":"c1","started_at":"2023-11-14T22:13:21.000000+00:00","finished_at":"2023-11-14T22:13:22.000000+00:00","exit_code":0,"aborted":false,"stdout_excerpt":"","stderr_excerpt":""},"checks":[{"name":"c1","skill":"s","fault_threshold":{"$serde_json::private::Number":"1"},"fault_count":0}],"open_tasks":[]}"#,
        ];
        for raw in raw_cases {
            let err = run_str(raw).unwrap_err();
            assert_eq!(err.code, "invalid_request", "expected invalid_request for {raw}");
        }
    }
}
