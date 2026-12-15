//! C12: Pure tick finalization, history pruning target selection, and read-only
//! aggregation (`event_keys`, `list`, `status`) equivalent to
//! `app.py::run_check_tick::_finalize_tick`, `app.py::prune_check_history`,
//! `app.py::check_event_keys`, `app.py::check_list_data`, and
//! `app.py::check_status_data`.
//!
//! Boundary notes:
//! - No DB, no clock, and no OTLP HTTP export.
//! - Cutoff calculation (`tick_started_ts - CHECK_RETENTION_DAYS * 86400`) is
//!   performed by the glue layer; the core receives `cutoff_at` as an input.
//! - Missing tables (guarded by `_table_exists` in Python) are explicitly
//!   represented via `Option<...>` (`None` = table absent) so they are never
//!   confused with empty tables (`Some(&[])`).
//! - Formatting (`format_check_list`, `format_check_status`) remains in glue.
//! - X1: `FinalizeTickDecision` always includes the post-fallback `result_status`
//!   and non-negative `duration_sec = max(0.0, elapsed_sec)` for OTel
//!   (`cue.tick.runs` / `cue.tick.duration`) recording by glue.

use std::cmp::Reverse;
use std::collections::{HashMap, HashSet};
use std::fmt;

use crate::config::is_non_blank_no_nul;
use crate::due::CHECK_SUCCESS_OUTCOMES;
use crate::stagnation::{MAX_UTC_TIMESTAMP_SECONDS_EXCLUSIVE, MIN_UTC_TIMESTAMP_SECONDS};
use crate::timestamp::{parse_iso_ts, TimestampError};

/// Mirrors `CHECK_RETENTION_DAYS` in `app.py`.
pub const CHECK_RETENTION_DAYS: i64 = 30;

/// Mirrors `CHECK_PRUNE_BATCH` in `app.py`.
pub const CHECK_PRUNE_BATCH: usize = 200;

/// Mirrors `OTEL_DURATION_BUCKETS` in `cue_otel.py`. Both are pinned to
/// `tests/fixtures/otel_series_contract.json` (see docs/otel-series.md).
pub const OTEL_DURATION_BUCKETS: [f64; 10] =
    [0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0];

/// Mirrors `CHECK_LIST_FIELDS` in `app.py`.
pub const CHECK_LIST_FIELDS: [&str; 7] = [
    "name",
    "enabled",
    "interval",
    "command",
    "skill",
    "timeout",
    "fault_threshold",
];

/// Window for 24-hour deferred counters in `app.py::check_status_data`.
pub const STATUS_RECENT_WINDOW_SECONDS: f64 = 86_400.0;

/// Terminal statuses passed into `_finalize_tick`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FinalizeTickStatus {
    Ok,
    Aborted,
    ConfigError,
    Failed,
}

impl FinalizeTickStatus {
    pub fn as_str(&self) -> &'static str {
        match self {
            FinalizeTickStatus::Ok => "ok",
            FinalizeTickStatus::Aborted => "aborted",
            FinalizeTickStatus::ConfigError => "config_error",
            FinalizeTickStatus::Failed => "failed",
        }
    }

    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "ok" => Some(FinalizeTickStatus::Ok),
            "aborted" => Some(FinalizeTickStatus::Aborted),
            "config_error" => Some(FinalizeTickStatus::ConfigError),
            "failed" => Some(FinalizeTickStatus::Failed),
            _ => None,
        }
    }
}

/// Complete pure input for `plan_finalize_tick`.
#[derive(Debug, Clone, PartialEq)]
pub struct FinalizeTickInput {
    pub tick_id: i64,
    pub proposed_status: FinalizeTickStatus,
    pub proposed_exit_code: i64,
    pub started_at: String,
    pub finished_at: String,
    pub checks_deferred: Option<u64>,
    pub wake_failed: u64,
    /// `COUNT(*) FROM check_tasks WHERE needs_wake=1`; `None` when DB query failed.
    pub unnotified_tasks: Option<u64>,
    pub elapsed_sec: f64,
    pub error_msg: Option<String>,
    pub db_error: Option<String>,
    pub end_wake_skipped: bool,
}

/// Values written to the active `check_ticks` row (`WHERE id = tick_id`) on finalize.
///
/// Each `run_check_tick` invocation inserts an in-progress row (`status = 'running'`)
/// at tick start and updates that same row via `_finalize_tick` at tick end.
/// Lock-skipped ticks (`status = 'skipped'`) are recorded separately by glue
/// without passing through `plan_finalize_tick`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TickFinalizeUpdate {
    pub tick_id: i64,
    pub finished_at: String,
    pub status: FinalizeTickStatus,
    pub wake_failed: u64,
    pub unnotified_tasks: Option<u64>,
    pub checks_deferred: Option<u64>,
}

/// JSON result body returned by `run_check_tick` / `_finalize_tick`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FinalizeResultBody {
    pub tick_id: i64,
    pub status: FinalizeTickStatus,
    pub started_at: String,
    pub finished_at: String,
    pub wake_failed: u64,
    pub unnotified_tasks: Option<u64>,
    pub checks_deferred: Option<u64>,
    pub error: Option<String>,
}

/// X1 OTel recording point emitted by finalize (`cue.tick.runs` + `cue.tick.duration`).
#[derive(Debug, Clone, PartialEq)]
pub struct TickOtelPoint {
    pub status: FinalizeTickStatus,
    pub duration_sec: f64,
}

/// Complete output of `plan_finalize_tick`.
#[derive(Debug, Clone, PartialEq)]
pub struct FinalizeTickDecision {
    /// Finalization update to apply (`WHERE id = tick_id`) to the active
    /// `check_ticks` row started (`status = 'running'`) at the beginning of this
    /// `run_check_tick` invocation, or `None` when `db_error` is `Some` (DB
    /// update failed and must not be applied).
    pub tick_update: Option<TickFinalizeUpdate>,
    pub result_body: FinalizeResultBody,
    pub exit_code: i64,
    pub end_wake_truncated: bool,
    pub otel: TickOtelPoint,
}

/// Snapshot row from `check_runs` for prune selection (`id`, `tick_id`, `started_at`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PruneRunRow {
    pub id: i64,
    pub tick_id: i64,
    pub started_at: String,
}

/// Snapshot row from `check_ticks` for prune selection (`id`, `started_at`, `has_runs`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PruneTickRow {
    pub id: i64,
    pub started_at: String,
    pub has_runs: bool,
}

/// One batch of IDs selected for deletion by `select_prune_targets`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PruneBatchSelection {
    pub run_ids: Vec<i64>,
    pub tick_ids: Vec<i64>,
}

/// Snapshot row from `check_tasks` for `event_keys` lookup.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EventKeyTaskRow {
    pub check_name: String,
    pub kind: String,
    pub dedup_key: String,
}

/// Result of `aggregate_event_keys`, distinguishing missing table from empty result.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EventKeysResult {
    pub table_present: bool,
    pub keys: Vec<String>,
}

/// Snapshot row from `checks` for `check_list_data`.
#[derive(Debug, Clone, PartialEq)]
pub struct CheckListRow {
    pub name: String,
    pub enabled: bool,
    pub interval: f64,
    pub command: String,
    pub skill: String,
    pub timeout: f64,
    pub fault_threshold: i64,
    pub fault_count: i64,
    pub toml_order: i64,
}

/// Snapshot row from `check_runs` for `check_list_data`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CheckRunSummaryRow {
    pub id: i64,
    pub check_name: String,
    pub started_at: String,
    pub finished_at: String,
    pub exit_code: Option<i64>,
    pub outcome: String,
}

/// Latest `check_runs` summary attached to a `CheckListItem`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LatestCheckRun {
    pub started_at: String,
    pub finished_at: String,
    pub exit_code: Option<i64>,
    pub outcome: String,
}

/// Public item returned by `aggregate_check_list`.
#[derive(Debug, Clone, PartialEq)]
pub struct CheckListItem {
    pub name: String,
    pub enabled: bool,
    pub interval: f64,
    pub command: String,
    pub skill: String,
    pub timeout: f64,
    pub fault_threshold: i64,
    pub last_run: Option<LatestCheckRun>,
    /// Populated only when `include_diagnostics == true`.
    pub fault_count: Option<i64>,
}

/// Result of `aggregate_check_list`.
#[derive(Debug, Clone, PartialEq)]
pub struct CheckListData {
    pub table_present: bool,
    pub checks: Vec<CheckListItem>,
}

/// Snapshot row from `check_ticks` for `check_status_data`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StatusTickRow {
    pub id: i64,
    pub started_at: String,
    pub finished_at: Option<String>,
    pub status: String,
    pub wake_failed: u64,
    pub unnotified_tasks: u64,
    pub checks_deferred: Option<u64>,
    /// `None` when the legacy `check_ticks` table omits `wake_disabled` (maps to `0`).
    pub wake_disabled: Option<i64>,
}

/// Snapshot row from `check_runs` for `check_status_data`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StatusRunRow {
    pub started_at: String,
    pub events_deferred: Option<u64>,
}

/// Snapshot row from `checks` for `check_status_data`.
#[derive(Debug, Clone, PartialEq)]
pub struct StatusCheckRow {
    pub name: String,
    pub enabled: bool,
    pub interval: f64,
    pub last_started: Option<String>,
    pub last_actual_started_at: Option<String>,
    pub last_outcome: Option<String>,
}

/// Complete snapshot input for `aggregate_check_status`.
#[derive(Debug, Clone, PartialEq)]
pub struct CheckStatusInput<'a> {
    pub now_ts: f64,
    pub limit: i64,
    /// `None` when `check_ticks` table is absent.
    pub check_ticks: Option<&'a [StatusTickRow]>,
    /// `None` when `check_tasks` table is absent (maps to `0`).
    pub unnotified_tasks: Option<u64>,
    /// `None` when `check_runs` table is absent.
    pub check_runs: Option<&'a [StatusRunRow]>,
    /// `None` when `checks` table is absent.
    pub checks: Option<&'a [StatusCheckRow]>,
}

/// Recent tick entry in `CheckStatusData`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StatusRecentTick {
    pub id: i64,
    pub started_at: String,
    pub finished_at: Option<String>,
    pub status: String,
    pub wake_failed: u64,
    pub unnotified_tasks: u64,
    pub checks_deferred: Option<u64>,
    pub wake_disabled: i64,
}

/// 24-hour deferred tick summary in `CheckStatusData`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ChecksDeferredSummary {
    pub total: u64,
    pub ticks: usize,
}

/// Optional pre-aggregated `check_ticks` summary computed by SQL so the glue
/// only has to transfer the most recent `limit` tick rows (M9).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StatusTickSummary {
    pub last_ok_tick_at: Option<String>,
    pub running_leftover_count: usize,
    pub running_in_progress_count: usize,
    pub last_completed_wake_failed: Option<u64>,
    pub checks_deferred_24h: ChecksDeferredSummary,
}

/// Complete output of `aggregate_check_status`, matching `app.py::check_status_data`.
#[derive(Debug, Clone, PartialEq)]
pub struct CheckStatusData {
    pub last_ok_tick_at: Option<String>,
    pub recent_ticks: Vec<StatusRecentTick>,
    pub running_leftover_count: usize,
    pub running_in_progress_count: usize,
    pub unnotified_tasks: u64,
    pub last_completed_wake_failed: Option<u64>,
    pub checks_deferred_24h: ChecksDeferredSummary,
    pub events_deferred_24h: u64,
    pub max_overdue_sec: f64,
    pub max_overdue_check: Option<String>,
}

