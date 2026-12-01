import contextlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import app
from app import Store, ensure_check_schema
from scripts import difftest as difftest_mod
from test_app import isolated_env

ROOT = Path(__file__).resolve().parents[1]
DIFFTEST = ROOT / 'scripts' / 'difftest.py'


def _git(repo, *args):
    subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True, text=True, check=True, timeout=10,
    )


def _write_exec(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class DiffTestFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'cue.sqlite3'
        self.repo = self.root / 'agents-main'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test User')
        self.config = self.repo / 'checks.toml'
        self.golden = self.root / 'golden.jsonl'
        self.report = self.root / 'report.json'

    def commit_config(self, toml_text, scripts=None):
        for rel_path, body in (scripts or {}).items():
            _write_exec(self.repo / rel_path, body)
        self.config.write_text(toml_text, encoding='utf-8')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'update checks')

    def cli(self, *args, env_extra=None, timeout=30):
        env = isolated_env(self.root)
        env.pop('CUE_CHECK_NOW', None)
        env['DECISION_INBOX_DB'] = str(self.db)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *args],
            capture_output=True, text=True, timeout=timeout, env=env,
        )

    def difftest(self, *args, env_extra=None, timeout=60):
        env = isolated_env(self.root)
        env.pop('CUE_CHECK_NOW', None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(DIFFTEST), *args],
            capture_output=True, text=True, timeout=timeout, env=env,
        )

    def build_rich_ledger(self):
        self.commit_config(
            '''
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
'''.strip() + '\n',
            {
                'scripts/silent.sh': '#!/bin/sh\nexit 0\n',
                'scripts/eventy.sh': (
                    '#!/bin/sh\n'
                    'printf \'%s\\n\' \'{"key":"k1","title":"event one","body":"body one"}\'\n'
                ),
                'scripts/failexit.sh': '#!/bin/sh\necho boom >&2\nexit 1\n',
                'scripts/badjson.sh': '#!/bin/sh\necho \'not json\'\nexit 0\n',
                'scripts/flaky.sh': '#!/bin/sh\necho flaky >&2\nexit 1\n',
            },
        )
        for now in (1700000000, 1700000100, 1700000200):
            result = self.cli(
                'check', 'tick', '--config', str(self.config), '--no-wake',
                env_extra={'CUE_CHECK_NOW': str(now)},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['status'], 'ok', result.stdout)

    def extract(self):
        args = ['extract', '--db', str(self.db), '--out', str(self.golden)]
        if self.config.exists():
            args += ['--config', str(self.config)]
        result = self.difftest(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def replay(self, golden=None, *extra, out=None):
        golden = golden or self.golden
        out_path = out or self.report
        result = self.difftest('replay', '--golden', str(golden), '--out', str(out_path), *extra)
        with open(out_path, 'r', encoding='utf-8') as handle:
            report = json.load(handle)
        return result, report


class RichLedgerReplayTests(DiffTestFixture):
    def test_extract_replay_matches_every_case(self):
        self.build_rich_ledger()
        self.extract()

        records = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        header = records[0]
        self.assertEqual(header['type'], 'header')
        self.assertEqual(header['schema'], 1)
        self.assertEqual(header['stagnation'], {
            'enabled': True, 'threshold_seconds': 60, 'assumed': True,
        })

        runs = [record for record in records if record.get('type') == 'run']
        outcomes = {record['check_name']: record['outcome'] for record in runs}
        self.assertEqual(outcomes.get('silent'), 'ok_silent')
        self.assertIn('fired', [record['outcome'] for record in runs if record['check_name'] == 'eventy'])
        self.assertIn('suppressed', [record['outcome'] for record in runs if record['check_name'] == 'eventy'])
        self.assertEqual(outcomes.get('failexit'), 'failed_exit')
        self.assertEqual(outcomes.get('badjson'), 'failed_output')
        self.assertTrue(any(record.get('fault_task_created') for record in runs))
        stagnation = [record for record in records if record.get('type') == 'stagnation']
        self.assertTrue(any(record.get('created') for record in stagnation))

        # lane は作成時 (todo) で、抽出時点の最終 lane は tasks_final にだけ入る。
        for run in runs:
            for task in run['tasks_created']:
                self.assertEqual(task['lane'], 'todo')
        event_task = next(
            task for run in runs if run['check_name'] == 'eventy' and run['outcome'] == 'fired'
            for task in run['tasks_created']
        )
        self.assertEqual(event_task['dedup_key'], 'k1')

        result, report = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr + json.dumps(report, ensure_ascii=False))
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['summary']['mismatched_cases'], 0)
        self.assertGreater(report['summary']['compared_cases'], 0)
        self.assertEqual(report['summary']['excluded_cases'], 0)

    def test_changed_golden_decision_is_the_only_mismatch(self):
        self.build_rich_ledger()
        self.extract()

        lines = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        target = next(
            record for record in lines
            if record.get('type') == 'run'
            and record['check_name'] == 'eventy'
            and record['outcome'] == 'fired'
        )
        target['outcome'] = 'ok_silent'
        mutated = self.root / 'golden-mutated.jsonl'
        with open(mutated, 'w', encoding='utf-8') as handle:
            for record in lines:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')

        result, report = self.replay(mutated)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(report['mismatches']), 1, report['mismatches'])
        mismatch = report['mismatches'][0]
        self.assertEqual(mismatch['field'], 'outcome')
        self.assertEqual(mismatch['run_id'], target['run_id'])
        self.assertEqual(mismatch['golden'], 'ok_silent')
        self.assertEqual(mismatch['replay'], 'fired')
        self.assertEqual(report['summary']['mismatched_cases'], 1)


