import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import core_difftest  # noqa: E402

SCRIPT = ROOT / 'scripts' / 'core_difftest.py'


def _find_cargo():
    cargo = shutil.which('cargo')
    if cargo:
        return cargo
    candidate = Path.home() / '.cargo' / 'bin' / 'cargo'
    if candidate.is_file():
        return str(candidate)
    return None


class CoreDifftestUnitTests(unittest.TestCase):
    def test_compare_json_strict_distinguishes_bool_from_int(self):
        self.assertIsNotNone(core_difftest._compare_json_strict(True, 1))
        self.assertIsNotNone(core_difftest._compare_json_strict(False, 0))
        self.assertIsNotNone(core_difftest._compare_json_strict(1, 1.0))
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

        # 5. Zero compared cases emits warning via CLI
        with tempfile.TemporaryDirectory() as tmp:
            empty_cases = Path(tmp) / 'empty.jsonl'
            empty_cases.write_text('', encoding='utf-8')
            res = subprocess.run(
                [sys.executable, str(SCRIPT), 'run', '--cases', str(empty_cases), '--adapter-cmd', 'true'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn('no_compared_cases', res.stderr)
            parsed = json.loads(res.stdout)
            self.assertEqual(parsed['summary']['compared_cases'], 0)
            self.assertTrue(any('no_compared_cases' in w for w in parsed['warnings']))


class CoreDifftestRustAdapterTests(unittest.TestCase):
    adapter_bin = None

    @classmethod
    def setUpClass(cls):
        cargo = _find_cargo()
        if cargo is None:
            raise unittest.SkipTest('cargo が見つからないため Rust アダプタとの difftest を skip します')
        manifest = ROOT / 'core-rs' / 'Cargo.toml'
        build = subprocess.run(
            [cargo, 'build', '--manifest-path', str(manifest), '-p', 'cue-core-adapter', '--locked'],
            capture_output=True, text=True, timeout=300,
        )
        if build.returncode != 0:
            raise AssertionError(f'cargo build failed:\n{build.stdout}\n{build.stderr}')
        bin_path = ROOT / 'core-rs' / 'target' / 'debug' / 'cue-core-adapter'
        if not bin_path.is_file():
            raise AssertionError(f'built adapter binary missing: {bin_path}')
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


if __name__ == '__main__':
    unittest.main()
