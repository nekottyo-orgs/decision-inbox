import copy
from contextlib import closing
import http.client
import json
import os
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import UUID
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import AppError, Store, host_matches_allowed, make_server

ROOT = Path(__file__).resolve().parents[1]


def isolated_env(temp):
    # 端末に配線した pre-add と実 claims_dir を CLI のテストが踏まないようにする
    return {**os.environ, 'DECISION_INBOX_HOOKS_DIR': str(Path(temp) / 'hooks'), 'DECISION_INBOX_CLAIMS_DIR': str(Path(temp) / 'claims')}


def claim_across_commit_wait(test, db, operation, *, now=1000):
    with ThreadPoolExecutor(max_workers=1) as executor, patch('app.time.time', return_value=now) as clock:
        with closing(sqlite3.connect(db)) as reader, closing(sqlite3.connect(db, timeout=0)) as probe:
            reader.execute('BEGIN')
            reader.execute('SELECT COUNT(*) FROM decisions').fetchone()
            result = executor.submit(operation)
            deadline = time.monotonic() + 3
            # 新しい reader が待たされ始めたら、writer は commit のために排他ロックを要求済み。
            while True:
                try:
                    probe.execute('SELECT COUNT(*) FROM decisions').fetchone()
                except sqlite3.OperationalError as error:
                    if str(error) != 'database is locked':
                        raise
                    break
                if result.done() or time.monotonic() >= deadline:
                    test.fail('claim の commit が読取ロックを待つ状態にならなかった')
                time.sleep(0.005)
            clock.return_value = now + 1
        return result.result(timeout=5)


TASK_DEFAULTS = {'kind': 'research', 'done_when': 'result が書かれる'}


def seed_task(store, payload):
    """lane は reconcile_lane だけが書くので、lane 付きの task は登録のあとで写して作る"""
    payload = dict(payload)
    lane = payload.pop('lane', None)
    task = store.add_task({**TASK_DEFAULTS, **payload})
    return store.reconcile_lane(task['id'], lane) if lane else task


def request_payload(**changes):
    value = {
        'title': 'レビュー指摘への対応', 'source': 'テスト担当',
        'reason': '公開前に修正範囲の判断が必要', 'background': '明日公開予定',
        'priority': 'normal', 'urgency_reason': 'レビューが停止中',
        'options': [
            {'id': 'minimal', 'title': '小さく修正', 'benefits': '影響が小さい', 'concerns': '重複が残る'},
            {'id': 'refactor', 'title': '共通化する', 'benefits': '重複を減らせる', 'concerns': '公開が遅れる'},
        ],
        'recommended': 'minimal', 'recommendation': '影響を限定するため',
        'links': [{'url': 'https://github.com/example/repo/pull/1', 'label': '関連 PR', 'kind': 'pr'}],
    }
    value.update(changes)
    return value


def assert_db_invariants(db_path, *, ignore_orphan_check_tasks=False, ignore_non_doing_claims=False):
    """DB ファイルが Store の不変条件 (参照整合性・lane と claim の整合) を満たすことを検証する。"""
    if db_path is None:
        return
    path = Path(db_path)
    if not path.exists() or path.stat().st_size == 0:
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as connection:
        connection.row_factory = sqlite3.Row
        tables = {
            row['name']
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        has_tasks = 'tasks' in tables
        if has_tasks and not ignore_non_doing_claims:
            task_columns = {
                row['name'] for row in connection.execute('PRAGMA table_info(tasks)')
            }
            if {'claimed_by', 'claimed_at'} <= task_columns:
                bad_claims = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT id, lane, claimed_by, claimed_at FROM tasks "
                        "WHERE lane != 'doing' AND (claimed_by != '' OR claimed_at != '')"
                    )
                ]
                if bad_claims:
                    raise AssertionError(
                        f'lane != doing なのに claimed_by / claimed_at が残っています ({path}): {bad_claims}'
                    )
        if 'posts' in tables:
            if has_tasks:
                orphan_posts = [
                    dict(row)
                    for row in connection.execute(
                        'SELECT id, task_id FROM posts '
                        'WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.id = posts.task_id)'
                    )
                ]
            else:
                orphan_posts = [
                    dict(row) for row in connection.execute('SELECT id, task_id FROM posts')
                ]
            if orphan_posts:
                raise AssertionError(
                    f'posts.task_id が tasks.id に存在しません ({path}): {orphan_posts}'
                )
        if 'check_tasks' in tables and not ignore_orphan_check_tasks:
            check_task_columns = {
                row['name'] for row in connection.execute('PRAGMA table_info(check_tasks)')
            }
            if 'task_id' in check_task_columns:
                if has_tasks:
                    orphan_check_tasks = [
                        dict(row)
                        for row in connection.execute(
                            'SELECT * FROM check_tasks '
                            'WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE tasks.id = check_tasks.task_id)'
                        )
                    ]
                else:
                    orphan_check_tasks = [
                        dict(row)
                        for row in connection.execute('SELECT * FROM check_tasks')
                    ]
                if orphan_check_tasks:
                    raise AssertionError(
                        f'check_tasks.task_id が tasks.id に存在しません ({path}): {orphan_check_tasks}'
                    )


class StoreTestCase(unittest.TestCase):
    """Store / ファイル DB を使うテストの tearDown で DB 不変条件を自動検査する基底クラス。"""

    def _db_invariant_options(self):
        return {}

    def register_db(self, db_path):
        """tearDown の不変条件検査対象に追加の DB パスを登録する (setUp 未呼び出しの下位クラスでも動作)。"""
        if db_path is None:
            return None
        registered = getattr(self, '_registered_dbs', None)
        if registered is None:
            registered = []
            self._registered_dbs = registered
        path = Path(db_path)
        if path not in registered:
            registered.append(path)
        return db_path

    def tearDown(self):
        super().tearDown()
        options = self._db_invariant_options()
        candidates = []
        db_path = getattr(self, 'db', None)
        if db_path is None and hasattr(self, 'store'):
            db_path = getattr(self.store, 'path', None)
        if db_path is not None:
            candidates.append(Path(db_path))
        candidates.extend(getattr(self, '_registered_dbs', ()))
        seen = set()
        for candidate in candidates:
            try:
                key = candidate.resolve()
            except OSError:
                key = Path(os.path.abspath(candidate))
            if key in seen:
                continue
            seen.add(key)
            assert_db_invariants(candidate, **options)


