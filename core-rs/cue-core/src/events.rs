//! C3: `parse_check_jsonl` equivalent.
//!
//! Validates a check process's stdout bytes and returns the verified event
//! sequence, or an error. Validation is fail-closed: every line is examined
//! and a single invalid line makes the whole stdout invalid, so no partial
//! event sequence can ever escape.

use std::collections::HashSet;
use std::fmt;

/// Mirrors `CHECK_STDOUT_LIMIT` in `app.py`: 64 KiB.
pub const CHECK_STDOUT_LIMIT: usize = 64 * 1024;

/// Mirrors `CHECK_EVENT_JSON_MAX_DEPTH` in `app.py`.
pub const CHECK_EVENT_JSON_MAX_DEPTH: usize = 256;

/// Mirrors CPython's default `sys.int_max_str_digits` (`4300`) for JSON integer literals.
pub const CHECK_EVENT_JSON_MAX_INT_DIGITS: usize = 4300;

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

        let trimmed_json = line.trim_start_matches(is_json_whitespace);
        if !trimmed_json.starts_with('{') {
            parse_non_object_json_value(line)
                .map_err(|()| ParseError::InvalidJson { line: line_no })?;
            return Err(ParseError::NotAnObject { line: line_no });
        }

        let parsed =
            parse_event_object_json(line).map_err(|()| ParseError::InvalidJson { line: line_no })?;

        let title = match parsed.title {
            None => {
                return Err(ParseError::MissingField {
                    line: line_no,
                    field: "title",
                });
            }
            Some(FieldValue::Str(ref s)) if valid_title(s) => s.clone(),
            Some(_) => return Err(ParseError::InvalidTitle { line: line_no }),
        };

        let body = match parsed.body {
            None => {
                return Err(ParseError::MissingField {
                    line: line_no,
                    field: "body",
                });
            }
            Some(FieldValue::Str(ref s)) if valid_body(s) => s.clone(),
            Some(_) => return Err(ParseError::InvalidBody { line: line_no }),
        };

        // An omitted key becomes the empty dedup_key. An explicit `null` is
        // not a string and is rejected, matching the `isinstance(key, str)`
        // check in `app.py`.
        let dedup_key = match parsed.key {
            None => String::new(),
            Some(FieldValue::Str(s)) if valid_key(&s) => s,
            Some(_) => return Err(ParseError::InvalidKey { line: line_no }),
        };

        if !seen.insert(dedup_key.clone()) {
            return Err(ParseError::DuplicateDedupKey { line: line_no });
        }

        events.push(CheckEvent {
            dedup_key,
            title,
            body,
        });
    }

    Ok(events)
}

fn is_json_whitespace(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\r' | '\n')
}

enum FieldValue {
    Str(String),
    NonString,
}

struct ParsedEventObject {
    title: Option<FieldValue>,
    body: Option<FieldValue>,
    key: Option<FieldValue>,
}

#[derive(Clone, Copy)]
enum TopField {
    Title,
    Body,
    Key,
}

#[derive(Clone, Copy)]
enum ContainerFrame {
    ObjectStart,
    ObjectNeedComma,
    ObjectNeedKey,
    ArrayStart,
    ArrayNeedComma,
    ArrayNeedValue,
}

struct IterativeJsonParser<'a> {
    bytes: &'a [u8],
    pos: usize,
    stack: Vec<ContainerFrame>,
    title: Option<FieldValue>,
    body: Option<FieldValue>,
    key: Option<FieldValue>,
}

