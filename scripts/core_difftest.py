#!/usr/bin/env python3
"""op 単位の offline difftest ハーネス (C1–C3, C10–C12)。

cue-core-adapter が提供する 15 op について、凍結ゴールデン
(`tests/fixtures/core_difftest_cases.jsonl`) を期待値の正とし、
外部アダプタ (Rust バイナリ等) に通して比較レポート JSON を出力する (run)。

`generate` サブコマンドは凍結ゴールデン生成時の経路として残置されており、
次段 (PR2) で撤去予定。

台帳 DB (本番) は一切開かず、合成入力と一時ディレクトリのスクラッチ DB のみを使う。
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import errno
import io
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cue_otel  # noqa: E402
import app  # noqa: E402

SUPPORTED_OPS = (
    'parse_events',
    'due_info',
    'select_due',
    'validate_config',
    'plan_mirror_sync',
    'detect_stagnation',
    'wake_prepare',
    'wake_evaluate_pass',
    'wake_plan_delivery',
    'wake_format_reasons',
    'finalize_tick',
    'select_prune_targets',
    'check_event_keys',
    'check_list_data',
    'check_status_data',
)

PARSE_EVENTS_ERROR_CODES = frozenset({
    'stdout_too_large',
    'invalid_stdout_utf8',
    'invalid_json',
    'not_an_object',
    'missing_field',
    'invalid_title',
    'invalid_body',
    'invalid_key',
    'duplicate_dedup_key',
})

VALIDATE_CONFIG_ERROR_CODES = frozenset({
    'invalid_checkout_root',
    'top_level_not_a_table',
    'unknown_top_level_key',
    'invalid_checks',
    'invalid_task_stagnation',
    'unknown_task_stagnation_key',
    'invalid_task_stagnation_enabled',
    'invalid_task_stagnation_threshold',
    'invalid_task_stagnation_active_threshold',
    'invalid_task_stagnation_renotify',
    'invalid_core_engine',
    'unknown_core_engine_key',
    'invalid_core_engine_value',
    'check_not_a_table',
    'unknown_check_key',
    'invalid_check_name',
    'duplicate_check_name',
    'invalid_timeout',
    'invalid_interval',
    'invalid_fault_threshold',
    'invalid_skill',
    'invalid_enabled',
    'invalid_env',
    'invalid_command',
    'unresolved_command',
    'invalid_resolved_command_path',
    'command_outside_checkout',
    'command_not_found',
    'non_finite_number',
    'recursion_limit_exceeded',
})

DEFAULT_SEED = 848
DEFAULT_ADAPTER_TIMEOUT = 30.0
MAX_ADAPTER_TIMEOUT = 86400.0

DEFAULT_RANDOM_COUNTS = {
    'parse_events': 95,
    'due_info': 40,
    'select_due': 35,
    'validate_config': 50,
    'plan_mirror_sync': 90,
    'detect_stagnation': 85,
    'wake_prepare': 35,
    'wake_evaluate_pass': 35,
    'wake_plan_delivery': 30,
    'wake_format_reasons': 35,
    'finalize_tick': 80,
    'select_prune_targets': 35,
    'check_event_keys': 33,
    'check_list_data': 33,
    'check_status_data': 42,
}


# ---------------------------------------------------------------------------
# 共通 I/O・比較ヘルパ
# ---------------------------------------------------------------------------


def _same_file(path_a, path_b):
    exp_a = os.path.expanduser(os.fspath(path_a))
    exp_b = os.path.expanduser(os.fspath(path_b))
    try:
        if os.path.exists(exp_a) and os.path.exists(exp_b):
            if os.path.samefile(exp_a, exp_b):
                return True
    except OSError:
        pass
    return os.path.realpath(exp_a) == os.path.realpath(exp_b)


def _chmod_created_dir_0700(path):
    """新規作成したディレクトリの mode を fd 経由で 0700 に確定する。"""
    base_flags = getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    opened_with_path = False
    try:
        dir_fd = os.open(path, os.O_RDONLY | base_flags)
    except PermissionError:
        o_path = getattr(os, 'O_PATH', None)
        if o_path is None:
            raise
        dir_fd = os.open(path, o_path | base_flags)
        opened_with_path = True
    try:
        if not opened_with_path:
            os.fchmod(dir_fd, 0o700)
            return
        try:
            os.fchmod(dir_fd, 0o700)
        except OSError as exc:
            if exc.errno != errno.EBADF:
                raise
            os.chmod(f'/proc/self/fd/{dir_fd}', 0o700)
    finally:
        os.close(dir_fd)


def _ensure_private_dir(path):
    """欠けた祖先ディレクトリを 1 段ずつ作成し、新規作成した段だけを 0700 にする。"""
    for ancestor in [*reversed(path.parents), path]:
        if ancestor == ancestor.parent:
            continue
        try:
            os.mkdir(ancestor, 0o700)
            created = True
        except FileExistsError:
            created = False
        if created:
            _chmod_created_dir_0700(ancestor)


def _write_atomic(path, write_fn, *, overwrite=False):
    target = Path(path).expanduser()
    if not overwrite and os.path.lexists(target):
        raise FileExistsError(f'出力先が既に存在します: {path}')
    _ensure_private_dir(target.parent)
    fd, tmp_path = tempfile.mkstemp(prefix='.core-difftest-', dir=os.fspath(target.parent))
    try:
        try:
            handle = os.fdopen(fd, 'w', encoding='utf-8')
        except BaseException:
            os.close(fd)
            raise
        with handle:
            write_fn(handle)
            handle.flush()
            os.fsync(handle.fileno())
        if overwrite:
            os.replace(tmp_path, target)
        else:
            os.link(tmp_path, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_path)


def _reject_json_constant(token):
    raise ValueError(f'RFC 8259 で禁止された JSON 定数です: {token}')


def _parse_finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f'非有限の JSON 浮動小数点数です: {token}')
    return value


def _write_jsonl(path, records, *, overwrite=False):
    def _write(handle):
        for record in records:
            line = json.dumps(record, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            handle.write(line.replace('\u2028', '\\u2028').replace('\u2029', '\\u2029'))
            handle.write('\n')

    _write_atomic(path, _write, overwrite=overwrite)


def _read_jsonl(path):
    records = []
    with open(Path(path).expanduser(), 'r', encoding='utf-8') as handle:
        for line_no, raw in enumerate(handle, start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(
                    stripped,
                    parse_constant=_reject_json_constant,
                    parse_float=_parse_finite_float,
                )
            except (json.JSONDecodeError, ValueError) as error:
                raise ValueError(f'ケース JSONL の {line_no} 行目が不正な JSON です: {error}') from error
            if not isinstance(obj, dict):
                raise ValueError(f'ケース JSONL の {line_no} 行目が JSON オブジェクトではありません')
            records.append(obj)
    return records


def _iso_utc(ts):
    return app._iso_utc(ts)


# 2 つの CPython fromisoformat の癖が複合した文字列:
# (a) 秒を省略したオフセット小数 (+HH:MM.fff) の受理 (gh-115225 系)
# (b) ゼロオフセット時の小数部無視 (gh-152079)
# 将来 +00:00:00.500 ((b) のみ) を追加する際も、本定数のゲートとは別個に扱うこと。
_ISO_QUIRK_ZERO_OFFSET_FRACTIONAL = '2023-11-14T22:13:20+00:00.500'


def _supports_iso_timestamp(value):
    """評価器 (app._parse_iso_ts) が指定文字列を受理できるか判定する。"""
    try:
        app._parse_iso_ts(value)
    except ValueError:
        return False
    return True


@contextlib.contextmanager
def _connect_rw(db_path):
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=5000')
        yield conn
    finally:
        conn.close()


def _create_checks_table(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS checks (
        name TEXT PRIMARY KEY,
        interval REAL NOT NULL,
        command TEXT NOT NULL,
        timeout REAL NOT NULL,
        skill TEXT NOT NULL,
        env TEXT NOT NULL DEFAULT '{}',
        fault_threshold INTEGER NOT NULL DEFAULT 3,
        enabled INTEGER NOT NULL DEFAULT 1,
        toml_order INTEGER NOT NULL DEFAULT 0,
        last_started TEXT,
        last_actual_started_at TEXT,
        last_outcome TEXT,
        fault_count INTEGER NOT NULL DEFAULT 0,
        prev_command TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL)''')


def _create_check_runs_table(conn, *, nullable_events_deferred=False):
    ed_col = 'events_deferred INTEGER DEFAULT 0' if nullable_events_deferred else 'events_deferred INTEGER NOT NULL DEFAULT 0'
    conn.execute(f'''CREATE TABLE IF NOT EXISTS check_runs (
        id INTEGER PRIMARY KEY,
        tick_id INTEGER NOT NULL,
        check_name TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL,
        exit_code INTEGER,
        outcome TEXT NOT NULL,
        stdout_excerpt TEXT NOT NULL DEFAULT '',
        stderr_excerpt TEXT NOT NULL DEFAULT '',
        {ed_col},
        clock_anomaly INTEGER NOT NULL DEFAULT 0)''')


def _create_check_ticks_table(conn, *, with_wake_disabled=True):
    extra = ', wake_disabled INTEGER NOT NULL DEFAULT 0' if with_wake_disabled else ''
    conn.execute(f'''CREATE TABLE IF NOT EXISTS check_ticks (
        id INTEGER PRIMARY KEY,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL,
        wake_failed INTEGER NOT NULL DEFAULT 0,
        unnotified_tasks INTEGER NOT NULL DEFAULT 0,
        checks_deferred INTEGER{extra})''')


def _create_check_tasks_table(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS check_tasks (
        task_id TEXT PRIMARY KEY,
        check_name TEXT NOT NULL,
        kind TEXT NOT NULL,
        dedup_key TEXT NOT NULL DEFAULT '',
        skill TEXT NOT NULL,
        needs_wake INTEGER NOT NULL DEFAULT 1,
        notified_at TEXT,
        last_wake_attempt_at TEXT,
        created_at TEXT NOT NULL)''')


def _remove_db_files(db_path):
    for suffix in ('', '-wal', '-shm'):
        with contextlib.suppress(OSError):
            os.unlink(f'{db_path}{suffix}')


# ---------------------------------------------------------------------------
# Python 実関数評価器 (期待出力の計算)
# ---------------------------------------------------------------------------


class _ScratchEnv:
    def __init__(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix='core-difftest-')
        self.counter = 0
        self._store_tmpl = Path(self.tmpdir.name) / '_tmpl_store.sqlite3'
        self._check_tmpl = Path(self.tmpdir.name) / '_tmpl_check.sqlite3'
        app.Store(self._store_tmpl)
        app.ensure_check_schema(self._check_tmpl)

    def close(self):
        self.tmpdir.cleanup()

    def next_db(self, *, schema='check'):
        self.counter += 1
        db_path = Path(self.tmpdir.name) / f'case_{self.counter}.sqlite3'
        src = self._check_tmpl if schema == 'check' else self._store_tmpl
        if src is not None:
            shutil.copyfile(src, db_path)
        return db_path


def _eval_parse_events(inp, _env):
    raw = base64.b64decode(inp['stdout_b64'])
    valid, events = app.parse_check_jsonl(raw)
    if not valid:
        return {'ok': True, 'op': 'parse_events', 'valid': False}
    return {
        'ok': True,
        'op': 'parse_events',
        'valid': True,
        'count': len(events),
        'events': [
            {'dedup_key': dk, 'title': title, 'body': body}
            for dk, title, body in events
        ],
    }


def _eval_due_info(inp, _env):
    try:
        is_due, group, anomaly, ls_ts, la_ts = app.check_due_info(
            inp['row'], float(inp['tick_started_ts']),
        )
    except ValueError:
        return {
            'ok': False,
            'op': 'due_info',
            'error': {'code': 'invalid_timestamp'},
        }
    return {
        'ok': True,
        'op': 'due_info',
        'is_due': bool(is_due),
        'priority_group': int(group),
        'clock_anomaly': bool(anomaly),
        'last_started_ts': ls_ts,
        'last_actual_started_at_ts': la_ts,
    }


def _eval_select_due(inp, env):
    db_path = env.next_db(schema='check')
    try:
        checks_cfg = []
        with _connect_rw(db_path) as conn, conn:
            for item in inp.get('checks', []):
                enabled = bool(item.get('enabled', True))
                toml_enabled = bool(item.get('toml_enabled', True))
                toml_order = int(item.get('toml_order', 0))
                conn.execute(
                    '''INSERT INTO checks(
                           name, interval, command, timeout, skill, env, fault_threshold,
                           enabled, toml_order, last_started, last_actual_started_at,
                           last_outcome, fault_count, prev_command, updated_at)
                       VALUES(?, ?, '["cmd"]', 10.0, 's', '{}', 3, ?, ?, ?, ?, ?, 0, '["/cmd"]', ?)''',
                    (
                        item['name'], float(item['interval']), int(enabled), toml_order,
                        item.get('last_started'), item.get('last_actual_started_at'),
                        item.get('last_outcome'), '2026-01-01T00:00:00+00:00',
                    ),
                )
                checks_cfg.append({
                    'name': item['name'],
                    'interval': float(item['interval']),
                    'command': '["cmd"]',
                    'command_identity': '["/cmd"]',
                    'argv': ['/cmd'],
                    'timeout': 10.0,
                    'skill': 's',
                    'env': {},
                    'fault_threshold': 3,
                    'enabled': toml_enabled,
                    'toml_order': toml_order,
                })
        tick_ts = float(inp['tick_started_ts'])
        selected = app.select_due_checks(db_path, checks_cfg, tick_ts)
        due_out = []
        for entry in selected:
            _, group, _, ls_ts, la_ts = app.check_due_info(entry, tick_ts)
            due_out.append({
                'name': entry['name'],
                'interval': float(entry['interval']),
                'toml_order': int(entry['toml_order']),
                'priority_group': int(group),
                'clock_anomaly': bool(entry['clock_anomaly']),
                'last_started': entry['last_started'],
                'last_actual_started_at': entry['last_actual_started_at'],
                'last_outcome': entry['last_outcome'],
                'last_started_ts': ls_ts,
                'last_actual_started_at_ts': la_ts,
            })
        return {'ok': True, 'op': 'select_due', 'count': len(due_out), 'due': due_out}
    finally:
        _remove_db_files(db_path)


def _eval_validate_config(inp, _env):
    ctx = inp['command_context']
    checkout_root = ctx['checkout_root']
    checkout_norm = os.path.normpath(checkout_root)
    resolved = ctx['resolved_commands']
    config_path = Path(checkout_norm) / 'checks.toml'
    config_str = os.fspath(config_path)

    candidate_to_target = {}
    real_to_is_file = {}
    for cmd_key, target in resolved.items():
        cand = Path(cmd_key) if os.path.isabs(cmd_key) else (Path(checkout_norm) / cmd_key)
        cand_str = os.fspath(cand)
        candidate_to_target[cand_str] = target
        candidate_to_target[os.path.normpath(cand_str)] = target
        real_to_is_file[target['real_path']] = bool(target['is_file'])

    def fake_git(args, cwd, deadline, mono_fn):
        sub = args[0] if args else ''
        if sub == 'rev-parse':
            return os.fsencode(checkout_norm) + b'\n'
        if sub == 'symbolic-ref':
            return b'main\n'
        return b''

    def fake_path_is_file(self):
        return os.fspath(self) == config_str

    def fake_path_read_text(self, *args, **kwargs):
        if os.fspath(self) == config_str:
            return ''
        raise FileNotFoundError(os.fspath(self))

    def fake_realpath(p, *, strict=False):
        p_str = os.fspath(p)
        p_norm = os.path.normpath(p_str)
        if p_str in (checkout_root, checkout_norm, config_str) or p_norm in (checkout_norm, config_str):
            return p_norm
        if p_str in candidate_to_target:
            return candidate_to_target[p_str]['real_path']
        if p_norm in candidate_to_target:
            return candidate_to_target[p_norm]['real_path']
        return p_norm

    def fake_path_resolve(self, strict=False):
        return Path(fake_realpath(self, strict=strict))

    def fake_os_isfile(p):
        p_str = os.fspath(p)
        if p_str == config_str:
            return True
        if p_str in real_to_is_file:
            return real_to_is_file[p_str]
        return False

    parsed_copy = copy.deepcopy(inp['config'])

    try:
        with mock.patch.object(app, '_run_git_checked', side_effect=fake_git), \
                mock.patch.object(Path, 'is_file', fake_path_is_file), \
                mock.patch.object(Path, 'read_text', fake_path_read_text), \
                mock.patch.object(app, '_read_regular_text_nonblocking', fake_path_read_text), \
                mock.patch.object(Path, 'resolve', fake_path_resolve), \
                mock.patch.object(app.tomllib, 'loads', return_value=parsed_copy), \
                mock.patch('os.path.realpath', side_effect=fake_realpath), \
                mock.patch('os.path.isfile', side_effect=fake_os_isfile):
            _root, _cfg_dir, validated, stagnation, core_engine = app.load_and_validate_checks_config(
                config_path, engine='python',
            )
    except app.CheckConfigError:
        return {'ok': True, 'op': 'validate_config', 'valid': False}

    return {
        'ok': True,
        'op': 'validate_config',
        'valid': True,
        'checks': validated,
        'task_stagnation': stagnation,
        'core_engine': core_engine,
    }


def _eval_plan_mirror_sync(inp, env):
    db_path = env.next_db(schema='check')
    try:
        existing_rows = inp['existing']
        checks_cfg = inp['checks']
        with _connect_rw(db_path) as conn, conn:
            for row in existing_rows:
                conn.execute(
                    '''INSERT INTO checks(
                           name, interval, command, timeout, skill, env, fault_threshold,
                           enabled, toml_order, last_started, last_actual_started_at,
                           last_outcome, fault_count, prev_command, updated_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?)''',
                    (
                        row['name'], float(row['interval']), row['command'],
                        float(row['timeout']), row['skill'], row['env'],
                        int(row['fault_threshold']), int(bool(row['enabled'])),
                        int(row['toml_order']), int(row['fault_count']),
                        row['prev_command'], '1970-01-01T00:00:00+00:00',
                    ),
                )

        app.sync_checks_mirror(db_path, checks_cfg, '2026-01-01T00:00:00.000000+00:00')

        with _connect_rw(db_path) as conn:
            after_by_name = {
                row['name']: dict(row)
                for row in conn.execute('SELECT * FROM checks')
            }

        existing_by_name = {row['name']: row for row in existing_rows}
        seen = set()
        ops = []

        for item in checks_cfg:
            name = item['name']
            seen.add(name)
            post = after_by_name[name]
            post_val = {
                'name': post['name'],
                'interval': float(post['interval']),
                'command': post['command'],
                'timeout': float(post['timeout']),
                'skill': post['skill'],
                'env': post['env'],
                'fault_threshold': int(post['fault_threshold']),
                'enabled': bool(post['enabled']),
                'toml_order': int(post['toml_order']),
                'fault_count': int(post['fault_count']),
                'prev_command': post['prev_command'],
            }
            if name not in existing_by_name:
                ops.append({'action': 'insert', **post_val})
            else:
                prev = existing_by_name[name]
                changed = (
                    float(prev['interval']) != post_val['interval']
                    or prev['command'] != post_val['command']
                    or float(prev['timeout']) != post_val['timeout']
                    or prev['skill'] != post_val['skill']
                    or prev['env'] != post_val['env']
                    or int(prev['fault_threshold']) != post_val['fault_threshold']
                    or bool(prev['enabled']) != post_val['enabled']
                    or int(prev['toml_order']) != post_val['toml_order']
                    or int(prev['fault_count']) != post_val['fault_count']
                    or prev['prev_command'] != post_val['prev_command']
                )
                if changed:
                    ops.append({'action': 'update', **post_val})

        for prev in existing_rows:
            name = prev['name']
            if name in seen:
                continue
            post = after_by_name[name]
            if bool(prev['enabled']) != bool(post['enabled']) or int(prev['fault_count']) != int(post['fault_count']):
                ops.append({
                    'action': 'disable',
                    'name': name,
                    'enabled': bool(post['enabled']),
                    'fault_count': int(post['fault_count']),
                })

        return {'ok': True, 'op': 'plan_mirror_sync', 'count': len(ops), 'ops': ops}
    finally:
        _remove_db_files(db_path)


def _eval_detect_stagnation(inp, env):
    db_path = env.next_db(schema='check')
    try:
        open_notice = inp['open_notice']
        seeded_ids = set()
        with _connect_rw(db_path) as conn, conn:
            for c in inp['candidates']:
                tid = c['task_id']
                seeded_ids.add(tid)
                req = ''
                if open_notice is not None and open_notice['task_id'] == tid:
                    req = open_notice['request']
                updated_at = c.get('updated_at')
                if updated_at is None:
                    updated_at = c['created_at']
                claimed_at = c.get('claimed_at') or ''
                conn.execute(
                    '''INSERT INTO tasks(id, title, request, pane, run, result, remaining,
                                         lane, decision_id, created_at, updated_at, machine, kind, done_when, claimed_at)
                       VALUES(?, ?, ?, '', '', '', '', ?, NULL, ?, ?, '', 'monitor', 'done', ?)''',
                    (tid, f't {tid}', req, c['lane'], c['created_at'], updated_at, claimed_at),
                )
                is_notice = bool(c.get('is_stagnation_notice')) or c['kind'] == 'stagnation'
                if c['kind'] or is_notice:
                    ct_kind = 'stagnation' if is_notice else c['kind']
                    conn.execute(
                        '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill,
                                                   needs_wake, notified_at, last_wake_attempt_at, created_at)
                           VALUES(?, 'c1', ?, '', 's', 0, NULL, NULL, ?)''',
                        (tid, ct_kind, c['created_at']),
                    )
            if open_notice is not None and open_notice['task_id'] not in seeded_ids:
                nid = open_notice['task_id']
                lane = open_notice.get('lane') or 'todo'
                ts = '2020-01-01T00:00:00.000000+00:00'
                conn.execute(
                    '''INSERT INTO tasks(id, title, request, pane, run, result, remaining,
                                         lane, decision_id, created_at, updated_at, machine, kind, done_when)
                       VALUES(?, 'notice', ?, '', '', '', '', ?, NULL, ?, ?, '', 'monitor', 'done')''',
                    (nid, open_notice['request'], lane, ts, ts),
                )
                conn.execute(
                    '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill,
                                               needs_wake, notified_at, last_wake_attempt_at, created_at)
                       VALUES(?, 'task-stagnation', 'stagnation', '', '', 0, NULL, NULL, ?)''',
                    (nid, ts),
                )
            last_done_at = inp['last_done_at']
            last_done_request = inp.get('last_done_request') or ''
            if last_done_at is not None:
                did = 'seed-done-stagnation'
                while did in seeded_ids or (open_notice is not None and open_notice['task_id'] == did):
                    did += '_'
                conn.execute(
                    '''INSERT INTO tasks(id, title, request, pane, run, result, remaining,
                                         lane, decision_id, created_at, updated_at, machine, kind, done_when)
                       VALUES(?, 'done', ?, '', '', '', '', 'done', NULL, ?, ?, '', 'monitor', 'done')''',
                    (did, last_done_request, last_done_at, last_done_at),
                )
                conn.execute(
                    '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill,
                                               needs_wake, notified_at, last_wake_attempt_at, created_at)
                       VALUES(?, 'task-stagnation', 'stagnation', '', '', 0, NULL, NULL, ?)''',
                    (did, last_done_at),
                )

        res = app.detect_task_stagnation(db_path, float(inp['now_ts']), inp['config'])
        action = res['action']
        if action == 'disabled':
            return {'ok': True, 'op': 'detect_stagnation', 'action': 'disabled'}
        if action == 'none':
            out = {'ok': True, 'op': 'detect_stagnation', 'action': 'none', 'reason': res['reason']}
            if 'oldest_task_id' in res:
                out['oldest_task_id'] = res['oldest_task_id']
            return out
        if action == 'suppressed':
            return {
                'ok': True,
                'op': 'detect_stagnation',
                'action': 'suppressed',
                'reason': res['reason'],
                'last_done_at': res['last_done_at'],
                'oldest_task_id': res['oldest_task_id'],
            }

        with _connect_rw(db_path) as conn:
            t_row = conn.execute('SELECT * FROM tasks WHERE id=?', (res['task_id'],)).fetchone()
            ct_row = conn.execute('SELECT * FROM check_tasks WHERE task_id=?', (res['task_id'],)).fetchone()

        if action == 'updated':
            new_req = t_row['request']
            return {
                'ok': True,
                'op': 'detect_stagnation',
                'action': 'updated',
                'task_id': res['task_id'],
                'oldest_task_id': res['oldest_task_id'],
                'request': new_req,
                'request_changed': new_req != open_notice['request'],
            }

        if action == 'created':
            return {
                'ok': True,
                'op': 'detect_stagnation',
                'action': 'created',
                'oldest_task_id': res['oldest_task_id'],
                'task': {
                    'check_name': ct_row['check_name'],
                    'kind': ct_row['kind'],
                    'dedup_key': ct_row['dedup_key'],
                    'title': t_row['title'],
                    'request': t_row['request'],
                    'remaining': t_row['remaining'],
                    'lane': t_row['lane'],
                    'task_kind': t_row['kind'],
                    'done_when': t_row['done_when'],
                    'skill': ct_row['skill'],
                    'needs_wake': int(ct_row['needs_wake']),
                },
            }
        raise ValueError(f'unexpected action {action!r}')
    finally:
        _remove_db_files(db_path)


def _eval_wake_prepare(inp, env):
    db_path = env.next_db(schema='check')
    try:
        rows = inp['rows']
        with _connect_rw(db_path) as conn, conn:
            for r in rows:
                if r['task'] is not None:
                    t = r['task']
                    conn.execute(
                        '''INSERT INTO tasks(id, title, request, pane, run, result, remaining,
                                             lane, decision_id, created_at, updated_at, machine, kind, done_when)
                           VALUES(?, ?, '', ?, ?, '', '', ?, NULL, ?, ?, '', 'monitor', 'dw')''',
                        (r['task_id'], r['task_id'], t['pane'], t['run'], t['lane'], r['created_at'], r['created_at']),
                    )
                conn.execute(
                    '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill,
                                               needs_wake, notified_at, last_wake_attempt_at, created_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (
                        r['task_id'], r['check_name'], r['kind'], r['dedup_key'], r['skill'],
                        int(bool(r['needs_wake'])), r['notified_at'],
                        r['last_wake_attempt_at'], r['created_at'],
                    ),
                )

        captured_candidates = []

        def capture_deliver(candidate, _timeout):
            captured_candidates.append(dict(candidate))
            return False

        app.run_wake_pass(
            db_path,
            now_iso_fn=lambda: '2026-01-01T00:00:00.000000+00:00',
            skip_task_ids=inp['skip_task_ids'],
            pass_budget=1e9,
            item_timeout=1.0,
            cb_limit=max(1, len(rows) + 10),
            deliver_fn=capture_deliver,
            delivery_enabled=bool(inp['delivery_enabled']),
        )

        with _connect_rw(db_path) as conn:
            after = {
                row['task_id']: dict(row)
                for row in conn.execute('SELECT task_id, needs_wake, notified_at FROM check_tasks')
            }

        recovery_ids = []
        recovery_items = []
        for r in rows:
            tid = r['task_id']
            if bool(r['needs_wake']) and after[tid]['needs_wake'] == 0:
                preserves = after[tid]['notified_at'] == r['notified_at']
                recovery_ids.append(tid)
                recovery_items.append({
                    'task_id': tid,
                    'needs_wake': 0,
                    'preserves_notified_at': preserves,
                })
        sets_notified_at = any(not item['preserves_notified_at'] for item in recovery_items)
        delivery_enabled = bool(inp['delivery_enabled'])
        return {
            'ok': True,
            'op': 'wake_prepare',
            'recovery': {
                'task_ids': recovery_ids,
                'items': recovery_items,
                'sets_notified_at': sets_notified_at,
            },
            'delivery_enabled': delivery_enabled,
            'selection_skipped': not delivery_enabled,
            'candidates': captured_candidates if delivery_enabled else None,
        }
    finally:
        _remove_db_files(db_path)


def _eval_wake_evaluate_pass(inp, env):
    db_path = env.next_db(schema='check')
    try:
        candidates = inp['candidates']
        outcomes = inp['outcomes']
        with _connect_rw(db_path) as conn, conn:
            for c in candidates:
                conn.execute(
                    '''INSERT INTO tasks(id, title, request, pane, run, result, remaining,
                                         lane, decision_id, created_at, updated_at, machine, kind, done_when)
                       VALUES(?, ?, '', '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor', 'dw')''',
                    (c['task_id'], c['task_id'], c['created_at'], c['created_at']),
                )
                conn.execute(
                    '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill,
                                               needs_wake, notified_at, last_wake_attempt_at, created_at)
                       VALUES(?, ?, ?, ?, ?, 1, NULL, ?, ?)''',
                    (
                        c['task_id'], c['check_name'], c['kind'], c['dedup_key'], c['skill'],
                        c['last_wake_attempt_at'], c['created_at'],
                    ),
                )

        max_rem = max((float(o['remaining_budget_sec']) for o in outcomes), default=0.0)
        pass_budget = max(1000.0, max_rem + 100.0)
        init_calls = [0]
        idx_box = [0]
        post_deliver = [False]
        attempted_order = []

        def fake_mono():
            if init_calls[0] < 3:
                init_calls[0] += 1
                return 0.0
            if post_deliver[0]:
                post_deliver[0] = False
                return 0.0
            return pass_budget - float(outcomes[idx_box[0]]['remaining_budget_sec'])

        def fake_now_iso():
            return outcomes[idx_box[0]]['attempt_at']

        def fake_deliver(candidate, _timeout):
            i = idx_box[0]
            expected_tid = outcomes[i]['task_id']
            if candidate['task_id'] != expected_tid:
                raise AssertionError(
                    f"wake_evaluate_pass outcome[{i}] task_id mismatch: "
                    f"expected {expected_tid!r}, got {candidate['task_id']!r}"
                )
            attempted_order.append((candidate['task_id'], bool(outcomes[i]['delivered'])))
            idx_box[0] += 1
            post_deliver[0] = True
            return bool(outcomes[i]['delivered'])

        failed_ids, truncated, attempted = app.run_wake_pass(
            db_path,
            now_iso_fn=fake_now_iso,
            mono_fn=fake_mono,
            pass_budget=pass_budget,
            item_timeout=float(inp['item_timeout_sec']),
            cb_limit=int(inp['cb_limit']),
            deliver_fn=fake_deliver,
            delivery_enabled=True,
        )

        with _connect_rw(db_path) as conn:
            after = {
                row['task_id']: dict(row)
                for row in conn.execute('SELECT task_id, needs_wake, notified_at, last_wake_attempt_at FROM check_tasks')
            }

        transitions = []
        failed_list = []
        for tid, delivered in attempted_order:
            row = after[tid]
            if delivered:
                transitions.append({
                    'task_id': tid,
                    'delivered': True,
                    'needs_wake': int(row['needs_wake']),
                    'notified_at': row['notified_at'],
                    'last_wake_attempt_at': row['last_wake_attempt_at'],
                    'preserves_notified_at': False,
                })
            else:
                failed_list.append(tid)
                transitions.append({
                    'task_id': tid,
                    'delivered': False,
                    'needs_wake': int(row['needs_wake']),
                    'notified_at': row['notified_at'],
                    'last_wake_attempt_at': row['last_wake_attempt_at'],
                    'preserves_notified_at': row['notified_at'] is None,
                })

        assert set(failed_list) == failed_ids
        return {
            'ok': True,
            'op': 'wake_evaluate_pass',
            'transitions': transitions,
            'failed_task_ids': failed_list,
            'truncated': bool(truncated),
            'attempted_count': int(attempted),
        }
    finally:
        _remove_db_files(db_path)


class _StopAfterIssue(Exception):
    pass


def _eval_wake_plan_delivery(inp, _env):
    cand = inp['candidate']
    issue_res = inp['issue_result']
    timeout = 5.0
    mono_calls = [0]
    captured = {}

    def fake_mono():
        mono_calls[0] += 1
        if mono_calls[0] <= 2:
            return 0.0
        rem = float(issue_res['remaining_after_issue']) if issue_res is not None else 0.0
        return timeout - rem

    def fake_subproc(argv, **kwargs):
        subcmd = argv[1]
        if subcmd == 'issue-periodic':
            req_idx = argv.index('--req')
            captured['issue_periodic_args'] = argv[req_idx + 2:-1]
            captured['issue_message'] = argv[-1]
            if issue_res is None:
                raise _StopAfterIssue()
            return (
                issue_res['exit_code'],
                b'',
                issue_res['stderr'].encode('utf-8'),
                bool(issue_res['timed_out']),
            )
        if subcmd == 'send':
            req_idx = argv.index('--req')
            captured['send_periodic_args'] = argv[req_idx + 2:-1]
            captured['send_message'] = argv[-1]
            return (0, b'', b'', False)
        raise AssertionError(f'unexpected subcmd: {subcmd}')

    with mock.patch.object(app, '_run_subprocess_bounded', side_effect=fake_subproc):
        try:
            ok, err_msg = app._deliver_wake_run_inbox(
                cand,
                run_inbox_bin='run-inbox.sh',
                run_id_box=['run-1'],
                timeout=timeout,
                mono_fn=fake_mono,
            )
        except _StopAfterIssue:
            issue_msg = captured['issue_message']
            return {
                'ok': True,
                'op': 'wake_plan_delivery',
                'body': issue_msg.removeprefix('[check] '),
                'issue_periodic_args': captured['issue_periodic_args'],
                'issue_message': issue_msg,
                'post_issue': None,
            }

    issue_msg = captured['issue_message']
    body = issue_msg.removeprefix('[check] ')
    if 'send_message' in captured:
        issue_status = 'issued' if captured['send_periodic_args'] == ['--periodic', 'check'] else 'unsupported'
        post_issue = {
            'issue_status': issue_status,
            'should_send': True,
            'send_periodic_args': captured['send_periodic_args'],
            'send_message': captured['send_message'],
            'error': None,
        }
    else:
        assert not ok
        if err_msg == 'send timeout':
            issue_status = 'issued' if (not issue_res['timed_out'] and issue_res['exit_code'] == 0) else 'unsupported'
            send_periodic_args = ['--periodic', 'check'] if issue_status == 'issued' else []
        else:
            issue_status = 'failed'
            send_periodic_args = []
        post_issue = {
            'issue_status': issue_status,
            'should_send': False,
            'send_periodic_args': send_periodic_args,
            'send_message': None,
            'error': err_msg,
        }

    return {
        'ok': True,
        'op': 'wake_plan_delivery',
        'body': body,
        'issue_periodic_args': captured['issue_periodic_args'],
        'issue_message': issue_msg,
        'post_issue': post_issue,
    }


def _eval_wake_format_reasons(inp, _env):
    reasons = inp['reasons']
    limit = int(inp['limit'])
    sanitized = [app._sanitize_wake_failure_reason(r, limit) for r in reasons]
    formatted = '' if not sanitized else ' reasons=[' + '; '.join(sanitized) + ']'
    default_formatted = app._format_wake_failure_reasons(reasons)
    return {
        'ok': True,
        'op': 'wake_format_reasons',
        'sanitized': sanitized,
        'formatted': formatted,
        'default_limit_formatted': default_formatted,
    }


def _eval_finalize_tick(inp, env):
    db_path = env.next_db(schema='check')
    try:
        tick_id = int(inp['tick_id'])
        with _connect_rw(db_path) as conn, conn:
            if tick_id > 1:
                conn.execute(
                    '''INSERT INTO check_ticks(id, started_at, finished_at, status,
                                               wake_failed, unnotified_tasks, checks_deferred, wake_disabled)
                       VALUES(?, '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:01+00:00', 'ok', 0, 0, 0, 0)''',
                    (tick_id - 1,),
                )
            unnotified = inp['unnotified_tasks']
            if unnotified is not None:
                for i in range(int(unnotified)):
                    tid = f'unnotified-{i}'
                    conn.execute(
                        '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill,
                                                   needs_wake, notified_at, last_wake_attempt_at, created_at)
                           VALUES(?, 'c', 'event', ?, 's', 1, NULL, NULL, '2020-01-01T00:00:00+00:00')''',
                        (tid, f'k{i}'),
                    )

        started_ts = app._parse_iso_ts(inp['started_at'])
        finished_ts = app._parse_iso_ts(inp['finished_at'])
        proposed = inp['proposed_status']
        deferred = inp['checks_deferred']
        wake_failed = int(inp['wake_failed'])
        elapsed_sec = float(inp['elapsed_sec'])
        end_wake_skipped = bool(inp['end_wake_skipped'])
        db_error = inp['db_error']
        error_msg = inp['error_msg']

        tick_budget = 100.0
        wake_pass_budget = 20.0
        finalize_reserve = 10.0
        # end_work_deadline = 90.0, stagnation_deadline = 70.0
        end_work_deadline = tick_budget - finalize_reserve
        phase = ['start']
        end_wake_mono_calls = [0]
        orig_check_db = app._check_db

        def fake_now():
            return finished_ts if phase[0] == 'finalize' else started_ts

        class _RecordingOTel(app._OTelMetricsBatch):
            def flush(self):
                return None

        otel_batch = _RecordingOTel({'url': 'http://127.0.0.1:0', 'service_name': 'cue'})

        def tracked_mono():
            p = phase[0]
            if p == 'start':
                return 0.0
            if p == 'mirror_abort':
                phase[0] = 'finalize'
                return end_work_deadline + 1.0
            if p == 'step6_abort':
                phase[0] = 'finalize'
                return end_work_deadline
            if p == 'step6_skip':
                return 50.0
            if p == 'end_work':
                return 50.0
            if p == 'end_wake_skip':
                end_wake_mono_calls[0] += 1
                if end_wake_mono_calls[0] >= 2:
                    phase[0] = 'finalize'
                return end_work_deadline
            if p == 'finalize':
                return elapsed_sec
            return 0.0

        def fake_wake_pass(dbp, **kwargs):
            out_set = kwargs.get('failed_ids_out')
            if 'skip_task_ids' in kwargs:
                # step (7) end wake: step (8) prune runs next unless end_wake_skipped
                return set(), False, 0
            failed = {f'wf-{i}' for i in range(wake_failed)}
            if out_set is not None:
                out_set.update(failed)
            return failed, False, wake_failed

        def fake_load_config(_cfg_path, **_kw):
            if proposed == 'config_error':
                phase[0] = 'finalize'
                raise app.CheckConfigError(error_msg or 'config error')
            if proposed == 'aborted' and deferred is None:
                phase[0] = 'mirror_abort'
            return (
                '/repo',
                Path('/repo'),
                [{'name': 'c0'}],
                {'enabled': False, 'threshold_seconds': 7200},
                {k: 'python' for k in app.CORE_ENGINE_KEYS},
            )

        def fake_sync_mirror(*_a, **_kw):
            if proposed == 'failed' and deferred is None:
                phase[0] = 'finalize'
                raise sqlite3.OperationalError(error_msg or 'mirror failed')

        def fake_select_due(_dbp, _cfg, _ts):
            if proposed == 'aborted':
                phase[0] = 'step6_abort'
                return [{'name': f'c{i}', 'timeout': 10.0} for i in range(int(deferred or 0))]
            if proposed in ('ok', 'failed'):
                count = int(deferred or 0)
                if count == 0:
                    return []
                phase[0] = 'step6_skip'
                return [{'name': 'ok0', 'timeout': 10.0}] + [
                    {'name': f'def{i}', 'timeout': 1000.0} for i in range(count)
                ]
            return []

        def fake_run_cmd(*_a, **_kw):
            return 0, b'', b'', False, False

        def fake_commit_retry(*_a, **_kw):
            return {'run_id': 1, 'outcome': 'ok_silent', 'events_deferred': 0, 'created_task_ids': []}

        def fake_detect_stagnation(*_a, **_kw):
            if end_wake_skipped:
                phase[0] = 'end_wake_skip'
            else:
                phase[0] = 'end_work'
            if proposed == 'failed':
                raise sqlite3.OperationalError(error_msg or 'stagnation failed')
            return {'action': 'none', 'reason': 'no_candidates'}

        def fake_prune(*_a, **_kw):
            phase[0] = 'finalize'
            return True

        @contextlib.contextmanager
        def fake_check_db(dbp, *, busy_timeout_ms=5000):
            if db_error is not None and phase[0] == 'finalize':
                raise sqlite3.OperationalError(db_error)
            with orig_check_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                yield conn

        stderr_buf = io.StringIO()
        with mock.patch.object(cue_otel, '_otel_metrics_from_env', return_value=otel_batch), \
                mock.patch.object(app, 'load_core_engine_config', return_value=app.default_core_engine_config()), \
                mock.patch.object(app, 'run_wake_pass', side_effect=fake_wake_pass), \
                mock.patch.object(app, 'load_and_validate_checks_config', side_effect=fake_load_config), \
                mock.patch.object(app, 'sync_checks_mirror', side_effect=fake_sync_mirror), \
                mock.patch.object(app, 'select_due_checks', side_effect=fake_select_due), \
                mock.patch.object(app, 'run_check_command', side_effect=fake_run_cmd), \
                mock.patch.object(app, '_commit_check_run_with_retry', side_effect=fake_commit_retry), \
                mock.patch.object(app, 'detect_task_stagnation', side_effect=fake_detect_stagnation), \
                mock.patch.object(app, 'prune_check_history', side_effect=fake_prune), \
                mock.patch.object(app, '_check_db', side_effect=fake_check_db), \
                contextlib.redirect_stderr(stderr_buf):
            # phase 遷移:
            # - end_wake_skipped=False: detect_stagnation が phase='end_work' (mono=50.0 < 90.0) を維持し、
            #   step (7) end wake と step (8) prune を通常通過してから fake_prune が phase='finalize' に切り替える。
            # - end_wake_skipped=True: detect_stagnation が phase='end_wake_skip' に切り替え、
            #   step (7) / (8) の 2 回の tracked_mono() 呼び出しに end_work_deadline を返したあと phase='finalize' へ遷移する。
            result_body, exit_code = app.run_check_tick(
                db_path,
                Path('/repo/checks.toml'),
                now_fn=fake_now,
                mono_fn=tracked_mono,
                tick_budget=tick_budget,
                wake_pass_budget=wake_pass_budget,
                finalize_reserve=finalize_reserve,
                wake_enabled=True,
            )

        with _connect_rw(db_path) as conn:
            tick_row = dict(conn.execute('SELECT * FROM check_ticks WHERE id=?', (tick_id,)).fetchone())

        if tick_row['status'] == 'running':
            tick_update = None
        else:
            tick_update = {
                'tick_id': int(tick_row['id']),
                'finished_at': tick_row['finished_at'],
                'status': tick_row['status'],
                'wake_failed': int(tick_row['wake_failed']),
                'unnotified_tasks': tick_row['unnotified_tasks'],
                'checks_deferred': tick_row['checks_deferred'],
            }

        stderr_text = stderr_buf.getvalue()
        end_wake_truncated = re.search(
            r'^warning: check tick wake issue \(wake_failed=\d+, truncated=True, unnotified=(?:None|\d+)\)',
            stderr_text,
            re.MULTILINE,
        ) is not None

        payload = otel_batch.build_payload()
        otel_status = None
        otel_dur = None
        otel_buckets = None
        for metric in payload['resourceMetrics'][0]['scopeMetrics'][0]['metrics']:
            if metric['name'] == 'cue.tick.runs':
                otel_status = metric['sum']['dataPoints'][0]['attributes'][0]['value']['stringValue']
            elif metric['name'] == 'cue.tick.duration':
                dp = metric['histogram']['dataPoints'][0]
                otel_dur = float(dp['sum'])
                otel_buckets = [float(b) for b in dp['explicitBounds']]

        # Note: if input started_at / finished_at had e.g. 'Z' or non-microsecond format,
        # app.run_check_tick formats via _iso_utc; generated inputs use _iso_utc format so they match identically.
        return {
            'ok': True,
            'op': 'finalize_tick',
            'tick_update': tick_update,
            'result_body': result_body,
            'exit_code': int(exit_code),
            'end_wake_truncated': end_wake_truncated,
            'otel': {
                'status': otel_status,
                'duration_sec': otel_dur,
                'duration_buckets': otel_buckets,
            },
        }
    finally:
        _remove_db_files(db_path)


def _eval_select_prune_targets(inp, env):
    db_runs = env.next_db(schema='check')
    db_ticks = env.next_db(schema='check')
    try:
        cutoff_at = inp['cutoff_at']
        current_tick_id = int(inp['current_tick_id'])
        batch_size = int(inp['batch_size'])
        runs = inp['runs']
        ticks = inp['ticks']

        with _connect_rw(db_runs) as conn, conn:
            for r in runs:
                conn.execute(
                    '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at,
                                              exit_code, outcome, stdout_excerpt, stderr_excerpt,
                                              events_deferred, clock_anomaly)
                       VALUES(?, ?, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)''',
                    (int(r['id']), int(r['tick_id']), r['started_at'], r['started_at']),
                )
            for t in ticks:
                conn.execute(
                    '''INSERT INTO check_ticks(id, started_at, finished_at, status,
                                               wake_failed, unnotified_tasks, checks_deferred, wake_disabled)
                       VALUES(?, ?, ?, 'ok', 0, 0, 0, 0)''',
                    (int(t['id']), t['started_at'], t['started_at']),
                )

        before_runs = {int(r['id']) for r in runs}
        before_ticks = {int(t['id']) for t in ticks}

        # Phase 1: select up to 1 batch of expired runs using prune_check_history.
        run_calls = [0]

        def mono_stop_after_one_run_batch():
            run_calls[0] += 1
            return 0.0 if run_calls[0] == 1 else 100.0

        ok_runs = app.prune_check_history(
            db_runs, current_tick_id, cutoff_at,
            batch_size=batch_size, deadline=10.0, mono_fn=mono_stop_after_one_run_batch,
        )
        # Normal completion calls mono_fn twice: once at start (0.0) and once after
        # batch 1 (100.0) to stop before batch 2 / tick pruning (ok_runs=False, run_calls=2).
        # Fewer than 2 calls means real-time deadline or contention aborted before batch 1.
        if not ok_runs and run_calls[0] < 2:
            raise RuntimeError('select_prune_targets の run 抽出で prune_check_history が deadline 切れになりました')
        with _connect_rw(db_runs) as conn:
            after_runs = {row[0] for row in conn.execute('SELECT id FROM check_runs')}
        selected_run_ids = sorted(before_runs - after_runs)
        selected_run_set = set(selected_run_ids)

        # Phase 2: select up to 1 batch of eligible ticks given remaining runs and has_runs.
        # Seed remaining runs (and any tick flagged has_runs=True) with started_at=cutoff_at
        # so Phase 1 finds 0 expired runs and exits immediately into Phase 2.
        with _connect_rw(db_ticks) as conn, conn:
            for t in ticks:
                conn.execute(
                    '''INSERT INTO check_ticks(id, started_at, finished_at, status,
                                               wake_failed, unnotified_tasks, checks_deferred, wake_disabled)
                       VALUES(?, ?, ?, 'ok', 0, 0, 0, 0)''',
                    (int(t['id']), t['started_at'], t['started_at']),
                )
            ticks_with_seeded_runs = set()
            for r in runs:
                rid = int(r['id'])
                if rid not in selected_run_set:
                    tid = int(r['tick_id'])
                    ticks_with_seeded_runs.add(tid)
                    conn.execute(
                        '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at,
                                                  exit_code, outcome, stdout_excerpt, stderr_excerpt,
                                                  events_deferred, clock_anomaly)
                           VALUES(?, ?, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)''',
                        (rid, tid, cutoff_at, cutoff_at),
                    )
            next_synth_id = max(before_runs, default=0) + 1
            for t in ticks:
                tid = int(t['id'])
                if bool(t['has_runs']) and tid not in ticks_with_seeded_runs:
                    conn.execute(
                        '''INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at,
                                                  exit_code, outcome, stdout_excerpt, stderr_excerpt,
                                                  events_deferred, clock_anomaly)
                           VALUES(?, ?, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)''',
                        (next_synth_id, tid, cutoff_at, cutoff_at),
                    )
                    next_synth_id += 1

        tick_calls = [0]

        def mono_stop_after_one_tick_batch():
            tick_calls[0] += 1
            return 0.0 if tick_calls[0] <= 2 else 100.0

        ok_ticks = app.prune_check_history(
            db_ticks, current_tick_id, cutoff_at,
            batch_size=batch_size, deadline=10.0, mono_fn=mono_stop_after_one_tick_batch,
        )
        # If no ticks are eligible, prune_check_history returns True (tick_calls=2).
        # If >=1 tick batch is deleted, iteration 2 calls mono_fn a 3rd time (100.0) and
        # returns False. Returning False with fewer than 3 calls means real-time deadline
        # or contention aborted before batch 1 of check_ticks could complete.
        if not ok_ticks and tick_calls[0] < 3:
            raise RuntimeError('select_prune_targets の tick 抽出で prune_check_history が deadline 切れになりました')
        with _connect_rw(db_ticks) as conn:
            after_ticks = {row[0] for row in conn.execute('SELECT id FROM check_ticks')}

        return {
            'ok': True,
            'op': 'select_prune_targets',
            'run_ids': selected_run_ids,
            'tick_ids': sorted(before_ticks - after_ticks),
        }
    finally:
        _remove_db_files(db_runs)
        _remove_db_files(db_ticks)


def _eval_check_event_keys(inp, env):
    db_path = env.next_db(schema='store')
    try:
        rows = inp['check_tasks']
        if rows is not None:
            with _connect_rw(db_path) as conn, conn:
                _create_check_tasks_table(conn)
                for idx, row in enumerate(rows):
                    conn.execute(
                        '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill,
                                                   needs_wake, notified_at, last_wake_attempt_at, created_at)
                           VALUES(?, ?, ?, ?, 's', 0, NULL, NULL, '2026-01-01T00:00:00+00:00')''',
                        (f't_{idx}', row['check_name'], row['kind'], row['dedup_key']),
                    )
        keys = app.check_event_keys(db_path, inp['check_name'], inp['keys'])
        with app._check_readonly_db(db_path) as conn:
            table_present = conn is not None and app._table_exists(conn, 'check_tasks')
        return {
            'ok': True,
            'op': 'check_event_keys',
            'table_present': bool(table_present),
            'keys': keys,
        }
    finally:
        _remove_db_files(db_path)


def _eval_check_list_data(inp, env):
    db_path = env.next_db(schema='store')
    try:
        checks = inp['checks']
        runs = inp['check_runs']
        with _connect_rw(db_path) as conn, conn:
            if checks is not None:
                _create_checks_table(conn)
                for row in checks:
                    conn.execute(
                        '''INSERT INTO checks(
                               name, interval, command, timeout, skill, env, fault_threshold,
                               enabled, toml_order, last_started, last_actual_started_at,
                               last_outcome, fault_count, prev_command, updated_at)
                           VALUES(?, ?, ?, ?, ?, '{}', ?, ?, ?, NULL, NULL, NULL, ?, '', '2026-01-01T00:00:00+00:00')''',
                        (
                            row['name'], float(row['interval']), row['command'],
                            float(row['timeout']), row['skill'], int(row['fault_threshold']),
                            int(bool(row['enabled'])), int(row['toml_order']), int(row['fault_count']),
                        ),
                    )
            if runs is not None:
                _create_check_runs_table(conn, nullable_events_deferred=True)
                for row in runs:
                    conn.execute(
                        '''INSERT INTO check_runs(
                               id, tick_id, check_name, started_at, finished_at, exit_code,
                               outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
                           VALUES(?, 1, ?, ?, ?, ?, ?, '', '', 0, 0)''',
                        (
                            int(row['id']), row['check_name'], row['started_at'],
                            row['finished_at'], row['exit_code'], row['outcome'],
                        ),
                    )
        data = app.check_list_data(db_path, include_diagnostics=bool(inp['include_diagnostics']))
        with app._check_readonly_db(db_path) as conn:
            table_present = conn is not None and app._table_exists(conn, 'checks')
        return {
            'ok': True,
            'op': 'check_list_data',
            'table_present': bool(table_present),
            'checks': data['checks'],
        }
    finally:
        _remove_db_files(db_path)


def _seed_check_ticks_table(conn, ticks):
    has_wake_disabled = any('wake_disabled' in t for t in ticks) or not ticks
    _create_check_ticks_table(conn, with_wake_disabled=has_wake_disabled)
    for t in ticks:
        if has_wake_disabled:
            conn.execute(
                '''INSERT INTO check_ticks(
                       id, started_at, finished_at, status, wake_failed,
                       unnotified_tasks, checks_deferred, wake_disabled)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    int(t['id']), t['started_at'], t['finished_at'], t['status'],
                    int(t['wake_failed']), int(t['unnotified_tasks']),
                    t['checks_deferred'], int(t.get('wake_disabled', 0)),
                ),
            )
        else:
            conn.execute(
                '''INSERT INTO check_ticks(
                       id, started_at, finished_at, status, wake_failed,
                       unnotified_tasks, checks_deferred)
                   VALUES(?, ?, ?, ?, ?, ?, ?)''',
                (
                    int(t['id']), t['started_at'], t['finished_at'], t['status'],
                    int(t['wake_failed']), int(t['unnotified_tasks']),
                    t['checks_deferred'],
                ),
            )


def _eval_check_status_data(inp, env):
    db_path = env.next_db(schema='store')
    try:
        ticks = inp['check_ticks']
        unnotified = inp['unnotified_tasks']
        runs = inp['check_runs']
        checks = inp['checks']
        with _connect_rw(db_path) as conn, conn:
            if ticks is not None:
                _seed_check_ticks_table(conn, ticks)
            if unnotified is not None:
                _create_check_tasks_table(conn)
                for i in range(int(unnotified)):
                    conn.execute(
                        '''INSERT INTO check_tasks(
                               task_id, check_name, kind, dedup_key, skill,
                               needs_wake, notified_at, last_wake_attempt_at, created_at)
                           VALUES(?, 'c', 'event', ?, 's', 1, NULL, NULL, '2026-01-01T00:00:00+00:00')''',
                        (f'u_{i}', f'k_{i}'),
                    )
            if runs is not None:
                _create_check_runs_table(conn, nullable_events_deferred=True)
                for idx, r in enumerate(runs, start=1):
                    conn.execute(
                        '''INSERT INTO check_runs(
                               id, tick_id, check_name, started_at, finished_at, exit_code,
                               outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
                           VALUES(?, 1, 'c', ?, ?, 0, 'ok_silent', '', '', ?, 0)''',
                        (idx, r['started_at'], r['started_at'], r['events_deferred']),
                    )
            if checks is not None:
                _create_checks_table(conn)
                for idx, c in enumerate(checks):
                    conn.execute(
                        '''INSERT INTO checks(
                               name, interval, command, timeout, skill, env, fault_threshold,
                               enabled, toml_order, last_started, last_actual_started_at,
                               last_outcome, fault_count, prev_command, updated_at)
                           VALUES(?, ?, '["cmd"]', 10.0, 's', '{}', 3, ?, ?, ?, ?, ?, 0, '', '2026-01-01T00:00:00+00:00')''',
                        (
                            c['name'], float(c['interval']), int(bool(c['enabled'])), idx,
                            c['last_started'], c['last_actual_started_at'], c['last_outcome'],
                        ),
                    )
        status = app.check_status_data(
            db_path, limit=int(inp['limit']), now_fn=lambda: float(inp['now_ts']),
        )
        tick_summary = inp.get('tick_summary')
        if tick_summary is not None:
            status['last_ok_tick_at'] = tick_summary['last_ok_tick_at']
            status['running_leftover_count'] = int(tick_summary['running_leftover_count'])
            status['running_in_progress_count'] = int(tick_summary['running_in_progress_count'])
            status['last_completed_wake_failed'] = tick_summary['last_completed_wake_failed']
            status['checks_deferred_24h'] = {
                'total': int(tick_summary['checks_deferred_24h']['total']),
                'ticks': int(tick_summary['checks_deferred_24h']['ticks']),
            }
            status['tick_summary_applied'] = True
        return {'ok': True, 'op': 'check_status_data', **status}
    finally:
        _remove_db_files(db_path)


EVALUATORS = {
    'parse_events': _eval_parse_events,
    'due_info': _eval_due_info,
    'select_due': _eval_select_due,
    'validate_config': _eval_validate_config,
    'plan_mirror_sync': _eval_plan_mirror_sync,
    'detect_stagnation': _eval_detect_stagnation,
    'wake_prepare': _eval_wake_prepare,
    'wake_evaluate_pass': _eval_wake_evaluate_pass,
    'wake_plan_delivery': _eval_wake_plan_delivery,
    'wake_format_reasons': _eval_wake_format_reasons,
    'finalize_tick': _eval_finalize_tick,
    'select_prune_targets': _eval_select_prune_targets,
    'check_event_keys': _eval_check_event_keys,
    'check_list_data': _eval_check_list_data,
    'check_status_data': _eval_check_status_data,
}


# ---------------------------------------------------------------------------
# 決定的ケース生成器 (curated + seeded random)
# ---------------------------------------------------------------------------


def _b64(raw_bytes):
    return base64.b64encode(raw_bytes).decode('ascii')


def _gen_parse_events(rng, rand_count):
    cases = []

    def add_raw(raw_bytes):
        cases.append({'op': 'parse_events', 'stdout_b64': _b64(raw_bytes)})

    def add_text(text):
        add_raw(text.encode('utf-8'))

    # Curated: empty, whitespace, CRLF, extra fields, unicode, limits, duplicate keys, invalid JSON/UTF-8
    add_raw(b'')
    add_text('   \n\t\r\n\x1c\x1d\x1e\x1f\n')
    add_text('{"title":"ok","body":"b"}\n')
    add_text('{"key":"a/b_c.1-2","title":"t","body":"b","extra":{"x":[1,true,null]}}\r\n\n{"title":"no-key","body":""}\n')
    add_text('{"title":"日本語タイトル🚀","body":"本文\\u0000あり"}\n')
    add_raw(b'{"title":"null-in-body","body":"a\x00b"}\n')
    add_text(json.dumps({'title': 'あ' * 200, 'body': 'b', 'key': 'k' * 200}, ensure_ascii=False) + '\n')
    add_text(json.dumps({'title': 'あ' * 201, 'body': 'b'}, ensure_ascii=False) + '\n')
    add_text(json.dumps({'title': 't', 'body': 'b', 'key': 'k' * 201}) + '\n')
    add_text('{"title":"","body":"b"}\n')
    add_text('{"title":"a\\u0000b","body":"b"}\n')
    add_text('{"title":"\\ud800","body":"b"}\n')
    add_text('{"title":"t","body":"\\udfff"}\n')
    add_text('{"title":"t","body":"b","extra":"\\ud800"}\n')
    add_text('{"title":123,"body":"b"}\n')
    add_text('{"title":"t","body":null}\n')
    add_text('{"body":"b"}\n')
    add_text('{"title":"t"}\n')
    add_text('{"title":"t","body":"b","key":""}\n')
    add_text('{"title":"t","body":"b","key":"bad key!"}\n')
    add_text('{"title":"t","body":"b","key":null}\n')
    add_text('{"key":"dup","title":"t1","body":"b1"}\n{"key":"dup","title":"t2","body":"b2"}\n')
    add_text('{"title":"no-key-1","body":"b1"}\n{"title":"no-key-2","body":"b2"}\n')
    add_text('{"title":"t","body":"b"}\n[1,2,3]\n')
    add_text('{"title":"t","body":"b"}\nnot-json\n')
    add_text('{"title":"t","body":"b","n":NaN}\n')
    add_text('{"title":"t","title":"second","body":"b"}\n')
    add_text('{"title":"t","body":"b","x":"\\ud800","x":"ok"}\n')
    add_text('{"title":"\\ud800","title":"t","body":"b"}\n')
    add_text('{"title":"t","body":"b","meta":{"a":"\\udc00","a":"clean"}}\n')
    # M4: $serde_json::private::Number key in ignored field vs used fields
    add_text('{"title":"t","body":"b","extra":{"$serde_json::private::Number":true}}\n')
    add_text('{"title":"t","body":"b","extra":{"$serde_json::private::Number":"notnum"}}\n')
    add_text('{"title":"t","body":"b","extra":{"$serde_json::private::Number":"123"}}\n')
    add_text('{"title":{"$serde_json::private::Number":"123"},"body":"b"}\n')
    add_text('{"title":{"$serde_json::private::Number":true},"body":"b"}\n')
    add_text('{"title":"t","body":{"$serde_json::private::Number":"123"}}\n')
    add_text('{"title":"t","body":"b","key":{"$serde_json::private::Number":"123"}}\n')
    add_text('{"$serde_json::private::Number":"123"}\n')
    add_raw(b'{"title":"t","body":"b"}\n\xff\xfe\n')

    # Exact 64 KiB boundary (65536 valid vs 65537 invalid)
    prefix = b'{"key":"k1","title":"t","body":"'
    suffix = b'"}\n'
    pad_exact = 65536 - len(prefix) - len(suffix)
    add_raw(prefix + (b'x' * pad_exact) + suffix)
    add_raw(prefix + (b'x' * (pad_exact + 1)) + suffix)

    # JSON nesting depth parity (150-level and 256-depth valid vs 257-depth invalid)
    add_text('{"key":"k-deep-150","title":"t","body":"b","extra":' + ('[' * 150) + '1' + (']' * 150) + '}\n')
    add_text('{"key":"k-deep-256-arr","title":"t","body":"b","extra":' + ('[' * 255) + '1' + (']' * 255) + '}\n')
    add_text('{"key":"k-deep-257-arr","title":"t","body":"b","extra":' + ('[' * 256) + '1' + (']' * 256) + '}\n')
    add_text('{"key":"k-deep-256-obj","title":"t","body":"b","extra":' + ('{"a":' * 255) + '1' + ('}' * 255) + '}\n')
    add_text('{"key":"k-deep-257-obj","title":"t","body":"b","extra":' + ('{"a":' * 256) + '1' + ('}' * 256) + '}\n')
    add_text(('[' * 256) + '1' + (']' * 256) + '\n')
    add_text(('[' * 257) + '1' + (']' * 257) + '\n')

    # Integer string digit limit parity (CPython sys.int_max_str_digits = 4300)
    add_text('{"key":"k-int-4300","title":"t","body":"b","extra":' + ('9' * 4300) + '}\n')
    add_text('{"key":"k-int-neg-4300","title":"t","body":"b","extra":-' + ('9' * 4300) + '}\n')
    add_text('{"key":"k-int-4301","title":"t","body":"b","extra":' + ('9' * 4301) + '}\n')
    add_text('{"key":"k-int-neg-4301","title":"t","body":"b","extra":-' + ('9' * 4301) + '}\n')
    add_text('{"key":"k-frac-4301","title":"t","body":"b","extra":' + ('9' * 4301) + '.0}\n')
    add_text('{"key":"k-exp-4301","title":"t","body":"b","extra":' + ('9' * 4301) + 'e0}\n')

    # Seeded random
    key_chars = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._/-'
    for i in range(rand_count):
        mode = rng.randrange(10)
        if mode < 5:
            # Valid multi-line JSONL
            n_lines = rng.randint(0, 6)
            used_keys = set()
            lines = []
            for j in range(n_lines):
                if rng.random() < 0.2:
                    lines.append(rng.choice(['', '   ', '\t\r']))
                    continue
                use_key = rng.random() < 0.75 or ('' in used_keys)
                if use_key:
                    while True:
                        k = ''.join(rng.choice(key_chars) for _ in range(rng.randint(1, 24)))
                        if k not in used_keys:
                            used_keys.add(k)
                            break
                    obj = {'key': k}
                else:
                    used_keys.add('')
                    obj = {}
                title_len = rng.randint(1, 50)
                obj['title'] = rng.choice(['ev-', '障害-', '🔔-']) + ''.join(
                    rng.choice('abcXYZ012日本語 ') for _ in range(title_len)
                )
                obj['body'] = ''.join(rng.choice('bodyテキスト\n ') for _ in range(rng.randint(0, 60)))
                if rng.random() < 0.3:
                    obj['extra'] = rng.choice([1, 'x', [1, 2], {'nested': True}])
                lines.append(json.dumps(obj, ensure_ascii=False))
            sep = '\r\n' if rng.random() < 0.25 else '\n'
            add_text(sep.join(lines) + (sep if lines else ''))
        elif mode == 5:
            # Duplicate key
            k = f'k-{rng.randint(1, 5)}'
            t1 = json.dumps({'key': k, 'title': f'a{i}', 'body': '1'})
            t2 = json.dumps({'key': k, 'title': f'b{i}', 'body': '2'})
            add_text(f'{t1}\n{t2}\n')
        elif mode == 6:
            # Invalid key or title
            bad = rng.choice([
                {'title': '', 'body': 'b'},
                {'title': 'x' * 201, 'body': 'b'},
                {'title': 't', 'body': 'b', 'key': 'bad space'},
                {'title': 't', 'body': 'b', 'key': 'x' * 201},
                {'title': 't', 'body': 42},
            ])
            add_text(json.dumps(bad) + '\n')
        elif mode == 7:
            # Invalid UTF-8
            add_raw(b'{"title":"t","body":"b"}\n' + bytes([0x80 + (i % 64), 0xFF]) + b'\n')
        elif mode == 8:
            # Invalid JSON or non-object
            add_text(rng.choice(['{bad', '123', '"str"', 'null', 'true', '[]']) + '\n')
        else:
            # Near 64 KiB boundary
            delta = rng.choice([-10, -1, 0, 1, 10])
            pad = max(0, 65536 + delta - len(prefix) - len(suffix))
            add_raw(prefix + (b'a' * pad) + suffix)

    return cases


def _gen_due_info(rng, rand_count):
    cases = []
    base = 1_700_000_000.0

    def add(tick_ts, interval, ls, la, lo):
        cases.append({
            'op': 'due_info',
            'tick_started_ts': tick_ts,
            'row': {
                'interval': interval,
                'last_started': ls,
                'last_actual_started_at': la,
                'last_outcome': lo,
            },
        })

    iso = _iso_utc(base)
    # Unexecuted (any NULL -> group 0)
    add(base, 300.0, None, None, None)
    add(base, 300.0, None, iso, 'ok_silent')
    add(base, 300.0, iso, None, 'ok_silent')
    add(base, 300.0, iso, iso, None)

    # Clock anomaly (future -> group 1)
    add(base - 0.000001, 300.0, iso, iso, 'ok_silent')
    add(base - 1.0, 300.0, iso, _iso_utc(base - 10.0), 'ok_silent')
    add(base - 1.0, 300.0, _iso_utc(base - 10.0), iso, 'ok_silent')

    # Exact due & 1s/1us before due with grace = min(30, floor(interval/10))
    # interval=300 -> grace=30 -> due at base + 270
    add(base + 270.0, 300.0, iso, iso, 'ok_silent')
    add(base + 269.999999, 300.0, iso, iso, 'ok_silent')
    # interval=600 -> grace=30 (capped at 30) -> due at base + 570
    add(base + 570.0, 600.0, iso, iso, 'fired')
    add(base + 569.0, 600.0, iso, iso, 'fired')
    # interval=29 -> grace=2 -> due at base + 27
    add(base + 27.0, 29.0, iso, iso, 'suppressed')
    add(base + 26.5, 29.0, iso, iso, 'mixed')
    # interval=5 -> grace=0 -> due at base + 5
    add(base + 5.0, 5.0, iso, iso, 'ok_silent')
    add(base + 4.9, 5.0, iso, iso, 'ok_silent')

    # Success vs failure base switching
    add(base + 270.0, 300.0, iso, _iso_utc(base + 20.0), 'ok_silent')
    add(base + 270.0, 300.0, iso, _iso_utc(base + 20.0), 'failed_exit')
    add(base + 290.0, 300.0, iso, _iso_utc(base + 20.0), 'failed_timeout')
    add(base + 290.0, 300.0, iso, _iso_utc(base + 20.0), 'failed_output')
    add(base + 290.0, 300.0, iso, _iso_utc(base + 20.0), 'custom_unknown')

    # ISO format variations (Z, offset, space separator, basic format, gh-115225 + gh-152079)
    add(base + 270.0, 300.0, '2023-11-14T22:13:20Z', '2023-11-14T22:13:20Z', 'ok_silent')
    add(base + 270.0, 300.0, '2023-11-15T07:13:20+09:00', '2023-11-15T07:13:20+09:00', 'ok_silent')
    add(base + 270.0, 300.0, '2023-11-14 22:13:20+00:00', '2023-11-14 22:13:20+00:00', 'ok_silent')
    add(base + 270.0, 300.0, '20231114T221320Z', '20231114T221320Z', 'ok_silent')
    add(base + 270.0, 300.0, '2023-11-14T22:13:20.1234567Z', '2023-11-14T22:13:20.1234567Z', 'ok_silent')
    add(base + 270.0, 300.0, '2023-11-14T22.5Z', '2023-11-14T22.5Z', 'ok_silent')
    add(base + 270.0, 300.0, '0001-01-01T00:00:00Z', '0001-01-01T00:00:00Z', 'ok_silent')
    add(253_402_300_800.0, 300.0, '9999-12-31T23:59:59.999999Z', '9999-12-31T23:59:59.999999Z', 'ok_silent')
    add(253_402_300_799.999_97, 300.0, '9999-12-31T23:59:59.999984Z', '9999-12-31T23:59:59.999984Z', 'ok_silent')
    if _supports_iso_timestamp(_ISO_QUIRK_ZERO_OFFSET_FRACTIONAL):
        add(
            base + 270.0,
            300.0,
            _ISO_QUIRK_ZERO_OFFSET_FRACTIONAL,
            _ISO_QUIRK_ZERO_OFFSET_FRACTIONAL,
            'ok_silent',
        )
    # Fail-closed timestamp boundary rejections (both Python and Rust must reject)
    for bad_ts in (
        '2026-01-02T23:59:59+09:60',
        '2026-01-02T23:59:59+09:00:60',
        '2026-01-02T23:59:59+0960',
        '9999-12-31T23:59:59-01:00',
        '0001-01-01T00:00:00+01:00',
        '2026-01-02\n',
        '2026-W01-1',
        '2026-01-02Z',
    ):
        add(base + 270.0, 300.0, bad_ts, bad_ts, 'ok_silent')

    outcomes = ['ok_silent', 'fired', 'suppressed', 'mixed', 'failed_exit', 'failed_timeout', 'failed_output', None]
    for _ in range(rand_count):
        interval = rng.choice([1.0, 9.0, 10.0, 25.0, 60.0, 120.0, 300.0, 900.0, 3600.0])
        grace = min(30, math.floor(interval / 10.0))
        ls_off = rng.uniform(-500.0, 50.0)
        la_off = ls_off + rng.uniform(0.0, 30.0)
        ls = None if rng.random() < 0.1 else _iso_utc(base + ls_off)
        la = None if rng.random() < 0.1 else _iso_utc(base + la_off)
        lo = rng.choice(outcomes)
        tick_off = rng.choice([
            ls_off + interval - grace,
            ls_off + interval - grace - 0.5,
            la_off + interval - grace,
            la_off + interval - grace - 0.5,
            rng.uniform(-100.0, 1000.0),
        ])
        add(base + tick_off, interval, ls, la, lo)

    return cases


def _gen_select_due(rng, rand_count):
    cases = []
    base = 1_700_000_000.0

    # Curated: empty, disabled DB, disabled TOML, ordering groups 0 < 1 < 2, tie-breakers
    cases.append({'op': 'select_due', 'tick_started_ts': base, 'checks': []})
    cases.append({
        'op': 'select_due',
        'tick_started_ts': base,
        'checks': [
            {'name': 'db_off', 'interval': 60.0, 'enabled': False, 'toml_enabled': True, 'toml_order': 0,
             'last_started': None, 'last_actual_started_at': None, 'last_outcome': None},
            {'name': 'toml_off', 'interval': 60.0, 'enabled': True, 'toml_enabled': False, 'toml_order': 1,
             'last_started': None, 'last_actual_started_at': None, 'last_outcome': None},
            {'name': 'not_due', 'interval': 60.0, 'enabled': True, 'toml_enabled': True, 'toml_order': 2,
             'last_started': _iso_utc(base - 10.0), 'last_actual_started_at': _iso_utc(base - 10.0),
             'last_outcome': 'ok_silent'},
            {'name': 'normal_old', 'interval': 60.0, 'enabled': True, 'toml_enabled': True, 'toml_order': 3,
             'last_started': _iso_utc(base - 100.0), 'last_actual_started_at': _iso_utc(base - 100.0),
             'last_outcome': 'ok_silent'},
            {'name': 'anomaly', 'interval': 60.0, 'enabled': True, 'toml_enabled': True, 'toml_order': 4,
             'last_started': _iso_utc(base + 10.0), 'last_actual_started_at': _iso_utc(base + 10.0),
             'last_outcome': 'ok_silent'},
            {'name': 'no_hist_b', 'interval': 60.0, 'enabled': True, 'toml_enabled': True, 'toml_order': 5,
             'last_started': None, 'last_actual_started_at': None, 'last_outcome': None},
            {'name': 'no_hist_a', 'interval': 60.0, 'enabled': True, 'toml_enabled': True, 'toml_order': 1,
             'last_started': None, 'last_actual_started_at': None, 'last_outcome': None},
        ],
    })
    # Tie-breaker: same group 0, one with last_started=None vs one with last_started!=None (last_outcome=None)
    cases.append({
        'op': 'select_due',
        'tick_started_ts': base,
        'checks': [
            {'name': 'partial_ls', 'interval': 60.0, 'enabled': True, 'toml_enabled': True, 'toml_order': 0,
             'last_started': _iso_utc(base - 50.0), 'last_actual_started_at': None, 'last_outcome': None},
            {'name': 'none_ls', 'interval': 60.0, 'enabled': True, 'toml_enabled': True, 'toml_order': 9,
             'last_started': None, 'last_actual_started_at': _iso_utc(base - 50.0), 'last_outcome': None},
        ],
    })

    outcomes = ['ok_silent', 'fired', 'suppressed', 'mixed', 'failed_exit', 'failed_timeout', 'failed_output', None]
    for _ in range(rand_count):
        n = rng.randint(1, 10)
        checks = []
        for idx in range(n):
            interval = rng.choice([30.0, 60.0, 120.0, 300.0])
            kind = rng.randrange(5)
            if kind == 0:
                ls = None if rng.random() < 0.7 else _iso_utc(base - rng.randint(10, 500))
                la = None
                lo = None
            elif kind == 1:
                ls = _iso_utc(base + rng.randint(1, 60))
                la = _iso_utc(base + rng.randint(1, 60))
                lo = rng.choice(outcomes[:-1])
            else:
                age = rng.randint(10, 600)
                ls = _iso_utc(base - age)
                la = _iso_utc(base - age + rng.randint(0, 15))
                lo = rng.choice(outcomes[:-1])
            checks.append({
                'name': f'chk_{idx}',
                'interval': interval,
                'enabled': rng.random() > 0.15,
                'toml_enabled': rng.random() > 0.15,
                'toml_order': rng.sample(range(20), 1)[0],
                'last_started': ls,
                'last_actual_started_at': la,
                'last_outcome': lo,
            })
        rng.shuffle(checks)
        cases.append({'op': 'select_due', 'tick_started_ts': base, 'checks': checks})

    return cases


def _gen_validate_config(rng, rand_count):
    cases = []
    ctx = {
        'checkout_root': '/repo',
        'resolved_commands': {
            'scripts/ok.sh': {'real_path': '/repo/scripts/ok.sh', 'is_file': True},
            'scripts/escape.sh': {'real_path': '/outside/escape.sh', 'is_file': True},
            'scripts/missing.sh': {'real_path': '/repo/scripts/missing.sh', 'is_file': False},
            'scripts': {'real_path': '/repo/scripts', 'is_file': False},
            '.': {'real_path': '/repo', 'is_file': False},
            '/repo/scripts/abs.sh': {'real_path': '/repo/scripts/abs.sh', 'is_file': True},
        },
    }

    def add(config, custom_ctx=None):
        cases.append({
            'op': 'validate_config',
            'config': config,
            'command_context': custom_ctx or ctx,
        })

    def base_chk(**over):
        c = {
            'name': 'c1',
            'interval': 300,
            'command': 'scripts/ok.sh',
            'timeout': 30,
            'skill': 's1',
        }
        c.update(over)
        return c

    # Valid cases (string cmd, array cmd, defaults, max int64 fault_threshold, task_stagnation)
    add({'checks': []})
    add({'checks': [base_chk()]})
    add({'checks': [base_chk(command=['scripts/ok.sh', '--flag', 'x'], env={'FOO': 'bar', '日本語': '値'}, fault_threshold=1, enabled=False)]})
    add({'checks': [base_chk(command='/repo/scripts/abs.sh', timeout=180, interval=0.5, fault_threshold=(1 << 63) - 1)], 'task_stagnation': {'enabled': True, 'threshold_seconds': 600}})
    add({'checks': [base_chk()], 'task_stagnation': {'enabled': False}})
    add({'checks': [base_chk()], 'core_engine': {}})
    add({'checks': [base_chk()], 'core_engine': {'c1': 'rust', 'c4_c8': 'rust', 'c12': 'python'}})
    add({'checks': [base_chk()], 'core_engine': {k: 'rust' for k in ('c1', 'c2', 'c3', 'c4_c8', 'c10', 'c11', 'c12')}})
    add({'checks': [base_chk(name='daily\u00a0probe')]})
    add({'checks': [base_chk(name='監視\u3000チェック')]})
    add({'checks': [base_chk(skill='skill\u00a0one')]})

    # Policy rejections matching test_checks.py & test_stagnation.py
    add(None)
    add([])
    add({'checks': [], 'unknown_top': 1})
    add({'checks': 'not-list'})
    add({'checks': ['not-table']})
    add({'checks': [base_chk(unknown_key=1)]})
    add({'checks': [base_chk(name='')]})
    add({'checks': [base_chk(name='   ')]})
    add({'checks': [base_chk(name='a\x00b')]})
    add({'checks': [base_chk(name='a\nb')]})
    add({'checks': [base_chk(name='a\rb')]})
    add({'checks': [base_chk(name='a\tb')]})
    add({'checks': [base_chk(name='a\x1bb')]})
    add({'checks': [base_chk(name='a\u202eb')]})
    add({'checks': [base_chk(name='dup'), base_chk(name='dup')]})
    add({'checks': [base_chk(timeout=0)]})
    add({'checks': [base_chk(timeout=181)]})
    add({'checks': [base_chk(timeout=True)]})
    add({'checks': [base_chk(interval=0)]})
    add({'checks': [base_chk(interval=-1)]})
    add({'checks': [base_chk(interval=False)]})
    add({'checks': [base_chk(fault_threshold=0)]})
    add({'checks': [base_chk(fault_threshold=3.0)]})
    add({'checks': [base_chk(fault_threshold=True)]})
    add({'checks': [base_chk(fault_threshold=1 << 63)]})
    add({'checks': [base_chk(skill='  ')]})
    add({'checks': [base_chk(skill='s1\ninjected')]})
    add({'checks': [base_chk(skill='s1\rs2')]})
    add({'checks': [base_chk(skill='s1\ts2')]})
    add({'checks': [base_chk(skill='s1\x1bs2')]})
    add({'checks': [base_chk(skill='s1\u202es2')]})
    add({'checks': [base_chk(enabled='yes')]})
    add({'checks': [base_chk(env={'BAD=KEY': '1'})]})
    add({'checks': [base_chk(env={'': '1'})]})
    add({'checks': [base_chk(env={'K': 123})]})
    add({'checks': [base_chk(command='')]})
    add({'checks': [base_chk(command=[])]})
    add({'checks': [base_chk(command=['scripts/ok.sh', 'bad\x00arg'])]})
    add({'checks': [base_chk(command='scripts/escape.sh')]})
    add({'checks': [base_chk(command='scripts/missing.sh')]})
    add({'checks': [base_chk(command='.')]})
    add({'checks': [base_chk(command='scripts/unresolved.sh')]})
    add({'checks': [], 'task_stagnation': 'not-a-table'})
    add({'checks': [], 'task_stagnation': {'unknown': 1}})
    add({'checks': [], 'task_stagnation': {'enabled': 1}})
    add({'checks': [], 'task_stagnation': {'threshold_seconds': 0}})
    add({'checks': [], 'task_stagnation': {'threshold_seconds': 3.0}})
    add({'checks': [], 'task_stagnation': {'threshold_seconds': 1 << 63}})
    add({'checks': [], 'task_stagnation': {'active_threshold_seconds': 0}})
    add({'checks': [], 'task_stagnation': {'active_threshold_seconds': 3.0}})
    add({'checks': [], 'task_stagnation': {'renotify_seconds': 0}})
    add({'checks': [], 'task_stagnation': {'renotify_seconds': True}})
    add({'checks': [], 'task_stagnation': {'enabled': True, 'threshold_seconds': 7200, 'active_threshold_seconds': 300, 'renotify_seconds': 600}})
    add({'checks': [], 'core_engine': 'not-a-table'})
    add({'checks': [], 'core_engine': {'unknown_core': 'rust'}})
    add({'checks': [], 'core_engine': {'c2': 'shadow'}})
    add({'checks': [], 'core_engine': {'c2': 'RUST'}})
    add({'checks': [], 'core_engine': {'c2': True}})
    add({'checks': [], 'core_engine': {'c2': 1}})
    add({'checks': [], 'core_engine': {'c2': []}})

    # Config JSON parse failures classified as valid=False (non_finite_number / recursion_limit_exceeded)
    # and MAX_CONFIG_JSON_DEPTH (128) boundary.
    def nested_obj(depth):
        node = 'leaf'
        for _ in range(depth):
            node = {'k': node}
        return node

    add({'checks': [base_chk(interval=10 ** 400)]})
    add({'checks': [base_chk(interval=-(10 ** 400))]})
    add({'checks': [], 'extra': nested_obj(127)})
    add({'checks': [], 'extra': nested_obj(128)})
    add({'checks': [base_chk(extra=nested_obj(200))]})

    # Seeded random mix of valid & invalid configs
    for i in range(rand_count):
        n_checks = rng.randint(0, 4)
        checks = []
        for j in range(n_checks):
            cmd = rng.choice(['scripts/ok.sh', ['scripts/ok.sh', f'--arg={j}'], '/repo/scripts/abs.sh'])
            entry = {
                'name': f'chk_{j}',
                'interval': rng.choice([0.1, 1, 60, 300, 3600.5]),
                'command': cmd,
                'timeout': rng.choice([0.5, 1, 30, 180]),
                'skill': f'skill-{j}',
            }
            if rng.random() < 0.5:
                entry['fault_threshold'] = rng.choice([1, 3, 10])
            if rng.random() < 0.5:
                entry['enabled'] = rng.choice([True, False])
            if rng.random() < 0.5:
                entry['env'] = {'A': '1', 'B': f'val-{i}'}
            checks.append(entry)

        # Inject a fault into ~40% of random cases
        if checks and rng.random() < 0.4:
            target = checks[rng.randrange(len(checks))]
            fault_type = rng.randrange(10)
            if fault_type == 0:
                target['timeout'] = rng.choice([-1, 0, 180.1, '10', True])
            elif fault_type == 1:
                target['interval'] = rng.choice([0, -5, '60', False])
            elif fault_type == 2:
                target['fault_threshold'] = rng.choice([0, -1, 2.0, True, '3'])
            elif fault_type == 3:
                target['name'] = rng.choice(['', '  ', 'bad\x00name'])
            elif fault_type == 4:
                target['skill'] = rng.choice(['', '\t\n', 123])
            elif fault_type == 5:
                target['enabled'] = rng.choice([0, 1, 'true'])
            elif fault_type == 6:
                target['env'] = rng.choice([{'A=B': '1'}, {'': '1'}, {'A': 1}, 'bad'])
            elif fault_type == 7:
                target['command'] = rng.choice(['scripts/escape.sh', 'scripts/missing.sh', '.', ''])
            elif fault_type == 8:
                target['extra_field'] = 'nope'
            elif len(checks) >= 2:
                checks[1]['name'] = checks[0]['name']

        cfg = {'checks': checks}
        if rng.random() < 0.5:
            if rng.random() < 0.25:
                cfg['task_stagnation'] = rng.choice([
                    {'enabled': 'yes'},
                    {'threshold_seconds': 0},
                    {'threshold_seconds': 5.0},
                    {'enabled': True, 'extra': 1},
                ])
            else:
                cfg['task_stagnation'] = {
                    'enabled': rng.choice([True, False]),
                    'threshold_seconds': rng.choice([1, 60, 7200]),
                }
        if rng.random() < 0.5:
            if rng.random() < 0.25:
                cfg['core_engine'] = rng.choice([
                    'bad',
                    {'c9': 'rust'},
                    {'c1': 'shadow'},
                    {'c3': 123},
                    {'c11': False},
                ])
            else:
                ce_keys = rng.sample(('c1', 'c2', 'c3', 'c4_c8', 'c10', 'c11', 'c12'), rng.randint(0, 7))
                cfg['core_engine'] = {k: rng.choice(['python', 'rust']) for k in ce_keys}
        add(cfg)

    return cases


def _make_validated_check(name, *, interval=60.0, cmd_path='scripts/ok.sh', args=(),
                          real_path='/repo/scripts/ok.sh', timeout=10.0, skill='s1',
                          env=None, fault_threshold=3, enabled=True, toml_order=0):
    env = dict(env or {})
    raw_parts = [cmd_path, *args]
    argv = [real_path, *args]
    return {
        'name': name,
        'interval': float(interval),
        'command': json.dumps(raw_parts, ensure_ascii=False),
        'command_identity': json.dumps(argv, ensure_ascii=False),
        'argv': argv,
        'timeout': float(timeout),
        'skill': skill,
        'env': env,
        'fault_threshold': int(fault_threshold),
        'enabled': bool(enabled),
        'toml_order': int(toml_order),
    }


def _make_existing_row(vc, *, fault_count=0, prev_command=None, enabled=None):
    return {
        'name': vc['name'],
        'interval': vc['interval'],
        'command': vc['command'],
        'timeout': vc['timeout'],
        'skill': vc['skill'],
        'env': json.dumps(vc['env'], ensure_ascii=False, sort_keys=True),
        'fault_threshold': vc['fault_threshold'],
        'enabled': (1 if vc['enabled'] else 0) if enabled is None else enabled,
        'toml_order': vc['toml_order'],
        'fault_count': int(fault_count),
        'prev_command': vc['command_identity'] if prev_command is None else prev_command,
    }


def _gen_plan_mirror_sync(rng, rand_count):
    cases = []

    def add(existing, checks):
        cases.append({'op': 'plan_mirror_sync', 'existing': existing, 'checks': checks})

    c1 = _make_validated_check('c1', env={'B': '2', 'A': '1'}, toml_order=0)
    c2 = _make_validated_check('c2', toml_order=1)
    # Empty & pure insert & idempotent noop
    add([], [])
    add([], [c1, c2])
    add([_make_existing_row(c1, fault_count=2), _make_existing_row(c2, fault_count=1)], [c1, c2])
    # Update env/timeout/interval/toml_order/fault_threshold preserves fault_count (C7 boundary)
    c1_env = _make_validated_check('c1', interval=120.0, timeout=25.0, skill='s2', env={'Z': '9'}, fault_threshold=5, toml_order=3)
    add([_make_existing_row(c1, fault_count=2)], [c1_env])
    # Lowered fault_threshold below existing fault_count preserves fault_count (C7 boundary)
    c1_low = _make_validated_check('c1', fault_threshold=1)
    add([_make_existing_row(c1, fault_count=4)], [c1_low])
    # Command identity change resets fault_count to 0
    c1_new_cmd = _make_validated_check('c1', cmd_path='scripts/new.sh', real_path='/repo/scripts/new.sh')
    add([_make_existing_row(c1, fault_count=3)], [c1_new_cmd])
    # Different command path (e.g. symlink) with identical command_identity preserves fault_count
    c1_symlink = _make_validated_check('c1', cmd_path='scripts/symlink.sh', real_path='/repo/scripts/ok.sh')
    add([_make_existing_row(c1, fault_count=2)], [c1_symlink])
    # String vs array command same identity preserves fault_count; arg change resets fault_count
    c1_arr = _make_validated_check('c1', cmd_path='scripts/ok.sh', args=['--x'])
    add([_make_existing_row(c1, fault_count=2)], [c1_arr])
    # Disabled in TOML resets fault_count to 0
    c1_dis = _make_validated_check('c1', enabled=False)
    add([_make_existing_row(c1, fault_count=2)], [c1_dis])
    # Re-enabled with same command_identity starts at fault_count=0 (already 0 when disabled)
    add([_make_existing_row(c1_dis, fault_count=0)], [c1])
    # Removed check -> disable if enabled or fault_count != 0; noop if already disabled & fault_count == 0
    add([_make_existing_row(c1, fault_count=2)], [])
    add([_make_existing_row(c1, fault_count=0, enabled=0)], [])
    add([_make_existing_row(c1, fault_count=1, enabled=0)], [])
    # Mixed insert + update + disable + noop
    c3 = _make_validated_check('c3', toml_order=1)
    add([_make_existing_row(c1, fault_count=1), _make_existing_row(c2, fault_count=2)], [c1, c3])

    for _ in range(rand_count):
        n_pool = rng.randint(1, 6)
        existing = []
        checks = []
        order = 0
        for j in range(n_pool):
            name = f'chk_{j}'
            cmd_a = rng.choice(['scripts/a.sh', 'scripts/b.sh'])
            real_a = f'/repo/{cmd_a}'
            args_a = ['--v'] if rng.random() < 0.3 else []
            vc_old = _make_validated_check(
                name,
                interval=rng.choice([30.0, 60.0, 120.0]),
                cmd_path=cmd_a,
                args=args_a,
                real_path=real_a,
                timeout=rng.choice([5.0, 10.0, 30.0]),
                skill=rng.choice(['s1', 's2']),
                env={'K': '1'} if rng.random() < 0.5 else {},
                fault_threshold=rng.choice([1, 3, 5]),
                enabled=rng.random() > 0.2,
                toml_order=j,
            )
            in_existing = rng.random() < 0.7
            in_toml = rng.random() < 0.7
            if in_existing:
                fc = rng.randint(0, 4) if vc_old['enabled'] else rng.choice([0, 0, 1])
                ex = _make_existing_row(
                    vc_old,
                    fault_count=fc,
                    enabled=rng.choice([0, 1, True, False]) if not vc_old['enabled'] else rng.choice([1, True]),
                )
                existing.append(ex)
            if in_toml:
                if in_existing and rng.random() < 0.4:
                    # Keep identical
                    vc_new = dict(vc_old)
                    vc_new['toml_order'] = order
                else:
                    cmd_b = rng.choice([cmd_a, 'scripts/c.sh'])
                    real_b = f'/repo/{cmd_b}'
                    args_b = args_a if rng.random() < 0.6 else ['--changed']
                    vc_new = _make_validated_check(
                        name,
                        interval=rng.choice([30.0, 60.0, 300.0]),
                        cmd_path=cmd_b,
                        args=args_b,
                        real_path=real_b,
                        timeout=rng.choice([5.0, 20.0]),
                        skill=rng.choice(['s1', 's3']),
                        env={'K': '2', 'M': '3'} if rng.random() < 0.5 else {},
                        fault_threshold=rng.choice([1, 2, 5]),
                        enabled=rng.random() > 0.2,
                        toml_order=order,
                    )
                checks.append(vc_new)
                order += 1
        rng.shuffle(existing)
        add(existing, checks)

    return cases


def _gen_detect_stagnation(rng, rand_count):
    cases = []
    now = 1_700_000_000.0

    def add(
        enabled, threshold, now_ts, candidates,
        open_notice=None, last_done_at=None, last_done_request=None,
        active_threshold=None, renotify_seconds=None,
    ):
        cfg = {'enabled': bool(enabled), 'threshold_seconds': int(threshold)}
        if active_threshold is not None:
            cfg['active_threshold_seconds'] = int(active_threshold)
        if renotify_seconds is not None:
            cfg['renotify_seconds'] = int(renotify_seconds)
        cases.append({
            'op': 'detect_stagnation',
            'config': cfg,
            'now_ts': float(now_ts),
            'candidates': candidates,
            'open_notice': open_notice,
            'last_done_at': last_done_at,
            'last_done_request': last_done_request,
        })

    def cand(tid, created_at, *, kind='event', lane='todo', updated_at=None, claimed_at='', is_stagnation_notice=False):
        return {
            'task_id': tid,
            'kind': kind,
            'lane': lane,
            'created_at': created_at,
            'updated_at': created_at if updated_at is None else updated_at,
            'claimed_at': claimed_at,
            'is_stagnation_notice': bool(is_stagnation_notice or kind == 'stagnation'),
        }

    # Disabled
    add(False, 7200, now, [cand('t1', _iso_utc(now - 99999))])
    # No candidates (empty, only done, only waiting lanes, only stagnation)
    add(True, 7200, now, [])
    add(True, 7200, now, [cand('d2', _iso_utc(now - 99999), lane='done')])
    add(True, 7200, now, [
        cand('hd-old', _iso_utc(now - 99999), kind='event', lane='human_decision'),
        cand('ha-old', _iso_utc(now - 99999), kind='', lane='human_action'),
    ])
    add(True, 7200, now, [cand('s1', _iso_utc(now - 99999), kind='stagnation', lane='todo')],
        open_notice={'task_id': 's1', 'request': '', 'kind': 'stagnation', 'lane': 'todo'})
    # Manual (non-check) tasks included
    add(True, 100, now, [cand('manual-1', _iso_utc(now - 101), kind='', lane='todo')])
    # doing uses claimed_at (fallback created_at when empty), worker uses created_at; updated_at ignored
    add(True, 100, now, [
        cand('doing-fresh-claim', _iso_utc(now - 9999), lane='doing', updated_at=_iso_utc(now - 9999), claimed_at=_iso_utc(now - 100)),
        cand('worker-fresh', _iso_utc(now - 100), lane='worker', updated_at=_iso_utc(now - 9999), claimed_at=_iso_utc(now - 9999)),
    ])
    add(True, 100, now, [cand('doing-stalled-claim', _iso_utc(now - 500), lane='doing', updated_at=_iso_utc(now - 1), claimed_at=_iso_utc(now - 101))])
    add(True, 100, now, [cand('doing-unclaimed', _iso_utc(now - 101), lane='doing', updated_at=_iso_utc(now - 1), claimed_at='')])
    add(True, 100, now, [cand('worker-stalled', _iso_utc(now - 101), lane='worker', updated_at=_iso_utc(now - 1))])
    add(True, 100, now, [cand('doing-bad-claim', _iso_utc(now - 9999), lane='doing', claimed_at='not-a-timestamp')])
    # active_threshold_seconds separation: older todo within threshold, newer doing over active threshold
    add(True, 7200, now, [
        cand('todo-ok', _iso_utc(now - 1000), kind='', lane='todo'),
        cand('doing-over', _iso_utc(now - 500), kind='', lane='doing', claimed_at=_iso_utc(now - 301)),
    ], active_threshold=300, renotify_seconds=600)
    # Exact threshold boundary: age == threshold -> within_threshold; age > threshold -> created
    add(True, 100, now, [cand('at-bound', _iso_utc(now - 100))])
    add(True, 100, now, [cand('over-us', _iso_utc(now - 100.000001))])
    add(True, 100, now, [cand('over-1s', _iso_utc(now - 101))])
    # Skip-and-continue invalid baseline rule: unparseable candidates are skipped (still counted
    # in open_tasks); invalid_created_at is returned only when all eligible candidates fail to parse.
    add(True, 100, now, [cand('bad-ts', 'not-a-timestamp'), cand('valid-old', _iso_utc(now - 500))])
    add(True, 100, now, [cand('bad-oldest', '0000-not-a-timestamp'), cand('valid-old', _iso_utc(now - 500))])
    add(True, 100, now, [cand('empty-ts', ''), cand('valid-old', _iso_utc(now - 500))])
    add(True, 100, now, [cand('bad-doing-claim', _iso_utc(now - 9999), kind='fault', lane='doing', claimed_at='0000-bad'),
                         cand('valid-at-bound', _iso_utc(now - 50)),
                         cand('tz-later-str', '2023-11-14T23:11:40+01:00')])
    add(True, 100, now, [cand('b-valid', '2020-01-01T00:00:00+00:00'), cand('a-bad', '2019-bad')])
    add(True, 100, now, [cand('bad-1', '0000-not-a-timestamp'), cand('bad-2', 'not-a-timestamp')])
    # Tie-breaker on baseline ASC, task_id ASC
    add(True, 100, now, [cand('t-b', _iso_utc(now - 200)), cand('t-a', _iso_utc(now - 200))])
    # > 20 stagnated items capped at 20 listed lines
    add(True, 100, now, [cand(f't{i:02d}', _iso_utc(now - 500 + i), kind='') for i in range(25)])
    # Open notice updated (changed vs unchanged)
    req_exact = '\n'.join([
        'threshold_seconds=7200',
        'oldest_task_id=old-1',
        f'oldest_created_at={_iso_utc(now - 7201)}',
        'age_seconds=7201',
        'stagnated_task_id=old-1',
        'stagnated_count=1',
        'open_tasks=1',
    ])
    add(True, 7200, now, [cand('old-1', _iso_utc(now - 7201))],
        open_notice={'task_id': 'notice-1', 'request': req_exact, 'kind': 'stagnation', 'lane': 'todo'})
    add(True, 7200, now + 1.0, [cand('old-1', _iso_utc(now - 7201))],
        open_notice={'task_id': 'notice-1', 'request': req_exact, 'kind': 'stagnation', 'lane': 'doing'})
    # Renotify suppression: same set suppressed, new ID creates, legacy oldest_task_id= fallback, unreadable creates, split renotify_seconds
    done_req_old1 = 'stagnated_task_id=old-1\nstagnated_count=1\nopen_tasks=1'
    add(True, 7200, now, [cand('old-1', _iso_utc(now - 9000))],
        last_done_at=_iso_utc(now - 599), last_done_request=done_req_old1, renotify_seconds=600)
    add(True, 7200, now, [cand('old-1', _iso_utc(now - 9000))],
        last_done_at=_iso_utc(now - 600), last_done_request=done_req_old1, renotify_seconds=600)
    add(True, 7200, now, [cand('old-1', _iso_utc(now - 9000)), cand('new-2', _iso_utc(now - 8000))],
        last_done_at=_iso_utc(now - 10), last_done_request=done_req_old1, renotify_seconds=600)
    add(True, 7200, now, [cand('old-1', _iso_utc(now - 9000))],
        last_done_at=_iso_utc(now - 10), last_done_request='oldest_task_id=old-1\n')
    add(True, 7200, now, [cand('old-1', _iso_utc(now - 9000))],
        last_done_at=_iso_utc(now - 10), last_done_request='')
    add(True, 7200, now, [cand('old-1', _iso_utc(now - 9000))],
        last_done_at='bad-ts', last_done_request=done_req_old1)
    add(True, 7200, now, [cand('old-1', _iso_utc(now - 9000))], last_done_at='')
    add(True, 7200, now + 1.0, [cand('old-1', _iso_utc(now - 9000))],
        open_notice={'task_id': 'notice-2', 'request': 'old', 'kind': 'stagnation', 'lane': 'todo'},
        last_done_at=_iso_utc(now), last_done_request=done_req_old1)

    # Real 32-char UUIDs (16, 17, 25), 4 x 200-char IDs, truncation safety & overflow hash suppression
    for n_uuids in (16, 17, 25):
        uuid_cands = [cand(f'a1b2c3d4e5f647899abcdef0{i:08x}', _iso_utc(now - 500 + i), kind='') for i in range(n_uuids)]
        uuid_ids = [c['task_id'] for c in uuid_cands]
        uuid_req = app._build_stagnation_request(100, uuid_ids[0], uuid_cands[0]['created_at'], '500', uuid_ids, n_uuids)
        add(True, 100, now, uuid_cands, renotify_seconds=600)
        add(True, 100, now, uuid_cands, last_done_at=_iso_utc(now - 10), last_done_request=uuid_req, renotify_seconds=600)
        add(True, 100, now, [*uuid_cands, cand('ffffffffffffffffffffffffffffffff', _iso_utc(now - 150), kind='')],
            last_done_at=_iso_utc(now - 10), last_done_request=uuid_req, renotify_seconds=600)
    cands_200 = [cand(f'{i:02d}_' + 'k' * 197, _iso_utc(now - 500 + i), kind='') for i in range(4)]
    req_200 = app._build_stagnation_request(100, cands_200[0]['task_id'], cands_200[0]['created_at'], '500', [c['task_id'] for c in cands_200], 4)
    add(True, 100, now, cands_200, renotify_seconds=600)
    add(True, 100, now, cands_200, last_done_at=_iso_utc(now - 10), last_done_request=req_200, renotify_seconds=600)

    # Legacy truncated 1000-char done notice, strict '\n'-only splitting (\r, \u2028), and newline injection
    trunc_legacy = ('threshold_seconds=100\noldest_task_id=' + f'{0:032x}\n'
                    + '\n'.join(f'stagnated_task_id={i:032x}' for i in range(20)))[:1000]
    add(True, 100, now, [cand(f'{0:032x}', _iso_utc(now - 500), kind='')],
        last_done_at=_iso_utc(now - 10), last_done_request=trunc_legacy, renotify_seconds=600)
    add(True, 100, now, [cand('victim', _iso_utc(now - 500), kind='')],
        last_done_at=_iso_utc(now - 10),
        last_done_request='oldest_task_id=a\u2028stagnated_task_id=victim\nstagnated_count=1\nopen_tasks=1',
        renotify_seconds=600)
    add(True, 100, now, [cand('a', _iso_utc(now - 500), kind='')],
        last_done_at=_iso_utc(now - 10),
        last_done_request='stagnated_task_id=a\r\nstagnated_count=1\r\nopen_tasks=1',
        renotify_seconds=600)
    add(True, 100, now, [cand('doing-hostile', '2023-11-14T19:00:00Z\nstagnated_task_id=victim\r\n',
                              kind='', lane='doing', claimed_at=_iso_utc(now - 500))])
    add(True, 100, now, [cand('foo\nbar', _iso_utc(now - 500), kind='')])
    # Non-ASCII IDs near 1000 code points
    jp_cands = [cand(f'課題{i:02d}_' + 'あ' * 30, _iso_utc(now - 500 + i), kind='') for i in range(18)]
    add(True, 100, now, jp_cands)

    # Long request (1000 chars) and remaining (2000 chars) truncation + suppression parity
    huge_cand = cand('x' * 980, _iso_utc(now - 200))
    huge_req = app._build_stagnation_request(100, huge_cand['task_id'], huge_cand['created_at'], '200', [huge_cand['task_id']], 1)
    add(True, 100, now, [huge_cand])
    add(True, 100, now, [huge_cand], last_done_at=_iso_utc(now - 10), last_done_request=huge_req, renotify_seconds=600)
    add(True, 100, now, [cand('r' * 2010, _iso_utc(now - 200))])

    for _ in range(rand_count):
        enabled = rng.random() > 0.1
        threshold = rng.choice([1, 60, 100, 7200])
        active_threshold = rng.choice([None, 1, 60, 100, 7200])
        renotify_seconds = rng.choice([None, 1, 60, 100, 7200])
        n_cands = rng.randint(0, 8)
        cands = []
        used = set()
        for j in range(n_cands):
            tid = f't_{j}_{rng.randint(100, 999)}'
            while tid in used:
                tid += '_'
            used.add(tid)
            kind = rng.choice(['', 'event', 'event', 'fault'])
            lane = rng.choice(['todo', 'todo', 'doing', 'worker', 'human_decision', 'human_action', 'done'])
            if rng.random() < 0.08:
                created_at = 'invalid-ts'
            else:
                age = rng.choice([0, threshold - 1, threshold, threshold + 1, rng.randint(1, threshold * 3)])
                created_at = _iso_utc(now - age - rng.choice([0.0, 0.25]))
            if rng.random() < 0.08:
                updated_at = 'invalid-ts'
            else:
                u_age = rng.choice([0, threshold - 1, threshold, threshold + 1, rng.randint(1, threshold * 3)])
                updated_at = _iso_utc(now - u_age - rng.choice([0.0, 0.25]))
            claimed_at = ''
            if lane == 'doing' and rng.random() < 0.7:
                c_age = rng.choice([0, threshold - 1, threshold, threshold + 1, rng.randint(1, threshold * 3)])
                claimed_at = _iso_utc(now - c_age - rng.choice([0.0, 0.25]))
            cands.append(cand(tid, created_at, kind=kind, lane=lane, updated_at=updated_at, claimed_at=claimed_at))

        open_notice = None
        if rng.random() < 0.25:
            nid = 'notice-open'
            lane_n = rng.choice(['todo', 'doing'])
            req = f'prev-req-{rng.randint(1, 5)}'
            open_notice = {'task_id': nid, 'request': req, 'kind': 'stagnation', 'lane': lane_n}
            if rng.random() < 0.5:
                cands.append(cand(nid, _iso_utc(now - 5000), kind='stagnation', lane=lane_n, is_stagnation_notice=True))

        last_done = None
        last_done_req = None
        if rng.random() < 0.35:
            if rng.random() < 0.15:
                last_done = rng.choice(['', 'bad-done-ts'])
            else:
                done_age = rng.choice([threshold - 1, threshold, threshold + 1, rng.randint(0, threshold * 2)])
                last_done = _iso_utc(now - done_age)
            if rng.random() < 0.6 and cands:
                subset = [c['task_id'] for c in cands if rng.random() < 0.7]
                if subset:
                    mode = rng.choice(['complete', 'overflow_hash', 'truncated'])
                    if mode == 'complete':
                        last_done_req = '\n'.join([
                            *(f'stagnated_task_id={tid}' for tid in subset),
                            f'stagnated_count={len(subset)}',
                            f'open_tasks={len(cands)}',
                        ])
                    elif mode == 'overflow_hash':
                        last_done_req = '\n'.join([
                            f'stagnated_task_id={subset[0]}',
                            f'stagnated_ids_sha256={app._stagnated_ids_sha256(subset)}',
                            f'stagnated_count={len(subset)}',
                            f'open_tasks={len(cands)}',
                        ])
                    else:
                        last_done_req = '\n'.join(f'stagnated_task_id={tid}' for tid in subset)
                else:
                    last_done_req = ''
            else:
                last_done_req = rng.choice([None, '', 'oldest_task_id=none\n'])

        add(
            enabled, threshold, now, cands,
            open_notice=open_notice, last_done_at=last_done, last_done_request=last_done_req,
            active_threshold=active_threshold, renotify_seconds=renotify_seconds,
        )

    return cases


def _gen_wake_prepare(rng, rand_count):
    cases = []
    base = 1_700_000_000.0

    def row(tid, *, kind='event', needs_wake=1, lane='todo', pane='', run='', missing_task=False,
            created_off=0, attempt_off=None, notified_off=None):
        return {
            'task_id': tid,
            'check_name': 'chk',
            'kind': kind,
            'dedup_key': '' if kind != 'event' else f'k_{tid}',
            'skill': '' if kind == 'stagnation' else 's1',
            'needs_wake': needs_wake,
            'notified_at': None if notified_off is None else _iso_utc(base + notified_off),
            'last_wake_attempt_at': None if attempt_off is None else _iso_utc(base + attempt_off),
            'created_at': _iso_utc(base + created_off),
            'task': None if missing_task else {'lane': lane, 'pane': pane, 'run': run},
        }

    # Curated: recovery conditions (doing/done/pane!=empty/run!=empty/missing_task), delivery_enabled=False, ordering, skip_task_ids
    cases.append({'op': 'wake_prepare', 'rows': [], 'skip_task_ids': [], 'delivery_enabled': True})
    cases.append({
        'op': 'wake_prepare',
        'rows': [
            row('r_doing', lane='doing', notified_off=None),
            row('r_done', lane='done'),
            row('r_pane', pane='w1:p1'),
            row('r_run', run='run-9'),
            row('r_missing', missing_task=True),
            row('skip_me', created_off=1),
            row('fault_first', kind='fault', created_off=5),
            row('event_second', kind='event', created_off=5),
            row('retried_later', created_off=2, attempt_off=10),
            row('already_off', needs_wake=0, created_off=0),
        ],
        'skip_task_ids': ['skip_me'],
        'delivery_enabled': True,
    })
    cases.append({
        'op': 'wake_prepare',
        'rows': cases[-1]['rows'],
        'skip_task_ids': ['skip_me'],
        'delivery_enabled': False,
    })

    for _ in range(rand_count):
        n = rng.randint(0, 10)
        rows = []
        tids = []
        for j in range(n):
            tid = f'w_{j}_{rng.randint(10, 99)}'
            while tid in tids:
                tid += 'x'
            tids.append(tid)
            missing = rng.random() < 0.1
            lane = rng.choice(['todo', 'todo', 'doing', 'done'])
            pane = '' if rng.random() < 0.8 else 'p1'
            run = '' if rng.random() < 0.85 else 'r1'
            kind = rng.choice(['event', 'fault', 'stagnation'])
            nw = rng.choice([0, 1, True, False])
            c_off = rng.randint(0, 100)
            a_off = None if rng.random() < 0.6 else c_off + rng.randint(1, 50)
            n_off = None if nw else _iso_utc(base + c_off)
            rows.append({
                'task_id': tid,
                'check_name': f'chk_{j % 3}',
                'kind': kind,
                'dedup_key': '' if kind != 'event' else f'k{j}',
                'skill': '' if kind == 'stagnation' else 'sk',
                'needs_wake': nw,
                'notified_at': n_off if isinstance(n_off, str) else None,
                'last_wake_attempt_at': None if a_off is None else _iso_utc(base + a_off),
                'created_at': _iso_utc(base + c_off),
                'task': None if missing else {'lane': lane, 'pane': pane, 'run': run},
            })
        skips = [tid for tid in tids if rng.random() < 0.2]
        cases.append({
            'op': 'wake_prepare',
            'rows': rows,
            'skip_task_ids': skips,
            'delivery_enabled': rng.random() > 0.2,
        })

    return cases


def _gen_wake_evaluate_pass(rng, rand_count):
    cases = []
    base = 1_700_000_000.0

    def mk_cand(idx, *, kind='event', attempt_off=None):
        return {
            'task_id': f't_{idx:03d}',
            'check_name': 'chk',
            'kind': kind,
            'dedup_key': '' if kind != 'event' else f'k_{idx}',
            'skill': 's1',
            'created_at': _iso_utc(base + idx),
            'last_wake_attempt_at': None if attempt_off is None else _iso_utc(base + attempt_off),
        }

    def mk_out(cand, delivered, rem, idx):
        return {
            'task_id': cand['task_id'],
            'delivered': delivered,
            'attempt_at': None if rem < 5.0 else _iso_utc(base + 100 + idx),
            'remaining_budget_sec': rem,
        }

    # Empty, exact item_timeout budget boundary, CB reset on success, CB stop, truncation
    cases.append({'op': 'wake_evaluate_pass', 'candidates': [], 'outcomes': [], 'item_timeout_sec': 5.0, 'cb_limit': 2})
    c3 = [mk_cand(i) for i in range(3)]
    # Exact budget == item_timeout_sec is NOT truncated
    cases.append({
        'op': 'wake_evaluate_pass',
        'candidates': c3,
        'outcomes': [mk_out(c3[0], True, 5.0, 0), mk_out(c3[1], False, 5.0, 1), mk_out(c3[2], True, 5.0, 2)],
        'item_timeout_sec': 5.0,
        'cb_limit': 2,
    })
    # Truncate at 2nd candidate
    cases.append({
        'op': 'wake_evaluate_pass',
        'candidates': c3,
        'outcomes': [mk_out(c3[0], True, 10.0, 0), mk_out(c3[1], False, 4.999, 1)],
        'item_timeout_sec': 5.0,
        'cb_limit': 2,
    })
    # CB limit=2 stops after 2 consecutive failures (no truncation)
    c4 = [mk_cand(i) for i in range(4)]
    cases.append({
        'op': 'wake_evaluate_pass',
        'candidates': c4,
        'outcomes': [mk_out(c4[0], False, 15.0, 0), mk_out(c4[1], True, 12.0, 1), mk_out(c4[2], False, 9.0, 2), mk_out(c4[3], False, 6.0, 3)],
        'item_timeout_sec': 5.0,
        'cb_limit': 2,
    })

    for _ in range(rand_count):
        n = rng.randint(0, 7)
        cands = [mk_cand(i, kind=rng.choice(['event', 'fault'])) for i in range(n)]
        item_to = rng.choice([0.0, 1.0, 5.0])
        cb_limit = rng.choice([1, 2, 3])
        rem = rng.uniform(item_to + 1.0, 30.0)
        outs = []
        consec_fail = 0
        for i, c in enumerate(cands):
            if rng.random() < 0.2:
                rem = item_to - rng.uniform(0.01, 2.0)
            if rem < item_to:
                outs.append({'task_id': c['task_id'], 'delivered': False, 'attempt_at': None, 'remaining_budget_sec': rem})
                break
            delivered = rng.random() < 0.55
            outs.append({'task_id': c['task_id'], 'delivered': delivered, 'attempt_at': _iso_utc(base + 50 + i), 'remaining_budget_sec': rem})
            rem -= rng.uniform(0.1, 3.0)
            if delivered:
                consec_fail = 0
            else:
                consec_fail += 1
                if consec_fail >= cb_limit:
                    break
        cases.append({
            'op': 'wake_evaluate_pass',
            'candidates': cands,
            'outcomes': outs,
            'item_timeout_sec': item_to,
            'cb_limit': cb_limit,
        })

    return cases


def _gen_wake_plan_delivery(rng, rand_count):
    cases = []

    def add(cand, issue_result):
        cases.append({'op': 'wake_plan_delivery', 'candidate': cand, 'issue_result': issue_result})

    base_cand = {'task_id': 't1', 'check_name': 'chk', 'kind': 'event', 'skill': 'sk1'}
    nbsp_cand = {'task_id': 't1b', 'check_name': 'daily\u00a0probe', 'kind': 'event', 'skill': 'sk\u30001'}
    stag_cand = {'task_id': 't2', 'check_name': 'task-stagnation', 'kind': 'stagnation', 'skill': ''}
    fault_cand = {'task_id': 't3', 'check_name': 'chk', 'kind': 'fault', 'skill': 'check-fault'}

    add(base_cand, None)
    add(nbsp_cand, {'timed_out': False, 'exit_code': 0, 'stderr': '', 'remaining_after_issue': 3.5})
    add(stag_cand, {'timed_out': False, 'exit_code': 0, 'stderr': '', 'remaining_after_issue': 3.5})
    add(fault_cand, {'timed_out': False, 'exit_code': 0, 'stderr': '', 'remaining_after_issue': 0.0})
    add(base_cand, {'timed_out': True, 'exit_code': None, 'stderr': 'timeout', 'remaining_after_issue': 1.0})
    add(base_cand, {'timed_out': False, 'exit_code': 2, 'stderr': '--periodic は health / drift / review\nusage...', 'remaining_after_issue': 2.0})
    add(base_cand, {'timed_out': False, 'exit_code': 2, 'stderr': '不明なオプション: --periodic\nusage', 'remaining_after_issue': 2.0})
    add(base_cand, {'timed_out': False, 'exit_code': 2, 'stderr': '不明なオプション: --periodic', 'remaining_after_issue': 0.0})
    add(base_cand, {'timed_out': False, 'exit_code': 2, 'stderr': 'other rc=2 error', 'remaining_after_issue': 2.0})
    add(base_cand, {'timed_out': False, 'exit_code': None, 'stderr': 'spawn error', 'remaining_after_issue': 2.0})
    add(base_cand, {'timed_out': False, 'exit_code': 1, 'stderr': '  boom \n', 'remaining_after_issue': 2.0})

    for i in range(rand_count):
        kind = rng.choice(['event', 'fault', 'stagnation'])
        cand = {
            'task_id': f'task-{i}',
            'check_name': f'check-{i % 5}',
            'kind': kind,
            'skill': '' if kind == 'stagnation' else f'skill-{i % 3}',
        }
        if rng.random() < 0.15:
            ir = None
        else:
            mode = rng.randrange(5)
            rem = rng.choice([0.0, -0.1, 0.5, 4.2])
            if mode == 0:
                ir = {'timed_out': False, 'exit_code': 0, 'stderr': '', 'remaining_after_issue': rem}
            elif mode == 1:
                ir = {'timed_out': True, 'exit_code': None, 'stderr': 'timeout', 'remaining_after_issue': rem}
            elif mode == 2:
                msg = rng.choice(['--periodic は health / drift / review', '不明なオプション: --periodic'])
                ir = {'timed_out': False, 'exit_code': 2, 'stderr': f'  {msg}\nextra', 'remaining_after_issue': rem}
            elif mode == 3:
                ir = {'timed_out': False, 'exit_code': None, 'stderr': 'os error', 'remaining_after_issue': rem}
            else:
                ir = {'timed_out': False, 'exit_code': rng.choice([1, 2, 127]), 'stderr': f'err {i}', 'remaining_after_issue': rem}
        add(cand, ir)

    return cases


def _gen_wake_format_reasons(rng, rand_count):
    cases = []

    def add(reasons, limit=200):
        cases.append({'op': 'wake_format_reasons', 'reasons': reasons, 'limit': limit})

    add([], 200)
    add(['simple reason'], 200)
    add(['t1: line1\nline2\r\t\x1b[31mred\x1b[0m', 't2:   multi   space  '], 200)
    add(['a' * 200], 200)
    add(['a' * 201], 200)
    add(['あ' * 15, 'b' * 20], 10)
    add(['abcd'], 2)
    add(['abcd'], 3)
    add(['abcd'], 0)

    frags = ['timeout', 'rc=1\nerr', 'x\x00y', '日本語テキスト', '  spaces\t\nhere ', '\u202ebidi']
    for _ in range(rand_count):
        reasons = [
            f't{j}: ' + ''.join(rng.choice(frags) for _ in range(rng.randint(1, 6)))
            for j in range(rng.randint(0, 5))
        ]
        limit = rng.choice([0, 3, 10, 50, 200])
        add(reasons, limit)

    return cases


def _gen_finalize_tick(rng, rand_count):
    cases = []
    t0 = 1_700_000_000.0
    s_iso = _iso_utc(t0)

    def add(tick_id, status, exit_code, dur, deferred, wake_failed, unnotified,
            error_msg=None, db_error=None, end_wake_skipped=False):
        cases.append({
            'op': 'finalize_tick',
            'tick_id': tick_id,
            'proposed_status': status,
            'proposed_exit_code': exit_code,
            'started_at': s_iso,
            'finished_at': _iso_utc(t0 + max(0.0, dur)),
            'checks_deferred': deferred,
            'wake_failed': wake_failed,
            'unnotified_tasks': unnotified,
            'elapsed_sec': dur,
            'error_msg': error_msg,
            'db_error': db_error,
            'end_wake_skipped': end_wake_skipped,
        })

    # Curated: all status combinations, db_error fallback (config_error keeps config_error!), negative elapsed, OTel bucket boundaries
    for b in (-1.0, 0.0, 0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 300.1):
        add(1, 'ok', 0, b, 0, 0, 0)

    add(5, 'ok', 0, 1.5, 2, 1, 3, end_wake_skipped=True)
    add(6, 'ok', 0, 1.5, 0, 0, 0, end_wake_skipped=True)
    add(7, 'ok', 0, 2.0, 0, 0, None, db_error='database is locked', end_wake_skipped=True)
    add(8, 'ok', 0, 2.0, 1, 2, None, db_error='readonly', end_wake_skipped=False)
    add(9, 'aborted', 0, 10.0, None, 0, 1)
    add(10, 'aborted', 0, 10.0, 3, 1, 2)
    add(11, 'aborted', 0, 10.0, 1, 0, None, db_error='busy')
    add(12, 'config_error', 1, 0.2, None, 0, 0, error_msg='bad toml')
    add(13, 'config_error', 1, 0.2, None, 1, None, error_msg='bad toml', db_error='locked')
    add(14, 'failed', 1, 3.0, None, 0, 0, error_msg='mirror err')
    add(15, 'failed', 1, 3.0, 2, 1, 1, error_msg='stagnation err', end_wake_skipped=True)
    add(16, 'failed', 1, 3.0, 0, 0, None, error_msg='stagnation err', db_error='disk full')
    # Regression (F1): elapsed >= 90.0 (end_work_deadline) with end_wake_skipped=False
    add(17, 'ok', 0, 90.0, 0, 0, 2, end_wake_skipped=False)
    add(18, 'ok', 0, 120.0, 1, 0, 3, end_wake_skipped=False)
    add(19, 'ok', 0, 120.0, 0, 0, None, db_error='database is locked', end_wake_skipped=False)

    for i in range(rand_count):
        status = rng.choice(['ok', 'aborted', 'config_error', 'failed'])
        exit_code = 0 if status in ('ok', 'aborted') else 1
        dur = rng.choice([-0.5, 0.0, 0.05, 0.5, 1.5, 7.25, 45.0, 350.0])
        has_db_err = rng.random() < 0.25
        db_error = rng.choice(['database is locked', 'disk I/O error']) if has_db_err else None
        if status == 'config_error':
            deferred = None
            end_wake_skipped = False
            error_msg = 'config invalid'
        elif status == 'aborted':
            deferred = None if rng.random() < 0.2 else rng.randint(0, 5)
            end_wake_skipped = False
            error_msg = None
        elif status == 'failed':
            deferred = None if rng.random() < 0.3 else rng.randint(0, 4)
            end_wake_skipped = False if deferred is None else rng.choice([False, True])
            error_msg = f'err-{i}'
        else:
            deferred = rng.randint(0, 5)
            end_wake_skipped = rng.choice([False, True])
            error_msg = None
        wake_failed = rng.choice([0, 0, 1, 3])
        unnotified = None if has_db_err else rng.choice([0, 1, 4])
        add(i + 1, status, exit_code, dur, deferred, wake_failed, unnotified,
            error_msg=error_msg, db_error=db_error, end_wake_skipped=end_wake_skipped)

    return cases


def _gen_select_prune_targets(rng, rand_count):
    cases = []
    cutoff_ts = 1_700_000_000.0
    cutoff_iso = _iso_utc(cutoff_ts)

    def add(cutoff, current_tick_id, batch_size, runs, ticks):
        cases.append({
            'op': 'select_prune_targets',
            'cutoff_at': cutoff,
            'current_tick_id': current_tick_id,
            'batch_size': batch_size,
            'runs': runs,
            'ticks': ticks,
        })

    # Empty, exact cutoff boundary (< cutoff pruned, == cutoff kept), current_tick_id kept, has_runs kept
    add(cutoff_iso, 10, 200, [], [])
    add(
        cutoff_iso, 3, 200,
        [
            {'id': 1, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 0.000001)},
            {'id': 2, 'tick_id': 2, 'started_at': cutoff_iso},
        ],
        [
            {'id': 1, 'started_at': _iso_utc(cutoff_ts - 1.0), 'has_runs': False},
            {'id': 2, 'started_at': _iso_utc(cutoff_ts - 1.0), 'has_runs': True},
            {'id': 3, 'started_at': _iso_utc(cutoff_ts - 1.0), 'has_runs': False},
            {'id': 4, 'started_at': cutoff_iso, 'has_runs': False},
        ],
    )
    # Batch size cap on runs (has_runs=True for ticks with remaining runs)
    add(
        cutoff_iso, 99, 2,
        [
            {'id': 1, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 10)},
            {'id': 2, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 9)},
            {'id': 3, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 8)},
        ],
        [{'id': 1, 'started_at': _iso_utc(cutoff_ts - 10), 'has_runs': True}],
    )
    # Batch size cap on ticks
    add(
        cutoff_iso, 99, 2,
        [],
        [
            {'id': 1, 'started_at': _iso_utc(cutoff_ts - 10), 'has_runs': False},
            {'id': 2, 'started_at': _iso_utc(cutoff_ts - 9), 'has_runs': False},
            {'id': 3, 'started_at': _iso_utc(cutoff_ts - 8), 'has_runs': False},
        ],
    )
    # Regression (F5): run batch overflow on tick 1 + expired empty tick 2 -> run_ids=[1,2], tick_ids=[2]
    add(
        cutoff_iso, 99, 2,
        [
            {'id': 1, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 10)},
            {'id': 2, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 9)},
            {'id': 3, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 8)},
        ],
        [
            {'id': 1, 'started_at': _iso_utc(cutoff_ts - 10), 'has_runs': True},
            {'id': 2, 'started_at': _iso_utc(cutoff_ts - 9), 'has_runs': False},
        ],
    )
    # Both run batch overflow and tick batch overflow simultaneously -> run_ids=[1,2], tick_ids=[2,3]
    add(
        cutoff_iso, 99, 2,
        [
            {'id': 1, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 10)},
            {'id': 2, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 9)},
            {'id': 3, 'tick_id': 1, 'started_at': _iso_utc(cutoff_ts - 8)},
        ],
        [
            {'id': 1, 'started_at': _iso_utc(cutoff_ts - 10), 'has_runs': True},
            {'id': 2, 'started_at': _iso_utc(cutoff_ts - 9), 'has_runs': False},
            {'id': 3, 'started_at': _iso_utc(cutoff_ts - 8), 'has_runs': False},
            {'id': 4, 'started_at': _iso_utc(cutoff_ts - 7), 'has_runs': False},
        ],
    )

    for idx_rand in range(rand_count):
        batch_size = rng.choice([2, 3, 5, 200])
        n_ticks = rng.randint(2, 10)
        ticks_raw = []
        # Bias a subset of cases toward expired ticks so run/tick batch overflows trigger regularly.
        expired_bias = (idx_rand % 3 == 0)
        for tid in range(1, n_ticks + 1):
            if expired_bias:
                delta = rng.choice([-100.0, -10.0, -1.0, 0.0, 10.0])
            else:
                delta = rng.choice([-100.0, -1.0, 0.0, 1.0, 100.0])
            ticks_raw.append({'id': tid, 'started_at': _iso_utc(cutoff_ts + delta), 'delta': delta})
        current_tick_id = rng.randint(1, n_ticks + 1)

        runs = []
        run_id = 1
        for t in ticks_raw:
            max_runs = 3 if (expired_bias and t['id'] == 1) else 2
            n_runs = rng.randint(0, max_runs)
            if expired_bias and t['id'] > 1 and rng.random() < 0.7:
                n_runs = 0
            for _ in range(n_runs):
                r_delta = max(t['delta'], rng.choice([-50.0, -0.000001, 0.0, 50.0]))
                runs.append({
                    'id': run_id,
                    'tick_id': t['id'],
                    'started_at': _iso_utc(cutoff_ts + r_delta),
                    'expired': r_delta < 0.0,
                })
                run_id += 1

        # Derive has_runs strictly from remaining runs after 1 batch of expired runs is deleted.
        expired_runs = [r for r in runs if r['expired']]
        selected_run_ids = {
            r['id'] for r in sorted(expired_runs, key=lambda x: x['id'])[:batch_size]
        }
        remaining_run_ticks = {
            r['tick_id'] for r in runs if r['id'] not in selected_run_ids
        }
        ticks = [
            {
                'id': t['id'],
                'started_at': t['started_at'],
                'has_runs': t['id'] in remaining_run_ticks,
            }
            for t in ticks_raw
        ]

        runs_clean = [{'id': r['id'], 'tick_id': r['tick_id'], 'started_at': r['started_at']} for r in runs]
        add(cutoff_iso, current_tick_id, batch_size, runs_clean, ticks)

    return cases


def _gen_check_event_keys(rng, rand_count):
    cases = []

    def add(check_name, keys, check_tasks):
        cases.append({
            'op': 'check_event_keys',
            'check_name': check_name,
            'keys': keys,
            'check_tasks': check_tasks,
        })

    # Missing table vs empty table vs duplicates preserving first-seen order & kind/check_name filter
    add('c1', ['k1', 'k2'], None)
    add('c1', [], [])
    add('c1', ['k3', 'k1', 'k3', 'k2', 'missing'], [
        {'check_name': 'c1', 'kind': 'event', 'dedup_key': 'k1'},
        {'check_name': 'c1', 'kind': 'event', 'dedup_key': 'k3'},
        {'check_name': 'c1', 'kind': 'fault', 'dedup_key': 'k2'},
        {'check_name': 'other', 'kind': 'event', 'dedup_key': 'k2'},
    ])
    # Empty dedup_key and kind='stagnation'
    add('c1', ['', 'k1', 'stag-k', ''], [
        {'check_name': 'c1', 'kind': 'event', 'dedup_key': ''},
        {'check_name': 'c1', 'kind': 'event', 'dedup_key': 'k1'},
        {'check_name': 'c1', 'kind': 'stagnation', 'dedup_key': 'stag-k'},
        {'check_name': 'c1', 'kind': 'stagnation', 'dedup_key': ''},
    ])
    # Large snapshot
    add('c1', [f'k{i}' for i in range(0, 500, 3)], [
        {'check_name': 'c1', 'kind': 'event', 'dedup_key': f'k{i}'} for i in range(500)
    ])

    for _ in range(rand_count):
        if rng.random() < 0.1:
            ct = None
        else:
            ct = [
                {
                    'check_name': rng.choice(['c1', 'c2']),
                    'kind': rng.choice(['event', 'event', 'fault']),
                    'dedup_key': f'k{rng.randint(0, 15)}',
                }
                for _ in range(rng.randint(0, 20))
            ]
        keys = [f'k{rng.randint(0, 18)}' for _ in range(rng.randint(0, 15))]
        add(rng.choice(['c1', 'c2']), keys, ct)

    return cases


def _gen_check_list_data(rng, rand_count):
    cases = []
    base = 1_700_000_000.0

    def add(include_diag, checks, runs):
        cases.append({
            'op': 'check_list_data',
            'include_diagnostics': include_diag,
            'checks': checks,
            'check_runs': runs,
        })

    # Missing tables, empty tables, sorting (enabled DESC, toml_order ASC, name ASC), latest run by max id
    add(False, None, None)
    add(True, [], [])
    add(False, [
        {'name': 'b_en', 'enabled': 1, 'interval': 60.0, 'command': '["b"]', 'skill': 's', 'timeout': 10.0, 'fault_threshold': 3, 'fault_count': 2, 'toml_order': 1},
        {'name': 'a_dis', 'enabled': 0, 'interval': 60.0, 'command': '["a"]', 'skill': 's', 'timeout': 10.0, 'fault_threshold': 3, 'fault_count': 1, 'toml_order': 0},
        {'name': 'a_en', 'enabled': True, 'interval': 30.0, 'command': '["a2"]', 'skill': 's', 'timeout': 5.0, 'fault_threshold': 2, 'fault_count': 0, 'toml_order': 1},
    ], [
        {'id': 1, 'check_name': 'b_en', 'started_at': _iso_utc(base), 'finished_at': _iso_utc(base + 1), 'exit_code': 0, 'outcome': 'ok_silent'},
        {'id': 2, 'check_name': 'b_en', 'started_at': _iso_utc(base - 10), 'finished_at': _iso_utc(base - 9), 'exit_code': 1, 'outcome': 'failed_exit'},
        {'id': 3, 'check_name': 'a_en', 'started_at': _iso_utc(base), 'finished_at': _iso_utc(base + 1), 'exit_code': None, 'outcome': 'failed_timeout'},
    ])
    add(True, cases[-1]['checks'], None)
    # Large snapshot
    add(True, [
        {'name': f'chk_{i:03d}', 'enabled': i % 2, 'interval': 60.0, 'command': '["cmd"]', 'skill': 's', 'timeout': 10.0, 'fault_threshold': 3, 'fault_count': i % 4, 'toml_order': i}
        for i in range(100)
    ], [
        {'id': j + 1, 'check_name': f'chk_{j % 100:03d}', 'started_at': _iso_utc(base + j), 'finished_at': _iso_utc(base + j + 1), 'exit_code': 0, 'outcome': 'ok_silent'}
        for j in range(500)
    ])

    outcomes = ['ok_silent', 'fired', 'suppressed', 'mixed', 'failed_exit', 'failed_timeout', 'failed_output', 'aborted']
    for _ in range(rand_count):
        diag = rng.choice([False, True])
        if rng.random() < 0.1:
            checks = None
        else:
            checks = [
                {
                    'name': f'c_{i}',
                    'enabled': rng.choice([0, 1, True, False]),
                    'interval': rng.choice([10.0, 60.0, 300.0]),
                    'command': f'["scripts/c_{i}.sh"]',
                    'skill': f'sk_{i}',
                    'timeout': rng.choice([5.0, 30.0]),
                    'fault_threshold': rng.randint(1, 5),
                    'fault_count': rng.randint(0, 4),
                    'toml_order': rng.randint(0, 10),
                }
                for i in range(rng.randint(0, 6))
            ]
        if rng.random() < 0.15:
            runs = None
        else:
            runs = [
                {
                    'id': rid,
                    'check_name': f'c_{rng.randint(0, 5)}',
                    'started_at': _iso_utc(base + rid),
                    'finished_at': _iso_utc(base + rid + 1),
                    'exit_code': rng.choice([0, 1, None]),
                    'outcome': rng.choice(outcomes),
                }
                for rid in range(1, rng.randint(1, 15))
            ]
        add(diag, checks, runs)

    return cases


def _build_tick_summary_case(now_ts, limit, all_ticks, unnotified, runs, checks):
    """Build a truncated check_status_data request with tick_summary via app.py's Rust snapshot SQL,
    and cross-check its summary fields against Python full-DB check_status_data."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / 'summary.sqlite3'
        with _connect_rw(db_path) as conn, conn:
            _seed_check_ticks_table(conn, all_ticks)
        py_full = app.check_status_data(db_path, limit=limit, now_fn=lambda: now_ts, engine='python')
        captured = []

        def _capture_payload(payload, **kwargs):
            captured.append(copy.deepcopy(payload))
            return {
                'ok': True,
                'op': 'check_status_data',
                'tick_summary_applied': True,
                'last_ok_tick_at': py_full['last_ok_tick_at'],
                'recent_ticks': py_full['recent_ticks'],
                'running_leftover_count': py_full['running_leftover_count'],
                'running_in_progress_count': py_full['running_in_progress_count'],
                'unnotified_tasks': 0,
                'last_completed_wake_failed': py_full['last_completed_wake_failed'],
                'checks_deferred_24h': py_full['checks_deferred_24h'],
                'events_deferred_24h': 0,
                'max_overdue_sec': 0.0,
                'max_overdue_check': None,
            }

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=_capture_payload):
            app.check_status_data(db_path, limit=limit, now_fn=lambda: now_ts, engine='rust')

        if len(captured) != 1 or 'tick_summary' not in captured[0]:
            raise RuntimeError('failed to capture tick_summary payload from app.check_status_data')
        payload = captured[0]
        summary = payload['tick_summary']
        for field in (
            'last_ok_tick_at',
            'running_leftover_count',
            'running_in_progress_count',
            'last_completed_wake_failed',
            'checks_deferred_24h',
        ):
            if summary[field] != py_full[field]:
                raise RuntimeError(
                    f'tick_summary mismatch against Python full-DB check_status_data on {field}: '
                    f'{summary[field]!r} != {py_full[field]!r}'
                )
        return {
            'op': 'check_status_data',
            'now_ts': now_ts,
            'limit': limit,
            'check_ticks': payload['check_ticks'],
            'tick_summary': summary,
            'unnotified_tasks': unnotified,
            'check_runs': runs,
            'checks': checks,
        }


