//! `cue-core-adapter`: one JSON request on stdin, one JSON response on stdout.
//!
//! This binary is the only place in `core-rs` that does I/O. It only decodes
//! the request, calls pure `cue-core` functions and serialises the result. No
//! clock, database, subprocess or UUID access happens here either.

use std::collections::BTreeMap;
use std::io::Read;

use base64::{engine::general_purpose::STANDARD, read::DecoderReader};
use cue_core::{
    aggregate_check_list, aggregate_check_status_with_summary, aggregate_event_keys,
    check_due_info, commit_check_run, detect_task_stagnation, evaluate_wake_pass,
    format_wake_failure_reasons, parse_check_jsonl, plan_checks_mirror_sync, plan_finalize_tick,
    plan_wake_delivery, prepare_wake_pass, sanitize_wake_failure_reason, select_due_checks,
    select_prune_targets, validate_checks_config, CheckEvent, CheckListRow, CheckRow,
    CheckRunSummaryRow, CheckStatusInput, ChecksDeferredSummary, CommandResolutionContext,
    CommitCheckRunInput, CommitError, ConfigValue, DetectStagnationInput, DueCheck, DueError,
    EventKeyTaskRow, ExistingCheckRow, FinalizeError, FinalizeTickInput, FinalizeTickStatus,
    MirrorCheckValues, MirrorOp, OpenStagnationNotice, OpenTask, PruneRunRow, PruneTickRow,
    ResolvedCommandTarget, StagnationCandidate, StagnationDecision, StagnationError,
    StatusCheckRow, StatusRunRow, StatusTickRow, StatusTickSummary, TaskStagnationConfig,
    ValidatedCheck, WakeCandidate, WakeCandidateSelection, WakeCandidateTransition,
    WakeCheckTaskRow, WakeDeliveryOutcome, WakeError, WakeIssueResult, WakeTaskState,
    CHECK_STAGNATION_KIND, CHECK_STDOUT_LIMIT, OTEL_DURATION_BUCKETS,
};
use serde::{
    de::{self, IgnoredAny, MapAccess, Visitor},
    Deserialize,
};
use serde_json::{json, value::RawValue, Value};

/// Maximum request size accepted on stdin for general operations (1 MiB).
///
/// Legitimate requests are small: `parse_events` carries at most
/// `CHECK_STDOUT_LIMIT` (64 KiB) of base64-encoded stdout (~88 KiB),
/// `due_info` carries one row (~1 KiB), and `select_due` / `validate_config`
/// carry the configured checks snapshot. Capping stdin at 1 MiB leaves ample
/// headroom for those requests while preventing unbounded memory allocation on
/// malformed input.
const MAX_STDIN_BYTES: usize = 1024 * 1024;

/// Maximum request size accepted on stdin for `plan_mirror_sync` (8 MiB).
///
/// `validate_config` accepts up to `MAX_STDIN_BYTES` (1 MiB) of `config` +
/// `command_context`, and its output (`checks`) repeats each check's arguments
/// three times across `command`, `command_identity`, and `argv` (with
/// `command_identity` and `argv[0]` expanding relative commands to resolved
/// `real_path` values plus defaulted fields). When those validated `checks`
/// are handed off to `plan_mirror_sync` together with `existing` SQLite
/// `checks` rows (`command`, `prev_command`, `env`, etc.), the combined
/// payload grows to several times the `validate_config` input size.
/// Capping `plan_mirror_sync` at 8 MiB (8x `MAX_STDIN_BYTES`) accommodates
/// the ~3x `checks` triplication plus `existing` rows while keeping non-snapshot
/// operations strictly bounded at `MAX_STDIN_BYTES` (1 MiB).
const MAX_PLAN_MIRROR_SYNC_STDIN_BYTES: usize = 8 * 1024 * 1024;

/// Maximum request size accepted on stdin for DB snapshot operations (64 MiB).
///
/// Snapshot ops receive full table rows without display-limit truncation so
/// pure aggregation matches SQLite semantics:
/// - `check_status_data`: 30 days (`CHECK_RETENTION_DAYS`) × 1 tick/min =
///   43,200 `check_ticks` rows (~215–230 B/row ≈ 9.3–9.9 MB) + 30 days of
///   `check_runs` (e.g. 10 runs/min = 432,000 rows × ~72–75 B/row ≈ 31–32.4 MB)
///   + `checks` rows (~0.1–0.2 MB) ≈ 41–42.5 MB worst case.
/// - `select_prune_targets`: 43,200 `ticks` (~3.7 MB) + 432,000 `runs`
///   (~36.7 MB) ≈ 40.4 MB worst case (with headroom for prune backlog).
/// - `check_list_data`: `checks` (~0.5 MB) + 30 days of `check_runs`
///   (~180 B/row × 216,000 rows ≈ 38.9 MB) ≈ 39.4 MB.
/// - `check_event_keys` / `wake_prepare` / `wake_evaluate_pass` /
///   `detect_stagnation`: cumulative `check_tasks` snapshots (and
///   `wake_prepare` -> `wake_evaluate_pass` handoff), which are not pruned.
/// - `difftest_run` (`op` omitted/null with `schema` or `run`): carries the
///   `open_tasks` snapshot from `check_tasks`/`tasks` (plus `parsed_events`
///   and `checks`), so large check names × many events or many duplicate open
///   tasks for a key can exceed 1 MiB while `raw_stdout` stays bounded at
///   `CHECK_STDOUT_LIMIT` (64 KiB).
///
/// Capping snapshot ops at 64 MiB (67,108,864 bytes) gives ~1.5x+ headroom
/// above the ~40–42 MB 30-day worst case while still bounding memory.
const MAX_SNAPSHOT_STDIN_BYTES: usize = 64 * 1024 * 1024;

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
/// Prefix the type with `deny_unknown_fields` to reject unknown keys as `invalid_request`.
macro_rules! impl_map_deserialize {
    (
        deny_unknown_fields $ty:ident, $expecting:literal {
            $( $field:ident : $fty:ty $( => $parse_ty:ty )? = $mode:ident $( ( $default:expr ) )? ),* $(,)?
        }
    ) => {
        impl_map_deserialize!(@impl true, $ty, $expecting {
            $( $field : $fty $( => $parse_ty )? = $mode $( ( $default ) )? ),*
        });
    };
    (
        $ty:ident, $expecting:literal {
            $( $field:ident : $fty:ty $( => $parse_ty:ty )? = $mode:ident $( ( $default:expr ) )? ),* $(,)?
        }
    ) => {
        impl_map_deserialize!(@impl false, $ty, $expecting {
            $( $field : $fty $( => $parse_ty )? = $mode $( ( $default ) )? ),*
        });
    };
    (
        @impl $deny_unknown:tt, $ty:ident, $expecting:literal {
            $( $field:ident : $fty:ty $( => $parse_ty:ty )? = $mode:ident $( ( $default:expr ) )? ),*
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
                                    impl_map_deserialize!(@unknown $deny_unknown, map, key, &[$(stringify!($field)),*]);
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
    (@unknown true, $map:ident, $key:ident, $expected:expr) => {
        return Err(de::Error::unknown_field($key.as_str(), $expected));
    };
    (@unknown false, $map:ident, $key:ident, $expected:expr) => {
        $map.next_value::<IgnoredAny>()?;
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

const MAX_CONFIG_JSON_DEPTH: usize = 128;

#[derive(Debug, Clone, PartialEq, Eq)]
enum RawConfigParseError {
    NonFiniteNumber(String),
    RecursionLimitExceeded(String),
    InvalidRequest(String),
}

fn parse_finite_f64_token(
    token: &str,
    parse_err_msg: &str,
) -> Result<ConfigValue, RawConfigParseError> {
    let parsed: f64 = token
        .parse()
        .map_err(|_| RawConfigParseError::InvalidRequest(parse_err_msg.to_string()))?;
    if !parsed.is_finite() {
        return Err(RawConfigParseError::NonFiniteNumber(
            "number must be finite".into(),
        ));
    }
    Ok(ConfigValue::Float(parsed))
}

/// Classify a raw JSON number token strictly per RFC 8259 without `deserialize_any`.
fn parse_config_number(token: &str) -> Result<ConfigValue, RawConfigParseError> {
    let bytes = token.as_bytes();
    let mut i = 0;

    if bytes.get(i) == Some(&b'-') {
        i += 1;
    }

    match bytes.get(i) {
        Some(b'0') => {
            i += 1;
            if matches!(bytes.get(i), Some(b'0'..=b'9')) {
                return Err(RawConfigParseError::InvalidRequest(
                    "leading zero in JSON number".into(),
                ));
            }
        }
        Some(b'1'..=b'9') => {
            i += 1;
            while matches!(bytes.get(i), Some(b'0'..=b'9')) {
                i += 1;
            }
        }
        _ => {
            return Err(RawConfigParseError::InvalidRequest(
                "invalid JSON number".into(),
            ));
        }
    }

    let mut is_float = false;
    if bytes.get(i) == Some(&b'.') {
        is_float = true;
        i += 1;
        if !matches!(bytes.get(i), Some(b'0'..=b'9')) {
            return Err(RawConfigParseError::InvalidRequest(
                "missing fractional digits in JSON number".into(),
            ));
        }
        while matches!(bytes.get(i), Some(b'0'..=b'9')) {
            i += 1;
        }
    }

    if matches!(bytes.get(i), Some(b'e' | b'E')) {
        is_float = true;
        i += 1;
        if matches!(bytes.get(i), Some(b'+' | b'-')) {
            i += 1;
        }
        if !matches!(bytes.get(i), Some(b'0'..=b'9')) {
            return Err(RawConfigParseError::InvalidRequest(
                "missing exponent digits in JSON number".into(),
            ));
        }
        while matches!(bytes.get(i), Some(b'0'..=b'9')) {
            i += 1;
        }
    }

    if i != bytes.len() {
        return Err(RawConfigParseError::InvalidRequest(
            "trailing characters in JSON number".into(),
        ));
    }

    if is_float {
        parse_finite_f64_token(token, "invalid float literal")
    } else if token == "-0" || token == "0" {
        Ok(ConfigValue::Int(0))
    } else if let Ok(v) = token.parse::<i64>() {
        Ok(ConfigValue::Int(v))
    } else if let Ok(v) = token.parse::<u64>() {
        Ok(ConfigValue::Uint(v))
    } else {
        // Integers outside `i64::MIN..=u64::MAX` behave like Python `float(n)`:
        // rejected as non-int for integer fields and finite-checked for float fields.
        parse_finite_f64_token(token, "invalid integer literal")
    }
}

struct JsonConfigParser<'a> {
    bytes: &'a [u8],
    pos: usize,
    depth: usize,
}

impl<'a> JsonConfigParser<'a> {
    fn new(raw: &'a str) -> Self {
        Self {
            bytes: raw.as_bytes(),
            pos: 0,
            depth: 0,
        }
    }

    fn skip_ws(&mut self) {
        while matches!(
            self.bytes.get(self.pos),
            Some(b' ' | b'\t' | b'\n' | b'\r')
        ) {
            self.pos += 1;
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn enter_container(&mut self) -> Result<(), RawConfigParseError> {
        if self.depth >= MAX_CONFIG_JSON_DEPTH {
            return Err(RawConfigParseError::RecursionLimitExceeded(
                "recursion limit exceeded".into(),
            ));
        }
        self.depth += 1;
        Ok(())
    }

    fn parse_value(&mut self) -> Result<ConfigValue, RawConfigParseError> {
        self.skip_ws();
        match self.peek() {
            Some(b'{') => self.parse_object(),
            Some(b'[') => self.parse_array(),
            Some(b'"') => self.parse_string().map(ConfigValue::String),
            Some(b't') if self.bytes[self.pos..].starts_with(b"true") => {
                self.pos += 4;
                Ok(ConfigValue::Bool(true))
            }
            Some(b'f') if self.bytes[self.pos..].starts_with(b"false") => {
                self.pos += 5;
                Ok(ConfigValue::Bool(false))
            }
            Some(b'n') if self.bytes[self.pos..].starts_with(b"null") => {
                self.pos += 4;
                Ok(ConfigValue::Null)
            }
            Some(b'-' | b'0'..=b'9') => self.parse_number(),
            _ => Err(RawConfigParseError::InvalidRequest(
                "unexpected token in config JSON".into(),
            )),
        }
    }

    fn parse_string(&mut self) -> Result<String, RawConfigParseError> {
        if self.peek() != Some(b'"') {
            return Err(RawConfigParseError::InvalidRequest("expected string".into()));
        }
        let start = self.pos;
        let mut i = start + 1;
        while i < self.bytes.len() {
            match self.bytes[i] {
                b'\\' => {
                    i += 2;
                    if i > self.bytes.len() {
                        return Err(RawConfigParseError::InvalidRequest(
                            "unterminated escape in JSON string".into(),
                        ));
                    }
                }
                b'"' => {
                    let slice = std::str::from_utf8(&self.bytes[start..=i]).map_err(|_| {
                        RawConfigParseError::InvalidRequest("invalid UTF-8 in JSON string".into())
                    })?;
                    self.pos = i + 1;
                    return serde_json::from_str::<String>(slice)
                        .map_err(|e| RawConfigParseError::InvalidRequest(e.to_string()));
                }
                _ => i += 1,
            }
        }
        Err(RawConfigParseError::InvalidRequest(
            "unterminated JSON string".into(),
        ))
    }

    fn parse_number(&mut self) -> Result<ConfigValue, RawConfigParseError> {
        let start = self.pos;
        while matches!(
            self.peek(),
            Some(b'-' | b'+' | b'.' | b'e' | b'E' | b'0'..=b'9')
        ) {
            self.pos += 1;
        }
        let token = std::str::from_utf8(&self.bytes[start..self.pos]).map_err(|_| {
            RawConfigParseError::InvalidRequest("invalid UTF-8 in JSON number".into())
        })?;
        parse_config_number(token)
    }

    fn parse_array(&mut self) -> Result<ConfigValue, RawConfigParseError> {
        self.enter_container()?;
        self.pos += 1;
        self.skip_ws();
        let mut items = Vec::new();
        if self.peek() == Some(b']') {
            self.pos += 1;
            self.depth -= 1;
            return Ok(ConfigValue::Array(items));
        }
        let result = loop {
            items.push(self.parse_value()?);
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    break Ok(ConfigValue::Array(items));
                }
                _ => {
                    break Err(RawConfigParseError::InvalidRequest(
                        "expected ',' or ']' in JSON array".into(),
                    ));
                }
            }
        };
        self.depth -= 1;
        result
    }

    fn parse_object(&mut self) -> Result<ConfigValue, RawConfigParseError> {
        self.enter_container()?;
        self.pos += 1;
        self.skip_ws();
        let mut table = BTreeMap::new();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            self.depth -= 1;
            return Ok(ConfigValue::Table(table));
        }
        let result = loop {
            self.skip_ws();
            let key = self.parse_string()?;
            self.skip_ws();
            if self.peek() != Some(b':') {
                break Err(RawConfigParseError::InvalidRequest(
                    "expected ':' in JSON object".into(),
                ));
            }
            self.pos += 1;
            let val = self.parse_value()?;
            if table.insert(key.clone(), val).is_some() {
                break Err(RawConfigParseError::InvalidRequest(format!(
                    "duplicate key {key:?}"
                )));
            }
            self.skip_ws();
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    break Ok(ConfigValue::Table(table));
                }
                _ => {
                    break Err(RawConfigParseError::InvalidRequest(
                        "expected ',' or '}' in JSON object".into(),
                    ));
                }
            }
        };
        self.depth -= 1;
        result
    }
}

/// Parse a validated raw JSON slice into `ConfigValue` without `arbitrary_precision`'s
/// `deserialize_any` `$serde_json::private::Number` coercion.
fn parse_raw_config_value(raw: &str) -> Result<ConfigValue, RawConfigParseError> {
    let mut parser = JsonConfigParser::new(raw);
    let value = parser.parse_value()?;
    parser.skip_ws();
    if parser.pos != parser.bytes.len() {
        return Err(RawConfigParseError::InvalidRequest(
            "trailing characters in config JSON".into(),
        ));
    }
    Ok(value)
}

struct StrictMap<V>(BTreeMap<String, V>);

impl<V> From<StrictMap<V>> for BTreeMap<String, V> {
    fn from(value: StrictMap<V>) -> Self {
        value.0
    }
}

impl<'de, V: Deserialize<'de>> Deserialize<'de> for StrictMap<V> {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        struct StrictMapVisitor<V>(std::marker::PhantomData<V>);

        impl<'de, V: Deserialize<'de>> Visitor<'de> for StrictMapVisitor<V> {
            type Value = StrictMap<V>;

            fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
                formatter.write_str("a JSON object with unique keys")
            }

            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut out = BTreeMap::new();
                while let Some((key, value)) = map.next_entry::<String, V>()? {
                    if out.insert(key.clone(), value).is_some() {
                        return Err(de::Error::custom(format!("duplicate key {key:?}")));
                    }
                }
                Ok(StrictMap(out))
            }
        }

        deserializer.deserialize_map(StrictMapVisitor(std::marker::PhantomData))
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
    parsed_events: Option<Vec<DifftestParsedEventInput>>,
}

impl_map_deserialize!(DifftestRunCaseRequest, "a difftest run case object" {
    schema: i64 = required,
    tick: Option<DifftestTickInput> = optional,
    run: DifftestRunInput = required,
    checks: Vec<DifftestCheckInput> = required,
    open_tasks: Vec<DifftestOpenTaskInput> = required,
    parsed_events: Option<Vec<DifftestParsedEventInput>> = optional,
});

#[derive(Debug)]
struct DifftestParsedEventInput {
    dedup_key: String,
    title: String,
    body: String,
}

