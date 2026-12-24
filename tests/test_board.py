import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import AppError, CoreAdapterError, CoreAdapterTimeoutError, Store, check_event_keys, ensure_check_schema, make_server, task_path_id
from test_app import StoreTestCase, request_payload, seed_task


class BoardStoreTests(StoreTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'board.sqlite3'
        self.store = Store(self.db)

    def status(self, call, *args, **kwargs):
        with self.assertRaises(AppError) as caught:
            call(*args, **kwargs)
        return caught.exception.status

    def open_worker(self, run='run-1', pane='w1:p2', session='uuid-worker-1'):
        self.store.open_session({'run_id': run, 'role': 'worker', 'pane': pane, 'socket': '/tmp/herdr.sock',
                                 'cli': 'claude', 'native_session_id': session})

    def test_投稿は人待ちの_lane_から想定内を導き現在の担当を写す(self):
        seed_task(self.store, {'id': 't1', 'title': '判断の依頼', 'kind': 'research', 'lane': 'human_decision',
                               'run': 'run-1', 'pane': 'w1:p2'})
        self.open_worker()
        post = self.store.create_post('t1', {'body': '確認しました'})
        self.assertEqual(post['classification'], 'expected')
        self.assertEqual(post['state'], 'unreceived')
        self.assertEqual(post['target_run'], 'run-1')
        self.assertEqual(post['target_pane'], 'w1:p2')
        self.assertEqual(post['target_session'], 'uuid-worker-1')
        self.assertIsNone(post['received_at'])

    def test_投稿の宛先は担当_pane_の_worker_で後に開いた別_worker_ではない(self):
        # issue #54 の再現: 同じ run で担当外の worker が後に開いても、宛先は担当 pane の worker
        seed_task(self.store, {'id': 't1', 'title': '判断の依頼', 'kind': 'research', 'lane': 'human_decision',
                               'run': 'run-1', 'pane': 'w1:p2'})
        self.open_worker(pane='w1:p2', session='uuid-worker-1')
        self.open_worker(pane='w1:p3', session='uuid-worker-2')
        post = self.store.create_post('t1', {'body': '確認しました'})
        self.assertEqual(post['target_pane'], 'w1:p2')
        self.assertEqual(post['target_session'], 'uuid-worker-1')

    def test_投稿は担当_pane_が空なら同じ_run_に_worker_がいても宛先なし(self):
        seed_task(self.store, {'id': 't1', 'title': '実装の依頼', 'kind': 'research', 'lane': 'worker', 'run': 'run-1'})
        self.open_worker(pane='w1:p2', session='uuid-worker-1')
        post = self.store.create_post('t1', {'body': '進み具合を教えてください'})
        self.assertEqual(post['state'], 'unreceived')
        self.assertEqual(post['target_run'], '')
        self.assertEqual(post['target_pane'], '')
        self.assertEqual(post['target_session'], '')

    def test_投稿は担当_pane_に開いた_session_がなければ宛先なし(self):
        seed_task(self.store, {'id': 't1', 'title': '実装の依頼', 'kind': 'research', 'lane': 'worker',
                               'run': 'run-1', 'pane': 'w1:p9'})
        self.open_worker(pane='w1:p2', session='uuid-worker-1')
        post = self.store.create_post('t1', {'body': '連絡'})
        self.assertEqual(post['target_session'], '')
        # 担当 pane の session が閉じている場合も宛先なし
        seed_task(self.store, {'id': 't2', 'title': '別の依頼', 'kind': 'research', 'lane': 'worker',
                               'run': 'run-1', 'pane': 'w1:p2'})
        self.store.close_session(cli='claude', native_session_id='uuid-worker-1', reason='normal')
        post = self.store.create_post('t2', {'body': '連絡'})
        self.assertEqual(post['target_session'], '')

    def test_投稿は担当_pane_の_session_が一意でなければ宛先なし(self):
        seed_task(self.store, {'id': 't1', 'title': '実装の依頼', 'kind': 'research', 'lane': 'worker',
                               'run': 'run-1', 'pane': 'w1:p2'})
        self.open_worker(pane='w1:p2', session='uuid-worker-1')
        self.store.open_session({'run_id': 'run-1', 'role': 'cue_worker', 'pane': 'w1:p2', 'socket': '/tmp/other.sock',
                                 'cli': 'claude', 'native_session_id': 'uuid-cue-1'})
        post = self.store.create_post('t1', {'body': '連絡'})
        self.assertEqual(post['target_session'], '')

    def test_投稿は作業中の_lane_では想定外で担当不在なら宛先なしで残る(self):
        seed_task(self.store, {'id': 't1', 'title': '実装の依頼', 'kind': 'research', 'lane': 'worker', 'run': 'run-1'})
        post = self.store.create_post('t1', {'body': '進み具合を教えてください'})
        self.assertEqual(post['classification'], 'unexpected')
        self.assertEqual(post['target_run'], '')
        self.assertEqual(post['target_session'], '')
        # 担当が後から付いても、投稿は未受領のまま受領対象として残る
        self.open_worker()
        received = self.store.receive_post(post['id'], {'received_by': 'uuid-worker-1'})
        self.assertEqual(received['state'], 'received')

    def test_受領は一度だけで分類と宛先と投稿時刻を変えない(self):
        seed_task(self.store, {'id': 't1', 'title': '判断の依頼', 'kind': 'research', 'lane': 'human_action', 'run': 'run-1'})
        self.open_worker()
        post = self.store.create_post('t1', {'body': '操作しました'})
        received = self.store.receive_post(post['id'], {'received_by': 'uuid-worker-1'})
        self.assertEqual(received['state'], 'received')
        self.assertIsNotNone(received['received_at'])
        self.assertEqual(received['received_by'], 'uuid-worker-1')
        for key in ('classification', 'target_run', 'target_pane', 'target_session', 'created_at', 'body'):
            self.assertEqual(received[key], post[key])
        self.assertEqual(self.status(self.store.receive_post, post['id'], {}), 409)
        self.assertEqual(self.status(self.store.receive_post, 9999, {}), 404)

    def test_投稿の入力検査(self):
        seed_task(self.store, {'id': 't1', 'title': '依頼', 'kind': 'research'})
        self.assertEqual(self.status(self.store.create_post, 'missing', {'body': 'x'}), 404)
        self.assertEqual(self.status(self.store.create_post, 't1', {'body': ' '}), 400)
        self.assertEqual(self.status(self.store.create_post, 't1', {'body': 'x', 'classification': 'expected'}), 400)
        self.assertEqual(self.status(self.store.create_post, 't1', {}), 400)
        self.assertEqual(self.store.posts()['posts'], [])

    def test_thread_は_msg_のメタデータと投稿と判断要約を混ぜて返す(self):
        decision = self.store.add(request_payload(title='方針の判断'))
        seed_task(self.store, {'id': 't1', 'title': '判断の依頼', 'kind': 'decision', 'done_when': '判断の回答が記録される',
                               'decision_id': decision['id'], 'lane': 'human_decision', 'run': 'run-1', 'pane': 'w1:p2'})
        self.open_worker()
        self.store.import_message({'run_id': 'run-1', 'msg': '1-1730000000000000-report-w1:p1-ab12.msg',
                                   'state': 'held', 'wait': f"decision={decision['id']}", 'req': 't1'})
        self.store.create_post('t1', {'body': '回答をお願いします'})
        thread = self.store.thread('t1')
        self.assertEqual(thread['task']['decision'], {'title': '方針の判断', 'answered': False, 'withdrawn': False})
        self.assertEqual(len(thread['messages']), 1)
        # messages 表は本文を持たないので、thread でも本文は返らない
        self.assertNotIn('body', thread['messages'][0])
        self.assertEqual(thread['messages'][0]['state'], 'held')
        self.assertEqual(len(thread['sessions']), 1)
        self.assertEqual(thread['posts'][0]['body'], '回答をお願いします')
        self.assertEqual(self.status(self.store.thread, 'missing'), 404)

    def test_unread_は未受領の配送試行と未回答の判断待ちの件数(self):
        self.store.add(request_payload(title='未回答の判断'))
        answered = self.store.add(request_payload(title='回答済みの判断'))
        self.store.answer(answered['id'], {'choice': 'minimal', 'memo': ''})
        seed_task(self.store, {'id': 't1', 'title': '依頼', 'kind': 'research', 'lane': 'worker'})
        post = self.store.create_post('t1', {'body': '連絡'})
        self.assertEqual(self.store.unread(), {'posts': 1, 'decisions': 1})
        self.store.receive_post(post['id'], {})
        self.assertEqual(self.store.unread(), {'posts': 0, 'decisions': 1})

    def test_delete_task_は未受領_post_も削除し_unread_が_0_に戻る(self):
        # check_tasks 表が無い DB でも posts を削除して unread を 0 に戻す
        seed_task(self.store, {'id': 't1', 'title': '削除対象', 'kind': 'research', 'lane': 'worker'})
        seed_task(self.store, {'id': 't2', 'title': '残す対象', 'kind': 'research', 'lane': 'worker'})
        self.store.create_post('t1', {'body': '未受領の投稿'})
        self.assertEqual(self.store.unread(), {'posts': 1, 'decisions': 0})
        self.assertEqual(self.store.delete_task('t1'), {'deleted': 't1'})
        self.assertEqual(self.store.posts()['posts'], [])
        self.assertEqual(self.store.unread(), {'posts': 0, 'decisions': 0})
        self.assertEqual([task['id'] for task in self.store.tasks()], ['t2'])
        self.assertEqual(self.status(self.store.delete_task, 't1'), 404)

    def test_delete_task_は_posts_と_check_tasks_を同一トランザクションで削除する(self):
        ensure_check_schema(self.db)
        seed_task(self.store, {'id': 't1', 'title': '削除対象', 'kind': 'research', 'lane': 'todo'})
        seed_task(self.store, {'id': 't2', 'title': '残す対象', 'kind': 'research', 'lane': 'todo'})
        self.store.create_post('t1', {'body': '消える投稿'})
        self.store.create_post('t2', {'body': '残る投稿'})
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.executemany(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                "VALUES (?, 'c1', 'event', ?, 's1', 1, '2026-01-01T00:00:00Z')",
                [('t1', 'k1'), ('t2', 'k2')],
            )
        self.assertEqual(self.store.unread(), {'posts': 2, 'decisions': 0})
        self.assertEqual(self.store.delete_task('t1'), {'deleted': 't1'})
        self.assertEqual([p['task_id'] for p in self.store.posts()['posts']], ['t2'])
        self.assertEqual(self.store.unread(), {'posts': 1, 'decisions': 0})
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            check_task_ids = [row[0] for row in connection.execute('SELECT task_id FROM check_tasks ORDER BY task_id')]
        self.assertEqual(check_task_ids, ['t2'])

    def test_delete_task_後に_check_event_keys_から対象_dedup_key_が外れる(self):
        ensure_check_schema(self.db)
        seed_task(self.store, {'id': 't1', 'title': '削除対象', 'kind': 'research', 'lane': 'done'})
        seed_task(self.store, {'id': 't2', 'title': '残す対象', 'kind': 'research', 'lane': 'done'})
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.executemany(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                "VALUES (?, 'c1', 'event', ?, 's1', 0, '2026-01-01T00:00:00Z')",
                [('t1', 'k1'), ('t2', 'k2')],
            )
        self.assertEqual(check_event_keys(self.db, 'c1', ['k1', 'k2']), ['k1', 'k2'])
        self.assertEqual(self.store.delete_task('t1'), {'deleted': 't1'})
        self.assertEqual(check_event_keys(self.db, 'c1', ['k1', 'k2']), ['k2'])

    def test_delete_task_の_check_tasks_削除失敗時は_tasks_と_posts_の削除もロールバックされる(self):
        ensure_check_schema(self.db)
        seed_task(self.store, {'id': 't1', 'title': '削除失敗テスト', 'kind': 'research', 'lane': 'todo'})
        post = self.store.create_post('t1', {'body': 'ロールバックで残る投稿'})
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                "VALUES ('t1', 'c1', 'event', 'k1', 's1', 1, '2026-01-01T00:00:00Z')"
            )
            connection.execute(
                "CREATE TRIGGER block_check_task_delete BEFORE DELETE ON check_tasks "
                "BEGIN SELECT RAISE(ABORT, 'simulated delete failure'); END;"
            )
        with self.assertRaises(sqlite3.Error):
            self.store.delete_task('t1')
        self.assertEqual([task['id'] for task in self.store.tasks()], ['t1'])
        self.assertEqual([item['id'] for item in self.store.posts()['posts']], [post['id']])
        self.assertEqual(self.store.unread(), {'posts': 1, 'decisions': 0})
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute('SELECT task_id FROM check_tasks').fetchall(),
                [('t1',)],
            )

    def test_receive_post_は_task_id_照合で不一致を_409_にし一致や省略時は受領できる(self):
        seed_task(self.store, {'id': 't1', 'title': '一つ目', 'kind': 'research', 'lane': 'worker'})
        seed_task(self.store, {'id': 't2', 'title': '二つ目', 'kind': 'research', 'lane': 'worker'})
        p1 = self.store.create_post('t1', {'body': '投稿1'})
        p2 = self.store.create_post('t2', {'body': '投稿2'})

        self.assertEqual(self.status(self.store.receive_post, p1['id'], {'task_id': 't2', 'received_by': 'w1'}), 409)
        stored_p1 = self.store.thread('t1')['posts'][0]
        self.assertEqual(stored_p1['state'], 'unreceived')
        self.assertEqual(stored_p1['received_by'], '')
        self.assertIsNone(stored_p1['received_at'])

        for bad_task_id in ('', '   ', None, 123):
            with self.subTest(bad_task_id=bad_task_id):
                self.assertEqual(self.status(self.store.receive_post, p1['id'], {'task_id': bad_task_id}), 400)

        received = self.store.receive_post(p1['id'], {'task_id': 't1', 'received_by': 'w1'})
        self.assertEqual((received['state'], received['received_by']), ('received', 'w1'))
        self.assertIsNotNone(received['received_at'])

        compat = self.store.receive_post(p2['id'], {})
        self.assertEqual(compat['state'], 'received')

    def test_receive_post_は_delete_task_後の_id_再利用による_stale_ack_を_409_で拒否する(self):
        seed_task(self.store, {'id': 't-old', 'title': '旧タスク', 'kind': 'research', 'lane': 'worker'})
        old_post = self.store.create_post('t-old', {'body': '旧タスクの未受領投稿'})
        self.assertEqual(self.store.delete_task('t-old'), {'deleted': 't-old'})

        seed_task(self.store, {'id': 't-new', 'title': '新タスク', 'kind': 'research', 'lane': 'worker'})
        new_post = self.store.create_post('t-new', {'body': '新タスクの投稿'})
        # AUTOINCREMENT なしの INTEGER PRIMARY KEY により、削除された最大 id が再利用される前提を明示確認する
        self.assertEqual(new_post['id'], old_post['id'])

        self.assertEqual(
            self.status(self.store.receive_post, old_post['id'], {'task_id': 't-old', 'received_by': 'stale-worker'}),
            409,
        )
        posts_now = self.store.posts()['posts']
        self.assertEqual(len(posts_now), 1)
        self.assertEqual((posts_now[0]['id'], posts_now[0]['task_id'], posts_now[0]['state']),
                         (new_post['id'], 't-new', 'unreceived'))
        self.assertEqual(posts_now[0]['received_by'], '')
        self.assertIsNone(posts_now[0]['received_at'])
        self.assertEqual(self.store.unread(), {'posts': 1, 'decisions': 0})

        accepted = self.store.receive_post(new_post['id'], {'task_id': 't-new', 'received_by': 'new-worker'})
        self.assertEqual((accepted['state'], accepted['received_by']), ('received', 'new-worker'))
        self.assertEqual(self.store.unread(), {'posts': 0, 'decisions': 0})

    def test_posts_表を足しても_user_version_は_2_のまま(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertIsNotNone(connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='posts'").fetchone())


class BoardHTTPTests(StoreTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'board-http.sqlite3'
        self.server = None
        self.start()
        self.addCleanup(self.stop)

    def start(self, demo=False):
        self.server = make_server(self.db, port=0, demo=demo)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=3)
            self.server = None

    def request(self, method, path, payload=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            body = json.dumps(payload).encode() if payload is not None else None
            headers = {'Content-Type': 'application/json'} if body is not None else {}
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            content = response.read()
            data = json.loads(content) if 'application/json' in response.getheader('Content-Type', '') else content
            return response.status, data
        finally:
            connection.close()

    def test_http_checks_は登録済み_check_の設定と直近の実行を返す(self):
        Store(self.db)
        ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.executemany(
                '''INSERT INTO checks(
                       name, interval, command, timeout, skill, env, fault_threshold, enabled,
                       toml_order, last_started, last_actual_started_at, last_outcome, fault_count,
                       prev_command, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                [
                    ('alpha', 300.0, 'scripts/alpha.sh --flag', 30.0, 'alpha-skill', '{"A":"1"}',
                     5, 1, 0, '2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z', 'ok_silent', 0, '',
                     '2026-11-30T00:00:00Z'),
                    ('beta', 60.0, 'scripts/beta.sh', 10.0, 'beta-skill', '{}',
                     3, 0, 1, None, None, None, 0, '', '2026-11-30T00:00:00Z'),
                ],
            )
            connection.executemany(
                '''INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome)
                   VALUES(?,?,?,?,?,?)''',
                [
                    # checks.last_outcome より新しい check_runs の行を直近として返す
                    (1, 'alpha', '2026-11-30T00:05:00Z', '2026-11-30T00:05:01Z', 0, 'ok_silent'),
                    (2, 'alpha', '2026-11-30T00:10:00Z', '2026-11-30T00:10:02Z', 1, 'failed_exit'),
                ],
            )

        status, data = self.request('GET', '/api/checks')
        self.assertEqual(status, 200)
        # 有効な check が先。同じ有効状態では toml_order 順
        self.assertEqual([item['name'] for item in data['checks']], ['alpha', 'beta'])
        alpha, beta = data['checks']
        self.assertEqual(
            {key: alpha[key] for key in
             ('name', 'enabled', 'interval', 'command', 'skill', 'timeout', 'fault_threshold')},
            {'name': 'alpha', 'enabled': True, 'interval': 300.0, 'command': 'scripts/alpha.sh --flag',
             'skill': 'alpha-skill', 'timeout': 30.0, 'fault_threshold': 5},
        )
        self.assertEqual(set(alpha), {
            'name', 'enabled', 'interval', 'command', 'skill', 'timeout', 'fault_threshold', 'last_run',
        })
        self.assertNotIn('env', alpha)
        self.assertEqual(alpha['last_run'], {
            'started_at': '2026-11-30T00:10:00Z',
            'finished_at': '2026-11-30T00:10:02Z',
            'exit_code': 1,
            'outcome': 'failed_exit',
        })
        self.assertFalse(beta['enabled'])
        self.assertIsNone(beta['last_run'])

    def test_http_checks_は_env_などの内部_mirror_を返さない(self):
        Store(self.db)
        ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(
                '''INSERT INTO checks(
                       name, interval, command, timeout, skill, env, fault_threshold, enabled,
                       toml_order, last_started, last_actual_started_at, last_outcome, fault_count,
                       prev_command, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                ('with-secret', 60.0, 'scripts/secret.sh', 10.0, 'secret-skill',
                 '{"API_TOKEN":"s3cr3t-token","PLAIN":"value"}', 3, 1, 0,
                 None, None, None, 0, '', '2026-11-30T00:00:00Z'),
            )

        status, data = self.request('GET', '/api/checks')
        self.assertEqual(status, 200)
        item = data['checks'][0]
        self.assertEqual(set(item), {
            'name', 'enabled', 'interval', 'command', 'skill', 'timeout', 'fault_threshold', 'last_run',
        })
        self.assertNotIn('env', item)
        self.assertNotIn('s3cr3t-token', json.dumps(data))
        self.assertEqual(item['name'], 'with-secret')
        self.assertIsNone(item['last_run'])

    def test_http_checks_は_check_が_1_件も無い_db_で空を返す(self):
        status, data = self.request('GET', '/api/checks')
        self.assertEqual(status, 200)
        self.assertEqual(data, {'checks': []})

    def test_http_checks_は_core_adapter_error_をサニタイズ済み_json_500_で返す(self):
        import cue_web

        expected_body = {'error': '保存または読み込みに失敗しました。もう一度お試しください'}
        for exc_cls, secret in (
            (CoreAdapterError, 'secret-adapter-stderr-detail'),
            (CoreAdapterTimeoutError, 'secret-adapter-timeout-detail'),
        ):
            with self.subTest(exc=exc_cls.__name__):
                def failing_check_list_data(_db_path, _exc_cls=exc_cls, _secret=secret):
                    raise _exc_cls(_secret)

                err_buf = io.StringIO()
                srv = cue_web.make_server(self.db, port=0, check_list_data=failing_check_list_data)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    with contextlib.redirect_stderr(err_buf):
                        conn = http.client.HTTPConnection('127.0.0.1', srv.server_address[1], timeout=5)
                        try:
                            conn.request('GET', '/api/checks')
                            resp = conn.getresponse()
                            raw = resp.read()
                        finally:
                            conn.close()
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t.join(timeout=3)
                self.assertEqual(resp.status, 500)
                self.assertIn('application/json', resp.getheader('Content-Type', ''))
                self.assertEqual(json.loads(raw), expected_body)
                self.assertNotIn(secret, raw.decode('utf-8'))
                self.assertNotIn(secret, err_buf.getvalue())
                self.assertNotIn('Traceback', err_buf.getvalue())
                self.assertIn(f'Request failed: {exc_cls.__name__}', err_buf.getvalue())

        # 実経路 (app.check_list_data -> _invoke_core_adapter): アダプタ不在 / 不正応答でも JSON 500
        bad_adapter = Path(self.temp.name) / 'bad-adapter.py'
        bad_adapter.write_text('#!/usr/bin/env python3\nimport sys\nprint("not-json-secret")\n', encoding='utf-8')
        bad_adapter.chmod(0o755)
        missing_adapter = Path(self.temp.name) / 'missing-secret-adapter'
        for label, adapter_path, leak_token in (
            ('missing_adapter', missing_adapter, 'missing-secret-adapter'),
            ('invalid_json', bad_adapter, 'not-json-secret'),
        ):
            with self.subTest(case=label):
                err_buf = io.StringIO()
                with mock.patch.dict(os.environ, {'DECISION_INBOX_CORE_ADAPTER': str(adapter_path)}):
                    with contextlib.redirect_stderr(err_buf):
                        status, data = self.request('GET', '/api/checks')
                self.assertEqual(status, 500)
                self.assertEqual(data, expected_body)
                self.assertNotIn(leak_token, json.dumps(data))
                self.assertNotIn(leak_token, err_buf.getvalue())
                self.assertNotIn('Traceback', err_buf.getvalue())
                self.assertIn('Request failed: CoreAdapterError', err_buf.getvalue())

    def test_http_board_と_thread_と投稿と受領(self):
        store = Store(self.db)
        seed_task(store, {'id': 't1', 'title': '判断の依頼', 'kind': 'research', 'lane': 'human_decision',
                          'run': 'run-1', 'pane': 'w1:p2'})
        store.open_session({'run_id': 'run-1', 'role': 'worker', 'pane': 'w1:p2', 'socket': '/tmp/herdr.sock',
                            'cli': 'claude', 'native_session_id': 'uuid-worker-1'})
        status, board = self.request('GET', '/api/board')
        self.assertEqual(status, 200)
        self.assertEqual(len(board['sessions']), 1)
        self.assertEqual(board['unread'], {'posts': 0, 'decisions': 0})
        status, post = self.request('POST', '/api/tasks/t1/posts', {'body': '確認しました'})
        self.assertEqual(status, 201)
        self.assertEqual(post['classification'], 'expected')
        status, thread = self.request('GET', '/api/tasks/t1/thread')
        self.assertEqual(status, 200)
        self.assertEqual([item['body'] for item in thread['posts']], ['確認しました'])
        status, received = self.request('POST', f"/api/posts/{post['id']}/receive", {'received_by': 'uuid-worker-1'})
        self.assertEqual(status, 200)
        self.assertEqual(received['state'], 'received')
        self.assertEqual(self.request('POST', f"/api/posts/{post['id']}/receive", {})[0], 409)
        self.assertEqual(self.request('GET', '/api/tasks/missing/thread')[0], 404)
        self.assertEqual(self.request('POST', '/api/tasks/missing/posts', {'body': 'x'})[0], 404)

    def test_http_receive_post_は_task_id_不一致と_id_再利用_stale_ack_を_409_にする(self):
        store = Store(self.db)
        seed_task(store, {'id': 't-old', 'title': '旧タスク', 'kind': 'research', 'lane': 'worker'})
        status, old_post = self.request('POST', '/api/tasks/t-old/posts', {'body': '旧投稿'})
        self.assertEqual(status, 201)
        self.assertEqual(store.delete_task('t-old'), {'deleted': 't-old'})

        seed_task(store, {'id': 't-new', 'title': '新タスク', 'kind': 'research', 'lane': 'worker'})
        status, new_post = self.request('POST', '/api/tasks/t-new/posts', {'body': '新投稿'})
        self.assertEqual(status, 201)
        self.assertEqual(new_post['id'], old_post['id'])

        status, err = self.request('POST', f"/api/posts/{old_post['id']}/receive", {'task_id': 't-old', 'received_by': 'w-old'})
        self.assertEqual(status, 409)
        self.assertIn('task_id', err['error'])
        status, thread = self.request('GET', '/api/tasks/t-new/thread')
        self.assertEqual(status, 200)
        self.assertEqual(thread['posts'][0]['state'], 'unreceived')

        status, ok = self.request('POST', f"/api/posts/{new_post['id']}/receive", {'task_id': 't-new', 'received_by': 'w-new'})
        self.assertEqual(status, 200)
        self.assertEqual((ok['state'], ok['received_by']), ('received', 'w-new'))

    def test_長い不正な_task_path_でも短時間で終わる(self):
        # CodeQL py/polynomial-redos: 末尾の /thread が無いまま /api/tasks/a を繰り返す入力
        path = '/api/tasks/' + '/api/tasks/a' * 100000
        started = time.monotonic()
        self.assertIsNone(task_path_id(path, '/thread'))
        self.assertIsNone(task_path_id(path, '/posts'))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_task_id_にスラッシュを含む_thread_を読める(self):
        store = Store(self.db)
        seed_task(store, {'id': 'team/t1', 'title': '判断の依頼', 'kind': 'research', 'lane': 'human_decision'})
        status, thread = self.request('GET', '/api/tasks/team/t1/thread')
        self.assertEqual(status, 200)
        self.assertEqual(thread['task']['id'], 'team/t1')

    def test_http_demo_には_board_の材料が入る(self):
        self.stop()
        self.start(demo=True)
        status, board = self.request('GET', '/api/board')
        self.assertEqual(status, 200)
        self.assertTrue(board['demo'])
        self.assertEqual(len(board['runs']), 1)
        self.assertEqual(len(board['sessions']), 2)
        self.assertEqual(len(board['posts']), 2)
        self.assertEqual(board['unread']['posts'], 2)
        status, thread = self.request('GET', '/api/tasks/demo-decision/thread')
        self.assertEqual(status, 200)
        self.assertEqual(thread['posts'][0]['classification'], 'expected')
        self.assertEqual(len(thread['messages']), 1)


if __name__ == '__main__':
    unittest.main()
