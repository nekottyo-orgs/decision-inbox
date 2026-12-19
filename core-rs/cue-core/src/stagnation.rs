//! C10: Pure task stagnation detection equivalent to `app.py::detect_task_stagnation`
//! and formal model `proofs/TaskStagnation.lean`.
//!
//! This module contains no I/O, no clock access, no database access, and no UUID
//! generation. Every input (configuration, current timestamp, candidate snapshot,
//! open notice snapshot, and latest done notice timestamp/request) is passed by the caller.
//!
//! Boundary notes:
//! - Reuses `TaskStagnationConfig` from C1 (`crate::config`) without redefining it.
//! - Candidates are all tasks in `todo` / `doing` / `worker` lanes that are not
//!   stagnation notices (`is_stagnation_notice` / `kind == 'stagnation'`). Waiting
//!   lanes (`human_decision`, `human_action`) and `done` are excluded.
//! - Baseline timestamp never uses `updated_at`:
//!   - `todo`: `tasks.created_at`
//!   - `doing`: `tasks.claimed_at` when non-empty, otherwise `tasks.created_at`
//!   - `worker`: `tasks.created_at`
//! - Candidates are ordered by `(baseline_at ASC, task_id ASC)`. If the oldest
//!   candidate's baseline timestamp cannot be parsed, the whole detection returns
//!   `none` (`invalid_created_at`) to preserve the existing HoL behavior.
//! - Each candidate is checked strictly against its lane threshold
//!   (`threshold_seconds` for `todo`, `active_threshold_seconds` for `doing` / `worker`).
//! - When `last_done_at` or `last_done_request` is absent, empty, or unparseable,
//!   detection falls back to `create` (never silently dropping notifications).
//! - If any currently stagnated `task_id` was absent from the latest `done` notice's
//!   `stagnated_task_id=` set (falling back to `oldest_task_id=`), renotification is
//!   not suppressed even within `renotify_seconds`.
//! - When an open notice exists and at least one candidate is stagnated, `Updated`
//!   returns `task_id`, `oldest_task_id`, `request`, and `request_changed` (never
//!   `remaining`). The glue layer must only update `tasks.request` and
//!   `tasks.updated_at` (via `timestamp_after`) when `request_changed` is `true`.

use std::collections::{HashMap, HashSet};
use std::fmt;

use crate::commit::{truncate_chars, TASK_LIMIT_REQUEST};
use crate::config::TaskStagnationConfig;
use crate::timestamp::parse_iso_ts;

/// Mirrors `CHECK_STAGNATION_KIND` in `app.py`.
pub const CHECK_STAGNATION_KIND: &str = "stagnation";

/// Mirrors `CHECK_STAGNATION_CHECK_NAME` in `app.py`.
pub const CHECK_STAGNATION_CHECK_NAME: &str = "task-stagnation";

/// Mirrors `CHECK_STAGNATION_TITLE` in `app.py`.
pub const CHECK_STAGNATION_TITLE: &str = "[task-stagnation] 未完了タスクが滞留しています";

/// Mirrors `CHECK_STAGNATION_DONE_WHEN` in `app.py`.
pub const CHECK_STAGNATION_DONE_WHEN: &str =
    "滞留している未完了タスクを処理して done にする";

/// Maximum number of `stagnated_task_id=` lines enumerated in a notice `request`.
pub const CHECK_STAGNATION_MAX_LISTED: usize = 20;

/// Lanes eligible for stagnation detection (`human_decision`, `human_action`, `done` excluded).
pub const STAGNATION_CANDIDATE_LANES: [&str; 3] = ["todo", "doing", "worker"];

/// Mirrors `TASK_LIMITS['remaining']` in `app.py` (Unicode code points).
pub const TASK_LIMIT_REMAINING: usize = 2000;

/// `2^63` is exact in IEEE-754 `f64`. Any finite `f64 >= TWO_POW_63` is strictly
/// greater than `i64::MAX`, whereas `(i64::MAX as f64)` rounds up to `2^63`.
const TWO_POW_63: f64 = 9_223_372_036_854_775_808.0;

/// Minimum UTC epoch seconds accepted by Python `datetime.fromtimestamp` (`0001-01-01T00:00:00Z`).
pub const MIN_UTC_TIMESTAMP_SECONDS: f64 = -62_135_596_800.0;

/// Exclusive upper bound for UTC epoch seconds accepted by Python `datetime.fromtimestamp` (`10000-01-01T00:00:00Z`).
pub const MAX_UTC_TIMESTAMP_SECONDS_EXCLUSIVE: f64 = 253_402_300_800.0;

/// Core action corresponding to `TaskStagnation.Action` in `proofs/TaskStagnation.lean`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StagnationCoreAction {
    None,
    Create,
    Update,
    Suppress,
}

/// Snapshot row from `tasks LEFT JOIN check_tasks`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StagnationCandidate {
    pub task_id: String,
    pub kind: String,
    pub lane: String,
    pub created_at: String,
    pub updated_at: Option<String>,
    pub claimed_at: Option<String>,
    pub is_stagnation_notice: Option<bool>,
}

impl StagnationCandidate {
    /// Whether this row represents a stagnation notice (`check_tasks.kind = 'stagnation'`).
    pub fn is_notice(&self) -> bool {
        self.is_stagnation_notice.unwrap_or(false) || self.kind == CHECK_STAGNATION_KIND
    }

