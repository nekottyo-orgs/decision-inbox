//! C11: Pure wake recovery, candidate ordering, delivery fallback, pass
//! state-transition, and failure-reason sanitization logic equivalent to
//! `app.py::run_wake_pass`, `app.py::_deliver_wake_run_inbox`,
//! `app.py::_sanitize_wake_failure_reason`, and
//! `app.py::_format_wake_failure_reasons`, aligned with the minimal delivery
//! model `shouldSendWake` / `wakeDelivered` in `proofs/CheckRunner.lean`.
//!
//! Boundary notes:
//! - No DB, no clock, no subprocess execution, and no environment lookup.
//! - DB busy/contention early exit (`stop_on_db_contention`) in `run_wake_pass`
//!   is a glue concern and is intentionally excluded from the core transition
//!   rules. When glue hits SQLite busy/locked contention after delivering a
//!   candidate, it persists/returns `(failed_ids, truncated=true, attempted)`
//!   directly without feeding an incomplete tail to `evaluate_wake_pass`.
//! - Recovery sets `needs_wake = 0` for `needs_wake = 1` rows lacking a matching
//!   `(lane == "todo" && pane == "" && run == "")` task, and never touches
//!   `notified_at` (it stays `NULL`).
//! - When `delivery_enabled == false`, candidate selection and delivery
//!   judgement are skipped completely (recovery only).

use std::collections::HashSet;
use std::fmt;

use crate::config::is_non_blank_no_nul;
use crate::events::is_python_whitespace;
use crate::timestamp::{parse_iso_ts, TimestampError};

/// Mirrors `CHECK_WAKE_PASS_BUDGET_SEC` in `app.py`.
pub const CHECK_WAKE_PASS_BUDGET_SEC: f64 = 20.0;

/// Mirrors `CHECK_WAKE_ITEM_TIMEOUT_SEC` in `app.py`.
pub const CHECK_WAKE_ITEM_TIMEOUT_SEC: f64 = 5.0;

/// Mirrors `CHECK_WAKE_CB_LIMIT` in `app.py`.
pub const CHECK_WAKE_CB_LIMIT: usize = 2;

/// Mirrors `CHECK_WAKE_REASON_LOG_LIMIT` in `app.py`.
pub const CHECK_WAKE_REASON_LOG_LIMIT: usize = 200;

/// Legacy `run-inbox issue-periodic` stderr line 1 when `check` periodic tag is unsupported.
pub const WAKE_LEGACY_UNSUPPORTED_PERIODIC_ERR: &str = "--periodic は health / drift / review";

/// Legacy `run-inbox` stderr line 1 when `--periodic` option itself is unknown.
pub const WAKE_LEGACY_UNKNOWN_OPTION_ERR: &str = "不明なオプション: --periodic";

/// Minimal issue status model matching `CheckRunner.WakeIssue` in `proofs/CheckRunner.lean`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WakeIssue {
    Issued,
    Unsupported,
    Failed,
}

impl WakeIssue {
    pub fn as_str(&self) -> &'static str {
        match self {
            WakeIssue::Issued => "issued",
            WakeIssue::Unsupported => "unsupported",
            WakeIssue::Failed => "failed",
        }
    }
}

/// Lean `CheckRunner.shouldSendWake`: attempt `send` only if time remains and issue did not fail.
pub fn should_send_wake(issue: WakeIssue, has_time: bool) -> bool {
    has_time && issue != WakeIssue::Failed
}

/// Lean `CheckRunner.wakeDelivered`: delivery succeeds iff `shouldSendWake` holds and `send` succeeded.
pub fn wake_delivered(issue: WakeIssue, has_time: bool, sent: bool) -> bool {
    should_send_wake(issue, has_time) && sent
}

/// Joined `tasks` row state for a `check_tasks` entry (`None` if no matching row in `tasks`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakeTaskState {
    pub lane: String,
    pub pane: String,
    pub run: String,
}

impl WakeTaskState {
    /// Whether the task satisfies `(lane='todo' AND pane='' AND run='')`.
    pub fn is_wake_eligible(&self) -> bool {
        self.lane == "todo" && self.pane.is_empty() && self.run.is_empty()
    }
}

/// Snapshot row of `check_tasks` joined with optional `tasks` state.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakeCheckTaskRow {
    pub task_id: String,
    pub check_name: String,
    pub kind: String,
    pub dedup_key: String,
    pub skill: String,
    pub needs_wake: bool,
    pub notified_at: Option<String>,
    pub last_wake_attempt_at: Option<String>,
    pub created_at: String,
    pub task: Option<WakeTaskState>,
}

/// Recovery update item for a `check_tasks` row.
///
/// Invariant: recovery only sets `needs_wake = 0` and never updates `notified_at`
/// (`notified_at` remains `NULL` in SQLite).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakeRecoveryItem {
    pub task_id: String,
    pub needs_wake: u8,
    /// Explicit invariant witness: `notified_at` is never modified on recovery.
    pub preserves_notified_at: bool,
}

/// Recovery plan returned by `select_wake_recoveries`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakeRecoveryPlan {
    pub items: Vec<WakeRecoveryItem>,
    /// Always `false`: recovery never writes `notified_at`.
    pub sets_notified_at: bool,
}

/// Ordered candidate for wake delivery.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakeCandidate {
    pub task_id: String,
    pub check_name: String,
    pub kind: String,
    pub dedup_key: String,
    pub skill: String,
    pub created_at: String,
    pub last_wake_attempt_at: Option<String>,
}

/// Output of candidate selection, explicitly representing `delivery_enabled=false`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WakeCandidateSelection {
    /// `delivery_enabled == false`: candidate selection and delivery judgement are omitted.
    DeliveryDisabled,
    Enabled { candidates: Vec<WakeCandidate> },
}

/// Combined preparation plan (recovery + candidate selection).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakePreparationPlan {
    pub recovery: WakeRecoveryPlan,
    pub selection: WakeCandidateSelection,
}

/// Observed outcome for a single candidate slot in a wake pass.
#[derive(Debug, Clone, PartialEq)]
pub struct WakeDeliveryOutcome {
    pub task_id: String,
    pub delivered: bool,
    /// ISO-8601 attempt timestamp captured before calling `deliver_fn` (required when attempted).
    pub attempt_at: Option<String>,
    /// Remaining pass budget immediately before attempting this candidate (`pass_deadline - mono()`).
    pub remaining_budget_sec: f64,
}

/// State transition for one attempted wake candidate.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WakeCandidateTransition {
    Delivered {
        task_id: String,
        needs_wake: u8,
        notified_at: String,
        last_wake_attempt_at: String,
    },
    Failed {
        task_id: String,
        needs_wake: u8,
        last_wake_attempt_at: String,
        /// Explicit invariant witness: failed delivery leaves `notified_at` untouched.
        preserves_notified_at: bool,
    },
}

impl WakeCandidateTransition {
    pub fn task_id(&self) -> &str {
        match self {
            WakeCandidateTransition::Delivered { task_id, .. }
            | WakeCandidateTransition::Failed { task_id, .. } => task_id,
        }
    }

    pub fn needs_wake(&self) -> u8 {
        match self {
            WakeCandidateTransition::Delivered { needs_wake, .. }
            | WakeCandidateTransition::Failed { needs_wake, .. } => *needs_wake,
        }
    }

    pub fn notified_at(&self) -> Option<&str> {
        match self {
            WakeCandidateTransition::Delivered { notified_at, .. } => Some(notified_at.as_str()),
            WakeCandidateTransition::Failed { .. } => None,
        }
    }

    pub fn last_wake_attempt_at(&self) -> &str {
        match self {
            WakeCandidateTransition::Delivered {
                last_wake_attempt_at,
                ..
            }
            | WakeCandidateTransition::Failed {
                last_wake_attempt_at,
                ..
            } => last_wake_attempt_at.as_str(),
        }
    }
}

/// Result of evaluating a wake pass over ordered candidates and delivery outcomes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakePassDecision {
    pub transitions: Vec<WakeCandidateTransition>,
    pub failed_task_ids: Vec<String>,
    pub truncated: bool,
    pub attempted_count: usize,
}

/// Observed result of running `run-inbox issue-periodic`.
#[derive(Debug, Clone, PartialEq)]
pub struct WakeIssueResult {
    pub timed_out: bool,
    pub exit_code: Option<i64>,
    pub stderr: String,
    pub remaining_after_issue: f64,
}

/// Pure delivery message and fallback plan for `_deliver_wake_run_inbox`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakeDeliveryPlan {
    pub body: String,
    pub issue_periodic_args: Vec<&'static str>,
    pub issue_message: String,
    pub post_issue: Option<WakePostIssuePlan>,
}

/// Decision after evaluating `run-inbox issue-periodic` output and remaining deadline.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WakePostIssuePlan {
    pub issue_status: WakeIssue,
    pub should_send: bool,
    /// CLI flags determined from the `issue-periodic` step (`["--periodic", "check"]`
    /// on `Issued`, `[]` otherwise). Intentionally populated from `issue_status` even
    /// when `should_send` is `false` (e.g., `remaining_after_issue <= 0.0` after
    /// `Issued`), matching `app.py::_deliver_wake_run_inbox` where `periodic` is
    /// selected prior to the send-timeout check.
    pub send_periodic_args: Vec<&'static str>,
    pub send_message: Option<String>,
    pub error: Option<String>,
}

/// Errors returned on invalid / inconsistent wake inputs (fail-closed).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WakeError {
    InvalidTaskId { detail: &'static str },
    InvalidCheckName { detail: &'static str },
    InvalidKind { kind: String },
    InvalidSkill { detail: &'static str },
    DuplicateTaskId { task_id: String },
    NonFiniteNumber { field: &'static str },
    InvalidItemTimeout { value: String },
    InvalidCbLimit { value: usize },
    InvalidTimestamp(TimestampError),
    MissingAttemptTimestamp { task_id: String },
    InconsistentDeliveryOutcome { task_id: String, detail: &'static str },
    MissingDeliveryOutcome { task_id: String },
    UnexpectedDeliveryOutcomes { extra_count: usize },
    MismatchedTaskId { expected: String, actual: String },
}

impl WakeError {
    pub fn code(&self) -> &'static str {
        match self {
            WakeError::InvalidTimestamp(_) => "invalid_timestamp",
            _ => "invalid_request",
        }
    }
}

impl From<TimestampError> for WakeError {
    fn from(value: TimestampError) -> Self {
        Self::InvalidTimestamp(value)
    }
}

impl fmt::Display for WakeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            WakeError::InvalidTaskId { detail } => write!(f, "invalid task_id: {detail}"),
            WakeError::InvalidCheckName { detail } => write!(f, "invalid check_name: {detail}"),
            WakeError::InvalidKind { kind } => {
                write!(f, "invalid kind {kind:?}; expected event, fault, or stagnation")
            }
            WakeError::InvalidSkill { detail } => write!(f, "invalid skill: {detail}"),
            WakeError::DuplicateTaskId { task_id } => {
                write!(f, "duplicate task_id in snapshot: {task_id:?}")
            }
            WakeError::NonFiniteNumber { field } => {
                write!(f, "non-finite number for field {field:?}")
            }
            WakeError::InvalidItemTimeout { value } => {
                write!(f, "item_timeout must be >= 0, got {value}")
            }
            WakeError::InvalidCbLimit { value } => {
                write!(f, "cb_limit must be >= 1, got {value}")
            }
            WakeError::InvalidTimestamp(err) => err.fmt(f),
            WakeError::MissingAttemptTimestamp { task_id } => {
                write!(f, "missing attempt_at for attempted candidate {task_id:?}")
            }
            WakeError::InconsistentDeliveryOutcome { task_id, detail } => {
                write!(f, "inconsistent delivery outcome for {task_id:?}: {detail}")
            }
            WakeError::MissingDeliveryOutcome { task_id } => {
                write!(f, "missing delivery outcome for candidate {task_id:?}")
            }
            WakeError::UnexpectedDeliveryOutcomes { extra_count } => {
                write!(
                    f,
                    "received {extra_count} unexpected trailing delivery outcome(s) beyond inspected candidates"
                )
            }
            WakeError::MismatchedTaskId { expected, actual } => {
                write!(
                    f,
                    "delivery outcome task_id mismatch: expected {expected:?}, got {actual:?}"
                )
            }
        }
    }
}

