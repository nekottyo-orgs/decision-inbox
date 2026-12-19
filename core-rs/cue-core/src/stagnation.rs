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
//! - Candidates are ordered by `(baseline_at ASC, task_id ASC)`. Every candidate
//!   whose baseline timestamp cannot be parsed is skipped and scanning continues
//!   (without re-sorting by parsed time or falling back from `claimed_at` to
//!   `created_at`). `none` (`invalid_created_at`) is returned only when at least
//!   one eligible candidate exists and none is parseable. `open_tasks` still
//!   counts all eligible candidates, including skipped ones.
//! - Each candidate is checked strictly against its lane threshold
//!   (`threshold_seconds` for `todo`, `active_threshold_seconds` for `doing` / `worker`).
//! - When `last_done_at` or `last_done_request` is absent, empty, truncated, or
//!   unparseable, detection falls back to `create` (never silently dropping
//!   notifications or falsely suppressing another task).
//! - Notice `request` bodies reserve space for the trailing metadata
//!   (`stagnated_count=` / `open_tasks=`, plus `stagnated_ids_sha256=` whenever
//!   not all stagnated IDs can be emitted as complete `stagnated_task_id=` lines)
//!   so lines are never truncated mid-ID and counts are always intact within
//!   `TASK_LIMIT_REQUEST` (1000 code points).
//! - Read-back splits strictly on `\n` (parity with Python `split('\n')`). If any
//!   currently stagnated `task_id` is not covered by the latest `done` notice's
//!   canonical digest (`stagnated_ids_sha256=`) or complete `stagnated_task_id=`
//!   set (legacy fallback: `oldest_task_id=`), renotification is not suppressed
//!   even within `renotify_seconds`.
//! - When an open notice exists and at least one candidate is stagnated, `Updated`
//!   returns `task_id`, `oldest_task_id`, `request`, and `request_changed` (never
//!   `remaining`). The glue layer must only update `tasks.request` and
//!   `tasks.updated_at` (via `timestamp_after`) when `request_changed` is `true`.

use std::collections::{BTreeSet, HashMap, HashSet};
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
///
/// For stagnation detection, [`detect_task_stagnation`] iterates all eligible
/// candidates in this same order and skips any whose `baseline_at` cannot be parsed.
pub fn select_oldest_candidate(
    candidates: &[StagnationCandidate],
) -> Option<(&StagnationCandidate, usize)> {
    let ordered = ordered_candidates(candidates);
    let count = ordered.len();
    ordered.first().copied().map(|row| (row, count))
}

/// Parsed representation of a previously `done` stagnation notice's `request`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NotifiedStagnationRecord<'a> {
    /// Complete `stagnated_task_id=` values (or legacy `oldest_task_id=` fallback).
    pub ids: HashSet<&'a str>,
    /// Canonical SHA-256 hex digest of the full stagnated ID set when the notice overflowed.
    pub ids_sha256: Option<&'a str>,
}

/// Domain separator for `stagnated_ids_sha256` canonical set hashing.
const STAGNATION_IDS_HASH_DOMAIN: &[u8] = b"cue-stagnation-ids-v1\n";

/// Strip NUL and CR/LF from single-line interpolated values to prevent newline injection.
fn sanitize_line_value(value: &str) -> String {
    value
        .chars()
        .filter(|&c| c != '\0' && c != '\r' && c != '\n')
        .collect()
}

/// Whether `task_id` can be emitted verbatim on a `stagnated_task_id=` line.
fn is_listable_task_id(task_id: &str) -> bool {
    !task_id.is_empty()
        && !task_id.contains('\0')
        && !task_id.contains('\r')
        && !task_id.contains('\n')
}

/// Minimal, zero-dependency FIPS 180-4 SHA-256 returning 64 lowercase hex characters.
fn sha256_hex(data: &[u8]) -> String {
    const H_INIT: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];

    let bit_len = (data.len() as u64).wrapping_mul(8);
    let pad_zeros = (56 + 64 - ((data.len() + 1) % 64)) % 64;
    let mut padded = Vec::with_capacity(data.len() + 1 + pad_zeros + 8);
    padded.extend_from_slice(data);
    padded.push(0x80);
    padded.resize(padded.len() + pad_zeros, 0u8);
    padded.extend_from_slice(&bit_len.to_be_bytes());

    let mut state = H_INIT;
    for chunk in padded.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            let j = i * 4;
            w[i] = u32::from_be_bytes([chunk[j], chunk[j + 1], chunk[j + 2], chunk[j + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = state;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let temp1 = h
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let temp2 = s0.wrapping_add(maj);

            h = g;
            g = f;
            f = e;
            e = d.wrapping_add(temp1);
            d = c;
            c = b;
            b = a;
            a = temp1.wrapping_add(temp2);
        }
        state[0] = state[0].wrapping_add(a);
        state[1] = state[1].wrapping_add(b);
        state[2] = state[2].wrapping_add(c);
        state[3] = state[3].wrapping_add(d);
        state[4] = state[4].wrapping_add(e);
        state[5] = state[5].wrapping_add(f);
        state[6] = state[6].wrapping_add(g);
        state[7] = state[7].wrapping_add(h);
    }

    let mut out = String::with_capacity(64);
    for word in state {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{word:08x}");
    }
    out
}

/// Canonical order-independent SHA-256 hex digest of a stagnated task ID set.
/// Uses UTF-8/code-point sorted unique IDs with byte-length prefixes to avoid boundary collisions.
pub fn stagnated_ids_sha256(stagnated_ids: &[&str]) -> String {
    let unique: BTreeSet<&str> = stagnated_ids.iter().copied().collect();
    let mut payload = Vec::with_capacity(STAGNATION_IDS_HASH_DOMAIN.len() + unique.len() * 40);
    payload.extend_from_slice(STAGNATION_IDS_HASH_DOMAIN);
    for id in unique {
        payload.extend_from_slice(id.len().to_string().as_bytes());
        payload.push(b':');
        payload.extend_from_slice(id.as_bytes());
        payload.push(b'\n');
    }
    sha256_hex(&payload)
}