    /// Whether this row is eligible for stagnation detection
    /// (`lane IN ('todo', 'doing', 'worker') && !is_notice`).
    pub fn is_candidate(&self) -> bool {
        STAGNATION_CANDIDATE_LANES.contains(&self.lane.as_str()) && !self.is_notice()
    }

    /// Baseline timestamp used for candidate ordering and age calculation.
    /// `updated_at` is never used:
    /// - `doing`: `claimed_at` when non-empty, otherwise `created_at`
    /// - `todo` / `worker`: `created_at`
    pub fn baseline_at(&self) -> &str {
        if self.lane == "doing" {
            if let Some(claimed) = self.claimed_at.as_deref() {
                if !claimed.is_empty() {
                    return claimed;
                }
            }
        }
        &self.created_at
    }
}

/// Snapshot of the oldest incomplete stagnation notice (`kind = 'stagnation' AND lane != 'done'`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpenStagnationNotice {
    pub task_id: String,
    pub request: String,
}

/// Complete snapshot input for `detect_task_stagnation`.
#[derive(Debug, Clone, PartialEq)]
pub struct DetectStagnationInput<'a> {
    pub config: &'a TaskStagnationConfig,
    pub now_ts: f64,
    pub candidates: &'a [StagnationCandidate],
    pub open_notice: Option<&'a OpenStagnationNotice>,
    /// Raw `tasks.updated_at` of the most recent `done` stagnation notice.
    /// `None`, `Some("")`, or an unparseable timestamp falls back to creating.
    pub last_done_at: Option<&'a str>,
    /// Raw `tasks.request` of the most recent `done` stagnation notice.
    /// Used to read the previously notified task ID set.
    pub last_done_request: Option<&'a str>,
}

/// Reason when `StagnationDecision` is `None`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StagnationNoneReason {
    NoCandidates,
    InvalidCreatedAt,
    WithinThreshold,
}

impl StagnationNoneReason {
    pub fn as_str(&self) -> &'static str {
        match self {
            StagnationNoneReason::NoCandidates => "no_candidates",
            StagnationNoneReason::InvalidCreatedAt => "invalid_created_at",
            StagnationNoneReason::WithinThreshold => "within_threshold",
        }
    }
}

/// Reason when `StagnationDecision` is `Suppressed`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StagnationSuppressReason {
    RenotifyInterval,
}

impl StagnationSuppressReason {
    pub fn as_str(&self) -> &'static str {
        match self {
            StagnationSuppressReason::RenotifyInterval => "renotify_interval",
        }
    }
}

/// Pure task creation specification for a new stagnation notice (UUID is assigned by glue).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StagnationTaskSpec {
    pub check_name: &'static str,
    pub kind: &'static str,
    pub dedup_key: &'static str,
    pub title: &'static str,
    pub request: String,
    pub remaining: String,
    pub lane: &'static str,
    pub task_kind: &'static str,
    pub done_when: &'static str,
    pub skill: &'static str,
    pub needs_wake: u8,
}

/// Complete pure decision returned by `detect_task_stagnation`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StagnationDecision {
    Disabled,
    None {
        reason: StagnationNoneReason,
        oldest_task_id: Option<String>,
    },
    Updated {
        task_id: String,
        oldest_task_id: String,
        request: String,
        request_changed: bool,
    },
    Suppressed {
        reason: StagnationSuppressReason,
        last_done_at: String,
        oldest_task_id: String,
    },
    Created {
        oldest_task_id: String,
        task: StagnationTaskSpec,
    },
}

impl StagnationDecision {
    pub fn action_str(&self) -> &'static str {
        match self {
            StagnationDecision::Disabled => "disabled",
            StagnationDecision::None { .. } => "none",
            StagnationDecision::Updated { .. } => "updated",
            StagnationDecision::Suppressed { .. } => "suppressed",
            StagnationDecision::Created { .. } => "created",
        }
    }
}

/// Errors returned when stagnation detection inputs violate invariants (fail-closed).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StagnationError {
    InvalidThreshold { value: i64 },
    NonFiniteNumber { field: &'static str },
    TimestampOutOfRange { field: &'static str },
    DuplicateCandidateTaskId { task_id: String },
    InvalidOpenNotice { detail: &'static str },
    InconsistentSnapshot { detail: &'static str },
}

impl StagnationError {
    pub fn code(&self) -> &'static str {
        match self {
            StagnationError::InvalidThreshold { .. } => "invalid_threshold",
            StagnationError::NonFiniteNumber { .. }
            | StagnationError::TimestampOutOfRange { .. }
            | StagnationError::DuplicateCandidateTaskId { .. }
            | StagnationError::InvalidOpenNotice { .. }
            | StagnationError::InconsistentSnapshot { .. } => "invalid_request",
        }
    }
}

impl fmt::Display for StagnationError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            StagnationError::InvalidThreshold { value } => {
                write!(f, "threshold seconds must be >= 1, got {value}")
            }
            StagnationError::NonFiniteNumber { field } => {
                write!(f, "non-finite number for field {field:?}")
            }
            StagnationError::TimestampOutOfRange { field } => {
                write!(f, "timestamp out of UTC datetime range for field {field:?}")
            }
            StagnationError::DuplicateCandidateTaskId { task_id } => {
                write!(f, "duplicate candidate task_id {task_id:?}")
            }
            StagnationError::InvalidOpenNotice { detail } => {
                write!(f, "invalid open_notice: {detail}")
            }
            StagnationError::InconsistentSnapshot { detail } => {
                write!(f, "inconsistent stagnation snapshot: {detail}")
            }
        }
    }
}

