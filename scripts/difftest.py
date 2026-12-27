#!/usr/bin/env python3
"""差分テスト基盤 (ゴールデン再生)。

docs/difftest.md の仕様に従い、台帳 DB から判断のゴールデンを抽出し (extract)、
スクラッチ DB 上で tick / run を再生して現行実装の判断と比較する (replay)。

extract は台帳 DB を SQLite の mode=ro で開くだけで、DDL・移行・書き込みを一切行わない。
replay は一時ファイルのスクラッチ DB だけを書き換える。
"""

from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import OrderedDict
import contextlib
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app  # noqa: E402

GOLDEN_SCHEMA = 1
TRUNCATED_THRESHOLD = 4000
SUCCESS_OUTCOMES = frozenset(app.CHECK_SUCCESS_OUTCOMES)
CONTENT_UPDATE_FIELDS = frozenset(('title', 'request', 'task_kind', 'done_when'))


# ---------------------------------------------------------------------------
# 共通ヘルパ
# ---------------------------------------------------------------------------


def _utc_iso(timestamp=None):
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).timestamp()
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='microseconds')


def _parse_ts(value):
    if value is None:
        return None
    try:
        return app._parse_iso_ts(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _table_exists(connection, name):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _sqlite_ro(db_path):
    """台帳 DB を読み取り専用で開く。存在しない場合はそのまま sqlite3 のエラーにする。"""
    resolved = Path(db_path).expanduser().resolve()
    connection = sqlite3.connect(resolved.as_uri() + '?mode=ro', uri=True, timeout=5.0)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA query_only=ON')
        connection.execute('PRAGMA busy_timeout=5000')
        # extract の全 SELECT を同一の read transaction で読む。並行する tick / prune が
        # 途中でコミットしても、ゴールデン内で tick / run / tasks の見える時点がずれない。
        connection.execute('BEGIN')
    except BaseException:
        with contextlib.suppress(Exception):
            connection.close()
        raise
    return connection


def _same_file(path_a, path_b):
    """2 つのパスが同じファイルを指すか (ハードリンク・シンボリックリンク・~ 展開の alias を含む)。"""
    exp_a = os.path.expanduser(os.fspath(path_a))
    exp_b = os.path.expanduser(os.fspath(path_b))
    try:
        if os.path.exists(exp_a) and os.path.exists(exp_b):
            if os.path.samefile(exp_a, exp_b):
                return True
    except OSError:
        pass
    return os.path.realpath(exp_a) == os.path.realpath(exp_b)


def _write_exclusive_atomic(path, write_fn):
    """mode 0600 の一時ファイルへ書き込み、close 後に既存を上書きせず公開する。"""
    target = Path(path).expanduser()
    if os.path.lexists(target):
        raise FileExistsError(f'出力先が既に存在します: {path}')
    fd, tmp_path = tempfile.mkstemp(prefix='.difftest-', dir=os.fspath(target.parent))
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
        os.link(tmp_path, target)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def _write_jsonl(path, records):
    def _write(handle):
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(',', ':')))
            handle.write('\n')

    _write_exclusive_atomic(path, _write)


def _read_jsonl(path):
    records = []
    with open(Path(path).expanduser(), 'r', encoding='utf-8') as handle:
        for line in handle:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _normalize_task(task_row, check_task_row, *, kind, lane='todo'):
    """tasks / check_tasks の行から比較用の正規化タスクを作る。"""
    task_row = task_row or {}
    check_task_row = check_task_row or {}
    return {
        'task_id': task_row.get('id'),
        'kind': kind,
        'dedup_key': check_task_row.get('dedup_key', ''),
        'title': task_row.get('title'),
        'request': task_row.get('request'),
        'lane': lane,
        'task_kind': task_row.get('kind'),
        'done_when': task_row.get('done_when'),
        'skill': check_task_row.get('skill', ''),
        'needs_wake': int(check_task_row.get('needs_wake', 0) or 0),
    }


def _task_key(record):
    return (record.get('kind'), record.get('dedup_key') or '')


def _remap_text(text, mapping):
    """ゴールデン側タスク ID を再生側タスク ID に読み替える。"""
    if not isinstance(text, str) or not text:
        return text
    # 32 桁 hex の ID だけを対象にし、長いものから置換する (部分一致事故を避ける)。
    for old in sorted(mapping, key=len, reverse=True):
        new = mapping[old]
        if not new or old == new:
            continue
        text = text.replace(old, new)
    return text


def _extract_stagnation_field(text, key):
    if not isinstance(text, str):
        return None
    prefix = f'{key}='
    for line in text.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):]
    return None


def _normalize_stagnation_request(text, *, keep_age=False, tie_id=None, tie_pair=None):
    """滞留通知 request から検出時刻に依存する値や、同着時に候補依存になる値を正規化する。

    再生も detector と同じく tick 開始時刻を now として呼ぶ (仕様 §2.2) が、run 経由の
    タスクは再構成時の created_at が近似になり得るため、initial_tasks 由来の exact な場合だけ
    age_seconds をそのまま比較し、それ以外は <volatile> に潰す。
    """
    if not isinstance(text, str):
        return text
    tied_ids = {t for t in (tie_pair or ()) if t}
    lines = []
    stagnated_lines = []
    stagnated_insert_idx = None
    for line in text.splitlines():
        if not keep_age and line.startswith('age_seconds='):
            lines.append('age_seconds=<volatile>')
        elif tie_id and line == f'oldest_task_id={tie_id}':
            lines.append('oldest_task_id=<oldest_task_id>')
        elif tie_id and line.startswith('oldest_created_at='):
            # baseline 同着で別候補が選ばれた場合、その created_at も候補依存になる。
            lines.append('oldest_created_at=<oldest_created_at>')
        elif tied_ids and line.startswith('stagnated_task_id='):
            if stagnated_insert_idx is None:
                stagnated_insert_idx = len(lines)
            val = line[len('stagnated_task_id='):]
            if val in tied_ids:
                line = 'stagnated_task_id=<tied_task_id>'
            stagnated_lines.append(line)
        else:
            if tie_id and len(tie_id) >= 16:
                line = line.replace(tie_id, '<oldest_task_id>')
            lines.append(line)
    if stagnated_insert_idx is not None:
        lines[stagnated_insert_idx:stagnated_insert_idx] = sorted(stagnated_lines)
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# extract
# ---------------------------------------------------------------------------


def _load_stagnation_config(config_path):
    import tomllib

    with open(Path(config_path).expanduser(), 'rb') as handle:
        raw = tomllib.load(handle)
    try:
        parsed = app.parse_task_stagnation_config(raw.get('task_stagnation'))
    except app.CheckConfigError as error:
        # CLI のエラーハンドラ (difftest: ... / 終了コード 2) に乗せる。
        raise ValueError(str(error)) from error
    return {
        'enabled': bool(parsed['enabled']),
        'threshold_seconds': int(parsed['threshold_seconds']),
        'active_threshold_seconds': int(parsed['active_threshold_seconds']),
        'renotify_seconds': int(parsed['renotify_seconds']),
        'assumed': True,
    }


def _fidelity_for_run(run, events, tasks_created, tasks_final, tick, fault_link):
    stdout_excerpt = run.get('stdout_excerpt') or ''
    stdout_bytes = stdout_excerpt.encode('utf-8', errors='replace')
    content_updated_ids = [
        item['task_id']
        for item in tasks_created
        if item.get('content_maybe_updated')
    ]
    timed_out = 'inferred' if run.get('outcome') == 'failed_timeout' else False
    fidelity = {
        'stdout_maybe_truncated': len(stdout_bytes) >= TRUNCATED_THRESHOLD,
        'stdout_maybe_lossy': '\ufffd' in stdout_excerpt,
        'timed_out': timed_out,
        'content_maybe_updated': bool(content_updated_ids),
    }
    if content_updated_ids:
        fidelity['content_maybe_updated_task_ids'] = content_updated_ids
    if fault_link == 'approx':
        fidelity['fault_link'] = 'approx'

    # 抑止の判断が完了近似 (同一 tick 区間内の done) に依存するかを見る。
    state_approx = bool(fault_link == 'approx')
    tick_start = _parse_ts(tick.get('started_at'))
    tick_finish = _parse_ts(tick.get('finished_at')) or tick_start
    for item in events:
        if item.get('outcome') != 'suppressed':
            continue
        suppressed_by = item.get('_suppressed_by_task_id')
        final = tasks_final.get(suppressed_by)
        if final is None:
            # 対応付けられないタスクによる抑止は近似でしか再現できない。
            state_approx = True
            continue
        if final.get('lane') == 'done':
            done_ts = _parse_ts(final.get('updated_at'))
            if done_ts is not None and tick_start is not None and tick_finish is not None:
                if tick_start <= done_ts <= tick_finish:
                    state_approx = True
    if state_approx:
        fidelity['state_approx'] = True
    return fidelity


