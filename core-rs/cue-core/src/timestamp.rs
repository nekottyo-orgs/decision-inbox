//! ISO-8601 timestamp parsing equivalent to `app.py::_parse_iso_ts`.
//!
//! The core does not read the clock. Callers pass `tick_started_ts` and row
//! values in; this module only converts the stored ISO strings to epoch
//! seconds (`f64`, matching Python's `datetime.timestamp()`).

use std::fmt;

/// UTC microseconds for `0001-01-01T00:00:00Z` (`datetime.min` in UTC).
const MIN_UTC_MICROS: i64 = -62_135_596_800_000_000;
/// UTC microseconds for `9999-12-31T23:59:59.999999Z` (`datetime.max` in UTC).
const MAX_UTC_MICROS: i64 = 253_402_300_799_999_999;

/// Raised when a stored timestamp cannot be parsed. In Python this would be
/// an exception escaping `_parse_iso_ts`; here it is an explicit error.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TimestampError {
    pub input: String,
}

impl fmt::Display for TimestampError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "invalid ISO-8601 timestamp {:?}", self.input)
    }
}

impl std::error::Error for TimestampError {}

/// Parse an ISO-8601 timestamp into epoch seconds.
///
/// Supports the forms produced by `datetime.isoformat()` plus the basic
/// (separator-free) forms accepted by CPython's `datetime.fromisoformat()`:
/// `YYYY-MM-DD` or `YYYYMMDD`, then optional `T`/`t`/space and a time of
/// `HH`, `HHMM`, `HHMMSS`, `HH:MM`, or `HH:MM:SS` (with an optional
/// fraction after any component), and an optional `Z` or `±HH`, `±HHMM`,
/// `±HH:MM` offset, optionally followed by offset seconds and a fraction.
/// A missing offset is treated as UTC, matching a naive
/// `datetime.fromisoformat()` value interpreted in UTC by the existing code.
/// Week and ordinal dates remain unsupported (fail-closed) in both engines.
pub fn parse_iso_ts(value: &str) -> Result<f64, TimestampError> {
    let err = || TimestampError {
        input: value.to_string(),
    };
    let bytes = value.as_bytes();
    if bytes.len() < 8 {
        return Err(err());
    }

    let year = parse_digits(&bytes[0..4]).ok_or_else(err)? as i64;
    // datetime.MINYEAR is 1, so Python rejects year zero.
    if year < 1 {
        return Err(err());
    }

    let (month, day, mut index) = if bytes.len() >= 10 && bytes[4] == b'-' {
        if bytes[7] != b'-' {
            return Err(err());
        }
        (
            parse_digits(&bytes[5..7]).ok_or_else(err)?,
            parse_digits(&bytes[8..10]).ok_or_else(err)?,
            10,
        )
    } else {
        (
            parse_digits(&bytes[4..6]).ok_or_else(err)?,
            parse_digits(&bytes[6..8]).ok_or_else(err)?,
            8,
        )
    };
    if !(1..=12).contains(&month) || day < 1 || day > days_in_month(year, month) {
        return Err(err());
    }

    let mut hour = 0u32;
    let mut minute = 0u32;
    let mut second = 0u32;
    let mut time_micros = 0u32;
    let mut offset_micros = 0i64;

    if index < bytes.len() {
        if !matches!(bytes[index], b'T' | b't' | b' ') {
            return Err(err());
        }
        index += 1;

        // HH, followed by either :MM[:SS] or MM[SS].
        if index + 2 > bytes.len() {
            return Err(err());
        }
        hour = parse_digits(&bytes[index..index + 2]).ok_or_else(err)?;
        index += 2;

        if index < bytes.len() {
            if bytes[index] == b':' {
                if index + 3 > bytes.len() {
                    return Err(err());
                }
                minute = parse_digits(&bytes[index + 1..index + 3]).ok_or_else(err)?;
                index += 3;
                if index < bytes.len() && bytes[index] == b':' {
                    if index + 3 > bytes.len() {
                        return Err(err());
                    }
                    second = parse_digits(&bytes[index + 1..index + 3]).ok_or_else(err)?;
                    index += 3;
                }
            } else if bytes[index].is_ascii_digit() {
                if index + 2 > bytes.len() {
                    return Err(err());
                }
                minute = parse_digits(&bytes[index..index + 2]).ok_or_else(err)?;
                index += 2;
                if index < bytes.len() && bytes[index].is_ascii_digit() {
                    if index + 2 > bytes.len() {
                        return Err(err());
                    }
                    second = parse_digits(&bytes[index..index + 2]).ok_or_else(err)?;
                    index += 2;
                }
            }
        }

        // .ffffff or ,ffffff
        time_micros = parse_fraction(bytes, &mut index).ok_or_else(err)?;

        // Optional timezone offset.
        if index < bytes.len() {
            match bytes[index] {
                b'Z' => {
                    index += 1;
                }
                sign @ (b'+' | b'-') => {
                    let negative = sign == b'-';
                    index += 1;
                    if index + 2 > bytes.len() {
                        return Err(err());
                    }
                    let offset_hour =
                        parse_digits(&bytes[index..index + 2]).ok_or_else(err)? as i64;
                    index += 2;

                    let mut offset_minute = 0u32;
                    let mut offset_second = 0u32;
                    if index < bytes.len() && bytes[index] == b':' {
                        index += 1;
                        if index + 2 > bytes.len() {
                            return Err(err());
                        }
                        offset_minute =
                            parse_digits(&bytes[index..index + 2]).ok_or_else(err)?;
                        index += 2;
                        if index < bytes.len() && bytes[index] == b':' {
                            index += 1;
                            if index + 2 > bytes.len() {
                                return Err(err());
                            }
                            offset_second =
                                parse_digits(&bytes[index..index + 2]).ok_or_else(err)?;
                            index += 2;
                        }
                    } else if index < bytes.len() && bytes[index].is_ascii_digit() {
                        if index + 2 > bytes.len() {
                            return Err(err());
                        }
                        offset_minute =
                            parse_digits(&bytes[index..index + 2]).ok_or_else(err)?;
                        index += 2;
                        if index < bytes.len() && bytes[index].is_ascii_digit() {
                            if index + 2 > bytes.len() {
                                return Err(err());
                            }
                            offset_second =
                                parse_digits(&bytes[index..index + 2]).ok_or_else(err)?;
                            index += 2;
                        }
                    }

                    let parsed_offset_fraction =
                        parse_fraction(bytes, &mut index).ok_or_else(err)?;
                    if offset_hour > 23 || offset_minute > 59 || offset_second > 59 {
                        return Err(err());
                    }
                    // CPython 3.12 (gh-152079) ignores the offset fraction when
                    // the offset's hour, minute and second are all zero.
                    let offset_fraction =
                        if offset_hour == 0 && offset_minute == 0 && offset_second == 0 {
                            0
                        } else {
                            parsed_offset_fraction
                        };
                    let magnitude = (offset_hour * 3600
                        + i64::from(offset_minute) * 60
                        + i64::from(offset_second))
                        * 1_000_000
                        + i64::from(offset_fraction);
                    offset_micros = if negative { -magnitude } else { magnitude };
                }
                _ => return Err(err()),
            }
        }

        if index != bytes.len() {
            return Err(err());
        }
    }

    if hour > 23 || minute > 59 || second > 59 {
        return Err(err());
    }

    let days = days_from_civil(year, month as i64, day as i64);
    let seconds_of_day = i64::from(hour * 3600 + minute * 60 + second);
    // Compute signed epoch microseconds first, then convert once. This keeps
    // equality stable for timestamps just before the Unix epoch and avoids
    // double rounding when |total_micros| > 2^53.
    let total_micros =
        (days * 86_400 + seconds_of_day) * 1_000_000 + i64::from(time_micros) - offset_micros;
    if !(MIN_UTC_MICROS..=MAX_UTC_MICROS).contains(&total_micros) {
        return Err(err());
    }
    Ok(total_micros_to_f64(total_micros))
}

