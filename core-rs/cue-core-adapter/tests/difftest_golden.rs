#[cfg(not(unix))]
use std::collections::hash_map::RandomState;
use std::fmt::Write as _;
use std::fs::{self, DirBuilder, Permissions};
#[cfg(unix)]
use std::fs::File;
#[cfg(not(unix))]
use std::hash::{BuildHasher, Hasher};
#[cfg(unix)]
use std::io::{Read, Write};
#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use serde_json::Value;

fn random_hex_16() -> String {
    let mut bytes = [0u8; 16];
    #[cfg(unix)]
    {
        File::open("/dev/urandom")
            .and_then(|mut file| file.read_exact(&mut bytes))
            .expect("read /dev/urandom for temp dir suffix");
    }
    #[cfg(not(unix))]
    {
        let h1 = RandomState::new().build_hasher().finish().to_le_bytes();
        let h2 = RandomState::new().build_hasher().finish().to_le_bytes();
        bytes[..8].copy_from_slice(&h1);
        bytes[8..].copy_from_slice(&h2);
    }
    let mut hex = String::with_capacity(32);
    for b in bytes {
        let _ = write!(hex, "{b:02x}");
    }
    hex
}

fn shell_quote(arg: &str) -> String {
    let mut quoted = String::with_capacity(arg.len() + 2);
    quoted.push('\'');
    for ch in arg.chars() {
        if ch == '\'' {
            quoted.push_str("'\\''");
        } else {
            quoted.push(ch);
        }
    }
    quoted.push('\'');
    quoted
}

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(prefix: &str) -> Self {
        let base = std::env::temp_dir();
        for _ in 0..16 {
            let candidate = base.join(format!("{prefix}-{}", random_hex_16()));
            let mut builder = DirBuilder::new();
            #[cfg(unix)]
            builder.mode(0o700);
            match builder.create(&candidate) {
                Ok(()) => {
                    #[cfg(unix)]
                    {
                        let meta =
                            fs::symlink_metadata(&candidate).expect("stat newly created temp dir");
                        assert!(
                            !meta.file_type().is_symlink() && meta.is_dir(),
                            "temp dir must be a real directory: {}",
                            candidate.display()
                        );
                        fs::set_permissions(&candidate, Permissions::from_mode(0o700))
                            .expect("chmod 0700 temp dir");
                        let mode = fs::symlink_metadata(&candidate)
                            .expect("restat temp dir")
                            .permissions()
                            .mode()
                            & 0o777;
                        assert_eq!(mode, 0o700, "temp dir permissions must be 0700");
                    }
                    return Self { path: candidate };
                }
                Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(err) => panic!(
                    "failed to create temp dir {}: {err}",
                    candidate.display()
                ),
            }
        }
        panic!(
            "exhausted attempts creating unique temp dir under {}",
            base.display()
        );
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        // Best-effort cleanup: ignore removal errors so Drop never panics or
        // masks an earlier test failure during unwinding.
        let _ = fs::remove_dir_all(&self.path);
    }
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("core-rs dir")
        .parent()
        .expect("repo root")
        .to_path_buf()
}