/// Errors returned when C12 inputs violate invariants (fail-closed).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FinalizeError {
    InvalidTimestamp(TimestampError),
    NonFiniteNumber { field: &'static str },
    TimestampOutOfRange { field: &'static str },
    InconsistentFinalizeState { detail: &'static str },
    InconsistentPruneState { tick_id: i64, detail: &'static str },
    InvalidBatchSize { value: usize },
    InvalidCheckName { detail: &'static str },
    InvalidCheckRow { name: String, detail: &'static str },
    InvalidTickRow { id: i64, detail: &'static str },
    DuplicateId { entity: &'static str, id: i64 },
    DuplicateCheckName { name: String },
}

impl FinalizeError {
    pub fn code(&self) -> &'static str {
        match self {
            FinalizeError::InvalidTimestamp(_) => "invalid_timestamp",
            _ => "invalid_request",
        }
    }
}

impl From<TimestampError> for FinalizeError {
    fn from(value: TimestampError) -> Self {
        Self::InvalidTimestamp(value)
    }
}

impl fmt::Display for FinalizeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            FinalizeError::InvalidTimestamp(err) => err.fmt(f),
            FinalizeError::NonFiniteNumber { field } => {
                write!(f, "non-finite number for field {field:?}")
            }
            FinalizeError::TimestampOutOfRange { field } => {
                write!(f, "timestamp out of UTC datetime range for field {field:?}")
            }
            FinalizeError::InconsistentFinalizeState { detail } => {
                write!(f, "inconsistent finalize state: {detail}")
            }
            FinalizeError::InconsistentPruneState { tick_id, detail } => {
                write!(f, "inconsistent prune state for tick_id {tick_id}: {detail}")
            }
            FinalizeError::InvalidBatchSize { value } => {
                write!(f, "batch_size must be >= 1, got {value}")
            }
            FinalizeError::InvalidCheckName { detail } => {
                write!(f, "invalid check_name: {detail}")
            }
            FinalizeError::InvalidCheckRow { name, detail } => {
                write!(f, "invalid check row {name:?}: {detail}")
            }
            FinalizeError::InvalidTickRow { id, detail } => {
                write!(f, "invalid tick row {id}: {detail}")
            }
            FinalizeError::DuplicateId { entity, id } => {
                write!(f, "duplicate {entity} id {id}")
            }
            FinalizeError::DuplicateCheckName { name } => {
                write!(f, "duplicate check name {name:?}")
            }
        }
    }
}

impl std::error::Error for FinalizeError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            FinalizeError::InvalidTimestamp(err) => Some(err),
            _ => None,
        }
    }
}

/// Compute the bucket index in `OTEL_DURATION_BUCKETS` (0..=10) matching
/// `app.py::_OTelMetricsBatch.record_histogram`.
pub fn otel_duration_bucket_index(duration_sec: f64) -> Option<usize> {
    if !duration_sec.is_finite() {
        return None;
    }
    let val = duration_sec.max(0.0);
    for (idx, &bound) in OTEL_DURATION_BUCKETS.iter().enumerate() {
        if val <= bound {
            return Some(idx);
        }
    }
    Some(OTEL_DURATION_BUCKETS.len())
}

/// Plan tick finalization (`_finalize_tick` in `app.py`), including DB-error
/// fallback, `end_wake_truncated`, and the X1 OTel recording point.
///
/// Enforces `(proposed_status, proposed_exit_code)` consistency (`ok`/`aborted`
/// require `0`; `config_error`/`failed` require `1`). When `db_error` is
/// `Some`, `tick_update` is `None` (no DB update may be applied) while
/// `result_body`, `exit_code`, and `otel` reflect the post-fallback outcome.
pub fn plan_finalize_tick(input: &FinalizeTickInput) -> Result<FinalizeTickDecision, FinalizeError> {
    if !input.elapsed_sec.is_finite() {
        return Err(FinalizeError::NonFiniteNumber {
            field: "elapsed_sec",
        });
    }
    let expected_exit_code = match input.proposed_status {
        FinalizeTickStatus::Ok | FinalizeTickStatus::Aborted => 0,
        FinalizeTickStatus::ConfigError | FinalizeTickStatus::Failed => 1,
    };
    if input.proposed_exit_code != expected_exit_code {
        return Err(FinalizeError::InconsistentFinalizeState {
            detail: "proposed_exit_code does not match proposed_status (ok/aborted require 0; config_error/failed require 1)",
        });
    }
    parse_iso_ts(&input.started_at)?;
    parse_iso_ts(&input.finished_at)?;
    if input.db_error.is_none() && input.unnotified_tasks.is_none() {
        return Err(FinalizeError::InconsistentFinalizeState {
            detail: "unnotified_tasks cannot be None when db_error is None",
        });
    }

    let mut result_status = input.proposed_status;
    let mut result_exit_code = input.proposed_exit_code;
    let mut result_error = input.error_msg.clone();

    if let Some(ref db_err) = input.db_error {
        if result_status != FinalizeTickStatus::ConfigError {
            result_status = FinalizeTickStatus::Failed;
            result_exit_code = 1;
        }
        if result_error.is_none() {
            result_error = Some(db_err.clone());
        }
    }

    let tick_update = if input.db_error.is_none() {
        Some(TickFinalizeUpdate {
            tick_id: input.tick_id,
            finished_at: input.finished_at.clone(),
            status: input.proposed_status,
            wake_failed: input.wake_failed,
            unnotified_tasks: input.unnotified_tasks,
            checks_deferred: input.checks_deferred,
        })
    } else {
        None
    };

    let end_wake_truncated =
        input.end_wake_skipped && input.unnotified_tasks.is_none_or(|count| count > 0);
    let duration_sec = input.elapsed_sec.max(0.0);

    Ok(FinalizeTickDecision {
        tick_update,
        result_body: FinalizeResultBody {
            tick_id: input.tick_id,
            status: result_status,
            started_at: input.started_at.clone(),
            finished_at: input.finished_at.clone(),
            wake_failed: input.wake_failed,
            unnotified_tasks: input.unnotified_tasks,
            checks_deferred: input.checks_deferred,
            error: result_error,
        },
        exit_code: result_exit_code,
        end_wake_truncated,
        otel: TickOtelPoint {
            status: result_status,
            duration_sec,
        },
    })
}

/// Select one batch of expired `check_runs` and `check_ticks` IDs to prune.
///
/// Mirrors `app.py::prune_check_history`:
/// - Phase 1 (`runs`): `started_at < cutoff_at` ordered by `id ASC` up to
///   `batch_size`. Glue drains all expired `check_runs` batches first.
/// - Phase 2 (`ticks`): `started_at < cutoff_at && id != current_tick_id && !has_runs`
///   ordered by `id ASC` up to `batch_size`.
///
/// Two-phase snapshot contract:
/// - `PruneTickRow::has_runs` must be sampled **after** expired `check_runs`
///   are deleted (Phase 2), or reflect the DB state once `run_ids` in this
///   batch are deleted.
/// - Any run in `runs` **not** selected into `run_ids` (either non-expired
///   `started_at >= cutoff_at`, or expired beyond `batch_size`) will remain
///   in `check_runs` after this batch; if its parent `tick_id` appears in
///   `ticks` with `has_runs == false`, this function fails closed with
///   `FinalizeError::InconsistentPruneState`.
/// - Parents of runs included in this batch's `run_ids` are only permitted to
///   have `has_runs == false` under the precondition that glue deletes
///   `run_ids` (and `check_run_events`) before deleting `tick_ids`, matching
///   Python's "drain all `check_runs` batches -> select `check_ticks`"
///   semantics.
pub fn select_prune_targets(
    cutoff_at: &str,
    current_tick_id: i64,
    batch_size: usize,
    runs: &[PruneRunRow],
    ticks: &[PruneTickRow],
) -> Result<PruneBatchSelection, FinalizeError> {
    if batch_size == 0 {
        return Err(FinalizeError::InvalidBatchSize { value: batch_size });
    }
    let cutoff_ts = parse_iso_ts(cutoff_at)?;

    let mut seen_run_ids = HashSet::with_capacity(runs.len());
    let mut expired_run_ids = Vec::new();
    for run in runs {
        if !seen_run_ids.insert(run.id) {
            return Err(FinalizeError::DuplicateId {
                entity: "check_runs",
                id: run.id,
            });
        }
        let started_ts = parse_iso_ts(&run.started_at)?;
        if started_ts < cutoff_ts {
            expired_run_ids.push(run.id);
        }
    }
    expired_run_ids.sort_unstable();
    expired_run_ids.truncate(batch_size);

    let selected_run_ids: HashSet<i64> = expired_run_ids.iter().copied().collect();
    let remaining_run_tick_ids: HashSet<i64> = runs
        .iter()
        .filter(|run| !selected_run_ids.contains(&run.id))
        .map(|run| run.tick_id)
        .collect();

    let mut seen_tick_ids = HashSet::with_capacity(ticks.len());
    let mut expired_tick_ids = Vec::new();
    for tick in ticks {
        if !seen_tick_ids.insert(tick.id) {
            return Err(FinalizeError::DuplicateId {
                entity: "check_ticks",
                id: tick.id,
            });
        }
        let started_ts = parse_iso_ts(&tick.started_at)?;
        if remaining_run_tick_ids.contains(&tick.id) && !tick.has_runs {
            return Err(FinalizeError::InconsistentPruneState {
                tick_id: tick.id,
                detail: "tick has remaining runs not deleted in this batch but has_runs is false",
            });
        }
        if started_ts < cutoff_ts && tick.id != current_tick_id && !tick.has_runs {
            expired_tick_ids.push(tick.id);
        }
    }
    expired_tick_ids.sort_unstable();
    expired_tick_ids.truncate(batch_size);

    Ok(PruneBatchSelection {
        run_ids: expired_run_ids,
        tick_ids: expired_tick_ids,
    })
}

/// Deduplicate `keys` in order of first appearance and retain only keys present
/// in `check_tasks` with `(check_name, kind='event', dedup_key)`.
///
/// When `check_tasks` is `None` (table missing), returns `table_present = false`
/// and an empty `keys` list.
pub fn aggregate_event_keys(
    check_name: &str,
    keys: &[String],
    check_tasks: Option<&[EventKeyTaskRow]>,
) -> Result<EventKeysResult, FinalizeError> {
    if !is_non_blank_no_nul(check_name) {
        return Err(FinalizeError::InvalidCheckName {
            detail: "check_name must contain non-whitespace characters without NUL",
        });
    }

    let Some(rows) = check_tasks else {
        return Ok(EventKeysResult {
            table_present: false,
            keys: Vec::new(),
        });
    };

    let present_keys: HashSet<&str> = rows
        .iter()
        .filter(|row| row.check_name == check_name && row.kind == "event")
        .map(|row| row.dedup_key.as_str())
        .collect();

    let mut seen = HashSet::with_capacity(keys.len());
    let mut confirmed = Vec::new();
    for key in keys {
        if seen.insert(key.as_str()) && present_keys.contains(key.as_str()) {
            confirmed.push(key.clone());
        }
    }

    Ok(EventKeysResult {
        table_present: true,
        keys: confirmed,
    })
}

/// Aggregate mirrored `checks` and latest `check_runs` into the `check_list_data`
/// payload (`enabled DESC, toml_order ASC, name ASC`).
///
/// Only `CHECK_LIST_FIELDS` + `last_run` are populated (`fault_count` only when
/// `include_diagnostics == true`).
pub fn aggregate_check_list(
    checks: Option<&[CheckListRow]>,
    check_runs: Option<&[CheckRunSummaryRow]>,
    include_diagnostics: bool,
) -> Result<CheckListData, FinalizeError> {
    let mut latest_runs: HashMap<&str, &CheckRunSummaryRow> = HashMap::new();
    if let Some(runs) = check_runs {
        let mut seen_run_ids = HashSet::with_capacity(runs.len());
        for run in runs {
            if !seen_run_ids.insert(run.id) {
                return Err(FinalizeError::DuplicateId {
                    entity: "check_runs",
                    id: run.id,
                });
            }
            parse_iso_ts(&run.started_at)?;
            parse_iso_ts(&run.finished_at)?;
            match latest_runs.get(run.check_name.as_str()) {
                Some(current) if current.id >= run.id => {}
                _ => {
                    latest_runs.insert(run.check_name.as_str(), run);
                }
            }
        }
    }

    let Some(check_rows) = checks else {
        return Ok(CheckListData {
            table_present: false,
            checks: Vec::new(),
        });
    };

    let mut seen_names = HashSet::with_capacity(check_rows.len());
    let mut sorted_checks: Vec<&CheckListRow> = Vec::with_capacity(check_rows.len());
    for row in check_rows {
        if !is_non_blank_no_nul(&row.name) {
            return Err(FinalizeError::InvalidCheckName {
                detail: "check name must contain non-whitespace characters without NUL",
            });
        }
        if !seen_names.insert(row.name.as_str()) {
            return Err(FinalizeError::DuplicateCheckName {
                name: row.name.clone(),
            });
        }
        if !row.interval.is_finite() {
            return Err(FinalizeError::NonFiniteNumber { field: "interval" });
        }
        if row.interval <= 0.0 {
            return Err(FinalizeError::InvalidCheckRow {
                name: row.name.clone(),
                detail: "interval must be > 0",
            });
        }
        if !row.timeout.is_finite() {
            return Err(FinalizeError::NonFiniteNumber { field: "timeout" });
        }
        if row.timeout <= 0.0 {
            return Err(FinalizeError::InvalidCheckRow {
                name: row.name.clone(),
                detail: "timeout must be > 0",
            });
        }
        if row.toml_order < 0 {
            return Err(FinalizeError::InvalidCheckRow {
                name: row.name.clone(),
                detail: "toml_order must be >= 0",
            });
        }
        if row.fault_threshold < 1 {
            return Err(FinalizeError::InvalidCheckRow {
                name: row.name.clone(),
                detail: "fault_threshold must be >= 1",
            });
        }
        if row.fault_count < 0 {
            return Err(FinalizeError::InvalidCheckRow {
                name: row.name.clone(),
                detail: "fault_count must be >= 0",
            });
        }
        sorted_checks.push(row);
    }

    sorted_checks.sort_by(|a, b| {
        b.enabled
            .cmp(&a.enabled)
            .then_with(|| a.toml_order.cmp(&b.toml_order))
            .then_with(|| a.name.cmp(&b.name))
    });

    let items = sorted_checks
        .into_iter()
        .map(|row| {
            let last_run = latest_runs.get(row.name.as_str()).map(|run| LatestCheckRun {
                started_at: run.started_at.clone(),
                finished_at: run.finished_at.clone(),
                exit_code: run.exit_code,
                outcome: run.outcome.clone(),
            });
            CheckListItem {
                name: row.name.clone(),
                enabled: row.enabled,
                interval: row.interval,
                command: row.command.clone(),
                skill: row.skill.clone(),
                timeout: row.timeout,
                fault_threshold: row.fault_threshold,
                last_run,
                fault_count: if include_diagnostics {
                    Some(row.fault_count)
                } else {
                    None
                },
            }
        })
        .collect();

    Ok(CheckListData {
        table_present: true,
        checks: items,
    })
}

