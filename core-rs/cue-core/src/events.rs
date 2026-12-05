//! C3: `parse_check_jsonl` equivalent.
//!
//! Validates a check process's stdout bytes and returns the verified event
//! sequence, or an error. Validation is fail-closed: every line is examined
//! and a single invalid line makes the whole stdout invalid, so no partial
//! event sequence can ever escape.

use std::collections::HashSet;
use std::fmt;

use serde_json::Value;

/// Mirrors `CHECK_STDOUT_LIMIT` in `app.py`: 64 KiB.
pub const CHECK_STDOUT_LIMIT: usize = 64 * 1024;

/// Mirrors the `1..=200` title length bound in `app.py`.
pub const CHECK_TITLE_MAX_CHARS: usize = 200;

/// Mirrors the `1..=200` key length bound in `app.py`.
pub const CHECK_KEY_MAX_CHARS: usize = 200;

/// A verified event line. `dedup_key` is the empty string when `key` was
/// omitted, matching `app.py`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CheckEvent {
    pub dedup_key: String,
    pub title: String,
    pub body: String,
}

/// Why a stdout byte sequence was rejected. All variants are terminal for the
/// whole run.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ParseError {
    StdoutTooLarge { len: usize, limit: usize },
    InvalidUtf8,
    InvalidJson { line: usize },
    NotAnObject { line: usize },
    MissingField { line: usize, field: &'static str },
    InvalidTitle { line: usize },
    InvalidBody { line: usize },
    InvalidKey { line: usize },
    DuplicateDedupKey { line: usize },
}

impl ParseError {
    /// Stable machine-readable code for the adapter contract.
    pub fn code(&self) -> &'static str {
        match self {
            ParseError::StdoutTooLarge { .. } => "stdout_too_large",
            ParseError::InvalidUtf8 => "invalid_stdout_utf8",
            ParseError::InvalidJson { .. } => "invalid_json",
            ParseError::NotAnObject { .. } => "not_an_object",
            ParseError::MissingField { .. } => "missing_field",
            ParseError::InvalidTitle { .. } => "invalid_title",
            ParseError::InvalidBody { .. } => "invalid_body",
            ParseError::InvalidKey { .. } => "invalid_key",
            ParseError::DuplicateDedupKey { .. } => "duplicate_dedup_key",
        }
    }
}

impl fmt::Display for ParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ParseError::StdoutTooLarge { len, limit } => {
                write!(f, "stdout is {len} bytes, limit is {limit}")
            }
            ParseError::InvalidUtf8 => write!(f, "stdout is not valid UTF-8"),
            ParseError::InvalidJson { line } => write!(f, "line {line} is not valid JSON"),
            ParseError::NotAnObject { line } => {
                write!(f, "line {line} is not a JSON object")
            }
            ParseError::MissingField { line, field } => {
                write!(f, "line {line} is missing required field {field:?}")
            }
            ParseError::InvalidTitle { line } => write!(f, "line {line} has an invalid title"),
            ParseError::InvalidBody { line } => write!(f, "line {line} has an invalid body"),
            ParseError::InvalidKey { line } => write!(f, "line {line} has an invalid key"),
            ParseError::DuplicateDedupKey { line } => {
                write!(f, "line {line} repeats a dedup_key seen earlier in the run")
            }
        }
    }
}

impl std::error::Error for ParseError {}

/// Parse and validate check stdout.
///
/// Lines are split on `\n`; a trailing `\r` is removed and blank or
/// whitespace-only lines are skipped, mirroring `parse_check_jsonl`.
pub fn parse_check_jsonl(raw_stdout: &[u8]) -> Result<Vec<CheckEvent>, ParseError> {
    if raw_stdout.len() > CHECK_STDOUT_LIMIT {
        return Err(ParseError::StdoutTooLarge {
            len: raw_stdout.len(),
            limit: CHECK_STDOUT_LIMIT,
        });
    }
    let text = std::str::from_utf8(raw_stdout).map_err(|_| ParseError::InvalidUtf8)?;

    let mut events: Vec<CheckEvent> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();

    for (index, raw_line) in text.split('\n').enumerate() {
        let line_no = index + 1;
        let line = raw_line.trim_end_matches('\r');
        if line.chars().all(is_python_whitespace) {
            continue;
        }

        let value: Value =
            serde_json::from_str(line).map_err(|_| ParseError::InvalidJson { line: line_no })?;
        let object = value
            .as_object()
            .ok_or(ParseError::NotAnObject { line: line_no })?;

        let title = object
            .get("title")
            .ok_or(ParseError::MissingField {
                line: line_no,
                field: "title",
            })?
            .as_str()
            .ok_or(ParseError::InvalidTitle { line: line_no })?;
        if !valid_title(title) {
            return Err(ParseError::InvalidTitle { line: line_no });
        }

        let body = object
            .get("body")
            .ok_or(ParseError::MissingField {
                line: line_no,
                field: "body",
            })?
            .as_str()
            .ok_or(ParseError::InvalidBody { line: line_no })?;
        if !valid_body(body) {
            return Err(ParseError::InvalidBody { line: line_no });
        }

        // An omitted key becomes the empty dedup_key. An explicit `null` is
        // not a string and is rejected, matching the `isinstance(key, str)`
        // check in `app.py`.
        let dedup_key = match object.get("key") {
            None => String::new(),
            Some(value) => {
                let key = value
                    .as_str()
                    .ok_or(ParseError::InvalidKey { line: line_no })?;
                if !valid_key(key) {
                    return Err(ParseError::InvalidKey { line: line_no });
                }
                key.to_string()
            }
        };

        if !seen.insert(dedup_key.clone()) {
            return Err(ParseError::DuplicateDedupKey { line: line_no });
        }

        events.push(CheckEvent {
            dedup_key,
            title: title.to_string(),
            body: body.to_string(),
        });
    }

    Ok(events)
}