/// Convert integer UTC microseconds to `f64` seconds without double rounding,
/// matching CPython's `total_micros / 1_000_000` (`PyLong_TrueDivide` / `datetime.timestamp()`).
pub(crate) fn total_micros_to_f64(total_micros: i64) -> f64 {
    if total_micros.unsigned_abs() <= (1_u64 << 53) {
        (total_micros as f64) / 1_000_000.0
    } else {
        let secs = total_micros.div_euclid(1_000_000);
        let rem = total_micros.rem_euclid(1_000_000);
        (secs as f64) + (rem as f64) / 1_000_000.0
    }
}

/// Parse an optional `.[0-9]+` or `,[0-9]+` fraction at `index` into
/// microseconds. Returns `Some(0)` when there is no fraction.
fn parse_fraction(bytes: &[u8], index: &mut usize) -> Option<u32> {
    if *index >= bytes.len() || !(bytes[*index] == b'.' || bytes[*index] == b',') {
        return Some(0);
    }
    *index += 1;
    let start = *index;
    while *index < bytes.len() && bytes[*index].is_ascii_digit() {
        *index += 1;
    }
    if *index == start {
        return None;
    }
    let digits = &bytes[start..*index];
    let take = digits.len().min(6);
    let mut value = 0u32;
    for position in 0..6 {
        let digit = if position < take {
            u32::from(digits[position] - b'0')
        } else {
            0
        };
        value = value * 10 + digit;
    }
    Some(value)
}