impl std::error::Error for StagnationError {}

fn validate_config_thresholds(config: &TaskStagnationConfig) -> Result<(), StagnationError> {
    for value in [
        config.threshold_seconds,
        config.active_threshold_seconds,
        config.renotify_seconds,
    ] {
        if value < 1 {
            return Err(StagnationError::InvalidThreshold { value });
        }
    }
    Ok(())
}

/// Lane-specific threshold: `threshold_seconds` for `todo`, `active_threshold_seconds` for `doing` / `worker`.
pub fn lane_threshold(config: &TaskStagnationConfig, lane: &str) -> i64 {
    if lane == "todo" {
        config.threshold_seconds
    } else {
        config.active_threshold_seconds
    }
}

/// Exact comparison `age > threshold` matching Python `float > int` semantics
/// (strict exceedance; `age == threshold` returns `false`) and failing closed on non-finite values.
pub fn is_exceeded_threshold(threshold: i64, age: f64) -> bool {
    if !age.is_finite() || age <= 0.0 {
        return false;
    }
    if age >= TWO_POW_63 {
        return true;
    }
    let whole = age.trunc() as i64;
    whole > threshold || (whole == threshold && age.fract() > 0.0)
}

/// Exact comparison `age > config.threshold_seconds`.
pub fn is_exceeded(config: &TaskStagnationConfig, age: f64) -> bool {
    is_exceeded_threshold(config.threshold_seconds, age)
}

/// Exact comparison `elapsed < config.renotify_seconds` for renotify suppression.
///
/// `since_done == None` (no done notice, or unparseable `last_done_at`) and non-finite
/// values return `false` so notifications are not silently dropped.
pub fn within_renotify(config: &TaskStagnationConfig, since_done: Option<f64>) -> bool {
    let Some(elapsed) = since_done else {
        return false;
    };
    if !elapsed.is_finite() {
        return false;
    }
    if elapsed < 0.0 {
        return true;
    }
    if elapsed >= TWO_POW_63 {
        return false;
    }
    (elapsed.trunc() as i64) < config.renotify_seconds
}

/// Pure decision function corresponding to `TaskStagnation.decide` in
/// `proofs/TaskStagnation.lean`.
pub fn decide(
    config: &TaskStagnationConfig,
    has_stagnated: bool,
    has_open_notice: bool,
    since_done: Option<f64>,
    has_new_stagnated_id: bool,
) -> Result<StagnationCoreAction, StagnationError> {
    validate_config_thresholds(config)?;
    if let Some(elapsed) = since_done {
        if !elapsed.is_finite() {
            return Err(StagnationError::NonFiniteNumber { field: "since_done" });
        }
    }
    if !config.enabled || !has_stagnated {
        return Ok(StagnationCoreAction::None);
    }
    if has_open_notice {
        Ok(StagnationCoreAction::Update)
    } else if has_new_stagnated_id {
        Ok(StagnationCoreAction::Create)
    } else if within_renotify(config, since_done) {
        Ok(StagnationCoreAction::Suppress)
    } else {
        Ok(StagnationCoreAction::Create)
    }
}

/// Return eligible candidates sorted by SQLite BINARY order `(baseline_at ASC, task_id ASC)`.
pub fn ordered_candidates(candidates: &[StagnationCandidate]) -> Vec<&StagnationCandidate> {
    let mut rows: Vec<&StagnationCandidate> =
        candidates.iter().filter(|c| c.is_candidate()).collect();
    rows.sort_by(|a, b| {
        a.baseline_at()
            .cmp(b.baseline_at())
            .then_with(|| a.task_id.cmp(&b.task_id))
    });
    rows
}

/// Select the oldest eligible candidate using `(baseline_at ASC, task_id ASC)` and return `(oldest, total_count)`.
pub fn select_oldest_candidate(
    candidates: &[StagnationCandidate],
) -> Option<(&StagnationCandidate, usize)> {
    let ordered = ordered_candidates(candidates);
    let count = ordered.len();
    ordered.first().copied().map(|row| (row, count))
}

/// Extract previously notified task IDs from a `done` notice's `request`.
/// Prefers `stagnated_task_id=` lines; falls back to `oldest_task_id=` if none exist.
pub fn extract_notified_task_ids(request_text: &str) -> HashSet<&str> {
    let mut ids = HashSet::new();
    let mut oldest_fallback: Option<&str> = None;
    for line in request_text.lines() {
        if let Some(val) = line.strip_prefix("stagnated_task_id=") {
            if !val.is_empty() {
                ids.insert(val);
            }
        } else if let Some(val) = line.strip_prefix("oldest_task_id=") {
            if oldest_fallback.is_none() && !val.is_empty() {
                oldest_fallback = Some(val);
            }
        }
    }
    if !ids.is_empty() {
        ids
    } else if let Some(val) = oldest_fallback {
        let mut fallback = HashSet::with_capacity(1);
        fallback.insert(val);
        fallback
    } else {
        HashSet::new()
    }
}