fn build_synthetic_ledger_and_golden(root: &Path, workdir: &Path) -> PathBuf {
    let app_py = root.join("app.py");
    let difftest_py = root.join("scripts").join("difftest.py");
    assert!(
        app_py.is_file(),
        "reference implementation missing: {}",
        app_py.display()
    );
    assert!(
        difftest_py.is_file(),
        "difftest driver missing: {}",
        difftest_py.display()
    );

    let db_path = workdir.join("synthetic.sqlite3");
    let golden_path = workdir.join("synthetic-golden.jsonl");

    let script = r##"
import json
import sqlite3
import sys
from pathlib import Path

root = Path(sys.argv[1])
db_path = Path(sys.argv[2])
golden_path = Path(sys.argv[3])
sys.path.insert(0, str(root))

import app
from scripts import difftest

app.ensure_check_schema(str(db_path))

checks = [
    ("silent", "silent-skill", 3),
    ("eventy", "event-skill", 3),
    ("capper", "cap-skill", 3),
    ("flaky", "flaky-skill", 2),
    ("badout", "bad-skill", 3),
    ("timeouty", "to-skill", 2),
    ("aborter", "ab-skill", 1),
    ("null_exit", "nx-skill", 1),
]

with app._check_db(str(db_path)) as conn:
    for idx, (name, skill, threshold) in enumerate(checks):
        conn.execute(
            """INSERT INTO checks(
                   name, interval, command, timeout, skill, env, fault_threshold, enabled,
                   toml_order, last_started, last_actual_started_at, last_outcome,
                   fault_count, prev_command, updated_at)
               VALUES(?, 60, 'cmd', 10, ?, '{}', ?, 1, ?, NULL, NULL, NULL, 0, '', '2023-11-14T22:00:00.000000+00:00')""",
            (name, skill, threshold, idx),
        )
    for tick_id, ts in (
        (1, "2023-11-14T22:01:00.000000+00:00"),
        (2, "2023-11-14T22:02:00.000000+00:00"),
        (3, "2023-11-14T22:03:00.000000+00:00"),
        (4, "2023-11-14T22:04:00.000000+00:00"),
    ):
        conn.execute(
            """INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                       unnotified_tasks, checks_deferred, wake_disabled)
               VALUES(?, ?, ?, 'ok', 0, 0, 0, 1)""",
            (tick_id, ts, ts),
        )

def chk_cfg(name):
    for n, skill, threshold in checks:
        if n == name:
            return {
                "name": n, "skill": skill, "fault_threshold": threshold,
                "clock_anomaly": False, "interval": 60.0, "timeout": 10.0,
                "env": {}, "argv": [],
            }
    raise KeyError(name)

def run_commit(tick_id, name, ts, *, exit_code=0, stdout=b"", stderr=b"", timed_out=False, aborted=False):
    return app.commit_check_run(
        str(db_path), tick_id, chk_cfg(name), ts, ts, ts,
        exit_code=exit_code, raw_stdout=stdout, raw_stderr=stderr,
        timed_out=timed_out, aborted=aborted,
    )

t1 = "2023-11-14T22:01:00.000000+00:00"
t2 = "2023-11-14T22:02:00.000000+00:00"
t3 = "2023-11-14T22:03:00.000000+00:00"
t4 = "2023-11-14T22:04:00.000000+00:00"

# Tick 1: ok_silent, fired (keyed + keyless), 20-cap overflow, failed_exit #1, failed_output, aborted, null exit_code
run_commit(1, "silent", t1)
ev_res = run_commit(1, "eventy", t1, stdout=b'{"key":"k1","title":"ev1","body":"b1"}\n{"title":"ev-nokey","body":"b0"}\n')
cap_lines = "".join(
    json.dumps({"key": f"c{i:02d}", "title": f"t{i}", "body": f"b{i}"}) + "\n"
    for i in range(25)
).encode("utf-8")
run_commit(1, "capper", t1, stdout=cap_lines)
run_commit(1, "flaky", t1, exit_code=1, stderr=b"boom 1\n")
run_commit(1, "badout", t1, stdout=b"not json\n")
run_commit(1, "aborter", t1, exit_code=None, stderr=b"aborted\n", aborted=True)
run_commit(1, "null_exit", t1, exit_code=None, stderr=b"spawn failed\n")

# Tick 2: suppressed, mixed, capper suppressed+fired, flaky reaches threshold -> fault task, timeout
run_commit(2, "eventy", t2, stdout=b'{"key":"k1","title":"ev1","body":"b1"}\n{"key":"k2","title":"ev2","body":"b2"}\n')
run_commit(2, "capper", t2, stdout=cap_lines)
run_commit(2, "flaky", t2, exit_code=1, stderr=b"boom 2\n")
run_commit(2, "timeouty", t2, exit_code=None, timed_out=True, stderr=b"timed out\n")

# Tick 3: all suppressed, flaky blocked by open fault, event namespace isolated from fault
run_commit(3, "eventy", t3, stdout=b'{"key":"k1","title":"ev1","body":"b1"}\n{"key":"k2","title":"ev2","body":"b2"}\n')
run_commit(3, "flaky", t3, exit_code=1, stderr=b"boom 3 (blocked)\n")

# Complete one event and the open fault before Tick 4 (with timestamp between t3 and t4)
t3_done = "2023-11-14T22:03:30.000000+00:00"
store = app.Store(db_path)
ev_tid = ev_res["created_task_ids"][0]
store.reconcile_lane(ev_tid, "done")
with app._check_db(str(db_path)) as conn:
    fault_tid = conn.execute("SELECT task_id FROM check_tasks WHERE check_name='flaky' AND kind='fault'").fetchone()["task_id"]
store.reconcile_lane(fault_tid, "done")
with app._check_db(str(db_path)) as conn:
    conn.execute("UPDATE tasks SET updated_at=? WHERE id IN (?, ?)", (t3_done, ev_tid, fault_tid))

# Tick 4: re-fired after done, flaky restarts accumulation, timeouty reaches threshold 2, badout duplicate key
run_commit(4, "eventy", t4, stdout=b'{"key":"k1","title":"ev1 again","body":"b1"}\n')
run_commit(4, "flaky", t4, exit_code=1, stderr=b"boom 4\n")
run_commit(4, "timeouty", t4, exit_code=None, timed_out=True, stderr=b"timed out 2\n")
run_commit(4, "badout", t4, stdout=b'{"title":"a","body":"1"}\n{"title":"b","body":"2"}\n')

records = difftest.extract_golden(db_path)
difftest._write_jsonl(golden_path, records)
"##;

    let adapter_bin = env!("CARGO_BIN_EXE_cue-core-adapter");
    let output = Command::new("python3")
        .arg("-c")
        .arg(script)
        .arg(root)
        .arg(&db_path)
        .arg(&golden_path)
        .env("DECISION_INBOX_CORE_ADAPTER", adapter_bin)
        .output()
        .expect("run python3 to build synthetic golden");
    assert!(
        output.status.success(),
        "failed to build synthetic golden: stdout={} stderr={}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(
        golden_path.is_file(),
        "synthetic golden missing at {}",
        golden_path.display()
    );
    golden_path
}