def _map_fault_tasks(connection, ticks, runs):
    """check_tasks.kind='fault' の各タスクを run に対応付ける。

    戻り値: (fault_by_run: dict[run_id] -> list[task_id], approx_run_ids: set[run_id])
    """
    fault_rows = [
        dict(row) for row in connection.execute(
            "SELECT task_id, check_name, created_at FROM check_tasks WHERE kind='fault'"
        )
    ] if _table_exists(connection, 'check_tasks') else []
    fault_by_run = {}
    approx_run_ids = set()

    runs_by_check = {}
    for run in runs:
        runs_by_check.setdefault(run['check_name'], []).append(run)

    for fault in fault_rows:
        created_at = fault.get('created_at')
        check_name = fault.get('check_name')
        candidates = runs_by_check.get(check_name, [])
        exact = [run for run in candidates if run.get('finished_at') == created_at]
        chosen = exact[0] if exact else None
        if chosen is None:
            created_ts = _parse_ts(created_at)
            if created_ts is not None:
                containing = None
                for tick in ticks:
                    start = _parse_ts(tick.get('started_at'))
                    finish = _parse_ts(tick.get('finished_at')) or start
                    if start is not None and finish is not None and start <= created_ts <= finish:
                        containing = tick
                        break
                if containing is not None:
                    in_tick = [r for r in candidates if r.get('tick_id') == containing['id']]
                    if in_tick:
                        chosen = min(
                            in_tick,
                            key=lambda r: abs((_parse_ts(r.get('finished_at')) or created_ts) - created_ts),
                        )
                        approx_run_ids.add(chosen['id'])
        if chosen is not None:
            fault_by_run.setdefault(chosen['id'], []).append(fault['task_id'])
    return fault_by_run, approx_run_ids


class _GoldenFaultTracker:
    """ゴールデン記録上の fault タスク作成と完了遷移から、check ごとの open 状態を追う。"""

    def __init__(self, initial_tasks):
        self._faults = {}
        self._deferred = []
        for item in initial_tasks:
            if item.get('kind') != 'fault' or (item.get('dedup_key') or '') != '':
                continue
            if item.get('after_run_id') is None:
                self._add_fault(item.get('check_name'), item.get('lane'), item.get('updated_at'))
            else:
                self._deferred.append(item)

    def _add_fault(self, check_name, final_lane, updated_at):
        if not check_name:
            return
        # 完了時刻が不明・不正なものは open のまま残す (done_at_ts is None)。
        done_at_ts = _parse_ts(updated_at) if final_lane == 'done' else None
        self._faults.setdefault(check_name, []).append({
            'done_at_ts': done_at_ts,
        })

    def promote(self, run_id):
        if run_id is None or not self._deferred:
            return
        remaining = []
        for item in self._deferred:
            if item['after_run_id'] < run_id:
                self._add_fault(item.get('check_name'), item.get('lane'), item.get('updated_at'))
            else:
                remaining.append(item)
        self._deferred = remaining

    def apply_targets(self, tick_started_at):
        tick_ts = _parse_ts(tick_started_at)
        if tick_ts is None:
            return
        remaining_by_check = {}
        for check_name, faults in self._faults.items():
            still_open = [
                ft for ft in faults
                if ft['done_at_ts'] is None or ft['done_at_ts'] > tick_ts
            ]
            if still_open:
                remaining_by_check[check_name] = still_open
        self._faults = remaining_by_check

    def record_run(self, run):
        check_name = run.get('check_name')
        finals = {
            final.get('task_id'): final
            for final in (run.get('tasks_final') or [])
            if final.get('task_id')
        }
        fault_tasks = [
            item for item in (run.get('tasks_created') or [])
            if item.get('kind') == 'fault'
        ]
        if fault_tasks:
            for item in fault_tasks:
                if (item.get('dedup_key') or '') != '':
                    continue
                final = finals.get(item.get('task_id')) or {}
                self._add_fault(check_name, final.get('lane'), final.get('updated_at'))
        elif run.get('fault_task_created'):
            self._add_fault(check_name, None, None)

    def has_open_fault(self, check_name):
        return bool(self._faults.get(check_name))


def _has_fault_history_gap(check_name, threshold, actual_fault_count, check_runs,
                           initial_fault_tasks, fault_by_run, tasks, tick_by_id):
    """保持 run を fault_count=0 から畳み込んだ推移が実態と整合しない場合に True を返す。"""
    threshold = max(1, int(threshold or 1))
    actual_fault_count = int(actual_fault_count or 0)
    fc = 0
    tracker = _GoldenFaultTracker(initial_fault_tasks)

    for run in check_runs:
        tracker.promote(run['id'])
        tick = tick_by_id.get(run.get('tick_id'))
        tracker.apply_targets(tick.get('started_at') if tick else run.get('started_at'))

        outcome = run.get('outcome')
        created_fault_ids = fault_by_run.get(run['id'], [])
        actual_created = bool(created_fault_ids)
        if outcome == 'aborted':
            if actual_created:
                return True
            continue
        if outcome in SUCCESS_OUTCOMES:
            if actual_created:
                return True
            fc = 0
            continue

        if tracker.has_open_fault(check_name):
            if actual_created:
                return True
            fc = 0
            continue

        next_fc = fc + 1
        expected_created = next_fc >= threshold
        if actual_created != expected_created:
            return True
        if expected_created:
            fc = 0
            for tid in created_fault_ids:
                task = tasks.get(tid) or {}
                tracker._add_fault(check_name, task.get('lane'), task.get('updated_at'))
        else:
            fc = next_fc

    return fc != actual_fault_count