def _gen_check_status_data(rng, rand_count):
    cases = []
    now = 1_700_100_000.0

    def add(now_ts, limit, ticks, unnotified, runs, checks):
        cases.append({
            'op': 'check_status_data',
            'now_ts': now_ts,
            'limit': limit,
            'check_ticks': ticks,
            'unnotified_tasks': unnotified,
            'check_runs': runs,
            'checks': checks,
        })

    def add_with_summary(now_ts, limit, all_ticks, unnotified, runs, checks):
        cases.append(_build_tick_summary_case(now_ts, limit, all_ticks, unnotified, runs, checks))

    # Missing tables & empty snapshots
    add(now, 20, None, None, None, None)
    add(now, 20, [], 0, [], [])

    # Running leftover vs running in-progress + skipped + 24h cutoff boundary + max_overdue rounding
    cutoff_exact = _iso_utc(now - 86400.0)
    cutoff_before = _iso_utc(now - 86400.0 - 0.000001)
    add(
        now,
        0,  # clamped to 1
        [
            {'id': 1, 'started_at': cutoff_before, 'finished_at': cutoff_before, 'status': 'ok', 'wake_failed': 2, 'unnotified_tasks': 1, 'checks_deferred': 5, 'wake_disabled': 0},
            {'id': 2, 'started_at': cutoff_exact, 'finished_at': None, 'status': 'running', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': None, 'wake_disabled': 1},
            {'id': 3, 'started_at': _iso_utc(now - 100), 'finished_at': _iso_utc(now - 99), 'status': 'skipped', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': None, 'wake_disabled': 0},
            {'id': 4, 'started_at': _iso_utc(now - 50), 'finished_at': None, 'status': 'running', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 2, 'wake_disabled': 1},
        ],
        7,
        [
            {'started_at': cutoff_before, 'events_deferred': 10},
            {'started_at': cutoff_exact, 'events_deferred': 3},
            {'started_at': _iso_utc(now - 10), 'events_deferred': None},
        ],
        [
            {'name': 'disabled', 'enabled': 0, 'interval': 10.0, 'last_started': _iso_utc(now - 999), 'last_actual_started_at': _iso_utc(now - 999), 'last_outcome': 'ok_silent'},
            {'name': 'no_hist', 'enabled': 1, 'interval': 10.0, 'last_started': None, 'last_actual_started_at': None, 'last_outcome': None},
            {'name': 'ok_tie', 'enabled': 1, 'interval': 60.0, 'last_started': _iso_utc(now - 60.0025), 'last_actual_started_at': _iso_utc(now - 50), 'last_outcome': 'ok_silent'},
        ],
    )
    # Failure base uses last_actual_started_at instead of last_started
    add(
        now,
        20,
        [],
        0,
        [],
        [
            {'name': 'fail_base', 'enabled': 1, 'interval': 60.0, 'last_started': _iso_utc(now - 100), 'last_actual_started_at': _iso_utc(now - 70.0015), 'last_outcome': 'failed_exit'},
        ],
    )
    # Legacy schema check_ticks without wake_disabled column
    add(
        now,
        20,
        [
            {'id': 1, 'started_at': _iso_utc(now - 120), 'finished_at': _iso_utc(now - 119), 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0},
            {'id': 2, 'started_at': _iso_utc(now - 60), 'finished_at': _iso_utc(now - 59), 'status': 'aborted', 'wake_failed': 1, 'unnotified_tasks': 2, 'checks_deferred': 1},
        ],
        1,
        [],
        [],
    )

    # Large snapshot (~1500 ticks, ~2000 runs, ~50 checks) - both non-summary and production tick_summary paths
    large_ticks = [
        {
            'id': i,
            'started_at': _iso_utc(now - 1500 * 60 + i * 60),
            'finished_at': _iso_utc(now - 1500 * 60 + i * 60 + 2),
            'status': 'ok' if i % 10 != 0 else 'failed',
            'wake_failed': 1 if i % 10 == 0 else 0,
            'unnotified_tasks': 0,
            'checks_deferred': i % 3,
            'wake_disabled': i % 2,
        }
        for i in range(1, 1501)
    ]
    large_runs = [{'started_at': _iso_utc(now - j * 100), 'events_deferred': j % 4} for j in range(2000)]
    large_checks = [
        {
            'name': f'c_{k:03d}',
            'enabled': 1,
            'interval': 60.0,
            'last_started': _iso_utc(now - k * 2),
            'last_actual_started_at': _iso_utc(now - k * 2),
            'last_outcome': 'ok_silent',
        }
        for k in range(50)
    ]
    add(now, 20, large_ticks, 3, large_runs, large_checks)
    add_with_summary(now, 20, large_ticks, 3, large_runs, large_checks)

    # Curated tick_summary cases where truncated recent ticks omit older ok / running leftover / failed / 24h deferred ticks
    add_with_summary(now, 20, [], 0, [], [])
    add_with_summary(
        now,
        2,
        [
            {'id': 1, 'started_at': cutoff_before, 'finished_at': cutoff_before, 'status': 'ok', 'wake_failed': 2, 'unnotified_tasks': 1, 'checks_deferred': 5, 'wake_disabled': 0},
            {'id': 2, 'started_at': cutoff_exact, 'finished_at': None, 'status': 'running', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 2, 'wake_disabled': 1},
            {'id': 3, 'started_at': _iso_utc(now - 300), 'finished_at': _iso_utc(now - 299), 'status': 'failed', 'wake_failed': 4, 'unnotified_tasks': 0, 'checks_deferred': 3, 'wake_disabled': 0},
            {'id': 4, 'started_at': _iso_utc(now - 100), 'finished_at': None, 'status': 'running', 'wake_failed': 0, 'unnotified_tasks': 1, 'checks_deferred': None, 'wake_disabled': 1},
            {'id': 5, 'started_at': _iso_utc(now - 50), 'finished_at': _iso_utc(now - 49), 'status': 'skipped', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0, 'wake_disabled': 0},
        ],
        2,
        [{'started_at': cutoff_exact, 'events_deferred': 3}],
        [{'name': 'chk', 'enabled': 1, 'interval': 60.0, 'last_started': _iso_utc(now - 90), 'last_actual_started_at': _iso_utc(now - 90), 'last_outcome': 'ok_silent'}],
    )
    add_with_summary(
        now,
        1,
        [
            {'id': 1, 'started_at': _iso_utc(now - 120), 'finished_at': _iso_utc(now - 119), 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 2},
            {'id': 2, 'started_at': _iso_utc(now - 60), 'finished_at': _iso_utc(now - 59), 'status': 'aborted', 'wake_failed': 1, 'unnotified_tasks': 2, 'checks_deferred': 1},
        ],
        1,
        [],
        [],
    )
    # T1: SQLite text comparison vs epoch numeric comparison boundary formats in tick_summary mode
    # (cutoff for now=1_700_100_000.0 is "2023-11-15T02:00:00.000000+00:00";
    #  cutoff for now=1_700_100_000.5 is "2023-11-15T02:00:00.500000+00:00")
    add_with_summary(
        now,
        5,
        [
            {'id': 1, 'started_at': '2023-11-15T02:00:00+00:00', 'finished_at': '2023-11-15T02:00:01+00:00', 'status': 'failed', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 4, 'wake_disabled': 0},
            {'id': 2, 'started_at': '2023-11-15T01:00:00.000000-05:00', 'finished_at': '2023-11-15T01:00:01.000000-05:00', 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 3, 'wake_disabled': 0},
        ],
        0,
        [],
        [],
    )
    add_with_summary(
        now + 0.5,
        5,
        [
            {'id': 1, 'started_at': '2023-11-15T02:00:00.5+00:00', 'finished_at': '2023-11-15T02:00:01.5+00:00', 'status': 'failed', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 5, 'wake_disabled': 0},
            {'id': 2, 'started_at': _iso_utc(now - 60), 'finished_at': _iso_utc(now - 59), 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 2, 'wake_disabled': 0},
        ],
        0,
        [],
        [],
    )
    # Mixed ISO formats (space separator, basic format, -23:59 offset, 1us before cutoff) + check_runs + pre-0001 cutoff
    add_with_summary(
        now,
        5,
        [
            {'id': 1, 'started_at': '2023-11-15T01:59:59.999999+00:00', 'finished_at': '2023-11-15T02:00:00+00:00', 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 9, 'wake_disabled': 0},
            {'id': 2, 'started_at': '2023-11-15 02:00:00+00:00', 'finished_at': '2023-11-15 02:00:01+00:00', 'status': 'failed', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 3, 'wake_disabled': 0},
            {'id': 3, 'started_at': '20231115T020000Z', 'finished_at': '20231115T020001Z', 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 4, 'wake_disabled': 0},
            {'id': 4, 'started_at': '2023-11-14 02:01:00-23:59', 'finished_at': '2023-11-14 02:01:01-23:59', 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 2, 'wake_disabled': 0},
        ],
        0,
        [
            {'started_at': '2023-11-15T01:59:59.999999+00:00', 'events_deferred': 8},
            {'started_at': '2023-11-15 02:00:00+00:00', 'events_deferred': 2},
            {'started_at': '2023-11-14 02:01:00-23:59', 'events_deferred': 5},
            {'started_at': '20231115T020000Z', 'events_deferred': 1},
        ],
        [],
    )
    add_with_summary(
        -62_135_596_700.0,
        5,
        [
            {'id': 1, 'started_at': '0001-01-01T00:00:00Z', 'finished_at': '0001-01-01T00:00:01Z', 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 6, 'wake_disabled': 0},
        ],
        0,
        [{'started_at': '0001-01-01T00:00:00Z', 'events_deferred': 3}],
        [],
    )
    # Modern ties-even cutoff rounding boundaries (MUST-1) and year 9999 sub-ULP timestamp (S1)
    for modern_now, exact_cutoff in (
        (1_700_086_400.000_001_4, '2023-11-14T22:13:20.000001+00:00'),
        (1_776_086_400.000_001_4, '2026-04-12T13:20:00.000001+00:00'),
        (1_776_086_400.000_002_6, '2026-04-12T13:20:00.000003+00:00'),
    ):
        cutoff_val = app._parse_iso_ts(exact_cutoff)
        add_with_summary(
            modern_now,
            5,
            [
                {'id': 1, 'started_at': _iso_utc(cutoff_val - 1e-6), 'finished_at': _iso_utc(cutoff_val - 1e-6), 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 2, 'wake_disabled': 0},
                {'id': 2, 'started_at': exact_cutoff, 'finished_at': exact_cutoff, 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 3, 'wake_disabled': 0},
            ],
            0,
            [
                {'started_at': _iso_utc(cutoff_val - 1e-6), 'events_deferred': 4},
                {'started_at': exact_cutoff, 'events_deferred': 5},
            ],
            [],
        )
    add_with_summary(
        253_402_300_799.999_97,
        5,
        [
            {'id': 1, 'started_at': '9999-12-30T23:59:59.999984Z', 'finished_at': '9999-12-30T23:59:59.999984Z', 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 2, 'wake_disabled': 0},
        ],
        0,
        [{'started_at': '9999-12-30T23:59:59.999984Z', 'events_deferred': 4}],
        [],
    )

    statuses = ['running', 'skipped', 'ok', 'aborted', 'config_error', 'failed']
    outcomes = ['ok_silent', 'fired', 'suppressed', 'mixed', 'failed_exit', 'failed_timeout', 'failed_output']
    for _ in range(rand_count):
        limit = rng.choice([-1, 0, 1, 3, 20])
        if rng.random() < 0.1:
            ticks = None
        else:
            n_t = rng.randint(0, 12)
            ticks = []
            for tid in range(1, n_t + 1):
                st = rng.choice(statuses)
                st_ts = now - rng.choice([86401.0, 86400.0, 3600.0, 60.0, 10.0])
                fin = None if st == 'running' else _iso_utc(st_ts + 1.0)
                t_obj = {
                    'id': tid,
                    'started_at': _iso_utc(st_ts),
                    'finished_at': fin,
                    'status': st,
                    'wake_failed': rng.randint(0, 3),
                    'unnotified_tasks': rng.randint(0, 3),
                    'checks_deferred': rng.choice([None, 0, 1, 3]),
                }
                if rng.random() > 0.2:
                    t_obj['wake_disabled'] = rng.choice([0, 1])
                ticks.append(t_obj)
        unnotified = None if rng.random() < 0.1 else rng.randint(0, 10)
        if rng.random() < 0.1:
            runs = None
        else:
            runs = [
                {'started_at': _iso_utc(now - rng.choice([86401.0, 86400.0, 100.0])), 'events_deferred': rng.choice([None, 0, 2, 5])}
                for _ in range(rng.randint(0, 10))
            ]
        if rng.random() < 0.1:
            checks = None
        else:
            checks = [
                {
                    'name': f'chk_{k}',
                    'enabled': rng.choice([0, 1, True, False]),
                    'interval': rng.choice([10.0, 60.0, 300.0]),
                    'last_started': None if rng.random() < 0.2 else _iso_utc(now - rng.uniform(0.0, 400.0)),
                    'last_actual_started_at': None if rng.random() < 0.2 else _iso_utc(now - rng.uniform(0.0, 400.0)),
                    'last_outcome': rng.choice(outcomes),
                }
                for k in range(rng.randint(0, 6))
            ]
        add(now, limit, ticks, unnotified, runs, checks)
        if ticks is not None and rng.random() < 0.5:
            add_with_summary(now, limit, ticks, unnotified, runs, checks)

    return cases


GENERATORS = {
    'parse_events': _gen_parse_events,
    'due_info': _gen_due_info,
    'select_due': _gen_select_due,
    'validate_config': _gen_validate_config,
    'plan_mirror_sync': _gen_plan_mirror_sync,
    'detect_stagnation': _gen_detect_stagnation,
    'wake_prepare': _gen_wake_prepare,
    'wake_evaluate_pass': _gen_wake_evaluate_pass,
    'wake_plan_delivery': _gen_wake_plan_delivery,
    'wake_format_reasons': _gen_wake_format_reasons,
    'finalize_tick': _gen_finalize_tick,
    'select_prune_targets': _gen_select_prune_targets,
    'check_event_keys': _gen_check_event_keys,
    'check_list_data': _gen_check_list_data,
    'check_status_data': _gen_check_status_data,
}


def _normalize_ops(ops):
    if ops is None:
        return None
    normalized = []
    seen = set()
    for op in ops:
        if not isinstance(op, str) or op not in SUPPORTED_OPS:
            raise ValueError(f'未対応の op です: {op!r}')
        if op not in seen:
            seen.add(op)
            normalized.append(op)
    if not normalized:
        raise ValueError('--ops には 1 件以上の有効な op 名を指定してください')
    return tuple(normalized)


def generate_cases(*, seed=DEFAULT_SEED, ops=None, random_per_op=None):
    """op ごとに決定的ケースを生成し、app.py の実関数で expected を付与して返す。"""
    selected_ops = _normalize_ops(ops) if ops is not None else SUPPORTED_OPS

    master_rng = random.Random(seed)
    env = _ScratchEnv()
    records = []
    try:
        for op in selected_ops:
            op_rng = random.Random(master_rng.randrange(1 << 63))
            rand_n = DEFAULT_RANDOM_COUNTS[op] if random_per_op is None else int(random_per_op)
            inputs = GENERATORS[op](op_rng, max(0, rand_n))
            evaluator = EVALUATORS[op]
            seen_inputs = set()
            for inp in inputs:
                dedup_key = json.dumps(
                    inp, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False,
                )
                if dedup_key in seen_inputs:
                    continue
                seen_inputs.add(dedup_key)
                expected = evaluator(inp, env)
                records.append({
                    'op': op,
                    'input': inp,
                    'expected': expected,
                })
    finally:
        env.close()
    return records


# ---------------------------------------------------------------------------
# 外部アダプタ実行と比較 (run)
# ---------------------------------------------------------------------------


def _kill_process_group(process):
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        process.wait(timeout=5.0)
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


def _invoke_adapter(adapter_cmd, payload, *, timeout, allow_nonzero=False):
    cmd = adapter_cmd if isinstance(adapter_cmd, list) else adapter_cmd
    process = subprocess.Popen(
        cmd,
        shell=isinstance(cmd, str),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(
            input=json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        _kill_process_group(process)
        raise TimeoutError(f'adapter timed out after {timeout}s') from error
    except BaseException:
        _kill_process_group(process)
        raise

    if process.returncode != 0 and not (allow_nonzero and process.returncode == 1):
        raise RuntimeError(
            f'adapter exited with code {process.returncode}: {stderr.strip()}'
        )
    try:
        parsed = json.loads(
            stdout,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except (json.JSONDecodeError, ValueError) as error:
        raise RuntimeError(f'adapter returned invalid JSON: {error}') from error
    if not isinstance(parsed, dict):
        raise RuntimeError('adapter response must be a JSON object')
    return parsed


def _compare_json_strict(expected, actual, path='$'):
    """bool と int/float を厳密に区別しつつ、パース済み JSON 値を再帰比較する。"""
    if type(expected) is bool or type(actual) is bool:
        if type(expected) is not type(actual) or expected is not actual:
            return (path, expected, actual)
        return None
    if expected is None or actual is None:
        if expected is not actual:
            return (path, expected, actual)
        return None
    if isinstance(expected, int) and isinstance(actual, int):
        if expected != actual:
            return (path, expected, actual)
        return None
    if isinstance(expected, float) and isinstance(actual, float):
        if (
            not (math.isfinite(expected) and math.isfinite(actual))
            or expected != actual
            or math.copysign(1.0, expected) != math.copysign(1.0, actual)
        ):
            return (path, expected, actual)
        return None
    if type(expected) is not type(actual):
        return (path, expected, actual)
    if isinstance(expected, str):
        return None if expected == actual else (path, expected, actual)
    if isinstance(expected, list):
        if len(expected) != len(actual):
            return (f'{path}.length', len(expected), len(actual))
        for idx, (e_item, a_item) in enumerate(zip(expected, actual)):
            diff = _compare_json_strict(e_item, a_item, f'{path}[{idx}]')
            if diff is not None:
                return diff
        return None
    if isinstance(expected, dict):
        e_keys = set(expected.keys())
        a_keys = set(actual.keys())
        if e_keys != a_keys:
            missing = sorted(e_keys - a_keys)
            extra = sorted(a_keys - e_keys)
            return (f'{path}.keys', {'missing': missing, 'extra': extra}, sorted(a_keys))
        for k in sorted(e_keys):
            diff = _compare_json_strict(expected[k], actual[k], f'{path}.{k}')
            if diff is not None:
                return diff
        return None
    return None if expected == actual else (path, expected, actual)


def _compare_case_response(op, expected, actual):
    """op 単位の応答比較。不一致時は (field_path, expected_val, actual_val) を返す。"""
    if not isinstance(expected, dict):
        return ('expected', expected, actual)

    # parse_events / validate_config の valid=False は Python が機械エラーコードを持たないため
    # valid=False かつ有効なエラー構造であることを検査する。
    if op in ('parse_events', 'validate_config') and expected.get('valid') is False:
        if not isinstance(actual, dict):
            return ('$', expected, actual)
        for key in ('ok', 'op', 'valid'):
            diff = _compare_json_strict(expected.get(key), actual.get(key), f'$.{key}')
            if diff is not None:
                return diff
        allowed_keys = {'ok', 'op', 'valid', 'error'}
        if set(actual.keys()) != allowed_keys:
            return ('$.keys', sorted(allowed_keys), sorted(actual.keys()))
        err = actual.get('error')
        valid_codes = PARSE_EVENTS_ERROR_CODES if op == 'parse_events' else VALIDATE_CONFIG_ERROR_CODES
        if not isinstance(err, dict):
            return ('$.error', {'code_in': sorted(valid_codes)}, err)
        if set(err.keys()) != {'code', 'message'}:
            return ('$.error.keys', ['code', 'message'], sorted(err.keys()))
        code = err.get('code')
        msg = err.get('message')
        if not isinstance(code, str) or code not in valid_codes or not isinstance(msg, str) or not msg:
            return ('$.error', {'code_in': sorted(valid_codes)}, err)
        return None

    if op == 'due_info' and expected.get('ok') is False:
        if not isinstance(actual, dict):
            return ('$', expected, actual)
        diff = _compare_json_strict(expected.get('ok'), actual.get('ok'), '$.ok')
        if diff is not None:
            return diff
        allowed_keys = {'ok', 'error'}
        if set(actual.keys()) != allowed_keys:
            return ('$.keys', sorted(allowed_keys), sorted(actual.keys()))
        err = actual.get('error')
        expected_code = (expected.get('error') or {}).get('code')
        if not isinstance(err, dict) or set(err.keys()) != {'code', 'message'}:
            return ('$.error', expected.get('error'), err)
        if err.get('code') != expected_code or not isinstance(err.get('message'), str) or not err.get('message'):
            return ('$.error', expected.get('error'), err)
        return None

    return _compare_json_strict(expected, actual)


def _validate_timeout(timeout):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError(
            f'--timeout は 0 より大きく {MAX_ADAPTER_TIMEOUT:g} 以下の有限数である必要があります: {timeout!r}'
        )
    try:
        value = float(timeout)
    except OverflowError as error:
        raise ValueError(
            f'--timeout は 0 より大きく {MAX_ADAPTER_TIMEOUT:g} 以下の有限数である必要があります: {timeout!r}'
        ) from error
    if not math.isfinite(value) or value <= 0 or value > MAX_ADAPTER_TIMEOUT:
        raise ValueError(
            f'--timeout は 0 より大きく {MAX_ADAPTER_TIMEOUT:g} 以下の有限数である必要があります: {timeout!r}'
        )
    return value


def run_cases(cases, *, adapter_cmd, timeout=DEFAULT_ADAPTER_TIMEOUT, ops=None):
    timeout_val = _validate_timeout(timeout)
    normalized_ops = _normalize_ops(ops)
    selected_ops = frozenset(normalized_ops) if normalized_ops is not None else None

    by_op = {}
    mismatches = []
    warnings = []

    def _op_bucket(op_name):
        if op_name not in by_op:
            by_op[op_name] = {
                'total': 0,
                'compared': 0,
                'matched': 0,
                'mismatched': 0,
                'errors': 0,
            }
        return by_op[op_name]

    total_cases = 0
    compared_cases = 0
    matched_cases = 0
    mismatched_cases = 0
    error_cases = 0

    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            total_cases += 1
            error_cases += 1
            _op_bucket('<invalid>')['total'] += 1
            _op_bucket('<invalid>')['errors'] += 1
            mismatches.append({
                'case_index': idx,
                'op': '<invalid>',
                'kind': 'invalid_case',
                'field': '$',
                'expected': 'dict',
                'actual': type(case).__name__,
                'error': 'case record must be a JSON object',
            })
            continue

        op = case.get('op')
        if not isinstance(op, str) or op not in SUPPORTED_OPS:
            op_label = op if isinstance(op, str) and op else '<missing>'
            bucket = _op_bucket(op_label)
            total_cases += 1
            bucket['total'] += 1
            error_cases += 1
            bucket['errors'] += 1
            mismatches.append({
                'case_index': idx,
                'op': op_label,
                'kind': 'invalid_case',
                'field': '$.op',
                'expected': list(SUPPORTED_OPS),
                'actual': op,
                'error': f'unsupported or missing op: {op!r}',
            })
            continue

        if selected_ops is not None and op not in selected_ops:
            continue

        bucket = _op_bucket(op)
        total_cases += 1
        bucket['total'] += 1

        inp = case.get('input')
        if not isinstance(inp, dict) or inp.get('op') != op:
            error_cases += 1
            bucket['errors'] += 1
            mismatches.append({
                'case_index': idx,
                'op': op,
                'kind': 'invalid_case',
                'field': '$.input.op',
                'expected': op,
                'actual': inp.get('op') if isinstance(inp, dict) else type(inp).__name__,
                'error': 'case input must be an object with matching op',
            })
            continue

        if 'expected' not in case or not isinstance(case.get('expected'), dict):
            error_cases += 1
            bucket['errors'] += 1
            mismatches.append({
                'case_index': idx,
                'op': op,
                'kind': 'missing_expected',
                'field': '$.expected',
                'expected': 'dict',
                'actual': case.get('expected'),
                'error': 'missing or non-object expected field',
            })
            continue

        expected = case['expected']
        try:
            actual = _invoke_adapter(
                adapter_cmd,
                inp,
                timeout=timeout_val,
                allow_nonzero=(expected.get('ok') is False),
            )
        except (TimeoutError, RuntimeError, OSError, ValueError) as error:
            error_cases += 1
            bucket['errors'] += 1
            mismatches.append({
                'case_index': idx,
                'op': op,
                'kind': 'adapter_error',
                'field': '$',
                'expected': expected,
                'actual': None,
                'error': str(error),
            })
            continue

        compared_cases += 1
        bucket['compared'] += 1
        diff = _compare_case_response(op, expected, actual)
        if diff is None:
            matched_cases += 1
            bucket['matched'] += 1
        else:
            mismatched_cases += 1
            bucket['mismatched'] += 1
            field_path, exp_val, act_val = diff
            mismatches.append({
                'case_index': idx,
                'op': op,
                'kind': 'mismatch',
                'field': field_path,
                'expected': exp_val,
                'actual': act_val,
            })

    if compared_cases == 0:
        warnings.append(
            'no_compared_cases: 比較されたケースが 0 件のため、成功扱いにせず入力とフィルタを確認してください'
        )

    return {
        'summary': {
            'total_cases': total_cases,
            'compared_cases': compared_cases,
            'matched_cases': matched_cases,
            'mismatched_cases': mismatched_cases,
            'error_cases': error_cases,
            'by_op': {k: by_op[k] for k in sorted(by_op)},
        },
        'mismatches': mismatches,
        'warnings': warnings,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _default_adapter_cmd():
    """既定の外部アダプタコマンドを返す。

    `CARGO_TARGET_DIR` が設定されていればその配下のみ、未設定時は `core-rs/target` を探索対象とし、
    探索順は (1) ビルド済み release バイナリ → (2) ビルド済み debug バイナリ →
    (3) `cargo run --locked --offline` フォールバック。
    `cargo run` フォールバックはケースごとに `cargo run` プロセスを起動するため低速であり、
    通常は事前に `cargo build --release --manifest-path core-rs/Cargo.toml -p cue-core-adapter --locked`
    しておくことを推奨する。
    """
    env_target = os.environ.get('CARGO_TARGET_DIR', '').strip()
    if env_target:
        target_dirs = [Path(env_target).expanduser()]
    else:
        target_dirs = [ROOT / 'core-rs' / 'target']

    for tdir in target_dirs:
        for profile in ('release', 'debug'):
            candidate = tdir / profile / 'cue-core-adapter'
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return [os.fspath(candidate)]

    cargo = shutil.which('cargo')
    if cargo:
        return [
            cargo, 'run', '-q', '--manifest-path',
            os.fspath(ROOT / 'core-rs' / 'Cargo.toml'),
            '-p', 'cue-core-adapter', '--locked', '--offline',
        ]
    raise RuntimeError('cue-core-adapter バイナリおよび cargo が見つかりません')


def _parse_ops_arg(raw_ops):
    if raw_ops is None:
        return None
    ops = [item.strip() for item in raw_ops.split(',') if item.strip()]
    return list(_normalize_ops(ops))


def _cmd_generate(args):
    ops = _parse_ops_arg(args.ops)
    out_path = Path(args.out).expanduser()
    if not args.overwrite and os.path.lexists(out_path):
        raise FileExistsError(f'出力先が既に存在します: {args.out}')
    records = generate_cases(seed=args.seed, ops=ops, random_per_op=args.random_per_op)
    _write_jsonl(out_path, records, overwrite=args.overwrite)
    return 0


def _cmd_run(args):
    timeout_val = _validate_timeout(args.timeout)
    ops = _parse_ops_arg(args.ops)
    cases_path = Path(args.cases).expanduser()
    out_path = Path(args.out).expanduser() if args.out is not None else None
    if out_path is not None and _same_file(cases_path, out_path):
        raise ValueError(f'出力先が入力ケースと同じファイルを指しています: {args.out}')
    if out_path is not None and not args.overwrite and os.path.lexists(out_path):
        raise FileExistsError(f'出力先が既に存在します: {args.out}')

    cases = _read_jsonl(cases_path)
    adapter_cmd = args.adapter_cmd if args.adapter_cmd is not None else _default_adapter_cmd()
    report = run_cases(cases, adapter_cmd=adapter_cmd, timeout=timeout_val, ops=ops)
    for warning in report.get('warnings', []):
        print(f'core_difftest: warning: {warning}', file=sys.stderr)
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    if out_path is not None:
        _write_atomic(out_path, lambda handle: handle.write(text + '\n'), overwrite=args.overwrite)
    else:
        print(text)
    summary = report['summary']
    return 1 if (summary['mismatched_cases'] or summary['error_cases'] or summary['compared_cases'] == 0) else 0


def build_parser():
    parser = argparse.ArgumentParser(
        description='cue-core-adapter 15 op に対する凍結ゴールデン offline difftest ハーネス',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    gen = sub.add_parser('generate', help='op ごとのケースと Python 期待出力を生成する')
    gen.add_argument('--out', type=Path, required=True, help='出力するケース JSONL')
    gen.add_argument('--seed', type=int, default=DEFAULT_SEED, help=f'乱数シード (既定 {DEFAULT_SEED})')
    gen.add_argument('--ops', default=None, help='生成する op のカンマ区切りフィルタ')
    gen.add_argument('--random-per-op', type=int, default=None,
                     help='op あたりのランダムケース数上書き (省略時は op 別既定値)')
    gen.add_argument('--overwrite', action='store_true', help='既存の出力先ファイルを上書きする')
    gen.set_defaults(func=_cmd_generate)

    run = sub.add_parser('run', help='ケース JSONL を外部アダプタに通して期待出力と比較する')
    run.add_argument('--cases', type=Path, required=True, help='入力ケース JSONL')
    run.add_argument('--adapter-cmd', default=None,
                     help='外部アダプタコマンド (省略時はビルド済み cue-core-adapter 等)')
    run.add_argument('--out', type=Path, default=None, help='レポート JSON 出力先 (既定は標準出力)')
    run.add_argument('--timeout', type=float, default=DEFAULT_ADAPTER_TIMEOUT,
                     help=f'1 ケースあたりのタイムアウト秒 (既定 {DEFAULT_ADAPTER_TIMEOUT})')
    run.add_argument('--ops', default=None, help='実行する op のカンマ区切りフィルタ')
    run.add_argument('--overwrite', action='store_true', help='既存の出力先ファイルを上書きする')
    run.set_defaults(func=_cmd_run)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as error:
        print(f'core_difftest: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
