import contextlib
import errno
import io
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
from test_app import StoreTestCase, isolated_env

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


class DiffTestFixture(StoreTestCase):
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
            'enabled': True,
            'threshold_seconds': 60,
            'active_threshold_seconds': 60,
            'renotify_seconds': 60,
            'assumed': True,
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
        self.assertEqual(result.returncode, 1, result.stderr + json.dumps(report, ensure_ascii=False))
        # tick 2 で起票された単一通知の request は tick 3 で滞留全件に上書きされるため、
        # golden (最終状態) との差分は content_maybe_updated による state_reconstruction_gap の 1 件だけ。
        self.assertEqual(report['summary']['mismatched_cases'], 1, report)
        self.assertEqual(len(report['mismatches']), 1, report['mismatches'])
        mm = report['mismatches'][0]
        self.assertEqual((mm['kind'], mm['tick_id'], mm['field'], mm['classification']),
                         ('stagnation', 2, 'request', 'state_reconstruction_gap'))
        self.assertGreater(report['summary']['compared_cases'], 0)
        self.assertEqual(report['summary']['excluded_cases'], 0)

    def test_unexpected_task_report_omits_scratch_uuid(self):
        run = {'tasks_created': []}
        task = {'kind': 'event', 'dedup_key': 'example', 'title': '確認'}
        findings = []
        for task_id in ('a' * 32, 'b' * 32):
            report = difftest_mod._new_report()
            decision = {'tasks_created': [dict(task, task_id=task_id)]}
            difftest_mod._compare_run(mock.Mock(), run, decision, {}, report)
            self.assertEqual(decision['tasks_created'][0]['task_id'], task_id)
            findings.append(report['mismatches'])

        self.assertEqual(findings[0], findings[1])
        self.assertEqual(len(findings[0]), 1)
        self.assertIsNone(findings[0][0]['golden'])
        self.assertEqual(findings[0][0]['replay'], task)

    def test_unexpected_stagnation_task_report_normalizes_only_scratch_uuid(self):
        scratch = mock.Mock()
        scratch.golden_to_scratch = {'golden-origin': 'c' * 32}
        scratch.task_dedup_key.side_effect = lambda value: None if value == 'unknown' else 'old'
        golden_info = {'stable-id': {}}
        for oldest_id, expected in (
            ('c' * 32, 'golden-origin'), ('e' * 32, '<oldest_task_id>'),
            ('stable-id', 'stable-id'), ('unknown', 'unknown'),
        ):
            with self.subTest(oldest_id=oldest_id):
                report = difftest_mod._new_report()
                body = f'age_seconds=120\r\nbody_literal={oldest_id}\r\n'
                request = f'oldest_task_id={oldest_id}\r\n{body}'
                task = {'task_id': 'd' * 32, 'kind': app.CHECK_STAGNATION_KIND, 'request': request}
                difftest_mod._compare_run(scratch, {}, {'tasks_created': [task]}, golden_info, report)
                self.assertEqual(len(report['mismatches']), 1)
                finding = report['mismatches'][0]
                self.assertIsNone(finding['golden'])
                self.assertEqual(finding['replay']['request'],
                                 f'oldest_task_id={expected}\r\n{body}')
                self.assertEqual(task['request'], request)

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
        # 変異させた run の outcome 不一致は unclassified。後続 tick の滞留通知は全件列挙のため
        # 候補数差が state_reconstruction_gap として現れる場合がある。
        unclassified = [m for m in report['mismatches'] if m.get('classification') != 'state_reconstruction_gap']
        self.assertEqual(len(unclassified), 1, report['mismatches'])
        mismatch = unclassified[0]
        self.assertEqual(mismatch['field'], 'outcome')
        self.assertEqual(mismatch['run_id'], target['run_id'])
        self.assertEqual(mismatch['golden'], 'ok_silent')
        self.assertEqual(mismatch['replay'], 'fired')
        self.assertEqual(report['summary']['mismatched_cases'], len(report['mismatches']))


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
            'sys.stdin.reconfigure(encoding="utf-8")\n'
            'sys.stdout.reconfigure(encoding="utf-8")\n'
            'def emit(obj):\n'
            '    print(json.dumps(obj, ensure_ascii=False))\n'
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
            '    emit(fault_result("failed_timeout"))\n'
            'elif run.get("aborted"):\n'
            '    emit({"outcome": "aborted", "events": [], "events_deferred": 0, "tasks_created": [], "fault_task_created": False})\n'
            'elif run["exit_code"] != 0:\n'
            '    emit(fault_result("failed_exit"))\n'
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
            '        emit(fault_result("failed_output"))\n'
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
            '        emit({"outcome": outcome, "events": events, "events_deferred": 0, "tasks_created": tasks, "fault_task_created": False})\n',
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

    def test_external_adapter_uses_utf8_under_ascii_locale(self):
        self.commit_config(
            '''
[[checks]]
name = "jp"
interval = 60
command = "scripts/jp.sh"
timeout = 10
skill = "jp-skill"
'''.strip() + '\n',
            {
                'scripts/jp.sh': (
                    '#!/bin/sh\n'
                    'printf \'%s\\n\' \'{"key":"k1","title":"日本語タイトル","body":"日本語本文"}\'\n'
                ),
            },
        )
        res_tick = self.cli(
            'check', 'tick', '--config', str(self.config), '--no-wake',
            env_extra={'CUE_CHECK_NOW': '1700000000'},
        )
        self.assertEqual(res_tick.returncode, 0, res_tick.stderr)
        self.extract()

        adapter = self.root / 'external_adapter.py'
        self._write_deriving_adapter(adapter)
        result = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', shlex.join([sys.executable, str(adapter)]),
            '--out', str(self.report),
            env_extra={'LC_ALL': 'C', 'LANG': 'C', 'PYTHONUTF8': '0'},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(self.report.read_text(encoding='utf-8'))
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['summary']['matched_cases'], 1)

    def test_orphan_run_applies_targets_before_dispatch(self):
        t_before = '2023-11-14T22:10:00.000000+00:00'
        t_done = '2023-11-14T22:11:00.000000+00:00'
        t_run = '2023-11-14T22:13:20.000000+00:00'
        task_id = '00000000000000000000000000000099'
        records = [
            {
                'type': 'header', 'schema': 1, 'source': {'db': 'fixture.sqlite3'},
                'checks': [{'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'interval': 60, 'enabled': 1}],
                'initial_tasks': [{
                    'task_id': 'init1', 'kind': 'event', 'dedup_key': 'k1',
                    'check_name': 'c1', 'task_kind': 'monitor', 'skill': 's1',
                    'needs_wake': 0, 'lane': 'done', 'created_at': t_before, 'updated_at': t_done,
                }],
            },
            {
                'type': 'run', 'tick_id': 99, 'run_id': 1, 'check_name': 'c1',
                'started_at': t_run, 'finished_at': t_run, 'exit_code': 0,
                'outcome': 'fired', 'events_deferred': 0, 'clock_anomaly': 0,
                'stdout_excerpt': json.dumps({'key': 'k1', 'title': 'k1', 'body': 'b'}),
                'stderr_excerpt': '',
                'events': [{'dedup_key': 'k1', 'outcome': 'fired', 'task_id': task_id, 'suppressed_by_task_id': None}],
                'tasks_created': [{
                    'task_id': task_id, 'kind': 'event', 'dedup_key': 'k1',
                    'title': 'k1', 'request': 'b', 'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': 'skill:s1 の手順で対応し完了する',
                    'skill': 's1', 'needs_wake': 1, 'created_at': t_run,
                }],
                'tasks_final': [{'task_id': task_id, 'lane': 'todo', 'updated_at': t_run}],
                'fault_task_created': False,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            },
        ]
        with open(self.golden, 'w', encoding='utf-8') as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')

        seen_open_tasks = self.root / 'orphan-open-tasks.json'
        base_adapter = self.root / 'external_adapter.py'
        self._write_deriving_adapter(base_adapter)
        wrapper = self.root / 'recording_adapter.py'
        wrapper.write_text(
            'import json, subprocess, sys\n'
            'raw = sys.stdin.read()\n'
            'case = json.loads(raw)\n'
            f'open({str(seen_open_tasks)!r}, "w", encoding="utf-8").write(json.dumps(case["open_tasks"]))\n'
            f'proc = subprocess.run([sys.executable, {str(base_adapter)!r}], input=raw, capture_output=True, text=True, encoding="utf-8", check=True)\n'
            'sys.stdout.write(proc.stdout)\n',
            encoding='utf-8',
        )
        res_ext = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', shlex.join([sys.executable, str(wrapper)]),
            '--out', str(self.report),
        )
        rep_ext = json.loads(self.report.read_text(encoding='utf-8'))
        self.assertEqual(res_ext.returncode, 0, res_ext.stderr + json.dumps(rep_ext, ensure_ascii=False))
        self.assertEqual(json.loads(seen_open_tasks.read_text(encoding='utf-8')), [])
        self.assertEqual(rep_ext['mismatches'], [])
        self.assertEqual(rep_ext['summary']['matched_cases'], 1)

        res_py, rep_py = self.replay(out=self.root / 'report-py.json')
        self.assertEqual(res_py.returncode, 0, res_py.stderr)
        self.assertEqual(rep_py['mismatches'], [])
        self.assertEqual(rep_py['summary']['matched_cases'], 1)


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

    def test_write_failure_leaves_no_partial_file_or_temp_on_extract_and_replay(self):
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
                   VALUES(1, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)''',
                (ts, ts),
            )

        real_dumps = difftest_mod.json.dumps
        calls = {'count': 0}

        def fail_on_second_record(*args, **kwargs):
            calls['count'] += 1
            if calls['count'] == 2:
                raise OSError('No space left on device')
            return real_dumps(*args, **kwargs)

        err_extract = io.StringIO()
        with mock.patch.object(difftest_mod.json, 'dumps', side_effect=fail_on_second_record):
            with contextlib.redirect_stderr(err_extract):
                rc_ext = difftest_mod.main([
                    'extract', '--db', str(self.db), '--out', str(self.golden),
                ])
        self.assertEqual(rc_ext, 2)
        self.assertIn('difftest:', err_extract.getvalue())
        self.assertFalse(os.path.lexists(self.golden))
        self.assertEqual(list(self.root.glob('.difftest-*')), [])

        # 失敗後も同じ出力先へ正常に再試行できる。
        self.extract()
        self.assertTrue(self.golden.exists())

        err_replay = io.StringIO()
        with mock.patch.object(difftest_mod.os, 'fsync', side_effect=OSError('No space left on device')):
            with contextlib.redirect_stderr(err_replay):
                rc_rep = difftest_mod.main([
                    'replay', '--golden', str(self.golden), '--out', str(self.report),
                ])
        self.assertEqual(rc_rep, 2)
        self.assertIn('difftest:', err_replay.getvalue())
        self.assertFalse(os.path.lexists(self.report))
        self.assertEqual(list(self.root.glob('.difftest-*')), [])

        res_ok, rep_ok = self.replay()
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertEqual(rep_ok['summary']['matched_cases'], 1)


def _is_pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f'/proc/{pid}/stat')
    try:
        stat_text = stat_path.read_text(encoding='utf-8')
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        return True
    after_comm = stat_text.rsplit(')', 1)[-1].split()
    if after_comm and after_comm[0] in ('Z', 'X'):
        return False
    return True


class ExternalAdapterErrorTests(DiffTestFixture):
    def test_is_pid_alive_treats_zombie_as_not_alive(self):
        proc = subprocess.Popen([sys.executable, '-c', 'pass'])
        try:
            deadline = time.monotonic() + 5.0
            state = None
            while time.monotonic() < deadline:
                try:
                    stat_text = Path(f'/proc/{proc.pid}/stat').read_text(encoding='utf-8')
                    state = stat_text.rsplit(')', 1)[-1].split()[0]
                    if state == 'Z':
                        break
                except (FileNotFoundError, IndexError):
                    break
                time.sleep(0.01)
            self.assertEqual(state, 'Z')
            self.assertFalse(_is_pid_alive(proc.pid))
        finally:
            proc.wait(timeout=5.0)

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
        pid_tmp = self.root / 'helper.pid.tmp'
        adapter = self.root / 'spawning_adapter.py'
        adapter.write_text(
            'import os, subprocess, sys, time\n'
            'helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
            f'with open({str(pid_tmp)!r}, "w", encoding="utf-8") as fh:\n'
            '    fh.write(str(helper.pid))\n'
            f'os.replace({str(pid_tmp)!r}, {str(pid_file)!r})\n'
            'time.sleep(30)\n',
            encoding='utf-8',
        )

        real_popen = difftest_mod.subprocess.Popen

        def synced_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            # タイムアウト計測に入る前に、helper の起動と pid ファイル出力を上限付きで待つ。
            start_deadline = time.monotonic() + 10.0
            while time.monotonic() < start_deadline:
                if pid_file.exists() or proc.poll() is not None:
                    break
                time.sleep(0.01)
            return proc

        stderr_buf = io.StringIO()
        with mock.patch.dict(os.environ, {'DIFFTEST_ADAPTER_TIMEOUT': '0.2'}):
            with mock.patch.object(difftest_mod.subprocess, 'Popen', side_effect=synced_popen):
                with contextlib.redirect_stderr(stderr_buf):
                    returncode = difftest_mod.main([
                        'replay', '--golden', str(self.golden),
                        '--adapter-cmd', shlex.join([sys.executable, str(adapter)]),
                        '--out', str(self.report),
                    ])
        stderr_text = stderr_buf.getvalue()
        self.assertEqual(returncode, 2)
        self.assertIn('difftest:', stderr_text)
        self.assertNotIn('Traceback', stderr_text)
        self.assertTrue(pid_file.exists(), 'helper process did not start before timeout')
        helper_pid = int(pid_file.read_text(encoding='utf-8').strip())

        # プロセスグループ kill 後の終了完了を最大 2 秒待つ (zombie は終了として扱う)。
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            if not _is_pid_alive(helper_pid):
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
                        'stagnated_task_id=init1',
                        'stagnated_count=1',
                        'open_tasks=1',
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
                        f'stagnated_task_id={id_a}',
                        f'stagnated_task_id={id_b}',
                        'stagnated_count=2',
                        'open_tasks=2',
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
            f'stagnated_task_id={id_b}',
            f'stagnated_task_id={id_a}',
            'stagnated_count=2',
            'open_tasks=2',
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

    def test_stagnation_ids_hash_is_compared_as_the_mapped_id_set(self):
        t0 = '2023-11-14T22:10:00.000000+00:00'
        t_stag = '2023-11-14T22:15:00.000000+00:00'
        ids = [f'{index:032x}' for index in range(1, 18)]
        runs = []
        for index, task_id in enumerate(ids):
            key, at = f'k{index}', f'2023-11-14T22:10:{index:02d}.000000+00:00'
            runs.append({
                'type': 'run', 'tick_id': 1, 'run_id': index + 1, 'check_name': 'c1',
                'started_at': at, 'finished_at': at, 'exit_code': 0,
                'outcome': 'fired', 'events_deferred': 0, 'clock_anomaly': 0,
                'stdout_excerpt': json.dumps({'key': key, 'title': key, 'body': 'b'}),
                'stderr_excerpt': '',
                'events': [{'dedup_key': key, 'outcome': 'fired', 'task_id': task_id, 'suppressed_by_task_id': None}],
                'tasks_created': [{
                    'task_id': task_id, 'kind': 'event', 'dedup_key': key,
                    'title': key, 'request': 'b', 'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': 'skill:s1 の手順で対応し完了する', 'skill': 's1', 'needs_wake': 1,
                    'created_at': at,
                }],
                'tasks_final': [{'task_id': task_id, 'lane': 'todo', 'updated_at': at}],
                'fault_task_created': False,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            })

        def replay_with(request):
            self._write_golden([
                self._header(),
                {'type': 'tick', 'tick_id': 1, 'started_at': t0, 'finished_at': t0, 'status': 'ok'},
                *runs,
                {'type': 'stagnation', 'tick_id': 1, 'created': False},
                {'type': 'tick', 'tick_id': 2, 'started_at': t_stag, 'finished_at': t_stag, 'status': 'ok'},
                {
                    'type': 'stagnation', 'tick_id': 2, 'created': True,
                    'task': {
                        'task_id': 'stag1', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                        'title': app.CHECK_STAGNATION_TITLE, 'request': request,
                        'lane': 'todo', 'task_kind': 'monitor',
                        'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
                    },
                    'task_final': {'lane': 'todo', 'updated_at': t_stag},
                    'fidelity': {'content_maybe_updated': False},
                },
            ])
            return difftest_mod.replay_golden(self.golden)['mismatches']

        request = app._build_stagnation_request(60, ids[0], t0, 300, ids, 17)
        self.assertIn(f'stagnated_ids_sha256={app._stagnated_ids_sha256(ids)}', request)
        self.assertEqual(replay_with(request), [])

        # 一覧に載らない ID だけが違う集合は、ハッシュの行でしか見つけられない。
        self.assertNotIn(ids[-1], request)
        other = app._build_stagnation_request(60, ids[0], t0, 300, [*ids[:-1], 'f' * 32], 17)
        self.assertEqual([item['field'] for item in replay_with(other)], ['request'])

    def test_stagnation_ids_hash_is_not_remapped_without_a_proven_id_set(self):
        remap = difftest_mod._remap_stagnation_ids_hash
        golden, replay = (
            f'stagnated_ids_sha256={app._stagnated_ids_sha256(ids)}' for ids in (['g1', 'g2'], ['s1', 's2'])
        )
        mapping = {'s1': 'g1', 's2': 'g2'}
        self.assertEqual(remap(golden, replay, ['s1', 's2'], mapping), replay)
        # 検出側のハッシュが、数え直した集合と合わない。
        self.assertEqual(remap(golden, f'stagnated_ids_sha256={"0" * 64}', ['s1', 's2'], mapping), golden)
        # 対応の無い ID がある。
        self.assertEqual(remap(golden, replay, ['s1', 's2'], {'s1': 'g1'}), golden)

    def test_stagnated_scratch_ids_match_the_detector_conditions(self):
        scratch = difftest_mod.ScratchLedger(self.root / 'scratch.sqlite3', self._header())
        old, edge, new = (
            f'2023-11-14T22:{minute}:00.000000+00:00' for minute in ('10', '13', '14')
        )
        now_ts = difftest_mod._parse_ts('2023-11-14T22:15:00.000000+00:00')
        config = {'enabled': True, 'threshold_seconds': 120, 'active_threshold_seconds': 240, 'renotify_seconds': 120}
        rows = [
            ('todo-old', 'todo', old, '', 'event'),
            ('todo-edge', 'todo', edge, '', 'event'),
            ('todo-new', 'todo', new, '', 'event'),
            ('todo-claimed', 'todo', old, new, 'event'),
            ('worker-old', 'worker', old, '', 'event'),
            ('worker-active', 'worker', '2023-11-14T22:12:00.000000+00:00', '', 'event'),
            ('doing-old', 'doing', old, '', 'event'),
            ('doing-claimed', 'doing', old, new, 'event'),
            ('done-old', 'done', old, '', 'event'),
            ('human-old', 'human_action', old, '', 'event'),
        ]
        with scratch.connect() as connection, connection:
            for task_id, lane, created_at, claimed_at, kind in rows:
                scratch._insert_task_row(
                    connection, task_id=task_id, title=task_id, request='', lane=lane,
                    task_kind='monitor', done_when='', created_at=created_at,
                )
                connection.execute('UPDATE tasks SET claimed_at=? WHERE id=?', (claimed_at, task_id))
                scratch._insert_check_task(
                    connection, task_id=task_id, check_name='c1', kind=kind, dedup_key=task_id,
                    skill='', needs_wake=0, created_at=created_at,
                )
        action = app.detect_task_stagnation(scratch.path, now_ts, config)
        self.assertEqual(action['action'], 'created')
        with scratch.connect() as connection:
            # 起票済みの滞留通知は、古くても数えない。
            connection.execute('UPDATE tasks SET created_at=? WHERE id=?', (old, action['task_id']))
            counted = difftest_mod._stagnated_scratch_ids(connection, config, now_ts)
            request = connection.execute('SELECT request FROM tasks WHERE id=?', (action['task_id'],)).fetchone()[0]
        detected = [line.split('=', 1)[1] for line in request.splitlines() if line.startswith('stagnated_task_id=')]
        self.assertEqual(sorted(counted), sorted(detected))
        self.assertEqual(sorted(counted), ['doing-old', 'todo-claimed', 'todo-old', 'worker-old'])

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
                        'stagnated_task_id=init1',
                        'stagnated_count=1',
                        'open_tasks=1',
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
            'stagnated_task_id=init1',
            'stagnated_count=1',
            'open_tasks=1',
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
                        'stagnated_task_id=init1',
                        'stagnated_count=1',
                        'open_tasks=1',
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
                        'stagnated_task_id=init1',
                        'stagnated_count=1',
                        'open_tasks=1',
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

    def test_stagnation_worker_uses_created_at_ignoring_updated_at_golden_replay(self):
        t_run = '2023-11-14T22:10:00.000000+00:00'
        t_active = '2023-11-14T22:11:30.000000+00:00'
        t_tick1 = '2023-11-14T22:12:00.000000+00:00'  # age from created_at = 120s > 60s (updated_at ignored)
        checks = [
            {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'interval': 60, 'enabled': 1},
        ]
        id_worker = '0000000000000000000000000000000w'
        records = [
            self._header(checks=checks),
            {'type': 'tick', 'tick_id': 1, 'started_at': t_run, 'finished_at': t_run, 'status': 'ok'},
            {
                'type': 'run', 'tick_id': 1, 'run_id': 1, 'check_name': 'c1',
                'started_at': t_run, 'finished_at': t_run, 'exit_code': 0,
                'outcome': 'fired', 'events_deferred': 0, 'clock_anomaly': 0,
                'stdout_excerpt': json.dumps({'key': 'k1', 'title': 'k1', 'body': 'b'}),
                'stderr_excerpt': '',
                'events': [{'dedup_key': 'k1', 'outcome': 'fired', 'task_id': id_worker, 'suppressed_by_task_id': None}],
                'tasks_created': [{
                    'task_id': id_worker, 'kind': 'event', 'dedup_key': 'k1',
                    'title': 'k1', 'request': 'b', 'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': 'skill:s1 の手順で対応し完了する',
                    'skill': 's1', 'needs_wake': 1, 'created_at': t_run,
                }],
                'tasks_final': [{'task_id': id_worker, 'lane': 'worker', 'updated_at': t_active}],
                'fault_task_created': False,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            },
            {'type': 'stagnation', 'tick_id': 1, 'created': False},
            {'type': 'tick', 'tick_id': 2, 'started_at': t_tick1, 'finished_at': t_tick1, 'status': 'ok'},
            {
                'type': 'stagnation', 'tick_id': 2, 'created': True,
                'task': {
                    'task_id': 'stag1', 'kind': app.CHECK_STAGNATION_KIND, 'dedup_key': '',
                    'title': app.CHECK_STAGNATION_TITLE,
                    'request': '\n'.join([
                        'threshold_seconds=60',
                        f'oldest_task_id={id_worker}',
                        f'oldest_created_at={t_run}',
                        'age_seconds=120',
                        f'stagnated_task_id={id_worker}',
                        'stagnated_count=1',
                        'open_tasks=1',
                    ]),
                    'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': app.CHECK_STAGNATION_DONE_WHEN, 'skill': '', 'needs_wake': 1,
                },
                'task_final': {'lane': 'todo', 'updated_at': t_tick1},
                'fidelity': {'content_maybe_updated': False},
            },
        ]
        self._write_golden(records)
        result, report = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr + json.dumps(report, ensure_ascii=False))
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['summary']['mismatched_cases'], 0)

    def test_stagnation_oldest_task_tie_waiver_rejects_done_lane(self):
        t_run = '2023-11-14T22:10:00.000000+00:00'
        t_stag = '2023-11-14T22:12:00.000000+00:00'
        checks = [
            {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'interval': 60, 'enabled': 1},
            {'name': 'c2', 'skill': 's2', 'fault_threshold': 3, 'interval': 60, 'enabled': 1},
        ]
        id_a = '0000000000000000000000000000000a'
        id_b = '0000000000000000000000000000000b'

        def make_run(run_id, check_name, task_id, key, final_lane):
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
                'tasks_final': [{'task_id': task_id, 'lane': final_lane, 'updated_at': t_run}],
                'fault_task_created': False,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            }

        records = [
            self._header(checks=checks),
            {'type': 'tick', 'tick_id': 1, 'started_at': t_run, 'finished_at': t_run, 'status': 'ok'},
            make_run(1, 'c1', id_a, 'k1', 'done'),
            make_run(2, 'c2', id_b, 'k2', 'todo'),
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
                        'stagnated_task_id=init1',
                        'stagnated_count=1',
                        'open_tasks=1',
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

        # open な fault タスクが残る間は成功 run の後でも前史フラグを解除しない。
        t4 = '2023-11-14T22:13:00.000000+00:00'
        t5 = '2023-11-14T22:14:00.000000+00:00'
        t6 = '2023-11-14T22:15:00.000000+00:00'

        def make_fail_run(tick_id, run_id, ts, *, fault_created=False):
            return {
                'type': 'run', 'tick_id': tick_id, 'run_id': run_id, 'check_name': 'c1',
                'started_at': ts, 'finished_at': ts, 'exit_code': 1, 'outcome': 'failed_exit',
                'events_deferred': 0, 'clock_anomaly': 0, 'stdout_excerpt': '', 'stderr_excerpt': 'boom',
                'events': [], 'tasks_created': [], 'tasks_final': [],
                'fault_task_created': fault_created,
                'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
            }

        ok_run = {
            'type': 'run', 'tick_id': 2, 'run_id': 2, 'check_name': 'c1',
            'started_at': t2, 'finished_at': t2, 'exit_code': 0, 'outcome': 'ok_silent',
            'events_deferred': 0, 'clock_anomaly': 0, 'stdout_excerpt': '', 'stderr_excerpt': '',
            'events': [], 'tasks_created': [], 'tasks_final': [], 'fault_task_created': False,
            'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
        }
        open_fault_records = list(records) + [
            {'type': 'tick', 'tick_id': 2, 'started_at': t2, 'finished_at': t2, 'status': 'ok'},
            ok_run,
            {'type': 'tick', 'tick_id': 3, 'started_at': t3, 'finished_at': t3, 'status': 'ok'},
            make_fail_run(3, 3, t3, fault_created=False),
            {'type': 'tick', 'tick_id': 4, 'started_at': t4, 'finished_at': t4, 'status': 'ok'},
            make_fail_run(4, 4, t4, fault_created=False),
            {'type': 'tick', 'tick_id': 5, 'started_at': t5, 'finished_at': t5, 'status': 'ok'},
            # 台帳側は fault_tid が open のままなので新規起票せず、scratch 側だけが閾値 3 到達で起票する。
            make_fail_run(5, 5, t5, fault_created=False),
        ]
        open_golden = self.root / 'golden-open-fault.jsonl'
        with open(open_golden, 'w', encoding='utf-8') as handle:
            for record in open_fault_records:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        res_open, rep_open = self.replay(open_golden, out=self.root / 'report-open-fault.json')
        self.assertEqual(res_open.returncode, 1)
        run5_mismatches = [m for m in rep_open['mismatches'] if m.get('run_id') == 5]
        self.assertGreater(len(run5_mismatches), 0)
        by_field5 = {m['field']: m['classification'] for m in run5_mismatches}
        self.assertEqual(by_field5.get('fault_task_created'), 'state_reconstruction_gap')
        self.assertEqual(by_field5.get('tasks_created[fault:]'), 'state_reconstruction_gap')

        # 台帳側の fault タスクが完了 (done) して open 状態が一致した後の成功 run ならフラグが解除される。
        closed_records = [json.loads(json.dumps(r)) for r in records]
        closed_records[2]['tasks_final'] = [{'task_id': fault_tid, 'lane': 'done', 'updated_at': t2}]
        closed_records.extend([
            {'type': 'tick', 'tick_id': 2, 'started_at': t2, 'finished_at': t2, 'status': 'ok'},
            ok_run,
            {'type': 'tick', 'tick_id': 3, 'started_at': t3, 'finished_at': t3, 'status': 'ok'},
            make_fail_run(3, 3, t3, fault_created=True),
        ])
        mutated = self.root / 'golden-after-reset.jsonl'
        with open(mutated, 'w', encoding='utf-8') as handle:
            for record in closed_records:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        res2, rep2 = self.replay(mutated, out=self.root / 'report-after-reset.json')
        self.assertEqual(res2.returncode, 1)
        run3_mismatches = [m for m in rep2['mismatches'] if m.get('run_id') == 3]
        self.assertEqual(len(run3_mismatches), 1)
        self.assertEqual(run3_mismatches[0]['field'], 'fault_task_created')
        self.assertEqual(run3_mismatches[0]['classification'], 'unclassified')

    def test_golden_fault_tracker_prunes_completed_faults_and_keeps_future_or_unknown_open(self):
        t1 = '2023-11-14T22:10:00.000000+00:00'
        t2 = '2023-11-14T22:11:00.000000+00:00'
        t3 = '2023-11-14T22:12:00.000000+00:00'
        t4 = '2023-11-14T22:13:00.000000+00:00'
        tracker = difftest_mod._GoldenFaultTracker([
            {
                'task_id': 'f_done_t2', 'kind': 'fault', 'dedup_key': '',
                'check_name': 'c_done', 'lane': 'done', 'updated_at': t2,
            },
            {
                'task_id': 'f_future_t4', 'kind': 'fault', 'dedup_key': '',
                'check_name': 'c_future', 'lane': 'done', 'updated_at': t4,
            },
            {
                'task_id': 'f_unknown_ts', 'kind': 'fault', 'dedup_key': '',
                'check_name': 'c_unknown', 'lane': 'done', 'updated_at': 'not-a-timestamp',
            },
            {
                'task_id': 'f_missing_ts', 'kind': 'fault', 'dedup_key': '',
                'check_name': 'c_missing', 'lane': 'done', 'updated_at': None,
            },
            {
                'task_id': 'f_todo', 'kind': 'fault', 'dedup_key': '',
                'check_name': 'c_todo', 'lane': 'todo', 'updated_at': t1,
            },
            {
                'task_id': 'f_deferred', 'kind': 'fault', 'dedup_key': '',
                'check_name': 'c_deferred', 'lane': 'done', 'updated_at': t3,
                'after_run_id': 1,
            },
        ])
        tracker.record_run({
            'check_name': 'c_run_done',
            'tasks_created': [{'task_id': 'rf1', 'kind': 'fault'}],
            'tasks_final': [{'task_id': 'rf1', 'lane': 'done', 'updated_at': t2}],
        })

        tracker.apply_targets(t1)
        self.assertTrue(tracker.has_open_fault('c_done'))
        self.assertTrue(tracker.has_open_fault('c_run_done'))
        self.assertTrue(tracker.has_open_fault('c_future'))
        self.assertFalse(tracker.has_open_fault('c_deferred'))

        tracker.apply_targets(t2)
        self.assertFalse(tracker.has_open_fault('c_done'))
        self.assertNotIn('c_done', tracker._faults)
        self.assertFalse(tracker.has_open_fault('c_run_done'))
        self.assertNotIn('c_run_done', tracker._faults)
        self.assertTrue(tracker.has_open_fault('c_future'))
        self.assertEqual(len(tracker._faults['c_future']), 1)
        self.assertTrue(tracker.has_open_fault('c_unknown'))
        self.assertEqual(len(tracker._faults['c_unknown']), 1)
        self.assertTrue(tracker.has_open_fault('c_missing'))
        self.assertEqual(len(tracker._faults['c_missing']), 1)
        self.assertTrue(tracker.has_open_fault('c_todo'))
        self.assertEqual(len(tracker._faults['c_todo']), 1)

        tracker.promote(2)
        tracker.apply_targets(t3)
        self.assertFalse(tracker.has_open_fault('c_deferred'))
        self.assertNotIn('c_deferred', tracker._faults)
        self.assertTrue(tracker.has_open_fault('c_future'))

        tracker.apply_targets(t4)
        self.assertFalse(tracker.has_open_fault('c_future'))
        self.assertNotIn('c_future', tracker._faults)
        self.assertTrue(tracker.has_open_fault('c_unknown'))
        self.assertTrue(tracker.has_open_fault('c_missing'))
        self.assertTrue(tracker.has_open_fault('c_todo'))

    def test_golden_fault_tracker_record_run_requires_empty_dedup_key(self):
        tracker = difftest_mod._GoldenFaultTracker([])

        # (1) tasks_created に dedup_key 非空の fault のみ含む run は fault_task_created=True でも数えない。
        tracker.record_run({
            'check_name': 'c_nonempty',
            'tasks_created': [{
                'task_id': 'rf_nonempty',
                'kind': 'fault',
                'dedup_key': 'custom-key',
            }],
            'tasks_final': [{'task_id': 'rf_nonempty', 'lane': 'todo'}],
            'fault_task_created': True,
        })
        self.assertFalse(tracker.has_open_fault('c_nonempty'))

        # (2) dedup_key='' の fault を含む run では従来どおり open fault として数える。
        tracker.record_run({
            'check_name': 'c_empty',
            'tasks_created': [{
                'task_id': 'rf_empty',
                'kind': 'fault',
                'dedup_key': '',
            }],
            'tasks_final': [{'task_id': 'rf_empty', 'lane': 'todo'}],
            'fault_task_created': True,
        })
        self.assertTrue(tracker.has_open_fault('c_empty'))

        # 境界値: dedup_key が欠けている / None の場合は '' 扱いとして数える。
        tracker.record_run({
            'check_name': 'c_missing_key',
            'tasks_created': [{'task_id': 'rf_missing', 'kind': 'fault'}],
            'tasks_final': [{'task_id': 'rf_missing', 'lane': 'todo'}],
            'fault_task_created': True,
        })
        self.assertTrue(tracker.has_open_fault('c_missing_key'))

        tracker.record_run({
            'check_name': 'c_none_key',
            'tasks_created': [{'task_id': 'rf_none', 'kind': 'fault', 'dedup_key': None}],
            'tasks_final': [{'task_id': 'rf_none', 'lane': 'todo'}],
            'fault_task_created': True,
        })
        self.assertTrue(tracker.has_open_fault('c_none_key'))

        # フォールバック: tasks_created が空で fault_task_created=True の従来経路は維持する。
        tracker.record_run({
            'check_name': 'c_fallback_empty',
            'tasks_created': [],
            'tasks_final': [],
            'fault_task_created': True,
        })
        self.assertTrue(tracker.has_open_fault('c_fallback_empty'))

    def test_positioned_initial_task_does_not_suppress_earlier_retained_run(self):
        t_late = '2023-11-14T22:20:00.000000+00:00'
        t_early = '2023-11-14T22:10:00.000000+00:00'
        t_later = '2023-11-14T22:25:00.000000+00:00'
        t1_id = '00000000000000000000000000000101'
        t2_id = '00000000000000000000000000000102'
        stdout = json.dumps({'key': 'k1', 'title': 'k1', 'body': 'b'})

        def make_records(with_after_run_id):
            init_task = {
                'task_id': t2_id, 'kind': 'event', 'dedup_key': 'k1',
                'check_name': 'c1', 'task_kind': 'monitor', 'skill': 's1',
                'needs_wake': 0, 'lane': 'todo', 'created_at': t_early, 'updated_at': t_early,
            }
            if with_after_run_id:
                init_task['after_run_id'] = 1
            return [
                {
                    'type': 'header', 'schema': 1, 'source': {'db': 'fixture.sqlite3'},
                    'checks': [{'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'interval': 60, 'enabled': 1}],
                    'initial_tasks': [init_task],
                },
                {'type': 'tick', 'tick_id': 1, 'started_at': t_late, 'finished_at': t_late, 'status': 'ok'},
                {
                    'type': 'run', 'tick_id': 1, 'run_id': 1, 'check_name': 'c1',
                    'started_at': t_late, 'finished_at': t_late, 'exit_code': 0,
                    'outcome': 'fired', 'events_deferred': 0, 'clock_anomaly': 0,
                    'stdout_excerpt': stdout, 'stderr_excerpt': '',
                    'events': [{'dedup_key': 'k1', 'outcome': 'fired', 'task_id': t1_id, 'suppressed_by_task_id': None}],
                    'tasks_created': [{
                        'task_id': t1_id, 'kind': 'event', 'dedup_key': 'k1',
                        'title': 'k1', 'request': 'b', 'lane': 'todo', 'task_kind': 'monitor',
                        'done_when': 'skill:s1 の手順で対応し完了する',
                        'skill': 's1', 'needs_wake': 1, 'created_at': t_late,
                    }],
                    'tasks_final': [{'task_id': t1_id, 'lane': 'done', 'updated_at': t_later}],
                    'fault_task_created': False,
                    'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
                },
                {'type': 'tick', 'tick_id': 3, 'started_at': t_later, 'finished_at': t_later, 'status': 'ok'},
                {
                    'type': 'run', 'tick_id': 3, 'run_id': 3, 'check_name': 'c1',
                    'started_at': t_later, 'finished_at': t_later, 'exit_code': 0,
                    'outcome': 'suppressed', 'events_deferred': 0, 'clock_anomaly': 0,
                    'stdout_excerpt': stdout, 'stderr_excerpt': '',
                    'events': [{'dedup_key': 'k1', 'outcome': 'suppressed', 'task_id': None, 'suppressed_by_task_id': t2_id}],
                    'tasks_created': [], 'tasks_final': [], 'fault_task_created': False,
                    'fidelity': {'stdout_maybe_truncated': False, 'stdout_maybe_lossy': False, 'timed_out': False, 'content_maybe_updated': False},
                },
            ]

        # 位置なしだと R1 の発火が抑止されて不一致になる。
        without_pos = self.root / 'golden-without-pos.jsonl'
        with open(without_pos, 'w', encoding='utf-8') as handle:
            for record in make_records(False):
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        res_bad, rep_bad = self.replay(without_pos, out=self.root / 'report-without-pos.json')
        self.assertEqual(res_bad.returncode, 1)
        self.assertTrue(any(m.get('run_id') == 1 and m.get('field') == 'outcome' for m in rep_bad['mismatches']))

        # after_run_id があると R1 は抑止されず一致し、後続の R3 では抑止に効く。
        with open(self.golden, 'w', encoding='utf-8') as handle:
            for record in make_records(True):
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        res_ok, rep_ok = self.replay(out=self.root / 'report-with-pos.json')
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr + json.dumps(rep_ok, ensure_ascii=False))
        self.assertEqual(rep_ok['mismatches'], [])
        self.assertEqual(rep_ok['summary']['matched_cases'], 2)

    def test_extract_records_after_run_id_for_clock_rewound_pruned_task(self):
        Store(self.db)
        ensure_check_schema(self.db)
        t_late = '2023-11-14T22:20:00.000000+00:00'
        t_done = '2023-11-14T22:21:00.000000+00:00'
        t_early = '2023-11-14T22:10:00.000000+00:00'
        t_later = '2023-11-14T22:25:00.000000+00:00'
        t1_id = '00000000000000000000000000000201'
        t2_id = '00000000000000000000000000000202'
        stdout = json.dumps({'key': 'k1', 'title': 'k1', 'body': 'b'})
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                '''INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold,
                                      enabled, toml_order, last_started, last_actual_started_at,
                                      last_outcome, fault_count, prev_command, updated_at)
                   VALUES('c1', 60, 'x', 10, 's1', '{}', 3, 1, 0, ?, ?, 'suppressed', 0, '', ?)''',
                (t_later, t_later, t_later),
            )
            conn.execute(
                '''INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                           unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(1, ?, ?, 'ok', 0, 0, 0, 1)''',
                (t_late, t_late),
            )
            conn.execute(
                '''INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed,
                                           unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(3, ?, ?, 'ok', 0, 0, 0, 1)''',
                (t_later, t_later),
            )
            # R1 が t1_id を作り (done 済み)、その後に時計巻き戻しで prune された R2 が t2_id を作った状態。
            conn.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id,
                                     created_at, updated_at, machine, kind, done_when)
                   VALUES(?, 'k1', 'b', '', '', '', '', 'done', NULL, ?, ?, '', 'monitor',
                          'skill:s1 の手順で対応し完了する')''',
                (t1_id, t_late, t_done),
            )
            conn.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake,
                                           notified_at, last_wake_attempt_at, created_at)
                   VALUES(?, 'c1', 'event', 'k1', 's1', 1, NULL, NULL, ?)''',
                (t1_id, t_late),
            )
            conn.execute(
                '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(1, 1, 'c1', ?, ?, 0, 'fired', ?, '', 0, 0)''',
                (t_late, t_late, stdout),
            )
            conn.execute(
                '''INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id)
                   VALUES(1, 'k1', 'fired', ?, NULL)''',
                (t1_id,),
            )
            conn.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id,
                                     created_at, updated_at, machine, kind, done_when)
                   VALUES(?, 'k1', 'b', '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor',
                          'skill:s1 の手順で対応し完了する')''',
                (t2_id, t_early, t_early),
            )
            conn.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake,
                                           notified_at, last_wake_attempt_at, created_at)
                   VALUES(?, 'c1', 'event', 'k1', 's1', 1, NULL, NULL, ?)''',
                (t2_id, t_early),
            )
            conn.execute(
                '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code,
                                          outcome, stdout_excerpt, stderr_excerpt, events_deferred,
                                          clock_anomaly)
                   VALUES(3, 3, 'c1', ?, ?, 0, 'suppressed', ?, '', 0, 0)''',
                (t_later, t_later, stdout),
            )
            conn.execute(
                '''INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id)
                   VALUES(3, 'k1', 'suppressed', NULL, ?)''',
                (t2_id,),
            )

        self.extract()
        records = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        init_tasks = records[0]['initial_tasks']
        self.assertEqual(len(init_tasks), 1)
        self.assertEqual(init_tasks[0]['task_id'], t2_id)
        self.assertEqual(init_tasks[0].get('after_run_id'), 1)

        res, rep = self.replay()
        self.assertEqual(res.returncode, 0, res.stderr + json.dumps(rep, ensure_ascii=False))
        self.assertEqual(rep['mismatches'], [])
        self.assertEqual(rep['summary']['matched_cases'], 2)

    def test_content_maybe_updated_classifies_run_title_mismatch_as_state_reconstruction_gap(self):
        self.commit_config(
            '''