#[test]
fn difftest_replay_synthetic_golden_matches_python_zero_mismatches() {
    let root = repo_root();
    let difftest_py = root.join("scripts").join("difftest.py");
    let adapter_bin = env!("CARGO_BIN_EXE_cue-core-adapter");
    assert!(
        Path::new(adapter_bin).is_file(),
        "adapter binary missing: {adapter_bin}"
    );

    let temp = TempDir::new("cue-core-difftest");
    let golden_path = build_synthetic_ledger_and_golden(&root, &temp.path);
    let report_path = temp.path.join("report.json");
    let adapter_cmd = shell_quote(adapter_bin);

    let output = Command::new("python3")
        .arg(&difftest_py)
        .arg("replay")
        .arg("--golden")
        .arg(&golden_path)
        .arg("--adapter-cmd")
        .arg(&adapter_cmd)
        .arg("--out")
        .arg(&report_path)
        .output()
        .expect("run difftest.py replay");

    assert!(
        output.status.success(),
        "difftest replay failed (rc={:?}): stdout={} stderr={} report={}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr),
        fs::read_to_string(&report_path).unwrap_or_default()
    );

    let report: Value =
        serde_json::from_str(&fs::read_to_string(&report_path).expect("read report.json"))
            .expect("parse report.json");

    let summary = &report["summary"];
    let compared = summary["compared_cases"].as_u64().unwrap();
    let matched = summary["matched_cases"].as_u64().unwrap();
    let mismatched = summary["mismatched_cases"].as_u64().unwrap();
    let excluded = summary["excluded_cases"].as_u64().unwrap();

    assert_eq!(compared, 17, "unexpected compared case count: {report}");
    assert_eq!(matched, compared, "not all cases matched: {report}");
    assert_eq!(mismatched, 0, "unexpected mismatches: {report}");
    assert_eq!(excluded, 0, "unexpected excluded cases: {report}");
    assert_eq!(report["mismatches"], serde_json::json!([]));

    // Mutation check: corrupt one golden outcome and confirm replay reports 1 mismatch (not green).
    let golden_lines = fs::read_to_string(&golden_path).expect("read golden");
    let mut mutated_lines = Vec::new();
    let mut mutated_one = false;
    for line in golden_lines.lines() {
        let mut record: Value = serde_json::from_str(line).expect("parse golden line");
        if !mutated_one
            && record["type"] == "run"
            && record["check_name"] == "silent"
            && record["outcome"] == "ok_silent"
        {
            record["outcome"] = serde_json::json!("fired");
            mutated_one = true;
        }
        mutated_lines.push(record.to_string());
    }
    assert!(mutated_one, "failed to find target run to mutate");
    let mutated_golden = temp.path.join("mutated-golden.jsonl");
    fs::write(&mutated_golden, mutated_lines.join("\n") + "\n").expect("write mutated golden");
    let mutated_report_path = temp.path.join("mutated-report.json");

    let mutated_output = Command::new("python3")
        .arg(&difftest_py)
        .arg("replay")
        .arg("--golden")
        .arg(&mutated_golden)
        .arg("--adapter-cmd")
        .arg(&adapter_cmd)
        .arg("--out")
        .arg(&mutated_report_path)
        .output()
        .expect("run difftest.py replay on mutated golden");

    assert_eq!(
        mutated_output.status.code(),
        Some(1),
        "mutated golden should exit 1"
    );
    let mutated_report: Value = serde_json::from_str(
        &fs::read_to_string(&mutated_report_path).expect("read mutated report"),
    )
    .expect("parse mutated report");
    assert_eq!(mutated_report["summary"]["mismatched_cases"], 1);
    assert_eq!(mutated_report["mismatches"][0]["field"], "outcome");
}