def extract_golden(db_path, config_path=None):
    connection = _sqlite_ro(db_path)
    try:
        checks = []
        actual_fault_counts = {}
        if _table_exists(connection, 'checks'):
            for row in connection.execute(
                'SELECT name, skill, fault_threshold, interval, enabled, fault_count FROM checks '
                'ORDER BY toml_order, name'
            ):
                actual_fault_counts[row['name']] = row['fault_count']
                checks.append({
                    'name': row['name'],
                    'skill': row['skill'],
                    'fault_threshold': row['fault_threshold'],
                    'interval': row['interval'],
                    'enabled': row['enabled'],
                })

        ticks = []
        if _table_exists(connection, 'check_ticks'):
            ticks = [dict(row) for row in connection.execute(
                'SELECT * FROM check_ticks ORDER BY id'
            )]

        runs = []
        if _table_exists(connection, 'check_runs'):
            runs = [dict(row) for row in connection.execute(
                'SELECT * FROM check_runs ORDER BY id'
            )]

        tasks = {}
        if _table_exists(connection, 'tasks'):
            tasks = {row['id']: dict(row) for row in connection.execute('SELECT * FROM tasks')}

        check_tasks_by_task = {}
        if _table_exists(connection, 'check_tasks'):
            for row in connection.execute('SELECT rowid AS _rowid, * FROM check_tasks ORDER BY created_at, task_id'):
                check_tasks_by_task.setdefault(row['task_id'], dict(row))

        events_by_run = {}
        if _table_exists(connection, 'check_run_events'):
            for row in connection.execute('SELECT * FROM check_run_events ORDER BY id'):
                events_by_run.setdefault(row['run_id'], []).append(dict(row))

        fault_by_run, approx_run_ids = _map_fault_tasks(connection, ticks, runs)

        all_tasks_final = {
            task_id: {'lane': task.get('lane'), 'updated_at': task.get('updated_at')}
            for task_id, task in tasks.items()
        }

        tick_by_id = {tick['id']: tick for tick in ticks}

        # 滞留通知を tick へ対応付ける (保持される滞留通知は initial_tasks から除く)。
        stagnation_notices = []
        stagnation_by_tick = {}
        if _table_exists(connection, 'check_tasks'):
            for check_task in check_tasks_by_task.values():
                if check_task.get('kind') != app.CHECK_STAGNATION_KIND:
                    continue
                task = tasks.get(check_task['task_id'])
                if task is None:
                    continue
                stagnation_notices.append((check_task, task))
        stagnation_notices.sort(key=lambda pair: (
            pair[0].get('created_at') or '', pair[0].get('task_id') or ''
        ))

        def _notice_tick(notice_task):
            created_ts = _parse_ts(notice_task.get('created_at'))
            if created_ts is None:
                return None
            exact = [t for t in ticks if t.get('started_at') == notice_task.get('created_at')]
            if exact:
                return exact[0]
            for tick in ticks:
                start = _parse_ts(tick.get('started_at'))
                finish = _parse_ts(tick.get('finished_at')) or start
                if start is not None and finish is not None and start <= created_ts <= finish:
                    return tick
            return None

        for check_task, task in stagnation_notices:
            tick = _notice_tick(check_task)
            if tick is not None:
                stagnation_by_tick.setdefault(tick['id'], []).append((check_task, task))

        # 保持された run または保持 tick の滞留通知が作成したタスクを収集する。
        retained_created_ids = set()
        retained_run_ids = {run['id'] for run in runs}
        min_retained_run_id = min(retained_run_ids) if retained_run_ids else None
        first_suppressed_run = {}
        runs_by_tick_raw = {}
        for run in runs:
            runs_by_tick_raw.setdefault(run.get('tick_id'), []).append(run)
            for row in events_by_run.get(run['id'], []):
                if row.get('outcome') == 'fired' and row.get('task_id'):
                    retained_created_ids.add(row['task_id'])
                elif row.get('outcome') == 'suppressed' and row.get('suppressed_by_task_id'):
                    sup_id = row['suppressed_by_task_id']
                    if sup_id not in first_suppressed_run or run['id'] < first_suppressed_run[sup_id]:
                        first_suppressed_run[sup_id] = run['id']
            for task_id in fault_by_run.get(run['id'], []):
                retained_created_ids.add(task_id)
        for notices in stagnation_by_tick.values():
            if notices:
                retained_created_ids.add(notices[0][1]['id'])

        # check_runs は prune 済みでも check_run_events や check_tasks.rowid から
        # 保持 run より後ろで作られた初期タスクの先行基準位置 (after_run_id) を引ける場合がある。
        orphan_event_run_id = {}
        for run_id, ev_rows in events_by_run.items():
            if run_id in retained_run_ids:
                continue
            for row in ev_rows:
                if row.get('outcome') == 'fired' and row.get('task_id'):
                    orphan_event_run_id[row['task_id']] = run_id

        task_rowid_to_run_id = []
        max_seen_run_id = None
        for tick in ticks:
            for run in runs_by_tick_raw.get(tick.get('id'), []):
                run_id = run['id']
                if max_seen_run_id is None or run_id > max_seen_run_id:
                    max_seen_run_id = run_id
                created_tids = [
                    row['task_id'] for row in events_by_run.get(run_id, [])
                    if row.get('outcome') == 'fired' and row.get('task_id')
                ] + list(fault_by_run.get(run_id, []))
                for tid in created_tids:
                    ct = check_tasks_by_task.get(tid)
                    if ct is not None and ct.get('_rowid') is not None:
                        task_rowid_to_run_id.append((ct['_rowid'], run_id))
            for check_task, _task in stagnation_by_tick.get(tick.get('id'), []):
                if max_seen_run_id is not None and check_task.get('_rowid') is not None:
                    task_rowid_to_run_id.append((check_task['_rowid'], max_seen_run_id))
        for run in runs:
            if run.get('tick_id') in tick_by_id:
                continue
            run_id = run['id']
            created_tids = [
                row['task_id'] for row in events_by_run.get(run_id, [])
                if row.get('outcome') == 'fired' and row.get('task_id')
            ] + list(fault_by_run.get(run_id, []))
            for tid in created_tids:
                ct = check_tasks_by_task.get(tid)
                if ct is not None and ct.get('_rowid') is not None:
                    task_rowid_to_run_id.append((ct['_rowid'], run_id))
        task_rowid_to_run_id.sort()
        anchor_rowids = [pair[0] for pair in task_rowid_to_run_id]

        first_tick_start = ticks[0]['started_at'] if ticks else None
        initial_tasks = []
        for task_id, task in sorted(tasks.items(), key=lambda pair: (pair[1].get('created_at') or '', pair[0])):
            if task_id in retained_created_ids:
                continue
            check_task = check_tasks_by_task.get(task_id)
            if check_task is not None:
                kind = check_task.get('kind')
                dedup_key = check_task.get('dedup_key', '')
                check_name = check_task.get('check_name')
            else:
                kind = 'manual'
                dedup_key = None
                check_name = None

            after_run_id = None
            if task_id in orphan_event_run_id and min_retained_run_id is not None:
                ev_run_id = orphan_event_run_id[task_id]
                if ev_run_id > min_retained_run_id:
                    after_run_id = ev_run_id - 1
            elif check_task is not None and check_task.get('_rowid') is not None and anchor_rowids:
                idx = bisect_left(anchor_rowids, check_task['_rowid'])
                if idx > 0:
                    candidate = task_rowid_to_run_id[idx - 1][1]
                    limit_id = first_suppressed_run.get(task_id)
                    if limit_id is not None and candidate >= limit_id:
                        earlier = [rid for _rw, rid in task_rowid_to_run_id[:idx] if rid < limit_id]
                        candidate = max(earlier) if earlier else None
                    after_run_id = candidate

            entry = {
                'task_id': task_id,
                'kind': kind,
                'dedup_key': dedup_key,
                'lane': task.get('lane'),
                'created_at': task.get('created_at'),
                'updated_at': task.get('updated_at'),
                # spec の必須項目ではないが、再生で抑制の照合に check_name が要る。
                'check_name': check_name,
                'task_kind': task.get('kind'),
                'skill': (check_task or {}).get('skill', ''),
                'needs_wake': int((check_task or {}).get('needs_wake', 0) or 0),
            }
            if after_run_id is not None:
                entry['after_run_id'] = after_run_id
            initial_tasks.append(entry)

        runs_by_check = {}
        for run in runs:
            runs_by_check.setdefault(run.get('check_name'), []).append(run)
        initial_faults_by_check = {}
        for item in initial_tasks:
            if item.get('kind') == 'fault' and (item.get('dedup_key') or '') == '':
                initial_faults_by_check.setdefault(item.get('check_name'), []).append(item)
        for check in checks:
            name = check['name']
            if _has_fault_history_gap(
                name,
                check.get('fault_threshold'),
                actual_fault_counts.get(name, 0),
                runs_by_check.get(name, []),
                initial_faults_by_check.get(name, []),
                fault_by_run,
                tasks,
                tick_by_id,
            ):
                check['fault_history_maybe_truncated'] = True

        # 各 run の tasks_created / tasks_final / events / fidelity を組み立てる。
        run_records = []
        for run in runs:
            event_rows = events_by_run.get(run['id'], [])
            fired_task_ids = [
                row['task_id'] for row in event_rows
                if row.get('outcome') == 'fired' and row.get('task_id')
            ]
            created_ids = list(fired_task_ids)
            for task_id in fault_by_run.get(run['id'], []):
                if task_id not in created_ids:
                    created_ids.append(task_id)

            tasks_created = []
            tasks_final = {}
            for task_id in created_ids:
                task = tasks.get(task_id)
                check_task = check_tasks_by_task.get(task_id)
                kind = (check_task or {}).get('kind') or ('fault' if task_id in fault_by_run.get(run['id'], []) else 'event')
                normalized = _normalize_task(task, check_task, kind=kind, lane='todo')
                normalized['created_at'] = (task or {}).get('created_at')
                normalized['content_maybe_updated'] = bool(
                    task is not None and task.get('updated_at') != task.get('created_at')
                )
                tasks_created.append(normalized)
                final = task or {}
                tasks_final[task_id] = {
                    'task_id': task_id,
                    'lane': final.get('lane'),
                    'updated_at': final.get('updated_at'),
                }

            events = [
                {
                    'dedup_key': row.get('dedup_key', ''),
                    'outcome': row.get('outcome'),
                    'task_id': row.get('task_id'),
                    'suppressed_by_task_id': row.get('suppressed_by_task_id'),
                }
                for row in event_rows
            ]

            tick = tick_by_id.get(run.get('tick_id')) or {
                'id': run.get('tick_id'),
                'started_at': run.get('started_at'),
                'finished_at': run.get('finished_at'),
            }

            # 抑止の判断が近似に依存するかを見るため、正規化イベントに内部用の対応を足す。
            for event in events:
                if event.get('outcome') == 'suppressed':
                    event['_suppressed_by_task_id'] = event.get('suppressed_by_task_id')
            fidelity = _fidelity_for_run(
                run, events, tasks_created, all_tasks_final, tick,
                'approx' if run['id'] in approx_run_ids else None,
            )
            for event in events:
                event.pop('_suppressed_by_task_id', None)

            record = {
                'type': 'run',
                'tick_id': run.get('tick_id'),
                'run_id': run.get('id'),
                'check_name': run.get('check_name'),
                'started_at': run.get('started_at'),
                'finished_at': run.get('finished_at'),
                'exit_code': run.get('exit_code'),
                'outcome': run.get('outcome'),
                'events_deferred': run.get('events_deferred', 0),
                'clock_anomaly': run.get('clock_anomaly', 0),
                'stdout_excerpt': run.get('stdout_excerpt', ''),
                'stderr_excerpt': run.get('stderr_excerpt', ''),
                'events': events,
                'tasks_created': tasks_created,
                'tasks_final': list(tasks_final.values()),
                'fault_task_created': bool(fault_by_run.get(run['id'])),
                'fidelity': fidelity,
            }
            run_records.append(record)

        # 滞留通知のレコード化は tick 出力時に stagnation_by_tick を参照して行う。

        header_source = {
            'db': Path(db_path).name,
            'tick_started_at': first_tick_start,
            'tick_finished_at': ticks[-1].get('finished_at') if ticks else None,
            'extracted_at': _utc_iso(),
        }
        header = {
            'type': 'header',
            'schema': GOLDEN_SCHEMA,
            'source': header_source,
            'checks': checks,
            'initial_tasks': initial_tasks,
        }
        if config_path is not None:
            header['stagnation'] = _load_stagnation_config(config_path)

        records = [header]

        runs_by_tick = {}
        for record in run_records:
            runs_by_tick.setdefault(record['tick_id'], []).append(record)

        emitted_run_ids = set()
        for tick in ticks:
            tick_record = {
                'type': 'tick',
                'tick_id': tick.get('id'),
                'started_at': tick.get('started_at'),
                'finished_at': tick.get('finished_at'),
                'status': tick.get('status'),
                'checks_deferred': tick.get('checks_deferred'),
                'unnotified_tasks': tick.get('unnotified_tasks'),
                'wake_failed': tick.get('wake_failed'),
                'wake_disabled': tick.get('wake_disabled', 0),
            }
            records.append(tick_record)
            for run in runs_by_tick.get(tick.get('id'), []):
                records.append(run)
                emitted_run_ids.add(run.get('run_id'))
            notices = stagnation_by_tick.get(tick.get('id'), [])
            if notices:
                check_task, task = notices[0]
                notice_task = _normalize_task(
                    task, check_task, kind=app.CHECK_STAGNATION_KIND, lane='todo'
                )
                notice_task['created_at'] = task.get('created_at')
                records.append({
                    'type': 'stagnation',
                    'tick_id': tick.get('id'),
                    'created': True,
                    'task': notice_task,
                    'task_final': {
                        'lane': task.get('lane'),
                        'updated_at': task.get('updated_at'),
                    },
                    'fidelity': {
                        'content_maybe_updated': task.get('updated_at') != task.get('created_at'),
                    },
                })
            else:
                records.append({
                    'type': 'stagnation',
                    'tick_id': tick.get('id'),
                    'created': False,
                })

        # tick が見つからない run は最後に id 順で出す (通常の prune 後には起きない)。
        orphan_runs = [r for r in run_records if r.get('run_id') not in emitted_run_ids]
        for run in orphan_runs:
            records.append(run)

        return records
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# replay: スクラッチ DB
# ---------------------------------------------------------------------------


