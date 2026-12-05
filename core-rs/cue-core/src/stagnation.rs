//! C10: Pure task stagnation detection equivalent to `app.py::detect_task_stagnation`
//! and formal model `proofs/TaskStagnation.lean`.
//!
//! This module contains no I/O, no clock access, no database access, and no UUID
//! generation. Every input (configuration, current timestamp, candidate snapshot,
//! open notice snapshot, and latest done notice timestamp) is passed by the caller.
//!
//! Boundary notes:
//! - Reuses `TaskStagnationConfig` from C1 (`crate::config`) without redefining it.
//! - Candidate selection follows SQL `ORDER BY ct.created_at ASC, t.id ASC LIMIT 1`
//!   over `kind != 'stagnation' AND lane = 'todo'`. If the oldest candidate's
//!   `created_at` cannot be parsed, the whole detection returns
//!   `none` (`invalid_created_at`) rather than falling back to later rows.
//! - When `last_done_at` is `None`, empty, or unparseable, `detect_task_stagnation`
//!   maps it to `since_done = None` (no done notice) so notifications are never
//!   silently dropped on corrupted `done` timestamps, matching `app.py`.
//! - When an open notice exists and `age > threshold`, `Updated` returns the new
//!   `request`, `remaining`, and `request_changed`. The glue layer must only
//!   update `tasks.request` and `tasks.updated_at` (via `timestamp_after`) when
//!   `request_changed` is `true`, and must never overwrite `tasks.remaining`.

use std::fmt;

use crate::commit::{truncate_chars, TASK_LIMIT_REQUEST};
use crate::config::TaskStagnationConfig;
use crate::timestamp::parse_iso_ts;

/// Mirrors `CHECK_STAGNATION_KIND` in `app.py`.
pub const CHECK_STAGNATION_KIND: &str = "stagnation";

/// Mirrors `CHECK_STAGNATION_CHECK_NAME` in `app.py`.
pub const CHECK_STAGNATION_CHECK_NAME: &str = "task-stagnation";

/// Mirrors `CHECK_STAGNATION_TITLE` in `app.py`.
pub const CHECK_STAGNATION_TITLE: &str = "[task-stagnation] check 由来の todo タスクが滞留しています";

/// Mirrors `CHECK_STAGNATION_DONE_WHEN` in `app.py`.
pub const CHECK_STAGNATION_DONE_WHEN: &str =
    "滞留している check 由来の todo タスクを処理して done にする";

/// Mirrors `TASK_LIMITS['remaining']` in `app.py` (Unicode code points).
pub const TASK_LIMIT_REMAINING: usize = 2000;

/// `2^63` is exact in IEEE-754 `f64`. Any finite `f64 >= TWO_POW_63` is strictly
/// greater than `i64::MAX`, whereas `(i64::MAX as f64)` rounds up to `2^63`.
const TWO_POW_63: f64 = 9_223_372_036_854_775_808.0;

/// Core action corresponding to `TaskStagnation.Action` in `proofs/TaskStagnation.lean`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StagnationCoreAction {
    None,
    Create,
    Update,
    Suppress,
}

/// Snapshot row from `check_tasks` joined with `tasks` (`task_id`, `kind`, `lane`, `created_at`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StagnationCandidate {
    pub task_id: String,
    pub kind: String,
    pub lane: String,
    pub created_at: String,
}

impl StagnationCandidate {
    /// Whether this row is eligible for stagnation detection (`kind != 'stagnation' && lane == 'todo'`).
    pub fn is_candidate(&self) -> bool {
        self.lane == "todo" && self.kind != CHECK_STAGNATION_KIND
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
    /// Raw `MAX(t.updated_at)` of `done` stagnation notices.
    /// `None`, `Some("")`, or an unparseable timestamp maps to `since_done = None`
    /// (matching Python's "do not drop notification" fallback).
    pub last_done_at: Option<&'a str>,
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
        remaining: String,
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
}

impl StagnationError {
    pub fn code(&self) -> &'static str {
        match self {
            StagnationError::InvalidThreshold { .. } => "invalid_threshold",
            StagnationError::NonFiniteNumber { .. } => "invalid_request",
        }
    }
}

impl fmt::Display for StagnationError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            StagnationError::InvalidThreshold { value } => {
                write!(f, "threshold_seconds must be >= 1, got {value}")
            }
            StagnationError::NonFiniteNumber { field } => {
                write!(f, "non-finite number for field {field:?}")
            }
        }
    }
}

impl std::error::Error for StagnationError {}

/// Exact comparison `age > config.threshold_seconds` matching Python `float > int`
/// semantics (strict exceedance; `age == threshold` returns `false`) and failing
/// closed on non-finite values.
pub fn is_exceeded(config: &TaskStagnationConfig, age: f64) -> bool {
    if !age.is_finite() || age <= 0.0 {
        return false;
    }
    if age >= TWO_POW_63 {
        return true;
    }
    let whole = age.trunc() as i64;
    whole > config.threshold_seconds
        || (whole == config.threshold_seconds && age.fract() > 0.0)
}

