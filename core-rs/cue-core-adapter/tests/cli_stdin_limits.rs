use std::fmt::Write as _;
use std::io::Write;
use std::process::{Command, Output, Stdio};

use serde_json::{json, Value};

const MAX_STDIN_BYTES: usize = 1024 * 1024;
const MAX_PLAN_MIRROR_SYNC_STDIN_BYTES: usize = 8 * 1024 * 1024;
const MAX_SNAPSHOT_STDIN_BYTES: usize = 64 * 1024 * 1024;

fn run_adapter(stdin_bytes: &[u8]) -> Output {
    let adapter_bin = env!("CARGO_BIN_EXE_cue-core-adapter");
    let mut child = Command::new(adapter_bin)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn cue-core-adapter");

    {
        let mut stdin = child.stdin.take().expect("open child stdin");
        if let Err(err) = stdin.write_all(stdin_bytes) {
            if err.kind() != std::io::ErrorKind::BrokenPipe {
                panic!("write request to child stdin: {err}");
            }
        }
    }

    child
        .wait_with_output()
        .expect("wait for cue-core-adapter")
}

#[test]
fn cli_allows_validate_config_to_plan_mirror_sync_handoff_above_1mib_and_caps_at_8mib() {
    let arg_pad = "a".repeat(4_000);
    let check_defs: Vec<Value> = (0..150)
        .map(|i| {
            json!({
                "name": format!("chk_{i:03}"),
                "interval": 60,
                "command": ["scripts/ok.sh", arg_pad],
                "timeout": 10,
                "skill": "s1"
            })
        })
        .collect();

    let validate_req = json!({
        "op": "validate_config",
        "config": {"checks": check_defs},
        "command_context": {
            "checkout_root": "/repo",
            "resolved_commands": {
                "scripts/ok.sh": {
                    "real_path": "/repo/scripts/ok.sh",
                    "is_file": true
                }
            }
        }
    })
    .to_string();
    assert!(validate_req.len() < MAX_STDIN_BYTES);

    let validate_out = run_adapter(validate_req.as_bytes());
    assert_eq!(
        validate_out.status.code(),
        Some(0),
        "validate_config failed: stderr={}",
        String::from_utf8_lossy(&validate_out.stderr)
    );
    let validated: Value =
        serde_json::from_slice(&validate_out.stdout).expect("valid JSON from validate_config");
    assert_eq!(validated["ok"], true);
    assert_eq!(validated["valid"], true);

    let plan_req = json!({
        "op": "plan_mirror_sync",
        "existing": [],
        "checks": validated["checks"],
    })
    .to_string();
    assert!(plan_req.len() > MAX_STDIN_BYTES);
    assert!(plan_req.len() < MAX_PLAN_MIRROR_SYNC_STDIN_BYTES);

    let plan_out = run_adapter(plan_req.as_bytes());
    assert_eq!(
        plan_out.status.code(),
        Some(0),
        "plan_mirror_sync >1 MiB failed: stderr={}",
        String::from_utf8_lossy(&plan_out.stderr)
    );
    let plan_resp: Value =
        serde_json::from_slice(&plan_out.stdout).expect("valid JSON from plan_mirror_sync");
    assert_eq!(plan_resp["ok"], true);
    assert_eq!(plan_resp["op"], "plan_mirror_sync");
    assert_eq!(plan_resp["count"], 150);

    // Other ops remain capped at 1 MiB.
    let base_validate = r#"{"op":"validate_config","config":{"checks":[]},"command_context":{"checkout_root":"/repo","resolved_commands":{}}}"#;
    let mut oversized_validate = base_validate.as_bytes().to_vec();
    oversized_validate.resize(MAX_STDIN_BYTES + 1, b' ');
    let validate_over_out = run_adapter(&oversized_validate);
    assert_eq!(validate_over_out.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&validate_over_out.stderr).contains("exceeds"));

    // `plan_mirror_sync` exceeding 8 MiB is rejected with exit code 2.
    let base_plan = r#"{"op":"plan_mirror_sync","existing":[],"checks":[]}"#;
    let mut oversized_plan = base_plan.as_bytes().to_vec();
    oversized_plan.resize(MAX_PLAN_MIRROR_SYNC_STDIN_BYTES + 1, b' ');
    let plan_over_out = run_adapter(&oversized_plan);
    assert_eq!(plan_over_out.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&plan_over_out.stderr).contains("exceeds"));
}

