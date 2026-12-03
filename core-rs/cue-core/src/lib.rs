//! Pure judgement core for decision-inbox check tick semantics.
//!
//! This crate contains no I/O, no clock access, no database access, no
//! subprocess execution and no UUID generation. Every input is passed in by
//! the caller. See `core-rs/README.md` for the boundary contract.

pub mod due;
pub mod events;
pub mod timestamp;

pub use due::{
    check_due_info, check_grace_seconds, select_due_checks, CheckRow, DueCheck, DueError,
    DueInfo, CHECK_FAILURE_OUTCOMES, CHECK_SUCCESS_OUTCOMES,
};
pub use events::{
    parse_check_jsonl, CheckEvent, ParseError, CHECK_KEY_MAX_CHARS, CHECK_STDOUT_LIMIT,
    CHECK_TITLE_MAX_CHARS,
};
pub use timestamp::{parse_iso_ts, TimestampError};
