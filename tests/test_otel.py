import contextlib
from datetime import datetime, timedelta, timezone
import fcntl
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import selectors
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import (
    LANES,
    OTEL_EXPORT_DEADLINE_SEC,
    OTEL_HTTP_TIMEOUT_SEC,
    OTEL_RESPONSE_MAX_BYTES,
    Store,
    _OTelMetricsBatch,
    _check_readonly_db,
    _collect_cue_task_gauges,
    _format_otel_export_error,
    _otel_config_from_env,
    _otel_warn,
    _otel_warn_drain,
    check_lock_path,
    ensure_check_schema,
    run_check_command,
    run_check_tick,
    seed_demo,
)
from test_app import StoreTestCase, TASK_DEFAULTS, isolated_env

OTEL_ENV_KEYS = (
    'OTEL_EXPORTER_OTLP_ENDPOINT',
    'OTEL_SERVICE_NAME',
    'OTEL_EXPORTER_OTLP_PROTOCOL',
)


@contextlib.contextmanager
def _capture_stderr(buffer):
    """stderr を捕捉し、非同期の OTel warning が書き終わるまで待ってから抜ける。"""
    with contextlib.redirect_stderr(buffer):
        yield
    _otel_warn_drain()


def _git(repo, *args):
    subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True, text=True, check=True, timeout=10,
    )


