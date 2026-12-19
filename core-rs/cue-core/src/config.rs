//! C1 (part 1): Pure checks configuration validation policy.
//!
//! Mirrors `app.py::parse_task_stagnation_config` and the pure policy/validation
//! portion of `app.py::load_and_validate_checks_config`.
//!
//! File I/O, TOML parsing, git checkout checks, and `realpath`/`isfile` syscalls
//! stay in the glue layer; this module validates parsed snapshot data and
//! glue-resolved command targets fail-closed.

use std::collections::{BTreeMap, HashSet};
use std::fmt;
use std::path::Path;

use crate::events::is_python_whitespace;

/// Mirrors `CHECK_MAX_TIMEOUT_SEC` in `app.py`.
pub const CHECK_MAX_TIMEOUT_SEC: f64 = 180.0;

/// Mirrors `CHECK_MAX_FAULT_THRESHOLD` in `app.py` (`(1 << 63) - 1`).
pub const CHECK_MAX_FAULT_THRESHOLD: i64 = i64::MAX;

/// Mirrors `CHECK_DEFAULT_FAULT_THRESHOLD` in `app.py`.
pub const CHECK_DEFAULT_FAULT_THRESHOLD: i64 = 3;

/// Mirrors `CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC` in `app.py`.
pub const CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC: i64 = 7200;

/// Mirrors `CHECK_STAGNATION_MAX_THRESHOLD_SEC` in `app.py` (`(1 << 63) - 1`).
pub const CHECK_STAGNATION_MAX_THRESHOLD_SEC: i64 = i64::MAX;

/// Allowed keys on each `[[checks]]` entry (`app.py::CHECK_ALLOWED_KEYS`).
pub const CHECK_ALLOWED_KEYS: [&str; 8] = [
    "name",
    "interval",
    "command",
    "timeout",
    "skill",
    "env",
    "fault_threshold",
    "enabled",
];

/// Allowed keys on `[task_stagnation]` (`app.py::CHECK_STAGNATION_ALLOWED_KEYS`).
pub const CHECK_STAGNATION_ALLOWED_KEYS: [&str; 4] = [
    "enabled",
    "threshold_seconds",
    "active_threshold_seconds",
    "renotify_seconds",
];

/// Allowed keys on `[core_engine]` (`app.py::CORE_ENGINE_KEYS`).
pub const CORE_ENGINE_ALLOWED_KEYS: [&str; 7] =
    ["c1", "c2", "c3", "c4_c8", "c10", "c11", "c12"];

/// Allowed engine values in `[core_engine]` (`app.py::CORE_ENGINE_VALUES`).
pub const CORE_ENGINE_ALLOWED_VALUES: [&str; 2] = ["python", "rust"];

/// Allowed top-level keys in `checks.toml`.
pub const TOP_LEVEL_ALLOWED_KEYS: [&str; 3] = ["checks", "task_stagnation", "core_engine"];

/// Pure snapshot value tree representing a parsed `checks.toml` document.
///
/// Separating `Int`, `Uint`, and `Float` preserves Python's strict distinction
/// between integers (`fault_threshold`, `threshold_seconds`) and floats
/// (`3.0` is rejected for integer fields), as well as rejecting `1 << 63`.
#[derive(Debug, Clone, PartialEq)]
pub enum ConfigValue {
    Null,
    Bool(bool),
    Int(i64),
    Uint(u64),
    Float(f64),
    String(String),
    Array(Vec<ConfigValue>),
    Table(BTreeMap<String, ConfigValue>),
}

impl ConfigValue {
    fn as_table(&self) -> Option<&BTreeMap<String, ConfigValue>> {
        match self {
            ConfigValue::Table(map) => Some(map),
            _ => None,
        }
    }

    fn as_array(&self) -> Option<&[ConfigValue]> {
        match self {
            ConfigValue::Array(items) => Some(items),
            _ => None,
        }
    }

    fn as_bool(&self) -> Option<bool> {
        match self {
            ConfigValue::Bool(b) => Some(*b),
            _ => None,
        }
    }

    fn as_i64_strict(&self) -> Option<i64> {
        match self {
            ConfigValue::Int(v) => Some(*v),
            ConfigValue::Uint(v) => i64::try_from(*v).ok(),
            _ => None,
        }
    }

    fn as_finite_f64(&self) -> Option<f64> {
        let value = match self {
            ConfigValue::Int(v) => *v as f64,
            ConfigValue::Uint(v) => *v as f64,
            ConfigValue::Float(v) => *v,
            _ => return None,
        };
        if value.is_finite() {
            Some(value)
        } else {
            None
        }
    }

    fn as_str(&self) -> Option<&str> {
        match self {
            ConfigValue::String(s) => Some(s.as_str()),
            _ => None,
        }
    }
}

/// Glue-resolved target information for a single `cmd_path`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ResolvedCommandTarget {
    pub real_path: String,
    pub is_file: bool,
}

/// Snapshot of checkout root and glue-resolved command targets.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommandResolutionContext {
    pub checkout_root: String,
    pub resolved_commands: BTreeMap<String, ResolvedCommandTarget>,
}

/// Validated `[task_stagnation]` configuration (`app.py::parse_task_stagnation_config`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TaskStagnationConfig {
    pub enabled: bool,
    pub threshold_seconds: i64,
    pub active_threshold_seconds: i64,
    pub renotify_seconds: i64,
}

impl Default for TaskStagnationConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            threshold_seconds: CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC,
            active_threshold_seconds: CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC,
            renotify_seconds: CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC,
        }
    }
}

/// Validated `[core_engine]` configuration (`app.py::parse_core_engine_config`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CoreEngineConfig {
    pub c1: String,
    pub c2: String,
    pub c3: String,
    pub c4_c8: String,
    pub c10: String,
    pub c11: String,
    pub c12: String,
}

impl Default for CoreEngineConfig {
    fn default() -> Self {
        Self {
            c1: "python".to_string(),
            c2: "python".to_string(),
            c3: "python".to_string(),
            c4_c8: "python".to_string(),
            c10: "python".to_string(),
            c11: "python".to_string(),
            c12: "python".to_string(),
        }
    }
}

/// Validated single `[[checks]]` entry matching `app.py::load_and_validate_checks_config`.
#[derive(Debug, Clone, PartialEq)]
pub struct ValidatedCheck {
    pub name: String,
    pub interval: f64,
    pub command: String,
    pub command_identity: String,
    pub argv: Vec<String>,
    pub timeout: f64,
    pub skill: String,
    pub env: BTreeMap<String, String>,
    pub fault_threshold: i64,
    pub enabled: bool,
    pub toml_order: i64,
}

/// Complete validated configuration output for C1.
#[derive(Debug, Clone, PartialEq)]
pub struct ValidatedChecksConfig {
    pub checks: Vec<ValidatedCheck>,
    pub task_stagnation: TaskStagnationConfig,
    pub core_engine: CoreEngineConfig,
}

/// Policy rejection reasons for C1 configuration validation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ConfigError {
    InvalidCheckoutRoot,
    TopLevelNotATable,
    UnknownTopLevelKey { keys: Vec<String> },
    InvalidChecksField,
    TaskStagnationNotATable,
    UnknownTaskStagnationKey { keys: Vec<String> },
    InvalidTaskStagnationEnabled,
    InvalidTaskStagnationThreshold,
    InvalidTaskStagnationActiveThreshold,
    InvalidTaskStagnationRenotify,
    CoreEngineNotATable,
    UnknownCoreEngineKey { keys: Vec<String> },
    InvalidCoreEngineValue { key: String },
    CheckNotATable { index: usize },
    UnknownCheckKey { index: usize, keys: Vec<String> },
    InvalidCheckName {
        index: usize,
        rejected_char: Option<char>,
    },
    DuplicateCheckName { index: usize, name: String },
    InvalidTimeout { index: usize, name: String },
    InvalidInterval { index: usize, name: String },
    InvalidFaultThreshold { index: usize, name: String },
    InvalidSkill {
        index: usize,
        name: String,
        rejected_char: Option<char>,
    },
    InvalidEnabled { index: usize, name: String },
    InvalidEnv { index: usize, name: String },
    InvalidCommand { index: usize, name: String },
    UnresolvedCommand { index: usize, name: String, command: String },
    InvalidResolvedCommandPath { index: usize, name: String, command: String },
    CommandOutsideCheckout { index: usize, name: String, command: String },
    CommandNotFound { index: usize, name: String, command: String },
}

