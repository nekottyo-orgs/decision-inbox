#!/usr/bin/env python3
"""op 単位の offline difftest ハーネス (C1–C12 全コア対応、run 専用)。

cue-core-adapter が提供する 15 op について、PR1 で凍結したゴールデン
(`tests/fixtures/core_difftest_cases.jsonl`) を期待値の正とし、
外部アダプタ (Rust バイナリ等) に通して比較レポート JSON を出力する (run)。

#1881 PR2 で Python 判断コアおよび `generate` 経路は撤去されたため、
本スクリプトは凍結ゴールデンとの比較 (`run`) のみを提供する。
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]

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

FROZEN_GOLDEN_CASE_COUNT = 1055
FROZEN_GOLDEN_SHA256 = '3952b45305a02ff60cc2b15708f89d085e28a0085a1b7d74ca04ef72283a3707'

# #1881 PR2 で core-rs validate_config が [core_engine] を無視 (strip) するよう仕様変更されたため、
# PR1 凍結ゴールデンの validate_config valid=False ケースのうち core_engine 単体を原因としていた
# 15 件 (canonical input SHA-256 で固定) は「strip 後に valid=True かつ core_engine 非返却」を検証したうえで
# excluded_by_reason['legacy_core_engine_stripped'] として明示的に計上する。
LEGACY_CORE_ENGINE_ONLY_INVALID_INPUT_SHA256 = frozenset({
    '413335f4b47eb2b840649e564ee31fc533aa87b77705b57f7f288ae431191b3c',  # line 300
    'e671867a8dee4924a2e040dfba9edf66a77af4ff3e9c46dfc5298f084b918ba6',  # line 301
    'fc7b43ccde8f76ee483da2bdb268239209dccf3227c11a488daed862d8568479',  # line 302
    'ca78adc7e40cd50070c748139352052024bd7fbe7e398c6064c4d6e5a5bee3ff',  # line 303
    '7391b1e5dd6cd7c1b71a0a6a44651c8287d2074fb967cf1662b58d3df5069fc3',  # line 304
    '52a156b7a65e515f3a0042d898fd5a36bb2100f17d384305a83409efb5ab589e',  # line 305
    '50424992061b0e41feb72e7c7468ae8e415c552feb62619d01184a41047f9294',  # line 306
    'ad6f86d3e9c4578e03f73088c1cc6848d21c2b4908adbe721eb0b925d77b7fd5',  # line 314
    '67948b26067814a1d22f40c66d0828231a5c7351216ef60936b47d8fe1c321d8',  # line 315
    '1079489398156eee6bc1317b5e09c84d415762e20d27dffb6635286426f8b683',  # line 318
    '8b30a8e9203487b6a1aab99c5c1ceb787c5c5b6059d77f5643de41e037e87dad',  # line 325
    '2e24a17b3cdbfaae65563c5e39609e96e4e5cda020bf2e6bc869de3380b123af',  # line 332
    '0bbd0803896bc5acfc64cd2f52b00dfc0b50ec266887618f99e4431eb3849253',  # line 338
    'fb276f95cc7d0d0130c9c0e03816c01a55ed92df563f25a4a7b635392e8f5c62',  # line 341
    'd05f07f7ca9e7c96e82fd83bac32ca95831677e5abdb3fd17dabf93db4d61119',  # line 355
})

DEFAULT_ADAPTER_TIMEOUT = 30.0
MAX_ADAPTER_TIMEOUT = 86400.0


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


def _canonical_input_sha256(inp):
    try:
        raw = json.dumps(inp, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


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

    # #1881 PR2: validate_config の valid=True では core_engine 応答を撤去したため、
    # 凍結ゴールデンの expected.core_engine を除外して比較し、actual に残っていれば不一致にする。
    if op == 'validate_config' and expected.get('valid') is True and 'core_engine' in expected:
        if not isinstance(actual, dict):
            return ('$', expected, actual)
        if 'core_engine' in actual:
            return ('$.core_engine', '<omitted>', actual['core_engine'])
        stripped_expected = {k: v for k, v in expected.items() if k != 'core_engine'}
        return _compare_json_strict(stripped_expected, actual)

    # parse_events / validate_config の valid=False は凍結期待値が機械エラーコードを持たないため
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


def _is_legacy_core_engine_only_invalid(op, inp, expected):
    if op != 'validate_config':
        return False
    if (
        expected.get('ok') is not True
        or expected.get('op') != 'validate_config'
        or expected.get('valid') is not False
        or set(expected.keys()) != {'ok', 'op', 'valid'}
    ):
        return False
    digest = _canonical_input_sha256(inp)
    return digest in LEGACY_CORE_ENGINE_ONLY_INVALID_INPUT_SHA256


def run_cases(cases, *, adapter_cmd, timeout=DEFAULT_ADAPTER_TIMEOUT, ops=None):
    timeout_val = _validate_timeout(timeout)
    normalized_ops = _normalize_ops(ops)
    selected_ops = frozenset(normalized_ops) if normalized_ops is not None else None

    by_op = {}
    mismatches = []
    warnings = []
    excluded_by_reason = {}

    def _op_bucket(op_name):
        if op_name not in by_op:
            by_op[op_name] = {
                'total': 0,
                'compared': 0,
                'matched': 0,
                'mismatched': 0,
                'errors': 0,
                'excluded': 0,
            }
        return by_op[op_name]

    total_cases = 0
    compared_cases = 0
    matched_cases = 0
    mismatched_cases = 0
    error_cases = 0
    excluded_cases = 0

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

        if _is_legacy_core_engine_only_invalid(op, inp, expected):
            expected_keys = {'ok', 'op', 'valid', 'checks', 'task_stagnation'}
            if (
                actual.get('ok') is True
                and actual.get('op') == 'validate_config'
                and actual.get('valid') is True
                and set(actual.keys()) == expected_keys
                and isinstance(actual.get('checks'), list)
                and isinstance(actual.get('task_stagnation'), dict)
            ):
                excluded_cases += 1
                bucket['excluded'] += 1
                reason = 'legacy_core_engine_stripped'
                excluded_by_reason[reason] = excluded_by_reason.get(reason, 0) + 1
                continue
            mismatched_cases += 1
            bucket['mismatched'] += 1
            compared_cases += 1
            bucket['compared'] += 1
            mismatch_field = '$.keys' if (
                actual.get('ok') is True
                and actual.get('op') == 'validate_config'
                and actual.get('valid') is True
                and set(actual.keys()) != expected_keys
            ) else '$.valid'
            mismatch_expected = sorted(expected_keys) if mismatch_field == '$.keys' else True
            mismatches.append({
                'case_index': idx,
                'op': op,
                'kind': 'mismatch',
                'field': mismatch_field,
                'expected': mismatch_expected,
                'actual': actual,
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
            'excluded_cases': excluded_cases,
            'excluded_by_reason': excluded_by_reason,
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
        description='cue-core-adapter 15 op に対する凍結ゴールデン offline difftest ハーネス (run 専用)',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    run = sub.add_parser('run', help='凍結ゴールデン JSONL を外部アダプタに通して期待出力と比較する')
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
    except (ValueError, OSError, RuntimeError) as error:
        print(f'core_difftest: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