fn format_day_hour_min(idx_1_based: usize) -> (usize, usize, usize) {
    let day = 1 + ((idx_1_based - 1) / 1440);
    let min_of_day = (idx_1_based - 1) % 1440;
    (day, min_of_day / 60, min_of_day % 60)
}

#[test]
fn cli_allows_realistic_30d_and_near_limit_snapshots_and_caps_at_64mib() {
    // 1. Realistic 30-day `check_status_data` snapshot (43,200 `check_ticks` rows > 8 MiB)
    //    plus `check_runs` and `checks`, with `unnotified_tasks: null` (missing `check_tasks`).
    let tick_count = 43_200_usize;
    let mut ticks_json = String::with_capacity(tick_count * 220);
    ticks_json.push('[');
    for i in 1..=tick_count {
        if i > 1 {
            ticks_json.push(',');
        }
        let (day, hour, minute) = format_day_hour_min(i);
        let (status, finished_json, deferred) = if i == tick_count {
            ("ok", format!(r#""2026-10-{day:02}T{hour:02}:{minute:02}:05.000000+00:00""#), 2)
        } else if i == tick_count - 1 {
            ("running", "null".to_string(), 0)
        } else {
            ("ok", format!(r#""2026-10-{day:02}T{hour:02}:{minute:02}:05.000000+00:00""#), 0)
        };
        write!(
            &mut ticks_json,
            r#"{{"id":{i},"started_at":"2026-10-{day:02}T{hour:02}:{minute:02}:00.000000+00:00","finished_at":{finished_json},"status":"{status}","wake_failed":0,"unnotified_tasks":0,"checks_deferred":{deferred},"wake_disabled":0}}"#,
        )
        .unwrap();
    }
    ticks_json.push(']');

    let now_ts = 1_793_404_800.0; // 2026-10-31T00:00:00Z
    let status_req = format!(
        r#"{{"op":"check_status_data","now_ts":{now_ts},"limit":20,"check_ticks":{ticks_json},"unnotified_tasks":null,"check_runs":[{{"started_at":"2026-10-30T23:59:00.000000+00:00","events_deferred":4}}],"checks":[{{"name":"c1","enabled":1,"interval":60.0,"last_started":"2026-10-30T23:55:00.000000+00:00","last_actual_started_at":"2026-10-30T23:55:00.000000+00:00","last_outcome":"ok_silent"}}]}}"#
    );
    assert!(status_req.len() > MAX_PLAN_MIRROR_SYNC_STDIN_BYTES);
    assert!(status_req.len() < MAX_SNAPSHOT_STDIN_BYTES);

    let status_out = run_adapter(status_req.as_bytes());
    assert_eq!(
        status_out.status.code(),
        Some(0),
        "30d check_status_data failed: stderr={}",
        String::from_utf8_lossy(&status_out.stderr)
    );
    let status_resp: Value = serde_json::from_slice(&status_out.stdout).expect("valid JSON");
    assert_eq!(status_resp["ok"], true);
    assert_eq!(status_resp["op"], "check_status_data");
    assert_eq!(status_resp["recent_ticks"].as_array().unwrap().len(), 20);
    assert_eq!(status_resp["running_leftover_count"], 1);
    assert_eq!(status_resp["running_in_progress_count"], 0);
    assert_eq!(status_resp["unnotified_tasks"], 0);
    assert_eq!(status_resp["checks_deferred_24h"], json!({"total": 2, "ticks": 1}));
    assert_eq!(status_resp["events_deferred_24h"], 4);
    assert_eq!(status_resp["max_overdue_check"], "c1");
    assert_eq!(status_resp["max_overdue_sec"], 240.0);

    // 2. Large snapshot near the 64 MiB upper bound (> 55 MiB of real `select_prune_targets` rows,
    //    no whitespace padding) is processed accurately through stdin.
    let prune_run_count = 840_000_usize;
    let mut runs_json = String::with_capacity(prune_run_count * 90);
    runs_json.push('[');
    for i in 1..=prune_run_count {
        if i > 1 {
            runs_json.push(',');
        }
        let ts = if i <= 250 {
            "2026-09-01T00:00:00.000000+00:00"
        } else {
            "2026-10-30T00:00:00.000000+00:00"
        };
        let tick_id = if i <= 250 { 1 } else { 2 };
        write!(
            &mut runs_json,
            r#"{{"id":{i},"tick_id":{tick_id},"started_at":"{ts}"}}"#,
        )
        .unwrap();
    }
    runs_json.push(']');

    let near_limit_req = format!(
        r#"{{"op":"select_prune_targets","cutoff_at":"2026-10-01T00:00:00.000000+00:00","current_tick_id":999,"batch_size":200,"runs":{runs_json},"ticks":[{{"id":1,"started_at":"2026-09-01T00:00:00.000000+00:00","has_runs":true}},{{"id":2,"started_at":"2026-10-30T00:00:00.000000+00:00","has_runs":true}}]}}"#
    );
    assert!(
        near_limit_req.len() > 55 * 1024 * 1024 && near_limit_req.len() < MAX_SNAPSHOT_STDIN_BYTES,
        "near-limit select_prune_targets size ({}) should sit between 55 MiB and 64 MiB",
        near_limit_req.len()
    );
    let prune_out = run_adapter(near_limit_req.as_bytes());
    assert_eq!(
        prune_out.status.code(),
        Some(0),
        "near-limit select_prune_targets failed: stderr={}",
        String::from_utf8_lossy(&prune_out.stderr)
    );
    let prune_resp: Value = serde_json::from_slice(&prune_out.stdout).expect("valid JSON");
    assert_eq!(prune_resp["ok"], true);
    assert_eq!(prune_resp["run_ids"].as_array().unwrap().len(), 200);
    assert_eq!(prune_resp["tick_ids"], json!([]));

    // 3. Other snapshot ops (`check_list_data`, `check_event_keys`, `wake_prepare`,
    //    `wake_evaluate_pass`, `detect_stagnation`) also succeed above 1 MiB.
    let list_runs_count = 15_000_usize;
    let mut list_runs_json = String::with_capacity(list_runs_count * 180);
    list_runs_json.push('[');
    for i in 1..=list_runs_count {
        if i > 1 {
            list_runs_json.push(',');
        }
        write!(
            &mut list_runs_json,
            r#"{{"id":{i},"check_name":"c1","started_at":"2026-10-30T00:00:00.000000+00:00","finished_at":"2026-10-30T00:00:01.000000+00:00","exit_code":0,"outcome":"ok_silent"}}"#,
        )
        .unwrap();
    }
    list_runs_json.push(']');
    let list_req = format!(
        r#"{{"op":"check_list_data","include_diagnostics":false,"checks":[{{"name":"c1","enabled":1,"interval":60.0,"command":"[\"scripts/ok.sh\"]","skill":"s1","timeout":10.0,"fault_threshold":3,"fault_count":1,"toml_order":0}}],"check_runs":{list_runs_json}}}"#
    );
    assert!(list_req.len() > MAX_STDIN_BYTES);
    let list_out = run_adapter(list_req.as_bytes());
    assert_eq!(list_out.status.code(), Some(0));
    let list_resp: Value = serde_json::from_slice(&list_out.stdout).expect("valid JSON");
    assert_eq!(list_resp["checks"][0]["last_run"]["outcome"], "ok_silent");

    let task_rows_count = 12_000_usize;
    let mut wake_rows_json = String::with_capacity(task_rows_count * 320);
    let mut ev_rows_json = String::with_capacity(task_rows_count * 100);
    let mut stag_rows_json = String::with_capacity(task_rows_count * 120);
    wake_rows_json.push('[');
    ev_rows_json.push('[');
    stag_rows_json.push('[');
    for i in 1..=task_rows_count {
        if i > 1 {
            wake_rows_json.push(',');
            ev_rows_json.push(',');
            stag_rows_json.push(',');
        }
        write!(
            &mut wake_rows_json,
            r#"{{"task_id":"task_{i:06}","check_name":"c1","kind":"event","dedup_key":"key_{i:06}_padding_01234567890123456789","skill":"s1","needs_wake":1,"notified_at":null,"last_wake_attempt_at":null,"created_at":"2026-10-30T00:00:00.000000+00:00","task":{{"lane":"todo","pane":"","run":""}}}}"#,
        )
        .unwrap();
        write!(
            &mut ev_rows_json,
            r#"{{"check_name":"c1","kind":"event","dedup_key":"key_{i:06}_padding_0123456789012345678901234567890123456789"}}"#,
        )
        .unwrap();
        write!(
            &mut stag_rows_json,
            r#"{{"task_id":"task_{i:06}_padding_012345678901234567890123456789","kind":"event","lane":"done","created_at":"2026-10-30T00:00:00.000000+00:00"}}"#,
        )
        .unwrap();
    }
    wake_rows_json.push(']');
    ev_rows_json.push(']');
    stag_rows_json.push(']');

    let wake_prep_req = format!(
        r#"{{"op":"wake_prepare","rows":{wake_rows_json},"skip_task_ids":[],"delivery_enabled":true}}"#
    );
    assert!(wake_prep_req.len() > MAX_STDIN_BYTES);
    let wake_prep_out = run_adapter(wake_prep_req.as_bytes());
    assert_eq!(wake_prep_out.status.code(), Some(0));
    let wake_prep_resp: Value = serde_json::from_slice(&wake_prep_out.stdout).expect("valid JSON");
    assert_eq!(
        wake_prep_resp["candidates"].as_array().unwrap().len(),
        task_rows_count
    );

    let first_task_id = wake_prep_resp["candidates"][0]["task_id"]
        .as_str()
        .expect("first candidate task_id");
    let wake_eval_req = json!({
        "op": "wake_evaluate_pass",
        "candidates": wake_prep_resp["candidates"],
        "outcomes": [
            {
                "task_id": first_task_id,
                "delivered": false,
                "attempt_at": null,
                "remaining_budget_sec": 4.0,
            }
        ],
        "item_timeout_sec": 5.0,
        "cb_limit": 2,
    })
    .to_string();
    assert!(wake_eval_req.len() > MAX_STDIN_BYTES);
    let wake_eval_out = run_adapter(wake_eval_req.as_bytes());
    assert_eq!(
        wake_eval_out.status.code(),
        Some(0),
        "wake_evaluate_pass failed: stdout={}, stderr={}",
        String::from_utf8_lossy(&wake_eval_out.stdout),
        String::from_utf8_lossy(&wake_eval_out.stderr),
    );
    let wake_eval_resp: Value = serde_json::from_slice(&wake_eval_out.stdout).expect("valid JSON");
    assert_eq!(wake_eval_resp["truncated"], true);

    let ev_req = format!(
        r#"{{"op":"check_event_keys","check_name":"c1","keys":["key_000001_padding_0123456789012345678901234567890123456789"],"check_tasks":{ev_rows_json}}}"#
    );
    assert!(ev_req.len() > MAX_STDIN_BYTES);
    let ev_out = run_adapter(ev_req.as_bytes());
    assert_eq!(ev_out.status.code(), Some(0));
    let ev_resp: Value = serde_json::from_slice(&ev_out.stdout).expect("valid JSON");
    assert_eq!(ev_resp["keys"].as_array().unwrap().len(), 1);

    let stag_req = format!(
        r#"{{"op":"detect_stagnation","config":{{"enabled":true,"threshold_seconds":7200}},"now_ts":{now_ts},"candidates":{stag_rows_json},"open_notice":null,"last_done_at":null}}"#
    );
    assert!(stag_req.len() > MAX_STDIN_BYTES);
    let stag_out = run_adapter(stag_req.as_bytes());
    assert_eq!(stag_out.status.code(), Some(0));
    let stag_resp: Value = serde_json::from_slice(&stag_out.stdout).expect("valid JSON");
    assert_eq!(stag_resp["action"], "none");

    // 3b. `difftest_run` (`op` omitted, carrying `open_tasks` DB snapshot) succeeds above 1 MiB
    //     and caps at 64 MiB, while raw_stdout > 64 KiB remains rejected as `failed_output`.
    let long_name = "c".repeat(600);
    let open_tasks_json: Vec<Value> = (0..1700)
        .map(|i| {
            json!({
                "task_id": format!("{i:032x}"),
                "check_name": long_name,
                "kind": "event",
                "dedup_key": format!("k{i:04}"),
                "lane": "todo",
            })
        })
        .collect();
    let parsed_events_json: Vec<Value> = (0..1700)
        .map(|i| {
            json!({
                "dedup_key": format!("k{i:04}"),
                "title": "t",
                "body": "",
            })
        })
        .collect();
    let difftest_req = json!({
        "schema": 1,
        "tick": {"started_at": "2023-11-14T22:00:00+00:00"},
        "run": {
            "check_name": long_name,
            "started_at": "2023-11-14T22:00:01+00:00",
            "finished_at": "2023-11-14T22:00:02+00:00",
            "exit_code": 0,
            "aborted": false,
            "stdout_excerpt": "",
            "stderr_excerpt": "",
            "clock_anomaly": 0,
            "fidelity": {"timed_out": false},
        },
        "checks": [{"name": long_name, "skill": "s1", "fault_threshold": 3, "fault_count": 0}],
        "open_tasks": open_tasks_json,
        "parsed_events": parsed_events_json,
    })
    .to_string();
    assert!(difftest_req.len() > MAX_STDIN_BYTES);
    assert!(difftest_req.len() < MAX_SNAPSHOT_STDIN_BYTES);
    let difftest_out = run_adapter(difftest_req.as_bytes());
    assert_eq!(
        difftest_out.status.code(),
        Some(0),
        "difftest_run >1 MiB failed: stderr={}",
        String::from_utf8_lossy(&difftest_out.stderr)
    );
    let difftest_resp: Value = serde_json::from_slice(&difftest_out.stdout).expect("valid JSON");
    assert_eq!(difftest_resp["outcome"], "suppressed");

    let mut oversized_difftest = r#"{"schema":1,"run":{"check_name":"c1","started_at":"2023-11-14T22:13:21Z","finished_at":"2023-11-14T22:13:22Z","exit_code":0,"aborted":false,"stdout_excerpt":"","stderr_excerpt":""},"checks":[{"name":"c1","skill":"s1","fault_threshold":3,"fault_count":0}],"open_tasks":[]}"#
        .as_bytes()
        .to_vec();
    oversized_difftest.resize(MAX_SNAPSHOT_STDIN_BYTES + 1, b' ');
    let difftest_over_out = run_adapter(&oversized_difftest);
    assert_eq!(difftest_over_out.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&difftest_over_out.stderr).contains("exceeds"));

    // 4. Snapshot ops exceeding 64 MiB are rejected with exit code 2.
    let base_status = r#"{"op":"check_status_data","now_ts":1700000500.0,"limit":20,"check_ticks":null,"unnotified_tasks":null,"check_runs":null,"checks":null}"#;
    let mut oversized_status = base_status.as_bytes().to_vec();
    oversized_status.resize(MAX_SNAPSHOT_STDIN_BYTES + 1, b' ');
    let status_over_out = run_adapter(&oversized_status);
    assert_eq!(status_over_out.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&status_over_out.stderr).contains("exceeds"));

    // 5. Non-snapshot ops remain capped at 1 MiB.
    for base in [
        r#"{"op":"select_due","tick_started_ts":1000.0,"checks":[]}"#,
        r#"{"op":"finalize_tick","tick_id":1,"proposed_status":"ok","proposed_exit_code":0,"started_at":"2023-11-14T22:13:20Z","finished_at":"2023-11-14T22:13:21Z","checks_deferred":0,"wake_failed":0,"unnotified_tasks":0,"elapsed_sec":1.0,"error_msg":null,"db_error":null,"end_wake_skipped":false}"#,
        r#"{"op":"wake_plan_delivery","candidate":{"task_id":"t1","check_name":"c1","kind":"event","skill":"s1"},"issue_result":null}"#,
        r#"{"op":"wake_format_reasons","reasons":[],"limit":200}"#,
    ] {
        let mut over = base.as_bytes().to_vec();
        over.resize(MAX_STDIN_BYTES + 1, b' ');
        let out = run_adapter(&over);
        assert_eq!(out.status.code(), Some(2), "expected exit 2 for {base}");
        assert!(String::from_utf8_lossy(&out.stderr).contains("exceeds"));
    }
}
