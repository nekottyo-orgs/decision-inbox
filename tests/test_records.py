import contextlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import Store
from test_app import isolated_env

ROOT = Path(__file__).resolve().parents[1]
HEAD = 'a' * 40


class RecordCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'records.sqlite3'

    def cli(self, *arguments):
        return subprocess.run([sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *arguments],
                              capture_output=True, text=True, timeout=10, env=isolated_env(self.temp.name))

    def ok(self, *arguments):
        result = self.cli(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def send(self, *extra, at='1797771680088462', req='req-1'):
        return ('send-log', 'record', '--run-id', 'run-1', '--at', at, '--req', req, '--pane', 'w1:p1',
                '--cli', 'claude', '--rc', '0', *extra)

    def check(self, *extra):
        return ('completion-check', 'record', '--run-id', 'run-1', '--msg', '1-report.msg', *extra)

    def checks(self):
        return self.ok('completion-check', 'list', '--run-id', 'run-1')['checks']

    def test_送信記録は全列を保存し同じ再送は増えず内容違いは拒否する(self):
        arguments = self.send('--kind', 'initial', '--session-id', 'sid', '--mode', 'none', '--socket', '/tmp/h.sock')
        first = self.ok(*arguments)
        self.assertEqual(self.ok(*arguments), first)
        conflict = self.cli(*self.send('--kind', 'nudge'))
        self.assertEqual(conflict.returncode, 1, conflict.stdout)
        self.assertIn('error', json.loads(conflict.stderr))
        earlier = self.ok(*self.send(at='5', req='req-2'))
        self.assertEqual(self.ok('send-log', 'list', '--run-id', 'run-1')['sends'], [earlier, first])
        self.assertEqual(self.ok('send-log', 'list', '--run-id', 'run-1', '--req', 'req-1')['sends'], [first])
        self.assertEqual(
            {name: first[name] for name in ('at', 'cli', 'rc', 'kind', 'session_id', 'mode', 'socket')},
            {'at': 1797771680088462, 'cli': 'claude', 'rc': 0, 'kind': 'initial', 'session_id': 'sid', 'mode': 'none', 'socket': '/tmp/h.sock'})

    def test_完了確認は対象ごとに置き換え同じ再送は時刻を保つ(self):
        arguments = self.check('--target', 'https://github.com/o/r/pull/1', '--evidence', 'CI を確認', '--head', HEAD)
        first = self.ok(*arguments, '--recorded-at', '2026-12-20T00:00:00Z')
        self.assertEqual(self.ok(*arguments), first)
        exception = self.ok(*self.check('--exception-reason', '照合できない'))
        replaced = self.ok(*self.check('--target', 'https://github.com/o/r/pull/1', '--evidence', '新しい head を確認', '--head', 'b' * 40))
        self.assertEqual(self.checks(), [exception, replaced])
        self.assertEqual(self.ok('completion-check', 'list', '--run-id', 'run-1', '--target', '')['checks'], [exception])

    def test_完了確認は_msg_で絞り込める(self):
        first = self.ok(*self.check('--exception-reason', 'r'))
        self.ok('completion-check', 'record', '--run-id', 'run-1', '--msg', '2-report.msg', '--exception-reason', 'r')
        self.assertEqual(self.ok('completion-check', 'list', '--run-id', 'run-1', '--msg', '1-report.msg')['checks'], [first])

    def test_draft_の_PR_は_draft_の印を_head_に残せる(self):
        for index, head in enumerate(('draft', 'draft ' + HEAD)):
            row = self.ok(*self.check('--target', f'https://github.com/o/r/pull/{index}', '--evidence', 'e', '--head', head))
            self.assertEqual(row['head'], head)

    def test_不正な入力は記録しない(self):
        for arguments in (
            self.send(at='0'),
            self.send(at=str(2 ** 63)),
            self.send('--rc', '256'),
            self.send('--rc', '-1'),
            self.check('--exception-reason', '   '),
            self.check('--target', 'x', '--evidence', 'e', '--exception-reason', '   '),
            self.check('--exception-reason', 'r', '--evidence', 'e'),
            self.check('--exception-reason', 'r', '--head', HEAD),
            self.check(),
            self.check('--target', 'x'),
            self.check('--target', 'x', '--evidence', 'e', '--exception-reason', 'r'),
            self.check('--target', 'x', '--evidence', 'e', '--head', 'short'),
            self.check('--target', 'x', '--evidence', 'e', '--head', 'draft short'),
            self.check('--exception-reason', 'r', '--recorded-at', '2026-12-20'),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.cli(*arguments).returncode, 1)
        self.assertEqual(self.ok('send-log', 'list', '--run-id', 'run-1')['sends'], [])
        self.assertEqual(self.checks(), [])

    def test_対応の判定は_DB_を作らない(self):
        for name in ('send-log', 'completion-check'):
            self.assertEqual(self.cli(name, '--help').returncode, 0)
        self.assertFalse(self.db.exists())

    def test_照会は表の無い_DB_を書き換えず空を返し無い_DB_は失敗する(self):
        self.assertEqual(self.cli('send-log', 'list', '--run-id', 'run-1').returncode, 1)
        self.assertFalse(self.db.exists())
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.execute('CREATE TABLE other (id)')
        before = self.db.read_bytes()
        self.assertEqual(self.ok('send-log', 'list', '--run-id', 'run-1'), {'sends': []})
        self.assertEqual(self.checks(), [])
        self.assertEqual(self.db.read_bytes(), before)

    def test_表の追加は_user_version_を上げない(self):
        Store(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0], 2)


if __name__ == '__main__':
    unittest.main()