def _cleanup_scratch_files(target, expected_id):
    if expected_id is None:
        return
    try:
        current = os.lstat(target)
    except OSError:
        return
    if (current.st_dev, current.st_ino) != expected_id:
        return
    for candidate in (f'{target}-wal', f'{target}-shm', target):
        try:
            os.unlink(candidate)
        except OSError:
            pass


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


class ScratchLedger:
    def __init__(self, path, header):
        target = Path(path).expanduser()
        if os.path.lexists(target):
            raise FileExistsError(f'スクラッチ DB が既に存在します: {path}')
        _ensure_private_dir(target.parent)
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
        if hasattr(os, 'O_NOFOLLOW'):
            flags |= os.O_NOFOLLOW
        fd = os.open(target, flags, 0o600)
        created_id = None
        try:
            try:
                created_stat = os.fstat(fd)
                created_id = (created_stat.st_dev, created_stat.st_ino)
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            self.path = str(target)
            app.ensure_check_schema(self.path)
            self.header = header
            self.checks = {item['name']: item for item in header.get('checks', [])}
            self._insert_checks()
            self.targets = []
            self._applied = set()
            self.golden_to_scratch = {}
            initial_tasks = header.get('initial_tasks', [])
            immediate = [item for item in initial_tasks if item.get('after_run_id') is None]
            self.deferred_initial_tasks = [
                item for item in initial_tasks if item.get('after_run_id') is not None
            ]
            self._insert_initial_tasks(immediate)
        except BaseException:
            _cleanup_scratch_files(target, created_id)
            raise

    @contextlib.contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=5.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA busy_timeout=5000')
            yield connection
        finally:
            connection.close()

    def _insert_checks(self):
        with self.connect() as connection, connection:
            for name, item in self.checks.items():
                connection.execute(
                    '''INSERT INTO checks(
                           name, interval, command, timeout, skill, env, fault_threshold, enabled,
                           toml_order, last_started, last_actual_started_at, last_outcome,
                           fault_count, prev_command, updated_at)
                       VALUES(?, ?, '', 0.0, ?, '{}', ?, ?, 0, NULL, NULL, NULL, 0, '', ?)''',
                    (
                        name, float(item.get('interval') or 0.0), item.get('skill') or '',
                        int(item.get('fault_threshold') or 1), int(item.get('enabled') or 0),
                        '1970-01-01T00:00:00+00:00',
                    ),
                )

    @staticmethod
    def _insert_task_row(connection, *, task_id, title, request, lane, task_kind, done_when, created_at):
        connection.execute(
            '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id,
                                created_at, updated_at, machine, kind, done_when)
               VALUES(?, ?, ?, '', '', '', '', ?, NULL, ?, ?, '', ?, ?)''',
            (task_id, title or '', request or '', lane, created_at, created_at,
             task_kind or 'monitor', done_when or ''),
        )

    @staticmethod
    def _insert_check_task(connection, *, task_id, check_name, kind, dedup_key, skill,
                           needs_wake, created_at):
        connection.execute(
            '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake,
                                       notified_at, last_wake_attempt_at, created_at)
               VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, ?)''',
            (task_id, check_name or '', kind or '', dedup_key or '', skill or '',
             int(needs_wake or 0), created_at),
        )

    def _insert_initial_tasks(self, initial_tasks):
        with self.connect() as connection, connection:
            for item in initial_tasks:
                kind = item.get('kind') or 'manual'
                if kind == 'manual':
                    # 手動タスクは抑止の対象にならないので再構成しない (§2.1)。
                    continue
                task_id = item['task_id']
                created_at = item.get('created_at') or item.get('updated_at') or '1970-01-01T00:00:00+00:00'
                self._insert_task_row(
                    connection, task_id=task_id, title=f'initial {task_id}', request='',
                    lane='todo', task_kind=item.get('task_kind') or 'monitor',
                    done_when='', created_at=created_at,
                )
                self._insert_check_task(
                    connection, task_id=task_id, check_name=item.get('check_name'),
                    kind=kind, dedup_key=item.get('dedup_key') or '',
                    skill=item.get('skill') or '', needs_wake=item.get('needs_wake') or 0,
                    created_at=created_at,
                )
                self.golden_to_scratch[task_id] = task_id
                self.add_target(task_id, item.get('lane'), item.get('updated_at'))

    def promote_initial_tasks(self, run_id, tick_started_at=None):
        """作成位置 (after_run_id) を過ぎる直前に遅延初期タスクを投入する。"""
        if run_id is None or not self.deferred_initial_tasks:
            return
        due = []
        remaining = []
        for item in self.deferred_initial_tasks:
            if item['after_run_id'] < run_id:
                due.append(item)
            else:
                remaining.append(item)
        if not due:
            return
        self.deferred_initial_tasks = remaining
        self._insert_initial_tasks(due)
        if tick_started_at:
            self.apply_targets(tick_started_at)

    def add_target(self, task_id, lane, updated_at):
        if lane and lane != 'todo' and updated_at and task_id:
            self.targets.append({'task_id': task_id, 'lane': lane, 'at': updated_at})

    def apply_targets(self, tick_started_at):
        if not tick_started_at:
            return
        tick_ts = _parse_ts(tick_started_at)
        if tick_ts is None:
            return
        with self.connect() as connection, connection:
            for target in self.targets:
                key = (target['task_id'], target['lane'], target['at'])
                if key in self._applied:
                    continue
                at_ts = _parse_ts(target['at'])
                if at_ts is None or at_ts > tick_ts:
                    continue
                connection.execute(
                    'UPDATE tasks SET lane=?, updated_at=? WHERE id=?',
                    (target['lane'], target['at'], target['task_id']),
                )
                self._applied.add(key)

    def open_tasks(self):
        with self.connect() as connection:
            rows = connection.execute(
                '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, ct.skill, t.lane
                   FROM check_tasks ct JOIN tasks t ON t.id = ct.task_id
                   WHERE t.lane != 'done'
                   ORDER BY ct.created_at ASC, ct.task_id ASC'''
            )
            return [dict(row) for row in rows]

    def current_checks(self):
        with self.connect() as connection:
            rows = connection.execute('SELECT * FROM checks ORDER BY toml_order, name')
            return [dict(row) for row in rows]

    def task_dedup_key(self, task_id):
        if not task_id:
            return None
        with self.connect() as connection:
            row = connection.execute(
                'SELECT dedup_key FROM check_tasks WHERE task_id=? ORDER BY created_at ASC LIMIT 1',
                (task_id,),
            ).fetchone()
            return row['dedup_key'] if row else None

    def insert_effects(self, *, check_name, tasks_created, created_at, scrub_ids=False):
        """アダプタの判断または比較対象外 run の記録効果をスクラッチ DB に適用する。

        戻り値: 再生側で割り当てた task_id のリスト (tasks_created と同じ順)。
        """
        created_ids = []
        with self.connect() as connection, connection:
            for item in tasks_created:
                task_id = uuid.uuid4().hex if scrub_ids else item.get('task_id')
                if not task_id:
                    task_id = uuid.uuid4().hex
                created_ids.append(task_id)
                task_created_at = item.get('created_at') or created_at
                self._insert_task_row(
                    connection, task_id=task_id,
                    title=item.get('title'), request=item.get('request'),
                    lane=item.get('lane') or 'todo',
                    task_kind=item.get('task_kind') or 'monitor',
                    done_when=item.get('done_when'), created_at=task_created_at,
                )
                self._insert_check_task(
                    connection, task_id=task_id, check_name=check_name,
                    kind=item.get('kind'), dedup_key=item.get('dedup_key') or '',
                    skill=item.get('skill') or '', needs_wake=item.get('needs_wake') or 0,
                    created_at=task_created_at,
                )
        return created_ids

    @staticmethod
    def _has_open_fault_conn(connection, check_name):
        return connection.execute(
            '''SELECT 1 FROM check_tasks ct JOIN tasks t ON t.id = ct.task_id
               WHERE ct.check_name=? AND ct.kind='fault' AND ct.dedup_key='' AND t.lane != 'done' LIMIT 1''',
            (check_name,),
        ).fetchone() is not None

    def has_open_fault(self, check_name):
        with self.connect() as connection:
            return self._has_open_fault_conn(connection, check_name)

    def update_check_after_run(self, check_name, *, outcome, fault_task_created,
                               started_at, actual_started_at, finished_at):
        # aborted の run は check_runs だけを残し、checks の実行状態・fault_count を進めない。
        if outcome == 'aborted':
            return
        with self.connect() as connection, connection:
            row = connection.execute(
                'SELECT fault_count FROM checks WHERE name=?', (check_name,)
            ).fetchone()
            current = row['fault_count'] if row else 0
            open_fault = self._has_open_fault_conn(connection, check_name)
            if outcome in SUCCESS_OUTCOMES:
                new_fault_count = 0
            elif fault_task_created:
                new_fault_count = 0
            elif open_fault:
                new_fault_count = 0
            else:
                new_fault_count = int(current or 0) + 1
            connection.execute(
                '''UPDATE checks SET last_started=?, last_actual_started_at=?, last_outcome=?,
                                     fault_count=?, updated_at=? WHERE name=?''',
                (started_at, actual_started_at, outcome, new_fault_count, finished_at, check_name),
            )

    def record_mapping(self, golden_tasks, scratch_ids):
        for golden, scratch in zip(golden_tasks, scratch_ids):
            task_id = golden.get('task_id')
            if task_id:
                self.golden_to_scratch[task_id] = scratch

    def delete_task(self, task_id):
        """スクラッチ DB からタスク (check_tasks / tasks) を削除する。"""
        if not task_id:
            return
        with self.connect() as connection, connection:
            connection.execute('DELETE FROM check_tasks WHERE task_id=?', (task_id,))
            connection.execute('DELETE FROM tasks WHERE id=?', (task_id,))


# ---------------------------------------------------------------------------
# replay: アダプタ
# ---------------------------------------------------------------------------


def _chk_for_run(header, run):
    check = next((item for item in header.get('checks', []) if item['name'] == run['check_name']), None)
    return {
        'name': run['check_name'],
        'skill': (check or {}).get('skill') or '',
        'fault_threshold': int((check or {}).get('fault_threshold') or 1),
        'clock_anomaly': bool(run.get('clock_anomaly')),
        'interval': float((check or {}).get('interval') or 0.0),
        'timeout': 0.0,
        'env': {},
        'argv': [],
    }


def _decision_from_db(scratch, run_id, created_task_ids):
    with scratch.connect() as connection:
        run_row = connection.execute('SELECT * FROM check_runs WHERE id=?', (run_id,)).fetchone()
        event_rows = [dict(row) for row in connection.execute(
            'SELECT * FROM check_run_events WHERE run_id=? ORDER BY id', (run_id,)
        )]
        tasks_created = []
        fault_task_created = False
        for task_id in created_task_ids:
            task = connection.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            check_task = connection.execute(
                'SELECT * FROM check_tasks WHERE task_id=? ORDER BY created_at ASC LIMIT 1',
                (task_id,),
            ).fetchone()
            task_dict = dict(task) if task else None
            ct_dict = dict(check_task) if check_task else None
            kind = (ct_dict or {}).get('kind') or 'event'
            if kind == 'fault':
                fault_task_created = True
            tasks_created.append(_normalize_task(task_dict, ct_dict, kind=kind, lane='todo'))

        events = []
        for row in event_rows:
            suppressed_by = None
            if row.get('outcome') == 'suppressed':
                suppressed_by = scratch.task_dedup_key(row.get('suppressed_by_task_id'))
            events.append({
                'dedup_key': row.get('dedup_key', ''),
                'outcome': row.get('outcome'),
                'suppressed_by': suppressed_by,
            })

        return {
            'outcome': run_row['outcome'] if run_row else None,
            'events': events,
            'events_deferred': int((run_row['events_deferred'] if run_row else 0) or 0),
            'tasks_created': tasks_created,
            'fault_task_created': bool(fault_task_created),
        }


def _replay_with_python(scratch, header, tick, run):
    chk = _chk_for_run(header, run)
    result = app.commit_check_run(
        scratch.path,
        run['tick_id'],
        chk,
        tick.get('started_at'),
        run.get('started_at'),
        run.get('finished_at'),
        exit_code=run.get('exit_code'),
        raw_stdout=(run.get('stdout_excerpt') or '').encode('utf-8'),
        raw_stderr=(run.get('stderr_excerpt') or '').encode('utf-8'),
        timed_out=run.get('outcome') == 'failed_timeout',
        aborted=run.get('outcome') == 'aborted',
    )
    return _decision_from_db(scratch, result['run_id'], result['created_task_ids'])


ADAPTER_TIMEOUT_SECONDS = 120.0


def _adapter_timeout():
    """アダプタのタイムアウト。テストから短縮できるよう環境変数で上書きできる。"""
    raw = os.environ.get('DIFFTEST_ADAPTER_TIMEOUT')
    if raw is None:
        return ADAPTER_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return ADAPTER_TIMEOUT_SECONDS
    return value if value > 0 else ADAPTER_TIMEOUT_SECONDS


def _adapter_run_input(run):
    """外部アダプタへ渡す run の入力。期待結果 (outcome / events / tasks_created 等) は含めない。"""
    fidelity = run.get('fidelity') or {}
    return {
        'tick_id': run.get('tick_id'),
        'run_id': run.get('run_id'),
        'check_name': run.get('check_name'),
        'started_at': run.get('started_at'),
        'finished_at': run.get('finished_at'),
        'exit_code': run.get('exit_code'),
        'aborted': run.get('outcome') == 'aborted',
        'stdout_excerpt': run.get('stdout_excerpt', ''),
        'stderr_excerpt': run.get('stderr_excerpt', ''),
        'clock_anomaly': run.get('clock_anomaly', 0),
        'fidelity': {
            key: fidelity[key]
            for key in ('stdout_maybe_truncated', 'stdout_maybe_lossy', 'timed_out')
            if key in fidelity
        },
    }


def _kill_process_group(process):
    """start_new_session=True で起動したプロセスグループを強制終了し、回収する。"""
    pgid = process.pid
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        process.wait(timeout=5.0)
    except (subprocess.TimeoutExpired, OSError):
        pass
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _replay_with_external(scratch, header, tick, run, adapter_cmd):
    case = {
        'schema': GOLDEN_SCHEMA,
        'tick': tick,
        'run': _adapter_run_input(run),
        'checks': scratch.current_checks(),
        'open_tasks': scratch.open_tasks(),
        'stagnation': header.get('stagnation'),
    }
    timeout = _adapter_timeout()
    process = subprocess.Popen(
        adapter_cmd if not isinstance(adapter_cmd, list) else adapter_cmd,
        shell=isinstance(adapter_cmd, str),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(
            input=json.dumps(case, ensure_ascii=False),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        _kill_process_group(process)
        raise ValueError(
            f"外部アダプタがタイムアウトしました (run_id={run.get('run_id')}, "
            f"check_name={run.get('check_name')!r}, timeout={timeout}s)"
        ) from error
    except BaseException:
        _kill_process_group(process)
        raise
    if process.returncode != 0:
        raise RuntimeError(
            f'external adapter failed (rc={process.returncode}): {stderr.strip()}'
        )
    try:
        decision = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f'external adapter returned invalid JSON: {error}') from error
    if not isinstance(decision, dict):
        raise RuntimeError('external adapter decision must be a JSON object')
    return decision


# ---------------------------------------------------------------------------
# replay: 比較
# ---------------------------------------------------------------------------


def _golden_task_info(records):
    """ゴールデン内の task_id -> {kind, dedup_key, created_at, claimed_at, source, final_lane, updated_at} 対応。"""
    info = {}
    header = records[0]
    for item in header.get('initial_tasks', []):
        info[item['task_id']] = {
            'kind': item.get('kind'),
            'dedup_key': item.get('dedup_key'),
            'created_at': item.get('created_at'),
            'claimed_at': item.get('claimed_at'),
            'source': 'initial',
            'final_lane': item.get('lane'),
            'updated_at': item.get('updated_at'),
        }
    for record in records[1:]:
        if record.get('type') == 'run':
            finals = {
                final.get('task_id'): final
                for final in record.get('tasks_final', [])
                if final.get('task_id')
            }
            for item in record.get('tasks_created', []):
                task_id = item.get('task_id')
                if task_id:
                    final = finals.get(task_id) or {}
                    info[task_id] = {
                        'kind': item.get('kind'),
                        'dedup_key': item.get('dedup_key'),
                        'created_at': item.get('created_at'),
                        'claimed_at': final.get('claimed_at') or item.get('claimed_at'),
                        'source': 'run',
                        'final_lane': final.get('lane'),
                        'updated_at': final.get('updated_at'),
                    }
        elif record.get('type') == 'stagnation' and record.get('created'):
            item = record.get('task') or {}
            final = record.get('task_final') or {}
            if item.get('task_id'):
                info[item['task_id']] = {
                    'kind': item.get('kind'),
                    'dedup_key': item.get('dedup_key'),
                    'created_at': item.get('created_at'),
                    'claimed_at': item.get('claimed_at'),
                    'source': 'stagnation',
                    'final_lane': final.get('lane'),
                    'updated_at': final.get('updated_at'),
                }
    return info


def _golden_events_normalized(run, golden_info):
    result = []
    for event in run.get('events', []):
        suppressed_by = None
        if event.get('outcome') == 'suppressed':
            info = golden_info.get(event.get('suppressed_by_task_id'))
            suppressed_by = info.get('dedup_key') if info else None
        result.append({
            'dedup_key': event.get('dedup_key', ''),
            'outcome': event.get('outcome'),
            'suppressed_by': suppressed_by,
        })
    return sorted(result, key=lambda item: (item['dedup_key'], item['outcome'] or ''))


def _normalize_events(events):
    result = []
    for event in events:
        result.append({
            'dedup_key': event.get('dedup_key', ''),
            'outcome': event.get('outcome'),
            'suppressed_by': event.get('suppressed_by'),
        })
    return sorted(result, key=lambda item: (item['dedup_key'], item['outcome'] or ''))


def _pair_tasks(golden_tasks, replay_tasks):
    """(kind, dedup_key) で対応付ける。同キーが複数なら出現順。"""
    pool = {}
    for task in replay_tasks:
        pool.setdefault(_task_key(task), []).append(task)
    pairs = []
    for task in golden_tasks:
        key = _task_key(task)
        candidates = pool.get(key) or []
        if candidates:
            pairs.append((task, candidates.pop(0)))
        else:
            pairs.append((task, None))
    paired_replay = {id(replay) for _, replay in pairs if replay is not None}
    for task in replay_tasks:
        if id(task) not in paired_replay:
            pairs.append((None, task))
    return pairs


def _classify(run, field, golden_task=None, *, fault_gap=False, field_name=None):
    fidelity = (run or {}).get('fidelity') or {}
    if fidelity.get('state_approx'):
        return 'state_reconstruction_gap'
    if fault_gap:
        return 'state_reconstruction_gap'
    target_field = field_name if field_name is not None else field
    if golden_task is not None and golden_task.get('content_maybe_updated'):
        if target_field in CONTENT_UPDATE_FIELDS:
            return 'state_reconstruction_gap'
    return 'unclassified'


def _compare_run(scratch, run, decision, golden_info, report, *, fault_state_unknown=False):
    mismatches = report['mismatches']
    tick_id = run.get('tick_id')
    run_id = run.get('run_id')
    fault_mismatch = bool(run.get('fault_task_created')) != bool(decision.get('fault_task_created'))
    fault_gap = bool(fault_state_unknown and fault_mismatch)

    def add(field, golden_value, replay_value, *, classification=None, golden_task=None,
            is_fault_gap=False, field_name=None):
        mismatches.append({
            'kind': 'run',
            'tick_id': tick_id,
            'run_id': run_id,
            'check_name': run.get('check_name'),
            'started_at': run.get('started_at'),
            'field': field,
            'golden': golden_value,
            'replay': replay_value,
            'classification': classification or _classify(
                run, field, golden_task, fault_gap=is_fault_gap, field_name=field_name,
            ),
        })

    if run.get('outcome') != decision.get('outcome'):
        add('outcome', run.get('outcome'), decision.get('outcome'))

    golden_events = _golden_events_normalized(run, golden_info)
    replay_events = _normalize_events(decision.get('events') or [])
    if golden_events != replay_events:
        add('events', golden_events, replay_events)

    if int(run.get('events_deferred') or 0) != int(decision.get('events_deferred') or 0):
        add('events_deferred', int(run.get('events_deferred') or 0),
            int(decision.get('events_deferred') or 0))

    if fault_mismatch:
        add('fault_task_created', bool(run.get('fault_task_created')),
            bool(decision.get('fault_task_created')), is_fault_gap=fault_gap)

    golden_tasks = list(run.get('tasks_created') or [])
    replay_tasks = list(decision.get('tasks_created') or [])
    pairs = _pair_tasks(golden_tasks, replay_tasks)

    # この run で作られたタスクの対応を、後続の request / suppressed_by の読み替えへ引き継ぐ。
    for golden_task, replay_task in pairs:
        if golden_task is not None and replay_task is not None:
            scratch.golden_to_scratch[golden_task['task_id']] = replay_task['task_id']

    for golden_task, replay_task in pairs:
        key = _task_key(golden_task or replay_task or {})
        label = f"tasks_created[{key[0]}:{key[1]}]"
        is_fault_presence_gap = bool(fault_gap and key[0] == 'fault')
        if golden_task is None:
            # スクラッチ DB の UUID が再生ごとに変わっても、同じ差分は同じ明細にする。
            replay_item = dict(replay_task)
            replay_item.pop('task_id', None)
            if replay_item.get('kind') == app.CHECK_STAGNATION_KIND:
                request = replay_item.get('request')
                oldest_id = _extract_stagnation_field(request, 'oldest_task_id')
                if (oldest_id and oldest_id not in (golden_info or {})
                        and scratch.task_dedup_key(oldest_id) is not None):
                    report_id = next(
                        (source_id for source_id, scratch_id in scratch.golden_to_scratch.items()
                         if source_id and scratch_id == oldest_id),
                        '<oldest_task_id>',
                    )
                    field = f'oldest_task_id={oldest_id}'
                    replay_item['request'] = ''.join(
                        f'oldest_task_id={report_id}{line[len(field):]}'
                        if line.splitlines() == [field] else line
                        for line in request.splitlines(keepends=True)
                    )
            add(label, None, replay_item, is_fault_gap=is_fault_presence_gap)
            continue
        if replay_task is None:
            add(label, golden_task, None, golden_task=golden_task, is_fault_gap=is_fault_presence_gap)
            continue
        golden_item = dict(golden_task)
        golden_item['request'] = _remap_text(golden_item.get('request'), scratch.golden_to_scratch)
        for field in ('kind', 'dedup_key', 'title', 'request', 'lane', 'task_kind',
                      'done_when', 'skill', 'needs_wake'):
            if golden_item.get(field) != replay_task.get(field):
                add(label + '.' + field, golden_item.get(field), replay_task.get(field),
                    golden_task=golden_task, field_name=field)

    # tasks_final は比較対象ではないが、完了近似の材料として次 tick に効く。
    for final in run.get('tasks_final') or []:
        mapped = scratch.golden_to_scratch.get(final.get('task_id'))
        if mapped:
            scratch.add_target(mapped, final.get('lane'), final.get('updated_at'))


def _golden_candidate_baseline_at(task_info, tick_ts):
    final_lane = task_info.get('final_lane')
    if final_lane == 'doing' and task_info.get('claimed_at'):
        return task_info.get('claimed_at')
    return task_info.get('created_at')


def _is_golden_stagnation_candidate(task_info, tick_ts):
    if not task_info:
        return False
    kind = task_info.get('kind')
    if kind == app.CHECK_STAGNATION_KIND:
        return False
    final_lane = task_info.get('final_lane')
    if final_lane in ('human_decision', 'human_action'):
        return False
    if final_lane == 'done':
        at_ts = _parse_ts(task_info.get('updated_at'))
        if at_ts is not None and tick_ts is not None and at_ts <= tick_ts:
            return False
    return True


def _is_scratch_stagnation_candidate(connection, task_id):
    if not task_id:
        return False
    row = connection.execute(
        '''SELECT t.lane, COALESCE(ct.kind, '') AS kind
           FROM tasks t LEFT JOIN check_tasks ct ON ct.task_id = t.id
           WHERE t.id = ? LIMIT 1''',
        (task_id,),
    ).fetchone()
    if row is None:
        return False
    return row['lane'] in ('todo', 'doing', 'worker') and row['kind'] != app.CHECK_STAGNATION_KIND


def _stagnated_scratch_ids(connection, config, now_ts):
    """detector と同じ条件 (候補レーン、レーン別の閾値を超えた経過秒) で、再生側の滞留 ID を数え直す。"""
    stagnated = []
    for row in connection.execute(
        '''SELECT t.id, t.lane, t.created_at, t.claimed_at, COALESCE(ct.kind, '') AS kind
           FROM tasks t LEFT JOIN check_tasks ct ON ct.task_id = t.id''',
    ):
        if row['lane'] not in app.CHECK_STAGNATION_CANDIDATE_LANES or row['kind'] == app.CHECK_STAGNATION_KIND:
            continue
        claimed = row['lane'] == 'doing' and row['claimed_at']
        baseline = _parse_ts(row['claimed_at'] if claimed else row['created_at'])
        threshold = config['threshold_seconds' if row['lane'] == 'todo' else 'active_threshold_seconds']
        if baseline is not None and now_ts - baseline > threshold:
            stagnated.append(row['id'])
    return stagnated


def _remap_stagnation_ids_hash(golden_request, replay_request, stagnated_ids, scratch_to_golden):
    """ID 集合のハッシュは文字列置換で読み替えられないため、対応付けた集合が同じときだけ再生側の値にする。

    数え直した集合が再生側のハッシュと合わない、または対応の無い ID があるときは、不一致のまま残す。
    """
    golden_hash = _extract_stagnation_field(golden_request, 'stagnated_ids_sha256')
    replay_hash = _extract_stagnation_field(replay_request, 'stagnated_ids_sha256')
    golden_ids = [scratch_to_golden.get(task_id) for task_id in stagnated_ids]
    if (
        golden_hash is None
        or replay_hash is None
        or None in golden_ids
        or app._stagnated_ids_sha256(stagnated_ids) != replay_hash
        or app._stagnated_ids_sha256(golden_ids) != golden_hash
    ):
        return golden_request
    return golden_request.replace(
        f'stagnated_ids_sha256={golden_hash}', f'stagnated_ids_sha256={replay_hash}',
    )


def _compare_stagnation(scratch, record, action, tick, golden_info, report, *, config, now_ts):
    mismatches = report['mismatches']
    tick_id = record.get('tick_id')

    def _state_approx():
        start = _parse_ts((tick or {}).get('started_at'))
        finish = _parse_ts((tick or {}).get('finished_at')) or start
        if start is None or finish is None:
            return False
        for target in scratch.targets:
            if target.get('lane') == 'todo':
                continue
            at_ts = _parse_ts(target.get('at'))
            if at_ts is not None and start < at_ts <= finish:
                return True
        return False

    created = bool(action.get('action') == 'created')
    golden_created = bool(record.get('created'))
    if golden_created != created:
        if not golden_created and created:
            classification = 'detection_ambiguous'
            # 再生側だけが作った通知が scratch に残ると次 tick で updated になり連鎖不一致になるため消す。
            scratch.delete_task(action.get('task_id'))
        else:
            classification = 'state_reconstruction_gap' if _state_approx() else 'unclassified'
        mismatches.append({
            'kind': 'stagnation',
            'tick_id': tick_id,
            'field': 'created',
            'golden': golden_created,
            'replay': created,
            'classification': classification,
        })
        return

    if not created:
        return

    golden_task = record.get('task') or {}
    golden_oldest_id = _extract_stagnation_field(golden_task.get('request'), 'oldest_task_id')
    replay_oldest_id = action.get('oldest_task_id')
    with scratch.connect() as connection:
        task = connection.execute('SELECT * FROM tasks WHERE id=?', (action['task_id'],)).fetchone()
        check_task = connection.execute(
            'SELECT * FROM check_tasks WHERE task_id=? ORDER BY created_at ASC LIMIT 1',
            (action['task_id'],),
        ).fetchone()
        replay_task = _normalize_task(
            dict(task) if task else None,
            dict(check_task) if check_task else None,
            kind=app.CHECK_STAGNATION_KIND,
            lane='todo',
        )
        if not replay_oldest_id:
            replay_oldest_id = _extract_stagnation_field(replay_task.get('request'), 'oldest_task_id')
        golden_oldest_scratch_id = scratch.golden_to_scratch.get(golden_oldest_id)
        scratch_golden_eligible = _is_scratch_stagnation_candidate(connection, golden_oldest_scratch_id)
        scratch_replay_eligible = _is_scratch_stagnation_candidate(connection, replay_oldest_id)
        stagnated_ids = _stagnated_scratch_ids(connection, config, now_ts)
    scratch.golden_to_scratch[golden_task.get('task_id')] = replay_task['task_id']

    scratch_to_golden = {
        scratch_id: golden_id
        for golden_id, scratch_id in scratch.golden_to_scratch.items()
    }
    replay_oldest_golden_id = scratch_to_golden.get(replay_oldest_id)

    golden_oldest_info = (golden_info or {}).get(golden_oldest_id) or {}
    replay_oldest_info = (golden_info or {}).get(replay_oldest_golden_id) or {}

    tick_ts = _parse_ts((tick or {}).get('started_at') or (tick or {}).get('finished_at'))
    tie_eligible = (
        scratch_golden_eligible
        and scratch_replay_eligible
        and _is_golden_stagnation_candidate(golden_oldest_info, tick_ts)
        and _is_golden_stagnation_candidate(replay_oldest_info, tick_ts)
    )

    tie_golden_id = None
    tie_replay_id = None
    golden_baseline = _golden_candidate_baseline_at(golden_oldest_info, tick_ts)
    replay_baseline = _golden_candidate_baseline_at(replay_oldest_info, tick_ts)
    if (
        tie_eligible
        and golden_oldest_id
        and replay_oldest_golden_id
        and golden_oldest_id != replay_oldest_golden_id
        and golden_baseline is not None
        and golden_baseline == replay_baseline
    ):
        tie_golden_id = golden_oldest_scratch_id or golden_oldest_id
        tie_replay_id = replay_oldest_id

    keep_age = (
        golden_oldest_info.get('source') == 'initial'
        and (not replay_oldest_golden_id or replay_oldest_info.get('source') == 'initial')
    )

    tie_pair = (tie_golden_id, tie_replay_id) if (tie_golden_id and tie_replay_id) else None
    golden_item = dict(golden_task)
    golden_item['request'] = _normalize_stagnation_request(
        _remap_text(
            _remap_stagnation_ids_hash(
                golden_item.get('request'), replay_task.get('request'), stagnated_ids, scratch_to_golden,
            ),
            scratch.golden_to_scratch,
        ),
        keep_age=keep_age,
        tie_id=tie_golden_id,
        tie_pair=tie_pair,
    )
    replay_task = dict(replay_task)
    replay_task['request'] = _normalize_stagnation_request(
        replay_task.get('request'),
        keep_age=keep_age,
        tie_id=tie_replay_id,
        tie_pair=tie_pair,
    )

    content_maybe_updated = bool((record.get('fidelity') or {}).get('content_maybe_updated'))
    fields = [
        'kind', 'dedup_key', 'title', 'request', 'lane',
        'task_kind', 'done_when', 'skill', 'needs_wake',
    ]
    for field in fields:
        if golden_item.get(field) != replay_task.get(field):
            classification = (
                'state_reconstruction_gap'
                if content_maybe_updated and field in CONTENT_UPDATE_FIELDS
                else 'unclassified'
            )
            mismatches.append({
                'kind': 'stagnation',
                'tick_id': tick_id,
                'field': field,
                'golden': golden_item.get(field),
                'replay': replay_task.get(field),
                'classification': classification,
            })

    final = record.get('task_final') or {}
    mapped = scratch.golden_to_scratch.get(golden_task.get('task_id'))
    if mapped:
        scratch.add_target(mapped, final.get('lane'), final.get('updated_at'))


def _new_report():
    return {
        'summary': {
            'total_cases': 0,
            'compared_cases': 0,
            'matched_cases': 0,
            'mismatched_cases': 0,
            'detection_ambiguous_cases': 0,
            'excluded_cases': 0,
            'excluded_by_reason': {},
            'mismatches_by_class': {},
        },
        'mismatches': [],
        'excluded': [],
        'warnings': [],
    }


def _apply_excluded_effects(scratch, run, tick_started_at=None):
    """比較対象外 run の記録された効果だけをスクラッチ DB に適用する (§2.1)。"""
    effects = run.get('tasks_created') or []
    created_ids = scratch.insert_effects(
        check_name=run['check_name'],
        tasks_created=effects,
        created_at=run.get('finished_at'),
        scrub_ids=False,
    )
    scratch.record_mapping(effects, created_ids)
    scratch.update_check_after_run(
        run['check_name'],
        outcome=run.get('outcome'),
        fault_task_created=bool(run.get('fault_task_created')),
        started_at=tick_started_at or run.get('started_at'),
        actual_started_at=run.get('started_at'),
        finished_at=run.get('finished_at'),
    )
    for final in run.get('tasks_final') or []:
        mapped = scratch.golden_to_scratch.get(final.get('task_id'))
        if mapped:
            scratch.add_target(mapped, final.get('lane'), final.get('updated_at'))


def _bump(mapping, key, amount=1):
    mapping[key] = mapping.get(key, 0) + amount


def _apply_tick_targets(scratch, golden_faults, tick_started_at):
    scratch.apply_targets(tick_started_at)
    if golden_faults is not None:
        golden_faults.apply_targets(tick_started_at)


def _prepare_run_step(scratch, golden_faults, run, tick_started_at):
    run_id = run.get('run_id')
    scratch.promote_initial_tasks(run_id, tick_started_at)
    if golden_faults is not None:
        golden_faults.promote(run_id)
        golden_faults.apply_targets(tick_started_at)


def _replay_run_case(scratch, header, tick, run, golden_info, report,
                     *, adapter_cmd=None, fault_state_unknown=None, golden_faults=None):
    fidelity = run.get('fidelity') or {}
    excluded_reasons = []
    if fidelity.get('stdout_maybe_truncated'):
        excluded_reasons.append('stdout_maybe_truncated')
    if fidelity.get('stdout_maybe_lossy'):
        excluded_reasons.append('stdout_maybe_lossy')

    check_name = run.get('check_name')
    report['summary']['total_cases'] += 1
    if excluded_reasons:
        report['summary']['excluded_cases'] += 1
        for reason in excluded_reasons:
            _bump(report['summary']['excluded_by_reason'], reason)
        report['excluded'].append({
            'kind': 'run',
            'tick_id': run.get('tick_id'),
            'run_id': run.get('run_id'),
            'check_name': check_name,
            'started_at': run.get('started_at'),
            'reasons': excluded_reasons,
        })
        # 判断は再計算せず、記録された効果だけを適用する (§2.1)。
        _apply_excluded_effects(scratch, run, tick.get('started_at'))
        if golden_faults is not None:
            golden_faults.record_run(run)
        if fault_state_unknown is not None and check_name in fault_state_unknown:
            fault_count_known = (
                run.get('outcome') in SUCCESS_OUTCOMES
                or bool(run.get('fault_task_created'))
            )
            open_matches = (
                golden_faults is None
                or golden_faults.has_open_fault(check_name) == scratch.has_open_fault(check_name)
            )
            if fault_count_known and open_matches:
                fault_state_unknown[check_name] = False
        return

    before = len(report['mismatches'])
    if adapter_cmd:
        decision = _replay_with_external(scratch, header, tick, run, adapter_cmd)
        # 外部アダプタの判断もスクラッチ状態へ反映する。
        tasks = decision.get('tasks_created') or []
        created_ids = scratch.insert_effects(
            check_name=check_name,
            tasks_created=tasks,
            created_at=run.get('finished_at'),
            scrub_ids=True,
        )
        scratch.update_check_after_run(
            check_name,
            outcome=decision.get('outcome'),
            fault_task_created=bool(decision.get('fault_task_created')),
            started_at=tick.get('started_at'),
            actual_started_at=run.get('started_at'),
            finished_at=run.get('finished_at'),
        )
        normalized_tasks = []
        for item, task_id in zip(tasks, created_ids):
            normalized_tasks.append(_normalize_task(
                {'id': task_id, 'title': item.get('title'),
                 'request': item.get('request'), 'kind': item.get('task_kind'),
                 'done_when': item.get('done_when')},
                {'dedup_key': item.get('dedup_key') or '',
                 'skill': item.get('skill') or '',
                 'needs_wake': item.get('needs_wake') or 0},
                kind=item.get('kind') or 'event',
                lane=item.get('lane') or 'todo',
            ))
        # ゴールデンと対応付けて、後続の request 読み替えを維持する。
        for golden_task, replay_task in _pair_tasks(
            run.get('tasks_created') or [], normalized_tasks
        ):
            if golden_task is not None and replay_task is not None:
                scratch.golden_to_scratch[golden_task['task_id']] = replay_task['task_id']
        decision['tasks_created'] = normalized_tasks
    else:
        decision = _replay_with_python(scratch, header, tick, run)

    if golden_faults is not None:
        golden_faults.record_run(run)

    unknown = bool(fault_state_unknown and fault_state_unknown.get(check_name))
    report['summary']['compared_cases'] += 1
    _compare_run(scratch, run, decision, golden_info, report, fault_state_unknown=unknown)
    if len(report['mismatches']) == before:
        report['summary']['matched_cases'] += 1

    if unknown:
        both_success = (
            run.get('outcome') in SUCCESS_OUTCOMES
            and decision.get('outcome') in SUCCESS_OUTCOMES
        )
        both_fault = (
            bool(run.get('fault_task_created'))
            and bool(decision.get('fault_task_created'))
        )
        open_matches = (
            golden_faults is None
            or golden_faults.has_open_fault(check_name) == scratch.has_open_fault(check_name)
        )
        if (both_success or both_fault) and open_matches:
            fault_state_unknown[check_name] = False


def replay_golden(golden_path, adapter_cmd=None, scratch_dir=None):
    records = _read_jsonl(golden_path)
    if not records or records[0].get('type') != 'header':
        raise ValueError('ゴールデンの先頭が header ではありません')
    header = records[0]
    if header.get('schema') != GOLDEN_SCHEMA:
        raise ValueError(f"未対応のゴールデン schema です: {header.get('schema')!r}")

    ticks = []
    runs_by_tick = OrderedDict()
    stagnation_by_tick = {}
    golden_info = _golden_task_info(records)
    for record in records[1:]:
        if record.get('type') == 'tick':
            ticks.append(record)
        elif record.get('type') == 'run':
            runs_by_tick.setdefault(record.get('tick_id'), []).append(record)
        elif record.get('type') == 'stagnation':
            stagnation_by_tick[record.get('tick_id')] = record

    fault_state_unknown = {
        item['name']: bool(item.get('fault_history_maybe_truncated'))
        for item in header.get('checks', [])
    }
    golden_faults = _GoldenFaultTracker(header.get('initial_tasks', []))

    report = _new_report()

    temp_context = None
    if scratch_dir is None:
        temp_context = tempfile.TemporaryDirectory(prefix='difftest-')
        scratch_dir = temp_context.name
    try:
        scratch_path = Path(scratch_dir).expanduser() / 'scratch.sqlite3'
        scratch = ScratchLedger(scratch_path, header)

        seen_tick_ids = set()
        for tick in ticks:
            seen_tick_ids.add(tick.get('tick_id'))
            _apply_tick_targets(scratch, golden_faults, tick.get('started_at'))
            for run in runs_by_tick.get(tick.get('tick_id'), []):
                _prepare_run_step(scratch, golden_faults, run, tick.get('started_at'))
                _replay_run_case(
                    scratch, header, tick, run, golden_info, report,
                    adapter_cmd=adapter_cmd, fault_state_unknown=fault_state_unknown,
                    golden_faults=golden_faults,
                )

            # 滞留の比較は header に設定がある場合だけ (外部アダプタ使用時は対象外)。
            stagnation_config = header.get('stagnation')
            record = stagnation_by_tick.get(tick.get('tick_id'))
            if stagnation_config is not None and record is not None:
                report['summary']['total_cases'] += 1
                if adapter_cmd:
                    report['summary']['excluded_cases'] += 1
                    _bump(report['summary']['excluded_by_reason'], 'adapter_stagnation_unsupported')
                    report['excluded'].append({
                        'kind': 'stagnation',
                        'tick_id': tick.get('tick_id'),
                        'reasons': ['adapter_stagnation_unsupported'],
                    })
                else:
                    report['summary']['compared_cases'] += 1
                    before = len(report['mismatches'])
                    now_ts = _parse_ts(tick.get('started_at') or tick.get('finished_at'))
                    threshold = int(stagnation_config.get('threshold_seconds'))
                    config = {
                        'enabled': bool(stagnation_config.get('enabled')),
                        'threshold_seconds': threshold,
                        'active_threshold_seconds': int(stagnation_config.get('active_threshold_seconds', threshold)),
                        'renotify_seconds': int(stagnation_config.get('renotify_seconds', threshold)),
                    }
                    action = app.detect_task_stagnation(scratch.path, now_ts, config)
                    _compare_stagnation(
                        scratch, record, action, tick, golden_info, report, config=config, now_ts=now_ts,
                    )
                    if len(report['mismatches']) == before:
                        report['summary']['matched_cases'] += 1

        # tick レコードが無い run (通常は起きない) も同じ経路で再生する。
        for tick_id, tick_runs in runs_by_tick.items():
            if tick_id in seen_tick_ids:
                continue
            pseudo_tick = {
                'tick_id': tick_id,
                'started_at': tick_runs[0].get('started_at'),
                'finished_at': tick_runs[-1].get('finished_at'),
            }
            _apply_tick_targets(scratch, golden_faults, pseudo_tick.get('started_at'))
            for run in tick_runs:
                _prepare_run_step(scratch, golden_faults, run, pseudo_tick.get('started_at'))
                _replay_run_case(
                    scratch, header, pseudo_tick, run, golden_info, report,
                    adapter_cmd=adapter_cmd, fault_state_unknown=fault_state_unknown,
                    golden_faults=golden_faults,
                )

        # 不一致ケース数と曖昧ケース数を数える。
        mismatch_cases = {
            (item.get('kind'), item.get('tick_id'), item.get('run_id'))
            for item in report['mismatches']
            if item.get('classification') != 'detection_ambiguous'
        }
        ambiguous_cases = {
            (item.get('kind'), item.get('tick_id'), item.get('run_id'))
            for item in report['mismatches']
            if item.get('classification') == 'detection_ambiguous'
        }
        report['summary']['mismatched_cases'] = len(mismatch_cases)
        report['summary']['detection_ambiguous_cases'] = len(ambiguous_cases)
        for item in report['mismatches']:
            if item.get('classification') == 'detection_ambiguous':
                continue
            _bump(report['summary']['mismatches_by_class'], item.get('classification') or 'unclassified')

        if report['summary']['compared_cases'] == 0:
            report['warnings'].append(
                'no_compared_cases: 比較されたケースが 0 件のため、replay 成功はゴールデンの完全性・網羅性を保証しません'
            )

        return report
    finally:
        if temp_context is not None:
            temp_context.cleanup()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _cmd_extract(args):
    db_path = Path(args.db).expanduser()
    out_path = Path(args.out).expanduser()
    config_path = Path(args.config).expanduser() if args.config is not None else None
    if _same_file(db_path, out_path):
        raise ValueError(f'出力先が入力 DB と同じファイルを指しています: {args.out}')
    if os.path.lexists(out_path):
        raise FileExistsError(f'出力先が既に存在します: {args.out}')
    records = extract_golden(db_path, config_path)
    _write_jsonl(out_path, records)
    return 0


def _cmd_replay(args):
    golden_path = Path(args.golden).expanduser()
    out_path = Path(args.out).expanduser() if args.out is not None else None
    if out_path is not None:
        if _same_file(golden_path, out_path):
            raise ValueError(f'出力先が入力ゴールデンと同じファイルを指しています: {args.out}')
        if os.path.lexists(out_path):
            raise FileExistsError(f'出力先が既に存在します: {args.out}')
    report = replay_golden(golden_path, adapter_cmd=args.adapter_cmd)
    for warning in report.get('warnings', []):
        print(f'difftest: warning: {warning}', file=sys.stderr)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if out_path is not None:
        _write_exclusive_atomic(out_path, lambda handle: handle.write(text + '\n'))
    else:
        print(text)
    return 1 if report['summary']['mismatched_cases'] else 0


def build_parser():
    parser = argparse.ArgumentParser(
        description='check tick の判断をゴールデンとして抽出し、スクラッチ DB 上で再生比較する',
    )
    commands = parser.add_subparsers(dest='command', required=True)

    extract = commands.add_parser('extract', help='台帳 DB からゴールデン JSONL を抽出する (読み取り専用)')
    extract.add_argument('--db', type=Path, required=True, help='台帳 SQLite DB のパス')
    extract.add_argument('--out', type=Path, required=True, help='出力するゴールデン JSONL')
    extract.add_argument('--config', type=Path, default=None,
                         help='checks.toml。渡すと [task_stagnation] を header に記録する')
    extract.set_defaults(func=_cmd_extract)

    replay = commands.add_parser('replay', help='ゴールデンをスクラッチ DB 上で再生して比較する')
    replay.add_argument('--golden', type=Path, required=True, help='ゴールデン JSONL')
    replay.add_argument('--adapter-cmd', default=None,
                        help='外部アダプタ。ケース JSON を stdin に渡し、判断 JSON を stdout で受け取る')
    replay.add_argument('--out', type=Path, default=None, help='レポート JSON の出力先 (既定は標準出力)')
    replay.set_defaults(func=_cmd_replay)
    return parser


def main(argv=None):
    # Rust 側との parity のため、巨大桁数の整数文字列でも int() 変換を止めない。
    try:
        sys.set_int_max_str_digits(0)
    except AttributeError:
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as error:
        print(f'difftest: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
