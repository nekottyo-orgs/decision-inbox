//! C1 (part 2): Pure `checks` mirror sync diff calculation.
//!
//! Mirrors `app.py::sync_checks_mirror` without performing SQLite I/O.
//! Given the existing `checks` table rows and the validated configuration
//! entries, computes the minimal operation sequence (`Insert`, `Update`,
//! `Disable`) needed to synchronize the mirror table.
//!
//! Invariants:
//! - `fault_count` is reset to `0` on command identity change
//!   (`prev.prev_command != item.command_identity`) or disablement
//!   (`!item.enabled` or `Disable`), and preserved on `env` / `timeout` /
//!   `interval` / `skill` / `fault_threshold` / `toml_order` updates.
//! - Idempotency: when the existing rows already match the validated
//!   definitions (and removed rows are already `enabled = false` with
//!   `fault_count = 0`), the returned operation list is empty.
//! - History columns (`last_started`, `last_actual_started_at`,
//!   `last_outcome`) are never modified or cleared by mirror sync.

use std::collections::{HashMap, HashSet};
use std::fmt;

use crate::config::{
    format_json_string_array, format_json_string_map, is_clean_absolute_path,
    is_non_blank_no_nul, is_valid_env_key, ValidatedCheck, CHECK_MAX_FAULT_THRESHOLD,
    CHECK_MAX_TIMEOUT_SEC,
};

/// Snapshot of an existing row from the SQLite `checks` table.
#[derive(Debug, Clone, PartialEq)]
pub struct ExistingCheckRow {
    pub name: String,
    pub interval: f64,
    pub command: String,
    pub timeout: f64,
    pub skill: String,
    pub env: String,
    pub fault_threshold: i64,
    pub enabled: bool,
    pub toml_order: i64,
    pub fault_count: i64,
    pub prev_command: String,
}

/// Target mirrored column values for `Insert` or `Update` operations.
#[derive(Debug, Clone, PartialEq)]
pub struct MirrorCheckValues {
    pub name: String,
    pub interval: f64,
    pub command: String,
    pub timeout: f64,
    pub skill: String,
    pub env: String,
    pub fault_threshold: i64,
    pub enabled: bool,
    pub toml_order: i64,
    pub fault_count: i64,
    pub prev_command: String,
}

/// A pure mirror sync operation to be executed by the SQLite glue layer.
#[derive(Debug, Clone, PartialEq)]
pub enum MirrorOp {
    Insert(MirrorCheckValues),
    Update(MirrorCheckValues),
    Disable { name: String },
}

/// Fail-closed validation errors for `plan_checks_mirror_sync` inputs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MirrorError {
    DuplicateExistingCheck { name: String },
    DuplicateConfiguredCheck { name: String },
    InvalidExistingCheck { name: String, detail: &'static str },
    InvalidConfiguredCheck { name: String, detail: &'static str },
}

impl MirrorError {
    pub fn code(&self) -> &'static str {
        match self {
            MirrorError::DuplicateExistingCheck { .. } => "duplicate_existing_check",
            MirrorError::DuplicateConfiguredCheck { .. } => "duplicate_configured_check",
            MirrorError::InvalidExistingCheck { .. } => "invalid_existing_check",
            MirrorError::InvalidConfiguredCheck { .. } => "invalid_configured_check",
        }
    }
}

impl fmt::Display for MirrorError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            MirrorError::DuplicateExistingCheck { name } => {
                write!(f, "duplicate existing check row {name:?}")
            }
            MirrorError::DuplicateConfiguredCheck { name } => {
                write!(f, "duplicate configured check {name:?}")
            }
            MirrorError::InvalidExistingCheck { name, detail } => {
                write!(f, "invalid existing check {name:?}: {detail}")
            }
            MirrorError::InvalidConfiguredCheck { name, detail } => {
                write!(f, "invalid configured check {name:?}: {detail}")
            }
        }
    }
}

impl std::error::Error for MirrorError {}

fn validate_existing_row(row: &ExistingCheckRow) -> Result<(), MirrorError> {
    if !is_non_blank_no_nul(&row.name) {
        return Err(MirrorError::InvalidExistingCheck {
            name: row.name.clone(),
            detail: "name must be non-blank without NUL",
        });
    }
    if !row.interval.is_finite() || row.interval <= 0.0 {
        return Err(MirrorError::InvalidExistingCheck {
            name: row.name.clone(),
            detail: "interval must be finite and > 0",
        });
    }
    if !row.timeout.is_finite() || row.timeout <= 0.0 || row.timeout > CHECK_MAX_TIMEOUT_SEC {
        return Err(MirrorError::InvalidExistingCheck {
            name: row.name.clone(),
            detail: "timeout must satisfy 0 < timeout <= 180",
        });
    }
    if row.fault_threshold < 1 {
        return Err(MirrorError::InvalidExistingCheck {
            name: row.name.clone(),
            detail: "fault_threshold must be >= 1",
        });
    }
    if row.fault_count < 0 {
        return Err(MirrorError::InvalidExistingCheck {
            name: row.name.clone(),
            detail: "fault_count must be >= 0",
        });
    }
    if row.toml_order < 0 {
        return Err(MirrorError::InvalidExistingCheck {
            name: row.name.clone(),
            detail: "toml_order must be >= 0",
        });
    }
    if row.command.contains('\0') {
        return Err(MirrorError::InvalidExistingCheck {
            name: row.name.clone(),
            detail: "command must not contain NUL",
        });
    }
    if row.prev_command.contains('\0') {
        return Err(MirrorError::InvalidExistingCheck {
            name: row.name.clone(),
            detail: "prev_command must not contain NUL",
        });
    }
    Ok(())
}

