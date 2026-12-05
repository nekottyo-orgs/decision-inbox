import contextlib
import io
import json
import os
from pathlib import Path
import shutil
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
import app  # noqa: E402
from test_app import isolated_env  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _git(repo, *args):
    result = subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True, text=True, check=True, timeout=10,
    )
    return result.stdout.strip()


def _write_exec(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _find_cargo():
    cargo = shutil.which('cargo')
    if cargo:
        return cargo
    candidate = Path.home() / '.cargo' / 'bin' / 'cargo'
    if candidate.is_file():
        return str(candidate)
    return None


def _ensure_release_adapter():
    for candidate in (
        ROOT / 'core-rs' / 'target' / 'release' / 'cue-core-adapter',
        ROOT / 'cue-core-adapter',
        ROOT / 'core-rs' / 'target' / 'debug' / 'cue-core-adapter',
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    cargo = _find_cargo()
    if cargo is None:
        return None
    subprocess.run(
        [cargo, 'build', '--release', '--locked', '--manifest-path', str(ROOT / 'core-rs' / 'Cargo.toml'), '-p', 'cue-core-adapter'],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    built = ROOT / 'core-rs' / 'target' / 'release' / 'cue-core-adapter'
    return built if built.is_file() else None


class FakeClock:
    def __init__(self, wall=1_700_000_000.0, mono=1000.0):
        self.wall = float(wall)
        self.mono = float(mono)

    def now(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += float(seconds)
        self.mono += float(seconds)


class CoreEngineConfigTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        os.environ.pop('DECISION_INBOX_CORE_ADAPTER', None)
        os.environ.pop('CUE_CHECKS_CONFIG', None)

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test User')
        self.config = self.repo / 'checks.toml'
        _write_exec(self.repo / 'scripts' / 'ok.sh', '#!/bin/sh\nexit 0\n')
        _git(self.repo, 'add', 'scripts/ok.sh')
        _git(self.repo, 'commit', '-m', 'init script')

    def _commit_toml(self, toml_text):
        self.config.write_text(toml_text, encoding='utf-8')
        _git(self.repo, 'add', 'checks.toml')
        _git(self.repo, 'commit', '-m', 'update checks.toml')

    def test_parse_core_engine_config_defaults_and_strict_validation(self):
        expected_default = {k: 'python' for k in app.CORE_ENGINE_KEYS}
        self.assertEqual(app.parse_core_engine_config(None), expected_default)
        self.assertEqual(app.parse_core_engine_config({}), expected_default)

        partial = app.parse_core_engine_config({'c1': 'rust', 'c11': 'rust', 'c12': 'python'})
        self.assertEqual(
            partial,
            {'c1': 'rust', 'c2': 'python', 'c3': 'python', 'c4_c8': 'python', 'c10': 'python', 'c11': 'rust', 'c12': 'python'},
        )

        all_rust = app.parse_core_engine_config({k: 'rust' for k in app.CORE_ENGINE_KEYS})
        self.assertEqual(all_rust, {k: 'rust' for k in app.CORE_ENGINE_KEYS})

        for bad_raw in ('rust', ['rust'], 1, True):
            with self.assertRaises(app.CheckConfigError):
                app.parse_core_engine_config(bad_raw)

        for bad_dict in (
            {'c9': 'rust'},
            {'unknown': 'python'},
            {'c1': 'shadow'},
            {'c2': 'RUST'},
            {'c3': ''},
            {'c4_c8': True},
            {'c10': 1},
            {'c11': 1.5},
            {'c12': ['rust']},
            {'c1': {}},
        ):
            with self.assertRaises(app.CheckConfigError):
                app.parse_core_engine_config(bad_dict)

    def test_load_and_validate_checks_config_handles_core_engine(self):
        # 節なし・空テーブル・一部キーの受け入れ
        self._commit_toml('checks = []\n')
        _, _, _, _, ce_absent = app.load_and_validate_checks_config(self.config)
        self.assertEqual(ce_absent, {k: 'python' for k in app.CORE_ENGINE_KEYS})

        self._commit_toml('checks = []\n\n[core_engine]\n')
        _, _, _, _, ce_empty = app.load_and_validate_checks_config(self.config)
        self.assertEqual(ce_empty, {k: 'python' for k in app.CORE_ENGINE_KEYS})

        self._commit_toml('checks = []\n\n[core_engine]\nc2 = "rust"\nc4_c8 = "rust"\n')
        _, _, _, _, ce_partial = app.load_and_validate_checks_config(self.config)
        self.assertEqual(ce_partial['c2'], 'rust')
        self.assertEqual(ce_partial['c4_c8'], 'rust')
        self.assertEqual(ce_partial['c1'], 'python')

        # 未知キー・未知値・型違いは CheckConfigError
        for bad_toml in (
            'checks = []\ncore_engine = "rust"\n',
            'checks = []\n\n[core_engine]\nc9 = "rust"\n',
            'checks = []\n\n[core_engine]\nc2 = "shadow"\n',
            'checks = []\n\n[core_engine]\nc2 = true\n',
            'checks = []\n\n[core_engine]\nc2 = 1\n',
        ):
            self._commit_toml(bad_toml)
            with self.assertRaises(app.CheckConfigError):
                app.load_and_validate_checks_config(self.config)

    def test_lightweight_loader_falls_back_to_python_on_all_errors(self):
        # git 外の通常ディレクトリでも動く
        plain_toml = self.root / 'plain.toml'
        plain_toml.write_text('checks = []\n\n[core_engine]\nc11 = "rust"\nc12 = "rust"\n', encoding='utf-8')
        loaded = app.load_core_engine_config(plain_toml)
        self.assertEqual(loaded['c11'], 'rust')
        self.assertEqual(loaded['c12'], 'rust')
        self.assertEqual(loaded['c1'], 'python')

        expected_python = {k: 'python' for k in app.CORE_ENGINE_KEYS}
        self.assertEqual(app.load_core_engine_config(None), expected_python)
        self.assertEqual(app.load_core_engine_config(self.root / 'missing.toml'), expected_python)

        bad_toml = self.root / 'bad.toml'
        bad_toml.write_text('this = [not valid toml\n', encoding='utf-8')
        self.assertEqual(app.load_core_engine_config(bad_toml), expected_python)

        invalid_value_toml = self.root / 'invalid_val.toml'
        invalid_value_toml.write_text('[core_engine]\nc11 = "rust"\nc12 = "shadow"\n', encoding='utf-8')
        self.assertEqual(app.load_core_engine_config(invalid_value_toml), expected_python)

        unknown_key_toml = self.root / 'unknown_key.toml'
        unknown_key_toml.write_text('[core_engine]\nc11 = "rust"\nunknown = "rust"\n', encoding='utf-8')
        self.assertEqual(app.load_core_engine_config(unknown_key_toml), expected_python)


class CoreAdapterGlueTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        os.environ.pop('DECISION_INBOX_CORE_ADAPTER', None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_resolve_core_adapter_path(self):
        self.assertEqual(app.resolve_core_adapter_path(), app.ROOT / 'cue-core-adapter')
        custom = self.root / 'custom-adapter'
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(custom)
        self.assertEqual(app.resolve_core_adapter_path(), custom)

    def test_adapter_error_conditions_and_bounded_process_group_cleanup(self):
        # 1. Binary missing
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.root / 'missing-adapter')
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

        # 2. Non-executable binary
        non_exec = self.root / 'non-exec'
        non_exec.write_text('#!/bin/sh\necho "{}"\n', encoding='utf-8')
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(non_exec)
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

        # 3. Non-zero exit code
        fail_bin = self.root / 'fail-bin'
        _write_exec(fail_bin, '#!/bin/sh\necho "bad err" >&2\necho \'{"ok":false,"error":{"code":"x","message":"y"}}\'\nexit 1\n')
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(fail_bin)
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

        # 4. Invalid JSON / non-object JSON / NaN / ok=false
        for body in ('{not json', '[]', '{"ok":true,"op":"due_info"}{"extra":1}', '{"ok":true,"op":"due_info","x":NaN}', '{"ok":false,"error":{"code":"bad","message":"no"}}', '{"ok":true,"op":"other"}'):
            stub = self.root / 'bad-json-bin'
            _write_exec(stub, f'#!/usr/bin/env python3\nimport sys; sys.stdin.read(); print({body!r})\n')
            os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub)
            with self.assertRaises(app.CoreAdapterError):
                app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

        # 5. Timeout kills entire process group including grandchildren
        pid_file = self.root / 'grandchild.pid'
        hang_stub = self.root / 'hang-stub'
        _write_exec(
            hang_stub,
            f"""#!/usr/bin/env python3
import os, subprocess, sys, time
sys.stdin.read()
proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
open({str(pid_file)!r}, 'w').write(str(proc.pid))
time.sleep(60)
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(hang_stub)
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=0.2)
        if pid_file.exists():
            gc_pid = int(pid_file.read_text(encoding='utf-8').strip())
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    os.kill(gc_pid, 0)
                    time.sleep(0.02)
                except OSError:
                    break
            else:
                with contextlib.suppress(OSError):
                    os.kill(gc_pid, 9)
                self.fail(f'grandchild pid {gc_pid} survived adapter timeout')


class CoreEngineStubRoutingTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in ('DECISION_INBOX_CORE_ADAPTER', 'CUE_CHECKS_CONFIG', 'CUE_RUN_INBOX_BIN', 'CUE_CHECK_NOW'):
            os.environ.pop(key, None)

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
        self.stub_log = self.root / 'stub-calls.jsonl'
        self.stub_bin = self.root / 'stub-adapter'
        self.wake_log = self.root / 'wake.jsonl'
        self.run_inbox = self.root / 'fake-run-inbox.sh'
        self._install_fake_run_inbox()

    def _install_fake_run_inbox(self):
        _write_exec(
            self.run_inbox,
            f"""#!/usr/bin/env python3
import json, sys
with open({str(self.wake_log)!r}, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps(sys.argv[1:]) + '\\n')
cmd = sys.argv[1] if len(sys.argv) > 1 else ''
if cmd == 'active':
    print('run-stub-1')
""",
        )

    def _commit_config(self, toml_text, scripts=None):
        if scripts:
            for rel, body in scripts.items():
                _write_exec(self.repo / rel, body)
                _git(self.repo, 'add', rel)
        self.config.write_text(toml_text, encoding='utf-8')
        _git(self.repo, 'add', 'checks.toml')
        _git(self.repo, 'commit', '-m', 'commit config')

    def _install_stub(self, *, fail_op=None, custom_handlers=None):
        handlers_json = json.dumps(custom_handlers or {})
        _write_exec(
            self.stub_bin,
            f"""#!/usr/bin/env python3
import base64, json, sys

log_path = {str(self.stub_log)!r}
fail_op = {fail_op!r}
custom = json.loads({handlers_json!r})
req = json.load(sys.stdin)
op = req.get('op') or ('difftest_run' if 'schema' in req and 'run' in req else 'unknown')
with open(log_path, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps({{'op': op, 'req': req}}) + '\\n')

if fail_op == op:
    sys.stderr.write(f'stub failed on {{op}}\\n')
    print(json.dumps({{'ok': False, 'error': {{'code': 'stub_fail', 'message': f'forced fail on {{op}}'}}}}))
    sys.exit(1)

if op in custom:
    print(json.dumps(custom[op]))
    sys.exit(0)

if op == 'validate_config':
    cfg = req['config']
    ce = {{'c1': 'python', 'c2': 'python', 'c3': 'python', 'c4_c8': 'python', 'c10': 'python', 'c11': 'python', 'c12': 'python'}}
    ce.update(cfg.get('core_engine') or {{}})
    checks = []
    for idx, c in enumerate(cfg['checks']):
        cmd = c['command'] if isinstance(c['command'], list) else [c['command']]
        real = req['command_context']['resolved_commands'][cmd[0]]['real_path']
        checks.append({{
            'name': c['name'],
            'interval': float(c['interval']),
            'command': json.dumps(cmd, ensure_ascii=False),
            'command_identity': json.dumps([real, *cmd[1:]], ensure_ascii=False),
            'argv': [real, *cmd[1:]],
            'timeout': float(c['timeout']),
            'skill': c['skill'],
            'env': c.get('env', {{}}),
            'fault_threshold': int(c.get('fault_threshold', 3)),
            'enabled': bool(c.get('enabled', True)),
            'toml_order': idx,
        }})
    stag_raw = cfg.get('task_stagnation') or {{}}
    stag = {{'enabled': bool(stag_raw.get('enabled', False)), 'threshold_seconds': int(stag_raw.get('threshold_seconds', 7200))}}
    print(json.dumps({{'ok': True, 'op': 'validate_config', 'valid': True, 'checks': checks, 'task_stagnation': stag, 'core_engine': ce}}))
elif op == 'plan_mirror_sync':
    existing = {{r['name']: r for r in req['existing']}}
    ops = []
    seen = set()
    for c in req['checks']:
        seen.add(c['name'])
        action = 'update' if c['name'] in existing else 'insert'
        ops.append({{
            'action': action,
            'name': c['name'],
            'interval': c['interval'],
            'command': c['command'],
            'timeout': c['timeout'],
            'skill': c['skill'],
            'env': json.dumps(c['env'], ensure_ascii=False, sort_keys=True),
            'fault_threshold': c['fault_threshold'],
            'enabled': c['enabled'],
            'toml_order': c['toml_order'],
            'fault_count': 0,
            'prev_command': c['command_identity'],
        }})
    for name in existing:
        if name not in seen:
            ops.append({{'action': 'disable', 'name': name, 'enabled': False, 'fault_count': 0}})
    print(json.dumps({{'ok': True, 'op': 'plan_mirror_sync', 'count': len(ops), 'ops': ops}}))
elif op == 'select_due':
    due = [
        {{
            'name': c['name'], 'interval': c['interval'], 'toml_order': c['toml_order'],
            'priority_group': 0, 'clock_anomaly': False,
            'last_started': c.get('last_started'), 'last_actual_started_at': c.get('last_actual_started_at'),
            'last_outcome': c.get('last_outcome'), 'last_started_ts': None, 'last_actual_started_at_ts': None,
        }}
        for c in req['checks'] if c['enabled'] and c['toml_enabled']
    ]
    print(json.dumps({{'ok': True, 'op': 'select_due', 'count': len(due), 'due': due}}))
elif op == 'parse_events':
    raw = base64.b64decode(req['stdout_b64']).decode('utf-8')
    events = []
    for line in raw.splitlines():
        if line.strip():
            obj = json.loads(line)
            events.append({{'dedup_key': obj.get('key', ''), 'title': obj['title'], 'body': obj['body']}})
    print(json.dumps({{'ok': True, 'op': 'parse_events', 'valid': True, 'count': len(events), 'events': events}}))
elif op == 'difftest_run':
    print(json.dumps({{
        'outcome': 'ok_silent',
        'events': [],
        'events_deferred': 0,
        'tasks_created': [],
        'fault_task_created': False,
    }}))
elif op == 'detect_stagnation':
    print(json.dumps({{'ok': True, 'op': 'detect_stagnation', 'action': 'none', 'reason': 'no_candidates'}}))
elif op == 'wake_prepare':
    cands = [
        {{
            'task_id': r['task_id'], 'check_name': r['check_name'], 'kind': r['kind'],
            'dedup_key': r['dedup_key'], 'skill': r['skill'],
            'created_at': r['created_at'], 'last_wake_attempt_at': r['last_wake_attempt_at'],
        }}
        for r in req['rows']
        if r['needs_wake'] and r['task_id'] not in req['skip_task_ids'] and r['task'] and r['task']['lane'] == 'todo' and r['task']['pane'] == '' and r['task']['run'] == ''
    ]
    print(json.dumps({{
        'ok': True, 'op': 'wake_prepare',
        'recovery': {{'task_ids': [], 'items': [], 'sets_notified_at': False}},
        'delivery_enabled': req['delivery_enabled'],
        'selection_skipped': not req['delivery_enabled'],
        'candidates': cands if req['delivery_enabled'] else None,
    }}))
elif op == 'wake_evaluate_pass':
    transitions = []
    failed_ids = []
    for o in req['outcomes']:
        if o['attempt_at'] is None:
            continue
        if o['delivered']:
            transitions.append({{'task_id': o['task_id'], 'delivered': True, 'needs_wake': 0, 'notified_at': o['attempt_at'], 'last_wake_attempt_at': o['attempt_at'], 'preserves_notified_at': False}})
        else:
            failed_ids.append(o['task_id'])
            transitions.append({{'task_id': o['task_id'], 'delivered': False, 'needs_wake': 1, 'notified_at': None, 'last_wake_attempt_at': o['attempt_at'], 'preserves_notified_at': True}})
    print(json.dumps({{'ok': True, 'op': 'wake_evaluate_pass', 'transitions': transitions, 'failed_task_ids': failed_ids, 'truncated': False, 'attempted_count': len(transitions)}}))
elif op == 'wake_plan_delivery':
    c = req['candidate']
    body = f"check={{c['check_name']}} kind={{c['kind']}} task_id={{c['task_id']}} skill={{c['skill']}}"
    post = None
    if req['issue_result'] is not None:
        post = {{'issue_status': 'issued', 'should_send': True, 'send_periodic_args': ['--periodic', 'check'], 'send_message': f'[check] {{body}}', 'error': None}}
    print(json.dumps({{'ok': True, 'op': 'wake_plan_delivery', 'body': body, 'issue_periodic_args': ['--periodic', 'check'], 'issue_message': f'[check] {{body}}', 'post_issue': post}}))
elif op == 'wake_format_reasons':
    joined = '' if not req['reasons'] else ' reasons=[' + '; '.join(req['reasons']) + ']'
    print(json.dumps({{'ok': True, 'op': 'wake_format_reasons', 'sanitized': req['reasons'], 'formatted': joined, 'default_limit_formatted': joined}}))
elif op == 'finalize_tick':
    st = req['proposed_status']
    ec = req['proposed_exit_code']
    err = req['error_msg']
    if req['db_error'] is not None:
        if st != 'config_error':
            st = 'failed'
            ec = 1
        if err is None:
            err = req['db_error']
    body = {{'tick_id': req['tick_id'], 'status': st, 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': req['wake_failed'], 'unnotified_tasks': req['unnotified_tasks'], 'checks_deferred': req['checks_deferred']}}
    if err is not None:
        body['error'] = err
    print(json.dumps({{'ok': True, 'op': 'finalize_tick', 'tick_update': None if req['db_error'] else {{'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': req['proposed_status'], 'wake_failed': req['wake_failed'], 'unnotified_tasks': req['unnotified_tasks'], 'checks_deferred': req['checks_deferred']}}, 'result_body': body, 'exit_code': ec, 'end_wake_truncated': False, 'otel': {{'status': st, 'duration_sec': max(0.0, req['elapsed_sec']), 'duration_buckets': []}}}}))
elif op == 'select_prune_targets':
    print(json.dumps({{'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}}))
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)

    def _read_stub_ops(self):
        if not self.stub_log.exists():
            return []
        return [json.loads(line)['op'] for line in self.stub_log.read_text(encoding='utf-8').splitlines() if line.strip()]

    def test_no_core_engine_flag_does_not_invoke_adapter(self):
        self._install_stub(fail_op='validate_config')  # fail if ever called
        self._commit_config(
            '[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t1","body":"b1"}\'\n'},
        )
        clock = FakeClock()
        body, rc = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic,
        )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), [])

    def test_c1_routing_and_failure_becomes_config_error(self):
        self._commit_config(
            '[core_engine]\nc1 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        # Stub decides check skill='stub-skill' -> verify stub decision reaches DB
        self._install_stub(custom_handlers={
            'plan_mirror_sync': {
                'ok': True, 'op': 'plan_mirror_sync', 'count': 1,
                'ops': [{
                    'action': 'insert', 'name': 'c1', 'interval': 60.0,
                    'command': '["scripts/ok.sh"]', 'timeout': 10.0,
                    'skill': 'from-rust-stub', 'env': '{}', 'fault_threshold': 3,
                    'enabled': True, 'toml_order': 0, 'fault_count': 0,
                    'prev_command': str(self.repo / 'scripts/ok.sh'),
                }],
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['validate_config', 'plan_mirror_sync'])
        with sqlite3.connect(self.db) as conn:
            skill = conn.execute('SELECT skill FROM checks WHERE name="c1"').fetchone()[0]
        self.assertEqual(skill, 'from-rust-stub')

        # Adapter failure in validate_config -> CheckConfigError -> status=config_error (no silent Python fallback)
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(fail_op='validate_config')
        with contextlib.redirect_stderr(io.StringIO()):
            body_err, rc_err = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc_err, body_err['status']), (1, 'config_error'))
        self.assertIn('validate_config', body_err['error'])

        # Adapter failure in plan_mirror_sync -> CoreAdapterError propagates and tick row is finalized as failed
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(fail_op='plan_mirror_sync')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

    def test_c11_start_wake_uses_lightweight_loader_even_when_config_validation_fails(self):
        # checks.toml has c11="rust" AND invalid check (timeout=999) so step (4) fails with config_error,
        # yet step (3) start wake pass MUST still route through Rust wake_prepare via lightweight loader.
        self._commit_config(
            '[core_engine]\nc11 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 999\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub()
        clock = FakeClock()
        with contextlib.redirect_stderr(io.StringIO()):
            body, rc = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc, body['status']), (1, 'config_error'))
        self.assertEqual(self._read_stub_ops(), ['wake_prepare', 'wake_evaluate_pass'])

    def test_c2_routing_and_failure_propagates_without_fallback(self):
        self._commit_config(
            '[core_engine]\nc2 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        # Stub forces clock_anomaly=True -> reflected in check_runs
        self._install_stub(custom_handlers={
            'select_due': {
                'ok': True, 'op': 'select_due', 'count': 1,
                'due': [{
                    'name': 'c1', 'interval': 60.0, 'toml_order': 0,
                    'priority_group': 1, 'clock_anomaly': True,
                    'last_started': None, 'last_actual_started_at': None, 'last_outcome': None,
                    'last_started_ts': None, 'last_actual_started_at_ts': None,
                }],
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['select_due'])
        with sqlite3.connect(self.db) as conn:
            ca = conn.execute('SELECT clock_anomaly FROM check_runs ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertEqual(ca, 1)

        # Adapter failure -> CoreAdapterError propagates (no fallback, tick row not left running)
        self._install_stub(fail_op='select_due')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with sqlite3.connect(self.db) as conn:
            running = conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall()
        self.assertEqual(running, [])

    def test_c3_routing_valid_false_and_failure_propagates(self):
        self._commit_config(
            '[core_engine]\nc3 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"orig","body":"b1"}\'\n'},
        )
        # 1. Stub returns valid=True with stub title -> reflected in tasks
        self._install_stub(custom_handlers={
            'parse_events': {
                'ok': True, 'op': 'parse_events', 'valid': True, 'count': 1,
                'events': [{'dedup_key': 'k-stub', 'title': 'stub-title', 'body': 'stub-body'}],
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['parse_events'])
        with sqlite3.connect(self.db) as conn:
            title = conn.execute('SELECT title FROM tasks').fetchone()[0]
        self.assertEqual(title, 'stub-title')

        # 2. Stub returns ok=True, valid=False -> normal failed_output (NOT CoreAdapterError)
        clock.advance(120)
        self._install_stub(custom_handlers={
            'parse_events': {'ok': True, 'op': 'parse_events', 'valid': False, 'error': {'code': 'invalid_json', 'message': 'bad'}},
        })
        body2, rc2 = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc2, body2['status']), (0, 'ok'))
        with sqlite3.connect(self.db) as conn:
            outcome = conn.execute('SELECT outcome FROM check_runs ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertEqual(outcome, 'failed_output')

        # 3. Stub fails -> CoreAdapterError propagates (NOT swallowed as failed_output)
        clock.advance(120)
        self._install_stub(fail_op='parse_events')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)

    def test_c4_c8_routing_and_failure_propagates(self):
        self._commit_config(
            '[core_engine]\nc4_c8 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t","body":"b"}\'\n'},
        )
        self._install_stub(custom_handlers={
            'difftest_run': {
                'outcome': 'fired',
                'events': [{'dedup_key': 'k-c4', 'outcome': 'fired'}],
                'events_deferred': 0,
                'tasks_created': [{
                    'kind': 'event', 'dedup_key': 'k-c4', 'title': 'c4-stub-task',
                    'request': 'body-from-stub', 'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': 'skill:s1 done', 'skill': 's1', 'needs_wake': 1,
                }],
                'fault_task_created': False,
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['difftest_run'])
        with sqlite3.connect(self.db) as conn:
            row = conn.execute('SELECT id, title FROM tasks').fetchone()
        self.assertEqual(len(row[0]), 32)  # Python-assigned UUID hex
        self.assertEqual(row[1], 'c4-stub-task')

        # Adapter failure in C4-C8 -> propagates CoreAdapterError (not retried away / not swallowed)
        clock.advance(120)
        self._install_stub(fail_op='difftest_run')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)

    def test_c10_routing_and_failure_keeps_tick_alive_as_failed(self):
        self._commit_config(
            '[core_engine]\nc10 = "rust"\n\n[task_stagnation]\nenabled = true\nthreshold_seconds = 60\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub(custom_handlers={
            'detect_stagnation': {
                'ok': True, 'op': 'detect_stagnation', 'action': 'created',
                'oldest_task_id': 'old-1',
                'task': {
                    'check_name': 'task-stagnation', 'kind': 'stagnation', 'dedup_key': '',
                    'title': 'stub-stagnation', 'request': 'stub-req', 'remaining': 'stub-rem',
                    'lane': 'todo', 'task_kind': 'monitor', 'done_when': 'done', 'skill': '', 'needs_wake': 1,
                },
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['detect_stagnation'])
        with sqlite3.connect(self.db) as conn:
            title = conn.execute('SELECT title FROM tasks').fetchone()[0]
        self.assertEqual(title, 'stub-stagnation')

        # Adapter failure in C10 -> tick finishes with status=failed + error, end wake still runs
        clock.advance(120)
        self._install_stub(fail_op='detect_stagnation')
        with contextlib.redirect_stderr(io.StringIO()):
            body_err, rc_err = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc_err, body_err['status']), (1, 'failed'))
        self.assertIn('detect_stagnation', body_err['error'])
        # End wake delivered the previously created stagnation task despite C10 error
        self.assertTrue(self.wake_log.exists())

    def test_c11_routing_and_failure_records_wake_failed_without_delivering(self):
        self._commit_config(
            '[core_engine]\nc11 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t1","body":"b1"}\'\n'},
        )
        # 1. Normal routing through wake_prepare, wake_plan_delivery, wake_evaluate_pass
        self._install_stub()
        clock = FakeClock()
        body, rc = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
        )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(body['wake_failed'], 0)
        ops = self._read_stub_ops()
        self.assertIn('wake_prepare', ops)
        self.assertIn('wake_plan_delivery', ops)
        self.assertIn('wake_evaluate_pass', ops)

        # 2. Failure in wake_prepare -> wake_failed > 0, no delivery, tick completes ok
        clock.advance(120)
        self.wake_log.unlink(missing_ok=True)
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(fail_op='wake_prepare')
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            body_fail, rc_fail = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc_fail, body_fail['status']), (0, 'ok'))
        self.assertGreaterEqual(body_fail['wake_failed'], 1)
        self.assertIn('wake_prepare', err_buf.getvalue())
        self.assertFalse(self.wake_log.exists())

        # 3. Failure in wake_plan_delivery -> wake_failed > 0, no run-inbox send, wake_format_reasons invoked
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE tasks SET lane='done'")
            conn.commit()
        clock.advance(120)
        self.wake_log.unlink(missing_ok=True)
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(fail_op='wake_plan_delivery')
        err_buf2 = io.StringIO()
        with contextlib.redirect_stderr(err_buf2):
            body_plan_fail, rc_plan_fail = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc_plan_fail, body_plan_fail['status']), (0, 'ok'))
        self.assertGreaterEqual(body_plan_fail['wake_failed'], 1)
        self.assertIn('wake_format_reasons', self._read_stub_ops())
        self.assertIn('wake_plan_delivery', err_buf2.getvalue())

    def test_c12_routing_finalize_prune_and_read_cli_vs_board(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t1","body":"b1"}\'\n'},
        )
        self._install_stub()
        clock = FakeClock()
        body, rc = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False,
        )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['select_prune_targets', 'select_prune_targets', 'finalize_tick'])

        # finalize_tick failure -> DB row finalized as failed + error (never left 'running')
        clock.advance(120)
        self._install_stub(fail_op='finalize_tick')
        with contextlib.redirect_stderr(io.StringIO()):
            body_fin, rc_fin = app.run_check_tick(
                self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False,
            )
        self.assertEqual((rc_fin, body_fin['status']), (1, 'failed'))
        self.assertIn('finalize_tick', body_fin['error'])
        with sqlite3.connect(self.db) as conn:
            row = conn.execute('SELECT status, finished_at FROM check_ticks WHERE id=?', (body_fin['tick_id'],)).fetchone()
            self.assertEqual(row[0], 'failed')
            self.assertIsNotNone(row[1])
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

        # Read CLI uses CUE_CHECKS_CONFIG lightweight loader; board default does not call adapter
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(custom_handlers={
            'check_list_data': {'ok': True, 'op': 'check_list_data', 'table_present': True, 'checks': []},
            'check_status_data': {
                'ok': True, 'op': 'check_status_data', 'last_ok_tick_at': None, 'recent_ticks': [],
                'running_leftover_count': 0, 'running_in_progress_count': 0, 'unnotified_tasks': 0,
                'last_completed_wake_failed': None, 'checks_deferred_24h': {'total': 0, 'ticks': 0},
                'events_deferred_24h': 0, 'max_overdue_sec': 0.0, 'max_overdue_check': None,
            },
            'check_event_keys': {'ok': True, 'op': 'check_event_keys', 'table_present': True, 'keys': ['k1']},
        })
        # Default check_list_data (as used by board Handler) stays python
        board_data = app.check_list_data(self.db)
        self.assertEqual(len(board_data['checks']), 1)
        self.assertEqual(self._read_stub_ops(), [])

        # CLI with CUE_CHECKS_CONFIG -> calls stub for check_list_data, check_status_data, check_event_keys
        cli_env = isolated_env(self.root)
        cli_env['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)
        cli_env['CUE_CHECKS_CONFIG'] = str(self.config)
        for cmd, stdin_data in (
            (['check', 'list', '--json'], None),
            (['check', 'status', '--json'], None),
            (['check', 'event-keys', '--check', 'c1'], '["k1"]'),
        ):
            res = subprocess.run(
                [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *cmd],
                input=stdin_data, capture_output=True, text=True, env=cli_env, timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._read_stub_ops(), ['check_list_data', 'check_status_data', 'check_event_keys'])


class CoreEngineRealAdapterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.adapter = _ensure_release_adapter()
        if self.adapter is None:
            self.skipTest('cue-core-adapter binary and cargo are unavailable')
        self._env_patch = mock.patch.dict(os.environ, {'DECISION_INBOX_CORE_ADAPTER': str(self.adapter)}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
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
        self.wake_log = self.root / 'wake.jsonl'
        self.run_inbox = self.root / 'fake-run-inbox.sh'
        _write_exec(
            self.run_inbox,
            f"""#!/usr/bin/env python3
import json, sys
with open({str(self.wake_log)!r}, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps(sys.argv[1:]) + '\\n')
if len(sys.argv) > 1 and sys.argv[1] == 'active':
    print('run-e2e-1')
""",
        )

    def test_full_tick_and_cli_with_all_cores_on_rust_and_user_version_2(self):
        _write_exec(
            self.repo / 'scripts' / 'ev.sh',
            '#!/bin/sh\necho \'{"key":"k1","title":"ev1","body":"hello"}\'\n',
        )
        _write_exec(
            self.repo / 'scripts' / 'bad.sh',
            '#!/bin/sh\necho "boom" >&2\nexit 2\n',
        )
        self.config.write_text(
            """
[core_engine]
c1 = "rust"
c2 = "rust"
c3 = "rust"
c4_c8 = "rust"
c10 = "rust"
c11 = "rust"
c12 = "rust"

[task_stagnation]
enabled = true
threshold_seconds = 60

[[checks]]
name = "ev"
interval = 60
command = "scripts/ev.sh"
timeout = 10
skill = "ev-skill"

[[checks]]
name = "bad"
interval = 60
command = "scripts/bad.sh"
timeout = 10
skill = "bad-skill"
fault_threshold = 2
""".lstrip(),
            encoding='utf-8',
        )
        _git(self.repo, 'add', 'scripts/ev.sh', 'scripts/bad.sh', 'checks.toml')
        _git(self.repo, 'commit', '-m', 'add checks')

        # Pre-populate DB using Python defaults first (verify existing DB compatibility & user_version=2)
        app.ensure_check_schema(self.db)
        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)

        clock = FakeClock(wall=1_700_000_000.0, mono=100.0)
        # Tick 1: ev fires k1, bad fails once (fault_count=1), wake sends k1
        b1, rc1 = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic,
        )
        self.assertEqual((rc1, b1['status'], b1['wake_failed']), (0, 'ok', 0))

        # Tick 2 (+70s): ev suppressed on k1, bad hits fault_threshold=2 -> fault task, stagnation creates notice
        clock.advance(70)
        b2, rc2 = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic,
        )
        self.assertEqual((rc2, b2['status'], b2['wake_failed']), (0, 'ok', 0))

        with sqlite3.connect(self.db) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)
            kinds = sorted(r[0] for r in conn.execute('SELECT kind FROM check_tasks'))
        self.assertEqual(kinds, ['event', 'fault', 'stagnation'])

        # Compare CLI outputs (rust vs python)
        env_rust = isolated_env(self.root)
        env_rust['DECISION_INBOX_CORE_ADAPTER'] = str(self.adapter)
        env_rust['CUE_CHECKS_CONFIG'] = str(self.config)
        env_py = isolated_env(self.root)
        for cmd, stdin_data in (
            (['check', 'list', '--json'], None),
            (['check', 'status', '--json'], None),
            (['check', 'event-keys', '--check', 'ev'], '["k1","missing"]'),
        ):
            r_rust = subprocess.run(
                [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *cmd],
                input=stdin_data, capture_output=True, text=True, env={**env_rust, 'CUE_CHECK_NOW': '1700000100.0'}, timeout=15,
            )
            r_py = subprocess.run(
                [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *cmd],
                input=stdin_data, capture_output=True, text=True, env={**env_py, 'CUE_CHECK_NOW': '1700000100.0'}, timeout=15,
            )
            self.assertEqual(r_rust.returncode, 0, r_rust.stderr)
            self.assertEqual(r_py.returncode, 0, r_py.stderr)
            self.assertEqual(json.loads(r_rust.stdout), json.loads(r_py.stdout))

    def test_package_release_bundles_executable_cue_core_adapter_and_responds_to_due_info(self):
        import tarfile

        pkg_root = self.root / 'pkg-repo'
        pkg_root.mkdir()
        for rel in (
            'app.py', 'cue_tui.py', 'assets/demo-flow.svg',
            'herdr-plugin/cue_plugin.py', 'herdr-plugin/herdr-plugin.toml',
            'scripts/package-release.sh',
        ):
            dst = pkg_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, dst)
        shutil.copy2(self.adapter, pkg_root / 'cue-core-adapter')
        (pkg_root / 'cue-core-adapter').chmod(0o755)
        (pkg_root / 'frontend').mkdir(parents=True, exist_ok=True)

        fake_bin = self.root / 'fake-bin'
        fake_bin.mkdir()
        _write_exec(
            fake_bin / 'npm',
            f"""#!/usr/bin/env python3
from pathlib import Path
import sys
root = Path({str(pkg_root)!r})
if 'build' in sys.argv:
    for rel in ('frontend/dist/index.html', 'frontend/dist/assets/app.js', 'frontend/dist/assets/app.css'):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('stub', encoding='utf-8')
""",
        )
        out_dir = self.root / 'release-out'
        pkg_env = dict(os.environ, PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
        res = subprocess.run(
            ['bash', str(pkg_root / 'scripts/package-release.sh'), str(out_dir)],
            capture_output=True, text=True, env=pkg_env, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        archive = out_dir / 'decision-inbox.tar.gz'
        self.assertTrue(archive.is_file())
        with tarfile.open(archive, 'r:gz') as tf:
            modes = {m.name: (m.mode & 0o777) for m in tf.getmembers()}
        self.assertEqual(modes['app.py'], 0o755)
        self.assertEqual(modes['cue-core-adapter'], 0o755)
        self.assertEqual(modes['cue_tui.py'], 0o644)

        extracted = self.root / 'extracted'
        extracted.mkdir()
        with tarfile.open(archive, 'r:gz') as tf:
            tf.extractall(extracted)
        adapter_bin = extracted / 'cue-core-adapter'
        self.assertTrue(os.access(adapter_bin, os.X_OK))
        smoke_req = json.dumps({
            'op': 'due_info',
            'tick_started_ts': 1700000270.0,
            'row': {
                'interval': 300,
                'last_started': '2023-11-14T22:13:20.000000+00:00',
                'last_actual_started_at': '2023-11-14T22:13:20.000000+00:00',
                'last_outcome': 'ok_silent',
            },
        })
        smoke_res = subprocess.run(
            [str(adapter_bin)], input=smoke_req, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(smoke_res.returncode, 0, smoke_res.stderr)
        parsed = json.loads(smoke_res.stdout)
        self.assertTrue(parsed['ok'])
        self.assertEqual(parsed['op'], 'due_info')
        self.assertTrue(parsed['is_due'])


if __name__ == '__main__':
    unittest.main()
