import http.client
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import Store, main, make_server, pr_status_data, pr_verification_data, pr_verification_path, record_pr_verification
from test_app import isolated_env

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000
DAY = 86400


def url(number, repo='nekottyo/cue'):
    return f'https://github.com/{repo}/pull/{number}'


def payload(number=1, env='prod', state='done', **fields):
    return {'url': url(number), 'title': f'PR {number}', 'env': env, 'state': state, **fields}


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.db = self.dir / 'cue.db'
        Store(self.db)

    def record(self, *args, now=NOW, **fields):
        return record_pr_verification(self.db, payload(*args, **fields), now=now)

    def data(self, now=NOW):
        return pr_verification_data(self.db, now=now)


class RecordTest(Base):
    def test_write_creates_private_file_and_returns_record(self):
        record = self.record(1, env='stg', state='pending', summary='prod 待ち', items=[{'label': 'smoke', 'result': 'todo'}], change='ISSUE-1')
        path = pr_verification_path(self.db)
        self.assertEqual(path.parent, self.db.resolve().parent)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        saved = json.loads(path.read_text())
        self.assertEqual(saved['version'], 1)
        self.assertEqual(saved['records']['nekottyo/cue#1'], record)
        self.assertEqual((record['stg']['state'], record['prod'], record['change'], record['merged_at']), ('pending', None, 'ISSUE-1', '2027-01-15T08:00:00Z'))
        self.assertEqual([p.name for p in path.parent.iterdir() if p.name.startswith('.pr-verification.') and not p.name.endswith('.lock')], [])

    def test_key_is_lowercased_and_other_env_is_kept_and_env_replaced_whole(self):
        self.record(1, env='stg', state='done', summary='ok', run_url='https://example.com/run/1')
        record_pr_verification(self.db, {**payload(1, env='prod', state='pending'), 'url': url(1).replace('nekottyo', 'Nekottyo')}, now=NOW + 5)
        saved = json.loads(pr_verification_path(self.db).read_text())['records']
        self.assertEqual(list(saved), ['nekottyo/cue#1'])
        self.assertEqual((saved['nekottyo/cue#1']['stg']['state'], saved['nekottyo/cue#1']['prod']['state']), ('done', 'pending'))
        again = self.record(1, env='stg', state='failed', now=NOW + 9)
        self.assertEqual((again['stg']['summary'], again['stg']['run_url'], again['prod']['state']), ('', None, 'pending'))

    def test_idempotent_keeps_updated_at_when_unchanged(self):
        first = self.record(1, state='done', summary='x')
        path = pr_verification_path(self.db)
        before = path.read_text()
        self.assertEqual(self.record(1, state='done', summary='x', now=NOW + 100), first)
        self.assertEqual(path.read_text(), before)
        changed = self.record(1, state='done', summary='y', now=NOW + 100)
        self.assertEqual((changed['updated_at'] > first['updated_at'], changed['merged_at']), (True, first['merged_at']))

    def test_title_required_only_for_new_record_and_merged_at_given(self):
        with self.assertRaises(ValueError):
            record_pr_verification(self.db, {'url': url(1), 'env': 'prod', 'state': 'done'}, now=NOW)
        self.record(1, merged_at='2026-12-01T00:00:00+09:00')
        kept = record_pr_verification(self.db, {'url': url(1), 'env': 'stg', 'state': 'done'}, now=NOW)
        self.assertEqual((kept['title'], kept['merged_at']), ('PR 1', '2026-11-30T15:00:00Z'))

    def test_validation_errors(self):
        bad = [
            {'url': 'https://github.com/a/b/pull/1/files'}, {'url': 'http://github.com/a/b/pull/1'}, {'env': 'dev'}, {'state': 'ok'},
            {'run_url': 'http://example.com'}, {'run_url': 'https://a b'}, {'run_url': 3}, {'summary': 3}, {'title': 3},
            {'items': 'x'}, {'items': [{'label': 'a', 'result': 'maybe'}]}, {'items': [{'label': 'a'}]},
            {'items': [{'label': 'a', 'result': 'ok'}] * 21}, {'items': [{'label': ' ', 'result': 'ok'}]},
            {'state': 'none'}, {'state': 'none', 'reason': '  '}, {'merged_at': 'yesterday'}, {'merged_at': 3}, {'extra': 1}, {'change': 3},
        ]
        for fields in bad:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                record_pr_verification(self.db, {**payload(), **fields}, now=NOW)
        with self.assertRaises(ValueError):
            record_pr_verification(self.db, [], now=NOW)
        self.assertFalse(pr_verification_path(self.db).exists())

    def test_none_needs_reason_and_text_is_cleaned_and_cut(self):
        record = self.record(1, state='none', reason='path filter 外で deploy run なし')
        self.assertEqual(record['prod']['state'], 'none')
        record = self.record(2, title='t' * 300, summary='a\x00b‮' + 's' * 500, reason='r' * 500, change='c' * 300,
                             items=[{'label': 'l' * 300, 'result': 'ok'}])
        self.assertEqual((len(record['title']), len(record['change']), len(record['prod']['reason']), len(record['prod']['items'][0]['label'])), (200, 200, 400, 200))
        self.assertEqual(record['prod']['summary'][:5], 'a b s')
        self.assertEqual(len(record['prod']['summary']), 400)

    def test_broken_file_is_moved_aside_not_lost(self):
        path = pr_verification_path(self.db)
        path.write_text('{broken')
        self.record(1)
        self.assertEqual(path.with_name(path.name + '.broken').read_text(), '{broken')
        self.assertIn('nekottyo/cue#1', json.loads(path.read_text())['records'])

    def test_failed_write_leaves_no_temp_file(self):
        from unittest.mock import patch
        with patch('app.os.replace', side_effect=OSError('x')), self.assertRaises(OSError):
            self.record(1)
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith('.pr-verification.') and not p.name.endswith('.lock')], [])


