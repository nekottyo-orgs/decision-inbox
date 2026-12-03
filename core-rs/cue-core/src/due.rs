//! C2: due judgement equivalent to `app.py::check_due_info` and the
//! filter/sort half of `app.py::select_due_checks`.
//!
//! All time values are supplied by the caller. This module never reads the
//! clock and never touches the database.

use std::cmp::Ordering;
use std::fmt;

use crate::timestamp::{parse_iso_ts, TimestampError};

/// Raised when `check_grace_seconds`, `check_due_info`, or `select_due_checks`
/// cannot judge due state (invalid stored timestamp or non-finite numeric input).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DueError {
    InvalidTimestamp(TimestampError),
    NonFiniteNumber { field: &'static str },
}

impl From<TimestampError> for DueError {
    fn from(value: TimestampError) -> Self {
        Self::InvalidTimestamp(value)
    }
}

impl fmt::Display for DueError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            DueError::InvalidTimestamp(err) => err.fmt(f),
            DueError::NonFiniteNumber { field } => {
                write!(f, "non-finite number for field {field:?}")
            }
        }
    }
}

impl std::error::Error for DueError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            DueError::InvalidTimestamp(err) => Some(err),
            DueError::NonFiniteNumber { .. } => None,
        }
    }
}

/// Outcomes after which the scheduled `last_started` is the base time.
/// Mirrors `CHECK_SUCCESS_OUTCOMES` in `app.py`.
pub const CHECK_SUCCESS_OUTCOMES: [&str; 4] = ["ok_silent", "fired", "suppressed", "mixed"];

/// Outcomes after which the actual start `last_actual_started_at` is the base
/// time. Mirrors `CHECK_FAILURE_OUTCOMES` in `app.py`. Any other non-NULL
/// outcome falls back to the actual start, matching the Python `else` branch.
pub const CHECK_FAILURE_OUTCOMES: [&str; 3] = ["failed_exit", "failed_timeout", "failed_output"];

/// One row of check state plus the TOML side flags. The core receives this as
/// a snapshot; it does not know how the values were loaded.
#[derive(Debug, Clone, PartialEq)]
pub struct CheckRow {
    pub name: String,
    pub interval: f64,
    pub last_started: Option<String>,
    pub last_actual_started_at: Option<String>,
    pub last_outcome: Option<String>,
    pub toml_order: i64,
    /// DB-side enabled flag (`checks.enabled`).
    pub enabled: bool,
    /// TOML-side enabled flag (`[[checks]].enabled`).
    pub toml_enabled: bool,
}

/// Result of `check_due_info`.
#[derive(Debug, Clone, PartialEq)]
pub struct DueInfo {
    pub is_due: bool,
    /// 0 = no history, 1 = clock anomaly, 2 = normal.
    pub priority_group: u8,
    pub clock_anomaly: bool,
    pub last_started_ts: Option<f64>,
    pub last_actual_started_at_ts: Option<f64>,
}

/// A due check in execution order.
#[derive(Debug, Clone, PartialEq)]
pub struct DueCheck {
    pub name: String,
    pub interval: f64,
    pub toml_order: i64,
    pub priority_group: u8,
    pub clock_anomaly: bool,
    pub last_started: Option<String>,
    pub last_actual_started_at: Option<String>,
    pub last_outcome: Option<String>,
    pub last_started_ts: Option<f64>,
    pub last_actual_started_at_ts: Option<f64>,
}

/// `grace = min(30, floor(interval / 10))`, floored at zero.
///
/// Returns an error if `interval` is not finite (`NaN` or `±Infinity`),
/// matching Python's `math.floor` raising `ValueError`/`OverflowError`.
pub fn check_grace_seconds(interval: f64) -> Result<f64, DueError> {
    if !interval.is_finite() {
        return Err(DueError::NonFiniteNumber { field: "interval" });
    }
    Ok((interval / 10.0).floor().max(0.0).min(30.0))
}

