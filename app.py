#!/usr/bin/env python3
"""Local decision inbox, using only the Python standard library."""
import sys

if sys.version_info < (3, 11) and __name__ == '__main__':
    # tomllib は 3.11 以上。PATH が最小の環境では env python3 が macOS 標準の 3.9 に落ちるため、
    # tomllib を import する前に新しい python へ差し替える。シバンでは version を指定できない。
    # import された場合は差し替えない (呼び出し元のプロセスごと置き換わるため)。
    import os
    import shutil

    # 空要素は which が cwd と読む。cwd の実行ファイルを起動しないように落とす
    _dirs = [_dir for _dir in os.environ.get('PATH', '').split(os.pathsep) if _dir]
    _search = os.pathsep.join([*_dirs, '/opt/homebrew/bin', '/usr/local/bin'])
    for _minor in range(40, 10, -1):
        _python = shutil.which(f'python3.{_minor}', path=_search)
        if _python:
            os.execv(_python, [_python, sys.argv[0], *sys.argv[1:]])
    sys.exit('decision-inbox は Python 3.11 以上が必要です')

import argparse
import base64
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tomllib
import unicodedata
from urllib.parse import urlsplit
import uuid

APP_PATH = Path(__file__).resolve()
ROOT = APP_PATH.parent

# release 内で起動しても __pycache__ を作らず、既存 release の完全一致検証を保つ。
# app.py をモジュールとして import する側は、この行より前に app.pyc を書き得るため、
# herdr-plugin 側でも import 前に同じ設定と python3 -B を行う。
sys.dont_write_bytecode = True

import cue_model
from cue_model import (
    ADD_EXAMPLE,
    ASSETS,
    CHANGEABLE_FIELDS,
    JSON_TYPES,
    LANES,
    LANE_REFUSED,
    LEGACY_COLUMNS,
    LINK_KINDS,
    MAX_BODY,
    POST_CLASSIFICATIONS,
    POST_STATES,
    PRIORITIES,
    PR_URL,
    RECONCILE_HELP,
    REQUEST_FIELDS,
    SCHEMA,
    SESSION_CLIS,
    SESSION_CLOSE_REASONS,
    SESSION_METRICS,
    SESSION_ROLES,
    TASK_FIELDS,
    TASK_IDENTITY,
    TASK_KINDS,
    TASK_LIMITS,
    WAITING_LANES,
    AppError,
    LaneConflict,
    add_help,
    check_shape,
    check_task_rules,
    field,
    object_fields,
    parse_iso_timestamp,
    parse_json,
    shape_problems,
    text,
    timestamp_after,
    type_text,
    url,
    utc_now,
    validate_lease,
    validate_request,
    validate_task,
)
import cue_otel
from cue_otel import (
    OTEL_DURATION_BUCKETS,
    OTEL_EXPORT_DEADLINE_SEC,
    OTEL_EXPORT_MAX_LIVE_THREADS,
    OTEL_EXPORT_STALE_DEADLINE_FACTOR,
    OTEL_HTTP_TIMEOUT_SEC,
    OTEL_RESPONSE_MAX_BYTES,
    OTEL_SCOPE_NAME,
    _OTEL_EXPORT_LOCK,
    _OTEL_WARN_COND,
    _OTEL_WARN_MAX_QUEUE,
    _OTEL_WARN_QUEUE,
    _OTelMetricsBatch,
    _OTelNoRedirectHandler,
    _emit_task_created,
    _export_otlp_json,
    _format_otel_export_error,
    _otel_config_from_env,
    _otel_endpoint_scrub_candidates,
    _otel_metrics_from_env,
    _otel_warn,
    _otel_warn_drain,
    _otel_warn_fd,
    _otel_warn_worker,
    _otlp_attributes,
    _parse_otlp_partial_success_warning,
    _post_otlp_json,
    _scrub_otel_endpoint,
    _write_otel_warn,
)
import cue_gauges
from cue_gauges import (
    CUE_GAUGE_REQUIRED_TABLES,
    _collect_cue_check_bucket,
    _collect_cue_task_gauges,
    _cue_age_from_epoch,
    _record_cue_task_gauges,
)
import cue_store
from cue_store import (
    FILE_LIMIT,
    INBOX_HEADER_LIMIT,
    INBOX_WAIT,
    MSG_NAME,
    MSG_REQ,
    MSG_STATES,
    MSG_WAIT,
    NOT_WITHDRAWN,
    Store,
    _seed_demo,
    _table_exists,
    canonical,
    inbox_messages,
    message_request,
    open_message_file,
    prefix_clause,
    read_text_file,
    seed_demo,
)
import cue_claims
from cue_claims import (
    CLAIM_FILE,
    PRE_ADD_TIMEOUT,
    TOKEN_FILE_LIMIT,
    claim_to_file,
    claims_dir,
    fsync_dir,
    hooks_dir,
    kill_pre_add,
    list_claims,
    open_temp,
    pre_add_hook,
    read_token_file,
    renew_with_file,
    require_run_prefix,
    run_pre_add,
    sweep_claims,
    token_from,
    unlink_temp,
    write_synced,
)
import cue_web
from cue_web import (
    FILES_ROOTS,
    STATIC,
    TASK_PATH_PREFIX,
    WEB_ROOT,
    Handler,
    LocalServer,
    files_root,
    host_matches_allowed,
    lower_host,
    task_path_id,
    web_allowed_hosts,
)

# cue_otel 側で global 再代入されるモジュール状態は import 時に固定せず、都度現在値を参照する。
_CUE_OTEL_STATE_ATTRS = frozenset({
    '_OTEL_EXPORT_DEADLINE',
    '_OTEL_EXPORT_GENERATION',
    '_OTEL_EXPORT_IN_FLIGHT',
    '_OTEL_EXPORT_LIVE_THREADS',
    '_OTEL_EXPORT_SKIPPED',
    '_OTEL_EXPORT_STARTED_AT',
    '_OTEL_WARN_PENDING',
    '_OTEL_WARN_THREAD',
})


def __getattr__(name):
    """cue_otel 側の再代入されるモジュール状態 8 名のみ現在値へ転送する (PEP 562)。"""
    if name in _CUE_OTEL_STATE_ATTRS:
        return getattr(cue_otel, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def make_server(
    db_path,
    port=0,
    demo=False,
    root=None,
    *,
    task_lanes=None,
    check_list_data=None,
    pr_status_data=None,
    request_merge=None,
):
    """cue_web.make_server へ app 側の依存を解決して渡す facade。"""
    return cue_web.make_server(
        db_path,
        port=port,
        demo=demo,
        root=root,
        task_lanes=globals()['task_lanes'] if task_lanes is None else task_lanes,
        check_list_data=globals()['check_list_data'] if check_list_data is None else check_list_data,
        pr_status_data=globals()['pr_status_data'] if pr_status_data is None else pr_status_data,
        request_merge=globals()['request_merge'] if request_merge is None else request_merge,
    )


def default_db():
    override = os.environ.get('DECISION_INBOX_DB')
    if override:
        return Path(override).expanduser()
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'decision-inbox' / 'decisions.sqlite3'
    return Path(os.environ.get('XDG_DATA_HOME', str(Path.home() / '.local' / 'share'))) / 'decision-inbox' / 'decisions.sqlite3'


def tui_web_url(value):
    if value is None:
        return None
    url(value)
    if urlsplit(value).hostname not in ('localhost', '127.0.0.1', '::1'):
        raise AppError(400, 'Web の URL は loopback の http(s) URL を指定してください')
    return value


def positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError('秒数は正の有限値を指定してください')
    return seconds


def watch_ready(store, interval, timeout, key_prefix=None):
    deadline = time.monotonic() + timeout
    previous = set()
    try:
        while True:
            ready = store.ready(key_prefix)
            added = [identifier for identifier in ready if identifier not in previous]
            for offset in range(0, len(added), 100):
                print(json.dumps({'event': 'cue.ready', 'decision_ids': added[offset:offset + 100]}), flush=True)
            previous = set(ready)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))
    except KeyboardInterrupt:
        pass
    return 0


def decision_text(task):
    if not task['decision_id']:
        return ''
    decision = task['decision']
    if decision is None:
        return f"{task['decision_id']} (見つかりません)"
    state = '取り下げ' if decision['withdrawn'] else '回答済み' if decision['answered'] else '未回答'
    return f"{state} {decision['title']}  [{task['decision_id']}]"


def format_tasks(store, lane=None, stale_seconds=None):
    lines = []
    tasks = store.tasks(lane, stale_seconds)
    for key, label in LANES.items():
        if lane in (None, key):
            group = [task for task in tasks if task['lane'] == key]
            lines.append(f'## {label} ({len(group)})')
            for task in group:
                lines.append(f"- {task['title']}  [{task['id']}]")
                updated = datetime.fromisoformat(task['updated_at']).astimezone().strftime('%m-%d %H:%M')
                claim = f"{task.get('claimed_by', '')} {task.get('claimed_at', '')}".strip()
                parts = [('依頼', task['request']), ('担当', f"{task['pane']} {task['run']}".strip()), ('claim', claim), ('結果', task['result']), ('種類', task.get('kind', '')), ('完了の条件', task.get('done_when', '')), ('機械', task.get('machine', '')), ('残り', task['remaining']), ('判断', decision_text(task)), ('更新', updated)]
                lines.append('  ' + ' / '.join(f'{name}: {value}' for name, value in parts if value))
    return '\n'.join(lines)


def run_task(store, args):
    if args.task_command == 'add':
        payload = {'id': args.id, 'title': args.title, 'request': args.request, 'pane': args.pane, 'run': args.run, 'result': args.result, 'remaining': args.remaining, 'decision_id': args.decision, 'kind': args.kind, 'done_when': args.done_when}
        if args.lane is not None:
            payload['lane'] = args.lane
        return store.add_task({key: value for key, value in payload.items() if value is not None})
    if args.task_command == 'move':
        return store.update_task(args.id, {'lane': args.lane})
    if args.task_command == 'reconcile-lane':
        return store.reconcile_lane(
            args.id, args.lane, args.machine, args.expect, pane=args.pane, expect_pane=args.expect_pane,
            expect_machine=args.expect_machine, expect_run=args.expect_run,
            expect_request=args.expect_request, expect_kind=args.expect_kind,
            expect_remaining=args.expect_remaining, expect_decision_id=args.expect_decision_id,
            expect_updated_at=args.expect_updated_at, bulk_decision_id=args.bulk_decision,
            require_no_remaining=args.require_no_remaining,
        )
    if args.task_command == 'update':
        payload = {'title': args.title, 'request': args.request, 'pane': args.pane, 'run': args.run, 'result': args.result, 'remaining': args.remaining, 'decision_id': args.decision, 'kind': args.kind, 'done_when': args.done_when}
        return store.update_task(args.id, {key: value for key, value in payload.items() if value is not None})
    if args.task_command == 'delete':
        return store.delete_task(args.id)
    if args.task_command == 'claim':
        return store.claim_task(args.id, args.worker)
    if args.task_command == 'release':
        return store.release_task(args.id, args.worker)
    if args.task_command == 'stale':
        # stale は doing のまま古い claim だけを一覧にする。回収は消費側が行う
        args.lane = 'doing'
        args.stale_seconds = args.seconds
        return task_lanes(store, 'doing', args.seconds) if args.json else None
    if args.task_command == 'list' and args.stale_seconds is not None and args.lane is None:
        # stale の一覧は doing だけを出す (全 lane の空の見出しを並べない)
        args.lane = 'doing'
    return task_lanes(store, args.lane, getattr(args, 'stale_seconds', None)) if args.json else None


def task_lanes(store, lane=None, stale_seconds=None):
    if lane is None and stale_seconds is not None:
        # stale の一覧は doing だけを出す (全 lane の空の見出しを並べない)
        lane = 'doing'
    tasks = store.tasks(lane, stale_seconds)
    return {'lanes': [{'id': key, 'label': label, 'tasks': [task for task in tasks if task['lane'] == key]} for key, label in LANES.items() if lane in (None, key)]}


CHECK_TICK_BUDGET_SEC = 240.0
CHECK_FINALIZE_RESERVE_SEC = 2.0
CHECK_COMMIT_RESERVE_SEC = 2.0
CHECK_COMMIT_BUSY_TIMEOUT_MS = 5000
CHECK_WAKE_PASS_BUDGET_SEC = 20.0
CHECK_WAKE_ITEM_TIMEOUT_SEC = 5.0
CHECK_WAKE_CB_LIMIT = 2
# これ以下の残予算で起動した wake_prepare の timeout は「起動前の予算不足」として扱う。
# 十分な予算で起動した後の timeout はアダプタ異常なので失敗に計上する。
CHECK_WAKE_PREPARE_MIN_LAUNCH_SEC = 0.05
CHECK_GIT_TIMEOUT_SEC = 5.0
CHECK_MAX_TIMEOUT_SEC = 180.0
CHECK_MAX_FAULT_THRESHOLD = (1 << 63) - 1
CHECK_KILL_GRACE_SEC = 5.0
CHECK_INTERRUPT_KILL_GRACE_SEC = 0.5
CHECK_KILL_WAIT_SEC = 1.0
CHECK_DRAIN_JOIN_SEC = 0.5
CHECK_STDOUT_LIMIT = 65536
CHECK_STDERR_LIMIT = 65536
CHECK_EXCERPT_LIMIT = 4096
CHECK_EVENT_CAP = 20
CHECK_EVENT_JSON_MAX_DEPTH = 256
CHECK_RETENTION_DAYS = 30
CHECK_PRUNE_BATCH = 200
# prune の予算配分。runs / ticks はフェーズ開始時の残り作業予算に対する比率を上限にする
# (1.0 で全体、0.0 でそのフェーズを実行しない)。finalize reserve は prune 後に呼び出し側が
# finalize できるよう全体 deadline から先に確保する。run_check_tick は既に end_work_deadline
# から finalize reserve を除いて渡すため、prune 内の追加予約は既定で 0。
CHECK_PRUNE_RUNS_BUDGET_RATIO = 1.0
CHECK_PRUNE_TICKS_BUDGET_RATIO = 1.0
CHECK_PRUNE_FINALIZE_RESERVE_SEC = 0.0
CHECK_FAULT_SKILL = 'check-fault'
CHECK_KEY_RE = re.compile(r'^[A-Za-z0-9._/-]{1,200}$')
CHECK_SUCCESS_OUTCOMES = ('ok_silent', 'fired', 'suppressed', 'mixed')
CHECK_FAILURE_OUTCOMES = ('failed_exit', 'failed_timeout', 'failed_output')
CHECK_ALL_OUTCOMES = (*CHECK_SUCCESS_OUTCOMES, *CHECK_FAILURE_OUTCOMES, 'aborted')
CHECK_ALLOWED_KEYS = frozenset({'name', 'interval', 'command', 'timeout', 'skill', 'env', 'fault_threshold', 'enabled'})
# 未完了タスクの滞留検出。設定が無ければ無効で、閾値だけ既定 2 時間。tasks / check_tasks へ行を足すだけで
# 既存の表・user_version は変えない。候補は todo / doing / worker の未完了タスク全体 (人待ち・done・通知自身を除く)。
CHECK_STAGNATION_KIND = 'stagnation'
CHECK_STAGNATION_CHECK_NAME = 'task-stagnation'
CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC = 7200
CHECK_STAGNATION_MAX_THRESHOLD_SEC = (1 << 63) - 1
CHECK_STAGNATION_MAX_LISTED = 20
CHECK_STAGNATION_ALLOWED_KEYS = frozenset({
    'enabled', 'threshold_seconds', 'active_threshold_seconds', 'renotify_seconds',
})
CHECK_STAGNATION_CANDIDATE_LANES = ('todo', 'doing', 'worker')
assert not (set(CHECK_STAGNATION_CANDIDATE_LANES) & set(WAITING_LANES))
CHECK_STAGNATION_TITLE = '[task-stagnation] 未完了タスクが滞留しています'
CHECK_STAGNATION_DONE_WHEN = '滞留している未完了タスクを処理して done にする'
CORE_ENGINE_KEYS = ('c1', 'c2', 'c3', 'c4_c8', 'c10', 'c11', 'c12')
CORE_ENGINE_VALUES = frozenset({'python', 'rust'})
CHECK_ADAPTER_TIMEOUT_SEC = 30.0
CHECK_ADAPTER_DRAIN_GRACE_SEC = 0.05
CHECK_ADAPTER_STDIN_LIMIT = 1024 * 1024
CHECK_ADAPTER_STDOUT_LIMIT = 64 * 1024 * 1024
CHECK_ADAPTER_STDERR_LIMIT = 65536
CHECK_SELECT_DUE_MAX_BYTES = 960 * 1024


class CheckConfigError(Exception):
    """checkout 検査または checks.toml の検証失敗。tick 全体を config_error として止める。"""


class CoreAdapterError(Exception):
    """cue-core-adapter の呼び出し失敗・不正応答・ok=false 応答。"""


class CoreAdapterTimeoutError(CoreAdapterError):
    """cue-core-adapter の呼び出し前に予算切れ、または実行が timeout で打ち切られた。"""


def default_core_engine_config():
    return {key: 'python' for key in CORE_ENGINE_KEYS}


def parse_core_engine_config(raw):
    """checks.toml の [core_engine] を厳密に検査する。省略時は全て python。"""
    if raw is None:
        return default_core_engine_config()
    if not isinstance(raw, dict):
        raise CheckConfigError('checks.toml の core_engine はテーブルである必要があります')
    unknown_keys = set(raw) - set(CORE_ENGINE_KEYS)
    if unknown_keys:
        raise CheckConfigError(f'core_engine に未知の項目があります: {", ".join(sorted(unknown_keys))}')
    result = default_core_engine_config()
    for key, value in raw.items():
        if type(value) is not str or value not in CORE_ENGINE_VALUES:
            raise CheckConfigError(f'core_engine.{key} は "python" または "rust" である必要があります')
        result[key] = value
    return result


def _validate_core_engine_arg(engine):
    if engine not in CORE_ENGINE_VALUES:
        raise ValueError(f'invalid core engine {engine!r}; expected "python" or "rust"')
    return engine


def _read_regular_text_nonblocking(path):
    """FIFO 等の非通常ファイルでブロックせず UTF-8 テキストを読む。"""
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, 'not a regular file', os.fspath(path))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, 'r', encoding='utf-8') as handle:
        return handle.read()


def load_core_engine_config(config_path):
    """[core_engine] だけを読む軽量ローダ (git 検査なし)。失敗時は全て python に倒す。"""
    if not config_path:
        return default_core_engine_config()
    try:
        path = Path(config_path).expanduser()
        raw_text = _read_regular_text_nonblocking(path)
        parsed = tomllib.loads(raw_text)
        if not isinstance(parsed, dict):
            return default_core_engine_config()
        return parse_core_engine_config(parsed.get('core_engine'))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, CheckConfigError, ValueError, TypeError):
        return default_core_engine_config()


def parse_task_stagnation_config(raw):
    """checks.toml の [task_stagnation] を検査する。無ければ無効・既定閾値。"""
    if raw is None:
        default = CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC
        return {
            'enabled': False,
            'threshold_seconds': default,
            'active_threshold_seconds': default,
            'renotify_seconds': default,
        }
    if not isinstance(raw, dict):
        raise CheckConfigError('checks.toml の task_stagnation はテーブルである必要があります')
    unknown_keys = set(raw) - CHECK_STAGNATION_ALLOWED_KEYS
    if unknown_keys:
        raise CheckConfigError(f'task_stagnation に未知の項目があります: {", ".join(sorted(unknown_keys))}')

    enabled = raw.get('enabled', False)
    if not isinstance(enabled, bool):
        raise CheckConfigError('task_stagnation.enabled は真偽値である必要があります')

    def _require_pos_int(key, default_value):
        value = raw.get(key, default_value)
        if (
            isinstance(value, bool) or not isinstance(value, int)
            or not (1 <= value <= CHECK_STAGNATION_MAX_THRESHOLD_SEC)
        ):
            raise CheckConfigError(
                f'task_stagnation.{key} は 1 以上 {CHECK_STAGNATION_MAX_THRESHOLD_SEC} 以下の整数である必要があります'
            )
        return value

    threshold = _require_pos_int('threshold_seconds', CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC)
    active_threshold = _require_pos_int('active_threshold_seconds', threshold)
    renotify_seconds = _require_pos_int('renotify_seconds', threshold)
    return {
        'enabled': enabled,
        'threshold_seconds': threshold,
        'active_threshold_seconds': active_threshold,
        'renotify_seconds': renotify_seconds,
    }


def _parse_check_now_env():
    """テスト用の現在時刻注入 (CUE_CHECK_NOW: epoch 秒または timezone 付き ISO 8601)。"""
    raw = os.environ.get('CUE_CHECK_NOW')
    if not raw:
        return None
    try:
        value = float(raw)
        if math.isfinite(value):
            return value
    except ValueError:
        pass
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def _iso_utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='microseconds')


# Rust の parse_iso_ts と同じ受理形式・計算規則に統一する。CPython の fromisoformat は
# バージョン間で受理範囲や規約 (gh-115225 / gh-152079) が変わるうえ、週日付・序数日付や
# 60 以上のオフセット分秒も受けるため、正規表現の capture から直接計算して Python 3.12+ と
# core-rs で挙動を完全一致させる。
_ISO_TS_RE = re.compile(
    r'^(\d{4})(?:-(\d{2})-(\d{2})|(\d{2})(\d{2}))'
    r'(?:[Tt ]'
    r'([01]\d|2[0-3])(?::([0-5]\d)(?::([0-5]\d))?|([0-5]\d)([0-5]\d)?)?(?:[.,](\d+))?'
    r'(?:(Z)|([+-])([01]\d|2[0-3])(?::([0-5]\d)(?::([0-5]\d))?|([0-5]\d)([0-5]\d)?)?(?:[.,](\d+))?)?'
    r')?\Z',
    re.ASCII,
)
_EPOCH_ORDINAL = 719163
_MIN_UTC_TIMESTAMP = -62_135_596_800.0
_MAX_UTC_TIMESTAMP_EXCLUSIVE = 253_402_300_800.0
_MIN_UTC_MICROS = -62_135_596_800_000_000
_MAX_UTC_MICROS = 253_402_300_799_999_999


def _parse_iso_fraction(digits):
    if digits is None:
        return 0
    return int(digits[:6].ljust(6, '0'))


def _parse_iso_ts(value):
    if not isinstance(value, str):
        raise ValueError(f'invalid ISO 8601 timestamp: {value!r}')
    match = _ISO_TS_RE.fullmatch(value)
    if match is None:
        raise ValueError(f'invalid ISO 8601 timestamp: {value!r}')
    (
        year_s,
        ext_month_s,
        ext_day_s,
        basic_month_s,
        basic_day_s,
        hour_s,
        colon_min_s,
        colon_sec_s,
        basic_min_s,
        basic_sec_s,
        time_frac_s,
        zulu_s,
        off_sign_s,
        off_hour_s,
        off_colon_min_s,
        off_colon_sec_s,
        off_basic_min_s,
        off_basic_sec_s,
        off_frac_s,
    ) = match.groups()
    year = int(year_s)
    month = int(ext_month_s if ext_month_s is not None else basic_month_s)
    day = int(ext_day_s if ext_day_s is not None else basic_day_s)
    if hour_s is None:
        hour = 0
        minute = 0
        second = 0
        time_micros = 0
    else:
        hour = int(hour_s)
        minute = int(colon_min_s or basic_min_s or 0)
        second = int(colon_sec_s or basic_sec_s or 0)
        time_micros = _parse_iso_fraction(time_frac_s)
    if zulu_s is not None or off_sign_s is None:
        offset_micros = 0
    else:
        off_sign = 1 if off_sign_s == '+' else -1
        off_hour = int(off_hour_s)
        off_min = int(off_colon_min_s or off_basic_min_s or 0)
        off_sec = int(off_colon_sec_s or off_basic_sec_s or 0)
        if off_hour == 0 and off_min == 0 and off_sec == 0:
            off_frac = 0
        else:
            off_frac = _parse_iso_fraction(off_frac_s)
        offset_micros = off_sign * (
            (off_hour * 3600 + off_min * 60 + off_sec) * 1_000_000 + off_frac
        )
    dt = datetime(year, month, day, hour, minute, second, time_micros, tzinfo=timezone.utc)
    days = dt.toordinal() - _EPOCH_ORDINAL
    total_micros = (
        days * 86_400_000_000
        + ((hour * 3600 + minute * 60 + second) * 1_000_000 + time_micros)
        - offset_micros
    )
    if total_micros < _MIN_UTC_MICROS or total_micros > _MAX_UTC_MICROS:
        raise ValueError(f'ISO 8601 timestamp out of range: {value!r}')
    return total_micros / 1_000_000


def _safe_parse_iso_ts(value):
    try:
        return _parse_iso_ts(value)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _json_nesting_depth_exceeds(text, max_depth):
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == '{' or ch == '[':
                depth += 1
                if depth > max_depth:
                    return True
            elif ch == '}' or ch == ']':
                if depth > 0:
                    depth -= 1
    return False


def _has_surrogate(value):
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _raise_on_non_dict_surrogate(value):
    if type(value) is str:
        if _has_surrogate(value):
            raise ValueError('lone surrogate in JSON')
    elif type(value) is list:
        stack = [value]
        while stack:
            cur = stack.pop()
            for elem in cur:
                if type(elem) is str:
                    if _has_surrogate(elem):
                        raise ValueError('lone surrogate in JSON')
                elif type(elem) is list:
                    stack.append(elem)


def _json_pairs_reject_surrogates(pairs):
    out = {}
    for key, val in pairs:
        if _has_surrogate(key):
            raise ValueError('lone surrogate in JSON key')
        _raise_on_non_dict_surrogate(val)
        out[key] = val
    return out


def _first_invalid_config_text_char(value):
    for ch in value:
        if ch == '\x00' or (0xD800 <= ord(ch) <= 0xDFFF) or not (ch.isprintable() or unicodedata.category(ch) == 'Zs'):
            return ch
    return None


def _is_valid_config_text(value):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and _first_invalid_config_text_char(value) is None
    )


def _config_text_error(label, value):
    req = '非空で printable または Zs の文字のみを含む文字列'
    if isinstance(value, str):
        bad_ch = _first_invalid_config_text_char(value)
        if bad_ch is not None:
            return f'{label} に拒否された文字 U+{ord(bad_ch):04X} が含まれています ({req}である必要があります)'
    return f'{label} は{req}である必要があります'


def _json_contains_surrogate(root):
    stack = [root]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _has_surrogate(item):
                return True
        elif isinstance(item, dict):
            for key, val in item.items():
                if isinstance(key, str) and _has_surrogate(key):
                    return True
                if isinstance(val, (str, dict, list)):
                    stack.append(val)
        elif isinstance(item, list):
            for elem in item:
                if isinstance(elem, (str, dict, list)):
                    stack.append(elem)
    return False


def _excerpt_4k(raw):
    """バイト列を最大 4KiB の有効な UTF-8 文字列抜粋にする。"""
    if not raw:
        return ''
    text_out = raw[:CHECK_EXCERPT_LIMIT].decode('utf-8', errors='replace')
    encoded = text_out.encode('utf-8')
    if len(encoded) <= CHECK_EXCERPT_LIMIT:
        return text_out
    # U+FFFD 置換で 4KiB をわずかに超えた場合だけ末尾文字を削って 4KiB 以内に収める
    while len(text_out.encode('utf-8')) > CHECK_EXCERPT_LIMIT:
        text_out = text_out[:-1]
    return text_out


def _resolve_check_db_path(db_path):
    """DB パスの symlink を解決した実体パスを返す。"""
    return Path(db_path).expanduser().resolve()


def check_lock_path(db_path):
    """DB と同じ永続ディレクトリに置く固定パスの flock 用 lockfile。終了時に unlink しない。"""
    target = _resolve_check_db_path(db_path)
    return target.parent / (target.name + '.check.lock')


def default_run_inbox_bin():
    override = os.environ.get('CUE_RUN_INBOX_BIN')
    if override:
        return override
    candidate = Path.home() / '.claude' / 'skills' / 'herdr-orchestrate' / 'scripts' / 'run-inbox.sh'
    return str(candidate) if candidate.exists() else 'run-inbox.sh'


PR_STATUS_VERSION = 1
# check の間隔 (300 秒) の 3 周分。これを超えたら取得が止まっている可能性を表示で伝える。
PR_STATUS_STALE_SECONDS = 900
# 初期表示で畳む owner。変えるのはここだけ (環境変数 CUE_PR_COLLAPSED_OWNERS にカンマ区切りで渡せば置き換わる。空なら畳まない)
PR_COLLAPSED_OWNERS = ('nekottyo', 'nekottyo-orgs')
PR_PULL_URL = cue_model.PR_PULL_URL
# Cue の link は大文字小文字違いの URL もありうるので、照合だけは case-insensitive にする (検証用の PR_PULL_URL は厳密のまま)
PR_LINK_URL = re.compile(PR_PULL_URL.pattern, re.I)


def pr_key(found):
    return tuple(part.lower() for part in found.groups())


PR_BLOCKING_PRIORITIES = ('P1-changes', 'P2-comment', 'P3-nit')
# API.md の契約の 7 値。外の値は blocker にして merge 可にしない (許可リスト)
PR_PRIORITIES = (*PR_BLOCKING_PRIORITIES, 'P4-merge', 'P4-rereview', 'P4-wait', 'P5-draft')
# ADR-375: AI が merge してよい owner。それ以外は人が merge する。
PR_AI_MERGE_OWNERS = ('nekottyo', 'nekottyo-orgs')
PR_SELF_REVIEW_LABELS = {'current': '済 (現 head)', 'stale': '古い head', 'none': '記録なし', 'unknown': '不明'}
PR_REVIEW_LABELS = {'APPROVED': '承認済', 'CHANGES_REQUESTED': '変更要求', 'REVIEW_REQUIRED': 'レビュー待ち', 'NONE': 'なし'}
PR_CI_LABELS = {'SUCCESS': '成功', 'FAILURE': '失敗', 'ERROR': '失敗', 'PENDING': '実行中', 'EXPECTED': '実行中', 'NONE': 'なし'}


def pr_snapshot_path(db_path):
    """check-my-pr-reviews.sh が各周で書く、自分の open PR の状態。DB と同じ実体ディレクトリに置く。"""
    return _resolve_check_db_path(db_path).parent / 'pr-status.json'


def pr_collapsed_owners():
    override = os.environ.get('CUE_PR_COLLAPSED_OWNERS')
    return PR_COLLAPSED_OWNERS if override is None else tuple(part.strip() for part in override.split(',') if part.strip())


def review_records_root():
    override = os.environ.get('CUE_REVIEW_RECORDS')
    return Path(override) if override else Path.home() / '.claude' / 'skills' / 'review-repo' / 'repos'


def review_record_head(repo, number, root):
    """review-repo の記録の head_sha。frontmatter の行頭だけを採る (rounds 配下の字下げ行は過去 round)。"""
    name = repo.rsplit('/', 1)[-1]
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', name) or name in ('.', '..'):
        return None
    try:
        with (root / name / 'reviews' / f'pr-{number}.md').open(encoding='utf-8') as handle:
            lines = handle.read(65536).splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if not lines or lines[0].rstrip() != '---':
        return None
    meta = {}
    for line in lines[1:]:
        if line.rstrip() == '---':
            break
        found = re.fullmatch(r'(repo|pr|head_sha):[ \t]*(.*?)[ \t]*', line)
        if found:
            meta.setdefault(found[1], found[2].strip('"\''))
    else:
        return None
    # 記録側の repo は owner/name 形式のこともあるので末尾の name で比べる
    if meta.get('repo', '').rsplit('/', 1)[-1] != name or meta.get('pr') != str(number):
        return None
    return meta.get('head_sha') or None


def pr_blockers(pr, self_review, waiting_decision):
    """止めているものを規則で導く。priority / conflict / checks は provider が判定済みの値を使う。"""
    out = []
    if pr['is_draft']:
        out.append('draft')
    if pr['conflict'] == 'yes':
        out.append('conflict')
    elif pr['conflict'] != 'no':
        out.append('conflict 不明')
    # 契約外の値は通さない: 許可リスト以外は blocker にする
    if pr['checks'] in ('FAILURE', 'ERROR'):
        out.append('CI 失敗')
    elif pr['checks'] in ('PENDING', 'EXPECTED'):
        out.append('CI 実行中')
    elif pr['checks'] not in ('SUCCESS', 'NONE'):
        out.append('CI 不明')
    if pr['priority'] not in PR_PRIORITIES:
        out.append('priority 不明')
    pending = pr['priority'] in PR_BLOCKING_PRIORITIES
    if pr['review_decision'] not in ('APPROVED', 'CHANGES_REQUESTED', 'REVIEW_REQUIRED', 'NONE'):
        out.append('review 状態不明')
    if not pr['is_draft']:
        if pr['review_decision'] == 'CHANGES_REQUESTED':
            out.append('CHANGES_REQUESTED' if pending else '再 review 待ち')
        elif pending:
            out.append('未対応レビュー')
        elif pr['review_decision'] == 'REVIEW_REQUIRED':
            out.append('review 待ち')
    if self_review == 'stale':
        out.append('self review が古い')
    elif self_review == 'none':
        out.append('self review 記録なし')
    if waiting_decision:
        out.append('Cue の未回答判断')
    state = pr['merge_state_status']
    if not out and state not in ('CLEAN', 'HAS_HOOKS', 'UNSTABLE'):
        out.append(f'mergeStateStatus {state}')
    return out


def _pr_row(item, root, waiting_urls):
    head = item.get('head_sha')
    # 記録の head_sha は短縮形 (7 桁以上) のことがあるので前置一致で比べる
    recorded = review_record_head(item['repo'], item['number'], root)
    self_review = 'unknown' if not head else 'none' if recorded is None else 'current' if len(recorded) >= 7 and head.startswith(recorded.lower()) else 'stale'
    blockers = pr_blockers(item, self_review, pr_key(PR_PULL_URL.fullmatch(item['url'])) in waiting_urls)
    return {'number': item['number'], 'title': item['title'], 'url': item['url'], 'draft': item['is_draft'],
            'review_decision': item['review_decision'], 'checks': item['checks'], 'conflict': item['conflict'],
            'head_sha': head, 'self_review': self_review, 'blockers': blockers, 'mergeable': not blockers}