fn format_age_seconds(age: f64) -> String {
    (age.trunc() as i64).to_string()
}

/// Build the stagnation `request` body (NUL stripped, truncated to 1000 code points).
/// Format:
/// - `threshold_seconds=<lane_threshold>`
/// - `oldest_task_id=<id>`
/// - `oldest_created_at=<created_at>`
/// - `age_seconds=<int(age)>`
/// - `stagnated_task_id=<id>` (up to 20 items in baseline ASC order)
/// - `stagnated_count=<total stagnated>`
/// - `open_tasks=<total candidates>`
pub fn build_stagnation_request(
    threshold_seconds: i64,
    oldest_task_id: &str,
    oldest_created_at: &str,
    age_seconds: &str,
    stagnated_ids: &[&str],
    open_tasks: usize,
) -> String {
    let mut lines = Vec::with_capacity(6 + stagnated_ids.len().min(CHECK_STAGNATION_MAX_LISTED));
    lines.push(format!("threshold_seconds={threshold_seconds}"));
    lines.push(format!("oldest_task_id={oldest_task_id}"));
    lines.push(format!("oldest_created_at={oldest_created_at}"));
    lines.push(format!("age_seconds={age_seconds}"));
    for tid in stagnated_ids.iter().take(CHECK_STAGNATION_MAX_LISTED) {
        lines.push(format!("stagnated_task_id={tid}"));
    }
    lines.push(format!("stagnated_count={}", stagnated_ids.len()));
    lines.push(format!("open_tasks={open_tasks}"));
    let raw = lines.join("\n");
    let no_nul = raw.replace('\0', "");
    truncate_chars(&no_nul, TASK_LIMIT_REQUEST)
}

/// Build the stagnation `remaining` summary (truncated to 2000 code points).
pub fn build_stagnation_remaining(
    oldest_task_id: &str,
    age_seconds: &str,
    stagnated_count: usize,
    open_tasks: usize,
) -> String {
    let raw = format!(
        "oldest={oldest_task_id} age={age_seconds}s stagnated={stagnated_count} open={open_tasks}"
    );
    truncate_chars(&raw, TASK_LIMIT_REMAINING)
}

fn validate_snapshot(input: &DetectStagnationInput<'_>) -> Result<(), StagnationError> {
    if let Some(notice) = input.open_notice {
        if notice.task_id.is_empty() || notice.task_id.contains('\0') {
            return Err(StagnationError::InvalidOpenNotice {
                detail: "task_id must be non-empty without NUL",
            });
        }
    }

    let mut by_task_id: HashMap<&str, &StagnationCandidate> =
        HashMap::with_capacity(input.candidates.len());
    let mut has_open_stagnation_row = false;
    for candidate in input.candidates {
        if by_task_id
            .insert(candidate.task_id.as_str(), candidate)
            .is_some()
        {
            return Err(StagnationError::DuplicateCandidateTaskId {
                task_id: candidate.task_id.clone(),
            });
        }
        if candidate.is_stagnation_notice == Some(false) && candidate.kind == CHECK_STAGNATION_KIND
        {
            return Err(StagnationError::InconsistentSnapshot {
                detail: "is_stagnation_notice is false for a row with kind='stagnation'",
            });
        }
        if candidate.is_notice() && candidate.lane != "done" {
            has_open_stagnation_row = true;
        }
    }

    if has_open_stagnation_row && input.open_notice.is_none() {
        return Err(StagnationError::InconsistentSnapshot {
            detail: "candidates contain an open stagnation notice but open_notice is None",
        });
    }

    if let Some(notice) = input.open_notice {
        if let Some(row) = by_task_id.get(notice.task_id.as_str()) {
            if !row.is_notice() || row.lane == "done" {
                return Err(StagnationError::InconsistentSnapshot {
                    detail: "open_notice.task_id matches a candidate row that is not an open stagnation notice",
                });
            }
        }
    }

    Ok(())
}

