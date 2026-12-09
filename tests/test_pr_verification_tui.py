import curses
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from app import Store
from cue_tui import Desk, draw, handle_key, pr_lines
from test_tui import Screen

NOW = 1_800_000_000


def iso(seconds_ago):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).isoformat()


def env(state, summary='', **fields):
    return {'state': state, 'prs': [], 'summary': summary, 'run_urls': [], 'items': [], 'reason': '', **fields}


def entry(key, state, *, stg=None, prod=None, numbers=(1,), change=None, updated=30):
    return {'key': key, 'change': change, 'prs': [{'number': n, 'title': f'PR {n}', 'url': f'https://github.com/o/r/pull/{n}', 'repo': 'o/r'} for n in numbers],
            'stg': stg or env('unrecorded'), 'prod': prod or env('unrecorded'), 'state': state,
            'updated_at': iso(updated), 'merged_at': iso(3600)}


ENTRIES = [
    entry('o/r#1', 'failed', stg=env('failed', 'smoke 失敗'), numbers=(1,), updated=3 * 86400),
    entry('change:ABC', 'pending', stg=env('done', '済', run_urls=['https://github.com/o/r/actions/runs/9']),
          prod=env('pending', 'prod 反映待ち', items=[{'label': 'migration', 'result': 'todo'}]), numbers=(12, 34), change='ABC', updated=120),
    entry('o/r#5', 'settled', stg=env('none', reason='path filter 外'), numbers=(5,), updated=7200),
]


class VerificationTuiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.opened = []
        self.entries = ENTRIES
        self.desk = Desk(Store(Path(temp.name) / 'cue.sqlite3'), pr_status=self.status)
        self.desk.pr_now = lambda: NOW
        self.desk.open_url = lambda url: self.opened.append(url)

    def status(self):
        verification = {'entries': self.entries, 'pending': 1, 'settled': 1}
        return {'available': False, 'reason': 'snapshot がありません', 'groups': [], 'verification': verification}

    def text(self):
        return '\n'.join(value for value, _ in pr_lines(self.desk)[0])

    def key(self, *keys):
        for key in keys:
            handle_key(self.desk, key)

    def test_heading_counts_and_settled_rows_fold_by_default(self):
        self.key('g')
        text = self.text()
        self.assertIn('merge 後の確認: 要対応 2 件 (失敗 1 / 残作業 1) / 記録上は残作業なし 1 件', text)
        self.assertIn('失敗 PR 1  (PR: #1)', text)
        self.assertIn('残作業 ABC  (PR: #12 #34)', text)
        self.assertNotIn('PR 5', text)
        self.key('\n')
        self.assertIn('済 PR 5  (PR: #5)', self.text())
        self.assertIn('stg: 不要 path filter 外', self.text())

    def test_env_column_shows_its_pr_numbers(self):
        self.entries = [entry('change:X', 'pending', stg=env('done', '済', prs=['https://github.com/o/r/pull/10']),
                              prod=env('pending', '本番 diff', prs=['https://github.com/o/r/pull/11']), numbers=(10, 11), change='X')]
        self.key('g')
        self.assertIn('stg: 済 済 (#10)  | prod: 残作業 本番 diff (#11)', self.text())

    def test_row_shape_words_and_age(self):
        self.key('g', 'j', 'j')
        text = self.text()
        self.assertIn('更新 残作業 ABC', text)
        self.assertNotIn('更新 失敗', text)
        self.assertIn('stg: 済 済 github.com/o/r/actions/runs/9  | prod: 残作業 prod 反映待ち  記録 2 分前', text)
        self.assertIn('stg: 失敗 smoke 失敗  | prod: 記録なし  記録 3 日前', text)
        self.assertIn('    prod 残作業 migration', text)

    def test_summary_reason_and_all_run_urls_are_shown(self):
        self.entries = [entry('o/r#7', 'settled', stg=env('none', '対象外', reason='path filter 外', run_urls=['https://x.test/a', 'https://x.test/b']), numbers=(7,))]
        self.key('g', '\n')
        self.assertIn('stg: 不要 対象外 / path filter 外 x.test/a x.test/b', self.text())

    def test_narrow_width_splits_stg_and_prod_and_caps_items(self):
        items = [{'label': f'i{n}', 'result': 'todo'} for n in range(10)]
        self.entries = [entry('o/r#8', 'pending', stg=env('done', '済' * 30), prod=env('pending', '本番' * 20, items=items), numbers=(8,))]
        self.key('g', 'j')
        wide = [value for value, _ in pr_lines(self.desk, 300)[0]]
        narrow = [value for value, _ in pr_lines(self.desk, 40)[0]]
        self.assertEqual(len(narrow), len(wide) + 1)
        self.assertTrue(any(line.startswith('  prod: ') for line in narrow))
        text = '\n'.join(narrow)
        self.assertIn('他 2 件', text)
        self.assertNotIn('i8', text)

    def test_group_heading_match_is_exact(self):
        self.desk.prs = {'available': True, 'groups': [], 'verification': None}
        self.desk.pr_url = 'group:o/r'
        self.desk.toggle_pr_group = lambda: self.opened.append('toggled')
        self.desk.open_pr()
        self.assertEqual(self.opened, [])

    def test_items_only_for_selected_row(self):
        self.key('g')
        self.assertNotIn('migration', self.text())

    def test_enter_opens_first_pr_url_and_arrows_keep_working(self):
        self.key('g', curses.KEY_DOWN, curses.KEY_DOWN, '\n')
        self.assertEqual(self.opened, ['https://github.com/o/r/pull/12'])
        self.key('k', 'o')
        self.assertEqual(self.opened[-1], 'https://github.com/o/r/pull/1')

    def test_draws_without_pr_snapshot_and_without_entries_hides_block(self):
        self.key('g')
        screen = Screen(24, 100)
        with patch('cue_tui.curses.doupdate'):
            draw(screen, self.desk)
        self.assertIn('merge 後の確認', '\n'.join(screen.output))
        self.entries = []
        self.key('r')
        self.assertNotIn('merge 後の確認', self.text())
        self.assertEqual(self.desk.pr_url, None)


if __name__ == '__main__':
    unittest.main()