def _pr_item(raw):
    """snapshot は外部入力。使う項目の型が合わない PR は捨てる。"""
    try:
        strings = ('repo', 'title', 'url', 'review_decision', 'checks', 'conflict', 'merge_state_status', 'priority')
        if not (isinstance(raw, dict) and all(isinstance(raw.get(key), str) for key in strings)
                and type(raw.get('number')) is int and type(raw.get('is_draft')) is bool):
            return None
        found = PR_PULL_URL.fullmatch(raw['url'])
        if not found or f'{found[1]}/{found[2]}' != raw['repo'] or int(found[3]) != raw['number']:
            return None
        head = raw.get('head_sha')
        # isprintable で制御文字・C1・BIDI・孤立 surrogate を落とす (JSON 応答や端末を壊さない)
        return {**{key: ''.join(ch if ch.isprintable() else ' ' for ch in raw[key]) for key in strings},
                'number': raw['number'], 'is_draft': raw['is_draft'],
                'head_sha': head if isinstance(head, str) and re.fullmatch(r'[0-9a-f]{40}', head) else None}
    except (KeyError, TypeError, ValueError):
        return None


PR_VERIFY_KEEP_SECONDS = 7 * 86400
PR_VERIFY_STATES = cue_model.PR_VERIFY_STATES
# env 集約の強さ。record の無い env は unrecorded で、全体の state には影響しない
PR_VERIFY_STRENGTH = {'failed': 3, 'pending': 2, 'done': 1, 'none': 0}
PR_VERIFY_WORDS = {'failed': '失敗', 'pending': '残作業', 'done': '済', 'none': '不要', 'unrecorded': '記録なし', 'settled': '済'}


def _verify_aggregate(rows, env_name):
    having = [(row, row[env_name]) for row in rows if row[env_name]]
    if not having:
        return {'state': 'unrecorded', 'prs': [], 'summary': '', 'run_urls': [], 'items': [], 'reason': ''}
    run_urls = []
    # 出せない幅でも見えるよう、最悪 state の PR の run を先頭にする (sorted は安定なので同順位は PR 番号順のまま)
    for _row, env in sorted(having, key=lambda pair: -PR_VERIFY_STRENGTH[pair[1]['state']]):
        if env['run_url'] and env['run_url'] not in run_urls:
            run_urls.append(env['run_url'])
    return {'state': max((env['state'] for _row, env in having), key=PR_VERIFY_STRENGTH.get),
            'prs': [row['url'] for row, _env in having],
            'summary': ' / '.join(env['summary'] for _row, env in having if env['summary']),
            'run_urls': run_urls, 'items': [item for _row, env in having for item in env['items']],
            'reason': ' / '.join(env['reason'] for _row, env in having if env['reason'])}


def pr_verification_data(db_path, now=None):
    """pr_verifications 表の記録から表示用の entry を導く。GitHub へは問い合わせない。DB が無い・開けないときは空。"""
    try:
        records = Store(db_path, readonly=True).pr_verification_rows()
    except (sqlite3.Error, OSError):
        records = []
    clock = time.time() if now is None else now
    bundles = {}
    for record in records:
        bundles.setdefault(f"change:{record['change']}" if record['change'] else f"{record['repo'].lower()}#{record['number']}", []).append(record)
    entries = []
    for key, rows in bundles.items():
        rows.sort(key=lambda row: (row['number'], row['repo']))
        stg, prod = _verify_aggregate(rows, 'stg'), _verify_aggregate(rows, 'prod')
        states = {stg['state'], prod['state']}
        state = 'failed' if 'failed' in states else 'pending' if 'pending' in states else 'settled'
        updated = max(row['updated_at'] for row in rows)
        if state == 'settled' and clock - cue_model.verify_time(updated, 'updated_at').timestamp() > PR_VERIFY_KEEP_SECONDS:
            continue
        entries.append({'key': key, 'change': rows[0]['change'],
                        'prs': [{'number': row['number'], 'title': row['title'], 'url': row['url'], 'repo': row['repo']} for row in rows],
                        'stg': stg, 'prod': prod, 'state': state, 'updated_at': updated,
                        'merged_at': min(row['merged_at'] for row in rows)})
    # failed, pending, settled の順。同順位内は merged_at 降順、同時刻は key 昇順
    entries.sort(key=lambda entry: entry['key'])
    entries.sort(key=lambda entry: entry['merged_at'], reverse=True)
    entries.sort(key=lambda entry: ('failed', 'pending', 'settled').index(entry['state']))
    open_count = sum(entry['state'] != 'settled' for entry in entries)
    return {'entries': entries, 'pending': open_count, 'settled': len(entries) - open_count}


def pr_verification_text(data):
    if not data['entries']:
        return 'merge 後の確認の記録はありません'
    failed = sum(entry['state'] == 'failed' for entry in data['entries'])
    lines = [f"merge 後の確認: 要対応 {data['pending']} 件 (失敗 {failed} / 残作業 {data['pending'] - failed}) / 記録上は残作業なし {data['settled']} 件"]
    for entry in data['entries']:
        title = entry['change'] or entry['prs'][0]['title']
        lines.append(f"{PR_VERIFY_WORDS[entry['state']]} {title}  (PR: {' '.join('#' + str(pr['number']) for pr in entry['prs'])})")
        sides = []
        for name in ('stg', 'prod'):
            env = entry[name]
            detail = ' '.join(part for part in (' / '.join(text for text in (env['summary'], env['reason']) if text), *env['run_urls']) if part)
            numbers = ' '.join('#' + url.rsplit('/', 1)[-1] for url in env['prs'])
            sides.append(f"{name}: {PR_VERIFY_WORDS[env['state']]}" + (f' {detail}' if detail else '') + (f' ({numbers})' if numbers else ''))
        lines.append('  ' + '  | '.join(sides))
    return '\n'.join(lines)


def pr_status_data(db_path, decisions, *, now=None, records_root=None, verification=True):
    # snapshot が無くても verification は返す。merge 依頼のように snapshot の行だけが要る経路は False で確認表の集計を省く
    data = _pr_snapshot_data(db_path, decisions, now, records_root)
    return {**data, 'verification': pr_verification_data(db_path, now)} if verification else data


