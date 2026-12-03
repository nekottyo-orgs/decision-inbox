//! ISO-8601 timestamp parsing equivalent to `app.py::_parse_iso_ts`.
//!
//! The core does not read the clock. Callers pass `tick_started_ts` and row
//! values in; this module only converts the stored ISO strings to epoch
//! seconds (`f64`, matching Python's `datetime.timestamp()`).

use std::fmt;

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
/// Supports the forms produced by `datetime.isoformat()`:
/// `YYYY-MM-DD`, `YYYY-MM-DDTHH:MM`, `YYYY-MM-DDTHH:MM:SS`,
/// optional fractional seconds (`.` or `,`), and an optional `Z` or
/// `+HH:MM` / `+HHMM` / `+HH` offset. A missing offset is treated as UTC,
/// matching a naive `datetime.fromisoformat()` value interpreted in UTC by
/// the existing code.
pub fn parse_iso_ts(value: &str) -> Result<f64, TimestampError> {
    let err = || TimestampError {
        input: value.to_string(),
    };
    let bytes = value.as_bytes();
    if bytes.len() < 10 {
        return Err(err());
    }

    let year = parse_digits(&bytes[0..4]).ok_or_else(err)? as i64;
    if bytes[4] != b'-' || bytes[7] != b'-' {
        return Err(err());
    }
    let month = parse_digits(&bytes[5..7]).ok_or_else(err)?;
    let day = parse_digits(&bytes[8..10]).ok_or_else(err)?;
    if !(1..=12).contains(&month) || day < 1 || day > days_in_month(year, month) {
        return Err(err());
    }

    let mut index = 10;
    let mut hour = 0u32;
    let mut minute = 0u32;
    let mut second = 0u32;
    let mut micros = 0u32;
    let mut offset_seconds = 0i64;

    if index < bytes.len() {
        if !matches!(bytes[index], b'T' | b't' | b' ') {
            return Err(err());
        }
        index += 1;

        // HH:MM
        if index + 5 > bytes.len() || bytes[index + 2] != b':' {
            return Err(err());
        }
        hour = parse_digits(&bytes[index..index + 2]).ok_or_else(err)?;
        minute = parse_digits(&bytes[index + 3..index + 5]).ok_or_else(err)?;
        index += 5;

        // :SS
        if index < bytes.len() && bytes[index] == b':' {
            if index + 3 > bytes.len() {
                return Err(err());
            }
            second = parse_digits(&bytes[index + 1..index + 3]).ok_or_else(err)?;
            index += 3;
        }

        // .ffffff or ,ffffff
        if index < bytes.len() && (bytes[index] == b'.' || bytes[index] == b',') {
            index += 1;
            let start = index;
            while index < bytes.len() && bytes[index].is_ascii_digit() {
                index += 1;
            }
            if index == start {
                return Err(err());
            }
            let digits = &bytes[start..index];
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
            micros = value;
        }

        // Optional timezone offset.
        if index < bytes.len() {
            match bytes[index] {
                b'Z' | b'z' => {
                    index += 1;
                }
                sign @ (b'+' | b'-') => {
                    let negative = sign == b'-';
                    index += 1;
                    if index + 2 > bytes.len() {
                        return Err(err());
                    }
                    let offset_hour = parse_digits(&bytes[index..index + 2]).ok_or_else(err)? as i64;
                    index += 2;

                    let mut offset_minute = 0i64;
                    if index < bytes.len() && bytes[index] == b':' {
                        index += 1;
                        if index + 2 > bytes.len() {
                            return Err(err());
                        }
                        offset_minute =
                            parse_digits(&bytes[index..index + 2]).ok_or_else(err)? as i64;
                        index += 2;
                    } else if index < bytes.len() {
                        if index + 2 > bytes.len() {
                            return Err(err());
                        }
                        offset_minute =
                            parse_digits(&bytes[index..index + 2]).ok_or_else(err)? as i64;
                        index += 2;
                    }

                    if offset_hour > 23 || offset_minute > 59 {
                        return Err(err());
                    }
                    offset_seconds = (offset_hour * 3600 + offset_minute * 60) * if negative { -1 } else { 1 };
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
    Ok(days as f64 * 86_400.0 + seconds_of_day as f64 + micros as f64 / 1_000_000.0
        - offset_seconds as f64)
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
    }

    #[test]
    fn rejects_malformed_values() {
        assert!(parse_iso_ts("nope").is_err());
        assert!(parse_iso_ts("2023-13-01T00:00:00+00:00").is_err());
        assert!(parse_iso_ts("2023-02-29T00:00:00+00:00").is_err());
        assert!(parse_iso_ts("2023-11-14T24:00:00+00:00").is_err());
        assert!(parse_iso_ts("2023-11-14T22:13:20+99:00").is_err());
    }
}
