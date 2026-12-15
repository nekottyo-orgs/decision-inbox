import os
from pathlib import Path
import subprocess
import unittest

APP = Path(__file__).resolve().parents[1] / 'app.py'
OLD_PYTHON = '/usr/bin/python3'


def old_python_version():
    try:
        out = subprocess.run([OLD_PYTHON, '-c', 'import sys;print(sys.version_info[:2] < (3, 11))'],
                             capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return False
    return out.strip() == 'True'


class PythonReexecTest(unittest.TestCase):
    @unittest.skipUnless(old_python_version(), '3.11 未満の /usr/bin/python3 が無い')
    def test_old_python_reexecs_into_newer_python(self):
        # tomllib を持たない python で起動しても、新しい python へ差し替わって --help が通る
        env = {**os.environ, 'PATH': '/usr/bin:/bin'}
        result = subprocess.run([OLD_PYTHON, str(APP), '--help'], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Local decision inbox', result.stdout)


if __name__ == '__main__':
    unittest.main()