/// Round `value` to 3 decimal places with round-half-to-even, matching Python
/// `round(value, 3)` without binary intermediate `* 1000.0` double rounding.
fn round_3_ties_even(value: f64) -> f64 {
    if !value.is_finite() || value.abs() >= 9_007_199_254_740_992.0 {
        return value + 0.0;
    }
    format!("{value:.3}")
        .parse::<f64>()
        .expect("formatted finite f64 parses back as f64")
        + 0.0
}

/// Round an epoch-second timestamp to total UTC microseconds using ties-to-even,
/// matching CPython's `datetime.fromtimestamp(ts, timezone.utc)` in `_iso_utc`.
fn round_ts_total_micros_ties_even(ts: f64) -> i64 {
    let int_part = ts.trunc();
    let frac_part = ts - int_part;
    let micros = (frac_part * 1_000_000.0).round_ties_even();
    (int_part as i64)
        .saturating_mul(1_000_000)
        .saturating_add(micros as i64)
}

/// Round an epoch-second timestamp to microsecond precision using ties-to-even,
/// matching CPython's `datetime.fromtimestamp(ts, timezone.utc)` in `_iso_utc`.
fn round_ts_micros_ties_even(ts: f64) -> f64 {
    crate::timestamp::total_micros_to_f64(round_ts_total_micros_ties_even(ts))
}

/// Aggregate check tick/run/task/check snapshots into `CheckStatusData`,
/// matching `app.py::check_status_data`.
pub fn aggregate_check_status(input: &CheckStatusInput<'_>) -> Result<CheckStatusData, FinalizeError> {
    aggregate_check_status_with_summary(input, None)
}