impl ConfigError {
    /// Stable machine-readable error code for the adapter contract.
    pub fn code(&self) -> &'static str {
        match self {
            ConfigError::InvalidCheckoutRoot => "invalid_checkout_root",
            ConfigError::TopLevelNotATable => "top_level_not_a_table",
            ConfigError::UnknownTopLevelKey { .. } => "unknown_top_level_key",
            ConfigError::InvalidChecksField => "invalid_checks",
            ConfigError::TaskStagnationNotATable => "invalid_task_stagnation",
            ConfigError::UnknownTaskStagnationKey { .. } => "unknown_task_stagnation_key",
            ConfigError::InvalidTaskStagnationEnabled => "invalid_task_stagnation_enabled",
            ConfigError::InvalidTaskStagnationThreshold => "invalid_task_stagnation_threshold",
            ConfigError::InvalidTaskStagnationActiveThreshold => {
                "invalid_task_stagnation_active_threshold"
            }
            ConfigError::InvalidTaskStagnationRenotify => "invalid_task_stagnation_renotify",
            ConfigError::CoreEngineNotATable => "invalid_core_engine",
            ConfigError::UnknownCoreEngineKey { .. } => "unknown_core_engine_key",
            ConfigError::InvalidCoreEngineValue { .. } => "invalid_core_engine_value",
            ConfigError::CheckNotATable { .. } => "check_not_a_table",
            ConfigError::UnknownCheckKey { .. } => "unknown_check_key",
            ConfigError::InvalidCheckName { .. } => "invalid_check_name",
            ConfigError::DuplicateCheckName { .. } => "duplicate_check_name",
            ConfigError::InvalidTimeout { .. } => "invalid_timeout",
            ConfigError::InvalidInterval { .. } => "invalid_interval",
            ConfigError::InvalidFaultThreshold { .. } => "invalid_fault_threshold",
            ConfigError::InvalidSkill { .. } => "invalid_skill",
            ConfigError::InvalidEnabled { .. } => "invalid_enabled",
            ConfigError::InvalidEnv { .. } => "invalid_env",
            ConfigError::InvalidCommand { .. } => "invalid_command",
            ConfigError::UnresolvedCommand { .. } => "unresolved_command",
            ConfigError::InvalidResolvedCommandPath { .. } => "invalid_resolved_command_path",
            ConfigError::CommandOutsideCheckout { .. } => "command_outside_checkout",
            ConfigError::CommandNotFound { .. } => "command_not_found",
        }
    }
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ConfigError::InvalidCheckoutRoot => {
                write!(f, "checkout_root must be a clean absolute path without '.' or '..'")
            }
            ConfigError::TopLevelNotATable => {
                write!(f, "checks.toml top-level value must be a table")
            }
            ConfigError::UnknownTopLevelKey { keys } => {
                write!(f, "unknown top-level keys in checks.toml: {}", keys.join(", "))
            }
            ConfigError::InvalidChecksField => {
                write!(f, "checks.toml must define a [[checks]] array")
            }
            ConfigError::TaskStagnationNotATable => {
                write!(f, "checks.toml task_stagnation must be a table")
            }
            ConfigError::UnknownTaskStagnationKey { keys } => {
                write!(f, "unknown keys in task_stagnation: {}", keys.join(", "))
            }
            ConfigError::InvalidTaskStagnationEnabled => {
                write!(f, "task_stagnation.enabled must be a boolean")
            }
            ConfigError::InvalidTaskStagnationThreshold => write!(
                f,
                "task_stagnation.threshold_seconds must be an integer in 1..={CHECK_STAGNATION_MAX_THRESHOLD_SEC}"
            ),
            ConfigError::InvalidTaskStagnationActiveThreshold => write!(
                f,
                "task_stagnation.active_threshold_seconds must be an integer in 1..={CHECK_STAGNATION_MAX_THRESHOLD_SEC}"
            ),
            ConfigError::InvalidTaskStagnationRenotify => write!(
                f,
                "task_stagnation.renotify_seconds must be an integer in 1..={CHECK_STAGNATION_MAX_THRESHOLD_SEC}"
            ),
            ConfigError::CoreEngineNotATable => {
                write!(f, "checks.toml core_engine must be a table")
            }
            ConfigError::UnknownCoreEngineKey { keys } => {
                write!(f, "unknown keys in core_engine: {}", keys.join(", "))
            }
            ConfigError::InvalidCoreEngineValue { key } => {
                write!(f, "core_engine.{key} must be \"python\" or \"rust\"")
            }
            ConfigError::CheckNotATable { index } => {
                write!(f, "checks[{index}] must be a table")
            }
            ConfigError::UnknownCheckKey { index, keys } => {
                write!(f, "checks[{index}] has unknown keys: {}", keys.join(", "))
            }
            ConfigError::InvalidCheckName {
                index,
                rejected_char,
            } => write_config_text_error(f, &format!("checks[{index}].name"), *rejected_char),
            ConfigError::DuplicateCheckName { index, name } => {
                write!(f, "checks[{index}] duplicates check name {name:?}")
            }
            ConfigError::InvalidTimeout { index, name } => write!(
                f,
                "check {name:?} (index {index}) timeout must satisfy 0 < timeout <= {CHECK_MAX_TIMEOUT_SEC}"
            ),
            ConfigError::InvalidInterval { index, name } => {
                write!(f, "check {name:?} (index {index}) interval must be a finite positive number")
            }
            ConfigError::InvalidFaultThreshold { index, name } => write!(
                f,
                "check {name:?} (index {index}) fault_threshold must be an integer in 1..={CHECK_MAX_FAULT_THRESHOLD}"
            ),
            ConfigError::InvalidSkill {
                index,
                name,
                rejected_char,
            } => write_config_text_error(
                f,
                &format!("check {name:?} (index {index}) skill"),
                *rejected_char,
            ),
            ConfigError::InvalidEnabled { index, name } => {
                write!(f, "check {name:?} (index {index}) enabled must be a boolean")
            }
            ConfigError::InvalidEnv { index, name } => {
                write!(f, "check {name:?} (index {index}) env must be a table of valid keys and string values")
            }
            ConfigError::InvalidCommand { index, name } => {
                write!(f, "check {name:?} (index {index}) command must be a non-empty string or non-empty string array without NUL")
            }
            ConfigError::UnresolvedCommand { index, name, command } => {
                write!(f, "check {name:?} (index {index}) command {command:?} is missing from resolved_commands")
            }
            ConfigError::InvalidResolvedCommandPath { index, name, command } => {
                write!(f, "check {name:?} (index {index}) resolved path for {command:?} is not a clean absolute path")
            }
            ConfigError::CommandOutsideCheckout { index, name, command } => {
                write!(f, "check {name:?} (index {index}) command {command:?} must resolve strictly inside checkout_root")
            }
            ConfigError::CommandNotFound { index, name, command } => {
                write!(f, "check {name:?} (index {index}) command file not found: {command:?}")
            }
        }
    }
}

impl std::error::Error for ConfigError {}

/// Validate `[task_stagnation]` section (`app.py::parse_task_stagnation_config`).
pub fn parse_task_stagnation_config(
    raw: Option<&ConfigValue>,
) -> Result<TaskStagnationConfig, ConfigError> {
    let raw = match raw {
        None | Some(ConfigValue::Null) => return Ok(TaskStagnationConfig::default()),
        Some(value) => value,
    };

    let table = raw.as_table().ok_or(ConfigError::TaskStagnationNotATable)?;
    let unknown: Vec<String> = table
        .keys()
        .filter(|key| !CHECK_STAGNATION_ALLOWED_KEYS.contains(&key.as_str()))
        .cloned()
        .collect();
    if !unknown.is_empty() {
        return Err(ConfigError::UnknownTaskStagnationKey { keys: unknown });
    }

    let enabled = match table.get("enabled") {
        None => false,
        Some(val) => val
            .as_bool()
            .ok_or(ConfigError::InvalidTaskStagnationEnabled)?,
    };

    let threshold_seconds = match table.get("threshold_seconds") {
        None => CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC,
        Some(val) => val
            .as_i64_strict()
            .filter(|&v| (1..=CHECK_STAGNATION_MAX_THRESHOLD_SEC).contains(&v))
            .ok_or(ConfigError::InvalidTaskStagnationThreshold)?,
    };

    let active_threshold_seconds = match table.get("active_threshold_seconds") {
        None => threshold_seconds,
        Some(val) => val
            .as_i64_strict()
            .filter(|&v| (1..=CHECK_STAGNATION_MAX_THRESHOLD_SEC).contains(&v))
            .ok_or(ConfigError::InvalidTaskStagnationActiveThreshold)?,
    };

    let renotify_seconds = match table.get("renotify_seconds") {
        None => threshold_seconds,
        Some(val) => val
            .as_i64_strict()
            .filter(|&v| (1..=CHECK_STAGNATION_MAX_THRESHOLD_SEC).contains(&v))
            .ok_or(ConfigError::InvalidTaskStagnationRenotify)?,
    };

    Ok(TaskStagnationConfig {
        enabled,
        threshold_seconds,
        active_threshold_seconds,
        renotify_seconds,
    })
}