class FidelityExtractionTests(DiffTestFixture):
    def _make_single_run_ledger(self, excerpt, outcome):
        Store(self.db)
        ensure_check_schema(self.db)
        ts = '2023-11-14T22:13:20.000000+00:00'
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                '''INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold,
                                      enabled, toml_order, last_started, last_actual_started_at,
                                      last_outcome, fault_count, prev_command, updated_at)
                   VALUES('c1', 60, 'x', 10, 's', '{}', 3, 1, 0, NULL, NULL, NULL, 0, '', ?)''',
                (ts,),
            )
            conn.execute(
                '''INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                           unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(1, ?, ?, 'ok', 0, 0, 0, 1)''',
                (ts, ts),
            )
            conn.execute(
                '''INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(1, 'c1', ?, ?, 0, ?, ?, '', 0, 0)''',
                (ts, ts, outcome, excerpt),
            )
        self.extract()

    def _report_for_single_run(self):
        records = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        run = next(record for record in records if record.get('type') == 'run')
        result, report = self.replay()
        return run, result, report

    def test_truncated_excerpt_is_excluded_from_comparison(self):
        self._make_single_run_ledger('x' * 4000, 'ok_silent')
        run, result, report = self._report_for_single_run()
        self.assertTrue(run['fidelity']['stdout_maybe_truncated'])
        self.assertEqual(report['summary']['total_cases'], 1)
        self.assertEqual(report['summary']['compared_cases'], 0)
        self.assertEqual(report['summary']['excluded_cases'], 1)
        self.assertEqual(report['summary']['excluded_by_reason']['stdout_maybe_truncated'], 1)
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_lossy_excerpt_is_excluded_from_comparison(self):
        self._make_single_run_ledger('{"key":"k1","body":"\ufffd"}', 'failed_output')
        run, result, report = self._report_for_single_run()
        self.assertTrue(run['fidelity']['stdout_maybe_lossy'])
        self.assertEqual(report['summary']['total_cases'], 1)
        self.assertEqual(report['summary']['compared_cases'], 0)
        self.assertEqual(report['summary']['excluded_cases'], 1)
        self.assertEqual(report['summary']['excluded_by_reason']['stdout_maybe_lossy'], 1)
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(result.returncode, 0, result.stderr)

    def _write_deriving_adapter(self, path):
        path.write_text(
            'import json, sys\n'
            'case = json.load(sys.stdin)\n'
            'run = case["run"]\n'
            'for forbidden in ("outcome", "events", "events_deferred", "tasks_created", "tasks_final", "fault_task_created"):\n'
            '    assert forbidden not in run, f"unexpected {forbidden} in adapter input"\n'
            'fidelity = run.get("fidelity") or {}\n'
            'for forbidden in ("content_maybe_updated", "state_approx", "fault_link"):\n'
            '    assert forbidden not in fidelity, f"unexpected {forbidden} in adapter fidelity"\n'
            'check = next(c for c in case["checks"] if c["name"] == run["check_name"])\n'
            'open_events = {(t["check_name"], t["dedup_key"]) for t in case["open_tasks"] if t["kind"] == "event"}\n'
            'open_fault = any(t["check_name"] == run["check_name"] and t["kind"] == "fault" for t in case["open_tasks"])\n'
            'def fault_result(outcome):\n'
            '    tasks = []\n'
            '    fault_created = False\n'
            '    if not open_fault and int(check["fault_count"]) + 1 >= int(check["fault_threshold"]):\n'
            '        fault_created = True\n'
            '        body = f"check={run[\'check_name\']} outcome={outcome} exit_code={run[\'exit_code\']}\\n{run.get(\'stderr_excerpt\', \'\')}".strip()\n'
            '        tasks.append({\n'
            '            "kind": "fault", "dedup_key": "",\n'
            '            "title": f"[check-fault] {run[\'check_name\']} ({outcome})",\n'
            '            "request": body, "lane": "todo", "task_kind": "monitor",\n'
            '            "done_when": f"skill:check-fault の手順で {run[\'check_name\']} の故障を解消する",\n'
            '            "skill": "check-fault", "needs_wake": 1,\n'
            '        })\n'
            '    return {"outcome": outcome, "events": [], "events_deferred": 0, "tasks_created": tasks, "fault_task_created": fault_created}\n'
            'if fidelity.get("timed_out"):\n'
            '    print(json.dumps(fault_result("failed_timeout")))\n'
            'elif run.get("aborted"):\n'
            '    print(json.dumps({"outcome": "aborted", "events": [], "events_deferred": 0, "tasks_created": [], "fault_task_created": False}))\n'
            'elif run["exit_code"] != 0:\n'
            '    print(json.dumps(fault_result("failed_exit")))\n'
            'else:\n'
            '    stdout = run.get("stdout_excerpt", "")\n'
            '    lines = [line for line in stdout.splitlines() if line.strip()]\n'
            '    parsed = []\n'
            '    invalid = False\n'
            '    for line in lines:\n'
            '        try:\n'
            '            obj = json.loads(line)\n'
            '        except Exception:\n'
            '            invalid = True\n'
            '            break\n'
            '        if not isinstance(obj, dict) or not obj.get("key"):\n'
            '            invalid = True\n'
            '            break\n'
            '        parsed.append(obj)\n'
            '    if invalid:\n'
            '        print(json.dumps(fault_result("failed_output")))\n'
            '    else:\n'
            '        events = []\n'
            '        tasks = []\n'
            '        fired = 0\n'
            '        suppressed = 0\n'
            '        for obj in parsed:\n'
            '            k = obj["key"]\n'
            '            if (run["check_name"], k) in open_events:\n'
            '                suppressed += 1\n'
            '                events.append({"dedup_key": k, "outcome": "suppressed", "suppressed_by": k})\n'
            '            else:\n'
            '                fired += 1\n'
            '                open_events.add((run["check_name"], k))\n'
            '                events.append({"dedup_key": k, "outcome": "fired"})\n'
            '                tasks.append({\n'
            '                    "kind": "event", "dedup_key": k,\n'
            '                    "title": obj.get("title", k), "request": obj.get("body", ""),\n'
            '                    "lane": "todo", "task_kind": "monitor",\n'
            '                    "done_when": f"skill:{check[\'skill\']} の手順で対応し完了する",\n'
            '                    "skill": check["skill"], "needs_wake": 1,\n'
            '                })\n'
            '        outcome = "mixed" if fired and suppressed else ("fired" if fired else ("suppressed" if suppressed else "ok_silent"))\n'
            '        print(json.dumps({"outcome": outcome, "events": events, "events_deferred": 0, "tasks_created": tasks, "fault_task_created": False}))\n',
            encoding='utf-8',
        )

    def test_external_adapter_contract_round_trip(self):
        self._make_single_run_ledger('', 'ok_silent')
        adapter = self.root / 'external_adapter.py'
        self._write_deriving_adapter(adapter)
        result = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', shlex.join([sys.executable, str(adapter)]),
            '--out', str(self.report),
        )
        report = json.loads(self.report.read_text(encoding='utf-8'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['summary']['compared_cases'], 1)

    def test_external_adapter_excludes_stagnation_from_comparison(self):
        self.build_rich_ledger()
        self.extract()
        records = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        runs = [record for record in records if record.get('type') == 'run']
        stagnations = [record for record in records if record.get('type') == 'stagnation']
        self.assertGreater(len(stagnations), 0)

        adapter = self.root / 'external_adapter.py'
        self._write_deriving_adapter(adapter)
        result = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', shlex.join([sys.executable, str(adapter)]),
            '--out', str(self.report),
        )
        report = json.loads(self.report.read_text(encoding='utf-8'))
        self.assertEqual(result.returncode, 0, result.stderr + json.dumps(report, ensure_ascii=False))
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['summary']['compared_cases'], len(runs))
        self.assertEqual(report['summary']['excluded_cases'], len(stagnations))
        self.assertEqual(
            report['summary']['excluded_by_reason'].get('adapter_stagnation_unsupported'),
            len(stagnations),
        )
        self.assertEqual(len(report['excluded']), len(stagnations))
        for item in report['excluded']:
            self.assertEqual(item['kind'], 'stagnation')
            self.assertEqual(item['reasons'], ['adapter_stagnation_unsupported'])

    def test_external_adapter_receives_aborted_for_aborted_run(self):
        Store(self.db)
        ensure_check_schema(self.db)
        ts1 = '2023-11-14T22:13:20.000000+00:00'
        ts2 = '2023-11-14T22:14:20.000000+00:00'
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                '''INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold,
                                      enabled, toml_order, last_started, last_actual_started_at,
                                      last_outcome, fault_count, prev_command, updated_at)
                   VALUES('c1', 60, 'x', 10, 's', '{}', 2, 1, 0, NULL, NULL, NULL, 1, '', ?)''',
                (ts2,),
            )
            conn.execute(
                '''INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                           unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(1, ?, ?, 'ok', 0, 0, 0, 1)''',
                (ts1, ts2),
            )
            # exit_code=NULL の aborted と、exit_code=NULL の起動失敗 (failed_exit) を並べる。
            conn.execute(
                '''INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(1, 'c1', ?, ?, NULL, 'aborted', '', 'aborted', 0, 0)''',
                (ts1, ts1),
            )
            conn.execute(
                '''INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(1, 'c1', ?, ?, NULL, 'failed_exit', '', 'spawn failed', 0, 0)''',
                (ts2, ts2),
            )
        self.extract()

        seen_log = self.root / 'adapter-seen.jsonl'
        base_adapter = self.root / 'external_adapter.py'
        self._write_deriving_adapter(base_adapter)
        wrapper = self.root / 'recording_adapter.py'
        wrapper.write_text(
            'import json, subprocess, sys\n'
            'raw = sys.stdin.read()\n'
            'case = json.loads(raw)\n'
            f'with open({str(seen_log)!r}, "a", encoding="utf-8") as fh:\n'
            '    fh.write(json.dumps({"run_id": case["run"]["run_id"], "aborted": case["run"].get("aborted")}) + "\\n")\n'
            f'proc = subprocess.run([sys.executable, {str(base_adapter)!r}], input=raw, capture_output=True, text=True, check=True)\n'
            'sys.stdout.write(proc.stdout)\n',
            encoding='utf-8',
        )
        result = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', shlex.join([sys.executable, str(wrapper)]),
            '--out', str(self.report),
        )
        report = json.loads(self.report.read_text(encoding='utf-8'))
        self.assertEqual(result.returncode, 0, result.stderr + json.dumps(report, ensure_ascii=False))
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['summary']['compared_cases'], 2)
        seen = [json.loads(line) for line in seen_log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(seen, [
            {'run_id': 1, 'aborted': True},
            {'run_id': 2, 'aborted': False},
        ])

    def test_orphan_run_uses_external_adapter_when_specified(self):
        ts = '2023-11-14T22:13:20.000000+00:00'
        records = [
            {
                'type': 'header', 'schema': 1, 'source': {'db': 'fixture.sqlite3'},
                'checks': [{'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'interval': 60, 'enabled': 1}],
                'initial_tasks': [],
            },
            {
                'type': 'run', 'tick_id': 99, 'run_id': 1, 'check_name': 'c1',
                'started_at': ts, 'finished_at': ts, 'exit_code': 0,
                'outcome': 'ok_silent', 'events_deferred': 0, 'clock_anomaly': 0,
                'stdout_excerpt': '', 'stderr_excerpt': '',
                'events': [], 'tasks_created': [], 'tasks_final': [],
                'fault_task_created': False,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            },
        ]
        with open(self.golden, 'w', encoding='utf-8') as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')

        called = self.root / 'orphan-called.txt'
        adapter = self.root / 'orphan_adapter.py'
        adapter.write_text(
            'import json, sys\n'
            'case = json.load(sys.stdin)\n'
            f'open({str(called)!r}, "w").write(str(case["run"]["run_id"]))\n'
            'print(json.dumps({"outcome": "ok_silent", "events": [], "events_deferred": 0, "tasks_created": [], "fault_task_created": False}))\n',
            encoding='utf-8',
        )
        result = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', shlex.join([sys.executable, str(adapter)]),
            '--out', str(self.report),
        )
        report = json.loads(self.report.read_text(encoding='utf-8'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(called.read_text(), '1')
        self.assertEqual(report['summary']['compared_cases'], 1)
        self.assertEqual(report['mismatches'], [])


class ExtractCliSafetyTests(DiffTestFixture):
    def test_extract_rejects_same_path_as_db(self):
        Store(self.db)
        ensure_check_schema(self.db)
        before = self.db.read_bytes()
        result = self.difftest('extract', '--db', str(self.db), '--out', str(self.db))
        self.assertEqual(result.returncode, 2)
        self.assertIn('difftest:', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(self.db.read_bytes(), before)

    def test_extract_rejects_symlink_alias_of_db(self):
        Store(self.db)
        ensure_check_schema(self.db)
        before = self.db.read_bytes()
        alias = self.root / 'db-alias.sqlite3'
        os.symlink(self.db, alias)
        result = self.difftest('extract', '--db', str(self.db), '--out', str(alias))
        self.assertEqual(result.returncode, 2)
        self.assertIn('difftest:', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(self.db.read_bytes(), before)

    def test_extract_invalid_stagnation_config_returns_cli_error(self):
        Store(self.db)
        ensure_check_schema(self.db)
        self.config.write_text('[task_stagnation]\nenabled = "yes"\n', encoding='utf-8')
        result = self.difftest(
            'extract', '--db', str(self.db), '--out', str(self.golden),
            '--config', str(self.config),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn('difftest:', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_extract_rejects_tilde_db_with_hardlink_out(self):
        Store(self.db)
        ensure_check_schema(self.db)
        before = self.db.read_bytes()
        hardlink = self.root / 'db-hardlink.jsonl'
        os.link(self.db, hardlink)
        result = self.difftest(
            'extract', '--db', '~/cue.sqlite3', '--out', str(hardlink),
            env_extra={'HOME': str(self.root)},
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn('difftest:', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(self.db.read_bytes(), before)

    def test_extract_and_replay_create_0600_output_files(self):
        FidelityExtractionTests._make_single_run_ledger(self, '', 'ok_silent')
        self.assertEqual(stat.S_IMODE(self.golden.stat().st_mode), 0o600)
        result, _report = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stat.S_IMODE(self.report.stat().st_mode), 0o600)

    def test_extract_and_replay_reject_existing_output_file(self):
        Store(self.db)
        ensure_check_schema(self.db)
        self.golden.write_text('keep-golden\n', encoding='utf-8')
        os.chmod(self.golden, 0o644)
        res_ext = self.difftest('extract', '--db', str(self.db), '--out', str(self.golden))
        self.assertEqual(res_ext.returncode, 2)
        self.assertIn('difftest:', res_ext.stderr)
        self.assertNotIn('Traceback', res_ext.stderr)
        self.assertEqual(self.golden.read_text(encoding='utf-8'), 'keep-golden\n')

        fresh_golden = self.root / 'fresh-golden.jsonl'
        res_ok = self.difftest('extract', '--db', str(self.db), '--out', str(fresh_golden))
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

        self.report.write_text('keep-report\n', encoding='utf-8')
        os.chmod(self.report, 0o644)
        res_rep = self.difftest('replay', '--golden', str(fresh_golden), '--out', str(self.report))
        self.assertEqual(res_rep.returncode, 2)
        self.assertIn('difftest:', res_rep.stderr)
        self.assertNotIn('Traceback', res_rep.stderr)
        self.assertEqual(self.report.read_text(encoding='utf-8'), 'keep-report\n')

    def test_replay_rejects_same_path_and_alias_as_golden(self):
        FidelityExtractionTests._make_single_run_ledger(self, '', 'ok_silent')
        before = self.golden.read_bytes()

        res_same = self.difftest('replay', '--golden', str(self.golden), '--out', str(self.golden))
        self.assertEqual(res_same.returncode, 2)
        self.assertIn('difftest:', res_same.stderr)
        self.assertNotIn('Traceback', res_same.stderr)
        self.assertEqual(self.golden.read_bytes(), before)

        alias = self.root / 'golden-alias.json'
        os.symlink(self.golden, alias)
        res_alias = self.difftest(
            'replay', '--golden', '~/golden.jsonl', '--out', str(alias),
            env_extra={'HOME': str(self.root)},
        )
        self.assertEqual(res_alias.returncode, 2)
        self.assertIn('difftest:', res_alias.stderr)
        self.assertNotIn('Traceback', res_alias.stderr)
        self.assertEqual(self.golden.read_bytes(), before)


class ExternalAdapterErrorTests(DiffTestFixture):
    def test_external_adapter_timeout_returns_cli_error(self):
        FidelityExtractionTests._make_single_run_ledger(self, '', 'ok_silent')
        adapter = self.root / 'slow_adapter.py'
        adapter.write_text('import time\ntime.sleep(5)\n', encoding='utf-8')
        result = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', shlex.join([sys.executable, str(adapter)]),
            '--out', str(self.report),
            env_extra={'DIFFTEST_ADAPTER_TIMEOUT': '0.1'},
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn('difftest:', result.stderr)
        self.assertIn("check_name='c1'", result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_external_adapter_timeout_kills_sleeping_helper_process(self):
        FidelityExtractionTests._make_single_run_ledger(self, '', 'ok_silent')
        pid_file = self.root / 'helper.pid'
        adapter = self.root / 'spawning_adapter.py'
        adapter.write_text(
            'import subprocess, sys, time\n'
            'helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
            f'open({str(pid_file)!r}, "w").write(str(helper.pid))\n'
            'time.sleep(30)\n',
            encoding='utf-8',
        )
        result = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', shlex.join([sys.executable, str(adapter)]),
            '--out', str(self.report),
            env_extra={'DIFFTEST_ADAPTER_TIMEOUT': '0.4'},
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn('difftest:', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertTrue(pid_file.exists(), 'helper process did not start before timeout')
        helper_pid = int(pid_file.read_text(encoding='utf-8').strip())

        # プロセスグループ kill 後の回収完了を最大 2 秒待つ。
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(helper_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.02)
        self.assertFalse(alive, f'sleeping helper pid={helper_pid} survived adapter timeout')


class StagnationEdgeCaseTests(DiffTestFixture):
    def _write_golden(self, records):
        with open(self.golden, 'w', encoding='utf-8') as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')

    def _header(self, *, checks=None, initial_tasks=None, threshold_seconds=60):
        return {
            'type': 'header',
            'schema': 1,
            'source': {'db': 'fixture.sqlite3'},
            'checks': checks or [{
                'name': 'c1', 'skill': 's1', 'fault_threshold': 3,
                'interval': 60, 'enabled': 1,
            }],
            'initial_tasks': initial_tasks or [],
            'stagnation': {'enabled': True, 'threshold_seconds': threshold_seconds},
        }

    def test_stagnation_golden_false_replay_true_is_detection_ambiguous(self):
        t0 = '2023-11-14T22:10:00.000000+00:00'
        t1 = '2023-11-14T22:13:20.000000+00:00'
        records = [
            self._header(initial_tasks=[{
                'task_id': 'init1', 'kind': 'event', 'dedup_key': 'k1',
                'check_name': 'c1', 'task_kind': 'monitor', 'skill': 's1',
                'needs_wake': 0, 'lane': 'todo', 'created_at': t0, 'updated_at': t0,
            }]),
            {'type': 'tick', 'tick_id': 1, 'started_at': t1, 'finished_at': t1, 'status': 'ok'},
            {'type': 'stagnation', 'tick_id': 1, 'created': False},
        ]
        self._write_golden(records)
        result, report = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['summary']['mismatched_cases'], 0)
        self.assertEqual(report['summary']['detection_ambiguous_cases'], 1)
        self.assertEqual(report['summary']['mismatches_by_class'], {})
        self.assertEqual(len(report['mismatches']), 1)
        mismatch = report['mismatches'][0]
        self.assertEqual(mismatch['classification'], 'detection_ambiguous')
        self.assertEqual(mismatch['field'], 'created')
        self.assertIs(mismatch['golden'], False)
        self.assertIs(mismatch['replay'], True)

    def test_stagnation_golden_true_replay_false_is_normal_mismatch(self):
        t1 = '2023-11-14T22:13:20.000000+00:00'
        records = [
            self._header(),
            {'type': 'tick', 'tick_id': 1, 'started_at': t1, 'finished_at': t1, 'status': 'ok'},
            {
                'type': 'stagnation', 'tick_id': 1, 'created': True,
                'task': {
                    'task_id': 'stag1', 'kind': 'stagnation', 'dedup_key': '',
                    'title': app.CHECK_STAGNATION_TITLE, 'request': 'threshold_seconds=60',
                    'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
                },
                'task_final': {'lane': 'todo', 'updated_at': t1},
                'fidelity': {'content_maybe_updated': False},
            },
        ]
        self._write_golden(records)
        result, report = self.replay()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(report['summary']['mismatched_cases'], 1)
        self.assertEqual(report['summary']['detection_ambiguous_cases'], 0)
        self.assertEqual(report['mismatches'][0]['classification'], 'unclassified')

    def test_apply_targets_updates_updated_at_and_preserves_recency(self):
        t0 = '2023-11-14T22:10:00.000000+00:00'
        t_notice = '2023-11-14T22:12:00.000000+00:00'
        t_done = '2023-11-14T22:13:00.000000+00:00'
        t_next = '2023-11-14T22:13:30.000000+00:00'
        scratch = difftest_mod.ScratchLedger(self.root / 'scratch.sqlite3', self._header())
        scratch.insert_effects(
            check_name=app.CHECK_STAGNATION_CHECK_NAME,
            tasks_created=[{
                'task_id': 'stag1', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                'title': app.CHECK_STAGNATION_TITLE, 'request': 'r',
                'lane': 'todo', 'task_kind': 'monitor',
                'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
            }],
            created_at=t_notice,
        )
        scratch.add_target('stag1', 'done', t_done)
        # 未来の遷移は tick 開始時点で適用しない。
        scratch.apply_targets(t_notice)
        with scratch.connect() as conn:
            row = conn.execute('SELECT lane, updated_at FROM tasks WHERE id=?', ('stag1',)).fetchone()
        self.assertEqual(row['lane'], 'todo')
        self.assertEqual(row['updated_at'], t_notice)

        # 遷移時刻以降の tick で lane と updated_at が一緒に進む。
        scratch.apply_targets(t_next)
        with scratch.connect() as conn:
            row = conn.execute('SELECT lane, updated_at FROM tasks WHERE id=?', ('stag1',)).fetchone()
        self.assertEqual(row['lane'], 'done')
        self.assertEqual(row['updated_at'], t_done)

        # 完了時刻から threshold_seconds (60s) 未満なので、再通知は抑止される。
        records = [
            self._header(initial_tasks=[{
                'task_id': 'init1', 'kind': 'event', 'dedup_key': 'k1',
                'check_name': 'c1', 'task_kind': 'monitor', 'skill': 's1',
                'needs_wake': 0, 'lane': 'todo', 'created_at': t0, 'updated_at': t0,
            }]),
            {'type': 'tick', 'tick_id': 1, 'started_at': t_notice, 'finished_at': t_notice, 'status': 'ok'},
            {
                'type': 'stagnation', 'tick_id': 1, 'created': True,
                'task': {
                    'task_id': 'stag1', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                    'title': app.CHECK_STAGNATION_TITLE,
                    'request': '\n'.join([
                        'threshold_seconds=60',
                        'oldest_task_id=init1',
                        f'oldest_created_at={t0}',
                        'age_seconds=120',
                        'todo_check_tasks=1',
                    ]),
                    'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
                },
                'task_final': {'lane': 'done', 'updated_at': t_done},
                'fidelity': {'content_maybe_updated': False},
            },
            {'type': 'tick', 'tick_id': 2, 'started_at': t_next, 'finished_at': t_next, 'status': 'ok'},
            {'type': 'stagnation', 'tick_id': 2, 'created': False},
        ]
        self._write_golden(records)
        result, report = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr + json.dumps(report, ensure_ascii=False))
        self.assertEqual(report['mismatches'], [])

    def test_stagnation_oldest_task_tie_does_not_mismatch(self):
        t_run = '2023-11-14T22:10:00.000000+00:00'
        t_stag = '2023-11-14T22:12:00.000000+00:00'
        checks = [
            {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'interval': 60, 'enabled': 1},
            {'name': 'c2', 'skill': 's2', 'fault_threshold': 3, 'interval': 60, 'enabled': 1},
        ]
        id_a = '0000000000000000000000000000000a'
        id_b = '0000000000000000000000000000000b'

        def make_run(run_id, check_name, task_id, key, created_at):
            return {
                'type': 'run', 'tick_id': 1, 'run_id': run_id, 'check_name': check_name,
                'started_at': t_run, 'finished_at': created_at, 'exit_code': 0,
                'outcome': 'fired', 'events_deferred': 0, 'clock_anomaly': 0,
                'stdout_excerpt': json.dumps({'key': key, 'title': key, 'body': 'b'}),
                'stderr_excerpt': '',
                'events': [{'dedup_key': key, 'outcome': 'fired', 'task_id': task_id, 'suppressed_by_task_id': None}],
                'tasks_created': [{
                    'task_id': task_id, 'kind': 'event', 'dedup_key': key,
                    'title': key, 'request': 'b', 'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': f'skill:{"s1" if check_name == "c1" else "s2"} の手順で対応し完了する',
                    'skill': 's1' if check_name == 'c1' else 's2', 'needs_wake': 1,
                    'created_at': created_at,
                }],
                'tasks_final': [{'task_id': task_id, 'lane': 'todo', 'updated_at': created_at}],
                'fault_task_created': False,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            }

        records = [
            self._header(checks=checks),
            {'type': 'tick', 'tick_id': 1, 'started_at': t_run, 'finished_at': t_run, 'status': 'ok'},
            make_run(1, 'c1', id_a, 'k1', t_run),
            make_run(2, 'c2', id_b, 'k2', t_run),
            {'type': 'stagnation', 'tick_id': 1, 'created': False},
            {'type': 'tick', 'tick_id': 2, 'started_at': t_stag, 'finished_at': t_stag, 'status': 'ok'},
            {
                'type': 'stagnation', 'tick_id': 2, 'created': True,
                'task': {
                    'task_id': 'stag1', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                    'title': app.CHECK_STAGNATION_TITLE,
                    'request': '\n'.join([
                        'threshold_seconds=60',
                        f'oldest_task_id={id_a}',
                        f'oldest_created_at={t_run}',
                        'age_seconds=120',
                        'todo_check_tasks=2',
                    ]),
                    'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
                },
                'task_final': {'lane': 'todo', 'updated_at': t_stag},
                'fidelity': {'content_maybe_updated': False},
            },
        ]
        self._write_golden(records)

        # 再生側で task_a と task_b の UUID 順が逆転しても、created_at 同着なら一致とみなす。
        uuids = [
            mock.Mock(hex='ffffffffffffffffffffffffffffffff'),
            mock.Mock(hex='00000000000000000000000000000001'),
            mock.Mock(hex='aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'),
        ]
        with mock.patch('app.uuid.uuid4', side_effect=uuids):
            report = difftest_mod.replay_golden(self.golden)
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['summary']['mismatched_cases'], 0)

        # created_at が異なる場合は同着ではなく通常の不一致になる。
        t_run_later = '2023-11-14T22:10:01.000000+00:00'
        records[3] = make_run(2, 'c2', id_b, 'k2', t_run_later)
        # ゴールデン側が誤って id_b (新しい方) を選んだ場合、再生は id_a を選び不一致になる。
        records[-1]['task']['request'] = '\n'.join([
            'threshold_seconds=60',
            f'oldest_task_id={id_b}',
            f'oldest_created_at={t_run_later}',
            'age_seconds=119',
            'todo_check_tasks=2',
        ])
        self._write_golden(records)
        uuids2 = [
            mock.Mock(hex='ffffffffffffffffffffffffffffffff'),
            mock.Mock(hex='00000000000000000000000000000001'),
            mock.Mock(hex='aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'),
        ]
        with mock.patch('app.uuid.uuid4', side_effect=uuids2):
            report2 = difftest_mod.replay_golden(self.golden)
        self.assertEqual(report2['summary']['mismatched_cases'], 1)
        self.assertEqual(report2['mismatches'][0]['field'], 'request')

    def test_stagnation_age_seconds_checked_when_oldest_is_initial_task(self):
        t0 = '2023-11-14T22:10:00.000000+00:00'
        t1 = '2023-11-14T22:11:40.000000+00:00'  # age = 100s
        records = [
            self._header(initial_tasks=[{
                'task_id': 'init1', 'kind': 'event', 'dedup_key': 'k1',
                'check_name': 'c1', 'task_kind': 'monitor', 'skill': 's1',
                'needs_wake': 0, 'lane': 'todo', 'created_at': t0, 'updated_at': t0,
            }]),
            {'type': 'tick', 'tick_id': 1, 'started_at': t1, 'finished_at': t1, 'status': 'ok'},
            {
                'type': 'stagnation', 'tick_id': 1, 'created': True,
                'task': {
                    'task_id': 'stag1', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                    'title': app.CHECK_STAGNATION_TITLE,
                    'request': '\n'.join([
                        'threshold_seconds=60',
                        'oldest_task_id=init1',
                        f'oldest_created_at={t0}',
                        'age_seconds=999',
                        'todo_check_tasks=1',
                    ]),
                    'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
                },
                'task_final': {'lane': 'todo', 'updated_at': t1},
                'fidelity': {'content_maybe_updated': False},
            },
        ]
        self._write_golden(records)
        result, report = self.replay()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(report['mismatches']), 1)
        self.assertEqual(report['mismatches'][0]['field'], 'request')
        self.assertEqual(report['mismatches'][0]['classification'], 'unclassified')

        # 正しい age_seconds=100 なら一致する。
        records[2]['task']['request'] = records[2]['task']['request'].replace('age_seconds=999', 'age_seconds=100')
        self._write_golden(records)
        result_ok, report_ok = self.replay(out=self.root / 'report-ok.json')
        self.assertEqual(result_ok.returncode, 0, result_ok.stderr)
        self.assertEqual(report_ok['mismatches'], [])

    def test_stagnation_content_maybe_updated_compares_request_and_limits_classification(self):
        t0 = '2023-11-14T22:10:00.000000+00:00'
        t1 = '2023-11-14T22:11:40.000000+00:00'
        base_request = '\n'.join([
            'threshold_seconds=60',
            'oldest_task_id=init1',
            f'oldest_created_at={t0}',
            'age_seconds=100',
            'todo_check_tasks=1',
        ])

        def make_records(request_text, skill=''):
            return [
                self._header(initial_tasks=[{
                    'task_id': 'init1', 'kind': 'event', 'dedup_key': 'k1',
                    'check_name': 'c1', 'task_kind': 'monitor', 'skill': 's1',
                    'needs_wake': 0, 'lane': 'todo', 'created_at': t0, 'updated_at': t0,
                }]),
                {'type': 'tick', 'tick_id': 1, 'started_at': t1, 'finished_at': t1, 'status': 'ok'},
                {
                    'type': 'stagnation', 'tick_id': 1, 'created': True,
                    'task': {
                        'task_id': 'stag1', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                        'title': app.CHECK_STAGNATION_TITLE,
                        'request': request_text,
                        'lane': 'todo', 'task_kind': 'monitor',
                        'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': skill, 'needs_wake': 1,
                    },
                    'task_final': {'lane': 'todo', 'updated_at': t1},
                    'fidelity': {'content_maybe_updated': True},
                },
            ]

        # request が一致すれば通常どおり一致。
        self._write_golden(make_records(base_request))
        res_ok, rep_ok = self.replay()
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertEqual(rep_ok['mismatches'], [])

        # request 不一致 + skill 不一致: request は state_reconstruction_gap、skill は unclassified。
        self._write_golden(make_records(base_request + '\nextra=updated', skill='wrong-skill'))
        res_bad, rep_bad = self.replay(out=self.root / 'report-bad.json')
        self.assertEqual(res_bad.returncode, 1)
        by_field = {item['field']: item['classification'] for item in rep_bad['mismatches']}
        self.assertEqual(by_field, {
            'request': 'state_reconstruction_gap',
            'skill': 'unclassified',
        })

    def test_stagnation_oldest_task_tie_waiver_requires_todo_eligibility(self):
        t_run = '2023-11-14T22:10:00.000000+00:00'
        t_doing = '2023-11-14T22:11:00.000000+00:00'
        t_stag = '2023-11-14T22:12:00.000000+00:00'
        checks = [
            {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'interval': 60, 'enabled': 1},
            {'name': 'c2', 'skill': 's2', 'fault_threshold': 3, 'interval': 60, 'enabled': 1},
        ]
        id_a = '0000000000000000000000000000000a'
        id_b = '0000000000000000000000000000000b'

        def make_run(run_id, check_name, task_id, key, final_lane, updated_at):
            return {
                'type': 'run', 'tick_id': 1, 'run_id': run_id, 'check_name': check_name,
                'started_at': t_run, 'finished_at': t_run, 'exit_code': 0,
                'outcome': 'fired', 'events_deferred': 0, 'clock_anomaly': 0,
                'stdout_excerpt': json.dumps({'key': key, 'title': key, 'body': 'b'}),
                'stderr_excerpt': '',
                'events': [{'dedup_key': key, 'outcome': 'fired', 'task_id': task_id, 'suppressed_by_task_id': None}],
                'tasks_created': [{
                    'task_id': task_id, 'kind': 'event', 'dedup_key': key,
                    'title': key, 'request': 'b', 'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': f'skill:{"s1" if check_name == "c1" else "s2"} の手順で対応し完了する',
                    'skill': 's1' if check_name == 'c1' else 's2', 'needs_wake': 1,
                    'created_at': t_run,
                }],
                'tasks_final': [{'task_id': task_id, 'lane': final_lane, 'updated_at': updated_at}],
                'fault_task_created': False,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            }

        records = [
            self._header(checks=checks),
            {'type': 'tick', 'tick_id': 1, 'started_at': t_run, 'finished_at': t_run, 'status': 'ok'},
            make_run(1, 'c1', id_a, 'k1', 'doing', t_doing),
            make_run(2, 'c2', id_b, 'k2', 'todo', t_run),
            {'type': 'stagnation', 'tick_id': 1, 'created': False},
            {'type': 'tick', 'tick_id': 2, 'started_at': t_stag, 'finished_at': t_stag, 'status': 'ok'},
            {
                'type': 'stagnation', 'tick_id': 2, 'created': True,
                'task': {
                    'task_id': 'stag1', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                    'title': app.CHECK_STAGNATION_TITLE,
                    'request': '\n'.join([
                        'threshold_seconds=60',
                        f'oldest_task_id={id_a}',
                        f'oldest_created_at={t_run}',
                        'age_seconds=120',
                        'todo_check_tasks=1',
                    ]),
                    'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
                },
                'task_final': {'lane': 'todo', 'updated_at': t_stag},
                'fidelity': {'content_maybe_updated': False},
            },
        ]
        self._write_golden(records)
        result, report = self.replay()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(report['summary']['mismatched_cases'], 1)
        self.assertEqual(report['mismatches'][0]['field'], 'request')
        self.assertEqual(report['mismatches'][0]['classification'], 'unclassified')

    def test_stagnation_detection_ambiguous_does_not_cascade_to_next_tick(self):
        t0 = '2023-11-14T22:10:00.000000+00:00'
        t1 = '2023-11-14T22:12:00.000000+00:00'
        t2 = '2023-11-14T22:14:00.000000+00:00'
        records = [
            self._header(initial_tasks=[{
                'task_id': 'init1', 'kind': 'event', 'dedup_key': 'k1',
                'check_name': 'c1', 'task_kind': 'monitor', 'skill': 's1',
                'needs_wake': 0, 'lane': 'todo', 'created_at': t0, 'updated_at': t0,
            }]),
            {'type': 'tick', 'tick_id': 1, 'started_at': t1, 'finished_at': t1, 'status': 'ok'},
            {'type': 'stagnation', 'tick_id': 1, 'created': False},
            {'type': 'tick', 'tick_id': 2, 'started_at': t2, 'finished_at': t2, 'status': 'ok'},
            {
                'type': 'stagnation', 'tick_id': 2, 'created': True,
                'task': {
                    'task_id': 'stag2', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                    'title': app.CHECK_STAGNATION_TITLE,
                    'request': '\n'.join([
                        'threshold_seconds=60',
                        'oldest_task_id=init1',
                        f'oldest_created_at={t0}',
                        'age_seconds=240',
                        'todo_check_tasks=1',
                    ]),
                    'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
                },
                'task_final': {'lane': 'todo', 'updated_at': t2},
                'fidelity': {'content_maybe_updated': False},
            },
        ]
        self._write_golden(records)
        result, report = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr + json.dumps(report, ensure_ascii=False))
        self.assertEqual(report['summary']['detection_ambiguous_cases'], 1)
        self.assertEqual(report['summary']['mismatched_cases'], 0)
        self.assertEqual(len(report['mismatches']), 1)
        self.assertEqual(report['mismatches'][0]['tick_id'], 1)
        self.assertEqual(report['mismatches'][0]['classification'], 'detection_ambiguous')


class LedgerReconstructionAndOrderTests(DiffTestFixture):
    def test_extract_orders_ticks_and_runs_by_ledger_id_not_started_at(self):
        Store(self.db)
        ensure_check_schema(self.db)
        ts_early = '2023-11-14T22:10:00.000000+00:00'
        ts_late = '2023-11-14T22:20:00.000000+00:00'
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                '''INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold,
                                      enabled, toml_order, last_started, last_actual_started_at,
                                      last_outcome, fault_count, prev_command, updated_at)
                   VALUES('c1', 60, 'x', 10, 's', '{}', 3, 1, 0, NULL, NULL, NULL, 0, '', ?)''',
                (ts_late,),
            )
            # 時計の巻き戻しで id=2 の方が id=1 より前の started_at を持つ。
            conn.execute(
                '''INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                           unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(1, ?, ?, 'ok', 0, 0, 0, 1)''',
                (ts_late, ts_late),
            )
            conn.execute(
                '''INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                           unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(2, ?, ?, 'ok', 0, 0, 0, 1)''',
                (ts_early, ts_early),
            )
            conn.execute(
                '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(1, 1, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)''',
                (ts_late, ts_late),
            )
            conn.execute(
                '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(2, 2, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)''',
                (ts_early, ts_early),
            )
        self.extract()
        records = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        self.assertEqual([r['tick_id'] for r in records if r.get('type') == 'tick'], [1, 2])
        self.assertEqual([r['run_id'] for r in records if r.get('type') == 'run'], [1, 2])

    def test_initial_tasks_includes_task_from_pruned_run_in_first_retained_tick(self):
        Store(self.db)
        ensure_check_schema(self.db)
        t_tick = '2023-11-14T22:10:00.000000+00:00'
        t_pruned = '2023-11-14T22:10:05.000000+00:00'
        t_kept = '2023-11-14T22:10:30.000000+00:00'
        pruned_tid = '00000000000000000000000000000011'
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                '''INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold,
                                      enabled, toml_order, last_started, last_actual_started_at,
                                      last_outcome, fault_count, prev_command, updated_at)
                   VALUES('c1', 60, 'x', 10, 's1', '{}', 3, 1, 0, NULL, NULL, NULL, 0, '', ?)''',
                (t_kept,),
            )
            conn.execute(
                '''INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                           unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(1, ?, ?, 'ok', 0, 0, 0, 1)''',
                (t_tick, t_kept),
            )
            # tick 1 内の run 1 は prune 済みで、その run が作った open タスクだけが残っている。
            conn.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id,
                                     created_at, updated_at, machine, kind, done_when)
                   VALUES(?, 'pruned', 'b', '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor', 'dw')''',
                (pruned_tid, t_pruned, t_pruned),
            )
            conn.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake,
                                           notified_at, last_wake_attempt_at, created_at)
                   VALUES(?, 'c1', 'event', 'k1', 's1', 0, NULL, NULL, ?)''',
                (pruned_tid, t_pruned),
            )
            # tick 1 内の保持 run 2 が同じ dedup_key='k1' を抑止する。
            stdout = json.dumps({'key': 'k1', 'title': 'k1', 'body': 'b'})
            conn.execute(
                '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(2, 1, 'c1', ?, ?, 0, 'suppressed', ?, '', 0, 0)''',
                (t_kept, t_kept, stdout),
            )
            conn.execute(
                '''INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id)
                   VALUES(2, 'k1', 'suppressed', NULL, ?)''',
                (pruned_tid,),
            )

        self.extract()
        records = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        header = records[0]
        self.assertEqual([t['task_id'] for t in header['initial_tasks']], [pruned_tid])

        result, report = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr + json.dumps(report, ensure_ascii=False))
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['summary']['matched_cases'], 1)

    def test_prior_fault_history_gap_classifies_fault_mismatch_as_state_reconstruction_gap(self):
        Store(self.db)
        ensure_check_schema(self.db)
        t1 = '2023-11-14T22:10:00.000000+00:00'
        t2 = '2023-11-14T22:11:00.000000+00:00'
        t3 = '2023-11-14T22:12:00.000000+00:00'
        fault_tid = '00000000000000000000000000000022'
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            # 窓の前に 2 回失敗済みのため、保持 run 1 の 1 回目の失敗で閾値 3 に達し fault が起票された状態。
            conn.execute(
                '''INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold,
                                      enabled, toml_order, last_started, last_actual_started_at,
                                      last_outcome, fault_count, prev_command, updated_at)
                   VALUES('c1', 60, 'x', 10, 's1', '{}', 3, 1, 0, ?, ?, 'ok_silent', 0, '', ?)''',
                (t2, t2, t2),
            )
            conn.execute(
                '''INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                           unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(1, ?, ?, 'ok', 0, 0, 0, 1)''',
                (t1, t1),
            )
            conn.execute(
                '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(1, 1, 'c1', ?, ?, 1, 'failed_exit', '', 'boom', 0, 0)''',
                (t1, t1),
            )
            conn.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id,
                                     created_at, updated_at, machine, kind, done_when)
                   VALUES(?, '[check-fault] c1 (failed_exit)', 'check=c1 outcome=failed_exit exit_code=1\nboom',
                          '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor', 'dw')''',
                (fault_tid, t1, t1),
            )
            conn.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake,
                                           notified_at, last_wake_attempt_at, created_at)
                   VALUES(?, 'c1', 'fault', '', 'check-fault', 1, NULL, NULL, ?)''',
                (fault_tid, t1),
            )

        self.extract()
        records = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        self.assertTrue(records[0]['checks'][0].get('fault_history_maybe_truncated'))

        result, report = self.replay()
        self.assertEqual(result.returncode, 1)
        self.assertGreater(len(report['mismatches']), 0)
        self.assertEqual(report['summary']['mismatches_by_class'].get('unclassified', 0), 0)
        by_field = {item['field']: item['classification'] for item in report['mismatches']}
        self.assertEqual(by_field.get('fault_task_created'), 'state_reconstruction_gap')
        self.assertEqual(by_field.get('tasks_created[fault:]'), 'state_reconstruction_gap')

        # 成功 run でリセットされた後の fault 不一致は unclassified に戻る。
        records.extend([
            {'type': 'tick', 'tick_id': 2, 'started_at': t2, 'finished_at': t2, 'status': 'ok'},
            {
                'type': 'run', 'tick_id': 2, 'run_id': 2, 'check_name': 'c1',
                'started_at': t2, 'finished_at': t2, 'exit_code': 0, 'outcome': 'ok_silent',
                'events_deferred': 0, 'clock_anomaly': 0, 'stdout_excerpt': '', 'stderr_excerpt': '',
                'events': [], 'tasks_created': [], 'tasks_final': [], 'fault_task_created': False,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            },
            {'type': 'tick', 'tick_id': 3, 'started_at': t3, 'finished_at': t3, 'status': 'ok'},
            {
                'type': 'run', 'tick_id': 3, 'run_id': 3, 'check_name': 'c1',
                'started_at': t3, 'finished_at': t3, 'exit_code': 1, 'outcome': 'failed_exit',
                'events_deferred': 0, 'clock_anomaly': 0, 'stdout_excerpt': '', 'stderr_excerpt': 'boom',
                'events': [], 'tasks_created': [], 'tasks_final': [], 'fault_task_created': True,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            },
        ])
        mutated = self.root / 'golden-after-reset.jsonl'
        with open(mutated, 'w', encoding='utf-8') as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        res2, rep2 = self.replay(mutated, out=self.root / 'report-after-reset.json')
        self.assertEqual(res2.returncode, 1)
        run3_mismatches = [m for m in rep2['mismatches'] if m.get('run_id') == 3]
        self.assertEqual(len(run3_mismatches), 1)
        self.assertEqual(run3_mismatches[0]['field'], 'fault_task_created')
        self.assertEqual(run3_mismatches[0]['classification'], 'unclassified')


if __name__ == '__main__':
    unittest.main()