/// Python's `str.strip()` treats U+001C..U+001F as whitespace in addition to
/// the Unicode `White_Space` characters recognised by Rust's `is_whitespace`.
pub(crate) fn is_python_whitespace(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Title: 1..=200 Unicode code points, no NUL.
///
/// Python's `len()` counts code points, which matches `chars().count()`.
/// Surrogates cannot appear in a Rust `String`; a lone surrogate in JSON
/// input is rejected by the JSON parser before it reaches this function.
pub(crate) fn valid_title(title: &str) -> bool {
    let count = title.chars().count();
    (1..=CHECK_TITLE_MAX_CHARS).contains(&count) && !title.contains('\0')
}

/// Body: any string. Surrogates are already impossible in a Rust `String`.
fn valid_body(_body: &str) -> bool {
    true
}

/// Key: `^[A-Za-z0-9._/-]{1,200}$`.
pub(crate) fn valid_key(key: &str) -> bool {
    let count = key.chars().count();
    (1..=CHECK_KEY_MAX_CHARS).contains(&count)
        && key.chars().all(|c| {
            c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '/' | '-')
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn title_of(n: usize) -> String {
        "t".repeat(n)
    }

    fn line(title: &str, body: &str, key: Option<&str>) -> String {
        match key {
            Some(key) => serde_json::json!({
                "key": key,
                "title": title,
                "body": body,
            })
            .to_string(),
            None => serde_json::json!({
                "title": title,
                "body": body,
            })
            .to_string(),
        }
    }

    // Source: tests/test_checks.py
    //   test_jsonl_validation_and_failed_output_creates_zero_tasks
    #[test]
    fn c3_accepts_well_formed_lines_and_ignores_unknown_fields() {
        let stdout = concat!(
            "{\"key\":\"a\",\"title\":\"one\",\"body\":\"b1\"}\n",
            "\n",
            "   \n",
            "{\"title\":\"two\",\"body\":\"b2\",\"extra\":{\"nested\":[1,2,3]}}\r\n",
        );
        let events = parse_check_jsonl(stdout.as_bytes()).unwrap();
        assert_eq!(events.len(), 2);
        assert_eq!(events[0].dedup_key, "a");
        assert_eq!(events[1].dedup_key, "");
        assert_eq!(events[1].title, "two");
    }

    // Boundary: title is counted in Unicode code points, not bytes.
    #[test]
    fn c3_title_length_200_ok_201_invalid() {
        let ok = line(&title_of(200), "b", None);
        assert_eq!(parse_check_jsonl(ok.as_bytes()).unwrap().len(), 1);

        let too_long = line(&title_of(201), "b", None);
        assert_eq!(
            parse_check_jsonl(too_long.as_bytes()),
            Err(ParseError::InvalidTitle { line: 1 })
        );

        let multibyte_ok = line(&"あ".repeat(200), "b", None);
        assert_eq!(parse_check_jsonl(multibyte_ok.as_bytes()).unwrap().len(), 1);
        let multibyte_bad = line(&"あ".repeat(201), "b", None);
        assert_eq!(
            parse_check_jsonl(multibyte_bad.as_bytes()),
            Err(ParseError::InvalidTitle { line: 1 })
        );
    }

    #[test]
    fn c3_title_rejects_empty_and_nul() {
        assert_eq!(
            parse_check_jsonl(line("", "b", None).as_bytes()),
            Err(ParseError::InvalidTitle { line: 1 })
        );
        let nul_title = "{\"title\":\"a\\u0000b\",\"body\":\"b\"}";
        assert_eq!(
            parse_check_jsonl(nul_title.as_bytes()),
            Err(ParseError::InvalidTitle { line: 1 })
        );
    }

    // Boundary: key length and charset.
    #[test]
    fn c3_key_length_200_ok_201_invalid_and_charset() {
        let ok_key = "k".repeat(200);
        let ok = line("t", "b", Some(&ok_key));
        assert_eq!(parse_check_jsonl(ok.as_bytes()).unwrap()[0].dedup_key, ok_key);

        let too_long = "k".repeat(201);
        let bad = line("t", "b", Some(&too_long));
        assert_eq!(
            parse_check_jsonl(bad.as_bytes()),
            Err(ParseError::InvalidKey { line: 1 })
        );

        for bad_key in ["has space", "a:b", "a\\b", "日本語", ""] {
            let doc = line("t", "b", Some(bad_key));
            assert_eq!(
                parse_check_jsonl(doc.as_bytes()),
                Err(ParseError::InvalidKey { line: 1 }),
                "key {bad_key:?} should be rejected"
            );
        }

        let allowed = line("t", "b", Some("Az09._/-"));
        assert_eq!(parse_check_jsonl(allowed.as_bytes()).unwrap().len(), 1);
    }

    // Source: test_jsonl_validation... / dedup contract.
    #[test]
    fn c3_two_omitted_keys_are_a_duplicate() {
        let stdout = format!("{}\n{}\n", line("a", "b", None), line("c", "d", None));
        assert_eq!(
            parse_check_jsonl(stdout.as_bytes()),
            Err(ParseError::DuplicateDedupKey { line: 2 })
        );
    }

    #[test]
    fn c3_duplicate_key_is_invalid_even_with_different_content() {
        let stdout = format!(
            "{}\n{}\n",
            line("a", "b", Some("same")),
            line("c", "d", Some("same"))
        );
        assert_eq!(
            parse_check_jsonl(stdout.as_bytes()),
            Err(ParseError::DuplicateDedupKey { line: 2 })
        );
    }

    #[test]
    fn c3_duplicate_json_object_key_is_last_wins_like_python() {
        // Python's json.loads keeps the last value for a repeated object key.
        let stdout = "{\"title\":\"first\",\"title\":\"last\",\"body\":\"b\"}";
        let events = parse_check_jsonl(stdout.as_bytes()).unwrap();
        assert_eq!(events[0].title, "last");
    }

    #[test]
    fn c3_duplicate_key_with_lone_surrogate_in_overwritten_value_is_rejected() {
        // Python's json.loads accepts this: the later "valid" title wins and
        // the overwritten lone surrogate never reaches validation. serde_json
        // rejects the surrogate before last-wins applies, so Rust fails closed.
        let stdout = b"{\"title\":\"\\ud800\",\"title\":\"valid\",\"body\":\"b\"}\n";
        assert_eq!(
            parse_check_jsonl(stdout),
            Err(ParseError::InvalidJson { line: 1 })
        );
    }

    #[test]
    fn c3_empty_or_whitespace_only_stdout_is_valid_and_empty() {
        assert_eq!(parse_check_jsonl(b""), Ok(vec![]));
        assert_eq!(parse_check_jsonl(b"\n \n\t\r\n \t"), Ok(vec![]));
        // Python's str.strip() also treats U+001C..U+001F as whitespace.
        assert_eq!(
            parse_check_jsonl(b"\x1c\x1d\x1e\x1f\n"),
            Ok(vec![])
        );
    }

    #[test]
    fn c3_ignored_out_of_range_number_is_accepted() {
        // Python ignores unknown fields, so an out-of-f64-range number must
        // not reject an otherwise valid line.
        let stdout = b"{\"title\":\"t\",\"body\":\"b\",\"extra\":1e400}\n";
        let events = parse_check_jsonl(stdout).unwrap();
        assert_eq!(events.len(), 1);
    }

    #[test]
    fn c3_non_json_and_non_object_lines_are_invalid() {
        assert_eq!(
            parse_check_jsonl(b"not json\n"),
            Err(ParseError::InvalidJson { line: 1 })
        );
        assert_eq!(
            parse_check_jsonl(b"[1,2,3]\n"),
            Err(ParseError::NotAnObject { line: 1 })
        );
        assert_eq!(
            parse_check_jsonl(b"\"str\"\n"),
            Err(ParseError::NotAnObject { line: 1 })
        );
    }

    #[test]
    fn c3_missing_or_wrong_typed_fields_are_invalid() {
        assert_eq!(
            parse_check_jsonl(b"{\"body\":\"b\"}\n"),
            Err(ParseError::MissingField {
                line: 1,
                field: "title"
            })
        );
        assert_eq!(
            parse_check_jsonl(b"{\"title\":\"t\"}\n"),
            Err(ParseError::MissingField {
                line: 1,
                field: "body"
            })
        );
        assert_eq!(
            parse_check_jsonl(b"{\"title\":1,\"body\":\"b\"}\n"),
            Err(ParseError::InvalidTitle { line: 1 })
        );
        assert_eq!(
            parse_check_jsonl(b"{\"title\":\"t\",\"body\":1}\n"),
            Err(ParseError::InvalidBody { line: 1 })
        );
        assert_eq!(
            parse_check_jsonl(b"{\"title\":\"t\",\"body\":\"b\",\"key\":null}\n"),
            Err(ParseError::InvalidKey { line: 1 })
        );
    }

    // The current Python code explicitly rejects lone surrogates because
    // json.loads accepts them. serde_json refuses them at parse time, which
    // still makes the whole stdout invalid (fail-closed).
    #[test]
    fn c3_surrogate_escape_is_rejected() {
        let stdout = b"{\"title\":\"\\ud800\",\"body\":\"b\"}\n";
        assert_eq!(
            parse_check_jsonl(stdout),
            Err(ParseError::InvalidJson { line: 1 })
        );
        let body_surrogate = b"{\"title\":\"t\",\"body\":\"\\udfff\"}\n";
        assert_eq!(
            parse_check_jsonl(body_surrogate),
            Err(ParseError::InvalidJson { line: 1 })
        );
    }

    #[test]
    fn c3_fail_closed_after_a_valid_line() {
        let stdout = format!("{}\nnot json\n", line("ok", "b", None));
        assert!(parse_check_jsonl(stdout.as_bytes()).is_err());
    }

    #[test]
    fn c3_invalid_utf8_is_rejected() {
        assert_eq!(
            parse_check_jsonl(&[0xff, 0xfe, b'\n']),
            Err(ParseError::InvalidUtf8)
        );
    }

    #[test]
    fn c3_stdout_byte_limit_is_64_kib() {
        let too_large = vec![b'a'; CHECK_STDOUT_LIMIT + 1];
        assert_eq!(
            parse_check_jsonl(&too_large),
            Err(ParseError::StdoutTooLarge {
                len: CHECK_STDOUT_LIMIT + 1,
                limit: CHECK_STDOUT_LIMIT,
            })
        );

        // Exactly CHECK_STDOUT_LIMIT (65536 bytes) must be accepted.
        let prefix = b"{\"title\":\"t\",\"body\":\"";
        let suffix = b"\"}\n";
        let body_len = CHECK_STDOUT_LIMIT - prefix.len() - suffix.len();
        let mut exact = Vec::with_capacity(CHECK_STDOUT_LIMIT);
        exact.extend_from_slice(prefix);
        exact.resize(prefix.len() + body_len, b'b');
        exact.extend_from_slice(suffix);
        assert_eq!(exact.len(), CHECK_STDOUT_LIMIT);
        let events = parse_check_jsonl(&exact).unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].body.len(), body_len);
    }

    #[test]
    fn c3_body_allows_empty_and_nul() {
        let empty_body = b"{\"title\":\"t\",\"body\":\"\"}\n";
        let events = parse_check_jsonl(empty_body).unwrap();
        assert_eq!(events[0].body, "");

        let nul_body = b"{\"title\":\"t\",\"body\":\"a\\u0000b\"}\n";
        let events = parse_check_jsonl(nul_body).unwrap();
        assert_eq!(events[0].body, "a\0b");
    }

    #[test]
    fn c3_rejects_nan_and_infinity_constants() {
        for bad in [
            b"{\"title\":\"t\",\"body\":\"b\",\"extra\":NaN}\n".as_slice(),
            b"{\"title\":\"t\",\"body\":\"b\",\"extra\":Infinity}\n".as_slice(),
            b"{\"title\":\"t\",\"body\":\"b\",\"extra\":-Infinity}\n".as_slice(),
        ] {
            assert_eq!(
                parse_check_jsonl(bad),
                Err(ParseError::InvalidJson { line: 1 })
            );
        }
    }

    #[test]
    fn c3_rejects_serde_json_private_number_key_in_unknown_field() {
        // Known fail-closed difference with serde_json's arbitrary_precision:
        // objects using the internal `$serde_json::private::Number` key in
        // unknown fields trigger special-key deserialisation and are rejected as
        // InvalidJson when the value is not a valid number string (e.g., bool
        // or non-numeric string).
        for bad in [
            b"{\"title\":\"t\",\"body\":\"b\",\"extra\":{\"$serde_json::private::Number\":true}}\n".as_slice(),
            b"{\"title\":\"t\",\"body\":\"b\",\"extra\":{\"$serde_json::private::Number\":\"notnum\"}}\n".as_slice(),
        ] {
            assert_eq!(
                parse_check_jsonl(bad),
                Err(ParseError::InvalidJson { line: 1 })
            );
        }
    }
}
