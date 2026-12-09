import http.client
from contextlib import closing
import json
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import Store, main, make_server, pr_status_data, pr_verification_data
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
        return Store(self.db).record_pr_verification(payload(*args, **fields), now=now)

    def raw(self, key='nekottyo/cue#1'):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute('SELECT * FROM pr_verifications WHERE pr_key=?', (key,)).fetchone()
            return dict(row) if row else None

    def sql(self, statement, *params):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(statement, params)

    def data(self, now=NOW):
        return pr_verification_data(self.db, now=now)


class RecordTest(Base):
    def test_write_stores_row_and_returns_record(self):
        record = self.record(1, env='stg', state='pending', summary='prod 待ち', items=[{'label': 'smoke', 'result': 'todo'}], change='ISSUE-1')
        row = self.raw()
        self.assertEqual((row['repo'], row['number'], row['change'], row['prod'], json.loads(row['stg']), row['updated_at']),
                         ('nekottyo/cue', 1, 'ISSUE-1', None, record['stg'], '2027-01-15T08:00:00Z'))
        self.assertEqual((record['stg']['state'], record['prod'], record['change'], record['merged_at']), ('pending', None, 'ISSUE-1', '2027-01-15T08:00:00Z'))
        self.assertEqual(sorted(record), ['change', 'merged_at', 'number', 'prod', 'repo', 'stg', 'title', 'updated_at', 'url'])

    def test_key_is_lowercased_and_other_env_is_kept_and_env_replaced_whole(self):
        self.record(1, env='stg', state='done', summary='ok', run_url='https://example.com/run/1')
        Store(self.db).record_pr_verification({**payload(1, env='prod', state='pending'), 'url': url(1).replace('nekottyo', 'Nekottyo')}, now=NOW + 5)
        with closing(sqlite3.connect(self.db)) as connection, connection:
            self.assertEqual(connection.execute('SELECT pr_key FROM pr_verifications').fetchall(), [('nekottyo/cue#1',)])
        row = self.raw()
        self.assertEqual((json.loads(row['stg'])['state'], json.loads(row['prod'])['state']), ('done', 'pending'))
        again = self.record(1, env='stg', state='failed', now=NOW + 9)
        self.assertEqual((again['stg']['summary'], again['stg']['run_url'], again['prod']['state']), ('', None, 'pending'))

    def test_meta_only_change_replaces_row_and_advances_updated_at(self):
        # 保存済みと違うのは各段の 1 項目だけ (payload() の既定 title に引きずられない)
        base = payload(1, title='T', change='C', merged_at='2026-01-01T00:00:00Z')
        steps = (('title', 'new title'), ('change', 'D'), ('merged_at', '2026-02-02T00:00:00Z'), ('url', url(1, 'Nekottyo/Cue')))
        for step, (field, value) in enumerate(steps, 1):
            with self.subTest(field=field):
                self.sql('DELETE FROM pr_verifications')
                first = Store(self.db).record_pr_verification(base, now=NOW)
                again = Store(self.db).record_pr_verification({**base, field: value}, now=NOW + 10 * step)
                self.assertEqual(again[field], value)
                self.assertGreater(again['updated_at'], first['updated_at'])

    def test_fully_identical_record_leaves_row_unchanged(self):
        self.record(1, change='C', merged_at='2026-01-01T00:00:00Z')
        before = self.raw()
        self.record(1, change='C', merged_at='2026-01-01T00:00:00Z', now=NOW + 99)
        self.assertEqual(self.raw(), before)

    def test_idempotent_keeps_updated_at_when_unchanged(self):
        first = self.record(1, state='done', summary='x')
        before = self.raw()
        self.assertEqual(self.record(1, state='done', summary='x', now=NOW + 100), first)
        self.assertEqual(self.raw(), before)
        changed = self.record(1, state='done', summary='y', now=NOW + 100)
        self.assertEqual((changed['updated_at'] > first['updated_at'], changed['merged_at']), (True, first['merged_at']))

    def test_title_required_only_for_new_record_and_merged_at_given(self):
        with self.assertRaises(ValueError):
            Store(self.db).record_pr_verification({'url': url(1), 'env': 'prod', 'state': 'done'}, now=NOW)
        self.record(1, merged_at='2026-12-01T00:00:00+09:00')
        kept = Store(self.db).record_pr_verification({'url': url(1), 'env': 'stg', 'state': 'done'}, now=NOW)
        self.assertEqual((kept['title'], kept['merged_at']), ('PR 1', '2026-11-30T15:00:00Z'))
        # title は有無で判定する。空白だけ・空文字は更新でも拒否し、保存済みの値を残す
        for title in ('', '   '):
            with self.subTest(title=title), self.assertRaises(ValueError):
                Store(self.db).record_pr_verification({'url': url(1), 'env': 'stg', 'state': 'done', 'title': title}, now=NOW)
        self.assertEqual(self.raw()['title'], 'PR 1')

    def test_validation_errors(self):
        bad = [
            {'url': 'https://github.com/a/b/pull/1/files'}, {'url': 'http://github.com/a/b/pull/1'}, {'env': 'dev'}, {'state': 'ok'},
            {'run_url': 'http://example.com'}, {'run_url': 'https://a b'}, {'run_url': 3}, {'run_url': 'https://user:pw@example.com/x'},
            {'run_url': 'https:///x'}, {'run_url': 'https://example.com\\x'}, {'run_url': 'https://example.com:99999/x'}, {'title': ' '}, {'summary': 3}, {'title': 3},
            {'items': 'x'}, {'items': [{'label': 'a', 'result': 'maybe'}]}, {'items': [{'label': 'a'}]},
            {'items': [{'label': 'a', 'result': 'ok'}] * 21}, {'items': [{'label': ' ', 'result': 'ok'}]},
            {'state': 'none'}, {'state': 'none', 'reason': '  '}, {'merged_at': 'yesterday'}, {'merged_at': 3}, {'extra': 1}, {'change': 3},
        ]
        for fields in bad:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                Store(self.db).record_pr_verification({**payload(), **fields}, now=NOW)
        with self.assertRaises(ValueError):
            Store(self.db).record_pr_verification([], now=NOW)
        self.assertIsNone(self.raw())

    def test_none_needs_reason_and_text_is_cleaned_and_cut(self):
        record = self.record(1, state='none', reason='path filter 外で deploy run なし')
        self.assertEqual(record['prod']['state'], 'none')
        record = self.record(2, title='t' * 300, summary='a\x00b‮' + 's' * 500, reason='r' * 500, change='c' * 300,
                             items=[{'label': 'l' * 300, 'result': 'ok'}])
        self.assertEqual((len(record['title']), len(record['change']), len(record['prod']['reason']), len(record['prod']['items'][0]['label'])), (200, 200, 400, 200))
        self.assertEqual(record['prod']['summary'][:5], 'a b s')
        self.assertEqual(len(record['prod']['summary']), 400)

    def test_concurrent_connections_keep_both_envs(self):
        barrier = threading.Barrier(2)
        errors = []

        def write(env_name):
            try:
                barrier.wait()
                Store(self.db).record_pr_verification(payload(1, env=env_name, state='pending'), now=NOW)
            except BaseException as error:
                errors.append(error)
        threads = [threading.Thread(target=write, args=(name,)) for name in ('stg', 'prod')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        row = self.raw()
        self.assertEqual((json.loads(row['stg'])['state'], json.loads(row['prod'])['state']), ('pending', 'pending'))

    def test_old_db_without_table_reads_empty_and_store_adds_table(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute('DROP TABLE pr_verifications')
        self.assertEqual(self.data(), {'entries': [], 'pending': 0, 'settled': 0})
        self.assertEqual(Store(self.db, readonly=True).pr_verification_rows(), [])
        self.assertEqual(pr_verification_data(self.dir / 'none.db', now=NOW)['entries'], [])
        Store(self.db)
        self.assertEqual(self.record(1)['prod']['state'], 'done')


class DeriveTest(Base):
    def test_no_records_is_empty(self):
        self.assertEqual(self.data(), {'entries': [], 'pending': 0, 'settled': 0})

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

    def test_broken_rows_are_dropped_and_broken_envs_become_pending_keeping_siblings(self):
        self.record(1, env='stg', state='done')
        self.record(1, env='prod', state='pending')
        self.record(2)
        self.sql("UPDATE pr_verifications SET stg='{broken' WHERE pr_key='nekottyo/cue#1'")
        self.sql("UPDATE pr_verifications SET merged_at='x' WHERE pr_key='nekottyo/cue#2'")
        self.record(3)
        self.sql("UPDATE pr_verifications SET prod='{\"state\":\"pending\",\"summary\":1}' WHERE pr_key='nekottyo/cue#3'")
        data = self.data()
        self.assertEqual({e['key'] for e in data['entries']}, {'nekottyo/cue#1', 'nekottyo/cue#3'})
        by_key = {e['key']: e for e in data['entries']}
        # 壊れた env は捨てず、読めない旨の pending (要対応) にする。兄弟 env は残る
        self.assertEqual((by_key['nekottyo/cue#1']['stg']['state'], by_key['nekottyo/cue#1']['prod']['state']), ('pending', 'pending'))
        self.assertIn('記録を読めません', by_key['nekottyo/cue#1']['stg']['summary'])
        self.assertEqual(by_key['nekottyo/cue#3']['prod']['state'], 'pending')
        self.assertEqual(data['pending'], 2)

    def test_broken_env_is_not_dropped_after_retention(self):
        self.record(1, env='stg', state='done')
        self.sql("UPDATE pr_verifications SET stg='{broken' WHERE pr_key='nekottyo/cue#1'")
        (entry,) = self.data(now=NOW + 30 * DAY)['entries']
        self.assertEqual(entry['state'], 'pending')

    def test_unreadable_db_file_gives_empty_pr_status(self):
        self.db.write_bytes(b'\xff\xfe not sqlite ' * 100)
        self.assertEqual(self.data(), {'entries': [], 'pending': 0, 'settled': 0})
        self.assertEqual(pr_status_data(self.db, [], now=NOW)['verification']['entries'], [])

    def test_get_pr_status_is_200_when_verification_rows_cannot_be_read(self):
        # 壊れた DB ではサーバ自体が立たないので、読み取りの失敗だけを差し込む
        server = make_server(self.db, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        with mock.patch.object(Store, 'pr_verification_rows', side_effect=sqlite3.DatabaseError('file is not a database')):
            connection.request('GET', '/api/pr-status')
            response = connection.getresponse()
            body = json.loads(response.read())
        self.assertEqual((response.status, body['verification']['entries']), (200, []))

    def test_summary_and_reason_both_shown_and_worst_run_first(self):
        self.record(1, env='stg', state='done', change='C', run_url='https://ex.com/ok')
        self.record(2, env='stg', state='failed', change='C', summary='落ちた', reason='再実行待ち', run_url='https://ex.com/ng')
        (entry,) = self.data()['entries']
        self.assertEqual((entry['stg']['summary'], entry['stg']['reason'], entry['stg']['run_urls']), ('落ちた', '再実行待ち', ['https://ex.com/ng', 'https://ex.com/ok']))

    def test_verification_can_be_skipped(self):
        self.record(1)
        self.assertNotIn('verification', pr_status_data(self.db, [], now=NOW, verification=False))

    def test_pr_status_data_returns_verification_without_snapshot(self):
        self.record(1, state='failed')
        data = pr_status_data(self.db, [], now=NOW)
        self.assertFalse(data['available'])
        self.assertEqual((data['verification']['pending'], data['verification']['entries'][0]['state']), (1, 'failed'))


class UnreadableRowTest(Base):
    def broken_merged_at(self):
        self.record(1, env='stg', state='done', merged_at='2026-01-01T00:00:00Z')
        self.sql("UPDATE pr_verifications SET merged_at='x' WHERE pr_key='nekottyo/cue#1'")

    def test_record_replaces_unreadable_merged_at_and_returns_record(self):
        self.broken_merged_at()
        record = self.record(1, env='prod', state='pending')
        self.assertIsNotNone(record)
        self.assertEqual((record['merged_at'], record['stg']['state'], record['prod']['state']), ('2027-01-15T08:00:00Z', 'done', 'pending'))
        self.broken_merged_at()
        self.assertEqual(self.record(1, env='prod', state='pending', merged_at='2026-02-03T00:00:00Z')['merged_at'], '2026-02-03T00:00:00Z')

    def test_unreadable_row_is_repaired_even_when_same_input(self):
        self.record(1, env='prod', state='pending')
        self.sql("UPDATE pr_verifications SET updated_at='x' WHERE pr_key='nekottyo/cue#1'")
        self.assertIsNotNone(self.record(1, env='prod', state='pending', now=NOW + 5))

    def test_post_and_cli_never_return_null_for_unreadable_row(self):
        self.broken_merged_at()
        server = make_server(self.db, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        connection.request('POST', '/api/pr-verification', json.dumps(payload(1, env='prod', state='pending')).encode(), {'Content-Type': 'application/json'})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIsInstance(json.loads(response.read()), dict)
        self.broken_merged_at()
        done = subprocess.run([sys.executable, '-B', str(ROOT / 'app.py'), '--db', str(self.db), 'pr-verify', 'record', '--url', url(1), '--env', 'prod', '--state', 'pending'],
                              capture_output=True, text=True, timeout=15, env=isolated_env(self.dir))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsInstance(json.loads(done.stdout), dict)

    def test_stored_env_without_run_url_or_with_broken_item_becomes_unreadable_pending(self):
        self.record(1, env='stg', state='done')
        self.record(1, env='prod', state='done')
        self.sql("UPDATE pr_verifications SET stg=? WHERE pr_key='nekottyo/cue#1'", json.dumps({'state': 'done', 'summary': '', 'reason': '', 'items': []}))
        self.sql("UPDATE pr_verifications SET prod=? WHERE pr_key='nekottyo/cue#1'",
                 json.dumps({'state': 'done', 'summary': '', 'reason': '', 'run_url': None, 'items': [{'label': 'a', 'result': 'ok'}, 5]}))
        (entry,) = self.data()['entries']
        for env in ('stg', 'prod'):
            self.assertEqual(entry[env]['state'], 'pending')
            self.assertIn('記録を読めません', entry[env]['summary'])
        # 書き込み側 (旧行の decode) も落ちず、書いた env だけ置き換わり、sibling の壊れた env は残る
        record = self.record(1, env='prod', state='done', now=NOW + 1)
        self.assertEqual((record['prod']['state'], record['prod']['summary']), ('done', ''))
        self.assertIn('記録を読めません', record['stg']['summary'])

    def test_existing_row_with_blank_title_or_wrong_column_types(self):
        self.record(1, env='stg', state='done')
        self.sql("UPDATE pr_verifications SET title='   ' WHERE pr_key='nekottyo/cue#1'")
        with self.assertRaises(ValueError):
            Store(self.db).record_pr_verification({k: v for k, v in payload(1, env='prod').items() if k != 'title'}, now=NOW)
        self.assertEqual(self.record(1, env='prod')['title'], 'PR 1')
        # 整数を入れても列の TEXT affinity で文字列になる。change は '5'、stg は JSON として object でないので読めない env
        self.sql("UPDATE pr_verifications SET change=5, stg=7 WHERE pr_key='nekottyo/cue#1'")
        self.assertEqual(self.raw()['change'], '5')
        (entry,) = self.data()['entries']
        self.assertEqual((entry['change'], entry['stg']['state']), ('5', 'pending'))
        self.assertIn('記録を読めません', entry['stg']['summary'])
        record = Store(self.db).record_pr_verification({k: v for k, v in payload(1, env='prod').items() if k != 'title'}, now=NOW)
        self.assertEqual((record['change'], record['title'], record['stg']['state']), ('5', 'PR 1', 'pending'))

    def test_surrogate_env_becomes_unreadable_pending_and_json_encodes(self):
        self.record(1, env='stg', state='done', summary='ok')
        self.record(1, env='prod', state='done', summary='ok')
        self.sql("UPDATE pr_verifications SET stg=? WHERE pr_key='nekottyo/cue#1'",
                 json.dumps({'state': 'done', 'summary': chr(0xd800), 'reason': '', 'run_url': None, 'items': []}))
        (entry,) = self.data()['entries']
        self.assertEqual((entry['stg']['state'], entry['prod']['state'], entry['prod']['summary']), ('pending', 'done', 'ok'))
        self.assertIn('記録を読めません', entry['stg']['summary'])
        json.dumps(self.data(), ensure_ascii=False).encode()
        # POST 経路: sibling (prod) を更新しても 200 で encode でき、stg は読めない pending のまま
        server = make_server(self.db, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        connection.request('POST', '/api/pr-verification', json.dumps(payload(1, env='prod', state='pending')).encode(), {'Content-Type': 'application/json'})
        response = connection.getresponse()
        body = json.loads(response.read())
        self.assertEqual((response.status, body['stg']['state'], body['prod']['state']), (200, 'pending', 'pending'))
        self.assertIn('記録を読めません', body['stg']['summary'])
        json.dumps(body, ensure_ascii=False).encode()

    def test_unreadable_old_title_and_change_are_not_carried_over(self):
        no_title = {k: v for k, v in payload(1, env='prod').items() if k != 'title'}
        for column, value in (('title', 'a' + chr(7)), ('title', 't' * 201), ('title', ' PR 1'), ('title', 'PR 1 '), ('change', 'a' + chr(7)), ('change', 'c' * 201)):
            with self.subTest(column=column, value=value[:6]):
                self.sql('DELETE FROM pr_verifications')
                self.record(1, env='stg', state='done', change='C')
                self.sql(f"UPDATE pr_verifications SET {column}=? WHERE pr_key='nekottyo/cue#1'", value)
                if column == 'title':
                    with self.assertRaises(ValueError):
                        Store(self.db).record_pr_verification(no_title, now=NOW)
                    self.assertEqual(Store(self.db).record_pr_verification(payload(1, env='prod'), now=NOW)['title'], 'PR 1')
                else:
                    self.assertEqual(Store(self.db).record_pr_verification(no_title, now=NOW)['change'], None)
                    self.assertEqual(self.raw()['change'], '')

    def test_dirty_row_strings_and_env_strings_are_unreadable(self):
        for column, value in (('change', 'a' + chr(7)), ('repo', 'nekottyo/cu' + chr(7)), ('url', url(1) + chr(7))):
            with self.subTest(column=column):
                self.sql('DELETE FROM pr_verifications')
                self.record(1, env='stg', state='done', change='C')
                self.sql(f"UPDATE pr_verifications SET {column}=? WHERE pr_key='nekottyo/cue#1'", value)
                self.assertEqual(self.data()['entries'], [])
        good = {'state': 'done', 'summary': '', 'reason': '', 'run_url': None, 'items': []}
        for name, env in (('reason', {**good, 'reason': 'a' + chr(7)}), ('label', {**good, 'items': [{'label': 'a' + chr(7), 'result': 'ok'}]}),
                          ('run_url', {**good, 'run_url': 'https://example.com/' + chr(7)})):
            with self.subTest(env=name):
                self.sql('DELETE FROM pr_verifications')
                self.record(1, env='prod', state='done')
                self.sql("UPDATE pr_verifications SET stg=? WHERE pr_key='nekottyo/cue#1'", json.dumps(env))
                (entry,) = self.data()['entries']
                self.assertEqual((entry['stg']['state'], entry['prod']['state']), ('pending', 'done'))
                self.assertIn('記録を読めません', entry['stg']['summary'])

    def test_row_with_control_char_string_column_is_dropped(self):
        self.record(1)
        self.record(2)
        self.sql("UPDATE pr_verifications SET title=? WHERE pr_key='nekottyo/cue#1'", 'a' + chr(7))
        data = self.data()
        self.assertEqual([e['key'] for e in data['entries']], ['nekottyo/cue#2'])
        json.dumps(data, ensure_ascii=False).encode()

    def test_leading_zero_pr_number_is_rejected(self):
        for number in ('0', '01', '007'):
            with self.subTest(number=number), self.assertRaises(ValueError):
                Store(self.db).record_pr_verification({**payload(), 'url': f'https://github.com/nekottyo/cue/pull/{number}'}, now=NOW)

    def test_merged_at_before_year_1000_round_trips(self):
        self.assertEqual(self.record(1, merged_at='0099-01-01T00:00:00Z')['merged_at'], '0099-01-01T00:00:00Z')

    def test_huge_pr_number_is_rejected(self):
        for number in ('9223372036854775808', '12345678901'):
            with self.subTest(number=number), self.assertRaises(ValueError):
                Store(self.db).record_pr_verification({**payload(), 'url': f'https://github.com/nekottyo/cue/pull/{number}'}, now=NOW)
        self.assertEqual(Store(self.db).record_pr_verification({**payload(), 'url': url(9999999999)}, now=NOW)['number'], 9999999999)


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

    def test_post_without_title_on_unreadable_old_title_is_400(self):
        self.record(1)
        self.sql("UPDATE pr_verifications SET title=? WHERE pr_key='nekottyo/cue#1'", 'a' + chr(7))
        no_title = {k: v for k, v in payload(1).items() if k != 'title'}
        self.assertEqual(self.request('POST', '/api/pr-verification', no_title)[0], 400)
        self.assertEqual(self.request('POST', '/api/pr-verification', payload(1))[0], 200)

    def test_post_rejects_bad_input_with_400(self):
        for body in (payload(state='bogus'), payload(run_url='http://x'), {**payload(), 'title': None}, {'url': 'x'}, [], {**payload(), 'extra': 1}):
            with self.subTest(body=body):
                self.assertEqual(self.request('POST', '/api/pr-verification', body)[0], 400)
        self.assertEqual(self.request('POST', '/api/pr-verification', {**payload(), 'url': url(9223372036854775808)})[0], 400)
        self.assertEqual(self.request('POST', '/api/pr-verification', payload(), {'Origin': 'http://evil.example'})[0], 403)
        self.assertIsNone(self.raw())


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
        self.assertIn('merge 後の確認: 要対応 1 件 (失敗 0 / 残作業 1) / 記録上は残作業なし 0 件', text)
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
        self.assertIsNone(self.raw())

    def test_huge_pr_number_exits_2(self):
        result = self.cli('record', '--url', url(9223372036854775808), '--title', 'T', '--env', 'stg', '--state', 'done')
        self.assertEqual(result.returncode, 2)
        self.assertIn('error', json.loads(result.stderr))

    def test_list_does_not_write_and_main_is_importable(self):
        self.assertEqual(main(['--db', str(self.db), 'pr-verify', 'list', '--json']), 0)
        self.assertIsNone(self.raw())

    def test_text_shows_summary_and_reason_and_all_run_urls(self):
        self.cli('record', '--url', url(1), '--title', 'T', '--env', 'stg', '--state', 'none', '--summary', 'S', '--reason', 'R', '--run-url', 'https://ex.com/1')
        self.cli('record', '--url', url(1), '--env', 'prod', '--state', 'done')
        text = self.cli('list').stdout
        self.assertIn('stg: 不要 S / R https://ex.com/1 (#1)', text)
        self.assertIn('記録上は残作業なし 1 件', text)


if __name__ == '__main__':
    unittest.main()
