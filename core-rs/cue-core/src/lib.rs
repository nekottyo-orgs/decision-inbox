//! Pure judgement core for decision-inbox check tick semantics.
//!
//! This crate contains no I/O, no clock access, no database access, no
//! subprocess execution and no UUID generation. Every input is passed in by
//! the caller. See `core-rs/README.md` for the boundary contract.

pub mod commit;
pub mod config;
pub mod due;
pub mod events;
pub mod mirror;
pub mod stagnation;
pub mod timestamp;

pub use commit::{
    classify_outcome, commit_check_run, excerpt_4k, find_open_task, has_open_fault, process_events,
    CheckStateUpdate, CheckTaskKind, CommitCheckRunInput, CommitDecision, CommitError,
    CreatedTaskSpec, EventBatchDecision, OpenTask, Outcome, RunEventDecision, RunEventOutcome,
    CHECK_EVENT_CAP, CHECK_EXCERPT_LIMIT, CHECK_FAULT_SKILL, TASK_LIMIT_DONE_WHEN,
    TASK_LIMIT_REQUEST, TASK_LIMIT_TITLE,
};
pub use config::{
    is_clean_absolute_path, is_strictly_inside_checkout, parse_task_stagnation_config,
    validate_checks_config, CommandResolutionContext, ConfigError, ConfigValue,
    ResolvedCommandTarget, TaskStagnationConfig, ValidatedCheck, ValidatedChecksConfig,
    CHECK_ALLOWED_KEYS, CHECK_DEFAULT_FAULT_THRESHOLD, CHECK_MAX_FAULT_THRESHOLD,
    CHECK_MAX_TIMEOUT_SEC, CHECK_STAGNATION_ALLOWED_KEYS, CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC,
    CHECK_STAGNATION_MAX_THRESHOLD_SEC, TOP_LEVEL_ALLOWED_KEYS,
};
pub use due::{
    check_due_info, check_grace_seconds, select_due_checks, CheckRow, DueCheck, DueError,
    DueInfo, CHECK_FAILURE_OUTCOMES, CHECK_SUCCESS_OUTCOMES,
};
pub use events::{
    parse_check_jsonl, CheckEvent, ParseError, CHECK_KEY_MAX_CHARS, CHECK_STDOUT_LIMIT,
    CHECK_TITLE_MAX_CHARS,
};
pub use mirror::{
    plan_checks_mirror_sync, ExistingCheckRow, MirrorCheckValues, MirrorError, MirrorOp,
};
pub use stagnation::{
    build_stagnation_remaining, build_stagnation_request, decide, detect_task_stagnation,
    is_exceeded, select_oldest_candidate, within_renotify, DetectStagnationInput,
    OpenStagnationNotice, StagnationCandidate, StagnationCoreAction, StagnationDecision,
    StagnationError, StagnationNoneReason, StagnationSuppressReason, StagnationTaskSpec,
    CHECK_STAGNATION_CHECK_NAME, CHECK_STAGNATION_DONE_WHEN, CHECK_STAGNATION_KIND,
    CHECK_STAGNATION_TITLE, MAX_UTC_TIMESTAMP_SECONDS_EXCLUSIVE, MIN_UTC_TIMESTAMP_SECONDS,
    TASK_LIMIT_REMAINING,
};
pub use timestamp::{parse_iso_ts, TimestampError};