/// Decide whether a check is due at `tick_started_ts`.
///
/// Rules, in order:
/// 1. Any of `last_started`, `last_actual_started_at`, `last_outcome` NULL
///    means immediately due (priority group 0).
/// 2. Either stored start later than the tick start is a clock anomaly and is
///    immediately due (priority group 1).
/// 3. Success outcomes use `last_started`; everything else uses
///    `last_actual_started_at`.
/// 4. Due when `tick_started >= base + interval - grace`.
pub fn check_due_info(row: &CheckRow, tick_started_ts: f64) -> Result<DueInfo, DueError> {
    if !tick_started_ts.is_finite() {
        return Err(DueError::NonFiniteNumber {
            field: "tick_started_ts",
        });
    }
    if !row.interval.is_finite() {
        return Err(DueError::NonFiniteNumber { field: "interval" });
    }

    let last_started_ts = match &row.last_started {
        Some(value) => Some(parse_iso_ts(value)?),
        None => None,
    };
    let last_actual_started_at_ts = match &row.last_actual_started_at {
        Some(value) => Some(parse_iso_ts(value)?),
        None => None,
    };

    if last_started_ts.is_none()
        || last_actual_started_at_ts.is_none()
        || row.last_outcome.is_none()
    {
        return Ok(DueInfo {
            is_due: true,
            priority_group: 0,
            clock_anomaly: false,
            last_started_ts,
            last_actual_started_at_ts,
        });
    }

    let last_started_ts = last_started_ts.expect("checked above");
    let last_actual_started_at_ts = last_actual_started_at_ts.expect("checked above");

    if last_started_ts > tick_started_ts || last_actual_started_at_ts > tick_started_ts {
        return Ok(DueInfo {
            is_due: true,
            priority_group: 1,
            clock_anomaly: true,
            last_started_ts: Some(last_started_ts),
            last_actual_started_at_ts: Some(last_actual_started_at_ts),
        });
    }

    let outcome = row.last_outcome.as_deref().expect("checked above");
    let base_ts = if CHECK_SUCCESS_OUTCOMES.contains(&outcome) {
        last_started_ts
    } else {
        last_actual_started_at_ts
    };
    let grace = check_grace_seconds(row.interval)?;
    let is_due = tick_started_ts >= base_ts + row.interval - grace;

    Ok(DueInfo {
        is_due,
        priority_group: 2,
        clock_anomaly: false,
        last_started_ts: Some(last_started_ts),
        last_actual_started_at_ts: Some(last_actual_started_at_ts),
    })
}

/// Filter to due, enabled checks and order them by
/// `(priority_group, last_started, last_actual_started_at, toml_order)`.
///
/// A check must be enabled both in the DB row and in TOML to be selected,
/// matching `select_due_checks`.
pub fn select_due_checks(
    rows: &[CheckRow],
    tick_started_ts: f64,
) -> Result<Vec<DueCheck>, DueError> {
    if !tick_started_ts.is_finite() {
        return Err(DueError::NonFiniteNumber {
            field: "tick_started_ts",
        });
    }
    for row in rows {
        if !row.interval.is_finite() {
            return Err(DueError::NonFiniteNumber { field: "interval" });
        }
    }

    let mut selected: Vec<(SortKey, DueCheck)> = Vec::new();

    for row in rows {
        if !row.enabled || !row.toml_enabled {
            continue;
        }
        let info = check_due_info(row, tick_started_ts)?;
        if !info.is_due {
            continue;
        }
        let key = SortKey {
            priority_group: info.priority_group,
            last_started: sortable_time(info.last_started_ts),
            last_actual_started_at: sortable_time(info.last_actual_started_at_ts),
            toml_order: row.toml_order,
        };
        selected.push((
            key,
            DueCheck {
                name: row.name.clone(),
                interval: row.interval,
                toml_order: row.toml_order,
                priority_group: info.priority_group,
                clock_anomaly: info.clock_anomaly,
                last_started: row.last_started.clone(),
                last_actual_started_at: row.last_actual_started_at.clone(),
                last_outcome: row.last_outcome.clone(),
                last_started_ts: info.last_started_ts,
                last_actual_started_at_ts: info.last_actual_started_at_ts,
            },
        ));
    }

    selected.sort_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(Ordering::Equal));
    Ok(selected.into_iter().map(|(_, row)| row).collect())
}

/// Python sorts `None` as `(0, 0)` and a value as `(1, ts)`.
fn sortable_time(value: Option<f64>) -> (u8, f64) {
    match value {
        None => (0, 0.0),
        Some(ts) => (1, ts),
    }
}