class DeriveTest(Base):
    def test_missing_or_broken_file_is_empty(self):
        empty = {'entries': [], 'pending': 0, 'settled': 0}
        self.assertEqual(self.data(), empty)
        for text in ('{x', '[]', '{"version":2,"records":{}}', '{"version":1,"records":[]}'):
            pr_verification_path(self.db).write_text(text)
            self.assertEqual(self.data(), empty)

    def test_bundle_by_change_merges_envs_and_orders_prs(self):
        self.record(12, env='stg', state='done', change='ISSUE-9', summary='stg ok', run_url='https://ex.com/1', items=[{'label': 'a', 'result': 'ok'}])
        self.record(3, env='prod', state='pending', change='ISSUE-9', summary='prod 待ち', items=[{'label': 'b', 'result': 'todo'}])
        self.record(5, env='prod', state='done', change='ISSUE-9', summary='別 PR')
        (entry,) = self.data()['entries']
        self.assertEqual((entry['key'], entry['state'], [p['number'] for p in entry['prs']]), ('change:ISSUE-9', 'pending', [3, 5, 12]))
        self.assertEqual((entry['stg']['state'], entry['stg']['prs'], entry['stg']['run_urls']), ('done', [url(12)], ['https://ex.com/1']))
        self.assertEqual((entry['prod']['state'], entry['prod']['prs'], entry['prod']['summary']), ('pending', [url(3), url(5)], 'prod 待ち / 別 PR'))
        self.assertEqual(entry['prod']['items'], [{'label': 'b', 'result': 'todo'}])
        self.assertEqual(set(entry), {'key', 'change', 'prs', 'stg', 'prod', 'state', 'updated_at', 'merged_at'})

    def test_state_strength_and_unrecorded(self):
        self.record(1, env='stg', state='none', reason='r', change='C')
        self.record(2, env='stg', state='done', change='C')
        self.record(3, env='stg', state='failed', change='C')
        (entry,) = self.data()['entries']
        self.assertEqual((entry['stg']['state'], entry['prod']['state'], entry['state']), ('failed', 'unrecorded', 'failed'))
        self.assertEqual(entry['stg']['reason'], 'r')
        self.record(4, env='prod', state='none', reason='r')
        self.assertEqual([e['state'] for e in self.data()['entries'] if e['key'] == 'nekottyo/cue#4'], ['settled'])

    def test_retention_and_order(self):
        self.record(1, state='done', merged_at='2026-12-01T00:00:00Z', now=NOW)
        self.record(2, state='done', merged_at='2026-12-05T00:00:00Z', now=NOW)
        self.record(3, state='pending', merged_at='2026-11-01T00:00:00Z', now=NOW - 30 * DAY)
        self.record(4, state='failed', merged_at='2026-10-01T00:00:00Z', now=NOW - 30 * DAY)
        self.record(5, state='pending', merged_at='2026-11-20T00:00:00Z', now=NOW - 30 * DAY)
        self.record(6, state='done', now=NOW - 7 * DAY - 1)
        self.record(7, state='done', now=NOW - 7 * DAY)
        data = self.data()
        keys = [e['key'].split('#')[1] for e in data['entries']]
        # failed, pending (merged_at 降順), settled (merged_at 降順)。6 は 7 日を超えて落ち、7 は境界ちょうどで残る
        self.assertEqual(keys[:3], ['4', '5', '3'])
        self.assertEqual(sorted(keys[3:]), ['1', '2', '7'])
        self.assertEqual((data['pending'], data['settled']), (3, 3))

    def test_broken_records_are_dropped(self):
        good = self.record(1)
        path = pr_verification_path(self.db)
        saved = json.loads(path.read_text())
        saved['records'].update({'a': 1, 'b': {**good, 'number': '2'}, 'c': {**good, 'merged_at': 'x'}, 'd': {**good, 'title': None},
                                 'e': {**good, 'number': 9, 'stg': {'state': 'bogus'}, 'prod': {'state': 'pending', 'summary': 1}}})
        path.write_text(json.dumps(saved))
        data = self.data()
        self.assertEqual({e['key'] for e in data['entries']}, {'nekottyo/cue#1', 'e'})
        self.assertEqual([e for e in data['entries'] if e['key'] == 'e'][0]['stg']['state'], 'unrecorded')

    def test_pr_status_data_returns_verification_without_snapshot(self):
        self.record(1, state='failed')
        data = pr_status_data(self.db, [], now=NOW)
        self.assertFalse(data['available'])
        self.assertEqual((data['verification']['pending'], data['verification']['entries'][0]['state']), (1, 'failed'))