/// Validate `[core_engine]` section (`app.py::parse_core_engine_config`).
pub fn parse_core_engine_config(raw: Option<&ConfigValue>) -> Result<CoreEngineConfig, ConfigError> {
    let Some(raw) = raw else {
        return Ok(CoreEngineConfig::default());
    };

    let table = raw.as_table().ok_or(ConfigError::CoreEngineNotATable)?;
    let unknown: Vec<String> = table
        .keys()
        .filter(|key| !CORE_ENGINE_ALLOWED_KEYS.contains(&key.as_str()))
        .cloned()
        .collect();
    if !unknown.is_empty() {
        return Err(ConfigError::UnknownCoreEngineKey { keys: unknown });
    }

    let mut cfg = CoreEngineConfig::default();
    for &key in &CORE_ENGINE_ALLOWED_KEYS {
        if let Some(val) = table.get(key) {
            let s = val
                .as_str()
                .filter(|s| CORE_ENGINE_ALLOWED_VALUES.contains(s))
                .ok_or_else(|| ConfigError::InvalidCoreEngineValue {
                    key: key.to_string(),
                })?;
            match key {
                "c1" => cfg.c1 = s.to_string(),
                "c2" => cfg.c2 = s.to_string(),
                "c3" => cfg.c3 = s.to_string(),
                "c4_c8" => cfg.c4_c8 = s.to_string(),
                "c10" => cfg.c10 = s.to_string(),
                "c11" => cfg.c11 = s.to_string(),
                "c12" => cfg.c12 = s.to_string(),
                _ => unreachable!("key comes from CORE_ENGINE_ALLOWED_KEYS"),
            }
        }
    }
    Ok(cfg)
}

/// Validate a parsed `checks.toml` snapshot and glue-resolved command targets.
pub fn validate_checks_config(
    raw_config: &ConfigValue,
    command_context: &CommandResolutionContext,
) -> Result<ValidatedChecksConfig, ConfigError> {
    if !is_clean_absolute_path(&command_context.checkout_root) {
        return Err(ConfigError::InvalidCheckoutRoot);
    }

    let root = raw_config
        .as_table()
        .ok_or(ConfigError::TopLevelNotATable)?;
    let unknown_top: Vec<String> = root
        .keys()
        .filter(|key| !TOP_LEVEL_ALLOWED_KEYS.contains(&key.as_str()))
        .cloned()
        .collect();
    if !unknown_top.is_empty() {
        return Err(ConfigError::UnknownTopLevelKey { keys: unknown_top });
    }

    let raw_checks = root
        .get("checks")
        .and_then(ConfigValue::as_array)
        .ok_or(ConfigError::InvalidChecksField)?;

    let task_stagnation = parse_task_stagnation_config(root.get("task_stagnation"))?;
    let core_engine = parse_core_engine_config(root.get("core_engine"))?;

    let mut validated = Vec::with_capacity(raw_checks.len());
    let mut seen_names: HashSet<&str> = HashSet::with_capacity(raw_checks.len());

    for (index, entry_val) in raw_checks.iter().enumerate() {
        let entry = entry_val
            .as_table()
            .ok_or(ConfigError::CheckNotATable { index })?;

        let unknown_keys: Vec<String> = entry
            .keys()
            .filter(|key| !CHECK_ALLOWED_KEYS.contains(&key.as_str()))
            .cloned()
            .collect();
        if !unknown_keys.is_empty() {
            return Err(ConfigError::UnknownCheckKey {
                index,
                keys: unknown_keys,
            });
        }

        let name = validate_config_text_value(entry.get("name")).map_err(|rejected_char| {
            ConfigError::InvalidCheckName {
                index,
                rejected_char,
            }
        })?;
        if !seen_names.insert(name) {
            return Err(ConfigError::DuplicateCheckName {
                index,
                name: name.to_string(),
            });
        }

        let timeout = entry
            .get("timeout")
            .and_then(ConfigValue::as_finite_f64)
            .filter(|&v| v > 0.0 && v <= CHECK_MAX_TIMEOUT_SEC)
            .ok_or_else(|| ConfigError::InvalidTimeout {
                index,
                name: name.to_string(),
            })?;

        let interval = entry
            .get("interval")
            .and_then(ConfigValue::as_finite_f64)
            .filter(|&v| v > 0.0)
            .ok_or_else(|| ConfigError::InvalidInterval {
                index,
                name: name.to_string(),
            })?;

        let fault_threshold = match entry.get("fault_threshold") {
            None => CHECK_DEFAULT_FAULT_THRESHOLD,
            Some(val) => val
                .as_i64_strict()
                .filter(|&v| (1..=CHECK_MAX_FAULT_THRESHOLD).contains(&v))
                .ok_or_else(|| ConfigError::InvalidFaultThreshold {
                    index,
                    name: name.to_string(),
                })?,
        };

        let skill = validate_config_text_value(entry.get("skill")).map_err(|rejected_char| {
            ConfigError::InvalidSkill {
                index,
                name: name.to_string(),
                rejected_char,
            }
        })?;

        let enabled = match entry.get("enabled") {
            None => true,
            Some(val) => val.as_bool().ok_or_else(|| ConfigError::InvalidEnabled {
                index,
                name: name.to_string(),
            })?,
        };

        let env = match entry.get("env") {
            None => BTreeMap::new(),
            Some(val) => validate_env_table(val, index, name)?,
        };

        let (cmd_path, cmd_args) = match entry.get("command") {
            Some(ConfigValue::String(s)) => {
                if !is_non_blank_no_nul(s) {
                    return Err(ConfigError::InvalidCommand {
                        index,
                        name: name.to_string(),
                    });
                }
                (s.clone(), Vec::new())
            }
            Some(ConfigValue::Array(parts)) if !parts.is_empty() => {
                let mut str_parts = Vec::with_capacity(parts.len());
                for part in parts {
                    let s = part
                        .as_str()
                        .filter(|s| !s.contains('\0'))
                        .ok_or_else(|| ConfigError::InvalidCommand {
                            index,
                            name: name.to_string(),
                        })?;
                    str_parts.push(s.to_string());
                }
                if !is_non_blank_no_nul(&str_parts[0]) {
                    return Err(ConfigError::InvalidCommand {
                        index,
                        name: name.to_string(),
                    });
                }
                let head = str_parts.remove(0);
                (head, str_parts)
            }
            _ => {
                return Err(ConfigError::InvalidCommand {
                    index,
                    name: name.to_string(),
                });
            }
        };

        let target = command_context
            .resolved_commands
            .get(&cmd_path)
            .ok_or_else(|| ConfigError::UnresolvedCommand {
                index,
                name: name.to_string(),
                command: cmd_path.clone(),
            })?;

        if !is_clean_absolute_path(&target.real_path) {
            return Err(ConfigError::InvalidResolvedCommandPath {
                index,
                name: name.to_string(),
                command: cmd_path.clone(),
            });
        }

        if !is_strictly_inside_checkout(&command_context.checkout_root, &target.real_path) {
            return Err(ConfigError::CommandOutsideCheckout {
                index,
                name: name.to_string(),
                command: cmd_path.clone(),
            });
        }

        if !target.is_file {
            return Err(ConfigError::CommandNotFound {
                index,
                name: name.to_string(),
                command: cmd_path.clone(),
            });
        }

        let mut raw_cmd_parts = Vec::with_capacity(1 + cmd_args.len());
        raw_cmd_parts.push(cmd_path);
        raw_cmd_parts.extend(cmd_args.iter().cloned());

        let mut resolved_argv = Vec::with_capacity(1 + cmd_args.len());
        resolved_argv.push(target.real_path.clone());
        resolved_argv.extend(cmd_args);

        let canonical_cmd = format_json_string_array(&raw_cmd_parts);
        let command_identity = format_json_string_array(&resolved_argv);

        let toml_order = i64::try_from(index).expect("index fits in i64");

        validated.push(ValidatedCheck {
            name: name.to_string(),
            interval,
            command: canonical_cmd,
            command_identity,
            argv: resolved_argv,
            timeout,
            skill: skill.to_string(),
            env,
            fault_threshold,
            enabled,
            toml_order,
        });
    }

    Ok(ValidatedChecksConfig {
        checks: validated,
        task_stagnation,
        core_engine,
    })
}