impl<'a> IterativeJsonParser<'a> {
    fn new(input: &'a str) -> Self {
        Self {
            bytes: input.as_bytes(),
            pos: 0,
            stack: Vec::new(),
            title: None,
            body: None,
            key: None,
        }
    }

    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len()
            && matches!(self.bytes[self.pos], b' ' | b'\t' | b'\r' | b'\n')
        {
            self.pos += 1;
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn parse_hex4(&mut self) -> Result<u16, ()> {
        if self.pos + 4 > self.bytes.len() {
            return Err(());
        }
        let mut val = 0u16;
        for b in &self.bytes[self.pos..self.pos + 4] {
            let digit = match b {
                b'0'..=b'9' => (b - b'0') as u16,
                b'a'..=b'f' => (b - b'a' + 10) as u16,
                b'A'..=b'F' => (b - b'A' + 10) as u16,
                _ => return Err(()),
            };
            val = (val << 4) | digit;
        }
        self.pos += 4;
        Ok(val)
    }

    fn parse_string(&mut self, capture: bool) -> Result<Option<String>, ()> {
        if self.peek() != Some(b'"') {
            return Err(());
        }
        self.pos += 1;
        let mut out = if capture { Some(String::new()) } else { None };
        loop {
            if self.pos >= self.bytes.len() {
                return Err(());
            }
            let b = self.bytes[self.pos];
            if b == b'"' {
                self.pos += 1;
                return Ok(out);
            }
            if b < 0x20 {
                return Err(());
            }
            if b == b'\\' {
                self.pos += 1;
                if self.pos >= self.bytes.len() {
                    return Err(());
                }
                let esc = self.bytes[self.pos];
                match esc {
                    b'"' | b'\\' | b'/' => {
                        if let Some(ref mut s) = out {
                            s.push(esc as char);
                        }
                        self.pos += 1;
                    }
                    b'b' => {
                        if let Some(ref mut s) = out {
                            s.push('\u{0008}');
                        }
                        self.pos += 1;
                    }
                    b'f' => {
                        if let Some(ref mut s) = out {
                            s.push('\u{000c}');
                        }
                        self.pos += 1;
                    }
                    b'n' => {
                        if let Some(ref mut s) = out {
                            s.push('\n');
                        }
                        self.pos += 1;
                    }
                    b'r' => {
                        if let Some(ref mut s) = out {
                            s.push('\r');
                        }
                        self.pos += 1;
                    }
                    b't' => {
                        if let Some(ref mut s) = out {
                            s.push('\t');
                        }
                        self.pos += 1;
                    }
                    b'u' => {
                        self.pos += 1;
                        let code = self.parse_hex4()?;
                        if (0xD800..=0xDBFF).contains(&code) {
                            if self.pos + 6 > self.bytes.len()
                                || self.bytes[self.pos] != b'\\'
                                || self.bytes[self.pos + 1] != b'u'
                            {
                                return Err(());
                            }
                            self.pos += 2;
                            let low = self.parse_hex4()?;
                            if !(0xDC00..=0xDFFF).contains(&low) {
                                return Err(());
                            }
                            let cp = 0x10000
                                + ((u32::from(code) - 0xD800) << 10 | (u32::from(low) - 0xDC00));
                            let ch = char::from_u32(cp).ok_or(())?;
                            if let Some(ref mut s) = out {
                                s.push(ch);
                            }
                        } else if (0xDC00..=0xDFFF).contains(&code) {
                            return Err(());
                        } else {
                            let ch = char::from_u32(u32::from(code)).ok_or(())?;
                            if let Some(ref mut s) = out {
                                s.push(ch);
                            }
                        }
                    }
                    _ => return Err(()),
                }
            } else {
                let start = self.pos;
                while self.pos < self.bytes.len() {
                    let c = self.bytes[self.pos];
                    if c < 0x20 || c == b'"' || c == b'\\' {
                        break;
                    }
                    self.pos += 1;
                }
                if let Some(ref mut s) = out {
                    let chunk = std::str::from_utf8(&self.bytes[start..self.pos]).map_err(|_| ())?;
                    s.push_str(chunk);
                }
            }
        }
    }

    fn parse_number(&mut self) -> Result<(), ()> {
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        let mut int_digits: usize = match self.peek() {
            Some(b'0') => {
                self.pos += 1;
                1
            }
            Some(b'1'..=b'9') => {
                self.pos += 1;
                let mut count = 1;
                while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_digit() {
                    self.pos += 1;
                    count += 1;
                }
                count
            }
            _ => return Err(()),
        };
        let _ = &mut int_digits;
        let mut has_frac_or_exp = false;
        if self.peek() == Some(b'.') {
            has_frac_or_exp = true;
            self.pos += 1;
            let frac_start = self.pos;
            while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_digit() {
                self.pos += 1;
            }
            if self.pos == frac_start {
                return Err(());
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            has_frac_or_exp = true;
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            let exp_start = self.pos;
            while self.pos < self.bytes.len() && self.bytes[self.pos].is_ascii_digit() {
                self.pos += 1;
            }
            if self.pos == exp_start {
                return Err(());
            }
        }
        if !has_frac_or_exp && int_digits > CHECK_EVENT_JSON_MAX_INT_DIGITS {
            return Err(());
        }
        Ok(())
    }

    fn parse_literal(&mut self, lit: &[u8]) -> Result<(), ()> {
        if self.bytes[self.pos..].starts_with(lit) {
            self.pos += lit.len();
            Ok(())
        } else {
            Err(())
        }
    }

    fn push_container(&mut self, frame: ContainerFrame) -> Result<(), ()> {
        if self.stack.len() >= CHECK_EVENT_JSON_MAX_DEPTH {
            return Err(());
        }
        self.stack.push(frame);
        Ok(())
    }

    fn record_top_field(&mut self, field: Option<TopField>, value: FieldValue) {
        if let Some(f) = field {
            match f {
                TopField::Title => self.title = Some(value),
                TopField::Body => self.body = Some(value),
                TopField::Key => self.key = Some(value),
            }
        }
    }

    fn parse_or_push_value(&mut self, top_field: Option<TopField>) -> Result<(), ()> {
        match self.peek() {
            Some(b'{') => {
                self.pos += 1;
                self.record_top_field(top_field, FieldValue::NonString);
                self.push_container(ContainerFrame::ObjectStart)
            }
            Some(b'[') => {
                self.pos += 1;
                self.record_top_field(top_field, FieldValue::NonString);
                self.push_container(ContainerFrame::ArrayStart)
            }
            Some(b'"') => {
                let s = self.parse_string(top_field.is_some())?;
                if let Some(val) = s {
                    self.record_top_field(top_field, FieldValue::Str(val));
                }
                Ok(())
            }
            Some(b't') => {
                self.parse_literal(b"true")?;
                self.record_top_field(top_field, FieldValue::NonString);
                Ok(())
            }
            Some(b'f') => {
                self.parse_literal(b"false")?;
                self.record_top_field(top_field, FieldValue::NonString);
                Ok(())
            }
            Some(b'n') => {
                self.parse_literal(b"null")?;
                self.record_top_field(top_field, FieldValue::NonString);
                Ok(())
            }
            Some(b'-' | b'0'..=b'9') => {
                self.parse_number()?;
                self.record_top_field(top_field, FieldValue::NonString);
                Ok(())
            }
            _ => Err(()),
        }
    }

    fn run_containers(&mut self) -> Result<(), ()> {
        while let Some(&frame) = self.stack.last() {
            self.skip_ws();
            match frame {
                ContainerFrame::ObjectStart => {
                    if self.peek() == Some(b'}') {
                        self.pos += 1;
                        self.stack.pop();
                        continue;
                    }
                    let is_top = self.stack.len() == 1;
                    let key_opt = self.parse_string(is_top)?;
                    self.skip_ws();
                    if self.peek() != Some(b':') {
                        return Err(());
                    }
                    self.pos += 1;
                    if let Some(last) = self.stack.last_mut() {
                        *last = ContainerFrame::ObjectNeedComma;
                    }
                    self.skip_ws();
                    let top_field = if is_top {
                        match key_opt.as_deref() {
                            Some("title") => Some(TopField::Title),
                            Some("body") => Some(TopField::Body),
                            Some("key") => Some(TopField::Key),
                            _ => None,
                        }
                    } else {
                        None
                    };
                    self.parse_or_push_value(top_field)?;
                }
                ContainerFrame::ObjectNeedComma => match self.peek() {
                    Some(b'}') => {
                        self.pos += 1;
                        self.stack.pop();
                    }
                    Some(b',') => {
                        self.pos += 1;
                        if let Some(last) = self.stack.last_mut() {
                            *last = ContainerFrame::ObjectNeedKey;
                        }
                    }
                    _ => return Err(()),
                },
                ContainerFrame::ObjectNeedKey => {
                    let is_top = self.stack.len() == 1;
                    let key_opt = self.parse_string(is_top)?;
                    self.skip_ws();
                    if self.peek() != Some(b':') {
                        return Err(());
                    }
                    self.pos += 1;
                    if let Some(last) = self.stack.last_mut() {
                        *last = ContainerFrame::ObjectNeedComma;
                    }
                    self.skip_ws();
                    let top_field = if is_top {
                        match key_opt.as_deref() {
                            Some("title") => Some(TopField::Title),
                            Some("body") => Some(TopField::Body),
                            Some("key") => Some(TopField::Key),
                            _ => None,
                        }
                    } else {
                        None
                    };
                    self.parse_or_push_value(top_field)?;
                }
                ContainerFrame::ArrayStart => {
                    if self.peek() == Some(b']') {
                        self.pos += 1;
                        self.stack.pop();
                        continue;
                    }
                    if let Some(last) = self.stack.last_mut() {
                        *last = ContainerFrame::ArrayNeedComma;
                    }
                    self.parse_or_push_value(None)?;
                }
                ContainerFrame::ArrayNeedComma => match self.peek() {
                    Some(b']') => {
                        self.pos += 1;
                        self.stack.pop();
                    }
                    Some(b',') => {
                        self.pos += 1;
                        if let Some(last) = self.stack.last_mut() {
                            *last = ContainerFrame::ArrayNeedValue;
                        }
                    }
                    _ => return Err(()),
                },
                ContainerFrame::ArrayNeedValue => {
                    if let Some(last) = self.stack.last_mut() {
                        *last = ContainerFrame::ArrayNeedComma;
                    }
                    self.parse_or_push_value(None)?;
                }
            }
        }
        Ok(())
    }
}

fn parse_non_object_json_value(input: &str) -> Result<(), ()> {
    let mut parser = IterativeJsonParser::new(input);
    parser.skip_ws();
    parser.parse_or_push_value(None)?;
    parser.run_containers()?;
    parser.skip_ws();
    if parser.pos != parser.bytes.len() {
        return Err(());
    }
    Ok(())
}

fn parse_event_object_json(input: &str) -> Result<ParsedEventObject, ()> {
    let mut parser = IterativeJsonParser::new(input);
    parser.skip_ws();
    if parser.peek() != Some(b'{') {
        return Err(());
    }
    parser.pos += 1;
    parser.push_container(ContainerFrame::ObjectStart)?;
    parser.run_containers()?;
    parser.skip_ws();
    if parser.pos != parser.bytes.len() {
        return Err(());
    }
    Ok(ParsedEventObject {
        title: parser.title,
        body: parser.body,
        key: parser.key,
    })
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
    fn c3_accepts_serde_json_private_number_key_in_unknown_field_and_rejects_used_fields() {
        // M4: Unknown/ignored fields carrying `$serde_json::private::Number` are
        // treated as ordinary JSON objects (matching Python's `json.loads`), while
        // the same object in used fields (`title`/`body`/`key`) is rejected with
        // the corresponding field error rather than InvalidJson.
        for ok_line in [
            b"{\"title\":\"t\",\"body\":\"b\",\"extra\":{\"$serde_json::private::Number\":true}}\n".as_slice(),
            b"{\"title\":\"t\",\"body\":\"b\",\"extra\":{\"$serde_json::private::Number\":\"notnum\"}}\n".as_slice(),
            b"{\"title\":\"t\",\"body\":\"b\",\"extra\":{\"$serde_json::private::Number\":\"123\"}}\n".as_slice(),
        ] {
            let events = parse_check_jsonl(ok_line).unwrap();
            assert_eq!(events.len(), 1);
            assert_eq!(events[0].title, "t");
            assert_eq!(events[0].body, "b");
        }

        assert_eq!(
            parse_check_jsonl(b"{\"title\":{\"$serde_json::private::Number\":\"123\"},\"body\":\"b\"}\n"),
            Err(ParseError::InvalidTitle { line: 1 })
        );
        assert_eq!(
            parse_check_jsonl(b"{\"title\":{\"$serde_json::private::Number\":true},\"body\":\"b\"}\n"),
            Err(ParseError::InvalidTitle { line: 1 })
        );
        assert_eq!(
            parse_check_jsonl(b"{\"title\":\"t\",\"body\":{\"$serde_json::private::Number\":\"123\"}}\n"),
            Err(ParseError::InvalidBody { line: 1 })
        );
        assert_eq!(
            parse_check_jsonl(b"{\"title\":\"t\",\"body\":\"b\",\"key\":{\"$serde_json::private::Number\":\"123\"}}\n"),
            Err(ParseError::InvalidKey { line: 1 })
        );
        assert_eq!(
            parse_check_jsonl(b"{\"$serde_json::private::Number\":\"123\"}\n"),
            Err(ParseError::MissingField {
                line: 1,
                field: "title"
            })
        );
    }

    #[test]
    fn c3_nesting_depth_boundary_matches_python() {
        let deep_150 = format!(
            "{{\"key\":\"k-deep-150\",\"title\":\"t\",\"body\":\"b\",\"extra\":{}1{}}}\n",
            "[".repeat(150),
            "]".repeat(150),
        );
        let events_150 = parse_check_jsonl(deep_150.as_bytes()).unwrap();
        assert_eq!(events_150.len(), 1);
        assert_eq!(events_150[0].dedup_key, "k-deep-150");

        let exact_arr = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}1{}}}\n",
            "[".repeat(CHECK_EVENT_JSON_MAX_DEPTH - 1),
            "]".repeat(CHECK_EVENT_JSON_MAX_DEPTH - 1),
        );
        assert_eq!(parse_check_jsonl(exact_arr.as_bytes()).unwrap().len(), 1);

        let over_arr = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}1{}}}\n",
            "[".repeat(CHECK_EVENT_JSON_MAX_DEPTH),
            "]".repeat(CHECK_EVENT_JSON_MAX_DEPTH),
        );
        assert_eq!(
            parse_check_jsonl(over_arr.as_bytes()),
            Err(ParseError::InvalidJson { line: 1 })
        );

        let exact_obj = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}1{}}}\n",
            "{\"a\":".repeat(CHECK_EVENT_JSON_MAX_DEPTH - 1),
            "}".repeat(CHECK_EVENT_JSON_MAX_DEPTH - 1),
        );
        assert_eq!(parse_check_jsonl(exact_obj.as_bytes()).unwrap().len(), 1);

        let over_obj = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}1{}}}\n",
            "{\"a\":".repeat(CHECK_EVENT_JSON_MAX_DEPTH),
            "}".repeat(CHECK_EVENT_JSON_MAX_DEPTH),
        );
        assert_eq!(
            parse_check_jsonl(over_obj.as_bytes()),
            Err(ParseError::InvalidJson { line: 1 })
        );

        let root_arr_ok = format!(
            "{}1{}\n",
            "[".repeat(CHECK_EVENT_JSON_MAX_DEPTH),
            "]".repeat(CHECK_EVENT_JSON_MAX_DEPTH),
        );
        assert_eq!(
            parse_check_jsonl(root_arr_ok.as_bytes()),
            Err(ParseError::NotAnObject { line: 1 })
        );

        let root_arr_over = format!(
            "{}1{}\n",
            "[".repeat(CHECK_EVENT_JSON_MAX_DEPTH + 1),
            "]".repeat(CHECK_EVENT_JSON_MAX_DEPTH + 1),
        );
        assert_eq!(
            parse_check_jsonl(root_arr_over.as_bytes()),
            Err(ParseError::InvalidJson { line: 1 })
        );
    }

    #[test]
    fn c3_integer_digit_limit_matches_python_4300_boundary() {
        let exact_4300 = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}}}\n",
            "9".repeat(CHECK_EVENT_JSON_MAX_INT_DIGITS)
        );
        assert_eq!(parse_check_jsonl(exact_4300.as_bytes()).unwrap().len(), 1);

        let neg_4300 = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":-{}}}\n",
            "9".repeat(CHECK_EVENT_JSON_MAX_INT_DIGITS)
        );
        assert_eq!(parse_check_jsonl(neg_4300.as_bytes()).unwrap().len(), 1);

        let over_4301 = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}}}\n",
            "9".repeat(CHECK_EVENT_JSON_MAX_INT_DIGITS + 1)
        );
        assert_eq!(
            parse_check_jsonl(over_4301.as_bytes()),
            Err(ParseError::InvalidJson { line: 1 })
        );

        let neg_over_4301 = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":-{}}}\n",
            "9".repeat(CHECK_EVENT_JSON_MAX_INT_DIGITS + 1)
        );
        assert_eq!(
            parse_check_jsonl(neg_over_4301.as_bytes()),
            Err(ParseError::InvalidJson { line: 1 })
        );

        let frac_4301 = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}.0}}\n",
            "9".repeat(CHECK_EVENT_JSON_MAX_INT_DIGITS + 1)
        );
        assert_eq!(parse_check_jsonl(frac_4301.as_bytes()).unwrap().len(), 1);

        let exp_4301 = format!(
            "{{\"title\":\"t\",\"body\":\"b\",\"extra\":{}e0}}\n",
            "9".repeat(CHECK_EVENT_JSON_MAX_INT_DIGITS + 1)
        );
        assert_eq!(parse_check_jsonl(exp_4301.as_bytes()).unwrap().len(), 1);
    }
}