def _pr_snapshot_data(db_path, decisions, now, records_root):
    """表示のたびに GitHub へ問い合わせない。保存済みの snapshot とローカルの記録・判断から導出する。"""
    empty = {'available': False, 'reason': '', 'fetched_at': None, 'age_seconds': None, 'stale': False, 'complete': True, 'groups': []}
    try:
        snapshot = json.loads(pr_snapshot_path(db_path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {**empty, 'reason': 'PR の snapshot がまだありません (my-pr-reviews の check が書きます)'}
    except (OSError, ValueError, RecursionError):
        return {**empty, 'reason': 'PR の snapshot を読めません'}
    if not isinstance(snapshot, dict):
        return {**empty, 'reason': 'PR の snapshot の形式が想定と違います'}
    fetched = snapshot.get('fetched_at')
    if snapshot.get('version') != PR_STATUS_VERSION or type(fetched) is not int or not isinstance(snapshot.get('prs'), list):
        return {**empty, 'reason': 'PR の snapshot の形式が想定と違います'}
    # 不正な snapshot (範囲外の fetched_at、深い入れ子など) で一覧全体を落とさない
    try:
        return _pr_status_derived(snapshot, fetched, decisions, now, records_root)
    except (OverflowError, OSError, ValueError, TypeError, RecursionError):
        return {**empty, 'reason': 'PR の snapshot の形式が想定と違います'}


def _pr_status_derived(snapshot, fetched, decisions, now, records_root):
    waiting = {pr_key(found) for item in decisions if item['answer'] is None
               for link in item.get('links', []) for found in [PR_LINK_URL.match(link['url'])] if found}
    root = records_root if records_root is not None else review_records_root()
    collapsed = pr_collapsed_owners()
    groups = {}
    for raw in snapshot['prs']:
        item = _pr_item(raw)
        if item:
            groups.setdefault(item['repo'], []).append(_pr_row(item, root, waiting))
    elapsed = int((time.time() if now is None else now) - fetched)
    age = max(0, elapsed)
    return {'available': True, 'reason': '', 'fetched_at': datetime.fromtimestamp(fetched, timezone.utc).isoformat(timespec='seconds'),
            'age_seconds': age, 'stale': age > PR_STATUS_STALE_SECONDS or elapsed < -300, 'complete': snapshot.get('complete') is not False,
            'groups': [{'repo': repo, 'prs': sorted(rows, key=lambda row: row['number']), 'total': len(rows),
                        'mergeable': sum(row['mergeable'] for row in rows), 'collapsed': repo.split('/')[0] in collapsed}
                       for repo, rows in sorted(groups.items())]}


def pr_row_text(row):
    state = 'draft' if row['draft'] else 'open'
    stop = ' / '.join(row['blockers']) if row['blockers'] else 'merge 可'
    return (f"#{row['number']} {row['title']}\n"
            f"    {state} / review {PR_REVIEW_LABELS.get(row['review_decision'], row['review_decision'])}"
            f" / CI {PR_CI_LABELS.get(row['checks'], row['checks'])} / self review {PR_SELF_REVIEW_LABELS[row['self_review']]}"
            f" / 止めているもの: {stop}")


def pr_status_text(data):
    tail = ['', pr_verification_text(data['verification'])] if data.get('verification', {}).get('entries') else []
    if not data['available']:
        return '\n'.join([data['reason'], *tail])
    lines = [f"取得 {data['fetched_at']} ({data['age_seconds'] // 60} 分前)"]
    if data['stale']:
        lines.append('[警告] 取得が止まっている可能性があります')
    if not data['complete']:
        lines.append('[警告] 取得上限のため一部の PR だけを表示しています')
    for group in data['groups']:
        lines += ['', group['repo'], *(f'  {pr_row_text(row)}' for row in group['prs'])]
    if not data['groups']:
        lines.append('open の PR はありません')
    return '\n'.join(lines + tail)


def request_merge(url, head_sha, *, run_inbox_bin=None, timeout=10):
    """merge は実行せず、窓口の run-inbox へ依頼を 1 件送る。受けた側が条件を確かめて扱う。"""
    found = PR_PULL_URL.fullmatch(url or '')
    if not found or not re.fullmatch(r'[0-9a-f]{40}', head_sha or ''):
        raise AppError(400, 'merge 依頼には PR の URL と 40 桁の head SHA が必要です')
    binary = run_inbox_bin or default_run_inbox_bin()
    env = os.environ.copy()
    # 起動した pane ではなく Cue からの依頼として送る (wake と同じ)
    env.pop('HERDR_PANE_ID', None)
    rc, out, err, timed_out = _run_subprocess_bounded([binary, 'active'], env=env, timeout=timeout, kill_grace=0.2)
    run_id = out.decode('utf-8', errors='replace').strip().splitlines()[:1]
    if timed_out or rc != 0 or not run_id or not run_id[0].strip():
        raise AppError(502, '窓口の run を特定できません')
    handling = 'ADR-375 の条件を確かめて AI が merge' if found[1] in PR_AI_MERGE_OWNERS else '人の merge 待ちの印を付けるだけ (AI は merge しない)'
    message = f'[info] merge-request: {url} head={head_sha} 扱い={handling}'
    rc, _out, err, timed_out = _run_subprocess_bounded([binary, 'send', '--run', run_id[0].strip(), message], env=env, timeout=timeout, kill_grace=0.2)
    if timed_out or rc != 0:
        raise AppError(502, f"merge 依頼を送れません: {err.decode('utf-8', errors='replace').strip()[:200]}")
    return run_id[0].strip()


@contextmanager
def _check_db(db_path, *, busy_timeout_ms=5000):
    """check runner 用の DB 接続。WAL 切替や DDL は行わない (flock 取得後の初期化のみが行う)。"""
    resolved = _resolve_check_db_path(db_path)
    timeout_ms = max(0, int(busy_timeout_ms))
    connection = sqlite3.connect(str(resolved), timeout=timeout_ms / 1000.0)
    connection.row_factory = sqlite3.Row
    connection.execute(f'PRAGMA busy_timeout={timeout_ms}')
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def ensure_check_schema(db_path):
    """flock 取得後の (1)〜(2) の間でのみ呼ぶ。WAL 切替と additive テーブル作成を行う (user_version は 2 のまま)。"""
    resolved = _resolve_check_db_path(db_path)
    Store(resolved)
    connection = sqlite3.connect(str(resolved), timeout=5.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA busy_timeout=5000')
        connection.execute('PRAGMA journal_mode=WAL')
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('''CREATE TABLE IF NOT EXISTS checks (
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
            connection.execute('''CREATE TABLE IF NOT EXISTS check_runs (
                id INTEGER PRIMARY KEY,
                tick_id INTEGER NOT NULL,
                check_name TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                exit_code INTEGER,
                outcome TEXT NOT NULL,
                stdout_excerpt TEXT NOT NULL DEFAULT '',
                stderr_excerpt TEXT NOT NULL DEFAULT '',
                events_deferred INTEGER NOT NULL DEFAULT 0,
                clock_anomaly INTEGER NOT NULL DEFAULT 0)''')
            connection.execute('CREATE INDEX IF NOT EXISTS check_runs_started ON check_runs(started_at)')
            connection.execute('CREATE INDEX IF NOT EXISTS check_runs_check ON check_runs(check_name, id)')
            connection.execute('CREATE INDEX IF NOT EXISTS check_runs_tick ON check_runs(tick_id)')
            connection.execute('''CREATE TABLE IF NOT EXISTS check_run_events (
                id INTEGER PRIMARY KEY,
                run_id INTEGER NOT NULL,
                dedup_key TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL,
                task_id TEXT,
                suppressed_by_task_id TEXT)''')
            connection.execute('CREATE INDEX IF NOT EXISTS check_run_events_run ON check_run_events(run_id)')
            connection.execute('''CREATE TABLE IF NOT EXISTS check_ticks (
                id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                wake_failed INTEGER NOT NULL DEFAULT 0,
                unnotified_tasks INTEGER NOT NULL DEFAULT 0,
                checks_deferred INTEGER,
                wake_disabled INTEGER NOT NULL DEFAULT 0)''')
            if 'wake_disabled' not in {row['name'] for row in connection.execute('PRAGMA table_info(check_ticks)')}:
                connection.execute('ALTER TABLE check_ticks ADD COLUMN wake_disabled INTEGER NOT NULL DEFAULT 0')
            connection.execute('CREATE INDEX IF NOT EXISTS check_ticks_started ON check_ticks(started_at)')
            connection.execute('''CREATE TABLE IF NOT EXISTS check_tasks (
                task_id TEXT PRIMARY KEY,
                check_name TEXT NOT NULL,
                kind TEXT NOT NULL,
                dedup_key TEXT NOT NULL DEFAULT '',
                skill TEXT NOT NULL,
                needs_wake INTEGER NOT NULL DEFAULT 1,
                notified_at TEXT,
                last_wake_attempt_at TEXT,
                created_at TEXT NOT NULL)''')
            connection.execute('CREATE INDEX IF NOT EXISTS check_tasks_dedup ON check_tasks(check_name, kind, dedup_key)')
            connection.execute('CREATE INDEX IF NOT EXISTS check_tasks_wake ON check_tasks(needs_wake) WHERE needs_wake=1')
    finally:
        connection.close()


def _record_skipped_tick(db_path, started_iso, *, wake_enabled=True):
    """ロック不取得時の最小 skip 記録。DDL・WAL 切替は行わず、競合で書けない場合は stderr に残して終了する。"""
    resolved = _resolve_check_db_path(db_path)
    if not resolved.exists():
        print('warning: check tick skipped (lock held, DB not initialized)', file=sys.stderr)
        return None
    connection = None
    try:
        # ブロックし続けないよう短い timeout にする
        connection = sqlite3.connect(str(resolved), timeout=0.5)
        connection.execute('PRAGMA busy_timeout=500')
        with connection:
            tick_columns = {row[1] for row in connection.execute('PRAGMA table_info(check_ticks)')}
            if 'wake_disabled' in tick_columns:
                cursor = connection.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, ?, 'skipped', 0, 0, NULL, ?)",
                    (started_iso, started_iso, int(not wake_enabled)),
                )
            else:
                cursor = connection.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) VALUES(?, ?, 'skipped', 0, 0, NULL)",
                    (started_iso, started_iso),
                )
            return cursor.lastrowid
    except sqlite3.Error as error:
        print(f'warning: check tick skipped (failed to record skip: {error})', file=sys.stderr)
        return None
    finally:
        if connection is not None:
            with suppress(sqlite3.Error):
                connection.close()


def _pgid_alive(pgid):
    """プロセスグループ pgid に残存プロセスがあるか確認する。"""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_group(
    process, grace_sec, *, kill_wait_sec=CHECK_KILL_WAIT_SEC,
    deadline=None, tail_reserve_sec=0.0, mono_fn=time.monotonic,
):
    """プロセスグループ全体へ SIGTERM → grace_sec 猶予後に残存があれば SIGKILL。
    deadline (mono_fn 基準の絶対期限) が指定されている場合、SIGTERM 猶予と SIGKILL 後の回収待ちを
    その絶対期限内に収める。各フェーズ開始時点の単一時刻サンプルと deadline の最小値でフェーズ期限を決め、
    開始遅延や後から取った時刻への加算で cleanup 窓が後ろへずれないようにする。"""
    pgid = process.pid
    with suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, signal.SIGTERM)

    grace_cap = max(0.0, float(grace_sec))
    kill_wait_cap = max(0.0, float(kill_wait_sec))
    tail_cap = max(0.0, float(tail_reserve_sec))

    term_start = mono_fn()
    if deadline is None:
        grace_budget = grace_cap
        kill_wait_budget = kill_wait_cap
        term_deadline = term_start + grace_budget
    else:
        cleanup_rem = max(0.0, deadline - term_start)
        total_cap = grace_cap + kill_wait_cap + tail_cap
        if total_cap <= 0 or cleanup_rem <= 0:
            grace_budget = 0.0
            kill_wait_budget = 0.0
        elif cleanup_rem >= total_cap:
            grace_budget = grace_cap
            kill_wait_budget = kill_wait_cap
        else:
            scale = cleanup_rem / total_cap
            grace_budget = grace_cap * scale
            kill_wait_budget = kill_wait_cap * scale
        term_deadline = min(term_start + grace_budget, deadline)

    term_real_deadline = time.monotonic() + max(0.0, term_deadline - term_start)
    while True:
        remaining = min(term_deadline - mono_fn(), term_real_deadline - time.monotonic())
        if process.returncode is None:
            if remaining > 0:
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    break
            else:
                process.poll()
                if process.returncode is None:
                    break
        # リーダー終了済み (reap 済み)。グループ内の子孫残存を killpg(pgid, 0) で確認する
        if not _pgid_alive(pgid):
            return
        remaining = min(term_deadline - mono_fn(), term_real_deadline - time.monotonic())
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))

    if process.returncode is None or _pgid_alive(pgid):
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, signal.SIGKILL)
    kill_wait_start = mono_fn()
    kill_wait_deadline = kill_wait_start + kill_wait_budget
    if deadline is not None:
        kill_wait_deadline = min(kill_wait_deadline, deadline)
    kill_wait_effective = max(0.0, kill_wait_deadline - kill_wait_start)
    kill_wait_real_deadline = time.monotonic() + kill_wait_effective
    leader_wait_timed_out = False
    if process.returncode is None:
        wait_remaining = min(
            kill_wait_deadline - mono_fn(),
            kill_wait_real_deadline - time.monotonic(),
        )
        if wait_remaining > 0:
            try:
                process.wait(timeout=wait_remaining)
            except subprocess.TimeoutExpired:
                leader_wait_timed_out = True
            except OSError:
                pass
        else:
            process.poll()
            if process.returncode is None:
                leader_wait_timed_out = True
    while _pgid_alive(pgid):
        wait_remaining = min(
            kill_wait_deadline - mono_fn(),
            kill_wait_real_deadline - time.monotonic(),
        )
        if wait_remaining <= 0:
            break
        time.sleep(min(0.01, wait_remaining))
    if leader_wait_timed_out or process.returncode is None or _pgid_alive(pgid):
        print(
            f'warning: process group {pgid} did not terminate within {kill_wait_effective:.2f}s after SIGKILL',
            file=sys.stderr,
        )


def _run_subprocess_bounded(argv, *, cwd=None, env=None, timeout=5.0, kill_grace=0.5):
    """プロセスグループで実行し、タイムアウトや割り込み時はグループごと確実に終了させる。"""
    try:
        process = subprocess.Popen(
            argv, cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        return None, b'', str(error).encode('utf-8', errors='replace'), False
    try:
        out, err = process.communicate(timeout=max(0.01, timeout))
        return process.returncode, out, err, False
    except subprocess.TimeoutExpired:
        _terminate_process_group(process, kill_grace)
        with suppress(OSError, ValueError):
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()
        return None, b'', b'timeout', True
    except BaseException:
        # KeyboardInterrupt 等で抜ける前にプロセスグループを上限付きで停止・回収する
        _terminate_process_group(process, min(kill_grace, CHECK_INTERRUPT_KILL_GRACE_SEC))
        with suppress(OSError, ValueError):
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()
        raise


def resolve_core_adapter_path():
    """cue-core-adapter バイナリのパスを解決する。"""
    override = os.environ.get('DECISION_INBOX_CORE_ADAPTER')
    if override:
        return Path(override).expanduser()
    return ROOT / 'cue-core-adapter'


def _reject_adapter_json_constant(value):
    raise ValueError(f'non-standard JSON constant: {value}')


def _parse_adapter_finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f'non-finite JSON float: {token}')
    return value


def _reject_adapter_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key: {key!r}')
        result[key] = value
    return result


def _write_stdin_pipe(stream, data, state):
    try:
        view = memoryview(data)
        offset = 0
        while offset < len(data):
            written = stream.write(view[offset:offset + 65536])
            if written is None:
                written = len(view[offset:offset + 65536])
            offset += written
        stream.flush()
    except (BrokenPipeError, OSError, ValueError) as error:
        state['error'] = error
    finally:
        with suppress(OSError, ValueError):
            stream.close()


def _adapter_require_dict(val, ctx):
    if not isinstance(val, dict):
        raise CoreAdapterError(f'{ctx}: expected object')
    return val


def _adapter_require_list(val, ctx):
    if not isinstance(val, list):
        raise CoreAdapterError(f'{ctx}: expected list')
    return val


def _adapter_require_str(val, ctx):
    if not isinstance(val, str):
        raise CoreAdapterError(f'{ctx}: expected string')
    return val


def _adapter_require_bool(val, ctx):
    if not isinstance(val, bool):
        raise CoreAdapterError(f'{ctx}: expected bool')
    return val


SQLITE_INT64_MIN = -(1 << 63)
SQLITE_INT64_MAX = (1 << 63) - 1


def _adapter_require_int(val, ctx, *, min_value=None, max_value=None):
    if isinstance(val, bool) or not isinstance(val, int):
        raise CoreAdapterError(f'{ctx}: expected int')
    if min_value is not None and val < min_value:
        raise CoreAdapterError(f'{ctx}: expected int >= {min_value}')
    if max_value is not None and val > max_value:
        raise CoreAdapterError(f'{ctx}: expected int <= {max_value}')
    return val


def _adapter_require_key(mapping, key, ctx):
    if key not in mapping:
        raise CoreAdapterError(f'{ctx}: missing required key {key!r}')
    return mapping[key]


def _adapter_require_num(val, ctx, *, min_value=None, exclusive_min=None):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise CoreAdapterError(f'{ctx}: expected finite number')
    try:
        fval = float(val)
    except OverflowError as error:
        raise CoreAdapterError(f'{ctx}: expected finite number') from error
    if not math.isfinite(fval):
        raise CoreAdapterError(f'{ctx}: expected finite number')
    if min_value is not None and fval < min_value:
        raise CoreAdapterError(f'{ctx}: expected number >= {min_value}')
    if exclusive_min is not None and fval <= exclusive_min:
        raise CoreAdapterError(f'{ctx}: expected number > {exclusive_min}')
    return fval


def _require_new_task_needs_wake(val, ctx):
    needs_wake = _adapter_require_int(val, ctx, min_value=0, max_value=SQLITE_INT64_MAX)
    if needs_wake != 1:
        raise CoreAdapterError(f'{ctx}: expected 1, got {needs_wake}')
    return needs_wake


def _adapter_validate_core_engine(ce_val):
    _adapter_require_dict(ce_val, 'validate_config.core_engine')
    if set(ce_val.keys()) != set(CORE_ENGINE_KEYS):
        raise CoreAdapterError('validate_config.core_engine: must contain exact 7 core keys')
    for key, val in ce_val.items():
        if not isinstance(val, str) or val not in ('python', 'rust'):
            raise CoreAdapterError(f'validate_config.core_engine.{key}: invalid engine {val!r}')
    return dict(ce_val)


def _adapter_validate_finalize_tick(
    resp,
    *,
    expect_tick_update,
    expected_tick_id=None,
    proposed_status=None,
    proposed_exit_code=None,
):
    valid_statuses = ('ok', 'aborted', 'config_error', 'failed')
    tu = _adapter_require_key(resp, 'tick_update', 'finalize_tick')
    tu_status = None
    if expect_tick_update:
        _adapter_require_dict(tu, 'finalize_tick.tick_update')
        tu_tick_id = _adapter_require_int(
            _adapter_require_key(tu, 'tick_id', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.tick_id',
            min_value=SQLITE_INT64_MIN,
            max_value=SQLITE_INT64_MAX,
        )
        if expected_tick_id is not None and tu_tick_id != expected_tick_id:
            raise CoreAdapterError(
                f'finalize_tick.tick_update.tick_id mismatch: expected {expected_tick_id}, got {tu_tick_id}'
            )
        _adapter_require_str(
            _adapter_require_key(tu, 'finished_at', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.finished_at',
        )
        tu_status = _adapter_require_str(
            _adapter_require_key(tu, 'status', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.status',
        )
        if tu_status not in valid_statuses:
            raise CoreAdapterError(f'finalize_tick.tick_update.status: invalid {tu_status!r}')
        _adapter_require_int(
            _adapter_require_key(tu, 'wake_failed', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.wake_failed',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        _adapter_require_int(
            _adapter_require_key(tu, 'unnotified_tasks', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.unnotified_tasks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        deferred = _adapter_require_key(tu, 'checks_deferred', 'finalize_tick.tick_update')
        if deferred is not None:
            _adapter_require_int(
                deferred,
                'finalize_tick.tick_update.checks_deferred',
                min_value=0,
                max_value=SQLITE_INT64_MAX,
            )
    elif tu is not None:
        raise CoreAdapterError('finalize_tick.tick_update: expected null on db_error')

    rb = _adapter_require_dict(
        _adapter_require_key(resp, 'result_body', 'finalize_tick'),
        'finalize_tick.result_body',
    )
    rb_tick_id = _adapter_require_int(
        _adapter_require_key(rb, 'tick_id', 'finalize_tick.result_body'),
        'finalize_tick.result_body.tick_id',
        min_value=SQLITE_INT64_MIN,
        max_value=SQLITE_INT64_MAX,
    )
    if expected_tick_id is not None and rb_tick_id != expected_tick_id:
        raise CoreAdapterError(
            f'finalize_tick.result_body.tick_id mismatch: expected {expected_tick_id}, got {rb_tick_id}'
        )
    rb_status = _adapter_require_str(
        _adapter_require_key(rb, 'status', 'finalize_tick.result_body'),
        'finalize_tick.result_body.status',
    )
    if rb_status not in valid_statuses:
        raise CoreAdapterError(f'finalize_tick.result_body.status: invalid {rb_status!r}')
    _adapter_require_str(
        _adapter_require_key(rb, 'started_at', 'finalize_tick.result_body'),
        'finalize_tick.result_body.started_at',
    )
    _adapter_require_str(
        _adapter_require_key(rb, 'finished_at', 'finalize_tick.result_body'),
        'finalize_tick.result_body.finished_at',
    )
    _adapter_require_int(
        _adapter_require_key(rb, 'wake_failed', 'finalize_tick.result_body'),
        'finalize_tick.result_body.wake_failed',
        min_value=0,
        max_value=SQLITE_INT64_MAX,
    )
    rb_unnotified = _adapter_require_key(rb, 'unnotified_tasks', 'finalize_tick.result_body')
    if expect_tick_update:
        _adapter_require_int(
            rb_unnotified,
            'finalize_tick.result_body.unnotified_tasks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
    elif rb_unnotified is not None:
        _adapter_require_int(
            rb_unnotified,
            'finalize_tick.result_body.unnotified_tasks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
    rb_deferred = _adapter_require_key(rb, 'checks_deferred', 'finalize_tick.result_body')
    if rb_deferred is not None:
        _adapter_require_int(
            rb_deferred,
            'finalize_tick.result_body.checks_deferred',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
    if rb.get('error') is not None:
        _adapter_require_str(rb.get('error'), 'finalize_tick.result_body.error')

    ec = _adapter_require_int(_adapter_require_key(resp, 'exit_code', 'finalize_tick'), 'finalize_tick.exit_code')
    if ec not in (0, 1):
        raise CoreAdapterError(f'finalize_tick.exit_code: invalid {ec!r}')
    _adapter_require_bool(
        _adapter_require_key(resp, 'end_wake_truncated', 'finalize_tick'),
        'finalize_tick.end_wake_truncated',
    )
    otel_obj = _adapter_require_dict(_adapter_require_key(resp, 'otel', 'finalize_tick'), 'finalize_tick.otel')
    otel_st = _adapter_require_str(_adapter_require_key(otel_obj, 'status', 'finalize_tick.otel'), 'finalize_tick.otel.status')
    if otel_st not in valid_statuses:
        raise CoreAdapterError(f'finalize_tick.otel.status: invalid {otel_st!r}')
    _adapter_require_num(
        _adapter_require_key(otel_obj, 'duration_sec', 'finalize_tick.otel'),
        'finalize_tick.otel.duration_sec',
        min_value=0.0,
    )

    if expect_tick_update and (tu_status != rb_status or otel_st != rb_status):
        raise CoreAdapterError(
            f'finalize_tick status mismatch: tick_update={tu_status!r}, result_body={rb_status!r}, otel={otel_st!r}'
        )
    if not expect_tick_update and otel_st != rb_status:
        raise CoreAdapterError(
            f'finalize_tick status mismatch: result_body={rb_status!r}, otel={otel_st!r}'
        )
    expected_ec = 0 if rb_status in ('ok', 'aborted') else 1
    if ec != expected_ec:
        raise CoreAdapterError(
            f'finalize_tick exit_code mismatch: status={rb_status!r}, exit_code={ec!r}'
        )
    if expect_tick_update:
        if proposed_status is not None and rb_status != proposed_status:
            raise CoreAdapterError(
                f'finalize_tick status mismatch: expected proposed_status={proposed_status!r}, got {rb_status!r}'
            )
        if proposed_exit_code is not None and ec != proposed_exit_code:
            raise CoreAdapterError(
                f'finalize_tick exit_code mismatch: expected proposed_exit_code={proposed_exit_code!r}, got {ec!r}'
            )
    else:
        if rb_status in ('ok', 'aborted') or ec == 0:
            raise CoreAdapterError(
                f'finalize_tick status mismatch: cannot report {rb_status!r} / exit_code={ec!r} on db_error'
            )
        if proposed_status is not None:
            expected_db_err_status = 'config_error' if proposed_status == 'config_error' else 'failed'
            if rb_status != expected_db_err_status:
                raise CoreAdapterError(
                    f'finalize_tick db_error status mismatch: expected {expected_db_err_status!r}, got {rb_status!r}'
                )


def _invoke_core_adapter(payload, *, op=None, timeout=CHECK_ADAPTER_TIMEOUT_SEC):
    """cue-core-adapter を有界なプロセス寿命と出力上限で起動し、JSON 1 件をやり取りする。"""
    if timeout is None:
        timeout_val = CHECK_ADAPTER_TIMEOUT_SEC
    else:
        timeout_f = float(timeout)
        if not math.isfinite(timeout_f):
            raise CoreAdapterError(f'core adapter invalid timeout ({timeout_f!r})')
        if timeout_f <= 0.0:
            raise CoreAdapterTimeoutError(f'core adapter budget exhausted before launch ({timeout_f:.3f}s)')
        timeout_val = min(CHECK_ADAPTER_TIMEOUT_SEC, timeout_f)

    real_deadline = time.monotonic() + timeout_val

    try:
        payload_bytes = json.dumps(
            payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False,
        ).encode('utf-8')
    except (TypeError, ValueError) as error:
        raise CoreAdapterError(f'failed to encode core adapter request: {error}') from error

    if time.monotonic() >= real_deadline:
        raise CoreAdapterTimeoutError(f'core adapter budget exhausted before launch ({timeout_val:.3f}s)')

    adapter_path = resolve_core_adapter_path()
    try:
        process = subprocess.Popen(
            [str(adapter_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        raise CoreAdapterError(f'failed to launch core adapter {adapter_path}: {error}') from error

    in_state = {'error': None}
    out_state = {'chunks': [], 'eof': False, 'error': False}
    err_state = {'chunks': [], 'eof': False, 'error': False}
    in_thread = None
    out_thread = None
    err_thread = None

    cleanup_reserve = min(0.5, timeout_val * 0.35)
    wait_deadline = max(time.monotonic(), real_deadline - cleanup_reserve)

    def _cleanup_adapter_group(grace, *, deadline=None):
        dl = real_deadline if deadline is None else deadline
        rem_total = max(0.0, dl - time.monotonic())
        tail_reserve = min(CHECK_DRAIN_JOIN_SEC, rem_total * 0.25)
        _terminate_process_group(
            process,
            grace,
            kill_wait_sec=CHECK_KILL_WAIT_SEC,
            deadline=dl,
            tail_reserve_sec=tail_reserve,
            mono_fn=time.monotonic,
        )
        for thread, stream in ((out_thread, process.stdout), (err_thread, process.stderr), (in_thread, process.stdin)):
            if thread is not None and thread.is_alive():
                rem_t = max(0.0, dl - time.monotonic())
                if rem_t > 0:
                    thread.join(timeout=rem_t)
            # スレッドがまだ生きている間に stream を close しない
            if (thread is None or not thread.is_alive()) and stream is not None and not getattr(stream, 'closed', False):
                with suppress(OSError, ValueError):
                    stream.close()

    try:
        in_thread = threading.Thread(target=_write_stdin_pipe, args=(process.stdin, payload_bytes, in_state), daemon=True)
        out_thread = threading.Thread(target=_drain_pipe, args=(process.stdout, CHECK_ADAPTER_STDOUT_LIMIT + 1, out_state), daemon=True)
        err_thread = threading.Thread(target=_drain_pipe, args=(process.stderr, CHECK_ADAPTER_STDERR_LIMIT, err_state), daemon=True)
        in_thread.start()
        out_thread.start()
        err_thread.start()
        wait_rem = max(0.0, wait_deadline - time.monotonic())
        try:
            process.wait(timeout=wait_rem)
        except subprocess.TimeoutExpired as error:
            _cleanup_adapter_group(0.5)
            raise CoreAdapterTimeoutError(f'core adapter timed out after {timeout_val:.2f}s') from error

        join_now = time.monotonic()
        join_deadline = min(
            join_now + CHECK_DRAIN_JOIN_SEC,
            max(real_deadline, join_now + CHECK_ADAPTER_DRAIN_GRACE_SEC),
        )
        for thread in (out_thread, err_thread, in_thread):
            if not thread.is_alive():
                continue
            rem_join = join_deadline - time.monotonic()
            if rem_join <= 0:
                break
            thread.join(timeout=rem_join)
        if out_thread.is_alive() or err_thread.is_alive() or in_thread.is_alive():
            _cleanup_adapter_group(0.2)
            raise CoreAdapterError('core adapter kept stdin/stdout/stderr open after process exit')
        if _pgid_alive(process.pid):
            _cleanup_adapter_group(0.2)
    except CoreAdapterError:
        raise
    except BaseException:
        _cleanup_adapter_group(
            CHECK_INTERRUPT_KILL_GRACE_SEC,
            deadline=min(
                real_deadline,
                time.monotonic() + CHECK_INTERRUPT_KILL_GRACE_SEC + CHECK_KILL_WAIT_SEC + CHECK_DRAIN_JOIN_SEC,
            ),
        )
        raise

    raw_stdout = b''.join(out_state['chunks'])
    raw_stderr = b''.join(err_state['chunks'])
    if out_state['error'] or not out_state['eof']:
        raise CoreAdapterError('failed to read complete stdout from core adapter')
    if len(raw_stdout) > CHECK_ADAPTER_STDOUT_LIMIT:
        raise CoreAdapterError('core adapter stdout exceeded size limit')
    if process.returncode != 0:
        detail = raw_stderr.decode('utf-8', errors='replace').strip()
        raise CoreAdapterError(f'core adapter exited with code {process.returncode}: {detail or "no stderr"}')

    try:
        stdout_text = raw_stdout.decode('utf-8')
        parsed = json.loads(
            stdout_text,
            parse_constant=_reject_adapter_json_constant,
            parse_float=_parse_adapter_finite_float,
            object_pairs_hook=_reject_adapter_duplicate_keys,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise CoreAdapterError(f'core adapter returned invalid JSON: {error}') from error

    if not isinstance(parsed, dict):
        raise CoreAdapterError('core adapter response must be a JSON object')

    if op is not None:
        if parsed.get('ok') is not True:
            err_obj = parsed.get('error')
            if isinstance(err_obj, dict):
                msg = f"{err_obj.get('code', 'error')}: {err_obj.get('message', '')}"
            else:
                msg = repr(parsed)
            raise CoreAdapterError(f'core adapter {op} failed: {msg}')
        if parsed.get('op') != op:
            raise CoreAdapterError(f'core adapter op mismatch: expected {op!r}, got {parsed.get("op")!r}')
    else:
        if parsed.get('ok') is False or not isinstance(parsed.get('outcome'), str):
            raise CoreAdapterError(f'core adapter difftest run case failed: {parsed!r}')
    return parsed


def _run_git_checked(args, cwd, deadline, mono_fn):
    remaining = deadline - mono_fn()
    if remaining <= 0:
        raise CheckConfigError('git checkout 検査が 5 秒の上限を超過しました')
    rc, out, err, timed_out = _run_subprocess_bounded(['git', '-C', str(cwd), *args], timeout=remaining, kill_grace=0.5)
    if timed_out or mono_fn() > deadline:
        raise CheckConfigError('git checkout 検査が 5 秒の上限を超過しました')
    if rc != 0:
        detail = err.decode('utf-8', errors='replace').strip()
        raise CheckConfigError(f'git checkout 検査に失敗しました: {detail or rc}')
    return out


def load_and_validate_checks_config(config_path, *, mono_fn=time.monotonic, git_timeout=CHECK_GIT_TIMEOUT_SEC, engine=None):
    """checkout の整合性 (main ブランチ・台帳以外の tracked clean・合計 5 秒上限) と全設定を検証する。"""
    path = Path(config_path).expanduser()
    if not path.is_file():
        raise CheckConfigError(f'checks.toml が見つかりません: {config_path}')
    config_dir = path.parent.resolve()
    git_deadline = mono_fn() + git_timeout
    top_out = os.fsdecode(_run_git_checked(['rev-parse', '--show-toplevel'], config_dir, git_deadline, mono_fn)).strip()
    if not top_out:
        raise CheckConfigError('checks.toml のディレクトリが git リポジトリではありません')
    checkout_root = os.path.realpath(top_out)
    real_config = os.path.realpath(path)
    try:
        if os.path.commonpath([checkout_root, real_config]) != checkout_root:
            raise CheckConfigError('checks.toml の実体が checkout 配下にありません')
    except ValueError:
        raise CheckConfigError('checks.toml の実体が checkout 配下にありません') from None

    branch = os.fsdecode(_run_git_checked(['symbolic-ref', '--quiet', '--short', 'HEAD'], checkout_root, git_deadline, mono_fn)).strip()
    if branch != 'main':
        raise CheckConfigError(f'checkout のブランチが main ではありません: {branch or "(detached)"}')

    status = _run_git_checked(
        ['status', '--porcelain=v2', '-z', '--untracked-files=no', '--no-renames', '--no-show-stash'],
        checkout_root, git_deadline, mono_fn,
    )
    dirty_error = 'checkout の tracked ファイルに未コミットの変更があります'
    records = status.split(b'\0')
    if records.pop():
        raise CheckConfigError(dirty_error)

    def file_identity(path):
        try:
            info = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            raise CheckConfigError(dirty_error) from None
        return info.st_dev, info.st_ino

    dirty_ledger_files = set()
    for record in records:
        fields = record.split(b' ', 8)
        if len(fields) != 9 or fields[0] != b'1' or any(mode not in (b'000000', b'100644') for mode in fields[3:6]):
            raise CheckConfigError(dirty_error)
        rel = fields[8]
        if not rel.startswith((b'handovers/', b'kanban/')) or not rel.endswith(b'.md'):
            raise CheckConfigError(dirty_error)
        ledger_path = os.path.join(checkout_root, os.fsdecode(rel))
        # ステージ済みの削除の跡にできた未追跡ファイルは status に現れない。
        try:
            info = os.lstat(ledger_path)
        except (FileNotFoundError, NotADirectoryError):
            if fields[5] == b'000000':
                continue
            raise CheckConfigError(dirty_error) from None
        except OSError:
            raise CheckConfigError(dirty_error) from None
        # core.filemode=false では Git のモードに実行権限の変更が現れない。
        if fields[5] != b'100644' or not stat.S_ISREG(info.st_mode) or os.access(ledger_path, os.X_OK):
            raise CheckConfigError(dirty_error)
        dirty_ledger_files.add((info.st_dev, info.st_ino))

    # 表記違いや別名を通じて同じ台帳ファイルを設定・コマンドとして使う場合も拒否する。
    if dirty_ledger_files and file_identity(real_config) in dirty_ledger_files:
        raise CheckConfigError(dirty_error)

    try:
        raw_text = _read_regular_text_nonblocking(path)
        parsed = tomllib.loads(raw_text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise CheckConfigError(f'checks.toml の読み込みに失敗しました: {error}') from None

    c1_engine = engine
    if c1_engine is None:
        if (
            isinstance(parsed, dict)
            and isinstance(parsed.get('core_engine'), dict)
            and parsed['core_engine'].get('c1') == 'rust'
        ):
            c1_engine = 'rust'
        else:
            c1_engine = 'python'
    else:
        _validate_core_engine_arg(c1_engine)

    if c1_engine == 'rust':
        resolved_commands = {}
        if isinstance(parsed, dict) and isinstance(parsed.get('checks'), list):
            for entry in parsed['checks']:
                if not isinstance(entry, dict):
                    continue
                cmd_raw = entry.get('command')
                cmd_path = None
                if isinstance(cmd_raw, str):
                    if cmd_raw.strip() and '\x00' not in cmd_raw:
                        cmd_path = cmd_raw
                elif (
                    isinstance(cmd_raw, list)
                    and cmd_raw
                    and all(isinstance(part, str) and '\x00' not in part for part in cmd_raw)
                ):
                    if cmd_raw[0].strip():
                        cmd_path = cmd_raw[0]
                if cmd_path is not None and cmd_path not in resolved_commands:
                    candidate = Path(cmd_path) if os.path.isabs(cmd_path) else (config_dir / cmd_path)
                    real_cmd = os.path.realpath(candidate)
                    if dirty_ledger_files and file_identity(real_cmd) in dirty_ledger_files:
                        raise CheckConfigError(dirty_error)
                    resolved_commands[cmd_path] = {
                        'real_path': real_cmd,
                        'is_file': os.path.isfile(real_cmd),
                    }
        try:
            json.dumps(
                parsed,
                ensure_ascii=False,
                separators=(',', ':'),
                allow_nan=False,
            ).encode('utf-8')
        except (TypeError, ValueError, RecursionError) as error:
            raise CheckConfigError(
                f'checks.toml に JSON で表現できない設定値が含まれています: {error}'
            ) from None
        resp = _invoke_core_adapter(
            {
                'op': 'validate_config',
                'config': parsed,
                'command_context': {
                    'checkout_root': checkout_root,
                    'resolved_commands': resolved_commands,
                },
            },
            op='validate_config',
        )
        valid_flag = _adapter_require_bool(resp.get('valid'), 'validate_config.valid')
        if valid_flag is False:
            err_obj = resp.get('error')
            err_msg = (
                err_obj.get('message')
                if isinstance(err_obj, dict) and isinstance(err_obj.get('message'), str)
                else None
            )
            raise CheckConfigError(err_msg or 'checks.toml の検証に失敗しました')
        checks_val = _adapter_require_list(resp.get('checks'), 'validate_config.checks')
        for idx, item in enumerate(checks_val):
            _adapter_require_dict(item, f'validate_config.checks[{idx}]')
            _adapter_require_str(item.get('name'), f'validate_config.checks[{idx}].name')
            _adapter_require_num(item.get('interval'), f'validate_config.checks[{idx}].interval', exclusive_min=0.0)
            _adapter_require_str(item.get('command'), f'validate_config.checks[{idx}].command')
            _adapter_require_str(item.get('command_identity'), f'validate_config.checks[{idx}].command_identity')
            argv_val = _adapter_require_list(item.get('argv'), f'validate_config.checks[{idx}].argv')
            for arg_i, arg in enumerate(argv_val):
                _adapter_require_str(arg, f'validate_config.checks[{idx}].argv[{arg_i}]')
            _adapter_require_num(item.get('timeout'), f'validate_config.checks[{idx}].timeout', exclusive_min=0.0)
            _adapter_require_str(item.get('skill'), f'validate_config.checks[{idx}].skill')
            env_dict = _adapter_require_dict(item.get('env'), f'validate_config.checks[{idx}].env')
            for env_k, env_v in env_dict.items():
                _adapter_require_str(env_k, f'validate_config.checks[{idx}].env key')
                _adapter_require_str(env_v, f'validate_config.checks[{idx}].env[{env_k!r}]')
            _adapter_require_int(item.get('fault_threshold'), f'validate_config.checks[{idx}].fault_threshold', min_value=1, max_value=SQLITE_INT64_MAX)
            _adapter_require_bool(item.get('enabled'), f'validate_config.checks[{idx}].enabled')
            _adapter_require_int(item.get('toml_order'), f'validate_config.checks[{idx}].toml_order', min_value=0, max_value=SQLITE_INT64_MAX)
        stag_val = _adapter_require_dict(resp.get('task_stagnation'), 'validate_config.task_stagnation')
        _adapter_require_bool(stag_val.get('enabled'), 'validate_config.task_stagnation.enabled')
        _adapter_require_int(stag_val.get('threshold_seconds'), 'validate_config.task_stagnation.threshold_seconds', min_value=1, max_value=SQLITE_INT64_MAX)
        _adapter_require_int(stag_val.get('active_threshold_seconds'), 'validate_config.task_stagnation.active_threshold_seconds', min_value=1, max_value=SQLITE_INT64_MAX)
        _adapter_require_int(stag_val.get('renotify_seconds'), 'validate_config.task_stagnation.renotify_seconds', min_value=1, max_value=SQLITE_INT64_MAX)
        ce_val = _adapter_validate_core_engine(resp.get('core_engine'))

        return checkout_root, config_dir, checks_val, stag_val, ce_val

    if not isinstance(parsed, dict):
        raise CheckConfigError('checks.toml の最上位はテーブルである必要があります')
    unknown_top = set(parsed) - {'checks', 'task_stagnation', 'core_engine'}
    if unknown_top:
        raise CheckConfigError(f'checks.toml に未知の最上位キーがあります: {", ".join(sorted(unknown_top))}')
    raw_checks = parsed.get('checks')
    if not isinstance(raw_checks, list):
        raise CheckConfigError('checks.toml には [[checks]] 配列が必要です')
    stagnation_cfg = parse_task_stagnation_config(parsed.get('task_stagnation'))
    core_engine_cfg = parse_core_engine_config(parsed.get('core_engine'))

    validated = []
    seen_names = set()
    for index, entry in enumerate(raw_checks):
        if not isinstance(entry, dict):
            raise CheckConfigError(f'checks[{index}] はテーブルである必要があります')
        unknown_keys = set(entry) - CHECK_ALLOWED_KEYS
        if unknown_keys:
            raise CheckConfigError(f'checks[{index}] に未知の項目があります: {", ".join(sorted(unknown_keys))}')

        name = entry.get('name')
        if not _is_valid_config_text(name):
            raise CheckConfigError(_config_text_error(f'checks[{index}].name', name))
        if name in seen_names:
            raise CheckConfigError(f'checks.toml 内で name が重複しています: {name}')
        seen_names.add(name)

        timeout = entry.get('timeout')
        try:
            timeout_val = None if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) else float(timeout)
        except OverflowError:
            timeout_val = None
        if timeout_val is None or not math.isfinite(timeout_val) or not (0 < timeout_val <= CHECK_MAX_TIMEOUT_SEC):
            raise CheckConfigError(f'check {name!r} の timeout は 0 < timeout <= {int(CHECK_MAX_TIMEOUT_SEC)} である必要があります')

        interval = entry.get('interval')
        try:
            interval_val = None if isinstance(interval, bool) or not isinstance(interval, (int, float)) else float(interval)
        except OverflowError:
            interval_val = None
        if interval_val is None or not math.isfinite(interval_val) or interval_val <= 0:
            raise CheckConfigError(f'check {name!r} の interval は正の数である必要があります')

        fault_threshold = entry.get('fault_threshold', 3)
        if isinstance(fault_threshold, bool) or not isinstance(fault_threshold, int) or not (1 <= fault_threshold <= CHECK_MAX_FAULT_THRESHOLD):
            raise CheckConfigError(
                f'check {name!r} の fault_threshold は 1 以上 {CHECK_MAX_FAULT_THRESHOLD} 以下の整数である必要があります'
            )

        skill = entry.get('skill')
        if not _is_valid_config_text(skill):
            raise CheckConfigError(_config_text_error(f'check {name!r} の skill', skill))

        enabled = entry.get('enabled', True)
        if not isinstance(enabled, bool):
            raise CheckConfigError(f'check {name!r} の enabled は真偽値である必要があります')

        env_raw = entry.get('env', {})
        if not isinstance(env_raw, dict):
            raise CheckConfigError(f'check {name!r} の env はテーブルである必要があります')
        env_clean = {}
        for env_key, env_val in env_raw.items():
            if (
                not isinstance(env_key, str) or not env_key or '\x00' in env_key or '=' in env_key or _has_surrogate(env_key)
                or not isinstance(env_val, str) or '\x00' in env_val or _has_surrogate(env_val)
            ):
                raise CheckConfigError(f'check {name!r} の env は有効なキーと文字列の組である必要があります')
            env_clean[env_key] = env_val

        command_raw = entry.get('command')
        if isinstance(command_raw, str):
            if not command_raw.strip() or '\x00' in command_raw:
                raise CheckConfigError(f'check {name!r} の command が不正です')
            cmd_path = command_raw
            cmd_args = []
        elif isinstance(command_raw, list) and command_raw and all(isinstance(part, str) and '\x00' not in part for part in command_raw):
            if not command_raw[0].strip():
                raise CheckConfigError(f'check {name!r} の command[0] が空です')
            cmd_path = command_raw[0]
            cmd_args = command_raw[1:]
        else:
            raise CheckConfigError(f'check {name!r} の command はパス文字列または非空の文字列配列である必要があります')

        candidate = Path(cmd_path) if os.path.isabs(cmd_path) else (config_dir / cmd_path)
        real_cmd = os.path.realpath(candidate)
        try:
            inside = os.path.commonpath([checkout_root, real_cmd]) == checkout_root and real_cmd != checkout_root
        except ValueError:
            inside = False
        if not inside:
            raise CheckConfigError(f'check {name!r} の command は checkout 配下を指す必要があります: {cmd_path}')
        if dirty_ledger_files and file_identity(real_cmd) in dirty_ledger_files:
            raise CheckConfigError(dirty_error)
        if not os.path.isfile(real_cmd):
            raise CheckConfigError(f'check {name!r} の command ファイルが見つかりません: {cmd_path}')

        resolved_argv = [real_cmd, *cmd_args]
        # 文字列形 ('["probe"]') と配列形 (["probe"]) が衝突しないよう、配列 JSON として一意に表現する
        canonical_cmd = json.dumps([cmd_path, *cmd_args], ensure_ascii=False)
        command_identity = json.dumps(resolved_argv, ensure_ascii=False)

        validated.append({
            'name': name,
            'interval': interval_val,
            'command': canonical_cmd,
            'command_identity': command_identity,
            'argv': resolved_argv,
            'timeout': timeout_val,
            'skill': skill,
            'env': env_clean,
            'fault_threshold': fault_threshold,
            'enabled': enabled,
            'toml_order': index,
        })

    return checkout_root, config_dir, validated, stagnation_cfg, core_engine_cfg


_STAGNATION_IDS_HASH_DOMAIN = b'cue-stagnation-ids-v1\n'


def _sanitize_stagnation_value(value):
    return value.replace('\x00', '').replace('\r', '').replace('\n', '')


def _is_listable_stagnation_id(task_id):
    return (
        bool(task_id)
        and ('\x00' not in task_id)
        and ('\r' not in task_id)
        and ('\n' not in task_id)
    )


def _stagnated_ids_sha256(stagnated_ids):
    hasher = hashlib.sha256()
    hasher.update(_STAGNATION_IDS_HASH_DOMAIN)
    for tid in sorted(set(stagnated_ids)):
        encoded = tid.encode('utf-8')
        hasher.update(f'{len(encoded)}:'.encode('ascii'))
        hasher.update(encoded)
        hasher.update(b'\n')
    return hasher.hexdigest()


def _parse_positive_ascii_i64(val):
    if not val or not val.isascii() or not val.isdigit():
        return None
    n = int(val)
    if n < 1 or n > SQLITE_INT64_MAX:
        return None
    return n


def _is_lower_hex_64(val):
    return len(val) == 64 and all(('0' <= ch <= '9') or ('a' <= ch <= 'f') for ch in val)


def _parse_stagnation_notified_request(request_text):
    """直近 done 通知の request を '\\n' のみで分割して読み戻す (fail-closed)。

    戻り値は (ids_set, ids_sha256_or_none)、読めない・切り詰め・不正時は None。
    """
    if not isinstance(request_text, str) or not request_text:
        return None
    lines = request_text.split('\n')
    stagnated_ids = set()
    oldest_fallback = None
    saw_oldest_task_id = False
    ids_sha256 = None
    stagnated_count = None
    open_tasks = None

    saw_stagnated_id = False
    saw_ids_sha256 = False
    saw_stagnated_count = False
    saw_open_tasks = False
    saw_todo_check_tasks = False

    for idx, line in enumerate(lines):
        if saw_open_tasks:
            if line:
                return None
            continue
        if line.startswith('stagnated_task_id='):
            saw_stagnated_id = True
            val = line[len('stagnated_task_id='):]
            if (
                not val
                or '\r' in val
                or '\x00' in val
                or saw_ids_sha256
                or saw_stagnated_count
            ):
                return None
            stagnated_ids.add(val)
        elif line.startswith('stagnated_ids_sha256='):
            val = line[len('stagnated_ids_sha256='):]
            if saw_ids_sha256 or saw_stagnated_count or not _is_lower_hex_64(val):
                return None
            saw_ids_sha256 = True
            ids_sha256 = val
        elif line.startswith('stagnated_count='):
            if saw_stagnated_count:
                return None
            saw_stagnated_count = True
            stagnated_count = _parse_positive_ascii_i64(line[len('stagnated_count='):])
            if stagnated_count is None:
                return None
        elif line.startswith('open_tasks='):
            if not saw_stagnated_count:
                return None
            saw_open_tasks = True
            open_tasks = _parse_positive_ascii_i64(line[len('open_tasks='):])
            if open_tasks is None:
                return None
        elif line.startswith('oldest_task_id='):
            if not saw_oldest_task_id:
                saw_oldest_task_id = True
                val = line[len('oldest_task_id='):]
                if val and '\r' not in val and '\x00' not in val:
                    oldest_fallback = (val, idx)
        elif line.startswith('todo_check_tasks='):
            if _parse_positive_ascii_i64(line[len('todo_check_tasks='):]) is not None:
                saw_todo_check_tasks = True

    is_modern = saw_stagnated_id or saw_ids_sha256 or saw_stagnated_count or saw_open_tasks
    if is_modern:
        if stagnated_count is None or open_tasks is None:
            return None
        if open_tasks < stagnated_count:
            return None
        if ids_sha256 is None and not stagnated_ids:
            return None
        if len(stagnated_ids) > stagnated_count:
            return None
        return (stagnated_ids, ids_sha256)

    if oldest_fallback is not None:
        val, idx = oldest_fallback
        if idx + 1 >= len(lines):
            return None
        if len(request_text) >= TASK_LIMITS['request'] and not saw_todo_check_tasks:
            return None
        return ({val}, None)

    return None


def _extract_stagnation_notified_ids(request_text):
    """直近 done 通知の request から滞留 ID 集合を読む。読めない・切り詰め時は空集合 (fail-closed)。"""
    parsed = _parse_stagnation_notified_request(request_text)
    return parsed[0] if parsed is not None else set()


def _has_new_stagnated_id(stagnated_ids, prev_record):
    if prev_record is None:
        return True
    if not stagnated_ids:
        return False
    prev_ids, prev_hash = prev_record
    if prev_hash is not None and _stagnated_ids_sha256(stagnated_ids) == prev_hash:
        return False
    if prev_ids and all(tid in prev_ids for tid in stagnated_ids):
        return False
    return True


def _build_stagnation_request(
    threshold_seconds, oldest_task_id, oldest_created_at, age_seconds, stagnated_ids, open_tasks,
):
    """TASK_LIMITS['request'] 以内で末尾件数を必ず保持し、行の途中切り詰めを起こさない通知本文を構築する。"""
    limit = TASK_LIMITS['request']
    id_val = _sanitize_stagnation_value(oldest_task_id)
    ts_val = _sanitize_stagnation_value(oldest_created_at)
    age_val = _sanitize_stagnation_value(str(age_seconds))

    h0 = f'threshold_seconds={int(threshold_seconds)}'
    h1 = f'oldest_task_id={id_val}'
    h2 = f'oldest_created_at={ts_val}'
    h3 = f'age_seconds={age_val}'
    t_count = f'stagnated_count={len(stagnated_ids)}'
    t_open = f'open_tasks={int(open_tasks)}'

    if (
        len(stagnated_ids) <= CHECK_STAGNATION_MAX_LISTED
        and all(_is_listable_stagnation_id(tid) for tid in stagnated_ids)
    ):
        full_lines = [h0, h1, h2, h3]
        for tid in stagnated_ids:
            full_lines.append(f'stagnated_task_id={tid}')
        full_lines.append(t_count)
        full_lines.append(t_open)
        full_body = '\n'.join(full_lines)
        if len(full_body) <= limit:
            return full_body

    t_hash = f'stagnated_ids_sha256={_stagnated_ids_sha256(stagnated_ids)}'
    tail_str = f'{t_hash}\n{t_count}\n{t_open}'
    tail_chars = len(tail_str)

    header_str = f'{h0}\n{h1}\n{h2}\n{h3}'
    base_chars = len(header_str) + 1 + tail_chars

    if base_chars <= limit:
        budget = limit - base_chars
        listed_lines = []
        for tid in stagnated_ids[:CHECK_STAGNATION_MAX_LISTED]:
            if not _is_listable_stagnation_id(tid):
                continue
            line = f'stagnated_task_id={tid}'
            cost = 1 + len(line)
            if cost <= budget:
                listed_lines.append(line)
                budget -= cost
            else:
                break
        return '\n'.join([h0, h1, h2, h3, *listed_lines, t_hash, t_count, t_open])

    fixed_chars = (
        len(h0)
        + 1
        + len('oldest_task_id=')
        + 1
        + len('oldest_created_at=')
        + 1
        + len(h3)
        + 1
        + tail_chars
    )
    header_val_budget = max(0, limit - fixed_chars)
    ts_reserved = min(len(ts_val), 64, header_val_budget)
    id_keep = min(len(id_val), header_val_budget - ts_reserved)
    ts_keep = min(len(ts_val), header_val_budget - id_keep)

    raw = '\n'.join([
        h0,
        f'oldest_task_id={id_val[:id_keep]}',
        f'oldest_created_at={ts_val[:ts_keep]}',
        h3,
        t_hash,
        t_count,
        t_open,
    ])
    return raw[:limit]


def _build_stagnation_remaining(oldest_task_id, age_seconds, stagnated_count, open_tasks):
    id_val = _sanitize_stagnation_value(oldest_task_id)
    age_val = _sanitize_stagnation_value(str(age_seconds))
    return (
        f'oldest={id_val} age={age_val}s '
        f'stagnated={int(stagnated_count)} open={int(open_tasks)}'
    )[:TASK_LIMITS['remaining']]


def detect_task_stagnation(
    db_path, now_ts, config, *,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    deadline=None, mono_fn=time.monotonic, engine='python',
):
    """todo / doing / worker の未完了タスク全体 (人待ち・done・通知自身を除く) で閾値超過があれば滞留通知を 1 件だけ保つ。

    age 基準は updated_at を使わない: todo / worker は tasks.created_at、
    doing は tasks.claimed_at が非空なら claimed_at (空なら tasks.created_at)。
    候補は baseline 昇順・task_id 昇順で走査し、baseline が解釈不能な候補は読み飛ばして次候補へ進む。
    有効候補が 1 件以上あるのに全て解釈不能のときだけ none / invalid_created_at を返す。
    閾値は todo が threshold_seconds、doing / worker が active_threshold_seconds (未指定時は同値)。
    直近の done 通知に含まれていない新規滞留 ID が 1 件でもあれば renotify_seconds 内でも新規起票する。
    """
    _validate_core_engine_arg(engine)
    if not config['enabled']:
        return {'action': 'disabled'}
    threshold = int(config['threshold_seconds'])
    active_threshold = int(config.get('active_threshold_seconds', threshold))
    renotify_seconds = int(config.get('renotify_seconds', threshold))
    lane_placeholders = ', '.join('?' for _ in CHECK_STAGNATION_CANDIDATE_LANES)
    baseline_expr = "CASE WHEN t.lane = 'doing' AND t.claimed_at != '' THEN t.claimed_at ELSE t.created_at END"
    if engine == 'rust':
        now_iso = _iso_utc(float(now_ts))
        real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None
        with _check_db(db_path, busy_timeout_ms=busy_timeout_ms) as connection:
            connection.execute('BEGIN IMMEDIATE')
            candidates = [
                {
                    'task_id': row['task_id'],
                    'kind': row['kind'],
                    'lane': row['lane'],
                    'created_at': row['created_at'],
                    'updated_at': row['updated_at'],
                    'claimed_at': row['claimed_at'],
                    'is_stagnation_notice': bool(row['is_stagnation_notice']),
                }
                for row in connection.execute(
                    f'''SELECT t.id AS task_id,
                               COALESCE(ct.kind, '') AS kind,
                               t.lane,
                               t.created_at,
                               t.updated_at,
                               t.claimed_at,
                               CASE WHEN ct.kind = ? THEN 1 ELSE 0 END AS is_stagnation_notice
                        FROM tasks t
                        LEFT JOIN check_tasks ct ON ct.task_id = t.id
                        WHERE t.lane IN ({lane_placeholders})
                        ORDER BY {baseline_expr} ASC, t.id ASC''',
                    (CHECK_STAGNATION_KIND, *CHECK_STAGNATION_CANDIDATE_LANES),
                )
            ]
            open_row = connection.execute(
                '''SELECT t.id AS task_id, t.request, t.updated_at, ct.kind, t.lane
                   FROM check_tasks ct
                   JOIN tasks t ON t.id = ct.task_id
                   WHERE ct.kind = ? AND t.lane != 'done'
                   ORDER BY ct.created_at ASC, t.id ASC LIMIT 1''',
                (CHECK_STAGNATION_KIND,),
            ).fetchone()
            open_notice = (
                {
                    'task_id': open_row['task_id'],
                    'request': open_row['request'],
                    'kind': open_row['kind'],
                    'lane': open_row['lane'],
                }
                if open_row is not None
                else None
            )
            last_done = connection.execute(
                '''SELECT t.updated_at AS done_at, t.request AS request
                   FROM check_tasks ct
                   JOIN tasks t ON t.id = ct.task_id
                   WHERE ct.kind = ? AND t.lane = 'done'
                   ORDER BY t.updated_at DESC, t.id DESC
                   LIMIT 1''',
                (CHECK_STAGNATION_KIND,),
            ).fetchone()
            last_done_at = last_done['done_at'] if (last_done is not None and last_done['done_at']) else None
            last_done_request = last_done['request'] if last_done is not None else None

            adapter_timeout = CHECK_ADAPTER_TIMEOUT_SEC
            if deadline is not None:
                rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
                if rem <= 0:
                    raise CoreAdapterError('detect_stagnation deadline exceeded')
                adapter_timeout = min(CHECK_ADAPTER_TIMEOUT_SEC, rem)

            resp = _invoke_core_adapter(
                {
                    'op': 'detect_stagnation',
                    'config': {
                        'enabled': bool(config['enabled']),
                        'threshold_seconds': threshold,
                        'active_threshold_seconds': active_threshold,
                        'renotify_seconds': renotify_seconds,
                    },
                    'now_ts': float(now_ts),
                    'candidates': candidates,
                    'open_notice': open_notice,
                    'last_done_at': last_done_at,
                    'last_done_request': last_done_request,
                },
                op='detect_stagnation',
                timeout=adapter_timeout,
            )
            action = _adapter_require_str(resp.get('action'), 'detect_stagnation.action')
            if action == 'disabled':
                return {'action': 'disabled'}
            if action == 'none':
                reason = _adapter_require_str(resp.get('reason'), 'detect_stagnation.reason')
                out = {'action': 'none', 'reason': reason}
                if resp.get('oldest_task_id') is not None:
                    out['oldest_task_id'] = _adapter_require_str(resp.get('oldest_task_id'), 'detect_stagnation.oldest_task_id')
                return out
            if action == 'suppressed':
                return {
                    'action': 'suppressed',
                    'reason': _adapter_require_str(resp.get('reason'), 'detect_stagnation.reason'),
                    'last_done_at': _adapter_require_str(resp.get('last_done_at'), 'detect_stagnation.last_done_at'),
                    'oldest_task_id': _adapter_require_str(resp.get('oldest_task_id'), 'detect_stagnation.oldest_task_id'),
                }
            if action == 'updated':
                req_changed = _adapter_require_bool(resp.get('request_changed'), 'detect_stagnation.request_changed')
                task_id_upd = _adapter_require_str(resp.get('task_id'), 'detect_stagnation.task_id')
                oldest_id = _adapter_require_str(resp.get('oldest_task_id'), 'detect_stagnation.oldest_task_id')
                req_text = _adapter_require_str(resp.get('request'), 'detect_stagnation.request')
                if req_changed:
                    if open_row is None:
                        raise CoreAdapterError('detect_stagnation returned updated without open_notice')
                    connection.execute(
                        'UPDATE tasks SET request=?, updated_at=? WHERE id=?',
                        (req_text, timestamp_after(open_row['updated_at'], now_iso), task_id_upd),
                    )
                return {
                    'action': 'updated',
                    'task_id': task_id_upd,
                    'oldest_task_id': oldest_id,
                }
            if action == 'created':
                oldest_id = _adapter_require_str(resp.get('oldest_task_id'), 'detect_stagnation.oldest_task_id')
                task = _adapter_require_dict(resp.get('task'), 'detect_stagnation.task')
                title = _adapter_require_str(task.get('title'), 'detect_stagnation.task.title')
                request_txt = _adapter_require_str(task.get('request'), 'detect_stagnation.task.request')
                remaining_txt = _adapter_require_str(task.get('remaining'), 'detect_stagnation.task.remaining')
                lane = _adapter_require_str(task.get('lane'), 'detect_stagnation.task.lane')
                task_kind = _adapter_require_str(task.get('task_kind'), 'detect_stagnation.task.task_kind')
                done_when = _adapter_require_str(task.get('done_when'), 'detect_stagnation.task.done_when')
                check_name = _adapter_require_str(task.get('check_name'), 'detect_stagnation.task.check_name')
                kind = _adapter_require_str(task.get('kind'), 'detect_stagnation.task.kind')
                dedup_key = _adapter_require_str(task.get('dedup_key'), 'detect_stagnation.task.dedup_key')
                skill = _adapter_require_str(task.get('skill'), 'detect_stagnation.task.skill')
                needs_wake = _require_new_task_needs_wake(task.get('needs_wake'), 'detect_stagnation.task.needs_wake')
                task_id = uuid.uuid4().hex
                connection.execute(
                    '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                       VALUES(?, ?, ?, '', '', '', ?, ?, NULL, ?, ?, '', ?, ?)''',
                    (
                        task_id, title, request_txt, remaining_txt,
                        lane, now_iso, now_iso, task_kind, done_when,
                    ),
                )
                connection.execute(
                    '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                       VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, ?)''',
                    (
                        task_id, check_name, kind, dedup_key,
                        skill, needs_wake, now_iso,
                    ),
                )
                return {'action': 'created', 'task_id': task_id, 'oldest_task_id': oldest_id}
            raise CoreAdapterError(f'detect_stagnation returned unexpected action {action!r}')

    now_ts_f = float(now_ts)
    now_iso = _iso_utc(now_ts_f)
    with _check_db(db_path, busy_timeout_ms=busy_timeout_ms) as connection:
        connection.execute('BEGIN IMMEDIATE')
        rows = connection.execute(
            f'''SELECT t.id AS task_id,
                       COALESCE(ct.kind, '') AS kind,
                       t.lane,
                       t.created_at,
                       t.claimed_at,
                       {baseline_expr} AS baseline_at
                FROM tasks t
                LEFT JOIN check_tasks ct ON ct.task_id = t.id
                WHERE t.lane IN ({lane_placeholders}) AND COALESCE(ct.kind, '') != ?
                ORDER BY {baseline_expr} ASC, t.id ASC''',
            (*CHECK_STAGNATION_CANDIDATE_LANES, CHECK_STAGNATION_KIND),
        ).fetchall()
        if not rows:
            return {'action': 'none', 'reason': 'no_candidates'}

        first_parseable = None
        stagnated = []
        for row in rows:
            try:
                baseline_ts = _parse_iso_ts(row['baseline_at'])
            except (TypeError, ValueError, OverflowError):
                continue
            if first_parseable is None:
                first_parseable = row
            age = now_ts_f - baseline_ts
            lane_th = threshold if row['lane'] == 'todo' else active_threshold
            if age > lane_th:
                stagnated.append((row, age, lane_th))

        if first_parseable is None:
            return {'action': 'none', 'reason': 'invalid_created_at'}

        if not stagnated:
            return {'action': 'none', 'reason': 'within_threshold', 'oldest_task_id': first_parseable['task_id']}

        oldest, oldest_age, oldest_threshold = stagnated[0]
        stagnated_ids = [row['task_id'] for row, _, _ in stagnated]
        total = len(rows)
        age_str = str(int(oldest_age))
        # check 名やタスク題名は改行を含み得るため通知本文に載せない。固定文と ID・時刻・件数・ハッシュだけにする。
        request = _build_stagnation_request(
            oldest_threshold,
            oldest['task_id'],
            oldest['created_at'],
            age_str,
            stagnated_ids,
            total,
        )
        remaining = _build_stagnation_remaining(
            oldest['task_id'], age_str, len(stagnated_ids), total,
        )

        open_notice = connection.execute(
            '''SELECT t.id AS task_id, t.request, t.updated_at
               FROM check_tasks ct
               JOIN tasks t ON t.id = ct.task_id
               WHERE ct.kind = ? AND t.lane != 'done'
               ORDER BY ct.created_at ASC, t.id ASC LIMIT 1''',
            (CHECK_STAGNATION_KIND,),
        ).fetchone()
        if open_notice is not None:
            # 通知本文は detector が所有するが、remaining は処理者の進捗なので上書きしない。
            # updated_at は同時に別 writer が進めていても巻き戻さない。
            if open_notice['request'] != request:
                connection.execute(
                    'UPDATE tasks SET request=?, updated_at=? WHERE id=?',
                    (request, timestamp_after(open_notice['updated_at'], now_iso), open_notice['task_id']),
                )
            return {'action': 'updated', 'task_id': open_notice['task_id'], 'oldest_task_id': oldest['task_id']}

        # 再通知条件: 直近 done 通知の滞留 ID 集合 (無ければ oldest_task_id=) に含まれない
        # 新規滞留 ID が 1 件でもあれば renotify_seconds の間隔内でも起票する。
        # 既存集合に含まれるときだけ renotify_seconds 未満を抑止する。
        last_done = connection.execute(
            '''SELECT t.updated_at AS done_at, t.request AS request
               FROM check_tasks ct
               JOIN tasks t ON t.id = ct.task_id
               WHERE ct.kind = ? AND t.lane = 'done'
               ORDER BY t.updated_at DESC, t.id DESC
               LIMIT 1''',
            (CHECK_STAGNATION_KIND,),
        ).fetchone()
        if last_done is not None and last_done['done_at']:
            prev_record = _parse_stagnation_notified_request(last_done['request'])
            has_new = _has_new_stagnated_id(stagnated_ids, prev_record)
            if not has_new:
                try:
                    since_done = float(now_ts) - _parse_iso_ts(last_done['done_at'])
                except (TypeError, ValueError, OverflowError):
                    # done 時刻が読めないときは通知を落とさない側に倒す (起票する)
                    since_done = None
                if since_done is not None and since_done < renotify_seconds:
                    return {
                        'action': 'suppressed',
                        'reason': 'renotify_interval',
                        'last_done_at': last_done['done_at'],
                        'oldest_task_id': oldest['task_id'],
                    }

        task_id = uuid.uuid4().hex
        connection.execute(
            '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
               VALUES(?, ?, ?, '', '', '', ?, 'todo', NULL, ?, ?, '', 'monitor', ?)''',
            (task_id, CHECK_STAGNATION_TITLE, request, remaining, now_iso, now_iso, CHECK_STAGNATION_DONE_WHEN),
        )
        connection.execute(
            '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
               VALUES(?, ?, ?, '', '', 1, NULL, NULL, ?)''',
            (task_id, CHECK_STAGNATION_CHECK_NAME, CHECK_STAGNATION_KIND, now_iso),
        )
        return {'action': 'created', 'task_id': task_id, 'oldest_task_id': oldest['task_id']}


def sync_checks_mirror(
    db_path, checks_cfg, now_iso, *,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    deadline=None, mono_fn=time.monotonic, engine='python',
):
    """TOML 定義を checks テーブルへ鏡同期する。TOML に無い定義は無効化し履歴を残す。
    command 変更または無効化時のみ fault_count を 0 に戻す (env / timeout のみの変更では戻さない)。"""
    _validate_core_engine_arg(engine)
    real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None
    with _check_db(db_path, busy_timeout_ms=busy_timeout_ms) as connection:
        connection.execute('BEGIN IMMEDIATE')
        if engine == 'rust':
            existing_rows = [
                {
                    'name': row['name'],
                    'interval': row['interval'],
                    'command': row['command'],
                    'timeout': row['timeout'],
                    'skill': row['skill'],
                    'env': row['env'],
                    'fault_threshold': row['fault_threshold'],
                    'enabled': row['enabled'],
                    'toml_order': row['toml_order'],
                    'fault_count': row['fault_count'],
                    'prev_command': row['prev_command'],
                }
                for row in connection.execute('SELECT * FROM checks')
            ]
            adapter_timeout = CHECK_ADAPTER_TIMEOUT_SEC
            if deadline is not None:
                rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
                if rem <= 0:
                    raise CoreAdapterError('plan_mirror_sync deadline exceeded')
                adapter_timeout = min(CHECK_ADAPTER_TIMEOUT_SEC, rem)
            resp = _invoke_core_adapter(
                {
                    'op': 'plan_mirror_sync',
                    'existing': existing_rows,
                    'checks': checks_cfg,
                },
                op='plan_mirror_sync',
                timeout=adapter_timeout,
            )
            ops = _adapter_require_list(resp.get('ops'), 'plan_mirror_sync.ops')
            for idx, op in enumerate(ops):
                _adapter_require_dict(op, f'plan_mirror_sync.ops[{idx}]')
                action = _adapter_require_str(op.get('action'), f'plan_mirror_sync.ops[{idx}].action')
                name = _adapter_require_str(op.get('name'), f'plan_mirror_sync.ops[{idx}].name')
                if action == 'insert':
                    connection.execute(
                        '''INSERT INTO checks(
                               name, interval, command, timeout, skill, env, fault_threshold, enabled,
                               toml_order, last_started, last_actual_started_at, last_outcome,
                               fault_count, prev_command, updated_at)
                           VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?)''',
                        (
                            name,
                            _adapter_require_num(op.get('interval'), f'plan_mirror_sync.ops[{idx}].interval'),
                            _adapter_require_str(op.get('command'), f'plan_mirror_sync.ops[{idx}].command'),
                            _adapter_require_num(op.get('timeout'), f'plan_mirror_sync.ops[{idx}].timeout'),
                            _adapter_require_str(op.get('skill'), f'plan_mirror_sync.ops[{idx}].skill'),
                            _adapter_require_str(op.get('env'), f'plan_mirror_sync.ops[{idx}].env'),
                            _adapter_require_int(op.get('fault_threshold'), f'plan_mirror_sync.ops[{idx}].fault_threshold', min_value=1, max_value=SQLITE_INT64_MAX),
                            1 if _adapter_require_bool(op.get('enabled'), f'plan_mirror_sync.ops[{idx}].enabled') else 0,
                            _adapter_require_int(op.get('toml_order'), f'plan_mirror_sync.ops[{idx}].toml_order', min_value=0, max_value=SQLITE_INT64_MAX),
                            _adapter_require_int(op.get('fault_count'), f'plan_mirror_sync.ops[{idx}].fault_count', min_value=0, max_value=SQLITE_INT64_MAX),
                            _adapter_require_str(op.get('prev_command'), f'plan_mirror_sync.ops[{idx}].prev_command'),
                            now_iso,
                        ),
                    )
                elif action == 'update':
                    connection.execute(
                        '''UPDATE checks
                           SET interval=?, command=?, timeout=?, skill=?, env=?, fault_threshold=?,
                               enabled=?, toml_order=?, fault_count=?, prev_command=?, updated_at=?
                           WHERE name=?''',
                        (
                            _adapter_require_num(op.get('interval'), f'plan_mirror_sync.ops[{idx}].interval'),
                            _adapter_require_str(op.get('command'), f'plan_mirror_sync.ops[{idx}].command'),
                            _adapter_require_num(op.get('timeout'), f'plan_mirror_sync.ops[{idx}].timeout'),
                            _adapter_require_str(op.get('skill'), f'plan_mirror_sync.ops[{idx}].skill'),
                            _adapter_require_str(op.get('env'), f'plan_mirror_sync.ops[{idx}].env'),
                            _adapter_require_int(op.get('fault_threshold'), f'plan_mirror_sync.ops[{idx}].fault_threshold', min_value=1, max_value=SQLITE_INT64_MAX),
                            1 if _adapter_require_bool(op.get('enabled'), f'plan_mirror_sync.ops[{idx}].enabled') else 0,
                            _adapter_require_int(op.get('toml_order'), f'plan_mirror_sync.ops[{idx}].toml_order', min_value=0, max_value=SQLITE_INT64_MAX),
                            _adapter_require_int(op.get('fault_count'), f'plan_mirror_sync.ops[{idx}].fault_count', min_value=0, max_value=SQLITE_INT64_MAX),
                            _adapter_require_str(op.get('prev_command'), f'plan_mirror_sync.ops[{idx}].prev_command'),
                            now_iso, name,
                        ),
                    )
                elif action == 'disable':
                    connection.execute(
                        'UPDATE checks SET enabled=?, fault_count=?, updated_at=? WHERE name=?',
                        (
                            1 if _adapter_require_bool(op.get('enabled'), f'plan_mirror_sync.ops[{idx}].enabled') else 0,
                            _adapter_require_int(op.get('fault_count'), f'plan_mirror_sync.ops[{idx}].fault_count', min_value=0, max_value=SQLITE_INT64_MAX),
                            now_iso, name,
                        ),
                    )
                else:
                    raise CoreAdapterError(f'plan_mirror_sync returned unknown action {action!r}')
            return

        existing = {row['name']: dict(row) for row in connection.execute('SELECT * FROM checks')}
        seen = set()
        for item in checks_cfg:
            name = item['name']
            seen.add(name)
            env_json = json.dumps(item['env'], ensure_ascii=False, sort_keys=True)
            enabled_int = 1 if item['enabled'] else 0
            if name in existing:
                prev = existing[name]
                command_changed = prev['prev_command'] != item['command_identity']
                fault_count = 0 if (command_changed or not item['enabled']) else prev['fault_count']
                connection.execute(
                    '''UPDATE checks
                       SET interval=?, command=?, timeout=?, skill=?, env=?, fault_threshold=?,
                           enabled=?, toml_order=?, fault_count=?, prev_command=?, updated_at=?
                       WHERE name=?''',
                    (
                        item['interval'], item['command'], item['timeout'], item['skill'], env_json,
                        item['fault_threshold'], enabled_int, item['toml_order'], fault_count,
                        item['command_identity'], now_iso, name,
                    ),
                )
            else:
                connection.execute(
                    '''INSERT INTO checks(
                           name, interval, command, timeout, skill, env, fault_threshold, enabled,
                           toml_order, last_started, last_actual_started_at, last_outcome,
                           fault_count, prev_command, updated_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0, ?, ?)''',
                    (
                        name, item['interval'], item['command'], item['timeout'], item['skill'], env_json,
                        item['fault_threshold'], enabled_int, item['toml_order'], item['command_identity'], now_iso,
                    ),
                )
        for name in existing:
            if name not in seen:
                connection.execute(
                    'UPDATE checks SET enabled=0, fault_count=0, updated_at=? WHERE name=?',
                    (now_iso, name),
                )


def check_grace_seconds(interval):
    """proofs/CheckRunner.lean の grace(interval) = min(30, floor(interval / 10)) と一致する整数秒 grace を返す。"""
    return float(min(30, max(0, math.floor(float(interval) / 10.0))))


def check_due_info(row, tick_started_ts):
    """due 判定と優先群・巻き戻りフラグを返す: (is_due, priority_group, clock_anomaly, ls_ts, la_ts)。
    整数秒の時刻・interval に対して proofs/CheckRunner.lean の isDue / isClockAnomaly / dueBase と一致させる。"""
    last_started = row['last_started']
    last_actual = row['last_actual_started_at']
    last_outcome = row['last_outcome']
    ls_ts = _parse_iso_ts(last_started) if last_started is not None else None
    la_ts = _parse_iso_ts(last_actual) if last_actual is not None else None

    if ls_ts is None or la_ts is None or last_outcome is None:
        return True, 0, False, ls_ts, la_ts

    if ls_ts > tick_started_ts or la_ts > tick_started_ts:
        return True, 1, True, ls_ts, la_ts

    base_ts = ls_ts if last_outcome in CHECK_SUCCESS_OUTCOMES else la_ts
    grace = check_grace_seconds(row['interval'])
    due = tick_started_ts >= base_ts + float(row['interval']) - grace
    return due, 2, False, ls_ts, la_ts


def select_due_checks(db_path, checks_cfg, tick_started_ts, *, deadline=None, mono_fn=time.monotonic, engine='python'):
    """有効な check のうち tick_started_ts 時点で due なものを規定の実行順に並べて返す。"""
    _validate_core_engine_arg(engine)
    cfg_by_name = {item['name']: item for item in checks_cfg}
    with _check_db(db_path) as connection:
        rows = [dict(row) for row in connection.execute('SELECT * FROM checks WHERE enabled=1')]

    if engine == 'rust':
        real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None

        def _select_due_rem():
            return min(deadline - mono_fn(), real_deadline - time.monotonic())

        use_local_due = deadline is not None and _select_due_rem() <= 0
        collected = []
        seen_names = set()
        if not use_local_due:
            row_by_name = {row['name']: row for row in rows}
            adapter_checks = []
            for row in rows:
                cfg = cfg_by_name.get(row['name'])
                if cfg is None:
                    continue
                adapter_checks.append({
                    'name': row['name'],
                    'interval': row['interval'],
                    'last_started': row['last_started'],
                    'last_actual_started_at': row['last_actual_started_at'],
                    'last_outcome': row['last_outcome'],
                    'toml_order': int(row['toml_order']),
                    'enabled': bool(row['enabled']),
                    'toml_enabled': bool(cfg['enabled']),
                })

            def _json_byte_len(obj):
                try:
                    return len(
                        json.dumps(obj, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
                    )
                except (TypeError, ValueError) as error:
                    raise CoreAdapterError(f'failed to encode select_due request: {error}') from error

            tick_started_val = float(tick_started_ts)
            header_bytes = _json_byte_len({
                'op': 'select_due',
                'tick_started_ts': tick_started_val,
                'checks': [],
            })
            batches = []
            if not adapter_checks:
                batches.append([])
            else:
                cur_batch = []
                cur_bytes = header_bytes
                for item in adapter_checks:
                    item_bytes = _json_byte_len(item)
                    single_bytes = header_bytes + item_bytes
                    if single_bytes > CHECK_ADAPTER_STDIN_LIMIT:
                        if deadline is not None and _select_due_rem() <= 0:
                            use_local_due = True
                            break
                        raise CoreAdapterError(
                            f"select_due entry for check {item['name']!r} exceeds adapter stdin limit "
                            f'({single_bytes} > {CHECK_ADAPTER_STDIN_LIMIT} bytes)'
                        )
                    if single_bytes > CHECK_SELECT_DUE_MAX_BYTES:
                        if cur_batch:
                            batches.append(cur_batch)
                            cur_batch = []
                            cur_bytes = header_bytes
                        batches.append([item])
                        continue
                    needed = item_bytes if not cur_batch else item_bytes + 1
                    if cur_batch and cur_bytes + needed > CHECK_SELECT_DUE_MAX_BYTES:
                        batches.append(cur_batch)
                        cur_batch = [item]
                        cur_bytes = header_bytes + item_bytes
                    else:
                        cur_batch.append(item)
                        cur_bytes += needed
                if not use_local_due and cur_batch:
                    batches.append(cur_batch)

            for batch in ([] if use_local_due else batches):
                adapter_timeout = CHECK_ADAPTER_TIMEOUT_SEC
                if deadline is not None:
                    rem = _select_due_rem()
                    if rem <= 0:
                        use_local_due = True
                        break
                    adapter_timeout = min(CHECK_ADAPTER_TIMEOUT_SEC, rem)
                try:
                    resp = _invoke_core_adapter(
                        {
                            'op': 'select_due',
                            'tick_started_ts': tick_started_val,
                            'checks': batch,
                        },
                        op='select_due',
                        timeout=adapter_timeout,
                    )
                except CoreAdapterTimeoutError:
                    if deadline is not None and _select_due_rem() <= 0:
                        use_local_due = True
                        break
                    raise

                due_list = _adapter_require_list(resp.get('due'), 'select_due.due')
                batch_names = {c['name'] for c in batch}
                for idx, item in enumerate(due_list):
                    _adapter_require_dict(item, f'select_due.due[{idx}]')
                    name = _adapter_require_str(item.get('name'), f'select_due.due[{idx}].name')
                    clock_anomaly = _adapter_require_bool(item.get('clock_anomaly'), f'select_due.due[{idx}].clock_anomaly')
                    priority_group = _adapter_require_int(
                        item.get('priority_group'), f'select_due.due[{idx}].priority_group', min_value=0, max_value=2,
                    )
                    toml_order = _adapter_require_int(
                        item.get('toml_order'), f'select_due.due[{idx}].toml_order',
                        min_value=SQLITE_INT64_MIN, max_value=SQLITE_INT64_MAX,
                    )
                    ls_ts_raw = item.get('last_started_ts')
                    ls_ts = None if ls_ts_raw is None else _adapter_require_num(
                        ls_ts_raw, f'select_due.due[{idx}].last_started_ts',
                    )
                    la_ts_raw = item.get('last_actual_started_at_ts')
                    la_ts = None if la_ts_raw is None else _adapter_require_num(
                        la_ts_raw, f'select_due.due[{idx}].last_actual_started_at_ts',
                    )
                    if name not in row_by_name or name not in cfg_by_name or name not in batch_names:
                        raise CoreAdapterError(f'select_due returned unknown check name {name!r}')
                    if name in seen_names:
                        raise CoreAdapterError(f'select_due returned duplicate check name {name!r}')
                    seen_names.add(name)
                    row = row_by_name[name]
                    cfg = cfg_by_name[name]
                    ls_key = (0, 0.0) if ls_ts is None else (1, ls_ts)
                    la_key = (0, 0.0) if la_ts is None else (1, la_ts)
                    collected.append((
                        (priority_group, ls_key, la_key, toml_order),
                        {
                            **cfg,
                            'clock_anomaly': clock_anomaly,
                            'last_started': row['last_started'],
                            'last_actual_started_at': row['last_actual_started_at'],
                            'last_outcome': row['last_outcome'],
                            'fault_count': row['fault_count'],
                        },
                    ))
        if not use_local_due:
            collected.sort(key=lambda pair: pair[0])
            return [entry for _, entry in collected]

    due_entries = []
    for row in rows:
        cfg = cfg_by_name.get(row['name'])
        if cfg is None or not cfg['enabled']:
            continue
        is_due, group, anomaly, ls_ts, la_ts = check_due_info(row, tick_started_ts)
        if not is_due:
            continue
        ls_key = (0, 0.0) if ls_ts is None else (1, ls_ts)
        la_key = (0, 0.0) if la_ts is None else (1, la_ts)
        due_entries.append((
            (group, ls_key, la_key, int(row['toml_order'])),
            {
                **cfg,
                'clock_anomaly': anomaly,
                'last_started': row['last_started'],
                'last_actual_started_at': row['last_actual_started_at'],
                'last_outcome': row['last_outcome'],
                'fault_count': row['fault_count'],
            },
        ))
    due_entries.sort(key=lambda pair: pair[0])
    return [entry for _, entry in due_entries]


def parse_check_jsonl(raw_stdout, *, engine='python', timeout=CHECK_ADAPTER_TIMEOUT_SEC):
    """stdout バイト列を DB 書き込み前に全行まとめて検証する。
    違反があれば (False, None)、正常なら (True, [(dedup_key, title, body), ...]) を返す。"""
    _validate_core_engine_arg(engine)
    if engine == 'rust':
        bounded_stdout = raw_stdout[:CHECK_STDOUT_LIMIT + 1]
        stdout_b64 = base64.b64encode(bounded_stdout).decode('ascii')
        resp = _invoke_core_adapter(
            {'op': 'parse_events', 'stdout_b64': stdout_b64},
            op='parse_events',
            timeout=timeout,
        )
        valid_flag = _adapter_require_bool(resp.get('valid'), 'parse_events.valid')
        if not valid_flag:
            return False, None
        raw_events = _adapter_require_list(resp.get('events'), 'parse_events.events')
        out_events = []
        for idx, ev in enumerate(raw_events):
            _adapter_require_dict(ev, f'parse_events.events[{idx}]')
            out_events.append((
                _adapter_require_str(ev.get('dedup_key'), f'parse_events.events[{idx}].dedup_key'),
                _adapter_require_str(ev.get('title'), f'parse_events.events[{idx}].title'),
                _adapter_require_str(ev.get('body'), f'parse_events.events[{idx}].body'),
            ))
        return True, out_events

    if len(raw_stdout) > CHECK_STDOUT_LIMIT:
        return False, None
    try:
        decoded = raw_stdout.decode('utf-8')
    except UnicodeDecodeError:
        return False, None

    def _reject_constant(_value):
        raise ValueError('invalid JSON constant')

    events = []
    seen_keys = set()
    for raw_line in decoded.split('\n'):
        line = raw_line.rstrip('\r')
        if not line.strip():
            continue
        if _json_nesting_depth_exceeds(line, CHECK_EVENT_JSON_MAX_DEPTH):
            return False, None
        try:
            obj = json.loads(
                line,
                parse_constant=_reject_constant,
                object_pairs_hook=_json_pairs_reject_surrogates,
            )
        except (ValueError, RecursionError):
            return False, None
        if type(obj) is not dict or _json_contains_surrogate(obj):
            return False, None
        if 'title' not in obj or 'body' not in obj:
            return False, None
        title = obj['title']
        body = obj['body']
        if type(title) is not str or not (1 <= len(title) <= 200) or '\x00' in title or _has_surrogate(title):
            return False, None
        if type(body) is not str or _has_surrogate(body):
            return False, None
        if 'key' in obj:
            key = obj['key']
            if type(key) is not str or not key or not CHECK_KEY_RE.fullmatch(key):
                return False, None
            dedup_key = key
        else:
            dedup_key = ''
        if dedup_key in seen_keys:
            return False, None
        seen_keys.add(dedup_key)
        events.append((dedup_key, title, body))
    return True, events


def _drain_pipe(stream, limit, state):
    total = 0
    try:
        while True:
            data = stream.read(4096)
            if not data:
                state['eof'] = True
                break
            if total < limit:
                take = data[:limit - total]
                state['chunks'].append(take)
                total += len(take)
    except (OSError, ValueError):
        state['error'] = True
    finally:
        with suppress(OSError, ValueError):
            stream.close()


def run_check_command(
    chk, config_dir, tick_deadline, *, db_path,
    mono_fn=time.monotonic, kill_grace=CHECK_KILL_GRACE_SEC,
    cleanup_deadline=None, launch_state=None,
):
    """1 check の command を独立プロセスグループで実行し、(exit_code, raw_stdout, raw_stderr, timed_out, aborted) を返す。

    Policy:
    - wait_until = min(cmd_mono_start + timeout, tick_deadline) をプロセス終了と stdout/stderr の EOF 回収の両方に適用する。
    - wait_until 以降に観測された正常終了 (wait_budget == 0.0 で既に終了していた子を TimeoutExpired なしで回収した場合を含む) は
      TimeoutExpired と同一の deadline miss として分類し (command timeout が支配的なら failed_timeout、そうでなければ aborted)、
      exit code を捨てる。
    - helper が stdout/stderr を開いたまま等で EOF 回収が wait_until 内に完了しない場合も、不完全な出力を parse せず
      プロセスグループを終了させ deadline miss (または失敗) として記録する。
    - cleanup_deadline が指定されている場合、SIGTERM 猶予・SIGKILL 後の回収待ち・drain thread join の合計を
      cleanup_deadline 内に収め、後続の commit 予約予算を圧迫しない。
    - KeyboardInterrupt 等の割り込み時は、tick lock 解放前にプロセスグループを上限付きで終了・回収してから再送出する。
    """
    cmd_env = {
        **os.environ,
        **chk['env'],
        'CUE_CHECK_PYTHON': sys.executable,
        'CUE_CHECK_CLI': str(APP_PATH),
        'CUE_CHECK_DB': str(db_path),
        'CUE_CHECK_NAME': chk['name'],
    }
    cmd_mono_start = mono_fn()
    if cmd_mono_start >= tick_deadline:
        if launch_state is not None:
            launch_state['refused'] = True
        return None, b'', b'', False, True
    timeout_at = cmd_mono_start + chk['timeout']
    wait_until = min(timeout_at, tick_deadline)

    def _classify_deadline_miss():
        # 先に到来した (支配的な) deadline で分類する。
        # 同時 (timeout_at == tick_deadline) は優先順位 failed_timeout > aborted に従い failed_timeout。
        if timeout_at <= tick_deadline:
            return True, False
        return False, True

    out_state = {'chunks': [], 'eof': False, 'error': False}
    err_state = {'chunks': [], 'eof': False, 'error': False}
    out_thread = None
    err_thread = None
    timed_out = False
    aborted = False
    capture_incomplete = False
    try:
        process = subprocess.Popen(
            chk['argv'],
            cwd=str(config_dir),
            env=cmd_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        return None, b'', str(error).encode('utf-8', errors='replace'), False, False

    def _cleanup_group():
        _terminate_process_group(
            process,
            kill_grace,
            kill_wait_sec=CHECK_KILL_WAIT_SEC,
            deadline=cleanup_deadline,
            tail_reserve_sec=0.0 if cleanup_deadline is None else CHECK_DRAIN_JOIN_SEC,
            mono_fn=mono_fn,
        )

    try:
        out_thread = threading.Thread(target=_drain_pipe, args=(process.stdout, CHECK_STDOUT_LIMIT + 1, out_state), daemon=True)
        err_thread = threading.Thread(target=_drain_pipe, args=(process.stderr, CHECK_STDERR_LIMIT, err_state), daemon=True)
        out_thread.start()
        err_thread.start()

        wait_budget = max(0.0, wait_until - mono_fn())
        try:
            process.wait(timeout=wait_budget)
        except subprocess.TimeoutExpired:
            timed_out, aborted = _classify_deadline_miss()
            _cleanup_group()
        else:
            now_m = mono_fn()
            if now_m >= wait_until:
                # wait_until 以降に観測された完了は TimeoutExpired と同じく deadline miss とし exit code を捨てる
                timed_out, aborted = _classify_deadline_miss()
                _cleanup_group()
            else:
                # stdout / stderr の EOF 回収にも同じ wait_until を適用する
                for thread in (out_thread, err_thread):
                    pipe_rem = max(0.0, wait_until - mono_fn())
                    thread.join(timeout=pipe_rem)
                    if thread.is_alive():
                        break
                now_m = mono_fn()
                if out_thread.is_alive() or err_thread.is_alive():
                    # pipe が deadline までに EOF へ到達しなかった: グループを停止し不完全出力を parse させない
                    timed_out, aborted = _classify_deadline_miss()
                    _cleanup_group()
                elif not out_state['eof'] or not err_state['eof']:
                    # EOF に到達しない読み取り異常: 空出力を ok_silent と誤認させない
                    capture_incomplete = True
                    _cleanup_group()
                elif now_m >= wait_until:
                    timed_out, aborted = _classify_deadline_miss()
                    _cleanup_group()

        # グループ停止後の drain thread 終了を上限付きで待ち、抜粋を可能な限り回収する
        if cleanup_deadline is None:
            drain_real_deadline = time.monotonic() + CHECK_DRAIN_JOIN_SEC
            for thread in (out_thread, err_thread):
                if thread.is_alive():
                    thread.join(timeout=max(0.0, drain_real_deadline - time.monotonic()))
        else:
            drain_mono_start = mono_fn()
            drain_mono_deadline = min(drain_mono_start + CHECK_DRAIN_JOIN_SEC, cleanup_deadline)
            drain_real_deadline = time.monotonic() + max(0.0, drain_mono_deadline - drain_mono_start)
            for thread in (out_thread, err_thread):
                if thread.is_alive():
                    rem_t = min(
                        max(0.0, drain_mono_deadline - mono_fn()),
                        max(0.0, drain_real_deadline - time.monotonic()),
                    )
                    if rem_t <= 0:
                        break
                    thread.join(timeout=rem_t)
    except BaseException:
        _terminate_process_group(process, min(kill_grace, CHECK_INTERRUPT_KILL_GRACE_SEC))
        for thread, stream in ((out_thread, process.stdout), (err_thread, process.stderr)):
            if thread is not None and thread.is_alive():
                thread.join(timeout=CHECK_DRAIN_JOIN_SEC)
            if (thread is None or thread.ident is None) and stream is not None:
                with suppress(OSError, ValueError):
                    stream.close()
        raise

    raw_stdout = b''.join(list(out_state['chunks']))
    raw_stderr = b''.join(list(err_state['chunks']))
    exit_code = None if (timed_out or aborted or capture_incomplete) else process.returncode
    return exit_code, raw_stdout, raw_stderr, timed_out, aborted


def _is_sqlite_retryable_contention(error):
    if not isinstance(error, sqlite3.OperationalError):
        return False
    errcode = getattr(error, 'sqlite_errorcode', None)
    if errcode is not None and (errcode & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(error).lower()
    return 'locked' in msg or 'busy' in msg


def _commit_check_run_rust(
    db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
    *, exit_code, raw_stdout, raw_stderr, timed_out, aborted,
    busy_timeout_ms, c3_engine, deadline=None, mono_fn=time.monotonic,
):
    stdout_excerpt = _excerpt_4k(raw_stdout)
    stderr_excerpt = _excerpt_4k(raw_stderr)
    clock_anomaly_int = 1 if chk['clock_anomaly'] else 0
    real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None

    def _commit_rem_timeout():
        if deadline is None:
            return CHECK_ADAPTER_TIMEOUT_SEC
        rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
        if rem <= 0:
            raise CoreAdapterTimeoutError('commit_check_run deadline exceeded')
        return min(CHECK_ADAPTER_TIMEOUT_SEC, rem)

    parsed_events_payload = None
    if timed_out or aborted or exit_code != 0:
        case_stdout = stdout_excerpt
        event_keys = []
    else:
        parse_timeout = CHECK_ADAPTER_TIMEOUT_SEC if c3_engine == 'python' else _commit_rem_timeout()
        valid, events = parse_check_jsonl(raw_stdout, engine=c3_engine, timeout=parse_timeout)
        if not valid:
            case_stdout = '{invalid'
            event_keys = []
        else:
            # C3 検証済みの events をそのまま commit へ渡し、ネスト上限や 64 KiB 制限の再適用を避ける
            try:
                raw_stdout.decode('utf-8')
            except UnicodeDecodeError as error:
                raise CoreAdapterError(f'parse_events accepted non-UTF-8 stdout: {error}') from error
            case_stdout = stdout_excerpt
            event_keys = [k for k, _t, _b in events]
            parsed_events_payload = [
                {'dedup_key': k, 'title': t, 'body': b}
                for k, t, b in events
            ]

    unique_event_keys = list(dict.fromkeys(event_keys))

    effective_busy_ms = busy_timeout_ms
    if deadline is not None:
        rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
        if rem <= 0:
            raise CoreAdapterTimeoutError('commit_check_run deadline exceeded')
        effective_busy_ms = min(max(0, int(busy_timeout_ms)), max(0, int(rem * 1000)))

    with _check_db(db_path, busy_timeout_ms=effective_busy_ms) as connection:
        connection.execute('BEGIN IMMEDIATE')
        cur_row = connection.execute(
            'SELECT fault_count, fault_threshold FROM checks WHERE name=?',
            (chk['name'],),
        ).fetchone()
        cur_fc = cur_row['fault_count'] if cur_row is not None else 0
        threshold = cur_row['fault_threshold'] if cur_row is not None else chk['fault_threshold']
        if not unique_event_keys:
            open_task_rows = [
                dict(row)
                for row in connection.execute(
                    '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, t.lane
                       FROM check_tasks ct
                       JOIN tasks t ON t.id = ct.task_id
                       WHERE ct.check_name=? AND t.lane != 'done'
                         AND ct.kind='fault' AND ct.dedup_key=''
                       ORDER BY ct.created_at ASC, ct.task_id ASC''',
                    (chk['name'],),
                )
            ]
        elif len(unique_event_keys) <= 500:
            marks = ','.join('?' * len(unique_event_keys))
            open_task_rows = [
                dict(row)
                for row in connection.execute(
                    f'''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, t.lane
                        FROM check_tasks ct
                        JOIN tasks t ON t.id = ct.task_id
                        WHERE ct.check_name=? AND t.lane != 'done'
                          AND ((ct.kind='fault' AND ct.dedup_key='')
                               OR (ct.kind='event' AND ct.dedup_key IN ({marks})))
                        ORDER BY ct.created_at ASC, ct.task_id ASC''',
                    (chk['name'], *unique_event_keys),
                )
            ]
        else:
            raw_open = list(connection.execute(
                '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, t.lane, ct.created_at
                   FROM check_tasks ct
                   JOIN tasks t ON t.id = ct.task_id
                   WHERE ct.check_name=? AND t.lane != 'done'
                     AND ct.kind='fault' AND ct.dedup_key='' ''',
                (chk['name'],),
            ))
            for start in range(0, len(unique_event_keys), 500):
                chunk = unique_event_keys[start:start + 500]
                marks = ','.join('?' * len(chunk))
                raw_open.extend(connection.execute(
                    f'''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, t.lane, ct.created_at
                        FROM check_tasks ct
                        JOIN tasks t ON t.id = ct.task_id
                        WHERE ct.check_name=? AND t.lane != 'done'
                          AND ct.kind='event' AND ct.dedup_key IN ({marks})''',
                    (chk['name'], *chunk),
                ))
            raw_open.sort(key=lambda r: (r['created_at'], r['task_id']))
            open_task_rows = [
                {
                    'task_id': r['task_id'],
                    'check_name': r['check_name'],
                    'kind': r['kind'],
                    'dedup_key': r['dedup_key'],
                    'lane': r['lane'],
                }
                for r in raw_open
            ]

        commit_req = {
            'schema': 1,
            'tick': {'started_at': tick_started_iso},
            'run': {
                'check_name': chk['name'],
                'started_at': actual_started_iso,
                'finished_at': finished_iso,
                'exit_code': exit_code,
                'aborted': bool(aborted),
                'stdout_excerpt': case_stdout,
                'stderr_excerpt': stderr_excerpt,
                'clock_anomaly': clock_anomaly_int,
                'fidelity': {'timed_out': bool(timed_out)},
            },
            'checks': [
                {
                    'name': chk['name'],
                    'skill': chk['skill'],
                    'fault_threshold': int(threshold),
                    'fault_count': int(cur_fc),
                }
            ],
            'open_tasks': open_task_rows,
        }
        if parsed_events_payload is not None:
            commit_req['parsed_events'] = parsed_events_payload

        decision = _invoke_core_adapter(
            commit_req,
            op=None,
            timeout=_commit_rem_timeout(),
        )

        outcome = _adapter_require_str(decision.get('outcome'), 'difftest_run.outcome')
        if outcome not in CHECK_ALL_OUTCOMES:
            raise CoreAdapterError(f'difftest_run returned unknown outcome {outcome!r}')
        tasks_created_spec = _adapter_require_list(decision.get('tasks_created'), 'difftest_run.tasks_created')
        events_spec = _adapter_require_list(decision.get('events'), 'difftest_run.events')
        events_deferred = _adapter_require_int(decision.get('events_deferred'), 'difftest_run.events_deferred', min_value=0, max_value=SQLITE_INT64_MAX)
        fault_task_created = _adapter_require_bool(decision.get('fault_task_created'), 'difftest_run.fault_task_created')

        if outcome == 'aborted':
            cursor = connection.execute(
                '''INSERT INTO check_runs(
                       tick_id, check_name, started_at, finished_at, exit_code, outcome,
                       stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
                   VALUES(?, ?, ?, ?, NULL, 'aborted', ?, ?, 0, ?)''',
                (tick_id, chk['name'], actual_started_iso, finished_iso, stdout_excerpt, stderr_excerpt, clock_anomaly_int),
            )
            return {'run_id': cursor.lastrowid, 'outcome': 'aborted', 'events_deferred': 0, 'created_task_ids': []}

        created_task_ids = []
        fired_task_id_by_key = {}
        for idx, task in enumerate(tasks_created_spec):
            _adapter_require_dict(task, f'difftest_run.tasks_created[{idx}]')
            t_kind = _adapter_require_str(task.get('kind'), f'difftest_run.tasks_created[{idx}].kind')
            if t_kind not in ('event', 'fault'):
                raise CoreAdapterError(f'difftest_run.tasks_created[{idx}].kind: invalid {t_kind!r}')
            t_dk = _adapter_require_str(task.get('dedup_key'), f'difftest_run.tasks_created[{idx}].dedup_key')
            t_title = _adapter_require_str(task.get('title'), f'difftest_run.tasks_created[{idx}].title')
            t_request = _adapter_require_str(task.get('request'), f'difftest_run.tasks_created[{idx}].request')
            t_lane = _adapter_require_str(task.get('lane'), f'difftest_run.tasks_created[{idx}].lane')
            t_task_kind = _adapter_require_str(task.get('task_kind'), f'difftest_run.tasks_created[{idx}].task_kind')
            t_done_when = _adapter_require_str(task.get('done_when'), f'difftest_run.tasks_created[{idx}].done_when')
            t_skill = _adapter_require_str(task.get('skill'), f'difftest_run.tasks_created[{idx}].skill')
            t_needs_wake = _require_new_task_needs_wake(task.get('needs_wake'), f'difftest_run.tasks_created[{idx}].needs_wake')
            task_id = uuid.uuid4().hex
            connection.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                   VALUES(?, ?, ?, '', '', '', '', ?, NULL, ?, ?, '', ?, ?)''',
                (task_id, t_title, t_request, t_lane, finished_iso, finished_iso, t_task_kind, t_done_when),
            )
            connection.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, ?)''',
                (task_id, chk['name'], t_kind, t_dk, t_skill, t_needs_wake, finished_iso),
            )
            created_task_ids.append(task_id)
            if t_kind == 'event':
                fired_task_id_by_key[t_dk] = task_id

        open_event_id_by_key = {}
        has_open_fault = False
        for row in open_task_rows:
            if row['kind'] == 'event' and row['dedup_key'] not in open_event_id_by_key:
                open_event_id_by_key[row['dedup_key']] = row['task_id']
            elif row['kind'] == 'fault' and row['dedup_key'] == '':
                has_open_fault = True

        run_events = []
        for idx, ev in enumerate(events_spec):
            _adapter_require_dict(ev, f'difftest_run.events[{idx}]')
            dk = _adapter_require_str(ev.get('dedup_key'), f'difftest_run.events[{idx}].dedup_key')
            ev_outcome = _adapter_require_str(ev.get('outcome'), f'difftest_run.events[{idx}].outcome')
            if ev_outcome == 'fired':
                if dk not in fired_task_id_by_key:
                    raise CoreAdapterError(f'difftest_run.events[{idx}]: fired dedup_key {dk!r} missing from tasks_created')
                run_events.append((dk, 'fired', fired_task_id_by_key[dk], None))
            elif ev_outcome == 'suppressed':
                if dk not in open_event_id_by_key:
                    raise CoreAdapterError(f'difftest_run.events[{idx}]: suppressed dedup_key {dk!r} missing from open_tasks')
                run_events.append((dk, 'suppressed', None, open_event_id_by_key[dk]))
            else:
                raise CoreAdapterError(f'unexpected event outcome {ev_outcome!r}')

        if outcome in CHECK_SUCCESS_OUTCOMES:
            new_fault_count = 0
        elif fault_task_created or has_open_fault:
            new_fault_count = 0
        else:
            new_fault_count = cur_fc + 1

        cursor = connection.execute(
            '''INSERT INTO check_runs(
                   tick_id, check_name, started_at, finished_at, exit_code, outcome,
                   stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (tick_id, chk['name'], actual_started_iso, finished_iso, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly_int),
        )
        run_id = cursor.lastrowid
        if run_events:
            connection.executemany(
                'INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id) VALUES(?, ?, ?, ?, ?)',
                [(run_id, dk, ev_out, tid, sup_id) for dk, ev_out, tid, sup_id in run_events],
            )
        connection.execute(
            '''UPDATE checks
               SET last_started=?, last_actual_started_at=?, last_outcome=?, fault_count=?, updated_at=?
               WHERE name=?''',
            (tick_started_iso, actual_started_iso, outcome, new_fault_count, finished_iso, chk['name']),
        )
        return {'run_id': run_id, 'outcome': outcome, 'events_deferred': events_deferred, 'created_task_ids': created_task_ids}


def commit_check_run(
    db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
    *, exit_code, raw_stdout, raw_stderr, timed_out, aborted,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    c3_engine='python', c4_c8_engine='python',
    deadline=None, mono_fn=time.monotonic,
):
    """1 回の check 実行結果を 1 つの BEGIN IMMEDIATE トランザクションで確定する。
    aborted の場合は check_runs の INSERT のみを行い、checks の実行状態カラムは一切更新しない。"""
    _validate_core_engine_arg(c3_engine)
    _validate_core_engine_arg(c4_c8_engine)
    if c4_c8_engine == 'rust':
        return _commit_check_run_rust(
            db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
            exit_code=exit_code, raw_stdout=raw_stdout, raw_stderr=raw_stderr,
            timed_out=timed_out, aborted=aborted,
            busy_timeout_ms=busy_timeout_ms, c3_engine=c3_engine,
            deadline=deadline, mono_fn=mono_fn,
        )

    stdout_excerpt = _excerpt_4k(raw_stdout)
    stderr_excerpt = _excerpt_4k(raw_stderr)
    clock_anomaly_int = 1 if chk['clock_anomaly'] else 0
    real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None

    # outcome 優先順位: failed_timeout > aborted > failed_exit > failed_output > 正常系
    events = None
    if timed_out:
        pre_outcome = 'failed_timeout'
    elif aborted:
        pre_outcome = 'aborted'
    elif exit_code != 0:
        pre_outcome = 'failed_exit'
    else:
        parse_timeout = CHECK_ADAPTER_TIMEOUT_SEC
        if c3_engine == 'rust' and deadline is not None:
            rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
            if rem <= 0:
                raise CoreAdapterTimeoutError('parse_events deadline exceeded')
            parse_timeout = min(CHECK_ADAPTER_TIMEOUT_SEC, rem)
        valid, events = parse_check_jsonl(raw_stdout, engine=c3_engine, timeout=parse_timeout)
        pre_outcome = None if valid else 'failed_output'

    effective_busy_ms = busy_timeout_ms
    if deadline is not None:
        rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
        if rem <= 0:
            raise sqlite3.OperationalError('commit deadline exceeded before write')
        effective_busy_ms = min(max(0, int(busy_timeout_ms)), max(0, int(rem * 1000)))

    with _check_db(db_path, busy_timeout_ms=effective_busy_ms) as connection:
        connection.execute('BEGIN IMMEDIATE')
        if pre_outcome == 'aborted':
            cursor = connection.execute(
                '''INSERT INTO check_runs(
                       tick_id, check_name, started_at, finished_at, exit_code, outcome,
                       stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
                   VALUES(?, ?, ?, ?, NULL, 'aborted', ?, ?, 0, ?)''',
                (tick_id, chk['name'], actual_started_iso, finished_iso, stdout_excerpt, stderr_excerpt, clock_anomaly_int),
            )
            return {'run_id': cursor.lastrowid, 'outcome': 'aborted', 'events_deferred': 0, 'created_task_ids': []}

        created_task_ids = []
        run_events = []
        events_deferred = 0

        if pre_outcome is None:
            fired_count = 0
            suppressed_count = 0
            for dedup_key, title, body in events:
                existing_row = connection.execute(
                    '''SELECT ct.task_id
                       FROM check_tasks ct
                       JOIN tasks t ON t.id = ct.task_id
                       WHERE ct.check_name=? AND ct.kind='event' AND ct.dedup_key=? AND t.lane != 'done'
                       ORDER BY ct.created_at ASC, ct.task_id ASC
                       LIMIT 1''',
                    (chk['name'], dedup_key),
                ).fetchone()
                if existing_row is not None:
                    suppressed_count += 1
                    run_events.append((dedup_key, 'suppressed', None, existing_row['task_id']))
                elif fired_count < CHECK_EVENT_CAP:
                    task_id = uuid.uuid4().hex
                    safe_request = body.replace('\x00', '')[:TASK_LIMITS['request']]
                    done_when = f"skill:{chk['skill']} の手順で対応し完了する"[:TASK_LIMITS['done_when']]
                    connection.execute(
                        '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                           VALUES(?, ?, ?, '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor', ?)''',
                        (task_id, title, safe_request, finished_iso, finished_iso, done_when),
                    )
                    connection.execute(
                        '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                           VALUES(?, ?, 'event', ?, ?, 1, NULL, NULL, ?)''',
                        (task_id, chk['name'], dedup_key, chk['skill'], finished_iso),
                    )
                    fired_count += 1
                    created_task_ids.append(task_id)
                    run_events.append((dedup_key, 'fired', task_id, None))
                else:
                    events_deferred += 1

            if fired_count > 0 and suppressed_count > 0:
                outcome = 'mixed'
            elif fired_count > 0:
                outcome = 'fired'
            elif suppressed_count > 0:
                outcome = 'suppressed'
            else:
                outcome = 'ok_silent'
            new_fault_count = 0
        else:
            outcome = pre_outcome
            open_fault = connection.execute(
                '''SELECT ct.task_id
                   FROM check_tasks ct
                   JOIN tasks t ON t.id = ct.task_id
                   WHERE ct.check_name=? AND ct.kind='fault' AND ct.dedup_key='' AND t.lane != 'done'
                   LIMIT 1''',
                (chk['name'],),
            ).fetchone()
            if open_fault is not None:
                # 未完了の故障タスクが存在する間は fault_count を進めない (0 のまま維持する)
                new_fault_count = 0
            else:
                cur_row = connection.execute('SELECT fault_count, fault_threshold FROM checks WHERE name=?', (chk['name'],)).fetchone()
                cur_fc = cur_row['fault_count'] if cur_row is not None else 0
                threshold = cur_row['fault_threshold'] if cur_row is not None else chk['fault_threshold']
                next_fc = cur_fc + 1
                if next_fc >= threshold:
                    task_id = uuid.uuid4().hex
                    fault_title = f"[check-fault] {chk['name']} ({outcome})"[:TASK_LIMITS['title']]
                    fault_body = f"check={chk['name']} outcome={outcome} exit_code={exit_code}\n{stderr_excerpt}".strip()[:TASK_LIMITS['request']]
                    done_when = f"skill:{CHECK_FAULT_SKILL} の手順で {chk['name']} の故障を解消する"[:TASK_LIMITS['done_when']]
                    connection.execute(
                        '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                           VALUES(?, ?, ?, '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor', ?)''',
                        (task_id, fault_title, fault_body, finished_iso, finished_iso, done_when),
                    )
                    connection.execute(
                        '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                           VALUES(?, ?, 'fault', '', ?, 1, NULL, NULL, ?)''',
                        (task_id, chk['name'], CHECK_FAULT_SKILL, finished_iso),
                    )
                    created_task_ids.append(task_id)
                    new_fault_count = 0
                else:
                    new_fault_count = next_fc

        cursor = connection.execute(
            '''INSERT INTO check_runs(
                   tick_id, check_name, started_at, finished_at, exit_code, outcome,
                   stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (tick_id, chk['name'], actual_started_iso, finished_iso, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly_int),
        )
        run_id = cursor.lastrowid
        if run_events:
            connection.executemany(
                'INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id) VALUES(?, ?, ?, ?, ?)',
                [(run_id, dk, ev_out, tid, sup_id) for dk, ev_out, tid, sup_id in run_events],
            )
        connection.execute(
            '''UPDATE checks
               SET last_started=?, last_actual_started_at=?, last_outcome=?, fault_count=?, updated_at=?
               WHERE name=?''',
            (tick_started_iso, actual_started_iso, outcome, new_fault_count, finished_iso, chk['name']),
        )
        return {'run_id': run_id, 'outcome': outcome, 'events_deferred': events_deferred, 'created_task_ids': created_task_ids}


def _deliver_wake_run_inbox(candidate, *, run_inbox_bin, run_id_box, timeout, mono_fn, engine='python'):
    """窓口の run-inbox へ 1 件投入する (本文に非信頼テキストは混ぜない)。"""
    _validate_core_engine_arg(engine)
    deadline = mono_fn() + timeout
    real_deadline = time.monotonic() + max(0.0, float(timeout))

    def _rem_budget():
        return min(deadline - mono_fn(), real_deadline - time.monotonic())

    target_run = run_id_box[0]
    if not target_run:
        rem = deadline - mono_fn()
        if rem <= 0:
            return False, 'active timeout'
        rc, out, err, timed_out = _run_subprocess_bounded([run_inbox_bin, 'active'], timeout=rem, kill_grace=0.2)
        if timed_out or rc != 0:
            return False, f"run-inbox active failed (rc={rc}): {err.decode('utf-8', errors='replace').strip()}"
        resolved = out.decode('utf-8', errors='replace').strip().splitlines()
        if not resolved or not resolved[0].strip():
            return False, 'run-inbox active returned empty run id'
        target_run = resolved[0].strip()
        run_id_box[0] = target_run

    if engine == 'rust':
        rem = _rem_budget()
        if rem <= 0:
            return False, 'issue-periodic timeout'
        cand_payload = {
            'task_id': candidate['task_id'],
            'check_name': candidate['check_name'],
            'kind': candidate['kind'],
            'skill': candidate['skill'],
        }
        try:
            plan1 = _invoke_core_adapter(
                {'op': 'wake_plan_delivery', 'candidate': cand_payload, 'issue_result': None},
                op='wake_plan_delivery',
                timeout=rem,
            )
            issue_args = _adapter_require_list(plan1.get('issue_periodic_args'), 'wake_plan_delivery.issue_periodic_args')
            for idx, arg in enumerate(issue_args):
                _adapter_require_str(arg, f'wake_plan_delivery.issue_periodic_args[{idx}]')
            issue_msg = _adapter_require_str(plan1.get('issue_message'), 'wake_plan_delivery.issue_message')
        except CoreAdapterError as error:
            if _rem_budget() <= 0 or 'timed out' in str(error) or 'budget exhausted' in str(error):
                return False, 'issue-periodic timeout'
            return False, f'core adapter error: {error}'

        rem_issue = _rem_budget()
        if rem_issue <= 0:
            return False, 'issue-periodic timeout'
        args = ['--run', target_run, '--req', candidate['task_id']]
        automation_env = os.environ.copy()
        automation_env.pop('HERDR_PANE_ID', None)
        rc, _out, err, timed_out = _run_subprocess_bounded(
            [run_inbox_bin, 'issue-periodic', *args, *issue_args, issue_msg],
            env=automation_env,
            timeout=rem_issue,
            kill_grace=0.2,
        )
        if timed_out:
            return False, 'issue-periodic timeout'
        err_text = err.decode('utf-8', errors='replace')
        rem_after = _rem_budget()
        if rem_after <= 0:
            issue_err_stripped = err_text.strip()
            if rc != 0 and (
                rc != 2 or issue_err_stripped.partition('\n')[0] not in (
                    '--periodic は health / drift / review',
                    '不明なオプション: --periodic',
                )
            ):
                return False, f'run-inbox issue-periodic failed (rc={rc}): {issue_err_stripped}'
            return False, 'send timeout'
        try:
            plan2 = _invoke_core_adapter(
                {
                    'op': 'wake_plan_delivery',
                    'candidate': cand_payload,
                    'issue_result': {
                        'timed_out': False,
                        'exit_code': rc,
                        'stderr': err_text,
                        'remaining_after_issue': float(rem_after),
                    },
                },
                op='wake_plan_delivery',
                timeout=rem_after,
            )
            post_issue = _adapter_require_dict(plan2.get('post_issue'), 'wake_plan_delivery.post_issue')
            should_send = _adapter_require_bool(post_issue.get('should_send'), 'wake_plan_delivery.post_issue.should_send')
            if not should_send:
                err_val = post_issue.get('error')
                if err_val is not None:
                    _adapter_require_str(err_val, 'wake_plan_delivery.post_issue.error')
                return False, err_val or 'wake_plan_delivery rejected send'
            send_args = _adapter_require_list(post_issue.get('send_periodic_args'), 'wake_plan_delivery.post_issue.send_periodic_args')
            for idx, arg in enumerate(send_args):
                _adapter_require_str(arg, f'wake_plan_delivery.post_issue.send_periodic_args[{idx}]')
            send_msg = _adapter_require_str(post_issue.get('send_message'), 'wake_plan_delivery.post_issue.send_message')
        except CoreAdapterError as error:
            if _rem_budget() <= 0 or 'timed out' in str(error) or 'budget exhausted' in str(error):
                return False, 'send timeout'
            return False, f'core adapter error: {error}'

        rem_send = _rem_budget()
        if rem_send <= 0:
            return False, 'send timeout'
        rc, _out, err, timed_out = _run_subprocess_bounded(
            [run_inbox_bin, 'send', *args, *send_args, send_msg],
            env=automation_env,
            timeout=rem_send,
            kill_grace=0.2,
        )
        if timed_out or rc != 0:
            return False, f"run-inbox send failed (rc={rc}): {err.decode('utf-8', errors='replace').strip()}"
        return True, ''

    rem = deadline - mono_fn()
    if rem <= 0:
        return False, 'issue-periodic timeout'

    # 非信頼データ (title / body) は載せず、静的メタデータだけを発行と送信で揃える
    args = ['--run', target_run, '--req', candidate['task_id']]
    periodic = ['--periodic', 'check']
    body = f"check={candidate['check_name']} kind={candidate['kind']} task_id={candidate['task_id']} skill={candidate['skill']}"
    message = f'[check] {body}'
    # 手動 tick でも発行元は Cue なので、起動した pane の所属を通知に引き継がない
    automation_env = os.environ.copy()
    automation_env.pop('HERDR_PANE_ID', None)
    rc, _out, err, timed_out = _run_subprocess_bounded(
        [run_inbox_bin, 'issue-periodic', *args, *periodic, message],
        env=automation_env,
        timeout=rem,
        kill_grace=0.2,
    )
    issue_error = err.decode('utf-8', errors='replace').strip()
    if timed_out:
        return False, 'issue-periodic timeout'
    if rc != 0:
        # 旧受信側へも通知を届けるため、機能未対応を明示した場合に限り従来の送信に戻す
        if rc != 2 or issue_error.partition('\n')[0] not in (
            '--periodic は health / drift / review',
            # #829 より前の version はサブコマンド検査より先にオプション解析で止まる
            '不明なオプション: --periodic',
        ):
            return False, f'run-inbox issue-periodic failed (rc={rc}): {issue_error}'
        periodic = []
        message = f'[info] {body}'

    rem = deadline - mono_fn()
    if rem <= 0:
        return False, 'send timeout'
    rc, _out, err, timed_out = _run_subprocess_bounded(
        [run_inbox_bin, 'send', *args, *periodic, message],
        env=automation_env,
        timeout=rem,
        kill_grace=0.2,
    )
    if timed_out or rc != 0:
        return False, f"run-inbox send failed (rc={rc}): {err.decode('utf-8', errors='replace').strip()}"
    return True, ''


CHECK_WAKE_REASON_LOG_LIMIT = 200


def _sanitize_wake_failure_reason(reason, limit=CHECK_WAKE_REASON_LOG_LIMIT):
    """配送失敗の理由を 1 行のログ断片にする (改行・制御文字の偽装と長大な行を防ぐ)。"""
    text = ''.join(ch if ch.isprintable() else ' ' for ch in str(reason))
    text = ' '.join(text.split())
    if len(text) > limit:
        text = text[:max(0, limit - 3)] + '...'
    return text


def _format_wake_failure_reasons(reasons, *, engine='python', timeout=CHECK_ADAPTER_TIMEOUT_SEC):
    _validate_core_engine_arg(engine)
    if engine == 'rust':
        resp = _invoke_core_adapter(
            {
                'op': 'wake_format_reasons',
                'reasons': [str(r) for r in reasons],
                'limit': CHECK_WAKE_REASON_LOG_LIMIT,
            },
            op='wake_format_reasons',
            timeout=timeout,
        )
        return _adapter_require_str(resp.get('formatted'), 'wake_format_reasons.formatted')
    if not reasons:
        return ''
    return ' reasons=[' + '; '.join(_sanitize_wake_failure_reason(r) for r in reasons) + ']'


def run_wake_pass(
    db_path, *, now_iso_fn, mono_fn=time.monotonic,
    run_inbox_bin=None, wake_run_id=None, skip_task_ids=None,
    pass_budget=CHECK_WAKE_PASS_BUDGET_SEC, item_timeout=CHECK_WAKE_ITEM_TIMEOUT_SEC,
    cb_limit=CHECK_WAKE_CB_LIMIT, deliver_fn=None,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    stop_on_db_contention=False,
    failed_ids_out=None,
    delivery_enabled=True,
    failure_reasons_out=None,
    engine='python',
):
    """1 回の wake パスを実行する。
    (1) I/O ループ前に回収 (claim 済み・終了済みの needs_wake=0) を無条件に一括 UPDATE。
    (2) トランザクション外で run-inbox 投入 (1 件 5 秒、パス合計 20 秒、2 件連続失敗で CB)。
    delivery_enabled=False では回収だけ行い、候補取得・配送・打ち切り判定をしない。
    戻り値: (failed_task_ids: set[str], truncated_by_budget: bool, attempted_count: int)。"""
    pass_budget_pos = max(0.0, float(pass_budget))
    pass_deadline = mono_fn() + pass_budget_pos
    pass_real_deadline = time.monotonic() + pass_budget_pos
    # 番兵 ID は失敗計上の内部表現であり、通常の check task ID として skip させない。
    skip = set(skip_task_ids or ()) - {'__wake_prepare__', '__wake_evaluate_pass__'}
    _validate_core_engine_arg(engine)

    def _wake_rem_sec():
        return min(pass_deadline - mono_fn(), pass_real_deadline - time.monotonic())

    def _wake_db_busy_ms():
        rem = _wake_rem_sec()
        if rem <= 0:
            return 0
        return min(max(0, int(busy_timeout_ms)), int(rem * 1000))

    if engine == 'rust':
        rows_payload = []

        def _run_local_recovery(conn):
            conn.execute(
                '''UPDATE check_tasks
                   SET needs_wake = 0
                   WHERE needs_wake = 1
                     AND NOT EXISTS (
                         SELECT 1 FROM tasks
                         WHERE tasks.id = check_tasks.task_id
                           AND tasks.lane = 'todo'
                           AND tasks.pane = ''
                           AND tasks.run = ''
                     )'''
            )

        if not delivery_enabled:
            try:
                with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    _run_local_recovery(connection)
            except sqlite3.Error as db_error:
                if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
                    return set(), True, 0
                raise
            return set(), False, 0

        local_recovery_done = False
        failed_ids = set()
        try:
            with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
                connection.execute('BEGIN IMMEDIATE')
                raw_rows = connection.execute(
                    '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, ct.skill,
                              ct.needs_wake, ct.notified_at, ct.last_wake_attempt_at, ct.created_at,
                              t.lane AS task_lane, t.pane AS task_pane, t.run AS task_run
                       FROM check_tasks ct
                       LEFT JOIN tasks t ON t.id = ct.task_id
                       WHERE ct.needs_wake = 1'''
                ).fetchall()
                for row in raw_rows:
                    task_obj = None
                    if row['task_lane'] is not None:
                        task_obj = {
                            'lane': row['task_lane'],
                            'pane': row['task_pane'],
                            'run': row['task_run'],
                        }
                    rows_payload.append({
                        'task_id': row['task_id'],
                        'check_name': row['check_name'],
                        'kind': row['kind'],
                        'dedup_key': row['dedup_key'],
                        'skill': row['skill'],
                        'needs_wake': int(row['needs_wake']),
                        'notified_at': row['notified_at'],
                        'last_wake_attempt_at': row['last_wake_attempt_at'],
                        'created_at': row['created_at'],
                        'task': task_obj,
                    })
                eligible_ids = {
                    r['task_id']
                    for r in rows_payload
                    if r['needs_wake']
                    and r['task_id'] not in skip
                    and r['task'] is not None
                    and r['task']['lane'] == 'todo'
                    and r['task']['pane'] == ''
                    and r['task']['run'] == ''
                }
                budget_exhausted_on_prepare = False
                failed_ids = set()
                try:
                    prep_rem = _wake_rem_sec()
                    if prep_rem <= 0:
                        _run_local_recovery(connection)
                        local_recovery_done = True
                        budget_exhausted_on_prepare = True
                    if not local_recovery_done:
                        try:
                            prep = _invoke_core_adapter(
                                {
                                    'op': 'wake_prepare',
                                    'rows': rows_payload,
                                    'skip_task_ids': list(skip),
                                    'delivery_enabled': bool(delivery_enabled),
                                },
                                op='wake_prepare',
                                timeout=prep_rem,
                            )
                        except CoreAdapterTimeoutError:
                            # 起動時に十分な予算があった timeout はアダプタの異常として
                            # 失敗に計上する。数 ms しか残っていない終了時 wake だけを
                            # 予算不足として扱い、偽陽性を避ける。
                            if prep_rem <= CHECK_WAKE_PREPARE_MIN_LAUNCH_SEC:
                                _run_local_recovery(connection)
                                local_recovery_done = True
                                budget_exhausted_on_prepare = True
                            else:
                                raise
                    if not local_recovery_done:
                        recovery_obj = _adapter_require_dict(prep.get('recovery'), 'wake_prepare.recovery')
                        recovery_ids = _adapter_require_list(recovery_obj.get('task_ids'), 'wake_prepare.recovery.task_ids')
                        for idx, tid in enumerate(recovery_ids):
                            _adapter_require_str(tid, f'wake_prepare.recovery.task_ids[{idx}]')
                        candidates = _adapter_require_list(prep.get('candidates'), 'wake_prepare.candidates')
                        seen_candidate_ids = set()
                        for idx, cand in enumerate(candidates):
                            cand_ctx = f'wake_prepare.candidates[{idx}]'
                            _adapter_require_dict(cand, cand_ctx)
                            tid = _adapter_require_str(cand.get('task_id'), f'{cand_ctx}.task_id')
                            if tid in seen_candidate_ids:
                                raise CoreAdapterError(f'{cand_ctx}.task_id duplicate: {tid!r}')
                            if tid not in eligible_ids:
                                raise CoreAdapterError(f'{cand_ctx}.task_id is not eligible: {tid!r}')
                            seen_candidate_ids.add(tid)
                            _adapter_require_str(cand.get('check_name'), f'{cand_ctx}.check_name')
                            _adapter_require_str(cand.get('kind'), f'{cand_ctx}.kind')
                            _adapter_require_str(
                                _adapter_require_key(cand, 'dedup_key', cand_ctx),
                                f'{cand_ctx}.dedup_key',
                            )
                            _adapter_require_str(cand.get('skill'), f'{cand_ctx}.skill')
                            _adapter_require_str(cand.get('created_at'), f'{cand_ctx}.created_at')
                            last_attempt = _adapter_require_key(cand, 'last_wake_attempt_at', cand_ctx)
                            if last_attempt is not None:
                                _adapter_require_str(last_attempt, f'{cand_ctx}.last_wake_attempt_at')
                except CoreAdapterError as adapter_error:
                    # 失敗の記録を recovery より先に行い、recovery 中の sqlite 競合で
                    # 早期 return しても計上と理由を落とさない。
                    if failure_reasons_out is not None:
                        failure_reasons_out.append(f'wake_prepare: {adapter_error}')
                    # wake_prepare が失敗したら配送は 1 件も試行していない。
                    # wake_evaluate_pass と同じ番兵でパス失敗を failed_ids にも残し、
                    # 呼び出し側の wake_failed 集計から監視できるようにする。
                    failed_ids = {'__wake_prepare__'}
                    if failed_ids_out is not None:
                        failed_ids_out.update(failed_ids)
                    if not local_recovery_done:
                        _run_local_recovery(connection)
                        local_recovery_done = True
                    return failed_ids, True, 0

                if not local_recovery_done:
                    for tid in recovery_ids:
                        connection.execute('UPDATE check_tasks SET needs_wake = 0 WHERE task_id = ?', (tid,))
        except sqlite3.Error as db_error:
            if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
                return failed_ids, True, 0
            raise

        if budget_exhausted_on_prepare:
            return set(), bool(eligible_ids), 0

        outcomes = []
        delivery_failed_ids = set()
        delivery_reasons = []
        consecutive_failures = 0
        attempted = 0
        loop_truncated = False
        run_id_box = [wake_run_id or os.environ.get('CUE_WAKE_RUN_ID') or None]
        inbox_bin = run_inbox_bin or default_run_inbox_bin()

        for candidate in candidates:
            remaining = _wake_rem_sec()
            if remaining < item_timeout or remaining <= 0:
                loop_truncated = True
                outcome_rem = remaining if remaining < item_timeout else (item_timeout - 1e-9)
                outcomes.append({
                    'task_id': candidate['task_id'],
                    'delivered': False,
                    'attempt_at': None,
                    'remaining_budget_sec': float(outcome_rem),
                })
                break
            attempted += 1
            attempt_iso = now_iso_fn()
            if deliver_fn is not None:
                delivered = deliver_fn(candidate, item_timeout)
                if isinstance(delivered, tuple):
                    ok = bool(delivered[0])
                    reason = str(delivered[1]) if len(delivered) > 1 and delivered[1] is not None else ''
                else:
                    ok = bool(delivered)
                    reason = '' if ok else 'deliver_fn returned false'
            else:
                ok, reason = _deliver_wake_run_inbox(
                    candidate, run_inbox_bin=inbox_bin, run_id_box=run_id_box,
                    timeout=min(item_timeout, max(0.0, _wake_rem_sec())), mono_fn=mono_fn, engine='rust',
                )
            outcomes.append({
                'task_id': candidate['task_id'],
                'delivered': bool(ok),
                'attempt_at': attempt_iso,
                'remaining_budget_sec': float(remaining),
            })
            if ok:
                consecutive_failures = 0
            else:
                reason_line = f"{candidate['task_id']}: {reason or 'unknown failure reason'}"
                delivery_failed_ids.add(candidate['task_id'])
                delivery_reasons.append(reason_line)
                if failed_ids_out is not None:
                    failed_ids_out.add(candidate['task_id'])
                if failure_reasons_out is not None:
                    failure_reasons_out.append(reason_line)
                consecutive_failures += 1
            # 配送 attempt ごとに即時永続化し、後続の wake_evaluate_pass 失敗でも記録を失わない
            try:
                with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    if ok:
                        connection.execute(
                            'UPDATE check_tasks SET needs_wake=0, notified_at=?, last_wake_attempt_at=? WHERE task_id=?',
                            (attempt_iso, attempt_iso, candidate['task_id']),
                        )
                    else:
                        connection.execute(
                            'UPDATE check_tasks SET last_wake_attempt_at=? WHERE task_id=?',
                            (attempt_iso, candidate['task_id']),
                        )
            except sqlite3.Error as db_error:
                if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
                    return delivery_failed_ids, True, attempted
                raise
            if consecutive_failures >= cb_limit:
                break

        eval_rem = _wake_rem_sec()
        if eval_rem <= 0:
            return set(delivery_failed_ids), loop_truncated, attempted

        try:
            decision = _invoke_core_adapter(
                {
                    'op': 'wake_evaluate_pass',
                    'candidates': candidates,
                    'outcomes': outcomes,
                    'item_timeout_sec': float(item_timeout),
                    'cb_limit': int(cb_limit),
                },
                op='wake_evaluate_pass',
                timeout=eval_rem,
            )
            raw_failed_ids = _adapter_require_list(decision.get('failed_task_ids'), 'wake_evaluate_pass.failed_task_ids')
            for idx, tid in enumerate(raw_failed_ids):
                _adapter_require_str(tid, f'wake_evaluate_pass.failed_task_ids[{idx}]')
            truncated = _adapter_require_bool(decision.get('truncated'), 'wake_evaluate_pass.truncated')
            attempted_count = _adapter_require_int(decision.get('attempted_count'), 'wake_evaluate_pass.attempted_count', min_value=0, max_value=SQLITE_INT64_MAX)
        except CoreAdapterTimeoutError as adapter_error:
            if _wake_rem_sec() <= 0:
                return set(delivery_failed_ids), loop_truncated, attempted
            failed_ids = set(delivery_failed_ids)
            if not failed_ids:
                failed_ids = {'__wake_evaluate_pass__'}
                if failed_ids_out is not None:
                    failed_ids_out.update(failed_ids)
            if failure_reasons_out is not None:
                failure_reasons_out.append(f'wake_evaluate_pass: {adapter_error}')
            return failed_ids, True, attempted
        except CoreAdapterError as adapter_error:
            failed_ids = set(delivery_failed_ids)
            if not failed_ids:
                failed_ids = {'__wake_evaluate_pass__'}
                if failed_ids_out is not None:
                    failed_ids_out.update(failed_ids)
            if failure_reasons_out is not None:
                failure_reasons_out.append(f'wake_evaluate_pass: {adapter_error}')
            return failed_ids, True, attempted

        failed_ids = set(raw_failed_ids)
        if failed_ids_out is not None:
            failed_ids_out.update(failed_ids)

        return failed_ids, truncated, attempted_count

    # 回収 (wake I/O ループの前に無条件で実行。notified_at は NULL のまま維持)
    try:
        with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute(
                '''UPDATE check_tasks
                   SET needs_wake = 0
                   WHERE needs_wake = 1
                     AND NOT EXISTS (
                         SELECT 1 FROM tasks
                         WHERE tasks.id = check_tasks.task_id
                           AND tasks.lane = 'todo'
                           AND tasks.pane = ''
                           AND tasks.run = ''
                     )'''
            )

        if not delivery_enabled:
            # 配送を無効化しても回収 (claim 済み・終了済みの needs_wake=0) は維持する。
            return set(), False, 0

        # 候補取得 (I/O 中はトランザクションを保持しない)
        with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
            candidates = [
                dict(row)
                for row in connection.execute(
                    '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, ct.skill,
                              ct.created_at, ct.last_wake_attempt_at
                       FROM check_tasks ct
                       JOIN tasks t ON t.id = ct.task_id
                       WHERE ct.needs_wake = 1
                         AND t.lane = 'todo'
                         AND t.pane = ''
                         AND t.run = ''
                       ORDER BY COALESCE(ct.last_wake_attempt_at, ct.created_at) ASC,
                                CASE WHEN ct.kind = 'fault' THEN 0 ELSE 1 END ASC,
                                ct.task_id ASC'''
                )
            ]
    except sqlite3.Error as db_error:
        if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
            return set(), True, 0
        raise

    candidates = [item for item in candidates if item['task_id'] not in skip]
    failed_ids = set()
    truncated = False
    consecutive_failures = 0
    attempted = 0
    run_id_box = [wake_run_id or os.environ.get('CUE_WAKE_RUN_ID') or None]
    inbox_bin = run_inbox_bin or default_run_inbox_bin()

    for candidate in candidates:
        remaining = pass_deadline - mono_fn()
        if remaining < item_timeout:
            truncated = True
            break
        attempted += 1
        attempt_iso = now_iso_fn()
        if deliver_fn is not None:
            delivered = deliver_fn(candidate, item_timeout)
            if isinstance(delivered, tuple):
                ok = bool(delivered[0])
                reason = str(delivered[1]) if len(delivered) > 1 and delivered[1] is not None else ''
            else:
                ok = bool(delivered)
                reason = '' if ok else 'deliver_fn returned false'
        else:
            ok, reason = _deliver_wake_run_inbox(
                candidate, run_inbox_bin=inbox_bin, run_id_box=run_id_box, timeout=item_timeout, mono_fn=mono_fn,
            )
        if ok:
            consecutive_failures = 0
        else:
            failed_ids.add(candidate['task_id'])
            if failed_ids_out is not None:
                failed_ids_out.add(candidate['task_id'])
            if failure_reasons_out is not None:
                failure_reasons_out.append(
                    f"{candidate['task_id']}: {reason or 'unknown failure reason'}"
                )
            consecutive_failures += 1
        try:
            with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
                connection.execute('BEGIN IMMEDIATE')
                if ok:
                    connection.execute(
                        'UPDATE check_tasks SET needs_wake=0, notified_at=?, last_wake_attempt_at=? WHERE task_id=?',
                        (attempt_iso, attempt_iso, candidate['task_id']),
                    )
                else:
                    connection.execute(
                        'UPDATE check_tasks SET last_wake_attempt_at=? WHERE task_id=?',
                        (attempt_iso, candidate['task_id']),
                    )
        except sqlite3.Error as db_error:
            if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
                return failed_ids, True, attempted
            raise
        if consecutive_failures >= cb_limit:
            break

    return failed_ids, truncated, attempted


def _commit_check_run_with_retry(
    db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
    *, exit_code, raw_stdout, raw_stderr, timed_out, aborted,
    retry_deadline, mono_fn, busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    c3_engine='python', c4_c8_engine='python',
):
    """SQLite の一時的な書き込み競合 (locked / busy) に対し、command を再実行せず残り budget 内で commit を再試行する。
    rem <= 0 では commit を試行しない (初回を含む)。各試行の busy timeout は残り時間で clamp する。
    初回時点で既に rem <= 0 の場合は commit を呼ばず、期限超過を表す sqlite3.OperationalError を送出する。"""
    retry_mono_start = mono_fn()
    retry_budget = max(0.0, retry_deadline - retry_mono_start)
    retry_real_deadline = time.monotonic() + retry_budget
    last_error = None
    while True:
        mono_rem = retry_deadline - mono_fn()
        real_rem = retry_real_deadline - time.monotonic()
        rem = min(mono_rem, real_rem)
        if rem <= 0:
            if last_error is not None:
                raise last_error
            raise sqlite3.OperationalError(
                'commit retry deadline exceeded before the first attempt'
            )
        attempt_busy_ms = min(max(0, int(busy_timeout_ms)), max(0, int(rem * 1000))) if rem > 0 else 0
        try:
            commit_kwargs = {'busy_timeout_ms': attempt_busy_ms}
            if c3_engine != 'python':
                commit_kwargs['c3_engine'] = c3_engine
            if c4_c8_engine != 'python':
                commit_kwargs['c4_c8_engine'] = c4_c8_engine
            if c3_engine != 'python' or c4_c8_engine != 'python':
                commit_kwargs['deadline'] = retry_deadline
                commit_kwargs['mono_fn'] = mono_fn
            return commit_check_run(
                db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
                exit_code=exit_code, raw_stdout=raw_stdout, raw_stderr=raw_stderr,
                timed_out=timed_out, aborted=aborted,
                **commit_kwargs,
            )
        except sqlite3.Error as db_error:
            if not _is_sqlite_retryable_contention(db_error):
                raise
            last_error = db_error
            mono_rem = retry_deadline - mono_fn()
            real_rem = retry_real_deadline - time.monotonic()
            rem = min(mono_rem, real_rem)
            if rem <= 0 or int(rem * 1000) <= 0:
                raise
            time.sleep(min(0.05, rem / 2.0))
            mono_rem = retry_deadline - mono_fn()
            real_rem = retry_real_deadline - time.monotonic()
            if min(mono_rem, real_rem) <= 0:
                raise


def _prune_work_deadline(deadline):
    """prune の作業期限。全体 deadline から finalize 用 reserve を先に確保する。"""
    if deadline is None:
        return None
    return deadline - max(0.0, CHECK_PRUNE_FINALIZE_RESERVE_SEC)


def _prune_phase_deadline(work_deadline, phase_start, ratio):
    """フェーズ開始時の残り作業予算に比率を掛けた上限を返す。ratio=1.0 で全体まで。"""
    if work_deadline is None:
        return None
    remaining = max(0.0, work_deadline - phase_start)
    return phase_start + remaining * min(1.0, max(0.0, ratio))


class _PruneBudget:
    """prune の全体 deadline と runs / ticks 各フェーズの上限を一箇所で決める。

    配分ルールはモジュール定数 (CHECK_PRUNE_*_BUDGET_RATIO / FINALIZE_RESERVE_SEC) に宣言し、
    このクラスはその計算と残り予算の判定だけを担当する。"""

    __slots__ = (
        'deadline', 'work_deadline', 'real_deadline',
        'runs_deadline', 'ticks_deadline', '_first_mono',
    )

    def __init__(self, deadline, mono_fn):
        self.deadline = deadline
        self.work_deadline = _prune_work_deadline(deadline)
        self.ticks_deadline = None
        if self.work_deadline is None:
            self.real_deadline = None
            self.runs_deadline = None
            self._first_mono = None
            return
        self._first_mono = mono_fn()
        self.real_deadline = time.monotonic() + max(0.0, self.work_deadline - self._first_mono)
        self.runs_deadline = _prune_phase_deadline(
            self.work_deadline, self._first_mono, CHECK_PRUNE_RUNS_BUDGET_RATIO,
        )

    def start_ticks(self, mono_fn=time.monotonic):
        """ticks フェーズ開始時点の残り予算から ticks の上限を決める。"""
        if self.work_deadline is None:
            self._first_mono = None
            self.ticks_deadline = None
            return None
        phase_start = mono_fn()
        self._first_mono = phase_start
        self.ticks_deadline = _prune_phase_deadline(
            self.work_deadline, phase_start, CHECK_PRUNE_TICKS_BUDGET_RATIO,
        )
        return self.ticks_deadline

    def _now(self, mono_fn):
        # フェーズ開始直後の最初のバッチだけは開始時と同じ時刻を使い、時計の二重読みを避ける。
        if self._first_mono is not None:
            now = self._first_mono
            self._first_mono = None
            return now
        return mono_fn()

    def remaining(self, phase_deadline, mono_fn=time.monotonic):
        if phase_deadline is None:
            return None
        now = self._now(mono_fn)
        return min(phase_deadline - now, self.real_deadline - time.monotonic())

    def batch_busy_ms(self, phase_deadline, busy_timeout_ms, mono_fn=time.monotonic):
        if phase_deadline is None:
            return max(0, int(busy_timeout_ms))
        remaining = self.remaining(phase_deadline, mono_fn)
        if remaining <= 0:
            return None
        return min(max(0, int(busy_timeout_ms)), int(remaining * 1000))


def prune_check_history(
    db_path, current_tick_id, cutoff_iso, *,
    batch_size=CHECK_PRUNE_BATCH, deadline=None, mono_fn=time.monotonic,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    engine='python',
):
    """30 日を超えた check_runs / check_run_events / check_ticks を小さいバッチに分けて削除する。
    deadline が指定されている場合は残り budget 内のバッチのみ実行し、DB 待ちも残り budget 内に抑え、
    保持される run を持つ親 tick は削除しない。

    runs / ticks の予算は _PruneBudget が明示的な配分 (全体 deadline、フェーズ上限、
    finalize reserve) に従って決める。"""
    _validate_core_engine_arg(engine)
    budget = _PruneBudget(deadline, mono_fn)
    runs_deadline = budget.runs_deadline

    def _validate_prune_ids(raw_ids, allowed_ids, field_name):
        ids = []
        seen = set()
        for idx, raw_id in enumerate(raw_ids):
            val = _adapter_require_int(
                raw_id,
                f'select_prune_targets.{field_name}[{idx}]',
                min_value=SQLITE_INT64_MIN,
                max_value=SQLITE_INT64_MAX,
            )
            if val not in allowed_ids:
                raise CoreAdapterError(f'select_prune_targets.{field_name}[{idx}]: id {val} not in snapshot')
            if val in seen:
                raise CoreAdapterError(f'select_prune_targets.{field_name}[{idx}]: duplicate id {val}')
            seen.add(val)
            ids.append(val)
        return ids

    while True:
        batch_busy_ms = budget.batch_busy_ms(runs_deadline, busy_timeout_ms, mono_fn)
        if batch_busy_ms is None:
            return False
        try:
            with _check_db(db_path, busy_timeout_ms=batch_busy_ms) as connection:
                connection.execute('BEGIN IMMEDIATE')
                if engine == 'rust':
                    runs_snapshot = [
                        {'id': row['id'], 'tick_id': row['tick_id'], 'started_at': row['started_at']}
                        for row in connection.execute(
                            'SELECT id, tick_id, started_at FROM check_runs WHERE started_at < ? ORDER BY id LIMIT ?',
                            (cutoff_iso, batch_size),
                        )
                    ]
                    rem = budget.remaining(runs_deadline, mono_fn)
                    if rem is not None and rem <= 0:
                        return False
                    try:
                        resp = _invoke_core_adapter(
                            {
                                'op': 'select_prune_targets',
                                'cutoff_at': cutoff_iso,
                                'current_tick_id': int(current_tick_id),
                                'batch_size': int(batch_size),
                                'runs': runs_snapshot,
                                'ticks': [],
                            },
                            op='select_prune_targets',
                            timeout=CHECK_ADAPTER_TIMEOUT_SEC if rem is None else rem,
                        )
                    except CoreAdapterTimeoutError:
                        if runs_deadline is not None and budget.remaining(runs_deadline, mono_fn) <= 0:
                            return False
                        raise
                    raw_run_ids = _adapter_require_list(resp.get('run_ids'), 'select_prune_targets.run_ids')
                    run_ids = _validate_prune_ids(raw_run_ids, {row['id'] for row in runs_snapshot}, 'run_ids')
                    if runs_snapshot and not run_ids:
                        raise CoreAdapterError('select_prune_targets returned empty run_ids for non-empty snapshot')
                    rem_after = budget.remaining(runs_deadline, mono_fn)
                    if rem_after is not None and rem_after <= 0:
                        return False
                else:
                    run_ids = [
                        row['id']
                        for row in connection.execute(
                            'SELECT id FROM check_runs WHERE started_at < ? ORDER BY id LIMIT ?',
                            (cutoff_iso, batch_size),
                        )
                    ]
                if not run_ids:
                    break
                marks = ','.join('?' * len(run_ids))
                connection.execute(f'DELETE FROM check_run_events WHERE run_id IN ({marks})', run_ids)
                connection.execute(f'DELETE FROM check_runs WHERE id IN ({marks})', run_ids)
        except sqlite3.Error as db_error:
            if runs_deadline is not None and _is_sqlite_retryable_contention(db_error):
                return False
            raise

    ticks_deadline = budget.start_ticks(mono_fn)
    while True:
        batch_busy_ms = budget.batch_busy_ms(ticks_deadline, busy_timeout_ms, mono_fn)
        if batch_busy_ms is None:
            return False
        try:
            with _check_db(db_path, busy_timeout_ms=batch_busy_ms) as connection:
                connection.execute('BEGIN IMMEDIATE')
                if engine == 'rust':
                    ticks_snapshot = [
                        {'id': row['id'], 'started_at': row['started_at'], 'has_runs': False}
                        for row in connection.execute(
                            '''SELECT ct.id, ct.started_at
                               FROM check_ticks ct
                               WHERE ct.started_at < ?
                                 AND ct.id != ?
                                 AND NOT EXISTS (SELECT 1 FROM check_runs cr WHERE cr.tick_id = ct.id)
                               ORDER BY ct.id LIMIT ?''',
                            (cutoff_iso, current_tick_id, batch_size),
                        )
                    ]
                    rem = budget.remaining(ticks_deadline, mono_fn)
                    if rem is not None and rem <= 0:
                        return False
                    try:
                        resp = _invoke_core_adapter(
                            {
                                'op': 'select_prune_targets',
                                'cutoff_at': cutoff_iso,
                                'current_tick_id': int(current_tick_id),
                                'batch_size': int(batch_size),
                                'runs': [],
                                'ticks': ticks_snapshot,
                            },
                            op='select_prune_targets',
                            timeout=CHECK_ADAPTER_TIMEOUT_SEC if rem is None else rem,
                        )
                    except CoreAdapterTimeoutError:
                        if ticks_deadline is not None and budget.remaining(ticks_deadline, mono_fn) <= 0:
                            return False
                        raise
                    raw_tick_ids = _adapter_require_list(resp.get('tick_ids'), 'select_prune_targets.tick_ids')
                    tick_ids = _validate_prune_ids(raw_tick_ids, {row['id'] for row in ticks_snapshot}, 'tick_ids')
                    if ticks_snapshot and not tick_ids:
                        raise CoreAdapterError('select_prune_targets returned empty tick_ids for non-empty snapshot')
                    rem_after = budget.remaining(ticks_deadline, mono_fn)
                    if rem_after is not None and rem_after <= 0:
                        return False
                else:
                    tick_ids = [
                        row['id']
                        for row in connection.execute(
                            '''SELECT id FROM check_ticks
                               WHERE started_at < ?
                                 AND id != ?
                                 AND NOT EXISTS (SELECT 1 FROM check_runs WHERE check_runs.tick_id = check_ticks.id)
                               ORDER BY id LIMIT ?''',
                            (cutoff_iso, current_tick_id, batch_size),
                        )
                    ]
                if not tick_ids:
                    break
                marks = ','.join('?' * len(tick_ids))
                connection.execute(f'DELETE FROM check_ticks WHERE id IN ({marks})', tick_ids)
        except sqlite3.Error as db_error:
            if ticks_deadline is not None and _is_sqlite_retryable_contention(db_error):
                return False
            raise
    return True


def run_check_tick(
    db_path, config_path, *,
    run_inbox_bin=None, wake_run_id=None,
    now_fn=None, mono_fn=time.monotonic,
    tick_budget=CHECK_TICK_BUDGET_SEC,
    wake_pass_budget=CHECK_WAKE_PASS_BUDGET_SEC,
    wake_item_timeout=CHECK_WAKE_ITEM_TIMEOUT_SEC,
    kill_grace=CHECK_KILL_GRACE_SEC,
    finalize_reserve=None,
    commit_reserve=None,
    commit_busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    deliver_fn=None,
    wake_enabled=True,
):
    """app.py check tick の本体。設計書 (issue-701-v9) の処理順 (1)〜(9) を厳密に実行する。"""
    db_path = _resolve_check_db_path(db_path)
    if tick_budget is None:
        tick_budget = CHECK_TICK_BUDGET_SEC
    if wake_pass_budget is None:
        wake_pass_budget = CHECK_WAKE_PASS_BUDGET_SEC
    if wake_item_timeout is None:
        wake_item_timeout = CHECK_WAKE_ITEM_TIMEOUT_SEC
    if kill_grace is None:
        kill_grace = CHECK_KILL_GRACE_SEC

    otel = cue_otel._otel_metrics_from_env()

    mono_start = mono_fn()
    tick_deadline = mono_start + tick_budget
    env_now = _parse_check_now_env() if now_fn is None else None
    if now_fn is not None:
        tick_started_ts = float(now_fn())
        wall_now_fn = lambda: float(now_fn())
    elif env_now is not None:
        tick_started_ts = env_now
        wall_now_fn = lambda: tick_started_ts + max(0.0, mono_fn() - mono_start)
    else:
        tick_started_ts = time.time()
        wall_now_fn = time.time
    tick_started_iso = _iso_utc(tick_started_ts)
    now_iso_fn = lambda: _iso_utc(wall_now_fn())

    # (1) flock 取得 (DB と同じ永続ディレクトリの固定 lockfile。終了時に unlink しない)
    lock_file = check_lock_path(db_path)
    lock_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    tick_result = None
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise
            # ロック不取得: WAL 切替・DDL を行わず最小の skip 記録だけ行う
            skip_id = _record_skipped_tick(db_path, tick_started_iso, wake_enabled=wake_enabled)
            if otel.enabled:
                otel.record_counter('cue.tick.runs', 1, {'status': 'skipped'})
                otel.record_histogram('cue.tick.duration', max(0.0, mono_fn() - mono_start), {'status': 'skipped'}, unit='s')
            tick_result = ({
                'tick_id': skip_id, 'status': 'skipped', 'started_at': tick_started_iso,
                'finished_at': tick_started_iso, 'wake_failed': 0, 'unnotified_tasks': 0,
                'checks_deferred': None,
            }, 0)
            return tick_result

        # (1) と (2) の間: WAL 切替と additive テーブル作成はここでのみ行う
        ensure_check_schema(db_path)

        # (2) check_ticks に status='running' で INSERT
        with _check_db(db_path) as connection:
            connection.execute('BEGIN IMMEDIATE')
            cursor = connection.execute(
                "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, NULL, 'running', 0, 0, NULL, ?)",
                (tick_started_iso, int(not wake_enabled)),
            )
            tick_id = cursor.lastrowid

        all_failed = set()
        wake_failure_reasons = []
        any_wake_truncated = False
        engine_cfg = load_core_engine_config(config_path)

        def _finalize_tick(status, exit_code, checks_deferred_val, *, error_msg=None, end_wake_skipped=False, c12_engine=None):
            nonlocal any_wake_truncated
            finished_iso = now_iso_fn()
            finalize_rem = tick_deadline - mono_fn()
            finalize_real_deadline = time.monotonic() + max(0.0, finalize_rem)
            finalize_busy_ms = min(CHECK_COMMIT_BUSY_TIMEOUT_MS, max(0, int(finalize_rem * 1000)))
            use_c12 = engine_cfg['c12'] if c12_engine is None else c12_engine
            unnotified = None
            result_status = status
            result_exit_code = exit_code
            result_error = error_msg
            result_body = None
            otel_status = None
            otel_duration = None
            end_wake_truncated = False
            adapter_failed = False

            def _finalize_rem_sec():
                return min(tick_deadline - mono_fn(), finalize_real_deadline - time.monotonic())

            def _is_finalize_budget_timeout(err):
                return isinstance(err, CoreAdapterTimeoutError) and _finalize_rem_sec() <= 0

            def _apply_local_db_error_fallback(db_err):
                nonlocal result_status, result_exit_code, result_error
                if result_status != 'config_error':
                    result_status = 'failed'
                    result_exit_code = 1
                if result_error is None:
                    result_error = str(db_err)

            if use_c12 == 'rust':
                pending_resp = None
                try:
                    with _check_db(db_path, busy_timeout_ms=finalize_busy_ms) as connection:
                        connection.execute('BEGIN IMMEDIATE')
                        unnotified = connection.execute('SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1').fetchone()[0]
                        elapsed_sec = max(0.0, mono_fn() - mono_start)
                        fin_rem = _finalize_rem_sec()
                        if fin_rem <= 0:
                            connection.execute(
                                'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                                (finished_iso, status, len(all_failed), unnotified, checks_deferred_val, tick_id),
                            )
                        else:
                            try:
                                resp = _invoke_core_adapter(
                                    {
                                        'op': 'finalize_tick',
                                        'tick_id': tick_id,
                                        'proposed_status': status,
                                        'proposed_exit_code': exit_code,
                                        'started_at': tick_started_iso,
                                        'finished_at': finished_iso,
                                        'checks_deferred': checks_deferred_val,
                                        'wake_failed': len(all_failed),
                                        'unnotified_tasks': unnotified,
                                        'elapsed_sec': elapsed_sec,
                                        'error_msg': error_msg,
                                        'db_error': None,
                                        'end_wake_skipped': bool(end_wake_skipped),
                                    },
                                    op='finalize_tick',
                                    timeout=fin_rem,
                                )
                                _adapter_validate_finalize_tick(
                                    resp,
                                    expect_tick_update=True,
                                    expected_tick_id=tick_id,
                                    proposed_status=status,
                                    proposed_exit_code=exit_code,
                                )
                            except CoreAdapterError as adapter_error:
                                if _is_finalize_budget_timeout(adapter_error):
                                    connection.execute(
                                        'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                                        (finished_iso, status, len(all_failed), unnotified, checks_deferred_val, tick_id),
                                    )
                                else:
                                    adapter_failed = True
                                    result_status = 'failed'
                                    result_exit_code = 1
                                    result_error = f'{error_msg}; {adapter_error}' if error_msg is not None else str(adapter_error)
                                    print(f'error: failed to finalize check tick {tick_id} via core adapter: {adapter_error}', file=sys.stderr)
                                    connection.execute(
                                        'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                                        (finished_iso, 'failed', len(all_failed), unnotified, checks_deferred_val, tick_id),
                                    )
                            else:
                                tu = resp['tick_update']
                                connection.execute(
                                    'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                                    (tu['finished_at'], tu['status'], tu['wake_failed'], tu['unnotified_tasks'], tu['checks_deferred'], tick_id),
                                )
                                pending_resp = resp
                except sqlite3.Error as db_error:
                    print(f'error: failed to finalize check tick {tick_id}: {db_error}', file=sys.stderr)
                    if not adapter_failed:
                        fin_rem = _finalize_rem_sec()
                        if fin_rem <= 0:
                            _apply_local_db_error_fallback(db_error)
                        else:
                            try:
                                resp = _invoke_core_adapter(
                                    {
                                        'op': 'finalize_tick',
                                        'tick_id': tick_id,
                                        'proposed_status': status,
                                        'proposed_exit_code': exit_code,
                                        'started_at': tick_started_iso,
                                        'finished_at': finished_iso,
                                        'checks_deferred': checks_deferred_val,
                                        'wake_failed': len(all_failed),
                                        'unnotified_tasks': unnotified,
                                        'elapsed_sec': max(0.0, mono_fn() - mono_start),
                                        'error_msg': error_msg,
                                        'db_error': str(db_error),
                                        'end_wake_skipped': bool(end_wake_skipped),
                                    },
                                    op='finalize_tick',
                                    timeout=fin_rem,
                                )
                                _adapter_validate_finalize_tick(
                                    resp,
                                    expect_tick_update=False,
                                    expected_tick_id=tick_id,
                                    proposed_status=status,
                                    proposed_exit_code=exit_code,
                                )
                                result_body = resp['result_body']
                                result_status = result_body['status']
                                result_exit_code = int(resp['exit_code'])
                                result_error = result_body.get('error')
                                end_wake_truncated = bool(resp['end_wake_truncated'])
                                otel_status = resp['otel']['status']
                                otel_duration = float(resp['otel']['duration_sec'])
                            except CoreAdapterError as adapter_error:
                                if _is_finalize_budget_timeout(adapter_error):
                                    _apply_local_db_error_fallback(db_error)
                                else:
                                    print(f'error: failed to finalize check tick {tick_id} via core adapter: {adapter_error}', file=sys.stderr)
                                    result_status = 'failed'
                                    result_exit_code = 1
                                    result_error = f'{error_msg}; {db_error}; {adapter_error}' if error_msg is not None else f'{db_error}; {adapter_error}'
                    else:
                        if result_status != 'config_error':
                            result_status = 'failed'
                            result_exit_code = 1
                        result_error = f'{result_error}; {db_error}' if result_error is not None else str(db_error)
                else:
                    if pending_resp is not None:
                        result_body = pending_resp['result_body']
                        result_status = result_body['status']
                        result_exit_code = int(pending_resp['exit_code'])
                        result_error = result_body.get('error')
                        end_wake_truncated = bool(pending_resp['end_wake_truncated'])
                        otel_status = pending_resp['otel']['status']
                        otel_duration = float(pending_resp['otel']['duration_sec'])
            else:
                try:
                    with _check_db(db_path, busy_timeout_ms=finalize_busy_ms) as connection:
                        connection.execute('BEGIN IMMEDIATE')
                        unnotified = connection.execute('SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1').fetchone()[0]
                        connection.execute(
                            'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                            (finished_iso, status, len(all_failed), unnotified, checks_deferred_val, tick_id),
                        )
                except sqlite3.Error as db_error:
                    print(f'error: failed to finalize check tick {tick_id}: {db_error}', file=sys.stderr)
                    _apply_local_db_error_fallback(db_error)

            if result_body is None:
                if end_wake_skipped and (unnotified is None or unnotified > 0):
                    end_wake_truncated = True
                result_body = {
                    'tick_id': tick_id, 'status': result_status, 'started_at': tick_started_iso,
                    'finished_at': finished_iso, 'wake_failed': len(all_failed),
                    'unnotified_tasks': unnotified, 'checks_deferred': checks_deferred_val,
                }
                if result_error is not None:
                    result_body['error'] = result_error
                otel_status = result_status
                otel_duration = max(0.0, mono_fn() - mono_start)

            if end_wake_truncated:
                any_wake_truncated = True

            if all_failed or (wake_enabled and any_wake_truncated):
                if engine_cfg['c11'] == 'rust':
                    fmt_rem = _finalize_rem_sec()
                    if fmt_rem <= 0:
                        formatted_reasons = _format_wake_failure_reasons(wake_failure_reasons)
                    else:
                        try:
                            formatted_reasons = _format_wake_failure_reasons(wake_failure_reasons, engine='rust', timeout=fmt_rem)
                        except CoreAdapterError as adapter_error:
                            if _is_finalize_budget_timeout(adapter_error):
                                formatted_reasons = _format_wake_failure_reasons(wake_failure_reasons)
                            else:
                                combined_reasons = [*wake_failure_reasons, f'wake_format_reasons failed: {adapter_error}']
                                formatted_reasons = ' reasons=[' + '; '.join(_sanitize_wake_failure_reason(r) for r in combined_reasons) + ']'
                else:
                    formatted_reasons = _format_wake_failure_reasons(wake_failure_reasons)
                print(
                    f'warning: check tick wake issue (wake_failed={len(all_failed)}, truncated={any_wake_truncated}, unnotified={unnotified})'
                    f'{formatted_reasons}',
                    file=sys.stderr,
                )

            if otel.enabled:
                otel.record_counter('cue.tick.runs', 1, {'status': otel_status})
                otel.record_histogram('cue.tick.duration', otel_duration, {'status': otel_status}, unit='s')
            return result_body, result_exit_code

        # (3) tick 開始時 wake (config 検査より前に行う)
        try:
            start_wake_kwargs = {'engine': 'rust'} if engine_cfg['c11'] == 'rust' else {}
            start_failed, start_truncated, _ = run_wake_pass(
                db_path, now_iso_fn=now_iso_fn, mono_fn=mono_fn,
                run_inbox_bin=run_inbox_bin, wake_run_id=wake_run_id,
                pass_budget=wake_pass_budget, item_timeout=wake_item_timeout,
                deliver_fn=deliver_fn,
                busy_timeout_ms=commit_busy_timeout_ms,
                failed_ids_out=all_failed,
                delivery_enabled=wake_enabled,
                failure_reasons_out=wake_failure_reasons,
                **start_wake_kwargs,
            )
        except sqlite3.Error as db_error:
            any_wake_truncated = True
            print(f'error: failed during start wake pass for check tick {tick_id}: {db_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(db_error))
            return tick_result
        all_failed |= start_failed
        any_wake_truncated = start_truncated

        # (4) checkout 検査と TOML 読込・検証
        try:
            if not config_path:
                raise CheckConfigError('--config または CUE_CHECKS_CONFIG を指定してください')
            loaded_cfg = load_and_validate_checks_config(config_path, mono_fn=mono_fn)
            if len(loaded_cfg) == 4:
                _checkout_root, config_dir, checks_cfg, stagnation_cfg = loaded_cfg
            else:
                _checkout_root, config_dir, checks_cfg, stagnation_cfg, engine_cfg = loaded_cfg
        except CheckConfigError as error:
            # config_error: (5)〜(8) を飛ばし、(9) は必ず実行。軽量ローダの未検証 c12 は使わない。
            print(f'error: check tick config_error: {error}', file=sys.stderr)
            tick_result = _finalize_tick('config_error', 1, None, error_msg=str(error), c12_engine='python')
            return tick_result
        except CoreAdapterError as adapter_error:
            print(f'error: failed to validate checks config for check tick {tick_id}: {adapter_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(adapter_error), c12_engine='python')
            raise

        effective_reserve = (
            min(CHECK_FINALIZE_RESERVE_SEC, max(0.0, float(tick_budget) * 0.1))
            if finalize_reserve is None
            else min(max(0.0, float(finalize_reserve)), max(0.0, float(tick_budget)))
        )
        end_work_deadline = max(mono_start, tick_deadline - effective_reserve)

        # (5) checks テーブルの鏡同期 (DB 待ち時間は end_work_deadline までの残り作業時間で上限する)
        mirror_rem = end_work_deadline - mono_fn()
        if mirror_rem <= 0:
            tick_result = _finalize_tick('aborted', 0, None)
            return tick_result
        mirror_busy_ms = min(max(0, int(commit_busy_timeout_ms)), max(0, int(mirror_rem * 1000)))
        try:
            sync_kwargs = (
                {'engine': 'rust', 'deadline': end_work_deadline, 'mono_fn': mono_fn}
                if engine_cfg['c1'] == 'rust'
                else {}
            )
            sync_checks_mirror(
                db_path, checks_cfg, now_iso_fn(),
                busy_timeout_ms=mirror_busy_ms,
                **sync_kwargs,
            )
        except sqlite3.Error as db_error:
            print(f'error: failed to sync checks mirror for check tick {tick_id}: {db_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(db_error))
            return tick_result
        except CoreAdapterError as adapter_error:
            print(f'error: failed to sync checks mirror for check tick {tick_id}: {adapter_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(adapter_error))
            raise

        # (6) due な check の実行
        try:
            select_kwargs = (
                {'engine': 'rust', 'deadline': end_work_deadline, 'mono_fn': mono_fn}
                if engine_cfg['c2'] == 'rust'
                else {}
            )
            due_checks = select_due_checks(db_path, checks_cfg, tick_started_ts, **select_kwargs)
        except CoreAdapterError as adapter_error:
            print(f'error: failed to select due checks for check tick {tick_id}: {adapter_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(adapter_error))
            raise
        work_budget = max(0.0, end_work_deadline - mono_start)
        effective_commit_reserve = (
            min(CHECK_COMMIT_RESERVE_SEC, work_budget * 0.1)
            if commit_reserve is None
            else min(max(0.0, float(commit_reserve)), work_budget)
        )
        commit_start_deadline = max(mono_start, end_work_deadline - effective_commit_reserve)
        pre_commit_budget = max(0.0, commit_start_deadline - mono_start)
        max_cleanup_sec = max(0.0, float(kill_grace)) + CHECK_KILL_WAIT_SEC + CHECK_DRAIN_JOIN_SEC
        effective_cleanup_reserve = min(max_cleanup_sec, pre_commit_budget * 0.5)
        exec_deadline = max(mono_start, commit_start_deadline - effective_cleanup_reserve)
        checks_deferred = 0
        tick_status = 'ok'
        tick_exit_code = 0

        if (exec_deadline - mono_fn()) <= 0:
            # step (6) 開始時点で実行・cleanup・保存予算の残り時間 0 以下: 0 件実行、全件 checks_deferred、status=aborted
            checks_deferred = len(due_checks)
            tick_status = 'aborted'
        else:
            for idx, chk in enumerate(due_checks):
                remaining = exec_deadline - mono_fn()
                if idx == 0:
                    if remaining <= 0:
                        checks_deferred += len(due_checks) - idx
                        tick_status = 'aborted'
                        break
                else:
                    if remaining < chk['timeout']:
                        checks_deferred += 1
                        continue

                actual_started_iso = now_iso_fn()
                launch_state = {'refused': False}
                cmd_mono_start = mono_fn() if otel.enabled else None
                exit_code, raw_stdout, raw_stderr, timed_out, aborted = run_check_command(
                    chk, config_dir, exec_deadline, db_path=db_path,
                    mono_fn=mono_fn, kill_grace=kill_grace,
                    cleanup_deadline=commit_start_deadline, launch_state=launch_state,
                )
                if aborted and launch_state['refused']:
                    # 起動直前ガードで未着手となった due check は step (6) 開始時・ループ前ガードと
                    # 同一規則 (issue-701-v9) で記録せず checks_deferred に計上する。
                    checks_deferred += len(due_checks) - idx
                    if idx == 0:
                        tick_status = 'aborted'
                    break
                cmd_duration = max(0.0, mono_fn() - cmd_mono_start) if otel.enabled else None
                finished_run_iso = now_iso_fn()
                try:
                    retry_kwargs = {}
                    if engine_cfg['c3'] != 'python':
                        retry_kwargs['c3_engine'] = engine_cfg['c3']
                    if engine_cfg['c4_c8'] != 'python':
                        retry_kwargs['c4_c8_engine'] = engine_cfg['c4_c8']
                    run_result = _commit_check_run_with_retry(
                        db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_run_iso,
                        exit_code=exit_code, raw_stdout=raw_stdout, raw_stderr=raw_stderr,
                        timed_out=timed_out, aborted=aborted,
                        retry_deadline=end_work_deadline, mono_fn=mono_fn,
                        busy_timeout_ms=commit_busy_timeout_ms,
                        **retry_kwargs,
                    )
                except sqlite3.Error as db_error:
                    if otel.enabled:
                        otel.record_histogram('cue.check.duration', cmd_duration, {'check': chk['name']}, unit='s')
                    print(f"error: failed to commit check run {chk['name']!r}: {db_error}", file=sys.stderr)
                    checks_deferred += len(due_checks) - idx - 1
                    tick_status = 'failed'
                    tick_exit_code = 1
                    break
                except CoreAdapterError as adapter_error:
                    if otel.enabled:
                        otel.record_histogram('cue.check.duration', cmd_duration, {'check': chk['name']}, unit='s')
                    print(f"error: failed to commit check run {chk['name']!r}: {adapter_error}", file=sys.stderr)
                    checks_deferred += len(due_checks) - idx - 1
                    tick_result = _finalize_tick('failed', 1, checks_deferred, error_msg=str(adapter_error))
                    raise

                if otel.enabled:
                    otel.record_counter('cue.check.runs', 1, {'check': chk['name'], 'outcome': run_result['outcome']})
                    otel.record_histogram('cue.check.duration', cmd_duration, {'check': chk['name']}, unit='s')
                    created_count = len(run_result.get('created_task_ids', ()))
                    if created_count > 0:
                        otel.record_counter('cue.tasks.created', created_count, {'kind': 'monitor', 'source': 'check'})

                if run_result['outcome'] == 'aborted':
                    checks_deferred += len(due_checks) - idx - 1
                    tick_status = 'aborted'
                    break

        # (6.5) check 由来未完了タスク (lane != 'done') の滞留検出 (step (6) が ok の残り予算内で行う)
        # 検出より先に終了時 wake の予算 (wake_pass_budget) を確保し、検出はその手前までに制限する。
        # 確保分しか残っていない tick では検出を次の tick に回す (候補は残るので通知は失われない)。
        stagnation_failed = None
        end_wake_reserve = max(0.0, float(wake_pass_budget))
        stagnation_deadline = end_work_deadline - end_wake_reserve
        if tick_status == 'ok':
            stagnation_rem = stagnation_deadline - mono_fn()
            if stagnation_rem > 0:
                stagnation_busy_ms = min(
                    max(0, int(commit_busy_timeout_ms)), max(0, int(stagnation_rem * 1000)),
                )
                try:
                    stag_kwargs = (
                        {'engine': 'rust', 'deadline': stagnation_deadline, 'mono_fn': mono_fn}
                        if engine_cfg['c10'] == 'rust'
                        else {}
                    )
                    stagnation_result = detect_task_stagnation(
                        db_path, tick_started_ts, stagnation_cfg,
                        busy_timeout_ms=stagnation_busy_ms,
                        **stag_kwargs,
                    )
                    if otel.enabled and isinstance(stagnation_result, dict) and stagnation_result.get('action') == 'created':
                        otel.record_counter('cue.tasks.created', 1, {'kind': 'monitor', 'source': 'stagnation'})
                except (sqlite3.Error, CoreAdapterError) as err:
                    # 任意の検出失敗で、確定済み check タスクの終了時 wake まで落とさない。
                    # 失敗は tick の最終 status に残す。
                    print(f'error: failed to detect task stagnation for check tick {tick_id}: {err}', file=sys.stderr)
                    stagnation_failed = str(err)

        # (7) tick 終了時 wake と (8) prune (step (6) が aborted / failed の場合は飛ばす。
        # end 側の任意作業は tick の残り budget (finalize 予約を除く) 内に制限する)
        end_wake_skipped_by_budget = False
        if tick_status == 'ok':
            remaining_for_end = max(0.0, end_work_deadline - mono_fn())
            if remaining_for_end > 0:
                end_wake_budget = min(wake_pass_budget, remaining_for_end)
                end_wake_kwargs = {'engine': 'rust'} if engine_cfg['c11'] == 'rust' else {}
                end_failed, end_truncated, _ = run_wake_pass(
                    db_path, now_iso_fn=now_iso_fn, mono_fn=mono_fn,
                    run_inbox_bin=run_inbox_bin, wake_run_id=wake_run_id,
                    skip_task_ids=start_failed,
                    pass_budget=end_wake_budget, item_timeout=wake_item_timeout,
                    deliver_fn=deliver_fn,
                    busy_timeout_ms=commit_busy_timeout_ms,
                    stop_on_db_contention=True,
                    failed_ids_out=all_failed,
                    delivery_enabled=wake_enabled,
                    failure_reasons_out=wake_failure_reasons,
                    **end_wake_kwargs,
                )
                all_failed |= end_failed
                any_wake_truncated = any_wake_truncated or end_truncated
            else:
                end_wake_skipped_by_budget = True

            if mono_fn() < end_work_deadline:
                cutoff_iso = _iso_utc(tick_started_ts - CHECK_RETENTION_DAYS * 86400)
                try:
                    prune_kwargs = {'engine': 'rust'} if engine_cfg['c12'] == 'rust' else {}
                    prune_check_history(
                        db_path, tick_id, cutoff_iso,
                        deadline=end_work_deadline, mono_fn=mono_fn,
                        **prune_kwargs,
                    )
                except CoreAdapterError as adapter_error:
                    print(f'error: failed to prune check history for check tick {tick_id}: {adapter_error}', file=sys.stderr)
                    tick_result = _finalize_tick('failed', 1, checks_deferred, end_wake_skipped=end_wake_skipped_by_budget, error_msg=str(adapter_error))
                    raise

        if stagnation_failed is not None and tick_status == 'ok':
            tick_status = 'failed'
            tick_exit_code = 1

        # (9) check_ticks を最終 status に UPDATE (DB 待ちも公称 tick_deadline 内に制限)
        tick_result = _finalize_tick(
            tick_status, tick_exit_code, checks_deferred,
            end_wake_skipped=end_wake_skipped_by_budget,
            error_msg=stagnation_failed if stagnation_failed is not None and tick_status == 'failed' else None,
        )
        return tick_result
    finally:
        with suppress(OSError):
            os.close(lock_fd)
        if tick_result is not None:
            if otel.enabled:
                cue_gauges._record_cue_task_gauges(
                    otel,
                    db_path,
                    readonly_db=_check_readonly_db,
                    table_exists=_table_exists,
                    now_fn=wall_now_fn,
                )
            otel.flush()


@contextmanager
def _check_readonly_db(db_path):
    """読み取り専用の接続。WAL 切替・DDL・DB 新規作成を行わない。"""
    target = _resolve_check_db_path(db_path)
    try:
        target.stat()
    except (FileNotFoundError, NotADirectoryError):
        yield None
        return
    connection = sqlite3.connect(target.as_uri() + '?mode=ro', timeout=5.0, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        with suppress(sqlite3.Error):
            connection.rollback()
        connection.close()


def check_event_keys(db_path, check_name, keys, *, engine='python'):
    _validate_core_engine_arg(engine)
    if engine == 'rust':
        raw_keys = list(keys)
        unique_keys = list(dict.fromkeys(raw_keys))
        with _check_readonly_db(db_path) as connection:
            if connection is None:
                check_tasks = None
            else:
                connection.execute('BEGIN')
                if not _table_exists(connection, 'check_tasks'):
                    check_tasks = None
                elif not unique_keys:
                    check_tasks = []
                else:
                    matched_keys = []
                    for start in range(0, len(unique_keys), 500):
                        chunk = unique_keys[start:start + 500]
                        marks = ','.join('?' * len(chunk))
                        matched_keys.extend(
                            row['dedup_key']
                            for row in connection.execute(
                                f'''SELECT DISTINCT dedup_key
                                    FROM check_tasks
                                    WHERE check_name=? AND kind='event' AND dedup_key IN ({marks})''',
                                (check_name, *chunk),
                            )
                        )
                    check_tasks = [
                        {'check_name': check_name, 'kind': 'event', 'dedup_key': dk}
                        for dk in matched_keys
                    ]
        resp = _invoke_core_adapter(
            {
                'op': 'check_event_keys',
                'check_name': check_name,
                'keys': raw_keys,
                'check_tasks': check_tasks,
            },
            op='check_event_keys',
        )
        _adapter_require_bool(resp.get('table_present'), 'check_event_keys.table_present')
        out_keys = _adapter_require_list(resp.get('keys'), 'check_event_keys.keys')
        for idx, k in enumerate(out_keys):
            _adapter_require_str(k, f'check_event_keys.keys[{idx}]')
        return out_keys

    with _check_readonly_db(db_path) as connection:
        if connection is None:
            return []
        connection.execute('BEGIN')
        if not _table_exists(connection, 'check_tasks'):
            return []
        # 完了後も照合するため、起票時に確定した行をタスクの lane によらず読む。
        # Rust 経路と同じく 500 件ずつまとめて照合し、入力順 (重複は初出のみ) を保って返す。
        unique_keys = list(dict.fromkeys(keys))
        if not unique_keys:
            return []
        matched = set()
        for start in range(0, len(unique_keys), 500):
            chunk = unique_keys[start:start + 500]
            marks = ','.join('?' * len(chunk))
            matched.update(
                row['dedup_key']
                for row in connection.execute(
                    f'''SELECT DISTINCT dedup_key FROM check_tasks
                        WHERE check_name=? AND kind='event' AND dedup_key IN ({marks})''',
                    (check_name, *chunk),
                )
            )
        return [key for key in unique_keys if key in matched]


def _latest_check_runs(connection):
    """check ごとの直近の実行 (check_runs の最大 id) を返す。Board の読み取り専用表示に使う。"""
    if not _table_exists(connection, 'check_runs'):
        return {}
    rows = connection.execute(
        '''SELECT check_name, started_at, finished_at, exit_code, outcome
           FROM check_runs
           WHERE id IN (SELECT MAX(id) FROM check_runs GROUP BY check_name)'''
    ).fetchall()
    return {
        row['check_name']: {
            'started_at': row['started_at'],
            'finished_at': row['finished_at'],
            'exit_code': row['exit_code'],
            'outcome': row['outcome'],
        }
        for row in rows
    }


CHECK_LIST_FIELDS = (
    'name', 'enabled', 'interval', 'command', 'skill', 'timeout', 'fault_threshold',
)


def check_list_data(db_path, *, include_diagnostics=False, engine='python'):
    """Board が表示する項目だけを返す。env などの内部 mirror 設定は公開しない。

    CLI の `check list` は include_diagnostics=True で故障回数も返し、故障の診断表示を保つ。
    HTTP API の既定の戻り値には含めない。
    """
    _validate_core_engine_arg(engine)
    if engine == 'rust':
        with _check_readonly_db(db_path) as connection:
            if connection is None:
                checks_rows = None
                run_rows = None
            else:
                connection.execute('BEGIN')
                if _table_exists(connection, 'checks'):
                    checks_rows = [
                        {
                            'name': row['name'],
                            'enabled': row['enabled'],
                            'interval': row['interval'],
                            'command': row['command'],
                            'skill': row['skill'],
                            'timeout': row['timeout'],
                            'fault_threshold': row['fault_threshold'],
                            'fault_count': row['fault_count'],
                            'toml_order': row['toml_order'],
                        }
                        for row in connection.execute(
                            'SELECT name, enabled, interval, command, skill, timeout, fault_threshold, fault_count, toml_order FROM checks'
                        )
                    ]
                else:
                    checks_rows = None
                if _table_exists(connection, 'check_runs'):
                    run_rows = [
                        {
                            'id': row['id'],
                            'check_name': row['check_name'],
                            'started_at': row['started_at'],
                            'finished_at': row['finished_at'],
                            'exit_code': row['exit_code'],
                            'outcome': row['outcome'],
                        }
                        for row in connection.execute(
                            '''SELECT id, check_name, started_at, finished_at, exit_code, outcome
                               FROM check_runs
                               WHERE id IN (SELECT MAX(id) FROM check_runs GROUP BY check_name)'''
                        )
                    ]
                else:
                    run_rows = None
        resp = _invoke_core_adapter(
            {
                'op': 'check_list_data',
                'include_diagnostics': bool(include_diagnostics),
                'checks': checks_rows,
                'check_runs': run_rows,
            },
            op='check_list_data',
        )
        _adapter_require_bool(_adapter_require_key(resp, 'table_present', 'check_list_data'), 'check_list_data.table_present')
        checks_out = _adapter_require_list(_adapter_require_key(resp, 'checks', 'check_list_data'), 'check_list_data.checks')
        for idx, item in enumerate(checks_out):
            ctx = f'check_list_data.checks[{idx}]'
            _adapter_require_dict(item, ctx)
            _adapter_require_str(_adapter_require_key(item, 'name', ctx), f'{ctx}.name')
            _adapter_require_bool(_adapter_require_key(item, 'enabled', ctx), f'{ctx}.enabled')
            _adapter_require_num(_adapter_require_key(item, 'interval', ctx), f'{ctx}.interval', exclusive_min=0.0)
            _adapter_require_str(_adapter_require_key(item, 'command', ctx), f'{ctx}.command')
            _adapter_require_str(_adapter_require_key(item, 'skill', ctx), f'{ctx}.skill')
            _adapter_require_num(_adapter_require_key(item, 'timeout', ctx), f'{ctx}.timeout', exclusive_min=0.0)
            _adapter_require_int(_adapter_require_key(item, 'fault_threshold', ctx), f'{ctx}.fault_threshold', min_value=1, max_value=SQLITE_INT64_MAX)
            last_run = _adapter_require_key(item, 'last_run', ctx)
            if last_run is not None:
                lr_ctx = f'{ctx}.last_run'
                _adapter_require_dict(last_run, lr_ctx)
                _adapter_require_str(_adapter_require_key(last_run, 'started_at', lr_ctx), f'{lr_ctx}.started_at')
                _adapter_require_str(_adapter_require_key(last_run, 'finished_at', lr_ctx), f'{lr_ctx}.finished_at')
                lr_ec = _adapter_require_key(last_run, 'exit_code', lr_ctx)
                if lr_ec is not None:
                    _adapter_require_int(lr_ec, f'{lr_ctx}.exit_code', min_value=SQLITE_INT64_MIN, max_value=SQLITE_INT64_MAX)
                _adapter_require_str(_adapter_require_key(last_run, 'outcome', lr_ctx), f'{lr_ctx}.outcome')
            if include_diagnostics:
                _adapter_require_int(_adapter_require_key(item, 'fault_count', ctx), f'{ctx}.fault_count', min_value=0, max_value=SQLITE_INT64_MAX)
            elif 'fault_count' in item:
                raise CoreAdapterError(f'{ctx}: unexpected fault_count when include_diagnostics=false')
        return {'checks': checks_out}

    with _check_readonly_db(db_path) as connection:
        if connection is None:
            return {'checks': []}
        connection.execute('BEGIN')
        if not _table_exists(connection, 'checks'):
            return {'checks': []}
        latest_runs = _latest_check_runs(connection)
        rows = connection.execute(
            'SELECT name, enabled, interval, command, skill, timeout, fault_threshold, fault_count '
            'FROM checks ORDER BY enabled DESC, toml_order ASC, name ASC'
        ).fetchall()
        items = []
        for row in rows:
            item = {key: row[key] for key in CHECK_LIST_FIELDS}
            item['enabled'] = bool(item['enabled'])
            item['last_run'] = latest_runs.get(item['name'])
            if include_diagnostics:
                item['fault_count'] = row['fault_count']
            items.append(item)
        return {'checks': items}


def format_check_list(data):
    checks = data['checks']
    if not checks:
        return '登録されている check はありません'
    lines = []
    for item in checks:
        state = 'enabled' if item['enabled'] else 'disabled'
        last_run = item['last_run'] or {}
        outcome = last_run.get('outcome') or '-'
        started = last_run.get('started_at') or '-'
        # CLI は診断用に故障回数も表示する。HTTP API 向けの data はここを通らない。
        if 'fault_count' in item:
            faults = f" faults={item['fault_count']}/{item['fault_threshold']}"
        else:
            faults = f" fault_threshold={item['fault_threshold']}"
        lines.append(
            f"- {item['name']} [{state}] interval={item['interval']}s timeout={item['timeout']}s "
            f"skill={item['skill']} last={outcome} ({started}){faults}"
        )
    return '\n'.join(lines)


# SQL 側の文字列比較は候補を絞るためだけに使い、24h 判定は必ず epoch で行う。
# offset は最大 24h なので、境界より 2 日広く取れば数値上の取りこぼしはない。
def _round_ts_micros_ties_even(ts):
    if not math.isfinite(ts):
        return ts
    frac_part, int_part = math.modf(ts)
    total_micros = int(int_part) * 1_000_000 + round(frac_part * 1_000_000.0)
    return total_micros / 1_000_000


def _status_window_bounds(now_ts):
    cutoff_ts = _round_ts_micros_ties_even(now_ts - 86400.0)
    # SQL のプレフィルタはオフセット (-23:59:59) と区切り (' ', 'T', 基本形式) を跨いでも
    # cutoff_ts 以降の正当な ISO-8601 行を取りこぼさないよう、1 日前の UTC 日付 (YYYY-MM-DD) で絞る。
    prefilter_ts = cutoff_ts - 86400.0
    if prefilter_ts >= _MIN_UTC_TIMESTAMP:
        prefilter_date = _iso_utc(prefilter_ts)[:10]
    else:
        prefilter_date = None
    return cutoff_ts, prefilter_date


_VALID_STATUS_TICK_STATUSES = frozenset({
    'running',
    'skipped',
    'ok',
    'aborted',
    'config_error',
    'failed',
})


def _parse_nonneg_int(value):
    if isinstance(value, bool):
        return None
    if not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _is_valid_status_tick_row(row):
    if row['status'] not in _VALID_STATUS_TICK_STATUSES:
        return False
    if _safe_parse_iso_ts(row['started_at']) is None:
        return False
    if row['finished_at'] is not None and _safe_parse_iso_ts(row['finished_at']) is None:
        return False
    wake_disabled = row['wake_disabled']
    if isinstance(wake_disabled, bool) or not isinstance(wake_disabled, int) or wake_disabled not in (0, 1):
        return False
    if _parse_nonneg_int(row['wake_failed']) is None or _parse_nonneg_int(row['unnotified_tasks']) is None:
        return False
    if row['checks_deferred'] is not None and _parse_nonneg_int(row['checks_deferred']) is None:
        return False
    return True


def _status_recent_ticks_desc(connection, wake_disabled_col, effective_limit):
    rows = []
    for row in connection.execute(
        f'SELECT id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, {wake_disabled_col} '
        'FROM check_ticks ORDER BY id DESC'
    ):
        if not _is_valid_status_tick_row(row):
            continue
        rows.append(
            {
                'id': row['id'],
                'started_at': row['started_at'],
                'finished_at': row['finished_at'],
                'status': row['status'],
                'wake_failed': int(row['wake_failed']),
                'unnotified_tasks': int(row['unnotified_tasks']),
                'checks_deferred': int(row['checks_deferred']) if row['checks_deferred'] is not None else None,
                'wake_disabled': int(row['wake_disabled']),
            }
        )
        if len(rows) >= effective_limit:
            break
    return rows


def _status_deferred_summary(connection, table, column, cutoff_ts, prefilter_date, wake_disabled_col='0 AS wake_disabled'):
    total = 0
    observed = 0
    if table == 'check_ticks':
        query = (
            f'SELECT id, started_at, finished_at, status, wake_failed, unnotified_tasks, '
            f'{column} AS checks_deferred, {wake_disabled_col} FROM check_ticks'
        )
    else:
        query = f'SELECT started_at, {column} AS deferred FROM {table}'
    params = ()
    if prefilter_date is not None:
        query += ' WHERE started_at >= ?'
        params = (prefilter_date,)
    for row in connection.execute(query, params):
        if table == 'check_ticks':
            raw = row['checks_deferred']
            if raw is None:
                continue
            if not _is_valid_status_tick_row(row):
                continue
            deferred_val = int(raw)
        else:
            raw = row['deferred']
            if raw is None:
                continue
            deferred_val = _parse_nonneg_int(raw)
            if deferred_val is None:
                continue
        started_ts = _safe_parse_iso_ts(row['started_at'])
        if started_ts is None or started_ts < cutoff_ts:
            continue
        total += deferred_val
        if deferred_val > 0:
            observed += 1
    return total, observed


def _status_tick_summary(connection, wake_disabled_col, cutoff_ts, prefilter_date):
    last_ok_tick_at = None
    for row in connection.execute(
        f'SELECT id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, {wake_disabled_col} '
        "FROM check_ticks WHERE status='ok' ORDER BY id DESC"
    ):
        if _is_valid_status_tick_row(row):
            last_ok_tick_at = row['finished_at'] if row['finished_at'] is not None else row['started_at']
            break

    latest_holder = None
    for row in connection.execute(
        f'SELECT id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, {wake_disabled_col} '
        "FROM check_ticks WHERE status != 'skipped' ORDER BY id DESC"
    ):
        if _is_valid_status_tick_row(row):
            latest_holder = row
            break

    if latest_holder is not None:
        running_leftover = 0
        for row in connection.execute(
            f'SELECT id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, {wake_disabled_col} '
            "FROM check_ticks WHERE status='running' AND id < ?",
            (latest_holder['id'],),
        ):
            if _is_valid_status_tick_row(row):
                running_leftover += 1
        running_in_progress = 1 if latest_holder['status'] == 'running' else 0
    else:
        running_leftover = 0
        running_in_progress = 0

    last_completed_wake_failed = None
    for row in connection.execute(
        f'SELECT id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, {wake_disabled_col} '
        "FROM check_ticks WHERE status IN ('ok', 'aborted', 'config_error', 'failed') ORDER BY id DESC"
    ):
        if _is_valid_status_tick_row(row):
            last_completed_wake_failed = int(row['wake_failed'])
            break

    deferred_total, deferred_ticks = _status_deferred_summary(
        connection,
        'check_ticks',
        'checks_deferred',
        cutoff_ts,
        prefilter_date,
        wake_disabled_col=wake_disabled_col,
    )
    return {
        'last_ok_tick_at': last_ok_tick_at,
        'running_leftover_count': running_leftover,
        'running_in_progress_count': running_in_progress,
        'last_completed_wake_failed': last_completed_wake_failed,
        'checks_deferred_24h': {
            'total': deferred_total,
            'ticks': deferred_ticks,
        },
    }


def _iter_valid_status_checks(connection, *, enabled_only=False):
    query = 'SELECT name, enabled, interval, last_started, last_actual_started_at, last_outcome FROM checks'
    if enabled_only:
        query += ' WHERE enabled=1'
    for row in connection.execute(query):
        name = row['name']
        if not isinstance(name, str) or not name.strip() or '\x00' in name:
            continue
        enabled = row['enabled']
        if isinstance(enabled, bool) or not isinstance(enabled, int) or enabled not in (0, 1):
            continue
        raw_interval = row['interval']
        if isinstance(raw_interval, bool):
            continue
        try:
            interval_val = float(raw_interval)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(interval_val) or interval_val <= 0.0:
            continue
        last_started = row['last_started']
        last_actual = row['last_actual_started_at']
        last_outcome = row['last_outcome']
        if (
            (last_started is not None and not isinstance(last_started, str))
            or (last_actual is not None and not isinstance(last_actual, str))
            or (last_outcome is not None and not isinstance(last_outcome, str))
        ):
            continue
        if enabled:
            if (
                last_started is not None
                and last_actual is not None
                and last_outcome is not None
            ):
                base_iso = (
                    last_started
                    if last_outcome in CHECK_SUCCESS_OUTCOMES
                    else last_actual
                )
                if _safe_parse_iso_ts(base_iso) is None:
                    continue
        yield row, interval_val


def check_status_data(db_path, *, limit=20, now_fn=None, engine='python'):
    _validate_core_engine_arg(engine)
    env_now = _parse_check_now_env() if now_fn is None else None
    now_ts = float(now_fn()) if now_fn is not None else (env_now if env_now is not None else time.time())
    if not math.isfinite(now_ts) or now_ts < _MIN_UTC_TIMESTAMP or now_ts >= _MAX_UTC_TIMESTAMP_EXCLUSIVE:
        raise CoreAdapterError(f'check_status_data.now_ts out of range: {now_ts!r}')
    cutoff_ts, prefilter_date = _status_window_bounds(now_ts)
    if engine == 'rust':
        with _check_readonly_db(db_path) as connection:
            if connection is None:
                check_ticks = None
                tick_summary = None
                unnotified_tasks = None
                check_runs = None
                checks_rows = None
            else:
                connection.execute('BEGIN')
                if _table_exists(connection, 'check_ticks'):
                    effective_limit = max(1, int(limit))
                    tick_columns = {row['name'] for row in connection.execute('PRAGMA table_info(check_ticks)')}
                    wake_disabled_col = 'wake_disabled' if 'wake_disabled' in tick_columns else '0 AS wake_disabled'
                    check_ticks = _status_recent_ticks_desc(connection, wake_disabled_col, effective_limit)
                    tick_summary = _status_tick_summary(connection, wake_disabled_col, cutoff_ts, prefilter_date)
                else:
                    check_ticks = None
                    tick_summary = None
                if _table_exists(connection, 'check_tasks'):
                    unnotified_tasks = connection.execute(
                        'SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1'
                    ).fetchone()[0]
                else:
                    unnotified_tasks = None
                if _table_exists(connection, 'check_runs'):
                    if prefilter_date is not None:
                        run_cursor = connection.execute(
                            'SELECT started_at, events_deferred FROM check_runs WHERE started_at >= ?',
                            (prefilter_date,),
                        )
                    else:
                        run_cursor = connection.execute('SELECT started_at, events_deferred FROM check_runs')
                    check_runs = []
                    for row in run_cursor:
                        raw_deferred = row['events_deferred']
                        if raw_deferred is not None:
                            deferred_val = _parse_nonneg_int(raw_deferred)
                            if deferred_val is None:
                                continue
                        else:
                            deferred_val = None
                        started_ts = _safe_parse_iso_ts(row['started_at'])
                        if started_ts is None or started_ts < cutoff_ts:
                            continue
                        check_runs.append(
                            {
                                'started_at': row['started_at'],
                                'events_deferred': deferred_val,
                            }
                        )
                else:
                    check_runs = None
                if _table_exists(connection, 'checks'):
                    checks_rows = [
                        {
                            'name': row['name'],
                            'enabled': row['enabled'],
                            'interval': interval_val,
                            'last_started': row['last_started'],
                            'last_actual_started_at': row['last_actual_started_at'],
                            'last_outcome': row['last_outcome'],
                        }
                        for row, interval_val in _iter_valid_status_checks(connection)
                    ]
                else:
                    checks_rows = None
        status_payload = {
            'op': 'check_status_data',
            'now_ts': now_ts,
            'limit': int(limit),
            'check_ticks': check_ticks,
            'unnotified_tasks': unnotified_tasks,
            'check_runs': check_runs,
            'checks': checks_rows,
        }
        if tick_summary is not None:
            status_payload['tick_summary'] = tick_summary
        resp = _invoke_core_adapter(
            status_payload,
            op='check_status_data',
        )
        if tick_summary is not None:
            applied = _adapter_require_bool(
                _adapter_require_key(resp, 'tick_summary_applied', 'check_status_data'),
                'check_status_data.tick_summary_applied',
            )
            if applied is not True:
                raise CoreAdapterError('check_status_data.tick_summary_applied: expected true when tick_summary is sent')
        elif 'tick_summary_applied' in resp:
            applied = _adapter_require_bool(
                resp['tick_summary_applied'],
                'check_status_data.tick_summary_applied',
            )
            if applied is not False:
                raise CoreAdapterError('check_status_data.tick_summary_applied: unexpected true without tick_summary')
        last_ok_tick_at = _adapter_require_key(resp, 'last_ok_tick_at', 'check_status_data')
        if last_ok_tick_at is not None:
            _adapter_require_str(last_ok_tick_at, 'check_status_data.last_ok_tick_at')
        recent_ticks = _adapter_require_list(
            _adapter_require_key(resp, 'recent_ticks', 'check_status_data'),
            'check_status_data.recent_ticks',
        )
        for idx, tick in enumerate(recent_ticks):
            t_ctx = f'check_status_data.recent_ticks[{idx}]'
            _adapter_require_dict(tick, t_ctx)
            _adapter_require_int(_adapter_require_key(tick, 'id', t_ctx), f'{t_ctx}.id', min_value=SQLITE_INT64_MIN, max_value=SQLITE_INT64_MAX)
            _adapter_require_str(_adapter_require_key(tick, 'started_at', t_ctx), f'{t_ctx}.started_at')
            fin_at = _adapter_require_key(tick, 'finished_at', t_ctx)
            if fin_at is not None:
                _adapter_require_str(fin_at, f'{t_ctx}.finished_at')
            t_status = _adapter_require_str(_adapter_require_key(tick, 'status', t_ctx), f'{t_ctx}.status')
            if t_status not in ('running', 'skipped', 'ok', 'aborted', 'config_error', 'failed'):
                raise CoreAdapterError(f'{t_ctx}.status: invalid {t_status!r}')
            _adapter_require_int(_adapter_require_key(tick, 'wake_failed', t_ctx), f'{t_ctx}.wake_failed', min_value=0, max_value=SQLITE_INT64_MAX)
            _adapter_require_int(_adapter_require_key(tick, 'unnotified_tasks', t_ctx), f'{t_ctx}.unnotified_tasks', min_value=0, max_value=SQLITE_INT64_MAX)
            t_deferred = _adapter_require_key(tick, 'checks_deferred', t_ctx)
            if t_deferred is not None:
                _adapter_require_int(t_deferred, f'{t_ctx}.checks_deferred', min_value=0, max_value=SQLITE_INT64_MAX)
            t_wd = _adapter_require_int(_adapter_require_key(tick, 'wake_disabled', t_ctx), f'{t_ctx}.wake_disabled', min_value=0, max_value=1)
            if t_wd not in (0, 1):
                raise CoreAdapterError(f'{t_ctx}.wake_disabled: expected 0 or 1, got {t_wd!r}')
        running_leftover = _adapter_require_int(
            _adapter_require_key(resp, 'running_leftover_count', 'check_status_data'),
            'check_status_data.running_leftover_count',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        running_in_prog = _adapter_require_int(
            _adapter_require_key(resp, 'running_in_progress_count', 'check_status_data'),
            'check_status_data.running_in_progress_count',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        unnotified_out = _adapter_require_int(
            _adapter_require_key(resp, 'unnotified_tasks', 'check_status_data'),
            'check_status_data.unnotified_tasks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        last_comp_wf = _adapter_require_key(resp, 'last_completed_wake_failed', 'check_status_data')
        if last_comp_wf is not None:
            _adapter_require_int(last_comp_wf, 'check_status_data.last_completed_wake_failed', min_value=0, max_value=SQLITE_INT64_MAX)
        checks_def_24h = _adapter_require_dict(
            _adapter_require_key(resp, 'checks_deferred_24h', 'check_status_data'),
            'check_status_data.checks_deferred_24h',
        )
        _adapter_require_int(
            _adapter_require_key(checks_def_24h, 'total', 'check_status_data.checks_deferred_24h'),
            'check_status_data.checks_deferred_24h.total',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        _adapter_require_int(
            _adapter_require_key(checks_def_24h, 'ticks', 'check_status_data.checks_deferred_24h'),
            'check_status_data.checks_deferred_24h.ticks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        events_def_24h = _adapter_require_int(
            _adapter_require_key(resp, 'events_deferred_24h', 'check_status_data'),
            'check_status_data.events_deferred_24h',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        max_overdue_sec = _adapter_require_num(
            _adapter_require_key(resp, 'max_overdue_sec', 'check_status_data'),
            'check_status_data.max_overdue_sec',
            min_value=0.0,
        )
        max_overdue_check = _adapter_require_key(resp, 'max_overdue_check', 'check_status_data')
        if max_overdue_check is not None:
            _adapter_require_str(max_overdue_check, 'check_status_data.max_overdue_check')
        return {
            'last_ok_tick_at': last_ok_tick_at,
            'recent_ticks': recent_ticks,
            'running_leftover_count': running_leftover,
            'running_in_progress_count': running_in_prog,
            'unnotified_tasks': unnotified_out,
            'last_completed_wake_failed': last_comp_wf,
            'checks_deferred_24h': checks_def_24h,
            'events_deferred_24h': events_def_24h,
            'max_overdue_sec': max_overdue_sec,
            'max_overdue_check': max_overdue_check,
        }

    empty = {
        'last_ok_tick_at': None,
        'recent_ticks': [],
        'running_leftover_count': 0,
        'running_in_progress_count': 0,
        'unnotified_tasks': 0,
        'last_completed_wake_failed': None,
        'checks_deferred_24h': {'total': 0, 'ticks': 0},
        'events_deferred_24h': 0,
        'max_overdue_sec': 0.0,
        'max_overdue_check': None,
    }
    with _check_readonly_db(db_path) as connection:
        if connection is None:
            return empty
        # 最初の table probe の前に read transaction を開始し、全クエリを単一スナップショットから読む
        connection.execute('BEGIN')
        if _table_exists(connection, 'check_ticks'):
            tick_columns = {row['name'] for row in connection.execute('PRAGMA table_info(check_ticks)')}
            wake_disabled_col = 'wake_disabled' if 'wake_disabled' in tick_columns else '0 AS wake_disabled'
            ticks = _status_recent_ticks_desc(connection, wake_disabled_col, max(1, int(limit)))
            ticks.reverse()
            empty['recent_ticks'] = ticks
            tick_summary = _status_tick_summary(connection, wake_disabled_col, cutoff_ts, prefilter_date)
            empty['last_ok_tick_at'] = tick_summary['last_ok_tick_at']
            empty['running_leftover_count'] = tick_summary['running_leftover_count']
            empty['running_in_progress_count'] = tick_summary['running_in_progress_count']
            empty['last_completed_wake_failed'] = tick_summary['last_completed_wake_failed']
            empty['checks_deferred_24h'] = tick_summary['checks_deferred_24h']

        if _table_exists(connection, 'check_tasks'):
            empty['unnotified_tasks'] = connection.execute(
                'SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1'
            ).fetchone()[0]

        if _table_exists(connection, 'check_runs'):
            events_total, _events_ticks = _status_deferred_summary(
                connection,
                'check_runs',
                'events_deferred',
                cutoff_ts,
                prefilter_date,
            )
            empty['events_deferred_24h'] = events_total

        if _table_exists(connection, 'checks'):
            max_overdue = 0.0
            max_name = None
            for row, interval_val in _iter_valid_status_checks(connection, enabled_only=True):
                if row['last_started'] is None or row['last_actual_started_at'] is None or row['last_outcome'] is None:
                    continue
                base_iso = row['last_started'] if row['last_outcome'] in CHECK_SUCCESS_OUTCOMES else row['last_actual_started_at']
                overdue = (now_ts - _parse_iso_ts(base_iso)) - interval_val
                if overdue > max_overdue:
                    max_overdue = overdue
                    max_name = row['name']
            empty['max_overdue_sec'] = round(max_overdue, 3)
            empty['max_overdue_check'] = max_name

    return empty


def format_check_status(data):
    lines = [
        f"last_ok_tick_at: {data['last_ok_tick_at'] or 'none'}",
        f"unnotified_tasks: {data['unnotified_tasks']}",
        f"last_completed_wake_failed: {data['last_completed_wake_failed'] if data['last_completed_wake_failed'] is not None else 'none'}",
        f"checks_deferred_24h: total={data['checks_deferred_24h']['total']} ticks={data['checks_deferred_24h']['ticks']}",
        f"events_deferred_24h: {data['events_deferred_24h']}",
        f"max_overdue: {data['max_overdue_sec']}s" + (f" ({data['max_overdue_check']})" if data['max_overdue_check'] else ''),
    ]
    if data['running_leftover_count'] > 0:
        lines.append(f"WARNING: running 残留 tick が {data['running_leftover_count']} 件あります (異常終了の痕跡)")
    if data.get('running_in_progress_count', 0) > 0:
        lines.append('running_in_progress: 1 (最新 tick が status=running です。実行中の可能性があります)')
    if data['recent_ticks']:
        lines.append('recent_ticks:')
        for tick in data['recent_ticks']:
            deferred = '-' if tick['checks_deferred'] is None else str(tick['checks_deferred'])
            lines.append(
                f"  #{tick['id']} {tick['started_at']} status={tick['status']} "
                f"wake_failed={tick['wake_failed']} unnotified={tick['unnotified_tasks']} deferred={deferred}"
            )
    else:
        lines.append('recent_ticks: (none)')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Local decision inbox')
    parser.add_argument('--db', type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve')
    serve.add_argument('--port', type=int, default=4317)
    serve.add_argument('--demo', action='store_true')
    serve.add_argument('--files-root', action='append', help='判断の files を読める場所。繰り返し指定できる (既定は CUE_FILES_ROOT を : で区切ったもの、無ければ FILES_ROOTS)')
    epilog_format = argparse.RawDescriptionHelpFormatter
    add = commands.add_parser('add', help='判断を登録する', formatter_class=epilog_format, epilog=add_help())
    add.add_argument('--file', type=Path, required=True, help='登録する判断の JSON ファイル')
    listing = commands.add_parser('list', help='判断の一覧を JSON で出す', formatter_class=epilog_format, epilog='出力は JSON の object で、配列ではない: {"decisions": [判断, ...], "demo": false}。jq なら .decisions[]\n判断は登録時の項目に id, created_at, answer (未回答は null), revision, withdrawn (取り下げ済みでなければ null) などが付く')
    listing.add_argument('--include-withdrawn', action='store_true')
    update = commands.add_parser('update', help='未回答の判断の内容を差し替える')
    update.add_argument('--id', required=True)
    update.add_argument('--note', required=True)
    update.add_argument('--file', type=Path, required=True, help='変更する項目だけの JSON オブジェクト')
    withdraw = commands.add_parser('withdraw', help='未回答の判断を取り下げる')
    withdraw.add_argument('--id', required=True)
    withdraw.add_argument('--note', required=True)
    watch = commands.add_parser('watch', help='処理可能な回答の ID を JSONL で通知する')
    watch.add_argument('--interval', type=positive_seconds, default=2)
    watch.add_argument('--timeout', type=positive_seconds, default=1740)
    watch.add_argument('--key-prefix')
    tui = commands.add_parser('tui', help='判断を端末で確認して回答する')
    tui.add_argument('--web-url', default=os.environ.get('CUE_WEB_URL') or None)
    tui.add_argument('--files-root', action='append', help='serve と同じ')
    tui.add_argument('--prs', action='store_true', help='自分の PR 一覧の画面から始める')
    claim = commands.add_parser('claim')
    claim.add_argument('--worker', required=True)
    claim.add_argument('--lease-seconds', type=int, default=300)
    claim.add_argument('--key-prefix')
    claim.add_argument('--token-file', help='token を stdout に出さずファイルへ保存する。auto は claims_dir に claim ごとの新しいファイルを作る')
    claims = commands.add_parser('claims', help='claims_dir の token ファイルを列挙する (token の値は出さない)')
    claims.add_argument('--id')
    commands.add_parser('hooks', help='pre-add の実行パスを JSON で出す')
    complete = commands.add_parser('complete')
    complete.add_argument('--id', required=True)
    undo = commands.add_parser('undo')
    undo.add_argument('--id', required=True)
    undo.add_argument('--decided-at', required=True)
    report = commands.add_parser('report')
    report.add_argument('--id', required=True)
    report.add_argument('--status', choices=('blocked', 'failed'), required=True)
    report.add_argument('--reason', required=True)
    report.add_argument('--next-step', required=True)
    retry = commands.add_parser('retry')
    retry.add_argument('--id', required=True)
    retry.add_argument('--decided-at', required=True)
    retry.add_argument('--reported-at', required=True)
    close = commands.add_parser('close', help='停止した判断を完了扱いで閉じる')
    close.add_argument('--id', required=True)
    close.add_argument('--decided-at', required=True)
    close.add_argument('--reported-at', required=True)
    renew = commands.add_parser('renew')
    renew.add_argument('--id', required=True)
    renew.add_argument('--lease-seconds', type=int, default=300)
    backup = commands.add_parser('backup')
    backup.add_argument('--output', type=Path, required=True)
    task = commands.add_parser('task', help='依頼の進み具合を管理する')
    task_commands = task.add_subparsers(dest='task_command', required=True)
    for name in ('add', 'move', 'reconcile-lane', 'update', 'delete', 'list', 'claim', 'release', 'stale'):
        # move と add の --lane は Store が断る。error の文を出すため parser には残す (help には出さない)
        sub = task_commands.add_parser(
            name,
            formatter_class=epilog_format,
            help={'claim': 'todo の task を doing にして claimed_by / claimed_at を記録する (競合したら失敗)',
                  'release': 'doing の claim を解放して todo に戻す',
                  'stale': 'doing のまま claimed_at から指定秒数経過した task を引く (回収は消費側)'}.get(name, RECONCILE_HELP if name == 'reconcile-lane' else None),
            description=RECONCILE_HELP if name == 'reconcile-lane' else None,
            epilog='既定は lane ごとの文字の一覧。--json は {"lanes": [{"id": "lane 名", "label": "表示名", "tasks": [task, ...]}, ...]} (lane は ' + ' / '.join(LANES) + ' の順)' if name in ('list', 'stale') else None,
        )
        if name not in ('list', 'stale'):
            sub.add_argument('--id', required=True)
        if name == 'add':
            sub.add_argument('--title', required=True)
        if name == 'update':
            sub.add_argument('--title')
        if name in ('add', 'update'):
            for option in ('request', 'pane', 'run', 'result', 'remaining', 'decision'):
                sub.add_argument('--' + option)
            # choices にせず Store の検査に任せる (error は JSON で exit 1)
            sub.add_argument('--kind', help='種類 (add では必須): ' + ' / '.join(TASK_KINDS) + ' (判断 / 監視 / 調査 / 実装)')
            sub.add_argument('--done-when', help='完了の条件 (add では必須。1〜1000 字)')
        if name in ('add', 'move', 'reconcile-lane'):
            sub.add_argument('--lane', required=name == 'reconcile-lane', help=None if name == 'reconcile-lane' else argparse.SUPPRESS)
        if name == 'reconcile-lane':
            sub.add_argument('--from', dest='expect', help='書く前の lane。今の lane が違えば何も書かず exit 3 (競合)。省くと lane を確かめずに書く')
            sub.add_argument('--machine', default='', help='機械の欄。停止の疑い (機械判定の日付) や Cue 回答済みの印。省くと空にする')
            sub.add_argument('--pane', help='更新する pane。--from / --from-pane / --from-machine が必要。空文字で解除')
            for key in ('pane', 'machine', 'run', 'request', 'kind'):
                scope_help = '。--from-run / --from-request / --from-kind は一緒に指定' if key in ('run', 'request', 'kind') else ''
                sub.add_argument('--from-' + key, dest='expect_' + key, help=f'書く前の {key}。空文字も比較する{scope_help}')
            snapshot_help = '。--from-remaining / --from-decision-id / --from-updated-at は一緒に指定'
            sub.add_argument('--from-remaining', dest='expect_remaining', help='書く前の remaining。空文字も比較する' + snapshot_help)
            sub.add_argument('--from-decision-id', dest='expect_decision_id', help='書く前の decision_id。空文字は関連付けなし' + snapshot_help)
            sub.add_argument('--from-updated-at', dest='expect_updated_at', help='書く前の updated_at' + snapshot_help)
            sub.add_argument('--bulk-decision', dest='bulk_decision', help='一括クローズの根拠の判断 ID。その判断自身に紐付く task だけ、判断が未完了 (blocked 等) でも done にできる' + snapshot_help)
            sub.add_argument('--require-no-remaining', action='store_true', help='remaining が空または「なし」(完全一致・区切り文字後続、改行なし) のときだけ done への遷移を許可する (残件があれば競合 exit 3)')
        if name == 'claim':
            sub.add_argument('--worker', '--by', dest='worker', required=True, help='claim する worker。claimed_by に記録する')
        if name == 'release':
            sub.add_argument('--worker', '--by', dest='worker', help='claim した worker。指定すると claimed_by と照合する')
        if name == 'list':
            sub.add_argument('--lane')
            sub.add_argument('--stale-seconds', '--stale', '--older-than', dest='stale_seconds', type=int, help='lane doing のうち claimed_at から指定秒数経過した task だけを出す')
            sub.add_argument('--json', action='store_true')
        if name == 'stale':
            sub.add_argument('--seconds', '--older-than', dest='seconds', type=int, required=True, help='claimed_at から経過した秒数 (0 以上)')
            sub.add_argument('--json', action='store_true')
    run = commands.add_parser('run', help='agent の実行 (run) と pane の対応を記録する')
    run_commands = run.add_subparsers(dest='run_command', required=True)
    for name in ('open', 'close', 'show'):
        sub = run_commands.add_parser(name, help={'open': 'run を開く。同じ run_id と role の開いた行があれば断る', 'close': 'run を閉じて closed_at を入れる', 'show': 'run_id か pane と socket の組で引く。既定は開いた行だけ'}[name])
        if name == 'show':
            sub.add_argument('--run-id')
            sub.add_argument('--pane')
            sub.add_argument('--socket')
            sub.add_argument('--all', action='store_true', help='閉じた行も出す')
        else:
            sub.add_argument('--run-id', required=True)
            sub.add_argument('--role', required=True)
        if name == 'open':
            sub.add_argument('--pane', required=True)
            sub.add_argument('--socket', required=True)
    session = commands.add_parser('session', help='セッションの所属と累積計測を sessions 表に記録する')
    session_commands = session.add_subparsers(dest='session_command', required=True)
    for name in ('open', 'close', 'sample', 'list'):
        sub = session_commands.add_parser(
            name,
            formatter_class=epilog_format,
            help={'open': 'session を開く。開いた重複があれば断る', 'close': '開いた session に closed_at と close_reason を入れる', 'sample': 'session ごとの累積計測を記録する', 'list': '累積計測を含む session の一覧を id 順に出す'}[name],
            epilog='出力は {"sessions": [session, ...]} (id 順)' if name == 'list' else None,
        )
        if name == 'open':
            sub.add_argument('--run-id', required=True)
            # choices にせず Store の検査に任せる (error は JSON で exit 1)
            sub.add_argument('--role', required=True, help=' / '.join(SESSION_ROLES))
            sub.add_argument('--cli', required=True, help=' / '.join(SESSION_CLIS))
            sub.add_argument('--session-id', required=True, help='CLI 固有のセッション ID (UUID 等)')
            sub.add_argument('--pane', required=True)
            sub.add_argument('--socket', required=True)
            sub.add_argument('--req', help='関連する依頼 id (task id)')
        elif name == 'close':
            sub.add_argument('--id', type=int, help='session list の行 ID')
            sub.add_argument('--session-id', help='--cli と組で指定する')
            sub.add_argument('--cli', help='--session-id と組で指定する (' + ' / '.join(SESSION_CLIS) + ')')
            sub.add_argument('--pane', help='--socket・--run-id と組で指定する')
            sub.add_argument('--socket', help='--pane・--run-id と組で指定する')
            sub.add_argument('--run-id', help='--pane・--socket と組で指定する')
            sub.add_argument('--role', help='--pane・--socket・--run-id で role を絞り込む (' + ' / '.join(SESSION_ROLES) + ')')
            sub.add_argument('--reason', required=True, help=' / '.join(SESSION_CLOSE_REASONS))
        elif name == 'sample':
            sub.add_argument('--id', required=True, type=int, help='session list の行 ID')
            sub.add_argument('--observed-at', required=True, help='観測時刻 (timezone 付き ISO 8601)')
            sub.add_argument('--turn-count', type=int, help='累積 turn 数 (--input-tokens と少なくとも一方を指定)')
            sub.add_argument('--input-tokens', type=int, help='累積入力 token 数 (--turn-count と少なくとも一方を指定)')
        else:
            sub.add_argument('--run-id')
            sub.add_argument('--cli', help=' / '.join(SESSION_CLIS))
            sub.add_argument('--open-only', action='store_true', help='開いた行だけを出す')
            sub.add_argument('--since', help='この時刻以降に開いていた行を出す (timezone 付き ISO 8601)')
            sub.add_argument('--until', help='この時刻以前に開いた行を出す (timezone 付き ISO 8601)')
    msg = commands.add_parser('msg', help='窓口が受けた msg の状態を messages 表に記録する (本文はファイルが運ぶ)')
    msg_commands = msg.add_subparsers(dest='msg_command', required=True)
    for name in ('import', 'move', 'list', 'sync'):
        sub = msg_commands.add_parser(name, help={'import': 'msg を取り込む。あれば何もしない (冪等)', 'move': 'msg の状態を更新する。無ければ入れる', 'list': 'run の msg を id 順に出す', 'sync': 'inbox の new/ と hold/ から run の msg を同期する'}[name])
        sub.add_argument('--run-id', required=True)
        if name == 'list':
            # choices にせず Store の検査に任せる (error は JSON で exit 1)
            sub.add_argument('--state', help=' / '.join(MSG_STATES))
        elif name == 'sync':
            sub.add_argument('--inbox', required=True, type=Path, help='対象 run の inbox ディレクトリ')
        else:
            sub.add_argument('--msg', required=True)
            sub.add_argument('--state', required=True, help=' / '.join(MSG_STATES))
            sub.add_argument('--wait', help='state が held のときだけ。decision=ID / pr=URL / msg=名前')
            sub.add_argument('--req', help='msg の req: ヘッダの依頼 id (task id)')
    send_log = commands.add_parser('send-log', help='worker への送信を記録・照会する (本文は持たない)')
    send_commands = send_log.add_subparsers(dest='send_command', required=True)
    completion_check = commands.add_parser('completion-check', help='完了報告の確認を記録・照会する')
    completion_commands = completion_check.add_subparsers(dest='completion_command', required=True)
    sub = send_commands.add_parser('record', help='送信 1 件を追記する。同じ内容の再送は何もせず、内容が違えば失敗する')
    sub.add_argument('--run-id', required=True)
    sub.add_argument('--at', required=True, type=int, help='送信時刻 (epoch マイクロ秒)。再送では同じ値を渡す')
    sub.add_argument('--req', required=True)
    sub.add_argument('--pane', required=True)
    sub.add_argument('--cli', required=True, help='CLI の種別 (claude / codex / subagent など)')
    sub.add_argument('--rc', required=True, type=int)
    sub.add_argument('--kind', default='', help='initial / nudge / 空')
    sub.add_argument('--session-id', default='')
    sub.add_argument('--mode', default='')
    sub.add_argument('--socket', default='', help='起動先の socket')
    sub = send_commands.add_parser('list', help='run の送信記録を時刻順に出す (読み取りのみ)')
    sub.add_argument('--run-id', required=True)
    sub.add_argument('--req')
    sub = completion_commands.add_parser('record', help='(run, msg, 対象) の確認を置き換えて保存する')
    sub.add_argument('--run-id', required=True)
    sub.add_argument('--msg', required=True)
    sub.add_argument('--target', help='PR の URL か戻し先。--evidence と組で指定する')
    sub.add_argument('--evidence', help='確認の根拠')
    sub.add_argument('--head', help='検証した head (40 桁)。draft の PR は draft か "draft <40 桁>"')
    sub.add_argument('--exception-reason', help='照合せず解除した理由。--target とは併用しない')
    sub.add_argument('--recorded-at', help='timezone 付き ISO 8601。省くと現在時刻')
    sub = completion_commands.add_parser('list', help='run の完了確認を出す (読み取りのみ)')
    sub.add_argument('--run-id', required=True)
    sub.add_argument('--msg')
    sub.add_argument('--target')
    pr_status = commands.add_parser('pr-status', help='自分の open PR の状態を repo ごとに出す (保存済みの snapshot を読む。GitHub へは問い合わせない)')
    pr_status.add_argument('--json', action='store_true', help='JSON で出力する')
    pr_verify = commands.add_parser('pr-verify', help='merge 後の stg/prod 確認状況を記録・表示する')
    pr_verify_commands = pr_verify.add_subparsers(dest='pr_verify_command', required=True)
    pr_verify_record = pr_verify_commands.add_parser('record', help='PR の stg か prod の確認状況を置き換えて保存し、保存後の record を JSON で出す')
    pr_verify_record.add_argument('--url', required=True, help='PR の URL')
    pr_verify_record.add_argument('--title')
    pr_verify_record.add_argument('--change', help='束ねる変更のキー (issue / PR の URL か短い文字列)')
    pr_verify_record.add_argument('--env', required=True, help='stg / prod')
    pr_verify_record.add_argument('--state', required=True, help=' / '.join(PR_VERIFY_STATES))
    pr_verify_record.add_argument('--summary')
    pr_verify_record.add_argument('--run-url')
    pr_verify_record.add_argument('--item', action='append', default=[], help="'ラベル=ok|ng|todo' (複数可)")
    pr_verify_record.add_argument('--reason', help='state が none のとき必須')
    pr_verify_record.add_argument('--merged-at', help='ISO 8601')
    pr_verify_list = pr_verify_commands.add_parser('list', help='保存済みの記録から導いた確認状況を出す (読み取りのみ)')
    pr_verify_list.add_argument('--json', action='store_true', help='JSON で出力する')
    check = commands.add_parser('check', help='定期監視 check の実行と状態確認を行う')
    check_commands = check.add_subparsers(dest='check_command', required=True)
    check_tick = check_commands.add_parser('tick', help='due な check を実行し、タスク登録と run-inbox 通知を行う')
    check_tick.add_argument('--config', type=Path, default=None, help='checks.toml の絶対パス (既定は環境変数 CUE_CHECKS_CONFIG)')
    check_tick.add_argument('--run-inbox', dest='run_inbox', default=None, help='run-inbox.sh のパス (既定は CUE_RUN_INBOX_BIN)')
    check_tick.add_argument('--run', dest='wake_run', default=None, help='通知先の run id (省略時は run-inbox.sh active で解決)')
    check_tick.add_argument('--no-wake', dest='no_wake', action='store_true', help='wake の run-inbox 配送を行わない (needs_wake の回収のみ)')
    check_list = check_commands.add_parser('list', help='checks テーブルの鏡一覧を表示する')
    check_list.add_argument('--json', action='store_true', help='JSON で出力する')
    check_status = check_commands.add_parser('status', help='tick 履歴・未通知タスク・遅延などの稼働状態を表示する')
    check_status.add_argument('--limit', type=int, default=20, help='直近 tick 表示件数 (既定 20)')
    check_status.add_argument('--json', action='store_true', help='JSON で出力する')
    check_event_lookup = check_commands.add_parser('event-keys', help='標準入力の JSON 配列から起票済みのイベントキーを返す')
    check_event_lookup.add_argument('--check', required=True, help='照合するチェック名')
    for sub in (complete, report, renew):
        group = sub.add_mutually_exclusive_group(required=True)
        group.add_argument('--token')
        group.add_argument('--token-file', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.db is None:
            if args.command == 'check' and args.check_command == 'event-keys':
                raise AppError(400, '起票済みのキーを照合する DB を --db で指定してください')
            args.db = default_db()
        if args.command == 'hooks':
            # Store を開かない。対応版かを確かめるだけの呼び出しで DB を作ったり移行したりしないため
            hook = pre_add_hook()
            print(json.dumps({'pre_add': hook and str(hook)}, ensure_ascii=False))
            return 0
        if args.command == 'check':
            # Store を先に開かない。skip 経路と読み取り専用経路で WAL 切替・DDL を起こさないため
            if args.check_command == 'tick':
                config = args.config or (Path(os.environ['CUE_CHECKS_CONFIG']) if os.environ.get('CUE_CHECKS_CONFIG') else None)
                result, exit_code = run_check_tick(
                    args.db, config,
                    run_inbox_bin=args.run_inbox,
                    wake_run_id=args.wake_run,
                    wake_enabled=not args.no_wake,
                )
                print(json.dumps(result, ensure_ascii=False))
                return exit_code
            if args.check_command == 'list':
                c12_engine = load_core_engine_config(os.environ.get('CUE_CHECKS_CONFIG'))['c12']
                data = check_list_data(args.db, include_diagnostics=True, engine=c12_engine)
                print(json.dumps(data, ensure_ascii=False) if args.json else format_check_list(data))
                return 0
            if args.check_command == 'event-keys':
                if not args.check.strip() or '\x00' in args.check or _has_surrogate(args.check):
                    raise AppError(400, '--check に空白以外の文字を含むチェック名を指定してください')
                try:
                    keys = json.load(sys.stdin)
                except (ValueError, RecursionError):
                    keys = None
                if not isinstance(keys, list) or any(not isinstance(key, str) or not CHECK_KEY_RE.fullmatch(key) for key in keys):
                    raise AppError(400, '標準入力にはイベントキーの JSON 配列を指定してください')
                c12_engine = load_core_engine_config(os.environ.get('CUE_CHECKS_CONFIG'))['c12']
                print(json.dumps(check_event_keys(args.db, args.check, keys, engine=c12_engine)))
                return 0
            if args.limit < 1:
                raise AppError(400, '--limit は 1 以上の整数を指定してください')
            c12_engine = load_core_engine_config(os.environ.get('CUE_CHECKS_CONFIG'))['c12']
            data = check_status_data(args.db, limit=args.limit, engine=c12_engine)
            print(json.dumps(data, ensure_ascii=False) if args.json else format_check_status(data))
            return 0
        if args.command == 'tui':
            web_url = tui_web_url(args.web_url)
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise AppError(400, 'TUI は対話可能な端末から起動してください')
            try:
                from cue_tui import run
            except ImportError:
                raise AppError(400, 'この環境では TUI を利用できません') from None
            return run(Store(args.db), web_url=web_url, files_root=files_root(args.files_root), prs=args.prs)
        if args.command == 'serve':
            if not 0 <= args.port <= 65535:
                raise AppError(400, 'port は 0〜65535 を指定してください')
            with make_server(args.db, args.port, args.demo, args.files_root) as server:
                print(f'Listening on http://127.0.0.1:{server.server_port}/' + (' (demo)' if args.demo else ''), flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
            return 0
        if args.command == 'pr-verify' and args.pr_verify_command == 'record':
            payload = {'url': args.url, 'env': args.env, 'state': args.state}
            for name, value in (('title', args.title), ('change', args.change), ('summary', args.summary), ('run_url', args.run_url),
                                ('reason', args.reason), ('merged_at', args.merged_at)):
                if value is not None:
                    payload[name] = value
            try:
                payload['items'] = [{'label': label, 'result': result} for label, _sep, result in (item.rpartition('=') for item in args.item)]
                print(json.dumps(Store(args.db).record_pr_verification(payload), ensure_ascii=False))
            except ValueError as error:
                print(json.dumps({'error': str(error)}, ensure_ascii=False), file=sys.stderr)
                return 2
            return 0
        listing_records = (args.command == 'send-log' and args.send_command == 'list') or (args.command == 'completion-check' and args.completion_command == 'list')
        store = Store(args.db, readonly=listing_records or args.command in ('watch', 'backup', 'pr-status', 'pr-verify'))
        if args.command == 'send-log':
            if args.send_command == 'list':
                result = store.sends(args.run_id, args.req)
            else:
                result = store.record_send({name: getattr(args, name) for name in ('run_id', 'at', 'req', 'pane', 'cli', 'rc', 'kind', 'session_id', 'mode', 'socket')})
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'completion-check':
            if args.completion_command == 'list':
                result = store.completion_checks(args.run_id, args.msg, args.target)
            else:
                names = ('run_id', 'msg', 'target', 'head', 'evidence', 'exception_reason', 'recorded_at')
                result = store.record_completion_check({name: getattr(args, name) for name in names if getattr(args, name) is not None})
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'pr-verify':
            data = pr_verification_data(args.db)
            print(json.dumps(data, ensure_ascii=False) if args.json else pr_verification_text(data))
            return 0
        if args.command == 'pr-status':
            data = pr_status_data(args.db, store.list())
            print(json.dumps(data, ensure_ascii=False) if args.json else pr_status_text(data))
            return 0
        if args.command == 'run':
            if args.run_command == 'open':
                result = store.open_run({'run_id': args.run_id, 'role': args.role, 'pane': args.pane, 'socket': args.socket})
            elif args.run_command == 'close':
                result = store.close_run(args.run_id, args.role)
            else:
                result = store.runs(args.run_id, args.pane, args.socket, args.all)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'session':
            if args.session_command == 'open':
                payload = {
                    'run_id': args.run_id, 'role': args.role, 'pane': args.pane,
                    'socket': args.socket, 'cli': args.cli, 'native_session_id': args.session_id,
                }
                if args.req is not None:
                    payload['req_id'] = args.req
                result = store.open_session(payload)
            elif args.session_command == 'close':
                result = store.close_session(
                    row_id=args.id, cli=args.cli, native_session_id=args.session_id,
                    run_id=args.run_id, pane=args.pane, socket=args.socket,
                    role=args.role, reason=args.reason,
                )
            elif args.session_command == 'sample':
                result = store.sample_session(
                    args.id, args.observed_at, turn_count=args.turn_count, input_tokens=args.input_tokens,
                )
            else:
                result = store.sessions(
                    run_id=args.run_id, cli=args.cli, open_only=args.open_only,
                    since=args.since, until=args.until,
                )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'msg':
            if args.msg_command == 'list':
                result = store.messages(args.run_id, args.state)
            elif args.msg_command == 'sync':
                result = store.sync_messages(args.run_id, args.inbox)
            else:
                payload = {'run_id': args.run_id, 'msg': args.msg, 'state': args.state, **{k: v for k, v in (('wait', args.wait), ('req', args.req)) if v is not None}}
                result = (store.import_message if args.msg_command == 'import' else store.move_message)(payload)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'task':
            result = run_task(store, args)
            if result is None:
                print(format_tasks(store, args.lane, getattr(args, 'stale_seconds', None)))
                return 0
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'watch':
            return watch_ready(store, args.interval, args.timeout, args.key_prefix)
        if args.command in ('add', 'update'):
            with args.file.open('rb') as handle:
                raw = handle.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise AppError(413, '送信サイズが上限を超えています')
            if args.command == 'add':
                payload = parse_json(raw)
                item = validate_request(payload)
                run_pre_add(item)
                require_run_prefix(store, item)
                result = store.add(payload)
            else:
                result = store.update(args.id, {'note': args.note, 'changes': parse_json(raw)})
        elif args.command == 'withdraw':
            result = store.withdraw(args.id, {'note': args.note})
        elif args.command == 'list':
            result = {'decisions': store.list(args.include_withdrawn), 'demo': False}
        elif args.command == 'claim':
            result = claim_to_file(store, args) if args.token_file is not None else store.claim(args.worker, args.lease_seconds, args.key_prefix)
        elif args.command == 'claims':
            result = list_claims(store, claims_dir(args.db), args.id)
        elif args.command == 'undo':
            result = store.undo(args.id, {'decided_at': args.decided_at})
        elif args.command == 'report':
            result = store.report(args.id, {'token': token_from(args), 'status': args.status, 'reason': args.reason, 'next_step': args.next_step})
            if args.token_file:
                unlink_temp(args.token_file, 'token ファイル')
        elif args.command == 'retry':
            result = store.retry(args.id, {'decided_at': args.decided_at, 'reported_at': args.reported_at})
        elif args.command == 'close':
            result = store.close(args.id, {'decided_at': args.decided_at, 'reported_at': args.reported_at})
        elif args.command == 'renew':
            if args.token_file:
                result = renew_with_file(store, args)
            else:
                result = store.renew(args.id, {'token': args.token, 'lease_seconds': args.lease_seconds})
        elif args.command == 'backup':
            result = store.backup(args.output)
        else:
            result = store.complete(args.id, token_from(args))
            # DB は commit 済みなので、消せなくても失敗にしない。呼び手が失敗とみなして再試行しても
            # token は既に無効で断られる。auto の file は残っても sweep_claims が lease 期限から 24 時間後に消す (明示パスは消えない)
            if args.token_file:
                unlink_temp(args.token_file, 'token ファイル')
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (AppError, CoreAdapterError, sqlite3.Error, OSError) as error:
        message = str(error) if isinstance(error, (AppError, CoreAdapterError)) else 'データの読み書きに失敗しました'
        print(json.dumps({'error': message}, ensure_ascii=False), file=sys.stderr)
        # 競合 (reconcile-lane の比較条件の不一致) だけ 3 にし、task 無しなどの 1 と呼び手が分けられるようにする (2 は argparse と pr-verify の入力不正)
        return 3 if isinstance(error, LaneConflict) else 1


if __name__ == '__main__':
    raise SystemExit(main())
