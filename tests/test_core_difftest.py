import copy
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import core_difftest  # noqa: E402

SCRIPT = ROOT / 'scripts' / 'core_difftest.py'
GOLDEN_CASES_PATH = ROOT / 'tests' / 'fixtures' / 'core_difftest_cases.jsonl'


def _find_cargo():
    cargo = shutil.which('cargo')
    if cargo:
        return cargo
    candidate = Path.home() / '.cargo' / 'bin' / 'cargo'
    if candidate.is_file():
        return str(candidate)
    return None


def _extract_adapter_executable(cargo_json_stdout):
    executable = None
    for line in cargo_json_stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict) or msg.get('reason') != 'compiler-artifact':
            continue
        target = msg.get('target') or {}
        if target.get('name') == 'cue-core-adapter' and 'bin' in (target.get('kind') or ()):
            if msg.get('executable'):
                executable = msg['executable']
    return executable


class CoreDifftestUnitTests(unittest.TestCase):
    def test_generate_subcommand_is_removed(self):
        res = subprocess.run(
            [sys.executable, str(SCRIPT), 'generate', '--out', '/tmp/unused.jsonl'],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(res.returncode, 2)

    def test_compare_json_strict_distinguishes_bool_from_int(self):
        self.assertIsNotNone(core_difftest._compare_json_strict(True, 1))
        self.assertIsNotNone(core_difftest._compare_json_strict(False, 0))
        self.assertIsNotNone(core_difftest._compare_json_strict(1, 1.0))
        self.assertIsNotNone(core_difftest._compare_json_strict(-0.0, 0.0))
        self.assertIsNone(core_difftest._compare_json_strict({'a': [1, True, 'x']}, {'a': [1, True, 'x']}))

    def test_validate_config_strips_expected_core_engine_and_rejects_returned_core_engine(self):
        expected = {
            'ok': True,
            'op': 'validate_config',
            'valid': True,
            'checks': [],
            'task_stagnation': {'enabled': False, 'threshold_seconds': 3600, 'active_threshold_seconds': 3600, 'renotify_seconds': 3600},
            'core_engine': {'c1': 'rust', 'c2': 'python', 'c3': 'python', 'c4_c8': 'python', 'c10': 'python', 'c11': 'python', 'c12': 'python'},
        }
        actual_ok = {
            'ok': True,
            'op': 'validate_config',
            'valid': True,
            'checks': [],
            'task_stagnation': {'enabled': False, 'threshold_seconds': 3600, 'active_threshold_seconds': 3600, 'renotify_seconds': 3600},
        }
        self.assertIsNone(core_difftest._compare_case_response('validate_config', expected, actual_ok))

        actual_with_ce = {**actual_ok, 'core_engine': {}}
        diff = core_difftest._compare_case_response('validate_config', expected, actual_with_ce)
        self.assertIsNotNone(diff)
        self.assertEqual(diff[0], '$.core_engine')

    def test_fail_closed_on_adapter_errors_timeouts_invalid_json_and_zero_cases(self):
        sample_case = {
            'op': 'wake_format_reasons',
            'input': {'op': 'wake_format_reasons', 'reasons': ['a\nb'], 'limit': 200},
            'expected': {
                'ok': True,
                'op': 'wake_format_reasons',
                'sanitized': ['a b'],
                'formatted': ' reasons=[a b]',
                'default_limit_formatted': ' reasons=[a b]',
            },
        }

        # 1. Non-zero exit code
        rc_fail_cmd = [sys.executable, '-c', 'import sys; sys.stderr.write("boom\\n"); sys.exit(1)']
        rep_fail = core_difftest.run_cases([sample_case], adapter_cmd=rc_fail_cmd)
        self.assertEqual(rep_fail['summary']['error_cases'], 1)
        self.assertEqual(rep_fail['summary']['matched_cases'], 0)
        self.assertEqual(rep_fail['mismatches'][0]['kind'], 'adapter_error')

        # 2. Invalid JSON stdout
        bad_json_cmd = [sys.executable, '-c', 'print("{not json")']
        rep_bad = core_difftest.run_cases([sample_case], adapter_cmd=bad_json_cmd)
        self.assertEqual(rep_bad['summary']['error_cases'], 1)
        self.assertEqual(rep_bad['summary']['matched_cases'], 0)

        # 3. Timeout
        sleep_cmd = [sys.executable, '-c', 'import time; time.sleep(2)']
        rep_to = core_difftest.run_cases([sample_case], adapter_cmd=sleep_cmd, timeout=0.1)
        self.assertEqual(rep_to['summary']['error_cases'], 1)
        self.assertEqual(rep_to['summary']['matched_cases'], 0)

        # 4. Missing expected
        no_exp = {'op': sample_case['op'], 'input': sample_case['input']}
        rep_no_exp = core_difftest.run_cases([no_exp], adapter_cmd=rc_fail_cmd)
        self.assertEqual(rep_no_exp['summary']['error_cases'], 1)
        self.assertEqual(rep_no_exp['mismatches'][0]['kind'], 'missing_expected')

        # 5. Zero compared cases emits warning and fails closed (returncode=1) via CLI
        with tempfile.TemporaryDirectory() as tmp:
            empty_cases = Path(tmp) / 'empty.jsonl'
            empty_cases.write_text('', encoding='utf-8')
            res = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(empty_cases), '--adapter-cmd', 'true'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn('no_compared_cases', res.stderr)
            parsed = json.loads(res.stdout)
            self.assertEqual(parsed['summary']['compared_cases'], 0)
            self.assertTrue(any('no_compared_cases' in w for w in parsed['warnings']))

            # 6. Missing fixture fails closed with returncode=2 via CLI
            missing_cases = Path(tmp) / 'does-not-exist.jsonl'
            res_missing = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(missing_cases), '--adapter-cmd', 'true'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res_missing.returncode, 2, res_missing.stderr)

    def test_rejects_nonstandard_json_and_extra_error_keys_and_non_string_code(self):
        parse_invalid_case = {
            'op': 'parse_events',
            'input': {'op': 'parse_events', 'stdout_b64': 'e2JhZAo='},
            'expected': {'ok': True, 'op': 'parse_events', 'valid': False},
        }
        due_case = {
            'op': 'wake_format_reasons',
            'input': {'op': 'wake_format_reasons', 'reasons': ['a'], 'limit': 200},
            'expected': {
                'ok': True,
                'op': 'wake_format_reasons',
                'sanitized': ['a'],
                'formatted': ' reasons=[a]',
                'default_limit_formatted': ' reasons=[a]',
            },
        }

        # Extra key in valid=False error must mismatch (not match)
        extra_key_cmd = [
            sys.executable, '-c',
            'print(\'{"ok":true,"op":"parse_events","valid":false,"error":{"code":"invalid_json","message":"bad","extra":1}}\')',
        ]
        rep_extra = core_difftest.run_cases([parse_invalid_case], adapter_cmd=extra_key_cmd)
        self.assertEqual(rep_extra['summary']['matched_cases'], 0)
        self.assertEqual(rep_extra['summary']['mismatched_cases'], 1)
        self.assertEqual(rep_extra['mismatches'][0]['field'], '$.error.keys')

        # Extra key + NaN value in valid=False error must fail closed as adapter_error
        extra_nan_cmd = [
            sys.executable, '-c',
            'print(\'{"ok":true,"op":"parse_events","valid":false,"error":{"code":"invalid_json","message":"bad","extra":NaN}}\')',
        ]
        rep_extra_nan = core_difftest.run_cases([parse_invalid_case], adapter_cmd=extra_nan_cmd)
        self.assertEqual(rep_extra_nan['summary']['matched_cases'], 0)
        self.assertEqual(rep_extra_nan['summary']['error_cases'], 1)
        self.assertEqual(rep_extra_nan['mismatches'][0]['kind'], 'adapter_error')

        # NaN / overflow float (1e400, -1e400) in normal op response must fail closed as adapter_error
        # and still write a valid JSON report with exit code 1
        with tempfile.TemporaryDirectory() as tmp:
            cases_file = Path(tmp) / 'due.jsonl'
            cases_file.write_text(
                json.dumps(due_case, ensure_ascii=False) + '\n',
                encoding='utf-8',
            )
            for idx, literal in enumerate(('NaN', '1e400', '-1e400')):
                bad_resp_cmd = [
                    sys.executable, '-c',
                    'print(\'{"ok":true,"op":"wake_format_reasons","sanitized":["a"],"formatted":" reasons=[a]","default_limit_formatted":' + literal + '}\')',
                ]
                rep_bad = core_difftest.run_cases([due_case], adapter_cmd=bad_resp_cmd)
                self.assertEqual(rep_bad['summary']['error_cases'], 1)
                self.assertEqual(rep_bad['mismatches'][0]['kind'], 'adapter_error')

                report_file = Path(tmp) / f'report_{idx}.json'
                cli_rep = subprocess.run(
                    [
                        sys.executable, str(SCRIPT), 'run',
                        '--cases', str(cases_file),
                        '--adapter-cmd', shlex.join(bad_resp_cmd),
                        '--out', str(report_file),
                    ],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(cli_rep.returncode, 1, f'literal={literal}: stderr={cli_rep.stderr}')
                self.assertTrue(report_file.is_file())
                written = json.loads(report_file.read_text(encoding='utf-8'))
                self.assertEqual(written['summary']['error_cases'], 1)
                self.assertEqual(written['mismatches'][0]['kind'], 'adapter_error')

        # Non-string / unhashable error.code must mismatch without crashing
        diff = core_difftest._compare_case_response(
            'parse_events',
            parse_invalid_case['expected'],
            {'ok': True, 'op': 'parse_events', 'valid': False, 'error': {'code': ['invalid_json'], 'message': 'bad'}},
        )
        self.assertIsNotNone(diff)
        self.assertEqual(diff[0], '$.error')

        # Removed core_engine error codes are no longer accepted by VALIDATE_CONFIG_ERROR_CODES
        for removed in ('invalid_core_engine', 'unknown_core_engine_key', 'invalid_core_engine_value'):
            self.assertNotIn(removed, core_difftest.VALIDATE_CONFIG_ERROR_CODES)
            diff_vc = core_difftest._compare_case_response(
                'validate_config',
                {'ok': True, 'op': 'validate_config', 'valid': False},
                {'ok': True, 'op': 'validate_config', 'valid': False, 'error': {'code': removed, 'message': 'bad'}},
            )
            self.assertIsNotNone(diff_vc)
            self.assertEqual(diff_vc[0], '$.error')

        # Input JSONL containing NaN / Infinity / -Infinity / 1e400 / -1e400 is rejected by _read_jsonl and CLI
        with tempfile.TemporaryDirectory() as tmp:
            for token in ('NaN', 'Infinity', '-Infinity', '1e400', '-1e400'):
                bad_jsonl = Path(tmp) / f'bad_{token}.jsonl'
                bad_jsonl.write_text(
                    '{"op":"wake_format_reasons","input":{"op":"wake_format_reasons","reasons":[],"limit":1},"expected":{"x":' + token + '}}\n',
                    encoding='utf-8',
                )
                with self.assertRaises(ValueError):
                    core_difftest._read_jsonl(bad_jsonl)
                cli_res = subprocess.run(
                    [sys.executable, str(SCRIPT), 'run', '--cases', str(bad_jsonl), '--adapter-cmd', 'true'],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(cli_res.returncode, 2)

    def test_fail_closed_cli_args_and_malformed_op_rows(self):
        # Non-string / unhashable / missing op rows must be counted as invalid_case even with --ops
        bad_cases = [
            {'op': None, 'input': {}, 'expected': {}},
            {'op': 123, 'input': {}, 'expected': {}},
            {'op': ['wake_format_reasons'], 'input': {}, 'expected': {}},
            {'op': 'unknown_op', 'input': {}, 'expected': {}},
        ]
        rep = core_difftest.run_cases(bad_cases, adapter_cmd=['true'], ops=['wake_format_reasons'])
        self.assertEqual(rep['summary']['total_cases'], 4)
        self.assertEqual(rep['summary']['compared_cases'], 0)
        self.assertEqual(rep['summary']['error_cases'], 4)
        self.assertTrue(all(m['kind'] == 'invalid_case' for m in rep['mismatches']))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cases_path = tmp_dir / 'cases.jsonl'
            cases_path.write_text('', encoding='utf-8')

            for bad_ops in ('', ',', ' , ', 'unknown_op', 'due_info,unknown_op'):
                r_res = subprocess.run(
                    [sys.executable, str(SCRIPT), 'run', '--cases', str(cases_path), '--ops', bad_ops, '--adapter-cmd', 'true'],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(r_res.returncode, 2, f'--ops={bad_ops!r}: {r_res.stderr}')

            for bad_timeout in ('inf', '-inf', 'nan', '0', '-1', '1e10', '86401'):
                t_res = subprocess.run(
                    [sys.executable, str(SCRIPT), 'run', '--cases', str(cases_path), '--timeout', bad_timeout, '--adapter-cmd', 'true'],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(t_res.returncode, 2, f'--timeout={bad_timeout!r}: {t_res.stderr}')

            self.assertEqual(core_difftest._validate_timeout(86400), 86400.0)
            with self.assertRaises(ValueError):
                core_difftest._validate_timeout(10 ** 400)

    def test_write_atomic_refuses_overwrite_by_default_and_secures_dir(self):
        sample_case = {
            'op': 'wake_format_reasons',
            'input': {'op': 'wake_format_reasons', 'reasons': ['a'], 'limit': 200},
            'expected': {
                'ok': True,
                'op': 'wake_format_reasons',
                'sanitized': ['a'],
                'formatted': ' reasons=[a]',
                'default_limit_formatted': ' reasons=[a]',
            },
        }
        adapter_cmd = shlex.join([
            sys.executable, '-c',
            'print(' + repr(json.dumps(sample_case['expected'])) + ')',
        ])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cases_in = tmp_path / 'cases.jsonl'
            cases_in.write_text(json.dumps(sample_case) + '\n', encoding='utf-8')
            nested_out = tmp_path / 'priv_sub' / 'deep' / 'report.json'

            r1 = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(cases_in), '--adapter-cmd', adapter_cmd, '--out', str(nested_out)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(stat.S_IMODE((tmp_path / 'priv_sub').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((tmp_path / 'priv_sub' / 'deep').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(nested_out.stat().st_mode), 0o600)

            # Second write without --overwrite must fail with exit code 2
            r2 = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(cases_in), '--adapter-cmd', adapter_cmd, '--out', str(nested_out)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r2.returncode, 2)

            # With --overwrite it succeeds
            r3 = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(cases_in), '--adapter-cmd', adapter_cmd, '--overwrite', '--out', str(nested_out)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)

    def test_default_adapter_cmd_respects_cargo_target_dir_and_locked_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_root = tmp_path / 'repo'
            repo_release = fake_root / 'core-rs' / 'target' / 'release' / 'cue-core-adapter'
            repo_release.parent.mkdir(parents=True)
            repo_release.write_text('#!/bin/sh\n', encoding='utf-8')
            repo_release.chmod(0o755)

            tdir = tmp_path / 'custom-target'
            (tdir / 'debug').mkdir(parents=True)
            custom_debug = tdir / 'debug' / 'cue-core-adapter'
            custom_debug.write_text('#!/bin/sh\n', encoding='utf-8')
            custom_debug.chmod(0o755)

            with mock.patch.object(core_difftest, 'ROOT', fake_root), \
                    mock.patch.dict(os.environ, {'CARGO_TARGET_DIR': str(tdir)}):
                self.assertEqual(core_difftest._default_adapter_cmd(), [str(custom_debug)])

                (tdir / 'release').mkdir(parents=True)
                custom_release = tdir / 'release' / 'cue-core-adapter'
                custom_release.write_text('#!/bin/sh\n', encoding='utf-8')
                custom_release.chmod(0o644)
                self.assertEqual(core_difftest._default_adapter_cmd(), [str(custom_debug)])

                custom_release.chmod(0o755)
                self.assertEqual(core_difftest._default_adapter_cmd(), [str(custom_release)])

            nonexec_tdir = tmp_path / 'nonexec-target'
            (nonexec_tdir / 'release').mkdir(parents=True)
            nonexec_release = nonexec_tdir / 'release' / 'cue-core-adapter'
            nonexec_release.write_text('#!/bin/sh\n', encoding='utf-8')
            nonexec_release.chmod(0o644)
            with mock.patch.object(core_difftest, 'ROOT', fake_root), \
                    mock.patch.dict(os.environ, {'CARGO_TARGET_DIR': str(nonexec_tdir)}), \
                    mock.patch('shutil.which', return_value='/usr/bin/cargo'):
                cmd = core_difftest._default_adapter_cmd()
                self.assertEqual(cmd[0], '/usr/bin/cargo')
                self.assertIn('--locked', cmd)
                self.assertIn('--offline', cmd)

            empty_tdir = tmp_path / 'empty-target'
            empty_tdir.mkdir(parents=True)
            with mock.patch.object(core_difftest, 'ROOT', fake_root), \
                    mock.patch.dict(os.environ, {'CARGO_TARGET_DIR': str(empty_tdir)}), \
                    mock.patch('shutil.which', return_value='/usr/bin/cargo'):
                cmd = core_difftest._default_adapter_cmd()
                self.assertEqual(cmd[0], '/usr/bin/cargo')
                self.assertIn('--locked', cmd)
                self.assertIn('--offline', cmd)

        with mock.patch.object(Path, 'is_file', return_value=False), \
                mock.patch('shutil.which', return_value='/usr/bin/cargo'):
            fallback = core_difftest._default_adapter_cmd()
            self.assertIn('--locked', fallback)
            self.assertIn('--offline', fallback)

    def test_extract_adapter_executable_handles_target_triple_and_ignores_non_bin(self):
        sample_json = '\n'.join([
            json.dumps({
                'reason': 'compiler-artifact',
                'target': {'name': 'cue-core', 'kind': ['lib']},
                'executable': '/tmp/target/x86_64-unknown-linux-gnu/debug/libcue_core.rlib',
            }),
            json.dumps({
                'reason': 'compiler-artifact',
                'target': {'name': 'cue-core-adapter', 'kind': ['bin']},
                'executable': '/tmp/target/x86_64-unknown-linux-gnu/debug/cue-core-adapter',
            }),
            json.dumps({'reason': 'build-finished', 'success': True}),
        ])
        self.assertEqual(
            _extract_adapter_executable(sample_json),
            '/tmp/target/x86_64-unknown-linux-gnu/debug/cue-core-adapter',
        )


class CoreDifftestRustAdapterTests(unittest.TestCase):
    adapter_bin = None

    @classmethod
    def setUpClass(cls):
        # fail-closed: CI (claim-verification.yml / release.yml) は cargo 環境前提であり、
        # cargo 不在時にクラス全体を skip すると fixture 欠落・破損の検査ごと通過してしまう。
        cargo = _find_cargo()
        if cargo is None:
            raise AssertionError('cargo が見つからないため Rust アダプタとの difftest を実行できません')
        manifest = ROOT / 'core-rs' / 'Cargo.toml'
        build = subprocess.run(
            [
                cargo, 'build', '--manifest-path', str(manifest),
                '-p', 'cue-core-adapter', '--locked', '--message-format=json',
            ],
            capture_output=True, text=True, timeout=300,
        )
        if build.returncode != 0:
            raise AssertionError(f'cargo build failed:\n{build.stdout}\n{build.stderr}')
        exe = _extract_adapter_executable(build.stdout)
        if not exe:
            raise AssertionError(
                f'cue-core-adapter executable missing in cargo JSON output:\n{build.stdout}\n{build.stderr}'
            )
        bin_path = Path(exe)
        if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
            raise AssertionError(f'built adapter binary missing or not executable: {bin_path}')
        cls.adapter_bin = str(bin_path)

    def test_frozen_golden_cases_match_rust_adapter_and_cli_failure_injection(self):
        # fail-closed: ゴールデン欠落・破損 JSON・SHA-256 不一致・件数変化はそのまま失敗させる
        raw_bytes = GOLDEN_CASES_PATH.read_bytes()
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        self.assertEqual(actual_sha, core_difftest.FROZEN_GOLDEN_SHA256)

        cases = core_difftest._read_jsonl(GOLDEN_CASES_PATH)
        self.assertEqual(len(cases), core_difftest.FROZEN_GOLDEN_CASE_COUNT)

        adapter_cmd = shlex.quote(self.adapter_bin)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            report_path = tmp_dir / 'golden-report.json'

            run = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(GOLDEN_CASES_PATH), '--adapter-cmd', adapter_cmd, '--out', str(report_path)],
                capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(run.returncode, 0, f'stderr={run.stderr}\nreport={report_path.read_text() if report_path.exists() else ""}')
            report = json.loads(report_path.read_text(encoding='utf-8'))
            summary = report['summary']
            self.assertEqual(summary['total_cases'], core_difftest.FROZEN_GOLDEN_CASE_COUNT)
            self.assertEqual(summary['excluded_cases'], len(core_difftest.LEGACY_CORE_ENGINE_ONLY_INVALID_INPUT_SHA256))
            self.assertEqual(
                summary['excluded_by_reason'],
                {'legacy_core_engine_stripped': len(core_difftest.LEGACY_CORE_ENGINE_ONLY_INVALID_INPUT_SHA256)},
            )
            self.assertEqual(summary['compared_cases'], summary['total_cases'] - summary['excluded_cases'])
            self.assertEqual(summary['matched_cases'], summary['compared_cases'])
            self.assertEqual(summary['mismatched_cases'], 0, report['mismatches'][:3])
            self.assertEqual(summary['error_cases'], 0, report['mismatches'][:3])
            self.assertEqual(report['mismatches'], [])
            self.assertEqual(report['warnings'], [])
            self.assertEqual(set(summary['by_op'].keys()), set(core_difftest.SUPPORTED_OPS))

            # CLI 失敗注入 1: expected 改ざん -> RC=1 (due_info + legacy validate_config)
            lines = raw_bytes.decode('utf-8').splitlines()
            due_mut_idx = None
            due_mut_lines = []
            for idx, line in enumerate(lines):
                rec = json.loads(line)
                if due_mut_idx is None and rec.get('op') == 'due_info' and rec.get('expected', {}).get('ok') is True:
                    rec['expected']['is_due'] = not rec['expected']['is_due']
                    due_mut_idx = idx
                due_mut_lines.append(json.dumps(rec, ensure_ascii=False))
            self.assertIsNotNone(due_mut_idx)
            mut_cases = tmp_dir / 'mutated-due.jsonl'
            mut_report = tmp_dir / 'mutated-due-report.json'
            mut_cases.write_text('\n'.join(due_mut_lines) + '\n', encoding='utf-8')
            mut_res = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(mut_cases), '--adapter-cmd', adapter_cmd, '--out', str(mut_report)],
                capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(mut_res.returncode, 1, mut_res.stderr)
            mut_data = json.loads(mut_report.read_text(encoding='utf-8'))
            self.assertEqual(mut_data['summary']['mismatched_cases'], 1)
            self.assertEqual(mut_data['mismatches'][0]['case_index'], due_mut_idx)
            self.assertEqual(mut_data['mismatches'][0]['op'], 'due_info')
            self.assertEqual(mut_data['mismatches'][0]['field'], '$.is_due')

            # CLI 失敗注入 2: legacy core_engine-only invalid ケースの応答契約違反 (expected は無変更で除外分岐に到達させる)
            legacy_target = next(
                c for c in cases
                if core_difftest._is_legacy_core_engine_only_invalid(c['op'], c['input'], c['expected'])
            )
            legacy_path = tmp_dir / 'legacy-single.jsonl'
            legacy_path.write_text(json.dumps(legacy_target, ensure_ascii=False) + '\n', encoding='utf-8')
            for label, stub_resp, expected_field in (
                (
                    'core_engine_leaked',
                    {'ok': True, 'op': 'validate_config', 'valid': True, 'checks': [], 'task_stagnation': {}, 'core_engine': {'c1': 'rust'}},
                    '$.keys',
                ),
                (
                    'missing_checks_and_stagnation',
                    {'ok': True, 'op': 'validate_config', 'valid': True},
                    '$.keys',
                ),
                (
                    'unknown_extra_key',
                    {'ok': True, 'op': 'validate_config', 'valid': True, 'checks': [], 'task_stagnation': {}, 'extra': 1},
                    '$.keys',
                ),
                (
                    'checks_wrong_type',
                    {'ok': True, 'op': 'validate_config', 'valid': True, 'checks': {}, 'task_stagnation': {}},
                    '$.valid',
                ),
                (
                    'still_invalid',
                    {'ok': True, 'op': 'validate_config', 'valid': False, 'error': {'code': 'unknown_top_level_key', 'message': 'nope'}},
                    '$.valid',
                ),
            ):
                with self.subTest(legacy_case=label):
                    stub_path = tmp_dir / f'stub-{label}.py'
                    stub_path.write_text(
                        f'#!/usr/bin/env python3\nimport json, sys\nsys.stdin.read()\nprint(json.dumps({stub_resp!r}))\n',
                        encoding='utf-8',
                    )
                    stub_path.chmod(0o755)
                    legacy_report = tmp_dir / f'legacy-{label}-report.json'
                    leg_res = subprocess.run(
                        [sys.executable, str(SCRIPT), 'run', '--cases', str(legacy_path), '--adapter-cmd', shlex.quote(str(stub_path)), '--out', str(legacy_report)],
                        capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(leg_res.returncode, 1, leg_res.stderr)
                    leg_data = json.loads(legacy_report.read_text(encoding='utf-8'))
                    self.assertEqual(leg_data['summary']['mismatched_cases'], 1)
                    self.assertEqual(leg_data['summary']['excluded_cases'], 0)
                    self.assertEqual(leg_data['mismatches'][0]['field'], expected_field)

            # CLI 失敗注入 3: 0 件入力 -> RC=1
            empty_path = tmp_dir / 'empty.jsonl'
            empty_path.write_text('', encoding='utf-8')
            empty_res = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(empty_path), '--adapter-cmd', adapter_cmd],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(empty_res.returncode, 1, empty_res.stderr)
            self.assertIn('no_compared_cases', empty_res.stderr)

            # CLI 失敗注入 4: fixture 欠落 -> RC=2
            missing_res = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(tmp_dir / 'missing.jsonl'), '--adapter-cmd', adapter_cmd],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(missing_res.returncode, 2, missing_res.stderr)


if __name__ == '__main__':
    unittest.main()