/// Aggregate check tick/run/task/check snapshots into `CheckStatusData`,
/// optionally consuming a SQL-computed `StatusTickSummary` while bounding
/// `check_ticks` to the recent `limit` rows.
pub fn aggregate_check_status_with_summary(
    input: &CheckStatusInput<'_>,
    tick_summary: Option<&StatusTickSummary>,
) -> Result<CheckStatusData, FinalizeError> {
    if !input.now_ts.is_finite() {
        return Err(FinalizeError::NonFiniteNumber { field: "now_ts" });
    }
    if input.now_ts < MIN_UTC_TIMESTAMP_SECONDS
        || input.now_ts >= MAX_UTC_TIMESTAMP_SECONDS_EXCLUSIVE
    {
        return Err(FinalizeError::TimestampOutOfRange { field: "now_ts" });
    }
    if tick_summary.is_some() && input.check_ticks.is_none() {
        return Err(FinalizeError::InconsistentFinalizeState {
            detail: "tick_summary provided while check_ticks is None",
        });
    }
    if let Some(summary) = tick_summary {
        if let Some(ref ts) = summary.last_ok_tick_at {
            parse_iso_ts(ts)?;
        }
        if summary.running_in_progress_count > 1 {
            return Err(FinalizeError::InconsistentFinalizeState {
                detail: "running_in_progress_count must be 0 or 1",
            });
        }
        if (summary.checks_deferred_24h.ticks == 0 && summary.checks_deferred_24h.total > 0)
            || (summary.checks_deferred_24h.ticks > 0
                && summary.checks_deferred_24h.total < summary.checks_deferred_24h.ticks as u64)
        {
            return Err(FinalizeError::InconsistentFinalizeState {
                detail: "checks_deferred_24h total and ticks are inconsistent",
            });
        }
    }

    let cutoff_ts = round_ts_micros_ties_even(input.now_ts - STATUS_RECENT_WINDOW_SECONDS);
    // Assumes a 64-bit target (`usize::BITS >= 64`) so `input.limit.max(1)`
    // (`1..=i64::MAX`) converts losslessly to `usize` without wrapping.
    let effective_limit = input.limit.max(1) as usize;

    let mut out = CheckStatusData {
        last_ok_tick_at: None,
        recent_ticks: Vec::new(),
        running_leftover_count: 0,
        running_in_progress_count: 0,
        unnotified_tasks: input.unnotified_tasks.unwrap_or(0),
        last_completed_wake_failed: None,
        checks_deferred_24h: ChecksDeferredSummary { total: 0, ticks: 0 },
        events_deferred_24h: 0,
        max_overdue_sec: 0.0,
        max_overdue_check: None,
    };

    if let Some(ticks) = input.check_ticks {
        let mut seen_tick_ids = HashSet::with_capacity(ticks.len());
        let mut parsed_ticks: Vec<(&StatusTickRow, f64)> = Vec::with_capacity(ticks.len());
        for tick in ticks {
            if !seen_tick_ids.insert(tick.id) {
                return Err(FinalizeError::DuplicateId {
                    entity: "check_ticks",
                    id: tick.id,
                });
            }
            if !matches!(
                tick.status.as_str(),
                "running" | "skipped" | "ok" | "aborted" | "config_error" | "failed"
            ) {
                return Err(FinalizeError::InvalidTickRow {
                    id: tick.id,
                    detail: "status must be one of running, skipped, ok, aborted, config_error, failed",
                });
            }
            if let Some(wake_disabled) = tick.wake_disabled {
                if wake_disabled != 0 && wake_disabled != 1 {
                    return Err(FinalizeError::InvalidTickRow {
                        id: tick.id,
                        detail: "wake_disabled must be 0 or 1",
                    });
                }
            }
            let started_ts = parse_iso_ts(&tick.started_at)?;
            if let Some(ref finished_at) = tick.finished_at {
                parse_iso_ts(finished_at)?;
            }
            parsed_ticks.push((tick, started_ts));
        }

        // recent_ticks: ORDER BY id DESC LIMIT max(1, limit), then reversed to ASC
        let mut desc_ticks: Vec<&StatusTickRow> = parsed_ticks.iter().map(|(t, _)| *t).collect();
        desc_ticks.sort_by_key(|t| Reverse(t.id));
        desc_ticks.truncate(effective_limit);
        desc_ticks.reverse();
        out.recent_ticks = desc_ticks
            .into_iter()
            .map(|t| StatusRecentTick {
                id: t.id,
                started_at: t.started_at.clone(),
                finished_at: t.finished_at.clone(),
                status: t.status.clone(),
                wake_failed: t.wake_failed,
                unnotified_tasks: t.unnotified_tasks,
                checks_deferred: t.checks_deferred,
                wake_disabled: t.wake_disabled.unwrap_or(0),
            })
            .collect();

        if let Some(summary) = tick_summary {
            if parsed_ticks.is_empty() {
                if summary.last_ok_tick_at.is_some()
                    || summary.running_leftover_count > 0
                    || summary.running_in_progress_count > 0
                    || summary.last_completed_wake_failed.is_some()
                    || summary.checks_deferred_24h.total > 0
                    || summary.checks_deferred_24h.ticks > 0
                {
                    return Err(FinalizeError::InconsistentFinalizeState {
                        detail: "tick_summary must be empty when check_ticks is empty",
                    });
                }
            } else {
                if let Some((latest_holder, _)) = parsed_ticks
                    .iter()
                    .filter(|(t, _)| t.status != "skipped")
                    .max_by_key(|(t, _)| t.id)
                {
                    let expected_in_progress = usize::from(latest_holder.status == "running");
                    if summary.running_in_progress_count != expected_in_progress {
                        return Err(FinalizeError::InconsistentFinalizeState {
                            detail: "tick_summary.running_in_progress_count contradicts check_ticks",
                        });
                    }
                    let leftover_in_ticks = parsed_ticks
                        .iter()
                        .filter(|(t, _)| t.status == "running" && t.id < latest_holder.id)
                        .count();
                    if summary.running_leftover_count < leftover_in_ticks {
                        return Err(FinalizeError::InconsistentFinalizeState {
                            detail: "tick_summary.running_leftover_count is less than leftover running ticks in check_ticks",
                        });
                    }
                }
                if parsed_ticks.iter().any(|(t, _)| t.status == "ok")
                    && summary.last_ok_tick_at.is_none()
                {
                    return Err(FinalizeError::InconsistentFinalizeState {
                        detail: "tick_summary.last_ok_tick_at cannot be null when check_ticks contains an ok tick",
                    });
                }
                if parsed_ticks.iter().any(|(t, _)| {
                    matches!(
                        t.status.as_str(),
                        "ok" | "aborted" | "config_error" | "failed"
                    )
                }) && summary.last_completed_wake_failed.is_none()
                {
                    return Err(FinalizeError::InconsistentFinalizeState {
                        detail: "tick_summary.last_completed_wake_failed cannot be null when check_ticks contains a completed tick",
                    });
                }
                // The glue layer computes `tick_summary.checks_deferred_24h`
                // with the same numeric (epoch) cutoff used here.
                let mut deferred_total_in_ticks = 0u64;
                let mut deferred_ticks_in_ticks = 0usize;
                for (tick, started_ts) in &parsed_ticks {
                    if *started_ts >= cutoff_ts {
                        if let Some(deferred) = tick.checks_deferred {
                            deferred_total_in_ticks =
                                deferred_total_in_ticks.saturating_add(deferred);
                            if deferred > 0 {
                                deferred_ticks_in_ticks += 1;
                            }
                        }
                    }
                }
                if summary.checks_deferred_24h.total < deferred_total_in_ticks
                    || summary.checks_deferred_24h.ticks < deferred_ticks_in_ticks
                {
                    return Err(FinalizeError::InconsistentFinalizeState {
                        detail: "tick_summary.checks_deferred_24h is less than deferred counts in check_ticks",
                    });
                }
                let total_rem = summary.checks_deferred_24h.total - deferred_total_in_ticks;
                let ticks_rem = summary.checks_deferred_24h.ticks - deferred_ticks_in_ticks;
                if (ticks_rem == 0 && total_rem > 0)
                    || (ticks_rem > 0 && total_rem < ticks_rem as u64)
                {
                    return Err(FinalizeError::InconsistentFinalizeState {
                        detail: "tick_summary.checks_deferred_24h remainder is inconsistent with omitted ticks",
                    });
                }
            }
            out.last_ok_tick_at = summary.last_ok_tick_at.clone();
            out.running_leftover_count = summary.running_leftover_count;
            out.running_in_progress_count = summary.running_in_progress_count;
            out.last_completed_wake_failed = summary.last_completed_wake_failed;
            out.checks_deferred_24h = summary.checks_deferred_24h;
        } else {
            // last_ok_tick_at: COALESCE(finished_at, started_at) of max id where status='ok'
            if let Some((ok_tick, _)) = parsed_ticks
                .iter()
                .filter(|(t, _)| t.status == "ok")
                .max_by_key(|(t, _)| t.id)
            {
                out.last_ok_tick_at = Some(
                    ok_tick
                        .finished_at
                        .clone()
                        .unwrap_or_else(|| ok_tick.started_at.clone()),
                );
            }

            // running_leftover_count / running_in_progress_count relative to max id where status != 'skipped'
            if let Some((latest_holder, _)) = parsed_ticks
                .iter()
                .filter(|(t, _)| t.status != "skipped")
                .max_by_key(|(t, _)| t.id)
            {
                out.running_leftover_count = parsed_ticks
                    .iter()
                    .filter(|(t, _)| t.status == "running" && t.id < latest_holder.id)
                    .count();
                out.running_in_progress_count = usize::from(latest_holder.status == "running");
            }

            // last_completed_wake_failed: max id where status in ('ok', 'aborted', 'config_error', 'failed')
            if let Some((completed, _)) = parsed_ticks
                .iter()
                .filter(|(t, _)| {
                    matches!(
                        t.status.as_str(),
                        "ok" | "aborted" | "config_error" | "failed"
                    )
                })
                .max_by_key(|(t, _)| t.id)
            {
                out.last_completed_wake_failed = Some(completed.wake_failed);
            }

            // checks_deferred_24h: started_at >= cutoff AND checks_deferred IS NOT NULL
            for (tick, started_ts) in &parsed_ticks {
                if *started_ts >= cutoff_ts {
                    if let Some(deferred) = tick.checks_deferred {
                        out.checks_deferred_24h.total =
                            out.checks_deferred_24h.total.saturating_add(deferred);
                        if deferred > 0 {
                            out.checks_deferred_24h.ticks += 1;
                        }
                    }
                }
            }
        }
    }

    if let Some(runs) = input.check_runs {
        let mut events_deferred_total = 0u64;
        for run in runs {
            let started_ts = parse_iso_ts(&run.started_at)?;
            if started_ts >= cutoff_ts {
                events_deferred_total =
                    events_deferred_total.saturating_add(run.events_deferred.unwrap_or(0));
            }
        }
        out.events_deferred_24h = events_deferred_total;
    }

    if let Some(checks) = input.checks {
        let mut seen_names = HashSet::with_capacity(checks.len());
        let mut max_overdue = 0.0_f64;
        let mut max_name: Option<String> = None;

        for chk in checks {
            if !is_non_blank_no_nul(&chk.name) {
                return Err(FinalizeError::InvalidCheckName {
                    detail: "check name must contain non-whitespace characters without NUL",
                });
            }
            if !seen_names.insert(chk.name.as_str()) {
                return Err(FinalizeError::DuplicateCheckName {
                    name: chk.name.clone(),
                });
            }
            if !chk.interval.is_finite() {
                return Err(FinalizeError::NonFiniteNumber { field: "interval" });
            }
            if chk.interval <= 0.0 {
                return Err(FinalizeError::InvalidCheckRow {
                    name: chk.name.clone(),
                    detail: "interval must be > 0",
                });
            }
            if !chk.enabled {
                continue;
            }
            let (Some(ref last_started), Some(ref last_actual), Some(ref last_outcome)) = (
                &chk.last_started,
                &chk.last_actual_started_at,
                &chk.last_outcome,
            ) else {
                continue;
            };
            let base_iso = if CHECK_SUCCESS_OUTCOMES.contains(&last_outcome.as_str()) {
                last_started
            } else {
                last_actual
            };
            let base_ts = parse_iso_ts(base_iso)?;
            let overdue = (input.now_ts - base_ts) - chk.interval;
            if overdue > max_overdue {
                max_overdue = overdue;
                max_name = Some(chk.name.clone());
            }
        }
        out.max_overdue_sec = round_3_ties_even(max_overdue);
        out.max_overdue_check = max_name;
    }

    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn iso(ts: i64) -> String {
        let days = ts.div_euclid(86_400);
        let rem = ts.rem_euclid(86_400);
        let hour = rem / 3600;
        let minute = (rem % 3600) / 60;
        let second = rem % 60;
        let z = days + 719_468;
        let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
        let doe = z - era * 146_097;
        let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
        let y = yoe + era * 400;
        let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
        let mp = (5 * doy + 2) / 153;
        let d = doy - (153 * mp + 2) / 5 + 1;
        let m = if mp < 10 { mp + 3 } else { mp - 9 };
        let year = if m <= 2 { y + 1 } else { y };
        format!("{year:04}-{m:02}-{d:02}T{hour:02}:{minute:02}:{second:02}.000000+00:00")
    }

    // Source: tests/test_checks.py :: test_end_of_tick_db_lock_wait_stays_within_tick_deadline,
    //   test_no_wake_suppresses_end_wake_budget_exhausted_warning,
    //   and tests/test_otel.py :: test_all_tick_exit_statuses_emit_tick_metrics,
    //   test_histogram_bucket_assignment_with_nonzero_durations
    #[test]
    fn c12_finalize_tick_normal_db_error_fallback_and_x1_otel() {
        let t0 = iso(1_700_000_000);
        let t1 = iso(1_700_000_007);

        // Normal ok tick
        let ok = plan_finalize_tick(&FinalizeTickInput {
            tick_id: 10,
            proposed_status: FinalizeTickStatus::Ok,
            proposed_exit_code: 0,
            started_at: t0.clone(),
            finished_at: t1.clone(),
            checks_deferred: Some(1),
            wake_failed: 0,
            unnotified_tasks: Some(0),
            elapsed_sec: 7.3,
            error_msg: None,
            db_error: None,
            end_wake_skipped: true,
        })
        .unwrap();
        assert_eq!(
            ok.tick_update,
            Some(TickFinalizeUpdate {
                tick_id: 10,
                finished_at: t1.clone(),
                status: FinalizeTickStatus::Ok,
                wake_failed: 0,
                unnotified_tasks: Some(0),
                checks_deferred: Some(1),
            })
        );
        assert_eq!(ok.exit_code, 0);
        assert_eq!(ok.result_body.status, FinalizeTickStatus::Ok);
        assert_eq!(ok.result_body.error, None);
        // end_wake_skipped with unnotified == 0 -> NOT truncated
        assert!(!ok.end_wake_truncated);
        assert_eq!(ok.otel.status, FinalizeTickStatus::Ok);
        assert!((ok.otel.duration_sec - 7.3).abs() < 1e-12);
        assert_eq!(otel_duration_bucket_index(ok.otel.duration_sec), Some(5));

        // end_wake_skipped with unnotified > 0 -> truncated
        let skipped_unnotified = plan_finalize_tick(&FinalizeTickInput {
            tick_id: 11,
            proposed_status: FinalizeTickStatus::Ok,
            proposed_exit_code: 0,
            started_at: t0.clone(),
            finished_at: t1.clone(),
            checks_deferred: Some(0),
            wake_failed: 0,
            unnotified_tasks: Some(1),
            elapsed_sec: -0.2,
            error_msg: None,
            db_error: None,
            end_wake_skipped: true,
        })
        .unwrap();
        assert!(skipped_unnotified.end_wake_truncated);
        assert_eq!(skipped_unnotified.otel.duration_sec, 0.0);

        // DB error when proposed_status='ok' -> falls back to status='failed', exit_code=1, unnotified=None
        // X1: OTel records result_status ('failed'), NOT proposed_status ('ok')
        let db_fail = plan_finalize_tick(&FinalizeTickInput {
            tick_id: 12,
            proposed_status: FinalizeTickStatus::Ok,
            proposed_exit_code: 0,
            started_at: t0.clone(),
            finished_at: t1.clone(),
            checks_deferred: Some(0),
            wake_failed: 1,
            unnotified_tasks: None,
            elapsed_sec: 1.5,
            error_msg: None,
            db_error: Some("database is locked".to_string()),
            end_wake_skipped: true,
        })
        .unwrap();
        assert_eq!(db_fail.tick_update, None);
        assert_eq!(db_fail.result_body.status, FinalizeTickStatus::Failed);
        assert_eq!(db_fail.exit_code, 1);
        assert_eq!(db_fail.result_body.unnotified_tasks, None);
        assert_eq!(
            db_fail.result_body.error.as_deref(),
            Some("database is locked")
        );
        assert!(db_fail.end_wake_truncated);
        assert_eq!(db_fail.otel.status, FinalizeTickStatus::Failed);

        // DB error when proposed_status='config_error' -> preserves 'config_error' and existing error_msg!
        let cfg_db_fail = plan_finalize_tick(&FinalizeTickInput {
            tick_id: 13,
            proposed_status: FinalizeTickStatus::ConfigError,
            proposed_exit_code: 1,
            started_at: t0,
            finished_at: t1,
            checks_deferred: None,
            wake_failed: 0,
            unnotified_tasks: None,
            elapsed_sec: 0.4,
            error_msg: Some("bad toml".to_string()),
            db_error: Some("database is locked".to_string()),
            end_wake_skipped: false,
        })
        .unwrap();
        assert_eq!(cfg_db_fail.tick_update, None);
        assert_eq!(
            cfg_db_fail.result_body.status,
            FinalizeTickStatus::ConfigError
        );
        assert_eq!(cfg_db_fail.exit_code, 1);
        assert_eq!(cfg_db_fail.result_body.error.as_deref(), Some("bad toml"));
        assert_eq!(cfg_db_fail.otel.status, FinalizeTickStatus::ConfigError);
    }

    // Source: tests/test_otel.py :: test_histogram_bucket_assignment_with_nonzero_durations
    #[test]
    fn c12_otel_duration_bucket_boundaries() {
        assert_eq!(otel_duration_bucket_index(0.1), Some(0));
        assert_eq!(otel_duration_bucket_index(0.3), Some(1));
        assert_eq!(otel_duration_bucket_index(0.5), Some(1));
        assert_eq!(otel_duration_bucket_index(7.0), Some(5));
        assert_eq!(otel_duration_bucket_index(300.0), Some(9));
        assert_eq!(otel_duration_bucket_index(301.0), Some(10));
        assert_eq!(otel_duration_bucket_index(-1.0), Some(0));
        assert_eq!(otel_duration_bucket_index(f64::NAN), None);
    }

    // The bounds are pinned against the shared series contract fixture
    // (tests/fixtures/otel_series_contract.json), which is also asserted
    // from the Python side in tests/test_otel_contract.py. A missing or
    // unreadable fixture fails the test (fail-closed): silently skipping
    // would defeat the pin. See docs/otel-series.md (#1034).
    #[test]
    fn otel_duration_buckets_match_series_contract() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../tests/fixtures/otel_series_contract.json"
        );
        let text = std::fs::read_to_string(path)
            .expect("series contract fixture must be readable");
        let doc: serde_json::Value =
            serde_json::from_str(&text).expect("series contract fixture must be valid JSON");
        assert_eq!(doc["version"].as_i64(), Some(1));
        let bounds: Vec<f64> = doc["duration_bounds_seconds"]
            .as_array()
            .expect("duration_bounds_seconds must be an array")
            .iter()
            .map(|v| v.as_f64().expect("bounds must be numbers"))
            .collect();
        assert_eq!(bounds, OTEL_DURATION_BUCKETS.to_vec());
    }

    // Source: tests/test_checks.py ::
    //   test_prune_30_days_and_cli_list_and_status_metrics,
    //   test_prune_preserves_parent_tick_of_retained_runs_until_runs_expire
    #[test]
    fn c12_prune_targets_boundary_batch_current_tick_and_retained_parent_tick() {
        let t_tick = 1_690_000_000;
        let t_cutoff_mid = t_tick + 30;
        let t_run = t_tick + 60;
        let t_cutoff_after = t_tick + 120;

        // 1) Cutoff between tick (t_tick) and its run (t_run): run is retained, so parent tick MUST NOT be pruned.
        let runs = vec![PruneRunRow {
            id: 50,
            tick_id: 10,
            started_at: iso(t_run),
        }];
        let ticks = vec![
            PruneTickRow {
                id: 10,
                started_at: iso(t_tick),
                has_runs: true,
            },
            PruneTickRow {
                id: 11,
                started_at: iso(t_cutoff_mid), // equal to cutoff -> NOT deleted (< cutoff)
                has_runs: false,
            },
            PruneTickRow {
                id: 12,
                started_at: iso(t_tick),
                has_runs: false,
            },
            PruneTickRow {
                id: 999_999,
                started_at: iso(t_tick), // current_tick_id -> NOT deleted
                has_runs: false,
            },
        ];
        let mid = select_prune_targets(
            &iso(t_cutoff_mid),
            999_999,
            CHECK_PRUNE_BATCH,
            &runs,
            &ticks,
        )
        .unwrap();
        assert!(mid.run_ids.is_empty());
        assert_eq!(mid.tick_ids, vec![12]);

        // 2) Cutoff after run: run is selected, and once parent tick has has_runs=false it is selected too.
        let after_runs = select_prune_targets(
            &iso(t_cutoff_after),
            999_999,
            CHECK_PRUNE_BATCH,
            &runs,
            &ticks,
        )
        .unwrap();
        assert_eq!(after_runs.run_ids, vec![50]);
        let ticks_after_run_delete = vec![PruneTickRow {
            id: 10,
            started_at: iso(t_tick),
            has_runs: false,
        }];
        let after_ticks = select_prune_targets(
            &iso(t_cutoff_after),
            999_999,
            CHECK_PRUNE_BATCH,
            &[],
            &ticks_after_run_delete,
        )
        .unwrap();
        assert_eq!(after_ticks.tick_ids, vec![10]);

        // 3) Batch size exactly 200 (and 205 rows -> 200 lowest IDs selected) for both runs and ticks
        let many_runs: Vec<PruneRunRow> = (1..=205)
            .rev()
            .map(|id| PruneRunRow {
                id,
                tick_id: 1,
                started_at: iso(t_tick),
            })
            .collect();
        let batched = select_prune_targets(
            &iso(t_cutoff_after),
            999_999,
            CHECK_PRUNE_BATCH,
            &many_runs,
            &[],
        )
        .unwrap();
        assert_eq!(batched.run_ids.len(), 200);
        assert_eq!(batched.run_ids[0], 1);
        assert_eq!(batched.run_ids[199], 200);

        let many_ticks: Vec<PruneTickRow> = (1..=205)
            .rev()
            .map(|id| PruneTickRow {
                id,
                started_at: iso(t_tick),
                has_runs: false,
            })
            .collect();
        let batched_ticks = select_prune_targets(
            &iso(t_cutoff_after),
            999_999,
            CHECK_PRUNE_BATCH,
            &[],
            &many_ticks,
        )
        .unwrap();
        assert_eq!(batched_ticks.tick_ids.len(), 200);
        assert_eq!(batched_ticks.tick_ids[0], 1);
        assert_eq!(batched_ticks.tick_ids[199], 200);

        // Unsorted tick IDs with smaller batch_size also sort ascending and truncate
        let small_ticks = vec![
            PruneTickRow { id: 30, started_at: iso(t_tick), has_runs: false },
            PruneTickRow { id: 10, started_at: iso(t_tick), has_runs: false },
            PruneTickRow { id: 40, started_at: iso(t_tick), has_runs: false },
            PruneTickRow { id: 20, started_at: iso(t_tick), has_runs: false },
        ];
        let small_batched =
            select_prune_targets(&iso(t_cutoff_after), 999_999, 3, &[], &small_ticks).unwrap();
        assert_eq!(small_batched.tick_ids, vec![10, 20, 30]);
    }

    // Source: tests/test_checks.py :: test_event_key_lookup_returns_only_confirmed_keys_in_order (L1310-1321)
    #[test]
    fn c12_event_keys_dedup_order_and_missing_table() {
        let tasks = vec![
            EventKeyTaskRow {
                check_name: "-recovery".to_string(),
                kind: "event".to_string(),
                dedup_key: "k00".to_string(),
            },
            EventKeyTaskRow {
                check_name: "-recovery".to_string(),
                kind: "event".to_string(),
                dedup_key: "k19".to_string(),
            },
            EventKeyTaskRow {
                check_name: "-recovery".to_string(),
                kind: "fault".to_string(),
                dedup_key: "k20".to_string(),
            },
        ];
        let keys = vec![
            "k19".to_string(),
            "k00".to_string(),
            "k20".to_string(),
            "k19".to_string(),
        ];
        let res = aggregate_event_keys("-recovery", &keys, Some(&tasks)).unwrap();
        assert!(res.table_present);
        assert_eq!(res.keys, vec!["k19", "k00"]);

        let other = aggregate_event_keys("other", &keys, Some(&tasks)).unwrap();
        assert!(other.table_present);
        assert!(other.keys.is_empty());

        let missing = aggregate_event_keys("-recovery", &keys, None).unwrap();
        assert!(!missing.table_present);
        assert!(missing.keys.is_empty());
    }

    // Source: tests/test_checks.py ::
    //   test_prune_30_days_and_cli_list_and_status_metrics,
    //   test_check_list_cli_keeps_fault_count_while_default_data_omits_it
    #[test]
    fn c12_check_list_ordering_diagnostics_and_missing_tables() {
        let checks = vec![
            CheckListRow {
                name: "disabled_chk".to_string(),
                enabled: false,
                interval: 60.0,
                command: "[\"scripts/ok.sh\"]".to_string(),
                skill: "s1".to_string(),
                timeout: 10.0,
                fault_threshold: 3,
                fault_count: 2,
                toml_order: 0,
            },
            CheckListRow {
                name: "b_chk".to_string(),
                enabled: true,
                interval: 60.0,
                command: "[\"scripts/ok.sh\"]".to_string(),
                skill: "s1".to_string(),
                timeout: 10.0,
                fault_threshold: 3,
                fault_count: 1,
                toml_order: 1,
            },
            CheckListRow {
                name: "a_chk".to_string(),
                enabled: true,
                interval: 300.0,
                command: "[\"scripts/ok.sh\"]".to_string(),
                skill: "s1".to_string(),
                timeout: 10.0,
                fault_threshold: 3,
                fault_count: 0,
                toml_order: 1,
            },
            CheckListRow {
                name: "z_early".to_string(),
                enabled: true,
                interval: 60.0,
                command: "[\"scripts/ok.sh\"]".to_string(),
                skill: "s1".to_string(),
                timeout: 10.0,
                fault_threshold: 3,
                fault_count: 0,
                toml_order: 0,
            },
        ];
        let runs = vec![
            CheckRunSummaryRow {
                id: 1,
                check_name: "a_chk".to_string(),
                started_at: iso(1_700_000_000),
                finished_at: iso(1_700_000_001),
                exit_code: Some(0),
                outcome: "ok_silent".to_string(),
            },
            CheckRunSummaryRow {
                id: 5,
                check_name: "a_chk".to_string(),
                started_at: iso(1_700_000_100),
                finished_at: iso(1_700_000_101),
                exit_code: Some(0),
                outcome: "fired".to_string(),
            },
            CheckRunSummaryRow {
                id: 2,
                check_name: "a_chk".to_string(),
                started_at: iso(1_700_000_050),
                finished_at: iso(1_700_000_051),
                exit_code: Some(0),
                outcome: "suppressed".to_string(),
            },
        ];

        let public = aggregate_check_list(Some(&checks), Some(&runs), false).unwrap();
        assert!(public.table_present);
        let names: Vec<&str> = public.checks.iter().map(|c| c.name.as_str()).collect();
        assert_eq!(names, vec!["z_early", "a_chk", "b_chk", "disabled_chk"]);
        assert_eq!(
            public.checks[1].last_run.as_ref().unwrap().outcome,
            "fired"
        );
        assert!(public.checks.iter().all(|c| c.fault_count.is_none()));

        let diag = aggregate_check_list(Some(&checks), None, true).unwrap();
        assert_eq!(diag.checks[0].fault_count, Some(0));
        assert_eq!(diag.checks[1].fault_count, Some(0));
        assert_eq!(diag.checks[2].fault_count, Some(1));
        assert!(diag.checks[0].last_run.is_none());

        let missing_tbl = aggregate_check_list(None, Some(&runs), false).unwrap();
        assert!(!missing_tbl.table_present);
        assert!(missing_tbl.checks.is_empty());
    }

    // Source: tests/test_checks.py ::
    //   test_prune_30_days_and_cli_list_and_status_metrics,
    //   test_tick_records_wake_disabled_and_exposes_in_recent_ticks,
    //   test_status_does_not_report_active_running_tick_as_abnormal_exit,
    //   test_ensure_check_schema_migrates_legacy_check_ticks_adding_wake_disabled
    #[test]
    fn c12_check_status_aggregation_boundaries_and_overdue() {
        let now = 1_700_000_500;
        let cutoff_24h = now - 86_400;
        let ticks = vec![
            StatusTickRow {
                id: 1,
                started_at: iso(cutoff_24h - 1), // outside 24h window
                finished_at: Some(iso(cutoff_24h)),
                status: "ok".to_string(),
                wake_failed: 2,
                unnotified_tasks: 0,
                checks_deferred: Some(99),
                wake_disabled: None, // legacy row -> 0
            },
            StatusTickRow {
                id: 2,
                started_at: iso(cutoff_24h), // exact 24h boundary -> included!
                finished_at: None,
                status: "running".to_string(), // leftover because id=4 is non-skipped
                wake_failed: 0,
                unnotified_tasks: 0,
                checks_deferred: Some(3),
                wake_disabled: Some(1),
            },
            StatusTickRow {
                id: 3,
                started_at: iso(now - 200),
                finished_at: Some(iso(now - 199)),
                status: "aborted".to_string(),
                wake_failed: 4,
                unnotified_tasks: 1,
                checks_deferred: Some(0), // total+=0, ticks does NOT increment
                wake_disabled: Some(0),
            },
            StatusTickRow {
                id: 4,
                started_at: iso(now - 100),
                finished_at: None,
                status: "running".to_string(), // active holder -> running_in_progress=1
                wake_failed: 0,
                unnotified_tasks: 0,
                checks_deferred: None,
                wake_disabled: Some(0),
            },
            StatusTickRow {
                id: 5,
                started_at: iso(now - 50),
                finished_at: Some(iso(now - 50)),
                status: "skipped".to_string(), // skipped does not clear active holder
                wake_failed: 0,
                unnotified_tasks: 0,
                checks_deferred: None,
                wake_disabled: Some(1),
            },
        ];
        let runs = vec![
            StatusRunRow {
                started_at: iso(cutoff_24h - 1),
                events_deferred: Some(50),
            },
            StatusRunRow {
                started_at: iso(cutoff_24h),
                events_deferred: Some(7),
            },
            StatusRunRow {
                started_at: iso(now - 100),
                events_deferred: None,
            },
        ];
        let checks = vec![
            // Success outcome uses last_started (now-500 -> overdue 500 - 300 = 200.0)
            StatusCheckRow {
                name: "active_chk".to_string(),
                enabled: true,
                interval: 300.0,
                last_started: Some(iso(now - 500)),
                last_actual_started_at: Some(iso(now - 350)),
                last_outcome: Some("ok_silent".to_string()),
            },
            // Failure outcome uses last_actual_started_at (now-250 -> overdue 250 - 60 = 190.0 < 200.0)
            StatusCheckRow {
                name: "fail_chk".to_string(),
                enabled: true,
                interval: 60.0,
                last_started: Some(iso(now - 500)),
                last_actual_started_at: Some(iso(now - 250)),
                last_outcome: Some("failed_exit".to_string()),
            },
            // Disabled check ignored even if very old
            StatusCheckRow {
                name: "disabled_chk".to_string(),
                enabled: false,
                interval: 60.0,
                last_started: Some(iso(now - 10_000)),
                last_actual_started_at: Some(iso(now - 10_000)),
                last_outcome: Some("ok_silent".to_string()),
            },
            // Missing history ignored
            StatusCheckRow {
                name: "nohist_chk".to_string(),
                enabled: true,
                interval: 60.0,
                last_started: None,
                last_actual_started_at: None,
                last_outcome: None,
            },
        ];

        // limit <= 0 -> max(1, limit) == 1
        let st_limit0 = aggregate_check_status(&CheckStatusInput {
            now_ts: now as f64,
            limit: 0,
            check_ticks: Some(&ticks),
            unnotified_tasks: Some(2),
            check_runs: Some(&runs),
            checks: Some(&checks),
        })
        .unwrap();
        assert_eq!(st_limit0.recent_ticks.len(), 1);
        assert_eq!(st_limit0.recent_ticks[0].id, 5);

        let st = aggregate_check_status(&CheckStatusInput {
            now_ts: now as f64,
            limit: 20,
            check_ticks: Some(&ticks),
            unnotified_tasks: Some(2),
            check_runs: Some(&runs),
            checks: Some(&checks),
        })
        .unwrap();
        assert_eq!(st.last_ok_tick_at, Some(iso(cutoff_24h)));
        assert_eq!(
            st.recent_ticks.iter().map(|t| t.id).collect::<Vec<_>>(),
            vec![1, 2, 3, 4, 5]
        );
        assert_eq!(st.recent_ticks[0].wake_disabled, 0);
        assert_eq!(st.recent_ticks[1].wake_disabled, 1);
        assert_eq!(st.running_leftover_count, 1);
        assert_eq!(st.running_in_progress_count, 1);
        assert_eq!(st.unnotified_tasks, 2);
        assert_eq!(st.last_completed_wake_failed, Some(4));
        assert_eq!(
            st.checks_deferred_24h,
            ChecksDeferredSummary { total: 3, ticks: 1 }
        );
        assert_eq!(st.events_deferred_24h, 7);
        assert_eq!(st.max_overdue_check.as_deref(), Some("active_chk"));
        assert_eq!(st.max_overdue_sec, 200.0);

        // Overdue <= 0 is not counted (returns 0.0 / None)
        let not_overdue = aggregate_check_status(&CheckStatusInput {
            now_ts: now as f64,
            limit: 20,
            check_ticks: None,
            unnotified_tasks: None,
            check_runs: None,
            checks: Some(&[StatusCheckRow {
                name: "on_time".to_string(),
                enabled: true,
                interval: 60.0,
                last_started: Some(iso(now - 60)),
                last_actual_started_at: Some(iso(now - 60)),
                last_outcome: Some("ok_silent".to_string()),
            }]),
        })
        .unwrap();
        assert_eq!(not_overdue.max_overdue_sec, 0.0);
        assert_eq!(not_overdue.max_overdue_check, None);
        assert_eq!(not_overdue.unnotified_tasks, 0);
        assert_eq!(not_overdue.running_leftover_count, 0);
        assert_eq!(not_overdue.running_in_progress_count, 0);
    }

    // Source: tests/test_otel.py :: test_all_tick_exit_statuses_emit_tick_metrics
    #[test]
    fn c12_all_tick_exit_statuses_emit_x1_otel_point() {
        let t0 = iso(1_700_000_000);
        let t1 = iso(1_700_000_001);
        for (status, exit_code) in [
            (FinalizeTickStatus::Ok, 0),
            (FinalizeTickStatus::Aborted, 0),
            (FinalizeTickStatus::ConfigError, 1),
            (FinalizeTickStatus::Failed, 1),
        ] {
            let dec = plan_finalize_tick(&FinalizeTickInput {
                tick_id: 1,
                proposed_status: status,
                proposed_exit_code: exit_code,
                started_at: t0.clone(),
                finished_at: t1.clone(),
                checks_deferred: Some(0),
                wake_failed: 0,
                unnotified_tasks: Some(0),
                elapsed_sec: 1.25,
                error_msg: None,
                db_error: None,
                end_wake_skipped: false,
            })
            .unwrap();
            assert_eq!(
                dec.tick_update,
                Some(TickFinalizeUpdate {
                    tick_id: 1,
                    finished_at: t1.clone(),
                    status,
                    wake_failed: 0,
                    unnotified_tasks: Some(0),
                    checks_deferred: Some(0),
                })
            );
            assert_eq!(dec.otel.status, status);
            assert_eq!(dec.otel.duration_sec, 1.25);
        }
    }

    // Source: tests/test_checks.py :: test_status_does_not_report_active_running_tick_as_abnormal_exit
    #[test]
    fn c12_status_active_running_tick_with_skipped_has_zero_leftover() {
        let now = 1_700_000_020;
        let ticks = vec![
            StatusTickRow {
                id: 1,
                started_at: iso(1_700_000_000),
                finished_at: None,
                status: "running".to_string(),
                wake_failed: 0,
                unnotified_tasks: 0,
                checks_deferred: None,
                wake_disabled: Some(0),
            },
            StatusTickRow {
                id: 2,
                started_at: iso(1_700_000_010),
                finished_at: Some(iso(1_700_000_010)),
                status: "skipped".to_string(),
                wake_failed: 0,
                unnotified_tasks: 0,
                checks_deferred: None,
                wake_disabled: Some(0),
            },
        ];
        let st = aggregate_check_status(&CheckStatusInput {
            now_ts: now as f64,
            limit: 20,
            check_ticks: Some(&ticks),
            unnotified_tasks: Some(0),
            check_runs: None,
            checks: None,
        })
        .unwrap();
        assert_eq!(st.running_leftover_count, 0);
        assert_eq!(st.running_in_progress_count, 1);
    }

    #[test]
    fn c12_max_overdue_base_selection_for_all_outcomes_tie_breaking_and_rounding() {
        let now = 1_700_000_500.0;
        // For every success outcome, last_started is used (overdue = 100 - 60 = 40.0),
        // NOT last_actual_started_at (which would give 400 - 60 = 340.0 if swapped).
        for outcome in CHECK_SUCCESS_OUTCOMES {
            let st = aggregate_check_status(&CheckStatusInput {
                now_ts: now,
                limit: 20,
                check_ticks: None,
                unnotified_tasks: None,
                check_runs: None,
                checks: Some(&[StatusCheckRow {
                    name: format!("ok_{outcome}"),
                    enabled: true,
                    interval: 60.0,
                    last_started: Some(iso(1_700_000_400)),
                    last_actual_started_at: Some(iso(1_700_000_100)),
                    last_outcome: Some(outcome.to_string()),
                }]),
            })
            .unwrap();
            assert_eq!(st.max_overdue_sec, 40.0, "outcome={outcome}");
        }

        // For failure outcomes, last_actual_started_at is used (overdue = 100 - 60 = 40.0),
        // NOT last_started (which would give 400 - 60 = 340.0 if swapped).
        for outcome in ["failed_exit", "failed_timeout", "failed_output"] {
            let st = aggregate_check_status(&CheckStatusInput {
                now_ts: now,
                limit: 20,
                check_ticks: None,
                unnotified_tasks: None,
                check_runs: None,
                checks: Some(&[StatusCheckRow {
                    name: format!("fail_{outcome}"),
                    enabled: true,
                    interval: 60.0,
                    last_started: Some(iso(1_700_000_100)),
                    last_actual_started_at: Some(iso(1_700_000_400)),
                    last_outcome: Some(outcome.to_string()),
                }]),
            })
            .unwrap();
            assert_eq!(st.max_overdue_sec, 40.0, "outcome={outcome}");
        }

        // Strict > keeps earlier check on tie; negative overdue is ignored.
        let tied = aggregate_check_status(&CheckStatusInput {
            now_ts: now,
            limit: 20,
            check_ticks: None,
            unnotified_tasks: None,
            check_runs: None,
            checks: Some(&[
                StatusCheckRow {
                    name: "neg".to_string(),
                    enabled: true,
                    interval: 600.0,
                    last_started: Some(iso(1_700_000_400)),
                    last_actual_started_at: Some(iso(1_700_000_400)),
                    last_outcome: Some("ok_silent".to_string()),
                },
                StatusCheckRow {
                    name: "first".to_string(),
                    enabled: true,
                    interval: 60.0,
                    last_started: Some(iso(1_700_000_400)),
                    last_actual_started_at: Some(iso(1_700_000_400)),
                    last_outcome: Some("ok_silent".to_string()),
                },
                StatusCheckRow {
                    name: "second".to_string(),
                    enabled: true,
                    interval: 60.0,
                    last_started: Some(iso(1_700_000_400)),
                    last_actual_started_at: Some(iso(1_700_000_400)),
                    last_outcome: Some("ok_silent".to_string()),
                },
            ]),
        })
        .unwrap();
        assert_eq!(tied.max_overdue_check.as_deref(), Some("first"));
        assert_eq!(tied.max_overdue_sec, 40.0);

        // Rounding to 3 decimal places with ties-to-even (matching Python round(x, 3))
        let rounded = aggregate_check_status(&CheckStatusInput {
            now_ts: 1_700_000_500.0016,
            limit: 20,
            check_ticks: None,
            unnotified_tasks: None,
            check_runs: None,
            checks: Some(&[StatusCheckRow {
                name: "r".to_string(),
                enabled: true,
                interval: 99.0,
                last_started: Some(iso(1_700_000_400)),
                last_actual_started_at: Some(iso(1_700_000_400)),
                last_outcome: Some("ok_silent".to_string()),
            }]),
        })
        .unwrap();
        assert_eq!(rounded.max_overdue_sec, 1.002);
        assert_eq!(round_3_ties_even(1.0005), 1.0);
        assert_eq!(round_3_ties_even(1.0015), 1.002);
        // F8(a): half-way values that previously failed due to binary intermediate `* 1000.0`
        assert_eq!(round_3_ties_even(0.0005), 0.001);
        assert_eq!(round_3_ties_even(0.0025), 0.003);
        assert_eq!(round_3_ties_even(0.0015), 0.002);
        assert_eq!(round_3_ties_even(0.0035), 0.004);
        assert_eq!(round_3_ties_even(1.0025), 1.002);
        assert_eq!(round_3_ties_even(2.675), 2.675);
        assert_eq!(round_3_ties_even(0.0004999999999999999), 0.0);

        // End-to-end via aggregate_check_status: overdue = 0.0005 -> 0.001, overdue = 0.0025 -> 0.003
        let half_0005 = aggregate_check_status(&CheckStatusInput {
            now_ts: 0.001,
            limit: 20,
            check_ticks: None,
            unnotified_tasks: None,
            check_runs: None,
            checks: Some(&[StatusCheckRow {
                name: "h1".to_string(),
                enabled: true,
                interval: 0.0005,
                last_started: Some("1970-01-01T00:00:00.000000+00:00".to_string()),
                last_actual_started_at: Some("1970-01-01T00:00:00.000000+00:00".to_string()),
                last_outcome: Some("ok_silent".to_string()),
            }]),
        })
        .unwrap();
        assert_eq!(half_0005.max_overdue_sec, 0.001);

        let half_0025 = aggregate_check_status(&CheckStatusInput {
            now_ts: 0.0035,
            limit: 20,
            check_ticks: None,
            unnotified_tasks: None,
            check_runs: None,
            checks: Some(&[StatusCheckRow {
                name: "h2".to_string(),
                enabled: true,
                interval: 0.001,
                last_started: Some("1970-01-01T00:00:00.000000+00:00".to_string()),
                last_actual_started_at: Some("1970-01-01T00:00:00.000000+00:00".to_string()),
                last_outcome: Some("ok_silent".to_string()),
            }]),
        })
        .unwrap();
        assert_eq!(half_0025.max_overdue_sec, 0.003);
    }

    #[test]
    fn c12_prune_exact_200_batch_and_microsecond_cutoff_boundary() {
        let cutoff = "2023-10-15T22:13:20.000000+00:00";
        let before_1us = "2023-10-15T22:13:19.999999+00:00";
        let runs: Vec<PruneRunRow> = (1..=200)
            .map(|id| PruneRunRow {
                id,
                tick_id: 1,
                started_at: if id == 200 {
                    cutoff.to_string()
                } else {
                    before_1us.to_string()
                },
            })
            .collect();
        let sel = select_prune_targets(cutoff, 999, CHECK_PRUNE_BATCH, &runs, &[]).unwrap();
        assert_eq!(sel.run_ids.len(), 199);
        assert!(!sel.run_ids.contains(&200));

        let exact_200: Vec<PruneRunRow> = (1..=200)
            .map(|id| PruneRunRow {
                id,
                tick_id: 1,
                started_at: before_1us.to_string(),
            })
            .collect();
        let sel200 =
            select_prune_targets(cutoff, 999, CHECK_PRUNE_BATCH, &exact_200, &[]).unwrap();
        assert_eq!(sel200.run_ids.len(), 200);
    }

    #[test]
    fn c12_rejects_invalid_inputs_fail_closed() {
        let t0 = iso(1_700_000_000);
        // Missing unnotified_tasks when db_error is None
        assert!(matches!(
            plan_finalize_tick(&FinalizeTickInput {
                tick_id: 1,
                proposed_status: FinalizeTickStatus::Ok,
                proposed_exit_code: 0,
                started_at: t0.clone(),
                finished_at: t0.clone(),
                checks_deferred: Some(0),
                wake_failed: 0,
                unnotified_tasks: None,
                elapsed_sec: 1.0,
                error_msg: None,
                db_error: None,
                end_wake_skipped: false,
            }),
            Err(FinalizeError::InconsistentFinalizeState { .. })
        ));

        // Non-finite elapsed_sec
        assert!(matches!(
            plan_finalize_tick(&FinalizeTickInput {
                tick_id: 1,
                proposed_status: FinalizeTickStatus::Ok,
                proposed_exit_code: 0,
                started_at: t0.clone(),
                finished_at: t0.clone(),
                checks_deferred: Some(0),
                wake_failed: 0,
                unnotified_tasks: Some(0),
                elapsed_sec: f64::NAN,
                error_msg: None,
                db_error: None,
                end_wake_skipped: false,
            }),
            Err(FinalizeError::NonFiniteNumber { field: "elapsed_sec" })
        ));

        // Zero batch_size in prune
        assert!(matches!(
            select_prune_targets(&t0, 1, 0, &[], &[]),
            Err(FinalizeError::InvalidBatchSize { value: 0 })
        ));

        // Invalid check_name in event_keys
        assert!(matches!(
            aggregate_event_keys("   ", &[], None),
            Err(FinalizeError::InvalidCheckName { .. })
        ));

        // Out-of-range now_ts in status
        assert!(matches!(
            aggregate_check_status(&CheckStatusInput {
                now_ts: 1e12,
                limit: 20,
                check_ticks: None,
                unnotified_tasks: None,
                check_runs: None,
                checks: None,
            }),
            Err(FinalizeError::TimestampOutOfRange { field: "now_ts" })
        ));
    }

    #[test]
    fn c12_f1_f7_rejects_invalid_check_tick_and_run_rows_fail_closed() {
        let now = 1_700_000_500.0;
        let t0 = iso(1_700_000_000);

        // F1: aggregate_check_status rejects interval <= 0.0 (including -1e306 overflow) and blank/NUL names,
        // even when enabled == false.
        for bad_interval in [-1e306, -1.0, 0.0, -0.0] {
            for enabled in [true, false] {
                assert!(matches!(
                    aggregate_check_status(&CheckStatusInput {
                        now_ts: now,
                        limit: 20,
                        check_ticks: None,
                        unnotified_tasks: None,
                        check_runs: None,
                        checks: Some(&[StatusCheckRow {
                            name: "c1".to_string(),
                            enabled,
                            interval: bad_interval,
                            last_started: Some(t0.clone()),
                            last_actual_started_at: Some(t0.clone()),
                            last_outcome: Some("ok_silent".to_string()),
                        }]),
                    }),
                    Err(FinalizeError::InvalidCheckRow { .. })
                ));
            }
        }
        for bad_name in ["", "   ", "a\0b"] {
            assert!(matches!(
                aggregate_check_status(&CheckStatusInput {
                    now_ts: now,
                    limit: 20,
                    check_ticks: None,
                    unnotified_tasks: None,
                    check_runs: None,
                    checks: Some(&[StatusCheckRow {
                        name: bad_name.to_string(),
                        enabled: false,
                        interval: 60.0,
                        last_started: None,
                        last_actual_started_at: None,
                        last_outcome: None,
                    }]),
                }),
                Err(FinalizeError::InvalidCheckName { .. })
            ));
        }

        // F1: CheckListRow validation (interval <= 0, timeout <= 0, toml_order < 0, blank/NUL name)
        let valid_list_row = CheckListRow {
            name: "c1".to_string(),
            enabled: true,
            interval: 60.0,
            command: "[]".to_string(),
            skill: "s1".to_string(),
            timeout: 10.0,
            fault_threshold: 3,
            fault_count: 0,
            toml_order: 0,
        };
        for bad_name in ["", " \t ", "c\01"] {
            let mut r = valid_list_row.clone();
            r.name = bad_name.to_string();
            assert!(matches!(
                aggregate_check_list(Some(&[r]), None, false),
                Err(FinalizeError::InvalidCheckName { .. })
            ));
        }
        for bad_interval in [0.0, -5.0] {
            let mut r = valid_list_row.clone();
            r.interval = bad_interval;
            assert!(matches!(
                aggregate_check_list(Some(&[r]), None, false),
                Err(FinalizeError::InvalidCheckRow { .. })
            ));
        }
        for bad_timeout in [0.0, -1.0] {
            let mut r = valid_list_row.clone();
            r.timeout = bad_timeout;
            assert!(matches!(
                aggregate_check_list(Some(&[r]), None, false),
                Err(FinalizeError::InvalidCheckRow { .. })
            ));
        }
        {
            let mut r = valid_list_row;
            r.toml_order = -1;
            assert!(matches!(
                aggregate_check_list(Some(&[r]), None, false),
                Err(FinalizeError::InvalidCheckRow { .. })
            ));
        }

        // F7: check_list validates duplicate run ids and timestamps even when checks is None
        let dup_runs = vec![
            CheckRunSummaryRow {
                id: 1,
                check_name: "c1".to_string(),
                started_at: t0.clone(),
                finished_at: t0.clone(),
                exit_code: Some(0),
                outcome: "ok_silent".to_string(),
            },
            CheckRunSummaryRow {
                id: 1,
                check_name: "c1".to_string(),
                started_at: t0.clone(),
                finished_at: t0.clone(),
                exit_code: Some(0),
                outcome: "ok_silent".to_string(),
            },
        ];
        assert!(matches!(
            aggregate_check_list(None, Some(&dup_runs), false),
            Err(FinalizeError::DuplicateId { entity: "check_runs", id: 1 })
        ));
        let bad_run_ts = vec![CheckRunSummaryRow {
            id: 1,
            check_name: "c1".to_string(),
            started_at: "not-ts".to_string(),
            finished_at: t0.clone(),
            exit_code: Some(0),
            outcome: "ok_silent".to_string(),
        }];
        assert!(matches!(
            aggregate_check_list(None, Some(&bad_run_ts), false),
            Err(FinalizeError::InvalidTimestamp(_))
        ));
        let bad_run_fin = vec![CheckRunSummaryRow {
            id: 1,
            check_name: "c1".to_string(),
            started_at: t0.clone(),
            finished_at: "not-ts".to_string(),
            exit_code: Some(0),
            outcome: "ok_silent".to_string(),
        }];
        assert!(matches!(
            aggregate_check_list(None, Some(&bad_run_fin), false),
            Err(FinalizeError::InvalidTimestamp(_))
        ));

        // F7: StatusTickRow.status restricted to 6 values; wake_disabled restricted to 0/1/None
        for bad_status in ["", "unknown", "OK"] {
            assert!(matches!(
                aggregate_check_status(&CheckStatusInput {
                    now_ts: now,
                    limit: 20,
                    check_ticks: Some(&[StatusTickRow {
                        id: 1,
                        started_at: t0.clone(),
                        finished_at: None,
                        status: bad_status.to_string(),
                        wake_failed: 0,
                        unnotified_tasks: 0,
                        checks_deferred: None,
                        wake_disabled: Some(0),
                    }]),
                    unnotified_tasks: None,
                    check_runs: None,
                    checks: None,
                }),
                Err(FinalizeError::InvalidTickRow { .. })
            ));
        }
        for bad_wd in [-1, 2, 99] {
            assert!(matches!(
                aggregate_check_status(&CheckStatusInput {
                    now_ts: now,
                    limit: 20,
                    check_ticks: Some(&[StatusTickRow {
                        id: 1,
                        started_at: t0.clone(),
                        finished_at: None,
                        status: "ok".to_string(),
                        wake_failed: 0,
                        unnotified_tasks: 0,
                        checks_deferred: None,
                        wake_disabled: Some(bad_wd),
                    }]),
                    unnotified_tasks: None,
                    check_runs: None,
                    checks: None,
                }),
                Err(FinalizeError::InvalidTickRow { .. })
            ));
        }
    }

    #[test]
    fn c12_f4_f6_f8_f9_prune_consistency_finalize_exit_cutoff_rounding_and_status_mutations() {
        let t_old = iso(1_690_000_000);
        let t_cutoff = iso(1_690_000_100);
        let t_retained = iso(1_690_000_200);

        // F4: retained run (not expired) with parent tick has_runs=false -> rejected
        assert!(matches!(
            select_prune_targets(
                &t_cutoff,
                999,
                200,
                &[PruneRunRow {
                    id: 1,
                    tick_id: 10,
                    started_at: t_retained,
                }],
                &[PruneTickRow {
                    id: 10,
                    started_at: t_old.clone(),
                    has_runs: false,
                }],
            ),
            Err(FinalizeError::InconsistentPruneState { tick_id: 10, .. })
        ));

        // F4: expired run NOT selected in this batch (batch_size=1) with parent tick has_runs=false -> rejected
        assert!(matches!(
            select_prune_targets(
                &t_cutoff,
                999,
                1,
                &[
                    PruneRunRow {
                        id: 1,
                        tick_id: 10,
                        started_at: t_old.clone(),
                    },
                    PruneRunRow {
                        id: 2,
                        tick_id: 20,
                        started_at: t_old.clone(),
                    },
                ],
                &[PruneTickRow {
                    id: 20,
                    started_at: t_old.clone(),
                    has_runs: false,
                }],
            ),
            Err(FinalizeError::InconsistentPruneState { tick_id: 20, .. })
        ));

        // F4: expired run IS in run_ids -> parent tick with has_runs=false is allowed under batch deletion order
        let single_batch = select_prune_targets(
            &t_cutoff,
            999,
            10,
            &[PruneRunRow {
                id: 1,
                tick_id: 10,
                started_at: t_old.clone(),
            }],
            &[PruneTickRow {
                id: 10,
                started_at: t_old.clone(),
                has_runs: false,
            }],
        )
        .unwrap();
        assert_eq!(single_batch.run_ids, vec![1]);
        assert_eq!(single_batch.tick_ids, vec![10]);

        // F6: (proposed_status, proposed_exit_code) mismatch rejected for all 4 statuses
        for (status, bad_exit) in [
            (FinalizeTickStatus::Ok, 1),
            (FinalizeTickStatus::Aborted, 1),
            (FinalizeTickStatus::ConfigError, 0),
            (FinalizeTickStatus::Failed, 0),
        ] {
            assert!(matches!(
                plan_finalize_tick(&FinalizeTickInput {
                    tick_id: 1,
                    proposed_status: status,
                    proposed_exit_code: bad_exit,
                    started_at: t_old.clone(),
                    finished_at: t_cutoff.clone(),
                    checks_deferred: Some(0),
                    wake_failed: 0,
                    unnotified_tasks: Some(0),
                    elapsed_sec: 1.0,
                    error_msg: None,
                    db_error: None,
                    end_wake_skipped: false,
                }),
                Err(FinalizeError::InconsistentFinalizeState { .. })
            ));
        }

        // F8(b): 24h cutoff rounds to microsecond precision like Python `_iso_utc`
        let boundary_iso = "2023-11-14T22:13:20.000000+00:00".to_string(); // 1_700_000_000.0
        let tick_boundary = StatusTickRow {
            id: 1,
            started_at: boundary_iso.clone(),
            finished_at: Some(boundary_iso.clone()),
            status: "ok".to_string(),
            wake_failed: 0,
            unnotified_tasks: 0,
            checks_deferred: Some(4),
            wake_disabled: Some(0),
        };
        let run_boundary = StatusRunRow {
            started_at: boundary_iso,
            events_deferred: Some(5),
        };
        // +0.0000004 rounds DOWN to .000000 -> boundary row included
        let st_down = aggregate_check_status(&CheckStatusInput {
            now_ts: 1_700_000_000.0 + 86_400.0 + 0.000_000_4,
            limit: 20,
            check_ticks: Some(std::slice::from_ref(&tick_boundary)),
            unnotified_tasks: Some(0),
            check_runs: Some(std::slice::from_ref(&run_boundary)),
            checks: None,
        })
        .unwrap();
        assert_eq!(st_down.checks_deferred_24h, ChecksDeferredSummary { total: 4, ticks: 1 });
        assert_eq!(st_down.events_deferred_24h, 5);

        // +0.0000007 rounds UP to .000001 -> boundary row excluded
        let st_up = aggregate_check_status(&CheckStatusInput {
            now_ts: 1_700_000_000.0 + 86_400.0 + 0.000_000_7,
            limit: 20,
            check_ticks: Some(&[tick_boundary]),
            unnotified_tasks: Some(0),
            check_runs: Some(&[run_boundary]),
            checks: None,
        })
        .unwrap();
        assert_eq!(st_up.checks_deferred_24h, ChecksDeferredSummary { total: 0, ticks: 0 });
        assert_eq!(st_up.events_deferred_24h, 0);

        // F9: last_ok_tick_at finished_at vs started_at fallback, and all 4 completed statuses in last_completed_wake_failed
        let st_ok_fallback = aggregate_check_status(&CheckStatusInput {
            now_ts: 1_700_000_500.0,
            limit: 20,
            check_ticks: Some(&[
                StatusTickRow {
                    id: 1,
                    started_at: iso(1_700_000_100),
                    finished_at: Some(iso(1_700_000_110)),
                    status: "ok".to_string(),
                    wake_failed: 1,
                    unnotified_tasks: 0,
                    checks_deferred: None,
                    wake_disabled: Some(0),
                },
                StatusTickRow {
                    id: 2,
                    started_at: iso(1_700_000_200),
                    finished_at: None, // falls back to started_at
                    status: "ok".to_string(),
                    wake_failed: 2,
                    unnotified_tasks: 0,
                    checks_deferred: None,
                    wake_disabled: Some(0),
                },
            ]),
            unnotified_tasks: Some(0),
            check_runs: None,
            checks: None,
        })
        .unwrap();
        assert_eq!(st_ok_fallback.last_ok_tick_at, Some(iso(1_700_000_200)));

        let st_ok_finished = aggregate_check_status(&CheckStatusInput {
            now_ts: 1_700_000_500.0,
            limit: 20,
            check_ticks: Some(&[StatusTickRow {
                id: 1,
                started_at: iso(1_700_000_100),
                finished_at: Some(iso(1_700_000_155)),
                status: "ok".to_string(),
                wake_failed: 3,
                unnotified_tasks: 0,
                checks_deferred: None,
                wake_disabled: Some(0),
            }]),
            unnotified_tasks: Some(0),
            check_runs: None,
            checks: None,
        })
        .unwrap();
        assert_eq!(st_ok_finished.last_ok_tick_at, Some(iso(1_700_000_155)));

        for (idx, completed_status) in ["ok", "aborted", "config_error", "failed"].iter().enumerate() {
            let wf = (idx as u64) + 10;
            let st = aggregate_check_status(&CheckStatusInput {
                now_ts: 1_700_000_500.0,
                limit: 20,
                check_ticks: Some(&[
                    StatusTickRow {
                        id: 1,
                        started_at: iso(1_700_000_100),
                        finished_at: Some(iso(1_700_000_101)),
                        status: (*completed_status).to_string(),
                        wake_failed: wf,
                        unnotified_tasks: 0,
                        checks_deferred: None,
                        wake_disabled: Some(0),
                    },
                    StatusTickRow {
                        id: 2,
                        started_at: iso(1_700_000_200),
                        finished_at: None,
                        status: "running".to_string(),
                        wake_failed: 99,
                        unnotified_tasks: 0,
                        checks_deferred: None,
                        wake_disabled: Some(0),
                    },
                    StatusTickRow {
                        id: 3,
                        started_at: iso(1_700_000_300),
                        finished_at: Some(iso(1_700_000_300)),
                        status: "skipped".to_string(),
                        wake_failed: 88,
                        unnotified_tasks: 0,
                        checks_deferred: None,
                        wake_disabled: Some(0),
                    },
                ]),
                unnotified_tasks: Some(0),
                check_runs: None,
                checks: None,
            })
            .unwrap();
            assert_eq!(
                st.last_completed_wake_failed,
                Some(wf),
                "completed_status={completed_status}"
            );
        }
    }

    #[test]
    fn c12_m9_status_with_summary_bounds_ticks_and_validates_invariants() {
        let now_ts = 1_700_000_500.0;
        let summary = StatusTickSummary {
            last_ok_tick_at: Some(iso(1_700_000_100)),
            running_leftover_count: 2,
            running_in_progress_count: 1,
            last_completed_wake_failed: Some(4),
            checks_deferred_24h: ChecksDeferredSummary { total: 9, ticks: 3 },
        };
        let recent = [StatusTickRow {
            id: 50,
            started_at: iso(1_700_000_490),
            finished_at: None,
            status: "running".to_string(),
            wake_failed: 0,
            unnotified_tasks: 1,
            checks_deferred: Some(2),
            wake_disabled: Some(0),
        }];
        let st = aggregate_check_status_with_summary(
            &CheckStatusInput {
                now_ts,
                limit: 1,
                check_ticks: Some(&recent),
                unnotified_tasks: Some(1),
                check_runs: None,
                checks: None,
            },
            Some(&summary),
        )
        .unwrap();
        assert_eq!(st.recent_ticks.len(), 1);
        assert_eq!(st.recent_ticks[0].id, 50);
        assert_eq!(st.last_ok_tick_at, Some(iso(1_700_000_100)));
        assert_eq!(st.running_leftover_count, 2);
        assert_eq!(st.running_in_progress_count, 1);
        assert_eq!(st.last_completed_wake_failed, Some(4));
        assert_eq!(st.checks_deferred_24h, ChecksDeferredSummary { total: 9, ticks: 3 });

        // Fail-closed: tick_summary provided when check_ticks is None
        assert!(matches!(
            aggregate_check_status_with_summary(
                &CheckStatusInput {
                    now_ts,
                    limit: 20,
                    check_ticks: None,
                    unnotified_tasks: None,
                    check_runs: None,
                    checks: None,
                },
                Some(&summary),
            ),
            Err(FinalizeError::InconsistentFinalizeState { .. })
        ));

        // Fail-closed: running_in_progress_count > 1
        let bad_summary = StatusTickSummary {
            running_in_progress_count: 2,
            ..summary
        };
        assert!(matches!(
            aggregate_check_status_with_summary(
                &CheckStatusInput {
                    now_ts,
                    limit: 20,
                    check_ticks: Some(&recent),
                    unnotified_tasks: None,
                    check_runs: None,
                    checks: None,
                },
                Some(&bad_summary),
            ),
            Err(FinalizeError::InconsistentFinalizeState { .. })
        ));
    }

    #[test]
    fn c12_t1_status_summary_checks_deferred_uses_numeric_cutoff_order() {
        // Cutoff for now_ts=1_700_100_000.0 is 1_700_013_600.0 -> 2023-11-15T02:00:00Z.
        // All of the formats below are numerically in-window, even when their text
        // ordering would put them before the canonical cutoff string.
        let zero_summary = StatusTickSummary {
            last_ok_tick_at: None,
            running_leftover_count: 0,
            running_in_progress_count: 0,
            last_completed_wake_failed: Some(0),
            checks_deferred_24h: ChecksDeferredSummary { total: 0, ticks: 0 },
        };
        let make_row = |started_at: &str, deferred: u64| StatusTickRow {
            id: 1,
            started_at: started_at.to_string(),
            finished_at: Some(started_at.to_string()),
            status: "failed".to_string(),
            wake_failed: 0,
            unnotified_tasks: 0,
            checks_deferred: Some(deferred),
            wake_disabled: Some(0),
        };
        let in_window_summary = StatusTickSummary {
            checks_deferred_24h: ChecksDeferredSummary { total: 4, ticks: 1 },
            ..zero_summary.clone()
        };

        for started_at in [
            "2023-11-15T02:00:00+00:00",        // boundary without microseconds
            "2023-11-15T02:00:00.500000+00:00", // boundary with microseconds
            "2023-11-15T01:00:00.000000-05:00", // 06:00Z via negative offset
            "20231115T020000Z",                 // ISO basic date/time
            "20231115T020000+0000",             // basic date, basic offset
            "2023-11-15T02Z",                   // hour-only time
            "2023-11-15T02:00Z",                // minute precision
        ] {
            let row = [make_row(started_at, 4)];
            let st = aggregate_check_status_with_summary(
                &CheckStatusInput {
                    now_ts: 1_700_100_000.0,
                    limit: 20,
                    check_ticks: Some(&row),
                    unnotified_tasks: Some(0),
                    check_runs: None,
                    checks: None,
                },
                Some(&in_window_summary),
            )
            .unwrap_or_else(|e| {
                panic!("expected numeric-cutoff inclusion for started_at={started_at}: {e}")
            });
            assert_eq!(st.checks_deferred_24h, ChecksDeferredSummary { total: 4, ticks: 1 });

            // A summary that omits this row is impossible now that the row is in-window.
            assert!(matches!(
                aggregate_check_status_with_summary(
                    &CheckStatusInput {
                        now_ts: 1_700_100_000.0,
                        limit: 20,
                        check_ticks: Some(&row),
                        unnotified_tasks: Some(0),
                        check_runs: None,
                        checks: None,
                    },
                    Some(&zero_summary),
                ),
                Err(FinalizeError::InconsistentFinalizeState { .. })
            ));
        }

        // Just before the cutoff stays outside the window.
        let old_row = [make_row("2023-11-15T01:59:59.999999+00:00", 4)];
        let old_st = aggregate_check_status_with_summary(
            &CheckStatusInput {
                now_ts: 1_700_100_000.0,
                limit: 20,
                check_ticks: Some(&old_row),
                unnotified_tasks: Some(0),
                check_runs: None,
                checks: None,
            },
            Some(&zero_summary),
        )
        .unwrap();
        assert_eq!(old_st.checks_deferred_24h, ChecksDeferredSummary { total: 0, ticks: 0 });

        // Edge: when `now_ts - 86400` precedes 0001-01-01T00:00:00Z, every valid row is in-window.
        let min_row = [make_row("0001-01-01T00:00:00.000000+00:00", 2)];
        let min_ok_summary = StatusTickSummary {
            checks_deferred_24h: ChecksDeferredSummary { total: 2, ticks: 1 },
            ..zero_summary.clone()
        };
        let min_st = aggregate_check_status_with_summary(
            &CheckStatusInput {
                now_ts: MIN_UTC_TIMESTAMP_SECONDS,
                limit: 20,
                check_ticks: Some(&min_row),
                unnotified_tasks: Some(0),
                check_runs: None,
                checks: None,
            },
            Some(&min_ok_summary),
        )
        .unwrap();
        assert_eq!(min_st.checks_deferred_24h, ChecksDeferredSummary { total: 2, ticks: 1 });
        assert!(matches!(
            aggregate_check_status_with_summary(
                &CheckStatusInput {
                    now_ts: MIN_UTC_TIMESTAMP_SECONDS,
                    limit: 20,
                    check_ticks: Some(&min_row),
                    unnotified_tasks: Some(0),
                    check_runs: None,
                    checks: None,
                },
                Some(&zero_summary),
            ),
            Err(FinalizeError::InconsistentFinalizeState { .. })
        ));
    }

    #[test]
    fn c12_d3_status_summary_rejects_impossible_checks_deferred_remainder() {
        let now_ts = 1_700_100_000.0;
        let running_row = [StatusTickRow {
            id: 10,
            started_at: iso(1_700_099_990),
            finished_at: None,
            status: "running".to_string(),
            wake_failed: 0,
            unnotified_tasks: 0,
            checks_deferred: Some(5),
            wake_disabled: Some(0),
        }];
        let base_summary = StatusTickSummary {
            last_ok_tick_at: None,
            running_leftover_count: 0,
            running_in_progress_count: 1,
            last_completed_wake_failed: None,
            checks_deferred_24h: ChecksDeferredSummary { total: 5, ticks: 1 },
        };

        // Impossible remainders:
        // - (total=5, ticks=2) => total_rem=0, ticks_rem=1 (omitted tick with >0 must add >=1 to total)
        // - (total=6, ticks=1) => total_rem=1, ticks_rem=0 (0 omitted deferred ticks cannot add >0 to total)
        // - (total=6, ticks=3) => total_rem=1, ticks_rem=2 (2 omitted ticks must add >=2 to total)
        for bad_deferred in [
            ChecksDeferredSummary { total: 5, ticks: 2 },
            ChecksDeferredSummary { total: 6, ticks: 1 },
            ChecksDeferredSummary { total: 6, ticks: 3 },
        ] {
            let bad_summary = StatusTickSummary {
                checks_deferred_24h: bad_deferred,
                ..base_summary.clone()
            };
            assert!(
                matches!(
                    aggregate_check_status_with_summary(
                        &CheckStatusInput {
                            now_ts,
                            limit: 1,
                            check_ticks: Some(&running_row),
                            unnotified_tasks: Some(0),
                            check_runs: None,
                            checks: None,
                        },
                        Some(&bad_summary),
                    ),
                    Err(FinalizeError::InconsistentFinalizeState { .. })
                ),
                "expected impossible remainder to be rejected: {bad_deferred:?}"
            );
        }

        // Valid remainders: (5,1)->(0,0), (6,2)->(1,1), (9,3)->(4,2)
        for ok_deferred in [
            ChecksDeferredSummary { total: 5, ticks: 1 },
            ChecksDeferredSummary { total: 6, ticks: 2 },
            ChecksDeferredSummary { total: 9, ticks: 3 },
        ] {
            let ok_summary = StatusTickSummary {
                checks_deferred_24h: ok_deferred,
                ..base_summary.clone()
            };
            let st = aggregate_check_status_with_summary(
                &CheckStatusInput {
                    now_ts,
                    limit: 1,
                    check_ticks: Some(&running_row),
                    unnotified_tasks: Some(0),
                    check_runs: None,
                    checks: None,
                },
                Some(&ok_summary),
            )
            .unwrap();
            assert_eq!(st.checks_deferred_24h, ok_deferred);
        }
    }

    #[test]
    fn round_ts_micros_ties_even_matches_python_modf_and_year_9999() {
        assert_eq!(
            round_ts_micros_ties_even(1_700_000_000.000_001_4_f64).to_bits(),
            1_700_000_000.000_001_f64.to_bits()
        );
        assert_eq!(
            round_ts_micros_ties_even(1_776_000_000.000_001_4_f64).to_bits(),
            1_776_000_000.000_001_f64.to_bits()
        );
        assert_eq!(
            round_ts_micros_ties_even(1_776_000_000.000_002_6_f64).to_bits(),
            1_776_000_000.000_003_f64.to_bits()
        );
        assert_eq!(
            round_ts_micros_ties_even(253_402_214_399.999_97_f64).to_bits(),
            253_402_214_399.999_97_f64.to_bits()
        );
        assert_eq!(round_ts_micros_ties_even(0.000_000_5_f64), 0.0);
        assert_eq!(round_ts_micros_ties_even(0.000_001_5_f64), 0.000_002);
        assert_eq!(round_ts_micros_ties_even(-0.000_000_5_f64), 0.0);
        assert_eq!(round_ts_micros_ties_even(-0.000_001_5_f64), -0.000_002);
    }
}
