import contextlib
import curses
import http.client
import io
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import AppError, Store, main, make_server, pr_blockers, pr_snapshot_path, pr_status_data, request_merge, review_record_head
from cue_tui import Desk, draw, handle_key, pr_lines, width
from test_app import isolated_env, request_payload
from test_tui import Screen


def drawn(screen, desk):
    with patch('cue_tui.curses.doupdate'):
        return draw(screen, desk)

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000


def head(number):
    return f'{number:040x}'


def pr(number, repo='nekottyo/cue', **changes):
    value = {
        'repo': repo, 'number': number, 'title': f'PR {number}', 'url': f'https://github.com/{repo}/pull/{number}',
        'is_draft': False, 'review_decision': 'APPROVED', 'merge_state_status': 'CLEAN', 'conflict': 'no',
        'checks': 'SUCCESS', 'priority': 'P4-merge', 'head_sha': head(number), 'updated_at': '2026-12-09T00:00:00Z',
    }
    value.update(changes)
    return value


def write_record(root, repo, number, sha, *, name=None, extra=''):
    path = Path(root) / (name or repo.rsplit('/', 1)[-1]) / 'reviews' / f'pr-{number}.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'---\nrepo: {repo.rsplit("/", 1)[-1]}\npr: {number}\nhead_sha: {sha}\n---\n{extra}', encoding='utf-8')


def blockers_of(self_review='current', waiting=False, **changes):
    value = {'is_draft': False, 'conflict': 'no', 'checks': 'SUCCESS', 'review_decision': 'APPROVED', 'priority': 'P4-merge', 'merge_state_status': 'CLEAN'}
    value.update(changes)
    return pr_blockers(value, self_review, waiting)


class TempCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        self.db = self.dir / 'cue.sqlite3'
        self.records = self.dir / 'records'
        self.records.mkdir()

    def snapshot(self, prs, **fields):
        value = {'version': 1, 'fetched_at': NOW, 'me': 'nekottyo', 'complete': True, 'prs': prs}
        value.update(fields)
        pr_snapshot_path(self.db).write_text(json.dumps(value), encoding='utf-8')

    def data(self, decisions=(), **options):
        return pr_status_data(self.db, list(decisions), now=NOW + 60, records_root=self.records, **options)


class ReviewRecordTests(TempCase):
    def test_only_frontmatter_head_is_used(self):
        write_record(self.records, 'o/cue', 1, 'a' * 40, extra='rounds:\n  - round: 1\n    head_sha: bbbb\n')
        self.assertEqual(review_record_head('o/cue', 1, self.records), 'a' * 40)

    def test_repo_or_pr_mismatch_is_none(self):
        write_record(self.records, 'o/cue', 1, 'a' * 40)
        self.assertIsNone(review_record_head('o/cue', 2, self.records))
        path = self.records / 'cue' / 'reviews' / 'pr-3.md'
        path.write_text('---\nrepo: other\npr: 3\nhead_sha: aaaa\n---\n')
        self.assertIsNone(review_record_head('o/cue', 3, self.records))

    def test_missing_unclosed_or_legacy_frontmatter_is_none(self):
        path = self.records / 'cue' / 'reviews' / 'pr-1.md'
        path.parent.mkdir(parents=True)
        for text in ('# 旧記録\nhead_sha: aaaa\n', '---\nrepo: cue\npr: 1\nhead_sha: aaaa\n'):
            path.write_text(text)
            self.assertIsNone(review_record_head('o/cue', 1, self.records))
        self.assertIsNone(review_record_head('o/nothing', 1, self.records))

    def test_repo_name_cannot_leave_the_records_root(self):
        write_record(self.records, 'o/cue', 1, 'a' * 40)
        for repo in ('o/../cue', 'o/..', 'o/a b'):
            self.assertIsNone(review_record_head(repo, 1, self.records / 'x'))
        self.assertIsNone(review_record_head('o/../records', 1, self.records / 'cue'))