def _write_exec(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class _RecordingOTLPServer:
    def __init__(self, *, status=200, reason=None, headers=None, response_body=b'{}', delay_sec=0.0):
        self.requests = []
        self.lock = threading.Lock()
        self.status = status
        self.reason = reason
        self.headers = dict(headers or {})
        self.response_body = response_body
        self.delay_sec = delay_sec
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def _handle(self, method):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length > 0 else b''
                if parent.delay_sec > 0:
                    time.sleep(parent.delay_sec)
                with parent.lock:
                    parent.requests.append({
                        'method': method,
                        'path': self.path,
                        'content_type': self.headers.get('Content-Type'),
                        'body': json.loads(raw.decode('utf-8')) if raw and method == 'POST' else None,
                    })
                self.send_response(parent.status, parent.reason)
                for hk, hv in parent.headers.items():
                    self.send_header(hk, hv)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(parent.response_body)))
                self.end_headers()
                if parent.response_body:
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(parent.response_body)

            def do_POST(self):
                self._handle('POST')

            def do_GET(self):
                self._handle('GET')

            def log_message(self, format, *args):
                pass

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self):
        return f'http://127.0.0.1:{self._server.server_port}'

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class _FakeClock:
    def __init__(self, wall=1_700_000_000.0, mono=100.0):
        self.wall = float(wall)
        self.mono = float(mono)

    def now(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += float(seconds)
        self.mono += float(seconds)


def _attrs_dict(attr_list):
    out = {}
    for item in attr_list:
        val = item['value']
        if 'stringValue' in val:
            out[item['key']] = val['stringValue']
        elif 'intValue' in val:
            out[item['key']] = int(val['intValue'])
        elif 'doubleValue' in val:
            out[item['key']] = val['doubleValue']
        elif 'boolValue' in val:
            out[item['key']] = val['boolValue']
    return out


def _metrics_by_name(payload):
    rm = payload['resourceMetrics'][0]
    return {m['name']: m for m in rm['scopeMetrics'][0]['metrics']}


class OTelMetricsTests(StoreTestCase):
    def _db_invariant_options(self):
        # 以下の 2 テストは観測・復旧ロジックの境界検査のため、意図的に不変条件を満たさない行を直接 INSERT する。
        # - test_task_gauges_exact_parity_with_collector_fixture: 孤児 check_tasks 行 (gamma-task) の wake 回収検査
        # - test_task_gauges_zero_fill_cue_tasks_and_claimed_by: lane='done' に claimed_by が残る旧行の 0 集計検査
        if self._testMethodName == 'test_task_gauges_exact_parity_with_collector_fixture':
            return {'ignore_orphan_check_tasks': True}
        if self._testMethodName == 'test_task_gauges_zero_fill_cue_tasks_and_claimed_by':
            return {'ignore_non_doing_claims': True}
        return {}
    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in OTEL_ENV_KEYS:
            os.environ.pop(key, None)

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'cue.sqlite3'
        self.repo = self.root / 'checks-repo'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test User')
        self.config = self.repo / 'checks.toml'

    def _commit_config(self, toml_text, scripts=None):
        if scripts:
            for rel_path, body in scripts.items():
                _write_exec(self.repo / rel_path, body)
        self.config.write_text(toml_text, encoding='utf-8')
        _git(self.repo, 'add', '.')
        _git(self.repo, 'commit', '-m', 'update checks')

    def _cli_env(self, extra=None):
        env = isolated_env(self.root)
        for key in OTEL_ENV_KEYS:
            env.pop(key, None)
        if extra:
            env.update(extra)
        return env

    def test_timeout_constant_is_bounded_within_two_seconds(self):
        self.assertGreater(OTEL_HTTP_TIMEOUT_SEC, 0.0)
        self.assertLessEqual(OTEL_HTTP_TIMEOUT_SEC, 2.0)
        self.assertGreater(OTEL_EXPORT_DEADLINE_SEC, 0.0)
        self.assertLessEqual(OTEL_EXPORT_DEADLINE_SEC, 2.0)

    def test_payload_shape_and_single_post_for_tick_metrics(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)

        self._commit_config(
            '[[checks]]\nname = "c_fired"\ninterval = 60\ncommand = "scripts/fired.sh"\ntimeout = 1\nskill = "s1"\n'
            '[[checks]]\nname = "c_silent"\ninterval = 60\ncommand = "scripts/silent.sh"\ntimeout = 1\nskill = "s1"\n'
            '[[checks]]\nname = "c_fail"\ninterval = 60\ncommand = "scripts/fail.sh"\ntimeout = 1\nskill = "s1"\n'
            '[[checks]]\nname = "c_deferred"\ninterval = 60\ncommand = "scripts/silent.sh"\ntimeout = 50\nskill = "s1"\n',
            {
                'scripts/fired.sh': '#!/bin/sh\nprintf \'{"key":"k1","title":"Event 1","body":"detail"}\\n\'\n',
                'scripts/silent.sh': '#!/bin/sh\nexit 0\n',
                'scripts/fail.sh': '#!/bin/sh\nexit 2\n',
            },
        )

        clock = _FakeClock()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
            body, rc = run_check_tick(
                self.db, self.config,
                now_fn=clock.now,
                mono_fn=clock.monotonic,
                tick_budget=10.0,
                deliver_fn=lambda c, t: True,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(body['status'], 'ok')
        self.assertEqual(body['checks_deferred'], 1)
        self.assertEqual(len(server.requests), 1)

        req = server.requests[0]
        self.assertEqual(req['path'], '/v1/metrics')
        self.assertEqual(req['content_type'], 'application/json')

        payload = req['body']
        self.assertIn('resourceMetrics', payload)
        self.assertEqual(len(payload['resourceMetrics']), 1)
        rm = payload['resourceMetrics'][0]
        self.assertEqual(_attrs_dict(rm['resource']['attributes']), {'service.name': 'cue'})
        self.assertEqual(len(rm['scopeMetrics']), 1)

        metrics = _metrics_by_name(payload)
        self.assertEqual(
            set(metrics),
            {
                'cue.check.runs', 'cue.check.duration', 'cue.tick.runs', 'cue.tick.duration', 'cue.tasks.created',
                'cue_tasks', 'cue_tasks_claimed', 'cue_tasks_unprocessed', 'cue_tasks_todo',
                'cue_task_oldest_claim_age_seconds', 'cue_task_oldest_unprocessed_age_seconds',
                'cue_task_oldest_todo_age_seconds', 'cue_check_tasks_unnotified',
                'cue_check_last_run_age_seconds',
            },
        )

        # cue.check.runs: deferred check must NOT appear
        check_runs = metrics['cue.check.runs']
        self.assertEqual(check_runs['sum']['aggregationTemporality'], 1)
        self.assertTrue(check_runs['sum']['isMonotonic'])
        run_points = {_attrs_dict(dp['attributes'])['check']: (_attrs_dict(dp['attributes'])['outcome'], int(dp['asInt']))
                      for dp in check_runs['sum']['dataPoints']}
        self.assertEqual(
            run_points,
            {'c_fired': ('fired', 1), 'c_silent': ('ok_silent', 1), 'c_fail': ('failed_exit', 1)},
        )
        self.assertNotIn('c_deferred', run_points)

        # cue.check.duration
        check_dur = metrics['cue.check.duration']
        self.assertEqual(check_dur['unit'], 's')
        self.assertEqual(check_dur['histogram']['aggregationTemporality'], 1)
        dur_checks = {_attrs_dict(dp['attributes'])['check']: dp for dp in check_dur['histogram']['dataPoints']}
        self.assertEqual(set(dur_checks), {'c_fired', 'c_silent', 'c_fail'})
        expected_bounds = [0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0]
        for dp in dur_checks.values():
            self.assertEqual(dp['explicitBounds'], expected_bounds)
            self.assertEqual(len(dp['bucketCounts']), len(expected_bounds) + 1)
            self.assertEqual(sum(int(c) for c in dp['bucketCounts']), int(dp['count']))
            self.assertEqual(int(dp['count']), 1)

        # cue.tick.runs & cue.tick.duration
        tick_runs = metrics['cue.tick.runs']
        self.assertTrue(tick_runs['sum']['isMonotonic'])
        self.assertEqual(len(tick_runs['sum']['dataPoints']), 1)
        self.assertEqual(_attrs_dict(tick_runs['sum']['dataPoints'][0]['attributes']), {'status': 'ok'})
        self.assertEqual(int(tick_runs['sum']['dataPoints'][0]['asInt']), 1)

        tick_dur = metrics['cue.tick.duration']
        self.assertEqual(tick_dur['unit'], 's')
        self.assertEqual(len(tick_dur['histogram']['dataPoints']), 1)
        self.assertEqual(_attrs_dict(tick_dur['histogram']['dataPoints'][0]['attributes']), {'status': 'ok'})
        self.assertEqual(int(tick_dur['histogram']['dataPoints'][0]['count']), 1)

        # cue.tasks.created from commit_check_run
        tasks_created = metrics['cue.tasks.created']
        self.assertTrue(tasks_created['sum']['isMonotonic'])
        self.assertEqual(len(tasks_created['sum']['dataPoints']), 1)
        self.assertEqual(_attrs_dict(tasks_created['sum']['dataPoints'][0]['attributes']), {'kind': 'monitor', 'source': 'check'})
        self.assertEqual(int(tasks_created['sum']['dataPoints'][0]['asInt']), 1)

    def test_custom_service_name_and_task_add_cli_and_idempotent_resend(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)

        env = self._cli_env({
            'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint,
            'OTEL_SERVICE_NAME': 'cue-custom',
        })
        cmd = [
            sys.executable, str(ROOT / 'app.py'), '--db', str(self.db),
            'task', 'add', '--id', 't-otel-1', '--title', '調査依頼',
            '--kind', 'research', '--done-when', '結果が書かれる',
        ]
        first = subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stderr, '')
        self.assertEqual(len(server.requests), 1)

        rm = server.requests[0]['body']['resourceMetrics'][0]
        self.assertEqual(_attrs_dict(rm['resource']['attributes']), {'service.name': 'cue-custom'})
        metrics = _metrics_by_name(server.requests[0]['body'])
        self.assertEqual(set(metrics), {'cue.tasks.created'})
        dp = metrics['cue.tasks.created']['sum']['dataPoints'][0]
        self.assertEqual(_attrs_dict(dp['attributes']), {'kind': 'research', 'source': 'add_task'})
        self.assertEqual(int(dp['asInt']), 1)

        # Idempotent resend must NOT emit cue.tasks.created again
        second = subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=env)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout), json.loads(first.stdout))
        self.assertEqual(len(server.requests), 1)

    def test_all_tick_exit_statuses_emit_tick_metrics(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        self._commit_config(
            '[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 1\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        clock = _FakeClock()

        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
            # 1) config_error
            with _capture_stderr(io.StringIO()):
                body_cfg, rc_cfg = run_check_tick(
                    self.db, self.root / 'missing.toml',
                    now_fn=clock.now, mono_fn=clock.monotonic,
                )
            self.assertEqual((rc_cfg, body_cfg['status']), (1, 'config_error'))

            # 2) aborted (budget 0 at step 6)
            body_ab, rc_ab = run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                tick_budget=0.0, finalize_reserve=0.0,
            )
            self.assertEqual((rc_ab, body_ab['status']), (0, 'aborted'))

            # 3) failed (DB error during mirror sync)
            with mock.patch('app.sync_checks_mirror', side_effect=sqlite3.OperationalError('boom')):
                err_buf = io.StringIO()
                with _capture_stderr(err_buf):
                    body_fail, rc_fail = run_check_tick(
                        self.db, self.config,
                        now_fn=clock.now, mono_fn=clock.monotonic,
                        deliver_fn=lambda c, t: True,
                    )
            self.assertEqual((rc_fail, body_fail['status']), (1, 'failed'))

            # 4) skipped (lock held)
            lock_file = check_lock_path(self.db)
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            held_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                body_skip, rc_skip = run_check_tick(
                    self.db, self.config,
                    now_fn=clock.now, mono_fn=clock.monotonic,
                )
            finally:
                os.close(held_fd)
            self.assertEqual((rc_skip, body_skip['status']), (0, 'skipped'))

        statuses = []
        for req in server.requests:
            metrics = _metrics_by_name(req['body'])
            self.assertIn('cue.tick.runs', metrics)
            self.assertIn('cue.tick.duration', metrics)
            run_dps = metrics['cue.tick.runs']['sum']['dataPoints']
            self.assertEqual(len(run_dps), 1)
            self.assertEqual(int(run_dps[0]['asInt']), 1)
            dur_dps = metrics['cue.tick.duration']['histogram']['dataPoints']
            self.assertEqual(len(dur_dps), 1)
            self.assertEqual(int(dur_dps[0]['count']), 1)
            statuses.append(_attrs_dict(run_dps[0]['attributes'])['status'])
        self.assertEqual(statuses, ['config_error', 'aborted', 'failed', 'skipped'])

    def test_histogram_bucket_assignment_with_nonzero_durations(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        self._commit_config(
            '[[checks]]\nname = "c_03"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n'
            '[[checks]]\nname = "c_7"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        clock = _FakeClock()

        def timed_run_check(chk, *args, **kwargs):
            clock.advance(0.3 if chk['name'] == 'c_03' else 7.0)
            return (0, b'', b'', False, False)

        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}), \
                mock.patch('app.run_check_command', side_effect=timed_run_check):
            body, rc = run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                tick_budget=60.0,
                deliver_fn=lambda c, t: True,
            )

        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(len(server.requests), 1)
        metrics = _metrics_by_name(server.requests[0]['body'])
        expected_bounds = [0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0]

        dur_dps = {_attrs_dict(dp['attributes'])['check']: dp
                   for dp in metrics['cue.check.duration']['histogram']['dataPoints']}
        self.assertEqual(dur_dps['c_03']['explicitBounds'], expected_bounds)
        self.assertAlmostEqual(dur_dps['c_03']['sum'], 0.3, places=6)
        self.assertAlmostEqual(dur_dps['c_03']['min'], 0.3, places=6)
        self.assertAlmostEqual(dur_dps['c_03']['max'], 0.3, places=6)
        self.assertEqual(dur_dps['c_03']['bucketCounts'], ['0', '1', '0', '0', '0', '0', '0', '0', '0', '0', '0'])

        self.assertEqual(dur_dps['c_7']['explicitBounds'], expected_bounds)
        self.assertAlmostEqual(dur_dps['c_7']['sum'], 7.0, places=6)
        self.assertEqual(dur_dps['c_7']['bucketCounts'], ['0', '0', '0', '0', '0', '1', '0', '0', '0', '0', '0'])

        tick_dp = metrics['cue.tick.duration']['histogram']['dataPoints'][0]
        self.assertEqual(tick_dp['explicitBounds'], expected_bounds)
        self.assertAlmostEqual(tick_dp['sum'], 7.3, places=6)
        self.assertEqual(tick_dp['bucketCounts'], ['0', '0', '0', '0', '0', '1', '0', '0', '0', '0', '0'])

        # Boundary inclusivity (<= bound) and overflow (> 300.0) across multiple samples
        batch = _OTelMetricsBatch({'url': server.endpoint + '/v1/metrics', 'service_name': 'cue'})
        for sample in (0.1, 0.5, 300.0, 301.0):
            batch.record_histogram('cue.check.duration', sample, {'check': 'c_bounds'}, unit='s')
        b_metrics = _metrics_by_name(batch.build_payload())
        b_dp = b_metrics['cue.check.duration']['histogram']['dataPoints'][0]
        self.assertEqual(b_dp['explicitBounds'], expected_bounds)
        self.assertEqual(b_dp['bucketCounts'], ['1', '1', '0', '0', '0', '0', '0', '0', '0', '1', '1'])

    def test_stagnation_tick_emits_tasks_created_with_source_stagnation(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        Store(self.db)
        ensure_check_schema(self.db)
        self._commit_config(
            'checks = []\n[task_stagnation]\nenabled = true\nthreshold_seconds = 7200\n',
        )

        old_iso = '2023-11-14T20:00:00.000000+00:00'
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id,
                                    created_at, updated_at, machine, kind, done_when)
                   VALUES('old-ev', 'old event', '', '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor', 'done')''',
                (old_iso, old_iso),
            )
            conn.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake,
                                           notified_at, last_wake_attempt_at, created_at)
                   VALUES('old-ev', 'c1', 'event', '', 's1', 0, ?, ?, ?)''',
                (old_iso, old_iso, old_iso),
            )

        clock = _FakeClock(wall=1_700_000_000.0, mono=100.0)
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
            body, rc = run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                deliver_fn=lambda c, t: True,
            )

        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(len(server.requests), 1)
        metrics = _metrics_by_name(server.requests[0]['body'])
        self.assertIn('cue.tasks.created', metrics)
        dps = metrics['cue.tasks.created']['sum']['dataPoints']
        stag_dps = [dp for dp in dps if _attrs_dict(dp['attributes']) == {'kind': 'monitor', 'source': 'stagnation'}]
        self.assertEqual(len(stag_dps), 1)
        self.assertEqual(int(stag_dps[0]['asInt']), 1)

    def test_post_launch_aborted_check_emits_check_runs_aborted(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        self._commit_config(
            '[[checks]]\nname = "c_slow"\ninterval = 60\ncommand = "scripts/slow.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/slow.sh': '#!/bin/sh\nsleep 5\n'},
        )

        # tick_budget=4.5, finalize_reserve=0.2, commit_reserve=0.5, kill_grace=0.1
        # -> end_work_deadline=4.3, commit_start_deadline=3.8, cleanup_reserve=1.6, exec_deadline=2.2
        real_origin = [None]

        def mono_fn():
            if real_origin[0] is None:
                return 0.0
            return 1.9 + (time.monotonic() - real_origin[0])

        def wrapped_run_check(chk, *args, **kwargs):
            real_origin[0] = time.monotonic()
            return run_check_command(chk, *args, **kwargs)

        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}), \
                mock.patch('app.run_check_command', side_effect=wrapped_run_check):
            body, rc = run_check_tick(
                self.db, self.config,
                now_fn=lambda: 1_700_000_000.0,
                mono_fn=mono_fn,
                tick_budget=4.5,
                finalize_reserve=0.2,
                commit_reserve=0.5,
                kill_grace=0.1,
                deliver_fn=lambda c, t: True,
            )

        self.assertEqual((rc, body['status']), (0, 'aborted'))
        self.assertEqual(len(server.requests), 1)
        metrics = _metrics_by_name(server.requests[0]['body'])
        run_dps = metrics['cue.check.runs']['sum']['dataPoints']
        self.assertEqual(len(run_dps), 1)
        self.assertEqual(_attrs_dict(run_dps[0]['attributes']), {'check': 'c_slow', 'outcome': 'aborted'})
        self.assertEqual(int(run_dps[0]['asInt']), 1)
        dur_dps = metrics['cue.check.duration']['histogram']['dataPoints']
        self.assertEqual(len(dur_dps), 1)
        self.assertEqual(_attrs_dict(dur_dps[0]['attributes']), {'check': 'c_slow'})
        self.assertEqual(int(dur_dps[0]['count']), 1)

    def test_commit_failure_records_check_duration_and_failed_tick(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        self._commit_config(
            '[[checks]]\nname = "c_ok"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        clock = _FakeClock()

        def advance_check(*args, **kwargs):
            clock.advance(0.4)
            return (0, b'', b'', False, False)

        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}), \
                mock.patch('app.run_check_command', side_effect=advance_check), \
                mock.patch('app._commit_check_run_with_retry', side_effect=sqlite3.OperationalError('database is locked')), \
                _capture_stderr(err_buf):
            body, rc = run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                deliver_fn=lambda c, t: True,
            )

        self.assertEqual((rc, body['status']), (1, 'failed'))
        self.assertEqual(len(server.requests), 1)
        metrics = _metrics_by_name(server.requests[0]['body'])
        self.assertNotIn('cue.check.runs', metrics)
        self.assertIn('cue.check.duration', metrics)
        dur_dp = metrics['cue.check.duration']['histogram']['dataPoints'][0]
        self.assertEqual(_attrs_dict(dur_dp['attributes']), {'check': 'c_ok'})
        self.assertEqual(int(dur_dp['count']), 1)
        self.assertAlmostEqual(dur_dp['sum'], 0.4, places=6)
        tick_dp = metrics['cue.tick.runs']['sum']['dataPoints'][0]
        self.assertEqual(_attrs_dict(tick_dp['attributes']), {'status': 'failed'})
        self.assertEqual(int(tick_dp['asInt']), 1)

    def test_disabled_invariance_makes_zero_http_requests_and_matches_output(self):
        self._commit_config(
            '[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 1\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nprintf \'{"key":"k1","title":"Ev","body":"b"}\\n\'\n'},
        )

        with mock.patch('urllib.request.urlopen') as mock_urlopen, \
                mock.patch('urllib.request.OpenerDirector.open') as mock_opener_open:
            err_buf = io.StringIO()
            with _capture_stderr(err_buf):
                body, rc = run_check_tick(
                    self.db, self.config,
                    now_fn=lambda: 1_700_000_000.0,
                    mono_fn=_FakeClock().monotonic,
                    deliver_fn=lambda c, t: True,
                )
            self.assertEqual((rc, body['status']), (0, 'ok'))
            self.assertEqual(err_buf.getvalue(), '')
            mock_urlopen.assert_not_called()
            mock_opener_open.assert_not_called()

            task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-disabled', 'title': 'Task'})
            self.assertEqual(task['id'], 't-disabled')
            mock_urlopen.assert_not_called()
            mock_opener_open.assert_not_called()

        # Also verify CLI output invariance with and without empty endpoint
        res_unset = subprocess.run(
            [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), 'task', 'add',
             '--id', 't-cli-1', '--title', 'A', '--kind', 'research', '--done-when', 'done'],
            capture_output=True, text=True, timeout=10, env=self._cli_env(),
        )
        self.assertEqual(res_unset.returncode, 0)
        self.assertEqual(res_unset.stderr, '')
        res_empty = subprocess.run(
            [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), 'task', 'add',
             '--id', 't-cli-2', '--title', 'B', '--kind', 'research', '--done-when', 'done'],
            capture_output=True, text=True, timeout=10,
            env=self._cli_env({'OTEL_EXPORTER_OTLP_ENDPOINT': ''}),
        )
        self.assertEqual(res_empty.returncode, 0)
        self.assertEqual(res_empty.stderr, '')

    def test_fail_open_on_connection_refused_timeout_http500_and_unexpected_exception(self):
        self._commit_config(
            '[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 1\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )

        # Baseline with OTel disabled
        base_clock = _FakeClock()
        base_db = self.register_db(self.root / 'base.sqlite3')
        base_body, base_rc = run_check_tick(
            base_db, self.config,
            now_fn=base_clock.now, mono_fn=base_clock.monotonic,
            deliver_fn=lambda c, t: True,
        )

        # 1) Connection refused
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(('127.0.0.1', 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        clock_refused = _FakeClock()
        err_refused = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': f'http://127.0.0.1:{closed_port}'}), \
                _capture_stderr(err_refused):
            body_refused, rc_refused = run_check_tick(
                self.register_db(self.root / 'refused.sqlite3'), self.config,
                now_fn=clock_refused.now, mono_fn=clock_refused.monotonic,
                deliver_fn=lambda c, t: True,
            )
        self.assertEqual((rc_refused, body_refused), (base_rc, base_body))
        self.assertIn('warning:', err_refused.getvalue())
        with contextlib.closing(sqlite3.connect(base_db)) as bconn, \
                contextlib.closing(sqlite3.connect(self.root / 'refused.sqlite3')) as rconn:
            self.assertEqual(
                rconn.execute('SELECT check_name, outcome FROM check_runs').fetchall(),
                bconn.execute('SELECT check_name, outcome FROM check_runs').fetchall(),
            )
            self.assertEqual(
                rconn.execute('SELECT status, checks_deferred FROM check_ticks').fetchall(),
                bconn.execute('SELECT status, checks_deferred FROM check_ticks').fetchall(),
            )

        # 2) Timeout (unresponsive socket)
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(('127.0.0.1', 0))
        srv_sock.listen(1)
        hang_port = srv_sock.getsockname()[1]
        accepted = []
        stop_event = threading.Event()

        def _accept_and_hang():
            try:
                conn, _addr = srv_sock.accept()
                accepted.append(conn)
                stop_event.wait(timeout=5.0)
            except OSError:
                pass

        accept_thread = threading.Thread(target=_accept_and_hang, daemon=True)
        accept_thread.start()
        try:
            clock_to = _FakeClock()
            err_to = io.StringIO()
            t0 = time.monotonic()
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': f'http://127.0.0.1:{hang_port}'}), \
                    _capture_stderr(err_to):
                body_to, rc_to = run_check_tick(
                    self.register_db(self.root / 'timeout.sqlite3'), self.config,
                    now_fn=clock_to.now, mono_fn=clock_to.monotonic,
                    deliver_fn=lambda c, t: True,
                )
            elapsed = time.monotonic() - t0
        finally:
            stop_event.set()
            for conn in accepted:
                with contextlib.suppress(OSError):
                    conn.close()
            with contextlib.suppress(OSError):
                srv_sock.close()
            accept_thread.join(timeout=2.0)

        self.assertEqual((rc_to, body_to), (base_rc, base_body))
        self.assertIn('warning:', err_to.getvalue())
        self.assertLess(elapsed, OTEL_HTTP_TIMEOUT_SEC + 1.5)

        # 3) HTTP 500
        err_server = _RecordingOTLPServer(status=500, response_body=b'internal error')
        self.addCleanup(err_server.close)
        clock_500 = _FakeClock()
        err_500 = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': err_server.endpoint}), \
                _capture_stderr(err_500):
            body_500, rc_500 = run_check_tick(
                self.register_db(self.root / 'http500.sqlite3'), self.config,
                now_fn=clock_500.now, mono_fn=clock_500.monotonic,
                deliver_fn=lambda c, t: True,
            )
        self.assertEqual((rc_500, body_500), (base_rc, base_body))
        self.assertIn('warning:', err_500.getvalue())
        self.assertEqual(len(err_server.requests), 1)

        # 4) Unexpected exception in payload construction / send boundary
        clock_exc = _FakeClock()
        err_exc = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': err_server.endpoint}), \
                mock.patch.object(_OTelMetricsBatch, 'build_payload', side_effect=RuntimeError('bug in payload')), \
                _capture_stderr(err_exc):
            body_exc, rc_exc = run_check_tick(
                self.register_db(self.root / 'exc.sqlite3'), self.config,
                now_fn=clock_exc.now, mono_fn=clock_exc.monotonic,
                deliver_fn=lambda c, t: True,
            )
        self.assertEqual((rc_exc, body_exc), (base_rc, base_body))
        self.assertIn('warning:', err_exc.getvalue())

        # 5) Fail-open on CLI task add too
        res_cli = subprocess.run(
            [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), 'task', 'add',
             '--id', 't-fail-open', '--title', 'Fail Open Task', '--kind', 'research', '--done-when', 'done'],
            capture_output=True, text=True, timeout=10,
            env=self._cli_env({'OTEL_EXPORTER_OTLP_ENDPOINT': err_server.endpoint}),
        )
        self.assertEqual(res_cli.returncode, 0, res_cli.stderr)
        self.assertEqual(json.loads(res_cli.stdout)['id'], 't-fail-open')
        self.assertIn('warning:', res_cli.stderr)

    def test_boundary_unsupported_protocol_warns_and_disables_without_failing(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        self._commit_config(
            '[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 1\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )

        for bad_proto in ('grpc', 'http/protobuf', 'invalid'):
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {
                'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint,
                'OTEL_EXPORTER_OTLP_PROTOCOL': bad_proto,
            }), _capture_stderr(err_buf):
                body, rc = run_check_tick(
                    self.register_db(self.root / f'proto-{bad_proto.replace("/", "_")}.sqlite3'),
                    self.config,
                    now_fn=lambda: 1_700_000_000.0,
                    mono_fn=_FakeClock().monotonic,
                    deliver_fn=lambda c, t: True,
                )
            self.assertEqual((rc, body['status']), (0, 'ok'))
            self.assertIn('warning:', err_buf.getvalue())
            self.assertIn(bad_proto, err_buf.getvalue())

        self.assertEqual(server.requests, [])

        # Also check CLI exit code is 0 (not 2) with unsupported protocol
        res = subprocess.run(
            [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), 'task', 'add',
             '--id', 't-proto', '--title', 'Proto', '--kind', 'research', '--done-when', 'done'],
            capture_output=True, text=True, timeout=10,
            env=self._cli_env({'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint, 'OTEL_EXPORTER_OTLP_PROTOCOL': 'grpc'}),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('warning:', res.stderr)
        self.assertEqual(server.requests, [])

    def test_boundary_endpoint_trailing_slash_normalization_and_invalid_endpoint(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)

        for suffix, expected_path in (
            ('', '/v1/metrics'),
            ('/', '/v1/metrics'),
            ('///', '/v1/metrics'),
            ('/otel', '/otel/v1/metrics'),
            ('/otel/', '/otel/v1/metrics'),
        ):
            with mock.patch.dict(os.environ, {
                'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint + suffix,
                'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/json',
            }):
                Store(self.db).add_task({
                    **TASK_DEFAULTS,
                    'id': f't-url-{len(server.requests)}',
                    'title': 'URL norm',
                })
            self.assertEqual(server.requests[-1]['path'], expected_path)

        # Invalid URL warns and disables without raising
        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': 'ftp://127.0.0.1:4318'}), \
                _capture_stderr(err_buf):
            task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-bad-url', 'title': 'Bad URL'})
        self.assertEqual(task['id'], 't-bad-url')
        self.assertIn('warning:', err_buf.getvalue())

    def test_endpoint_with_userinfo_is_rejected_at_config_without_sending_or_leaking_password(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        server_with_userinfo = server.endpoint.replace('http://', 'http://alice:s3cr3t@', 1)

        cases = (
            ('t-userinfo-noport', 'http://alice:s3cr3t@collector', ('alice', 's3cr3t')),
            ('t-userinfo-passonly', 'http://:s3cr3t@collector', ('s3cr3t',)),
            ('t-userinfo-useronly', 'http://alice@collector', ('alice',)),
            ('t-userinfo-port', server_with_userinfo, ('alice', 's3cr3t')),
            # scheme 欠落の malformed な値でも秘密が warning に出ないこと
            ('t-userinfo-noscheme', '//alice:s3cr3t@collector', ('alice', 's3cr3t')),
        )
        for task_id, endpoint, secrets in cases:
            err_buf = io.StringIO()
            with mock.patch('urllib.request.OpenerDirector.open') as open_mock, \
                    mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': endpoint}), \
                    _capture_stderr(err_buf):
                task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': task_id, 'title': 'Userinfo'})
            self.assertEqual(task['id'], task_id)
            open_mock.assert_not_called()
            warn_text = err_buf.getvalue()
            self.assertIn('warning:', warn_text)
            # warning には endpoint の値そのものを含めない
            self.assertNotIn(endpoint, warn_text)
            for secret in secrets:
                self.assertNotIn(secret, warn_text)
        self.assertEqual(server.requests, [])

    def test_response_body_read_is_always_bounded(self):
        large_body = b'{' + (b' ' * (OTEL_RESPONSE_MAX_BYTES + 4096)) + b'}'
        server = _RecordingOTLPServer(status=200, response_body=large_body)
        self.addCleanup(server.close)

        read_sizes = []
        read_lengths = []
        orig_read = http.client.HTTPResponse.read

        def spy_read(resp_self, amt=None):
            read_sizes.append(amt)
            data = orig_read(resp_self, amt)
            read_lengths.append(len(data))
            return data

        with mock.patch.object(http.client.HTTPResponse, 'read', autospec=True, side_effect=spy_read), \
                mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
            task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-resp', 'title': 'Resp'})

        self.assertEqual(task['id'], 't-resp')
        self.assertEqual(len(server.requests), 1)
        self.assertTrue(read_sizes)
        for amt in read_sizes:
            self.assertIsNotNone(amt)
            self.assertGreater(amt, 0)
            self.assertLessEqual(amt, OTEL_RESPONSE_MAX_BYTES)
        self.assertLessEqual(sum(read_lengths), OTEL_RESPONSE_MAX_BYTES)

    def test_redirect_is_rejected_without_following_or_reading_body(self):
        target_server = _RecordingOTLPServer(status=200, response_body=b'{}')
        self.addCleanup(target_server.close)
        redirect_server = _RecordingOTLPServer(
            status=302,
            reason='Found',
            headers={'Location': target_server.endpoint + '/stolen'},
            response_body=b'R' * 131072,
        )
        self.addCleanup(redirect_server.close)

        read_calls = []
        orig_read = http.client.HTTPResponse.read

        def spy_read(resp_self, amt=None):
            read_calls.append(amt)
            return orig_read(resp_self, amt)

        err_buf = io.StringIO()
        with mock.patch.object(http.client.HTTPResponse, 'read', autospec=True, side_effect=spy_read), \
                mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': redirect_server.endpoint}), \
                _capture_stderr(err_buf):
            task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-redir', 'title': 'Redirect'})

        self.assertEqual(task['id'], 't-redir')
        self.assertEqual(target_server.requests, [])
        self.assertEqual(len(redirect_server.requests), 1)
        self.assertEqual(redirect_server.requests[0]['method'], 'POST')
        self.assertEqual(read_calls, [])
        self.assertIn('warning:', err_buf.getvalue())
        self.assertIn('302', err_buf.getvalue())

    def test_export_hard_deadline_bounds_slow_open_and_warns(self):
        stop_event = threading.Event()
        self.addCleanup(stop_event.set)

        def slow_open(*args, **kwargs):
            stop_event.wait(OTEL_EXPORT_DEADLINE_SEC + 2.0)
            return io.BytesIO(b'{}')

        err_buf = io.StringIO()
        t0 = time.monotonic()
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=slow_open), \
                mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://127.0.0.1:4318'}), \
                _capture_stderr(err_buf):
            task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-deadline', 'title': 'Deadline'})
        elapsed = time.monotonic() - t0

        self.assertEqual(task['id'], 't-deadline')
        self.assertLess(elapsed, OTEL_EXPORT_DEADLINE_SEC + 1.0)
        self.assertIn('warning:', err_buf.getvalue())

    def test_endpoint_with_query_or_fragment_is_rejected_without_sending(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)

        cases = (
            ('t-query', server.endpoint + '?token=abc'),
            ('t-fragment', server.endpoint + '#frag'),
            ('t-query-path', server.endpoint + '/otel?x=1'),
            ('t-bare-query', server.endpoint + '?'),
            ('t-bare-fragment', server.endpoint + '#'),
        )
        for task_id, endpoint in cases:
            err_buf = io.StringIO()
            with mock.patch('urllib.request.OpenerDirector.open') as open_mock, \
                    mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': endpoint}), \
                    _capture_stderr(err_buf):
                task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': task_id, 'title': 'QF'})
            self.assertEqual(task['id'], task_id)
            open_mock.assert_not_called()
            warn_text = err_buf.getvalue()
            self.assertIn('warning:', warn_text)
            self.assertNotIn(endpoint, warn_text)
        self.assertEqual(server.requests, [])

    def test_export_in_flight_guard_skips_while_previous_export_is_running(self):
        import cue_otel as app_module

        # 前のテストが残した export thread があれば終わるまで待つ (状態を clean にしてから始める)
        wait_until = time.monotonic() + 5.0
        while app_module._OTEL_EXPORT_IN_FLIGHT and time.monotonic() < wait_until:
            time.sleep(0.01)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)

        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def blocking_post(url, body, *, timeout):
            started.set()
            release.wait(timeout=10.0)
            return None

        url = 'http://127.0.0.1:4318/v1/metrics'
        with mock.patch.object(app_module, '_post_otlp_json', side_effect=blocking_post) as post_mock:
            # 1 回目: deadline を超えても worker thread は受け口側でブロックされ続ける
            with self.assertRaises(TimeoutError):
                app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=0.3)
            self.assertTrue(started.is_set())
            self.assertTrue(app_module._OTEL_EXPORT_IN_FLIGHT)

            # 2 回目: 前の export が live な間は開始せず skip として数え、初回 skip は warning を出す
            skipped_before = app_module._OTEL_EXPORT_SKIPPED
            err_buf = io.StringIO()
            t0 = time.monotonic()
            with _capture_stderr(err_buf):
                second = app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=5.0)
            elapsed = time.monotonic() - t0
            self.assertIsNone(second)
            self.assertLess(elapsed, 1.0)
            self.assertEqual(app_module._OTEL_EXPORT_SKIPPED, skipped_before + 1)
            self.assertEqual(post_mock.call_count, 1)
            self.assertIn('OTel export skipped', err_buf.getvalue())
            self.assertIn(f'skipped in current episode: {skipped_before + 1}', err_buf.getvalue())

            # worker が実際に終わればガードは解放され、次の export は通常どおり走る
            release.set()
            wait_until = time.monotonic() + 5.0
            while app_module._OTEL_EXPORT_IN_FLIGHT and time.monotonic() < wait_until:
                time.sleep(0.01)
            self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
            third = app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=5.0)
            self.assertIsNone(third)
            self.assertEqual(post_mock.call_count, 2)

    def test_export_skip_warning_throttle_and_episode_reset(self):
        import cue_otel as app_module

        wait_until = time.monotonic() + 5.0
        while app_module._OTEL_EXPORT_IN_FLIGHT and time.monotonic() < wait_until:
            time.sleep(0.01)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
        app_module._OTEL_EXPORT_SKIPPED = 0

        holder = {'block': True, 'release': threading.Event()}
        self.addCleanup(holder['release'].set)

        def controlled_post(url, body, *, timeout):
            if holder['block']:
                holder['release'].wait(timeout=10.0)
            return None

        url = 'http://127.0.0.1:4318/v1/metrics'
        with mock.patch.object(app_module, '_post_otlp_json', side_effect=controlled_post):
            # エピソード 1: worker が受け口側でブロックされ続ける
            with self.assertRaises(TimeoutError):
                app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=0.3)
            self.assertTrue(app_module._OTEL_EXPORT_IN_FLIGHT)

            def skip():
                err_buf = io.StringIO()
                with _capture_stderr(err_buf):
                    result = app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=5.0)
                self.assertIsNone(result)
                return err_buf.getvalue()

            # 1 回目の skip は warning、2 回目は出ず、100 回目で再び出る (throttle)
            self.assertIn('skipped in current episode: 1', skip())
            self.assertNotIn('OTel export skipped', skip())
            for _ in range(97):
                skip()
            self.assertEqual(app_module._OTEL_EXPORT_SKIPPED, 99)
            self.assertIn('skipped in current episode: 100', skip())

            # worker が終われば次の export が走り、カウンタはエピソード単位でリセットされる
            holder['release'].set()
            wait_until = time.monotonic() + 5.0
            while app_module._OTEL_EXPORT_IN_FLIGHT and time.monotonic() < wait_until:
                time.sleep(0.01)
            self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
            holder['block'] = False
            self.assertIsNone(app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=5.0))
            self.assertEqual(app_module._OTEL_EXPORT_SKIPPED, 0)

            # エピソード 2: 再び固まれば、初回 skip で改めて warning が出る
            holder['block'] = True
            holder['release'] = threading.Event()
            self.addCleanup(holder['release'].set)
            with self.assertRaises(TimeoutError):
                app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=0.3)
            self.assertIn('skipped in current episode: 1', skip())
            holder['release'].set()

    def test_export_thread_start_failure_resets_in_flight_guard(self):
        import cue_otel as app_module

        wait_until = time.monotonic() + 5.0
        while app_module._OTEL_EXPORT_IN_FLIGHT and time.monotonic() < wait_until:
            time.sleep(0.01)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)

        url = 'http://127.0.0.1:4318/v1/metrics'
        with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError('start failed')):
            with self.assertRaises(RuntimeError):
                app_module._export_otlp_json(url, b'{}', timeout=0.5, deadline=0.5)
        # start 失敗でガードが残らず、次の export が通常どおり実行されること
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
        with mock.patch.object(app_module, '_post_otlp_json', return_value=None) as post_mock:
            result = app_module._export_otlp_json(url, b'{}', timeout=0.5, deadline=0.5)
        self.assertIsNone(result)
        self.assertEqual(post_mock.call_count, 1)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)

    def test_export_thread_constructor_failure_resets_in_flight_guard(self):
        import cue_otel as app_module

        wait_until = time.monotonic() + 5.0
        while app_module._OTEL_EXPORT_IN_FLIGHT and time.monotonic() < wait_until:
            time.sleep(0.01)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)

        url = 'http://127.0.0.1:4318/v1/metrics'
        with mock.patch.object(threading.Thread, '__init__', side_effect=RuntimeError('ctor failed')):
            with self.assertRaises(RuntimeError):
                app_module._export_otlp_json(url, b'{}', timeout=0.5, deadline=0.5)
        # Thread 生成失敗でもガードが残らず、次の export が通常どおり実行されること
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
        with mock.patch.object(app_module, '_post_otlp_json', return_value=None) as post_mock:
            result = app_module._export_otlp_json(url, b'{}', timeout=0.5, deadline=0.5)
        self.assertIsNone(result)
        self.assertEqual(post_mock.call_count, 1)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)

    def test_warning_suppresses_stderr_oserror_and_escapes_sensitive_and_server_strings(self):
        class _BrokenStderr:
            def write(self, _text):
                raise BrokenPipeError('EPIPE')

            def flush(self):
                raise BrokenPipeError('EPIPE')

        # Broken stderr must never fail committed task add or tick
        bad_server = _RecordingOTLPServer(status=500, reason='Server\x1b[31mError')
        self.addCleanup(bad_server.close)
        with mock.patch('sys.stderr', _BrokenStderr()):
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://user:secret@badhost:badport'}):
                t1 = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-epipe-1', 'title': 'Epipe 1'})
            with mock.patch.dict(os.environ, {
                'OTEL_EXPORTER_OTLP_ENDPOINT': bad_server.endpoint,
                'OTEL_EXPORTER_OTLP_PROTOCOL': 'grpc',
            }):
                t2 = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-epipe-2', 'title': 'Epipe 2'})
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': bad_server.endpoint}):
                t3 = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-epipe-3', 'title': 'Epipe 3'})
        self.assertEqual((t1['id'], t2['id'], t3['id']), ('t-epipe-1', 't-epipe-2', 't-epipe-3'))

        # Closed stderr (ValueError) and ASCII stderr (UnicodeEncodeError) must never propagate
        closed_stderr = io.StringIO()
        closed_stderr.close()
        with mock.patch('sys.stderr', closed_stderr), \
                mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': bad_server.endpoint}):
            t_closed = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-closed-stderr', 'title': 'Closed stderr'})
        self.assertEqual(t_closed['id'], 't-closed-stderr')

        ascii_stderr = io.TextIOWrapper(io.BytesIO(), encoding='ascii')
        with mock.patch('sys.stderr', ascii_stderr), \
                mock.patch.dict(os.environ, {
                    'OTEL_EXPORTER_OTLP_ENDPOINT': bad_server.endpoint,
                    'OTEL_EXPORTER_OTLP_PROTOCOL': '非対応',
                }):
            t_ascii = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-ascii-stderr', 'title': 'ASCII stderr'})
        self.assertEqual(t_ascii['id'], 't-ascii-stderr')

        # Invalid endpoint warning omits the endpoint value entirely (no secret, single line)
        err_ep = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://alice:secret-token@127.0.0.1:bad\nline'}), \
                _capture_stderr(err_ep):
            Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-mask', 'title': 'Mask'})
        ep_warn = err_ep.getvalue()
        self.assertIn('warning:', ep_warn)
        self.assertNotIn('secret-token', ep_warn)
        self.assertEqual(len(ep_warn.strip().splitlines()), 1)

        # HTTPError reason from server is escaped via !r (both real HTTP control char & synthetic newline)
        err_http = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': bad_server.endpoint}), \
                _capture_stderr(err_http):
            Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-reason', 'title': 'Reason'})
        http_warn = err_http.getvalue()
        self.assertIn('warning:', http_warn)
        self.assertEqual(len(http_warn.strip().splitlines()), 1)
        self.assertIn("'Server\\x1b[31mError'", http_warn)

        err_http_nl = io.StringIO()
        with contextlib.closing(urllib.error.HTTPError(
            'http://127.0.0.1:4318/v1/metrics', 500, 'Server\nwarning: forged', {}, None,
        )) as nl_error, \
                mock.patch('cue_otel._post_otlp_json', side_effect=nl_error), \
                mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': 'http://127.0.0.1:4318'}), \
                _capture_stderr(err_http_nl):
            Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-reason-nl', 'title': 'Reason NL'})
        http_nl_warn = err_http_nl.getvalue()
        self.assertIn('warning:', http_nl_warn)
        self.assertEqual(len(http_nl_warn.strip().splitlines()), 1)
        self.assertIn("'Server\\nwarning: forged'", http_nl_warn)

    def test_partial_success_warning_and_empty_200_no_warning(self):
        partial_server = _RecordingOTLPServer(
            status=200,
            response_body=json.dumps({
                'partialSuccess': {'rejectedDataPoints': '1', 'errorMessage': 'bad\npoint'},
            }).encode('utf-8'),
        )
        self.addCleanup(partial_server.close)

        err_partial = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': partial_server.endpoint}), \
                _capture_stderr(err_partial):
            t1 = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-partial', 'title': 'Partial'})
        self.assertEqual(t1['id'], 't-partial')
        self.assertEqual(len(partial_server.requests), 1)
        warn_text = err_partial.getvalue()
        self.assertIn('warning:', warn_text)
        self.assertIn('rejectedDataPoints=1', warn_text)
        self.assertIn("'bad\\npoint'", warn_text)
        self.assertEqual(len(warn_text.strip().splitlines()), 1)

        # 200 with empty body -> no warning
        empty_server = _RecordingOTLPServer(status=200, response_body=b'')
        self.addCleanup(empty_server.close)
        err_empty = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': empty_server.endpoint}), \
                _capture_stderr(err_empty):
            t2 = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-empty-200', 'title': 'Empty'})
        self.assertEqual(t2['id'], 't-empty-200')
        self.assertEqual(len(empty_server.requests), 1)
        self.assertEqual(err_empty.getvalue(), '')

        # 200 with rejectedDataPoints == 0 -> no warning
        zero_server = _RecordingOTLPServer(
            status=200,
            response_body=b'{"partialSuccess":{"rejectedDataPoints":"0"}}',
        )
        self.addCleanup(zero_server.close)
        err_zero = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': zero_server.endpoint}), \
                _capture_stderr(err_zero):
            t3 = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-zero-200', 'title': 'Zero'})
        self.assertEqual(t3['id'], 't-zero-200')
        self.assertEqual(err_zero.getvalue(), '')

        # 200 with rejectedDataPoints == 1e400 (Infinity) -> OverflowError ignored, no export failure warning
        inf_server = _RecordingOTLPServer(
            status=200,
            response_body=b'{"partialSuccess":{"rejectedDataPoints":1e400,"errorMessage":"ignored"}}',
        )
        self.addCleanup(inf_server.close)
        err_inf = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': inf_server.endpoint}), \
                _capture_stderr(err_inf):
            t4 = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-inf-200', 'title': 'Inf'})
        self.assertEqual(t4['id'], 't-inf-200')
        self.assertEqual(len(inf_server.requests), 1)
        self.assertEqual(err_inf.getvalue(), '')

    def test_seed_demo_suppresses_task_created_otel_and_restores_normal_emission(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        store = Store(self.db)

        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
            seed_demo(store)
            self.assertEqual(server.requests, [])
            self.assertFalse(store.suppress_task_created_otel)

            # seed_demo 完了後の通常 add_task は引き続き cue.tasks.created を送出すること
            created = store.add_task({**TASK_DEFAULTS, 'id': 't-after-demo', 'title': 'After demo'})
        self.assertEqual(created['id'], 't-after-demo')
        self.assertEqual(len(server.requests), 1)
        metrics = _metrics_by_name(server.requests[0]['body'])
        self.assertIn('cue.tasks.created', metrics)

        # seed_demo 途中で例外が起きても suppress フラグが復帰すること
        with mock.patch('cue_store._seed_demo', side_effect=RuntimeError('seed failed')):
            with self.assertRaises(RuntimeError):
                seed_demo(store)
        self.assertFalse(store.suppress_task_created_otel)

    def test_stale_in_flight_export_is_force_released_with_generation_guard(self):
        import cue_otel as app_module

        wait_until = time.monotonic() + 5.0
        while (app_module._OTEL_EXPORT_IN_FLIGHT or app_module._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
            time.sleep(0.01)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
        self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 0)

        old_started = threading.Event()
        old_release = threading.Event()
        new_started = threading.Event()
        new_release = threading.Event()
        self.addCleanup(old_release.set)
        self.addCleanup(new_release.set)

        call_num = 0
        old_thread = None
        new_thread = None

        def staged_post(url, body, *, timeout):
            nonlocal call_num, old_thread, new_thread
            call_num += 1
            idx = call_num
            if idx == 1:
                old_thread = threading.current_thread()
                old_started.set()
                old_release.wait(timeout=10.0)
            elif idx == 2:
                new_thread = threading.current_thread()
                new_started.set()
                new_release.wait(timeout=10.0)
            return None

        url = 'http://127.0.0.1:4318/v1/metrics'
        short_deadline = 0.05
        stale_wait = short_deadline * app_module.OTEL_EXPORT_STALE_DEADLINE_FACTOR + 0.1

        with mock.patch.object(app_module, '_post_otlp_json', side_effect=staged_post) as post_mock:
            # 1 回目: 旧スレッドが戻りきらないまま deadline 超過
            with self.assertRaises(TimeoutError):
                app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline)
            self.assertTrue(old_started.wait(timeout=2.0))
            self.assertIsNotNone(old_thread)
            self.assertTrue(app_module._OTEL_EXPORT_IN_FLIGHT)

            # stale 到達前は通常どおり skip される
            err_skip = io.StringIO()
            with _capture_stderr(err_skip):
                self.assertIsNone(app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline))
            self.assertEqual(post_mock.call_count, 1)
            self.assertIn('OTel export skipped', err_skip.getvalue())

            # stale 超過後: warning を出して強制解放し、新しい export を開始する
            time.sleep(stale_wait)
            err_stale = io.StringIO()
            with _capture_stderr(err_stale):
                with self.assertRaises(TimeoutError):
                    app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline)
            self.assertTrue(new_started.wait(timeout=2.0))
            self.assertIsNotNone(new_thread)
            self.assertEqual(post_mock.call_count, 2)
            self.assertIn('stale', err_stale.getvalue())
            self.assertTrue(app_module._OTEL_EXPORT_IN_FLIGHT)

            # 旧ワーカーを join して世代チェック通過済みを確認してから、置換側がブロック中のままフラグ・skip を検証する
            old_release.set()
            old_thread.join(timeout=2.0)
            self.assertFalse(old_thread.is_alive())
            self.assertTrue(app_module._OTEL_EXPORT_IN_FLIGHT)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 1)

            # 新 export が依然 in-flight なので、次の呼び出しは skip される
            err_after_old = io.StringIO()
            with _capture_stderr(err_after_old):
                self.assertIsNone(app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline))
            self.assertEqual(post_mock.call_count, 2)
            self.assertIn('OTel export skipped', err_after_old.getvalue())

            # 新 export が終了すれば通常状態へ戻る
            new_release.set()
            new_thread.join(timeout=2.0)
            self.assertFalse(new_thread.is_alive())
            self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 0)
            self.assertIsNone(app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline))
            self.assertEqual(post_mock.call_count, 3)

    def test_export_failure_scrubs_configured_endpoint_with_token_path(self):
        token = 'tok_secret_9f8a7b6c'
        base_endpoint = f'http://127.0.0.1:4318/ingest/{token}'
        metrics_url = f'{base_endpoint}/v1/metrics'

        # _format_otel_export_error 単体: URLError / RuntimeError / HTTPError / InvalidURL / UnicodeEncodeError のいずれでも URL と token を残さない
        with contextlib.ExitStack() as stack:
            scrub_errors = (
                urllib.error.URLError(f'connect error to {metrics_url}'),
                RuntimeError(f'request failed for {base_endpoint}'),
                stack.enter_context(contextlib.closing(urllib.error.HTTPError(metrics_url, 502, f'bad gateway at {metrics_url}', {}, None))),
                stack.enter_context(contextlib.closing(urllib.error.HTTPError(metrics_url, 403, f'forbidden path /ingest/{token}/v1/metrics', {}, None))),
                stack.enter_context(contextlib.closing(urllib.error.HTTPError(metrics_url, 403, f'forbidden base /ingest/{token}', {}, None))),
                http.client.InvalidURL(f"URL can't contain control characters. {metrics_url!r} (found at least ' ')"),
                UnicodeEncodeError('ascii', metrics_url, 0, 1, 'ordinal not in range(128)'),
            )
            for err in scrub_errors:
                formatted = _format_otel_export_error(err, endpoint=metrics_url)
                self.assertNotIn(token, formatted)
                self.assertNotIn(base_endpoint, formatted)
                self.assertNotIn(metrics_url, formatted)
                self.assertIn('<endpoint>', formatted)

        # path が自明な /v1/metrics のみのとき、独立した /v1/metrics 文言まで過剰置換しない
        with contextlib.closing(
            urllib.error.HTTPError('http://127.0.0.1:4318/v1/metrics', 404, 'missing /v1/metrics route', {}, None)
        ) as plain_err:
            self.assertIn('missing /v1/metrics route', _format_otel_export_error(plain_err, endpoint='http://127.0.0.1:4318/v1/metrics'))

        # repr エスケープ (バックスラッシュ・クォート) とスキーム/ホストの大文字小文字差でも伏字化されること
        special_token = "tok'quote\\slash"
        upper_endpoint = f'HTTP://Collector.Example.COM:4318/ingest/{special_token}/v1/metrics'
        lower_url = f'http://collector.example.com:4318/ingest/{special_token}/v1/metrics'
        with contextlib.ExitStack() as stack:
            escaped_errors = (
                RuntimeError(f'failed "with quote" at {lower_url}'),
                RuntimeError(f'bad "path" /ingest/{special_token}/v1/metrics'),
                stack.enter_context(contextlib.closing(urllib.error.HTTPError(upper_endpoint, 403, f'denied /ingest/{special_token}', {}, None))),
            )
            for err in escaped_errors:
                formatted = _format_otel_export_error(err, endpoint=upper_endpoint)
                self.assertNotIn(special_token, formatted)
                self.assertNotIn("tok'quote", formatted)
                self.assertNotIn("tok\\'quote", formatted)
                self.assertIn('<endpoint>', formatted)

        # flush / add_task 経路でもトークン入り URL が警告に出ないこと
        err_buf = io.StringIO()
        with mock.patch('cue_otel._post_otlp_json', side_effect=urllib.error.URLError(f'unreachable {metrics_url}')), \
                mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': base_endpoint}), \
                _capture_stderr(err_buf):
            task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-scrub', 'title': 'Scrub'})
        self.assertEqual(task['id'], 't-scrub')
        warn_text = err_buf.getvalue()
        self.assertIn('warning:', warn_text)
        self.assertIn('<endpoint>', warn_text)
        self.assertNotIn(token, warn_text)
        self.assertNotIn(base_endpoint, warn_text)

        # partialSuccess.errorMessage 由来の partial_warning でも URL / パストークンが伏字化されること
        token_path = f'/ingest/{token}'
        partial_srv = _RecordingOTLPServer(status=200, response_body=b'{}')
        self.addCleanup(partial_srv.close)
        partial_metrics_url = f'{partial_srv.endpoint}{token_path}/v1/metrics'
        partial_srv.response_body = json.dumps({
            'partialSuccess': {
                'rejectedDataPoints': 2,
                'errorMessage': f'rejected "x" at {partial_metrics_url} and {token_path}',
            },
        }).encode('utf-8')
        err_partial = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': f'{partial_srv.endpoint}{token_path}'}), \
                _capture_stderr(err_partial):
            t_partial = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-scrub-partial', 'title': 'Scrub Partial'})
        self.assertEqual(t_partial['id'], 't-scrub-partial')
        partial_warn = err_partial.getvalue()
        self.assertIn('OTel partial success:', partial_warn)
        self.assertIn('<endpoint>', partial_warn)
        self.assertNotIn(token, partial_warn)
        self.assertNotIn(token_path, partial_warn)
        self.assertNotIn(partial_metrics_url, partial_warn)
        # 大文字ホスト/スキーム差や repr エスケープを含む errorMessage も直接呼び出し経路で伏字化される
        from app import _parse_otlp_partial_success_warning
        special_partial_body = json.dumps({
            'partialSuccess': {
                'rejectedDataPoints': 1,
                'errorMessage': f'bad "q" at {lower_url}',
            },
        }).encode('utf-8')
        scrubbed_partial = _parse_otlp_partial_success_warning(special_partial_body, endpoint=upper_endpoint)
        self.assertIn('<endpoint>', scrubbed_partial)
        self.assertNotIn(special_token, scrubbed_partial)
        self.assertNotIn("tok'quote", scrubbed_partial)
        self.assertNotIn("tok\\'quote", scrubbed_partial)
        self.assertNotIn(lower_url, scrubbed_partial)
        self.assertNotIn('collector.example.com', scrubbed_partial.lower())

    def test_otel_endpoint_validation_accepts_and_rejects_expected_forms(self):
        accepted = (
            ('http://127.0.0.1:4318', 'http://127.0.0.1:4318/v1/metrics'),
            ('https://collector.example.com/tok_123/', 'https://collector.example.com/tok_123/v1/metrics'),
            ('http://[::1]:4318', 'http://[::1]:4318/v1/metrics'),
        )
        for raw, expected_url in accepted:
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': raw}), \
                    _capture_stderr(err_buf):
                cfg = _otel_config_from_env()
            self.assertIsNotNone(cfg, f'expected {raw!r} to be accepted')
            self.assertEqual(cfg['url'], expected_url)
            self.assertEqual(err_buf.getvalue(), '')

        rejected = (
            'ftp://127.0.0.1:4318',
            'http:///v1/metrics',
            '127.0.0.1:4318',
            'http://alice:secret@127.0.0.1:4318',
            'http://127.0.0.1:4318?x=1',
            'http://127.0.0.1:4318#frag',
            'http://127.0.0.1:4318?',
            'http://127.0.0.1:4318#',
            'http://127.0.0.1:bad',
            'http://127.0.0.1:70000',
            'http://127.0.0.1:-1',
            # N2: 送信時の InvalidURL / UnicodeEncodeError によるパス漏洩を防ぐため、
            # 以前は前後空白を strip して受理していたケースも含め、空白・制御文字・非 ASCII を拒否する。
            '  https://collector.example.com  ',
            '   ',
            'http://127.0.0.1:4318/tok_secret path',
            'http://127.0.0.1:4318/tok_secret\n',
            'http://127.0.0.1:4318/tok_secret\t1',
            'http://127.0.0.1:4318/tok_secret\x01',
            'http://127.0.0.1:4318/tok_secret\x1b',
            'http://127.0.0.1:4318/tok_secret\x7f',
            'https://collector.example.com/tok_secret_あ',
        )
        for raw in rejected:
            err_buf = io.StringIO()
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': raw}), \
                    _capture_stderr(err_buf):
                cfg = _otel_config_from_env()
            self.assertIsNone(cfg, f'expected {raw!r} to be rejected')
            warn_text = err_buf.getvalue()
            self.assertIn('warning:', warn_text)
            self.assertNotIn('tok_secret', warn_text)

    def test_otel_warn_does_not_block_caller_on_stderr_backpressure(self):
        import cue_otel as app_module

        _otel_warn_drain()

        class _BlockingStderr:
            def __init__(self):
                self.started = threading.Event()
                self.release = threading.Event()
                self.lines = []
                self._block_first = True

            def write(self, text):
                if self._block_first:
                    self._block_first = False
                    self.started.set()
                    self.release.wait(timeout=5.0)
                if text and text != '\n':
                    self.lines.append(text)
                return len(text)

            def flush(self):
                pass

        blocking_stderr = _BlockingStderr()
        self.addCleanup(_otel_warn_drain)
        self.addCleanup(blocking_stderr.release.set)

        with mock.patch('sys.stderr', blocking_stderr):
            _otel_warn('first-blocked')
            self.assertTrue(blocking_stderr.started.wait(timeout=2.0))

            # worker が write() で停止中でも呼び出し側はキュー上限超を含めてブロックしない
            total_extra = app_module._OTEL_WARN_MAX_QUEUE + 32
            t0 = time.monotonic()
            for idx in range(total_extra):
                _otel_warn(f'queued-{idx}')
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)

        blocking_stderr.release.set()
        _otel_warn_drain(timeout=2.0)
        # 先頭 1 件 (worker 処理中) + キュー上限 64 件だけが書かれ、超過分は落ちる
        self.assertEqual(len(blocking_stderr.lines), 1 + app_module._OTEL_WARN_MAX_QUEUE)

    def test_cli_stderr_real_pipe_backpressure_exits_zero_with_and_without_drain(self):
        def _fill_blocking_pipe():
            r_fd, w_fd = os.pipe()
            os.set_blocking(w_fd, False)
            filled = 0
            chunk = b'X' * 4096
            while True:
                try:
                    written = os.write(w_fd, chunk)
                    filled += written
                except BlockingIOError:
                    break
            os.set_blocking(w_fd, True)
            return r_fd, w_fd, filled

        # (a) 満杯の実 OS パイプを全く読み出さなくても SIGABRT / ハングせず rc=0 で終了すること
        r_fd, w_fd, _filled = _fill_blocking_pipe()
        proc = None
        try:
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), 'task', 'add',
                 '--id', 't-pipe-nodrain', '--title', 'Pipe NoDrain', '--kind', 'research', '--done-when', 'done'],
                stdout=subprocess.PIPE,
                stderr=w_fd,
                env=self._cli_env({'OTEL_EXPORTER_OTLP_ENDPOINT': 'ftp://127.0.0.1:4318'}),
            )
            os.close(w_fd)
            w_fd = -1
            out, _ = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(out.decode('utf-8'))['id'], 't-pipe-nodrain')
        finally:
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if w_fd >= 0:
                os.close(w_fd)
            os.close(r_fd)

        def _read_fd_until(fd, *, stop_on_newline=False, timeout=10.0, chunk_size=65536, label='pipe'):
            os.set_blocking(fd, False)
            buf = bytearray()
            deadline = time.monotonic() + timeout
            with selectors.DefaultSelector() as sel:
                sel.register(fd, selectors.EVENT_READ)
                while not (stop_on_newline and b'\n' in buf):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not sel.select(timeout=remaining):
                        self.fail(f'timed out reading {label}')
                    try:
                        chunk = os.read(fd, chunk_size)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        break
                    buf.extend(chunk)
            return bytes(buf)

        # (b) 途中でパイプを読み出して backpressure を解消しても rc=0 のままで警告が届くこと
        r_fd, w_fd, filled = _fill_blocking_pipe()
        proc = None
        try:
            proc = subprocess.Popen(
                [sys.executable, '-u', str(ROOT / 'app.py'), '--db', str(self.db), 'task', 'add',
                 '--id', 't-pipe-drain', '--title', 'Pipe Drain', '--kind', 'research', '--done-when', 'done'],
                stdout=subprocess.PIPE,
                stderr=w_fd,
                env=self._cli_env({'OTEL_EXPORTER_OTLP_ENDPOINT': 'ftp://127.0.0.1:4318'}),
            )
            os.close(w_fd)
            w_fd = -1
            # 警告キュー投入後に子が出す stdout JSON 1 行を読んでからパイプを抜く (詰まり→解消を決定論的に踏む)
            out_bytes = _read_fd_until(
                proc.stdout.fileno(),
                stop_on_newline=True,
                chunk_size=4096,
                label='child stdout checkpoint',
            )
            self.assertIn(b'\n', out_bytes)
            drained = _read_fd_until(r_fd, label='stderr pipe')
            proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0)
            out_line = out_bytes.splitlines()[0]
            self.assertEqual(json.loads(out_line.decode('utf-8'))['id'], 't-pipe-drain')
            tail = drained[filled:]
            self.assertIn(b'warning: invalid OTEL_EXPORTER_OTLP_ENDPOINT; disabling OTel', tail)
        finally:
            if proc is not None and proc.stdout is not None:
                proc.stdout.close()
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if w_fd >= 0:
                os.close(w_fd)
            os.close(r_fd)

    def test_otel_warn_fd_partial_write_and_blocking_io_are_fail_open(self):
        import cue_otel as app_module

        _otel_warn_drain()

        class _FdStderr:
            encoding = 'utf-8'
            errors = 'backslashreplace'
            closed = False

            def fileno(self):
                return 99

        calls = []

        def partial_then_block(fd, data):
            calls.append((fd, len(data)))
            if len(calls) == 1:
                return 3
            raise BlockingIOError(11, 'Resource temporarily unavailable')

        with mock.patch('cue_otel.os.write', side_effect=partial_then_block), \
                mock.patch('sys.stderr', _FdStderr()):
            _otel_warn('partial-then-eagain')
            _otel_warn_drain(timeout=2.0)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], 99)
        self.assertEqual(app_module._OTEL_WARN_PENDING, 0)

    def test_otel_warn_survives_runtime_error_restarts_when_full_and_rolls_back_base_exception(self):
        import cue_otel as app_module

        _otel_warn_drain()

        # まず worker を起動し、以降の RuntimeError でも同じ worker が生存し続けることを確認する
        init_buf = io.StringIO()
        with _capture_stderr(init_buf):
            _otel_warn('init-worker')
        worker_before = app_module._OTEL_WARN_THREAD
        self.assertIsNotNone(worker_before)
        self.assertTrue(worker_before.is_alive())

        class _RuntimeErrStderr:
            def write(self, _text):
                raise RuntimeError('stream broken')

            def flush(self):
                pass

        with mock.patch('sys.stderr', _RuntimeErrStderr()):
            _otel_warn('causes-runtime-error')
        _otel_warn_drain(timeout=2.0)
        self.assertTrue(worker_before.is_alive())
        self.assertIs(app_module._OTEL_WARN_THREAD, worker_before)

        after_buf = io.StringIO()
        with _capture_stderr(after_buf):
            _otel_warn('after-runtime-error')
        self.assertIn('after-runtime-error', after_buf.getvalue())

        # ワーカー死亡時にキューが満杯でも、再起動判定が先に動いてキューを復旧排出できること
        _otel_warn_drain()
        dead_thread = threading.Thread(target=lambda: None)
        dead_thread.start()
        dead_thread.join(timeout=2.0)
        self.assertFalse(dead_thread.is_alive())

        drain_buf = io.StringIO()
        with app_module._OTEL_WARN_COND:
            app_module._OTEL_WARN_QUEUE.clear()
            for idx in range(app_module._OTEL_WARN_MAX_QUEUE):
                app_module._OTEL_WARN_QUEUE.append((drain_buf, f'stuck-{idx}'))
            app_module._OTEL_WARN_PENDING = app_module._OTEL_WARN_MAX_QUEUE
            app_module._OTEL_WARN_THREAD = dead_thread

        with mock.patch('sys.stderr', drain_buf):
            _otel_warn('recovery-trigger')
        _otel_warn_drain(timeout=2.0)
        self.assertEqual(app_module._OTEL_WARN_PENDING, 0)
        self.assertEqual(len(app_module._OTEL_WARN_QUEUE), 0)
        self.assertIn('stuck-0', drain_buf.getvalue())
        self.assertIn(f'stuck-{app_module._OTEL_WARN_MAX_QUEUE - 1}', drain_buf.getvalue())

        # BaseException が Thread.start() で起きてもキュー積込と保留カウンタが汚れないこと
        class _AbortBase(BaseException):
            pass

        with app_module._OTEL_WARN_COND:
            app_module._OTEL_WARN_THREAD = None
        with mock.patch.object(threading.Thread, 'start', side_effect=_AbortBase('abort')):
            with self.assertRaises(_AbortBase):
                _otel_warn('base-exc-msg')
        self.assertEqual(len(app_module._OTEL_WARN_QUEUE), 0)
        self.assertEqual(app_module._OTEL_WARN_PENDING, 0)

        recover_buf = io.StringIO()
        with _capture_stderr(recover_buf):
            _otel_warn('after-base-exc')
        self.assertIn('after-base-exc', recover_buf.getvalue())

    def test_export_stale_release_caps_live_threads_at_max(self):
        import cue_otel as app_module

        wait_until = time.monotonic() + 5.0
        while (app_module._OTEL_EXPORT_IN_FLIGHT or app_module._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
            time.sleep(0.01)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
        self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 0)

        release = threading.Event()
        self.addCleanup(release.set)
        counter_lock = threading.Lock()
        active = 0
        max_active = 0

        def stuck_post(url, body, *, timeout):
            nonlocal active, max_active
            with counter_lock:
                active += 1
                if active > max_active:
                    max_active = active
            try:
                release.wait(timeout=10.0)
            finally:
                with counter_lock:
                    active -= 1
            return None

        url = 'http://127.0.0.1:4318/v1/metrics'
        short_deadline = 0.03
        stale_wait = short_deadline * app_module.OTEL_EXPORT_STALE_DEADLINE_FACTOR + 0.05
        max_live = app_module.OTEL_EXPORT_MAX_LIVE_THREADS

        with mock.patch.object(app_module, '_post_otlp_json', side_effect=stuck_post) as post_mock:
            # 上限までは stale 解放により新規スレッドを起動する
            for idx in range(max_live):
                if idx > 0:
                    time.sleep(stale_wait)
                with _capture_stderr(io.StringIO()):
                    with self.assertRaises(TimeoutError):
                        app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline)
            self.assertEqual(post_mock.call_count, max_live)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, max_live)

            # 上限に達した後は stale 経過後も解放せず skip に倒し、スレッドを増やさない
            for _ in range(3):
                time.sleep(stale_wait)
                err_buf = io.StringIO()
                with _capture_stderr(err_buf):
                    res = app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline)
                self.assertIsNone(res)
            self.assertEqual(post_mock.call_count, max_live)
            self.assertLessEqual(max_active, max_live)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, max_live)

            release.set()
            wait_until = time.monotonic() + 5.0
            while (app_module._OTEL_EXPORT_IN_FLIGHT or app_module._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
                time.sleep(0.01)
            self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 0)

    def test_export_stale_uses_only_prior_deadline_and_handles_non_positive_deadline(self):
        import cue_otel as app_module

        wait_until = time.monotonic() + 5.0
        while (app_module._OTEL_EXPORT_IN_FLIGHT or app_module._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
            time.sleep(0.01)

        release = threading.Event()
        self.addCleanup(release.set)

        def blocking_post(url, body, *, timeout):
            release.wait(timeout=10.0)
            return None

        url = 'http://127.0.0.1:4318/v1/metrics'
        with mock.patch.object(app_module, '_post_otlp_json', side_effect=blocking_post) as post_mock:
            # 1) 先行 deadline=0.02 (stale 閾値=0.2s) に対し、後続が大きな deadline=0.2 でも
            #    呼び出し側との max を取らず先行自身の deadline のみで stale 解放されること
            with self.assertRaises(TimeoutError):
                app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=0.02)
            time.sleep(0.02 * app_module.OTEL_EXPORT_STALE_DEADLINE_FACTOR + 0.05)
            err_stale = io.StringIO()
            with _capture_stderr(err_stale):
                with self.assertRaises(TimeoutError):
                    app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=0.2)
            self.assertEqual(post_mock.call_count, 2)
            self.assertIn('stale', err_stale.getvalue())

            release.set()
            wait_until = time.monotonic() + 5.0
            while (app_module._OTEL_EXPORT_IN_FLIGHT or app_module._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
                time.sleep(0.01)

            # 2) 先行 deadline <= 0 (0.0 / -1.0) の場合に即 stale にならないこと
            for non_pos in (0.0, -1.0):
                release.clear()
                calls_before = post_mock.call_count
                with self.assertRaises(TimeoutError):
                    app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=non_pos)
                time.sleep(0.05)
                err_skip = io.StringIO()
                with _capture_stderr(err_skip):
                    res = app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=non_pos)
                self.assertIsNone(res)
                self.assertEqual(post_mock.call_count, calls_before + 1)
                self.assertIn('OTel export skipped', err_skip.getvalue())
                release.set()
                wait_until = time.monotonic() + 5.0
                while (app_module._OTEL_EXPORT_IN_FLIGHT or app_module._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
                    time.sleep(0.01)

    def test_export_stale_release_warn_base_exception_rolls_back_state(self):
        import cue_otel as app_module

        wait_until = time.monotonic() + 5.0
        while (app_module._OTEL_EXPORT_IN_FLIGHT or app_module._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
            time.sleep(0.01)
        self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
        self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 0)

        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        first_thread = None

        def blocking_post(url, body, *, timeout):
            nonlocal first_thread
            first_thread = threading.current_thread()
            started.set()
            release.wait(timeout=10.0)
            return None

        class _AbortWarn(BaseException):
            pass

        url = 'http://127.0.0.1:4318/v1/metrics'
        short_deadline = 0.03
        stale_wait = short_deadline * app_module.OTEL_EXPORT_STALE_DEADLINE_FACTOR + 0.05

        with mock.patch.object(app_module, '_post_otlp_json', side_effect=blocking_post) as post_mock:
            with self.assertRaises(TimeoutError):
                app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline)
            self.assertTrue(started.wait(timeout=2.0))
            self.assertIsNotNone(first_thread)
            self.assertTrue(app_module._OTEL_EXPORT_IN_FLIGHT)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 1)

            time.sleep(stale_wait)
            with mock.patch.object(app_module, '_otel_warn', side_effect=_AbortWarn('abort warn')) as warn_mock:
                with self.assertRaises(_AbortWarn):
                    app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline)
            warn_mock.assert_called_once()
            self.assertIn('stale', warn_mock.call_args.args[0])
            self.assertEqual(post_mock.call_count, 1)
            self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 1)

            release.set()
            first_thread.join(timeout=2.0)
            self.assertFalse(first_thread.is_alive())
            self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 0)

            self.assertIsNone(app_module._export_otlp_json(url, b'{}', timeout=5.0, deadline=2.0))
            self.assertEqual(post_mock.call_count, 2)
            self.assertFalse(app_module._OTEL_EXPORT_IN_FLIGHT)
            self.assertEqual(app_module._OTEL_EXPORT_LIVE_THREADS, 0)

    def _gauge_series(self, metrics, name):
        self.assertIn(name, metrics)
        gauge = metrics[name]['gauge']
        out = {}
        for dp in gauge['dataPoints']:
            attrs = tuple(sorted(_attrs_dict(dp['attributes']).items()))
            if 'asInt' in dp:
                val = int(dp['asInt'])
            else:
                val = dp['asDouble']
            out[attrs] = val
        return out

    def _expected_cue_tasks(self, checks, counts=None):
        expected = {
            (('check', check), ('lane', lane)): 0
            for check in checks
            for lane in LANES
        }
        for (check, lane), value in (counts or {}).items():
            expected[(('check', check), ('lane', lane))] = value
        return expected

    def _iso_utc_sec(self, epoch):
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace('+00:00', 'Z')

    def _iso_offset_sec(self, epoch, hours):
        return datetime.fromtimestamp(epoch, tz=timezone(timedelta(hours=hours))).isoformat()

    def test_task_gauges_exact_parity_with_collector_fixture(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        Store(self.db)
        ensure_check_schema(self.db)
        self._commit_config('checks = []\n')

        now_epoch = 2_000_000_000
        tasks = [
            ('alpha-old', 'todo', '', self._iso_offset_sec(now_epoch - 500, 9), self._iso_offset_sec(now_epoch - 500, 9), '', ''),
            ('alpha-new', 'todo', '', self._iso_utc_sec(now_epoch - 100), self._iso_utc_sec(now_epoch - 100), '', ''),
            ('alpha-done', 'todo', 'finished', self._iso_utc_sec(now_epoch - 50), self._iso_utc_sec(now_epoch - 50), '', ''),
            ('alpha-claim-old', 'doing', '', self._iso_utc_sec(now_epoch - 800), self._iso_utc_sec(now_epoch - 5), 'worker-a', self._iso_offset_sec(now_epoch - 700, 9)),
            ('alpha-claim-new', 'doing', '', self._iso_utc_sec(now_epoch - 300), self._iso_utc_sec(now_epoch - 200), 'worker-b', self._iso_utc_sec(now_epoch - 200)),
            ('alpha-doing-unclaimed', 'doing', '', self._iso_utc_sec(now_epoch - 150), self._iso_utc_sec(now_epoch - 150), '', ''),
            ('beta-done', 'done', 'ok', self._iso_utc_sec(now_epoch - 400), self._iso_utc_sec(now_epoch - 400), '', ''),
            ('beta-claim', 'doing', '', self._iso_utc_sec(now_epoch - 500), self._iso_utc_sec(now_epoch - 250), 'worker-a', self._iso_utc_sec(now_epoch - 250)),
            ('orphan', 'todo', '', self._iso_utc_sec(now_epoch - 200), self._iso_utc_sec(now_epoch - 200), '', ''),
            ('orphan-claim', 'doing', '', self._iso_utc_sec(now_epoch - 600), self._iso_utc_sec(now_epoch - 400), 'worker-c', self._iso_utc_sec(now_epoch - 400)),
            ('delta-touched', 'todo', '', self._iso_utc_sec(now_epoch - 900), self._iso_utc_sec(now_epoch - 10), '', ''),
        ]
        check_tasks = [
            ('alpha-old', 'alpha', 1),
            ('alpha-new', 'alpha', 0),
            ('alpha-done', 'alpha', 0),
            ('alpha-claim-old', 'alpha', 0),
            ('alpha-claim-new', 'alpha', 0),
            ('alpha-doing-unclaimed', 'alpha', 0),
            ('beta-done', 'beta', 0),
            ('beta-claim', 'beta', 0),
            ('gamma-task', 'gamma', 1),
            ('delta-touched', 'delta', 0),
        ]
        check_runs = [
            ('alpha', self._iso_offset_sec(now_epoch - 3600, 9), 0, 'ok_silent'),
            ('alpha', self._iso_utc_sec(now_epoch - 60), 0, 'ok_silent'),
            ('beta', self._iso_utc_sec(now_epoch - 7200), 0, 'ok_silent'),
        ]
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO tasks (id, title, lane, result, created_at, updated_at, claimed_by, claimed_at) "
                "VALUES (?, 't', ?, ?, ?, ?, ?, ?)",
                tasks,
            )
            conn.executemany(
                "INSERT INTO check_tasks (task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                "VALUES (?, ?, 'event', '', 's1', ?, '2026-01-01T00:00:00Z')",
                check_tasks,
            )
            conn.executemany(
                "INSERT INTO check_runs (tick_id, check_name, started_at, finished_at, exit_code, outcome) "
                "VALUES (1, ?, ?, ?, ?, ?)",
                [(name, fin, fin, code, outcome) for name, fin, code, outcome in check_runs],
            )

        # Direct _collect_cue_task_gauges check matches cue_collector.py verbatim (including orphan needs_wake=1)
        with _check_readonly_db(self.db) as conn:
            conn.execute('BEGIN')
            direct = _collect_cue_task_gauges(conn, now_epoch)
        self.assertEqual(direct['check_tasks_unnotified'], 2)

        # End-to-end run_check_tick with wake_enabled=False preserves alpha-old needs_wake=1,
        # while run_wake_pass recovery clears orphan gamma-task (not in tasks) to 0 -> unnotified=1.
        clock = _FakeClock(wall=float(now_epoch), mono=100.0)
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
            body, rc = run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                wake_enabled=False,
            )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(len(server.requests), 1)
        metrics = _metrics_by_name(server.requests[0]['body'])

        self.assertEqual(
            self._gauge_series(metrics, 'cue_tasks'),
            self._expected_cue_tasks(
                ('alpha', 'beta', 'delta', 'gamma', 'none'),
                {
                    ('alpha', 'todo'): 3,
                    ('alpha', 'doing'): 3,
                    ('beta', 'done'): 1,
                    ('beta', 'doing'): 1,
                    ('delta', 'todo'): 1,
                    ('none', 'todo'): 1,
                    ('none', 'doing'): 1,
                },
            ),
        )
        self.assertEqual(
            self._gauge_series(metrics, 'cue_tasks_claimed'),
            {
                (('check', 'alpha'),): 2,
                (('check', 'beta'),): 1,
                (('check', 'delta'),): 0,
                (('check', 'gamma'),): 0,
                (('check', 'none'),): 1,
            },
        )
        self.assertEqual(
            self._gauge_series(metrics, 'cue_tasks_claimed_by'),
            {
                (('claimed_by', 'worker-a'),): 2,
                (('claimed_by', 'worker-b'),): 1,
                (('claimed_by', 'worker-c'),): 1,
            },
        )
        self.assertEqual(
            self._gauge_series(metrics, 'cue_task_oldest_claim_age_seconds'),
            {
                (('check', 'alpha'),): 700,
                (('check', 'beta'),): 250,
                (('check', 'delta'),): 0,
                (('check', 'gamma'),): 0,
                (('check', 'none'),): 400,
            },
        )
        self.assertEqual(
            self._gauge_series(metrics, 'cue_tasks_unprocessed'),
            {
                (('check', 'alpha'),): 2,
                (('check', 'beta'),): 0,
                (('check', 'delta'),): 1,
                (('check', 'gamma'),): 0,
                (('check', 'none'),): 1,
            },
        )
        self.assertEqual(
            self._gauge_series(metrics, 'cue_tasks_todo'),
            {
                (('check', 'alpha'),): 3,
                (('check', 'beta'),): 0,
                (('check', 'delta'),): 1,
                (('check', 'gamma'),): 0,
                (('check', 'none'),): 1,
            },
        )
        self.assertEqual(
            self._gauge_series(metrics, 'cue_task_oldest_unprocessed_age_seconds'),
            {
                (('check', 'alpha'),): 500,
                (('check', 'beta'),): 0,
                (('check', 'delta'),): 10,
                (('check', 'gamma'),): 0,
                (('check', 'none'),): 200,
            },
        )
        self.assertEqual(self._gauge_series(metrics, 'cue_task_oldest_todo_age_seconds'), {(): 900})
        self.assertEqual(self._gauge_series(metrics, 'cue_check_tasks_unnotified'), {(): 1})
        self.assertEqual(
            self._gauge_series(metrics, 'cue_check_last_run_age_seconds'),
            {
                (('check', 'alpha'),): 60,
                (('check', 'beta'),): 7200,
            },
        )

    def test_task_gauges_boundary_empty_and_zero_tasks(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        Store(self.db)
        ensure_check_schema(self.db)
        self._commit_config('checks = []\n')

        now_epoch = 2_000_000_000
        clock = _FakeClock(wall=float(now_epoch), mono=100.0)

        # 1) Completely empty DB (0 tasks, 0 check_tasks, 0 check_runs)
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
            body, rc = run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                deliver_fn=lambda c, t: True,
            )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        empty_metrics = _metrics_by_name(server.requests[-1]['body'])
        self.assertEqual(self._gauge_series(empty_metrics, 'cue_task_oldest_todo_age_seconds'), {(): 0})
        self.assertEqual(self._gauge_series(empty_metrics, 'cue_check_tasks_unnotified'), {(): 0})
        for absent in (
            'cue_tasks',
            'cue_tasks_claimed',
            'cue_tasks_claimed_by',
            'cue_tasks_unprocessed',
            'cue_tasks_todo',
            'cue_task_oldest_claim_age_seconds',
            'cue_task_oldest_unprocessed_age_seconds',
            'cue_check_last_run_age_seconds',
        ):
            self.assertNotIn(absent, empty_metrics)

        # 2) Only a done task (no unprocessed/todo/claimed), an unparseable run, and a claimed task with empty claimed_at
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks (id, title, lane, result, created_at, updated_at, claimed_by, claimed_at) "
                "VALUES ('done-1', 't', 'done', 'ok', ?, ?, '', '')",
                (self._iso_utc_sec(now_epoch - 10), self._iso_utc_sec(now_epoch - 10)),
            )
            conn.execute(
                "INSERT INTO check_tasks (task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                "VALUES ('done-1', 'alpha', 'event', '', 's1', 0, ?)",
                (self._iso_utc_sec(now_epoch - 10),),
            )
            conn.execute(
                "INSERT INTO tasks (id, title, lane, result, created_at, updated_at, claimed_by, claimed_at) "
                "VALUES ('claim-no-ts', 't', 'doing', '', ?, ?, 'worker-z', '')",
                (self._iso_utc_sec(now_epoch - 5), self._iso_utc_sec(now_epoch - 5)),
            )
            conn.execute(
                "INSERT INTO check_tasks (task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                "VALUES ('claim-no-ts', 'beta', 'event', '', 's1', 0, ?)",
                (self._iso_utc_sec(now_epoch - 5),),
            )
            conn.execute(
                "INSERT INTO check_runs (tick_id, check_name, started_at, finished_at, exit_code, outcome) "
                "VALUES (1, 'alpha', 'not-a-timestamp', 'not-a-timestamp', 0, 'ok_silent')"
            )

        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
            body2, rc2 = run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                deliver_fn=lambda c, t: True,
            )
        self.assertEqual((rc2, body2['status']), (0, 'ok'))
        m2 = _metrics_by_name(server.requests[-1]['body'])
        self.assertEqual(self._gauge_series(m2, 'cue_task_oldest_todo_age_seconds'), {(): 0})
        self.assertEqual(self._gauge_series(m2, 'cue_tasks_unprocessed'), {(('check', 'alpha'),): 0, (('check', 'beta'),): 0})
        self.assertEqual(self._gauge_series(m2, 'cue_task_oldest_unprocessed_age_seconds'), {(('check', 'alpha'),): 0, (('check', 'beta'),): 0})
        self.assertEqual(self._gauge_series(m2, 'cue_tasks_claimed'), {(('check', 'alpha'),): 0, (('check', 'beta'),): 1})
        self.assertEqual(self._gauge_series(m2, 'cue_task_oldest_claim_age_seconds'), {(('check', 'alpha'),): 0, (('check', 'beta'),): 0})
        self.assertNotIn('cue_check_last_run_age_seconds', m2)

    def test_task_gauges_fail_closed_when_tables_missing_or_readonly_error_without_stopping_tick(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        self._commit_config(
            '[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 1\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        clock = _FakeClock()

        # 1) DB missing tasks table (e.g. skipped tick against a check-only DB):
        #    must NOT emit bogus 0 gauges, while still sending cue.tick.runs and returning rc=0.
        partial_db = self.register_db(self.root / 'partial.sqlite3')
        with contextlib.closing(sqlite3.connect(partial_db)) as conn, conn:
            conn.executescript(
                '''
                CREATE TABLE check_ticks (
                    id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
                    status TEXT NOT NULL, wake_failed INTEGER NOT NULL DEFAULT 0,
                    unnotified_tasks INTEGER NOT NULL DEFAULT 0, checks_deferred INTEGER,
                    wake_disabled INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE check_tasks (task_id TEXT PRIMARY KEY, check_name TEXT NOT NULL, needs_wake INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE check_runs (check_name TEXT NOT NULL, finished_at TEXT NOT NULL);
                '''
            )
        lock_file = check_lock_path(partial_db)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        held_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
                body, rc = run_check_tick(
                    partial_db, self.config,
                    now_fn=clock.now, mono_fn=clock.monotonic,
                )
        finally:
            os.close(held_fd)
        self.assertEqual((rc, body['status']), (0, 'skipped'))
        m1 = _metrics_by_name(server.requests[-1]['body'])
        self.assertIn('cue.tick.runs', m1)
        self.assertNotIn('cue_task_oldest_todo_age_seconds', m1)
        self.assertNotIn('cue_check_tasks_unnotified', m1)

        # 2) DB error during gauge collection: warns, does NOT emit bogus gauges, tick still succeeds
        Store(self.db)
        ensure_check_schema(self.db)
        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}), \
                mock.patch('cue_gauges._collect_cue_task_gauges', side_effect=sqlite3.OperationalError('db locked')), \
                _capture_stderr(err_buf):
            body2, rc2 = run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                deliver_fn=lambda c, t: True,
            )
        self.assertEqual((rc2, body2['status']), (0, 'ok'))
        self.assertIn('failed to collect Cue task gauges', err_buf.getvalue())
        m2 = _metrics_by_name(server.requests[-1]['body'])
        self.assertIn('cue.tick.runs', m2)
        self.assertNotIn('cue_task_oldest_todo_age_seconds', m2)

    def test_task_gauges_batch_record_gauge_and_payload_format(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        batch = _OTelMetricsBatch({'url': server.endpoint + '/v1/metrics', 'service_name': 'cue-g'})
        err_buf = io.StringIO()
        with _capture_stderr(err_buf):
            batch.record_gauge('cue_tasks', 2, {'check': 'a', 'lane': 'todo'})
            batch.record_gauge('cue_tasks', 5, {'check': 'a', 'lane': 'todo'})
            batch.record_gauge('cue_float_gauge', 1.5, {'k': 'v'})
            batch.record_gauge('cue_bad_nan', float('nan'))
            batch.record_gauge('cue_bad_bool', True)
            batch.flush()
        self.assertIn('boolean value is not valid', err_buf.getvalue())
        self.assertEqual(len(server.requests), 1)
        metrics = _metrics_by_name(server.requests[0]['body'])
        self.assertEqual(set(metrics), {'cue_tasks', 'cue_float_gauge'})
        dp_int = metrics['cue_tasks']['gauge']['dataPoints'][0]
        self.assertEqual(dp_int['asInt'], '5')
        self.assertNotIn('asDouble', dp_int)
        dp_flt = metrics['cue_float_gauge']['gauge']['dataPoints'][0]
        self.assertEqual(dp_flt['asDouble'], 1.5)
        self.assertNotIn('asInt', dp_flt)

    def _find_or_build_adapter(self):
        cargo = shutil.which('cargo') or str(Path.home() / '.cargo' / 'bin' / 'cargo')
        if Path(cargo).is_file() and os.access(cargo, os.X_OK):
            build = subprocess.run(
                [cargo, 'build', '--manifest-path', str(ROOT / 'core-rs' / 'Cargo.toml'),
                 '-p', 'cue-core-adapter', '--locked', '--message-format=json'],
                capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            for line in build.stdout.splitlines():
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                target = msg.get('target') or {}
                if msg.get('reason') == 'compiler-artifact' and target.get('name') == 'cue-core-adapter' and 'bin' in (target.get('kind') or ()) and msg.get('executable'):
                    return Path(msg['executable'])
        for cand in (ROOT / 'core-rs' / 'target' / 'release' / 'cue-core-adapter', ROOT / 'cue-core-adapter', ROOT / 'core-rs' / 'target' / 'debug' / 'cue-core-adapter'):
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
        if not os.environ.get('CI'):
            self.skipTest('cue-core-adapter binary and cargo are unavailable')
        self.fail('cue-core-adapter binary and cargo are unavailable')

    def test_task_gauges_coalesce_none_check_and_untagged_tasks(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        self._commit_config('checks = []\n')
        now_epoch = 2_000_000_000
        clock = _FakeClock(wall=float(now_epoch), mono=100.0)

        def _collect_case(name, task_rows, check_task_rows):
            db = self.register_db(self.root / f'{name}.sqlite3')
            Store(db)
            ensure_check_schema(db)
            with contextlib.closing(sqlite3.connect(db)) as conn, conn:
                conn.executemany(
                    "INSERT INTO tasks (id, title, lane, result, created_at, updated_at, claimed_by, claimed_at) "
                    "VALUES (?, 't', ?, ?, ?, ?, ?, ?)",
                    task_rows,
                )
                conn.executemany(
                    "INSERT INTO check_tasks (task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                    "VALUES (?, ?, 'event', '', 's1', 0, ?)",
                    check_task_rows,
                )
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
                body, rc = run_check_tick(
                    db, self.config,
                    now_fn=clock.now, mono_fn=clock.monotonic,
                    wake_enabled=False,
                )
            self.assertEqual((rc, body['status']), (0, 'ok'))
            return _metrics_by_name(server.requests[-1]['body'])

        # 1) Boundary: only check_name='none' tasks (no untagged tasks)
        m_none_only = _collect_case(
            'none-only',
            [
                ('n-todo-1', 'todo', '', self._iso_utc_sec(now_epoch - 300), self._iso_utc_sec(now_epoch - 300), '', ''),
                ('n-todo-done', 'todo', 'ok', self._iso_utc_sec(now_epoch - 100), self._iso_utc_sec(now_epoch - 100), '', ''),
                ('n-claim-1', 'doing', '', self._iso_utc_sec(now_epoch - 200), self._iso_utc_sec(now_epoch - 200), 'w1', self._iso_utc_sec(now_epoch - 200)),
            ],
            [
                ('n-todo-1', 'none', self._iso_utc_sec(now_epoch - 300)),
                ('n-todo-done', 'none', self._iso_utc_sec(now_epoch - 100)),
                ('n-claim-1', 'none', self._iso_utc_sec(now_epoch - 200)),
            ],
        )
        self.assertEqual(
            self._gauge_series(m_none_only, 'cue_tasks'),
            self._expected_cue_tasks(('none',), {('none', 'todo'): 2, ('none', 'doing'): 1}),
        )
        self.assertEqual(self._gauge_series(m_none_only, 'cue_tasks_claimed'), {(('check', 'none'),): 1})
        self.assertEqual(self._gauge_series(m_none_only, 'cue_tasks_unprocessed'), {(('check', 'none'),): 1})
        self.assertEqual(self._gauge_series(m_none_only, 'cue_tasks_todo'), {(('check', 'none'),): 2})

        # 2) Boundary: only untagged tasks (no check_tasks rows)
        m_untagged_only = _collect_case(
            'untagged-only',
            [
                ('u-todo-1', 'todo', '', self._iso_utc_sec(now_epoch - 250), self._iso_utc_sec(now_epoch - 250), '', ''),
                ('u-claim-1', 'doing', '', self._iso_utc_sec(now_epoch - 150), self._iso_utc_sec(now_epoch - 150), 'w1', self._iso_utc_sec(now_epoch - 150)),
            ],
            [],
        )
        self.assertEqual(
            self._gauge_series(m_untagged_only, 'cue_tasks'),
            self._expected_cue_tasks(('none',), {('none', 'todo'): 1, ('none', 'doing'): 1}),
        )
        self.assertEqual(self._gauge_series(m_untagged_only, 'cue_tasks_claimed'), {(('check', 'none'),): 1})
        self.assertEqual(self._gauge_series(m_untagged_only, 'cue_tasks_unprocessed'), {(('check', 'none'),): 1})
        self.assertEqual(self._gauge_series(m_untagged_only, 'cue_tasks_todo'), {(('check', 'none'),): 1})

        # 3) Coexistence: check_name='none' and untagged tasks in the same lanes must merge into single 'none' series
        m_both = _collect_case(
            'coexist',
            [
                ('u-todo-1', 'todo', '', self._iso_utc_sec(now_epoch - 500), self._iso_utc_sec(now_epoch - 500), '', ''),
                ('n-todo-1', 'todo', '', self._iso_utc_sec(now_epoch - 200), self._iso_utc_sec(now_epoch - 200), '', ''),
                ('n-todo-done', 'todo', 'ok', self._iso_utc_sec(now_epoch - 100), self._iso_utc_sec(now_epoch - 100), '', ''),
                ('u-claim-1', 'doing', '', self._iso_utc_sec(now_epoch - 400), self._iso_utc_sec(now_epoch - 400), 'w1', self._iso_utc_sec(now_epoch - 400)),
                ('n-claim-1', 'doing', '', self._iso_utc_sec(now_epoch - 150), self._iso_utc_sec(now_epoch - 150), 'w2', self._iso_utc_sec(now_epoch - 150)),
            ],
            [
                ('n-todo-1', 'none', self._iso_utc_sec(now_epoch - 200)),
                ('n-todo-done', 'none', self._iso_utc_sec(now_epoch - 100)),
                ('n-claim-1', 'none', self._iso_utc_sec(now_epoch - 150)),
            ],
        )
        self.assertEqual(
            self._gauge_series(m_both, 'cue_tasks'),
            self._expected_cue_tasks(('none',), {('none', 'todo'): 3, ('none', 'doing'): 2}),
        )
        self.assertEqual(self._gauge_series(m_both, 'cue_tasks_claimed'), {(('check', 'none'),): 2})
        self.assertEqual(self._gauge_series(m_both, 'cue_tasks_unprocessed'), {(('check', 'none'),): 2})
        self.assertEqual(self._gauge_series(m_both, 'cue_tasks_todo'), {(('check', 'none'),): 3})
        self.assertEqual(self._gauge_series(m_both, 'cue_task_oldest_claim_age_seconds'), {(('check', 'none'),): 400})
        self.assertEqual(self._gauge_series(m_both, 'cue_task_oldest_unprocessed_age_seconds'), {(('check', 'none'),): 500})
        self.assertEqual(self._gauge_series(m_both, 'cue_task_oldest_todo_age_seconds'), {(): 500})

    def test_task_gauges_zero_fill_cue_tasks_and_claimed_by(self):
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)
        Store(self.db)
        ensure_check_schema(self.db)
        self._commit_config('checks = []\n')

        now_epoch = 2_000_000_000
        clock = _FakeClock(wall=float(now_epoch), mono=100.0)

        def _tick():
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
                body, rc = run_check_tick(
                    self.db, self.config,
                    now_fn=clock.now, mono_fn=clock.monotonic,
                    wake_enabled=False,
                )
            self.assertEqual((rc, body['status']), (0, 'ok'))
            return _metrics_by_name(server.requests[-1]['body'])

        # 1) Boundary: 0 tasks with a known check in check_runs emits check_names x LANES zeros only (no 'none')
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO check_runs (tick_id, check_name, started_at, finished_at, exit_code, outcome) "
                "VALUES (1, 'alpha', ?, ?, 0, 'ok_silent')",
                (self._iso_utc_sec(now_epoch - 60), self._iso_utc_sec(now_epoch - 60)),
            )
        m_zero_tasks = _tick()
        self.assertEqual(self._gauge_series(m_zero_tasks, 'cue_tasks'), self._expected_cue_tasks(('alpha',)))
        self.assertNotIn('cue_tasks_claimed_by', m_zero_tasks)

        # 2) Snapshot with todo-only check ('alpha') and claimed doing task ('beta' by 'worker-1')
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO tasks (id, title, lane, result, created_at, updated_at, claimed_by, claimed_at) "
                "VALUES (?, 't', ?, '', ?, ?, ?, ?)",
                [
                    ('t-alpha-todo', 'todo', self._iso_utc_sec(now_epoch - 300), self._iso_utc_sec(now_epoch - 300), '', ''),
                    ('t-beta-claim', 'doing', self._iso_utc_sec(now_epoch - 200), self._iso_utc_sec(now_epoch - 200), 'worker-1', self._iso_utc_sec(now_epoch - 200)),
                ],
            )
            conn.executemany(
                "INSERT INTO check_tasks (task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                "VALUES (?, ?, 'event', '', 's1', 0, ?)",
                [
                    ('t-alpha-todo', 'alpha', self._iso_utc_sec(now_epoch - 300)),
                    ('t-beta-claim', 'beta', self._iso_utc_sec(now_epoch - 200)),
                ],
            )
        m_active = _tick()
        self.assertEqual(
            self._gauge_series(m_active, 'cue_tasks'),
            self._expected_cue_tasks(('alpha', 'beta'), {('alpha', 'todo'): 1, ('beta', 'doing'): 1}),
        )
        self.assertEqual(self._gauge_series(m_active, 'cue_tasks_claimed_by'), {(('claimed_by', 'worker-1'),): 1})

        # 3) worker-1 stops claiming via reconcile_lane (DI-3 clears claimed_by/claimed_at on non-doing),
        #    another legacy/malformed done row retains claimed_by='worker-done',
        #    and worker-2 actively claims a task -> worker-done emits 0 while worker-2 emits 1
        store = Store(self.db)
        store.reconcile_lane('t-beta-claim', 'human_action', machine='stopped')
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO tasks (id, title, lane, result, created_at, updated_at, claimed_by, claimed_at) "
                "VALUES (?, 't', ?, ?, ?, ?, ?, ?)",
                [
                    ('t-beta-done', 'done', 'ok', self._iso_utc_sec(now_epoch - 150), self._iso_utc_sec(now_epoch - 150), 'worker-done', ''),
                    ('t-beta-claim-2', 'doing', '', self._iso_utc_sec(now_epoch - 100), self._iso_utc_sec(now_epoch - 100), 'worker-2', self._iso_utc_sec(now_epoch - 100)),
                ],
            )
            conn.executemany(
                "INSERT INTO check_tasks (task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                "VALUES (?, 'beta', 'event', '', 's1', 0, ?)",
                [
                    ('t-beta-done', self._iso_utc_sec(now_epoch - 150)),
                    ('t-beta-claim-2', self._iso_utc_sec(now_epoch - 100)),
                ],
            )
        m_released = _tick()
        self.assertEqual(
            self._gauge_series(m_released, 'cue_tasks'),
            self._expected_cue_tasks(
                ('alpha', 'beta'),
                {('alpha', 'todo'): 1, ('beta', 'human_action'): 1, ('beta', 'done'): 1, ('beta', 'doing'): 1},
            ),
        )
        self.assertEqual(
            self._gauge_series(m_released, 'cue_tasks_claimed_by'),
            {
                (('claimed_by', 'worker-done'),): 0,
                (('claimed_by', 'worker-2'),): 1,
            },
        )

        # 4) All claimants stop claiming via reconcile_lane -> legacy non-doing claimant still emits 0
        store.reconcile_lane('t-beta-claim-2', 'worker', machine='handoff')
        m_all_idle = _tick()
        self.assertEqual(
            self._gauge_series(m_all_idle, 'cue_tasks_claimed_by'),
            {
                (('claimed_by', 'worker-done'),): 0,
            },
        )

    def test_find_or_build_adapter_skips_only_outside_ci_and_fails_on_ci_or_build_error(self):
        mod = sys.modules[self.__class__.__module__]
        missing_root = self.root / 'no-root'
        missing_home = self.root / 'no-home'

        with mock.patch.object(mod, 'ROOT', missing_root), \
                mock.patch.object(Path, 'home', return_value=missing_home), \
                mock.patch('shutil.which', return_value=None):
            # Unset CI -> SkipTest
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop('CI', None)
                with self.assertRaises(unittest.SkipTest):
                    self._find_or_build_adapter()

            # Empty CI -> SkipTest
            with mock.patch.dict(os.environ, {'CI': ''}):
                with self.assertRaises(unittest.SkipTest):
                    self._find_or_build_adapter()

            # Non-empty CI -> fail-closed AssertionError
            with mock.patch.dict(os.environ, {'CI': 'true'}):
                with self.assertRaises(AssertionError):
                    self._find_or_build_adapter()

        # Cargo exists but build fails -> assertEqual fails even when CI is unset
        fake_cargo = self.root / 'bin' / 'cargo'
        _write_exec(fake_cargo, '#!/bin/sh\necho "build error" >&2\nexit 1\n')
        with mock.patch('shutil.which', return_value=str(fake_cargo)), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CI', None)
            with self.assertRaises(AssertionError):
                self._find_or_build_adapter()

    def test_task_gauges_with_and_without_legacy_core_engine_emit_identical_values(self):
        adapter_bin = self._find_or_build_adapter()
        server = _RecordingOTLPServer()
        self.addCleanup(server.close)

        results = {}
        for label, header in (
            ('absent', ''),
            (
                'legacy',
                '[core_engine]\nc1 = "python"\nc2 = "python"\nc3 = "python"\n'
                'c4_c8 = "python"\nc10 = "python"\nc11 = "python"\nc12 = "python"\n\n',
            ),
        ):
            repo = self.root / f'repo-{label}'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            _git(repo, 'config', 'user.email', 'test@example.com')
            _git(repo, 'config', 'user.name', 'Test User')
            _write_exec(repo / 'scripts' / 'fired.sh', '#!/bin/sh\nprintf \'{"key":"k1","title":"Ev","body":"b"}\\n\'\n')
            _write_exec(repo / 'scripts' / 'ok.sh', '#!/bin/sh\nexit 0\n')
            cfg = repo / 'checks.toml'
            cfg.write_text(
                f'{header}'
                '[task_stagnation]\nenabled = true\nthreshold_seconds = 3600\n\n'
                '[[checks]]\nname = "c_fired"\ninterval = 60\ncommand = "scripts/fired.sh"\ntimeout = 5\nskill = "s1"\n'
                '[[checks]]\nname = "c_ok"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 5\nskill = "s1"\n',
                encoding='utf-8',
            )
            _git(repo, 'add', '.')
            _git(repo, 'commit', '-m', 'init')

            db = self.register_db(self.root / f'db-{label}.sqlite3')
            Store(db)
            ensure_check_schema(db)
            now_epoch = 2_000_000_000
            with contextlib.closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(
                    "INSERT INTO tasks (id, title, lane, result, created_at, updated_at, claimed_by, claimed_at) "
                    "VALUES ('claimed-1', 't', 'doing', '', ?, ?, 'worker-1', ?)",
                    (self._iso_utc_sec(now_epoch - 400), self._iso_utc_sec(now_epoch - 300), self._iso_utc_sec(now_epoch - 300)),
                )
                conn.execute(
                    "INSERT INTO check_tasks (task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                    "VALUES ('claimed-1', 'c_ok', 'event', 'k0', 's1', 0, ?)",
                    (self._iso_utc_sec(now_epoch - 400),),
                )

            clock = _FakeClock(wall=float(now_epoch), mono=100.0)
            env_patch = {
                'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint,
                'DECISION_INBOX_CORE_ADAPTER': str(adapter_bin),
            }
            with mock.patch.dict(os.environ, env_patch):
                body, rc = run_check_tick(
                    db, cfg,
                    now_fn=clock.now, mono_fn=clock.monotonic,
                    deliver_fn=lambda c, t: True,
                )
            self.assertEqual((rc, body['status']), (0, 'ok'))
            metrics = _metrics_by_name(server.requests[-1]['body'])
            gauge_names = (
                'cue_tasks', 'cue_tasks_claimed', 'cue_tasks_claimed_by',
                'cue_tasks_unprocessed', 'cue_tasks_todo',
                'cue_task_oldest_claim_age_seconds', 'cue_task_oldest_unprocessed_age_seconds',
                'cue_task_oldest_todo_age_seconds', 'cue_check_tasks_unnotified',
                'cue_check_last_run_age_seconds',
            )
            results[label] = {g: self._gauge_series(metrics, g) for g in gauge_names}

        self.assertEqual(results['absent'], results['legacy'])
        self.assertEqual(results['legacy']['cue_tasks_claimed_by'], {(('claimed_by', 'worker-1'),): 1})
        self.assertEqual(results['legacy']['cue_tasks_unprocessed'], {(('check', 'c_fired'),): 1, (('check', 'c_ok'),): 0})

    def test_app_facade_tracks_cue_otel_state_transitions(self):
        import app
        import cue_otel

        # 1) _otel_warn の worker 起動/再利用と pending 増減が app facade 越しに見えること
        _otel_warn_drain()
        self.assertEqual(app._OTEL_WARN_PENDING, 0)

        worker_before = cue_otel._OTEL_WARN_THREAD
        sentinel = object()
        with mock.patch.object(cue_otel, '_OTEL_WARN_THREAD', sentinel):
            self.assertIs(app._OTEL_WARN_THREAD, sentinel)
        self.assertIs(app._OTEL_WARN_THREAD, worker_before)

        warn_started = threading.Event()
        warn_release = threading.Event()
        self.addCleanup(warn_release.set)
        self.addCleanup(_otel_warn_drain)

        def blocking_warn_write(stream, message):
            warn_started.set()
            warn_release.wait(timeout=10.0)

        with mock.patch.object(cue_otel, '_write_otel_warn', side_effect=blocking_warn_write):
            _otel_warn('facade-warn-worker-check')
            self.assertTrue(warn_started.wait(timeout=2.0))
            self.assertIsNotNone(app._OTEL_WARN_THREAD)
            if worker_before is not None and worker_before.is_alive():
                self.assertIs(app._OTEL_WARN_THREAD, worker_before)
            else:
                self.assertIsNot(app._OTEL_WARN_THREAD, worker_before)
            self.assertIs(app._OTEL_WARN_THREAD, cue_otel._OTEL_WARN_THREAD)
            self.assertEqual(app._OTEL_WARN_PENDING, 1)
            from app import _OTEL_WARN_THREAD as imported_warn_thread
            self.assertIs(imported_warn_thread, cue_otel._OTEL_WARN_THREAD)
            warn_release.set()
            _otel_warn_drain(timeout=2.0)

        self.assertEqual(app._OTEL_WARN_PENDING, 0)

        # 2) _export_otlp_json の状態遷移 (6 変数すべて) が app facade と from app import に追随すること
        wait_until = time.monotonic() + 5.0
        while (cue_otel._OTEL_EXPORT_IN_FLIGHT or cue_otel._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
            time.sleep(0.01)
        self.assertFalse(app._OTEL_EXPORT_IN_FLIGHT)
        self.assertEqual(app._OTEL_EXPORT_LIVE_THREADS, 0)

        gen_before = cue_otel._OTEL_EXPORT_GENERATION
        self.assertEqual(app._OTEL_EXPORT_GENERATION, gen_before)

        export_started = threading.Event()
        export_release = threading.Event()
        self.addCleanup(export_release.set)

        def blocking_post(url, body, *, timeout):
            export_started.set()
            export_release.wait(timeout=10.0)
            return None

        url = 'http://127.0.0.1:4318/v1/metrics'
        short_deadline = 0.05
        with mock.patch.object(cue_otel, '_post_otlp_json', side_effect=blocking_post):
            with self.assertRaises(TimeoutError):
                cue_otel._export_otlp_json(url, b'{}', timeout=5.0, deadline=short_deadline)
            self.assertTrue(export_started.wait(timeout=2.0))

            self.assertTrue(app._OTEL_EXPORT_IN_FLIGHT)
            self.assertEqual(app._OTEL_EXPORT_LIVE_THREADS, 1)
            self.assertEqual(app._OTEL_EXPORT_GENERATION, gen_before + 1)
            self.assertEqual(app._OTEL_EXPORT_DEADLINE, short_deadline)
            self.assertIsNotNone(app._OTEL_EXPORT_STARTED_AT)
            self.assertEqual(app._OTEL_EXPORT_STARTED_AT, cue_otel._OTEL_EXPORT_STARTED_AT)
            self.assertEqual(app._OTEL_EXPORT_SKIPPED, 0)

            with _capture_stderr(io.StringIO()):
                self.assertIsNone(cue_otel._export_otlp_json(url, b'{}', timeout=5.0, deadline=5.0))
            self.assertEqual(app._OTEL_EXPORT_SKIPPED, 1)

            from app import (
                _OTEL_EXPORT_DEADLINE as imported_deadline,
                _OTEL_EXPORT_GENERATION as imported_generation,
                _OTEL_EXPORT_IN_FLIGHT as imported_in_flight,
                _OTEL_EXPORT_LIVE_THREADS as imported_live_threads,
                _OTEL_EXPORT_SKIPPED as imported_skipped,
                _OTEL_EXPORT_STARTED_AT as imported_started_at,
            )
            self.assertTrue(imported_in_flight)
            self.assertEqual(imported_live_threads, 1)
            self.assertEqual(imported_generation, gen_before + 1)
            self.assertEqual(imported_deadline, short_deadline)
            self.assertEqual(imported_started_at, cue_otel._OTEL_EXPORT_STARTED_AT)
            self.assertEqual(imported_skipped, 1)

            export_release.set()
            wait_until = time.monotonic() + 5.0
            while (cue_otel._OTEL_EXPORT_IN_FLIGHT or cue_otel._OTEL_EXPORT_LIVE_THREADS) and time.monotonic() < wait_until:
                time.sleep(0.01)

        self.assertFalse(app._OTEL_EXPORT_IN_FLIGHT)
        self.assertEqual(app._OTEL_EXPORT_LIVE_THREADS, 0)

    def test_app_facade_forwarding_boundary_and_direct_reexports(self):
        import app
        import cue_otel

        forwarded_names = (
            '_OTEL_WARN_THREAD',
            '_OTEL_WARN_PENDING',
            '_OTEL_EXPORT_IN_FLIGHT',
            '_OTEL_EXPORT_SKIPPED',
            '_OTEL_EXPORT_STARTED_AT',
            '_OTEL_EXPORT_DEADLINE',
            '_OTEL_EXPORT_GENERATION',
            '_OTEL_EXPORT_LIVE_THREADS',
        )
        app_globals = set(vars(app))
        for name in forwarded_names:
            self.assertNotIn(name, app_globals)
            sentinel = object()
            with mock.patch.object(cue_otel, name, sentinel):
                self.assertIs(getattr(app, name), sentinel)

        # from app import <name> 形式でも __getattr__ 経由で現在値を取得できること
        with mock.patch.object(cue_otel, '_OTEL_WARN_PENDING', 42):
            from app import _OTEL_WARN_PENDING as imported_pending
            self.assertEqual(imported_pending, 42)

        # 再代入されない共有オブジェクト・定数・関数・クラスは直接 import のまま
        direct_names = (
            '_OTEL_WARN_QUEUE',
            '_OTEL_WARN_COND',
            '_OTEL_EXPORT_LOCK',
            '_OTEL_WARN_MAX_QUEUE',
            'OTEL_EXPORT_DEADLINE_SEC',
            '_otel_warn',
            '_OTelMetricsBatch',
        )
        for name in direct_names:
            self.assertIn(name, app_globals)
            self.assertIs(getattr(app, name), getattr(cue_otel, name))

        # 存在しない属性・転送対象外の cue_otel 属性は fail-closed に AttributeError になること
        with self.assertRaises(AttributeError):
            _ = app._NONEXISTENT_OTEL_ATTR
        with self.assertRaises(ImportError):
            from app import _NONEXISTENT_OTEL_ATTR  # noqa: F401
        with mock.patch.object(cue_otel, '_UNEXPORTED_OTEL_STATE', 'secret', create=True):
            with self.assertRaises(AttributeError):
                _ = app._UNEXPORTED_OTEL_STATE

    def test_app_facade_reexports_cue_gauges_identically_and_avoids_app_import(self):
        import ast
        import app
        import cue_gauges

        exported_names = (
            'CUE_GAUGE_REQUIRED_TABLES',
            '_cue_age_from_epoch',
            '_collect_cue_check_bucket',
            '_collect_cue_task_gauges',
            '_record_cue_task_gauges',
        )
        app_globals = set(vars(app))
        for name in exported_names:
            self.assertIn(name, app_globals)
            self.assertIs(getattr(app, name), getattr(cue_gauges, name))

        from app import (
            CUE_GAUGE_REQUIRED_TABLES as facade_tables,
            _collect_cue_check_bucket as facade_bucket,
            _collect_cue_task_gauges as facade_collect,
            _cue_age_from_epoch as facade_age,
            _record_cue_task_gauges as facade_record,
        )
        self.assertIs(facade_tables, cue_gauges.CUE_GAUGE_REQUIRED_TABLES)
        self.assertIs(facade_age, cue_gauges._cue_age_from_epoch)
        self.assertIs(facade_bucket, cue_gauges._collect_cue_check_bucket)
        self.assertIs(facade_collect, cue_gauges._collect_cue_task_gauges)
        self.assertIs(facade_record, cue_gauges._record_cue_task_gauges)

        # cue_gauges must not import app (avoid circular imports); verify both AST and standalone import.
        tree = ast.parse((ROOT / 'cue_gauges.py').read_text(encoding='utf-8'))
        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split('.')[0])
        self.assertNotIn('app', imported_modules)

        probe = subprocess.run(
            [
                sys.executable,
                '-c',
                'import sys, cue_gauges; assert "app" not in sys.modules',
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_cue_gauges_record_accepts_duck_typed_otel_and_injected_db_helpers(self):
        import app
        import cue_gauges

        Store(self.db)
        ensure_check_schema(self.db)

        recorded = []

        class DuckOTel:
            enabled = True

            def record_gauge(self, name, value, attributes=None):
                recorded.append((name, value, attributes))

        cue_gauges._record_cue_task_gauges(
            DuckOTel(),
            self.db,
            readonly_db=app._check_readonly_db,
            table_exists=app._table_exists,
            now_fn=lambda: 2_000_000_000,
        )
        self.assertIn(('cue_task_oldest_todo_age_seconds', 0, None), recorded)
        self.assertIn(('cue_check_tasks_unnotified', 0, None), recorded)

        # record_gauge failure warns via cue_otel._otel_warn without raising
        class FailingOTel:
            enabled = True

            def record_gauge(self, name, value, attributes=None):
                raise RuntimeError('gauge sink broken')

        err_buf = io.StringIO()
        with _capture_stderr(err_buf):
            cue_gauges._record_cue_task_gauges(
                FailingOTel(),
                self.db,
                readonly_db=app._check_readonly_db,
                table_exists=app._table_exists,
                now_fn=lambda: 2_000_000_000,
            )
        self.assertIn('failed to record Cue task gauges', err_buf.getvalue())


if __name__ == '__main__':
    unittest.main()