#[test]
fn difftest_replay_cli_tick_synthetic_ledger_matches_python() {
    let root = repo_root();
    let app_py = root.join("app.py");
    let difftest_py = root.join("scripts").join("difftest.py");
    assert!(app_py.is_file(), "app.py missing: {}", app_py.display());
    assert!(
        difftest_py.is_file(),
        "difftest.py missing: {}",
        difftest_py.display()
    );
    let adapter_bin = env!("CARGO_BIN_EXE_cue-core-adapter");
    assert!(
        Path::new(adapter_bin).is_file(),
        "adapter binary missing: {adapter_bin}"
    );

    let temp = TempDir::new("cue-core-difftest-cli");
    let golden_path = temp.path.join("cli-golden.jsonl");
    let report_path = temp.path.join("cli-report.json");

    let setup_script = r##"
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

root = Path(sys.argv[1])
work = Path(sys.argv[2])
golden_path = Path(sys.argv[3])

db_path = work / "cue.sqlite3"
repo = work / "checks-repo"
repo.mkdir()

def git(*args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

git("init", "-b", "main")
git("config", "user.email", "test@example.com")
git("config", "user.name", "Test User")

scripts = {
    "scripts/silent.sh": "#!/bin/sh\nexit 0\n",
    "scripts/eventy.sh": "#!/bin/sh\nprintf '%s\\n' '{\"key\":\"k1\",\"title\":\"event one\",\"body\":\"body one\"}'\n",
    "scripts/failexit.sh": "#!/bin/sh\necho boom >&2\nexit 1\n",
    "scripts/badjson.sh": "#!/bin/sh\necho 'not json'\nexit 0\n",
    "scripts/flaky.sh": "#!/bin/sh\necho flaky >&2\nexit 1\n",
}
for rel, content in scripts.items():
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)

cfg = repo / "checks.toml"
cfg.write_text('''
[[checks]]
name = "silent"
interval = 60
command = "scripts/silent.sh"
timeout = 10
skill = "silent-skill"

[[checks]]
name = "eventy"
interval = 60
command = "scripts/eventy.sh"
timeout = 10
skill = "event-skill"

[[checks]]
name = "failexit"
interval = 60
command = "scripts/failexit.sh"
timeout = 10
skill = "fail-skill"
fault_threshold = 100

[[checks]]
name = "badjson"
interval = 60
command = "scripts/badjson.sh"
timeout = 10
skill = "bad-skill"
fault_threshold = 100

[[checks]]
name = "flaky"
interval = 60
command = "scripts/flaky.sh"
timeout = 10
skill = "flaky-skill"
fault_threshold = 2

[task_stagnation]
enabled = true
threshold_seconds = 60
'''.strip() + "\n", encoding="utf-8")

git("add", ".")
git("-c", "commit.gpgSign=false", "commit", "--no-gpg-sign", "-m", "init checks")

env = os.environ.copy()
env["HOME"] = str(work / "home")
(work / "home").mkdir(exist_ok=True)
env["DECISION_INBOX_DB"] = str(db_path)

for now in ("1700000000", "1700000100", "1700000200"):
    env["CUE_CHECK_NOW"] = now
    res = subprocess.run(
        [sys.executable, str(root / "app.py"), "--db", str(db_path), "check", "tick", "--config", str(cfg), "--no-wake"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert json.loads(res.stdout)["status"] == "ok", res.stdout

subprocess.run(
    [sys.executable, str(root / "scripts" / "difftest.py"), "extract", "--db", str(db_path), "--config", str(cfg), "--out", str(golden_path)],
    env=env, capture_output=True, text=True, check=True,
)
"##;

    let setup_out = Command::new("python3")
        .arg("-c")
        .arg(setup_script)
        .arg(&root)
        .arg(&temp.path)
        .arg(&golden_path)
        .env("DECISION_INBOX_CORE_ADAPTER", adapter_bin)
        .output()
        .expect("run python3 CLI tick setup");
    assert!(
        setup_out.status.success(),
        "CLI tick setup failed: stdout={} stderr={}",
        String::from_utf8_lossy(&setup_out.stdout),
        String::from_utf8_lossy(&setup_out.stderr)
    );

    let adapter_cmd = shell_quote(adapter_bin);
    let replay_out = Command::new("python3")
        .arg(&difftest_py)
        .arg("replay")
        .arg("--golden")
        .arg(&golden_path)
        .arg("--adapter-cmd")
        .arg(&adapter_cmd)
        .arg("--out")
        .arg(&report_path)
        .output()
        .expect("run difftest.py replay on CLI golden");
    assert!(
        replay_out.status.success(),
        "difftest replay on CLI golden failed (rc={:?}): stdout={} stderr={} report={}",
        replay_out.status.code(),
        String::from_utf8_lossy(&replay_out.stdout),
        String::from_utf8_lossy(&replay_out.stderr),
        fs::read_to_string(&report_path).unwrap_or_default()
    );

    let report: Value =
        serde_json::from_str(&fs::read_to_string(&report_path).expect("read cli-report.json"))
            .expect("parse cli-report.json");
    assert_eq!(report["summary"]["compared_cases"], 15);
    assert_eq!(report["summary"]["matched_cases"], 15);
    assert_eq!(report["summary"]["mismatched_cases"], 0);
    assert_eq!(
        report["summary"]["excluded_by_reason"]["adapter_stagnation_unsupported"],
        3
    );
    assert_eq!(report["mismatches"], serde_json::json!([]));
}

#[test]
fn core_difftest_frozen_golden_matches_adapter() {
    let root = repo_root();
    let core_difftest_py = root.join("scripts").join("core_difftest.py");
    let golden_path = root
        .join("tests")
        .join("fixtures")
        .join("core_difftest_cases.jsonl");
    let adapter_bin = env!("CARGO_BIN_EXE_cue-core-adapter");
    assert!(
        core_difftest_py.is_file(),
        "core_difftest.py missing: {}",
        core_difftest_py.display()
    );
    assert!(
        golden_path.is_file(),
        "frozen golden fixture missing: {}",
        golden_path.display()
    );
    assert!(
        Path::new(adapter_bin).is_file(),
        "adapter binary missing: {adapter_bin}"
    );

    let temp = TempDir::new("cue-core-op-golden");
    let report_path = temp.path.join("report.json");
    let adapter_cmd = shell_quote(adapter_bin);

    let output = Command::new("python3")
        .arg(&core_difftest_py)
        .arg("run")
        .arg("--cases")
        .arg(&golden_path)
        .arg("--adapter-cmd")
        .arg(&adapter_cmd)
        .arg("--out")
        .arg(&report_path)
        .output()
        .expect("run core_difftest.py run against frozen golden");

    assert!(
        output.status.success(),
        "core_difftest frozen golden failed (rc={:?}): stdout={} stderr={} report={}",
        output.status.code(),
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr),
        fs::read_to_string(&report_path).unwrap_or_default()
    );

    const FROZEN_GOLDEN_COUNT: u64 = 1055;
    const FROZEN_GOLDEN_SHA256: &str =
        "3952b45305a02ff60cc2b15708f89d085e28a0085a1b7d74ca04ef72283a3707";
    const LEGACY_CORE_ENGINE_STRIPPED_COUNT: u64 = 15;

    let sha_out = Command::new("python3")
        .arg("-c")
        .arg("import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())")
        .arg(&golden_path)
        .output()
        .expect("compute frozen golden sha256");
    assert!(
        sha_out.status.success(),
        "failed to compute sha256: {}",
        String::from_utf8_lossy(&sha_out.stderr)
    );
    let actual_sha = String::from_utf8_lossy(&sha_out.stdout).trim().to_string();
    assert_eq!(
        actual_sha, FROZEN_GOLDEN_SHA256,
        "frozen golden SHA-256 mismatch"
    );

    let report: Value =
        serde_json::from_str(&fs::read_to_string(&report_path).expect("read report.json"))
            .expect("parse report.json");
    let summary = &report["summary"];
    let total = summary["total_cases"].as_u64().unwrap();
    let compared = summary["compared_cases"].as_u64().unwrap();
    let matched = summary["matched_cases"].as_u64().unwrap();
    let mismatched = summary["mismatched_cases"].as_u64().unwrap();
    let errors = summary["error_cases"].as_u64().unwrap();
    let excluded = summary["excluded_cases"].as_u64().unwrap();
    let by_op = summary["by_op"].as_object().expect("summary.by_op object");

    assert_eq!(total, FROZEN_GOLDEN_COUNT, "frozen golden total_cases mismatch: {report}");
    assert_eq!(
        excluded, LEGACY_CORE_ENGINE_STRIPPED_COUNT,
        "unexpected excluded_cases: {report}"
    );
    assert_eq!(
        summary["excluded_by_reason"],
        serde_json::json!({"legacy_core_engine_stripped": LEGACY_CORE_ENGINE_STRIPPED_COUNT}),
        "unexpected excluded_by_reason: {report}"
    );
    assert_eq!(
        compared,
        total - excluded,
        "compared_cases must equal total - excluded: {report}"
    );
    assert_eq!(matched, compared, "not all cases matched: {report}");
    assert_eq!(mismatched, 0, "unexpected mismatches: {report}");
    assert_eq!(errors, 0, "unexpected errors: {report}");
    assert_eq!(report["mismatches"], serde_json::json!([]));
    assert_eq!(report["warnings"], serde_json::json!([]));
    assert_eq!(by_op.len(), 15, "expected all 15 ops in summary.by_op: {report}");
    for (op, counts) in by_op {
        let op_total = counts["total"].as_u64().unwrap();
        let op_compared = counts["compared"].as_u64().unwrap();
        let op_matched = counts["matched"].as_u64().unwrap();
        let op_excluded = counts["excluded"].as_u64().unwrap();
        assert!(op_total > 0, "op {op} has 0 cases");
        assert_eq!(op_compared + op_excluded, op_total, "op {op} count mismatch: {counts}");
        assert_eq!(op_matched, op_compared, "op {op} mismatch: {counts}");
    }
}

#[test]
fn shell_quote_escapes_spaces_quotes_and_metacharacters() {
    assert_eq!(shell_quote("/tmp/cue-core-adapter"), "'/tmp/cue-core-adapter'");
    assert_eq!(
        shell_quote("/tmp/dir with spaces/cue's $(cmd)"),
        "'/tmp/dir with spaces/cue'\\''s $(cmd)'"
    );
}

#[test]
fn temp_dir_creates_private_0700_directory() {
    let dir1 = TempDir::new("cue-core-sec");
    let dir2 = TempDir::new("cue-core-sec");
    let expected_base = std::env::temp_dir();
    assert!(
        dir1.path.starts_with(&expected_base),
        "temp dir must reside under std::env::temp_dir(): {}",
        dir1.path.display()
    );
    assert!(
        dir2.path.starts_with(&expected_base),
        "temp dir must reside under std::env::temp_dir(): {}",
        dir2.path.display()
    );
    assert_ne!(dir1.path, dir2.path, "temp dir paths must be unique");
    assert!(dir1.path.is_dir());
    assert!(dir2.path.is_dir());
    #[cfg(unix)]
    for dir in [&dir1, &dir2] {
        let meta = fs::symlink_metadata(&dir.path).unwrap();
        assert!(!meta.file_type().is_symlink());
        assert_eq!(meta.permissions().mode() & 0o777, 0o700);
    }
    let path1 = dir1.path.clone();
    let path2 = dir2.path.clone();
    drop(dir1);
    drop(dir2);
    assert!(!path1.exists());
    assert!(!path2.exists());
}

#[test]
fn adapter_error_stderr_omits_message_and_stdout_keeps_structured_json() {
    let adapter_bin = env!("CARGO_BIN_EXE_cue-core-adapter");
    let secret_check = "secret-check-name-xyz";
    let request = serde_json::json!({
        "schema": 1,
        "run": {
            "check_name": secret_check,
            "started_at": "2023-11-14T22:13:21.000000+00:00",
            "finished_at": "2023-11-14T22:13:22.000000+00:00",
            "exit_code": 0,
            "aborted": false,
            "stdout_excerpt": "",
            "stderr_excerpt": "",
        },
        "checks": [],
        "open_tasks": [],
    })
    .to_string();

    let mut child = Command::new(adapter_bin)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn cue-core-adapter");
    child
        .stdin
        .take()
        .expect("stdin pipe")
        .write_all(request.as_bytes())
        .expect("write request");
    let output = child.wait_with_output().expect("wait cue-core-adapter");

    assert_eq!(output.status.code(), Some(1));
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(stderr, "cue-core-adapter: unknown_check\n");
    assert!(!stderr.contains(secret_check));
    assert!(!stderr.contains("not found in checks snapshot"));

    let stdout_json: Value =
        serde_json::from_slice(&output.stdout).expect("stdout must be valid JSON");
    assert_eq!(stdout_json["ok"], false);
    assert_eq!(stdout_json["error"]["code"], "unknown_check");
    let msg = stdout_json["error"]["message"]
        .as_str()
        .expect("error.message must be a string");
    assert!(msg.contains(secret_check));
}