class SurfaceTest(Base):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.db, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=5)
        try:
            raw = json.dumps(body).encode() if body is not None else None
            connection.request(method, path, body=raw, headers={'Content-Type': 'application/json', **(headers or {})} if raw else {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_post_saves_and_get_shows_it(self):
        status, record = self.request('POST', '/api/pr-verification', payload(1, state='pending', summary='残り'))
        self.assertEqual((status, record['prod']['state']), (200, 'pending'))
        status, data = self.request('GET', '/api/pr-status')
        self.assertEqual((status, data['available'], data['verification']['pending']), (200, False, 1))

    def test_post_rejects_bad_input_with_400(self):
        for body in (payload(state='bogus'), payload(run_url='http://x'), {**payload(), 'title': None}, {'url': 'x'}, [], {**payload(), 'extra': 1}):
            with self.subTest(body=body):
                self.assertEqual(self.request('POST', '/api/pr-verification', body)[0], 400)
        self.assertEqual(self.request('POST', '/api/pr-verification', payload(), {'Origin': 'http://evil.example'})[0], 403)
        self.assertFalse(pr_verification_path(self.db).exists())


class CliTest(Base):
    def cli(self, *arguments):
        return subprocess.run([sys.executable, '-B', str(ROOT / 'app.py'), '--db', str(self.db), 'pr-verify', *arguments], capture_output=True, text=True, timeout=15, env=isolated_env(self.dir))

    def test_record_then_list(self):
        done = self.cli('record', '--url', url(1), '--title', 'T', '--change', 'ISSUE-1', '--env', 'stg', '--state', 'pending',
                        '--summary', '残り', '--item', 'smoke test=todo', '--item', 'a=b=ok')
        self.assertEqual(done.returncode, 0, done.stderr)
        record = json.loads(done.stdout)
        self.assertEqual(record['stg']['items'], [{'label': 'smoke test', 'result': 'todo'}, {'label': 'a=b', 'result': 'ok'}])
        listing = json.loads(self.cli('list', '--json').stdout)
        self.assertEqual((listing['pending'], listing['entries'][0]['key']), (1, 'change:ISSUE-1'))
        text = self.cli('list').stdout
        self.assertIn('merge 後の確認: 要対応 1 件 (失敗 0 / 残作業 1) / 確認済 0 件', text)
        self.assertIn('残作業 ISSUE-1  (PR: #1)', text)
        self.assertIn('stg: 残作業 残り (#1)', text)
        self.assertIn('prod: 記録なし', text)

    def test_stg_and_prod_show_their_own_pr_numbers(self):
        for number, env_name in ((10, 'stg'), (11, 'prod')):
            self.cli('record', '--url', url(number), '--title', 'T', '--change', 'C', '--env', env_name, '--state', 'pending' if number == 11 else 'done', '--summary', 's')
        text = self.cli('list').stdout
        self.assertIn('stg: 済 s (#10)  | prod: 残作業 s (#11)', text)

    def test_pr_status_appends_section_only_with_records(self):
        def status():
            return subprocess.run([sys.executable, '-B', str(ROOT / 'app.py'), '--db', str(self.db), 'pr-status'], capture_output=True, text=True, timeout=15, env=isolated_env(self.dir)).stdout
        self.assertNotIn('merge 後の確認', status())
        self.cli('record', '--url', url(1), '--title', 'T', '--env', 'prod', '--state', 'failed', '--summary', 'x')
        out = status()
        self.assertIn('merge 後の確認: 要対応 1 件 (失敗 1 / 残作業 0)', out)
        self.assertIn('prod: 失敗 x (#1)', out)

    def test_invalid_input_exits_2_with_reason(self):
        for arguments in (('--env', 'dev', '--state', 'done'), ('--env', 'stg', '--state', 'none'), ('--env', 'stg', '--state', 'done', '--item', 'x')):
            with self.subTest(arguments=arguments):
                result = self.cli('record', '--url', url(1), '--title', 'T', *arguments)
                self.assertEqual(result.returncode, 2)
                self.assertIn('error', json.loads(result.stderr))
        self.assertFalse(pr_verification_path(self.db).exists())

    def test_list_does_not_create_file_and_main_is_importable(self):
        self.assertEqual(main(['--db', str(self.db), 'pr-verify', 'list', '--json']), 0)
        self.assertFalse(pr_verification_path(self.db).exists())


if __name__ == '__main__':
    unittest.main()