class BlockerTests(unittest.TestCase):
    def test_all_clear_is_mergeable(self):
        self.assertEqual(blockers_of(), [])

    def test_each_blocker(self):
        cases = [
            (dict(is_draft=True), 'draft'),
            (dict(conflict='yes'), 'conflict'),
            (dict(checks='FAILURE'), 'CI 失敗'),
            (dict(checks='ERROR'), 'CI 失敗'),
            (dict(checks='PENDING'), 'CI 実行中'),
            (dict(review_decision='CHANGES_REQUESTED', priority='P1-changes'), 'CHANGES_REQUESTED'),
            (dict(review_decision='CHANGES_REQUESTED', priority='P4-rereview'), '再 review 待ち'),
            (dict(priority='P2-comment'), '未対応レビュー'),
            (dict(priority='P3-nit'), '未対応レビュー'),
            (dict(review_decision='REVIEW_REQUIRED', priority='P4-wait'), 'review 待ち'),
            (dict(self_review='stale'), 'self review が古い'),
            (dict(self_review='none'), 'self review 記録なし'),
            (dict(waiting=True), 'Cue の未回答判断'),
        ]
        for changes, expected in cases:
            with self.subTest(changes=changes):
                self.assertIn(expected, blockers_of(**changes))

    def test_unknown_self_review_does_not_block(self):
        self.assertEqual(blockers_of('unknown'), [])

    def test_out_of_contract_values_block_merge(self):
        cases = [(dict(conflict='unknown'), 'conflict 不明'), (dict(conflict='maybe'), 'conflict 不明'),
                 (dict(checks='WEIRD'), 'CI 不明'), (dict(checks=''), 'CI 不明'),
                 (dict(review_decision='WEIRD'), 'review 状態不明'), (dict(review_decision=''), 'review 状態不明')]
        for changes, expected in cases:
            with self.subTest(changes=changes):
                self.assertEqual(blockers_of(**changes), [expected])
        for checks in ('SUCCESS', 'NONE'):
            for decision in ('APPROVED', 'NONE'):
                self.assertEqual(blockers_of(checks=checks, review_decision=decision), [])

    def test_merge_state_raw_value_only_when_nothing_else_explains_it(self):
        self.assertEqual(blockers_of(merge_state_status='BLOCKED'), ['mergeStateStatus BLOCKED'])
        self.assertEqual(blockers_of(merge_state_status='BEHIND'), ['mergeStateStatus BEHIND'])
        self.assertEqual(blockers_of(merge_state_status='BLOCKED', checks='FAILURE'), ['CI 失敗'])
        for state in ('CLEAN', 'HAS_HOOKS', 'UNSTABLE'):
            self.assertEqual(blockers_of(merge_state_status=state), [])

    def test_unknown_priority_blocks_merge(self):
        for value in ('P9-new', '', 'p4-merge'):
            with self.subTest(priority=value):
                self.assertEqual(blockers_of(priority=value), ['priority 不明'])

    def test_draft_does_not_also_report_review_state(self):
        self.assertEqual(blockers_of(is_draft=True, review_decision='CHANGES_REQUESTED', priority='P5-draft'), ['draft'])