/// Decide the full C10 stagnation action and payload from a pure snapshot.
pub fn detect_task_stagnation(
    input: &DetectStagnationInput<'_>,
) -> Result<StagnationDecision, StagnationError> {
    validate_config_thresholds(input.config)?;
    if !input.now_ts.is_finite() {
        return Err(StagnationError::NonFiniteNumber { field: "now_ts" });
    }
    if input.now_ts < MIN_UTC_TIMESTAMP_SECONDS
        || input.now_ts >= MAX_UTC_TIMESTAMP_SECONDS_EXCLUSIVE
    {
        return Err(StagnationError::TimestampOutOfRange { field: "now_ts" });
    }
    validate_snapshot(input)?;
    if !input.config.enabled {
        return Ok(StagnationDecision::Disabled);
    }

    let ordered = ordered_candidates(input.candidates);
    let total = ordered.len();
    let Some(&first) = ordered.first() else {
        return Ok(StagnationDecision::None {
            reason: StagnationNoneReason::NoCandidates,
            oldest_task_id: None,
        });
    };

    // Preserve #1777 HoL semantics: if the oldest candidate's baseline is unparseable,
    // stop the whole detection with `invalid_created_at`.
    let Ok(first_baseline_ts) = parse_iso_ts(first.baseline_at()) else {
        return Ok(StagnationDecision::None {
            reason: StagnationNoneReason::InvalidCreatedAt,
            oldest_task_id: None,
        });
    };

    let mut stagnated: Vec<(&StagnationCandidate, f64, i64)> = Vec::new();
    for (idx, &cand) in ordered.iter().enumerate() {
        let baseline_ts = if idx == 0 {
            first_baseline_ts
        } else {
            let Ok(ts) = parse_iso_ts(cand.baseline_at()) else {
                continue;
            };
            ts
        };
        let age = input.now_ts - baseline_ts;
        if !age.is_finite() {
            return Err(StagnationError::NonFiniteNumber { field: "age" });
        }
        let th = lane_threshold(input.config, &cand.lane);
        if is_exceeded_threshold(th, age) {
            stagnated.push((cand, age, th));
        }
    }

    if stagnated.is_empty() {
        return Ok(StagnationDecision::None {
            reason: StagnationNoneReason::WithinThreshold,
            oldest_task_id: Some(first.task_id.clone()),
        });
    }

    let (oldest, oldest_age, oldest_threshold) = stagnated[0];
    let stagnated_ids: Vec<&str> = stagnated.iter().map(|(c, _, _)| c.task_id.as_str()).collect();

    let prev_ids = input
        .last_done_request
        .map(extract_notified_task_ids)
        .unwrap_or_default();
    let has_new_stagnated_id = if matches!(input.last_done_at, None | Some("")) || prev_ids.is_empty()
    {
        true
    } else {
        stagnated_ids.iter().any(|id| !prev_ids.contains(id))
    };

    let since_done = match input.last_done_at {
        Some(done_at) if !done_at.is_empty() => match parse_iso_ts(done_at) {
            Ok(done_ts) => {
                let elapsed = input.now_ts - done_ts;
                if elapsed.is_finite() {
                    Some(elapsed)
                } else {
                    None
                }
            }
            Err(_) => None,
        },
        _ => None,
    };

    let action = decide(
        input.config,
        true,
        input.open_notice.is_some(),
        since_done,
        has_new_stagnated_id,
    )?;

    match action {
        StagnationCoreAction::None => Ok(StagnationDecision::None {
            reason: StagnationNoneReason::WithinThreshold,
            oldest_task_id: Some(first.task_id.clone()),
        }),
        StagnationCoreAction::Update => {
            let open = input
                .open_notice
                .expect("Update action requires open_notice");
            let age_str = format_age_seconds(oldest_age);
            let request = build_stagnation_request(
                oldest_threshold,
                &oldest.task_id,
                &oldest.created_at,
                &age_str,
                &stagnated_ids,
                total,
            );
            let request_changed = open.request != request;
            Ok(StagnationDecision::Updated {
                task_id: open.task_id.clone(),
                oldest_task_id: oldest.task_id.clone(),
                request,
                request_changed,
            })
        }
        StagnationCoreAction::Suppress => {
            let done_at = input
                .last_done_at
                .expect("Suppress action requires non-empty last_done_at");
            Ok(StagnationDecision::Suppressed {
                reason: StagnationSuppressReason::RenotifyInterval,
                last_done_at: done_at.to_string(),
                oldest_task_id: oldest.task_id.clone(),
            })
        }
        StagnationCoreAction::Create => {
            let age_str = format_age_seconds(oldest_age);
            let request = build_stagnation_request(
                oldest_threshold,
                &oldest.task_id,
                &oldest.created_at,
                &age_str,
                &stagnated_ids,
                total,
            );
            let remaining =
                build_stagnation_remaining(&oldest.task_id, &age_str, stagnated_ids.len(), total);
            Ok(StagnationDecision::Created {
                oldest_task_id: oldest.task_id.clone(),
                task: StagnationTaskSpec {
                    check_name: CHECK_STAGNATION_CHECK_NAME,
                    kind: CHECK_STAGNATION_KIND,
                    dedup_key: "",
                    title: CHECK_STAGNATION_TITLE,
                    request,
                    remaining,
                    lane: "todo",
                    task_kind: "monitor",
                    done_when: CHECK_STAGNATION_DONE_WHEN,
                    skill: "",
                    needs_wake: 1,
                },
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cfg(enabled: bool, threshold_seconds: i64) -> TaskStagnationConfig {
        TaskStagnationConfig {
            enabled,
            threshold_seconds,
            active_threshold_seconds: threshold_seconds,
            renotify_seconds: threshold_seconds,
        }
    }

    fn cfg_split(
        enabled: bool,
        threshold_seconds: i64,
        active_threshold_seconds: i64,
        renotify_seconds: i64,
    ) -> TaskStagnationConfig {
        TaskStagnationConfig {
            enabled,
            threshold_seconds,
            active_threshold_seconds,
            renotify_seconds,
        }
    }

    fn iso_utc_from_epoch(secs: i64) -> String {
        let days = secs.div_euclid(86_400);
        let rem = secs.rem_euclid(86_400);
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

    fn cand(task_id: &str, created_ts: i64, kind: &str, lane: &str) -> StagnationCandidate {
        let iso = iso_utc_from_epoch(created_ts);
        StagnationCandidate {
            task_id: task_id.to_string(),
            kind: kind.to_string(),
            lane: lane.to_string(),
            created_at: iso.clone(),
            updated_at: Some(iso),
            claimed_at: None,
            is_stagnation_notice: Some(kind == CHECK_STAGNATION_KIND),
        }
    }

    fn cand_full(
        task_id: &str,
        created_at: String,
        updated_at: Option<String>,
        claimed_at: Option<String>,
        kind: &str,
        lane: &str,
    ) -> StagnationCandidate {
        StagnationCandidate {
            task_id: task_id.to_string(),
            kind: kind.to_string(),
            lane: lane.to_string(),
            created_at,
            updated_at,
            claimed_at,
            is_stagnation_notice: Some(kind == CHECK_STAGNATION_KIND),
        }
    }

    const NOW_I64: i64 = 1_700_000_000;
    const NOW_F64: f64 = 1_700_000_000.0;

    // 1. Lean theorem counterparts

    #[test]
    fn c10_lean_disabled_and_no_stagnated() {
        let disabled = cfg(false, 7200);
        assert_eq!(
            decide(&disabled, true, false, None, true).unwrap(),
            StagnationCoreAction::None
        );
        assert_eq!(
            decide(&disabled, true, true, Some(0.0), false).unwrap(),
            StagnationCoreAction::None
        );
        let candidates = [cand("old", NOW_I64 - 99_999, "", "todo")];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &disabled,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap();
        assert_eq!(res, StagnationDecision::Disabled);

        let enabled = cfg(true, 7200);
        assert_eq!(
            decide(&enabled, false, true, Some(0.0), true).unwrap(),
            StagnationCoreAction::None
        );
        let empty = detect_task_stagnation(&DetectStagnationInput {
            config: &enabled,
            now_ts: NOW_F64,
            candidates: &[],
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap();
        assert_eq!(
            empty,
            StagnationDecision::None {
                reason: StagnationNoneReason::NoCandidates,
                oldest_task_id: None,
            }
        );
    }

    #[test]
    fn c10_lean_decide_renotify_and_new_id_matrix() {
        let c = cfg_split(true, 7200, 300, 600);
        assert_eq!(
            decide(&c, true, true, Some(0.0), false).unwrap(),
            StagnationCoreAction::Update
        );
        assert_eq!(
            decide(&c, true, true, Some(0.0), true).unwrap(),
            StagnationCoreAction::Update
        );
        assert_eq!(
            decide(&c, true, false, Some(599.0), true).unwrap(),
            StagnationCoreAction::Create
        );
        assert_eq!(
            decide(&c, true, false, Some(599.0), false).unwrap(),
            StagnationCoreAction::Suppress
        );
        assert_eq!(
            decide(&c, true, false, Some(600.0), false).unwrap(),
            StagnationCoreAction::Create
        );
        assert_eq!(
            decide(&c, true, false, None, false).unwrap(),
            StagnationCoreAction::Create
        );
    }

    // 2. Candidate scope: manual included, waiting lanes & done & stagnation notice excluded

    #[test]
    fn c10_manual_tasks_included_and_waiting_lanes_excluded() {
        let c = cfg(true, 100);
        let waiting_only = [
            cand("hd-old", NOW_I64 - 99_999, "event", "human_decision"),
            cand("ha-old", NOW_I64 - 99_999, "", "human_action"),
            cand("done-old", NOW_I64 - 99_999, "fault", "done"),
        ];
        assert_eq!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &waiting_only,
                open_notice: None,
                last_done_at: None,
                last_done_request: None,
            })
            .unwrap(),
            StagnationDecision::None {
                reason: StagnationNoneReason::NoCandidates,
                oldest_task_id: None,
            }
        );

        let with_manual = [
            cand("hd-old", NOW_I64 - 99_999, "event", "human_decision"),
            cand("manual-old", NOW_I64 - 101, "", "todo"),
        ];
        match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &with_manual,
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap()
        {
            StagnationDecision::Created {
                oldest_task_id,
                task,
            } => {
                assert_eq!(oldest_task_id, "manual-old");
                assert_eq!(task.title, CHECK_STAGNATION_TITLE);
                assert_eq!(task.done_when, CHECK_STAGNATION_DONE_WHEN);
                assert!(task.request.contains("stagnated_task_id=manual-old\n"));
                assert!(task.request.contains("stagnated_count=1\n"));
                assert!(task.request.ends_with("open_tasks=1"));
                assert_eq!(task.remaining, "oldest=manual-old age=101s stagnated=1 open=1");
            }
            other => panic!("expected Created, got {other:?}"),
        }
    }

    // 3. Baseline semantics: updated_at ignored, doing uses claimed_at or created_at, worker uses created_at

    #[test]
    fn c10_doing_and_worker_ignore_updated_at_and_use_claim_or_created() {
        let c = cfg(true, 100);
        // doing with old claimed_at and fresh updated_at still stagnates
        let doing_claimed = cand_full(
            "doing-claimed",
            iso_utc_from_epoch(NOW_I64 - 500),
            Some(iso_utc_from_epoch(NOW_I64 - 1)),
            Some(iso_utc_from_epoch(NOW_I64 - 101)),
            "",
            "doing",
        );
        match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &[doing_claimed],
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap()
        {
            StagnationDecision::Created { task, .. } => {
                assert!(task.request.contains("age_seconds=101\n"));
            }
            other => panic!("expected Created, got {other:?}"),
        }

        // doing with fresh claimed_at and old created_at does NOT stagnate
        let doing_fresh_claim = cand_full(
            "doing-fresh-claim",
            iso_utc_from_epoch(NOW_I64 - 9999),
            Some(iso_utc_from_epoch(NOW_I64 - 9999)),
            Some(iso_utc_from_epoch(NOW_I64 - 100)),
            "fault",
            "doing",
        );
        assert_eq!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &[doing_fresh_claim],
                open_notice: None,
                last_done_at: None,
                last_done_request: None,
            })
            .unwrap(),
            StagnationDecision::None {
                reason: StagnationNoneReason::WithinThreshold,
                oldest_task_id: Some("doing-fresh-claim".to_string()),
            }
        );

        // doing with empty claimed_at falls back to created_at
        let doing_unclaimed = cand_full(
            "doing-unclaimed",
            iso_utc_from_epoch(NOW_I64 - 150),
            Some(iso_utc_from_epoch(NOW_I64 - 1)),
            Some(String::new()),
            "",
            "doing",
        );
        match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &[doing_unclaimed],
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap()
        {
            StagnationDecision::Created { task, .. } => {
                assert!(task.request.contains("age_seconds=150\n"));
            }
            other => panic!("expected Created, got {other:?}"),
        }

        // worker ignores both updated_at and claimed_at; uses created_at
        let worker_task = cand_full(
            "worker-1",
            iso_utc_from_epoch(NOW_I64 - 120),
            Some(iso_utc_from_epoch(NOW_I64 - 1)),
            Some(iso_utc_from_epoch(NOW_I64 - 5)),
            "event",
            "worker",
        );
        match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &[worker_task],
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap()
        {
            StagnationDecision::Created { task, .. } => {
                assert!(task.request.contains("age_seconds=120\n"));
            }
            other => panic!("expected Created, got {other:?}"),
        }
    }

    // 4. Split thresholds and renotify_seconds + new ID exception

    #[test]
    fn c10_active_threshold_and_renotify_separation() {
        let c = cfg_split(true, 7200, 300, 600);
        // todo is older but within 7200s; doing exceeds 300s -> creates for doing!
        let todo_ok = cand("todo-ok", NOW_I64 - 1000, "", "todo");
        let doing_old = cand_full(
            "doing-old",
            iso_utc_from_epoch(NOW_I64 - 500),
            Some(iso_utc_from_epoch(NOW_I64 - 1)),
            Some(iso_utc_from_epoch(NOW_I64 - 301)),
            "",
            "doing",
        );
        let worker_ok = cand("worker-ok", NOW_I64 - 300, "", "worker");
        let created = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &[todo_ok, doing_old, worker_ok],
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap();
        let prev_req = match created {
            StagnationDecision::Created {
                oldest_task_id,
                task,
            } => {
                assert_eq!(oldest_task_id, "doing-old");
                assert!(task.request.starts_with("threshold_seconds=300\n"));
                assert!(task.request.contains("stagnated_task_id=doing-old\n"));
                assert!(task.request.contains("stagnated_count=1\n"));
                assert!(task.request.ends_with("open_tasks=3"));
                task.request
            }
            other => panic!("expected Created, got {other:?}"),
        };

        let candidates_same = [
            cand("todo-ok", NOW_I64 - 1000, "", "todo"),
            cand_full(
                "doing-old",
                iso_utc_from_epoch(NOW_I64 - 500),
                Some(iso_utc_from_epoch(NOW_I64 - 1)),
                Some(iso_utc_from_epoch(NOW_I64 - 301)),
                "",
                "doing",
            ),
        ];
        // Same ID within renotify_seconds (599 < 600) -> suppressed
        let done_599 = iso_utc_from_epoch(NOW_I64 - 599);
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &candidates_same,
                open_notice: None,
                last_done_at: Some(&done_599),
                last_done_request: Some(&prev_req),
            })
            .unwrap(),
            StagnationDecision::Suppressed {
                reason: StagnationSuppressReason::RenotifyInterval,
                ..
            }
        ));
        // Exactly at renotify_seconds (600) -> created
        let done_600 = iso_utc_from_epoch(NOW_I64 - 600);
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &candidates_same,
                open_notice: None,
                last_done_at: Some(&done_600),
                last_done_request: Some(&prev_req),
            })
            .unwrap(),
            StagnationDecision::Created { .. }
        ));
        // New stagnated ID within renotify_seconds -> created (not suppressed)
        let mut with_new = candidates_same.to_vec();
        with_new.push(cand("worker-new", NOW_I64 - 301, "", "worker"));
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &with_new,
                open_notice: None,
                last_done_at: Some(&done_599),
                last_done_request: Some(&prev_req),
            })
            .unwrap(),
            StagnationDecision::Created { .. }
        ));
        // Legacy request with oldest_task_id= only still suppresses same ID
        let legacy_req = "threshold_seconds=300\noldest_task_id=doing-old\n";
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &candidates_same,
                open_notice: None,
                last_done_at: Some(&done_599),
                last_done_request: Some(legacy_req),
            })
            .unwrap(),
            StagnationDecision::Suppressed { .. }
        ));
        // Empty or unreadable last_done_request falls back to create
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &candidates_same,
                open_notice: None,
                last_done_at: Some(&done_599),
                last_done_request: Some(""),
            })
            .unwrap(),
            StagnationDecision::Created { .. }
        ));
    }

    // 5. Enumeration cap (20) and truncation / NUL stripping

    #[test]
    fn c10_lists_at_most_20_stagnated_ids_in_baseline_order_and_truncates() {
        let ids: Vec<String> = (0..25).map(|i| format!("t{i:02}")).collect();
        let id_refs: Vec<&str> = ids.iter().map(|s| s.as_str()).collect();
        let req = build_stagnation_request(100, "t00", "2023-11-14T20:00:00Z", "200", &id_refs, 30);
        let listed: Vec<&str> = req
            .lines()
            .filter_map(|l| l.strip_prefix("stagnated_task_id="))
            .collect();
        assert_eq!(listed.len(), 20);
        assert_eq!(listed[0], "t00");
        assert_eq!(listed[19], "t19");
        assert!(req.contains("stagnated_count=25\n"));
        assert!(req.ends_with("open_tasks=30"));

        let base = build_stagnation_request(1, "", "2023-11-14T22:13:20Z", "2", &[""], 1)
            .chars()
            .count();
        let long_id = "x".repeat(990);
        let req_trunc =
            build_stagnation_request(1, &long_id, "2023-11-14T22:13:20Z", "2", &[&long_id], 1);
        assert!(base < 1000);
        assert_eq!(req_trunc.chars().count(), 1000);
        assert!(!req_trunc.contains('\0'));

        let rem_base = build_stagnation_remaining("", "2", 1, 1).chars().count();
        let rem_2001 = build_stagnation_remaining(&"あ".repeat(2001 - rem_base), "2", 1, 1);
        assert_eq!(rem_2001.chars().count(), 2000);
    }

    // 6. HoL invalid baseline preserved & fail-closed validation

    #[test]
    fn c10_invalid_oldest_baseline_stops_detection_and_later_bad_skipped() {
        let c = cfg(true, 100);
        let bad_oldest = [
            cand_full("bad", "0000-not-ts".into(), None, None, "", "todo"),
            cand("valid-old", NOW_I64 - 500, "", "todo"),
        ];
        assert_eq!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &bad_oldest,
                open_notice: None,
                last_done_at: None,
                last_done_request: None,
            })
            .unwrap(),
            StagnationDecision::None {
                reason: StagnationNoneReason::InvalidCreatedAt,
                oldest_task_id: None,
            }
        );

        // If a later candidate has an unparseable baseline, it is skipped without failing.
        let later_bad = [
            cand("valid-old", NOW_I64 - 500, "", "todo"),
            cand_full("bad-later", "not-a-timestamp".into(), None, None, "", "todo"),
        ];
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &later_bad,
                open_notice: None,
                last_done_at: None,
                last_done_request: None,
            })
            .unwrap(),
            StagnationDecision::Created { ref oldest_task_id, .. } if oldest_task_id == "valid-old"
        ));
    }

    #[test]
    fn c10_fail_closed_validation_and_numeric_boundaries() {
        // Invalid threshold fields
        for bad_cfg in [
            cfg_split(true, 0, 100, 100),
            cfg_split(true, 100, 0, 100),
            cfg_split(true, 100, 100, 0),
            cfg_split(true, -1, 100, 100),
        ] {
            assert_eq!(
                detect_task_stagnation(&DetectStagnationInput {
                    config: &bad_cfg,
                    now_ts: NOW_F64,
                    candidates: &[],
                    open_notice: None,
                    last_done_at: None,
                    last_done_request: None,
                })
                .unwrap_err()
                .code(),
                "invalid_threshold"
            );
        }

        let c = cfg(true, 100);
        // Duplicate candidate task_id
        let dup = [cand("d1", NOW_I64 - 200, "", "todo"), cand("d1", NOW_I64 - 200, "", "todo")];
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &dup,
                open_notice: None,
                last_done_at: None,
                last_done_request: None,
            })
            .unwrap_err(),
            StagnationError::DuplicateCandidateTaskId { .. }
        ));

        // Open notice consistency checks
        let open_stag = [cand("n1", NOW_I64 - 200, "stagnation", "todo")];
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &open_stag,
                open_notice: None,
                last_done_at: None,
                last_done_request: None,
            })
            .unwrap_err(),
            StagnationError::InconsistentSnapshot { .. }
        ));

        // is_stagnation_notice=false contradicts kind='stagnation'
        let mut bad_flag = cand("n1", NOW_I64 - 200, "stagnation", "todo");
        bad_flag.is_stagnation_notice = Some(false);
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &[bad_flag],
                open_notice: None,
                last_done_at: None,
                last_done_request: None,
            })
            .unwrap_err(),
            StagnationError::InconsistentSnapshot { .. }
        ));

        // Precision boundaries at 2^53 + 1 and fractional exceedance
        assert!(!is_exceeded(&c, 100.0));
        assert!(is_exceeded(&c, 100.000001));
        assert!(within_renotify(&c, Some(-1.0)));
        let large_cfg = cfg(true, (1i64 << 53) + 1);
        let two_pow_53: f64 = 9_007_199_254_740_992.0;
        let two_pow_53_plus_2: f64 = 9_007_199_254_740_994.0;
        assert!(within_renotify(&large_cfg, Some(two_pow_53)));
        assert!(!within_renotify(&large_cfg, Some(two_pow_53_plus_2)));
        assert_eq!(
            decide(&large_cfg, true, false, Some(two_pow_53), false).unwrap(),
            StagnationCoreAction::Suppress
        );
    }
}