impl std::error::Error for WakeError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            WakeError::InvalidTimestamp(err) => Some(err),
            _ => None,
        }
    }
}

fn validate_task_id(task_id: &str) -> Result<(), WakeError> {
    if task_id.is_empty() || task_id.contains('\0') {
        return Err(WakeError::InvalidTaskId {
            detail: "task_id must be non-empty without NUL",
        });
    }
    Ok(())
}

/// Validate snapshot rows for `task_id` (non-empty, no NUL, unique) and
/// ISO-8601 timestamps (`created_at`, `last_wake_attempt_at`, `notified_at`).
///
/// Intentionally does not validate `check_name`, `kind`, or `skill` here
/// (metadata validation runs at delivery time in `build_wake_body` /
/// `plan_wake_delivery`), matching `app.py::run_wake_pass`.
fn validate_wake_rows(rows: &[WakeCheckTaskRow]) -> Result<(), WakeError> {
    let mut seen = HashSet::with_capacity(rows.len());
    for row in rows {
        validate_task_id(&row.task_id)?;
        if !seen.insert(row.task_id.as_str()) {
            return Err(WakeError::DuplicateTaskId {
                task_id: row.task_id.clone(),
            });
        }
        parse_iso_ts(&row.created_at)?;
        if let Some(ref ts) = row.last_wake_attempt_at {
            parse_iso_ts(ts)?;
        }
        if let Some(ref ts) = row.notified_at {
            parse_iso_ts(ts)?;
        }
    }
    Ok(())
}

/// Select `needs_wake=1` rows for recovery when no matching `tasks` row exists
/// or the task no longer satisfies `(lane='todo' AND pane='' AND run='')`.
///
/// Recovery only sets `needs_wake=0` and never updates `notified_at` (stays NULL).
pub fn select_wake_recoveries(rows: &[WakeCheckTaskRow]) -> Result<WakeRecoveryPlan, WakeError> {
    validate_wake_rows(rows)?;
    let items = rows
        .iter()
        .filter(|row| {
            row.needs_wake
                && !row
                    .task
                    .as_ref()
                    .is_some_and(WakeTaskState::is_wake_eligible)
        })
        .map(|row| WakeRecoveryItem {
            task_id: row.task_id.clone(),
            needs_wake: 0,
            preserves_notified_at: true,
        })
        .collect();
    Ok(WakeRecoveryPlan {
        items,
        sets_notified_at: false,
    })
}

/// Select and order wake candidates, or return `DeliveryDisabled` when
/// `delivery_enabled == false` (recovery only).
///
/// Ordering matches SQLite in `app.py::run_wake_pass`:
/// `COALESCE(last_wake_attempt_at, created_at) ASC`,
/// `CASE WHEN kind = 'fault' THEN 0 ELSE 1 END ASC`,
/// `task_id ASC`.
///
/// Validation scope: only `row.task_id` and timestamps (via `validate_wake_rows`)
/// are checked. `skip_task_ids` is a glue-supplied ID filter matched by
/// `task_id` alone (unknown, duplicate, or empty entries are accepted), and
/// `kind` / `skill` / `check_name` are not validated during selection.
pub fn select_wake_candidates(
    rows: &[WakeCheckTaskRow],
    skip_task_ids: &[String],
    delivery_enabled: bool,
) -> Result<WakeCandidateSelection, WakeError> {
    validate_wake_rows(rows)?;
    if !delivery_enabled {
        return Ok(WakeCandidateSelection::DeliveryDisabled);
    }
    let skip: HashSet<&str> = skip_task_ids.iter().map(String::as_str).collect();
    let mut eligible: Vec<(f64, &WakeCheckTaskRow)> = rows
        .iter()
        .filter(|row| {
            row.needs_wake
                && row
                    .task
                    .as_ref()
                    .is_some_and(WakeTaskState::is_wake_eligible)
                && !skip.contains(row.task_id.as_str())
        })
        .map(|row| {
            let order_iso = row
                .last_wake_attempt_at
                .as_deref()
                .unwrap_or(&row.created_at);
            // Already validated by `validate_wake_rows`.
            let order_ts = parse_iso_ts(order_iso)?;
            Ok((order_ts, row))
        })
        .collect::<Result<Vec<_>, WakeError>>()?;

    eligible.sort_by(|(a_ts, a), (b_ts, b)| {
        let a_fault = if a.kind == "fault" { 0u8 } else { 1u8 };
        let b_fault = if b.kind == "fault" { 0u8 } else { 1u8 };
        a_ts.total_cmp(b_ts)
            .then_with(|| a_fault.cmp(&b_fault))
            .then_with(|| a.task_id.cmp(&b.task_id))
    });

    let candidates = eligible
        .into_iter()
        .map(|(_, row)| WakeCandidate {
            task_id: row.task_id.clone(),
            check_name: row.check_name.clone(),
            kind: row.kind.clone(),
            dedup_key: row.dedup_key.clone(),
            skill: row.skill.clone(),
            created_at: row.created_at.clone(),
            last_wake_attempt_at: row.last_wake_attempt_at.clone(),
        })
        .collect();

    Ok(WakeCandidateSelection::Enabled { candidates })
}

/// Plan both recovery and candidate selection in a single validated pass.
pub fn prepare_wake_pass(
    rows: &[WakeCheckTaskRow],
    skip_task_ids: &[String],
    delivery_enabled: bool,
) -> Result<WakePreparationPlan, WakeError> {
    let recovery = select_wake_recoveries(rows)?;
    let selection = select_wake_candidates(rows, skip_task_ids, delivery_enabled)?;
    Ok(WakePreparationPlan {
        recovery,
        selection,
    })
}

/// Evaluate state transitions and pass summary for ordered candidates and
/// per-candidate delivery outcomes.
///
/// Mirrors the decision rules of `app.py::run_wake_pass`:
/// - Before attempting a candidate, if `remaining_budget_sec < item_timeout`,
///   stop with `truncated = true` without attempting that candidate. The
///   budget-truncated outcome slot must have `attempt_at = None` and
///   `delivered = false`.
/// - Success: `needs_wake = 0`, `notified_at = attempt_at`,
///   `last_wake_attempt_at = attempt_at`, `consecutive_failures = 0`.
/// - Failure: `needs_wake = 1`, `last_wake_attempt_at = attempt_at` (no
///   `notified_at` update), add `task_id` to `failed_task_ids`,
///   `consecutive_failures += 1`.
/// - Circuit breaker: if `consecutive_failures >= cb_limit`, record the
///   candidate's transition first and then stop (`truncated` stays `false`).
/// - Outcomes completeness contract: `outcomes` must align 1-to-1 with the
///   inspected prefix of `candidates` (up to completion, budget truncation, or
///   CB stop). Missing outcomes before a stop or trailing unconsumed outcomes
///   after a stop are rejected fail-closed.
/// - DB contention early exit (`stop_on_db_contention`) is a glue concern and
///   is outside this pure function. If SQLite contention interrupts the
///   post-delivery `UPDATE check_tasks` step, the glue handles the in-flight
///   result directly and returns `(failed_ids, truncated = true, attempted)`
///   without passing an incomplete/uncommitted tail into `evaluate_wake_pass`.
pub fn evaluate_wake_pass(
    candidates: &[WakeCandidate],
    outcomes: &[WakeDeliveryOutcome],
    item_timeout_sec: f64,
    cb_limit: usize,
) -> Result<WakePassDecision, WakeError> {
    if !item_timeout_sec.is_finite() {
        return Err(WakeError::NonFiniteNumber {
            field: "item_timeout_sec",
        });
    }
    if item_timeout_sec < 0.0 {
        return Err(WakeError::InvalidItemTimeout {
            value: item_timeout_sec.to_string(),
        });
    }
    if cb_limit == 0 {
        return Err(WakeError::InvalidCbLimit { value: cb_limit });
    }

    let mut seen_candidates = HashSet::with_capacity(candidates.len());
    for candidate in candidates {
        validate_task_id(&candidate.task_id)?;
        if !seen_candidates.insert(candidate.task_id.as_str()) {
            return Err(WakeError::DuplicateTaskId {
                task_id: candidate.task_id.clone(),
            });
        }
        parse_iso_ts(&candidate.created_at)?;
        if let Some(ref ts) = candidate.last_wake_attempt_at {
            parse_iso_ts(ts)?;
        }
    }

    if outcomes.len() > candidates.len() {
        return Err(WakeError::UnexpectedDeliveryOutcomes {
            extra_count: outcomes.len() - candidates.len(),
        });
    }

    for outcome in outcomes {
        validate_task_id(&outcome.task_id)?;
        if !outcome.remaining_budget_sec.is_finite() {
            return Err(WakeError::NonFiniteNumber {
                field: "remaining_budget_sec",
            });
        }
        if let Some(ref ts) = outcome.attempt_at {
            parse_iso_ts(ts)?;
        }
    }

    let mut transitions = Vec::new();
    let mut failed_task_ids = Vec::new();
    let mut truncated = false;
    let mut consecutive_failures = 0usize;
    let mut attempted_count = 0usize;
    let mut consumed_outcomes = 0usize;

    for (idx, candidate) in candidates.iter().enumerate() {
        let outcome = outcomes
            .get(idx)
            .ok_or_else(|| WakeError::MissingDeliveryOutcome {
                task_id: candidate.task_id.clone(),
            })?;
        if outcome.task_id != candidate.task_id {
            return Err(WakeError::MismatchedTaskId {
                expected: candidate.task_id.clone(),
                actual: outcome.task_id.clone(),
            });
        }
        consumed_outcomes = idx + 1;
        if outcome.remaining_budget_sec < item_timeout_sec {
            if outcome.attempt_at.is_some() {
                return Err(WakeError::InconsistentDeliveryOutcome {
                    task_id: candidate.task_id.clone(),
                    detail: "budget-truncated slot must not carry attempt_at",
                });
            }
            if outcome.delivered {
                return Err(WakeError::InconsistentDeliveryOutcome {
                    task_id: candidate.task_id.clone(),
                    detail: "budget-truncated slot must have delivered=false",
                });
            }
            truncated = true;
            break;
        }
        let attempt_at = outcome
            .attempt_at
            .as_ref()
            .ok_or_else(|| WakeError::MissingAttemptTimestamp {
                task_id: candidate.task_id.clone(),
            })?
            .clone();
        attempted_count += 1;
        if outcome.delivered {
            consecutive_failures = 0;
            transitions.push(WakeCandidateTransition::Delivered {
                task_id: candidate.task_id.clone(),
                needs_wake: 0,
                notified_at: attempt_at.clone(),
                last_wake_attempt_at: attempt_at,
            });
        } else {
            failed_task_ids.push(candidate.task_id.clone());
            consecutive_failures += 1;
            transitions.push(WakeCandidateTransition::Failed {
                task_id: candidate.task_id.clone(),
                needs_wake: 1,
                last_wake_attempt_at: attempt_at,
                preserves_notified_at: true,
            });
        }
        if consecutive_failures >= cb_limit {
            break;
        }
    }

    if outcomes.len() > consumed_outcomes {
        return Err(WakeError::UnexpectedDeliveryOutcomes {
            extra_count: outcomes.len() - consumed_outcomes,
        });
    }

    Ok(WakePassDecision {
        transitions,
        failed_task_ids,
        truncated,
        attempted_count,
    })
}