impl_map_deserialize!(deny_unknown_fields DifftestParsedEventInput, "a parsed event object" {
    dedup_key: String = required,
    title: String = required,
    body: String = required,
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

#[derive(Debug)]
struct ResolvedCommandTargetInput {
    real_path: String,
    is_file: bool,
}

impl_map_deserialize!(deny_unknown_fields ResolvedCommandTargetInput, "a resolved command target object" {
    real_path: String = required,
    is_file: bool = required,
});

#[derive(Debug)]
struct CommandContextInput {
    checkout_root: String,
    resolved_commands: BTreeMap<String, ResolvedCommandTargetInput>,
}

impl_map_deserialize!(deny_unknown_fields CommandContextInput, "a command_context object" {
    checkout_root: String = required,
    resolved_commands: BTreeMap<String, ResolvedCommandTargetInput> => StrictMap<ResolvedCommandTargetInput> = required,
});

#[derive(Debug)]
struct ValidateConfigRequest {
    config: Box<RawValue>,
    command_context: CommandContextInput,
}

impl_map_deserialize!(ValidateConfigRequest, "a validate_config request object" {
    config: Box<RawValue> = required,
    command_context: CommandContextInput = required,
});

#[derive(Debug)]
struct ExistingCheckRowInput {
    name: String,
    interval: f64,
    command: String,
    timeout: f64,
    skill: String,
    env: String,
    fault_threshold: i64,
    enabled: bool,
    toml_order: i64,
    fault_count: i64,
    prev_command: String,
}

impl_map_deserialize!(ExistingCheckRowInput, "an existing check row object" {
    name: String = required,
    interval: f64 => FiniteF64 = required,
    command: String = required,
    timeout: f64 => FiniteF64 = required,
    skill: String = required,
    env: String = required,
    fault_threshold: i64 = required,
    enabled: bool => ClockAnomaly = required,
    toml_order: i64 = required,
    fault_count: i64 = required,
    prev_command: String = required,
});

#[derive(Debug)]
struct ValidatedCheckInput {
    name: String,
    interval: f64,
    command: String,
    command_identity: String,
    argv: Vec<String>,
    timeout: f64,
    skill: String,
    env: BTreeMap<String, String>,
    fault_threshold: i64,
    enabled: bool,
    toml_order: i64,
}

impl_map_deserialize!(deny_unknown_fields ValidatedCheckInput, "a validated check object" {
    name: String = required,
    interval: f64 => FiniteF64 = required,
    command: String = required,
    command_identity: String = required,
    argv: Vec<String> = required,
    timeout: f64 => FiniteF64 = required,
    skill: String = required,
    env: BTreeMap<String, String> => StrictMap<String> = required,
    fault_threshold: i64 = required,
    enabled: bool = required,
    toml_order: i64 = required,
});

#[derive(Debug)]
struct PlanMirrorSyncRequest {
    existing: Vec<ExistingCheckRowInput>,
    checks: Vec<ValidatedCheckInput>,
}

impl_map_deserialize!(PlanMirrorSyncRequest, "a plan_mirror_sync request object" {
    existing: Vec<ExistingCheckRowInput> = required,
    checks: Vec<ValidatedCheckInput> = required,
});

#[derive(Debug)]
struct TaskStagnationConfigInput {
    enabled: bool,
    threshold_seconds: i64,
    active_threshold_seconds: Option<i64>,
    renotify_seconds: Option<i64>,
}

impl_map_deserialize!(deny_unknown_fields TaskStagnationConfigInput, "a task_stagnation config object" {
    enabled: bool = required,
    threshold_seconds: i64 = required,
    active_threshold_seconds: Option<i64> = optional,
    renotify_seconds: Option<i64> = optional,
});

#[derive(Debug)]
struct StagnationCandidateInput {
    task_id: String,
    kind: String,
    lane: String,
    created_at: String,
    updated_at: Option<String>,
    claimed_at: Option<String>,
    is_stagnation_notice: Option<bool>,
}

impl_map_deserialize!(StagnationCandidateInput, "a stagnation candidate object" {
    task_id: String = required,
    kind: String = required,
    lane: String = required,
    created_at: String = required,
    updated_at: Option<String> = optional,
    claimed_at: Option<String> = optional,
    is_stagnation_notice: Option<bool> = optional,
});

#[derive(Debug)]
struct OpenStagnationNoticeInput {
    task_id: String,
    request: String,
    kind: Option<String>,
    lane: Option<String>,
}

// `kind` and `lane` use `= optional`, following the existing adapter convention
// where explicit JSON `null` is treated identically to omitting the field.
impl_map_deserialize!(OpenStagnationNoticeInput, "an open stagnation notice object" {
    task_id: String = required,
    request: String = required,
    kind: Option<String> = optional,
    lane: Option<String> = optional,
});

#[derive(Debug)]
struct DetectStagnationRequest {
    config: TaskStagnationConfigInput,
    now_ts: f64,
    candidates: Vec<StagnationCandidateInput>,
    open_notice: Option<OpenStagnationNoticeInput>,
    last_done_at: Option<String>,
    last_done_request: Option<String>,
}

impl_map_deserialize!(DetectStagnationRequest, "a detect_stagnation request object" {
    config: TaskStagnationConfigInput = required,
    now_ts: f64 => FiniteF64 = required,
    candidates: Vec<StagnationCandidateInput> = required,
    open_notice: Option<OpenStagnationNoticeInput> = required,
    last_done_at: Option<String> = required,
    last_done_request: Option<String> = optional,
});

#[derive(Debug)]
struct WakeTaskStateInput {
    lane: String,
    pane: String,
    run: String,
}

impl_map_deserialize!(deny_unknown_fields WakeTaskStateInput, "a wake task state object" {
    lane: String = required,
    pane: String = required,
    run: String = required,
});

#[derive(Debug)]
struct WakeCheckTaskRowInput {
    task_id: String,
    check_name: String,
    kind: String,
    dedup_key: String,
    skill: String,
    needs_wake: bool,
    notified_at: Option<String>,
    last_wake_attempt_at: Option<String>,
    created_at: String,
    task: Option<WakeTaskStateInput>,
}

impl_map_deserialize!(deny_unknown_fields WakeCheckTaskRowInput, "a wake check_task row object" {
    task_id: String = required,
    check_name: String = required,
    kind: String = required,
    dedup_key: String = required,
    skill: String = required,
    needs_wake: bool => ClockAnomaly = required,
    notified_at: Option<String> = required,
    last_wake_attempt_at: Option<String> = required,
    created_at: String = required,
    task: Option<WakeTaskStateInput> = required,
});

#[derive(Debug)]
struct WakePrepareRequest {
    rows: Vec<WakeCheckTaskRowInput>,
    skip_task_ids: Vec<String>,
    delivery_enabled: bool,
}

impl_map_deserialize!(WakePrepareRequest, "a wake_prepare request object" {
    rows: Vec<WakeCheckTaskRowInput> = required,
    skip_task_ids: Vec<String> = required,
    delivery_enabled: bool = required,
});

#[derive(Debug)]
struct WakeCandidateInput {
    task_id: String,
    check_name: String,
    kind: String,
    dedup_key: String,
    skill: String,
    created_at: String,
    last_wake_attempt_at: Option<String>,
}

impl_map_deserialize!(deny_unknown_fields WakeCandidateInput, "a wake candidate object" {
    task_id: String = required,
    check_name: String = required,
    kind: String = required,
    dedup_key: String = required,
    skill: String = required,
    created_at: String = required,
    last_wake_attempt_at: Option<String> = required,
});

#[derive(Debug)]
struct WakeDeliveryOutcomeInput {
    task_id: String,
    delivered: bool,
    attempt_at: Option<String>,
    remaining_budget_sec: f64,
}

impl_map_deserialize!(deny_unknown_fields WakeDeliveryOutcomeInput, "a wake delivery outcome object" {
    task_id: String = required,
    delivered: bool = required,
    attempt_at: Option<String> = required,
    remaining_budget_sec: f64 => FiniteF64 = required,
});

#[derive(Debug)]
struct WakeEvaluatePassRequest {
    candidates: Vec<WakeCandidateInput>,
    outcomes: Vec<WakeDeliveryOutcomeInput>,
    item_timeout_sec: f64,
    cb_limit: usize,
}

impl_map_deserialize!(WakeEvaluatePassRequest, "a wake_evaluate_pass request object" {
    candidates: Vec<WakeCandidateInput> = required,
    outcomes: Vec<WakeDeliveryOutcomeInput> = required,
    item_timeout_sec: f64 => FiniteF64 = required,
    cb_limit: usize = required,
});

#[derive(Debug)]
struct WakeDeliveryCandidateInput {
    task_id: String,
    check_name: String,
    kind: String,
    skill: String,
}

impl_map_deserialize!(deny_unknown_fields WakeDeliveryCandidateInput, "a wake delivery candidate object" {
    task_id: String = required,
    check_name: String = required,
    kind: String = required,
    skill: String = required,
});

#[derive(Debug)]
struct WakeIssueResultInput {
    timed_out: bool,
    exit_code: Option<i64>,
    stderr: String,
    remaining_after_issue: f64,
}

impl_map_deserialize!(deny_unknown_fields WakeIssueResultInput, "a wake issue result object" {
    timed_out: bool = required,
    exit_code: Option<i64> = required,
    stderr: String = required,
    remaining_after_issue: f64 => FiniteF64 = required,
});

#[derive(Debug)]
struct WakePlanDeliveryRequest {
    candidate: WakeDeliveryCandidateInput,
    issue_result: Option<WakeIssueResultInput>,
}

impl_map_deserialize!(WakePlanDeliveryRequest, "a wake_plan_delivery request object" {
    candidate: WakeDeliveryCandidateInput = required,
    issue_result: Option<WakeIssueResultInput> = required,
});

#[derive(Debug)]
struct WakeFormatReasonsRequest {
    reasons: Vec<String>,
    limit: usize,
}

impl_map_deserialize!(WakeFormatReasonsRequest, "a wake_format_reasons request object" {
    reasons: Vec<String> = required,
    limit: usize = required,
});

#[derive(Debug)]
struct FinalizeTickRequest {
    tick_id: i64,
    proposed_status: String,
    proposed_exit_code: i64,
    started_at: String,
    finished_at: String,
    checks_deferred: Option<u64>,
    wake_failed: u64,
    unnotified_tasks: Option<u64>,
    elapsed_sec: f64,
    error_msg: Option<String>,
    db_error: Option<String>,
    end_wake_skipped: bool,
}

impl_map_deserialize!(FinalizeTickRequest, "a finalize_tick request object" {
    tick_id: i64 = required,
    proposed_status: String = required,
    proposed_exit_code: i64 = required,
    started_at: String = required,
    finished_at: String = required,
    checks_deferred: Option<u64> = required,
    wake_failed: u64 = required,
    unnotified_tasks: Option<u64> = required,
    elapsed_sec: f64 => FiniteF64 = required,
    error_msg: Option<String> = required,
    db_error: Option<String> = required,
    end_wake_skipped: bool = required,
});

#[derive(Debug)]
struct PruneRunRowInput {
    id: i64,
    tick_id: i64,
    started_at: String,
}

impl_map_deserialize!(deny_unknown_fields PruneRunRowInput, "a prune run row object" {
    id: i64 = required,
    tick_id: i64 = required,
    started_at: String = required,
});

#[derive(Debug)]
struct PruneTickRowInput {
    id: i64,
    started_at: String,
    has_runs: bool,
}

impl_map_deserialize!(deny_unknown_fields PruneTickRowInput, "a prune tick row object" {
    id: i64 = required,
    started_at: String = required,
    has_runs: bool = required,
});

#[derive(Debug)]
struct SelectPruneTargetsRequest {
    cutoff_at: String,
    current_tick_id: i64,
    batch_size: usize,
    runs: Vec<PruneRunRowInput>,
    ticks: Vec<PruneTickRowInput>,
}

impl_map_deserialize!(SelectPruneTargetsRequest, "a select_prune_targets request object" {
    cutoff_at: String = required,
    current_tick_id: i64 = required,
    batch_size: usize = required,
    runs: Vec<PruneRunRowInput> = required,
    ticks: Vec<PruneTickRowInput> = required,
});

#[derive(Debug)]
struct EventKeyTaskRowInput {
    check_name: String,
    kind: String,
    dedup_key: String,
}

impl_map_deserialize!(deny_unknown_fields EventKeyTaskRowInput, "an event key task row object" {
    check_name: String = required,
    kind: String = required,
    dedup_key: String = required,
});

#[derive(Debug)]
struct CheckEventKeysRequest {
    check_name: String,
    keys: Vec<String>,
    check_tasks: Option<Vec<EventKeyTaskRowInput>>,
}

impl_map_deserialize!(CheckEventKeysRequest, "a check_event_keys request object" {
    check_name: String = required,
    keys: Vec<String> = required,
    check_tasks: Option<Vec<EventKeyTaskRowInput>> = required,
});

#[derive(Debug)]
struct CheckListRowInput {
    name: String,
    enabled: bool,
    interval: f64,
    command: String,
    skill: String,
    timeout: f64,
    fault_threshold: i64,
    fault_count: i64,
    toml_order: i64,
}

impl_map_deserialize!(deny_unknown_fields CheckListRowInput, "a check_list row object" {
    name: String = required,
    enabled: bool => ClockAnomaly = required,
    interval: f64 => FiniteF64 = required,
    command: String = required,
    skill: String = required,
    timeout: f64 => FiniteF64 = required,
    fault_threshold: i64 = required,
    fault_count: i64 = required,
    toml_order: i64 = required,
});

#[derive(Debug)]
struct CheckListRunRowInput {
    id: i64,
    check_name: String,
    started_at: String,
    finished_at: String,
    exit_code: Option<i64>,
    outcome: String,
}

impl_map_deserialize!(deny_unknown_fields CheckListRunRowInput, "a check_list run row object" {
    id: i64 = required,
    check_name: String = required,
    started_at: String = required,
    finished_at: String = required,
    exit_code: Option<i64> = required,
    outcome: String = required,
});

#[derive(Debug)]
struct CheckListDataRequest {
    include_diagnostics: bool,
    checks: Option<Vec<CheckListRowInput>>,
    check_runs: Option<Vec<CheckListRunRowInput>>,
}

impl_map_deserialize!(CheckListDataRequest, "a check_list_data request object" {
    include_diagnostics: bool = required,
    checks: Option<Vec<CheckListRowInput>> = required,
    check_runs: Option<Vec<CheckListRunRowInput>> = required,
});

#[derive(Debug)]
struct StatusTickRowInput {
    id: i64,
    started_at: String,
    finished_at: Option<String>,
    status: String,
    wake_failed: u64,
    unnotified_tasks: u64,
    checks_deferred: Option<u64>,
    wake_disabled: i64,
}

impl_map_deserialize!(deny_unknown_fields StatusTickRowInput, "a status tick row object" {
    id: i64 = required,
    started_at: String = required,
    finished_at: Option<String> = required,
    status: String = required,
    wake_failed: u64 = required,
    unnotified_tasks: u64 = required,
    checks_deferred: Option<u64> = required,
    wake_disabled: i64 = default (0),
});

#[derive(Debug)]
struct StatusRunRowInput {
    started_at: String,
    events_deferred: Option<u64>,
}

impl_map_deserialize!(deny_unknown_fields StatusRunRowInput, "a status run row object" {
    started_at: String = required,
    events_deferred: Option<u64> = required,
});

#[derive(Debug)]
struct StatusCheckRowInput {
    name: String,
    enabled: bool,
    interval: f64,
    last_started: Option<String>,
    last_actual_started_at: Option<String>,
    last_outcome: Option<String>,
}

impl_map_deserialize!(deny_unknown_fields StatusCheckRowInput, "a status check row object" {
    name: String = required,
    enabled: bool => ClockAnomaly = required,
    interval: f64 => FiniteF64 = required,
    last_started: Option<String> = required,
    last_actual_started_at: Option<String> = required,
    last_outcome: Option<String> = required,
});

#[derive(Debug)]
struct StatusChecksDeferredInput {
    total: u64,
    ticks: usize,
}

impl_map_deserialize!(deny_unknown_fields StatusChecksDeferredInput, "a checks_deferred_24h object" {
    total: u64 = required,
    ticks: usize = required,
});

#[derive(Debug)]
struct StatusTickSummaryInput {
    last_ok_tick_at: Option<String>,
    running_leftover_count: usize,
    running_in_progress_count: usize,
    last_completed_wake_failed: Option<u64>,
    checks_deferred_24h: StatusChecksDeferredInput,
}

impl_map_deserialize!(deny_unknown_fields StatusTickSummaryInput, "a tick_summary object" {
    last_ok_tick_at: Option<String> = required,
    running_leftover_count: usize = required,
    running_in_progress_count: usize = required,
    last_completed_wake_failed: Option<u64> = required,
    checks_deferred_24h: StatusChecksDeferredInput = required,
});

#[derive(Debug)]
struct CheckStatusDataRequest {
    now_ts: f64,
    limit: i64,
    check_ticks: Option<Vec<StatusTickRowInput>>,
    tick_summary: Option<StatusTickSummaryInput>,
    unnotified_tasks: Option<u64>,
    check_runs: Option<Vec<StatusRunRowInput>>,
    checks: Option<Vec<StatusCheckRowInput>>,
}

impl_map_deserialize!(CheckStatusDataRequest, "a check_status_data request object" {
    now_ts: f64 => FiniteF64 = required,
    limit: i64 = required,
    check_ticks: Option<Vec<StatusTickRowInput>> = required,
    tick_summary: Option<StatusTickSummaryInput> = optional,
    unnotified_tasks: Option<u64> = required,
    check_runs: Option<Vec<StatusRunRowInput>> = required,
    checks: Option<Vec<StatusCheckRowInput>> = required,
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

#[cfg(test)]
fn handle_json(input: &str) -> Result<Result<Value, AdapterError>, serde_json::Error> {
    // First validate that stdin is syntactically valid JSON without materialising
    // a `serde_json::Value` tree (which under `arbitrary_precision` turns
    // `{"$serde_json::private::Number": ...}` into numbers).
    serde_json::from_str::<IgnoredAny>(input)?;
    Ok(handle_str(input))
}

#[cfg(test)]
fn handle_str(input: &str) -> Result<Value, AdapterError> {
    let header_res = serde_json::from_str::<RequestHeader>(input);
    handle_str_with_header(input, header_res)
}

fn handle_str_with_header(
    input: &str,
    header_res: Result<RequestHeader, serde_json::Error>,
) -> Result<Value, AdapterError> {
    let header = header_res.map_err(AdapterError::invalid_request)?;

    if let Some(op) = header.op {
        return match op.as_str() {
            "parse_events" => handle_parse_events(input),
            "due_info" => handle_due_info(input),
            "select_due" => handle_select_due(input),
            "validate_config" => handle_validate_config(input),
            "plan_mirror_sync" => handle_plan_mirror_sync(input),
            "detect_stagnation" => handle_detect_stagnation(input),
            "wake_prepare" => handle_wake_prepare(input),
            "wake_evaluate_pass" => handle_wake_evaluate_pass(input),
            "wake_plan_delivery" => handle_wake_plan_delivery(input),
            "wake_format_reasons" => handle_wake_format_reasons(input),
            "finalize_tick" => handle_finalize_tick(input),
            "select_prune_targets" => handle_select_prune_targets(input),
            "check_event_keys" => handle_check_event_keys(input),
            "check_list_data" => handle_check_list_data(input),
            "check_status_data" => handle_check_status_data(input),
            other => Err(AdapterError::new(
                "unsupported_op",
                format!(
                    "unsupported op {other:?}; supported: parse_events, due_info, select_due, validate_config, plan_mirror_sync, detect_stagnation, wake_prepare, wake_evaluate_pass, wake_plan_delivery, wake_format_reasons, finalize_tick, select_prune_targets, check_event_keys, check_list_data, check_status_data"
                ),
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

fn validate_config_error_json(code: &str, message: &str) -> Value {
    json!({
        "ok": true,
        "op": "validate_config",
        "valid": false,
        "error": {
            "code": code,
            "message": message,
        },
    })
}

fn handle_validate_config(input: &str) -> Result<Value, AdapterError> {
    let request: ValidateConfigRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let config = match parse_raw_config_value(request.config.get()) {
        Ok(config) => config,
        Err(RawConfigParseError::NonFiniteNumber(message)) => {
            return Ok(validate_config_error_json("non_finite_number", &message));
        }
        Err(RawConfigParseError::RecursionLimitExceeded(message)) => {
            return Ok(validate_config_error_json(
                "recursion_limit_exceeded",
                &message,
            ));
        }
        Err(RawConfigParseError::InvalidRequest(message)) => {
            return Err(AdapterError::new("invalid_request", message));
        }
    };
    let ctx = CommandResolutionContext {
        checkout_root: request.command_context.checkout_root,
        resolved_commands: request
            .command_context
            .resolved_commands
            .into_iter()
            .map(|(k, v)| {
                (
                    k,
                    ResolvedCommandTarget {
                        real_path: v.real_path,
                        is_file: v.is_file,
                    },
                )
            })
            .collect(),
    };

    match validate_checks_config(&config, &ctx) {
        Ok(validated) => Ok(json!({
            "ok": true,
            "op": "validate_config",
            "valid": true,
            "checks": validated.checks.iter().map(|c| json!({
                "name": c.name,
                "interval": c.interval,
                "command": c.command,
                "command_identity": c.command_identity,
                "argv": c.argv,
                "timeout": c.timeout,
                "skill": c.skill,
                "env": c.env,
                "fault_threshold": c.fault_threshold,
                "enabled": c.enabled,
                "toml_order": c.toml_order,
            })).collect::<Vec<_>>(),
            "task_stagnation": {
                "enabled": validated.task_stagnation.enabled,
                "threshold_seconds": validated.task_stagnation.threshold_seconds,
                "active_threshold_seconds": validated.task_stagnation.active_threshold_seconds,
                "renotify_seconds": validated.task_stagnation.renotify_seconds,
            },
            "core_engine": {
                "c1": validated.core_engine.c1,
                "c2": validated.core_engine.c2,
                "c3": validated.core_engine.c3,
                "c4_c8": validated.core_engine.c4_c8,
                "c10": validated.core_engine.c10,
                "c11": validated.core_engine.c11,
                "c12": validated.core_engine.c12,
            },
        })),
        Err(error) => Ok(validate_config_error_json(error.code(), &error.to_string())),
    }
}

fn mirror_values_json(action: &'static str, v: &MirrorCheckValues) -> Value {
    json!({
        "action": action,
        "name": v.name,
        "interval": v.interval,
        "command": v.command,
        "timeout": v.timeout,
        "skill": v.skill,
        "env": v.env,
        "fault_threshold": v.fault_threshold,
        "enabled": v.enabled,
        "toml_order": v.toml_order,
        "fault_count": v.fault_count,
        "prev_command": v.prev_command,
    })
}

fn handle_plan_mirror_sync(input: &str) -> Result<Value, AdapterError> {
    let request: PlanMirrorSyncRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let existing: Vec<ExistingCheckRow> = request
        .existing
        .into_iter()
        .map(|row| ExistingCheckRow {
            name: row.name,
            interval: row.interval,
            command: row.command,
            timeout: row.timeout,
            skill: row.skill,
            env: row.env,
            fault_threshold: row.fault_threshold,
            enabled: row.enabled,
            toml_order: row.toml_order,
            fault_count: row.fault_count,
            prev_command: row.prev_command,
        })
        .collect();
    let checks: Vec<ValidatedCheck> = request
        .checks
        .into_iter()
        .map(|chk| ValidatedCheck {
            name: chk.name,
            interval: chk.interval,
            command: chk.command,
            command_identity: chk.command_identity,
            argv: chk.argv,
            timeout: chk.timeout,
            skill: chk.skill,
            env: chk.env,
            fault_threshold: chk.fault_threshold,
            enabled: chk.enabled,
            toml_order: chk.toml_order,
        })
        .collect();

    let ops = plan_checks_mirror_sync(&existing, &checks)
        .map_err(|error| AdapterError::new(error.code(), error.to_string()))?;

    let ops_json: Vec<Value> = ops
        .iter()
        .map(|op| match op {
            MirrorOp::Insert(v) => mirror_values_json("insert", v),
            MirrorOp::Update(v) => mirror_values_json("update", v),
            MirrorOp::Disable { name } => json!({
                "action": "disable",
                "name": name,
                "enabled": false,
                "fault_count": 0,
            }),
        })
        .collect();

    Ok(json!({
        "ok": true,
        "op": "plan_mirror_sync",
        "count": ops_json.len(),
        "ops": ops_json,
    }))
}

fn map_stagnation_error(error: StagnationError) -> AdapterError {
    AdapterError::new(error.code(), error.to_string())
}

fn handle_detect_stagnation(input: &str) -> Result<Value, AdapterError> {
    let request: DetectStagnationRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let config = TaskStagnationConfig {
        enabled: request.config.enabled,
        threshold_seconds: request.config.threshold_seconds,
        active_threshold_seconds: request
            .config
            .active_threshold_seconds
            .unwrap_or(request.config.threshold_seconds),
        renotify_seconds: request
            .config
            .renotify_seconds
            .unwrap_or(request.config.threshold_seconds),
    };
    let candidates: Vec<StagnationCandidate> = request
        .candidates
        .into_iter()
        .map(|c| StagnationCandidate {
            task_id: c.task_id,
            kind: c.kind,
            lane: c.lane,
            created_at: c.created_at,
            updated_at: c.updated_at,
            claimed_at: c.claimed_at,
            is_stagnation_notice: c.is_stagnation_notice,
        })
        .collect();
    let open_notice_lane = request.open_notice.as_ref().and_then(|n| n.lane.clone());
    if let Some(notice) = &request.open_notice {
        if let Some(kind) = notice.kind.as_deref() {
            if kind != CHECK_STAGNATION_KIND {
                return Err(AdapterError::new(
                    "invalid_request",
                    format!("open_notice.kind must be {CHECK_STAGNATION_KIND:?}, got {kind:?}"),
                ));
            }
        }
        if let Some(lane) = notice.lane.as_deref() {
            if lane == "done" {
                return Err(AdapterError::new(
                    "invalid_request",
                    "open_notice.lane must not be \"done\"",
                ));
            }
        }
    }
    let open_notice = request.open_notice.map(|n| OpenStagnationNotice {
        task_id: n.task_id,
        request: n.request,
    });

    let decision = detect_task_stagnation(&DetectStagnationInput {
        config: &config,
        now_ts: request.now_ts,
        candidates: &candidates,
        open_notice: open_notice.as_ref(),
        last_done_at: request.last_done_at.as_deref(),
        last_done_request: request.last_done_request.as_deref(),
    })
    .map_err(map_stagnation_error)?;

    if let (Some(notice), Some(notice_lane)) = (open_notice.as_ref(), open_notice_lane.as_deref()) {
        if let Some(row) = candidates.iter().find(|c| c.task_id == notice.task_id) {
            if row.lane != notice_lane {
                return Err(AdapterError::new(
                    "invalid_request",
                    format!(
                        "open_notice.lane ({notice_lane:?}) does not match candidate row lane ({:?}) for task_id {:?}",
                        row.lane, notice.task_id
                    ),
                ));
            }
        }
    }

    Ok(match decision {
        StagnationDecision::Disabled => json!({
            "ok": true,
            "op": "detect_stagnation",
            "action": "disabled",
        }),
        StagnationDecision::None {
            reason,
            oldest_task_id,
        } => {
            let mut obj = serde_json::Map::new();
            obj.insert("ok".to_string(), json!(true));
            obj.insert("op".to_string(), json!("detect_stagnation"));
            obj.insert("action".to_string(), json!("none"));
            obj.insert("reason".to_string(), json!(reason.as_str()));
            if let Some(oldest_task_id) = oldest_task_id {
                obj.insert("oldest_task_id".to_string(), json!(oldest_task_id));
            }
            Value::Object(obj)
        }
        StagnationDecision::Updated {
            task_id,
            oldest_task_id,
            request,
            request_changed,
        } => json!({
            "ok": true,
            "op": "detect_stagnation",
            "action": "updated",
            "task_id": task_id,
            "oldest_task_id": oldest_task_id,
            "request": request,
            "request_changed": request_changed,
        }),
        StagnationDecision::Suppressed {
            reason,
            last_done_at,
            oldest_task_id,
        } => json!({
            "ok": true,
            "op": "detect_stagnation",
            "action": "suppressed",
            "reason": reason.as_str(),
            "last_done_at": last_done_at,
            "oldest_task_id": oldest_task_id,
        }),
        StagnationDecision::Created {
            oldest_task_id,
            task,
        } => json!({
            "ok": true,
            "op": "detect_stagnation",
            "action": "created",
            "oldest_task_id": oldest_task_id,
            "task": {
                "check_name": task.check_name,
                "kind": task.kind,
                "dedup_key": task.dedup_key,
                "title": task.title,
                "request": task.request,
                "remaining": task.remaining,
                "lane": task.lane,
                "task_kind": task.task_kind,
                "done_when": task.done_when,
                "skill": task.skill,
                "needs_wake": task.needs_wake,
            },
        }),
    })
}

fn map_wake_error(error: WakeError) -> AdapterError {
    AdapterError::new(error.code(), error.to_string())
}

fn map_finalize_error(error: FinalizeError) -> AdapterError {
    AdapterError::new(error.code(), error.to_string())
}

fn wake_candidate_json(c: &WakeCandidate) -> Value {
    json!({
        "task_id": c.task_id,
        "check_name": c.check_name,
        "kind": c.kind,
        "dedup_key": c.dedup_key,
        "skill": c.skill,
        "created_at": c.created_at,
        "last_wake_attempt_at": c.last_wake_attempt_at,
    })
}

fn handle_wake_prepare(input: &str) -> Result<Value, AdapterError> {
    let request: WakePrepareRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let rows: Vec<WakeCheckTaskRow> = request
        .rows
        .into_iter()
        .map(|row| WakeCheckTaskRow {
            task_id: row.task_id,
            check_name: row.check_name,
            kind: row.kind,
            dedup_key: row.dedup_key,
            skill: row.skill,
            needs_wake: row.needs_wake,
            notified_at: row.notified_at,
            last_wake_attempt_at: row.last_wake_attempt_at,
            created_at: row.created_at,
            task: row.task.map(|t| WakeTaskState {
                lane: t.lane,
                pane: t.pane,
                run: t.run,
            }),
        })
        .collect();

    let plan = prepare_wake_pass(&rows, &request.skip_task_ids, request.delivery_enabled)
        .map_err(map_wake_error)?;

    let recovery_task_ids: Vec<&str> = plan
        .recovery
        .items
        .iter()
        .map(|i| i.task_id.as_str())
        .collect();
    let recovery_items: Vec<Value> = plan
        .recovery
        .items
        .iter()
        .map(|i| {
            json!({
                "task_id": i.task_id,
                "needs_wake": i.needs_wake,
                "preserves_notified_at": i.preserves_notified_at,
            })
        })
        .collect();

    let (selection_skipped, candidates_json) = match &plan.selection {
        WakeCandidateSelection::DeliveryDisabled => (true, Value::Null),
        WakeCandidateSelection::Enabled { candidates } => (
            false,
            Value::Array(candidates.iter().map(wake_candidate_json).collect()),
        ),
    };

    Ok(json!({
        "ok": true,
        "op": "wake_prepare",
        "recovery": {
            "task_ids": recovery_task_ids,
            "items": recovery_items,
            "sets_notified_at": plan.recovery.sets_notified_at,
        },
        "delivery_enabled": request.delivery_enabled,
        "selection_skipped": selection_skipped,
        "candidates": candidates_json,
    }))
}

fn handle_wake_evaluate_pass(input: &str) -> Result<Value, AdapterError> {
    let request: WakeEvaluatePassRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let candidates: Vec<WakeCandidate> = request
        .candidates
        .into_iter()
        .map(|c| WakeCandidate {
            task_id: c.task_id,
            check_name: c.check_name,
            kind: c.kind,
            dedup_key: c.dedup_key,
            skill: c.skill,
            created_at: c.created_at,
            last_wake_attempt_at: c.last_wake_attempt_at,
        })
        .collect();
    let outcomes: Vec<WakeDeliveryOutcome> = request
        .outcomes
        .into_iter()
        .map(|o| WakeDeliveryOutcome {
            task_id: o.task_id,
            delivered: o.delivered,
            attempt_at: o.attempt_at,
            remaining_budget_sec: o.remaining_budget_sec,
        })
        .collect();

    let decision = evaluate_wake_pass(
        &candidates,
        &outcomes,
        request.item_timeout_sec,
        request.cb_limit,
    )
    .map_err(map_wake_error)?;

    let transitions: Vec<Value> = decision
        .transitions
        .iter()
        .map(|t| match t {
            WakeCandidateTransition::Delivered {
                task_id,
                needs_wake,
                notified_at,
                last_wake_attempt_at,
            } => json!({
                "task_id": task_id,
                "delivered": true,
                "needs_wake": needs_wake,
                "notified_at": notified_at,
                "last_wake_attempt_at": last_wake_attempt_at,
                "preserves_notified_at": false,
            }),
            WakeCandidateTransition::Failed {
                task_id,
                needs_wake,
                last_wake_attempt_at,
                preserves_notified_at,
            } => json!({
                "task_id": task_id,
                "delivered": false,
                "needs_wake": needs_wake,
                "notified_at": null,
                "last_wake_attempt_at": last_wake_attempt_at,
                "preserves_notified_at": preserves_notified_at,
            }),
        })
        .collect();

    Ok(json!({
        "ok": true,
        "op": "wake_evaluate_pass",
        "transitions": transitions,
        "failed_task_ids": decision.failed_task_ids,
        "truncated": decision.truncated,
        "attempted_count": decision.attempted_count,
    }))
}

fn handle_wake_plan_delivery(input: &str) -> Result<Value, AdapterError> {
    let request: WakePlanDeliveryRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let issue_result = request.issue_result.map(|r| WakeIssueResult {
        timed_out: r.timed_out,
        exit_code: r.exit_code,
        stderr: r.stderr,
        remaining_after_issue: r.remaining_after_issue,
    });

    let plan = plan_wake_delivery(
        &request.candidate.check_name,
        &request.candidate.kind,
        &request.candidate.task_id,
        &request.candidate.skill,
        issue_result.as_ref(),
    )
    .map_err(map_wake_error)?;

    let post_issue = plan.post_issue.map(|p| {
        json!({
            "issue_status": p.issue_status.as_str(),
            "should_send": p.should_send,
            "send_periodic_args": p.send_periodic_args,
            "send_message": p.send_message,
            "error": p.error,
        })
    });

    Ok(json!({
        "ok": true,
        "op": "wake_plan_delivery",
        "body": plan.body,
        "issue_periodic_args": plan.issue_periodic_args,
        "issue_message": plan.issue_message,
        "post_issue": post_issue,
    }))
}

fn handle_wake_format_reasons(input: &str) -> Result<Value, AdapterError> {
    let request: WakeFormatReasonsRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let sanitized: Vec<String> = request
        .reasons
        .iter()
        .map(|r| sanitize_wake_failure_reason(r, request.limit))
        .collect();
    let formatted = if sanitized.is_empty() {
        String::new()
    } else {
        format!(" reasons=[{}]", sanitized.join("; "))
    };
    let default_formatted = format_wake_failure_reasons(&request.reasons);
    Ok(json!({
        "ok": true,
        "op": "wake_format_reasons",
        "sanitized": sanitized,
        "formatted": formatted,
        "default_limit_formatted": default_formatted,
    }))
}

fn handle_finalize_tick(input: &str) -> Result<Value, AdapterError> {
    let request: FinalizeTickRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let proposed_status = FinalizeTickStatus::parse(&request.proposed_status).ok_or_else(|| {
        AdapterError::new(
            "invalid_request",
            format!("invalid proposed_status {:?}", request.proposed_status),
        )
    })?;

    let decision = plan_finalize_tick(&FinalizeTickInput {
        tick_id: request.tick_id,
        proposed_status,
        proposed_exit_code: request.proposed_exit_code,
        started_at: request.started_at,
        finished_at: request.finished_at,
        checks_deferred: request.checks_deferred,
        wake_failed: request.wake_failed,
        unnotified_tasks: request.unnotified_tasks,
        elapsed_sec: request.elapsed_sec,
        error_msg: request.error_msg,
        db_error: request.db_error,
        end_wake_skipped: request.end_wake_skipped,
    })
    .map_err(map_finalize_error)?;

    let mut result_body = serde_json::Map::new();
    result_body.insert("tick_id".to_string(), json!(decision.result_body.tick_id));
    result_body.insert(
        "status".to_string(),
        json!(decision.result_body.status.as_str()),
    );
    result_body.insert(
        "started_at".to_string(),
        json!(decision.result_body.started_at),
    );
    result_body.insert(
        "finished_at".to_string(),
        json!(decision.result_body.finished_at),
    );
    result_body.insert(
        "wake_failed".to_string(),
        json!(decision.result_body.wake_failed),
    );
    result_body.insert(
        "unnotified_tasks".to_string(),
        json!(decision.result_body.unnotified_tasks),
    );
    result_body.insert(
        "checks_deferred".to_string(),
        json!(decision.result_body.checks_deferred),
    );
    if let Some(err) = &decision.result_body.error {
        result_body.insert("error".to_string(), json!(err));
    }

    let tick_update = decision.tick_update.map(|u| {
        json!({
            "tick_id": u.tick_id,
            "finished_at": u.finished_at,
            "status": u.status.as_str(),
            "wake_failed": u.wake_failed,
            "unnotified_tasks": u.unnotified_tasks,
            "checks_deferred": u.checks_deferred,
        })
    });

    Ok(json!({
        "ok": true,
        "op": "finalize_tick",
        "tick_update": tick_update,
        "result_body": Value::Object(result_body),
        "exit_code": decision.exit_code,
        "end_wake_truncated": decision.end_wake_truncated,
        "otel": {
            "status": decision.otel.status.as_str(),
            "duration_sec": decision.otel.duration_sec,
            "duration_buckets": OTEL_DURATION_BUCKETS,
        },
    }))
}

fn handle_select_prune_targets(input: &str) -> Result<Value, AdapterError> {
    let request: SelectPruneTargetsRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let runs: Vec<PruneRunRow> = request
        .runs
        .into_iter()
        .map(|r| PruneRunRow {
            id: r.id,
            tick_id: r.tick_id,
            started_at: r.started_at,
        })
        .collect();
    let ticks: Vec<PruneTickRow> = request
        .ticks
        .into_iter()
        .map(|t| PruneTickRow {
            id: t.id,
            started_at: t.started_at,
            has_runs: t.has_runs,
        })
        .collect();

    let selection = select_prune_targets(
        &request.cutoff_at,
        request.current_tick_id,
        request.batch_size,
        &runs,
        &ticks,
    )
    .map_err(map_finalize_error)?;

    Ok(json!({
        "ok": true,
        "op": "select_prune_targets",
        "run_ids": selection.run_ids,
        "tick_ids": selection.tick_ids,
    }))
}

fn handle_check_event_keys(input: &str) -> Result<Value, AdapterError> {
    let request: CheckEventKeysRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let task_rows: Option<Vec<EventKeyTaskRow>> = request.check_tasks.map(|rows| {
        rows.into_iter()
            .map(|r| EventKeyTaskRow {
                check_name: r.check_name,
                kind: r.kind,
                dedup_key: r.dedup_key,
            })
            .collect()
    });

    let res = aggregate_event_keys(&request.check_name, &request.keys, task_rows.as_deref())
        .map_err(map_finalize_error)?;

    Ok(json!({
        "ok": true,
        "op": "check_event_keys",
        "table_present": res.table_present,
        "keys": res.keys,
    }))
}

fn handle_check_list_data(input: &str) -> Result<Value, AdapterError> {
    let request: CheckListDataRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let check_rows: Option<Vec<CheckListRow>> = request.checks.map(|rows| {
        rows.into_iter()
            .map(|r| CheckListRow {
                name: r.name,
                enabled: r.enabled,
                interval: r.interval,
                command: r.command,
                skill: r.skill,
                timeout: r.timeout,
                fault_threshold: r.fault_threshold,
                fault_count: r.fault_count,
                toml_order: r.toml_order,
            })
            .collect()
    });
    let run_rows: Option<Vec<CheckRunSummaryRow>> = request.check_runs.map(|rows| {
        rows.into_iter()
            .map(|r| CheckRunSummaryRow {
                id: r.id,
                check_name: r.check_name,
                started_at: r.started_at,
                finished_at: r.finished_at,
                exit_code: r.exit_code,
                outcome: r.outcome,
            })
            .collect()
    });

    let data = aggregate_check_list(
        check_rows.as_deref(),
        run_rows.as_deref(),
        request.include_diagnostics,
    )
    .map_err(map_finalize_error)?;

    let checks_json: Vec<Value> = data
        .checks
        .into_iter()
        .map(|item| {
            let mut obj = serde_json::Map::new();
            obj.insert("name".to_string(), json!(item.name));
            obj.insert("enabled".to_string(), json!(item.enabled));
            obj.insert("interval".to_string(), json!(item.interval));
            obj.insert("command".to_string(), json!(item.command));
            obj.insert("skill".to_string(), json!(item.skill));
            obj.insert("timeout".to_string(), json!(item.timeout));
            obj.insert("fault_threshold".to_string(), json!(item.fault_threshold));
            let last_run_val = item.last_run.map(|lr| {
                json!({
                    "started_at": lr.started_at,
                    "finished_at": lr.finished_at,
                    "exit_code": lr.exit_code,
                    "outcome": lr.outcome,
                })
            });
            obj.insert("last_run".to_string(), json!(last_run_val));
            if let Some(fc) = item.fault_count {
                obj.insert("fault_count".to_string(), json!(fc));
            }
            Value::Object(obj)
        })
        .collect();

    Ok(json!({
        "ok": true,
        "op": "check_list_data",
        "table_present": data.table_present,
        "checks": checks_json,
    }))
}

fn handle_check_status_data(input: &str) -> Result<Value, AdapterError> {
    let request: CheckStatusDataRequest =
        serde_json::from_str(input).map_err(AdapterError::invalid_request)?;
    let tick_rows: Option<Vec<StatusTickRow>> = request.check_ticks.map(|rows| {
        rows.into_iter()
            .map(|r| StatusTickRow {
                id: r.id,
                started_at: r.started_at,
                finished_at: r.finished_at,
                status: r.status,
                wake_failed: r.wake_failed,
                unnotified_tasks: r.unnotified_tasks,
                checks_deferred: r.checks_deferred,
                wake_disabled: Some(r.wake_disabled),
            })
            .collect()
    });
    let run_rows: Option<Vec<StatusRunRow>> = request.check_runs.map(|rows| {
        rows.into_iter()
            .map(|r| StatusRunRow {
                started_at: r.started_at,
                events_deferred: r.events_deferred,
            })
            .collect()
    });
    let check_rows: Option<Vec<StatusCheckRow>> = request.checks.map(|rows| {
        rows.into_iter()
            .map(|r| StatusCheckRow {
                name: r.name,
                enabled: r.enabled,
                interval: r.interval,
                last_started: r.last_started,
                last_actual_started_at: r.last_actual_started_at,
                last_outcome: r.last_outcome,
            })
            .collect()
    });

    let summary_applied = request.tick_summary.is_some();
    let tick_summary = request.tick_summary.map(|s| StatusTickSummary {
        last_ok_tick_at: s.last_ok_tick_at,
        running_leftover_count: s.running_leftover_count,
        running_in_progress_count: s.running_in_progress_count,
        last_completed_wake_failed: s.last_completed_wake_failed,
        checks_deferred_24h: ChecksDeferredSummary {
            total: s.checks_deferred_24h.total,
            ticks: s.checks_deferred_24h.ticks,
        },
    });

    let status = aggregate_check_status_with_summary(
        &CheckStatusInput {
            now_ts: request.now_ts,
            limit: request.limit,
            check_ticks: tick_rows.as_deref(),
            unnotified_tasks: request.unnotified_tasks,
            check_runs: run_rows.as_deref(),
            checks: check_rows.as_deref(),
        },
        tick_summary.as_ref(),
    )
    .map_err(map_finalize_error)?;

    let recent_ticks_json: Vec<Value> = status
        .recent_ticks
        .into_iter()
        .map(|t| {
            json!({
                "id": t.id,
                "started_at": t.started_at,
                "finished_at": t.finished_at,
                "status": t.status,
                "wake_failed": t.wake_failed,
                "unnotified_tasks": t.unnotified_tasks,
                "checks_deferred": t.checks_deferred,
                "wake_disabled": t.wake_disabled,
            })
        })
        .collect();

    let mut resp = json!({
        "ok": true,
        "op": "check_status_data",
        "last_ok_tick_at": status.last_ok_tick_at,
        "recent_ticks": recent_ticks_json,
        "running_leftover_count": status.running_leftover_count,
        "running_in_progress_count": status.running_in_progress_count,
        "unnotified_tasks": status.unnotified_tasks,
        "last_completed_wake_failed": status.last_completed_wake_failed,
        "checks_deferred_24h": {
            "total": status.checks_deferred_24h.total,
            "ticks": status.checks_deferred_24h.ticks,
        },
        "events_deferred_24h": status.events_deferred_24h,
        "max_overdue_sec": status.max_overdue_sec,
        "max_overdue_check": status.max_overdue_check,
    });
    if summary_applied {
        resp.as_object_mut()
            .expect("check_status_data response must be an object")
            .insert("tick_summary_applied".to_string(), json!(true));
    }
    Ok(resp)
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

    let parsed_events: Option<Vec<CheckEvent>> = request.parsed_events.map(|items| {
        items
            .into_iter()
            .map(|ev| CheckEvent {
                dedup_key: ev.dedup_key,
                title: ev.title,
                body: ev.body,
            })
            .collect()
    });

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
        parsed_events: parsed_events.as_deref(),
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

#[derive(Debug)]
enum CliOutcome {
    Ok(Value),
    AdapterErr(AdapterError),
    StdinErr(String),
}

fn max_stdin_bytes_for_op(op: Option<&str>) -> usize {
    match op {
        Some("plan_mirror_sync") => MAX_PLAN_MIRROR_SYNC_STDIN_BYTES,
        Some(
            "check_status_data"
            | "select_prune_targets"
            | "check_list_data"
            | "check_event_keys"
            | "wake_prepare"
            | "wake_evaluate_pass"
            | "detect_stagnation",
        ) => MAX_SNAPSHOT_STDIN_BYTES,
        _ => MAX_STDIN_BYTES,
    }
}

fn max_stdin_bytes_for_header(header: Option<&RequestHeader>) -> usize {
    match header {
        Some(h) if h.op.is_none() && (h.schema.is_some() || h.run.is_some()) => {
            MAX_SNAPSHOT_STDIN_BYTES
        }
        Some(h) => max_stdin_bytes_for_op(h.op.as_deref()),
        None => MAX_STDIN_BYTES,
    }
}

fn execute_reader<R: Read>(reader: R) -> CliOutcome {
    let input = match read_bounded(reader, MAX_SNAPSHOT_STDIN_BYTES) {
        Ok(text) => text,
        Err(message) => return CliOutcome::StdinErr(message),
    };

    // First validate that stdin is syntactically valid JSON without
    // materializing a `serde_json::Value` tree (see `handle_json`).
    if let Err(error) = serde_json::from_str::<IgnoredAny>(&input) {
        return CliOutcome::StdinErr(format!("stdin is not a JSON value: {error}"));
    }

    // Parse `RequestHeader` once to enforce the op-specific cap (1 MiB general,
    // 8 MiB `plan_mirror_sync`, 64 MiB snapshot ops and `difftest_run`
    // requests carrying `open_tasks`) regardless of JSON key order, then pass
    // the parsed header straight to dispatch. Duplicate/invalid `op` or
    // non-object JSON without `schema`/`run` falls back to `MAX_STDIN_BYTES` (1 MiB).
    let header_res = serde_json::from_str::<RequestHeader>(&input);
    let limit = max_stdin_bytes_for_header(header_res.as_ref().ok());
    if input.len() > limit {
        return CliOutcome::StdinErr(format!("stdin exceeds {limit} byte limit"));
    }

    match handle_str_with_header(&input, header_res) {
        Ok(response) => CliOutcome::Ok(response),
        Err(error) => CliOutcome::AdapterErr(error),
    }
}

fn main() {
    match execute_reader(std::io::stdin().lock()) {
        CliOutcome::Ok(response) => {
            println!("{}", serde_json::to_string(&response).expect("JSON is serialisable"));
        }
        CliOutcome::AdapterErr(error) => {
            eprintln!("cue-core-adapter: {}", error.code);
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
        CliOutcome::StdinErr(message) => {
            eprintln!("cue-core-adapter: {message}");
            std::process::exit(2);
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

        // Pre-parsed events from C3 bypass JSON re-parse (e.g. 150-level nested ignored arrays)
        // and reject contradictory or malformed parsed_events fail-closed.
        let mut pre_parsed_case = base.clone();
        pre_parsed_case["run"]["stdout_excerpt"] = json!(format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}{}}}",
            "[".repeat(150),
            "]".repeat(150)
        ));
        pre_parsed_case["parsed_events"] = json!([
            {"dedup_key": "k-deep", "title": "t", "body": "b"}
        ]);
        let pre_resp = run_str(&pre_parsed_case.to_string()).unwrap();
        assert_eq!(pre_resp["outcome"], "fired");
        assert_eq!(pre_resp["tasks_created"][0]["dedup_key"], "k-deep");

        let mut bad_pre_dup = pre_parsed_case.clone();
        bad_pre_dup["parsed_events"] = json!([
            {"dedup_key": "k1", "title": "t1", "body": "b1"},
            {"dedup_key": "k1", "title": "t2", "body": "b2"}
        ]);
        assert_eq!(run_str(&bad_pre_dup.to_string()).unwrap_err().code, "invalid_request");

        let mut bad_pre_exit = pre_parsed_case.clone();
        bad_pre_exit["run"]["exit_code"] = json!(1);
        assert_eq!(run_str(&bad_pre_exit.to_string()).unwrap_err().code, "invalid_request");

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

    #[test]
    fn adapter_validate_config_handles_valid_invalid_and_fail_closed_inputs() {
        let valid_req = json!({
            "op": "validate_config",
            "config": {
                "checks": [
                    {
                        "name": "c1",
                        "interval": 300,
                        "command": ["scripts/ok.sh", "--flag"],
                        "timeout": 30,
                        "skill": "s1",
                        "env": {"FOO": "bar"}
                    }
                ],
                "task_stagnation": {
                    "enabled": true,
                    "threshold_seconds": 600
                }
            },
            "command_context": {
                "checkout_root": "/repo",
                "resolved_commands": {
                    "scripts/ok.sh": {
                        "real_path": "/repo/scripts/ok.sh",
                        "is_file": true
                    }
                }
            }
        });
        let resp = run_str(&valid_req.to_string()).unwrap();
        assert_eq!(resp["ok"], true);
        assert_eq!(resp["op"], "validate_config");
        assert_eq!(resp["valid"], true);
        assert_eq!(resp["checks"][0]["command"], "[\"scripts/ok.sh\", \"--flag\"]");
        assert_eq!(resp["checks"][0]["command_identity"], "[\"/repo/scripts/ok.sh\", \"--flag\"]");
        assert_eq!(resp["checks"][0]["fault_threshold"], 3);
        assert_eq!(resp["checks"][0]["enabled"], true);
        assert_eq!(
            resp["task_stagnation"],
            json!({
                "enabled": true,
                "threshold_seconds": 600,
                "active_threshold_seconds": 600,
                "renotify_seconds": 600
            })
        );

        // Policy rejection: valid adapter envelope, valid=false
        let mut policy_bad = valid_req.clone();
        policy_bad["config"]["checks"][0]["timeout"] = json!(181);
        let bad_resp = run_str(&policy_bad.to_string()).unwrap();
        assert_eq!(bad_resp["ok"], true);
        assert_eq!(bad_resp["valid"], false);
        assert_eq!(bad_resp["error"]["code"], "invalid_timeout");

        // Float 3.0 is rejected for integer fault_threshold (strict int vs float),
        // while 9223372036854775808 (1 << 63) is rejected and 9223372036854775807 is accepted.
        let float_ft = r#"{"op":"validate_config","config":{"checks":[{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":10.5,"skill":"s1","fault_threshold":3.0}]},"command_context":{"checkout_root":"/repo","resolved_commands":{"scripts/ok.sh":{"real_path":"/repo/scripts/ok.sh","is_file":true}}}}"#;
        let float_resp = run_str(float_ft).unwrap();
        assert_eq!(float_resp["valid"], false);
        assert_eq!(float_resp["error"]["code"], "invalid_fault_threshold");

        let overflow_ft = r#"{"op":"validate_config","config":{"checks":[{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":10.5,"skill":"s1","fault_threshold":9223372036854775808}]},"command_context":{"checkout_root":"/repo","resolved_commands":{"scripts/ok.sh":{"real_path":"/repo/scripts/ok.sh","is_file":true}}}}"#;
        let overflow_resp = run_str(overflow_ft).unwrap();
        assert_eq!(overflow_resp["valid"], false);
        assert_eq!(overflow_resp["error"]["code"], "invalid_fault_threshold");

        let max_ft = r#"{"op":"validate_config","config":{"checks":[{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":10.5,"skill":"s1","fault_threshold":9223372036854775807}]},"command_context":{"checkout_root":"/repo","resolved_commands":{"scripts/ok.sh":{"real_path":"/repo/scripts/ok.sh","is_file":true}}}}"#;
        let max_resp = run_str(max_ft).unwrap();
        assert_eq!(max_resp["valid"], true);
        assert_eq!(max_resp["checks"][0]["fault_threshold"], 9223372036854775807_i64);
        assert_eq!(max_resp["checks"][0]["timeout"], 10.5);

        // $serde_json::private::Number inside config is parsed as a normal JSON object (dict),
        // so numeric fields reject it as a policy error (valid=false), matching Python.
        let priv_num = r#"{"op":"validate_config","config":{"checks":[{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":{"$serde_json::private::Number":"10"},"skill":"s1"}]},"command_context":{"checkout_root":"/repo","resolved_commands":{"scripts/ok.sh":{"real_path":"/repo/scripts/ok.sh","is_file":true}}}}"#;
        let priv_resp = run_str(priv_num).unwrap();
        assert_eq!(priv_resp["ok"], true);
        assert_eq!(priv_resp["valid"], false);
        assert_eq!(priv_resp["error"]["code"], "invalid_timeout");

        // Duplicate keys in config object or resolved_commands are rejected as invalid_request.
        let dup_key = r#"{"op":"validate_config","config":{"checks":[],"checks":[]},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
        assert_eq!(run_str(dup_key).unwrap_err().code, "invalid_request");

        let dup_resolved = r#"{"op":"validate_config","config":{"checks":[]},"command_context":{"checkout_root":"/repo","resolved_commands":{"a":{"real_path":"/repo/a","is_file":true},"a":{"real_path":"/repo/a","is_file":true}}}}"#;
        assert_eq!(run_str(dup_resolved).unwrap_err().code, "invalid_request");

        // Non-finite 1e400 inside config returns valid=false (`non_finite_number`),
        // while missing command_context stays invalid_request.
        let inf_timeout = r#"{"op":"validate_config","config":{"checks":[{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":1e400,"skill":"s1"}]},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
        let inf_resp = run_str(inf_timeout).unwrap();
        assert_eq!(inf_resp["ok"], true);
        assert_eq!(inf_resp["op"], "validate_config");
        assert_eq!(inf_resp["valid"], false);
        assert_eq!(inf_resp["error"]["code"], "non_finite_number");

        let missing_ctx = r#"{"op":"validate_config","config":{"checks":[]}}"#;
        assert_eq!(run_str(missing_ctx).unwrap_err().code, "invalid_request");

        // Invalid task_stagnation returns valid=false policy rejection.
        let bad_stag = r#"{"op":"validate_config","config":{"checks":[],"task_stagnation":{"enabled":true,"threshold_seconds":3.0}},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
        let bad_stag_resp = run_str(bad_stag).unwrap();
        assert_eq!(bad_stag_resp["ok"], true);
        assert_eq!(bad_stag_resp["valid"], false);
        assert_eq!(bad_stag_resp["error"]["code"], "invalid_task_stagnation_threshold");

        // core_engine acceptance (absent, empty, partial with c1=rust) and rejection.
        assert_eq!(
            resp["core_engine"],
            json!({"c1": "python", "c2": "python", "c3": "python", "c4_c8": "python", "c10": "python", "c11": "python", "c12": "python"})
        );
        let ce_req = r#"{"op":"validate_config","config":{"checks":[],"core_engine":{"c1":"rust","c11":"rust"}},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
        let ce_resp = run_str(ce_req).unwrap();
        assert_eq!(ce_resp["ok"], true);
        assert_eq!(ce_resp["valid"], true);
        assert_eq!(
            ce_resp["core_engine"],
            json!({"c1": "rust", "c2": "python", "c3": "python", "c4_c8": "python", "c10": "python", "c11": "rust", "c12": "python"})
        );

        let ce_bad_key = r#"{"op":"validate_config","config":{"checks":[],"core_engine":{"c9":"rust"}},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
        let ce_bad_key_resp = run_str(ce_bad_key).unwrap();
        assert_eq!(ce_bad_key_resp["ok"], true);
        assert_eq!(ce_bad_key_resp["valid"], false);
        assert_eq!(ce_bad_key_resp["error"]["code"], "unknown_core_engine_key");

        let ce_shadow = r#"{"op":"validate_config","config":{"checks":[],"core_engine":{"c2":"shadow"}},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
        let ce_shadow_resp = run_str(ce_shadow).unwrap();
        assert_eq!(ce_shadow_resp["ok"], true);
        assert_eq!(ce_shadow_resp["valid"], false);
        assert_eq!(ce_shadow_resp["error"]["code"], "invalid_core_engine_value");

        let ce_non_str = r#"{"op":"validate_config","config":{"checks":[],"core_engine":{"c2":true}},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
        let ce_non_str_resp = run_str(ce_non_str).unwrap();
        assert_eq!(ce_non_str_resp["ok"], true);
        assert_eq!(ce_non_str_resp["valid"], false);
        assert_eq!(ce_non_str_resp["error"]["code"], "invalid_core_engine_value");
    }

    #[test]
    fn adapter_plan_mirror_sync_round_trips_and_is_idempotent() {
        // Step 1: validate_config -> checks
        let validated = run_str(
            &json!({
                "op": "validate_config",
                "config": {
                    "checks": [
                        {
                            "name": "keep",
                            "interval": 60,
                            "command": "scripts/fail.sh",
                            "timeout": 10,
                            "skill": "s",
                            "fault_threshold": 5
                        },
                        {
                            "name": "drop",
                            "interval": 60,
                            "command": "scripts/fail.sh",
                            "timeout": 10,
                            "skill": "s",
                            "fault_threshold": 5
                        }
                    ]
                },
                "command_context": {
                    "checkout_root": "/repo",
                    "resolved_commands": {
                        "scripts/fail.sh": {
                            "real_path": "/repo/scripts/fail.sh",
                            "is_file": true
                        }
                    }
                }
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(validated["valid"], true);

        // Step 2: plan_mirror_sync from empty existing -> 2 inserts
        let insert_plan = run_str(
            &json!({
                "op": "plan_mirror_sync",
                "existing": [],
                "checks": validated["checks"]
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(insert_plan["count"], 2);
        assert_eq!(insert_plan["ops"][0]["action"], "insert");
        assert_eq!(insert_plan["ops"][1]["action"], "insert");

        // Step 3: SQLite integer 0/1 for existing.enabled is accepted; identical state -> empty ops
        let existing_same = json!([
            {
                "name": "keep",
                "interval": 60.0,
                "command": "[\"scripts/fail.sh\"]",
                "timeout": 10.0,
                "skill": "s",
                "env": "{}",
                "fault_threshold": 5,
                "enabled": 1,
                "toml_order": 0,
                "fault_count": 1,
                "prev_command": "[\"/repo/scripts/fail.sh\"]"
            },
            {
                "name": "drop",
                "interval": 60.0,
                "command": "[\"scripts/fail.sh\"]",
                "timeout": 10.0,
                "skill": "s",
                "env": "{}",
                "fault_threshold": 5,
                "enabled": 1,
                "toml_order": 1,
                "fault_count": 1,
                "prev_command": "[\"/repo/scripts/fail.sh\"]"
            }
        ]);
        let noop_plan = run_str(
            &json!({
                "op": "plan_mirror_sync",
                "existing": existing_same,
                "checks": validated["checks"]
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(noop_plan["count"], 0);
        assert_eq!(noop_plan["ops"], json!([]));

        // Step 4: update + disable operations via adapter
        let mut updated_keep = validated["checks"][0].clone();
        updated_keep["timeout"] = json!(20);
        updated_keep["env"] = json!({"FOO": "bar"});
        let update_disable_plan = run_str(
            &json!({
                "op": "plan_mirror_sync",
                "existing": existing_same,
                "checks": [updated_keep]
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(update_disable_plan["count"], 2);
        assert_eq!(update_disable_plan["ops"][0]["action"], "update");
        assert_eq!(update_disable_plan["ops"][0]["name"], "keep");
        assert_eq!(update_disable_plan["ops"][0]["fault_count"], 1);
        assert_eq!(update_disable_plan["ops"][0]["timeout"], 20.0);
        assert_eq!(update_disable_plan["ops"][0]["env"], r#"{"FOO": "bar"}"#);
        assert_eq!(update_disable_plan["ops"][1]["action"], "disable");
        assert_eq!(update_disable_plan["ops"][1]["name"], "drop");
        assert_eq!(update_disable_plan["ops"][1]["enabled"], false);
        assert_eq!(update_disable_plan["ops"][1]["fault_count"], 0);

        // Step 5: invalid existing.enabled integer (2) and negative toml_order fail closed
        let mut bad_enabled = existing_same.clone();
        bad_enabled[0]["enabled"] = json!(2);
        assert_eq!(
            run_str(
                &json!({
                    "op": "plan_mirror_sync",
                    "existing": bad_enabled,
                    "checks": []
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_request"
        );

        let mut neg_order = validated["checks"][0].clone();
        neg_order["toml_order"] = json!(-1);
        assert_eq!(
            run_str(
                &json!({
                    "op": "plan_mirror_sync",
                    "existing": [],
                    "checks": [neg_order]
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_configured_check"
        );
    }

    #[test]
    fn adapter_validate_config_f1_private_number_object_and_rfc8259_number_grammar() {
        let ctx_json = r#"{"checkout_root":"/repo","resolved_commands":{"scripts/ok.sh":{"real_path":"/repo/scripts/ok.sh","is_file":true}}}"#;

        // 1. Object form with `$serde_json::private::Number` (literal and \u0024-escaped)
        //    is rejected as a dict policy error (`valid: false`), never coerced to Float.
        for key in [r#"$serde_json::private::Number"#, r#"\u0024serde_json::private::Number"#] {
            for val in ["10.5", "10", "+10.5", ".5", "10.", "1e2", "18446744073709551616"] {
                let req = format!(
                    r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":{{"{key}":"{val}"}},"skill":"s1"}}]}},"command_context":{ctx_json}}}"#
                );
                let resp = run_str(&req).unwrap();
                assert_eq!(resp["valid"], false, "timeout object {{{key:?}: {val:?}}} must be rejected");
                assert_eq!(resp["error"]["code"], "invalid_timeout");

                let req_int = format!(
                    r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":{{"{key}":"{val}"}},"command":"scripts/ok.sh","timeout":10,"skill":"s1"}}]}},"command_context":{ctx_json}}}"#
                );
                let resp_int = run_str(&req_int).unwrap();
                assert_eq!(resp_int["valid"], false, "interval object {{{key:?}: {val:?}}} must be rejected");
                assert_eq!(resp_int["error"]["code"], "invalid_interval");
            }
        }

        // 2. Non-RFC-8259 number strings are rejected by strict number parser and JSON parser.
        for bad_num in ["+10.5", ".5", "10.", "01", "-01", "-", "1e", "1e+"] {
            assert!(
                parse_config_number(bad_num).is_err(),
                "expected parse_config_number({bad_num:?}) to fail"
            );
            let raw_req = format!(
                r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":{bad_num},"skill":"s1"}}]}},"command_context":{ctx_json}}}"#
            );
            assert!(
                handle_json(&raw_req).is_err(),
                "expected invalid JSON syntax error for timeout={bad_num}"
            );
        }

        // 3. RFC 8259 exponent number `1e2` is Float(100.0): valid for timeout, rejected for integer fault_threshold.
        assert_eq!(parse_config_number("1e2").unwrap(), ConfigValue::Float(100.0));
        let exp_timeout = format!(
            r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":1e2,"skill":"s1"}}]}},"command_context":{ctx_json}}}"#
        );
        let exp_timeout_resp = run_str(&exp_timeout).unwrap();
        assert_eq!(exp_timeout_resp["valid"], true);
        assert_eq!(exp_timeout_resp["checks"][0]["timeout"], 100.0);

        let exp_ft = format!(
            r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":10,"skill":"s1","fault_threshold":1e2}}]}},"command_context":{ctx_json}}}"#
        );
        let exp_ft_resp = run_str(&exp_ft).unwrap();
        assert_eq!(exp_ft_resp["valid"], false);
        assert_eq!(exp_ft_resp["error"]["code"], "invalid_fault_threshold");

        // 4. u64 boundaries and > u64::MAX integer tokens.
        assert_eq!(
            parse_config_number("18446744073709551615").unwrap(),
            ConfigValue::Uint(u64::MAX)
        );
        assert!(matches!(
            parse_config_number("18446744073709551616").unwrap(),
            ConfigValue::Float(_)
        ));
        assert!(parse_config_number("1e400").is_err());

        let huge_ft = format!(
            r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":10,"skill":"s1","fault_threshold":18446744073709551616}}]}},"command_context":{ctx_json}}}"#
        );
        let huge_ft_resp = run_str(&huge_ft).unwrap();
        assert_eq!(huge_ft_resp["valid"], false);
        assert_eq!(huge_ft_resp["error"]["code"], "invalid_fault_threshold");

        // 5. `-0` is classified as Int(0) and handed to policy validation (`valid: false`, not `invalid_request`).
        assert_eq!(parse_config_number("-0").unwrap(), ConfigValue::Int(0));
        let neg_zero_timeout = format!(
            r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":-0,"skill":"s1"}}]}},"command_context":{ctx_json}}}"#
        );
        let neg_zero_to_resp = run_str(&neg_zero_timeout).unwrap();
        assert_eq!(neg_zero_to_resp["valid"], false);
        assert_eq!(neg_zero_to_resp["error"]["code"], "invalid_timeout");

        let neg_zero_ft = format!(
            r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":10,"skill":"s1","fault_threshold":-0}}]}},"command_context":{ctx_json}}}"#
        );
        let neg_zero_ft_resp = run_str(&neg_zero_ft).unwrap();
        assert_eq!(neg_zero_ft_resp["valid"], false);
        assert_eq!(neg_zero_ft_resp["error"]["code"], "invalid_fault_threshold");

        // 6. Legitimate `env` key `"$serde_json::private::Number"` is accepted like Python.
        let env_priv_key = format!(
            r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":60,"command":"scripts/ok.sh","timeout":10,"skill":"s1","env":{{"$serde_json::private::Number":"10.5"}}}}]}},"command_context":{ctx_json}}}"#
        );
        let env_resp = run_str(&env_priv_key).unwrap();
        assert_eq!(env_resp["valid"], true);
        assert_eq!(
            env_resp["checks"][0]["env"]["$serde_json::private::Number"],
            "10.5"
        );
    }

    #[test]
    fn adapter_validate_config_classifies_config_parse_failures_without_affecting_other_ops() {
        let ctx_json = r#"{"checkout_root":"/repo","resolved_commands":{"scripts/ok.sh":{"real_path":"/repo/scripts/ok.sh","is_file":true}}}"#;

        // 1. Huge non-finite integer literals (10**400, -10**400) inside config return valid=false.
        let huge_pos = format!("1{}", "0".repeat(400));
        let huge_neg = format!("-1{}", "0".repeat(400));
        for huge in [&huge_pos, &huge_neg] {
            let req = format!(
                r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":{huge},"command":"scripts/ok.sh","timeout":10,"skill":"s1"}}]}},"command_context":{ctx_json}}}"#
            );
            match execute_reader(req.as_bytes()) {
                CliOutcome::Ok(resp) => {
                    assert_eq!(resp["ok"], true);
                    assert_eq!(resp["op"], "validate_config");
                    assert_eq!(resp["valid"], false);
                    assert_eq!(resp["error"]["code"], "non_finite_number");
                }
                other => panic!("expected Ok(valid=false) for interval={huge}, got {other:?}"),
            }
        }

        // 2. Large finite integers (10**18, 10**30) remain valid=true.
        for (finite_int, expected_f64) in [
            ("1000000000000000000", 1e18_f64),
            ("1000000000000000000000000000000", 1e30_f64),
        ] {
            let req = format!(
                r#"{{"op":"validate_config","config":{{"checks":[{{"name":"c1","interval":{finite_int},"command":"scripts/ok.sh","timeout":10,"skill":"s1"}}]}},"command_context":{ctx_json}}}"#
            );
            let resp = run_str(&req).unwrap();
            assert_eq!(resp["ok"], true);
            assert_eq!(resp["valid"], true);
            assert_eq!(resp["checks"][0]["interval"], expected_f64);
        }

        // 3. Deeply nested unknown keys (200 levels) and exact MAX_CONFIG_JSON_DEPTH (128) boundary.
        let make_nested_req = |depth: usize| -> String {
            let mut inner = String::from(r#""leaf""#);
            for _ in 0..depth {
                inner = format!(r#"{{"k":{inner}}}"#);
            }
            format!(
                r#"{{"op":"validate_config","config":{{"checks":[],"extra":{inner}}},"command_context":{ctx_json}}}"#
            )
        };

        // Total depth 128 (root config=1 + 127 nested objects) passes parser and hits policy unknown_top_level_key.
        match execute_reader(make_nested_req(MAX_CONFIG_JSON_DEPTH - 1).as_bytes()) {
            CliOutcome::Ok(resp) => {
                assert_eq!(resp["ok"], true);
                assert_eq!(resp["op"], "validate_config");
                assert_eq!(resp["valid"], false);
                assert_eq!(resp["error"]["code"], "unknown_top_level_key");
            }
            other => panic!("expected Ok(unknown_top_level_key) at boundary, got {other:?}"),
        }

        // Total depth 129 (root config=1 + 128 nested objects) and 200 levels hit recursion_limit_exceeded.
        for depth in [MAX_CONFIG_JSON_DEPTH, 200] {
            match execute_reader(make_nested_req(depth).as_bytes()) {
                CliOutcome::Ok(resp) => {
                    assert_eq!(resp["ok"], true);
                    assert_eq!(resp["op"], "validate_config");
                    assert_eq!(resp["valid"], false);
                    assert_eq!(resp["error"]["code"], "recursion_limit_exceeded");
                }
                other => panic!("expected Ok(recursion_limit_exceeded) at depth {depth}, got {other:?}"),
            }
        }

        // 4. Other ops still fail with invalid_request (AdapterErr) for non-finite numbers and deep nesting.
        let other_bad_cases = [
            format!(r#"{{"op":"due_info","tick_started_ts":{huge_pos},"row":{{"interval":300}}}}"#),
            format!(r#"{{"op":"select_due","tick_started_ts":1000.0,"checks":[{{"name":"a","interval":{huge_pos}}}]}}"#),
            format!(r#"{{"op":"plan_mirror_sync","existing":[],"checks":[{{"name":"c1","interval":{huge_pos},"command":"[\"scripts/ok.sh\"]","command_identity":"[\"/repo/scripts/ok.sh\"]","argv":["/repo/scripts/ok.sh"],"timeout":10,"skill":"s1","env":{{}},"fault_threshold":3,"enabled":true,"toml_order":0}}]}}"#),
            format!(r#"{{"op":"detect_stagnation","config":{{"enabled":true,"threshold_seconds":7200}},"now_ts":{huge_pos},"candidates":[],"open_notice":null,"last_done_at":null}}"#),
            format!(r#"{{"op":"wake_evaluate_pass","candidates":[],"outcomes":[],"item_timeout_sec":{huge_pos},"cb_limit":2}}"#),
        ];
        for raw in other_bad_cases {
            match execute_reader(raw.as_bytes()) {
                CliOutcome::AdapterErr(err) => assert_eq!(err.code, "invalid_request", "raw={raw}"),
                other => panic!("expected AdapterErr(invalid_request) for {raw}, got {other:?}"),
            }
        }
    }

    #[test]
    fn adapter_rejects_unknown_fields_on_strict_inputs_and_missing_argv() {
        // F4: CommandContextInput rejects unknown fields.
        let unknown_ctx = r#"{"op":"validate_config","config":{"checks":[]},"command_context":{"checkout_root":"/repo","resolved_commands":{},"extra":1}}"#;
        assert_eq!(run_str(unknown_ctx).unwrap_err().code, "invalid_request");

        // F4: ResolvedCommandTargetInput rejects unknown fields.
        let unknown_target = r#"{"op":"validate_config","config":{"checks":[]},"command_context":{"checkout_root":"/repo","resolved_commands":{"a":{"real_path":"/repo/a","is_file":true,"extra":1}}}}"#;
        assert_eq!(run_str(unknown_target).unwrap_err().code, "invalid_request");

        // F4: ValidatedCheckInput rejects unknown fields.
        let base_check = json!({
            "name": "c1",
            "interval": 60.0,
            "command": "[\"scripts/ok.sh\"]",
            "command_identity": "[\"/repo/scripts/ok.sh\"]",
            "argv": ["/repo/scripts/ok.sh"],
            "timeout": 10.0,
            "skill": "s1",
            "env": {},
            "fault_threshold": 3,
            "enabled": true,
            "toml_order": 0
        });
        let mut unknown_vc = base_check.clone();
        unknown_vc["extra"] = json!(1);
        assert_eq!(
            run_str(
                &json!({
                    "op": "plan_mirror_sync",
                    "existing": [],
                    "checks": [unknown_vc]
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_request"
        );

        // F6: ValidatedCheckInput.argv is required (missing -> invalid_request).
        let mut missing_argv = base_check;
        missing_argv.as_object_mut().unwrap().remove("argv");
        assert_eq!(
            run_str(
                &json!({
                    "op": "plan_mirror_sync",
                    "existing": [],
                    "checks": [missing_argv]
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_request"
        );

        // F4: Top-level envelopes and ExistingCheckRowInput (SELECT * history columns) still ignore unknown fields.
        let envelope_and_existing = json!({
            "op": "plan_mirror_sync",
            "extra_top_level": true,
            "existing": [
                {
                    "name": "c1",
                    "interval": 60.0,
                    "command": "[\"scripts/ok.sh\"]",
                    "timeout": 10.0,
                    "skill": "s1",
                    "env": "{}",
                    "fault_threshold": 3,
                    "enabled": 1,
                    "toml_order": 0,
                    "fault_count": 0,
                    "prev_command": "[\"/repo/scripts/ok.sh\"]",
                    "last_started": null,
                    "last_actual_started_at": null,
                    "last_outcome": null,
                    "updated_at": "2023-11-14T22:13:20.000000+00:00"
                }
            ],
            "checks": []
        });
        let resp = run_str(&envelope_and_existing.to_string()).unwrap();
        assert_eq!(resp["ok"], true);
        assert_eq!(resp["count"], 1);
        assert_eq!(resp["ops"][0]["action"], "disable");

        let validate_top_extra = r#"{"op":"validate_config","extra_top_level":1,"config":{"checks":[]},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
        assert_eq!(run_str(validate_top_extra).unwrap()["valid"], true);
    }

    #[test]
    fn adapter_plan_mirror_sync_stdin_limit_round_trip_and_other_ops_stay_at_1mib() {
        // Build a valid `validate_config` payload < 1 MiB whose `checks` output
        // expands past 1 MiB due to triplicating args in `command` /
        // `command_identity` / `argv`.
        let arg_pad = "a".repeat(4_000);
        let check_defs: Vec<Value> = (0..150)
            .map(|i| {
                json!({
                    "name": format!("chk_{i:03}"),
                    "interval": 60,
                    "command": ["scripts/ok.sh", arg_pad],
                    "timeout": 10,
                    "skill": "s1"
                })
            })
            .collect();
        let validate_req = json!({
            "op": "validate_config",
            "config": {"checks": check_defs},
            "command_context": {
                "checkout_root": "/repo",
                "resolved_commands": {
                    "scripts/ok.sh": {
                        "real_path": "/repo/scripts/ok.sh",
                        "is_file": true
                    }
                }
            }
        })
        .to_string();
        assert!(
            validate_req.len() < MAX_STDIN_BYTES,
            "validate_config input ({}) must fit under 1 MiB",
            validate_req.len()
        );

        let validated = match execute_reader(validate_req.as_bytes()) {
            CliOutcome::Ok(resp) => resp,
            other => panic!("expected Ok for validate_config, got {other:?}"),
        };
        assert_eq!(validated["valid"], true);

        // Handoff to `plan_mirror_sync` exceeds 1 MiB but fits under 8 MiB.
        let plan_req = json!({
            "op": "plan_mirror_sync",
            "existing": [],
            "checks": validated["checks"],
        })
        .to_string();
        assert!(
            plan_req.len() > MAX_STDIN_BYTES && plan_req.len() < MAX_PLAN_MIRROR_SYNC_STDIN_BYTES,
            "plan_mirror_sync payload ({}) must sit between 1 MiB and 8 MiB",
            plan_req.len()
        );

        let plan_resp = match execute_reader(plan_req.as_bytes()) {
            CliOutcome::Ok(resp) => resp,
            other => panic!("expected Ok for >1 MiB plan_mirror_sync, got {other:?}"),
        };
        assert_eq!(plan_resp["ok"], true);
        assert_eq!(plan_resp["count"], 150);
        assert_eq!(plan_resp["ops"][0]["action"], "insert");

        // Same >1 MiB payload when `"op"` appears after `"checks"` (e.g. sort_keys=True).
        let checks_json = serde_json::to_string(&validated["checks"]).unwrap();
        let op_last_req = format!(
            r#"{{"checks":{checks_json},"existing":[],"op":"plan_mirror_sync"}}"#
        );
        assert!(op_last_req.len() > MAX_STDIN_BYTES);
        match execute_reader(op_last_req.as_bytes()) {
            CliOutcome::Ok(resp) => assert_eq!(resp["count"], 150),
            other => panic!("expected Ok for op-last >1 MiB plan_mirror_sync, got {other:?}"),
        }

        // Exact `MAX_PLAN_MIRROR_SYNC_STDIN_BYTES` boundary is accepted for `plan_mirror_sync`.
        let small_plan = r#"{"op":"plan_mirror_sync","existing":[],"checks":[]}"#;
        let mut exact_plan = small_plan.to_string();
        exact_plan.push_str(&" ".repeat(MAX_PLAN_MIRROR_SYNC_STDIN_BYTES - small_plan.len()));
        assert_eq!(exact_plan.len(), MAX_PLAN_MIRROR_SYNC_STDIN_BYTES);
        match execute_reader(exact_plan.as_bytes()) {
            CliOutcome::Ok(resp) => assert_eq!(resp["count"], 0),
            other => panic!("expected Ok at exact 8 MiB boundary, got {other:?}"),
        }

        // Exceeding `MAX_PLAN_MIRROR_SYNC_STDIN_BYTES` is rejected as StdinErr.
        exact_plan.push(' ');
        assert_eq!(exact_plan.len(), MAX_PLAN_MIRROR_SYNC_STDIN_BYTES + 1);
        match execute_reader(exact_plan.as_bytes()) {
            CliOutcome::StdinErr(msg) => assert!(msg.contains("exceeds"), "got {msg}"),
            other => panic!("expected StdinErr above 8 MiB, got {other:?}"),
        }

        // Other ops (`validate_config`, `due_info`) and duplicate `"op"` stay capped at 1 MiB.
        for base in [
            r#"{"op":"validate_config","config":{"checks":[]},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#,
            r#"{"op":"due_info","tick_started_ts":1000.0,"row":{"interval":60}}"#,
            r#"{"op":"plan_mirror_sync","op":"due_info","existing":[],"checks":[]}"#,
        ] {
            let mut over_1mib = base.to_string();
            over_1mib.push_str(&" ".repeat(MAX_STDIN_BYTES + 1 - base.len()));
            assert_eq!(over_1mib.len(), MAX_STDIN_BYTES + 1);
            match execute_reader(over_1mib.as_bytes()) {
                CliOutcome::StdinErr(msg) => assert!(
                    msg.contains(&MAX_STDIN_BYTES.to_string()),
                    "expected 1 MiB limit error for {base}, got {msg}"
                ),
                other => panic!("expected StdinErr >1 MiB for {base}, got {other:?}"),
            }
        }

        // Exact 1 MiB boundary remains accepted for non-`plan_mirror_sync` ops.
        let small_due = r#"{"op":"due_info","tick_started_ts":1000.0,"row":{"interval":60}}"#;
        let mut exact_1mib = small_due.to_string();
        exact_1mib.push_str(&" ".repeat(MAX_STDIN_BYTES - small_due.len()));
        match execute_reader(exact_1mib.as_bytes()) {
            CliOutcome::Ok(resp) => assert_eq!(resp["is_due"], true),
            other => panic!("expected Ok at exact 1 MiB boundary, got {other:?}"),
        }
    }

    #[test]
    fn adapter_detect_stagnation_covers_all_actions_and_fail_closed_inputs() {
        let base_req = json!({
            "op": "detect_stagnation",
            "config": {"enabled": true, "threshold_seconds": 7200},
            "now_ts": 1700000000.0,
            "candidates": [
                {
                    "task_id": "old-event",
                    "check_name": "c1",
                    "kind": "event",
                    "lane": "todo",
                    "created_at": "2023-11-14T20:13:19.000000+00:00"
                }
            ],
            "open_notice": null,
            "last_done_at": null
        });

        // 1. created
        let created = run_str(&base_req.to_string()).unwrap();
        assert_eq!(created["ok"], true);
        assert_eq!(created["op"], "detect_stagnation");
        assert_eq!(created["action"], "created");
        assert_eq!(created["oldest_task_id"], "old-event");
        assert_eq!(created["task"]["check_name"], "task-stagnation");
        assert_eq!(created["task"]["kind"], "stagnation");
        assert_eq!(created["task"]["dedup_key"], "");
        assert_eq!(created["task"]["lane"], "todo");
        assert_eq!(created["task"]["task_kind"], "monitor");
        assert_eq!(created["task"]["skill"], "");
        assert_eq!(created["task"]["needs_wake"], 1);
        assert_eq!(
            created["task"]["remaining"],
            "oldest=old-event age=7201s stagnated=1 open=1"
        );

        // 2. updated (changed and unchanged)
        let mut updated_req = base_req.clone();
        updated_req["now_ts"] = json!(1700000001.0);
        updated_req["open_notice"] = json!({
            "task_id": "notice-1",
            "request": created["task"]["request"],
            "updated_at": "2023-11-14T22:13:20.000000+00:00"
        });
        let updated = run_str(&updated_req.to_string()).unwrap();
        assert_eq!(updated["action"], "updated");
        assert_eq!(updated["task_id"], "notice-1");
        assert_eq!(updated["request_changed"], true);
        assert!(updated.get("remaining").is_none());

        let mut unchanged_req = updated_req.clone();
        unchanged_req["now_ts"] = json!(1700000001.5);
        unchanged_req["open_notice"]["request"] = updated["request"].clone();
        let unchanged = run_str(&unchanged_req.to_string()).unwrap();
        assert_eq!(unchanged["action"], "updated");
        assert_eq!(unchanged["request_changed"], false);
        assert!(unchanged.get("remaining").is_none());

        // Optional open_notice.kind / lane accept matching open stagnation values,
        // and explicit JSON `null` is treated identically to omitting them.
        let mut explicit_open_notice_meta = updated_req.clone();
        explicit_open_notice_meta["open_notice"]["kind"] = json!("stagnation");
        explicit_open_notice_meta["open_notice"]["lane"] = json!("doing");
        assert_eq!(
            run_str(&explicit_open_notice_meta.to_string()).unwrap()["action"],
            "updated"
        );

        let mut null_open_notice_meta = updated_req.clone();
        null_open_notice_meta["open_notice"]["kind"] = Value::Null;
        null_open_notice_meta["open_notice"]["lane"] = Value::Null;
        assert_eq!(
            run_str(&null_open_notice_meta.to_string()).unwrap(),
            updated
        );

        // Matching open_notice.lane and candidate row lane is accepted.
        let mut matching_lane_req = updated_req.clone();
        matching_lane_req["open_notice"]["lane"] = json!("doing");
        matching_lane_req["candidates"] = json!([
            base_req["candidates"][0],
            {
                "task_id": "notice-1",
                "kind": "stagnation",
                "lane": "doing",
                "created_at": "2023-11-14T22:00:00.000000+00:00"
            }
        ]);
        assert_eq!(
            run_str(&matching_lane_req.to_string()).unwrap()["action"],
            "updated"
        );

        // 3. suppressed (matching previous notified ID) & new ID bypass & unparseable last_done_at fallback
        let mut suppressed_req = base_req.clone();
        suppressed_req["last_done_at"] = json!("2023-11-14T22:00:00.000000+00:00");
        suppressed_req["last_done_request"] = created["task"]["request"].clone();
        let suppressed = run_str(&suppressed_req.to_string()).unwrap();
        assert_eq!(suppressed["action"], "suppressed");
        assert_eq!(suppressed["reason"], "renotify_interval");
        assert_eq!(
            suppressed["last_done_at"],
            "2023-11-14T22:00:00.000000+00:00"
        );

        let mut new_id_req = suppressed_req.clone();
        new_id_req["last_done_request"] = json!("oldest_task_id=other-task\n");
        let new_id_resp = run_str(&new_id_req.to_string()).unwrap();
        assert_eq!(new_id_resp["action"], "created");

        let mut bad_done_req = suppressed_req.clone();
        bad_done_req["last_done_at"] = json!("not-a-timestamp");
        let bad_done = run_str(&bad_done_req.to_string()).unwrap();
        assert_eq!(bad_done["action"], "created");

        // 4. none (within_threshold / no_candidates / invalid_created_at) and disabled
        let mut within_req = base_req.clone();
        within_req["now_ts"] = json!(1699999999.0);
        let within = run_str(&within_req.to_string()).unwrap();
        assert_eq!(within["action"], "none");
        assert_eq!(within["reason"], "within_threshold");
        assert_eq!(within["oldest_task_id"], "old-event");

        let mut empty_req = base_req.clone();
        empty_req["candidates"] = json!([]);
        let empty = run_str(&empty_req.to_string()).unwrap();
        assert_eq!(empty["action"], "none");
        assert_eq!(empty["reason"], "no_candidates");
        assert!(empty.get("oldest_task_id").is_none());

        let mut invalid_ts_req = base_req.clone();
        invalid_ts_req["candidates"][0]["created_at"] = json!("bad");
        let invalid_ts = run_str(&invalid_ts_req.to_string()).unwrap();
        assert_eq!(invalid_ts["action"], "none");
        assert_eq!(invalid_ts["reason"], "invalid_created_at");

        // Multi-candidate skip-and-continue: invalid first candidate is skipped,
        // valid stalled candidate is selected, and open_tasks keeps counting both.
        let mut skip_invalid_req = base_req.clone();
        skip_invalid_req["candidates"] = json!([
            {
                "task_id": "invalid-first",
                "check_name": "c0",
                "kind": "event",
                "lane": "todo",
                "created_at": "0000-bad"
            },
            base_req["candidates"][0].clone()
        ]);
        let skipped = run_str(&skip_invalid_req.to_string()).unwrap();
        assert_eq!(skipped["action"], "created");
        assert_eq!(skipped["oldest_task_id"], "old-event");
        assert_eq!(skipped["task"]["remaining"], "oldest=old-event age=7201s stagnated=1 open=2");

        let mut disabled_req = base_req.clone();
        disabled_req["config"]["enabled"] = json!(false);
        let disabled = run_str(&disabled_req.to_string()).unwrap();
        assert_eq!(disabled["action"], "disabled");

        // 5. Fail-closed: missing required fields, wrong field types, non-positive
        // threshold, float/overflow threshold, non-finite now_ts, private::Number,
        // positional arrays, duplicate JSON keys, and unknown config keys.
        for field in ["config", "now_ts", "candidates", "open_notice", "last_done_at"] {
            let mut missing = base_req.clone();
            missing.as_object_mut().unwrap().remove(field);
            assert_eq!(
                run_str(&missing.to_string()).unwrap_err().code,
                "invalid_request",
                "omitting {field} must fail closed"
            );
        }
        for cfg_field in ["enabled", "threshold_seconds"] {
            let mut missing_cfg = base_req.clone();
            missing_cfg["config"].as_object_mut().unwrap().remove(cfg_field);
            assert_eq!(
                run_str(&missing_cfg.to_string()).unwrap_err().code,
                "invalid_request"
            );
        }
        for cand_field in ["task_id", "kind", "lane", "created_at"] {
            let mut missing_cand = base_req.clone();
            missing_cand["candidates"][0]
                .as_object_mut()
                .unwrap()
                .remove(cand_field);
            assert_eq!(
                run_str(&missing_cand.to_string()).unwrap_err().code,
                "invalid_request"
            );
        }
        for notice_field in ["task_id", "request"] {
            let mut missing_notice = updated_req.clone();
            missing_notice["open_notice"]
                .as_object_mut()
                .unwrap()
                .remove(notice_field);
            assert_eq!(
                run_str(&missing_notice.to_string()).unwrap_err().code,
                "invalid_request"
            );
        }

        for bad_thresh in [0, -1] {
            let mut bad_thresh_req = base_req.clone();
            bad_thresh_req["config"]["threshold_seconds"] = json!(bad_thresh);
            assert_eq!(
                run_str(&bad_thresh_req.to_string()).unwrap_err().code,
                "invalid_threshold"
            );
        }

        let raw_bad = [
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200.0},"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":9223372036854775808},"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200,"extra":1},"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":{"$serde_json::private::Number":"7200"}},"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":1,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":"1700000000.0","candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":{},"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":[],"open_notice":[],"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":123}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":[],"open_notice":{"task_id":"n1","request":"r","kind":123},"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":[],"open_notice":{"task_id":"n1","request":"r","lane":true},"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":1e400,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":{"$serde_json::private::Number":"1700000000.0"},"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":[true,7200],"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":[["t1","event","todo","2023-11-14T20:13:19Z"]],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"enabled":false,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            r#"{"op":"detect_stagnation","config":{"enabled":true,"threshold_seconds":7200},"now_ts":1700000000.0,"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
        ];
        for raw in raw_bad {
            assert_eq!(
                run_str(raw).unwrap_err().code,
                "invalid_request",
                "expected invalid_request for {raw}"
            );
        }

        // Snapshot consistency and semantic fail-closed checks: open_notice.kind/lane,
        // empty/NUL open_notice.task_id, snapshot inconsistency, duplicate candidate
        // task_id, lane mismatch between open_notice and candidate row, and out-of-range now_ts.
        let mut bad_notice_kind = updated_req.clone();
        bad_notice_kind["open_notice"]["kind"] = json!("event");
        assert_eq!(
            run_str(&bad_notice_kind.to_string()).unwrap_err().code,
            "invalid_request"
        );

        let mut bad_notice_lane = updated_req.clone();
        bad_notice_lane["open_notice"]["lane"] = json!("done");
        assert_eq!(
            run_str(&bad_notice_lane.to_string()).unwrap_err().code,
            "invalid_request"
        );

        for bad_id in ["", "bad\0id"] {
            let mut bad_notice_id = updated_req.clone();
            bad_notice_id["open_notice"]["task_id"] = json!(bad_id);
            assert_eq!(
                run_str(&bad_notice_id.to_string()).unwrap_err().code,
                "invalid_request"
            );
        }

        let mut dup_cand_req = base_req.clone();
        dup_cand_req["candidates"] = json!([base_req["candidates"][0], base_req["candidates"][0]]);
        assert_eq!(
            run_str(&dup_cand_req.to_string()).unwrap_err().code,
            "invalid_request"
        );

        let mut open_stag_without_notice = base_req.clone();
        open_stag_without_notice["candidates"] = json!([
            base_req["candidates"][0],
            {
                "task_id": "stag-1",
                "kind": "stagnation",
                "lane": "todo",
                "created_at": "2023-11-14T22:00:00.000000+00:00"
            }
        ]);
        assert_eq!(
            run_str(&open_stag_without_notice.to_string()).unwrap_err().code,
            "invalid_request"
        );

        let mut notice_matches_event = updated_req.clone();
        notice_matches_event["open_notice"]["task_id"] = json!("old-event");
        assert_eq!(
            run_str(&notice_matches_event.to_string()).unwrap_err().code,
            "invalid_request"
        );

        let mut notice_matches_done_stag = updated_req.clone();
        notice_matches_done_stag["candidates"] = json!([
            base_req["candidates"][0],
            {
                "task_id": "notice-1",
                "kind": "stagnation",
                "lane": "done",
                "created_at": "2023-11-14T22:00:00.000000+00:00"
            }
        ]);
        assert_eq!(
            run_str(&notice_matches_done_stag.to_string()).unwrap_err().code,
            "invalid_request"
        );

        let mut notice_lane_mismatch = updated_req.clone();
        notice_lane_mismatch["open_notice"]["lane"] = json!("todo");
        notice_lane_mismatch["candidates"] = json!([
            base_req["candidates"][0],
            {
                "task_id": "notice-1",
                "kind": "stagnation",
                "lane": "doing",
                "created_at": "2023-11-14T22:00:00.000000+00:00"
            }
        ]);
        assert_eq!(
            run_str(&notice_lane_mismatch.to_string()).unwrap_err().code,
            "invalid_request"
        );
        notice_lane_mismatch["config"]["enabled"] = json!(false);
        assert_eq!(
            run_str(&notice_lane_mismatch.to_string()).unwrap_err().code,
            "invalid_request"
        );

        for bad_now in [-62_135_596_801.0, 253_402_300_800.0, 1.7e12] {
            let mut oor_req = base_req.clone();
            oor_req["now_ts"] = json!(bad_now);
            assert_eq!(
                run_str(&oor_req.to_string()).unwrap_err().code,
                "invalid_request",
                "expected invalid_request for now_ts={bad_now}"
            );
        }

        // 6. doing uses claimed_at (or created_at when empty), worker uses created_at; updated_at is ignored.
        let active_doing = json!({
            "op": "detect_stagnation",
            "config": {"enabled": true, "threshold_seconds": 100},
            "now_ts": 1700000000.0,
            "candidates": [{
                "task_id": "doing-1",
                "kind": "",
                "lane": "doing",
                "created_at": "2023-11-14T20:00:00.000000+00:00",
                "updated_at": "2023-11-14T20:00:00.000000+00:00",
                "claimed_at": "2023-11-14T22:12:00.000000+00:00",
                "is_stagnation_notice": false
            }],
            "open_notice": null,
            "last_done_at": null
        });
        let active_resp = run_str(&active_doing.to_string()).unwrap();
        assert_eq!(active_resp["action"], "none");
        assert_eq!(active_resp["reason"], "within_threshold");

        let stalled_worker = json!({
            "op": "detect_stagnation",
            "config": {"enabled": true, "threshold_seconds": 7200, "active_threshold_seconds": 100, "renotify_seconds": 300},
            "now_ts": 1700000000.0,
            "candidates": [{
                "task_id": "worker-1",
                "kind": "fault",
                "lane": "worker",
                "created_at": "2023-11-14T20:00:00.000000+00:00",
                "updated_at": "2023-11-14T22:13:19.000000+00:00",
                "claimed_at": "",
                "is_stagnation_notice": false
            }],
            "open_notice": null,
            "last_done_at": null
        });
        let stalled_resp = run_str(&stalled_worker.to_string()).unwrap();
        assert_eq!(stalled_resp["action"], "created");
        assert_eq!(stalled_resp["oldest_task_id"], "worker-1");
        assert!(stalled_resp["task"]["request"]
            .as_str()
            .unwrap()
            .starts_with("threshold_seconds=100\n"));

        // Invalid active_threshold_seconds / renotify_seconds fail closed.
        let mut bad_active = stalled_worker.clone();
        bad_active["config"]["active_threshold_seconds"] = json!(0);
        assert_eq!(
            run_str(&bad_active.to_string()).unwrap_err().code,
            "invalid_threshold"
        );
        let mut bad_renotify = stalled_worker.clone();
        bad_renotify["config"]["renotify_seconds"] = json!(-1);
        assert_eq!(
            run_str(&bad_renotify.to_string()).unwrap_err().code,
            "invalid_threshold"
        );
    }

    #[test]
    fn adapter_c11_wake_ops_and_fail_closed_validation() {
        let prep_req = json!({
            "op": "wake_prepare",
            "rows": [
                {
                    "task_id": "t_claimed",
                    "check_name": "w",
                    "kind": "event",
                    "dedup_key": "k1",
                    "skill": "s1",
                    "needs_wake": 1,
                    "notified_at": null,
                    "last_wake_attempt_at": null,
                    "created_at": "2023-11-14T22:00:00.000000+00:00",
                    "task": {"lane": "todo", "pane": "w1:p2", "run": ""}
                },
                {
                    "task_id": "t_ok",
                    "check_name": "w",
                    "kind": "fault",
                    "dedup_key": "",
                    "skill": "check-fault",
                    "needs_wake": true,
                    "notified_at": null,
                    "last_wake_attempt_at": null,
                    "created_at": "2023-11-14T22:00:00.000000+00:00",
                    "task": {"lane": "todo", "pane": "", "run": ""}
                }
            ],
            "skip_task_ids": [],
            "delivery_enabled": true
        });
        let prep = run_str(&prep_req.to_string()).unwrap();
        assert_eq!(prep["recovery"]["task_ids"], json!(["t_claimed"]));
        assert_eq!(prep["recovery"]["sets_notified_at"], false);
        assert_eq!(prep["selection_skipped"], false);
        assert_eq!(prep["candidates"][0]["task_id"], "t_ok");

        let mut prep_disabled = prep_req.clone();
        prep_disabled["delivery_enabled"] = json!(false);
        let prep_off = run_str(&prep_disabled.to_string()).unwrap();
        assert_eq!(prep_off["recovery"]["task_ids"], json!(["t_claimed"]));
        assert_eq!(prep_off["selection_skipped"], true);
        assert_eq!(prep_off["candidates"], Value::Null);

        let eval_req = json!({
            "op": "wake_evaluate_pass",
            "candidates": prep["candidates"],
            "outcomes": [
                {
                    "task_id": "t_ok",
                    "delivered": false,
                    "attempt_at": "2023-11-14T22:01:00.000000+00:00",
                    "remaining_budget_sec": 5.0
                }
            ],
            "item_timeout_sec": 5.0,
            "cb_limit": 2
        });
        let eval = run_str(&eval_req.to_string()).unwrap();
        assert_eq!(eval["attempted_count"], 1);
        assert_eq!(eval["truncated"], false);
        assert_eq!(eval["failed_task_ids"], json!(["t_ok"]));
        assert_eq!(eval["transitions"][0]["needs_wake"], 1);
        assert_eq!(eval["transitions"][0]["notified_at"], Value::Null);
        assert_eq!(eval["transitions"][0]["preserves_notified_at"], true);

        let deliv = run_str(
            &json!({
                "op": "wake_plan_delivery",
                "candidate": {"task_id": "t1", "check_name": "w", "kind": "event", "skill": "wake-skill"},
                "issue_result": {
                    "timed_out": false,
                    "exit_code": 2,
                    "stderr": "--periodic は health / drift / review\nusage",
                    "remaining_after_issue": 4.0
                }
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(deliv["post_issue"]["issue_status"], "unsupported");
        assert_eq!(deliv["post_issue"]["should_send"], true);
        assert_eq!(deliv["post_issue"]["send_periodic_args"], json!([]));
        assert_eq!(
            deliv["post_issue"]["send_message"],
            "[info] check=w kind=event task_id=t1 skill=wake-skill"
        );

        let reasons = run_str(
            &json!({
                "op": "wake_format_reasons",
                "reasons": ["t1: a\nb"],
                "limit": 200
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(reasons["formatted"], " reasons=[t1: a b]");

        // Fail-closed: missing required field, unknown field in strict sub-object, positional array, private::Number
        let mut missing_task = prep_req.clone();
        missing_task["rows"][0].as_object_mut().unwrap().remove("task");
        assert_eq!(run_str(&missing_task.to_string()).unwrap_err().code, "invalid_request");

        let mut unknown_row_key = prep_req.clone();
        unknown_row_key["rows"][0]["extra"] = json!(1);
        assert_eq!(run_str(&unknown_row_key.to_string()).unwrap_err().code, "invalid_request");

        assert_eq!(
            run_str(r#"{"op":"wake_evaluate_pass","candidates":[],"outcomes":[],"item_timeout_sec":1e400,"cb_limit":2}"#)
                .unwrap_err()
                .code,
            "invalid_request"
        );
        assert_eq!(
            run_str(r#"{"op":"wake_evaluate_pass","candidates":[],"outcomes":[],"item_timeout_sec":{"$serde_json::private::Number":"5"},"cb_limit":2}"#)
                .unwrap_err()
                .code,
            "invalid_request"
        );
        assert_eq!(
            run_str(r#"{"op":"wake_plan_delivery","candidate":["t1","w","event","s"],"issue_result":null}"#)
                .unwrap_err()
                .code,
            "invalid_request"
        );

        // F2/F3/F5 adapter fail-closed checks
        let mut bad_attempt_ts = prep_req.clone();
        bad_attempt_ts["rows"][0]["last_wake_attempt_at"] = json!("");
        assert_eq!(
            run_str(&bad_attempt_ts.to_string()).unwrap_err().code,
            "invalid_timestamp"
        );

        assert_eq!(
            run_str(
                &json!({
                    "op": "wake_evaluate_pass",
                    "candidates": prep["candidates"],
                    "outcomes": [
                        {
                            "task_id": "t_ok",
                            "delivered": false,
                            "attempt_at": null,
                            "remaining_budget_sec": 4.0
                        },
                        {
                            "task_id": "t_extra",
                            "delivered": false,
                            "attempt_at": null,
                            "remaining_budget_sec": 3.0
                        }
                    ],
                    "item_timeout_sec": 5.0,
                    "cb_limit": 2
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_request"
        );

        assert_eq!(
            run_str(
                &json!({
                    "op": "wake_plan_delivery",
                    "candidate": {"task_id": "t1", "check_name": " ", "kind": "event", "skill": "s1"},
                    "issue_result": null
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_request"
        );
        assert_eq!(
            run_str(
                &json!({
                    "op": "wake_plan_delivery",
                    "candidate": {"task_id": "t1", "check_name": "w", "kind": "unknown", "skill": "s1"},
                    "issue_result": null
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_request"
        );
    }

    #[test]
    fn adapter_c12_finalize_prune_and_read_ops_with_fail_closed_validation() {
        let fin = run_str(
            &json!({
                "op": "finalize_tick",
                "tick_id": 7,
                "proposed_status": "ok",
                "proposed_exit_code": 0,
                "started_at": "2023-11-14T22:13:20.000000+00:00",
                "finished_at": "2023-11-14T22:13:22.000000+00:00",
                "checks_deferred": 0,
                "wake_failed": 0,
                "unnotified_tasks": null,
                "elapsed_sec": 2.0,
                "error_msg": null,
                "db_error": "database is locked",
                "end_wake_skipped": true
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(fin["tick_update"], Value::Null);
        assert_eq!(fin["result_body"]["status"], "failed");
        assert_eq!(fin["exit_code"], 1);
        assert_eq!(fin["result_body"]["unnotified_tasks"], Value::Null);
        assert_eq!(fin["result_body"]["error"], "database is locked");
        assert_eq!(fin["end_wake_truncated"], true);
        assert_eq!(fin["otel"]["status"], "failed");
        assert_eq!(fin["otel"]["duration_sec"], 2.0);
        assert_eq!(fin["otel"]["duration_buckets"].as_array().unwrap().len(), 10);

        let fin_ok = run_str(
            &json!({
                "op": "finalize_tick",
                "tick_id": 8,
                "proposed_status": "ok",
                "proposed_exit_code": 0,
                "started_at": "2023-11-14T22:13:20.000000+00:00",
                "finished_at": "2023-11-14T22:13:22.000000+00:00",
                "checks_deferred": 1,
                "wake_failed": 0,
                "unnotified_tasks": 0,
                "elapsed_sec": 2.0,
                "error_msg": null,
                "db_error": null,
                "end_wake_skipped": false
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(fin_ok["tick_update"]["tick_id"], 8);
        assert_eq!(fin_ok["tick_update"]["status"], "ok");

        let prune = run_str(
            &json!({
                "op": "select_prune_targets",
                "cutoff_at": "2023-11-14T22:13:20.000000+00:00",
                "current_tick_id": 10,
                "batch_size": 200,
                "runs": [{"id": 2, "tick_id": 1, "started_at": "2023-10-01T00:00:00.000000+00:00"}],
                "ticks": [
                    {"id": 1, "started_at": "2023-10-01T00:00:00.000000+00:00", "has_runs": true},
                    {"id": 2, "started_at": "2023-10-01T00:00:00.000000+00:00", "has_runs": false}
                ]
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(prune["run_ids"], json!([2]));
        assert_eq!(prune["tick_ids"], json!([2]));

        let ev_keys = run_str(
            &json!({
                "op": "check_event_keys",
                "check_name": "c1",
                "keys": ["k2", "k1", "k2"],
                "check_tasks": [{"check_name": "c1", "kind": "event", "dedup_key": "k1"}]
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(ev_keys["table_present"], true);
        assert_eq!(ev_keys["keys"], json!(["k1"]));

        let lst = run_str(
            &json!({
                "op": "check_list_data",
                "include_diagnostics": false,
                "checks": [{
                    "name": "c1",
                    "enabled": 1,
                    "interval": 60.0,
                    "command": "[\"scripts/ok.sh\"]",
                    "skill": "s1",
                    "timeout": 10.0,
                    "fault_threshold": 3,
                    "fault_count": 2,
                    "toml_order": 0
                }],
                "check_runs": null
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(lst["table_present"], true);
        assert!(lst["checks"][0].get("fault_count").is_none());
        assert_eq!(lst["checks"][0]["enabled"], true);
        assert_eq!(lst["checks"][0]["last_run"], Value::Null);

        let st = run_str(
            &json!({
                "op": "check_status_data",
                "now_ts": 1700000500.0,
                "limit": 0,
                "check_ticks": [{
                    "id": 1,
                    "started_at": "2023-11-14T22:13:20.000000+00:00",
                    "finished_at": "2023-11-14T22:13:21.000000+00:00",
                    "status": "ok",
                    "wake_failed": 0,
                    "unnotified_tasks": 0,
                    "checks_deferred": 1
                }],
                "unnotified_tasks": 0,
                "check_runs": [],
                "checks": []
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(st["recent_ticks"].as_array().unwrap().len(), 1);
        assert_eq!(st["recent_ticks"][0]["wake_disabled"], 0);
        assert_eq!(st["checks_deferred_24h"], json!({"total": 1, "ticks": 1}));

        // Fail-closed: negative counts, missing fields, unknown strict fields, positional arrays
        assert_eq!(
            run_str(r#"{"op":"finalize_tick","tick_id":1,"proposed_status":"ok","proposed_exit_code":0,"started_at":"2023-11-14T22:13:20Z","finished_at":"2023-11-14T22:13:21Z","checks_deferred":-1,"wake_failed":0,"unnotified_tasks":0,"elapsed_sec":1.0,"error_msg":null,"db_error":null,"end_wake_skipped":false}"#)
                .unwrap_err()
                .code,
            "invalid_request"
        );
        assert_eq!(
            run_str(r#"{"op":"check_list_data","include_diagnostics":false,"checks":[{"name":"c1","enabled":1,"interval":60,"command":"[]","skill":"s","timeout":10,"fault_threshold":3,"fault_count":0,"toml_order":0,"env":"{}"}],"check_runs":null}"#)
                .unwrap_err()
                .code,
            "invalid_request"
        );
        assert_eq!(
            run_str(r#"{"op":"select_prune_targets","cutoff_at":"2023-11-14T22:13:20Z","current_tick_id":1,"batch_size":200,"runs":[[1,"2023-11-14T22:13:20Z"]],"ticks":[]}"#)
                .unwrap_err()
                .code,
            "invalid_request"
        );

        // F1/F4/F6/F7 adapter fail-closed checks
        // F1: negative interval (-1e306) in check_status_data rejected fail-closed (no max_overdue_sec: null)
        assert_eq!(
            run_str(
                &json!({
                    "op": "check_status_data",
                    "now_ts": 1700000500.0,
                    "limit": 20,
                    "check_ticks": null,
                    "unnotified_tasks": null,
                    "check_runs": null,
                    "checks": [{
                        "name": "c1",
                        "enabled": 1,
                        "interval": -1e306,
                        "last_started": "2023-11-14T22:13:20.000000+00:00",
                        "last_actual_started_at": "2023-11-14T22:13:20.000000+00:00",
                        "last_outcome": "ok_silent"
                    }]
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_request"
        );

        // F7: explicit null or out-of-set wake_disabled / invalid tick status rejected
        for bad_tick in [
            json!({
                "id": 1,
                "started_at": "2023-11-14T22:13:20.000000+00:00",
                "finished_at": null,
                "status": "ok",
                "wake_failed": 0,
                "unnotified_tasks": 0,
                "checks_deferred": null,
                "wake_disabled": null
            }),
            json!({
                "id": 1,
                "started_at": "2023-11-14T22:13:20.000000+00:00",
                "finished_at": null,
                "status": "ok",
                "wake_failed": 0,
                "unnotified_tasks": 0,
                "checks_deferred": null,
                "wake_disabled": 2
            }),
            json!({
                "id": 1,
                "started_at": "2023-11-14T22:13:20.000000+00:00",
                "finished_at": null,
                "status": "bogus",
                "wake_failed": 0,
                "unnotified_tasks": 0,
                "checks_deferred": null
            }),
        ] {
            assert_eq!(
                run_str(
                    &json!({
                        "op": "check_status_data",
                        "now_ts": 1700000500.0,
                        "limit": 20,
                        "check_ticks": [bad_tick],
                        "unnotified_tasks": 0,
                        "check_runs": null,
                        "checks": null
                    })
                    .to_string()
                )
                .unwrap_err()
                .code,
                "invalid_request"
            );
        }

        // F6: mismatched (proposed_status, proposed_exit_code) rejected
        assert_eq!(
            run_str(r#"{"op":"finalize_tick","tick_id":1,"proposed_status":"ok","proposed_exit_code":1,"started_at":"2023-11-14T22:13:20Z","finished_at":"2023-11-14T22:13:21Z","checks_deferred":0,"wake_failed":0,"unnotified_tasks":0,"elapsed_sec":1.0,"error_msg":null,"db_error":null,"end_wake_skipped":false}"#)
                .unwrap_err()
                .code,
            "invalid_request"
        );

        // F4: retained run with tick has_runs=false rejected
        assert_eq!(
            run_str(
                &json!({
                    "op": "select_prune_targets",
                    "cutoff_at": "2023-11-14T22:13:20.000000+00:00",
                    "current_tick_id": 10,
                    "batch_size": 200,
                    "runs": [{"id": 2, "tick_id": 1, "started_at": "2023-11-14T22:13:21.000000+00:00"}],
                    "ticks": [{"id": 1, "started_at": "2023-10-01T00:00:00.000000+00:00", "has_runs": false}]
                })
                .to_string()
            )
            .unwrap_err()
            .code,
            "invalid_request"
        );
    }

    #[test]
    fn adapter_check_status_data_missing_tables_and_required_keys() {
        // G2: missing check_tasks table is represented as `"unnotified_tasks": null`
        // (matching `app.py::check_status_data`'s `_table_exists` guard) and yields 0.
        let missing_all = run_str(
            &json!({
                "op": "check_status_data",
                "now_ts": 1700000500.0,
                "limit": 20,
                "check_ticks": null,
                "unnotified_tasks": null,
                "check_runs": null,
                "checks": null
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(missing_all["ok"], true);
        assert_eq!(missing_all["last_ok_tick_at"], Value::Null);
        assert_eq!(missing_all["recent_ticks"], json!([]));
        assert_eq!(missing_all["running_leftover_count"], 0);
        assert_eq!(missing_all["running_in_progress_count"], 0);
        assert_eq!(missing_all["unnotified_tasks"], 0);
        assert_eq!(missing_all["last_completed_wake_failed"], Value::Null);
        assert_eq!(missing_all["checks_deferred_24h"], json!({"total": 0, "ticks": 0}));
        assert_eq!(missing_all["events_deferred_24h"], 0);
        assert_eq!(missing_all["max_overdue_sec"], 0.0);
        assert_eq!(missing_all["max_overdue_check"], Value::Null);

        // Omitting any of the four snapshot keys is rejected fail-closed (`invalid_request`).
        for omitted in ["check_ticks", "unnotified_tasks", "check_runs", "checks"] {
            let mut req = json!({
                "op": "check_status_data",
                "now_ts": 1700000500.0,
                "limit": 20,
                "check_ticks": null,
                "unnotified_tasks": null,
                "check_runs": null,
                "checks": null
            });
            req.as_object_mut().unwrap().remove(omitted);
            assert_eq!(
                run_str(&req.to_string()).unwrap_err().code,
                "invalid_request",
                "omitting {omitted} must be rejected"
            );
        }
    }

    #[test]
    fn adapter_snapshot_ops_stdin_limit_round_trip_and_caps() {
        // 1. Realistic 30-day check_ticks snapshot (43,200 rows, > 8 MiB) succeeds through execute_reader
        //    both when `"op"` appears first and when `"op"` appears after `"check_ticks"`.
        let tick_count = 43_200_usize;
        let mut ticks_json = String::with_capacity(tick_count * 220);
        ticks_json.push('[');
        for i in 1..=tick_count {
            if i > 1 {
                ticks_json.push(',');
            }
            let day = 1 + ((i - 1) / 1440);
            let min_of_day = (i - 1) % 1440;
            let hour = min_of_day / 60;
            let minute = min_of_day % 60;
            use std::fmt::Write as _;
            write!(
                &mut ticks_json,
                r#"{{"id":{i},"started_at":"2026-10-{day:02}T{hour:02}:{minute:02}:00.000000+00:00","finished_at":"2026-10-{day:02}T{hour:02}:{minute:02}:05.000000+00:00","status":"ok","wake_failed":0,"unnotified_tasks":0,"checks_deferred":0,"wake_disabled":0}}"#,
            )
            .unwrap();
        }
        ticks_json.push(']');
        assert!(
            ticks_json.len() > MAX_PLAN_MIRROR_SYNC_STDIN_BYTES,
            "43,200 ticks ({}) should exceed 8 MiB",
            ticks_json.len()
        );

        let now_ts = 1_793_404_800.0; // 2026-10-31T00:00:00Z
        let op_first = format!(
            r#"{{"op":"check_status_data","now_ts":{now_ts},"limit":20,"check_ticks":{ticks_json},"unnotified_tasks":null,"check_runs":[],"checks":[]}}"#
        );
        let resp_first = match execute_reader(op_first.as_bytes()) {
            CliOutcome::Ok(resp) => resp,
            other => panic!("expected Ok for 43,200-row check_status_data, got {other:?}"),
        };
        assert_eq!(resp_first["ok"], true);
        assert_eq!(resp_first["recent_ticks"].as_array().unwrap().len(), 20);
        assert_eq!(resp_first["recent_ticks"][19]["id"], 43_200);
        assert_eq!(resp_first["unnotified_tasks"], 0);

        let op_last = format!(
            r#"{{"check_runs":[],"check_ticks":{ticks_json},"checks":[],"limit":5,"now_ts":{now_ts},"unnotified_tasks":3,"op":"check_status_data"}}"#
        );
        let resp_last = match execute_reader(op_last.as_bytes()) {
            CliOutcome::Ok(resp) => resp,
            other => panic!("expected Ok for op-last 43,200-row check_status_data, got {other:?}"),
        };
        assert_eq!(resp_last["recent_ticks"].as_array().unwrap().len(), 5);
        assert_eq!(resp_last["unnotified_tasks"], 3);

        // 2. All snapshot ops accept payloads above 8 MiB (`MAX_PLAN_MIRROR_SYNC_STDIN_BYTES + 1`),
        //    and the exact 64 MiB boundary is accepted while 64 MiB + 1 is rejected as StdinErr.
        let snapshot_bases = [
            (
                "check_status_data",
                r#"{"op":"check_status_data","now_ts":1700000500.0,"limit":20,"check_ticks":null,"unnotified_tasks":null,"check_runs":null,"checks":null}"#,
            ),
            (
                "select_prune_targets",
                r#"{"op":"select_prune_targets","cutoff_at":"2023-11-14T22:13:20.000000+00:00","current_tick_id":10,"batch_size":200,"runs":[],"ticks":[]}"#,
            ),
            (
                "check_list_data",
                r#"{"op":"check_list_data","include_diagnostics":false,"checks":null,"check_runs":null}"#,
            ),
            (
                "check_event_keys",
                r#"{"op":"check_event_keys","check_name":"c1","keys":[],"check_tasks":null}"#,
            ),
            (
                "wake_prepare",
                r#"{"op":"wake_prepare","rows":[],"skip_task_ids":[],"delivery_enabled":true}"#,
            ),
            (
                "wake_evaluate_pass",
                r#"{"op":"wake_evaluate_pass","candidates":[],"outcomes":[],"item_timeout_sec":5.0,"cb_limit":2}"#,
            ),
            (
                "detect_stagnation",
                r#"{"op":"detect_stagnation","config":{"enabled":false,"threshold_seconds":7200},"now_ts":1700000000.0,"candidates":[],"open_notice":null,"last_done_at":null}"#,
            ),
        ];
        for (op_name, base) in snapshot_bases {
            assert_eq!(max_stdin_bytes_for_op(Some(op_name)), MAX_SNAPSHOT_STDIN_BYTES);
            let mut above_8mib = base.as_bytes().to_vec();
            above_8mib.resize(MAX_PLAN_MIRROR_SYNC_STDIN_BYTES + 1, b' ');
            match execute_reader(above_8mib.as_slice()) {
                CliOutcome::Ok(resp) => assert_eq!(resp["ok"], true),
                other => panic!("expected Ok above 8 MiB for {op_name}, got {other:?}"),
            }
        }

        let mut exact_64mib = snapshot_bases[0].1.as_bytes().to_vec();
        exact_64mib.resize(MAX_SNAPSHOT_STDIN_BYTES, b' ');
        match execute_reader(exact_64mib.as_slice()) {
            CliOutcome::Ok(resp) => assert_eq!(resp["ok"], true),
            other => panic!("expected Ok at exact 64 MiB boundary, got {other:?}"),
        }

        exact_64mib.push(b' ');
        assert_eq!(exact_64mib.len(), MAX_SNAPSHOT_STDIN_BYTES + 1);
        match execute_reader(exact_64mib.as_slice()) {
            CliOutcome::StdinErr(msg) => assert!(msg.contains("exceeds"), "got {msg}"),
            other => panic!("expected StdinErr above 64 MiB, got {other:?}"),
        }

        // 3. `difftest_run` (`op=None`) carries `open_tasks` snapshot so it gets
        //    the 64 MiB snapshot limit (above 1 MiB succeeds, 64 MiB + 1 rejected),
        //    while non-snapshot ops and malformed/duplicate-op inputs stay capped at 1 MiB.
        let difftest_base = r#"{"schema":1,"run":{"check_name":"c1","started_at":"2023-11-14T22:13:21Z","finished_at":"2023-11-14T22:13:22Z","exit_code":0,"aborted":false,"stdout_excerpt":"","stderr_excerpt":""},"checks":[{"name":"c1","skill":"s1","fault_threshold":3,"fault_count":0}],"open_tasks":[]}"#;
        let mut difftest_over_1mib = difftest_base.as_bytes().to_vec();
        difftest_over_1mib.resize(MAX_STDIN_BYTES + 1, b' ');
        match execute_reader(difftest_over_1mib.as_slice()) {
            CliOutcome::Ok(resp) => assert_eq!(resp["outcome"], "ok_silent"),
            other => panic!("expected Ok above 1 MiB for difftest_run, got {other:?}"),
        }

        let mut difftest_over_64mib = difftest_base.as_bytes().to_vec();
        difftest_over_64mib.resize(MAX_SNAPSHOT_STDIN_BYTES + 1, b' ');
        match execute_reader(difftest_over_64mib.as_slice()) {
            CliOutcome::StdinErr(msg) => assert!(msg.contains("exceeds"), "got {msg}"),
            other => panic!("expected StdinErr above 64 MiB for difftest_run, got {other:?}"),
        }

        for base in [
            r#"{"op":"parse_events","stdout_b64":""}"#,
            r#"{"op":"select_due","tick_started_ts":1000.0,"checks":[]}"#,
            r#"{"op":"wake_plan_delivery","candidate":{"task_id":"t1","check_name":"c1","kind":"event","skill":"s1"},"issue_result":null}"#,
            r#"{"op":"wake_format_reasons","reasons":[],"limit":200}"#,
            r#"{"op":"finalize_tick","tick_id":1,"proposed_status":"ok","proposed_exit_code":0,"started_at":"2023-11-14T22:13:20Z","finished_at":"2023-11-14T22:13:21Z","checks_deferred":0,"wake_failed":0,"unnotified_tasks":0,"elapsed_sec":1.0,"error_msg":null,"db_error":null,"end_wake_skipped":false}"#,
            r#"{}"#,
            r#"{"op":"check_status_data","op":"due_info","now_ts":1700000500.0,"limit":20,"check_ticks":null,"unnotified_tasks":null,"check_runs":null,"checks":null}"#,
        ] {
            let mut over_1mib = base.as_bytes().to_vec();
            over_1mib.resize(MAX_STDIN_BYTES + 1, b' ');
            match execute_reader(over_1mib.as_slice()) {
                CliOutcome::StdinErr(msg) => assert!(
                    msg.contains(&MAX_STDIN_BYTES.to_string()),
                    "expected 1 MiB limit error for {base}, got {msg}"
                ),
                other => panic!("expected StdinErr >1 MiB for {base}, got {other:?}"),
            }
        }
    }

    #[test]
    fn adapter_check_status_data_tick_summary_contract_and_boundaries() {
        // 1. Valid tick_summary with truncated check_ticks -> ok: true, tick_summary_applied: true,
        //    and summary values come from tick_summary rather than truncated check_ticks.
        let ok_req = json!({
            "op": "check_status_data",
            "now_ts": 1700000500.0,
            "limit": 1,
            "check_ticks": [{
                "id": 50,
                "started_at": "2023-11-14T22:21:30+00:00",
                "finished_at": null,
                "status": "running",
                "wake_failed": 0,
                "unnotified_tasks": 1,
                "checks_deferred": 2,
                "wake_disabled": 0
            }],
            "tick_summary": {
                "last_ok_tick_at": "2023-11-14T22:15:00+00:00",
                "running_leftover_count": 2,
                "running_in_progress_count": 1,
                "last_completed_wake_failed": 4,
                "checks_deferred_24h": {"total": 9, "ticks": 3}
            },
            "unnotified_tasks": 1,
            "check_runs": [],
            "checks": []
        });
        let ok_resp = run_str(&ok_req.to_string()).unwrap();
        assert_eq!(ok_resp["ok"], true);
        assert_eq!(ok_resp["tick_summary_applied"], true);
        assert_eq!(ok_resp["last_ok_tick_at"], "2023-11-14T22:15:00+00:00");
        assert_eq!(ok_resp["running_leftover_count"], 2);
        assert_eq!(ok_resp["running_in_progress_count"], 1);
        assert_eq!(ok_resp["last_completed_wake_failed"], 4);
        assert_eq!(ok_resp["checks_deferred_24h"], json!({"total": 9, "ticks": 3}));

        // 2. Without tick_summary -> backward compatible, tick_summary_applied omitted.
        let mut no_sum = ok_req.clone();
        no_sum.as_object_mut().unwrap().remove("tick_summary");
        let no_sum_resp = run_str(&no_sum.to_string()).unwrap();
        assert_eq!(no_sum_resp["ok"], true);
        assert!(no_sum_resp.get("tick_summary_applied").is_none());

        // 3. Unknown fields in tick_summary and checks_deferred_24h rejected fail-closed.
        let mut unknown_ts = ok_req.clone();
        unknown_ts["tick_summary"]["extra"] = json!(1);
        assert_eq!(run_str(&unknown_ts.to_string()).unwrap_err().code, "invalid_request");

        let mut unknown_def = ok_req.clone();
        unknown_def["tick_summary"]["checks_deferred_24h"]["extra"] = json!(1);
        assert_eq!(run_str(&unknown_def.to_string()).unwrap_err().code, "invalid_request");

        // 4. Negative numbers in tick_summary fields rejected fail-closed.
        for field in [
            "running_leftover_count",
            "running_in_progress_count",
            "last_completed_wake_failed",
        ] {
            let mut neg = ok_req.clone();
            neg["tick_summary"][field] = json!(-1);
            assert_eq!(
                run_str(&neg.to_string()).unwrap_err().code,
                "invalid_request",
                "negative {field} must fail"
            );
        }
        for def_field in ["total", "ticks"] {
            let mut neg = ok_req.clone();
            neg["tick_summary"]["checks_deferred_24h"][def_field] = json!(-1);
            assert_eq!(
                run_str(&neg.to_string()).unwrap_err().code,
                "invalid_request",
                "negative checks_deferred_24h.{def_field} must fail"
            );
        }

        // 5. Missing required fields, invalid timestamp, and running_in_progress_count > 1 rejected.
        for req_field in [
            "last_ok_tick_at",
            "running_leftover_count",
            "running_in_progress_count",
            "last_completed_wake_failed",
            "checks_deferred_24h",
        ] {
            let mut missing = ok_req.clone();
            missing["tick_summary"].as_object_mut().unwrap().remove(req_field);
            assert_eq!(run_str(&missing.to_string()).unwrap_err().code, "invalid_request");
        }
        let mut bad_ts = ok_req.clone();
        bad_ts["tick_summary"]["last_ok_tick_at"] = json!("not-a-timestamp");
        assert_eq!(run_str(&bad_ts.to_string()).unwrap_err().code, "invalid_timestamp");

        let mut bad_in_prog = ok_req.clone();
        bad_in_prog["tick_summary"]["running_in_progress_count"] = json!(2);
        let err = run_str(&bad_in_prog.to_string()).unwrap_err();
        assert_eq!(err.code, "invalid_request");
        assert!(err.message.contains("running_in_progress_count"), "got {}", err.message);

        // 6. Contradictions with check_ticks rejected fail-closed.
        // 6a. check_ticks: null with tick_summary
        let mut null_ticks = ok_req.clone();
        null_ticks["check_ticks"] = Value::Null;
        let err = run_str(&null_ticks.to_string()).unwrap_err();
        assert_eq!(err.code, "invalid_request");
        assert!(err.message.contains("check_ticks is None"), "got {}", err.message);

        // 6b. Empty check_ticks: [] with non-empty tick_summary
        let mut empty_ticks = ok_req.clone();
        empty_ticks["check_ticks"] = json!([]);
        let err = run_str(&empty_ticks.to_string()).unwrap_err();
        assert_eq!(err.code, "invalid_request");
        assert!(err.message.contains("empty"), "got {}", err.message);

        // 6c. Latest non-skipped tick in check_ticks is 'running', but running_in_progress_count is 0
        let mut mismatch_in_prog_0 = ok_req.clone();
        mismatch_in_prog_0["tick_summary"]["running_in_progress_count"] = json!(0);
        let err = run_str(&mismatch_in_prog_0.to_string()).unwrap_err();
        assert_eq!(err.code, "invalid_request");
        assert!(err.message.contains("running_in_progress_count"), "got {}", err.message);

        // 6d. Latest non-skipped tick in check_ticks is 'ok', but running_in_progress_count is 1
        let mut mismatch_in_prog_1 = ok_req.clone();
        mismatch_in_prog_1["check_ticks"][0]["status"] = json!("ok");
        mismatch_in_prog_1["check_ticks"][0]["finished_at"] = json!("2023-11-14T22:21:35+00:00");
        let err = run_str(&mismatch_in_prog_1.to_string()).unwrap_err();
        assert_eq!(err.code, "invalid_request");
        assert!(err.message.contains("running_in_progress_count"), "got {}", err.message);

        // 6e. check_ticks contains a leftover running row (id=49 running before id=50 ok) while running_leftover_count is 0
        let leftover_contradict = json!({
            "op": "check_status_data",
            "now_ts": 1700000500.0,
            "limit": 2,
            "check_ticks": [
                {
                    "id": 49,
                    "started_at": "2023-11-14T22:20:30+00:00",
                    "finished_at": null,
                    "status": "running",
                    "wake_failed": 0,
                    "unnotified_tasks": 0,
                    "checks_deferred": 0,
                    "wake_disabled": 0
                },
                {
                    "id": 50,
                    "started_at": "2023-11-14T22:21:30+00:00",
                    "finished_at": "2023-11-14T22:21:35+00:00",
                    "status": "ok",
                    "wake_failed": 0,
                    "unnotified_tasks": 0,
                    "checks_deferred": 0,
                    "wake_disabled": 0
                }
            ],
            "tick_summary": {
                "last_ok_tick_at": "2023-11-14T22:21:35+00:00",
                "running_leftover_count": 0,
                "running_in_progress_count": 0,
                "last_completed_wake_failed": 0,
                "checks_deferred_24h": {"total": 0, "ticks": 0}
            },
            "unnotified_tasks": 0,
            "check_runs": [],
            "checks": []
        });
        let err = run_str(&leftover_contradict.to_string()).unwrap_err();
        assert_eq!(err.code, "invalid_request");
        assert!(err.message.contains("running_leftover_count"), "got {}", err.message);

        // 6f. checks_deferred_24h total/ticks mismatch (ticks > total or ticks == 0 && total > 0)
        let mut def_inconsistent = ok_req.clone();
        def_inconsistent["tick_summary"]["checks_deferred_24h"] = json!({"total": 1, "ticks": 2});
        let err = run_str(&def_inconsistent.to_string()).unwrap_err();
        assert_eq!(err.code, "invalid_request");
        assert!(err.message.contains("checks_deferred_24h"), "got {}", err.message);

        let mut def_zero_ticks = ok_req.clone();
        def_zero_ticks["tick_summary"]["checks_deferred_24h"] = json!({"total": 2, "ticks": 0});
        let err = run_str(&def_zero_ticks.to_string()).unwrap_err();
        assert_eq!(err.code, "invalid_request");
        assert!(err.message.contains("checks_deferred_24h"), "got {}", err.message);
    }
}