fn parse_digits(bytes: &[u8]) -> Option<u32> {
    let mut value = 0u32;
    for &byte in bytes {
        if !byte.is_ascii_digit() {
            return None;
        }
        value = value * 10 + u32::from(byte - b'0');
    }
    Some(value)
}

fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn days_in_month(year: i64, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap_year(year) => 29,
        2 => 28,
        _ => 0,
    }
}

// Howard Hinnant's days_from_civil algorithm.
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = if year >= 0 { year } else { year - 399 } / 400;
    let year_of_era = year - era * 400;
    let month_prime = (month + 9) % 12;
    let day_of_year = (153 * month_prime + 2) / 5 + day - 1;
    let day_of_era =
        year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_epoch_with_microseconds_and_offset() {
        assert_eq!(parse_iso_ts("1970-01-01T00:00:00.000000+00:00"), Ok(0.0));
        assert_eq!(parse_iso_ts("1970-01-01T00:00:03.000000+00:00"), Ok(3.0));
    }

    #[test]
    fn parses_zulu_and_fractional_seconds() {
        assert_eq!(parse_iso_ts("2023-11-14T22:13:20Z"), Ok(1_700_000_000.0));
        assert_eq!(
            parse_iso_ts("1970-01-01T00:00:00.500000+00:00"),
            Ok(0.5)
        );
    }

    #[test]
    fn applies_offsets() {
        assert_eq!(parse_iso_ts("1970-01-01T01:00:00+01:00"), Ok(0.0));
        assert_eq!(parse_iso_ts("1969-12-31T23:00:00-01:00"), Ok(0.0));
        // datetime.isoformat() can emit offset seconds/fractions.
        assert_eq!(parse_iso_ts("1970-01-01T00:00:30+00:00:30"), Ok(0.0));
        assert_eq!(parse_iso_ts("1970-01-01T00:00:30.5+00:00:30.5"), Ok(0.0));
        assert_eq!(parse_iso_ts("1970-01-01T00:00:30+0000"), Ok(30.0));
        assert_eq!(parse_iso_ts("1970-01-01T00:00:30+000030"), Ok(0.0));
        assert_eq!(parse_iso_ts("1970-01-01T00:00:30+000030.5"), Ok(-0.5));
    }

    #[test]
    fn gh152079_offset_fraction_is_ignored_when_offset_is_zero() {
        // Measured against CPython 3.12.3: the offset fraction is ignored when
        // the offset's hour, minute and second are all zero (gh-152079).
        assert_eq!(
            parse_iso_ts("2023-11-14T22:13:20-00:00:00.5"),
            Ok(1_700_000_000.0)
        );
        assert_eq!(
            parse_iso_ts("2023-11-14T22:13:20+00:00:00.5"),
            Ok(1_700_000_000.0)
        );
        // A non-zero offset component keeps the fraction.
        assert_eq!(
            parse_iso_ts("2023-11-14T22:13:20+01:00:00.5"),
            Ok(1_699_996_399.5)
        );
        assert_eq!(
            parse_iso_ts("2023-11-14T22:13:20-00:00:30.5"),
            Ok(1_700_000_030.5)
        );
    }

    #[test]
    fn keeps_pre_epoch_microsecond_equality() {
        assert_eq!(
            parse_iso_ts("1969-12-31T23:59:59.999998+00:00"),
            Ok(-0.000002)
        );
    }

    #[test]
    fn rejects_year_zero() {
        assert!(parse_iso_ts("0000-01-01T00:00:00+00:00").is_err());
        assert_eq!(parse_iso_ts("0001-01-01T00:00:00+00:00"), Ok(-62_135_596_800.0));
    }

    #[test]
    fn rejects_malformed_values() {
        assert!(parse_iso_ts("nope").is_err());
        assert!(parse_iso_ts("2023-13-01T00:00:00+00:00").is_err());
        assert!(parse_iso_ts("2023-02-29T00:00:00+00:00").is_err());
        assert!(parse_iso_ts("2023-11-14T24:00:00+00:00").is_err());
        assert!(parse_iso_ts("2023-11-14T22:13:20+99:00").is_err());
    }

    #[test]
    fn rejects_lowercase_z_but_accepts_lowercase_t_and_space() {
        // CPython 3.12.3 fromisoformat accepts only uppercase 'Z', while both
        // 't' and ' ' are valid date-time separators.
        assert!(parse_iso_ts("2023-11-14T22:13:20z").is_err());
        assert!(parse_iso_ts("2023-11-14t22:13:20z").is_err());
        assert_eq!(parse_iso_ts("2023-11-14t22:13:20Z"), Ok(1_700_000_000.0));
        assert_eq!(parse_iso_ts("2023-11-14 22:13:20Z"), Ok(1_700_000_000.0));
    }

    #[test]
    fn enforces_utc_min_and_max_boundaries_after_offset_conversion() {
        // Minimum UTC instant: 0001-01-01T00:00:00Z
        assert_eq!(
            parse_iso_ts("0001-01-01T00:00:00Z"),
            Ok(-62_135_596_800.0)
        );
        assert_eq!(
            parse_iso_ts("0001-01-01T01:00:00+01:00"),
            Ok(-62_135_596_800.0)
        );
        assert!(parse_iso_ts("0001-01-01T00:00:00+01:00").is_err());
        assert!(parse_iso_ts("0001-01-01T00:00:00+00:00:01").is_err());

        // Maximum UTC instant: 9999-12-31T23:59:59.999999Z
        assert_eq!(
            parse_iso_ts("9999-12-31T23:59:59.999999Z"),
            Ok(253_402_300_800.0)
        );
        assert_eq!(
            parse_iso_ts("9999-12-31T22:59:59.999999-01:00"),
            Ok(253_402_300_800.0)
        );
        assert!(parse_iso_ts("9999-12-31T23:59:59-01:00").is_err());
        assert!(parse_iso_ts("9999-12-31T23:00:00-01:00").is_err());
        assert!(parse_iso_ts("9999-12-31T23:59:59.999999-00:00:01").is_err());
        // Zero HMS offset ignores its fraction per gh-152079, so this stays in range.
        assert_eq!(
            parse_iso_ts("9999-12-31T23:59:59.999999-00:00:00.000001"),
            Ok(253_402_300_800.0)
        );
    }

    #[test]
    fn enforces_leap_year_rules() {
        assert_eq!(parse_iso_ts("2020-02-29"), Ok(1_582_934_400.0));
        assert_eq!(parse_iso_ts("2000-02-29"), Ok(951_782_400.0));
        assert!(parse_iso_ts("1900-02-29").is_err());
        assert!(parse_iso_ts("2100-02-29").is_err());
    }

    #[test]
    fn parses_basic_and_hour_only_forms_matching_python() {
        assert_eq!(parse_iso_ts("20260102T030405Z"), Ok(1_767_323_045.0));
        assert_eq!(
            parse_iso_ts("20260102T030405+09:00"),
            Ok(1_767_290_645.0)
        );
        assert_eq!(parse_iso_ts("20260102T0304"), Ok(1_767_323_040.0));
        assert_eq!(parse_iso_ts("20260102"), Ok(1_767_312_000.0));
        assert_eq!(parse_iso_ts("2026-01-02T03Z"), Ok(1_767_322_800.0));
        assert_eq!(parse_iso_ts("2026-01-02T03"), Ok(1_767_322_800.0));
        assert_eq!(parse_iso_ts("2026-01-02T03:04Z"), Ok(1_767_323_040.0));
        // Fractions are accepted after the hour and minute as well.
        assert_eq!(parse_iso_ts("2026-01-02T03.5Z"), Ok(1_767_322_800.5));
        assert_eq!(parse_iso_ts("2026-01-02T03,5Z"), Ok(1_767_322_800.5));
        assert_eq!(parse_iso_ts("2026-01-02T03:04.5Z"), Ok(1_767_323_040.5));
        // 7+ digit fractions are truncated to microseconds, as in Python.
        let truncated = parse_iso_ts("2026-01-02T03:04:05.1234567Z").unwrap();
        assert!((truncated - 1_767_323_045.123456).abs() < 1e-6);
    }

    #[test]
    fn rejects_forms_not_accepted_by_both_engines() {
        // Python's fromisoformat accepts these, but they are not produced by
        // the writers and stay rejected (fail-closed) in both engines.
        assert!(parse_iso_ts("2026-W01-1").is_err());
        assert!(parse_iso_ts("2026W011").is_err());
        assert!(parse_iso_ts("2026-001").is_err());
        assert!(parse_iso_ts("2026001").is_err());
        assert!(parse_iso_ts("2026-01-02X03:04:05").is_err());
        assert!(parse_iso_ts("2026-1-02T03:04:05").is_err());
        assert!(parse_iso_ts("2026-01-02T03:0405").is_err());
        assert!(parse_iso_ts("10000-01-01T00:00:00Z").is_err());
        assert!(parse_iso_ts("2026-01-02T23:59:59+09:60").is_err());
        assert!(parse_iso_ts("2026-01-02T23:59:59+09:00:60").is_err());
        assert!(parse_iso_ts("2026-01-02T23:59:59+0960").is_err());
        assert!(parse_iso_ts("2026-01-02T23:59:59+090060").is_err());
        assert!(parse_iso_ts("9999-12-31T23:59:59-01:00").is_err());
        assert!(parse_iso_ts("9999-12-31T23:59:58.999999-00:00:01.500000").is_err());
        assert!(parse_iso_ts("0001-01-01T00:00:00+01:00").is_err());
        assert!(parse_iso_ts("0001-01-01T00:00:01.000000+00:00:01.500000").is_err());
        assert!(parse_iso_ts("2026-01-02\n").is_err());
    }

    #[test]
    fn parses_date_only_no_seconds_comma_fraction_truncation_and_naive_utc() {
        // Date only
        assert_eq!(parse_iso_ts("2023-11-14"), Ok(1_699_920_000.0));
        // Without seconds
        assert_eq!(parse_iso_ts("2023-11-14T22:13"), Ok(1_699_999_980.0));
        assert_eq!(parse_iso_ts("2023-11-14T22:13Z"), Ok(1_699_999_980.0));
        assert_eq!(parse_iso_ts("2023-11-14T22:13+09:00"), Ok(1_699_967_580.0));
        // Comma decimal separator
        assert_eq!(parse_iso_ts("1970-01-01T00:00:00,500000+00:00"), Ok(0.5));
        assert_eq!(parse_iso_ts("1970-01-01T00:00:30,5+00:00:30,5"), Ok(0.0));
        // 7+ digit fractions are truncated (not rounded) to microseconds
        assert_eq!(
            parse_iso_ts("1970-01-01T00:00:00.0000019+00:00"),
            Ok(0.000001)
        );
        // Naive timestamps are treated as UTC
        assert_eq!(parse_iso_ts("1970-01-01T00:00:00"), Ok(0.0));
        assert_eq!(parse_iso_ts("2023-11-14T22:13:20"), Ok(1_700_000_000.0));
    }

    #[test]
    fn avoids_double_rounding_beyond_2_pow_53_and_matches_python_timestamp() {
        let max_sub_ulp = parse_iso_ts("9999-12-31T23:59:59.999984Z").unwrap();
        assert_eq!(max_sub_ulp.to_bits(), 253_402_300_799.999_97_f64.to_bits());
        assert!(max_sub_ulp < 253_402_300_800.0);

        let min_plus_16us = parse_iso_ts("0001-01-01T00:00:00.000016Z").unwrap();
        assert_eq!(min_plus_16us.to_bits(), (-62_135_596_799.999_985_f64).to_bits());

        let pre_epoch_1us = parse_iso_ts("1969-12-31T23:59:59.999999Z").unwrap();
        assert_eq!(pre_epoch_1us.to_bits(), (-1e-6_f64).to_bits());

        let exact_1s_11656us = parse_iso_ts("1970-01-01T00:00:01.011656Z").unwrap();
        assert_eq!(exact_1s_11656us.to_bits(), 1.011_656_f64.to_bits());
    }
}