class StoreTests(StoreTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'queue.sqlite3'
        self.store = Store(self.db)

    def assert_app_error(self, status, operation):
        with self.assertRaises(AppError) as caught:
            operation()
        self.assertEqual(caught.exception.status, status)

    def answered(self, **changes):
        item = self.store.add(request_payload(**changes))
        return self.store.answer(item['id'], {'choice': 'minimal', 'memo': '条件を保存'})

    def test_empty_database_and_persistence(self):
        self.assertEqual(self.store.list(), [])
        item = self.answered()
        reopened = Store(self.db).get(item['id'])
        self.assertEqual(reopened, item)
        self.assertEqual(reopened['answer']['status'], 'pending')
        self.assertEqual(reopened['links'], request_payload()['links'])
        self.assertEqual(reopened['background'], '明日公開予定')
        self.assertEqual(len(self.store.list()), 1)

    def test_duplicate_answer_keeps_original_and_one_queue_entry(self):
        item = self.answered()
        self.assert_app_error(409, lambda: self.store.answer(item['id'], {'choice': 'refactor', 'memo': '上書き禁止'}))
        self.assertEqual(self.store.get(item['id']), item)
        claim = self.store.claim('worker-a')
        self.assertEqual(claim['decision']['id'], item['id'])
        self.assertIsNone(self.store.claim('worker-b')['decision'])

    def test_fifo_uses_answer_order_instead_of_priority(self):
        first = self.answered(priority='later')
        second = self.answered(priority='urgent')
        self.assertEqual(self.store.claim('worker-a')['decision']['id'], first['id'])
        self.assertEqual(self.store.claim('worker-b')['decision']['id'], second['id'])

    def test_concurrent_claim_has_one_owner(self):
        item = self.answered()
        gate = threading.Barrier(2)

        def claim(worker):
            separate = Store(self.db)
            gate.wait()
            return separate.claim(worker)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(claim, ['worker-a', 'worker-b']))
        winners = [result for result in results if result['decision'] is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]['decision']['id'], item['id'])
        self.assertEqual(winners[0]['decision']['answer']['status'], 'processing')
        self.assertTrue(winners[0]['token'])
        self.assertIn(winners[0]['worker'], ['worker-a', 'worker-b'])
        self.assertTrue(winners[0]['expires_at'])

    def test_expired_claim_is_redelivered_and_old_tokens_are_rejected(self):
        item = self.answered()
        with patch('app.time.time', return_value=1000):
            first = self.store.claim('worker-a', 10)
        with patch('app.time.time', return_value=1009):
            self.assertIsNone(self.store.claim('worker-b')['decision'])
        with patch('app.time.time', return_value=1010):
            self.assert_app_error(409, lambda: self.store.complete(item['id'], first['token']))
            second = Store(self.db).claim('worker-b', 30)
            self.assertEqual(second['decision']['id'], item['id'])
            self.assertEqual(second['worker'], 'worker-b')
            self.assertNotEqual(second['token'], first['token'])
            self.assert_app_error(409, lambda: self.store.complete(item['id'], first['token']))
            self.assertEqual(self.store.get(item['id'])['answer']['status'], 'processing')
            self.assertEqual(self.store.complete(item['id'], second['token'])['answer']['status'], 'completed')

    def test_complete_requires_current_token_and_is_not_repeated(self):
        item = self.answered()
        claim = self.store.claim('worker-a')
        self.assert_app_error(409, lambda: self.store.complete(item['id'], 'wrong-token'))
        self.assert_app_error(409, lambda: self.store.complete(item['id'], 'あ'))
        self.assertEqual(self.store.get(item['id'])['answer']['status'], 'processing')
        done = self.store.complete(item['id'], claim['token'])
        self.assertEqual(done['answer']['status'], 'completed')
        self.assert_app_error(409, lambda: self.store.complete(item['id'], claim['token']))
        self.assertIsNone(self.store.claim('worker-b')['decision'])
        self.assertNotIn('token', json.dumps(self.store.list()))

    def test_invalid_requests_never_write(self):
        bad = [
            None, [], {'title': '不足'}, request_payload(title=''),
            request_payload(title='x' * 10001), request_payload(source=5),
            request_payload(priority='highest'), request_payload(extra='unknown'),
            request_payload(options=[]), request_payload(recommended='unknown'),
            request_payload(deadline='2026-11-09T12:00:00'),
            request_payload(deadline='0001-01-01T00:00:00+14:00'),
            request_payload(deadline='9999-12-31T23:59:59-14:00'),
            request_payload(options=[request_payload()['options'][0]] * 2),
            request_payload(links=[{'url': 'javascript:alert(1)', 'label': '危険', 'kind': 'pr'}]),
            request_payload(links=[{'url': '//evil.example/path', 'label': '相対 URL', 'kind': 'pr'}]),
            request_payload(links=[{'url': 'https://example.com', 'label': '', 'kind': 'pr'}]),
            request_payload(image={'url': 'https://example.com/a.png'}),
            request_payload(image={'url': 'data:image/svg+xml,<svg/>', 'alt': '禁止'}),
            request_payload(image={'url': '/assets/../../app.py', 'alt': '禁止'}),
        ]
        for value in bad:
            with self.subTest(value=value):
                self.assert_app_error(400, lambda: self.store.add(copy.deepcopy(value)))
                self.assertEqual(self.store.list(), [])

    def test_invalid_answer_and_claim_keep_state(self):
        item = self.store.add(request_payload())
        for value in [None, [], {'choice': 'wrong'}, {'choice': 'minimal', 'memo': 1}, {'choice': 'minimal', 'memo': 'x' * 2001}, {'choice': 'minimal', 'extra': True}]:
            with self.subTest(value=value):
                self.assert_app_error(400, lambda: self.store.answer(item['id'], value))
                self.assertIsNone(self.store.get(item['id'])['answer'])
        for seconds in [True, 0, 3601, '300']:
            self.assert_app_error(400, lambda: self.store.claim('worker', seconds))
        self.assert_app_error(400, lambda: self.store.claim(''))

    def test_assert_db_invariants_detects_violations(self):
        from app import ensure_check_schema

        with tempfile.TemporaryDirectory() as bad_dir:
            bad_db = Path(bad_dir) / 'bad.sqlite3'
            bad_store = Store(bad_db)
            ensure_check_schema(bad_db)
            bad_store.add_task({**TASK_DEFAULTS, 'id': 'ok', 'title': '正常'})
            assert_db_invariants(bad_db)

            # 1) posts.task_id orphan
            with closing(sqlite3.connect(bad_db)) as conn, conn:
                conn.execute(
                    "INSERT INTO posts(task_id, body, classification, state, created_at) "
                    "VALUES ('ghost-task', 'orphan', 'unexpected', 'unreceived', '2026-01-01T00:00:00Z')"
                )
            with self.assertRaises(AssertionError) as caught:
                assert_db_invariants(bad_db)
            self.assertIn('posts.task_id', str(caught.exception))
            with closing(sqlite3.connect(bad_db)) as conn, conn:
                conn.execute("DELETE FROM posts WHERE task_id='ghost-task'")

            # 2) check_tasks.task_id orphan
            with closing(sqlite3.connect(bad_db)) as conn, conn:
                conn.execute(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, created_at) "
                    "VALUES ('ghost-ct', 'c1', 'event', 'k', 's1', 1, '2026-01-01T00:00:00Z')"
                )
            with self.assertRaises(AssertionError) as caught:
                assert_db_invariants(bad_db)
            self.assertIn('check_tasks.task_id', str(caught.exception))
            with closing(sqlite3.connect(bad_db)) as conn, conn:
                conn.execute("DELETE FROM check_tasks WHERE task_id='ghost-ct'")

            # 3) lane != 'doing' with claimed_by / claimed_at
            with closing(sqlite3.connect(bad_db)) as conn, conn:
                conn.execute("UPDATE tasks SET lane='todo', claimed_by='worker-x', claimed_at='2026-01-01T00:00:00Z' WHERE id='ok'")
            with self.assertRaises(AssertionError) as caught:
                assert_db_invariants(bad_db)
            self.assertIn('claimed_by', str(caught.exception))

    def test_store_test_case_register_db_checks_additional_paths(self):
        with tempfile.TemporaryDirectory() as extra_dir:
            extra_db = Path(extra_dir) / 'extra.sqlite3'
            extra_store = Store(extra_db)
            extra_store.add_task({**TASK_DEFAULTS, 'id': 'ok', 'title': '正常'})
            with closing(sqlite3.connect(extra_db)) as conn, conn:
                conn.execute("UPDATE tasks SET lane='todo', claimed_by='worker-x', claimed_at='2026-01-01T00:00:00Z' WHERE id='ok'")
            probe = StoreTestCase('run')
            self.assertEqual(probe.register_db(extra_db), extra_db)
            with self.assertRaises(AssertionError) as caught:
                probe.tearDown()
            self.assertIn('claimed_by', str(caught.exception))