class StatusDataTests(TempCase):
    def test_missing_broken_and_wrong_version_snapshot(self):
        self.assertFalse(self.data()['available'])
        self.assertIn('まだありません', self.data()['reason'])
        pr_snapshot_path(self.db).write_text('{broken')
        self.assertIn('読めません', self.data()['reason'])
        for value in ({'version': 2, 'fetched_at': NOW, 'prs': []}, {'version': 1, 'fetched_at': 'x', 'prs': []}, {'version': 1, 'fetched_at': NOW, 'prs': {}}):
            pr_snapshot_path(self.db).write_text(json.dumps(value))
            self.assertIn('形式', self.data()['reason'])
        pr_snapshot_path(self.db).write_text('[]')
        self.assertFalse(self.data()['available'])

    def test_malformed_items_are_dropped(self):
        bad = [
            pr(2, title=5), pr(3, is_draft='no'), {**pr(4), 'number': True}, {**pr(5), 'number': '5'}, 'text', None,
            pr(6, url='https://github.com/nekottyo/cue/pull/7'), pr(7, url='https://github.com/other/cue/pull/7'),
            pr(8, url='https://example.com/nekottyo/cue/pull/8'), {k: v for k, v in pr(9).items() if k != 'checks'},
        ]
        self.snapshot([pr(1), *bad])
        data = self.data()
        self.assertEqual([row['number'] for group in data['groups'] for row in group['prs']], [1])

    def test_groups_by_repo_and_numbers_ascend(self):
        self.snapshot([pr(5), pr(2, repo='assuredjp/x'), pr(3), pr(1, repo='assuredjp/x')])
        groups = self.data()['groups']
        self.assertEqual([(g['repo'], [r['number'] for r in g['prs']]) for g in groups], [('assuredjp/x', [1, 2]), ('nekottyo/cue', [3, 5])])

    def test_invalid_head_sha_becomes_unknown_and_control_chars_leave_titles(self):
        self.snapshot([pr(1, head_sha='xyz', title='a\x1b[31mb')])
        row = self.data()['groups'][0]['prs'][0]
        self.assertIsNone(row['head_sha'])
        self.assertEqual(row['self_review'], 'unknown')
        self.assertNotIn('\x1b', row['title'])

    def test_title_drops_c1_bidi_and_lone_surrogates(self):
        self.snapshot([pr(1, title='a\x85b' + chr(0x202e) + 'c' + chr(0xd800) + 'd')])
        self.assertEqual(self.data()['groups'][0]['prs'][0]['title'], 'a b c d')
        json.dumps(self.data(), ensure_ascii=False).encode('utf-8')

    def test_hostile_snapshots_do_not_raise(self):
        for text in ('{"version":1,"fetched_at":' + '9' * 30 + ',"prs":[]}', '{"version":1,"fetched_at":-9999999999999,"prs":[]}',
                     '[' * 100000, '{"version":1,"fetched_at":' + str(NOW) + ',"prs":[' + '[' * 100000 + ']}'):
            with self.subTest(text=text[:40]):
                pr_snapshot_path(self.db).write_text(text)
                data = self.data()
                self.assertFalse(data['available'])
                self.assertEqual(data['groups'], [])

    def test_record_repo_may_be_owner_name_and_head_may_be_short(self):
        path = self.records / 'cue' / 'reviews' / 'pr-1.md'
        path.parent.mkdir(parents=True)
        path.write_text(f'---\nrepo: nekottyo/cue\npr: 1\nhead_sha: {head(1)[:7]}\n---\n', encoding='utf-8')
        write_record(self.records, 'nekottyo/cue', 2, head(2)[:6])
        self.snapshot([pr(1), pr(2)])
        rows = {row['number']: row for row in self.data()['groups'][0]['prs']}
        self.assertEqual((rows[1]['self_review'], rows[2]['self_review']), ('current', 'stale'))

    def test_self_review_states(self):
        write_record(self.records, 'nekottyo/cue', 1, head(1))
        write_record(self.records, 'nekottyo/cue', 2, 'f' * 40)
        self.snapshot([pr(1), pr(2), pr(3), pr(4, head_sha=None)])
        rows = {row['number']: row for row in self.data()['groups'][0]['prs']}
        self.assertEqual([rows[n]['self_review'] for n in (1, 2, 3, 4)], ['current', 'stale', 'none', 'unknown'])
        self.assertTrue(rows[1]['mergeable'])
        self.assertFalse(rows[2]['mergeable'])

    def test_future_fetched_at_beyond_skew_is_stale(self):
        self.snapshot([pr(1)])
        self.assertFalse(pr_status_data(self.db, [], now=NOW - 300, records_root=self.records)['stale'])
        self.assertTrue(pr_status_data(self.db, [], now=NOW - 301, records_root=self.records)['stale'])

    def test_stale_and_incomplete(self):
        self.snapshot([pr(1)], complete=False)
        data = pr_status_data(self.db, [], now=NOW + 901, records_root=self.records)
        self.assertTrue(data['stale'])
        self.assertFalse(data['complete'])
        self.assertEqual(data['age_seconds'], 901)
        fresh = pr_status_data(self.db, [], now=NOW + 900, records_root=self.records)
        self.assertFalse(fresh['stale'])

    def test_unanswered_decision_linking_the_pr_blocks_but_answered_does_not(self):
        store = Store(self.db)
        link = {'url': 'https://github.com/nekottyo/cue/pull/1', 'label': 'PR', 'kind': 'pr'}
        waiting = store.add(request_payload(links=[link]))
        write_record(self.records, 'nekottyo/cue', 1, head(1))
        self.snapshot([pr(1)])
        self.assertIn('Cue の未回答判断', self.data(store.list())['groups'][0]['prs'][0]['blockers'])
        store.answer(waiting['id'], {'choice': 'minimal', 'memo': ''})
        self.assertEqual(self.data(store.list())['groups'][0]['prs'][0]['blockers'], [])


    def test_link_url_case_difference_still_blocks(self):
        store = Store(self.db)
        link = {'url': 'https://GitHub.com/Nekottyo/Cue/pull/1/files#x', 'label': 'PR', 'kind': 'pr'}
        store.add(request_payload(links=[link]))
        write_record(self.records, 'nekottyo/cue', 1, head(1))
        self.snapshot([pr(1)])
        self.assertIn('Cue の未回答判断', self.data(store.list())['groups'][0]['prs'][0]['blockers'])


