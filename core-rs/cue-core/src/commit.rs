//! C4–C8: Pure commit judgement bundle equivalent to `app.py::commit_check_run`.
//!
//! Covers:
//! - C4: Outcome priority (`failed_timeout > aborted > failed_exit > failed_output > normal`)
//! - C5: Event firing with the 20-event per-run cap (`CHECK_EVENT_CAP`)
//! - C6: Duplicate suppression across open `(check_name, kind, dedup_key)` tasks
//! - C7: Fault accumulation, threshold triggering, open-fault gating, and namespace isolation
//! - C8: Task key (`dedup_key`) and task specification rules (UUID generation is delegated to glue)
//!
//! This module contains no I/O, no clock access, no database access, and no UUID generation.

use std::collections::HashSet;
use std::fmt;

use crate::events::{is_python_whitespace, parse_check_jsonl, valid_key, valid_title, CheckEvent};

/// Mirrors `CHECK_EXCERPT_LIMIT` in `app.py`: 4 KiB.
pub const CHECK_EXCERPT_LIMIT: usize = 4096;

/// Mirrors `CHECK_EVENT_CAP` in `app.py`: 20 newly created event tasks per run.
pub const CHECK_EVENT_CAP: usize = 20;

/// Mirrors `CHECK_FAULT_SKILL` in `app.py`.
pub const CHECK_FAULT_SKILL: &str = "check-fault";

/// Mirrors `TASK_LIMITS['title']` in `app.py` (Unicode code points).
pub const TASK_LIMIT_TITLE: usize = 200;

/// Mirrors `TASK_LIMITS['request']` in `app.py` (Unicode code points).
pub const TASK_LIMIT_REQUEST: usize = 1000;

/// Mirrors `TASK_LIMITS['done_when']` in `app.py` (Unicode code points).
pub const TASK_LIMIT_DONE_WHEN: usize = 1000;

/// Check run outcome matching `CheckRunner.Outcome` and `app.py::CHECK_ALL_OUTCOMES`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Outcome {
    OkSilent,
    Fired,
    Suppressed,
    Mixed,
    FailedExit,
    FailedTimeout,
    FailedOutput,
    Aborted,
}

impl Outcome {
    /// Wire / DB representation of the outcome.
    pub fn as_str(&self) -> &'static str {
        match self {
            Outcome::OkSilent => "ok_silent",
            Outcome::Fired => "fired",
            Outcome::Suppressed => "suppressed",
            Outcome::Mixed => "mixed",
            Outcome::FailedExit => "failed_exit",
            Outcome::FailedTimeout => "failed_timeout",
            Outcome::FailedOutput => "failed_output",
            Outcome::Aborted => "aborted",
        }
    }

    /// Whether this outcome is a success outcome (`CheckRunner.Outcome.isSuccess`).
    pub fn is_success(&self) -> bool {
        matches!(
            self,
            Outcome::OkSilent | Outcome::Fired | Outcome::Suppressed | Outcome::Mixed
        )
    }

    /// Whether this outcome is a failure outcome (`CheckRunner.Outcome.isFailure`).
    pub fn is_failure(&self) -> bool {
        matches!(
            self,
            Outcome::FailedExit | Outcome::FailedTimeout | Outcome::FailedOutput
        )
    }
}

/// Kind of `check_tasks` row created by a check run.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CheckTaskKind {
    Event,
    Fault,
}

impl CheckTaskKind {
    pub fn as_str(&self) -> &'static str {
        match self {
            CheckTaskKind::Event => "event",
            CheckTaskKind::Fault => "fault",
        }
    }
}

/// Snapshot of an existing task row from `check_tasks` joined with `tasks.lane`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpenTask {
    pub task_id: Option<String>,
    pub check_name: String,
    pub kind: String,
    pub dedup_key: String,
    pub lane: String,
}

impl OpenTask {
    /// Open task predicate matching `tasks.lane != 'done'` in `app.py`.
    pub fn is_open(&self) -> bool {
        self.lane != "done"
    }
}

/// Outcome of an individual event in `check_run_events`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RunEventOutcome {
    Fired,
    Suppressed,
}

impl RunEventOutcome {
    pub fn as_str(&self) -> &'static str {
        match self {
            RunEventOutcome::Fired => "fired",
            RunEventOutcome::Suppressed => "suppressed",
        }
    }
}

/// Decision for one validated stdout event (`check_run_events`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RunEventDecision {
    pub dedup_key: String,
    pub outcome: RunEventOutcome,
    /// Index into `CommitDecision::tasks_created` when `outcome == Fired`.
    pub created_task_index: Option<usize>,
    /// Dedup key of the suppressing open task when `outcome == Suppressed`.
    pub suppressed_by: Option<String>,
    /// Existing task ID of the suppressing open task when provided in snapshot.
    pub suppressed_by_task_id: Option<String>,
}

/// Pure task creation specification (UUID is assigned by the glue layer).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CreatedTaskSpec {
    pub kind: CheckTaskKind,
    pub dedup_key: String,
    pub title: String,
    pub request: String,
    pub lane: &'static str,
    pub task_kind: &'static str,
    pub done_when: String,
    pub skill: String,
    pub needs_wake: u8,
}

/// State update for the `checks` table row (`None` when `outcome == Aborted`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CheckStateUpdate {
    pub last_started: String,
    pub last_actual_started_at: String,
    pub last_outcome: Outcome,
    pub fault_count: u64,
}

