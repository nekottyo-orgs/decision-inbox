use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::Value;

static COUNTER: AtomicU64 = AtomicU64::new(0);

struct TempDir {
    path: PathBuf,
}

impl TempDir {
    fn new(prefix: &str) -> Self {
        let id = COUNTER.fetch_add(1, Ordering::Relaxed);
        let path = std::env::temp_dir().join(format!("{prefix}-{}-{id}", std::process::id()));
        let _ = fs::remove_dir_all(&path);
        fs::create_dir_all(&path).expect("create temp dir");
        Self { path }
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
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

    let output = Command::new("python3")
        .arg("-c")
        .arg(script)
        .arg(root)
        .arg(&db_path)
        .arg(&golden_path)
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

    let output = Command::new("python3")
        .arg(&difftest_py)
        .arg("replay")
        .arg("--golden")
        .arg(&golden_path)
        .arg("--adapter-cmd")
        .arg(adapter_bin)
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
        .arg(adapter_bin)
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
git("commit", "-m", "init checks")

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
        .output()
        .expect("run python3 CLI tick setup");
    assert!(
        setup_out.status.success(),
        "CLI tick setup failed: stdout={} stderr={}",
        String::from_utf8_lossy(&setup_out.stdout),
        String::from_utf8_lossy(&setup_out.stderr)
    );

    let replay_out = Command::new("python3")
        .arg(&difftest_py)
        .arg("replay")
        .arg("--golden")
        .arg(&golden_path)
        .arg("--adapter-cmd")
        .arg(adapter_bin)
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
