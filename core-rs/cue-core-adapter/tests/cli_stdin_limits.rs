use std::io::Write;
use std::process::{Command, Output, Stdio};

use serde_json::{json, Value};

const MAX_STDIN_BYTES: usize = 1024 * 1024;
const MAX_PLAN_MIRROR_SYNC_STDIN_BYTES: usize = 8 * 1024 * 1024;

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
        stdin
            .write_all(stdin_bytes)
            .expect("write request to child stdin");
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