fn parse_positive_ascii_i64(val: &str) -> Option<i64> {
    if val.is_empty() || !val.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    val.parse::<i64>().ok().filter(|&n| n >= 1)
}

fn is_lower_hex_64(val: &str) -> bool {
    val.len() == 64
        && val
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Parse a `done` notice's `request` strictly splitting on `\n` (parity with Python `split('\n')`).
///
/// Fail-closed rules:
/// - Modern notices (containing any `stagnated_task_id=`, `stagnated_ids_sha256=`,
///   `stagnated_count=`, or `open_tasks=` line) MUST carry valid positive `stagnated_count=`
///   followed by valid positive `open_tasks=` (`open_tasks >= stagnated_count`), with no
///   non-empty lines after `open_tasks=`, proving the body was not truncated mid-ID.
/// - Legacy notices (`oldest_task_id=` only, without modern fields) are accepted only when
///   `oldest_task_id=` is followed by a newline and the body was not truncated at
///   `TASK_LIMIT_REQUEST` without a legacy `todo_check_tasks=` footer.
pub fn parse_notified_stagnation_request(request_text: &str) -> Option<NotifiedStagnationRecord<'_>> {
    if request_text.is_empty() {
        return None;
    }
    let lines: Vec<&str> = request_text.split('\n').collect();
    let mut stagnated_ids = HashSet::new();
    let mut oldest_fallback: Option<(&str, usize)> = None;
    let mut saw_oldest_task_id = false;
    let mut ids_sha256: Option<&str> = None;
    let mut stagnated_count: Option<i64> = None;
    let mut open_tasks: Option<i64> = None;

    let mut saw_stagnated_id = false;
    let mut saw_ids_sha256 = false;
    let mut saw_stagnated_count = false;
    let mut saw_open_tasks = false;
    let mut saw_todo_check_tasks = false;

    for (idx, &line) in lines.iter().enumerate() {
        if saw_open_tasks {
            if !line.is_empty() {
                return None;
            }
            continue;
        }
        if let Some(val) = line.strip_prefix("stagnated_task_id=") {
            saw_stagnated_id = true;
            if val.is_empty()
                || val.contains('\r')
                || val.contains('\0')
                || saw_ids_sha256
                || saw_stagnated_count
            {
                return None;
            }
            stagnated_ids.insert(val);
        } else if let Some(val) = line.strip_prefix("stagnated_ids_sha256=") {
            if saw_ids_sha256 || saw_stagnated_count || !is_lower_hex_64(val) {
                return None;
            }
            saw_ids_sha256 = true;
            ids_sha256 = Some(val);
        } else if let Some(val) = line.strip_prefix("stagnated_count=") {
            if saw_stagnated_count {
                return None;
            }
            saw_stagnated_count = true;
            stagnated_count = Some(parse_positive_ascii_i64(val)?);
        } else if let Some(val) = line.strip_prefix("open_tasks=") {
            if !saw_stagnated_count {
                return None;
            }
            saw_open_tasks = true;
            open_tasks = Some(parse_positive_ascii_i64(val)?);
        } else if let Some(val) = line.strip_prefix("oldest_task_id=") {
            if !saw_oldest_task_id {
                saw_oldest_task_id = true;
                if !val.is_empty() && !val.contains('\r') && !val.contains('\0') {
                    oldest_fallback = Some((val, idx));
                }
            }
        } else if let Some(val) = line.strip_prefix("todo_check_tasks=") {
            if parse_positive_ascii_i64(val).is_some() {
                saw_todo_check_tasks = true;
            }
        }
    }

    let is_modern = saw_stagnated_id || saw_ids_sha256 || saw_stagnated_count || saw_open_tasks;
    if is_modern {
        let (Some(sc), Some(ot)) = (stagnated_count, open_tasks) else {
            return None;
        };
        if ot < sc {
            return None;
        }
        if ids_sha256.is_none() && stagnated_ids.is_empty() {
            return None;
        }
        if (stagnated_ids.len() as i64) > sc {
            return None;
        }
        return Some(NotifiedStagnationRecord {
            ids: stagnated_ids,
            ids_sha256,
        });
    }

    if let Some((val, idx)) = oldest_fallback {
        if idx + 1 >= lines.len() {
            return None;
        }
        if request_text.chars().count() >= TASK_LIMIT_REQUEST && !saw_todo_check_tasks {
            return None;
        }
        let mut fallback = HashSet::with_capacity(1);
        fallback.insert(val);
        return Some(NotifiedStagnationRecord {
            ids: fallback,
            ids_sha256: None,
        });
    }

    None
}

/// Extract previously notified task IDs from a `done` notice's `request`.
/// Returns an empty set when the notice is unreadable, truncated, or malformed (fail-closed).
pub fn extract_notified_task_ids(request_text: &str) -> HashSet<&str> {
    parse_notified_stagnation_request(request_text)
        .map(|rec| rec.ids)
        .unwrap_or_default()
}

/// Determine whether `stagnated_ids` contains any ID not provably covered by `prev_record`.
/// Fails closed (`true`) whenever `prev_record` is `None` or coverage cannot be proven.
pub fn has_new_stagnated_id(
    stagnated_ids: &[&str],
    prev_record: Option<&NotifiedStagnationRecord<'_>>,
) -> bool {
    let Some(prev) = prev_record else {
        return true;
    };
    if stagnated_ids.is_empty() {
        return false;
    }
    if let Some(prev_hash) = prev.ids_sha256 {
        if stagnated_ids_sha256(stagnated_ids) == prev_hash {
            return false;
        }
    }
    if !prev.ids.is_empty() && stagnated_ids.iter().all(|id| prev.ids.contains(id)) {
        return false;
    }
    true
}