class HTTPTests(StoreTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'queue.sqlite3'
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

    def start_with_env(self, **env):
        """server は起動時に許可 Host を読むので、CUE_WEB_ALLOWED_HOSTS を変えるときは起動し直す"""
        self.stop()
        base = {key: value for key, value in os.environ.items() if key != 'CUE_WEB_ALLOWED_HOSTS'}
        with patch.dict(os.environ, {**base, **env}, clear=True):
            self.start()

    def request(self, method, path, payload=None, headers=None, raw=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            body = json.dumps(payload).encode() if raw is None and payload is not None else raw
            if isinstance(headers, (list, tuple)):
                header_pairs = list(headers)
                names = {name.lower() for name, _ in header_pairs}
                if body is not None:
                    if 'content-type' not in names:
                        header_pairs.insert(0, ('Content-Type', 'application/json'))
                    if 'content-length' not in names:
                        header_pairs.append(('Content-Length', str(len(body))))
                connection.putrequest(method, path, skip_host='host' in names)
                for name, value in header_pairs:
                    connection.putheader(name, value)
                connection.endheaders(body)
            else:
                actual_headers = {'Content-Type': 'application/json'} if body is not None else {}
                actual_headers.update(headers or {})
                connection.request(method, path, body=body, headers=actual_headers)
            response = connection.getresponse()
            content = response.read()
            data = json.loads(content) if 'application/json' in response.getheader('Content-Type', '') else content
            return response.status, data, dict(response.getheaders())
        finally:
            connection.close()

    def test_http_tasks_は_lane_別に判断の要約付きで返し書き込みは受けない(self):
        _, decision, _ = self.request('POST', '/api/decisions', request_payload(title='方針の判断'))
        seed_task(Store(self.db), {'id': 't1', 'title': '依頼', 'lane': 'human_decision', 'decision_id': decision['id']})
        status, data, _ = self.request('GET', '/api/tasks')
        self.assertEqual(status, 200)
        self.assertEqual([lane['id'] for lane in data['lanes']], ['todo', 'doing', 'human_decision', 'worker', 'human_action', 'done'])
        human = next(lane for lane in data['lanes'] if lane['id'] == 'human_decision')
        self.assertEqual(human['tasks'][0]['decision'], {'title': '方針の判断', 'answered': False, 'withdrawn': False})
        for method, path in (('POST', '/api/tasks'), ('POST', '/api/tasks/t1')):
            self.assertEqual(self.request(method, path, {'lane': 'done'})[0], 404)
        self.assertEqual(Store(self.db).tasks()[0]['lane'], 'human_decision')

    def test_http_tasks_の_stale_seconds_は_doing_の古い_claim_だけを返す(self):
        store = Store(self.db)
        seed_task(store, {'id': 'old', 'title': '古い着手'})
        seed_task(store, {'id': 'new', 'title': '新しい着手'})
        store.claim_task('old', 'worker-old', now='2020-01-01T00:00:00.000000+00:00')
        store.claim_task('new', 'worker-new', now='2099-01-01T00:00:00.000000+00:00')
        status, data, _ = self.request('GET', '/api/tasks?stale_seconds=60')
        self.assertEqual(status, 200)
        self.assertEqual([task['id'] for lane in data['lanes'] for task in lane['tasks']], ['old'])
        self.assertEqual(data['lanes'][0]['tasks'][0]['claimed_by'], 'worker-old')
        self.assertEqual(self.request('GET', '/api/tasks?stale_seconds=bogus')[0], 400)
        self.assertEqual(self.request('GET', '/api/tasks?lane=todo&stale_seconds=0')[0], 400)
        # datetime の範囲を超える秒数でも JSON の 400 を返し、接続を切らない
        status, body, _ = self.request('GET', '/api/tasks?stale_seconds=1000000000000')
        self.assertEqual(status, 400)
        self.assertIn('stale_seconds', body['error'])

    def test_http_update_と_withdraw(self):
        _, item, _ = self.request('POST', '/api/decisions', request_payload())
        path = '/api/decisions/' + item['id']
        status, updated, _ = self.request('POST', path + '/update', {'note': '理由を補足', 'changes': {'reason': '補足した理由'}})
        self.assertEqual((status, updated['revision'], updated['reason']), (200, 1, '補足した理由'))
        status, body, _ = self.request('POST', path + '/answer', {'choice': 'minimal', 'revision': 0})
        self.assertEqual(status, 409)
        self.assertIn('更新されています', body['error'])
        status, withdrawn, _ = self.request('POST', path + '/withdraw', {'note': '不要'})
        self.assertEqual((status, withdrawn['withdrawn']['note']), (200, '不要'))
        self.assertEqual(self.request('GET', '/api/decisions')[:2], (200, {'decisions': [], 'demo': False}))
        self.assertEqual(self.request('GET', path)[:2], (200, withdrawn))
        _, other, _ = self.request('POST', '/api/decisions', request_payload())
        self.request('POST', f"/api/decisions/{other['id']}/answer", {'choice': 'minimal'})
        self.assertEqual(self.request('POST', f"/api/decisions/{other['id']}/withdraw", {'note': '不要'})[0], 409)

    def test_http_取り消し前の回答は_undo_count_の照合で断る(self):
        _, item, _ = self.request('POST', '/api/decisions', request_payload())
        path = '/api/decisions/' + item['id']
        late = {'choice': 'minimal', 'revision': item['revision'], 'undo_count': item['undo_count']}
        _, answered, _ = self.request('POST', path + '/answer', {'choice': 'minimal'})
        _, undone, _ = self.request('POST', path + '/undo', {'decided_at': answered['answer']['decided_at']})
        self.assertEqual((undone['revision'], undone['undo_count']), (0, 1))
        status, body, _ = self.request('POST', path + '/answer', late)
        self.assertEqual(status, 409)
        self.assertIn('取り消されています', body['error'])
        self.assertIsNone(self.request('GET', path)[1]['answer'])
        self.assertEqual(self.request('POST', path + '/answer', {**late, 'undo_count': 1})[0], 200)

    def test_http_判断一覧と詳細は既存の_JSON_形式と並び順で返る(self):
        early, late = '2026-01-01T00:00:00+00:00', '2026-01-02T00:00:00+00:00'
        payload = request_payload()
        decisions = []
        for number, created_at in ((1, late), (3, early), (2, early)):
            identifier = UUID(int=number).hex
            with patch('app.uuid.uuid4', return_value=UUID(int=number)), patch('cue_model.utc_now', return_value=created_at):
                self.assertEqual(self.request('POST', '/api/decisions', payload)[0], 201)
            decisions.append({
                **payload, 'files': [], 'deadline': None, 'image': None, 'id': identifier, 'created_at': created_at,
                'answer': None, 'revision': 0, 'undo_count': 0, 'updated_at': None, 'update_note': None, 'withdrawn': None,
            })
        listing = self.request('GET', '/api/decisions')
        self.assertEqual(listing[:2], (200, {'decisions': [decisions[2], decisions[1], decisions[0]], 'demo': False}))
        detail = self.request('GET', '/api/decisions/' + decisions[2]['id'])
        self.assertEqual(detail[:2], (200, decisions[2]))

    def test_http_claim_key_prefix_filters_and_rejects_null(self):
        for key in ('run-a/1', 'run-b/1'):
            _, item, _ = self.request('POST', '/api/decisions', request_payload(request_key=key))
            self.request('POST', f"/api/decisions/{item['id']}/answer", {'choice': 'minimal'})
        for bad in (None, '', 'run a', 1):
            self.assertEqual(self.request('POST', '/api/claim', {'worker': 'w', 'key_prefix': bad})[0], 400)
        status, miss, _ = self.request('POST', '/api/claim', {'worker': 'w', 'key_prefix': 'run-c/'})
        self.assertEqual((status, miss), (200, {'decision': None}))
        status, hit, _ = self.request('POST', '/api/claim', {'worker': 'w', 'key_prefix': 'run-b/'})
        self.assertEqual(hit['decision']['request_key'], 'run-b/1')

    def test_http_claim_は_commit_待ちで期限が切れると_409_を返す(self):
        store = Store(self.db)
        item = store.add(request_payload())
        store.answer(item['id'], {'choice': 'minimal'})
        status, body, _ = claim_across_commit_wait(
            self, self.db, lambda: self.request('POST', '/api/claim', {'worker': 'first', 'lease_seconds': 1}),
        )
        self.assertEqual(status, 409)
        self.assertIn('保存しましたが lease は既に切れています', body['error'])
        self.assertNotIn('token', body)
        self.assertEqual(store.get(item['id'])['answer']['status'], 'processing')
        status, next_claim, _ = self.request('POST', '/api/claim', {'worker': 'next'})
        self.assertEqual((status, next_claim['decision']['id'], next_claim['worker']), (200, item['id'], 'next'))

    def test_http_restart_preserves_answer_and_consumer_round_trip(self):
        status, item, _ = self.request('POST', '/api/decisions', request_payload())
        self.assertEqual(status, 201)
        path = '/api/decisions/' + item['id']
        status, answer, _ = self.request('POST', path + '/answer', {'choice': 'minimal', 'memo': '再起動しても保持'})
        self.assertEqual(status, 200)
        self.stop()
        self.start()
        self.assertEqual(self.request('GET', path)[1], answer)
        status, claim, _ = self.request('POST', '/api/claim', {'worker': 'http-worker'})
        self.assertEqual(status, 200)
        self.assertEqual(claim['decision']['background'], '明日公開予定')
        self.assertEqual(claim['decision']['links'], item['links'])
        status, done, _ = self.request('POST', path + '/complete', {'token': claim['token']})
        self.assertEqual(status, 200)
        self.assertEqual(done['answer']['status'], 'completed')

    def test_database_failure_does_not_claim_a_success_or_erase_data(self):
        item = Store(self.db).add(request_payload())
        with patch.object(Store, 'answer', side_effect=sqlite3.OperationalError('検証用の書込失敗')):
            status, body, _ = self.request('POST', f"/api/decisions/{item['id']}/answer", {'choice': 'minimal'})
        self.assertEqual(status, 500)
        self.assertEqual(set(body), {'error'})
        self.assertEqual(Store(self.db).get(item['id']), item)

    def test_request_boundary_rejections_leave_database_empty(self):
        attempts = [
            ({'Host': 'evil.example'}, request_payload(), None, 403),
            ({'Origin': 'https://evil.example'}, request_payload(), None, 403),
            ({'Origin': 'null'}, request_payload(), None, 403),
            ({'Origin': f'http://127.0.0.1:{self.port + 1}'}, request_payload(), None, 403),
            ({'Sec-Fetch-Site': 'cross-site'}, request_payload(), None, 403),
            ({'Content-Type': 'text/plain'}, request_payload(), None, 415),
            ({}, request_payload(deadline='0001-01-01T00:00:00+14:00'), None, 400),
            ({}, request_payload(deadline='9999-12-31T23:59:59-14:00'), None, 400),
            ({}, None, b'{broken', 400),
            ({'Content-Length': str(1024 * 1024 + 1)}, None, b'{}', 413),
            ({'Content-Length': '9' * 5000}, None, b'{}', 400),
        ]
        for headers, payload, raw, expected in attempts:
            with self.subTest(headers=headers, expected=expected):
                self.assertEqual(self.request('POST', '/api/decisions', payload, headers, raw)[0], expected)
                self.assertEqual(Store(self.db).list(), [])
        origin = {'Origin': f'http://127.0.0.1:{self.port}'}
        self.assertEqual(self.request('POST', '/api/decisions', request_payload(), origin)[0], 201)

    def test_web_allowed_hosts_env_adds_hosts_without_changing_default(self):
        public = 'cue.example.ts.net'
        # 未設定では公開ホスト名を従来どおり拒否する
        self.start_with_env()
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': f'{public}:8443'})[0], 403)

        # カンマ区切りの複数要素。ポート無しはホスト部だけで一致する
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS=f'other.example, {public}')
        public_host = f'{public}:8443'
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': public_host})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': 'other.example:4317'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': public_host, 'Origin': f'https://{public_host}'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': public_host, 'Origin': f'http://{public_host}'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': public_host, 'Origin': f'https://{public}'})[0], 403)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': 'unlisted.example:8443'})[0], 403)
        # localhost 系の Origin 検証は変えない (https は追加しない)
        local = f'localhost:{self.port}'
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': local, 'Origin': f'http://{local}'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': local, 'Origin': f'https://{local}'})[0], 403)

        # ポート付きの要素は Host 全体の完全一致
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS=f'{public}:8443')
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': public_host})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': f'{public}:9443'})[0], 403)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': public})[0], 403)

        # ブラケット付き IPv6。']' で終わる要素はポート無しとしてホスト部だけで一致する
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS='[2001:db8::1]')
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': '[2001:db8::1]:8443'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': '[2001:db8::2]:8443'})[0], 403)

        # ']:ポート' 付きの要素は Host 全体の完全一致
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS='[2001:db8::1]:8443')
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': '[2001:db8::1]:8443'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': '[2001:db8::1]:9443'})[0], 403)

    def test_web_allowed_hosts_compare_host_case_insensitively(self):
        public = 'cue.example.ts.net'
        # allowed 側と Host 側のどちらに大文字が混じっても同じホスト名として扱う
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS='Cue.Example.TS.Net')
        for host in (f'{public}:8443', f'{public.upper()}:8443'):
            with self.subTest(host=host):
                self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': host})[0], 200)
        # Origin のホスト名も大小文字を区別せず、同じ Host とみなす
        self.assertEqual(self.request('GET', '/api/decisions', headers={
            'Host': f'{public.upper()}:8443', 'Origin': f'https://{public}:8443',
        })[0], 200)
        # 許可していないホストは大文字でも通さない
        for host in ('not-' + public, f'not-{public}'.upper(), f'{public}.evil'):
            with self.subTest(host=host):
                self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': f'{host}:8443'})[0], 403)

        # ポート付きの allowed は大小文字を無視してもポートは完全一致
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS='Cue.Example.TS.Net:8443')
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': f'{public.upper()}:8443'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': f'{public.upper()}:9443'})[0], 403)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': public.upper()})[0], 403)

        # ブラケット付き IPv6 もホスト部だけ大小文字を無視する
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS='[2001:DB8::1]')
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': '[2001:db8::1]:8443'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': '[2001:db8::2]:8443'})[0], 403)
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS='[2001:DB8::1]:8443')
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': '[2001:db8::1]:8443'})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': '[2001:db8::1]:9443'})[0], 403)

        # 既定の loopback も Host / Origin の大小文字を区別しない
        self.start_with_env()
        local = f'localhost:{self.port}'
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': local.upper()})[0], 200)
        self.assertEqual(self.request('GET', '/api/decisions', headers={
            'Host': local.upper(), 'Origin': f'http://{local}',
        })[0], 200)

    def test_cross_site_navigation_allows_only_get_navigate(self):
        public = 'cue.example.ts.net'
        public_host = f'{public}:8443'
        self.start_with_env(CUE_WEB_ALLOWED_HOSTS=public)
        web_root = Path(self.temp.name) / 'nav-ui'
        web_root.mkdir()
        (web_root / 'index.html').write_text('<title>Cue</title>')
        with patch('cue_web.WEB_ROOT', web_root):
            get_cases = [
                ({'Host': public_host, 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate'}, 200),
                ({'Host': public_host, 'Sec-Fetch-Site': 'same-site', 'Sec-Fetch-Mode': 'navigate'}, 200),
                ({'Host': public_host, 'Sec-Fetch-Site': 'same-origin'}, 200),
                ({'Host': public_host, 'Sec-Fetch-Site': 'none'}, 200),
                ({'Host': public_host}, 200),
                ({'Host': public_host, 'Sec-Fetch-Site': 'cross-site'}, 403),
                ({'Host': public_host, 'Sec-Fetch-Site': 'same-site'}, 403),
                ({'Host': public_host, 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'cors'}, 403),
                ({'Host': public_host, 'Sec-Fetch-Site': 'same-site', 'Sec-Fetch-Mode': 'cors'}, 403),
                ({'Host': 'evil.example', 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate'}, 403),
                # Origin 検査が迂回されないこと
                ({'Host': public_host, 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Origin': 'https://evil.example'}, 403),
            ]
            for headers, expected in get_cases:
                with self.subTest(method='GET', headers=headers, expected=expected):
                    self.assertEqual(self.request('GET', '/', headers=headers)[0], expected)

            # 重複ヘッダ・境界値は fail-closed で 403 にする
            raw_get_403_cases = [
                [('Host', public_host), ('Sec-Fetch-Site', 'same-origin'), ('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', 'navigate')],
                [('Host', public_host), ('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', 'navigate')],
                [('Host', public_host), ('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', 'navigate'), ('Sec-Fetch-Mode', 'cors')],
                [('Host', public_host), ('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', 'navigate'), ('Sec-Fetch-Mode', 'navigate')],
                [('Host', public_host), ('Sec-Fetch-Site', ''), ],
                [('Host', public_host), ('Sec-Fetch-Site', ''), ('Sec-Fetch-Mode', 'cors')],
                [('Host', public_host), ('Sec-Fetch-Site', 'Same-Origin')],
                [('Host', public_host), ('Sec-Fetch-Site', 'Same-Origin'), ('Sec-Fetch-Mode', 'cors')],
                [('Host', public_host), ('Sec-Fetch-Site', 'same-origin, cross-site')],
                [('Host', public_host), ('Sec-Fetch-Site', 'same-origin, cross-site'), ('Sec-Fetch-Mode', 'cors')],
            ]
            for header_pairs in raw_get_403_cases:
                with self.subTest(method='GET', path='/', headers=header_pairs):
                    status, data, _ = self.request('GET', '/', headers=header_pairs)
                    self.assertEqual(status, 403)
                    self.assertEqual(data['error'], '同一 origin から操作してください')

        # GET API も Sec-Fetch-Mode: cors 等の cross-site fetch は 403 になる
        status, data, _ = self.request(
            'GET', '/api/decisions',
            headers={'Host': public_host, 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'cors'},
        )
        self.assertEqual(status, 403)
        self.assertEqual(data['error'], '同一 origin から操作してください')

        post_cases = [
            ({'Host': public_host, 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate'}, 403),
            ({'Host': public_host, 'Sec-Fetch-Site': 'same-site', 'Sec-Fetch-Mode': 'navigate'}, 403),
            ({'Host': public_host, 'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'cors'}, 403),
            ({'Host': public_host, 'Sec-Fetch-Site': 'cross-site'}, 403),
            ([('Host', public_host), ('Sec-Fetch-Site', 'same-origin'), ('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', 'navigate')], 403),
            ([('Host', public_host), ('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Site', 'cross-site'), ('Sec-Fetch-Mode', 'navigate')], 403),
            ([('Host', public_host), ('Sec-Fetch-Site', ''), ('Sec-Fetch-Mode', 'navigate')], 403),
            ([('Host', public_host), ('Sec-Fetch-Site', 'Same-Origin'), ('Sec-Fetch-Mode', 'navigate')], 403),
            ([('Host', public_host), ('Sec-Fetch-Site', 'same-origin, cross-site'), ('Sec-Fetch-Mode', 'navigate')], 403),
        ]
        for headers, expected in post_cases:
            with self.subTest(method='POST', headers=headers, expected=expected):
                status, data, _ = self.request('POST', '/api/decisions', request_payload(), headers)
                self.assertEqual(status, expected)
                self.assertEqual(data['error'], '同一 origin から操作してください')
                self.assertEqual(Store(self.db).list(), [])

    def test_static_allowlist_and_no_cors(self):
        for path in ['/.git/config', '/app.py', '/README.md', '/queue.sqlite3', '/../../app.py', '/%2e%2e/app.py', '/assets/%2e%2e/app.py']:
            with self.subTest(path=path):
                self.assertEqual(self.request('GET', path)[0], 404)
        web_root = Path(self.temp.name) / 'ui'
        (web_root / 'assets').mkdir(parents=True)
        (web_root / 'index.html').write_text('<title>Cue</title>')
        (web_root / 'assets/app.js').write_text('console.log("test")')
        (web_root / 'assets/app.css').write_text('body {}')
        with patch('cue_web.WEB_ROOT', web_root):
            for path in ['/', '/index.html', '/assets/app.css', '/assets/app.js', '/assets/demo-flow.svg']:
                status, _, headers = self.request('GET', path)
                self.assertEqual(status, 200)
                self.assertNotIn('Access-Control-Allow-Origin', headers)
            for path in ['/app.js', '/style.css', '/assets/unknown.js', '/frontend/package.json']:
                self.assertEqual(self.request('GET', path)[0], 404)
        self.assertEqual(self.request('GET', '/api/decisions', headers={'Host': 'evil.example'})[0], 403)

    def test_unbuilt_ui_has_setup_error_but_api_stays_available(self):
        with patch('cue_web.WEB_ROOT', Path(self.temp.name) / 'missing-ui'):
            status, data, _ = self.request('GET', '/')
            self.assertEqual(status, 503)
            self.assertIn('npm ci && npm run build', data['error'])
            self.assertEqual(self.request('GET', '/api/decisions')[0], 200)

    def test_demo_does_not_modify_real_database(self):
        self.stop()
        item = Store(self.db).add(request_payload(title='実データ'))
        self.start(demo=True)
        status, data, _ = self.request('GET', '/api/decisions')
        self.assertEqual(status, 200)
        self.assertTrue(data['demo'])
        self.assertGreater(len(data['decisions']), 0)
        self.assertNotIn(item['id'], [value['id'] for value in data['decisions']])
        self.assertEqual(Store(self.db).list(), [item])

    def test_http_recovery_and_idempotent_registration(self):
        payload = request_payload(request_key='http-recovery/1')
        status, item, _ = self.request('POST', '/api/decisions', payload)
        self.assertEqual(status, 201)
        self.assertEqual(self.request('POST', '/api/decisions', payload)[1]['id'], item['id'])
        self.assertEqual(self.request('POST', '/api/decisions', {**payload, 'title': '異なる依頼'})[0], 409)
        path = '/api/decisions/' + item['id']
        _, answered, _ = self.request('POST', path + '/answer', {'choice': 'minimal'})
        self.assertTrue(answered['answer']['can_undo'])
        self.assertEqual(self.request('POST', path + '/undo', {})[0], 400)
        status, undone, _ = self.request('POST', path + '/undo', {'decided_at': answered['answer']['decided_at']})
        self.assertEqual(status, 200)
        self.assertIsNone(undone['answer'])
        self.request('POST', path + '/answer', {'choice': 'refactor'})
        _, claim, _ = self.request('POST', '/api/claim', {'worker': 'http-recovery'})
        self.assertEqual(self.request('POST', path + '/renew', {'token': 'old-token'})[0], 409)
        status, renewed, _ = self.request('POST', path + '/renew', {'token': claim['token'], 'lease_seconds': 3600})
        self.assertEqual(status, 200)
        self.assertIn('expires_at', renewed)
        status, stopped, _ = self.request('POST', path + '/report', {'token': claim['token'], 'status': 'blocked', 'reason': '承認が必要', 'next_step': '承認後に再試行'})
        self.assertEqual(status, 200)
        self.assertFalse(stopped['answer']['can_undo'])
        self.assertEqual(stopped['answer']['reason'], '承認が必要')
        self.assertIsNone(self.request('POST', '/api/claim', {'worker': 'other'})[1]['decision'])
        self.assertNotIn('token', json.dumps(self.request('GET', '/api/decisions')[1]))
        retry = {key: stopped['answer'][key] for key in ('decided_at', 'reported_at')}
        self.assertEqual(self.request('POST', path + '/retry', {**retry, 'reported_at': '古い報告'})[0], 409)
        self.assertEqual(self.request('POST', path + '/retry', retry)[1]['answer']['status'], 'pending')
        _, new_claim, _ = self.request('POST', '/api/claim', {'worker': 'http-recovery'})
        self.assertEqual(self.request('POST', path + '/complete', {'token': claim['token']})[0], 409)
        self.assertEqual(self.request('POST', path + '/complete', {'token': new_claim['token']})[0], 200)
        self.assertEqual(self.request('POST', path + '/retry', retry)[0], 409)
        self.assertEqual(self.request('POST', path + '/close', retry)[0], 409)
        _, second, _ = self.request('POST', '/api/decisions', request_payload(request_key='http-recovery/2'))
        second_path = '/api/decisions/' + second['id']
        self.request('POST', second_path + '/answer', {'choice': 'minimal'})
        _, claim, _ = self.request('POST', '/api/claim', {'worker': 'http-recovery'})
        _, stopped, _ = self.request('POST', second_path + '/report', {'token': claim['token'], 'status': 'failed', 'reason': '不要', 'next_step': 'なし'})
        stale = {key: stopped['answer'][key] for key in ('decided_at', 'reported_at')}
        self.assertEqual(self.request('POST', second_path + '/close', {**stale, 'reported_at': '古い報告'})[0], 409)
        status, closed, _ = self.request('POST', second_path + '/close', stale)
        self.assertEqual((status, closed['answer']['status']), (200, 'completed'))
        self.assertEqual(self.request('POST', path + '/undo', {'decided_at': stopped['answer']['decided_at']})[0], 409)

    def test_cli_uses_same_database(self):
        fixture = Path(self.temp.name) / 'request.json'
        fixture.write_text(json.dumps(request_payload()), encoding='utf-8')

        def cli(*arguments):
            return subprocess.run([sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *arguments], capture_output=True, text=True, timeout=10, env=isolated_env(self.temp.name))

        added = cli('add', '--file', str(fixture))
        self.assertEqual(added.returncode, 0, added.stderr)
        item = json.loads(added.stdout)
        self.assertEqual(self.request('POST', f"/api/decisions/{item['id']}/answer", {'choice': 'minimal'})[0], 200)
        listed = cli('list')
        self.assertEqual(listed.returncode, 0, listed.stderr)
        claim = cli('claim', '--worker', 'cli-worker')
        self.assertEqual(claim.returncode, 0, claim.stderr)
        token = json.loads(claim.stdout)['token']
        before = Store(self.db).get(item['id'])
        status, body, _ = self.request('POST', f"/api/decisions/{item['id']}/complete", {'token': 'あ'})
        self.assertEqual(status, 409)
        self.assertEqual(set(body), {'error'})
        invalid_token = cli('complete', '--id', item['id'], '--token', 'あ')
        self.assertNotEqual(invalid_token.returncode, 0)
        self.assertNotIn('Traceback', invalid_token.stderr)
        self.assertEqual(set(json.loads(invalid_token.stderr)), {'error'})
        self.assertEqual(Store(self.db).get(item['id']), before)
        completed = cli('complete', '--id', item['id'], f'--token={token}')
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)['answer']['status'], 'completed')
        self.assertNotEqual(cli('complete', '--id', item['id'], '--token', 'wrong').returncode, 0)
        self.assertEqual(len(Store(self.db).list()), 1)
        for deadline in ['0001-01-01T00:00:00+14:00', '9999-12-31T23:59:59-14:00']:
            fixture.write_text(json.dumps(request_payload(deadline=deadline)), encoding='utf-8')
            invalid_date = cli('add', '--file', str(fixture))
            self.assertNotEqual(invalid_date.returncode, 0)
            self.assertNotIn('Traceback', invalid_date.stderr)
            self.assertEqual(set(json.loads(invalid_date.stderr)), {'error'})
            self.assertEqual(len(Store(self.db).list()), 1)


class HostMatchesAllowedTests(unittest.TestCase):
    def test_host_and_allowed_are_compared_case_insensitively(self):
        self.assertTrue(host_matches_allowed('EXAMPLE.COM', ['example.com']))
        self.assertTrue(host_matches_allowed('Example.COM:8443', ['example.com:8443']))
        self.assertTrue(host_matches_allowed('[2001:DB8::1]:8443', ['[2001:db8::1]']))
        self.assertTrue(host_matches_allowed('[2001:DB8::1]:8443', ['[2001:db8::1]:8443']))
        self.assertFalse(host_matches_allowed('EXAMPLE.COM', ['example.org']))
        self.assertFalse(host_matches_allowed('EXAMPLE.COM:8443', ['example.com:9443']))

    def test_invalid_hosts_are_rejected_without_exceptions(self):
        for host, allowed in (
            ('', ['example.com']),
            (':8443', ['example.com']),
            ('[2001:db8::1', ['[2001:db8::1]']),
            ('[2001:db8::1]:8443', []),
        ):
            with self.subTest(host=host, allowed=allowed):
                self.assertFalse(host_matches_allowed(host, allowed))


class CueStoreFacadeTests(unittest.TestCase):
    def test_app_facade_reexports_cue_store_identically_and_avoids_app_import(self):
        import ast
        import app
        import cue_store

        exported_names = (
            'FILE_LIMIT',
            'INBOX_HEADER_LIMIT',
            'INBOX_WAIT',
            'MSG_NAME',
            'MSG_REQ',
            'MSG_STATES',
            'MSG_WAIT',
            'NOT_WITHDRAWN',
            'Store',
            '_seed_demo',
            'canonical',
            'inbox_messages',
            'message_request',
            'open_message_file',
            'prefix_clause',
            'read_text_file',
            'seed_demo',
        )
        app_globals = set(vars(app))
        for name in exported_names:
            self.assertIn(name, app_globals)
            self.assertIs(getattr(app, name), getattr(cue_store, name))

        from app import (
            FILE_LIMIT as facade_file_limit,
            NOT_WITHDRAWN as facade_not_withdrawn,
            Store as facade_store,
            _seed_demo as facade__seed_demo,
            canonical as facade_canonical,
            inbox_messages as facade_inbox_messages,
            message_request as facade_message_request,
            prefix_clause as facade_prefix_clause,
            read_text_file as facade_read_text_file,
            seed_demo as facade_seed_demo,
        )
        self.assertIs(facade_file_limit, cue_store.FILE_LIMIT)
        self.assertIs(facade_not_withdrawn, cue_store.NOT_WITHDRAWN)
        self.assertIs(facade_store, cue_store.Store)
        self.assertIs(facade__seed_demo, cue_store._seed_demo)
        self.assertIs(facade_canonical, cue_store.canonical)
        self.assertIs(facade_inbox_messages, cue_store.inbox_messages)
        self.assertIs(facade_message_request, cue_store.message_request)
        self.assertIs(facade_prefix_clause, cue_store.prefix_clause)
        self.assertIs(facade_read_text_file, cue_store.read_text_file)
        self.assertIs(facade_seed_demo, cue_store.seed_demo)

        # cue_store must not import app (avoid circular imports); verify both AST and standalone import.
        tree = ast.parse((ROOT / 'cue_store.py').read_text(encoding='utf-8'))
        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split('.')[0])
        self.assertNotIn('app', imported_modules)

        probe = subprocess.run(
            [
                sys.executable,
                '-c',
                (
                    'import sys, cue_store\n'
                    'if "app" in sys.modules:\n'
                    '    raise SystemExit("app unexpectedly imported")\n'
                ),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_cue_store_standalone_roundtrip_without_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'standalone.sqlite3'
            code = (
                'import sys\n'
                'import cue_store\n'
                'if "app" in sys.modules:\n'
                '    raise SystemExit("app unexpectedly imported before Store")\n'
                f's = cue_store.Store({str(db_path)!r})\n'
                'cue_store.seed_demo(s)\n'
                'if len(s.list()) != 4:\n'
                '    raise SystemExit(f"expected 4 decisions, got {len(s.list())}")\n'
                'if len(s.tasks()) != 2:\n'
                '    raise SystemExit(f"expected 2 tasks, got {len(s.tasks())}")\n'
                'if "app" in sys.modules:\n'
                '    raise SystemExit("app unexpectedly imported after roundtrip")\n'
            )
            probe = subprocess.run(
                [sys.executable, '-c', code],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)


class CueWebFacadeTests(unittest.TestCase):
    def test_app_facade_reexports_cue_web_identically_and_avoids_app_import(self):
        import ast
        import app
        import cue_web

        exported_names = (
            'FILES_ROOTS',
            'STATIC',
            'TASK_PATH_PREFIX',
            'WEB_ROOT',
            'Handler',
            'LocalServer',
            'files_root',
            'host_matches_allowed',
            'lower_host',
            'task_path_id',
            'web_allowed_hosts',
        )
        app_globals = set(vars(app))
        for name in exported_names:
            self.assertIn(name, app_globals)
            self.assertIs(getattr(app, name), getattr(cue_web, name))

        from app import (
            FILES_ROOTS as facade_files_roots,
            STATIC as facade_static,
            TASK_PATH_PREFIX as facade_task_path_prefix,
            WEB_ROOT as facade_web_root,
            Handler as facade_handler,
            LocalServer as facade_local_server,
            files_root as facade_files_root,
            host_matches_allowed as facade_host_matches_allowed,
            lower_host as facade_lower_host,
            make_server as facade_make_server,
            task_path_id as facade_task_path_id,
            web_allowed_hosts as facade_web_allowed_hosts,
        )
        self.assertIs(facade_files_roots, cue_web.FILES_ROOTS)
        self.assertIs(facade_static, cue_web.STATIC)
        self.assertIs(facade_task_path_prefix, cue_web.TASK_PATH_PREFIX)
        self.assertIs(facade_web_root, cue_web.WEB_ROOT)
        self.assertIs(facade_handler, cue_web.Handler)
        self.assertIs(facade_local_server, cue_web.LocalServer)
        self.assertIs(facade_files_root, cue_web.files_root)
        self.assertIs(facade_host_matches_allowed, cue_web.host_matches_allowed)
        self.assertIs(facade_lower_host, cue_web.lower_host)
        self.assertIs(facade_task_path_id, cue_web.task_path_id)
        self.assertIs(facade_web_allowed_hosts, cue_web.web_allowed_hosts)
        self.assertIs(facade_make_server, app.make_server)

        tree = ast.parse((ROOT / 'cue_web.py').read_text(encoding='utf-8'))
        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module.split('.')[0])
        self.assertNotIn('app', imported_modules)

        probe = subprocess.run(
            [
                sys.executable,
                '-c',
                (
                    'import sys, cue_web\n'
                    'if "app" in sys.modules:\n'
                    '    raise SystemExit("app unexpectedly imported")\n'
                ),
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_app_make_server_resolves_app_globals_at_call_time(self):
        import app

        called = []

        def fake_check_list_data(db_path):
            called.append(db_path)
            return {'checks': [{'name': 'patched-check'}]}

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'queue.sqlite3'
            with patch.object(app, 'check_list_data', fake_check_list_data):
                server = app.make_server(db_path, port=0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=5)
                try:
                    connection.request('GET', '/api/checks')
                    response = connection.getresponse()
                    body = json.loads(response.read())
                finally:
                    connection.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)
            self.assertEqual(response.status, 200)
            self.assertEqual(body, {'checks': [{'name': 'patched-check'}]})
            self.assertEqual(called, [str(db_path)])

    def test_cue_web_standalone_roundtrip_without_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'standalone.sqlite3'
            code = (
                'import http.client, json, sys, threading\n'
                'import cue_web\n'
                'if "app" in sys.modules:\n'
                '    raise SystemExit("app unexpectedly imported before make_server")\n'
                f'server = cue_web.make_server({str(db_path)!r}, port=0, demo=True)\n'
                't = threading.Thread(target=server.serve_forever, daemon=True)\n'
                't.start()\n'
                'try:\n'
                '    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)\n'
                '    try:\n'
                '        conn.request("GET", "/api/decisions")\n'
                '        resp = conn.getresponse()\n'
                '        data = json.loads(resp.read())\n'
                '    finally:\n'
                '        conn.close()\n'
                'finally:\n'
                '    server.shutdown()\n'
                '    server.server_close()\n'
                '    t.join(timeout=3)\n'
                'if resp.status != 200 or not data["demo"] or len(data["decisions"]) != 4:\n'
                '    raise SystemExit(f"unexpected response: {resp.status} {data}")\n'
                'if "app" in sys.modules:\n'
                '    raise SystemExit("app unexpectedly imported after roundtrip")\n'
            )
            probe = subprocess.run(
                [sys.executable, '-c', code],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)


if __name__ == '__main__':
    unittest.main()
