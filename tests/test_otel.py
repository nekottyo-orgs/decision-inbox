import contextlib
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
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
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import (
    OTEL_DURATION_BUCKETS,
    OTEL_HTTP_TIMEOUT_SEC,
    Store,
    _OTelMetricsBatch,
    check_lock_path,
    run_check_tick,
)
from test_app import TASK_DEFAULTS, isolated_env

OTEL_ENV_KEYS = (
    'OTEL_EXPORTER_OTLP_ENDPOINT',
    'OTEL_SERVICE_NAME',
    'OTEL_EXPORTER_OTLP_PROTOCOL',
)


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
    def __init__(self, *, status=200, response_body=b'{}', delay_sec=0.0):
        self.requests = []
        self.lock = threading.Lock()
        self.status = status
        self.response_body = response_body
        self.delay_sec = delay_sec
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length > 0 else b''
                if parent.delay_sec > 0:
                    time.sleep(parent.delay_sec)
                with parent.lock:
                    parent.requests.append({
                        'path': self.path,
                        'content_type': self.headers.get('Content-Type'),
                        'body': json.loads(raw.decode('utf-8')) if raw else None,
                    })
                self.send_response(parent.status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(parent.response_body)))
                self.end_headers()
                if parent.response_body:
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(parent.response_body)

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


class OTelMetricsTests(unittest.TestCase):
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
            {'cue.check.runs', 'cue.check.duration', 'cue.tick.runs', 'cue.tick.duration', 'cue.tasks.created'},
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
        for dp in dur_checks.values():
            self.assertEqual(dp['explicitBounds'], list(OTEL_DURATION_BUCKETS))
            self.assertEqual(len(dp['bucketCounts']), len(OTEL_DURATION_BUCKETS) + 1)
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
            with contextlib.redirect_stderr(io.StringIO()):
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
                with contextlib.redirect_stderr(err_buf):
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
            statuses.append(_attrs_dict(metrics['cue.tick.runs']['sum']['dataPoints'][0]['attributes'])['status'])
        self.assertEqual(statuses, ['config_error', 'aborted', 'failed', 'skipped'])

    def test_disabled_invariance_makes_zero_http_requests_and_matches_output(self):
        self._commit_config(
            '[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 1\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nprintf \'{"key":"k1","title":"Ev","body":"b"}\\n\'\n'},
        )

        with mock.patch('urllib.request.urlopen') as mock_urlopen:
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                body, rc = run_check_tick(
                    self.db, self.config,
                    now_fn=lambda: 1_700_000_000.0,
                    mono_fn=_FakeClock().monotonic,
                    deliver_fn=lambda c, t: True,
                )
            self.assertEqual((rc, body['status']), (0, 'ok'))
            self.assertEqual(err_buf.getvalue(), '')
            mock_urlopen.assert_not_called()

            task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-disabled', 'title': 'Task'})
            self.assertEqual(task['id'], 't-disabled')
            mock_urlopen.assert_not_called()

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
        base_db = self.root / 'base.sqlite3'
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
                contextlib.redirect_stderr(err_refused):
            body_refused, rc_refused = run_check_tick(
                self.root / 'refused.sqlite3', self.config,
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
                    contextlib.redirect_stderr(err_to):
                body_to, rc_to = run_check_tick(
                    self.root / 'timeout.sqlite3', self.config,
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
                contextlib.redirect_stderr(err_500):
            body_500, rc_500 = run_check_tick(
                self.root / 'http500.sqlite3', self.config,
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
                contextlib.redirect_stderr(err_exc):
            body_exc, rc_exc = run_check_tick(
                self.root / 'exc.sqlite3', self.config,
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
            }), contextlib.redirect_stderr(err_buf):
                body, rc = run_check_tick(
                    self.root / f'proto-{bad_proto.replace("/", "_")}.sqlite3',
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
                contextlib.redirect_stderr(err_buf):
            task = Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-bad-url', 'title': 'Bad URL'})
        self.assertEqual(task['id'], 't-bad-url')
        self.assertIn('warning:', err_buf.getvalue())

    def test_response_body_is_not_buffered_into_memory(self):
        import http.client
        server = _RecordingOTLPServer(status=200, response_body=b'{"partialSuccess":{}}')
        self.addCleanup(server.close)

        with mock.patch.object(http.client.HTTPResponse, 'read', side_effect=AssertionError('response.read must not be called')), \
                mock.patch('urllib.request.urlopen', wraps=urllib.request.urlopen) as spy_open:
            with mock.patch.dict(os.environ, {'OTEL_EXPORTER_OTLP_ENDPOINT': server.endpoint}):
                Store(self.db).add_task({**TASK_DEFAULTS, 'id': 't-resp', 'title': 'Resp'})
        self.assertEqual(spy_open.call_count, 1)
        self.assertEqual(len(server.requests), 1)


if __name__ == '__main__':
    unittest.main()