/// Build the static metadata wake body without embedding untrusted event title/body.
///
/// Rejects NUL and non-printable control/format/line/paragraph characters in
/// `check_name` and `task_id`, while permitting Unicode space separators
/// (`Zs`, e.g. U+00A0). `skill` is persisted check-task metadata (which may
/// predate strict C1 validation, e.g. containing tabs), so like `app.py` it is
/// treated as an opaque string without control-character rejection (only NUL is
/// rejected since POSIX argv cannot carry NUL).
/// `check_name` must be non-blank (`is_non_blank_no_nul`), `kind` must be one of
/// `{"event", "fault", "stagnation"}`, `task_id` must be non-empty, and
/// `skill` may be empty regardless of `kind` (e.g., for `stagnation` tasks).
pub fn build_wake_body(
    check_name: &str,
    kind: &str,
    task_id: &str,
    skill: &str,
) -> Result<String, WakeError> {
    if !is_non_blank_no_nul(check_name) || !check_name.chars().all(is_wake_body_char) {
        return Err(WakeError::InvalidCheckName {
            detail: "check_name must be non-blank without NUL or control characters",
        });
    }
    if !matches!(kind, "event" | "fault" | "stagnation") {
        return Err(WakeError::InvalidKind {
            kind: kind.to_string(),
        });
    }
    validate_task_id(task_id)?;
    if !task_id.chars().all(is_wake_body_char) {
        return Err(WakeError::InvalidTaskId {
            detail: "task_id must not contain control characters",
        });
    }
    if skill.contains('\0') {
        return Err(WakeError::InvalidSkill {
            detail: "skill must not contain NUL",
        });
    }
    Ok(format!(
        "check={check_name} kind={kind} task_id={task_id} skill={skill}"
    ))
}

fn trim_python_whitespace(text: &str) -> &str {
    text.trim_matches(is_python_whitespace)
}

fn format_py_opt_i64(val: Option<i64>) -> String {
    match val {
        Some(v) => v.to_string(),
        None => "None".to_string(),
    }
}

/// Evaluate `run-inbox issue-periodic` output and decide whether to send with
/// `--periodic check` (`[check] `), fall back to no `--periodic` (`[info] `),
/// or fail.
///
/// Note: `post_issue.send_periodic_args` reflects the `issue-periodic` outcome
/// (`["--periodic", "check"]` for `Issued`, `[]` otherwise) even when
/// `should_send` is `false` due to `remaining_after_issue <= 0.0`, preserving
/// exact parity with `app.py::_deliver_wake_run_inbox`.
pub fn plan_wake_delivery(
    check_name: &str,
    kind: &str,
    task_id: &str,
    skill: &str,
    issue_result: Option<&WakeIssueResult>,
) -> Result<WakeDeliveryPlan, WakeError> {
    let body = build_wake_body(check_name, kind, task_id, skill)?;
    let issue_periodic_args = vec!["--periodic", "check"];
    let issue_message = format!("[check] {body}");

    let post_issue = match issue_result {
        None => None,
        Some(res) => {
            if !res.remaining_after_issue.is_finite() {
                return Err(WakeError::NonFiniteNumber {
                    field: "remaining_after_issue",
                });
            }
            let issue_error = trim_python_whitespace(&res.stderr);
            let first_line = issue_error.split('\n').next().unwrap_or("");
            let (issue_status, send_periodic_args, prefix, issue_failure_msg) = if res.timed_out {
                (
                    WakeIssue::Failed,
                    Vec::new(),
                    None,
                    Some("issue-periodic timeout".to_string()),
                )
            } else if res.exit_code == Some(0) {
                (
                    WakeIssue::Issued,
                    vec!["--periodic", "check"],
                    Some("[check]"),
                    None,
                )
            } else if res.exit_code == Some(2)
                && (first_line == WAKE_LEGACY_UNSUPPORTED_PERIODIC_ERR
                    || first_line == WAKE_LEGACY_UNKNOWN_OPTION_ERR)
            {
                (WakeIssue::Unsupported, Vec::new(), Some("[info]"), None)
            } else {
                (
                    WakeIssue::Failed,
                    Vec::new(),
                    None,
                    Some(format!(
                        "run-inbox issue-periodic failed (rc={}): {issue_error}",
                        format_py_opt_i64(res.exit_code)
                    )),
                )
            };

            let has_time = res.remaining_after_issue > 0.0;
            let should_send = should_send_wake(issue_status, has_time);
            let (send_message, error) = if issue_status == WakeIssue::Failed {
                (None, issue_failure_msg)
            } else if !has_time {
                (None, Some("send timeout".to_string()))
            } else {
                let tag = prefix.expect("non-failed issue always has prefix");
                (Some(format!("{tag} {body}")), None)
            };

            Some(WakePostIssuePlan {
                issue_status,
                should_send,
                send_periodic_args,
                send_message,
                error,
            })
        }
    };

    Ok(WakeDeliveryPlan {
        body,
        issue_periodic_args,
        issue_message,
        post_issue,
    })
}

/// Sanitize a single wake failure reason into a single bounded log line,
/// matching `app.py::_sanitize_wake_failure_reason`.
pub fn sanitize_wake_failure_reason(reason: &str, limit: usize) -> String {
    let replaced: String = reason
        .chars()
        .map(|ch| if is_python_printable(ch) { ch } else { ' ' })
        .collect();
    let collapsed = replaced
        .split(is_python_whitespace)
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    // Equivalent to Python `text[:max(0, limit - 3)] + '...'` when
    // `len(text) > limit`: for `limit < 3`, both `limit.saturating_sub(3)` and
    // Python's `max(0, limit - 3)` evaluate to `0`, yielding `"..."`, while
    // strings with `chars().count() <= limit` are returned unchanged.
    if collapsed.chars().count() > limit {
        let keep = limit.saturating_sub(3);
        let mut out: String = collapsed.chars().take(keep).collect();
        out.push_str("...");
        out
    } else {
        collapsed
    }
}

/// Format a slice of failure reasons as ` reasons=[r1; r2]`, or `""` when empty,
/// matching `app.py::_format_wake_failure_reasons`.
pub fn format_wake_failure_reasons<S: AsRef<str>>(reasons: &[S]) -> String {
    if reasons.is_empty() {
        return String::new();
    }
    let formatted: Vec<String> = reasons
        .iter()
        .map(|r| sanitize_wake_failure_reason(r.as_ref(), CHECK_WAKE_REASON_LOG_LIMIT))
        .collect();
    format!(" reasons=[{}]", formatted.join("; "))
}

/// Unicode `Zs` (Space_Separator) code points accepted in single-line wake body
/// metadata alongside `is_python_printable` (e.g. U+00A0 NBSP, U+3000).
fn is_unicode_space_separator(ch: char) -> bool {
    matches!(
        ch as u32,
        0x0020 | 0x00A0 | 0x1680 | 0x2000..=0x200A | 0x202F | 0x205F | 0x3000
    )
}

pub(crate) fn is_wake_body_char(ch: char) -> bool {
    is_python_printable(ch) || is_unicode_space_separator(ch)
}