fn validate_env_table(
    val: &ConfigValue,
    index: usize,
    check_name: &str,
) -> Result<BTreeMap<String, String>, ConfigError> {
    let table = val.as_table().ok_or_else(|| ConfigError::InvalidEnv {
        index,
        name: check_name.to_string(),
    })?;
    let mut clean = BTreeMap::new();
    for (k, v) in table {
        if !is_valid_env_key(k) {
            return Err(ConfigError::InvalidEnv {
                index,
                name: check_name.to_string(),
            });
        }
        let s = v
            .as_str()
            .filter(|s| !s.contains('\0'))
            .ok_or_else(|| ConfigError::InvalidEnv {
                index,
                name: check_name.to_string(),
            })?;
        clean.insert(k.clone(), s.to_string());
    }
    Ok(clean)
}

pub(crate) fn is_non_blank_no_nul(s: &str) -> bool {
    !s.contains('\0') && !s.chars().all(is_python_whitespace)
}

pub(crate) fn first_invalid_config_text_char(s: &str) -> Option<char> {
    s.chars()
        .find(|&ch| ch == '\0' || !crate::wake::is_wake_body_char(ch))
}

pub(crate) fn is_valid_config_text(s: &str) -> bool {
    is_non_blank_no_nul(s) && s.chars().all(crate::wake::is_wake_body_char)
}

fn validate_config_text_value(raw: Option<&ConfigValue>) -> Result<&str, Option<char>> {
    let Some(s) = raw.and_then(ConfigValue::as_str) else {
        return Err(None);
    };
    if is_valid_config_text(s) {
        Ok(s)
    } else {
        Err(first_invalid_config_text_char(s))
    }
}

fn write_config_text_error(
    f: &mut fmt::Formatter<'_>,
    label: &str,
    rejected_char: Option<char>,
) -> fmt::Result {
    match rejected_char {
        Some(ch) => write!(
            f,
            "{label} contains rejected character U+{:04X}; must be a non-empty printable/Zs string without NUL or control characters",
            ch as u32
        ),
        None => write!(
            f,
            "{label} must be a non-empty printable/Zs string without NUL or control characters"
        ),
    }
}

pub(crate) fn is_valid_env_key(k: &str) -> bool {
    !k.is_empty() && !k.contains('\0') && !k.contains('=')
}

/// Pure check that a path string is absolute, NUL-free, free of `.` / `..` segments,
/// and (when `path != "/"`) free of `//` and trailing `/`.
pub fn is_clean_absolute_path(path: &str) -> bool {
    if path.is_empty() || path.contains('\0') {
        return false;
    }
    let p = Path::new(path);
    if !p.is_absolute() {
        return false;
    }
    if path != "/" && (path.ends_with('/') || path.contains("//")) {
        return false;
    }
    if cfg!(windows) {
        !path.split(['/', '\\']).any(|seg| seg == "." || seg == "..")
    } else {
        !path.split('/').any(|seg| seg == "." || seg == "..")
    }
}

/// Pure containment check matching `os.path.commonpath([checkout_root, real_cmd]) == checkout_root and real_cmd != checkout_root`.
pub fn is_strictly_inside_checkout(checkout_root: &str, real_path: &str) -> bool {
    if !is_clean_absolute_path(checkout_root) || !is_clean_absolute_path(real_path) {
        return false;
    }
    let root_comps: Vec<_> = Path::new(checkout_root).components().collect();
    let target_comps: Vec<_> = Path::new(real_path).components().collect();
    target_comps.len() > root_comps.len() && target_comps.starts_with(&root_comps)
}

/// Format a string slice identically to Python's `json.dumps(items, ensure_ascii=False)`.
pub(crate) fn format_json_string_array(items: &[String]) -> String {
    let mut out = String::from("[");
    for (idx, item) in items.iter().enumerate() {
        if idx > 0 {
            out.push_str(", ");
        }
        out.push_str(
            &serde_json::to_string(item).expect("valid UTF-8 string serializes to JSON"),
        );
    }
    out.push(']');
    out
}

