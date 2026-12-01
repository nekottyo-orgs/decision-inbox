import contextlib
import json
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import Store, ensure_check_schema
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

    def difftest(self, *args, timeout=60):
        env = isolated_env(self.root)
        env.pop('CUE_CHECK_NOW', None)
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

    def replay(self, golden=None, *extra):
        golden = golden or self.golden
        result = self.difftest('replay', '--golden', str(golden), '--out', str(self.report), *extra)
        with open(self.report, 'r', encoding='utf-8') as handle:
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

    def test_external_adapter_contract_round_trip(self):
        self._make_single_run_ledger('', 'ok_silent')
        adapter = self.root / 'external_adapter.py'
        adapter.write_text(
            'import json, sys\n'
            'case = json.load(sys.stdin)\n'
            'assert case["run"]["check_name"] == "c1"\n'
            'assert case["checks"][0]["name"] == "c1"\n'
            'assert isinstance(case["open_tasks"], list)\n'
            'run = case["run"]\n'
            'print(json.dumps({\n'
            '  "outcome": run["outcome"],\n'
            '  "events": [],\n'
            '  "events_deferred": run["events_deferred"],\n'
            '  "tasks_created": [],\n'
            '  "fault_task_created": run["fault_task_created"],\n'
            '}))\n',
            encoding='utf-8',
        )
        result = self.difftest(
            'replay', '--golden', str(self.golden),
            '--adapter-cmd', f'{sys.executable} {adapter}',
            '--out', str(self.report),
        )
        report = json.loads(self.report.read_text(encoding='utf-8'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['mismatches'], [])


if __name__ == '__main__':
    unittest.main()
