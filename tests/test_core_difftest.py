import copy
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
    def test_compare_json_strict_distinguishes_bool_from_int(self):
        self.assertIsNotNone(core_difftest._compare_json_strict(True, 1))
        self.assertIsNotNone(core_difftest._compare_json_strict(False, 0))
        self.assertIsNotNone(core_difftest._compare_json_strict(1, 1.0))
        self.assertIsNotNone(core_difftest._compare_json_strict(-0.0, 0.0))
        self.assertIsNone(core_difftest._compare_json_strict({'a': [1, True, 'x']}, {'a': [1, True, 'x']}))

    def test_generate_is_deterministic_across_all_ops(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / 'c1.jsonl'
            p2 = Path(tmp) / 'c2.jsonl'
            for p in (p1, p2):
                res = subprocess.run(
                    [sys.executable, str(SCRIPT), 'generate', '--seed', '848', '--random-per-op', '1', '--out', str(p)],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
            raw1 = p1.read_text(encoding='utf-8')
            raw2 = p2.read_text(encoding='utf-8')
            self.assertEqual(raw1, raw2)
            ops_seen = {json.loads(line)['op'] for line in raw1.splitlines() if line.strip()}
            self.assertEqual(ops_seen, set(core_difftest.SUPPORTED_OPS))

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

    def test_validate_config_evaluator_does_not_fall_through_to_host_fs(self):
        env = core_difftest._ScratchEnv()
        try:
            # Counterexample 1: checkout_root='/', command='/bin/sh'
            unregistered = {
                'op': 'validate_config',
                'config': {'checks': [{'name': 'c1', 'interval': 60, 'command': '/bin/sh', 'timeout': 10, 'skill': 's'}]},
                'command_context': {'checkout_root': '/', 'resolved_commands': {}},
            }
            res_unreg = core_difftest._eval_validate_config(unregistered, env)
            self.assertEqual(res_unreg, {'ok': True, 'op': 'validate_config', 'valid': False})

            registered = {
                'op': 'validate_config',
                'config': {'checks': [{'name': 'c1', 'interval': 60, 'command': '/bin/sh', 'timeout': 10, 'skill': 's'}]},
                'command_context': {
                    'checkout_root': '/',
                    'resolved_commands': {'/bin/sh': {'real_path': '/bin/sh', 'is_file': True}},
                },
            }
            res_reg = core_difftest._eval_validate_config(registered, env)
            self.assertTrue(res_reg['valid'])
            self.assertEqual(res_reg['checks'][0]['argv'], ['/bin/sh'])

            # Counterexample 2: checkout_root is a symlink on host FS -> Path.resolve() must not flip valid
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                real_repo = tmp_path / 'real_repo'
                (real_repo / 'scripts').mkdir(parents=True)
                (real_repo / 'scripts' / 'ok.sh').write_text('#!/bin/sh\n', encoding='utf-8')
                link_repo = tmp_path / 'link_repo'
                link_repo.symlink_to(real_repo)
                sym_case = {
                    'op': 'validate_config',
                    'config': {'checks': [{'name': 'c1', 'interval': 60, 'command': 'scripts/ok.sh', 'timeout': 10, 'skill': 's'}]},
                    'command_context': {
                        'checkout_root': str(link_repo),
                        'resolved_commands': {
                            'scripts/ok.sh': {'real_path': f'{link_repo}/scripts/ok.sh', 'is_file': True},
                        },
                    },
                }
                res_sym = core_difftest._eval_validate_config(sym_case, env)
                self.assertTrue(res_sym['valid'])
                self.assertEqual(res_sym['checks'][0]['argv'], [f'{link_repo}/scripts/ok.sh'])
        finally:
            env.close()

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
            out_path = tmp_dir / 'out.jsonl'

            for bad_ops in ('', ',', ' , ', 'unknown_op', 'due_info,unknown_op'):
                g_res = subprocess.run(
                    [sys.executable, str(SCRIPT), 'generate', '--ops', bad_ops, '--out', str(out_path)],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(g_res.returncode, 2, f'--ops={bad_ops!r}: {g_res.stderr}')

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

            # Duplicate --ops entries are deduplicated preserving first-seen order
            dedup_api = core_difftest.generate_cases(
                seed=848, ops=['due_info', 'wake_format_reasons', 'due_info'], random_per_op=1,
            )
            single_api = core_difftest.generate_cases(
                seed=848, ops=['due_info', 'wake_format_reasons'], random_per_op=1,
            )
            self.assertEqual(dedup_api, single_api)

            dedup_out = tmp_dir / 'dedup.jsonl'
            clean_out = tmp_dir / 'clean.jsonl'
            for ops_str, target in (
                ('due_info,wake_format_reasons,due_info', dedup_out),
                ('due_info,wake_format_reasons', clean_out),
            ):
                res = subprocess.run(
                    [sys.executable, str(SCRIPT), 'generate', '--seed', '848', '--random-per-op', '1', '--ops', ops_str, '--out', str(target)],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(dedup_out.read_text(encoding='utf-8'), clean_out.read_text(encoding='utf-8'))

    def test_finalize_tick_and_select_prune_targets_regressions(self):
        env = core_difftest._ScratchEnv()
        try:
            # F1: elapsed_sec >= 90.0 with end_wake_skipped=False must not set end_wake_truncated=True
            for unnotified, db_err in ((2, None), (None, 'database is locked')):
                fin_case = {
                    'op': 'finalize_tick',
                    'tick_id': 1,
                    'proposed_status': 'ok',
                    'proposed_exit_code': 0,
                    'started_at': '2023-11-14T22:13:20.000000+00:00',
                    'finished_at': '2023-11-14T22:15:20.000000+00:00',
                    'checks_deferred': 0,
                    'wake_failed': 0,
                    'unnotified_tasks': unnotified,
                    'elapsed_sec': 120.0,
                    'error_msg': None,
                    'db_error': db_err,
                    'end_wake_skipped': False,
                }
                res = core_difftest._eval_finalize_tick(fin_case, env)
                self.assertFalse(res['end_wake_truncated'])

            # F5: run batch overflow on tick 1 + expired empty tick 2 -> run_ids=[1,2], tick_ids=[2]
            prune_case = {
                'op': 'select_prune_targets',
                'cutoff_at': '2023-11-14T22:13:20.000000+00:00',
                'current_tick_id': 99,
                'batch_size': 2,
                'runs': [
                    {'id': 1, 'tick_id': 1, 'started_at': '2023-11-14T22:13:10.000000+00:00'},
                    {'id': 2, 'tick_id': 1, 'started_at': '2023-11-14T22:13:11.000000+00:00'},
                    {'id': 3, 'tick_id': 1, 'started_at': '2023-11-14T22:13:12.000000+00:00'},
                ],
                'ticks': [
                    {'id': 1, 'started_at': '2023-11-14T22:13:10.000000+00:00', 'has_runs': True},
                    {'id': 2, 'started_at': '2023-11-14T22:13:11.000000+00:00', 'has_runs': False},
                ],
            }
            prune_res = core_difftest._eval_select_prune_targets(prune_case, env)
            self.assertEqual(prune_res['run_ids'], [1, 2])
            self.assertEqual(prune_res['tick_ids'], [2])

            # H1: tick-phase real-time deadline expiration in prune_check_history must raise generation error
            orig_prune = core_difftest.app.prune_check_history
            prune_calls = [0]

            def prune_with_tick_deadline_stall(*args, **kwargs):
                prune_calls[0] += 1
                if prune_calls[0] == 2:
                    mono_seq = iter([1000.0, 1000.0, 1020.0])
                    with mock.patch.object(
                        core_difftest.app.time, 'monotonic',
                        side_effect=lambda: next(mono_seq, 1020.0),
                    ):
                        return orig_prune(*args, **kwargs)
                return orig_prune(*args, **kwargs)

            with mock.patch.object(core_difftest.app, 'prune_check_history', side_effect=prune_with_tick_deadline_stall):
                with self.assertRaises(RuntimeError):
                    core_difftest._eval_select_prune_targets(prune_case, env)

            prune_calls[0] = 0
            with tempfile.TemporaryDirectory() as tmp:
                err_out = Path(tmp) / 'failed-cases.jsonl'
                with mock.patch.object(core_difftest.app, 'prune_check_history', side_effect=prune_with_tick_deadline_stall):
                    rc = core_difftest.main([
                        'generate', '--ops', 'select_prune_targets', '--random-per-op', '0', '--out', str(err_out),
                    ])
                self.assertEqual(rc, 2)
                self.assertFalse(err_out.exists())
        finally:
            env.close()

    def test_write_atomic_refuses_overwrite_by_default_and_secures_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            nested_out = tmp_path / 'priv_sub' / 'deep' / 'cases.jsonl'
            gen1 = subprocess.run(
                [sys.executable, str(SCRIPT), 'generate', '--ops', 'wake_format_reasons', '--random-per-op', '0', '--out', str(nested_out)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(gen1.returncode, 0, gen1.stderr)
            self.assertEqual(stat.S_IMODE((tmp_path / 'priv_sub').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((tmp_path / 'priv_sub' / 'deep').stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(nested_out.stat().st_mode), 0o600)

            # Second write without --overwrite must fail with exit code 2
            gen2 = subprocess.run(
                [sys.executable, str(SCRIPT), 'generate', '--ops', 'wake_format_reasons', '--random-per-op', '0', '--out', str(nested_out)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(gen2.returncode, 2)

            # With --overwrite it succeeds
            gen3 = subprocess.run(
                [sys.executable, str(SCRIPT), 'generate', '--ops', 'wake_format_reasons', '--random-per-op', '0', '--overwrite', '--out', str(nested_out)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(gen3.returncode, 0, gen3.stderr)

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
                # CARGO_TARGET_DIR debug binary takes precedence over repo release binary
                self.assertEqual(core_difftest._default_adapter_cmd(), [str(custom_debug)])

                # H2: non-executable release binary in CARGO_TARGET_DIR is skipped in favor of executable debug binary
                (tdir / 'release').mkdir(parents=True)
                custom_release = tdir / 'release' / 'cue-core-adapter'
                custom_release.write_text('#!/bin/sh\n', encoding='utf-8')
                custom_release.chmod(0o644)
                self.assertEqual(core_difftest._default_adapter_cmd(), [str(custom_debug)])

                # Once release binary becomes executable, it takes precedence over debug binary
                custom_release.chmod(0o755)
                self.assertEqual(core_difftest._default_adapter_cmd(), [str(custom_release)])

            # Non-executable release binary alone falls back to cargo run (and not stale repo release)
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

            # Empty CARGO_TARGET_DIR dir does not fall back to stale repo release binary
            empty_tdir = tmp_path / 'empty-target'
            empty_tdir.mkdir(parents=True)
            with mock.patch.object(core_difftest, 'ROOT', fake_root), \
                    mock.patch.dict(os.environ, {'CARGO_TARGET_DIR': str(empty_tdir)}), \
                    mock.patch('shutil.which', return_value='/usr/bin/cargo'):
                cmd = core_difftest._default_adapter_cmd()
                self.assertEqual(cmd[0], '/usr/bin/cargo')
                self.assertIn('--locked', cmd)
                self.assertIn('--offline', cmd)

        # When no prebuilt binaries exist, fallback uses cargo run --locked --offline
        with mock.patch.object(Path, 'is_file', return_value=False), \
                mock.patch('shutil.which', return_value='/usr/bin/cargo'):
            fallback = core_difftest._default_adapter_cmd()
            self.assertIn('--locked', fallback)
            self.assertIn('--offline', fallback)

    def test_generated_cases_have_no_duplicates_and_hit_new_boundaries(self):
        cases = core_difftest.generate_cases(seed=848)
        seen = set()
        for rec in cases:
            key = (rec['op'], json.dumps(rec['input'], ensure_ascii=False, sort_keys=True, separators=(',', ':')))
            self.assertNotIn(key, seen)
            seen.add(key)

        stags = [r for r in cases if r['op'] == 'detect_stagnation']
        self.assertTrue(any(
            r['expected'].get('action') == 'created' and len(r['expected']['task']['remaining']) == 2000
            for r in stags
        ))
        self.assertTrue(any(
            len(r['input']['candidates']) > 1 and r['expected'].get('reason') == 'invalid_created_at'
            for r in stags
        ))
        import base64
        parse_cases = [r for r in cases if r['op'] == 'parse_events']
        self.assertTrue(any(
            b'"$serde_json::private::Number":true' in base64.b64decode(r['input']['stdout_b64'])
            and r['expected'].get('valid') is True
            for r in parse_cases
        ))
        self.assertTrue(any(
            b'"title":{"$serde_json::private::Number":"123"}' in base64.b64decode(r['input']['stdout_b64'])
            and r['expected'].get('valid') is False
            for r in parse_cases
        ))
        statuses = [r for r in cases if r['op'] == 'check_status_data']
        self.assertTrue(any(r['expected'].get('max_overdue_check') == 'ok_tie' for r in statuses))
        self.assertTrue(any(r['expected'].get('max_overdue_check') == 'fail_base' for r in statuses))
        self.assertTrue(any(
            r['input']['check_ticks'] and all('wake_disabled' not in t for t in r['input']['check_ticks'])
            for r in statuses
        ))
        prunes = [r for r in cases if r['op'] == 'select_prune_targets']
        self.assertTrue(any(
            len(r['expected']['run_ids']) == r['input']['batch_size'] and len(r['expected']['tick_ids']) > 0
            for r in prunes
        ))
        self.assertTrue(any(
            len(r['expected']['run_ids']) == r['input']['batch_size']
            and len(r['expected']['tick_ids']) == r['input']['batch_size']
            for r in prunes
        ))
        quirk_ts = core_difftest._ISO_QUIRK_ZERO_OFFSET_FRACTIONAL
        has_quirk = any(
            r['op'] == 'due_info' and r['input']['row'].get('last_started') == quirk_ts
            for r in cases
        )
        self.assertEqual(has_quirk, core_difftest._supports_iso_timestamp(quirk_ts))

        vc_cases = [r for r in cases if r['op'] == 'validate_config']
        self.assertTrue(any(
            isinstance(r['input']['config'], dict)
            and isinstance(r['input']['config'].get('checks'), list)
            and r['input']['config']['checks']
            and isinstance(r['input']['config']['checks'][0], dict)
            and r['input']['config']['checks'][0].get('interval') == 10 ** 400
            and r['expected'] == {'ok': True, 'op': 'validate_config', 'valid': False}
            for r in vc_cases
        ))
        self.assertTrue(any(
            isinstance(r['input']['config'], dict)
            and isinstance(r['input']['config'].get('checks'), list)
            and r['input']['config']['checks']
            and isinstance(r['input']['config']['checks'][0], dict)
            and r['input']['config']['checks'][0].get('interval') == -(10 ** 400)
            and r['expected'] == {'ok': True, 'op': 'validate_config', 'valid': False}
            for r in vc_cases
        ))
        self.assertTrue(any(
            isinstance(r['input']['config'], dict)
            and 'extra' in r['input']['config']
            and r['expected'] == {'ok': True, 'op': 'validate_config', 'valid': False}
            for r in vc_cases
        ))
        for code in ('non_finite_number', 'recursion_limit_exceeded'):
            self.assertIsNone(core_difftest._compare_case_response(
                'validate_config',
                {'ok': True, 'op': 'validate_config', 'valid': False},
                {'ok': True, 'op': 'validate_config', 'valid': False, 'error': {'code': code, 'message': 'err'}},
            ))
        unknown_diff = core_difftest._compare_case_response(
            'validate_config',
            {'ok': True, 'op': 'validate_config', 'valid': False},
            {'ok': True, 'op': 'validate_config', 'valid': False, 'error': {'code': 'unknown_parse_err', 'message': 'err'}},
        )
        self.assertIsNotNone(unknown_diff)
        self.assertEqual(unknown_diff[0], '$.error')

    def test_due_info_iso_quirk_case_is_gated_by_fromisoformat_probe(self):
        quirk_ts = core_difftest._ISO_QUIRK_ZERO_OFFSET_FRACTIONAL
        real_parse_iso_ts = core_difftest.app._parse_iso_ts

        def _is_quirk_case(rec):
            return (
                rec['op'] == 'due_info'
                and rec['input']['row'].get('last_started') == quirk_ts
            )

        self.assertTrue(core_difftest._supports_iso_timestamp('2023-11-14T22:13:20Z'))
        self.assertTrue(core_difftest._supports_iso_timestamp('2023-11-15T07:13:20+09:00'))
        self.assertTrue(core_difftest._supports_iso_timestamp(quirk_ts))
        self.assertFalse(core_difftest._supports_iso_timestamp('not-a-timestamp'))

        def _accepting_parse(value):
            if value == quirk_ts:
                return 1_700_000_000.0
            return real_parse_iso_ts(value)

        def _rejecting_parse(value):
            if value == quirk_ts:
                raise ValueError(f'Invalid isoformat string: {value!r}')
            return real_parse_iso_ts(value)

        with mock.patch.object(core_difftest.app, '_parse_iso_ts', side_effect=_accepting_parse):
            self.assertTrue(core_difftest._supports_iso_timestamp(quirk_ts))
            accepted = core_difftest.generate_cases(seed=848, ops=('due_info',))

        self.assertEqual(sum(1 for rec in accepted if _is_quirk_case(rec)), 1)

        with mock.patch.object(core_difftest.app, '_parse_iso_ts', side_effect=_rejecting_parse):
            self.assertFalse(core_difftest._supports_iso_timestamp(quirk_ts))
            with tempfile.TemporaryDirectory() as tmp:
                out_path = Path(tmp) / 'rejected.jsonl'
                rc = core_difftest.main([
                    'generate', '--seed', '848', '--ops', 'due_info', '--out', str(out_path),
                ])
                self.assertEqual(rc, 0)
                rejected = core_difftest._read_jsonl(out_path)

        self.assertEqual(len(rejected), len(accepted) - 1)
        self.assertFalse(any(_is_quirk_case(rec) for rec in rejected))
        self.assertEqual(rejected, [rec for rec in accepted if not _is_quirk_case(rec)])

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
        cargo = _find_cargo()
        if cargo is None:
            raise unittest.SkipTest('cargo が見つからないため Rust アダプタとの difftest を skip します')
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

    def test_small_deterministic_cases_match_rust_adapter_and_mutation_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cases_path = tmp_dir / 'cases.jsonl'
            report_path = tmp_dir / 'report.json'

            gen = subprocess.run(
                [sys.executable, str(SCRIPT), 'generate', '--seed', '848', '--random-per-op', '2', '--out', str(cases_path)],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(gen.returncode, 0, gen.stderr)

            adapter_cmd = shlex.quote(self.adapter_bin)
            run = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(cases_path), '--adapter-cmd', adapter_cmd, '--out', str(report_path)],
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(run.returncode, 0, f'stderr={run.stderr}\nreport={report_path.read_text() if report_path.exists() else ""}')
            report = json.loads(report_path.read_text(encoding='utf-8'))
            summary = report['summary']
            self.assertGreater(summary['compared_cases'], 0)
            self.assertEqual(summary['matched_cases'], summary['compared_cases'])
            self.assertEqual(summary['mismatched_cases'], 0)
            self.assertEqual(summary['error_cases'], 0)
            self.assertEqual(report['mismatches'], [])
            self.assertEqual(report['warnings'], [])
            self.assertEqual(set(summary['by_op'].keys()), set(core_difftest.SUPPORTED_OPS))

            # 変異チェック: expected を 1 件だけ書き換えたらそのケースだけを不一致として挙げ終了コード非ゼロ
            lines = cases_path.read_text(encoding='utf-8').splitlines()
            mutated = []
            mutated_index = None
            mutated_op = None
            for idx, line in enumerate(lines):
                rec = json.loads(line)
                if mutated_index is None and rec['op'] == 'due_info':
                    rec['expected']['is_due'] = not rec['expected']['is_due']
                    mutated_index = idx
                    mutated_op = rec['op']
                mutated.append(json.dumps(rec, ensure_ascii=False))
            self.assertIsNotNone(mutated_index)

            mutated_path = tmp_dir / 'mutated.jsonl'
            mutated_report_path = tmp_dir / 'mutated-report.json'
            mutated_path.write_text('\n'.join(mutated) + '\n', encoding='utf-8')

            mut_run = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(mutated_path), '--adapter-cmd', adapter_cmd, '--out', str(mutated_report_path)],
                capture_output=True, text=True, timeout=120,
            )
            self.assertNotEqual(mut_run.returncode, 0)
            self.assertEqual(mut_run.returncode, 1)
            mut_report = json.loads(mutated_report_path.read_text(encoding='utf-8'))
            self.assertEqual(mut_report['summary']['mismatched_cases'], 1)
            self.assertEqual(mut_report['summary']['error_cases'], 0)
            self.assertEqual(len(mut_report['mismatches']), 1)
            self.assertEqual(mut_report['mismatches'][0]['case_index'], mutated_index)
            self.assertEqual(mut_report['mismatches'][0]['op'], mutated_op)
            self.assertEqual(mut_report['mismatches'][0]['field'], '$.is_due')

            # valid=False -> valid=True の変異チェックも同様に不一致を検出して非ゼロ終了すること
            mutated_valid = []
            mutated_valid_idx = None
            for idx, line in enumerate(lines):
                rec = json.loads(line)
                if mutated_valid_idx is None and rec['op'] == 'parse_events' and rec['expected'].get('valid') is False:
                    rec['expected'] = {'ok': True, 'op': 'parse_events', 'valid': True, 'count': 0, 'events': []}
                    mutated_valid_idx = idx
                mutated_valid.append(json.dumps(rec, ensure_ascii=False))
            self.assertIsNotNone(mutated_valid_idx)
            mutated_valid_path = tmp_dir / 'mutated-valid.jsonl'
            mutated_valid_report = tmp_dir / 'mutated-valid-report.json'
            mutated_valid_path.write_text('\n'.join(mutated_valid) + '\n', encoding='utf-8')
            mut_valid_run = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(mutated_valid_path), '--adapter-cmd', adapter_cmd, '--out', str(mutated_valid_report)],
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(mut_valid_run.returncode, 1)
            mut_valid_rep = json.loads(mutated_valid_report.read_text(encoding='utf-8'))
            self.assertEqual(mut_valid_rep['summary']['mismatched_cases'], 1)
            self.assertEqual(mut_valid_rep['mismatches'][0]['case_index'], mutated_valid_idx)
            self.assertEqual(mut_valid_rep['mismatches'][0]['op'], 'parse_events')

    def test_check_status_data_tick_summary_parity_and_old_adapter_rejection(self):
        cases = core_difftest.generate_cases(seed=848, ops=('check_status_data',))
        with_summary = [c for c in cases if 'tick_summary' in c['input']]
        without_summary = [c for c in cases if 'tick_summary' not in c['input']]
        self.assertGreater(len(with_summary), 0, 'expected check_status_data cases with tick_summary')
        self.assertGreater(len(without_summary), 0, 'expected check_status_data cases without tick_summary')

        for c in with_summary:
            self.assertIs(c['expected'].get('tick_summary_applied'), True)
        for c in without_summary:
            self.assertNotIn('tick_summary_applied', c['expected'])

        # At least one tick_summary case must have older ticks outside recent check_ticks affecting summary values
        self.assertTrue(any(
            c['expected']['last_ok_tick_at'] is not None
            and all(t['status'] != 'ok' for t in c['input']['check_ticks'])
            for c in with_summary
        ))

        # An old-style adapter that ignores tick_summary (no tick_summary_applied, recomputes from truncated check_ticks) must fail
        old_adapter_code = """
import json, sys
sys.path.insert(0, sys.argv[1])
from scripts import core_difftest
inp = json.loads(sys.stdin.read())
env = core_difftest._ScratchEnv()
try:
    no_summary_inp = {k: v for k, v in inp.items() if k != 'tick_summary'}
    resp = core_difftest._eval_check_status_data(no_summary_inp, env)
    print(json.dumps(resp))
finally:
    env.close()
"""
        old_rep = core_difftest.run_cases(
            with_summary,
            adapter_cmd=[sys.executable, '-c', old_adapter_code, str(ROOT)],
        )
        self.assertEqual(old_rep['summary']['matched_cases'], 0)
        self.assertEqual(old_rep['summary']['mismatched_cases'], len(with_summary))

        # Real Rust adapter matches both with_summary and without_summary cases
        rep = core_difftest.run_cases(cases, adapter_cmd=[self.adapter_bin])
        self.assertEqual(rep['summary']['mismatched_cases'], 0, rep['mismatches'])
        self.assertEqual(rep['summary']['error_cases'], 0, rep['mismatches'])
        self.assertEqual(rep['summary']['matched_cases'], len(cases))

    def test_validate_config_parse_failure_codes_match_and_fail_without_allowlist(self):
        vc_cases = core_difftest.generate_cases(seed=848, ops=('validate_config',), random_per_op=0)
        # Verify the Rust adapter emits both new error codes for generated cases
        codes_seen = set()
        for case in vc_cases:
            resp = core_difftest._invoke_adapter([self.adapter_bin], case['input'], timeout=10.0)
            if resp.get('valid') is False:
                codes_seen.add(resp['error']['code'])
        self.assertIn('non_finite_number', codes_seen)
        self.assertIn('recursion_limit_exceeded', codes_seen)

        rep = core_difftest.run_cases(vc_cases, adapter_cmd=[self.adapter_bin])
        self.assertEqual(rep['summary']['mismatched_cases'], 0, rep['mismatches'])
        self.assertEqual(rep['summary']['error_cases'], 0, rep['mismatches'])
        self.assertEqual(rep['summary']['matched_cases'], len(vc_cases))

        # Mutation check: removing the two new codes causes exact mismatches on those cases
        reduced = core_difftest.VALIDATE_CONFIG_ERROR_CODES - {'non_finite_number', 'recursion_limit_exceeded'}
        with mock.patch.object(core_difftest, 'VALIDATE_CONFIG_ERROR_CODES', reduced):
            mut_rep = core_difftest.run_cases(vc_cases, adapter_cmd=[self.adapter_bin])
        self.assertEqual(mut_rep['summary']['error_cases'], 0)
        self.assertEqual(mut_rep['summary']['mismatched_cases'], 4)
        self.assertTrue(all(m['field'] == '$.error' for m in mut_rep['mismatches']))

    def test_frozen_golden_cases_match_rust_adapter_and_mutation_fails(self):
        # fail-closed: ゴールデン欠落・破損 JSON は skip せずそのまま失敗させる
        cases = core_difftest._read_jsonl(GOLDEN_CASES_PATH)
        self.assertGreater(len(cases), 0)

        report = core_difftest.run_cases(cases, adapter_cmd=[self.adapter_bin])
        summary = report['summary']
        self.assertEqual(summary['total_cases'], len(cases), report['mismatches'][:3])
        self.assertEqual(summary['compared_cases'], len(cases), report['mismatches'][:3])
        self.assertEqual(summary['matched_cases'], len(cases), report['mismatches'][:3])
        self.assertEqual(summary['mismatched_cases'], 0, report['mismatches'][:3])
        self.assertEqual(summary['error_cases'], 0, report['mismatches'][:3])
        self.assertEqual(report['mismatches'], [])
        self.assertEqual(report['warnings'], [])
        self.assertEqual(set(summary['by_op'].keys()), set(core_difftest.SUPPORTED_OPS))

        # 変異チェック: 凍結ゴールデンの 1 ケースだけ expected を書き換えると不一致として失敗する
        target = next((c for c in cases if c.get('op') == 'due_info' and c.get('expected', {}).get('ok') is True), None)
        self.assertIsNotNone(target)
        mutated = copy.deepcopy(target)
        mutated['expected']['is_due'] = not mutated['expected']['is_due']
        mut_rep = core_difftest.run_cases([mutated], adapter_cmd=[self.adapter_bin])
        self.assertEqual(mut_rep['summary']['compared_cases'], 1)
        self.assertEqual(mut_rep['summary']['matched_cases'], 0)
        self.assertEqual(mut_rep['summary']['mismatched_cases'], 1)
        self.assertEqual(mut_rep['summary']['error_cases'], 0)
        self.assertEqual(mut_rep['mismatches'][0]['op'], 'due_info')
        self.assertEqual(mut_rep['mismatches'][0]['field'], '$.is_due')


if __name__ == '__main__':
    unittest.main()