class ReadOnlyTests(TempCase):
    def dump(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            return list(connection.iterdump())

    def setUp(self):
        super().setUp()
        store = Store(self.db)
        store.add(request_payload())
        write_record(self.records, 'nekottyo/cue', 1, head(1))
        self.snapshot([pr(1), pr(2)])
        self.before = self.dump()
        self.env = {**isolated_env(self.dir), 'CUE_REVIEW_RECORDS': str(self.records)}

    def cli(self, *arguments):
        return subprocess.run([sys.executable, '-B', str(ROOT / 'app.py'), '--db', str(self.db), 'pr-status', *arguments], capture_output=True, text=True, timeout=15, env=self.env)

    def test_cli_text_and_json_do_not_write_the_db(self):
        text = self.cli()
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn('#1 PR 1', text.stdout)
        self.assertIn('merge 可', text.stdout)
        data = json.loads(self.cli('--json').stdout)
        self.assertEqual([row['mergeable'] for row in data['groups'][0]['prs']], [True, False])
        self.assertEqual(self.dump(), self.before)

    def test_cli_without_snapshot_explains_it(self):
        pr_snapshot_path(self.db).unlink()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('まだありません', result.stdout)

    def test_main_in_process(self):
        out = io.StringIO()
        with patch.dict(os.environ, {'CUE_REVIEW_RECORDS': str(self.records)}), contextlib.redirect_stdout(out):
            self.assertEqual(main(['--db', str(self.db), 'pr-status', '--json']), 0)
        self.assertTrue(json.loads(out.getvalue())['available'])
        self.assertEqual(self.dump(), self.before)


def stub_run_inbox(directory, *, active='run-1', fail=''):
    """引数を 1 行ずつ記録するだけの run-inbox。fail に 'active' / 'send' を入れるとその呼び出しだけ失敗する。"""
    log = Path(directory) / 'calls.log'
    script = Path(directory) / 'run-inbox.sh'
    script.write_text(f'''#!/bin/sh
{{ printf 'PANE=%s' "$HERDR_PANE_ID"; for a in "$@"; do printf '|%s' "$a"; done; printf '\\n'; }} >> {log}
[ "$1" = "{fail}" ] && {{ echo boom >&2; exit 3; }}
[ "$1" = active ] && echo {active}
exit 0
''')
    script.chmod(0o755)
    return str(script), log


class RequestMergeTests(TempCase):
    URL = 'https://github.com/nekottyo/cue/pull/7'

    def test_active_then_send_with_adr375_for_nekottyo(self):
        binary, log = stub_run_inbox(self.dir)
        self.assertEqual(request_merge(self.URL, head(7), run_inbox_bin=binary), 'run-1')
        first, second = log.read_text().splitlines()
        self.assertEqual(first, 'PANE=|active')
        self.assertTrue(second.startswith('PANE=|send|--run|run-1|[info] merge-request: ' + self.URL + ' head=' + head(7)), second)
        self.assertIn('ADR-375', second)

    def test_other_owner_waits_for_a_human(self):
        binary, log = stub_run_inbox(self.dir)
        request_merge('https://github.com/assuredjp/x/pull/1', head(1), run_inbox_bin=binary)
        self.assertIn('人の merge 待ち', log.read_text().splitlines()[1])
        self.assertNotIn('ADR-375', log.read_text().splitlines()[1])

    def test_invalid_url_or_head_never_calls_run_inbox(self):
        binary, log = stub_run_inbox(self.dir)
        for url, sha in [('https://example.com/a/b/pull/1', head(1)), (self.URL + '/files', head(1)), (None, head(1)), (self.URL, 'abc'), (self.URL, None), (self.URL, 'A' * 40)]:
            with self.subTest(url=url, sha=sha), self.assertRaises(AppError):
                request_merge(url, sha, run_inbox_bin=binary)
        self.assertFalse(log.exists())

    def test_failures_become_app_errors(self):
        for fail in ('active', 'send'):
            with self.subTest(fail=fail):
                binary, log = stub_run_inbox(self.dir, fail=fail)
                log.unlink(missing_ok=True)
                with self.assertRaises(AppError):
                    request_merge(self.URL, head(7), run_inbox_bin=binary)
                self.assertEqual(len(log.read_text().splitlines()), 1 if fail == 'active' else 2)
        binary, _ = stub_run_inbox(self.dir, active='')
        with self.assertRaises(AppError):
            request_merge(self.URL, head(7), run_inbox_bin=binary)

    def test_herdr_pane_id_is_not_passed_down(self):
        binary, log = stub_run_inbox(self.dir)
        with patch.dict(os.environ, {'HERDR_PANE_ID': 'wX:p9'}):
            request_merge(self.URL, head(7), run_inbox_bin=binary)
        self.assertTrue(all(line.startswith('PANE=|') for line in log.read_text().splitlines()))


class HTTPTests(TempCase):
    def setUp(self):
        super().setUp()
        self.binary, self.log = stub_run_inbox(self.dir)
        patcher = patch.dict(os.environ, {'CUE_REVIEW_RECORDS': str(self.records), 'CUE_RUN_INBOX_BIN': self.binary})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = make_server(self.db, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        write_record(self.records, 'nekottyo/cue', 1, head(1))
        self.snapshot([pr(1), pr(2)])

    def snapshot(self, prs, **fields):
        # POST の stale 判定は実時計を使うので、既定の fetched_at も実時計にする
        fields.setdefault('fetched_at', int(time.time()))
        super().snapshot(prs, **fields)

    def request(self, method, path, payload=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=5)
        try:
            body = json.dumps(payload).encode() if payload is not None else None
            connection.request(method, path, body=body, headers={'Content-Type': 'application/json'} if body else {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def dump(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            return list(connection.iterdump())

    def test_get_returns_derived_rows_without_writing(self):
        before = self.dump()
        status, data = self.request('GET', '/api/pr-status')
        self.assertEqual(status, 200)
        rows = data['groups'][0]['prs']
        self.assertEqual([(row['number'], row['mergeable']) for row in rows], [(1, True), (2, False)])
        self.assertEqual(self.dump(), before)
        self.assertFalse(self.log.exists())

    def test_get_without_snapshot_is_unavailable_not_an_error(self):
        pr_snapshot_path(self.db).unlink()
        status, data = self.request('GET', '/api/pr-status')
        self.assertEqual((status, data['available']), (200, False))

    def test_merge_request_sends_one_message_for_a_mergeable_current_head(self):
        status, data = self.request('POST', '/api/pr-merge-request', {'url': pr(1)['url'], 'head_sha': head(1)})
        self.assertEqual((status, data), (200, {'run_id': 'run-1'}))
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_merge_request_bad_format_is_400_and_stale_is_409(self):
        for payload in ({'url': 'https://example.com/x', 'head_sha': head(1)}, {'url': pr(1)['url'], 'head_sha': 'abc'}, {'url': 5, 'head_sha': head(1)}):
            with self.subTest(payload=payload):
                self.assertEqual(self.request('POST', '/api/pr-merge-request', payload)[0], 400)
        ok = {'url': pr(1)['url'], 'head_sha': head(1)}
        self.snapshot([pr(1)], fetched_at=int(time.time()) - 901)
        self.assertEqual(self.request('POST', '/api/pr-merge-request', ok)[0], 409)
        self.assertFalse(self.log.exists())
        self.snapshot([pr(1)], fetched_at=int(time.time()))
        self.assertEqual(self.request('POST', '/api/pr-merge-request', ok)[0], 200)
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_merge_request_is_rechecked_against_the_snapshot(self):
        for payload in ({'url': pr(2)['url'], 'head_sha': head(2)}, {'url': pr(1)['url'], 'head_sha': head(9)}, {'url': pr(3)['url'], 'head_sha': head(3)}):
            with self.subTest(payload=payload):
                self.assertEqual(self.request('POST', '/api/pr-merge-request', payload)[0], 409)
        self.assertEqual(self.request('POST', '/api/pr-merge-request', {'url': pr(1)['url']})[0], 400)
        self.assertFalse(self.log.exists())
        # 対照: 同じ snapshot で正しい依頼は通る (上の 409 が stale 起因ではない)
        self.assertEqual(self.request('POST', '/api/pr-merge-request', {'url': pr(1)['url'], 'head_sha': head(1)})[0], 200)

    def test_merge_request_is_refused_for_a_future_snapshot(self):
        self.snapshot([pr(1)], fetched_at=int(time.time()) + 3600)
        self.assertEqual(self.request('POST', '/api/pr-merge-request', {'url': pr(1)['url'], 'head_sha': head(1)})[0], 409)
        self.assertFalse(self.log.exists())


class TuiTests(TempCase):
    def setUp(self):
        super().setUp()
        self.store = Store(self.db)
        write_record(self.records, 'nekottyo/cue', 1, head(1))
        write_record(self.records, 'assuredjp/x', 3, head(3))
        self.snapshot([pr(1), pr(2), pr(3, repo='assuredjp/x')])
        # 既存の選択操作の検証は nekottyo 系も開いた状態で行う (畳む挙動は CollapseTests)
        patcher = patch.dict(os.environ, {'CUE_PR_COLLAPSED_OWNERS': ''})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.requests = []
        self.desk = Desk(self.store, pr_status=lambda: self.data(), merge_request=self.merge)
        self.failure = None

    def merge(self, url, sha):
        if self.failure:
            raise self.failure
        self.requests.append((url, sha))
        return 'run-9'

    def key(self, *keys):
        for key in keys:
            handle_key(self.desk, key)

    def test_g_lists_rows_and_arrows_select(self):
        self.key('g')
        self.assertEqual(self.desk.mode, 'prs')
        self.assertEqual(self.desk.pr_url, 'group:assuredjp/x')
        self.key('j')
        self.assertEqual(self.desk.pr_url, pr(3, repo='assuredjp/x')['url'])
        lines, selected = pr_lines(self.desk)
        self.assertIn('3 件', lines[0][0])
        self.assertIn('merge 可 2 件', lines[0][0])
        text = '\n'.join(value for value, _ in lines)
        self.assertRegex(text, r'> ✓ +#3  merge 可')
        self.key(curses.KEY_DOWN, curses.KEY_DOWN)
        self.assertEqual(self.desk.pr_url, pr(1)['url'])
        self.key('j', 'j', 'j')
        self.assertEqual(self.desk.pr_url, pr(2)['url'])
        self.key(curses.KEY_UP, 'k', 'k')
        self.assertEqual(self.desk.pr_url, pr(3, repo='assuredjp/x')['url'])

    def test_enter_and_o_open_the_selected_url(self):
        self.key('g', 'j', 'j', 'j')
        for key in ('\n', 'o'):
            with patch('cue_tui.webbrowser.open', return_value=True) as opened:
                self.key(key)
            opened.assert_called_once_with(pr(1)['url'])
        self.assertEqual(self.desk.pr_message, 'ブラウザで開きました')

    def test_merge_refused_when_blocked_keeps_the_mode(self):
        self.key('g', 'j', 'j', 'j', 'j', 'M')
        self.assertEqual(self.desk.mode, 'prs')
        self.assertIn('止めているもの', self.desk.pr_message)
        self.assertIn('self review 記録なし', self.desk.pr_message)
        self.assertEqual(self.requests, [])

    def test_merge_confirm_sends_once_and_marks_requested(self):
        self.key('g', 'j', 'j', 'j', 'M')
        self.assertEqual(self.desk.mode, 'merge')
        self.assertEqual(self.requests, [])
        self.key('y')
        self.assertEqual(self.requests, [(pr(1)['url'], head(1))])
        self.assertEqual(self.desk.mode, 'prs')
        self.assertIn('run-9', self.desk.pr_message)
        self.assertIn('窓口が条件を確かめて', self.desk.pr_message)
        self.assertIn('[merge 依頼済み]', '\n'.join(value for value, _ in pr_lines(self.desk)[0]))
        self.key('M')
        self.assertEqual(self.desk.mode, 'prs')
        self.assertEqual(self.desk.pr_message, 'この head の merge は依頼済みです')
        self.assertEqual(len(self.requests), 1)

    def test_merge_is_refused_when_the_row_changed_after_confirm(self):
        self.key('g', 'j', 'j', 'j', 'M')
        self.snapshot([pr(1, head_sha=head(9)), pr(2), pr(3, repo='assuredjp/x')])
        self.key('y')
        self.assertEqual((self.desk.mode, self.requests), ('prs', []))
        self.assertIn('merge 可の状態ではありません', self.desk.pr_message)

    def test_merge_is_refused_when_the_snapshot_went_stale(self):
        self.key('g', 'j', 'j', 'j', 'M')
        self.desk.pr_status = lambda: pr_status_data(self.db, [], now=NOW + 901, records_root=self.records)
        self.key('y')
        self.assertEqual(self.requests, [])
        self.assertIn('古くなっています', self.desk.pr_message)

    def test_any_other_key_cancels_the_confirmation(self):
        self.key('g', 'j', 'j', 'j', 'M', 'n')
        self.assertEqual((self.desk.mode, self.requests), ('prs', []))
        self.key('M', '\n')
        self.assertEqual((self.desk.mode, self.requests), ('prs', []))

    def test_merge_request_failure_is_shown_not_raised(self):
        self.failure = AppError(502, '窓口の run を特定できません')
        self.key('g', 'j', 'j', 'j', 'M', 'y')
        self.assertEqual(self.desk.mode, 'prs')
        self.assertIn('窓口の run を特定できません', self.desk.pr_message)
        self.assertEqual(self.desk.merge_requested, set())

    def test_unavailable_status_shows_the_reason(self):
        pr_snapshot_path(self.db).unlink()
        self.key('g')
        lines, selected = pr_lines(self.desk)
        self.assertEqual((len(lines), selected), (1, None))
        self.assertIn('まだありません', lines[0][0])
        self.key('j', '\n', 'M')
        self.assertEqual(self.desk.mode, 'prs')

    def test_loader_exception_is_kept_as_reason(self):
        def broken():
            raise OSError('disk')
        self.desk.pr_status = broken
        self.key('g')
        self.assertFalse(self.desk.prs['available'])
        self.assertIn('disk', pr_lines(self.desk)[0][0][0])

    def test_back_keys_and_esc(self):
        for key in ('b', 'q', '?'):
            self.key('g', key)
            self.assertIsNone(self.desk.mode)
        self.key('g')
        self.assertFalse(handle_key(self.desk, '\x1b'))

    def test_r_reloads_and_selection_survives_when_the_row_remains(self):
        self.key('g', 'j', 'j', 'j')
        self.snapshot([pr(1), pr(3, repo='assuredjp/x')])
        self.key('r')
        self.assertEqual(self.desk.pr_url, pr(1)['url'])
        self.snapshot([pr(3, repo='assuredjp/x')])
        self.key('r')
        self.assertEqual(self.desk.pr_url, 'group:assuredjp/x')

    def test_help_and_footer_mention_g(self):
        screen = Screen(24, 100)
        drawn(screen, self.desk)
        self.assertTrue(any('g 自分の PR' in line for line in screen.output))
        self.key('?')
        drawn(screen, self.desk)
        self.assertTrue(any(line.startswith('g: 自分の PR 一覧') for line in screen.output))

    def test_draw_on_prs_merge_and_small_terminals(self):
        self.key('g', 'j', 'j', 'j')
        for rows, columns in ((24, 80), (10, 32), (9, 31), (5, 20), (40, 200)):
            drawn(Screen(rows, columns), self.desk)
        screen = Screen(24, 100)
        self.key('M')
        drawn(screen, self.desk)
        self.assertTrue(any('の merge を窓口へ依頼しますか？' in line and '#1 PR 1' in line for line in screen.output))
        drawn(Screen(10, 32), self.desk)

    def test_scroll_follows_the_selection(self):
        self.snapshot([pr(number) for number in range(1, 30)])
        self.key('g')
        for _ in range(26):
            self.key('j')
        screen = Screen(12, 80)
        drawn(screen, self.desk)
        self.assertGreater(self.desk.pr_scroll, 0)
        self.assertTrue(re.search(r'> [~✓✗] +#26\b', ''.join(screen.output)))


class ReadableTableTests(TempCase):
    STYLES = {'blocked': 4 << 8, 'wait': 8 << 8, 'ready': 16 << 8}

    def setUp(self):
        super().setUp()
        write_record(self.records, 'nekottyo/cue', 5, head(5))
        self.snapshot([
            pr(5),
            pr(25480, title='複製データの照合手順を追加する' * 3, conflict='yes', review_decision='CHANGES_REQUESTED', priority='P1-changes'),
            pr(7, is_draft=True, checks='FAILURE', conflict='yes'),
            pr(9, checks='PENDING'),
        ])
        patcher = patch.dict(os.environ, {'CUE_PR_COLLAPSED_OWNERS': ''})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.desk = Desk(Store(self.db), pr_status=lambda: self.data())
        self.desk.pr_styles = dict(self.STYLES)
        handle_key(self.desk, 'g')

    def rows(self, columns=100):
        return [(value, attribute) for value, attribute in pr_lines(self.desk, columns)[0] if isinstance(attribute, list)]

    def test_columns_line_up_by_display_width(self):
        for columns in (100, 60):
            rows = self.rows(columns)
            self.assertTrue(rows)
            self.assertEqual(len({sum(width(text) for text, _ in segments[:-1]) for _, segments in rows}), 1)
            self.assertTrue(all(width(value) <= columns for value, _ in rows))

    def test_only_abnormal_cells_get_a_style(self):
        cells = {re.search(r'#\d+', value).group(): {text.strip(): style for text, style in segments} for value, segments in self.rows()}
        ready, blocked, wait = self.STYLES['ready'], self.STYLES['blocked'], self.STYLES['wait']
        self.assertEqual((cells['#5']['merge 可'], cells['#5']['✓']), (ready, ready))
        for key in ('conflict', '/ CHANGES_REQUESTED', '✗'):
            self.assertEqual(cells['#25480'][key], blocked)
        self.assertTrue(all(style == 0 for text, style in cells['#25480'].items() if text.startswith(('#', '複製'))))
        for key in ('CI 実行中', '~'):
            self.assertEqual(cells['#9'][key], wait)

    def test_symbols_keep_meaning_without_color(self):
        self.desk.pr_styles = {}
        text = '\n'.join(value for value, _ in pr_lines(self.desk, 60)[0])
        for symbol in (r'✗ +#7\b', r'✓ +#5\b', r'~ +#9\b'):
            self.assertRegex(text, symbol)

    def test_requested_mark_stays_readable_on_a_narrow_screen(self):
        row = self.desk.selected_pr() or self.desk.pr_rows()[0]
        self.desk.merge_requested.add((row['url'], row['head_sha']))
        self.assertIn('[merge 依頼済み]', '\n'.join(value for value, _ in self.rows(100)))
        self.assertIn('[依頼]', '\n'.join(value for value, _ in self.rows(28)))

    def test_selected_row_keeps_its_cell_colors(self):
        class Recorder(Screen):
            def addstr(self, row, column, value, attribute):
                super().addstr(row, column, value, attribute)
                self.cells.append((value, attribute))
        while self.desk.selected_pr() is None or self.desk.selected_pr()['number'] != 25480:
            handle_key(self.desk, 'j')
        screen = Recorder(24, 100)
        screen.cells = []
        drawn(screen, self.desk)
        by_text = dict(screen.cells)
        self.assertEqual(by_text['conflict'], self.STYLES['blocked'] | curses.A_REVERSE | curses.A_BOLD)

    def test_long_blockers_wrap_to_two_footer_rows_on_a_narrow_screen(self):
        self.snapshot([pr(7, checks='FAILURE', conflict='yes', review_decision='CHANGES_REQUESTED', priority='P1-changes')])
        handle_key(self.desk, 'r')
        handle_key(self.desk, 'j')
        screen = Screen(24, 60)
        drawn(screen, self.desk)
        output = ''.join(screen.output)
        self.assertIn('止めているもの: conflict', output)
        self.assertIn('CHANGES_REQUESTED', output)
        self.assertIn('self review 記録なし', output)

    def test_every_group_heading_shows_its_counts_even_when_open(self):
        text = '\n'.join(value for value, _ in pr_lines(self.desk, 100)[0])
        self.assertIn('▾ nekottyo/cue (4 件 / merge 可 1 / ブロッカーあり 3)', text)

    def test_footer_shows_the_selected_rows_full_blockers_and_title(self):
        for _ in range(4):
            handle_key(self.desk, 'j')
        self.assertEqual(self.desk.selected_pr()['number'], 25480)
        screen = Screen(24, 100)
        drawn(screen, self.desk)
        output = '\n'.join(screen.output)
        self.assertIn('止めているもの: conflict / CHANGES_REQUESTED', output)
        self.assertIn('#25480 複製データの照合手順を追加する', output)


class CollapsedDataTests(TempCase):
    def setUp(self):
        super().setUp()
        self.snapshot([pr(1), pr(2), pr(3, repo='nekottyo-orgs/y'), pr(4, repo='assuredjp/x'), pr(5, repo='assuredjp/x')])
        write_record(self.records, 'nekottyo/cue', 1, head(1))
        write_record(self.records, 'assuredjp/x', 4, head(4))

    def groups(self, env=None):
        with patch.dict(os.environ):
            os.environ.pop('CUE_PR_COLLAPSED_OWNERS', None)
            if env is not None:
                os.environ['CUE_PR_COLLAPSED_OWNERS'] = env
            return {group['repo']: group for group in self.data()['groups']}

    def test_default_collapses_nekottyo_owners_with_counts(self):
        groups = self.groups()
        self.assertEqual({repo: group['collapsed'] for repo, group in groups.items()},
                         {'assuredjp/x': False, 'nekottyo-orgs/y': True, 'nekottyo/cue': True})
        self.assertEqual((groups['nekottyo/cue']['total'], groups['nekottyo/cue']['mergeable']), (2, 1))
        self.assertEqual((groups['assuredjp/x']['total'], groups['assuredjp/x']['mergeable']), (2, 1))
        self.assertEqual((groups['nekottyo-orgs/y']['total'], groups['nekottyo-orgs/y']['mergeable']), (1, 0))

    def test_env_replaces_the_default_and_empty_collapses_nothing(self):
        self.assertEqual({repo for repo, group in self.groups('assuredjp').items() if group['collapsed']}, {'assuredjp/x'})
        self.assertEqual({repo for repo, group in self.groups(' nekottyo , assuredjp ').items() if group['collapsed']}, {'nekottyo/cue', 'assuredjp/x'})
        self.assertFalse(any(group['collapsed'] for group in self.groups('').values()))


class CollapseTests(TempCase):
    def setUp(self):
        super().setUp()
        write_record(self.records, 'nekottyo/cue', 1, head(1))
        self.snapshot([pr(1), pr(2), pr(3, repo='assuredjp/x')])
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop('CUE_PR_COLLAPSED_OWNERS', None)
        self.desk = Desk(Store(self.db), pr_status=lambda: self.data())
        self.heading = 'group:nekottyo/cue'

    def key(self, *keys):
        for key in keys:
            handle_key(self.desk, key)

    def text(self):
        return '\n'.join(value for value, _ in pr_lines(self.desk)[0])

    def test_collapsed_prs_are_not_selectable_but_the_heading_is(self):
        self.key('g', 'j', 'j', 'j', 'j')
        self.assertEqual(self.desk.pr_url, self.heading)
        self.assertNotIn(pr(1)['url'], self.desk.pr_keys())
        self.assertNotIn('PR 1', self.text())

    def test_collapsed_heading_shows_counts_and_expanded_group_is_unchanged(self):
        self.key('g')
        text = self.text()
        self.assertIn('▸ nekottyo/cue (2 件 / merge 可 1 / ブロッカーあり 1)', text)
        self.assertIn('▾ assuredjp/x', text)
        self.assertIn('▾ assuredjp/x (1 件 / merge 可 0 / ブロッカーあり 1)', text)
        self.assertIn('PR 3', text)

    def test_enter_on_the_heading_toggles_without_opening_a_browser(self):
        self.key('g', 'j', 'j')
        with patch('cue_tui.webbrowser.open') as opened:
            self.key('\n')
            self.assertEqual(self.desk.pr_url, self.heading)
            self.assertIn('▾ nekottyo/cue', self.text())
            self.assertIn('PR 1', self.text())
            self.key('j')
            self.assertEqual(self.desk.pr_url, pr(1)['url'])
            self.key('k', '\n')
            self.assertNotIn('PR 1', self.text())
        opened.assert_not_called()

    def test_c_collapses_the_group_of_the_selected_pr_and_moves_to_its_heading(self):
        self.key('g', 'j')
        self.assertEqual(self.desk.pr_url, pr(3, repo='assuredjp/x')['url'])
        self.key('c')
        self.assertEqual(self.desk.pr_url, 'group:assuredjp/x')
        self.assertNotIn('PR 3', self.text())
        self.key('c')
        self.assertIn('PR 3', self.text())

    def test_r_keeps_the_manual_toggle(self):
        self.key('g', 'j', 'j', '\n', 'r')
        self.assertEqual(self.desk.pr_url, self.heading)
        self.assertIn('PR 1', self.text())
        self.key('r')
        self.assertIn('▾ nekottyo/cue', self.text())


if __name__ == '__main__':
    unittest.main()
