import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1] / 'app.py'
OLD_PYTHON = '/usr/bin/python3'


def can_reexec():
    try:
        out = subprocess.run([OLD_PYTHON, '-c', 'import sys;print(sys.version_info[:2] < (3, 11))'],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return False
    return out.strip() == 'True' and any(
        shutil.which(f'python3.{minor}', path='/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin')
        for minor in range(11, 41))


class PythonReexecTest(unittest.TestCase):
    @unittest.skipUnless(can_reexec(), '3.11 未満の /usr/bin/python3 か、差し替え先の python が無い')
    def test_old_python_reexecs_into_newer_python(self):
        # tomllib を持たない python で起動しても、新しい python へ差し替わって --help が通る
        env = {**os.environ, 'PATH': '/usr/bin:/bin'}
        result = subprocess.run([OLD_PYTHON, str(APP), '--help'], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Local decision inbox', result.stdout)

    def run_as_old_python(self, available, path=''):
        """3.9 で直接起動したことにする。available は見つかる python の名前"""
        searched = []

        def which(name, path):
            searched.append(path)
            return f'/new/{name}' if name in available else None

        with mock.patch.object(sys, 'version_info', (3, 9, 6)), \
                mock.patch.object(sys, 'argv', [str(APP), 'list']), \
                mock.patch.dict(os.environ, {'PATH': path}), \
                mock.patch('shutil.which', which), \
                mock.patch('os.execv', side_effect=SystemExit('execv')) as execv, \
                self.assertRaises(SystemExit) as stopped:
            runpy.run_path(str(APP), run_name='__main__')
        return execv, stopped.exception.code, searched

    def test_newest_python_is_chosen(self):
        # 3.10 以下は選ばず、3.15 以降も見つける
        execv, _, _ = self.run_as_old_python({'python3.10', 'python3.11', 'python3.15'})
        execv.assert_called_once_with('/new/python3.15', ['/new/python3.15', str(APP), 'list'])

    def test_empty_path_entries_are_not_searched(self):
        # which は空要素を cwd と読むので、cwd の実行ファイルを起動しうる
        for path in ('', ':/usr/bin::/bin:'):
            with self.subTest(path=path):
                _, _, searched = self.run_as_old_python({'python3.11'}, path)
                self.assertNotIn('', searched[0].split(os.pathsep))

    def test_missing_python_stops_with_message(self):
        execv, code, _ = self.run_as_old_python({'python3.10'})
        execv.assert_not_called()
        self.assertEqual(code, 'decision-inbox は Python 3.11 以上が必要です')

    def test_import_does_not_reexec(self):
        # import 側 (cue_tui など) のプロセスを置き換えない。3.9 と同じく tomllib の欠落で止まる
        with mock.patch.object(sys, 'version_info', (3, 9, 6)), \
                mock.patch.dict(sys.modules, {'tomllib': None}), \
                mock.patch('shutil.which', lambda name, path: f'/new/{name}'), \
                mock.patch('os.execv', side_effect=SystemExit('execv')) as execv, \
                self.assertRaises(ModuleNotFoundError):
            runpy.run_path(str(APP), run_name='app')
        execv.assert_not_called()


if __name__ == '__main__':
    unittest.main()