/// Complete pure decision returned by `commit_check_run`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommitDecision {
    pub outcome: Outcome,
    pub events: Vec<RunEventDecision>,
    pub events_deferred: usize,
    pub tasks_created: Vec<CreatedTaskSpec>,
    pub fault_task_created: bool,
    pub stdout_excerpt: String,
    pub stderr_excerpt: String,
    pub clock_anomaly: bool,
    pub check_update: Option<CheckStateUpdate>,
}

/// Pure snapshot input for `commit_check_run`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommitCheckRunInput<'a> {
    pub check_name: &'a str,
    pub skill: &'a str,
    pub fault_threshold: u64,
    pub current_fault_count: u64,
    pub clock_anomaly: bool,
    pub tick_started_iso: &'a str,
    pub actual_started_iso: &'a str,
    pub finished_iso: &'a str,
    pub exit_code: Option<i64>,
    pub raw_stdout: &'a [u8],
    pub raw_stderr: &'a [u8],
    pub timed_out: bool,
    pub aborted: bool,
    pub open_tasks: &'a [OpenTask],
    /// Pre-validated events from C3 (`parse_events` / Python `parse_check_jsonl`).
    /// When `Some`, commit uses these directly without re-parsing `raw_stdout`
    /// or reapplying the raw 64 KiB stdout limit.
    pub parsed_events: Option<&'a [CheckEvent]>,
}

/// Errors returned when commit judgement inputs violate invariants (fail-closed).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CommitError {
    EmptyCheckName,
    InvalidFaultThreshold { value: u64 },
    FaultCountOverflow { current: u64 },
    InvalidParsedEvent { detail: &'static str },
}

impl CommitError {
    pub fn code(&self) -> &'static str {
        match self {
            CommitError::EmptyCheckName => "invalid_check_name",
            CommitError::InvalidFaultThreshold { .. } => "invalid_fault_threshold",
            CommitError::FaultCountOverflow { .. } => "fault_count_overflow",
            CommitError::InvalidParsedEvent { .. } => "invalid_request",
        }
    }
}

impl fmt::Display for CommitError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            CommitError::EmptyCheckName => write!(f, "check_name must not be empty"),
            CommitError::InvalidFaultThreshold { value } => {
                write!(f, "fault_threshold must be >= 1, got {value}")
            }
            CommitError::FaultCountOverflow { current } => {
                write!(f, "fault_count {current} + 1 overflows u64")
            }
            CommitError::InvalidParsedEvent { detail } => {
                write!(f, "invalid parsed_events: {detail}")
            }
        }
    }
}

impl std::error::Error for CommitError {}

/// Pure `processEvents` result matching `CheckRunner.BatchResult`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EventBatchDecision {
    pub events: Vec<RunEventDecision>,
    pub tasks_created: Vec<CreatedTaskSpec>,
    pub fired_count: usize,
    pub suppressed_count: usize,
    pub deferred_count: usize,
}

/// Outcome priority classification matching `CheckRunner.classifyOutcome` and `app.py`.
///
/// Priority: `failed_timeout` > `aborted` > `failed_exit` (`exit_code != Some(0)`) >
/// `failed_output` > normal (`mixed` / `fired` / `suppressed` / `ok_silent`).
pub fn classify_outcome(
    timed_out: bool,
    aborted: bool,
    exit_code: Option<i64>,
    bad_output: bool,
    fired_count: usize,
    suppressed_count: usize,
) -> Outcome {
    if timed_out {
        Outcome::FailedTimeout
    } else if aborted {
        Outcome::Aborted
    } else if exit_code != Some(0) {
        Outcome::FailedExit
    } else if bad_output {
        Outcome::FailedOutput
    } else if fired_count > 0 && suppressed_count > 0 {
        Outcome::Mixed
    } else if fired_count > 0 {
        Outcome::Fired
    } else if suppressed_count > 0 {
        Outcome::Suppressed
    } else {
        Outcome::OkSilent
    }
}

/// Excerpt up to 4 KiB of valid UTF-8, mirroring `app.py::_excerpt_4k`.
pub fn excerpt_4k(raw: &[u8]) -> String {
    if raw.is_empty() {
        return String::new();
    }
    let prefix = &raw[..raw.len().min(CHECK_EXCERPT_LIMIT)];
    let mut text = String::from_utf8_lossy(prefix).into_owned();
    while text.len() > CHECK_EXCERPT_LIMIT {
        text.pop();
    }
    text
}

/// Find the first open task matching `(check_name, kind, dedup_key)`.
///
/// Assumes `open_tasks` preserves `created_at ASC, task_id ASC` order when `task_id`
/// matters (`suppressed_by_task_id`).
pub fn find_open_task<'a>(
    open_tasks: &'a [OpenTask],
    check_name: &str,
    kind: &str,
    dedup_key: &str,
) -> Option<&'a OpenTask> {
    open_tasks.iter().find(|t| {
        t.is_open() && t.check_name == check_name && t.kind == kind && t.dedup_key == dedup_key
    })
}

/// Check whether an open fault task (`kind='fault'`, `dedup_key=''`) exists for `check_name`.
pub fn has_open_fault(open_tasks: &[OpenTask], check_name: &str) -> bool {
    find_open_task(open_tasks, check_name, CheckTaskKind::Fault.as_str(), "").is_some()
}