fn validate_configured_check(item: &ValidatedCheck) -> Result<(), MirrorError> {
    if !is_non_blank_no_nul(&item.name) {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "name must be non-empty without NUL",
        });
    }
    if !item.interval.is_finite() || item.interval <= 0.0 {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "interval must be finite and > 0",
        });
    }
    if !item.timeout.is_finite() || item.timeout <= 0.0 || item.timeout > CHECK_MAX_TIMEOUT_SEC {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "timeout must satisfy 0 < timeout <= 180",
        });
    }
    if !(1..=CHECK_MAX_FAULT_THRESHOLD).contains(&item.fault_threshold) {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "fault_threshold out of range",
        });
    }
    if !is_non_blank_no_nul(&item.skill) {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "skill must be non-empty without NUL",
        });
    }
    if item.command_identity.is_empty() || item.command_identity.contains('\0') {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "command_identity must be non-empty without NUL",
        });
    }
    if item.argv.is_empty() {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "argv must be non-empty",
        });
    }
    if item.argv[0] == "/" || !is_clean_absolute_path(&item.argv[0]) {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "argv[0] must be a clean non-root absolute path",
        });
    }
    if item.argv[1..].iter().any(|arg| arg.contains('\0')) {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "argv elements must not contain NUL",
        });
    }
    if item.command_identity != format_json_string_array(&item.argv) {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "command_identity must match argv",
        });
    }
    let cmd_parts: Vec<String> =
        serde_json::from_str(&item.command).map_err(|_| MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "command must be a valid JSON string array",
        })?;
    if cmd_parts.len() != item.argv.len() {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "command length must match argv",
        });
    }
    if !is_non_blank_no_nul(&cmd_parts[0]) {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "command[0] must be non-blank without NUL",
        });
    }
    if cmd_parts[1..] != item.argv[1..] {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "command arguments must match argv",
        });
    }
    if item.command != format_json_string_array(&cmd_parts) {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "command must be canonically formatted JSON string array",
        });
    }
    if item.toml_order < 0 {
        return Err(MirrorError::InvalidConfiguredCheck {
            name: item.name.clone(),
            detail: "toml_order must be >= 0",
        });
    }
    for (k, v) in &item.env {
        if !is_valid_env_key(k) || v.contains('\0') {
            return Err(MirrorError::InvalidConfiguredCheck {
                name: item.name.clone(),
                detail: "env contains invalid key or NUL byte",
            });
        }
    }
    Ok(())
}