#[derive(Debug, Clone, PartialEq)]
struct SortKey {
    priority_group: u8,
    last_started: (u8, f64),
    last_actual_started_at: (u8, f64),
    toml_order: i64,
}

impl PartialOrd for SortKey {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(
            self.priority_group
                .cmp(&other.priority_group)
                .then_with(|| compare_time(self.last_started, other.last_started))
                .then_with(|| {
                    compare_time(self.last_actual_started_at, other.last_actual_started_at)
                })
                .then_with(|| self.toml_order.cmp(&other.toml_order)),
        )
    }
}

fn compare_time(a: (u8, f64), b: (u8, f64)) -> Ordering {
    a.0.cmp(&b.0)
        .then_with(|| a.1.partial_cmp(&b.1).unwrap_or(Ordering::Equal))
}

#[cfg(test)]
mod tests {
    use super::*;

    // Inverse of the days_from_civil helper, used only to build readable test
    // timestamps.
    fn civil_from_days(days: i64) -> (i64, u32, u32) {
        let z = days + 719_468;
        let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
        let day_of_era = z - era * 146_097;
        let year_of_era =
            (day_of_era - day_of_era / 1460 + day_of_era / 36_524 - day_of_era / 146_096)
                / 365;
        let year = year_of_era + era * 400;
        let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
        let month_prime = (5 * day_of_year + 2) / 153;
        let day = day_of_year - (153 * month_prime + 2) / 5 + 1;
        let month = if month_prime < 10 {
            month_prime + 3
        } else {
            month_prime - 9
        };
        let year = if month <= 2 { year + 1 } else { year };
        (year, month as u32, day as u32)
    }

    fn iso(ts: f64) -> String {
        let seconds = ts.floor() as i64;
        let micros = ((ts - seconds as f64) * 1_000_000.0).round() as u32;
        let days = seconds.div_euclid(86_400);
        let remainder = seconds.rem_euclid(86_400);
        let (year, month, day) = civil_from_days(days);
        format!(
            "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{micros:06}+00:00",
            remainder / 3600,
            (remainder % 3600) / 60,
            remainder % 60
        )
    }

    fn row(name: &str, interval: f64, toml_order: i64) -> CheckRow {
        CheckRow {
            name: name.to_string(),
            interval,
            last_started: None,
            last_actual_started_at: None,
            last_outcome: None,
            toml_order,
            enabled: true,
            toml_enabled: true,
        }
    }

    fn history_row(
        name: &str,
        interval: f64,
        last_started: f64,
        last_actual_started_at: f64,
        outcome: &str,
        toml_order: i64,
    ) -> CheckRow {
        CheckRow {
            name: name.to_string(),
            interval,
            last_started: Some(iso(last_started)),
            last_actual_started_at: Some(iso(last_actual_started_at)),
            last_outcome: Some(outcome.to_string()),
            toml_order,
            enabled: true,
            toml_enabled: true,
        }
    }

    // Source: tests/test_checks.py
    //   test_grace_seconds_floors_to_whole_seconds_matching_lean_model
    #[test]
    fn c2_grace_floors_to_whole_seconds() {
        assert_eq!(check_grace_seconds(3.0), Ok(0.0));
        assert_eq!(check_grace_seconds(5.0), Ok(0.0));
        assert_eq!(check_grace_seconds(65.0), Ok(6.0));
        assert_eq!(check_grace_seconds(299.0), Ok(29.0));
        assert_eq!(check_grace_seconds(300.0), Ok(30.0));
        assert_eq!(check_grace_seconds(600.0), Ok(30.0));
    }

    #[test]
    fn c2_grace_clamps_zero_and_negative_without_error() {
        assert_eq!(check_grace_seconds(0.0), Ok(0.0));
        assert_eq!(check_grace_seconds(-1.0), Ok(0.0));
        assert_eq!(check_grace_seconds(-100.0), Ok(0.0));

        let zero_interval = history_row("zero", 0.0, 1000.0, 1000.0, "ok_silent", 0);
        assert!(check_due_info(&zero_interval, 1000.0).unwrap().is_due);
        let neg_interval = history_row("neg", -10.0, 1000.0, 1000.0, "ok_silent", 0);
        assert!(check_due_info(&neg_interval, 990.0).unwrap().is_due);
    }