/// Process validated events under duplicate suppression and `event_cap` (`processEvents`).
///
/// Suppressed events do not consume `event_cap`, and suppressed events appearing
/// after `event_cap` is reached are still recorded in `events`.
/// Assumes `dedup_key` uniqueness within `parsed_events`, as duplicate keys in a
/// single stdout are already rejected by `parse_check_jsonl` (C3).
pub fn process_events(
    check_name: &str,
    skill: &str,
    event_cap: usize,
    open_tasks: &[OpenTask],
    parsed_events: &[CheckEvent],
) -> EventBatchDecision {
    let mut events = Vec::new();
    let mut tasks_created = Vec::new();
    let mut fired_count = 0usize;
    let mut suppressed_count = 0usize;
    let mut deferred_count = 0usize;

    for ev in parsed_events {
        if let Some(existing) = find_open_task(
            open_tasks,
            check_name,
            CheckTaskKind::Event.as_str(),
            &ev.dedup_key,
        ) {
            suppressed_count += 1;
            events.push(RunEventDecision {
                dedup_key: ev.dedup_key.clone(),
                outcome: RunEventOutcome::Suppressed,
                created_task_index: None,
                suppressed_by: Some(existing.dedup_key.clone()),
                suppressed_by_task_id: existing.task_id.clone(),
            });
        } else if fired_count < event_cap {
            let task_index = tasks_created.len();
            tasks_created.push(build_event_task_spec(skill, ev));
            fired_count += 1;
            events.push(RunEventDecision {
                dedup_key: ev.dedup_key.clone(),
                outcome: RunEventOutcome::Fired,
                created_task_index: Some(task_index),
                suppressed_by: None,
                suppressed_by_task_id: None,
            });
        } else {
            deferred_count += 1;
        }
    }

    EventBatchDecision {
        events,
        tasks_created,
        fired_count,
        suppressed_count,
        deferred_count,
    }
}