/// Format a string map identically to Python's `json.dumps(env, ensure_ascii=False, sort_keys=True)`.
pub(crate) fn format_json_string_map(map: &BTreeMap<String, String>) -> String {
    let mut out = String::from("{");
    for (idx, (k, v)) in map.iter().enumerate() {
        if idx > 0 {
            out.push_str(", ");
        }
        out.push_str(&serde_json::to_string(k).expect("valid UTF-8 key serializes to JSON"));
        out.push_str(": ");
        out.push_str(&serde_json::to_string(v).expect("valid UTF-8 value serializes to JSON"));
    }
    out.push('}');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ok_ctx() -> CommandResolutionContext {
        let mut resolved = BTreeMap::new();
        resolved.insert(
            "scripts/ok.sh".to_string(),
            ResolvedCommandTarget {
                real_path: "/repo/scripts/ok.sh".to_string(),
                is_file: true,
            },
        );
        CommandResolutionContext {
            checkout_root: "/repo".to_string(),
            resolved_commands: resolved,
        }
    }

    fn base_check_table() -> BTreeMap<String, ConfigValue> {
        let mut entry = BTreeMap::new();
        entry.insert("name".into(), ConfigValue::String("c1".into()));
        entry.insert("interval".into(), ConfigValue::Int(300));
        entry.insert("command".into(), ConfigValue::String("scripts/ok.sh".into()));
        entry.insert("timeout".into(), ConfigValue::Int(30));
        entry.insert("skill".into(), ConfigValue::String("s1".into()));
        entry
    }

    fn base_root(checks: Vec<ConfigValue>) -> ConfigValue {
        let mut root = BTreeMap::new();
        root.insert("checks".into(), ConfigValue::Array(checks));
        ConfigValue::Table(root)
    }

    // --- Ported from tests/test_checks.py::test_checkout_and_toml_validation_rules ---

    #[test]
    fn c1_accepts_valid_config_and_computes_canonical_command_and_defaults() {
        let root = base_root(vec![ConfigValue::Table(base_check_table())]);
        let validated = validate_checks_config(&root, &ok_ctx()).unwrap();
        assert_eq!(validated.checks.len(), 1);
        let c = &validated.checks[0];
        assert_eq!(c.name, "c1");
        assert_eq!(c.interval, 300.0);
        assert_eq!(c.command, r#"["scripts/ok.sh"]"#);
        assert_eq!(c.command_identity, r#"["/repo/scripts/ok.sh"]"#);
        assert_eq!(c.argv, vec!["/repo/scripts/ok.sh"]);
        assert_eq!(c.timeout, 30.0);
        assert_eq!(c.skill, "s1");
        assert!(c.env.is_empty());
        assert_eq!(c.fault_threshold, 3);
        assert!(c.enabled);
        assert_eq!(c.toml_order, 0);
        assert_eq!(
            validated.task_stagnation,
            TaskStagnationConfig {
                enabled: false,
                threshold_seconds: 7200,
                active_threshold_seconds: 7200,
                renotify_seconds: 7200,
            }
        );
    }

    #[test]
    fn c1_rejects_command_outside_checkout_and_checkout_root_itself_and_missing_file() {
        let mut ctx = ok_ctx();
        ctx.resolved_commands.insert(
            "scripts/escape.sh".into(),
            ResolvedCommandTarget {
                real_path: "/outside.sh".into(),
                is_file: true,
            },
        );
        ctx.resolved_commands.insert(
            "../outside.sh".into(),
            ResolvedCommandTarget {
                real_path: "/outside.sh".into(),
                is_file: true,
            },
        );
        ctx.resolved_commands.insert(
            "scripts/sibling.sh".into(),
            ResolvedCommandTarget {
                real_path: "/repo2/scripts/ok.sh".into(),
                is_file: true,
            },
        );
        ctx.resolved_commands.insert(
            ".".into(),
            ResolvedCommandTarget {
                real_path: "/repo".into(),
                is_file: false,
            },
        );
        ctx.resolved_commands.insert(
            "scripts/missing.sh".into(),
            ResolvedCommandTarget {
                real_path: "/repo/scripts/missing.sh".into(),
                is_file: false,
            },
        );
        ctx.resolved_commands.insert(
            "scripts/dotdot.sh".into(),
            ResolvedCommandTarget {
                real_path: "/repo/scripts/../outside.sh".into(),
                is_file: true,
            },
        );

        // Partial application prevention: good check followed by bad check fails entire config.
        let good = ConfigValue::Table(base_check_table());
        let mut bad = base_check_table();
        bad.insert("name".into(), ConfigValue::String("bad".into()));
        bad.insert("command".into(), ConfigValue::String("scripts/escape.sh".into()));
        let err = validate_checks_config(&base_root(vec![good, ConfigValue::Table(bad)]), &ctx)
            .unwrap_err();
        assert_eq!(err.code(), "command_outside_checkout");

        for cmd in ["../outside.sh", "scripts/sibling.sh", "."] {
            let mut c = base_check_table();
            c.insert("command".into(), ConfigValue::String(cmd.into()));
            let err = validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                .unwrap_err();
            assert_eq!(err.code(), "command_outside_checkout", "cmd={cmd}");
        }

        let mut missing = base_check_table();
        missing.insert("command".into(), ConfigValue::String("scripts/missing.sh".into()));
        assert_eq!(
            validate_checks_config(&base_root(vec![ConfigValue::Table(missing)]), &ctx)
                .unwrap_err()
                .code(),
            "command_not_found"
        );

        let mut dotdot = base_check_table();
        dotdot.insert("command".into(), ConfigValue::String("scripts/dotdot.sh".into()));
        assert_eq!(
            validate_checks_config(&base_root(vec![ConfigValue::Table(dotdot)]), &ctx)
                .unwrap_err()
                .code(),
            "invalid_resolved_command_path"
        );

        let mut unresolved = base_check_table();
        unresolved.insert("command".into(), ConfigValue::String("scripts/unmapped.sh".into()));
        assert_eq!(
            validate_checks_config(&base_root(vec![ConfigValue::Table(unresolved)]), &ctx)
                .unwrap_err()
                .code(),
            "unresolved_command"
        );

        // checkout_root itself with is_file=true is still rejected as command_outside_checkout,
        // and prefix-similar sibling `/repo-other/scripts/ok.sh` is also rejected.
        let mut sibling_ctx = ok_ctx();
        sibling_ctx.resolved_commands.insert(
            "scripts/root_file.sh".into(),
            ResolvedCommandTarget {
                real_path: "/repo".into(),
                is_file: true,
            },
        );
        sibling_ctx.resolved_commands.insert(
            "scripts/prefix_sibling.sh".into(),
            ResolvedCommandTarget {
                real_path: "/repo-other/scripts/ok.sh".into(),
                is_file: true,
            },
        );
        for cmd in ["scripts/root_file.sh", "scripts/prefix_sibling.sh"] {
            let mut c = base_check_table();
            c.insert("command".into(), ConfigValue::String(cmd.into()));
            assert_eq!(
                validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &sibling_ctx)
                    .unwrap_err()
                    .code(),
                "command_outside_checkout",
                "cmd={cmd}"
            );
        }

        // Invalid checkout_root values fail closed.
        for bad_root in ["", "repo", "/repo/.", "/repo/../x", "/repo\0x"] {
            let mut bad_ctx = ok_ctx();
            bad_ctx.checkout_root = bad_root.into();
            assert_eq!(
                validate_checks_config(&base_root(vec![]), &bad_ctx)
                    .unwrap_err()
                    .code(),
                "invalid_checkout_root",
                "root={bad_root:?}"
            );
        }
        assert!(is_strictly_inside_checkout("/", "/ok.sh"));
        assert!(!is_strictly_inside_checkout("/", "/"));
    }

    #[test]
    fn c1_rejects_bad_check_fields_matching_python_test_cases() {
        let ctx = ok_ctx();

        // missing / empty / whitespace / NUL / wrong-type name
        for bad_name in [
            None,
            Some(ConfigValue::String(String::new())),
            Some(ConfigValue::String("   ".into())),
            Some(ConfigValue::String("\x1c\x1f".into())),
            Some(ConfigValue::String("c\x001".into())),
            Some(ConfigValue::Int(1)),
            Some(ConfigValue::Null),
        ] {
            let mut c = base_check_table();
            match bad_name {
                None => {
                    c.remove("name");
                }
                Some(v) => {
                    c.insert("name".into(), v);
                }
            }
            let err = validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                .unwrap_err();
            assert_eq!(err.code(), "invalid_check_name");
        }

        // timeout > 180, == 0, < 0, non-finite, bool, string
        for bad_timeout in [
            ConfigValue::Int(181),
            ConfigValue::Float(180.0001),
            ConfigValue::Int(0),
            ConfigValue::Float(0.0),
            ConfigValue::Float(-0.0),
            ConfigValue::Int(-1),
            ConfigValue::Float(f64::NAN),
            ConfigValue::Float(f64::INFINITY),
            ConfigValue::Bool(true),
            ConfigValue::String("10".into()),
            ConfigValue::Null,
        ] {
            let mut c = base_check_table();
            c.insert("timeout".into(), bad_timeout.clone());
            let err = validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                .unwrap_err();
            assert_eq!(err.code(), "invalid_timeout", "timeout={bad_timeout:?}");
        }
        // timeout boundaries: small positive and exactly 180.0 succeed
        for ok_timeout in [ConfigValue::Float(0.001), ConfigValue::Int(180), ConfigValue::Float(180.0)] {
            let mut c = base_check_table();
            c.insert("timeout".into(), ok_timeout);
            assert!(validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx).is_ok());
        }

        // interval <= 0, non-finite, bool, string
        for bad_interval in [
            ConfigValue::Int(0),
            ConfigValue::Float(0.0),
            ConfigValue::Float(-0.0),
            ConfigValue::Int(-1),
            ConfigValue::Float(f64::NAN),
            ConfigValue::Float(f64::INFINITY),
            ConfigValue::Bool(true),
            ConfigValue::String("60".into()),
            ConfigValue::Null,
        ] {
            let mut c = base_check_table();
            c.insert("interval".into(), bad_interval.clone());
            let err = validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                .unwrap_err();
            assert_eq!(err.code(), "invalid_interval", "interval={bad_interval:?}");
        }

        // empty/whitespace/NUL/control-char skill
        for bad_skill in [
            "",
            "   ",
            "\x1c\x1f",
            "s\0k",
            "s1\ninjected",
            "s1\rs2",
            "s1\ts2",
            "s1\x1bs2",
            "s1\x7fs2",
            "s1\u{0085}s2",
            "s1\u{2028}s2",
            "s1\u{2029}s2",
            "s1\u{202e}s2",
            "\u{00a0}\u{3000}",
        ] {
            let mut c = base_check_table();
            c.insert("skill".into(), ConfigValue::String(bad_skill.into()));
            assert_eq!(
                validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                    .unwrap_err()
                    .code(),
                "invalid_skill",
                "skill {bad_skill:?} should be rejected"
            );
        }
        for good_skill in ["s1", "skill one", "skill\u{00a0}one", "技能\u{3000}確認"] {
            let mut c = base_check_table();
            c.insert("skill".into(), ConfigValue::String(good_skill.into()));
            assert!(
                validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx).is_ok(),
                "skill {good_skill:?} should be accepted"
            );
        }

        // duplicate name
        let c1 = ConfigValue::Table(base_check_table());
        let c2 = ConfigValue::Table(base_check_table());
        assert_eq!(
            validate_checks_config(&base_root(vec![c1, c2]), &ctx)
                .unwrap_err()
                .code(),
            "duplicate_check_name"
        );

        // bad env keys and values
        for (ek, ev) in [
            ("BAD=KEY", ConfigValue::String("1".into())),
            ("", ConfigValue::String("1".into())),
            ("A\0B", ConfigValue::String("1".into())),
            ("GOOD", ConfigValue::Int(1)),
            ("GOOD", ConfigValue::String("1\0".into())),
            ("GOOD", ConfigValue::Null),
        ] {
            let mut env = BTreeMap::new();
            env.insert(ek.into(), ev);
            let mut c = base_check_table();
            c.insert("env".into(), ConfigValue::Table(env));
            assert_eq!(
                validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                    .unwrap_err()
                    .code(),
                "invalid_env"
            );
        }

        // Python allows whitespace env key (non-empty) and empty env value
        let mut ok_env = BTreeMap::new();
        ok_env.insert(" ".into(), ConfigValue::String(String::new()));
        let mut c = base_check_table();
        c.insert("env".into(), ConfigValue::Table(ok_env));
        assert!(validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx).is_ok());
    }

    // --- Ported from tests/test_checks.py::test_fault_threshold_int64_bounds_rejected_as_config_error ---

    #[test]
    fn c1_fault_threshold_int64_bounds_and_types() {
        let ctx = ok_ctx();

        for bad_ft in [
            ConfigValue::Int(0),
            ConfigValue::Int(-1),
            ConfigValue::Uint(0),
            ConfigValue::Uint(i64::MAX as u64 + 1), // 9223372036854775808
            ConfigValue::Float(3.0),
            ConfigValue::Bool(true),
            ConfigValue::String("3".into()),
            ConfigValue::Null,
        ] {
            let mut c = base_check_table();
            c.insert("fault_threshold".into(), bad_ft.clone());
            let err = validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                .unwrap_err();
            assert_eq!(err.code(), "invalid_fault_threshold", "ft={bad_ft:?}");
        }

        for (raw_ft, expected_ft) in [
            (ConfigValue::Int(1), 1_i64),
            (ConfigValue::Int(i64::MAX), i64::MAX),
            (ConfigValue::Uint(1), 1_i64),
            (ConfigValue::Uint(3), 3_i64),
            (ConfigValue::Uint(i64::MAX as u64), i64::MAX),
        ] {
            let mut c = base_check_table();
            c.insert("fault_threshold".into(), raw_ft.clone());
            let res = validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                .unwrap_or_else(|err| panic!("expected ok for {raw_ft:?}, got {err:?}"));
            assert_eq!(res.checks[0].fault_threshold, expected_ft);
        }
    }

    // --- Ported from tests/test_checks.py::test_command_string_and_array_forms_have_distinct_identity_in_mirror_sync ---

    #[test]
    fn c1_command_string_and_array_forms_have_distinct_canonical_command_and_identity() {
        let mut resolved = BTreeMap::new();
        resolved.insert(
            r#"["probe"]"#.into(),
            ResolvedCommandTarget {
                real_path: r#"/repo/["probe"]"#.into(),
                is_file: true,
            },
        );
        resolved.insert(
            "probe".into(),
            ResolvedCommandTarget {
                real_path: "/repo/probe".into(),
                is_file: true,
            },
        );
        let ctx = CommandResolutionContext {
            checkout_root: "/repo".into(),
            resolved_commands: resolved,
        };

        let mut str_check = base_check_table();
        str_check.insert("name".into(), ConfigValue::String("str_form".into()));
        str_check.insert("command".into(), ConfigValue::String(r#"["probe"]"#.into()));

        let mut arr_check = base_check_table();
        arr_check.insert("name".into(), ConfigValue::String("arr_form".into()));
        arr_check.insert(
            "command".into(),
            ConfigValue::Array(vec![
                ConfigValue::String("probe".into()),
                ConfigValue::String("--flag".into()),
            ]),
        );

        let res = validate_checks_config(
            &base_root(vec![
                ConfigValue::Table(str_check),
                ConfigValue::Table(arr_check),
            ]),
            &ctx,
        )
        .unwrap();

        assert_eq!(res.checks[0].command, r#"["[\"probe\"]"]"#);
        assert_eq!(res.checks[0].command_identity, r#"["/repo/[\"probe\"]"]"#);
        assert_eq!(res.checks[1].command, r#"["probe", "--flag"]"#);
        assert_eq!(res.checks[1].command_identity, r#"["/repo/probe", "--flag"]"#);
        assert_ne!(res.checks[0].command, res.checks[1].command);
        assert_ne!(res.checks[0].command_identity, res.checks[1].command_identity);
    }

    // --- Ported from tests/test_stagnation.py::test_config_validation_and_defaults ---

    #[test]
    fn c1_task_stagnation_validation_and_defaults() {
        assert_eq!(
            parse_task_stagnation_config(None).unwrap(),
            TaskStagnationConfig {
                enabled: false,
                threshold_seconds: 7200,
                active_threshold_seconds: 7200,
                renotify_seconds: 7200,
            }
        );
        assert_eq!(
            parse_task_stagnation_config(Some(&ConfigValue::Null)).unwrap(),
            TaskStagnationConfig {
                enabled: false,
                threshold_seconds: 7200,
                active_threshold_seconds: 7200,
                renotify_seconds: 7200,
            }
        );

        let mut enabled_only = BTreeMap::new();
        enabled_only.insert("enabled".into(), ConfigValue::Bool(true));
        assert_eq!(
            parse_task_stagnation_config(Some(&ConfigValue::Table(enabled_only))).unwrap(),
            TaskStagnationConfig {
                enabled: true,
                threshold_seconds: 7200,
                active_threshold_seconds: 7200,
                renotify_seconds: 7200,
            }
        );

        // Omitting optional keys inherits threshold_seconds.
        let mut thresh_only = BTreeMap::new();
        thresh_only.insert("enabled".into(), ConfigValue::Bool(true));
        thresh_only.insert("threshold_seconds".into(), ConfigValue::Int(300));
        assert_eq!(
            parse_task_stagnation_config(Some(&ConfigValue::Table(thresh_only))).unwrap(),
            TaskStagnationConfig {
                enabled: true,
                threshold_seconds: 300,
                active_threshold_seconds: 300,
                renotify_seconds: 300,
            }
        );

        // Explicit optional keys override independently.
        let mut split_cfg = BTreeMap::new();
        split_cfg.insert("enabled".into(), ConfigValue::Bool(true));
        split_cfg.insert("threshold_seconds".into(), ConfigValue::Int(7200));
        split_cfg.insert("active_threshold_seconds".into(), ConfigValue::Int(600));
        split_cfg.insert("renotify_seconds".into(), ConfigValue::Int(1800));
        assert_eq!(
            parse_task_stagnation_config(Some(&ConfigValue::Table(split_cfg))).unwrap(),
            TaskStagnationConfig {
                enabled: true,
                threshold_seconds: 7200,
                active_threshold_seconds: 600,
                renotify_seconds: 1800,
            }
        );

        for key in ["threshold_seconds", "active_threshold_seconds", "renotify_seconds"] {
            for (raw_ts, expected_ts) in [
                (ConfigValue::Int(1), 1_i64),
                (ConfigValue::Int(i64::MAX), i64::MAX),
                (ConfigValue::Uint(1), 1_i64),
                (ConfigValue::Uint(3), 3_i64),
                (ConfigValue::Uint(i64::MAX as u64), i64::MAX),
            ] {
                let mut m = BTreeMap::new();
                m.insert(key.into(), raw_ts.clone());
                let parsed = parse_task_stagnation_config(Some(&ConfigValue::Table(m)))
                    .unwrap_or_else(|err| panic!("expected ok for {key}={raw_ts:?}, got {err:?}"));
                let got = match key {
                    "threshold_seconds" => parsed.threshold_seconds,
                    "active_threshold_seconds" => parsed.active_threshold_seconds,
                    "renotify_seconds" => parsed.renotify_seconds,
                    _ => unreachable!(),
                };
                assert_eq!(got, expected_ts);
            }
        }

        let mut bad_cases = vec![
            ConfigValue::Array(vec![]),
            ConfigValue::String("yes".into()),
            ConfigValue::Table({
                let mut m = BTreeMap::new();
                m.insert("unknown".into(), ConfigValue::Int(1));
                m
            }),
            ConfigValue::Table({
                let mut m = BTreeMap::new();
                m.insert("enabled".into(), ConfigValue::String("yes".into()));
                m
            }),
            ConfigValue::Table({
                let mut m = BTreeMap::new();
                m.insert("enabled".into(), ConfigValue::Int(1));
                m
            }),
            ConfigValue::Table({
                let mut m = BTreeMap::new();
                m.insert("enabled".into(), ConfigValue::Null);
                m
            }),
        ];
        for key in ["threshold_seconds", "active_threshold_seconds", "renotify_seconds"] {
            for bad_val in [
                ConfigValue::Int(0),
                ConfigValue::Int(-1),
                ConfigValue::Uint(0),
                ConfigValue::Bool(true),
                ConfigValue::String("7200".into()),
                ConfigValue::Float(3.0),
                ConfigValue::Float(60.0),
                ConfigValue::Uint(i64::MAX as u64 + 1),
                ConfigValue::Null,
            ] {
                let mut m = BTreeMap::new();
                m.insert(key.into(), bad_val);
                bad_cases.push(ConfigValue::Table(m));
            }
        }
        for bad in bad_cases {
            assert!(
                parse_task_stagnation_config(Some(&bad)).is_err(),
                "expected error for {bad:?}"
            );
        }

        // Verify validate_checks_config propagates task_stagnation validation and errors.
        let mut root_unknown_stag = BTreeMap::new();
        root_unknown_stag.insert("checks".into(), ConfigValue::Array(vec![]));
        let mut bad_stag = BTreeMap::new();
        bad_stag.insert("enabled".into(), ConfigValue::Bool(true));
        bad_stag.insert("unknown_key".into(), ConfigValue::Int(1));
        root_unknown_stag.insert("task_stagnation".into(), ConfigValue::Table(bad_stag));
        assert_eq!(
            validate_checks_config(&ConfigValue::Table(root_unknown_stag), &ok_ctx())
                .unwrap_err()
                .code(),
            "unknown_task_stagnation_key"
        );

        let mut root_valid_stag = BTreeMap::new();
        root_valid_stag.insert("checks".into(), ConfigValue::Array(vec![]));
        let mut ok_stag = BTreeMap::new();
        ok_stag.insert("enabled".into(), ConfigValue::Bool(true));
        ok_stag.insert("threshold_seconds".into(), ConfigValue::Int(600));
        ok_stag.insert("active_threshold_seconds".into(), ConfigValue::Int(120));
        ok_stag.insert("renotify_seconds".into(), ConfigValue::Int(300));
        root_valid_stag.insert("task_stagnation".into(), ConfigValue::Table(ok_stag));
        let validated = validate_checks_config(&ConfigValue::Table(root_valid_stag), &ok_ctx()).unwrap();
        assert_eq!(
            validated.task_stagnation,
            TaskStagnationConfig {
                enabled: true,
                threshold_seconds: 600,
                active_threshold_seconds: 120,
                renotify_seconds: 300,
            }
        );
    }

    // --- Boundary cases: empty checks, unknown top-level, unknown check keys, wrong shapes ---

    #[test]
    fn c1_empty_checks_unknown_keys_and_type_boundaries() {
        let ctx = ok_ctx();

        // Empty checks = [] is valid.
        let empty = validate_checks_config(&base_root(vec![]), &ctx).unwrap();
        assert!(empty.checks.is_empty());

        // Top-level not a table.
        assert_eq!(
            validate_checks_config(&ConfigValue::Array(vec![]), &ctx)
                .unwrap_err()
                .code(),
            "top_level_not_a_table"
        );

        // Missing checks field or wrong type.
        assert_eq!(
            validate_checks_config(&ConfigValue::Table(BTreeMap::new()), &ctx)
                .unwrap_err()
                .code(),
            "invalid_checks"
        );
        let mut bad_checks = BTreeMap::new();
        bad_checks.insert("checks".into(), ConfigValue::Table(BTreeMap::new()));
        assert_eq!(
            validate_checks_config(&ConfigValue::Table(bad_checks), &ctx)
                .unwrap_err()
                .code(),
            "invalid_checks"
        );

        // Unknown top-level key.
        let mut unknown_top = BTreeMap::new();
        unknown_top.insert("checks".into(), ConfigValue::Array(vec![]));
        unknown_top.insert("unknown_top".into(), ConfigValue::Int(1));
        assert_eq!(
            validate_checks_config(&ConfigValue::Table(unknown_top), &ctx)
                .unwrap_err()
                .code(),
            "unknown_top_level_key"
        );

        // Unknown check key.
        let mut unknown_chk = base_check_table();
        unknown_chk.insert("extra".into(), ConfigValue::Int(1));
        assert_eq!(
            validate_checks_config(&base_root(vec![ConfigValue::Table(unknown_chk)]), &ctx)
                .unwrap_err()
                .code(),
            "unknown_check_key"
        );

        // Check entry not a table.
        assert_eq!(
            validate_checks_config(&base_root(vec![ConfigValue::String("x".into())]), &ctx)
                .unwrap_err()
                .code(),
            "check_not_a_table"
        );

        // Check enabled wrong type.
        for bad_en in [ConfigValue::Int(1), ConfigValue::String("true".into()), ConfigValue::Null] {
            let mut c = base_check_table();
            c.insert("enabled".into(), bad_en);
            assert_eq!(
                validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                    .unwrap_err()
                    .code(),
                "invalid_enabled"
            );
        }

        // Command validation boundaries: empty list, whitespace command[0], NUL in arg, valid empty arg.
        for bad_cmd in [
            ConfigValue::Array(vec![]),
            ConfigValue::Array(vec![ConfigValue::String("   ".into())]),
            ConfigValue::Array(vec![
                ConfigValue::String("scripts/ok.sh".into()),
                ConfigValue::String("a\0b".into()),
            ]),
            ConfigValue::Array(vec![
                ConfigValue::String("scripts/ok.sh".into()),
                ConfigValue::Int(1),
            ]),
            ConfigValue::String("\x1e".into()),
            ConfigValue::Int(42),
            ConfigValue::Null,
        ] {
            let mut c = base_check_table();
            c.insert("command".into(), bad_cmd);
            assert_eq!(
                validate_checks_config(&base_root(vec![ConfigValue::Table(c)]), &ctx)
                    .unwrap_err()
                    .code(),
                "invalid_command"
            );
        }

        // Array command allows empty string in cmd_args (Python only checks command_raw[0].strip()).
        let mut ok_arr = base_check_table();
        ok_arr.insert(
            "command".into(),
            ConfigValue::Array(vec![
                ConfigValue::String("scripts/ok.sh".into()),
                ConfigValue::String(String::new()),
            ]),
        );
        let res = validate_checks_config(&base_root(vec![ConfigValue::Table(ok_arr)]), &ctx).unwrap();
        assert_eq!(res.checks[0].command, r#"["scripts/ok.sh", ""]"#);
    }

    #[test]
    fn c1_json_formatting_matches_python_json_dumps_ensure_ascii_false() {
        let mut env = BTreeMap::new();
        env.insert("B".into(), "x\ny\tz\u{0001}\u{001f}あ😀".into());
        env.insert("A".into(), r#"quote"slash\end"#.into());
        let formatted = format_json_string_map(&env);
        assert_eq!(
            formatted,
            r#"{"A": "quote\"slash\\end", "B": "x\ny\tz\u0001\u001fあ😀"}"#
        );
    }

    #[test]
    fn c1_is_clean_absolute_path_rejects_double_and_trailing_slashes() {
        assert!(is_clean_absolute_path("/"));
        assert!(is_clean_absolute_path("/repo"));
        assert!(is_clean_absolute_path("/repo/scripts/ok.sh"));

        for bad in [
            "",
            "relative/path",
            "//",
            "//repo/scripts/ok.sh",
            "/repo//scripts/ok.sh",
            "/repo/",
            "/repo/scripts/",
            "/repo/./ok.sh",
            "/repo/../ok.sh",
            "/repo/a\0b",
        ] {
            assert!(
                !is_clean_absolute_path(bad),
                "expected is_clean_absolute_path({bad:?}) to be false"
            );
        }

        // Root `/` remains valid as checkout_root when comparing containment.
        assert!(is_strictly_inside_checkout("/", "/repo/ok.sh"));
        assert!(!is_strictly_inside_checkout("/repo/", "/repo/ok.sh"));
        assert!(!is_strictly_inside_checkout("/repo", "/repo//ok.sh"));
    }

    #[test]
    fn c1_core_engine_validation_and_defaults() {
        let ctx = ok_ctx();

        // Absent or empty table defaults all 7 keys to "python".
        let absent = validate_checks_config(&base_root(vec![]), &ctx).unwrap();
        assert_eq!(absent.core_engine, CoreEngineConfig::default());

        let mut empty_table_root = BTreeMap::new();
        empty_table_root.insert("checks".into(), ConfigValue::Array(vec![]));
        empty_table_root.insert("core_engine".into(), ConfigValue::Table(BTreeMap::new()));
        let empty_res = validate_checks_config(&ConfigValue::Table(empty_table_root), &ctx).unwrap();
        assert_eq!(empty_res.core_engine, CoreEngineConfig::default());

        // Partial and full valid settings including c1="rust".
        let mut ce = BTreeMap::new();
        ce.insert("c1".into(), ConfigValue::String("rust".into()));
        ce.insert("c4_c8".into(), ConfigValue::String("rust".into()));
        ce.insert("c12".into(), ConfigValue::String("python".into()));
        let mut partial_root = BTreeMap::new();
        partial_root.insert("checks".into(), ConfigValue::Array(vec![]));
        partial_root.insert("core_engine".into(), ConfigValue::Table(ce));
        let partial_res = validate_checks_config(&ConfigValue::Table(partial_root), &ctx).unwrap();
        assert_eq!(partial_res.core_engine.c1, "rust");
        assert_eq!(partial_res.core_engine.c2, "python");
        assert_eq!(partial_res.core_engine.c3, "python");
        assert_eq!(partial_res.core_engine.c4_c8, "rust");
        assert_eq!(partial_res.core_engine.c10, "python");
        assert_eq!(partial_res.core_engine.c11, "python");
        assert_eq!(partial_res.core_engine.c12, "python");

        // All 7 keys set to "rust".
        let mut all_rust = BTreeMap::new();
        for key in CORE_ENGINE_ALLOWED_KEYS {
            all_rust.insert(key.into(), ConfigValue::String("rust".into()));
        }
        let mut full_root = BTreeMap::new();
        full_root.insert("checks".into(), ConfigValue::Array(vec![]));
        full_root.insert("core_engine".into(), ConfigValue::Table(all_rust));
        let full_res = validate_checks_config(&ConfigValue::Table(full_root), &ctx).unwrap();
        assert_eq!(full_res.core_engine.c1, "rust");
        assert_eq!(full_res.core_engine.c10, "rust");
        assert_eq!(full_res.core_engine.c11, "rust");

        // Non-table core_engine rejected (including present null).
        for bad_table in [
            ConfigValue::Null,
            ConfigValue::String("rust".into()),
            ConfigValue::Bool(true),
            ConfigValue::Int(1),
            ConfigValue::Array(vec![]),
        ] {
            let mut root = BTreeMap::new();
            root.insert("checks".into(), ConfigValue::Array(vec![]));
            root.insert("core_engine".into(), bad_table);
            assert_eq!(
                validate_checks_config(&ConfigValue::Table(root), &ctx)
                    .unwrap_err()
                    .code(),
                "invalid_core_engine"
            );
        }
        assert_eq!(parse_core_engine_config(None), Ok(CoreEngineConfig::default()));
        assert_eq!(
            parse_core_engine_config(Some(&ConfigValue::Table(BTreeMap::new()))),
            Ok(CoreEngineConfig::default())
        );
        assert_eq!(
            parse_core_engine_config(Some(&ConfigValue::Null)),
            Err(ConfigError::CoreEngineNotATable)
        );

        // Unknown key in core_engine rejected.
        let mut unknown_ce = BTreeMap::new();
        unknown_ce.insert("c9".into(), ConfigValue::String("rust".into()));
        let mut unknown_root = BTreeMap::new();
        unknown_root.insert("checks".into(), ConfigValue::Array(vec![]));
        unknown_root.insert("core_engine".into(), ConfigValue::Table(unknown_ce));
        assert_eq!(
            validate_checks_config(&ConfigValue::Table(unknown_root), &ctx)
                .unwrap_err()
                .code(),
            "unknown_core_engine_key"
        );

        // Unknown string value (e.g., "shadow", "RUST") and non-string values rejected.
        for bad_val in [
            ConfigValue::String("shadow".into()),
            ConfigValue::String("RUST".into()),
            ConfigValue::String(String::new()),
            ConfigValue::Bool(true),
            ConfigValue::Int(1),
            ConfigValue::Null,
            ConfigValue::Array(vec![]),
            ConfigValue::Table(BTreeMap::new()),
        ] {
            let mut bad_ce = BTreeMap::new();
            bad_ce.insert("c2".into(), bad_val);
            let mut bad_root = BTreeMap::new();
            bad_root.insert("checks".into(), ConfigValue::Array(vec![]));
            bad_root.insert("core_engine".into(), ConfigValue::Table(bad_ce));
            assert_eq!(
                validate_checks_config(&ConfigValue::Table(bad_root), &ctx)
                    .unwrap_err()
                    .code(),
                "invalid_core_engine_value"
            );
        }
    }

    #[test]
    fn c1_check_name_rejects_control_chars_and_accepts_printable_and_zs() {
        let mut resolved = BTreeMap::new();
        resolved.insert(
            "scripts/ok.sh".into(),
            ResolvedCommandTarget {
                real_path: "/repo/scripts/ok.sh".into(),
                is_file: true,
            },
        );
        let ctx = CommandResolutionContext {
            checkout_root: "/repo".into(),
            resolved_commands: resolved,
        };

        for good_name in ["c1", "daily probe", "daily\u{00a0}probe", "監視\u{3000}チェック"] {
            let mut chk = BTreeMap::new();
            chk.insert("name".into(), ConfigValue::String(good_name.into()));
            chk.insert("interval".into(), ConfigValue::Int(60));
            chk.insert("command".into(), ConfigValue::String("scripts/ok.sh".into()));
            chk.insert("timeout".into(), ConfigValue::Int(10));
            chk.insert("skill".into(), ConfigValue::String("s1".into()));
            let mut root = BTreeMap::new();
            root.insert("checks".into(), ConfigValue::Array(vec![ConfigValue::Table(chk)]));
            let res = validate_checks_config(&ConfigValue::Table(root), &ctx).unwrap();
            assert_eq!(res.checks[0].name, good_name);
        }

        for bad_name in ["a\nb", "a\rb", "a\tb", "a\x1bb", "a\u{202e}b", "a\u{2028}b"] {
            let mut chk = BTreeMap::new();
            chk.insert("name".into(), ConfigValue::String(bad_name.into()));
            chk.insert("interval".into(), ConfigValue::Int(60));
            chk.insert("command".into(), ConfigValue::String("scripts/ok.sh".into()));
            chk.insert("timeout".into(), ConfigValue::Int(10));
            chk.insert("skill".into(), ConfigValue::String("s1".into()));
            let mut root = BTreeMap::new();
            root.insert("checks".into(), ConfigValue::Array(vec![ConfigValue::Table(chk)]));
            assert_eq!(
                validate_checks_config(&ConfigValue::Table(root), &ctx)
                    .unwrap_err()
                    .code(),
                "invalid_check_name",
                "expected control char name {bad_name:?} to be rejected"
            );
        }
    }

    #[test]
    fn c1_config_text_error_reports_rejected_char_and_requirement() {
        let mut resolved = BTreeMap::new();
        resolved.insert(
            "scripts/ok.sh".into(),
            ResolvedCommandTarget {
                real_path: "/repo/scripts/ok.sh".into(),
                is_file: true,
            },
        );
        let ctx = CommandResolutionContext {
            checkout_root: "/repo".into(),
            resolved_commands: resolved,
        };

        for (field, name_val, skill_val, code) in [
            ("skill", "c1", "triage\u{e000}daily", "invalid_skill"),
            ("name", "bad\u{e000}name", "s1", "invalid_check_name"),
        ] {
            let mut chk = BTreeMap::new();
            chk.insert("name".into(), ConfigValue::String(name_val.into()));
            chk.insert("interval".into(), ConfigValue::Int(60));
            chk.insert("command".into(), ConfigValue::String("scripts/ok.sh".into()));
            chk.insert("timeout".into(), ConfigValue::Int(10));
            chk.insert("skill".into(), ConfigValue::String(skill_val.into()));
            let mut root = BTreeMap::new();
            root.insert("checks".into(), ConfigValue::Array(vec![ConfigValue::Table(chk)]));
            let err = validate_checks_config(&ConfigValue::Table(root), &ctx).unwrap_err();
            assert_eq!(err.code(), code);
            let msg = err.to_string();
            assert!(msg.contains("U+E000"), "{field}: {msg}");
            assert!(msg.contains("printable"), "{field}: {msg}");
            assert!(msg.contains("Zs"), "{field}: {msg}");
        }

        let mut chk = BTreeMap::new();
        chk.insert("name".into(), ConfigValue::String("c1".into()));
        chk.insert("interval".into(), ConfigValue::Int(60));
        chk.insert("command".into(), ConfigValue::String("scripts/ok.sh".into()));
        chk.insert("timeout".into(), ConfigValue::Int(10));
        chk.insert("skill".into(), ConfigValue::String("   ".into()));
        let mut root = BTreeMap::new();
        root.insert("checks".into(), ConfigValue::Array(vec![ConfigValue::Table(chk)]));
        let err = validate_checks_config(&ConfigValue::Table(root), &ctx).unwrap_err();
        let msg = err.to_string();
        assert!(msg.contains("printable"), "{msg}");
        assert!(msg.contains("Zs"), "{msg}");
        assert!(!msg.contains("U+"), "{msg}");
    }
}