    #[test]
    fn c2_non_finite_inputs_return_err() {
        for bad in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            assert_eq!(
                check_grace_seconds(bad),
                Err(DueError::NonFiniteNumber { field: "interval" })
            );

            let valid_row = history_row("c1", 300.0, 1000.0, 1000.0, "ok_silent", 0);
            assert_eq!(
                check_due_info(&valid_row, bad),
                Err(DueError::NonFiniteNumber {
                    field: "tick_started_ts"
                })
            );

            let no_history = row("no_hist", 300.0, 0);
            assert_eq!(
                check_due_info(&no_history, bad),
                Err(DueError::NonFiniteNumber {
                    field: "tick_started_ts"
                })
            );

            let mut bad_interval_row = valid_row.clone();
            bad_interval_row.interval = bad;
            assert_eq!(
                check_due_info(&bad_interval_row, 1000.0),
                Err(DueError::NonFiniteNumber { field: "interval" })
            );

            let bad_no_hist = row("bad_no_hist", bad, 0);
            assert_eq!(
                check_due_info(&bad_no_hist, 1000.0),
                Err(DueError::NonFiniteNumber { field: "interval" })
            );

            assert_eq!(
                select_due_checks(&[], bad),
                Err(DueError::NonFiniteNumber {
                    field: "tick_started_ts"
                })
            );

            let mut disabled_bad_interval = valid_row;
            disabled_bad_interval.enabled = false;
            disabled_bad_interval.interval = bad;
            assert_eq!(
                select_due_checks(&[disabled_bad_interval], 1000.0),
                Err(DueError::NonFiniteNumber { field: "interval" })
            );
        }
    }

    // Source: test_due_base_switch_between_success_and_failure_and_clock_rollback
    #[test]
    fn c2_success_uses_last_started_and_equal_boundary_is_due() {
        // interval 300, grace 30, base 1000 -> cutoff 1270.
        let history = history_row("c1", 300.0, 1000.0, 1000.0, "ok_silent", 0);

        let before = check_due_info(&history, 1269.0).unwrap();
        assert!(!before.is_due);
        assert_eq!(before.priority_group, 2);

        let at = check_due_info(&history, 1270.0).unwrap();
        assert!(at.is_due, "tick == base + interval - grace must be due");
        assert_eq!(at.priority_group, 2);
    }

    // Source: test_due_base_switch_between_success_and_failure_and_clock_rollback
    #[test]
    fn c2_failure_uses_last_actual_started_at() {
        // last_started=1000, actual=2040, interval 300, grace 30.
        // Success base would be 1000 (cutoff 1270), failure base is 2040
        // (cutoff 2310).
        let history = history_row("c1", 300.0, 1000.0, 2040.0, "failed_exit", 0);

        assert!(!check_due_info(&history, 2300.0).unwrap().is_due);
        assert!(check_due_info(&history, 2310.0).unwrap().is_due);
    }

    #[test]
    fn c2_each_null_history_field_is_immediately_due() {
        let mut fields = row("no-history", 300.0, 0);
        assert!(check_due_info(&fields, 0.0).unwrap().is_due);

        fields.last_started = Some(iso(0.0));
        fields.last_actual_started_at = Some(iso(0.0));
        fields.last_outcome = None;
        let info = check_due_info(&fields, 0.0).unwrap();
        assert!(info.is_due);
        assert_eq!(info.priority_group, 0);

        fields.last_outcome = Some("ok_silent".to_string());
        fields.last_started = None;
        let info = check_due_info(&fields, 0.0).unwrap();
        assert!(info.is_due);
        assert_eq!(info.priority_group, 0);

        fields.last_started = Some(iso(0.0));
        fields.last_actual_started_at = None;
        let info = check_due_info(&fields, 0.0).unwrap();
        assert!(info.is_due);
        assert_eq!(info.priority_group, 0);
    }

    // Source: test_due_base_switch_between_success_and_failure_and_clock_rollback
    #[test]
    fn c2_future_timestamp_is_clock_anomaly_and_due() {
        let history = history_row("c1", 300.0, 2310.0, 2310.0, "ok_silent", 0);
        let info = check_due_info(&history, 1900.0).unwrap();
        assert!(info.is_due);
        assert_eq!(info.priority_group, 1);
        assert!(info.clock_anomaly);

        // Only the actual start is in the future.
        let history = history_row("c1", 300.0, 100.0, 2310.0, "failed_exit", 0);
        let info = check_due_info(&history, 1900.0).unwrap();
        assert!(info.is_due);
        assert_eq!(info.priority_group, 1);
        assert!(info.clock_anomaly);
    }

    // Source: test_due_ordering_no_history_then_clock_anomaly_then_oldest
    #[test]
    fn c2_order_is_no_history_then_clock_anomaly_then_oldest() {
        let fresh = row("fresh", 60.0, 0);
        let rollback = history_row("rollback", 60.0, 1_700_005_000.0, 1_700_005_000.0, "ok_silent", 1);
        let old_normal = history_row("old_normal", 60.0, 1_700_000_100.0, 1_700_000_100.0, "ok_silent", 2);

        let due = select_due_checks(&[old_normal, rollback, fresh], 1_700_001_000.0).unwrap();
        let names: Vec<&str> = due.iter().map(|row| row.name.as_str()).collect();
        assert_eq!(names, ["fresh", "rollback", "old_normal"]);
        assert_eq!(due[0].priority_group, 0);
        assert_eq!(due[1].priority_group, 1);
        assert!(due[1].clock_anomaly);
        assert_eq!(due[2].priority_group, 2);
    }

    #[test]
    fn c2_order_uses_oldest_then_toml_order() {
        let older = history_row("older", 60.0, 100.0, 100.0, "ok_silent", 5);
        let newer = history_row("newer", 60.0, 200.0, 200.0, "ok_silent", 3);
        let tie_a = history_row("tie_a", 60.0, 300.0, 300.0, "ok_silent", 9);
        let tie_b = history_row("tie_b", 60.0, 300.0, 300.0, "ok_silent", 4);

        let due = select_due_checks(&[newer, tie_a, older, tie_b], 400.0).unwrap();
        let names: Vec<&str> = due.iter().map(|row| row.name.as_str()).collect();
        assert_eq!(names, ["older", "newer", "tie_b", "tie_a"]);
    }

    #[test]
    fn c2_toml_disabled_and_db_disabled_are_excluded() {
        let mut toml_disabled = row("toml_off", 60.0, 0);
        toml_disabled.toml_enabled = false;
        let mut db_disabled = row("db_off", 60.0, 1);
        db_disabled.enabled = false;
        let enabled = row("on", 60.0, 2);

        let due = select_due_checks(&[toml_disabled, db_disabled, enabled], 1000.0).unwrap();
        let names: Vec<&str> = due.iter().map(|row| row.name.as_str()).collect();
        assert_eq!(names, ["on"]);
    }

    #[test]
    fn c2_not_due_is_excluded_from_selection() {
        let history = history_row("waiting", 300.0, 1000.0, 1000.0, "ok_silent", 0);
        assert!(select_due_checks(&[history], 1269.0).unwrap().is_empty());
    }

    #[test]
    fn c2_pre_epoch_equal_timestamp_is_not_clock_anomaly() {
        let tick = -0.000002;
        let history = history_row("pre", 60.0, -0.000002, -0.000002, "ok_silent", 0);
        let info = check_due_info(&history, tick).unwrap();
        assert!(!info.clock_anomaly);
        assert_eq!(info.priority_group, 2);
        assert!(!info.is_due);
    }

    #[test]
    fn c2_invalid_timestamp_is_an_error() {
        let mut broken = row("broken", 60.0, 0);
        broken.last_started = Some("not-a-time".to_string());
        broken.last_actual_started_at = Some(iso(0.0));
        broken.last_outcome = Some("ok_silent".to_string());
        assert!(matches!(
            check_due_info(&broken, 100.0),
            Err(DueError::InvalidTimestamp(_))
        ));
    }

    #[test]
    fn c2_all_success_and_failure_outcomes_and_unknown_fallback() {
        // last_started = 1000, last_actual_started_at = 1100, interval = 300, grace = 30.
        // Success outcomes use 1000 -> cutoff 1270 (1100 <= 1269 so no clock anomaly).
        for outcome in CHECK_SUCCESS_OUTCOMES {
            let history = history_row("c1", 300.0, 1000.0, 1100.0, outcome, 0);
            let before = check_due_info(&history, 1269.0).unwrap();
            assert!(!before.is_due, "{outcome} should not be due at 1269");
            assert_eq!(before.priority_group, 2);
            let at = check_due_info(&history, 1270.0).unwrap();
            assert!(at.is_due, "{outcome} should be due at 1270");
            assert_eq!(at.priority_group, 2);
        }

        // Failure outcomes and unknown strings fall back to last_actual_started_at (1100) -> cutoff 1370.
        for outcome in CHECK_FAILURE_OUTCOMES
            .iter()
            .copied()
            .chain(std::iter::once("unexpected_outcome"))
        {
            let history = history_row("c1", 300.0, 1000.0, 1100.0, outcome, 0);
            let before = check_due_info(&history, 1369.0).unwrap();
            assert!(!before.is_due, "{outcome} should not be due at 1369");
            assert_eq!(before.priority_group, 2);
            let at = check_due_info(&history, 1370.0).unwrap();
            assert!(at.is_due, "{outcome} should be due at 1370");
            assert_eq!(at.priority_group, 2);
        }
    }

    #[test]
    fn c2_only_last_started_in_future_is_clock_anomaly() {
        let history = history_row("c1", 300.0, 2310.0, 100.0, "ok_silent", 0);
        let info = check_due_info(&history, 1900.0).unwrap();
        assert!(info.is_due);
        assert_eq!(info.priority_group, 1);
        assert!(info.clock_anomaly);
    }

    #[test]
    fn c2_order_uses_last_actual_started_at_tiebreaker_and_none_before_some() {
        // Tie in group 2 on last_started = 100.0; earlier last_actual_started_at wins
        // even with larger toml_order.
        let later_actual = history_row("later_actual", 60.0, 100.0, 200.0, "ok_silent", 1);
        let earlier_actual = history_row("earlier_actual", 60.0, 100.0, 150.0, "ok_silent", 9);

        let due = select_due_checks(&[later_actual, earlier_actual], 500.0).unwrap();
        let names: Vec<&str> = due.iter().map(|r| r.name.as_str()).collect();
        assert_eq!(names, ["earlier_actual", "later_actual"]);

        // Group 0: None sorts before Some (even negative pre-epoch timestamp),
        // and ties on last_started=None break by last_actual_started_at (None before Some).
        let mut g0_some_ls = row("g0_some_ls", 60.0, 0);
        g0_some_ls.last_started = Some(iso(-1.0));

        let mut g0_none_ls_some_la = row("g0_none_ls_some_la", 60.0, 1);
        g0_none_ls_some_la.last_actual_started_at = Some(iso(-1.0));

        let g0_both_none = row("g0_both_none", 60.0, 99);

        let due = select_due_checks(&[g0_some_ls, g0_none_ls_some_la, g0_both_none], 500.0).unwrap();
        let names: Vec<&str> = due.iter().map(|r| r.name.as_str()).collect();
        assert_eq!(names, ["g0_both_none", "g0_none_ls_some_la", "g0_some_ls"]);
    }

    #[test]
    fn c2_select_skips_invalid_timestamp_on_disabled_row_but_errors_on_enabled() {
        let mut db_disabled_bad = row("db_off_bad_ts", 60.0, 0);
        db_disabled_bad.enabled = false;
        db_disabled_bad.last_started = Some("not-a-timestamp".to_string());

        let mut toml_disabled_bad = row("toml_off_bad_ts", 60.0, 1);
        toml_disabled_bad.toml_enabled = false;
        toml_disabled_bad.last_actual_started_at = Some("not-a-timestamp".to_string());

        let good = row("good", 60.0, 2);

        let due = select_due_checks(&[db_disabled_bad, toml_disabled_bad, good.clone()], 500.0)
            .unwrap();
        let names: Vec<&str> = due.iter().map(|r| r.name.as_str()).collect();
        assert_eq!(names, ["good"]);

        let mut enabled_bad = good;
        enabled_bad.last_started = Some("not-a-timestamp".to_string());
        assert!(matches!(
            select_due_checks(&[enabled_bad], 500.0),
            Err(DueError::InvalidTimestamp(_))
        ));
    }
}