[[checks]]
name = "c1"
interval = 60
command = "scripts/fire.sh"
timeout = 10
skill = "s1"
'''.strip() + '\n',
            {
                'scripts/fire.sh': (
                    '#!/bin/sh\n'
                    'printf \'%s\\n\' \'{"key":"k1","title":"original title","body":"original body"}\'\n'
                ),
            },
        )
        res_tick = self.cli(
            'check', 'tick', '--config', str(self.config), '--no-wake',
            env_extra={'CUE_CHECK_NOW': '1700000000'},
        )
        self.assertEqual(res_tick.returncode, 0, res_tick.stderr)

        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            row = conn.execute('SELECT id, created_at FROM tasks').fetchone()
            self.assertIsNotNone(row)
            conn.execute(
                "UPDATE tasks SET title='edited title', updated_at='2023-11-14T22:15:00.000000+00:00' WHERE id=?",
                (row[0],),
            )

        self.extract()
        records = [
            json.loads(line)
            for line in self.golden.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
        run_rec = next(r for r in records if r.get('type') == 'run')
        self.assertTrue(run_rec['tasks_created'][0]['content_maybe_updated'])

        result, report = self.replay()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(report['mismatches']), 1)
        mismatch = report['mismatches'][0]
        self.assertEqual(mismatch['field'], 'tasks_created[event:k1].title')
        self.assertEqual(mismatch['golden'], 'edited title')
        self.assertEqual(mismatch['replay'], 'original title')
        self.assertEqual(mismatch['classification'], 'state_reconstruction_gap')
        self.assertEqual(report['summary']['mismatches_by_class'], {'state_reconstruction_gap': 1})

        # 非内容フィールド (skill) の不一致は content_maybe_updated でも unclassified のままにする。
        run_rec['tasks_created'][0]['skill'] = 'wrong-skill'
        mutated = self.root / 'golden-skill-mismatch.jsonl'
        with open(mutated, 'w', encoding='utf-8') as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        res2, rep2 = self.replay(mutated, out=self.root / 'report-skill-mismatch.json')
        self.assertEqual(res2.returncode, 1)
        by_field = {m['field']: m['classification'] for m in rep2['mismatches']}
        self.assertEqual(by_field, {
            'tasks_created[event:k1].title': 'state_reconstruction_gap',
            'tasks_created[event:k1].skill': 'unclassified',
        })


class ReplayCompletenessAndScratchSafetyTests(DiffTestFixture):
    def _write_header_only_golden(self, path=None):
        target = path or self.golden
        header = {
            'type': 'header',
            'schema': 1,
            'source': {'db': 'fixture.sqlite3'},
            'checks': [{
                'name': 'c1', 'skill': 's1', 'fault_threshold': 3,
                'interval': 60, 'enabled': 1,
            }],
            'initial_tasks': [],
        }
        target.write_text(json.dumps(header, ensure_ascii=False) + '\n', encoding='utf-8')

    def test_zero_compared_cases_header_only_golden_emits_warning(self):
        self._write_header_only_golden()
        result, report = self.replay()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['summary']['total_cases'], 0)
        self.assertEqual(report['summary']['compared_cases'], 0)
        self.assertEqual(len(report['warnings']), 1)
        self.assertIn('no_compared_cases', report['warnings'][0])
        self.assertIn('difftest: warning:', result.stderr)
        self.assertIn('no_compared_cases', result.stderr)

    def test_all_excluded_cases_emits_warning_and_nonempty_compared_has_no_warning(self):
        FidelityExtractionTests._make_single_run_ledger(self, 'x' * 4000, 'ok_silent')
        result_excl, report_excl = self.replay()
        self.assertEqual(result_excl.returncode, 0, result_excl.stderr)
        self.assertEqual(report_excl['summary']['total_cases'], 1)
        self.assertEqual(report_excl['summary']['compared_cases'], 0)
        self.assertEqual(len(report_excl['warnings']), 1)
        self.assertIn('no_compared_cases', report_excl['warnings'][0])
        self.assertIn('difftest: warning:', result_excl.stderr)

        db_ok = self.root / 'ok.sqlite3'
        golden_ok = self.root / 'ok.jsonl'
        report_ok_path = self.root / 'ok-report.json'
        Store(db_ok)
        ensure_check_schema(db_ok)
        ts = '2023-11-14T22:13:20.000000+00:00'
        with contextlib.closing(sqlite3.connect(db_ok)) as conn, conn:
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
                   VALUES(1, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)''',
                (ts, ts),
            )
        ext = self.difftest('extract', '--db', str(db_ok), '--out', str(golden_ok))
        self.assertEqual(ext.returncode, 0, ext.stderr)
        res_ok, rep_ok = self.replay(golden_ok, out=report_ok_path)
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertEqual(rep_ok['summary']['compared_cases'], 1)
        self.assertEqual(rep_ok['warnings'], [])
        self.assertNotIn('difftest: warning:', res_ok.stderr)

    def test_scratch_dir_rejects_existing_db_file(self):
        self._write_header_only_golden()
        scratch_dir = self.root / 'scratch-existing'
        scratch_dir.mkdir()
        existing_db = scratch_dir / 'scratch.sqlite3'
        Store(existing_db)
        ensure_check_schema(existing_db)
        before = existing_db.read_bytes()

        with self.assertRaises(FileExistsError):
            difftest_mod.replay_golden(self.golden, scratch_dir=scratch_dir)
        self.assertEqual(existing_db.read_bytes(), before)

        header = json.loads(self.golden.read_text(encoding='utf-8').splitlines()[0])
        with self.assertRaises(FileExistsError):
            difftest_mod.ScratchLedger(existing_db, header)
        self.assertEqual(existing_db.read_bytes(), before)

    def test_scratch_dir_rejects_symlink_and_broken_symlink(self):
        self._write_header_only_golden()
        target_db = self.root / 'real-target.sqlite3'
        Store(target_db)
        ensure_check_schema(target_db)
        before = target_db.read_bytes()

        scratch_dir = self.root / 'scratch-symlink'
        scratch_dir.mkdir()
        symlink_db = scratch_dir / 'scratch.sqlite3'
        os.symlink(target_db, symlink_db)

        with self.assertRaises(FileExistsError):
            difftest_mod.replay_golden(self.golden, scratch_dir=scratch_dir)
        self.assertTrue(os.path.islink(symlink_db))
        self.assertEqual(target_db.read_bytes(), before)

        header = json.loads(self.golden.read_text(encoding='utf-8').splitlines()[0])
        with self.assertRaises(FileExistsError):
            difftest_mod.ScratchLedger(symlink_db, header)
        self.assertEqual(target_db.read_bytes(), before)

        # dangling symlink も拒否する。
        broken_dir = self.root / 'scratch-broken'
        broken_dir.mkdir()
        broken_link = broken_dir / 'scratch.sqlite3'
        missing_target = self.root / 'does-not-exist.sqlite3'
        os.symlink(missing_target, broken_link)
        with self.assertRaises(FileExistsError):
            difftest_mod.replay_golden(self.golden, scratch_dir=broken_dir)
        self.assertTrue(os.path.islink(broken_link))
        self.assertFalse(missing_target.exists())

        with self.assertRaises(FileExistsError):
            difftest_mod.ScratchLedger(broken_link, header)
        self.assertTrue(os.path.islink(broken_link))
        self.assertFalse(missing_target.exists())

    def test_scratch_dir_allows_fresh_empty_directory(self):
        self._write_header_only_golden()
        fresh_dir = self.root / 'scratch-fresh'
        fresh_dir.mkdir()
        report = difftest_mod.replay_golden(self.golden, scratch_dir=fresh_dir)
        self.assertEqual(report['summary']['compared_cases'], 0)
        scratch_db = fresh_dir / 'scratch.sqlite3'
        self.assertTrue(scratch_db.exists())
        self.assertEqual(stat.S_IMODE(scratch_db.stat().st_mode), 0o600)

    def test_scratch_dir_creates_missing_nested_directory(self):
        self._write_header_only_golden()
        nested_dir = self.root / 'missing' / 'nested' / 'scratch'
        self.assertFalse((self.root / 'missing').exists())
        old_umask = os.umask(0o022)
        try:
            report = difftest_mod.replay_golden(self.golden, scratch_dir=nested_dir)
        finally:
            os.umask(old_umask)
        self.assertEqual(report['summary']['compared_cases'], 0)
        self.assertEqual(stat.S_IMODE(nested_dir.stat().st_mode), 0o700)
        scratch_db = nested_dir / 'scratch.sqlite3'
        self.assertTrue(scratch_db.exists())
        self.assertEqual(stat.S_IMODE(scratch_db.stat().st_mode), 0o600)

        # 制限的な umask (0o277) の下でも新規作成する scratch_dir は 0700、DB は 0600 になる。
        restricted_dir = self.root / 'missing-restricted-umask'
        self.assertFalse(restricted_dir.exists())
        old_umask = os.umask(0o277)
        try:
            report_restricted = difftest_mod.replay_golden(self.golden, scratch_dir=restricted_dir)
        finally:
            os.umask(old_umask)
        self.assertEqual(report_restricted['summary']['compared_cases'], 0)
        self.assertEqual(stat.S_IMODE(restricted_dir.stat().st_mode), 0o700)
        restricted_db = restricted_dir / 'scratch.sqlite3'
        self.assertTrue(restricted_db.exists())
        self.assertEqual(stat.S_IMODE(restricted_db.stat().st_mode), 0o600)

    def test_scratch_dir_preserves_existing_directory_mode(self):
        self._write_header_only_golden()
        existing_dir = self.root / 'scratch-existing-mode'
        existing_dir.mkdir()
        os.chmod(existing_dir, 0o750)
        report = difftest_mod.replay_golden(self.golden, scratch_dir=existing_dir)
        self.assertEqual(report['summary']['compared_cases'], 0)
        self.assertEqual(stat.S_IMODE(existing_dir.stat().st_mode), 0o750)
        scratch_db = existing_dir / 'scratch.sqlite3'
        self.assertTrue(scratch_db.exists())
        self.assertEqual(stat.S_IMODE(scratch_db.stat().st_mode), 0o600)

        # 多段の欠けた子を作成しても既存の最上位祖先の mode は変わらない。
        top_dir = self.root / 'scratch-existing-top-mode'
        top_dir.mkdir()
        os.chmod(top_dir, 0o750)
        nested_dir = top_dir / 'missing' / 'nested' / 'scratch'
        nested_report = difftest_mod.replay_golden(self.golden, scratch_dir=nested_dir)
        self.assertEqual(nested_report['summary']['compared_cases'], 0)
        self.assertEqual(stat.S_IMODE(top_dir.stat().st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(nested_dir.stat().st_mode), 0o700)
        nested_db = nested_dir / 'scratch.sqlite3'
        self.assertTrue(nested_db.exists())
        self.assertEqual(stat.S_IMODE(nested_db.stat().st_mode), 0o600)

    def test_scratch_dir_creates_missing_nested_directory_under_restricted_umask(self):
        self._write_header_only_golden()
        top_dir = self.root / 'existing-top-restricted'
        top_dir.mkdir()
        os.chmod(top_dir, 0o750)
        nested_dir = top_dir / 'missing' / 'nested' / 'scratch'
        self.assertFalse((top_dir / 'missing').exists())

        old_umask = os.umask(0o277)
        try:
            report = difftest_mod.replay_golden(self.golden, scratch_dir=nested_dir)
        finally:
            os.umask(old_umask)
        self.assertEqual(report['summary']['compared_cases'], 0)
        self.assertEqual(stat.S_IMODE(top_dir.stat().st_mode), 0o750)
        for created_dir in (
            top_dir / 'missing',
            top_dir / 'missing' / 'nested',
            nested_dir,
        ):
            self.assertEqual(stat.S_IMODE(created_dir.stat().st_mode), 0o700)
        scratch_db = nested_dir / 'scratch.sqlite3'
        self.assertTrue(scratch_db.exists())
        self.assertEqual(stat.S_IMODE(scratch_db.stat().st_mode), 0o600)

        # owner read も削る umask (0o777) 下でも O_PATH 経路で各段 0700 を確定して降りられる。
        # root 実行時は O_RDONLY が素通りし得るため、作成対象ディレクトリへの O_RDONLY | O_DIRECTORY
        # だけを PermissionError で拒否し、O_PATH + /proc/self/fd 経路を決定的に踏ませる。
        o_directory = getattr(os, 'O_DIRECTORY', 0)
        if hasattr(os, 'O_PATH') and o_directory and os.path.isdir('/proc/self/fd'):
            top_opath = self.root / 'existing-top-opath'
            top_opath.mkdir()
            os.chmod(top_opath, 0o750)
            nested_opath = top_opath / 'missing' / 'nested' / 'scratch'
            created_dirs = (
                top_opath / 'missing',
                top_opath / 'missing' / 'nested',
                nested_opath,
            )
            created_dir_set = set(created_dirs)
            o_path = os.O_PATH
            real_open = os.open
            real_chmod = os.chmod
            rdonly_rejected = []
            opath_opened = []
            proc_fd_chmods = []

            def wrapped_open(path, flags, *args, **kwargs):
                target = Path(os.fsdecode(os.fspath(path)))
                if (
                    target in created_dir_set
                    and (flags & o_directory) == o_directory
                    and (flags & os.O_ACCMODE) == os.O_RDONLY
                    and not (flags & o_path)
                ):
                    rdonly_rejected.append(target)
                    raise PermissionError(errno.EACCES, 'Permission denied', os.fspath(path))
                fd = real_open(path, flags, *args, **kwargs)
                if target in created_dir_set and (flags & o_path):
                    opath_opened.append((fd, target))
                return fd

            def wrapped_chmod(path, mode, *args, **kwargs):
                if isinstance(path, (str, bytes, os.PathLike)):
                    path_str = os.fsdecode(os.fspath(path))
                    if path_str.startswith('/proc/self/fd/'):
                        fd_num = int(path_str.rsplit('/', 1)[-1])
                        proc_fd_chmods.append((fd_num, mode))
                return real_chmod(path, mode, *args, **kwargs)

            old_umask = os.umask(0o777)
            try:
                with mock.patch('os.open', wrapped_open), mock.patch('os.chmod', wrapped_chmod):
                    report_opath = difftest_mod.replay_golden(self.golden, scratch_dir=nested_opath)
            finally:
                os.umask(old_umask)
            self.assertEqual(report_opath['summary']['compared_cases'], 0)
            self.assertEqual(rdonly_rejected, list(created_dirs))
            self.assertEqual([target for _, target in opath_opened], list(created_dirs))
            self.assertEqual(
                proc_fd_chmods,
                [(fd, 0o700) for fd, _ in opath_opened],
            )
            self.assertEqual(stat.S_IMODE(top_opath.stat().st_mode), 0o750)
            for created_dir in created_dirs:
                self.assertEqual(stat.S_IMODE(created_dir.stat().st_mode), 0o700)
            opath_db = nested_opath / 'scratch.sqlite3'
            self.assertTrue(opath_db.exists())
            self.assertEqual(stat.S_IMODE(opath_db.stat().st_mode), 0o600)

    def test_scratch_dir_preserves_intermediate_existing_directory_mode(self):
        self._write_header_only_golden()
        top_dir = self.root / 'scratch-intermediate-top'
        top_dir.mkdir()
        os.chmod(top_dir, 0o750)
        mid_dir = top_dir / 'existing-mid'
        mid_dir.mkdir()
        os.chmod(mid_dir, 0o755)
        nested_dir = mid_dir / 'missing' / 'scratch'

        old_umask = os.umask(0o277)
        try:
            report = difftest_mod.replay_golden(self.golden, scratch_dir=nested_dir)
        finally:
            os.umask(old_umask)
        self.assertEqual(report['summary']['compared_cases'], 0)
        self.assertEqual(stat.S_IMODE(top_dir.stat().st_mode), 0o750)
        self.assertEqual(stat.S_IMODE(mid_dir.stat().st_mode), 0o755)
        for created_dir in (mid_dir / 'missing', nested_dir):
            self.assertEqual(stat.S_IMODE(created_dir.stat().st_mode), 0o700)
        scratch_db = nested_dir / 'scratch.sqlite3'
        self.assertTrue(scratch_db.exists())
        self.assertEqual(stat.S_IMODE(scratch_db.stat().st_mode), 0o600)

    def test_scratch_dir_rejects_regular_file_in_intermediate_path(self):
        self._write_header_only_golden()
        blocker_file = self.root / 'blocker-file'
        blocker_file.write_bytes(b'not-a-directory')
        os.chmod(blocker_file, 0o644)
        nested_dir = blocker_file / 'missing' / 'scratch'

        with self.assertRaises(OSError):
            difftest_mod.replay_golden(self.golden, scratch_dir=nested_dir)

        header = json.loads(self.golden.read_text(encoding='utf-8').splitlines()[0])
        with self.assertRaises(OSError):
            difftest_mod.ScratchLedger(nested_dir / 'scratch.sqlite3', header)

        self.assertTrue(blocker_file.is_file())
        self.assertFalse(blocker_file.is_symlink())
        self.assertEqual(blocker_file.read_bytes(), b'not-a-directory')
        self.assertEqual(stat.S_IMODE(blocker_file.stat().st_mode), 0o644)
        self.assertFalse(os.path.lexists(blocker_file / 'missing'))
        self.assertFalse(os.path.lexists(nested_dir))
        self.assertFalse(os.path.lexists(nested_dir / 'scratch.sqlite3'))

    def test_scratch_dir_symlink_does_not_change_target_mode(self):
        self._write_header_only_golden()
        real_dir = self.root / 'scratch-real-dir'
        real_dir.mkdir()
        os.chmod(real_dir, 0o750)
        symlink_dir = self.root / 'scratch-dir-symlink'
        os.symlink(real_dir, symlink_dir)
        report = difftest_mod.replay_golden(self.golden, scratch_dir=symlink_dir)
        self.assertEqual(report['summary']['compared_cases'], 0)
        self.assertTrue(os.path.islink(symlink_dir))
        self.assertEqual(stat.S_IMODE(real_dir.stat().st_mode), 0o750)
        scratch_db = real_dir / 'scratch.sqlite3'
        self.assertTrue(scratch_db.exists())
        self.assertEqual(stat.S_IMODE(scratch_db.stat().st_mode), 0o600)

    def test_scratch_ledger_creates_0600_regardless_of_umask(self):
        scratch_dir = self.root / 'scratch-umask'
        scratch_dir.mkdir(mode=0o700)
        scratch_db = scratch_dir / 'scratch.sqlite3'
        header = {
            'type': 'header',
            'schema': 1,
            'checks': [],
            'initial_tasks': [],
        }
        old_umask = os.umask(0o277)
        try:
            difftest_mod.ScratchLedger(scratch_db, header)
        finally:
            os.umask(old_umask)
        self.assertTrue(scratch_db.exists())
        self.assertEqual(stat.S_IMODE(scratch_db.stat().st_mode), 0o600)

    def test_scratch_ledger_cleans_up_after_schema_creation_failure(self):
        scratch_dir = self.root / 'scratch-fail'
        scratch_dir.mkdir()
        scratch_db = scratch_dir / 'scratch.sqlite3'
        bad_header = {
            'type': 'header',
            'schema': 1,
            'checks': [{'name': 'c1', 'interval': 'not-a-number'}],
            'initial_tasks': [],
        }
        with self.assertRaises(ValueError):
            difftest_mod.ScratchLedger(scratch_db, bad_header)
        self.assertFalse(os.path.lexists(scratch_db))
        self.assertFalse(os.path.lexists(f'{scratch_db}-wal'))
        self.assertFalse(os.path.lexists(f'{scratch_db}-shm'))

    def test_scratch_ledger_cleanup_removes_wal_shm_and_skips_replaced_file(self):
        header = {
            'type': 'header',
            'schema': 1,
            'checks': [{'name': 'c1', 'interval': 60}],
            'initial_tasks': [],
        }

        # 同一ファイル (st_dev, st_ino 一致) のときは本体と -wal / -shm を削除する。
        same_dir = self.root / 'scratch-same-inode'
        same_dir.mkdir()
        same_db = same_dir / 'scratch.sqlite3'

        def fail_with_wal_shm(_self):
            Path(f'{same_db}-wal').write_bytes(b'wal')
            Path(f'{same_db}-shm').write_bytes(b'shm')
            raise RuntimeError('init failed after open')

        with mock.patch.object(difftest_mod.ScratchLedger, '_insert_checks', fail_with_wal_shm):
            with self.assertRaises(RuntimeError):
                difftest_mod.ScratchLedger(same_db, header)
        self.assertFalse(os.path.lexists(same_db))
        self.assertFalse(os.path.lexists(f'{same_db}-wal'))
        self.assertFalse(os.path.lexists(f'{same_db}-shm'))

        # 他者がファイルを差し替えた (st_ino 等が変わった) 場合は本体も -wal / -shm も削除しない。
        replaced_dir = self.root / 'scratch-replaced'
        replaced_dir.mkdir()
        replaced_db = replaced_dir / 'scratch.sqlite3'
        replacement_tmp = replaced_dir / 'replacement.tmp'

        def replace_and_fail(_self):
            replacement_tmp.write_bytes(b'other-owner')
            os.replace(replacement_tmp, replaced_db)
            Path(f'{replaced_db}-wal').write_bytes(b'other-wal')
            Path(f'{replaced_db}-shm').write_bytes(b'other-shm')
            raise RuntimeError('init failed after replacement')

        with mock.patch.object(difftest_mod.ScratchLedger, '_insert_checks', replace_and_fail):
            with self.assertRaises(RuntimeError):
                difftest_mod.ScratchLedger(replaced_db, header)
        self.assertTrue(replaced_db.exists())
        self.assertEqual(replaced_db.read_bytes(), b'other-owner')
        self.assertTrue(Path(f'{replaced_db}-wal').exists())
        self.assertTrue(Path(f'{replaced_db}-shm').exists())

    def test_scratch_ledger_open_fault_requires_empty_dedup_key_and_open_lane(self):
        t0 = '2023-11-14T22:10:00.000000+00:00'
        t1 = '2023-11-14T22:11:00.000000+00:00'
        t2 = '2023-11-14T22:12:00.000000+00:00'
        scratch_db = self.root / 'scratch-fault-dedup.sqlite3'
        header = {
            'type': 'header',
            'schema': 1,
            'checks': [
                {'name': 'c_nonempty', 'skill': 's1', 'fault_threshold': 5, 'interval': 60, 'enabled': 1},
                {'name': 'c_empty', 'skill': 's1', 'fault_threshold': 5, 'interval': 60, 'enabled': 1},
                {'name': 'c_done_empty', 'skill': 's1', 'fault_threshold': 5, 'interval': 60, 'enabled': 1},
                {'name': 'c_done_nonempty', 'skill': 's1', 'fault_threshold': 5, 'interval': 60, 'enabled': 1},
            ],
            'initial_tasks': [],
        }
        scratch = difftest_mod.ScratchLedger(scratch_db, header)

        def fault_count_of(name):
            with scratch.connect() as conn:
                return conn.execute('SELECT fault_count FROM checks WHERE name=?', (name,)).fetchone()['fault_count']

        # (1) 空でない dedup_key の open fault があっても fault_count はリセットされず進む。
        scratch.insert_effects(
            check_name='c_nonempty',
            tasks_created=[{
                'task_id': 'f_nonempty_open', 'kind': 'fault', 'dedup_key': 'custom-key',
                'title': 'fault', 'request': 'r', 'lane': 'todo',
                'task_kind': 'monitor', 'done_when': 'dw', 'skill': 'check-fault', 'needs_wake': 1,
            }],
            created_at=t0,
        )
        self.assertFalse(scratch.has_open_fault('c_nonempty'))
        scratch.update_check_after_run(
            'c_nonempty', outcome='failed_exit', fault_task_created=False,
            started_at=t1, actual_started_at=t1, finished_at=t1,
        )
        self.assertEqual(fault_count_of('c_nonempty'), 1)
        scratch.update_check_after_run(
            'c_nonempty', outcome='failed_exit', fault_task_created=False,
            started_at=t2, actual_started_at=t2, finished_at=t2,
        )
        self.assertEqual(fault_count_of('c_nonempty'), 2)

        # (2) 空 dedup_key の open fault がある場合は従来どおり fault_count が 0 にリセットされる。
        scratch.update_check_after_run(
            'c_empty', outcome='failed_exit', fault_task_created=False,
            started_at=t0, actual_started_at=t0, finished_at=t0,
        )
        self.assertEqual(fault_count_of('c_empty'), 1)
        scratch.insert_effects(
            check_name='c_empty',
            tasks_created=[{
                'task_id': 'f_empty_open', 'kind': 'fault', 'dedup_key': '',
                'title': 'fault', 'request': 'r', 'lane': 'todo',
                'task_kind': 'monitor', 'done_when': 'dw', 'skill': 'check-fault', 'needs_wake': 1,
            }],
            created_at=t0,
        )
        self.assertTrue(scratch.has_open_fault('c_empty'))
        scratch.update_check_after_run(
            'c_empty', outcome='failed_exit', fault_task_created=False,
            started_at=t1, actual_started_at=t1, finished_at=t1,
        )
        self.assertEqual(fault_count_of('c_empty'), 0)

        # 境界値: lane='done' の fault は dedup_key の空/非空にかかわらず数えない。
        scratch.insert_effects(
            check_name='c_done_empty',
            tasks_created=[{
                'task_id': 'f_done_empty', 'kind': 'fault', 'dedup_key': '',
                'title': 'fault', 'request': 'r', 'lane': 'done',
                'task_kind': 'monitor', 'done_when': 'dw', 'skill': 'check-fault', 'needs_wake': 1,
            }],
            created_at=t0,
        )
        scratch.insert_effects(
            check_name='c_done_nonempty',
            tasks_created=[{
                'task_id': 'f_done_nonempty', 'kind': 'fault', 'dedup_key': 'custom-key',
                'title': 'fault', 'request': 'r', 'lane': 'done',
                'task_kind': 'monitor', 'done_when': 'dw', 'skill': 'check-fault', 'needs_wake': 1,
            }],
            created_at=t0,
        )
        self.assertFalse(scratch.has_open_fault('c_done_empty'))
        self.assertFalse(scratch.has_open_fault('c_done_nonempty'))
        scratch.update_check_after_run(
            'c_done_empty', outcome='failed_exit', fault_task_created=False,
            started_at=t1, actual_started_at=t1, finished_at=t1,
        )
        scratch.update_check_after_run(
            'c_done_nonempty', outcome='failed_exit', fault_task_created=False,
            started_at=t1, actual_started_at=t1, finished_at=t1,
        )
        self.assertEqual(fault_count_of('c_done_empty'), 1)
        self.assertEqual(fault_count_of('c_done_nonempty'), 1)

    def test_sqlite_ro_closes_connection_on_init_failure(self):
        def fail_on_pragma(sql, *_args):
            if sql == 'PRAGMA query_only=ON':
                raise sqlite3.OperationalError('pragma failed')

        fake_conn = mock.Mock()
        fake_conn.execute.side_effect = fail_on_pragma
        with mock.patch.object(difftest_mod.sqlite3, 'connect', return_value=fake_conn):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'pragma failed'):
                difftest_mod._sqlite_ro(self.db)
        fake_conn.close.assert_called_once_with()

        # close() 自体が例外を出しても元の例外を隠さない。
        fake_conn_close_err = mock.Mock()
        fake_conn_close_err.execute.side_effect = fail_on_pragma
        fake_conn_close_err.close.side_effect = RuntimeError('close failed')
        with mock.patch.object(difftest_mod.sqlite3, 'connect', return_value=fake_conn_close_err):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'pragma failed'):
                difftest_mod._sqlite_ro(self.db)
        fake_conn_close_err.close.assert_called_once_with()

    def test_golden_task_info_preserves_claimed_at_and_baseline(self):
        records = [
            {
                'type': 'header',
                'initial_tasks': [
                    {
                        'task_id': 'init-doing',
                        'kind': 'event',
                        'dedup_key': 'k1',
                        'created_at': '2026-01-01T00:00:00Z',
                        'claimed_at': '2026-01-01T00:05:00Z',
                        'lane': 'doing',
                        'updated_at': '2026-01-01T00:06:00Z',
                    },
                    {
                        'task_id': 'init-empty',
                        'kind': 'event',
                        'dedup_key': 'k2',
                        'created_at': '2026-01-01T00:00:00Z',
                        'claimed_at': '',
                        'lane': 'doing',
                        'updated_at': '2026-01-01T00:06:00Z',
                    },
                    {
                        'task_id': 'init-missing',
                        'kind': 'event',
                        'dedup_key': 'k3',
                        'created_at': '2026-01-01T00:00:00Z',
                        'lane': 'doing',
                        'updated_at': '2026-01-01T00:06:00Z',
                    },
                ],
            },
            {
                'type': 'run',
                'tasks_created': [
                    {
                        'task_id': 'run-final-wins',
                        'kind': 'event',
                        'dedup_key': 'k4',
                        'created_at': '2026-01-01T01:00:00Z',
                        'claimed_at': '2026-01-01T01:02:00Z',
                    },
                    {
                        'task_id': 'run-item-fallback',
                        'kind': 'event',
                        'dedup_key': 'k5',
                        'created_at': '2026-01-01T01:00:00Z',
                        'claimed_at': '2026-01-01T01:03:00Z',
                    },
                    {
                        'task_id': 'run-final-empty-fallback',
                        'kind': 'event',
                        'dedup_key': 'k6',
                        'created_at': '2026-01-01T01:00:00Z',
                        'claimed_at': '2026-01-01T01:04:00Z',
                    },
                    {
                        'task_id': 'run-final-none-fallback',
                        'kind': 'event',
                        'dedup_key': 'k7',
                        'created_at': '2026-01-01T01:00:00Z',
                        'claimed_at': '2026-01-01T01:05:00Z',
                    },
                ],
                'tasks_final': [
                    {
                        'task_id': 'run-final-wins',
                        'lane': 'doing',
                        'claimed_at': '2026-01-01T01:10:00Z',
                        'updated_at': '2026-01-01T01:11:00Z',
                    },
                    {
                        'task_id': 'run-item-fallback',
                        'lane': 'doing',
                        'updated_at': '2026-01-01T01:11:00Z',
                    },
                    {
                        'task_id': 'run-final-empty-fallback',
                        'lane': 'doing',
                        'claimed_at': '',
                        'updated_at': '2026-01-01T01:11:00Z',
                    },
                    {
                        'task_id': 'run-final-none-fallback',
                        'lane': 'doing',
                        'claimed_at': None,
                        'updated_at': '2026-01-01T01:11:00Z',
                    },
                ],
            },
            {
                'type': 'stagnation',
                'created': True,
                'task': {
                    'task_id': 'stag-doing',
                    'kind': 'stagnation',
                    'dedup_key': '',
                    'created_at': '2026-01-01T02:00:00Z',
                    'claimed_at': '2026-01-01T02:05:00Z',
                },
                'task_final': {
                    'lane': 'doing',
                    'updated_at': '2026-01-01T02:06:00Z',
                },
            },
        ]

        info = difftest_mod._golden_task_info(records)
        self.assertEqual(info['init-doing']['claimed_at'], '2026-01-01T00:05:00Z')
        self.assertEqual(info['init-empty']['claimed_at'], '')
        self.assertIsNone(info['init-missing']['claimed_at'])
        self.assertEqual(info['run-final-wins']['claimed_at'], '2026-01-01T01:10:00Z')
        self.assertEqual(info['run-item-fallback']['claimed_at'], '2026-01-01T01:03:00Z')
        self.assertEqual(info['run-final-empty-fallback']['claimed_at'], '2026-01-01T01:04:00Z')
        self.assertEqual(info['run-final-none-fallback']['claimed_at'], '2026-01-01T01:05:00Z')
        self.assertEqual(info['stag-doing']['claimed_at'], '2026-01-01T02:05:00Z')

        self.assertEqual(
            difftest_mod._golden_candidate_baseline_at(info['init-doing'], None),
            '2026-01-01T00:05:00Z',
        )
        self.assertEqual(
            difftest_mod._golden_candidate_baseline_at(info['run-final-wins'], None),
            '2026-01-01T01:10:00Z',
        )
        self.assertEqual(
            difftest_mod._golden_candidate_baseline_at(info['run-item-fallback'], None),
            '2026-01-01T01:03:00Z',
        )
        self.assertEqual(
            difftest_mod._golden_candidate_baseline_at(info['stag-doing'], None),
            '2026-01-01T02:05:00Z',
        )
        # 境界値: claimed_at が空文字・欠落の doing task は created_at にフォールバックする。
        self.assertEqual(
            difftest_mod._golden_candidate_baseline_at(info['init-empty'], None),
            '2026-01-01T00:00:00Z',
        )
        self.assertEqual(
            difftest_mod._golden_candidate_baseline_at(info['init-missing'], None),
            '2026-01-01T00:00:00Z',
        )

    def test_main_disables_int_max_str_digits_when_supported(self):
        fake_parser = mock.Mock()
        fake_args = mock.Mock()
        fake_args.func.return_value = 0
        fake_parser.parse_args.return_value = fake_args

        with mock.patch.object(difftest_mod, 'build_parser', return_value=fake_parser):
            with mock.patch.object(difftest_mod.sys, 'set_int_max_str_digits') as mock_set:
                self.assertEqual(difftest_mod.main([]), 0)
                mock_set.assert_called_once_with(0)

            with mock.patch.object(
                difftest_mod.sys, 'set_int_max_str_digits', side_effect=AttributeError
            ):
                self.assertEqual(difftest_mod.main([]), 0)


if __name__ == '__main__':
    unittest.main()