/// Match CPython 3.12.3 `str.isprintable()` across all Unicode scalar values:
/// every character except Unicode categories `Cc`, `Cf`, `Cn`, `Co`, `Cs`,
/// `Zl`, `Zp`, and `Zs` (other than ASCII space `' '`).
pub(crate) fn is_python_printable(ch: char) -> bool {
    let cp = ch as u32;
    NON_PRINTABLE_RANGES
        .binary_search_by(|&(start, end)| {
            if cp < start {
                std::cmp::Ordering::Greater
            } else if cp > end {
                std::cmp::Ordering::Less
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_err()
}

const NON_PRINTABLE_RANGES: &[(u32, u32)] = &[
    (0x0, 0x1F), (0x7F, 0xA0), (0xAD, 0xAD), (0x378, 0x379), (0x380, 0x383), (0x38B, 0x38B),
    (0x38D, 0x38D), (0x3A2, 0x3A2), (0x530, 0x530), (0x557, 0x558), (0x58B, 0x58C), (0x590, 0x590),
    (0x5C8, 0x5CF), (0x5EB, 0x5EE), (0x5F5, 0x605), (0x61C, 0x61C), (0x6DD, 0x6DD), (0x70E, 0x70F),
    (0x74B, 0x74C), (0x7B2, 0x7BF), (0x7FB, 0x7FC), (0x82E, 0x82F), (0x83F, 0x83F), (0x85C, 0x85D),
    (0x85F, 0x85F), (0x86B, 0x86F), (0x88F, 0x897), (0x8E2, 0x8E2), (0x984, 0x984), (0x98D, 0x98E),
    (0x991, 0x992), (0x9A9, 0x9A9), (0x9B1, 0x9B1), (0x9B3, 0x9B5), (0x9BA, 0x9BB), (0x9C5, 0x9C6),
    (0x9C9, 0x9CA), (0x9CF, 0x9D6), (0x9D8, 0x9DB), (0x9DE, 0x9DE), (0x9E4, 0x9E5), (0x9FF, 0xA00),
    (0xA04, 0xA04), (0xA0B, 0xA0E), (0xA11, 0xA12), (0xA29, 0xA29), (0xA31, 0xA31), (0xA34, 0xA34),
    (0xA37, 0xA37), (0xA3A, 0xA3B), (0xA3D, 0xA3D), (0xA43, 0xA46), (0xA49, 0xA4A), (0xA4E, 0xA50),
    (0xA52, 0xA58), (0xA5D, 0xA5D), (0xA5F, 0xA65), (0xA77, 0xA80), (0xA84, 0xA84), (0xA8E, 0xA8E),
    (0xA92, 0xA92), (0xAA9, 0xAA9), (0xAB1, 0xAB1), (0xAB4, 0xAB4), (0xABA, 0xABB), (0xAC6, 0xAC6),
    (0xACA, 0xACA), (0xACE, 0xACF), (0xAD1, 0xADF), (0xAE4, 0xAE5), (0xAF2, 0xAF8), (0xB00, 0xB00),
    (0xB04, 0xB04), (0xB0D, 0xB0E), (0xB11, 0xB12), (0xB29, 0xB29), (0xB31, 0xB31), (0xB34, 0xB34),
    (0xB3A, 0xB3B), (0xB45, 0xB46), (0xB49, 0xB4A), (0xB4E, 0xB54), (0xB58, 0xB5B), (0xB5E, 0xB5E),
    (0xB64, 0xB65), (0xB78, 0xB81), (0xB84, 0xB84), (0xB8B, 0xB8D), (0xB91, 0xB91), (0xB96, 0xB98),
    (0xB9B, 0xB9B), (0xB9D, 0xB9D), (0xBA0, 0xBA2), (0xBA5, 0xBA7), (0xBAB, 0xBAD), (0xBBA, 0xBBD),
    (0xBC3, 0xBC5), (0xBC9, 0xBC9), (0xBCE, 0xBCF), (0xBD1, 0xBD6), (0xBD8, 0xBE5), (0xBFB, 0xBFF),
    (0xC0D, 0xC0D), (0xC11, 0xC11), (0xC29, 0xC29), (0xC3A, 0xC3B), (0xC45, 0xC45), (0xC49, 0xC49),
    (0xC4E, 0xC54), (0xC57, 0xC57), (0xC5B, 0xC5C), (0xC5E, 0xC5F), (0xC64, 0xC65), (0xC70, 0xC76),
    (0xC8D, 0xC8D), (0xC91, 0xC91), (0xCA9, 0xCA9), (0xCB4, 0xCB4), (0xCBA, 0xCBB), (0xCC5, 0xCC5),
    (0xCC9, 0xCC9), (0xCCE, 0xCD4), (0xCD7, 0xCDC), (0xCDF, 0xCDF), (0xCE4, 0xCE5), (0xCF0, 0xCF0),
    (0xCF4, 0xCFF), (0xD0D, 0xD0D), (0xD11, 0xD11), (0xD45, 0xD45), (0xD49, 0xD49), (0xD50, 0xD53),
    (0xD64, 0xD65), (0xD80, 0xD80), (0xD84, 0xD84), (0xD97, 0xD99), (0xDB2, 0xDB2), (0xDBC, 0xDBC),
    (0xDBE, 0xDBF), (0xDC7, 0xDC9), (0xDCB, 0xDCE), (0xDD5, 0xDD5), (0xDD7, 0xDD7), (0xDE0, 0xDE5),
    (0xDF0, 0xDF1), (0xDF5, 0xE00), (0xE3B, 0xE3E), (0xE5C, 0xE80), (0xE83, 0xE83), (0xE85, 0xE85),
    (0xE8B, 0xE8B), (0xEA4, 0xEA4), (0xEA6, 0xEA6), (0xEBE, 0xEBF), (0xEC5, 0xEC5), (0xEC7, 0xEC7),
    (0xECF, 0xECF), (0xEDA, 0xEDB), (0xEE0, 0xEFF), (0xF48, 0xF48), (0xF6D, 0xF70), (0xF98, 0xF98),
    (0xFBD, 0xFBD), (0xFCD, 0xFCD), (0xFDB, 0xFFF), (0x10C6, 0x10C6), (0x10C8, 0x10CC), (0x10CE, 0x10CF),
    (0x1249, 0x1249), (0x124E, 0x124F), (0x1257, 0x1257), (0x1259, 0x1259), (0x125E, 0x125F), (0x1289, 0x1289),
    (0x128E, 0x128F), (0x12B1, 0x12B1), (0x12B6, 0x12B7), (0x12BF, 0x12BF), (0x12C1, 0x12C1), (0x12C6, 0x12C7),
    (0x12D7, 0x12D7), (0x1311, 0x1311), (0x1316, 0x1317), (0x135B, 0x135C), (0x137D, 0x137F), (0x139A, 0x139F),
    (0x13F6, 0x13F7), (0x13FE, 0x13FF), (0x1680, 0x1680), (0x169D, 0x169F), (0x16F9, 0x16FF), (0x1716, 0x171E),
    (0x1737, 0x173F), (0x1754, 0x175F), (0x176D, 0x176D), (0x1771, 0x1771), (0x1774, 0x177F), (0x17DE, 0x17DF),
    (0x17EA, 0x17EF), (0x17FA, 0x17FF), (0x180E, 0x180E), (0x181A, 0x181F), (0x1879, 0x187F), (0x18AB, 0x18AF),
    (0x18F6, 0x18FF), (0x191F, 0x191F), (0x192C, 0x192F), (0x193C, 0x193F), (0x1941, 0x1943), (0x196E, 0x196F),
    (0x1975, 0x197F), (0x19AC, 0x19AF), (0x19CA, 0x19CF), (0x19DB, 0x19DD), (0x1A1C, 0x1A1D), (0x1A5F, 0x1A5F),
    (0x1A7D, 0x1A7E), (0x1A8A, 0x1A8F), (0x1A9A, 0x1A9F), (0x1AAE, 0x1AAF), (0x1ACF, 0x1AFF), (0x1B4D, 0x1B4F),
    (0x1B7F, 0x1B7F), (0x1BF4, 0x1BFB), (0x1C38, 0x1C3A), (0x1C4A, 0x1C4C), (0x1C89, 0x1C8F), (0x1CBB, 0x1CBC),
    (0x1CC8, 0x1CCF), (0x1CFB, 0x1CFF), (0x1F16, 0x1F17), (0x1F1E, 0x1F1F), (0x1F46, 0x1F47), (0x1F4E, 0x1F4F),
    (0x1F58, 0x1F58), (0x1F5A, 0x1F5A), (0x1F5C, 0x1F5C), (0x1F5E, 0x1F5E), (0x1F7E, 0x1F7F), (0x1FB5, 0x1FB5),
    (0x1FC5, 0x1FC5), (0x1FD4, 0x1FD5), (0x1FDC, 0x1FDC), (0x1FF0, 0x1FF1), (0x1FF5, 0x1FF5), (0x1FFF, 0x200F),
    (0x2028, 0x202F), (0x205F, 0x206F), (0x2072, 0x2073), (0x208F, 0x208F), (0x209D, 0x209F), (0x20C1, 0x20CF),
    (0x20F1, 0x20FF), (0x218C, 0x218F), (0x2427, 0x243F), (0x244B, 0x245F), (0x2B74, 0x2B75), (0x2B96, 0x2B96),
    (0x2CF4, 0x2CF8), (0x2D26, 0x2D26), (0x2D28, 0x2D2C), (0x2D2E, 0x2D2F), (0x2D68, 0x2D6E), (0x2D71, 0x2D7E),
    (0x2D97, 0x2D9F), (0x2DA7, 0x2DA7), (0x2DAF, 0x2DAF), (0x2DB7, 0x2DB7), (0x2DBF, 0x2DBF), (0x2DC7, 0x2DC7),
    (0x2DCF, 0x2DCF), (0x2DD7, 0x2DD7), (0x2DDF, 0x2DDF), (0x2E5E, 0x2E7F), (0x2E9A, 0x2E9A), (0x2EF4, 0x2EFF),
    (0x2FD6, 0x2FEF), (0x2FFC, 0x3000), (0x3040, 0x3040), (0x3097, 0x3098), (0x3100, 0x3104), (0x3130, 0x3130),
    (0x318F, 0x318F), (0x31E4, 0x31EF), (0x321F, 0x321F), (0xA48D, 0xA48F), (0xA4C7, 0xA4CF), (0xA62C, 0xA63F),
    (0xA6F8, 0xA6FF), (0xA7CB, 0xA7CF), (0xA7D2, 0xA7D2), (0xA7D4, 0xA7D4), (0xA7DA, 0xA7F1), (0xA82D, 0xA82F),
    (0xA83A, 0xA83F), (0xA878, 0xA87F), (0xA8C6, 0xA8CD), (0xA8DA, 0xA8DF), (0xA954, 0xA95E), (0xA97D, 0xA97F),
    (0xA9CE, 0xA9CE), (0xA9DA, 0xA9DD), (0xA9FF, 0xA9FF), (0xAA37, 0xAA3F), (0xAA4E, 0xAA4F), (0xAA5A, 0xAA5B),
    (0xAAC3, 0xAADA), (0xAAF7, 0xAB00), (0xAB07, 0xAB08), (0xAB0F, 0xAB10), (0xAB17, 0xAB1F), (0xAB27, 0xAB27),
    (0xAB2F, 0xAB2F), (0xAB6C, 0xAB6F), (0xABEE, 0xABEF), (0xABFA, 0xABFF), (0xD7A4, 0xD7AF), (0xD7C7, 0xD7CA),
    (0xD7FC, 0xF8FF), (0xFA6E, 0xFA6F), (0xFADA, 0xFAFF), (0xFB07, 0xFB12), (0xFB18, 0xFB1C), (0xFB37, 0xFB37),
    (0xFB3D, 0xFB3D), (0xFB3F, 0xFB3F), (0xFB42, 0xFB42), (0xFB45, 0xFB45), (0xFBC3, 0xFBD2), (0xFD90, 0xFD91),
    (0xFDC8, 0xFDCE), (0xFDD0, 0xFDEF), (0xFE1A, 0xFE1F), (0xFE53, 0xFE53), (0xFE67, 0xFE67), (0xFE6C, 0xFE6F),
    (0xFE75, 0xFE75), (0xFEFD, 0xFF00), (0xFFBF, 0xFFC1), (0xFFC8, 0xFFC9), (0xFFD0, 0xFFD1), (0xFFD8, 0xFFD9),
    (0xFFDD, 0xFFDF), (0xFFE7, 0xFFE7), (0xFFEF, 0xFFFB), (0xFFFE, 0xFFFF), (0x1000C, 0x1000C), (0x10027, 0x10027),
    (0x1003B, 0x1003B), (0x1003E, 0x1003E), (0x1004E, 0x1004F), (0x1005E, 0x1007F), (0x100FB, 0x100FF), (0x10103, 0x10106),
    (0x10134, 0x10136), (0x1018F, 0x1018F), (0x1019D, 0x1019F), (0x101A1, 0x101CF), (0x101FE, 0x1027F), (0x1029D, 0x1029F),
    (0x102D1, 0x102DF), (0x102FC, 0x102FF), (0x10324, 0x1032C), (0x1034B, 0x1034F), (0x1037B, 0x1037F), (0x1039E, 0x1039E),
    (0x103C4, 0x103C7), (0x103D6, 0x103FF), (0x1049E, 0x1049F), (0x104AA, 0x104AF), (0x104D4, 0x104D7), (0x104FC, 0x104FF),
    (0x10528, 0x1052F), (0x10564, 0x1056E), (0x1057B, 0x1057B), (0x1058B, 0x1058B), (0x10593, 0x10593), (0x10596, 0x10596),
    (0x105A2, 0x105A2), (0x105B2, 0x105B2), (0x105BA, 0x105BA), (0x105BD, 0x105FF), (0x10737, 0x1073F), (0x10756, 0x1075F),
    (0x10768, 0x1077F), (0x10786, 0x10786), (0x107B1, 0x107B1), (0x107BB, 0x107FF), (0x10806, 0x10807), (0x10809, 0x10809),
    (0x10836, 0x10836), (0x10839, 0x1083B), (0x1083D, 0x1083E), (0x10856, 0x10856), (0x1089F, 0x108A6), (0x108B0, 0x108DF),
    (0x108F3, 0x108F3), (0x108F6, 0x108FA), (0x1091C, 0x1091E), (0x1093A, 0x1093E), (0x10940, 0x1097F), (0x109B8, 0x109BB),
    (0x109D0, 0x109D1), (0x10A04, 0x10A04), (0x10A07, 0x10A0B), (0x10A14, 0x10A14), (0x10A18, 0x10A18), (0x10A36, 0x10A37),
    (0x10A3B, 0x10A3E), (0x10A49, 0x10A4F), (0x10A59, 0x10A5F), (0x10AA0, 0x10ABF), (0x10AE7, 0x10AEA), (0x10AF7, 0x10AFF),
    (0x10B36, 0x10B38), (0x10B56, 0x10B57), (0x10B73, 0x10B77), (0x10B92, 0x10B98), (0x10B9D, 0x10BA8), (0x10BB0, 0x10BFF),
    (0x10C49, 0x10C7F), (0x10CB3, 0x10CBF), (0x10CF3, 0x10CF9), (0x10D28, 0x10D2F), (0x10D3A, 0x10E5F), (0x10E7F, 0x10E7F),
    (0x10EAA, 0x10EAA), (0x10EAE, 0x10EAF), (0x10EB2, 0x10EFC), (0x10F28, 0x10F2F), (0x10F5A, 0x10F6F), (0x10F8A, 0x10FAF),
    (0x10FCC, 0x10FDF), (0x10FF7, 0x10FFF), (0x1104E, 0x11051), (0x11076, 0x1107E), (0x110BD, 0x110BD), (0x110C3, 0x110CF),
    (0x110E9, 0x110EF), (0x110FA, 0x110FF), (0x11135, 0x11135), (0x11148, 0x1114F), (0x11177, 0x1117F), (0x111E0, 0x111E0),
    (0x111F5, 0x111FF), (0x11212, 0x11212), (0x11242, 0x1127F), (0x11287, 0x11287), (0x11289, 0x11289), (0x1128E, 0x1128E),
    (0x1129E, 0x1129E), (0x112AA, 0x112AF), (0x112EB, 0x112EF), (0x112FA, 0x112FF), (0x11304, 0x11304), (0x1130D, 0x1130E),
    (0x11311, 0x11312), (0x11329, 0x11329), (0x11331, 0x11331), (0x11334, 0x11334), (0x1133A, 0x1133A), (0x11345, 0x11346),
    (0x11349, 0x1134A), (0x1134E, 0x1134F), (0x11351, 0x11356), (0x11358, 0x1135C), (0x11364, 0x11365), (0x1136D, 0x1136F),
    (0x11375, 0x113FF), (0x1145C, 0x1145C), (0x11462, 0x1147F), (0x114C8, 0x114CF), (0x114DA, 0x1157F), (0x115B6, 0x115B7),
    (0x115DE, 0x115FF), (0x11645, 0x1164F), (0x1165A, 0x1165F), (0x1166D, 0x1167F), (0x116BA, 0x116BF), (0x116CA, 0x116FF),
    (0x1171B, 0x1171C), (0x1172C, 0x1172F), (0x11747, 0x117FF), (0x1183C, 0x1189F), (0x118F3, 0x118FE), (0x11907, 0x11908),
    (0x1190A, 0x1190B), (0x11914, 0x11914), (0x11917, 0x11917), (0x11936, 0x11936), (0x11939, 0x1193A), (0x11947, 0x1194F),
    (0x1195A, 0x1199F), (0x119A8, 0x119A9), (0x119D8, 0x119D9), (0x119E5, 0x119FF), (0x11A48, 0x11A4F), (0x11AA3, 0x11AAF),
    (0x11AF9, 0x11AFF), (0x11B0A, 0x11BFF), (0x11C09, 0x11C09), (0x11C37, 0x11C37), (0x11C46, 0x11C4F), (0x11C6D, 0x11C6F),
    (0x11C90, 0x11C91), (0x11CA8, 0x11CA8), (0x11CB7, 0x11CFF), (0x11D07, 0x11D07), (0x11D0A, 0x11D0A), (0x11D37, 0x11D39),
    (0x11D3B, 0x11D3B), (0x11D3E, 0x11D3E), (0x11D48, 0x11D4F), (0x11D5A, 0x11D5F), (0x11D66, 0x11D66), (0x11D69, 0x11D69),
    (0x11D8F, 0x11D8F), (0x11D92, 0x11D92), (0x11D99, 0x11D9F), (0x11DAA, 0x11EDF), (0x11EF9, 0x11EFF), (0x11F11, 0x11F11),
    (0x11F3B, 0x11F3D), (0x11F5A, 0x11FAF), (0x11FB1, 0x11FBF), (0x11FF2, 0x11FFE), (0x1239A, 0x123FF), (0x1246F, 0x1246F),
    (0x12475, 0x1247F), (0x12544, 0x12F8F), (0x12FF3, 0x12FFF), (0x13430, 0x1343F), (0x13456, 0x143FF), (0x14647, 0x167FF),
    (0x16A39, 0x16A3F), (0x16A5F, 0x16A5F), (0x16A6A, 0x16A6D), (0x16ABF, 0x16ABF), (0x16ACA, 0x16ACF), (0x16AEE, 0x16AEF),
    (0x16AF6, 0x16AFF), (0x16B46, 0x16B4F), (0x16B5A, 0x16B5A), (0x16B62, 0x16B62), (0x16B78, 0x16B7C), (0x16B90, 0x16E3F),
    (0x16E9B, 0x16EFF), (0x16F4B, 0x16F4E), (0x16F88, 0x16F8E), (0x16FA0, 0x16FDF), (0x16FE5, 0x16FEF), (0x16FF2, 0x16FFF),
    (0x187F8, 0x187FF), (0x18CD6, 0x18CFF), (0x18D09, 0x1AFEF), (0x1AFF4, 0x1AFF4), (0x1AFFC, 0x1AFFC), (0x1AFFF, 0x1AFFF),
    (0x1B123, 0x1B131), (0x1B133, 0x1B14F), (0x1B153, 0x1B154), (0x1B156, 0x1B163), (0x1B168, 0x1B16F), (0x1B2FC, 0x1BBFF),
    (0x1BC6B, 0x1BC6F), (0x1BC7D, 0x1BC7F), (0x1BC89, 0x1BC8F), (0x1BC9A, 0x1BC9B), (0x1BCA0, 0x1CEFF), (0x1CF2E, 0x1CF2F),
    (0x1CF47, 0x1CF4F), (0x1CFC4, 0x1CFFF), (0x1D0F6, 0x1D0FF), (0x1D127, 0x1D128), (0x1D173, 0x1D17A), (0x1D1EB, 0x1D1FF),
    (0x1D246, 0x1D2BF), (0x1D2D4, 0x1D2DF), (0x1D2F4, 0x1D2FF), (0x1D357, 0x1D35F), (0x1D379, 0x1D3FF), (0x1D455, 0x1D455),
    (0x1D49D, 0x1D49D), (0x1D4A0, 0x1D4A1), (0x1D4A3, 0x1D4A4), (0x1D4A7, 0x1D4A8), (0x1D4AD, 0x1D4AD), (0x1D4BA, 0x1D4BA),
    (0x1D4BC, 0x1D4BC), (0x1D4C4, 0x1D4C4), (0x1D506, 0x1D506), (0x1D50B, 0x1D50C), (0x1D515, 0x1D515), (0x1D51D, 0x1D51D),
    (0x1D53A, 0x1D53A), (0x1D53F, 0x1D53F), (0x1D545, 0x1D545), (0x1D547, 0x1D549), (0x1D551, 0x1D551), (0x1D6A6, 0x1D6A7),
    (0x1D7CC, 0x1D7CD), (0x1DA8C, 0x1DA9A), (0x1DAA0, 0x1DAA0), (0x1DAB0, 0x1DEFF), (0x1DF1F, 0x1DF24), (0x1DF2B, 0x1DFFF),
    (0x1E007, 0x1E007), (0x1E019, 0x1E01A), (0x1E022, 0x1E022), (0x1E025, 0x1E025), (0x1E02B, 0x1E02F), (0x1E06E, 0x1E08E),
    (0x1E090, 0x1E0FF), (0x1E12D, 0x1E12F), (0x1E13E, 0x1E13F), (0x1E14A, 0x1E14D), (0x1E150, 0x1E28F), (0x1E2AF, 0x1E2BF),
    (0x1E2FA, 0x1E2FE), (0x1E300, 0x1E4CF), (0x1E4FA, 0x1E7DF), (0x1E7E7, 0x1E7E7), (0x1E7EC, 0x1E7EC), (0x1E7EF, 0x1E7EF),
    (0x1E7FF, 0x1E7FF), (0x1E8C5, 0x1E8C6), (0x1E8D7, 0x1E8FF), (0x1E94C, 0x1E94F), (0x1E95A, 0x1E95D), (0x1E960, 0x1EC70),
    (0x1ECB5, 0x1ED00), (0x1ED3E, 0x1EDFF), (0x1EE04, 0x1EE04), (0x1EE20, 0x1EE20), (0x1EE23, 0x1EE23), (0x1EE25, 0x1EE26),
    (0x1EE28, 0x1EE28), (0x1EE33, 0x1EE33), (0x1EE38, 0x1EE38), (0x1EE3A, 0x1EE3A), (0x1EE3C, 0x1EE41), (0x1EE43, 0x1EE46),
    (0x1EE48, 0x1EE48), (0x1EE4A, 0x1EE4A), (0x1EE4C, 0x1EE4C), (0x1EE50, 0x1EE50), (0x1EE53, 0x1EE53), (0x1EE55, 0x1EE56),
    (0x1EE58, 0x1EE58), (0x1EE5A, 0x1EE5A), (0x1EE5C, 0x1EE5C), (0x1EE5E, 0x1EE5E), (0x1EE60, 0x1EE60), (0x1EE63, 0x1EE63),
    (0x1EE65, 0x1EE66), (0x1EE6B, 0x1EE6B), (0x1EE73, 0x1EE73), (0x1EE78, 0x1EE78), (0x1EE7D, 0x1EE7D), (0x1EE7F, 0x1EE7F),
    (0x1EE8A, 0x1EE8A), (0x1EE9C, 0x1EEA0), (0x1EEA4, 0x1EEA4), (0x1EEAA, 0x1EEAA), (0x1EEBC, 0x1EEEF), (0x1EEF2, 0x1EFFF),
    (0x1F02C, 0x1F02F), (0x1F094, 0x1F09F), (0x1F0AF, 0x1F0B0), (0x1F0C0, 0x1F0C0), (0x1F0D0, 0x1F0D0), (0x1F0F6, 0x1F0FF),
    (0x1F1AE, 0x1F1E5), (0x1F203, 0x1F20F), (0x1F23C, 0x1F23F), (0x1F249, 0x1F24F), (0x1F252, 0x1F25F), (0x1F266, 0x1F2FF),
    (0x1F6D8, 0x1F6DB), (0x1F6ED, 0x1F6EF), (0x1F6FD, 0x1F6FF), (0x1F777, 0x1F77A), (0x1F7DA, 0x1F7DF), (0x1F7EC, 0x1F7EF),
    (0x1F7F1, 0x1F7FF), (0x1F80C, 0x1F80F), (0x1F848, 0x1F84F), (0x1F85A, 0x1F85F), (0x1F888, 0x1F88F), (0x1F8AE, 0x1F8AF),
    (0x1F8B2, 0x1F8FF), (0x1FA54, 0x1FA5F), (0x1FA6E, 0x1FA6F), (0x1FA7D, 0x1FA7F), (0x1FA89, 0x1FA8F), (0x1FABE, 0x1FABE),
    (0x1FAC6, 0x1FACD), (0x1FADC, 0x1FADF), (0x1FAE9, 0x1FAEF), (0x1FAF9, 0x1FAFF), (0x1FB93, 0x1FB93), (0x1FBCB, 0x1FBEF),
    (0x1FBFA, 0x1FFFF), (0x2A6E0, 0x2A6FF), (0x2B73A, 0x2B73F), (0x2B81E, 0x2B81F), (0x2CEA2, 0x2CEAF), (0x2EBE1, 0x2F7FF),
    (0x2FA1E, 0x2FFFF), (0x3134B, 0x3134F), (0x323B0, 0xE00FF), (0xE01F0, 0x10FFFF),
];

#[cfg(test)]
mod tests {
    use super::*;

    fn row(
        task_id: &str,
        kind: &str,
        needs_wake: bool,
        created_at: &str,
        last_wake_attempt_at: Option<&str>,
        task: Option<(&str, &str, &str)>,
    ) -> WakeCheckTaskRow {
        WakeCheckTaskRow {
            task_id: task_id.to_string(),
            check_name: "c1".to_string(),
            kind: kind.to_string(),
            dedup_key: String::new(),
            skill: "s1".to_string(),
            needs_wake,
            notified_at: None,
            last_wake_attempt_at: last_wake_attempt_at.map(str::to_string),
            created_at: created_at.to_string(),
            task: task.map(|(lane, pane, run)| WakeTaskState {
                lane: lane.to_string(),
                pane: pane.to_string(),
                run: run.to_string(),
            }),
        }
    }

    // Source: proofs/CheckRunner.lean :: wake_requires_send, wake_stops_when_issue_fails_or_time_expires
    #[test]
    fn c11_lean_should_send_wake_and_wake_delivered() {
        for issue in [WakeIssue::Issued, WakeIssue::Unsupported, WakeIssue::Failed] {
            for has_time in [false, true] {
                assert!(!wake_delivered(issue, has_time, false));
            }
            assert!(!should_send_wake(issue, false));
        }
        for has_time in [false, true] {
            assert!(!should_send_wake(WakeIssue::Failed, has_time));
        }
        assert!(should_send_wake(WakeIssue::Issued, true));
        assert!(should_send_wake(WakeIssue::Unsupported, true));
        assert!(wake_delivered(WakeIssue::Issued, true, true));
        assert!(wake_delivered(WakeIssue::Unsupported, true, true));
    }

    // Source: tests/test_checks.py :: test_wake_issue_and_send_share_the_delivery_deadline
    #[test]
    fn c11_delivery_body_and_legacy_fallback_cases() {
        let legacy_kind = format!("{WAKE_LEGACY_UNSUPPORTED_PERIODIC_ERR}\nusage");
        let legacy_opt = format!("{WAKE_LEGACY_UNKNOWN_OPTION_ERR}\nusage");

        let initial = plan_wake_delivery("w", "event", "t1", "wake-skill", None).unwrap();
        assert_eq!(initial.body, "check=w kind=event task_id=t1 skill=wake-skill");
        assert_eq!(initial.issue_periodic_args, vec!["--periodic", "check"]);
        assert_eq!(
            initial.issue_message,
            "[check] check=w kind=event task_id=t1 skill=wake-skill"
        );
        assert!(initial.post_issue.is_none());

        // 1) issued + time remaining -> [check] + --periodic check
        let p1 = plan_wake_delivery(
            "w",
            "event",
            "t1",
            "wake-skill",
            Some(&WakeIssueResult {
                timed_out: false,
                exit_code: Some(0),
                stderr: String::new(),
                remaining_after_issue: 4.0,
            }),
        )
        .unwrap()
        .post_issue
        .unwrap();
        assert_eq!(p1.issue_status, WakeIssue::Issued);
        assert!(p1.should_send);
        assert_eq!(p1.send_periodic_args, vec!["--periodic", "check"]);
        assert_eq!(
            p1.send_message.as_deref(),
            Some("[check] check=w kind=event task_id=t1 skill=wake-skill")
        );

        // 2) legacy periodic tag unsupported (rc=2 + first line match) -> [info], no periodic
        for err_msg in [&legacy_kind, &legacy_opt] {
            let p = plan_wake_delivery(
                "w",
                "event",
                "t1",
                "wake-skill",
                Some(&WakeIssueResult {
                    timed_out: false,
                    exit_code: Some(2),
                    stderr: err_msg.clone(),
                    remaining_after_issue: 4.0,
                }),
            )
            .unwrap()
            .post_issue
            .unwrap();
            assert_eq!(p.issue_status, WakeIssue::Unsupported);
            assert!(p.should_send);
            assert!(p.send_periodic_args.is_empty());
            assert_eq!(
                p.send_message.as_deref(),
                Some("[info] check=w kind=event task_id=t1 skill=wake-skill")
            );
        }

        // 3) rc=2 with other stderr -> failed (no fallback)
        let p_other_err = plan_wake_delivery(
            "w",
            "event",
            "t1",
            "wake-skill",
            Some(&WakeIssueResult {
                timed_out: false,
                exit_code: Some(2),
                stderr: "could not write the issue record".to_string(),
                remaining_after_issue: 4.0,
            }),
        )
        .unwrap()
        .post_issue
        .unwrap();
        assert_eq!(p_other_err.issue_status, WakeIssue::Failed);
        assert!(!p_other_err.should_send);
        assert!(p_other_err.send_message.is_none());

        // 4) rc=3 with legacy stderr -> failed (only rc=2 triggers fallback)
        let p_rc3 = plan_wake_delivery(
            "w",
            "event",
            "t1",
            "wake-skill",
            Some(&WakeIssueResult {
                timed_out: false,
                exit_code: Some(3),
                stderr: legacy_kind.clone(),
                remaining_after_issue: 4.0,
            }),
        )
        .unwrap()
        .post_issue
        .unwrap();
        assert_eq!(p_rc3.issue_status, WakeIssue::Failed);
        assert!(!p_rc3.should_send);

        // 5) issue timed out even with rc=2 + legacy stderr -> failed
        let p_to = plan_wake_delivery(
            "w",
            "event",
            "t1",
            "wake-skill",
            Some(&WakeIssueResult {
                timed_out: true,
                exit_code: Some(2),
                stderr: legacy_kind,
                remaining_after_issue: 4.0,
            }),
        )
        .unwrap()
        .post_issue
        .unwrap();
        assert_eq!(p_to.issue_status, WakeIssue::Failed);
        assert!(!p_to.should_send);
        assert_eq!(p_to.error.as_deref(), Some("issue-periodic timeout"));

        // 6) issued, but deadline expired (remaining == 0.0) -> do not send
        let p_exp = plan_wake_delivery(
            "w",
            "event",
            "t1",
            "wake-skill",
            Some(&WakeIssueResult {
                timed_out: false,
                exit_code: Some(0),
                stderr: String::new(),
                remaining_after_issue: 0.0,
            }),
        )
        .unwrap()
        .post_issue
        .unwrap();
        assert_eq!(p_exp.issue_status, WakeIssue::Issued);
        assert!(!p_exp.should_send);
        assert_eq!(p_exp.error.as_deref(), Some("send timeout"));
    }

    // Source: tests/test_checks.py :: test_wake_delivery_gc_retry_cb_order_and_budget,
    //   test_no_wake_disables_start_and_end_delivery_but_keeps_recovery
    #[test]
    fn c11_recovery_selects_all_non_todo_empty_pane_run_or_missing_tasks_and_preserves_notified_at() {
        let rows = vec![
            row("t_eligible", "event", true, "2023-11-14T22:00:00Z", None, Some(("todo", "", ""))),
            row("t_pane", "event", true, "2023-11-14T22:00:00Z", None, Some(("todo", "w1:p2", ""))),
            row("t_run", "event", true, "2023-11-14T22:00:00Z", None, Some(("todo", "", "r1"))),
            row("t_doing", "event", true, "2023-11-14T22:00:00Z", None, Some(("doing", "", ""))),
            row("t_human", "event", true, "2023-11-14T22:00:00Z", None, Some(("human", "", ""))),
            row("t_done", "event", true, "2023-11-14T22:00:00Z", None, Some(("done", "", ""))),
            row("t_missing_task", "event", true, "2023-11-14T22:00:00Z", None, None),
            row("t_already_woken", "event", false, "2023-11-14T22:00:00Z", None, Some(("done", "", ""))),
        ];
        let recovery = select_wake_recoveries(&rows).unwrap();
        assert!(!recovery.sets_notified_at);
        let recovered_ids: Vec<&str> = recovery.items.iter().map(|i| i.task_id.as_str()).collect();
        assert_eq!(
            recovered_ids,
            vec!["t_pane", "t_run", "t_doing", "t_human", "t_done", "t_missing_task"]
        );
        for item in &recovery.items {
            assert_eq!(item.needs_wake, 0);
            assert!(item.preserves_notified_at);
        }

        // delivery_enabled = false -> skips candidate selection while keeping recovery
        let prep_disabled = prepare_wake_pass(&rows, &[], false).unwrap();
        assert_eq!(prep_disabled.recovery, recovery);
        assert_eq!(
            prep_disabled.selection,
            WakeCandidateSelection::DeliveryDisabled
        );
    }

    // Source: tests/test_checks.py ::
    //   test_wake_order_fault_priority_and_budget_truncation_and_no_end_retry,
    //   test_wake_order_coalesce_moves_retried_task_behind_newer_unattempted
    #[test]
    fn c11_candidate_ordering_coalesce_fault_priority_task_id_and_skip() {
        let rows = vec![
            row(
                "t_retried_fault",
                "fault",
                true,
                "2023-11-14T22:13:25.000000+00:00",
                Some("2023-11-14T22:13:50.000000+00:00"),
                Some(("todo", "", "")),
            ),
            row(
                "t_retried_ev",
                "event",
                true,
                "2023-11-14T22:13:30.000000+00:00",
                Some("2023-11-14T22:13:50.000000+00:00"),
                Some(("todo", "", "")),
            ),
            row(
                "t_fresh_newer",
                "event",
                true,
                "2023-11-14T22:13:40.000000+00:00",
                None,
                Some(("todo", "", "")),
            ),
            row(
                "t_newest",
                "event",
                true,
                "2023-11-14T22:14:00.000000+00:00",
                None,
                Some(("todo", "", "")),
            ),
            row(
                "t_tie_ev_a",
                "event",
                true,
                "2023-11-14T22:14:10.000000+00:00",
                None,
                Some(("todo", "", "")),
            ),
            row(
                "t_tie_ev_b",
                "event",
                true,
                "2023-11-14T22:14:10.000000+00:00",
                None,
                Some(("todo", "", "")),
            ),
            row(
                "t_tie_fl_z",
                "fault",
                true,
                "2023-11-14T22:14:10.000000+00:00",
                None,
                Some(("todo", "", "")),
            ),
        ];
        let skip = vec!["t_tie_ev_b".to_string()];
        let sel = select_wake_candidates(&rows, &skip, true).unwrap();
        let WakeCandidateSelection::Enabled { candidates } = sel else {
            panic!("expected enabled selection");
        };
        let ids: Vec<&str> = candidates.iter().map(|c| c.task_id.as_str()).collect();
        assert_eq!(
            ids,
            vec![
                "t_fresh_newer",
                "t_retried_fault",
                "t_retried_ev",
                "t_newest",
                "t_tie_fl_z",
                "t_tie_ev_a",
            ]
        );
    }

    // Source: tests/test_checks.py ::
    //   test_wake_delivery_gc_retry_cb_order_and_budget,
    //   test_wake_order_fault_priority_and_budget_truncation_and_no_end_retry
    #[test]
    fn c11_evaluate_wake_pass_cb_reset_exact_budget_and_truncation() {
        let cand = |id: &str| WakeCandidate {
            task_id: id.to_string(),
            check_name: "w".to_string(),
            kind: "event".to_string(),
            dedup_key: String::new(),
            skill: "s".to_string(),
            created_at: "2023-11-14T22:00:00.000000+00:00".to_string(),
            last_wake_attempt_at: None,
        };
        let t1 = "2023-11-14T22:01:00.000000+00:00";
        let t2 = "2023-11-14T22:01:01.000000+00:00";
        let t3 = "2023-11-14T22:01:02.000000+00:00";
        let t4 = "2023-11-14T22:01:03.000000+00:00";

        // Fail, then succeed (resets consecutive failure counter!), then fail, then fail -> CB triggers at 4th
        let candidates = vec![cand("c1"), cand("c2"), cand("c3"), cand("c4"), cand("c5")];
        let outcomes = vec![
            WakeDeliveryOutcome {
                task_id: "c1".to_string(),
                delivered: false,
                attempt_at: Some(t1.to_string()),
                remaining_budget_sec: 20.0,
            },
            WakeDeliveryOutcome {
                task_id: "c2".to_string(),
                delivered: true,
                attempt_at: Some(t2.to_string()),
                remaining_budget_sec: 15.0,
            },
            WakeDeliveryOutcome {
                task_id: "c3".to_string(),
                delivered: false,
                attempt_at: Some(t3.to_string()),
                remaining_budget_sec: 10.0,
            },
            WakeDeliveryOutcome {
                task_id: "c4".to_string(),
                delivered: false,
                attempt_at: Some(t4.to_string()),
                // Boundary: remaining == item_timeout (5.0 == 5.0) MUST be attempted
                remaining_budget_sec: 5.0,
            },
        ];

        let decision = evaluate_wake_pass(
            &candidates,
            &outcomes,
            CHECK_WAKE_ITEM_TIMEOUT_SEC,
            CHECK_WAKE_CB_LIMIT,
        )
        .unwrap();
        assert_eq!(decision.attempted_count, 4);
        assert!(!decision.truncated);
        assert_eq!(decision.failed_task_ids, vec!["c1", "c3", "c4"]);
        assert_eq!(decision.transitions.len(), 4);
        // c1 failed: needs_wake=1, notified_at=None, last_wake_attempt_at=t1
        assert_eq!(decision.transitions[0].needs_wake(), 1);
        assert_eq!(decision.transitions[0].notified_at(), None);
        assert_eq!(decision.transitions[0].last_wake_attempt_at(), t1);
        assert!(matches!(
            decision.transitions[0],
            WakeCandidateTransition::Failed {
                preserves_notified_at: true,
                ..
            }
        ));
        // c2 delivered: needs_wake=0, notified_at=t2, last_wake_attempt_at=t2
        assert_eq!(decision.transitions[1].needs_wake(), 0);
        assert_eq!(decision.transitions[1].notified_at(), Some(t2));
        assert_eq!(decision.transitions[1].last_wake_attempt_at(), t2);
        // c4 failed and triggered CB AFTER recording transition
        assert_eq!(decision.transitions[3].task_id(), "c4");
        assert_eq!(decision.transitions[3].needs_wake(), 1);
        assert_eq!(decision.transitions[3].notified_at(), None);
        assert_eq!(decision.transitions[3].last_wake_attempt_at(), t4);
        assert!(matches!(
            decision.transitions[3],
            WakeCandidateTransition::Failed {
                preserves_notified_at: true,
                ..
            }
        ));

        // Budget truncation: remaining < item_timeout (4.0 < 5.0) stops without attempting
        let trunc_outcomes = vec![
            WakeDeliveryOutcome {
                task_id: "c1".to_string(),
                delivered: true,
                attempt_at: Some(t1.to_string()),
                remaining_budget_sec: 7.0,
            },
            WakeDeliveryOutcome {
                task_id: "c2".to_string(),
                delivered: false,
                attempt_at: None,
                remaining_budget_sec: 4.0,
            },
        ];
        let trunc = evaluate_wake_pass(
            &candidates[..2],
            &trunc_outcomes,
            CHECK_WAKE_ITEM_TIMEOUT_SEC,
            CHECK_WAKE_CB_LIMIT,
        )
        .unwrap();
        assert_eq!(trunc.attempted_count, 1);
        assert!(trunc.truncated);
        assert_eq!(trunc.transitions.len(), 1);
        assert!(trunc.failed_task_ids.is_empty());
    }

    // Source: tests/test_sanitize_wake_failure.py ::
    //   test_control_characters, test_truncation
    // and tests/test_checks.py ::
    //   test_wake_failure_reason_with_newlines_and_long_text_stays_one_line
    #[test]
    fn c11_sanitize_and_format_wake_failure_reasons() {
        let controls = [
            '\x1b', '\x00', '\u{2028}', '\u{2029}', '\u{202a}', '\u{202b}', '\u{202c}', '\u{202d}',
            '\u{202e}', '\u{2066}', '\u{2067}', '\u{2068}', '\u{2069}',
        ];
        let input = format!("prefix{}suffix", controls.iter().collect::<String>());
        let sanitized = sanitize_wake_failure_reason(&input, CHECK_WAKE_REASON_LOG_LIMIT);
        for ch in controls {
            assert!(!sanitized.contains(ch), "control char {ch:?} leaked");
        }
        assert_eq!(sanitized, "prefix suffix");

        // Non-ASCII NBSP (\u{00a0}) and full-width space (\u{3000}) are non-printable in Python
        assert_eq!(
            sanitize_wake_failure_reason("a\u{00a0}\u{3000}b", 200),
            "a b"
        );

        // Truncation counted in Unicode code points
        let long = "あ".repeat(250);
        let trunc = sanitize_wake_failure_reason(&long, CHECK_WAKE_REASON_LOG_LIMIT);
        assert!(trunc.ends_with("..."));
        assert_eq!(trunc.chars().count(), 200);

        let exact = "a".repeat(200);
        assert_eq!(sanitize_wake_failure_reason(&exact, 200), exact);

        let empty: [&str; 0] = [];
        assert_eq!(format_wake_failure_reasons(&empty), "");
        assert_eq!(
            format_wake_failure_reasons(&["t1: line1\nline2", "t2: failed"]),
            " reasons=[t1: line1 line2; t2: failed]"
        );
    }

    #[test]
    fn c11_rejects_invalid_inputs_fail_closed() {
        // Duplicate task_id
        let dup = vec![
            row("t1", "event", true, "2023-11-14T22:00:00Z", None, None),
            row("t1", "fault", true, "2023-11-14T22:00:00Z", None, None),
        ];
        assert!(matches!(
            select_wake_recoveries(&dup),
            Err(WakeError::DuplicateTaskId { .. })
        ));

        // Empty or NUL task_id
        let empty_id = vec![row("", "event", true, "2023-11-14T22:00:00Z", None, None)];
        assert!(matches!(
            select_wake_recoveries(&empty_id),
            Err(WakeError::InvalidTaskId { .. })
        ));

        // Negative item_timeout, zero cb_limit, non-finite budget, invalid timestamp, missing outcome
        let c = WakeCandidate {
            task_id: "t1".to_string(),
            check_name: "w".to_string(),
            kind: "event".to_string(),
            dedup_key: String::new(),
            skill: "s".to_string(),
            created_at: "2023-11-14T22:00:00Z".to_string(),
            last_wake_attempt_at: None,
        };
        assert!(matches!(
            evaluate_wake_pass(&[c.clone()], &[], -1.0, 2),
            Err(WakeError::InvalidItemTimeout { .. })
        ));
        assert!(matches!(
            evaluate_wake_pass(&[c.clone()], &[], 5.0, 0),
            Err(WakeError::InvalidCbLimit { .. })
        ));
        assert!(matches!(
            evaluate_wake_pass(&[c.clone()], &[], 5.0, 2),
            Err(WakeError::MissingDeliveryOutcome { .. })
        ));
        assert!(matches!(
            evaluate_wake_pass(
                &[c.clone()],
                &[WakeDeliveryOutcome {
                    task_id: "t1".to_string(),
                    delivered: true,
                    attempt_at: Some("not-a-timestamp".to_string()),
                    remaining_budget_sec: 10.0,
                }],
                5.0,
                2
            ),
            Err(WakeError::InvalidTimestamp(_))
        ));
        assert!(matches!(
            evaluate_wake_pass(
                &[c.clone()],
                &[WakeDeliveryOutcome {
                    task_id: "t1".to_string(),
                    delivered: false,
                    attempt_at: Some("not-a-timestamp".to_string()),
                    remaining_budget_sec: 10.0,
                }],
                5.0,
                2
            ),
            Err(WakeError::InvalidTimestamp(_))
        ));
        assert!(matches!(
            evaluate_wake_pass(
                &[c],
                &[WakeDeliveryOutcome {
                    task_id: "t1".to_string(),
                    delivered: false,
                    attempt_at: None,
                    remaining_budget_sec: 10.0,
                }],
                5.0,
                2
            ),
            Err(WakeError::MissingAttemptTimestamp { .. })
        ));
    }

    #[test]
    fn c11_f2_rejects_trailing_outcomes_after_break_and_contradictory_truncated_slot() {
        let cand = |id: &str| WakeCandidate {
            task_id: id.to_string(),
            check_name: "w".to_string(),
            kind: "event".to_string(),
            dedup_key: String::new(),
            skill: "s".to_string(),
            created_at: "2023-11-14T22:00:00.000000+00:00".to_string(),
            last_wake_attempt_at: None,
        };
        let t1 = "2023-11-14T22:01:00.000000+00:00";
        let candidates = vec![cand("c1"), cand("c2"), cand("c3")];

        // Extra outcome after CB break (cb_limit=1 triggers on c1)
        assert!(matches!(
            evaluate_wake_pass(
                &candidates,
                &[
                    WakeDeliveryOutcome {
                        task_id: "c1".to_string(),
                        delivered: false,
                        attempt_at: Some(t1.to_string()),
                        remaining_budget_sec: 10.0,
                    },
                    WakeDeliveryOutcome {
                        task_id: "c2".to_string(),
                        delivered: true,
                        attempt_at: Some(t1.to_string()),
                        remaining_budget_sec: 9.0,
                    },
                ],
                5.0,
                1
            ),
            Err(WakeError::UnexpectedDeliveryOutcomes { extra_count: 1 })
        ));

        // Extra outcome after budget truncation at c1
        assert!(matches!(
            evaluate_wake_pass(
                &candidates,
                &[
                    WakeDeliveryOutcome {
                        task_id: "c1".to_string(),
                        delivered: false,
                        attempt_at: None,
                        remaining_budget_sec: 4.0,
                    },
                    WakeDeliveryOutcome {
                        task_id: "c2".to_string(),
                        delivered: false,
                        attempt_at: None,
                        remaining_budget_sec: 3.0,
                    },
                ],
                5.0,
                2
            ),
            Err(WakeError::UnexpectedDeliveryOutcomes { extra_count: 1 })
        ));

        // Budget-truncated slot with attempt_at: Some(...) is rejected
        assert!(matches!(
            evaluate_wake_pass(
                &candidates[..1],
                &[WakeDeliveryOutcome {
                    task_id: "c1".to_string(),
                    delivered: false,
                    attempt_at: Some(t1.to_string()),
                    remaining_budget_sec: 4.9,
                }],
                5.0,
                2
            ),
            Err(WakeError::InconsistentDeliveryOutcome { .. })
        ));

        // Budget-truncated slot with delivered: true is rejected
        assert!(matches!(
            evaluate_wake_pass(
                &candidates[..1],
                &[WakeDeliveryOutcome {
                    task_id: "c1".to_string(),
                    delivered: true,
                    attempt_at: None,
                    remaining_budget_sec: 4.9,
                }],
                5.0,
                2
            ),
            Err(WakeError::InconsistentDeliveryOutcome { .. })
        ));
    }

    #[test]
    fn c11_f3_rejects_invalid_row_and_candidate_timestamps_and_sorts_chronologically() {
        // Invalid created_at / last_wake_attempt_at / notified_at in rows
        let mut bad_created = row("t1", "event", true, "", None, Some(("todo", "", "")));
        assert!(matches!(
            select_wake_candidates(std::slice::from_ref(&bad_created), &[], true),
            Err(WakeError::InvalidTimestamp(_))
        ));
        assert!(matches!(
            select_wake_recoveries(std::slice::from_ref(&bad_created)),
            Err(WakeError::InvalidTimestamp(_))
        ));
        bad_created.created_at = "2023-11-14T22:00:00Z".to_string();

        // Priority hijacking via empty last_wake_attempt_at is blocked
        let mut bad_attempt = bad_created.clone();
        bad_attempt.last_wake_attempt_at = Some(String::new());
        assert!(matches!(
            select_wake_candidates(std::slice::from_ref(&bad_attempt), &[], true),
            Err(WakeError::InvalidTimestamp(_))
        ));
        assert!(matches!(
            prepare_wake_pass(std::slice::from_ref(&bad_attempt), &[], true),
            Err(WakeError::InvalidTimestamp(_))
        ));

        let mut bad_notified = bad_created.clone();
        bad_notified.notified_at = Some("not-iso".to_string());
        assert!(matches!(
            select_wake_recoveries(std::slice::from_ref(&bad_notified)),
            Err(WakeError::InvalidTimestamp(_))
        ));

        // Valid notified_at on recovered row stays untouched (sets_notified_at == false)
        let mut recovered_with_notified =
            row("t_rec", "event", true, "2023-11-14T22:00:00Z", None, None);
        recovered_with_notified.notified_at = Some("2023-11-14T21:59:00Z".to_string());
        let rec = select_wake_recoveries(&[recovered_with_notified]).unwrap();
        assert!(!rec.sets_notified_at);
        assert_eq!(rec.items.len(), 1);
        assert!(rec.items[0].preserves_notified_at);

        // Equivalent offsets sort chronologically rather than lexicographically (+09:00 22:00 == 13:00Z < 21:00Z)
        let rows = vec![
            row(
                "t_utc_later",
                "event",
                true,
                "2023-11-14T21:00:00Z",
                None,
                Some(("todo", "", "")),
            ),
            row(
                "t_jst_earlier",
                "event",
                true,
                "2023-11-14T22:00:00+09:00",
                None,
                Some(("todo", "", "")),
            ),
        ];
        let WakeCandidateSelection::Enabled { candidates } =
            select_wake_candidates(&rows, &[], true).unwrap()
        else {
            panic!("expected enabled");
        };
        assert_eq!(
            candidates.iter().map(|c| c.task_id.as_str()).collect::<Vec<_>>(),
            vec!["t_jst_earlier", "t_utc_later"]
        );

        // evaluate_wake_pass also validates candidate created_at and last_wake_attempt_at
        let bad_cand_created = WakeCandidate {
            task_id: "c1".to_string(),
            check_name: "w".to_string(),
            kind: "event".to_string(),
            dedup_key: String::new(),
            skill: "s".to_string(),
            created_at: "bad".to_string(),
            last_wake_attempt_at: None,
        };
        assert!(matches!(
            evaluate_wake_pass(&[bad_cand_created], &[], 5.0, 2),
            Err(WakeError::InvalidTimestamp(_))
        ));
        let bad_cand_attempt = WakeCandidate {
            task_id: "c1".to_string(),
            check_name: "w".to_string(),
            kind: "event".to_string(),
            dedup_key: String::new(),
            skill: "s".to_string(),
            created_at: "2023-11-14T22:00:00Z".to_string(),
            last_wake_attempt_at: Some(String::new()),
        };
        assert!(matches!(
            evaluate_wake_pass(&[bad_cand_attempt], &[], 5.0, 2),
            Err(WakeError::InvalidTimestamp(_))
        ));
    }

    #[test]
    fn c11_f5_build_wake_body_and_plan_delivery_input_validation() {
        // Valid kinds including stagnation with empty skill
        assert_eq!(
            build_wake_body("task-stagnation", "stagnation", "t1", "").unwrap(),
            "check=task-stagnation kind=stagnation task_id=t1 skill="
        );
        assert!(build_wake_body("c1", "fault", "t1", "check-fault").is_ok());

        // Blank / NUL / control check_name
        for bad in ["", "   ", "\t", "a\0b", "a\nb", "a\x1bb"] {
            assert!(matches!(
                build_wake_body(bad, "event", "t1", "s1"),
                Err(WakeError::InvalidCheckName { .. })
            ));
            assert!(matches!(
                plan_wake_delivery(bad, "event", "t1", "s1", None),
                Err(WakeError::InvalidCheckName { .. })
            ));
        }

        // Invalid kind (including NUL, uppercase, unknown)
        for bad_kind in ["", "other", "EVENT", "event\0"] {
            assert!(matches!(
                build_wake_body("c1", bad_kind, "t1", "s1"),
                Err(WakeError::InvalidKind { .. })
            ));
        }

        // Invalid task_id (empty, NUL, control)
        for bad_id in ["", "t\0 1", "t1\nline", "t1\x1b"] {
            assert!(matches!(
                build_wake_body("c1", "event", bad_id, "s1"),
                Err(WakeError::InvalidTaskId { .. })
            ));
        }

        // M5: saved check_tasks.skill rejects NUL (cannot pass in argv) while
        // treating control chars (e.g. tab) as opaque saved strings like Python
        assert!(matches!(
            build_wake_body("c1", "event", "t1", "s\0k"),
            Err(WakeError::InvalidSkill { .. })
        ));
        for saved_skill in ["s\tk", "s\nk", "s\rk", "s\x1bk", "s\u{202e}k"] {
            assert_eq!(
                build_wake_body("c1", "event", "t1", saved_skill).unwrap(),
                format!("check=c1 kind=event task_id=t1 skill={saved_skill}")
            );
        }

        // Empty skill is accepted regardless of kind (event / fault / stagnation)
        for kind in ["event", "fault", "stagnation"] {
            assert_eq!(
                build_wake_body("c1", kind, "t1", "").unwrap(),
                format!("check=c1 kind={kind} task_id=t1 skill=")
            );
        }

        // Non-ASCII Unicode Zs space separators (e.g. U+00A0 NBSP, U+3000) accepted
        assert_eq!(
            build_wake_body("daily\u{00a0}probe", "event", "t1", "sk\u{3000}1").unwrap(),
            "check=daily\u{00a0}probe kind=event task_id=t1 skill=sk\u{3000}1"
        );
        // Whitespace-only name with U+00A0 is still blank and rejected
        assert!(matches!(
            build_wake_body("\u{00a0}", "event", "t1", "s1"),
            Err(WakeError::InvalidCheckName { .. })
        ));
    }

    #[test]
    fn c11_skip_task_ids_and_row_metadata_acceptance_scope() {
        // `skip_task_ids` is matched by `task_id` only: unknown, duplicate, or empty
        // entries are accepted without error, and `kind`/`skill`/`check_name` on
        // rows are not validated by recovery or candidate selection.
        let mut custom_row = row(
            "t_keep",
            "custom-kind",
            true,
            "2023-11-14T22:00:00Z",
            None,
            Some(("todo", "", "")),
        );
        custom_row.check_name = " ".to_string();
        custom_row.skill = String::new();

        let mut skipped_row = row(
            "t_skip",
            "event",
            true,
            "2023-11-14T21:59:00Z",
            None,
            Some(("todo", "", "")),
        );
        skipped_row.skill = "bad\nskill".to_string();

        let skipped_recovery_row = row(
            "t_skip_recover",
            "event",
            true,
            "2023-11-14T21:58:00Z",
            None,
            Some(("done", "", "")),
        );

        let skip_ids = vec![
            "".to_string(),
            "nonexistent-id".to_string(),
            "t_skip".to_string(),
            "t_skip".to_string(),
            "t_skip_recover".to_string(),
        ];

        let plan = prepare_wake_pass(
            &[custom_row, skipped_row, skipped_recovery_row],
            &skip_ids,
            true,
        )
        .unwrap();
        assert_eq!(plan.recovery.items.len(), 1);
        assert_eq!(plan.recovery.items[0].task_id, "t_skip_recover");
        let WakeCandidateSelection::Enabled { candidates } = plan.selection else {
            panic!("expected enabled selection");
        };
        assert_eq!(candidates.len(), 1);
        assert_eq!(candidates[0].task_id, "t_keep");
        assert_eq!(candidates[0].kind, "custom-kind");
        assert_eq!(candidates[0].skill, "");
    }

    #[test]
    fn c11_unexpected_trailing_outcomes_error_message_matches_early_stop() {
        let cand = WakeCandidate {
            task_id: "c1".to_string(),
            check_name: "w".to_string(),
            kind: "event".to_string(),
            dedup_key: String::new(),
            skill: "s".to_string(),
            created_at: "2023-11-14T22:00:00.000000+00:00".to_string(),
            last_wake_attempt_at: None,
        };
        let mut c2 = cand.clone();
        c2.task_id = "c2".to_string();
        let err = evaluate_wake_pass(
            &[cand, c2],
            &[
                WakeDeliveryOutcome {
                    task_id: "c1".to_string(),
                    delivered: false,
                    attempt_at: None,
                    remaining_budget_sec: 4.0,
                },
                WakeDeliveryOutcome {
                    task_id: "c2".to_string(),
                    delivered: false,
                    attempt_at: None,
                    remaining_budget_sec: 3.0,
                },
            ],
            5.0,
            2,
        )
        .unwrap_err();
        assert_eq!(
            err.to_string(),
            "received 1 unexpected trailing delivery outcome(s) beyond inspected candidates"
        );
    }
}
