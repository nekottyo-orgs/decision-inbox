//! Pure judgement core for decision-inbox check tick semantics.
//!
//! This crate contains no I/O, no clock access, no database access, no
//! subprocess execution and no UUID generation. Every input is passed in by
//! the caller. See `core-rs/README.md` for the boundary contract.

pub mod commit;
pub mod config;
pub mod due;
pub mod events;
pub mod finalize;
pub mod mirror;
pub mod stagnation;
pub mod timestamp;
pub mod wake;

pub use commit::{
    classify_outcome, commit_check_run, excerpt_4k, find_open_task, has_open_fault, process_events,
    CheckStateUpdate, CheckTaskKind, CommitCheckRunInput, CommitDecision, CommitError,
    CreatedTaskSpec, EventBatchDecision, OpenTask, Outcome, RunEventDecision, RunEventOutcome,
    CHECK_EVENT_CAP, CHECK_EXCERPT_LIMIT, CHECK_FAULT_SKILL, TASK_LIMIT_DONE_WHEN,
    TASK_LIMIT_REQUEST, TASK_LIMIT_TITLE,
};
pub use config::{
    is_clean_absolute_path, is_strictly_inside_checkout, parse_core_engine_config,
    parse_task_stagnation_config, validate_checks_config, CommandResolutionContext, ConfigError,
    ConfigValue, CoreEngineConfig, ResolvedCommandTarget, TaskStagnationConfig, ValidatedCheck,
    ValidatedChecksConfig, CHECK_ALLOWED_KEYS, CHECK_DEFAULT_FAULT_THRESHOLD,
    CHECK_MAX_FAULT_THRESHOLD, CHECK_MAX_TIMEOUT_SEC, CHECK_STAGNATION_ALLOWED_KEYS,
    CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC, CHECK_STAGNATION_MAX_THRESHOLD_SEC,
    CORE_ENGINE_ALLOWED_KEYS, CORE_ENGINE_ALLOWED_VALUES, TOP_LEVEL_ALLOWED_KEYS,
};
pub use due::{
    check_due_info, check_grace_seconds, select_due_checks, CheckRow, DueCheck, DueError,
    DueInfo, CHECK_FAILURE_OUTCOMES, CHECK_SUCCESS_OUTCOMES,
};
pub use events::{
    parse_check_jsonl, CheckEvent, ParseError, CHECK_KEY_MAX_CHARS, CHECK_STDOUT_LIMIT,
    CHECK_TITLE_MAX_CHARS,
};
pub use finalize::{
    aggregate_check_list, aggregate_check_status, aggregate_check_status_with_summary,
    aggregate_event_keys, otel_duration_bucket_index, plan_finalize_tick, select_prune_targets,
    CheckListData, CheckListItem, CheckListRow, CheckRunSummaryRow, CheckStatusData,
    CheckStatusInput, ChecksDeferredSummary, EventKeyTaskRow, EventKeysResult, FinalizeError,
    FinalizeResultBody, FinalizeTickDecision, FinalizeTickInput, FinalizeTickStatus,
    LatestCheckRun, PruneBatchSelection, PruneRunRow, PruneTickRow, StatusCheckRow,
    StatusRecentTick, StatusRunRow, StatusTickRow, StatusTickSummary, TickFinalizeUpdate,
    TickOtelPoint, CHECK_LIST_FIELDS, CHECK_PRUNE_BATCH, CHECK_RETENTION_DAYS,
    OTEL_DURATION_BUCKETS, STATUS_RECENT_WINDOW_SECONDS,
};
pub use mirror::{
    plan_checks_mirror_sync, ExistingCheckRow, MirrorCheckValues, MirrorError, MirrorOp,
};
pub use stagnation::{
    build_stagnation_remaining, build_stagnation_request, decide, detect_task_stagnation,
    extract_notified_task_ids, has_new_stagnated_id, is_exceeded, is_exceeded_threshold,
    lane_threshold, ordered_candidates, parse_notified_stagnation_request,
    select_oldest_candidate, stagnated_ids_sha256, within_renotify, DetectStagnationInput,
    NotifiedStagnationRecord, OpenStagnationNotice, StagnationCandidate, StagnationCoreAction,
    StagnationDecision, StagnationError, StagnationNoneReason, StagnationSuppressReason,
    StagnationTaskSpec, CHECK_STAGNATION_CHECK_NAME, CHECK_STAGNATION_DONE_WHEN,
    CHECK_STAGNATION_KIND, CHECK_STAGNATION_MAX_LISTED, CHECK_STAGNATION_TITLE,
    MAX_UTC_TIMESTAMP_SECONDS_EXCLUSIVE, MIN_UTC_TIMESTAMP_SECONDS, STAGNATION_CANDIDATE_LANES,
    TASK_LIMIT_REMAINING,
};
pub use timestamp::{parse_iso_ts, TimestampError};
pub use wake::{
    build_wake_body, evaluate_wake_pass, format_wake_failure_reasons, plan_wake_delivery,
    prepare_wake_pass, sanitize_wake_failure_reason, select_wake_candidates,
    select_wake_recoveries, should_send_wake, wake_delivered, WakeCandidate,
    WakeCandidateSelection, WakeCandidateTransition, WakeCheckTaskRow, WakeDeliveryOutcome,
    WakeDeliveryPlan, WakeError, WakeIssue, WakeIssueResult, WakePassDecision, WakePostIssuePlan,
    WakePreparationPlan, WakeRecoveryItem, WakeRecoveryPlan, WakeTaskState,
    CHECK_WAKE_CB_LIMIT, CHECK_WAKE_ITEM_TIMEOUT_SEC, CHECK_WAKE_PASS_BUDGET_SEC,
    CHECK_WAKE_REASON_LOG_LIMIT, WAKE_LEGACY_UNKNOWN_OPTION_ERR,
    WAKE_LEGACY_UNSUPPORTED_PERIODIC_ERR,
};