/// Decide the full C4–C8 commit outcome and side-effect specifications for one check run.
pub fn commit_check_run(input: &CommitCheckRunInput<'_>) -> Result<CommitDecision, CommitError> {
    if strip_python_whitespace(input.check_name).is_empty() {
        return Err(CommitError::EmptyCheckName);
    }
    if input.fault_threshold < 1 {
        return Err(CommitError::InvalidFaultThreshold {
            value: input.fault_threshold,
        });
    }
    if input.parsed_events.is_some()
        && (input.timed_out || input.aborted || input.exit_code != Some(0))
    {
        return Err(CommitError::InvalidParsedEvent {
            detail: "parsed_events is only valid when exit_code == 0 without timeout or abort",
        });
    }

    let stdout_excerpt = excerpt_4k(input.raw_stdout);
    let stderr_excerpt = excerpt_4k(input.raw_stderr);

    // Pre-classification before touching events/faults:
    // failed_timeout > aborted > failed_exit > failed_output > normal.
    if input.aborted && !input.timed_out {
        return Ok(CommitDecision {
            outcome: Outcome::Aborted,
            events: Vec::new(),
            events_deferred: 0,
            tasks_created: Vec::new(),
            fault_task_created: false,
            stdout_excerpt,
            stderr_excerpt,
            clock_anomaly: input.clock_anomaly,
            check_update: None,
        });
    }

    let (pre_failure, parsed_events): (Option<Outcome>, Option<std::borrow::Cow<'_, [CheckEvent]>>) =
        if input.timed_out {
            (Some(Outcome::FailedTimeout), None)
        } else if input.exit_code != Some(0) {
            (Some(Outcome::FailedExit), None)
        } else if let Some(pre) = input.parsed_events {
            let mut seen = HashSet::with_capacity(pre.len());
            for ev in pre {
                if !valid_title(&ev.title) {
                    return Err(CommitError::InvalidParsedEvent {
                        detail: "event title must be 1..=200 code points without NUL",
                    });
                }
                if !ev.dedup_key.is_empty() && !valid_key(&ev.dedup_key) {
                    return Err(CommitError::InvalidParsedEvent {
                        detail: "event dedup_key is invalid",
                    });
                }
                if !seen.insert(ev.dedup_key.as_str()) {
                    return Err(CommitError::InvalidParsedEvent {
                        detail: "duplicate event dedup_key",
                    });
                }
            }
            (None, Some(std::borrow::Cow::Borrowed(pre)))
        } else {
            match parse_check_jsonl(input.raw_stdout) {
                Ok(events) => (None, Some(std::borrow::Cow::Owned(events))),
                Err(_) => (Some(Outcome::FailedOutput), None),
            }
        };

    if let Some(parsed) = parsed_events {
        let batch = process_events(
            input.check_name,
            input.skill,
            CHECK_EVENT_CAP,
            input.open_tasks,
            parsed.as_ref(),
        );
        let outcome = classify_outcome(
            false,
            false,
            input.exit_code,
            false,
            batch.fired_count,
            batch.suppressed_count,
        );
        return Ok(CommitDecision {
            outcome,
            events: batch.events,
            events_deferred: batch.deferred_count,
            tasks_created: batch.tasks_created,
            fault_task_created: false,
            stdout_excerpt,
            stderr_excerpt,
            clock_anomaly: input.clock_anomaly,
            check_update: Some(CheckStateUpdate {
                last_started: input.tick_started_iso.to_string(),
                last_actual_started_at: input.actual_started_iso.to_string(),
                last_outcome: outcome,
                fault_count: 0,
            }),
        });
    }

    let outcome = pre_failure.expect("either parsed_events or pre_failure is Some");
    let mut tasks_created = Vec::new();
    let mut fault_task_created = false;
    let new_fault_count = if has_open_fault(input.open_tasks, input.check_name) {
        0
    } else {
        let next_fc = input
            .current_fault_count
            .checked_add(1)
            .ok_or(CommitError::FaultCountOverflow {
                current: input.current_fault_count,
            })?;
        if next_fc >= input.fault_threshold {
            tasks_created.push(build_fault_task_spec(
                input.check_name,
                outcome,
                input.exit_code,
                &stderr_excerpt,
            ));
            fault_task_created = true;
            0
        } else {
            next_fc
        }
    };

    Ok(CommitDecision {
        outcome,
        events: Vec::new(),
        events_deferred: 0,
        tasks_created,
        fault_task_created,
        stdout_excerpt,
        stderr_excerpt,
        clock_anomaly: input.clock_anomaly,
        check_update: Some(CheckStateUpdate {
            last_started: input.tick_started_iso.to_string(),
            last_actual_started_at: input.actual_started_iso.to_string(),
            last_outcome: outcome,
            fault_count: new_fault_count,
        }),
    })
}

pub(crate) fn truncate_chars(text: &str, max_chars: usize) -> String {
    match text.char_indices().nth(max_chars) {
        Some((idx, _)) => text[..idx].to_string(),
        None => text.to_string(),
    }
}

fn strip_python_whitespace(text: &str) -> &str {
    text.trim_matches(is_python_whitespace)
}

fn build_event_task_spec(skill: &str, event: &CheckEvent) -> CreatedTaskSpec {
    let body_no_nul = event.body.replace('\0', "");
    let request = truncate_chars(&body_no_nul, TASK_LIMIT_REQUEST);
    let raw_done_when = format!("skill:{skill} の手順で対応し完了する");
    let done_when = truncate_chars(&raw_done_when, TASK_LIMIT_DONE_WHEN);

    CreatedTaskSpec {
        kind: CheckTaskKind::Event,
        dedup_key: event.dedup_key.clone(),
        title: event.title.clone(),
        request,
        lane: "todo",
        task_kind: "monitor",
        done_when,
        skill: skill.to_string(),
        needs_wake: 1,
    }
}

fn build_fault_task_spec(
    check_name: &str,
    outcome: Outcome,
    exit_code: Option<i64>,
    stderr_excerpt: &str,
) -> CreatedTaskSpec {
    let raw_title = format!("[check-fault] {check_name} ({})", outcome.as_str());
    let title = truncate_chars(&raw_title, TASK_LIMIT_TITLE);

    let exit_code_str = match exit_code {
        Some(code) => code.to_string(),
        None => "None".to_string(),
    };
    let raw_body = format!(
        "check={check_name} outcome={} exit_code={exit_code_str}\n{stderr_excerpt}",
        outcome.as_str()
    );
    let request = truncate_chars(strip_python_whitespace(&raw_body), TASK_LIMIT_REQUEST);

    let raw_done_when =
        format!("skill:{CHECK_FAULT_SKILL} の手順で {check_name} の故障を解消する");
    let done_when = truncate_chars(&raw_done_when, TASK_LIMIT_DONE_WHEN);

    CreatedTaskSpec {
        kind: CheckTaskKind::Fault,
        dedup_key: String::new(),
        title,
        request,
        lane: "todo",
        task_kind: "monitor",
        done_when,
        skill: CHECK_FAULT_SKILL.to_string(),
        needs_wake: 1,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base_input<'a>(open_tasks: &'a [OpenTask]) -> CommitCheckRunInput<'a> {
        CommitCheckRunInput {
            check_name: "c1",
            skill: "ev-skill",
            fault_threshold: 3,
            current_fault_count: 0,
            clock_anomaly: false,
            tick_started_iso: "2023-11-14T22:13:20.000000+00:00",
            actual_started_iso: "2023-11-14T22:13:21.000000+00:00",
            finished_iso: "2023-11-14T22:13:22.000000+00:00",
            exit_code: Some(0),
            raw_stdout: b"",
            raw_stderr: b"",
            timed_out: false,
            aborted: false,
            open_tasks,
            parsed_events: None,
        }
    }

    fn open_event(task_id: &str, check_name: &str, key: &str, lane: &str) -> OpenTask {
        OpenTask {
            task_id: Some(task_id.to_string()),
            check_name: check_name.to_string(),
            kind: "event".to_string(),
            dedup_key: key.to_string(),
            lane: lane.to_string(),
        }
    }

    fn open_fault(task_id: &str, check_name: &str, key: &str, lane: &str) -> OpenTask {
        OpenTask {
            task_id: Some(task_id.to_string()),
            check_name: check_name.to_string(),
            kind: "fault".to_string(),
            dedup_key: key.to_string(),
            lane: lane.to_string(),
        }
    }

    // --- C4: Outcome priority (mutation-killing) ---

    #[test]
    fn c4_outcome_priority_is_timeout_over_aborted_over_exit_over_output() {
        assert_eq!(classify_outcome(true, true, Some(1), true, 1, 1), Outcome::FailedTimeout);
        assert_eq!(classify_outcome(false, true, Some(1), true, 1, 1), Outcome::Aborted);
        assert_eq!(classify_outcome(false, false, Some(1), true, 1, 1), Outcome::FailedExit);
        assert_eq!(classify_outcome(false, false, None, true, 1, 1), Outcome::FailedExit);
        assert_eq!(classify_outcome(false, false, Some(0), true, 1, 1), Outcome::FailedOutput);
        assert_eq!(classify_outcome(false, false, Some(0), false, 1, 1), Outcome::Mixed);
        assert_eq!(classify_outcome(false, false, Some(0), false, 1, 0), Outcome::Fired);
        assert_eq!(classify_outcome(false, false, Some(0), false, 0, 1), Outcome::Suppressed);
        assert_eq!(classify_outcome(false, false, Some(0), false, 0, 0), Outcome::OkSilent);
    }

    #[test]
    fn c4_commit_priority_timeout_beats_aborted_even_with_bad_stdout_and_nonzero_exit() {
        let mut input = base_input(&[]);
        input.timed_out = true;
        input.aborted = true;
        input.exit_code = Some(1);
        input.raw_stdout = b"not json";
        input.current_fault_count = 2;

        let d = commit_check_run(&input).unwrap();
        assert_eq!(d.outcome, Outcome::FailedTimeout);
        assert!(d.fault_task_created);
        assert_eq!(d.check_update.unwrap().fault_count, 0);
    }

    #[test]
    fn c4_commit_aborted_preserves_check_state_and_ignores_nonzero_exit_and_bad_stdout() {
        let mut input = base_input(&[]);
        input.aborted = true;
        input.exit_code = Some(9);
        input.raw_stdout = b"not json";
        input.current_fault_count = 2;
        input.fault_threshold = 3;

        let d = commit_check_run(&input).unwrap();
        assert_eq!(d.outcome, Outcome::Aborted);
        assert!(d.events.is_empty());
        assert_eq!(d.events_deferred, 0);
        assert!(d.tasks_created.is_empty());
        assert!(!d.fault_task_created);
        assert!(d.check_update.is_none());
    }

    #[test]
    fn c4_commit_exit_none_without_aborted_is_failed_exit_and_formats_none_in_fault_body() {
        let mut input = base_input(&[]);
        input.exit_code = None;
        input.raw_stderr = b"spawn failed\n";
        input.fault_threshold = 1;

        let d = commit_check_run(&input).unwrap();
        assert_eq!(d.outcome, Outcome::FailedExit);
        assert!(d.fault_task_created);
        assert_eq!(d.tasks_created.len(), 1);
        assert_eq!(
            d.tasks_created[0].request,
            "check=c1 outcome=failed_exit exit_code=None\nspawn failed"
        );
    }

    #[test]
    fn c4_commit_bad_stdout_with_exit_zero_is_failed_output_and_increments_fault() {
        let mut input = base_input(&[]);
        input.raw_stdout = b"not json\n";
        input.current_fault_count = 0;
        input.fault_threshold = 3;

        let d = commit_check_run(&input).unwrap();
        assert_eq!(d.outcome, Outcome::FailedOutput);
        assert!(d.events.is_empty());
        assert!(d.tasks_created.is_empty());
        assert!(!d.fault_task_created);
        assert_eq!(d.check_update.unwrap().fault_count, 1);

        // Over-limit stdout (>64 KiB) with exit_code=0 is also failed_output with 4 KiB excerpt.
        let oversized = vec![b'x'; 65 * 1024];
        input.raw_stdout = &oversized;
        let d_over = commit_check_run(&input).unwrap();
        assert_eq!(d_over.outcome, Outcome::FailedOutput);
        assert_eq!(d_over.stdout_excerpt.len(), CHECK_EXCERPT_LIMIT);
    }

    // --- C5 & C6: Event firing, 20-cap, duplicate suppression ---

    #[test]
    fn c5_empty_stdout_first_run_is_ok_silent() {
        let input = base_input(&[]);
        let d = commit_check_run(&input).unwrap();
        assert_eq!(d.outcome, Outcome::OkSilent);
        assert!(d.events.is_empty());
        assert_eq!(d.events_deferred, 0);
        assert!(d.tasks_created.is_empty());
        assert!(!d.fault_task_created);
        let upd = d.check_update.unwrap();
        assert_eq!(upd.last_outcome, Outcome::OkSilent);
        assert_eq!(upd.fault_count, 0);
    }

    #[test]
    fn c5_c6_20_cap_and_suppressed_does_not_consume_cap_even_after_cap() {
        // Seed an open task for "k20" and "s00", plus closed task for "done_k"
        let tasks = vec![
            open_event("tid_s00", "c1", "s00", "todo"),
            open_event("tid_k20", "c1", "k20", "doing"),
            open_event("tid_done", "c1", "done_k", "done"),
            open_event("tid_other", "other_check", "n00", "todo"),
        ];
        let mut stdout = String::new();
        stdout.push_str(r#"{"key":"s00","title":"sup0","body":"b"}"#);
        stdout.push('\n');
        for i in 0..20 {
            stdout.push_str(&format!(
                "{{\"key\":\"n{i:02}\",\"title\":\"ev {i}\",\"body\":\"body {i}\"}}\n"
            ));
        }
        stdout.push_str(r#"{"key":"k20","title":"sup after cap","body":"b"}"#);
        stdout.push('\n');
        stdout.push_str(r#"{"key":"done_k","title":"deferred","body":"b"}"#);
        stdout.push('\n');

        let mut input = base_input(&tasks);
        input.raw_stdout = stdout.as_bytes();
        input.current_fault_count = 2; // success resets fault_count to 0

        let d = commit_check_run(&input).unwrap();
        assert_eq!(d.outcome, Outcome::Mixed);
        assert_eq!(d.tasks_created.len(), 20);
        assert_eq!(d.events_deferred, 1);
        assert_eq!(d.events.len(), 22);
        assert_eq!(d.check_update.unwrap().fault_count, 0);

        assert_eq!(d.events[0].dedup_key, "s00");
        assert_eq!(d.events[0].outcome, RunEventOutcome::Suppressed);
        assert_eq!(d.events[0].suppressed_by.as_deref(), Some("s00"));
        assert_eq!(d.events[0].suppressed_by_task_id.as_deref(), Some("tid_s00"));

        assert_eq!(d.events[21].dedup_key, "k20");
        assert_eq!(d.events[21].outcome, RunEventOutcome::Suppressed);
        assert_eq!(d.events[21].suppressed_by_task_id.as_deref(), Some("tid_k20"));
    }

    #[test]
    fn c5_c6_exactly_20_new_events_has_zero_deferred() {
        let mut stdout = String::new();
        for i in 0..20 {
            stdout.push_str(&format!("{{\"key\":\"k{i:02}\",\"title\":\"t\",\"body\":\"b\"}}\n"));
        }
        let mut input = base_input(&[]);
        input.raw_stdout = stdout.as_bytes();

        let d = commit_check_run(&input).unwrap();
        assert_eq!(d.outcome, Outcome::Fired);
        assert_eq!(d.tasks_created.len(), 20);
        assert_eq!(d.events_deferred, 0);
    }

    #[test]
    fn c6_all_suppressed_outcome_is_suppressed_and_done_task_re_fires() {
        let tasks = vec![
            open_event("t1", "c1", "k1", "human_decision"),
            open_event("t2", "c1", "k2", "done"),
        ];
        let mut input = base_input(&tasks);
        input.raw_stdout = b"{\"key\":\"k1\",\"title\":\"t\",\"body\":\"b\"}\n";
        let d_sup = commit_check_run(&input).unwrap();
        assert_eq!(d_sup.outcome, Outcome::Suppressed);
        assert!(d_sup.tasks_created.is_empty());

        input.raw_stdout = b"{\"key\":\"k2\",\"title\":\"t\",\"body\":\"b\"}\n";
        let d_done = commit_check_run(&input).unwrap();
        assert_eq!(d_done.outcome, Outcome::Fired);
        assert_eq!(d_done.tasks_created.len(), 1);
    }

    // --- C7: Fault threshold boundaries & namespace isolation ---

    #[test]
    fn c7_fault_threshold_exact_boundaries_and_lowered_threshold() {
        // threshold = 1 -> first failure fires fault and resets to 0
        let mut input = base_input(&[]);
        input.fault_threshold = 1;
        input.current_fault_count = 0;
        input.exit_code = Some(1);
        let d1 = commit_check_run(&input).unwrap();
        assert!(d1.fault_task_created);
        assert_eq!(d1.check_update.unwrap().fault_count, 0);

        // threshold = 3: 0 -> 1 -> 2 -> (fire & 0)
        input.fault_threshold = 3;
        input.current_fault_count = 1;
        let d2 = commit_check_run(&input).unwrap();
        assert!(!d2.fault_task_created);
        assert_eq!(d2.check_update.unwrap().fault_count, 2);

        input.current_fault_count = 2;
        let d3 = commit_check_run(&input).unwrap();
        assert!(d3.fault_task_created);
        assert_eq!(d3.check_update.unwrap().fault_count, 0);

        // Lowered threshold after prior failures: fault_count=5, threshold=2 -> fires & resets to 0
        input.fault_threshold = 2;
        input.current_fault_count = 5;
        let d4 = commit_check_run(&input).unwrap();
        assert!(d4.fault_task_created);
        assert_eq!(d4.check_update.unwrap().fault_count, 0);
    }

    #[test]
    fn c7_open_fault_blocks_counter_and_duplicate_while_event_empty_key_does_not() {
        // Open event with dedup_key="" must NOT block fault creation.
        let only_event = vec![open_event("ev1", "c1", "", "todo")];
        let mut input = base_input(&only_event);
        input.fault_threshold = 1;
        input.exit_code = Some(1);
        let d_fault = commit_check_run(&input).unwrap();
        assert!(d_fault.fault_task_created);

        // Open fault with dedup_key="" MUST block fault counter and duplicate creation.
        let with_open_fault = vec![open_fault("fl1", "c1", "", "todo")];
        let mut input2 = base_input(&with_open_fault);
        input2.fault_threshold = 1;
        input2.current_fault_count = 2;
        input2.exit_code = Some(1);
        let d_blocked = commit_check_run(&input2).unwrap();
        assert!(!d_blocked.fault_task_created);
        assert!(d_blocked.tasks_created.is_empty());
        assert_eq!(d_blocked.check_update.unwrap().fault_count, 0);

        // Open fault with dedup_key="" must NOT suppress event with dedup_key="".
        let mut input3 = base_input(&with_open_fault);
        input3.raw_stdout = b"{\"title\":\"ok\",\"body\":\"b\"}\n";
        let d_ev = commit_check_run(&input3).unwrap();
        assert_eq!(d_ev.outcome, Outcome::Fired);
        assert_eq!(d_ev.tasks_created.len(), 1);
        assert_eq!(d_ev.tasks_created[0].kind, CheckTaskKind::Event);
        assert_eq!(d_ev.tasks_created[0].dedup_key, "");

        // Done fault or non-empty dedup_key fault does NOT block fault creation.
        let done_and_nonempty_fault = vec![
            open_fault("fl_done", "c1", "", "done"),
            open_fault("fl_other_key", "c1", "k", "todo"),
            OpenTask {
                task_id: Some("stag1".to_string()),
                check_name: "c1".to_string(),
                kind: "stagnation".to_string(),
                dedup_key: String::new(),
                lane: "todo".to_string(),
            },
        ];
        let mut input4 = base_input(&done_and_nonempty_fault);
        input4.fault_threshold = 1;
        input4.exit_code = Some(1);
        assert!(commit_check_run(&input4).unwrap().fault_task_created);
    }

    // --- C8 & Task spec formatting / truncation ---

    #[test]
    fn c8_event_task_spec_strips_nul_and_truncates_by_code_points() {
        let body = format!("a\0{}", "あ".repeat(1005));
        let line = serde_json::json!({"title": "t", "body": body}).to_string();
        let long_skill = "s".repeat(1005);
        let mut input = base_input(&[]);
        input.skill = &long_skill;
        input.raw_stdout = line.as_bytes();

        let d = commit_check_run(&input).unwrap();
        let task = &d.tasks_created[0];
        assert_eq!(task.kind, CheckTaskKind::Event);
        assert_eq!(task.dedup_key, "");
        assert_eq!(task.lane, "todo");
        assert_eq!(task.task_kind, "monitor");
        assert_eq!(task.needs_wake, 1);
        assert!(!task.request.contains('\0'));
        assert_eq!(task.request.chars().count(), TASK_LIMIT_REQUEST);
        assert_eq!(task.done_when.chars().count(), TASK_LIMIT_DONE_WHEN);
    }

    #[test]
    fn c8_fault_task_spec_strips_trailing_whitespace_and_truncates_title_and_body() {
        let long_name = "名".repeat(210);
        let mut input = base_input(&[]);
        input.check_name = &long_name;
        input.fault_threshold = 1;
        input.exit_code = Some(2);
        input.raw_stderr = b"err line   \n\x1f ";

        let d = commit_check_run(&input).unwrap();
        let task = &d.tasks_created[0];
        assert_eq!(task.kind, CheckTaskKind::Fault);
        assert_eq!(task.dedup_key, "");
        assert_eq!(task.skill, "check-fault");
        assert_eq!(task.lane, "todo");
        assert_eq!(task.task_kind, "monitor");
        assert_eq!(task.needs_wake, 1);
        assert_eq!(task.title.chars().count(), TASK_LIMIT_TITLE);
        assert!(task.request.ends_with("err line"));
        assert!(task.request.contains("outcome=failed_exit exit_code=2"));

        // Empty stderr strips the trailing newline cleanly
        input.check_name = "c1";
        input.raw_stderr = b"";
        let d2 = commit_check_run(&input).unwrap();
        assert_eq!(d2.tasks_created[0].request, "check=c1 outcome=failed_exit exit_code=2");
    }

    #[test]
    fn excerpt_4k_handles_utf8_boundary_and_replacement_overflow() {
        assert_eq!(excerpt_4k(b""), "");
        let mut raw_one_stays = vec![b'a'; 4093];
        raw_one_stays.extend_from_slice(&[0xff, 0xfe]);
        let ex = excerpt_4k(&raw_one_stays);
        assert!(ex.len() <= CHECK_EXCERPT_LIMIT);
        assert_eq!(ex, format!("{}\u{fffd}", "a".repeat(4093)));

        let mut raw_both_popped = vec![b'a'; 4094];
        raw_both_popped.extend_from_slice(&[0xff, 0xfe]);
        let ex_pop = excerpt_4k(&raw_both_popped);
        assert_eq!(ex_pop, "a".repeat(4094));

        // Incomplete multi-byte sequence split at 4096 produces one U+FFFD and trims if > 4096
        let mut split_utf8 = vec![b'a'; 4095];
        split_utf8.extend_from_slice("あ".as_bytes());
        let ex2 = excerpt_4k(&split_utf8);
        assert!(ex2.len() <= CHECK_EXCERPT_LIMIT);
        assert_eq!(ex2, "a".repeat(4095));
    }

    // --- Fail-closed error cases ---

    #[test]
    fn c5_c8_event_request_truncation_boundary_fixed_literal() {
        let exact_1000 = "あ".repeat(1000);
        let line_1000 = serde_json::json!({"title": "t", "body": exact_1000}).to_string();
        let mut input = base_input(&[]);
        input.raw_stdout = line_1000.as_bytes();
        let d_1000 = commit_check_run(&input).unwrap();
        assert_eq!(d_1000.tasks_created[0].request, exact_1000);
        assert_eq!(d_1000.tasks_created[0].request.chars().count(), 1000);

        let over_1001 = format!("{exact_1000}Z");
        assert_eq!(over_1001.chars().count(), 1001);
        let line_1001 = serde_json::json!({"title": "t", "body": over_1001}).to_string();
        input.raw_stdout = line_1001.as_bytes();
        let d_1001 = commit_check_run(&input).unwrap();
        assert_eq!(d_1001.tasks_created[0].request, exact_1000);
        assert_eq!(d_1001.tasks_created[0].request.chars().count(), 1000);
    }

    #[test]
    fn c8_fault_title_and_request_truncation_boundary_fixed_literal() {
        // "[check-fault] " (14) + " (failed_exit)" (14) = 28 chars outside check_name.
        let name_200 = "あ".repeat(172);
        let expected_title_200 = format!("[check-fault] {name_200} (failed_exit)");
        assert_eq!(expected_title_200.chars().count(), 200);

        let mut input = base_input(&[]);
        input.check_name = &name_200;
        input.fault_threshold = 1;
        input.exit_code = Some(1);
        let d_title_200 = commit_check_run(&input).unwrap();
        assert_eq!(d_title_200.tasks_created[0].title, expected_title_200);
        assert_eq!(d_title_200.tasks_created[0].title.chars().count(), 200);

        let name_201 = "あ".repeat(173);
        let expected_title_201 = format!("[check-fault] {name_201} (failed_exit");
        assert_eq!(expected_title_201.chars().count(), 200);
        input.check_name = &name_201;
        let d_title_201 = commit_check_run(&input).unwrap();
        assert_eq!(d_title_201.tasks_created[0].title, expected_title_201);
        assert_eq!(d_title_201.tasks_created[0].title.chars().count(), 200);

        // "check=c1 outcome=failed_exit exit_code=1\n" is 41 chars.
        let prefix = "check=c1 outcome=failed_exit exit_code=1\n";
        assert_eq!(prefix.chars().count(), 41);
        let stderr_959 = "あ".repeat(959);
        let expected_req_1000 = format!("{prefix}{stderr_959}");
        assert_eq!(expected_req_1000.chars().count(), 1000);

        input.check_name = "c1";
        input.raw_stderr = stderr_959.as_bytes();
        let d_req_1000 = commit_check_run(&input).unwrap();
        assert_eq!(d_req_1000.tasks_created[0].request, expected_req_1000);
        assert_eq!(d_req_1000.tasks_created[0].request.chars().count(), 1000);

        let stderr_960 = format!("{stderr_959}Z");
        input.raw_stderr = stderr_960.as_bytes();
        let d_req_1001 = commit_check_run(&input).unwrap();
        assert_eq!(d_req_1001.tasks_created[0].request, expected_req_1000);
        assert_eq!(d_req_1001.tasks_created[0].request.chars().count(), 1000);
    }

    #[test]
    fn commit_check_run_rejects_invalid_inputs_fail_closed() {
        let mut input = base_input(&[]);
        input.check_name = "   ";
        assert_eq!(commit_check_run(&input).unwrap_err(), CommitError::EmptyCheckName);

        input.check_name = "\u{001c}\u{001d}\u{001e}\u{001f}";
        assert_eq!(commit_check_run(&input).unwrap_err(), CommitError::EmptyCheckName);

        let mut input = base_input(&[]);
        input.fault_threshold = 0;
        assert_eq!(
            commit_check_run(&input).unwrap_err(),
            CommitError::InvalidFaultThreshold { value: 0 }
        );

        let mut input = base_input(&[]);
        input.exit_code = Some(1);
        input.current_fault_count = u64::MAX;
        assert_eq!(
            commit_check_run(&input).unwrap_err(),
            CommitError::FaultCountOverflow { current: u64::MAX }
        );
    }

    #[test]
    fn commit_check_run_uses_pre_parsed_events_without_reparsing_or_raw_limit() {
        let big_body = "x".repeat(70_000);
        let events = vec![CheckEvent {
            dedup_key: "k-pre".to_string(),
            title: "t".to_string(),
            body: big_body.clone(),
        }];
        let mut input = base_input(&[]);
        input.raw_stdout = b"{not-reparsed";
        input.parsed_events = Some(&events);

        let d = commit_check_run(&input).unwrap();
        assert_eq!(d.outcome, Outcome::Fired);
        assert_eq!(d.tasks_created.len(), 1);
        assert_eq!(d.tasks_created[0].dedup_key, "k-pre");
        assert_eq!(d.tasks_created[0].request.chars().count(), 1000);

        let dup_events = vec![
            CheckEvent {
                dedup_key: "dup".to_string(),
                title: "t1".to_string(),
                body: "b1".to_string(),
            },
            CheckEvent {
                dedup_key: "dup".to_string(),
                title: "t2".to_string(),
                body: "b2".to_string(),
            },
        ];
        input.parsed_events = Some(&dup_events);
        assert_eq!(
            commit_check_run(&input).unwrap_err(),
            CommitError::InvalidParsedEvent {
                detail: "duplicate event dedup_key"
            }
        );

        input.parsed_events = Some(&events);
        input.exit_code = Some(1);
        assert_eq!(
            commit_check_run(&input).unwrap_err(),
            CommitError::InvalidParsedEvent {
                detail: "parsed_events is only valid when exit_code == 0 without timeout or abort"
            }
        );
    }
}
