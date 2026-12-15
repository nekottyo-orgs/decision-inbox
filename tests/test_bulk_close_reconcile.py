"""一括クローズ判断 (bulk_close) が blocked の間、その判断自身に紐付く task を
reconcile_lane で done に移す経路のテスト (agents issue #1410)。

根拠は ADR-295 追補 (2026-12-11): bulk_close の回答は一括クローズの完了を待つ間
blocked で残るので、判断の完了だけを条件にすると閉じる作業が走れない。
免除は根拠の判断自身に限る。Store は同じ transaction で判断の choice と状態を確認する。
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import AppError, Store
from test_app import StoreTestCase, TASK_DEFAULTS, request_payload

ROOT = Path(__file__).resolve().parents[1]
BULK_OPTIONS = [
    {'id': 'bulk_close', 'title': '一括で閉じる', 'benefits': '滞留が解ける', 'concerns': '個別の確認が省かれる'},
    {'id': 'keep', 'title': '閉じない', 'benefits': '個別に確認できる', 'concerns': '滞留が残る'},
]


class BulkCloseReconcileTests(StoreTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'bulk.sqlite3'
        self.store = Store(self.db)

    def status(self, call, *args, **kwargs):
        with self.assertRaises(AppError) as caught:
            call(*args, **kwargs)
        return caught.exception.status

    def make_decision(self, choice='bulk_close', state='blocked'):
        decision = self.store.add(request_payload(options=BULK_OPTIONS, recommended='bulk_close'))
        self.store.answer(decision['id'], {'choice': choice, 'memo': ''})
        if state == 'pending':
            return decision['id']
        token = self.store.claim('bulk-worker')['token']
        if state == 'processing':
            return decision['id']
        if state in ('blocked', 'failed'):
            self.store.report(decision['id'], {'token': token, 'status': state, 'reason': '理由', 'next_step': '次の一手'})
            return decision['id']
        if state == 'completed':
            self.store.complete(decision['id'], token)
            return decision['id']
        raise AssertionError(state)

    def make_task(self, decision_id):
        return self.store.add_task({**TASK_DEFAULTS, 'id': 't1', 'title': '題', 'remaining': 'なし', 'decision_id': decision_id})

    def settle(self, task, **kwargs):
        return self.store.reconcile_lane(
            't1', 'done', '人の一括クローズ決定', 'todo',
            expect_remaining='なし', expect_decision_id=task['decision_id'],
            expect_updated_at=task['updated_at'], **kwargs)

    def lane(self):
        return self.store.tasks()[0]['lane']

    def test_blockedのbulk判断は根拠指定なしではdoneにできない(self):
        decision_id = self.make_decision()
        task = self.make_task(decision_id)
        self.assertEqual(self.status(self.settle, task), 409)
        self.assertEqual(self.lane(), 'todo')

    def test_blockedのbulk判断は根拠指定でdoneにできる(self):
        decision_id = self.make_decision()
        task = self.make_task(decision_id)
        written = self.settle(task, bulk_decision_id=decision_id)
        self.assertEqual(written['lane'], 'done')
        self.assertEqual(self.lane(), 'done')

    def test_processingのbulk判断も根拠指定でdoneにできる(self):
        decision_id = self.make_decision(state='processing')
        task = self.make_task(decision_id)
        self.assertEqual(self.settle(task, bulk_decision_id=decision_id)['lane'], 'done')

    def test_pendingのbulk判断は根拠指定でもdoneにできない(self):
        decision_id = self.make_decision(state='pending')
        task = self.make_task(decision_id)
        self.assertEqual(self.status(self.settle, task, bulk_decision_id=decision_id), 409)
        self.assertEqual(self.lane(), 'todo')

    def test_failedのbulk判断は根拠指定でもdoneにできない(self):
        decision_id = self.make_decision(state='failed')
        task = self.make_task(decision_id)
        self.assertEqual(self.status(self.settle, task, bulk_decision_id=decision_id), 409)
        self.assertEqual(self.lane(), 'todo')

    def test_bulkでない判断は根拠指定でもdoneにできない(self):
        decision_id = self.make_decision(choice='keep')
        task = self.make_task(decision_id)
        self.assertEqual(self.status(self.settle, task, bulk_decision_id=decision_id), 409)
        self.assertEqual(self.lane(), 'todo')

    def test_根拠が紐付く判断と違うと400で断る(self):
        decision_id = self.make_decision()
        task = self.make_task(decision_id)
        self.assertEqual(self.status(self.settle, task, bulk_decision_id='f' * 32), 400)
        self.assertEqual(self.lane(), 'todo')

    def test_別の未完了判断に紐付くtaskはbulk根拠でも閉じられない(self):
        bulk_id = self.make_decision()
        other_id = self.make_decision(choice='keep')
        task = self.make_task(other_id)
        self.assertEqual(self.status(self.settle, task, bulk_decision_id=bulk_id), 400)
        self.assertEqual(self.lane(), 'todo')

    def test_完了した判断は従来どおり根拠なしでdoneにできる(self):
        decision_id = self.make_decision(state='completed')
        task = self.make_task(decision_id)
        self.assertEqual(self.settle(task)['lane'], 'done')

    def test_取り下げた判断は従来どおりdoneにできる(self):
        decision = self.store.add(request_payload(options=BULK_OPTIONS, recommended='bulk_close'))
        self.store.withdraw(decision['id'], {'note': '別の判断に集約'})
        task = self.make_task(decision['id'])
        self.assertEqual(self.settle(task)['lane'], 'done')

    def test_bulk根拠はdone以外とsnapshot無しでは400で断る(self):
        decision_id = self.make_decision()
        task = self.make_task(decision_id)
        self.assertEqual(self.status(
            self.store.reconcile_lane, 't1', 'worker', '', 'todo', bulk_decision_id=decision_id), 400)
        self.assertEqual(self.status(
            self.store.reconcile_lane, 't1', 'done', '', 'todo', bulk_decision_id=decision_id), 400)
        self.assertEqual(self.lane(), 'todo')

    def test_CLIは_bulk_decision_指定時だけdoneにできる(self):
        decision_id = self.make_decision()
        task = self.make_task(decision_id)

        def cli(*arguments):
            return subprocess.run(
                [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), 'task', *arguments],
                capture_output=True, text=True, timeout=10)

        base = ('reconcile-lane', '--id', 't1', '--lane', 'done', '--machine', '人の一括クローズ決定',
                '--from', 'todo', '--from-remaining', 'なし', '--from-decision-id', decision_id,
                '--from-updated-at', task['updated_at'])
        refused = cli(*base)
        self.assertEqual(refused.returncode, 3, refused.stderr)
        self.assertEqual(self.lane(), 'todo')
        written = cli(*base, '--bulk-decision', decision_id)
        self.assertEqual(written.returncode, 0, written.stderr)
        self.assertEqual(json.loads(written.stdout)['lane'], 'done')
        self.assertEqual(self.lane(), 'done')


if __name__ == '__main__':
    unittest.main()