/// Exact comparison `elapsed < config.threshold_seconds` for renotify suppression.
///
/// `since_done == None` (no done notice, or unparseable `last_done_at` mapped by
/// `detect_task_stagnation`) returns `false` so notifications are not suppressed.
pub fn within_renotify(config: &TaskStagnationConfig, since_done: Option<f64>) -> bool {
    let Some(elapsed) = since_done else {
        return false;
    };
    if !elapsed.is_finite() {
        return elapsed.is_infinite() && elapsed.is_sign_negative();
    }
    if elapsed < 0.0 {
        return true;
    }
    if elapsed >= TWO_POW_63 {
        return false;
    }
    (elapsed.trunc() as i64) < config.threshold_seconds
}

/// Pure decision function corresponding to `TaskStagnation.decide` in
/// `proofs/TaskStagnation.lean`.
///
/// Note on `since_done`: in `detect_task_stagnation`, an absent, empty, or
/// unparseable `last_done_at` is mapped to `since_done = None` (matching Python's
/// fallback of not dropping notifications when the done timestamp cannot be parsed).
pub fn decide(
    config: &TaskStagnationConfig,
    oldest_age: Option<f64>,
    has_open_notice: bool,
    since_done: Option<f64>,
) -> Result<StagnationCoreAction, StagnationError> {
    if config.threshold_seconds < 1 {
        return Err(StagnationError::InvalidThreshold {
            value: config.threshold_seconds,
        });
    }
    if let Some(age) = oldest_age {
        if !age.is_finite() {
            return Err(StagnationError::NonFiniteNumber { field: "oldest_age" });
        }
    }
    if let Some(elapsed) = since_done {
        if !elapsed.is_finite() {
            return Err(StagnationError::NonFiniteNumber { field: "since_done" });
        }
    }
    if !config.enabled {
        return Ok(StagnationCoreAction::None);
    }
    let Some(age) = oldest_age else {
        return Ok(StagnationCoreAction::None);
    };
    if !is_exceeded(config, age) {
        return Ok(StagnationCoreAction::None);
    }
    if has_open_notice {
        Ok(StagnationCoreAction::Update)
    } else if within_renotify(config, since_done) {
        Ok(StagnationCoreAction::Suppress)
    } else {
        Ok(StagnationCoreAction::Create)
    }
}

/// Select the oldest eligible candidate (`kind != 'stagnation' && lane == 'todo'`)
/// using SQLite BINARY order `(created_at ASC, task_id ASC)` and return `(oldest, total_count)`.
pub fn select_oldest_candidate(
    candidates: &[StagnationCandidate],
) -> Option<(&StagnationCandidate, usize)> {
    let mut count = 0usize;
    let mut oldest: Option<&StagnationCandidate> = None;
    for candidate in candidates {
        if !candidate.is_candidate() {
            continue;
        }
        count += 1;
        oldest = Some(match oldest {
            None => candidate,
            Some(current) => {
                let ord = candidate
                    .created_at
                    .cmp(&current.created_at)
                    .then_with(|| candidate.task_id.cmp(&current.task_id));
                if ord.is_lt() {
                    candidate
                } else {
                    current
                }
            }
        });
    }
    oldest.map(|row| (row, count))
}

fn format_age_seconds(age: f64) -> String {
    if age < TWO_POW_63 {
        (age.trunc() as i64).to_string()
    } else {
        format!("{:.0}", age.trunc())
    }
}

/// Build the 5-line stagnation `request` body (NUL stripped, truncated to 1000 code points).
pub fn build_stagnation_request(
    threshold_seconds: i64,
    oldest_task_id: &str,
    oldest_created_at: &str,
    age_seconds: &str,
    todo_check_tasks: usize,
) -> String {
    let raw = format!(
        "threshold_seconds={threshold_seconds}\n\
         oldest_task_id={oldest_task_id}\n\
         oldest_created_at={oldest_created_at}\n\
         age_seconds={age_seconds}\n\
         todo_check_tasks={todo_check_tasks}"
    );
    let no_nul = raw.replace('\0', "");
    truncate_chars(&no_nul, TASK_LIMIT_REQUEST)
}

/// Build the stagnation `remaining` summary (truncated to 2000 code points).
pub fn build_stagnation_remaining(
    oldest_task_id: &str,
    age_seconds: &str,
    todo_check_tasks: usize,
) -> String {
    let raw = format!("oldest={oldest_task_id} age={age_seconds}s todo={todo_check_tasks}");
    truncate_chars(&raw, TASK_LIMIT_REMAINING)
}