/// Compute the pure mirror sync operation list from `existing` DB rows and
/// validated `checks_cfg` definitions.
pub fn plan_checks_mirror_sync(
    existing: &[ExistingCheckRow],
    checks_cfg: &[ValidatedCheck],
) -> Result<Vec<MirrorOp>, MirrorError> {
    let mut existing_map: HashMap<&str, &ExistingCheckRow> = HashMap::with_capacity(existing.len());
    for row in existing {
        validate_existing_row(row)?;
        if existing_map.insert(row.name.as_str(), row).is_some() {
            return Err(MirrorError::DuplicateExistingCheck {
                name: row.name.clone(),
            });
        }
    }

    let mut seen: HashSet<&str> = HashSet::with_capacity(checks_cfg.len());
    let mut ops: Vec<MirrorOp> = Vec::new();

    for item in checks_cfg {
        validate_configured_check(item)?;
        if !seen.insert(item.name.as_str()) {
            return Err(MirrorError::DuplicateConfiguredCheck {
                name: item.name.clone(),
            });
        }

        let env_json = format_json_string_map(&item.env);

        if let Some(prev) = existing_map.get(item.name.as_str()) {
            let command_changed = prev.prev_command != item.command_identity;
            let next_fault_count = if command_changed || !item.enabled {
                0
            } else {
                prev.fault_count
            };

            let target = MirrorCheckValues {
                name: item.name.clone(),
                interval: item.interval,
                command: item.command.clone(),
                timeout: item.timeout,
                skill: item.skill.clone(),
                env: env_json,
                fault_threshold: item.fault_threshold,
                enabled: item.enabled,
                toml_order: item.toml_order,
                fault_count: next_fault_count,
                prev_command: item.command_identity.clone(),
            };

            let changed = prev.interval != target.interval
                || prev.command != target.command
                || prev.timeout != target.timeout
                || prev.skill != target.skill
                || prev.env != target.env
                || prev.fault_threshold != target.fault_threshold
                || prev.enabled != target.enabled
                || prev.toml_order != target.toml_order
                || prev.fault_count != target.fault_count
                || prev.prev_command != target.prev_command;

            if changed {
                ops.push(MirrorOp::Update(target));
            }
        } else {
            ops.push(MirrorOp::Insert(MirrorCheckValues {
                name: item.name.clone(),
                interval: item.interval,
                command: item.command.clone(),
                timeout: item.timeout,
                skill: item.skill.clone(),
                env: env_json,
                fault_threshold: item.fault_threshold,
                enabled: item.enabled,
                toml_order: item.toml_order,
                fault_count: 0,
                prev_command: item.command_identity.clone(),
            }));
        }
    }

    for row in existing {
        if !seen.contains(row.name.as_str()) && (row.enabled || row.fault_count != 0) {
            ops.push(MirrorOp::Disable {
                name: row.name.clone(),
            });
        }
    }

    Ok(ops)
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use super::*;

    fn cfg_check(name: &str, cmd: &str, argv: &[&str], toml_order: i64) -> ValidatedCheck {
        let argv_vec: Vec<String> = argv.iter().map(|s| (*s).to_string()).collect();
        let command_identity = format_json_string_array(&argv_vec);
        ValidatedCheck {
            name: name.into(),
            interval: 60.0,
            command: cmd.into(),
            command_identity,
            argv: argv_vec,
            timeout: 10.0,
            skill: "s1".into(),
            env: BTreeMap::new(),
            fault_threshold: 3,
            enabled: true,
            toml_order,
        }
    }

    fn apply_ops(existing: &[ExistingCheckRow], ops: &[MirrorOp]) -> Vec<ExistingCheckRow> {
        let mut rows: Vec<ExistingCheckRow> = existing.to_vec();
        for op in ops {
            match op {
                MirrorOp::Insert(v) => {
                    assert!(
                        !rows.iter().any(|r| r.name == v.name),
                        "Insert must not target an existing row: {}",
                        v.name
                    );
                    rows.push(ExistingCheckRow {
                        name: v.name.clone(),
                        interval: v.interval,
                        command: v.command.clone(),
                        timeout: v.timeout,
                        skill: v.skill.clone(),
                        env: v.env.clone(),
                        fault_threshold: v.fault_threshold,
                        enabled: v.enabled,
                        toml_order: v.toml_order,
                        fault_count: v.fault_count,
                        prev_command: v.prev_command.clone(),
                    });
                }
                MirrorOp::Update(v) => {
                    let row = rows
                        .iter_mut()
                        .find(|r| r.name == v.name)
                        .expect("Update must target an existing row");
                    row.interval = v.interval;
                    row.command = v.command.clone();
                    row.timeout = v.timeout;
                    row.skill = v.skill.clone();
                    row.env = v.env.clone();
                    row.fault_threshold = v.fault_threshold;
                    row.enabled = v.enabled;
                    row.toml_order = v.toml_order;
                    row.fault_count = v.fault_count;
                    row.prev_command = v.prev_command.clone();
                }
                MirrorOp::Disable { name } => {
                    let row = rows
                        .iter_mut()
                        .find(|r| r.name == *name)
                        .expect("Disable must target an existing row");
                    row.enabled = false;
                    row.fault_count = 0;
                }
            }
        }
        rows
    }

    // --- Ported from test_mirror_sync_disables_removed_and_disabled_checks_preserving_history ---

    #[test]
    fn c1_mirror_sync_disables_removed_and_disabled_checks_and_is_idempotent() {
        let keep_cfg = cfg_check("keep", r#"["scripts/fail.sh"]"#, &["/repo/scripts/fail.sh"], 0);
        let drop_cfg = cfg_check("drop", r#"["scripts/fail.sh"]"#, &["/repo/scripts/fail.sh"], 1);

        // Initial insert from zero existing rows.
        let initial_ops = plan_checks_mirror_sync(&[], &[keep_cfg.clone(), drop_cfg.clone()]).unwrap();
        assert_eq!(initial_ops.len(), 2);
        assert!(matches!(&initial_ops[0], MirrorOp::Insert(v) if v.name == "keep" && v.fault_count == 0));
        assert!(matches!(&initial_ops[1], MirrorOp::Insert(v) if v.name == "drop" && v.fault_count == 0));

        // Simulate ticks incrementing fault_count to 1 on both rows.
        let mut rows = apply_ops(&[], &initial_ops);
        rows[0].fault_count = 1;
        rows[1].fault_count = 1;

        // Idempotency check before any config change: identical config -> empty ops.
        assert_eq!(
            plan_checks_mirror_sync(&rows, &[keep_cfg.clone(), drop_cfg]).unwrap(),
            vec![]
        );

        // Now keep is disabled (`enabled = false`) and drop is removed from TOML.
        let mut keep_disabled = keep_cfg;
        keep_disabled.enabled = false;
        let ops = plan_checks_mirror_sync(&rows, &[keep_disabled.clone()]).unwrap();
        assert_eq!(ops.len(), 2);
        assert!(matches!(
            &ops[0],
            MirrorOp::Update(v) if v.name == "keep" && !v.enabled && v.fault_count == 0
        ));
        assert_eq!(
            ops[1],
            MirrorOp::Disable {
                name: "drop".into()
            }
        );

        // Re-running after applying ops yields empty ops (idempotent, no re-disable / re-insert).
        let after = apply_ops(&rows, &ops);
        assert_eq!(plan_checks_mirror_sync(&after, &[keep_disabled]).unwrap(), vec![]);
    }

    // --- Ported from test_fault_lifecycle_namespace_isolation_and_config_reset ---

    #[test]
    fn c1_mirror_sync_preserves_fault_count_on_env_timeout_and_resets_on_command_change() {
        let mut base_cfg = cfg_check(
            "flaky",
            r#"["scripts/flaky.sh"]"#,
            &["/repo/scripts/flaky.sh"],
            0,
        );
        let mut rows = apply_ops(&[], &plan_checks_mirror_sync(&[], &[base_cfg.clone()]).unwrap());
        rows[0].fault_count = 1;

        // Changing env + timeout preserves fault_count = 1.
        base_cfg.timeout = 20.0;
        base_cfg.env.insert("FOO".into(), "bar".into());
        let ops1 = plan_checks_mirror_sync(&rows, &[base_cfg.clone()]).unwrap();
        assert_eq!(ops1.len(), 1);
        match &ops1[0] {
            MirrorOp::Update(v) => {
                assert_eq!(v.fault_count, 1);
                assert_eq!(v.timeout, 20.0);
                assert_eq!(v.env, r#"{"FOO": "bar"}"#);
            }
            other => panic!("expected Update, got {other:?}"),
        }

        // Simulate one more failure (fault_count = 2), then change command -> resets to 0.
        let mut rows2 = apply_ops(&rows, &ops1);
        rows2[0].fault_count = 2;

        let mut v2_cfg = base_cfg;
        v2_cfg.command = r#"["scripts/flaky_v2.sh"]"#.into();
        v2_cfg.argv = vec!["/repo/scripts/flaky_v2.sh".into()];
        v2_cfg.command_identity = format_json_string_array(&v2_cfg.argv);
        v2_cfg.env.clear();
        let ops2 = plan_checks_mirror_sync(&rows2, &[v2_cfg.clone()]).unwrap();
        assert_eq!(ops2.len(), 1);
        match &ops2[0] {
            MirrorOp::Update(v) => {
                assert_eq!(v.fault_count, 0);
                assert_eq!(v.prev_command, r#"["/repo/scripts/flaky_v2.sh"]"#);
            }
            other => panic!("expected Update, got {other:?}"),
        }

        let rows3 = apply_ops(&rows2, &ops2);
        assert_eq!(plan_checks_mirror_sync(&rows3, &[v2_cfg]).unwrap(), vec![]);
    }

    // --- Ported from test_command_string_and_array_forms_have_distinct_identity_in_mirror_sync ---

    #[test]
    fn c1_mirror_sync_distinguishes_string_and_array_command_identity() {
        let str_cfg = cfg_check(
            "ambig",
            r#"["[\"probe\"]"]"#,
            &[r#"/repo/["probe"]"#],
            0,
        );
        let mut rows = apply_ops(&[], &plan_checks_mirror_sync(&[], &[str_cfg.clone()]).unwrap());
        rows[0].fault_count = 1;

        // Same string command form, timeout changed -> fault_count preserved.
        let mut str_cfg_timeout = str_cfg;
        str_cfg_timeout.timeout = 20.0;
        let ops1 = plan_checks_mirror_sync(&rows, &[str_cfg_timeout]).unwrap();
        assert!(matches!(&ops1[0], MirrorOp::Update(v) if v.fault_count == 1));

        // Switch to array form `["probe"]` -> different command_identity -> fault_count resets to 0.
        let mut rows2 = apply_ops(&rows, &ops1);
        rows2[0].fault_count = 2;
        let mut arr_cfg = cfg_check("ambig", r#"["probe"]"#, &["/repo/probe"], 0);
        arr_cfg.timeout = 20.0;
        let ops2 = plan_checks_mirror_sync(&rows2, &[arr_cfg]).unwrap();
        assert!(matches!(
            &ops2[0],
            MirrorOp::Update(v) if v.fault_count == 0 && v.prev_command == r#"["/repo/probe"]"#
        ));
    }

    // --- Boundary & fail-closed tests ---

    #[test]
    fn c1_mirror_sync_boundary_empty_inputs_all_disabled_and_reordered() {
        // Both empty -> empty ops.
        assert_eq!(plan_checks_mirror_sync(&[], &[]).unwrap(), vec![]);

        // All checks disabled in config, starting from zero existing rows -> Insert with enabled=false, fault_count=0.
        let mut dis = cfg_check("c1", r#"["a.sh"]"#, &["/repo/a.sh"], 0);
        dis.enabled = false;
        let ops = plan_checks_mirror_sync(&[], &[dis.clone()]).unwrap();
        assert!(matches!(&ops[0], MirrorOp::Insert(v) if !v.enabled && v.fault_count == 0));

        // Empty config disables all existing enabled rows; already disabled fault_count=0 rows are untouched.
        let rows = vec![
            ExistingCheckRow {
                name: "active".into(),
                interval: 60.0,
                command: r#"["a.sh"]"#.into(),
                timeout: 10.0,
                skill: "s".into(),
                env: "{}".into(),
                fault_threshold: 3,
                enabled: true,
                toml_order: 0,
                fault_count: 0,
                prev_command: r#"["/repo/a.sh"]"#.into(),
            },
            ExistingCheckRow {
                name: "already_off".into(),
                interval: 60.0,
                command: r#"["b.sh"]"#.into(),
                timeout: 10.0,
                skill: "s".into(),
                env: "{}".into(),
                fault_threshold: 3,
                enabled: false,
                toml_order: 1,
                fault_count: 0,
                prev_command: r#"["/repo/b.sh"]"#.into(),
            },
            ExistingCheckRow {
                name: "off_with_stale_fault".into(),
                interval: 60.0,
                command: r#"["c.sh"]"#.into(),
                timeout: 10.0,
                skill: "s".into(),
                env: "{}".into(),
                fault_threshold: 3,
                enabled: false,
                toml_order: 2,
                fault_count: 2,
                prev_command: r#"["/repo/c.sh"]"#.into(),
            },
        ];
        let disable_ops = plan_checks_mirror_sync(&rows, &[]).unwrap();
        assert_eq!(
            disable_ops,
            vec![
                MirrorOp::Disable {
                    name: "active".into()
                },
                MirrorOp::Disable {
                    name: "off_with_stale_fault".into()
                },
            ]
        );
        let after = apply_ops(&rows, &disable_ops);
        assert_eq!(plan_checks_mirror_sync(&after, &[]).unwrap(), vec![]);

        // Reordering checks updates `toml_order` while preserving `fault_count`, and is idempotent.
        let mut reordered_a = cfg_check("a", r#"["a.sh"]"#, &["/repo/a.sh"], 0);
        reordered_a.interval = 60.0;
        let mut reordered_b = cfg_check("b", r#"["b.sh"]"#, &["/repo/b.sh"], 1);
        reordered_b.interval = 60.0;
        let mut reordered_rows = apply_ops(
            &[],
            &plan_checks_mirror_sync(&[], &[reordered_a.clone(), reordered_b.clone()]).unwrap(),
        );
        reordered_rows[0].fault_count = 2;
        reordered_rows[1].fault_count = 1;

        reordered_b.toml_order = 0;
        reordered_a.toml_order = 1;
        let reorder_ops =
            plan_checks_mirror_sync(&reordered_rows, &[reordered_b.clone(), reordered_a.clone()])
                .unwrap();
        assert_eq!(reorder_ops.len(), 2);
        assert!(matches!(
            &reorder_ops[0],
            MirrorOp::Update(v) if v.name == "b" && v.toml_order == 0 && v.fault_count == 1
        ));
        assert!(matches!(
            &reorder_ops[1],
            MirrorOp::Update(v) if v.name == "a" && v.toml_order == 1 && v.fault_count == 2
        ));
        let after_reorder = apply_ops(&reordered_rows, &reorder_ops);
        assert_eq!(
            plan_checks_mirror_sync(&after_reorder, &[reordered_b, reordered_a]).unwrap(),
            vec![]
        );
    }

    #[test]
    fn c1_mirror_sync_handles_re_enable_same_identity_symlink_and_lowered_threshold() {
        // 1. Symlink path change with unchanged `command_identity` preserves `fault_count`.
        let orig = cfg_check("sym", r#"["scripts/link_a.sh"]"#, &["/repo/scripts/real.sh"], 0);
        let mut rows = apply_ops(&[], &plan_checks_mirror_sync(&[], &[orig]).unwrap());
        rows[0].fault_count = 2;

        let mut new_link = cfg_check("sym", r#"["scripts/link_b.sh"]"#, &["/repo/scripts/real.sh"], 0);
        new_link.fault_threshold = 1; // Lowered below existing fault_count=2 (C7 boundary)
        let ops_sym = plan_checks_mirror_sync(&rows, &[new_link.clone()]).unwrap();
        assert_eq!(ops_sym.len(), 1);
        assert!(matches!(
            &ops_sym[0],
            MirrorOp::Update(v)
                if v.command == r#"["scripts/link_b.sh"]"#
                && v.fault_threshold == 1
                && v.fault_count == 2
        ));
        let rows2 = apply_ops(&rows, &ops_sym);
        assert_eq!(plan_checks_mirror_sync(&rows2, &[new_link.clone()]).unwrap(), vec![]);

        // 2. Disabling in TOML resets `fault_count` to 0, then stays idempotent, then re-enabling sets `enabled=true`.
        let mut disabled_cfg = new_link.clone();
        disabled_cfg.enabled = false;
        let ops_dis = plan_checks_mirror_sync(&rows2, &[disabled_cfg.clone()]).unwrap();
        assert_eq!(ops_dis.len(), 1);
        assert!(matches!(
            &ops_dis[0],
            MirrorOp::Update(v) if !v.enabled && v.fault_count == 0
        ));
        let rows3 = apply_ops(&rows2, &ops_dis);
        assert_eq!(plan_checks_mirror_sync(&rows3, &[disabled_cfg]).unwrap(), vec![]);

        let ops_reenable = plan_checks_mirror_sync(&rows3, &[new_link.clone()]).unwrap();
        assert_eq!(ops_reenable.len(), 1);
        assert!(matches!(
            &ops_reenable[0],
            MirrorOp::Update(v) if v.enabled && v.fault_count == 0
        ));
        let rows4 = apply_ops(&rows3, &ops_reenable);
        assert_eq!(plan_checks_mirror_sync(&rows4, &[new_link]).unwrap(), vec![]);
    }

    #[test]
    fn c1_mirror_sync_rejects_invalid_and_duplicate_inputs_fail_closed() {
        let valid = cfg_check("c1", r#"["a.sh"]"#, &["/repo/a.sh"], 0);

        // Duplicate configured checks.
        let err = plan_checks_mirror_sync(&[], &[valid.clone(), valid.clone()]).unwrap_err();
        assert_eq!(err.code(), "duplicate_configured_check");

        // Duplicate existing rows.
        let existing_row = ExistingCheckRow {
            name: "c1".into(),
            interval: 60.0,
            command: r#"["a.sh"]"#.into(),
            timeout: 10.0,
            skill: "s".into(),
            env: "{}".into(),
            fault_threshold: 3,
            enabled: true,
            toml_order: 0,
            fault_count: 0,
            prev_command: r#"["/repo/a.sh"]"#.into(),
        };
        let err =
            plan_checks_mirror_sync(&[existing_row.clone(), existing_row.clone()], &[]).unwrap_err();
        assert_eq!(err.code(), "duplicate_existing_check");

        // Negative fault_count in existing row.
        let mut neg_fc = existing_row;
        neg_fc.fault_count = -1;
        assert_eq!(
            plan_checks_mirror_sync(&[neg_fc], &[]).unwrap_err().code(),
            "invalid_existing_check"
        );

        // Invalid configured check (e.g. fault_threshold == 0 or negative toml_order).
        let mut bad_cfg = valid.clone();
        bad_cfg.fault_threshold = 0;
        assert_eq!(
            plan_checks_mirror_sync(&[], &[bad_cfg]).unwrap_err().code(),
            "invalid_configured_check"
        );

        let mut neg_order = valid;
        neg_order.toml_order = -1;
        assert_eq!(
            plan_checks_mirror_sync(&[], &[neg_order]).unwrap_err().code(),
            "invalid_configured_check"
        );
    }

    #[test]
    fn c1_mirror_sync_rejects_empty_argv_and_mismatched_command_identity() {
        // (a) Empty argv is rejected, both with a non-empty command_identity and with "[]".
        let mut empty_argv = cfg_check("c1", r#"["a.sh"]"#, &["/repo/a.sh"], 0);
        empty_argv.argv.clear();
        let err = plan_checks_mirror_sync(&[], &[empty_argv]).unwrap_err();
        assert!(matches!(
            err,
            MirrorError::InvalidConfiguredCheck { ref name, .. } if name == "c1"
        ));

        let mut empty_argv_matching_json = cfg_check("c1", r#"["a.sh"]"#, &["/repo/a.sh"], 0);
        empty_argv_matching_json.argv.clear();
        empty_argv_matching_json.command_identity = "[]".into();
        let err = plan_checks_mirror_sync(&[], &[empty_argv_matching_json]).unwrap_err();
        assert!(matches!(
            err,
            MirrorError::InvalidConfiguredCheck { ref name, .. } if name == "c1"
        ));

        // (b) Changing argv while keeping the old command_identity is rejected before planning
        //     (prevents inheriting fault_count from the previous command).
        let existing_rows = vec![ExistingCheckRow {
            name: "flaky".into(),
            interval: 60.0,
            command: r#"["a.sh"]"#.into(),
            timeout: 10.0,
            skill: "s1".into(),
            env: "{}".into(),
            fault_threshold: 3,
            enabled: true,
            toml_order: 0,
            fault_count: 2,
            prev_command: r#"["/repo/a.sh"]"#.into(),
        }];
        let mut stale_identity = cfg_check("flaky", r#"["a.sh"]"#, &["/repo/a.sh"], 0);
        stale_identity.command = r#"["b.sh"]"#.into();
        stale_identity.argv = vec!["/repo/b.sh".into()];
        let err = plan_checks_mirror_sync(&existing_rows, &[stale_identity]).unwrap_err();
        assert!(matches!(
            err,
            MirrorError::InvalidConfiguredCheck { ref name, .. } if name == "flaky"
        ));

        // Multi-element argv with non-canonical JSON spacing is also rejected.
        let mut non_canonical = cfg_check("multi", r#"["a.sh", "--flag"]"#, &["/repo/a.sh", "--flag"], 0);
        non_canonical.command_identity = r#"["/repo/a.sh","--flag"]"#.into();
        assert_eq!(
            plan_checks_mirror_sync(&[], &[non_canonical])
                .unwrap_err()
                .code(),
            "invalid_configured_check"
        );

        // (c) Consistent single-element and multi-element argv configurations succeed,
        //     including empty strings in secondary arguments.
        let single_ok = cfg_check("single", r#"["a.sh"]"#, &["/repo/a.sh"], 0);
        let multi_ok = cfg_check("multi", r#"["a.sh", "--flag"]"#, &["/repo/a.sh", "--flag"], 1);
        let empty_arg_ok = cfg_check("empty_arg", r#"["a.sh", ""]"#, &["/repo/a.sh", ""], 2);
        let multi_x_ok = cfg_check("multi_x", r#"["a.sh", "x"]"#, &["/repo/a.sh", "x"], 3);
        assert_eq!(multi_ok.command_identity, r#"["/repo/a.sh", "--flag"]"#);
        let ops = plan_checks_mirror_sync(
            &[],
            &[
                single_ok.clone(),
                multi_ok.clone(),
                empty_arg_ok.clone(),
                multi_x_ok.clone(),
            ],
        )
        .unwrap();
        assert_eq!(ops.len(), 4);
        let rows = apply_ops(&[], &ops);
        assert_eq!(
            plan_checks_mirror_sync(&rows, &[single_ok, multi_ok, empty_arg_ok, multi_x_ok])
                .unwrap(),
            vec![]
        );
    }

    #[test]
    fn c1_mirror_sync_validates_argv_content_matching_config_rules() {
        // Rejected even when command_identity is canonically formatted from the invalid argv.
        for bad_argv in [
            vec![""],
            vec!["  "],
            vec!["\t\n"],
            vec!["a\0b"],
            vec!["/repo/a.sh", "a\0b"],
        ] {
            let bad = cfg_check("bad_argv", r#"["a.sh"]"#, &bad_argv, 0);
            let err = plan_checks_mirror_sync(&[], &[bad]).unwrap_err();
            assert!(
                matches!(
                    err,
                    MirrorError::InvalidConfiguredCheck { ref name, .. } if name == "bad_argv"
                ),
                "expected InvalidConfiguredCheck for argv {bad_argv:?}, got {err:?}"
            );
        }

        // Accepted when argv[0] is non-blank without NUL and secondary elements are empty or normal.
        let empty_secondary = cfg_check("ok_empty_arg", r#"["a.sh", ""]"#, &["/repo/a.sh", ""], 0);
        let normal_secondary = cfg_check("ok_x_arg", r#"["a.sh", "x"]"#, &["/repo/a.sh", "x"], 1);
        let ops = plan_checks_mirror_sync(&[], &[empty_secondary.clone(), normal_secondary.clone()])
            .unwrap();
        assert_eq!(ops.len(), 2);
        let rows = apply_ops(&[], &ops);
        assert_eq!(
            plan_checks_mirror_sync(&rows, &[empty_secondary, normal_secondary]).unwrap(),
            vec![]
        );
    }

    #[test]
    fn c1_mirror_sync_enforces_command_format_and_clean_absolute_argv0() {
        // F2: invalid command forms (whitespace, non-JSON, JSON-escaped NUL, non-canonical spacing, arg mismatch).
        let bad_commands = [
            ("", vec!["/repo/a.sh"]),
            ("   ", vec!["/repo/a.sh"]),
            ("not json", vec!["/repo/a.sh"]),
            (r#"["   "]"#, vec!["/repo/a.sh"]),
            (r#"["a\u0000b"]"#, vec!["/repo/a.sh"]),
            (r#"["a.sh", "x\u0000y"]"#, vec!["/repo/a.sh", "xy"]),
            (r#"["a.sh","--flag"]"#, vec!["/repo/a.sh", "--flag"]),
            (r#"["a.sh", "--other"]"#, vec!["/repo/a.sh", "--flag"]),
            (r#"["a.sh"]"#, vec!["/repo/a.sh", "--flag"]),
            (r#"["a.sh", "--flag"]"#, vec!["/repo/a.sh"]),
        ];
        for (cmd, argv) in bad_commands {
            let bad = cfg_check("bad_cmd", cmd, &argv, 0);
            let err = plan_checks_mirror_sync(&[], &[bad]).unwrap_err();
            assert_eq!(
                err.code(),
                "invalid_configured_check",
                "expected invalid_configured_check for command={cmd:?}, argv={argv:?}"
            );
        }

        // F2: argv[0] must be a clean absolute path (single-element and multi-element).
        for bad_argv in [
            vec!["scripts/a.sh"],
            vec!["scripts/a.sh", "--flag"],
            vec!["/repo/../a.sh"],
            vec!["/repo/./a.sh", "--flag"],
            vec!["/repo//a.sh"],
            vec!["/repo/a.sh/"],
        ] {
            let mut cmd_parts = vec!["scripts/a.sh"];
            cmd_parts.extend_from_slice(&bad_argv[1..]);
            let cmd = format_json_string_array(
                &cmd_parts.iter().map(|s| (*s).to_string()).collect::<Vec<_>>(),
            );
            let bad = cfg_check("bad_argv0", &cmd, &bad_argv, 0);
            let err = plan_checks_mirror_sync(&[], &[bad]).unwrap_err();
            assert_eq!(
                err.code(),
                "invalid_configured_check",
                "expected invalid_configured_check for argv={bad_argv:?}"
            );
        }

        // Boundary: valid 1-element and multi-element argv with clean absolute argv[0] pass.
        let one = cfg_check("one", r#"["scripts/a.sh"]"#, &["/repo/scripts/a.sh"], 0);
        let multi = cfg_check(
            "multi",
            r#"["scripts/a.sh", "--flag"]"#,
            &["/repo/scripts/a.sh", "--flag"],
            1,
        );
        let ops = plan_checks_mirror_sync(&[], &[one, multi]).unwrap();
        assert_eq!(ops.len(), 2);
    }

    #[test]
    fn c1_mirror_sync_rejects_root_argv0() {
        // `is_clean_absolute_path("/")` stays true for `checkout_root`,
        // while `validate_configured_check` rejects `argv[0] == "/"` because
        // `validate_config` requires executables strictly inside the checkout.
        assert!(is_clean_absolute_path("/"));

        for bad_argv in [vec!["/"], vec!["/", "--flag"]] {
            let cmd = format_json_string_array(
                &bad_argv.iter().map(|s| (*s).to_string()).collect::<Vec<_>>(),
            );
            let bad = cfg_check("root_cmd", &cmd, &bad_argv, 0);
            let err = plan_checks_mirror_sync(&[], &[bad]).unwrap_err();
            assert!(
                matches!(
                    err,
                    MirrorError::InvalidConfiguredCheck { ref name, .. } if name == "root_cmd"
                ),
                "expected InvalidConfiguredCheck for argv={bad_argv:?}, got {err:?}"
            );
        }
    }

    #[test]
    fn c1_mirror_sync_rejects_corrupted_existing_rows_fail_closed() {
        let base = ExistingCheckRow {
            name: "c1".into(),
            interval: 60.0,
            command: r#"["a.sh"]"#.into(),
            timeout: 10.0,
            skill: "s".into(),
            env: "{}".into(),
            fault_threshold: 3,
            enabled: true,
            toml_order: 0,
            fault_count: 0,
            prev_command: r#"["/repo/a.sh"]"#.into(),
        };

        let mut cases: Vec<(&str, ExistingCheckRow)> = Vec::new();
        for (label, mutate) in [
            ("blank name", Box::new(|r: &mut ExistingCheckRow| r.name = "   \t".into()) as Box<dyn Fn(&mut ExistingCheckRow)>),
            ("nul name", Box::new(|r: &mut ExistingCheckRow| r.name = "a\0b".into())),
            ("zero interval", Box::new(|r: &mut ExistingCheckRow| r.interval = 0.0)),
            ("negative interval", Box::new(|r: &mut ExistingCheckRow| r.interval = -1.0)),
            ("zero timeout", Box::new(|r: &mut ExistingCheckRow| r.timeout = 0.0)),
            ("negative timeout", Box::new(|r: &mut ExistingCheckRow| r.timeout = -5.0)),
            ("overmax timeout", Box::new(|r: &mut ExistingCheckRow| r.timeout = 180.1)),
            ("zero fault_threshold", Box::new(|r: &mut ExistingCheckRow| r.fault_threshold = 0)),
            ("negative fault_count", Box::new(|r: &mut ExistingCheckRow| r.fault_count = -1)),
            ("negative toml_order", Box::new(|r: &mut ExistingCheckRow| r.toml_order = -1)),
            ("nul command", Box::new(|r: &mut ExistingCheckRow| r.command = "[\"a\0b\"]".into())),
            ("nul prev_command", Box::new(|r: &mut ExistingCheckRow| r.prev_command = "[\"/repo/a\0b\"]".into())),
        ] {
            let mut row = base.clone();
            mutate(&mut row);
            cases.push((label, row));
        }

        for (label, row) in cases {
            let err = plan_checks_mirror_sync(&[row], &[]).unwrap_err();
            assert_eq!(
                err.code(),
                "invalid_existing_check",
                "expected invalid_existing_check for {label}"
            );
        }

        // Empty prev_command (SQLite DEFAULT '') and boundary timeout == 180.0 remain valid.
        let mut boundary_ok = base;
        boundary_ok.timeout = 180.0;
        boundary_ok.prev_command = String::new();
        let ops = plan_checks_mirror_sync(&[boundary_ok], &[]).unwrap();
        assert_eq!(ops, vec![MirrorOp::Disable { name: "c1".into() }]);
    }
}