fn format_age_seconds(age: f64) -> String {
    (age.trunc() as i64).to_string()
}

/// Build the stagnation `request` body (truncation-safe within `TASK_LIMIT_REQUEST` = 1000 code points).
///
/// Format:
/// - `threshold_seconds=<lane_threshold>`
/// - `oldest_task_id=<sanitized_id>`
/// - `oldest_created_at=<sanitized_created_at>`
/// - `age_seconds=<int(age)>`
/// - `stagnated_task_id=<id>` (baseline ASC prefix of complete lines fitting within remaining budget, up to 20)
/// - `stagnated_ids_sha256=<64 lower hex>` (present whenever not all stagnated IDs fit as complete lines)
/// - `stagnated_count=<total stagnated>` (always present and complete)
/// - `open_tasks=<total candidates>` (always present and complete)
pub fn build_stagnation_request(
    threshold_seconds: i64,
    oldest_task_id: &str,
    oldest_created_at: &str,
    age_seconds: &str,
    stagnated_ids: &[&str],
    open_tasks: usize,
) -> String {
    let id_val = sanitize_line_value(oldest_task_id);
    let ts_val = sanitize_line_value(oldest_created_at);
    let age_val = sanitize_line_value(age_seconds);

    let h0 = format!("threshold_seconds={threshold_seconds}");
    let h1 = format!("oldest_task_id={id_val}");
    let h2 = format!("oldest_created_at={ts_val}");
    let h3 = format!("age_seconds={age_val}");
    let t_count = format!("stagnated_count={}", stagnated_ids.len());
    let t_open = format!("open_tasks={open_tasks}");

    // Fast path: all stagnated IDs are listable, <= CHECK_STAGNATION_MAX_LISTED,
    // and the complete body fits within TASK_LIMIT_REQUEST without needing a digest line.
    if stagnated_ids.len() <= CHECK_STAGNATION_MAX_LISTED
        && stagnated_ids.iter().all(|id| is_listable_task_id(id))
    {
        let mut full_lines = Vec::with_capacity(6 + stagnated_ids.len());
        full_lines.push(h0.clone());
        full_lines.push(h1.clone());
        full_lines.push(h2.clone());
        full_lines.push(h3.clone());
        for tid in stagnated_ids {
            full_lines.push(format!("stagnated_task_id={tid}"));
        }
        full_lines.push(t_count.clone());
        full_lines.push(t_open.clone());
        let full_body = full_lines.join("\n");
        if full_body.chars().count() <= TASK_LIMIT_REQUEST {
            return full_body;
        }
    }

    // Overflow path: reserve tail (`stagnated_ids_sha256`, `stagnated_count`, `open_tasks`)
    // and emit only complete `stagnated_task_id=` lines that fit within remaining budget.
    let t_hash = format!("stagnated_ids_sha256={}", stagnated_ids_sha256(stagnated_ids));
    let tail_str = format!("{t_hash}\n{t_count}\n{t_open}");
    let tail_chars = tail_str.chars().count();

    let header_str = format!("{h0}\n{h1}\n{h2}\n{h3}");
    let base_chars = header_str.chars().count() + 1 + tail_chars;

    if base_chars <= TASK_LIMIT_REQUEST {
        let mut budget = TASK_LIMIT_REQUEST - base_chars;
        let mut listed_lines = Vec::new();
        for tid in stagnated_ids.iter().take(CHECK_STAGNATION_MAX_LISTED) {
            if !is_listable_task_id(tid) {
                continue;
            }
            let line = format!("stagnated_task_id={tid}");
            let cost = 1 + line.chars().count();
            if cost <= budget {
                listed_lines.push(line);
                budget -= cost;
            } else {
                break;
            }
        }
        let mut lines = Vec::with_capacity(7 + listed_lines.len());
        lines.push(h0);
        lines.push(h1);
        lines.push(h2);
        lines.push(h3);
        lines.extend(listed_lines);
        lines.push(t_hash);
        lines.push(t_count);
        lines.push(t_open);
        return lines.join("\n");
    }

    // Extreme header overflow (e.g. >700-char oldest_task_id or oldest_created_at):
    // preserve tail intact, omit `stagnated_task_id=` lines, and bound header values to fit.
    let fixed_chars = h0.chars().count()
        + 1
        + "oldest_task_id=".len()
        + 1
        + "oldest_created_at=".len()
        + 1
        + h3.chars().count()
        + 1
        + tail_chars;
    let header_val_budget = TASK_LIMIT_REQUEST.saturating_sub(fixed_chars);
    let id_chars = id_val.chars().count();
    let ts_chars = ts_val.chars().count();
    let ts_reserved = ts_chars.min(64).min(header_val_budget);
    let id_keep = id_chars.min(header_val_budget - ts_reserved);
    let ts_keep = ts_chars.min(header_val_budget - id_keep);

    let raw = [
        h0,
        format!("oldest_task_id={}", truncate_chars(&id_val, id_keep)),
        format!("oldest_created_at={}", truncate_chars(&ts_val, ts_keep)),
        h3,
        t_hash,
        t_count,
        t_open,
    ]
    .join("\n");
    truncate_chars(&raw, TASK_LIMIT_REQUEST)
}