/// Decide the full C10 stagnation action and payload from a pure snapshot.
pub fn detect_task_stagnation(
    input: &DetectStagnationInput<'_>,
) -> Result<StagnationDecision, StagnationError> {
    if input.config.threshold_seconds < 1 {
        return Err(StagnationError::InvalidThreshold {
            value: input.config.threshold_seconds,
        });
    }
    if !input.now_ts.is_finite() {
        return Err(StagnationError::NonFiniteNumber { field: "now_ts" });
    }
    if !input.config.enabled {
        return Ok(StagnationDecision::Disabled);
    }

    let Some((oldest, total)) = select_oldest_candidate(input.candidates) else {
        return Ok(StagnationDecision::None {
            reason: StagnationNoneReason::NoCandidates,
            oldest_task_id: None,
        });
    };

    let Ok(created_ts) = parse_iso_ts(&oldest.created_at) else {
        return Ok(StagnationDecision::None {
            reason: StagnationNoneReason::InvalidCreatedAt,
            oldest_task_id: None,
        });
    };

    let age = input.now_ts - created_ts;
    if !age.is_finite() {
        return Err(StagnationError::NonFiniteNumber { field: "age" });
    }

    // Only parse `last_done_at` if we may need the renotify interval check;
    // an unparseable `last_done_at` maps to `since_done = None` (do not suppress).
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
        Some(age),
        input.open_notice.is_some(),
        since_done,
    )?;

    match action {
        StagnationCoreAction::None => Ok(StagnationDecision::None {
            reason: StagnationNoneReason::WithinThreshold,
            oldest_task_id: Some(oldest.task_id.clone()),
        }),
        StagnationCoreAction::Update => {
            let open = input
                .open_notice
                .expect("Update action requires open_notice");
            let age_str = format_age_seconds(age);
            let request = build_stagnation_request(
                input.config.threshold_seconds,
                &oldest.task_id,
                &oldest.created_at,
                &age_str,
                total,
            );
            let remaining = build_stagnation_remaining(&oldest.task_id, &age_str, total);
            let request_changed = open.request != request;
            Ok(StagnationDecision::Updated {
                task_id: open.task_id.clone(),
                oldest_task_id: oldest.task_id.clone(),
                request,
                remaining,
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
            let age_str = format_age_seconds(age);
            let request = build_stagnation_request(
                input.config.threshold_seconds,
                &oldest.task_id,
                &oldest.created_at,
                &age_str,
                total,
            );
            let remaining = build_stagnation_remaining(&oldest.task_id, &age_str, total);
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
        }
    }

    fn iso_utc_from_epoch(secs: i64) -> String {
        // Civil-from-days (Howard Hinnant) for clean UTC test fixtures.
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
        StagnationCandidate {
            task_id: task_id.to_string(),
            kind: kind.to_string(),
            lane: lane.to_string(),
            created_at: iso_utc_from_epoch(created_ts),
        }
    }

    const NOW_I64: i64 = 1_700_000_000;
    const NOW_F64: f64 = 1_700_000_000.0;

    // =========================================================================
    // 1. 1:1 proofs/TaskStagnation.lean theorem & example counterparts
    // =========================================================================

    #[test]
    fn c10_lean_disabled_no_action() {
        let disabled = cfg(false, 7200);
        assert_eq!(
            decide(&disabled, Some(99_999.0), false, None).unwrap(),
            StagnationCoreAction::None
        );
        assert_eq!(
            decide(&disabled, Some(99_999.0), true, Some(0.0)).unwrap(),
            StagnationCoreAction::None
        );

        let candidates = [cand("old-event", NOW_I64 - 99_999, "event", "todo")];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &disabled,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        assert_eq!(res, StagnationDecision::Disabled);
    }

    #[test]
    fn c10_lean_no_candidates_no_action() {
        let enabled = cfg(true, 7200);
        assert_eq!(
            decide(&enabled, None, false, None).unwrap(),
            StagnationCoreAction::None
        );
        assert_eq!(
            decide(&enabled, None, true, Some(10.0)).unwrap(),
            StagnationCoreAction::None
        );

        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &enabled,
            now_ts: NOW_F64,
            candidates: &[],
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        assert_eq!(
            res,
            StagnationDecision::None {
                reason: StagnationNoneReason::NoCandidates,
                oldest_task_id: None,
            }
        );
    }

    #[test]
    fn c10_lean_within_threshold_no_action() {
        let c = cfg(true, 7200);
        for age in [0.0, 100.0, 7199.999, 7200.0] {
            for open in [false, true] {
                for since_done in [None, Some(10.0), Some(9999.0)] {
                    assert_eq!(
                        decide(&c, Some(age), open, since_done).unwrap(),
                        StagnationCoreAction::None,
                        "age={age} open={open} since_done={since_done:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn c10_lean_exceeded_without_notice_creates() {
        let c = cfg(true, 7200);
        assert_eq!(
            decide(&c, Some(7201.0), false, None).unwrap(),
            StagnationCoreAction::Create
        );
        assert_eq!(
            decide(&c, Some(7201.0), false, Some(7200.0)).unwrap(),
            StagnationCoreAction::Create
        );
    }

    #[test]
    fn c10_lean_exceeded_with_notice_updates() {
        let c = cfg(true, 7200);
        for since_done in [None, Some(0.0), Some(7199.0), Some(7200.0)] {
            assert_eq!(
                decide(&c, Some(7201.0), true, since_done).unwrap(),
                StagnationCoreAction::Update
            );
        }
    }

    #[test]
    fn c10_lean_recovery_no_create() {
        let c = cfg(true, 7200);
        for age in [0.0, 10.0, 7200.0] {
            for open in [false, true] {
                for since_done in [None, Some(0.0), Some(10_000.0)] {
                    assert_ne!(
                        decide(&c, Some(age), open, since_done).unwrap(),
                        StagnationCoreAction::Create
                    );
                }
            }
        }
    }

    #[test]
    fn c10_lean_repeated_detection_does_not_create_second() {
        let c = cfg(true, 7200);
        assert_eq!(
            decide(&c, Some(7201.0), false, None).unwrap(),
            StagnationCoreAction::Create
        );
        assert_eq!(
            decide(&c, Some(7202.0), true, None).unwrap(),
            StagnationCoreAction::Update
        );
    }

    #[test]
    fn c10_lean_done_within_interval_suppresses() {
        let c = cfg(true, 7200);
        for elapsed in [0.0, 1.0, 7199.0, 7199.999] {
            let action = decide(&c, Some(7201.0), false, Some(elapsed)).unwrap();
            assert_eq!(action, StagnationCoreAction::Suppress);
        }
    }

    #[test]
    fn c10_lean_done_within_interval_no_create() {
        let c = cfg(true, 7200);
        for elapsed in [0.0, 1.0, 7199.0, 7199.999] {
            let action = decide(&c, Some(7201.0), false, Some(elapsed)).unwrap();
            assert_ne!(action, StagnationCoreAction::Create);
        }
    }

    #[test]
    fn c10_lean_done_after_interval_creates() {
        let c = cfg(true, 7200);
        for elapsed in [7200.0, 7200.001, 10_000.0] {
            assert_eq!(
                decide(&c, Some(7201.0), false, Some(elapsed)).unwrap(),
                StagnationCoreAction::Create
            );
        }
    }

    #[test]
    fn c10_lean_open_notice_updates_within_interval() {
        let c = cfg(true, 7200);
        assert_eq!(
            decide(&c, Some(7201.0), true, Some(100.0)).unwrap(),
            StagnationCoreAction::Update
        );
        let candidates = [cand("old-event", NOW_I64 - 7201, "event", "todo")];
        let notice = OpenStagnationNotice {
            task_id: "notice-1".to_string(),
            request: "old".to_string(),
        };
        let done_iso = iso_utc_from_epoch(NOW_I64 - 100);
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: Some(&notice),
            last_done_at: Some(&done_iso),
        })
        .unwrap();
        assert!(matches!(res, StagnationDecision::Updated { .. }));
    }

    #[test]
    fn c10_lean_oldest_candidate_age_example() {
        // oldestCandidateAge [1, 100, 50] = some 100
        let candidates = [
            cand("age-1", NOW_I64 - 1, "event", "todo"),
            cand("age-100", NOW_I64 - 100, "event", "todo"),
            cand("age-50", NOW_I64 - 50, "fault", "todo"),
        ];
        let (oldest, count) = select_oldest_candidate(&candidates).unwrap();
        assert_eq!(oldest.task_id, "age-100");
        assert_eq!(count, 3);
    }

    #[test]
    fn c10_lean_full_pipeline_example() {
        // Full pipeline example: threshold=7200, event=7201s, fault=10s -> Create
        let c = cfg(true, 7200);
        let pipeline_cands = [
            cand("ev-7201", NOW_I64 - 7201, "event", "todo"),
            cand("fault-10", NOW_I64 - 10, "fault", "todo"),
        ];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &pipeline_cands,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        match res {
            StagnationDecision::Created { oldest_task_id, .. } => {
                assert_eq!(oldest_task_id, "ev-7201");
            }
            other => panic!("expected Created, got {other:?}"),
        }
    }

    #[test]
    fn c10_lean_stagnation_notice_is_not_candidate() {
        let notice = cand("old-notice", NOW_I64 - 9999, CHECK_STAGNATION_KIND, "todo");
        assert!(!notice.is_candidate());
        assert!(select_oldest_candidate(&[notice]).is_none());
    }

    #[test]
    fn c10_lean_stagnation_only_never_fires() {
        let c = cfg(true, 100);
        let candidates = [cand(
            "old-notice",
            NOW_I64 - 9999,
            CHECK_STAGNATION_KIND,
            "todo",
        )];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        assert_eq!(
            res,
            StagnationDecision::None {
                reason: StagnationNoneReason::NoCandidates,
                oldest_task_id: None,
            }
        );
    }

    #[test]
    fn c10_lean_boundary_examples() {
        let c = cfg(true, 7200);
        assert_eq!(
            decide(&c, Some(7200.0), false, None).unwrap(),
            StagnationCoreAction::None
        );
        assert_eq!(
            decide(&c, Some(7201.0), false, None).unwrap(),
            StagnationCoreAction::Create
        );
        assert_eq!(
            decide(&c, Some(7201.0), false, Some(7199.0)).unwrap(),
            StagnationCoreAction::Suppress
        );
        assert_eq!(
            decide(&c, Some(7201.0), false, Some(7200.0)).unwrap(),
            StagnationCoreAction::Create
        );
        assert_eq!(
            decide(&cfg(false, 7200), Some(7201.0), false, Some(0.0)).unwrap(),
            StagnationCoreAction::None
        );
    }

    // =========================================================================
    // 2. Ported from tests/test_stagnation.py
    // =========================================================================

    #[test]
    fn c10_py_threshold_exceeded_creates_once_and_updates_same_notice() {
        let c = cfg(true, 7200);
        let created_ts = NOW_I64 - 7201;
        let candidates = [cand("old-event", created_ts, "event", "todo")];

        let first = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();

        let created_spec = match first {
            StagnationDecision::Created {
                oldest_task_id,
                task,
            } => {
                assert_eq!(oldest_task_id, "old-event");
                assert_eq!(task.check_name, "task-stagnation");
                assert_eq!(task.kind, "stagnation");
                assert_eq!(task.dedup_key, "");
                assert_eq!(task.title, CHECK_STAGNATION_TITLE);
                assert_eq!(task.done_when, CHECK_STAGNATION_DONE_WHEN);
                assert_eq!(task.lane, "todo");
                assert_eq!(task.task_kind, "monitor");
                assert_eq!(task.skill, "");
                assert_eq!(task.needs_wake, 1);
                assert!(task.request.contains("oldest_task_id=old-event"));
                assert!(task.request.contains("threshold_seconds=7200"));
                assert!(task.request.contains("age_seconds=7201"));
                assert!(task.request.contains("todo_check_tasks=1"));
                assert_eq!(task.remaining, "oldest=old-event age=7201s todo=1");
                task
            }
            other => panic!("expected Created, got {other:?}"),
        };

        let open = OpenStagnationNotice {
            task_id: "notice-1".to_string(),
            request: created_spec.request,
        };
        let second = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64 + 1.0,
            candidates: &candidates,
            open_notice: Some(&open),
            last_done_at: None,
        })
        .unwrap();
        match second {
            StagnationDecision::Updated {
                task_id,
                oldest_task_id,
                request,
                remaining,
                request_changed,
            } => {
                assert_eq!(task_id, "notice-1");
                assert_eq!(oldest_task_id, "old-event");
                assert!(request.contains("age_seconds=7202"));
                assert_eq!(remaining, "oldest=old-event age=7202s todo=1");
                assert!(request_changed);
            }
            other => panic!("expected Updated, got {other:?}"),
        }
    }

    #[test]
    fn c10_py_recovery_creates_no_new_notice_and_fresh_tasks_ignored() {
        let c = cfg(true, 7200);
        let old_done = [cand("old-event", NOW_I64 - 7201, "event", "done")];
        let open = OpenStagnationNotice {
            task_id: "notice-1".to_string(),
            request: "prior".to_string(),
        };
        let after_recovery = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64 + 1.0,
            candidates: &old_done,
            open_notice: Some(&open),
            last_done_at: None,
        })
        .unwrap();
        assert_eq!(
            after_recovery,
            StagnationDecision::None {
                reason: StagnationNoneReason::NoCandidates,
                oldest_task_id: None,
            }
        );

        let fresh = [cand("fresh-event", NOW_I64 + 1 - 10, "event", "todo")];
        let after_fresh = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64 + 2.0,
            candidates: &fresh,
            open_notice: None,
            last_done_at: Some(&iso_utc_from_epoch(NOW_I64 + 1)),
        })
        .unwrap();
        assert_eq!(
            after_fresh,
            StagnationDecision::None {
                reason: StagnationNoneReason::WithinThreshold,
                oldest_task_id: Some("fresh-event".to_string()),
            }
        );
    }

    #[test]
    fn c10_py_done_notice_suppresses_renotify_until_interval_passes() {
        let c = cfg(true, 7200);
        let candidates = [cand("old-event", NOW_I64 - 7201, "event", "todo")];
        let done_at = NOW_I64 + 10;
        let done_iso = iso_utc_from_epoch(done_at);

        let suppressed = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: (done_at + 7199) as f64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: Some(&done_iso),
        })
        .unwrap();
        assert_eq!(
            suppressed,
            StagnationDecision::Suppressed {
                reason: StagnationSuppressReason::RenotifyInterval,
                last_done_at: done_iso.clone(),
                oldest_task_id: "old-event".to_string(),
            }
        );

        let created = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: (done_at + 7200) as f64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: Some(&done_iso),
        })
        .unwrap();
        assert!(matches!(created, StagnationDecision::Created { .. }));

        let second_done_iso = iso_utc_from_epoch(done_at + 7201);
        let suppressed_again = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: (done_at + 7202) as f64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: Some(&second_done_iso),
        })
        .unwrap();
        assert!(matches!(
            suppressed_again,
            StagnationDecision::Suppressed { .. }
        ));
    }

    #[test]
    fn c10_py_open_notice_updated_even_with_done_history_within_interval() {
        let c = cfg(true, 7200);
        let candidates = [cand("old-event", NOW_I64 - 7201, "event", "todo")];
        let done_at = NOW_I64 + 10;
        let done_iso = iso_utc_from_epoch(done_at);
        let open = OpenStagnationNotice {
            task_id: "second-notice".to_string(),
            request: "old".to_string(),
        };

        let updated = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: (done_at + 7201) as f64,
            candidates: &candidates,
            open_notice: Some(&open),
            last_done_at: Some(&done_iso),
        })
        .unwrap();
        assert!(matches!(
            updated,
            StagnationDecision::Updated {
                ref task_id,
                request_changed: true,
                ..
            } if task_id == "second-notice"
        ));
    }

    #[test]
    fn c10_py_no_check_tasks_returns_none_no_candidates() {
        let c = cfg(true, 7200);
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &[],
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        assert_eq!(
            res,
            StagnationDecision::None {
                reason: StagnationNoneReason::NoCandidates,
                oldest_task_id: None,
            }
        );
    }

    #[test]
    fn c10_py_disabled_and_default_config_do_nothing() {
        let candidates = [cand("old-event", NOW_I64 - 99_999, "event", "todo")];
        let disabled = cfg(false, 10);
        assert_eq!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &disabled,
                now_ts: NOW_F64,
                candidates: &candidates,
                open_notice: None,
                last_done_at: None,
            })
            .unwrap(),
            StagnationDecision::Disabled
        );

        let default_cfg = TaskStagnationConfig::default();
        assert!(!default_cfg.enabled);
        assert_eq!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &default_cfg,
                now_ts: NOW_F64 + 1.0,
                candidates: &candidates,
                open_notice: None,
                last_done_at: None,
            })
            .unwrap(),
            StagnationDecision::Disabled
        );
    }

    #[test]
    fn c10_py_only_ages_strictly_above_threshold_create_notice() {
        let c = cfg(true, 100);
        let at_boundary = [cand("at-boundary", NOW_I64 - 100, "event", "todo")];
        assert_eq!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &at_boundary,
                open_notice: None,
                last_done_at: None,
            })
            .unwrap(),
            StagnationDecision::None {
                reason: StagnationNoneReason::WithinThreshold,
                oldest_task_id: Some("at-boundary".to_string()),
            }
        );

        let over_boundary = [cand("over-boundary", NOW_I64 - 100, "event", "todo")];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64 + 1.0,
            candidates: &over_boundary,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        assert!(matches!(
            res,
            StagnationDecision::Created { ref oldest_task_id, .. } if oldest_task_id == "over-boundary"
        ));
    }

    #[test]
    fn c10_py_all_non_stagnation_check_kinds_are_candidates() {
        let c = cfg(true, 100);
        let candidates = [
            cand("newer-event", NOW_I64 - 150, "event", "todo"),
            cand("older-fault", NOW_I64 - 250, "fault", "todo"),
            cand("doing-fault", NOW_I64 - 500, "fault", "doing"),
        ];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64 + 1.0,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        match res {
            StagnationDecision::Created {
                oldest_task_id,
                task,
            } => {
                assert_eq!(oldest_task_id, "older-fault");
                assert!(task.request.contains("oldest_task_id=older-fault"));
                assert!(task.request.contains("todo_check_tasks=2"));
            }
            other => panic!("expected Created, got {other:?}"),
        }
    }

    #[test]
    fn c10_py_stagnation_notice_itself_is_not_candidate() {
        let c = cfg(true, 100);
        let candidates = [cand("old-notice", NOW_I64 - 999_999, "stagnation", "todo")];
        let open = OpenStagnationNotice {
            task_id: "old-notice".to_string(),
            request: String::new(),
        };
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: Some(&open),
            last_done_at: None,
        })
        .unwrap();
        assert_eq!(
            res,
            StagnationDecision::None {
                reason: StagnationNoneReason::NoCandidates,
                oldest_task_id: None,
            }
        );
    }

    #[test]
    fn c10_py_request_has_fixed_five_lines_without_check_name() {
        let c = cfg(true, 100);
        let candidates = [cand("old-event", NOW_I64 - 101, "event", "todo")];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        match res {
            StagnationDecision::Created { task, .. } => {
                let keys: Vec<&str> = task
                    .request
                    .lines()
                    .map(|line| line.split('=').next().unwrap())
                    .collect();
                assert_eq!(
                    keys,
                    vec![
                        "threshold_seconds",
                        "oldest_task_id",
                        "oldest_created_at",
                        "age_seconds",
                        "todo_check_tasks",
                    ]
                );
            }
            other => panic!("expected Created, got {other:?}"),
        }
    }

    // =========================================================================
    // 3. Additional boundaries, tie-breaks, truncation, and fail-closed tests
    // =========================================================================

    #[test]
    fn c10_oldest_invalid_created_at_short_circuits_even_with_valid_later_candidates() {
        let c = cfg(true, 100);
        // "0000-bad" sorts before "2023-..." in ORDER BY ct.created_at ASC.
        let candidates = [
            cand("valid-old", NOW_I64 - 500, "event", "todo"),
            StagnationCandidate {
                task_id: "invalid-first".to_string(),
                kind: "event".to_string(),
                lane: "todo".to_string(),
                created_at: "0000-bad".to_string(),
            },
        ];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        assert_eq!(
            res,
            StagnationDecision::None {
                reason: StagnationNoneReason::InvalidCreatedAt,
                oldest_task_id: None,
            }
        );
    }

    #[test]
    fn c10_created_at_tiebreak_uses_task_id_asc() {
        let c = cfg(true, 100);
        let candidates = [
            cand("task-b", NOW_I64 - 200, "event", "todo"),
            cand("task-a", NOW_I64 - 200, "fault", "todo"),
        ];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        match res {
            StagnationDecision::Created { oldest_task_id, .. } => {
                assert_eq!(oldest_task_id, "task-a");
            }
            other => panic!("expected Created, got {other:?}"),
        }
    }

    #[test]
    fn c10_unparseable_and_empty_done_at_fall_back_to_since_done_none_and_create() {
        let c = cfg(true, 100);
        let candidates = [cand("old-event", NOW_I64 - 101, "event", "todo")];

        for bad_done in [Some("not-a-timestamp"), Some("")] {
            let res = detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &candidates,
                open_notice: None,
                last_done_at: bad_done,
            })
            .unwrap();
            assert!(
                matches!(res, StagnationDecision::Created { .. }),
                "last_done_at={bad_done:?} must fall back to since_done=None and create"
            );
        }
    }

    #[test]
    fn c10_updated_unchanged_request_sets_request_changed_false() {
        let c = cfg(true, 100);
        let candidates = [cand("old-event", NOW_I64 - 101, "event", "todo")];
        let first = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        let req = match first {
            StagnationDecision::Created { task, .. } => task.request,
            other => panic!("expected Created, got {other:?}"),
        };

        let open = OpenStagnationNotice {
            task_id: "notice-1".to_string(),
            request: req.clone(),
        };
        let second = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64 + 0.5, // int(101.5) == 101 -> request unchanged
            candidates: &candidates,
            open_notice: Some(&open),
            last_done_at: None,
        })
        .unwrap();
        match second {
            StagnationDecision::Updated {
                task_id,
                request,
                request_changed,
                ..
            } => {
                assert_eq!(task_id, "notice-1");
                assert_eq!(request, req);
                assert!(!request_changed);
            }
            other => panic!("expected Updated, got {other:?}"),
        }
    }

    #[test]
    fn c10_age_truncation_fractional_boundaries_and_negative_age() {
        let c = cfg(true, 100);
        let candidates = [cand("t1", NOW_I64 - 100, "event", "todo")];

        // Exact threshold (100.0) -> within_threshold
        assert_eq!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &candidates,
                open_notice: None,
                last_done_at: None,
            })
            .unwrap(),
            StagnationDecision::None {
                reason: StagnationNoneReason::WithinThreshold,
                oldest_task_id: Some("t1".to_string()),
            }
        );

        // Slightly over threshold (100.9 -> age_seconds=100 by int(age) truncation)
        let slightly_over = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64 + 0.9,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        match slightly_over {
            StagnationDecision::Created { task, .. } => {
                assert!(task.request.contains("age_seconds=100\n"));
                assert_eq!(task.remaining, "oldest=t1 age=100s todo=1");
            }
            other => panic!("expected Created, got {other:?}"),
        }

        // Future created_at -> negative age -> within_threshold (never creates)
        let future_cands = [cand("future", NOW_I64 + 50, "event", "todo")];
        assert_eq!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &future_cands,
                open_notice: None,
                last_done_at: None,
            })
            .unwrap(),
            StagnationDecision::None {
                reason: StagnationNoneReason::WithinThreshold,
                oldest_task_id: Some("future".to_string()),
            }
        );

        // i64::MAX threshold precision check:
        // (i64::MAX as f64) rounds up to 2^63, which strictly exceeds i64::MAX.
        let max_cfg = cfg(true, i64::MAX);
        assert!(!is_exceeded(&max_cfg, 9_223_372_036_854_774_784.0));
        assert!(is_exceeded(&max_cfg, 9_223_372_036_854_775_808.0));
        assert!(within_renotify(
            &max_cfg,
            Some(9_223_372_036_854_774_784.0)
        ));
        assert!(!within_renotify(
            &max_cfg,
            Some(9_223_372_036_854_775_808.0)
        ));
    }

    #[test]
    fn c10_request_1000_remaining_2000_truncation_and_nul_removal() {
        let c = cfg(true, 100);
        // Long multibyte task_id + embedded NUL in task_id.
        let long_id = format!("id\0-{}", "あ".repeat(1200));
        let candidates = [StagnationCandidate {
            task_id: long_id,
            kind: "event".to_string(),
            lane: "todo".to_string(),
            created_at: iso_utc_from_epoch(NOW_I64 - 200),
        }];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
        })
        .unwrap();
        match res {
            StagnationDecision::Created { task, .. } => {
                assert!(!task.request.contains('\0'));
                assert_eq!(task.request.chars().count(), TASK_LIMIT_REQUEST);
                assert!(task.remaining.chars().count() <= TASK_LIMIT_REMAINING);
            }
            other => panic!("expected Created, got {other:?}"),
        }

        // Exact 1000 / 2000 boundaries (999 / 1000 / 1001 and 1999 / 2000 / 2001).
        let req_base = build_stagnation_request(1, "", "2023-11-14T22:13:20Z", "2", 1).chars().count();
        let req_999 = build_stagnation_request(1, &"x".repeat(999 - req_base), "2023-11-14T22:13:20Z", "2", 1);
        let req_1000 = build_stagnation_request(1, &"x".repeat(1000 - req_base), "2023-11-14T22:13:20Z", "2", 1);
        let req_1001 = build_stagnation_request(1, &"x".repeat(1001 - req_base), "2023-11-14T22:13:20Z", "2", 1);
        assert_eq!(req_999.chars().count(), 999);
        assert_eq!(req_1000.chars().count(), 1000);
        assert_eq!(req_1001.chars().count(), 1000);
        assert!(req_1000.ends_with("todo_check_tasks=1"));
        assert!(!req_1001.ends_with("todo_check_tasks=1"));

        let rem_base = build_stagnation_remaining("", "2", 1).chars().count();
        let rem_1999 = build_stagnation_remaining(&"y".repeat(1999 - rem_base), "2", 1);
        let rem_2000 = build_stagnation_remaining(&"y".repeat(2000 - rem_base), "2", 1);
        let rem_2001 = build_stagnation_remaining(&"y".repeat(2001 - rem_base), "2", 1);
        assert_eq!(rem_1999.chars().count(), 1999);
        assert_eq!(rem_2000.chars().count(), 2000);
        assert_eq!(rem_2001.chars().count(), 2000);
        assert!(rem_2000.ends_with("todo=1"));
        assert!(rem_2001.ends_with("todo="));
    }

    #[test]
    fn c10_rejects_invalid_threshold_and_non_finite_numbers_fail_closed() {
        for bad_thresh in [0, -1, i64::MIN] {
            let bad_cfg = cfg(true, bad_thresh);
            assert_eq!(
                detect_task_stagnation(&DetectStagnationInput {
                    config: &bad_cfg,
                    now_ts: NOW_F64,
                    candidates: &[],
                    open_notice: None,
                    last_done_at: None,
                })
                .unwrap_err(),
                StagnationError::InvalidThreshold { value: bad_thresh }
            );
            assert_eq!(
                decide(&cfg(false, bad_thresh), None, false, None).unwrap_err(),
                StagnationError::InvalidThreshold { value: bad_thresh }
            );
        }

        let ok_cfg = cfg(true, 100);
        for non_finite in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            assert_eq!(
                detect_task_stagnation(&DetectStagnationInput {
                    config: &ok_cfg,
                    now_ts: non_finite,
                    candidates: &[],
                    open_notice: None,
                    last_done_at: None,
                })
                .unwrap_err(),
                StagnationError::NonFiniteNumber { field: "now_ts" }
            );
            assert_eq!(
                decide(&ok_cfg, Some(non_finite), false, None).unwrap_err(),
                StagnationError::NonFiniteNumber {
                    field: "oldest_age"
                }
            );
            assert_eq!(
                decide(&ok_cfg, Some(101.0), false, Some(non_finite)).unwrap_err(),
                StagnationError::NonFiniteNumber {
                    field: "since_done"
                }
            );
            assert!(!is_exceeded(&ok_cfg, non_finite));
        }
    }
}