/// Build the stagnation `remaining` summary (sanitized, truncated to 2000 code points).
pub fn build_stagnation_remaining(
    oldest_task_id: &str,
    age_seconds: &str,
    stagnated_count: usize,
    open_tasks: usize,
) -> String {
    let id_val = sanitize_line_value(oldest_task_id);
    let age_val = sanitize_line_value(age_seconds);
    let raw = format!(
        "oldest={id_val} age={age_val}s stagnated={stagnated_count} open={open_tasks}"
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
    if ordered.is_empty() {
        return Ok(StagnationDecision::None {
            reason: StagnationNoneReason::NoCandidates,
            oldest_task_id: None,
        });
    }

    let mut first_parseable: Option<&StagnationCandidate> = None;
    let mut stagnated: Vec<(&StagnationCandidate, f64, i64)> = Vec::new();
    for &cand in &ordered {
        let Ok(baseline_ts) = parse_iso_ts(cand.baseline_at()) else {
            continue;
        };
        if first_parseable.is_none() {
            first_parseable = Some(cand);
        }
        let age = input.now_ts - baseline_ts;
        if !age.is_finite() {
            return Err(StagnationError::NonFiniteNumber { field: "age" });
        }
        let th = lane_threshold(input.config, &cand.lane);
        if is_exceeded_threshold(th, age) {
            stagnated.push((cand, age, th));
        }
    }

    let Some(first_parseable) = first_parseable else {
        return Ok(StagnationDecision::None {
            reason: StagnationNoneReason::InvalidCreatedAt,
            oldest_task_id: None,
        });
    };

    if stagnated.is_empty() {
        return Ok(StagnationDecision::None {
            reason: StagnationNoneReason::WithinThreshold,
            oldest_task_id: Some(first_parseable.task_id.clone()),
        });
    }

    let (oldest, oldest_age, oldest_threshold) = stagnated[0];
    let stagnated_ids: Vec<&str> = stagnated.iter().map(|(c, _, _)| c.task_id.as_str()).collect();

    let prev_record = input
        .last_done_request
        .and_then(parse_notified_stagnation_request);
    let has_new = if matches!(input.last_done_at, None | Some("")) {
        true
    } else {
        has_new_stagnated_id(&stagnated_ids, prev_record.as_ref())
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
        has_new,
    )?;

    match action {
        StagnationCoreAction::None => Ok(StagnationDecision::None {
            reason: StagnationNoneReason::WithinThreshold,
            oldest_task_id: Some(first_parseable.task_id.clone()),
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

    // 5. Enumeration cap (20), truncation-safe tail reservation, UUID suppression, and sanitization

    #[test]
    fn c10_lists_at_most_20_stagnated_ids_in_baseline_order_and_preserves_tail() {
        let ids: Vec<String> = (0..25).map(|i| format!("t{i:02}")).collect();
        let id_refs: Vec<&str> = ids.iter().map(|s| s.as_str()).collect();
        let req = build_stagnation_request(100, "t00", "2023-11-14T20:00:00Z", "200", &id_refs, 30);
        let listed: Vec<&str> = req
            .split('\n')
            .filter_map(|l| l.strip_prefix("stagnated_task_id="))
            .collect();
        assert_eq!(listed.len(), 20);
        assert_eq!(listed[0], "t00");
        assert_eq!(listed[19], "t19");
        assert!(req.contains(&format!(
            "stagnated_ids_sha256={}\n",
            stagnated_ids_sha256(&id_refs)
        )));
        assert!(req.contains("stagnated_count=25\n"));
        assert!(req.ends_with("open_tasks=30"));
        assert!(req.chars().count() <= TASK_LIMIT_REQUEST);

        let base = build_stagnation_request(1, "", "2023-11-14T22:13:20Z", "2", &[""], 1)
            .chars()
            .count();
        let long_id = "x".repeat(990);
        let req_trunc =
            build_stagnation_request(1, &long_id, "2023-11-14T22:13:20Z", "2", &[&long_id], 1);
        assert!(base < 1000);
        assert_eq!(req_trunc.chars().count(), 1000);
        assert!(!req_trunc.contains('\0'));
        assert!(!req_trunc.contains("stagnated_task_id="));
        assert!(req_trunc.contains(&format!(
            "stagnated_ids_sha256={}\n",
            stagnated_ids_sha256(&[long_id.as_str()])
        )));
        assert!(req_trunc.contains("stagnated_count=1\n"));
        assert!(req_trunc.ends_with("open_tasks=1"));

        let rem_base = build_stagnation_remaining("", "2", 1, 1).chars().count();
        let rem_2001 = build_stagnation_remaining(&"あ".repeat(2001 - rem_base), "2", 1, 1);
        assert_eq!(rem_2001.chars().count(), 2000);
    }

    #[test]
    fn c10_sha256_fips_180_4_vectors_and_canonical_set_digest() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
        // 55, 56, 64-byte padding boundary lengths
        assert_eq!(
            sha256_hex(&[b'a'; 55]),
            "9f4390f8d30c2dd92ec9f095b65e2b9ae9b0a925a5258e241c9f1e910f734318"
        );
        assert_eq!(
            sha256_hex(&[b'a'; 56]),
            "b35439a4ac6f0948b6d6f9e3c6af0f5f590ce20f1bde7090ef7970686ec6738a"
        );
        assert_eq!(
            sha256_hex(&[b'a'; 64]),
            "ffe054fe7ae0cb6dc65c3af9b61d5209f439851db43d0ba5997337df154668eb"
        );

        // Order-independent and boundary-collision-free
        assert_eq!(stagnated_ids_sha256(&["b", "a"]), stagnated_ids_sha256(&["a", "b"]));
        assert_ne!(
            stagnated_ids_sha256(&["ab", "c"]),
            stagnated_ids_sha256(&["a", "bc"])
        );
        assert_ne!(
            stagnated_ids_sha256(&["a\nb"]),
            stagnated_ids_sha256(&["a", "b"])
        );
    }

    #[test]
    fn c10_real_uuids_truncation_safe_and_renotify_suppression() {
        let c = cfg_split(true, 100, 100, 600);
        let done_within = iso_utc_from_epoch(NOW_I64 - 10);
        let done_after = iso_utc_from_epoch(NOW_I64 - 600);

        for count in [16usize, 17, 21, 25] {
            let candidates: Vec<StagnationCandidate> = (0..count)
                .map(|i| {
                    let uid = format!("a1b2c3d4e5f647899abcdef0{:08x}", i);
                    assert_eq!(uid.len(), 32);
                    cand(&uid, NOW_I64 - 500 + i as i64, "", "todo")
                })
                .collect();
            let expected_ids: HashSet<&str> =
                candidates.iter().map(|c| c.task_id.as_str()).collect();

            let created = detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &candidates,
                open_notice: None,
                last_done_at: None,
                last_done_request: None,
            })
            .unwrap();
            let req = match created {
                StagnationDecision::Created { task, .. } => task.request,
                other => panic!("count={count}: expected Created, got {other:?}"),
            };

            assert!(
                req.chars().count() <= TASK_LIMIT_REQUEST,
                "count={count}: request exceeded limit: {}",
                req.chars().count()
            );
            let lines: Vec<&str> = req.split('\n').collect();
            let listed: Vec<&str> = lines
                .iter()
                .filter_map(|l| l.strip_prefix("stagnated_task_id="))
                .collect();
            for tid in &listed {
                assert_eq!(tid.len(), 32, "count={count}: partial UUID line: {tid:?}");
                assert!(
                    expected_ids.contains(tid),
                    "count={count}: unexpected UUID line: {tid:?}"
                );
            }
            assert_eq!(
                lines[lines.len() - 2],
                format!("stagnated_count={count}"),
                "count={count}: stagnated_count missing or corrupted"
            );
            assert_eq!(
                lines[lines.len() - 1],
                format!("open_tasks={count}"),
                "count={count}: open_tasks missing or corrupted"
            );
            if count == 16 {
                assert_eq!(listed.len(), 16);
                assert!(!req.contains("stagnated_ids_sha256="));
            } else {
                assert!(listed.len() < count && !listed.is_empty());
                assert!(lines[lines.len() - 3].starts_with("stagnated_ids_sha256="));
            }

            // Same set after done within renotify_seconds MUST suppress (no infinite re-notify loop)
            assert!(
                matches!(
                    detect_task_stagnation(&DetectStagnationInput {
                        config: &c,
                        now_ts: NOW_F64,
                        candidates: &candidates,
                        open_notice: None,
                        last_done_at: Some(&done_within),
                        last_done_request: Some(&req),
                    })
                    .unwrap(),
                    StagnationDecision::Suppressed {
                        reason: StagnationSuppressReason::RenotifyInterval,
                        ..
                    }
                ),
                "count={count}: same UUID set within renotify_seconds must be suppressed"
            );

            // Adding one brand-new UUID beyond listed prefix MUST create within renotify_seconds
            let mut with_new = candidates.clone();
            with_new.push(cand(
                "ffffffffffffffffffffffffffffffff",
                NOW_I64 - 150,
                "",
                "todo",
            ));
            assert!(
                matches!(
                    detect_task_stagnation(&DetectStagnationInput {
                        config: &c,
                        now_ts: NOW_F64,
                        candidates: &with_new,
                        open_notice: None,
                        last_done_at: Some(&done_within),
                        last_done_request: Some(&req),
                    })
                    .unwrap(),
                    StagnationDecision::Created { .. }
                ),
                "count={count}: new UUID must bypass suppression"
            );

            // Swapping an unlisted task for a brand-new task (same count, same top listed IDs) MUST create
            if count > listed.len() {
                let mut swapped = candidates[..count - 1].to_vec();
                swapped.push(cand(
                    "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
                    NOW_I64 - 150,
                    "",
                    "todo",
                ));
                assert!(
                    matches!(
                        detect_task_stagnation(&DetectStagnationInput {
                            config: &c,
                            now_ts: NOW_F64,
                            candidates: &swapped,
                            open_notice: None,
                            last_done_at: Some(&done_within),
                            last_done_request: Some(&req),
                        })
                        .unwrap(),
                        StagnationDecision::Created { .. }
                    ),
                    "count={count}: swapped unlisted UUID must not be falsely suppressed"
                );
            }

            // Shrinking to a subset of listed IDs stays suppressed within renotify_seconds
            let subset = candidates[..3].to_vec();
            assert!(
                matches!(
                    detect_task_stagnation(&DetectStagnationInput {
                        config: &c,
                        now_ts: NOW_F64,
                        candidates: &subset,
                        open_notice: None,
                        last_done_at: Some(&done_within),
                        last_done_request: Some(&req),
                    })
                    .unwrap(),
                    StagnationDecision::Suppressed { .. }
                ),
                "count={count}: subset of listed UUIDs should stay suppressed"
            );

            // At renotify_seconds boundary, same set creates again
            assert!(
                matches!(
                    detect_task_stagnation(&DetectStagnationInput {
                        config: &c,
                        now_ts: NOW_F64,
                        candidates: &candidates,
                        open_notice: None,
                        last_done_at: Some(&done_after),
                        last_done_request: Some(&req),
                    })
                    .unwrap(),
                    StagnationDecision::Created { .. }
                ),
                "count={count}: same set at renotify_seconds must re-create"
            );
        }
    }

    #[test]
    fn c10_boundary_exact_1000_one_over_and_200_char_ids() {
        let c = cfg_split(true, 100, 100, 600);
        let done_within = iso_utc_from_epoch(NOW_I64 - 10);

        // 4 x 200-char IDs: no partial ID, tail intact, done -> next tick suppresses
        let long200: Vec<StagnationCandidate> = (0..4)
            .map(|i| {
                let id = format!("{i:02}_{}", "k".repeat(197));
                assert_eq!(id.len(), 200);
                cand(&id, NOW_I64 - 500 + i as i64, "", "todo")
            })
            .collect();
        let req200 = match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &long200,
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap()
        {
            StagnationDecision::Created { task, .. } => task.request,
            other => panic!("expected Created, got {other:?}"),
        };
        assert!(req200.chars().count() <= TASK_LIMIT_REQUEST);
        let listed200: Vec<&str> = req200
            .split('\n')
            .filter_map(|l| l.strip_prefix("stagnated_task_id="))
            .collect();
        assert_eq!(listed200.len(), 2);
        assert!(listed200.iter().all(|id| id.len() == 200));
        assert!(req200.contains("stagnated_ids_sha256="));
        assert!(req200.ends_with("stagnated_count=4\nopen_tasks=4"));
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &long200,
                open_notice: None,
                last_done_at: Some(&done_within),
                last_done_request: Some(&req200),
            })
            .unwrap(),
            StagnationDecision::Suppressed { .. }
        ));

        // Exact 1000 vs 1001 boundary on fast path
        let ts = "2023-11-14T20:00:00.000000+00:00";
        let fixed_ids: Vec<String> = (0..15).map(|i| format!("{i:032x}")).collect();
        let probe = {
            let mut v = fixed_ids.clone();
            v.push("z".to_string());
            let refs: Vec<&str> = v.iter().map(|s| s.as_str()).collect();
            build_stagnation_request(100, &refs[0], ts, "500", &refs, 16)
        };
        let extra = TASK_LIMIT_REQUEST - probe.chars().count();
        let exact_id = "z".repeat(1 + extra);
        let over_id = "z".repeat(2 + extra);

        let mut exact_ids = fixed_ids.clone();
        exact_ids.push(exact_id);
        let exact_refs: Vec<&str> = exact_ids.iter().map(|s| s.as_str()).collect();
        let req_exact = build_stagnation_request(100, exact_refs[0], ts, "500", &exact_refs, 16);
        assert_eq!(req_exact.chars().count(), 1000);
        assert!(!req_exact.contains("stagnated_ids_sha256="));
        assert!(req_exact.ends_with("stagnated_count=16\nopen_tasks=16"));
        assert_eq!(
            req_exact
                .split('\n')
                .filter(|l| l.starts_with("stagnated_task_id="))
                .count(),
            16
        );

        let mut over_ids = fixed_ids;
        over_ids.push(over_id);
        let over_refs: Vec<&str> = over_ids.iter().map(|s| s.as_str()).collect();
        let req_over = build_stagnation_request(100, over_refs[0], ts, "500", &over_refs, 16);
        assert!(req_over.chars().count() <= 1000);
        assert!(req_over.contains("stagnated_ids_sha256="));
        assert!(req_over.ends_with("stagnated_count=16\nopen_tasks=16"));
        let over_set: HashSet<&str> = over_refs.iter().copied().collect();
        for tid in req_over
            .split('\n')
            .filter_map(|l| l.strip_prefix("stagnated_task_id="))
        {
            assert!(over_set.contains(tid), "partial ID line emitted: {tid:?}");
        }

        // Exact 1000 vs 1001 boundary on overflow path (last fitting listed ID at exact 1000 vs excluded at 1001)
        let mut ov_base: Vec<String> = (0..13).map(|i| format!("{i:032x}")).collect();
        ov_base.push("y".to_string());
        for i in 14..21 {
            ov_base.push(format!("{i:032x}"));
        }
        let ov_probe = {
            let refs: Vec<&str> = ov_base.iter().map(|s| s.as_str()).collect();
            build_stagnation_request(100, refs[0], ts, "500", &refs, 21)
        };
        let ov_listed_probe: Vec<&str> = ov_probe
            .split('\n')
            .filter_map(|l| l.strip_prefix("stagnated_task_id="))
            .collect();
        // Replace item 13 with a length that lands item 13 at exact 1000 chars when item 14 does not fit
        assert!(ov_listed_probe.len() >= 14);
        let ov_14_prefix: Vec<String> = (0..13)
            .map(|i| format!("{i:032x}"))
            .chain(std::iter::once("m".to_string()))
            .chain((14..21).map(|i| format!("{i:032x}")))
            .collect();
        let ov_refs_short: Vec<&str> = ov_14_prefix.iter().map(|s| s.as_str()).collect();
        let req_m_len = build_stagnation_request(100, ov_refs_short[0], ts, "500", &ov_refs_short, 21);
        // Compute exact budget left after 13 UUIDs in overflow mode
        let ov_13_only_len = {
            let mut v: Vec<String> = (0..13).map(|i| format!("{i:032x}")).collect();
            v.push("q".repeat(300)); // guaranteed not to fit after 13 UUIDs
            for i in 14..21 {
                v.push(format!("{i:032x}"));
            }
            let refs: Vec<&str> = v.iter().map(|s| s.as_str()).collect();
            build_stagnation_request(100, refs[0], ts, "500", &refs, 21)
                .chars()
                .count()
        };
        assert!(req_m_len.chars().count() <= 1000);
        let rem_budget = TASK_LIMIT_REQUEST - ov_13_only_len;
        let line_prefix_cost = 1 + "stagnated_task_id=".len();
        assert!(rem_budget > line_prefix_cost);
        let exact_14_len = rem_budget - line_prefix_cost;
        let make_ov = |id14: String| {
            let mut v: Vec<String> = (0..13).map(|i| format!("{i:032x}")).collect();
            v.push(id14);
            for i in 14..21 {
                v.push(format!("{i:032x}"));
            }
            v
        };
        let ov_exact_vec = make_ov("m".repeat(exact_14_len));
        let ov_exact_refs: Vec<&str> = ov_exact_vec.iter().map(|s| s.as_str()).collect();
        let req_ov_exact =
            build_stagnation_request(100, ov_exact_refs[0], ts, "500", &ov_exact_refs, 21);
        assert_eq!(req_ov_exact.chars().count(), 1000);
        assert_eq!(
            req_ov_exact
                .split('\n')
                .filter(|l| l.starts_with("stagnated_task_id="))
                .count(),
            14
        );
        assert!(req_ov_exact.ends_with("stagnated_count=21\nopen_tasks=21"));

        let ov_over_vec = make_ov("m".repeat(exact_14_len + 1));
        let ov_over_refs: Vec<&str> = ov_over_vec.iter().map(|s| s.as_str()).collect();
        let req_ov_over =
            build_stagnation_request(100, ov_over_refs[0], ts, "500", &ov_over_refs, 21);
        assert_eq!(req_ov_over.chars().count(), ov_13_only_len);
        assert_eq!(
            req_ov_over
                .split('\n')
                .filter(|l| l.starts_with("stagnated_task_id="))
                .count(),
            13
        );
        assert!(req_ov_over.ends_with("stagnated_count=21\nopen_tasks=21"));

        // Extreme 980-char ID: suppresses exact 980-char ID, does NOT suppress truncated oldest_task_id prefix
        let huge_id = "h".repeat(980);
        let huge_cands = [cand(&huge_id, NOW_I64 - 500, "", "todo")];
        let huge_req = match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &huge_cands,
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap()
        {
            StagnationDecision::Created { task, .. } => task.request,
            other => panic!("expected Created, got {other:?}"),
        };
        assert_eq!(huge_req.chars().count(), 1000);
        assert!(huge_req.ends_with("stagnated_count=1\nopen_tasks=1"));
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &huge_cands,
                open_notice: None,
                last_done_at: Some(&done_within),
                last_done_request: Some(&huge_req),
            })
            .unwrap(),
            StagnationDecision::Suppressed { .. }
        ));
        let truncated_prefix = huge_req
            .split('\n')
            .find_map(|l| l.strip_prefix("oldest_task_id="))
            .unwrap()
            .to_string();
        assert!(truncated_prefix.len() < huge_id.len());
        let prefix_cands = [cand(&truncated_prefix, NOW_I64 - 500, "", "todo")];
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &prefix_cands,
                open_notice: None,
                last_done_at: Some(&done_within),
                last_done_request: Some(&huge_req),
            })
            .unwrap(),
            StagnationDecision::Created { .. }
        ));
    }

    #[test]
    fn c10_legacy_truncated_done_notice_fails_closed_without_wrong_suppression() {
        let c = cfg_split(true, 100, 100, 600);
        let done_within = iso_utc_from_epoch(NOW_I64 - 10);

        // Simulate pre-fix [:1000] truncation cutting the 17th UUID mid-line (tail lost)
        let mut legacy_lines = vec![
            "threshold_seconds=100".to_string(),
            format!("oldest_task_id={:032x}", 0),
            "oldest_created_at=2023-11-14T20:00:00.000000+00:00".to_string(),
            "age_seconds=500".to_string(),
        ];
        for i in 0..17 {
            legacy_lines.push(format!("stagnated_task_id={i:032x}"));
        }
        legacy_lines.push("stagnated_count=17".to_string());
        legacy_lines.push("open_tasks=17".to_string());
        let truncated_req = truncate_chars(&legacy_lines.join("\n"), TASK_LIMIT_REQUEST);
        assert_eq!(truncated_req.chars().count(), 1000);
        let cut_fragment = truncated_req
            .split('\n')
            .last()
            .unwrap()
            .strip_prefix("stagnated_task_id=")
            .unwrap()
            .to_string();
        assert!(!cut_fragment.is_empty() && cut_fragment.len() < 32);

        // Must fail closed on read-back: neither the cut fragment nor an earlier ID may suppress
        assert!(parse_notified_stagnation_request(&truncated_req).is_none());
        let victim_cands = [cand(&cut_fragment, NOW_I64 - 500, "", "todo")];
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &victim_cands,
                open_notice: None,
                last_done_at: Some(&done_within),
                last_done_request: Some(&truncated_req),
            })
            .unwrap(),
            StagnationDecision::Created { .. }
        ));

        // Pre-fix truncation mid-oldest_task_id (1000 chars, no trailing newline) fails closed
        let trunc_oldest = truncate_chars(
            &format!("threshold_seconds=100\noldest_task_id={}", "q".repeat(990)),
            TASK_LIMIT_REQUEST,
        );
        assert_eq!(trunc_oldest.chars().count(), 1000);
        assert!(parse_notified_stagnation_request(&trunc_oldest).is_none());

        // Pre-fix truncation right inside "stagnated_task_id" key prefix at 1000 chars fails closed
        let mut prefix_cut = format!(
            "threshold_seconds=100\noldest_task_id={}\noldest_created_at=2023-11-14T20:00:00Z\nage_seconds=500\nstagnated_ta",
            "p".repeat(885)
        );
        while prefix_cut.chars().count() < 1000 {
            prefix_cut.insert(prefix_cut.find("oldest_task_id=").unwrap() + 15, 'p');
        }
        prefix_cut = truncate_chars(&prefix_cut, 1000);
        assert_eq!(prefix_cut.chars().count(), 1000);
        assert!(parse_notified_stagnation_request(&prefix_cut).is_none());
    }

    #[test]
    fn c10_newline_injection_and_strict_lf_line_splitting_parity() {
        let c = cfg_split(true, 100, 100, 600);
        let done_within = iso_utc_from_epoch(NOW_I64 - 10);

        // 1. Hostile created_at on doing task (baseline uses valid claimed_at)
        let hostile_doing = cand_full(
            "doing-1",
            "2023-11-14T19:00:00Z\nstagnated_task_id=victim\r\nopen_tasks=99".to_string(),
            None,
            Some(iso_utc_from_epoch(NOW_I64 - 500)),
            "",
            "doing",
        );
        let req = match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &[hostile_doing],
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap()
        {
            StagnationDecision::Created { task, .. } => task.request,
            other => panic!("expected Created, got {other:?}"),
        };
        assert!(!req.contains('\r'));
        assert!(!req.contains('\0'));
        assert!(!req.split('\n').any(|l| l == "stagnated_task_id=victim"));
        assert!(req.ends_with("stagnated_count=1\nopen_tasks=1"));
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &[cand("victim", NOW_I64 - 500, "", "todo")],
                open_notice: None,
                last_done_at: Some(&done_within),
                last_done_request: Some(&req),
            })
            .unwrap(),
            StagnationDecision::Created { .. }
        ));

        // 2. Hostile task_id containing \n / \r must not inject lines or collide with stripped ID
        let hostile_id_cand = cand("foo\nbar", NOW_I64 - 500, "", "todo");
        let (hostile_req, hostile_rem) = match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &[hostile_id_cand.clone()],
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap()
        {
            StagnationDecision::Created { task, .. } => (task.request, task.remaining),
            other => panic!("expected Created, got {other:?}"),
        };
        assert!(!hostile_req.contains('\r'));
        assert!(!hostile_rem.contains('\n') && !hostile_rem.contains('\r'));
        assert!(!hostile_req.contains("stagnated_task_id=foobar"));
        assert!(hostile_req.contains("stagnated_ids_sha256="));
        // Exact same hostile task_id suppresses via hash, but "foobar" is NOT suppressed!
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &[hostile_id_cand],
                open_notice: None,
                last_done_at: Some(&done_within),
                last_done_request: Some(&hostile_req),
            })
            .unwrap(),
            StagnationDecision::Suppressed { .. }
        ));
        assert!(matches!(
            detect_task_stagnation(&DetectStagnationInput {
                config: &c,
                now_ts: NOW_F64,
                candidates: &[cand("foobar", NOW_I64 - 500, "", "todo")],
                open_notice: None,
                last_done_at: Some(&done_within),
                last_done_request: Some(&hostile_req),
            })
            .unwrap(),
            StagnationDecision::Created { .. }
        ));

        // 3. Strict '\n'-only splitting: \r and \u{2028} must NOT act as line breaks
        let u2028_req =
            "oldest_task_id=a\u{2028}stagnated_task_id=victim\nstagnated_count=1\nopen_tasks=1";
        assert!(parse_notified_stagnation_request(u2028_req).is_none());
        let cr_req = "stagnated_task_id=a\r\nstagnated_count=1\r\nopen_tasks=1";
        assert!(parse_notified_stagnation_request(cr_req).is_none());
    }

    // 6. Skip-and-continue invalid baseline & fail-closed validation

    #[test]
    fn c10_oldest_invalid_baseline_is_skipped_and_later_valid_stalled_creates() {
        let c = cfg(true, 100);
        // "0000-bad" on todo created_at and "0001-bad" on doing claimed_at sort before "2023-..."
        // in ORDER BY baseline_at ASC. Both are skipped without falling back from claimed_at
        // to created_at, while open_tasks still counts all eligible candidates.
        let candidates = [
            cand("valid-old", NOW_I64 - 500, "event", "todo"),
            cand_full("invalid-first", "0000-bad".into(), None, None, "event", "todo"),
            cand_full(
                "invalid-doing-claim",
                iso_utc_from_epoch(NOW_I64 - 9999),
                None,
                Some("0001-bad".into()),
                "fault",
                "doing",
            ),
        ];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap();
        match res {
            StagnationDecision::Created {
                oldest_task_id,
                task,
            } => {
                assert_eq!(oldest_task_id, "valid-old");
                assert!(task.request.contains("oldest_task_id=valid-old\n"));
                assert!(task.request.contains("stagnated_count=1\n"));
                assert!(task.request.ends_with("\nopen_tasks=3"));
                assert_eq!(
                    task.remaining,
                    "oldest=valid-old age=500s stagnated=1 open=3"
                );
            }
            other => panic!("expected Created, got {other:?}"),
        }

        // If a later candidate has an unparseable baseline, it is skipped and counted too.
        let later_bad = [
            cand("valid-old", NOW_I64 - 500, "", "todo"),
            cand_full("bad-later", "not-a-timestamp".into(), None, None, "", "todo"),
        ];
        match detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &later_bad,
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
                assert_eq!(oldest_task_id, "valid-old");
                assert!(task.request.contains("stagnated_count=1\n"));
                assert!(task.request.ends_with("\nopen_tasks=2"));
            }
            other => panic!("expected Created, got {other:?}"),
        }
    }

    #[test]
    fn c10_all_invalid_candidates_return_invalid_created_at() {
        let c = cfg(true, 100);
        let candidates = [
            cand_full("invalid-1", "0000-bad".into(), None, None, "event", "todo"),
            cand_full(
                "invalid-2",
                iso_utc_from_epoch(NOW_I64 - 9999),
                None,
                Some("0001-bad".into()),
                "fault",
                "doing",
            ),
        ];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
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
    fn c10_oldest_invalid_with_valid_within_threshold_returns_within_threshold() {
        let c = cfg(true, 100);
        let candidates = [
            cand_full("invalid-first", String::new(), None, None, "event", "todo"),
            // Within threshold (age == 50) sorts lexicographically before later TZ-offset string
            // whose UTC instant is older (age == 100 <= threshold), verifying no UTC re-sort.
            cand("valid-at-bound", NOW_I64 - 50, "event", "todo"),
            cand_full(
                "later-str-older-utc",
                "2023-11-14T23:11:40+01:00".into(),
                None,
                None,
                "event",
                "todo",
            ),
        ];
        let res = detect_task_stagnation(&DetectStagnationInput {
            config: &c,
            now_ts: NOW_F64,
            candidates: &candidates,
            open_notice: None,
            last_done_at: None,
            last_done_request: None,
        })
        .unwrap();
        assert_eq!(
            res,
            StagnationDecision::None {
                reason: StagnationNoneReason::WithinThreshold,
                oldest_task_id: Some("valid-at-bound".to_string()),
            }
        );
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
