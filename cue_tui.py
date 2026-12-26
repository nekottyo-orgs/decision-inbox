"""Cue の端末表示。保存と検証は注入された Store に任せる。"""
import curses
import json
import locale
import os
from datetime import datetime
from pathlib import Path
import shlex
import socket
import subprocess
import tempfile
import time
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import webbrowser

from app import LANES, AppError, decision_text, files_root as default_files_root, pr_status_data, request_merge

PRIORITIES = {'urgent': 'すぐ判断', 'normal': '通常', 'later': 'あとでよい'}
STATUSES = {'pending': '処理待ち', 'processing': '対応中', 'completed': '完了', 'blocked': '承認・条件待ち', 'failed': '失敗'}
FILTERS = ('all', 'urgent', 'normal', 'later')
HEADING_COLORS = {'context': 117, 'options': 183, 'recommendation': 151, 'stopped': 221}
# PR 画面の色。board の pair (1-4) と重ならないよう 5 から振る。赤 (要対応) / 黄 (待ち) / 緑 (merge 可)
PR_COLORS = {'blocked': 203, 'wait': 221, 'ready': 114}
# 赤にするのは今すぐ壊れているもの (conflict / CI 失敗 / 変更要求 / 未対応レビュー / 不明)。待ちと手順の未了は黄にして、赤を少数に保つ
PR_WAIT_BLOCKERS = frozenset({'draft', 'CI 実行中', 'review 待ち', '再 review 待ち', 'self review が古い', 'self review 記録なし', 'Cue の未回答判断'})
PR_MARKS = {'blocked': '✗', 'wait': '~', 'ready': '✓'}
BIDI = set('\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069')


def heading_styles():
    attributes = {name: curses.A_BOLD for name in HEADING_COLORS}
    try:
        if not curses.has_colors() or curses.COLORS < 256 or curses.COLOR_PAIRS <= len(HEADING_COLORS):
            return attributes
        curses.use_default_colors()
        for pair, (name, color) in enumerate(HEADING_COLORS.items(), 1):
            curses.init_pair(pair, color, -1)
            attributes[name] |= curses.color_pair(pair)
    except curses.error:
        return {name: curses.A_BOLD for name in HEADING_COLORS}
    return attributes


def pr_styles():
    # 色が使えない端末では太字に落とす。記号 (✗ ~ ✓) が色の代わりに状態を示す
    attributes = {name: curses.A_BOLD for name in PR_COLORS}
    try:
        if not curses.has_colors() or curses.COLORS < 256 or curses.COLOR_PAIRS <= len(HEADING_COLORS) + len(PR_COLORS):
            return attributes
        curses.use_default_colors()
        for pair, (name, color) in enumerate(PR_COLORS.items(), len(HEADING_COLORS) + 1):
            curses.init_pair(pair, color, -1)
            attributes[name] |= curses.color_pair(pair)
    except curses.error:
        return {name: curses.A_BOLD for name in PR_COLORS}
    return attributes


def safe_text(value):
    result = []
    for char in str(value):
        category = unicodedata.category(char)
        if char in BIDI or category == 'Cs':
            result.append(f'[U+{ord(char):04X}]')
        elif category == 'Cc' and char not in '\n\t':
            result.append(f'\\x{ord(char):02x}')
        else:
            result.append(char)
    return ''.join(result).expandtabs(4)


def cell_width(char):
    if unicodedata.combining(char) or unicodedata.category(char) in ('Mn', 'Me', 'Cf'):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ('F', 'W') else 1


def width(text):
    return sum(cell_width(char) for char in text)


def clip(text, limit):
    result, used = [], 0
    for char in safe_text(text).replace('\n', ' '):
        size = cell_width(char)
        if used + size > max(0, limit):
            break
        result.append(char)
        used += size
    return ''.join(result)


def wrap(text, columns):
    lines = []
    columns = max(1, columns)
    for paragraph in safe_text(text).split('\n'):
        line, used = [], 0
        for char in paragraph:
            size = cell_width(char)
            if line and used + size > columns:
                lines.append(''.join(line))
                line, used = [], 0
            if size <= columns:
                line.append(char)
                used += size
        lines.append(''.join(line))
    return lines


def http_url(value):
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
            return None
        if any(ord(char) <= 32 or ord(char) == 127 for char in value) or '\\' in value:
            return None
        parsed.port
        return value
    except (ValueError, TypeError):
        return None


def decision_url(base, identifier):
    if not base or not http_url(base):
        return None
    parsed = urlsplit(base)
    query = [(key, value) for key, value in parse_qsl(parsed.query) if key != 'decision']
    query.append(('decision', identifier))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path or '/', urlencode(query), parsed.fragment))


def edit_with_editor(memo):
    command = shlex.split(os.environ.get('VISUAL') or os.environ.get('EDITOR') or 'vi')
    if not command:
        raise ValueError('メモ用の editor が設定されていません')
    descriptor, filename = tempfile.mkstemp(prefix='cue-memo-', suffix='.txt')
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            output.write(memo)
        result = subprocess.run([*command, filename], check=False)
        if result.returncode:
            raise ValueError('メモの編集を中止しました。元の入力を保持しています')
        updated = Path(filename).read_text(encoding='utf-8')
        if '\x00' in updated or any(0xD800 <= ord(char) <= 0xDFFF for char in updated):
            raise ValueError('メモに保存できない文字があります。元の入力を保持しています')
        return updated
    finally:
        Path(filename).unlink(missing_ok=True)


def view_with_pager(content):
    # 本文は外部入力なので、端末の制御文字を safe_text で無害にしてから渡す
    command = shlex.split(os.environ.get('PAGER') or 'less') or ['less']
    subprocess.run(command, input=safe_text(content), text=True, check=False)


HERDR_DIR = Path.home() / '.config' / 'herdr'
EXTERNAL_TIMEOUT = 2


def herdr_sessions():
    """herdr の session 名と socket の組。default は herdr.sock 直下"""
    found = [('default', HERDR_DIR / 'herdr.sock')]
    found += [(path.parent.name, path) for path in sorted((HERDR_DIR / 'sessions').glob('*/herdr.sock'))]
    return [(name, path) for name, path in found if path.exists()]


def herdr_call(socket_path, method, params):
    """1 行の JSON を送り、1 行の JSON を受ける。接続できなければ OSError"""
    request = json.dumps({'id': 'cue', 'method': method, 'params': params}) + '\n'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(EXTERNAL_TIMEOUT)
        connection.connect(str(socket_path))
        connection.sendall(request.encode())
        data = b''
        while not data.endswith(b'\n'):
            chunk = connection.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data)


def run_text(argv):
    return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=EXTERNAL_TIMEOUT).stdout


def herdr_session_of(args):
    """herdr client の引数から session 名を返す。client でなければ None"""
    try:
        words = shlex.split(args)
    except ValueError:
        words = args.split()
    if not words or os.path.basename(words[0]) != 'herdr':
        return None
    rest, session, index = words[1:], 'default', 0
    while index < len(rest):
        if rest[index] == '--session' and index + 1 < len(rest):
            session, index = rest[index + 1], index + 2
        elif rest[index].startswith('--session='):
            session, index = rest[index].split('=', 1)[1], index + 1
        elif rest[index:index + 2] == ['session', 'attach'] and index + 2 < len(rest):
            session, index = rest[index + 2], index + 3
        else:
            # pane list などの CLI 呼び出しは client ではない
            return None
    return session


def tmux_clients(run=run_text):
    """herdr session 名 -> その client が動く tmux の pane_id。tmux が使えなければ None"""
    try:
        panes = run(['tmux', 'list-panes', '-a', '-F', '#{pane_id}\t#{pane_pid}'])
        table = run(['ps', '-A', '-o', 'pid=,ppid=,args='])
    except (OSError, subprocess.SubprocessError):
        return None
    commands, children = {}, {}
    for line in table.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            commands[parts[0]] = parts[2]
            children.setdefault(parts[1], []).append(parts[0])
    found = {}
    for line in panes.splitlines():
        tmux_pane, _, pid = line.partition('\t')
        # 子までしか見ない。herdr server は client の子として動くことがあり、子孫には
        # herdr の pane 内の全 process (別 session の client を含む) が入るため
        for candidate in [pid, *children.get(pid, [])]:
            session = herdr_session_of(commands.get(candidate, ''))
            if session is not None:
                found.setdefault(session, tmux_pane)
    return found


def focus_pane(pane, sessions=herdr_sessions, call=herdr_call, clients=None, run=run_text, own_socket=None):
    """担当 pane へ herdr の focus で移る。(成否, 画面に出す 1 行) を返す"""
    pane = (pane or '').strip()
    if not pane:
        return False, 'この task には担当 pane がありません'
    reached, hits = 0, []
    for name, path in sessions():
        try:
            response = call(path, 'pane.get', {'pane_id': pane})
        except (OSError, ValueError):
            continue
        reached += 1
        if 'result' in response:
            hits.append((name, path))
    if not reached:
        return False, 'herdr に接続できないため移れません'
    if not hits:
        return False, f'担当 pane {pane} は herdr にもうありません'
    if len(hits) > 1:
        return False, f"担当 pane {pane} が複数の session ({', '.join(name for name, _ in hits)}) にあるため移れません"
    session, path = hits[0]
    if own_socket is None:
        own_socket = os.environ.get('HERDR_SOCKET_PATH', '')
    try:
        same = bool(own_socket) and Path(own_socket).resolve() == Path(path).resolve()
    except OSError:
        same = False
    tmux_pane, note = None, ''
    if not same:
        mapping = clients() if clients else tmux_clients(run)
        if mapping is None:
            note = NO_TMUX_NOTE
        elif session not in mapping:
            return False, f'{session} session を開いている端末が無いため移れません'
        else:
            tmux_pane = mapping[session]
    try:
        response = call(path, 'pane.focus', {'pane_id': pane})
    except (OSError, ValueError) as error:
        return False, f'{pane} へ移れませんでした: {error}'
    if 'error' in response:
        return False, f"{pane} へ移れませんでした: {response['error'].get('message', '')}"
    if tmux_pane:
        try:
            run(['tmux', 'select-window', '-t', tmux_pane])
            run(['tmux', 'select-pane', '-t', tmux_pane])
        except (OSError, subprocess.SubprocessError):
            return False, 'herdr の focus は移しましたが、端末の window を切り替えられませんでした'
    if note:
        return True, f'{pane} ({session}) を focus しました{note}'
    return True, f'{pane} ({session}) へ移りました'


# 端末を切り替えられなかった成功の注記。popup を閉じると読めないので go_task が見分ける
NO_TMUX_NOTE = '。tmux が無いため端末は切り替えていません'


SWITCH_HOLD_SECONDS = 1.0


class Desk:
    def __init__(self, store, web_url=None, focus=focus_pane, popup=False, files_root=None, pr_status=None, merge_request=request_merge):
        self.store, self.web_url = store, web_url
        # PR 一覧は g で開いたときに保存済みの snapshot から読む (GitHub へは問い合わせない)
        self.pr_status = pr_status or (lambda: pr_status_data(self.store.path, self.store.list()))
        self.merge_request = merge_request
        self.prs, self.pr_url, self.pr_message, self.merge_requested = {'available': False, 'reason': '', 'groups': []}, None, '', set()
        self.pr_toggled = {}
        # merge 後の確認区画: 記録上は残作業なし (settled) の行の開閉 (既定は畳む) と、経過時間の基準 (テストで差し替える)
        self.verify_open, self.pr_now = False, time.time
        self.pr_scroll = 0
        self.files_root = default_files_root() if files_root is None else files_root
        self.focus, self.popup = focus, popup
        self.items, self.item, self.drafts = [], None, {}
        self.view, self.priority, self.scroll = 'pending', 'all', 0
        self.notice, self.load_error = '', ''
        self.mode, self.menu_index = None, 0
        self.jump_choice = False
        # 更新で表示中の案件が消えて次へ切り替わった直後は、前の案件のつもりの確定を受けない (時計はテストで差し替える)
        self.clock, self.hold_until, self.switched = time.monotonic, 0.0, False
        self.tasks, self.task_scroll, self.task_error = [], 0, ''
        self.task_index, self.task_id, self.task_message = 0, None, ''
        # 完了は件数が溜まるので入るたびに畳む。開閉は task 画面の間だけ持ち、保存しない
        self.done_open = False
        self.heading_styles = {}
        self.pr_styles = {}
        self.refresh()

    def visible(self):
        items = [item for item in self.items if (item['answer'] is None) == (self.view == 'pending') and (self.priority == 'all' or item['priority'] == self.priority)]
        return sorted(items, key=lambda item: (list(PRIORITIES).index(item['priority']), item['created_at'], item['id']))

    def refresh(self):
        # task の失敗で判断の表示を止めない
        try:
            self.tasks, self.task_error = self.store.tasks(), ''
            self.sync_task()
        except Exception as error:
            self.task_error = f'task を読み込めません: {error}。r で再試行できます'
        try:
            fresh = self.store.list()
        except Exception as error:
            self.load_error = f'更新できません: {error}。r で再試行できます'
            return
        old_ids = {item['id'] for item in self.items}
        self.items, self.load_error = fresh, ''
        options = {item['id']: {option['id'] for option in item['options']} for item in fresh}
        for identifier in list(self.drafts):
            draft = self.drafts[identifier]
            # 取り下げで消えた判断の下書きを残すと dirty() が終了確認を出し続ける
            if identifier not in options:
                del self.drafts[identifier]
            elif draft['choice'] not in options[identifier]:
                draft['choice'] = None
        if self.item is not None:
            previous = self.item
            current = next((item for item in fresh if item['id'] == previous['id']), None)
            if current is None:
                try:
                    gone = self.store.get(previous['id'])
                except Exception:
                    gone = None
                self.select()
                self.hold_until, self.switched = self.clock() + SWITCH_HOLD_SECONDS, True
                if gone and gone['withdrawn']:
                    self.notice = f"この判断は取り下げられました: {gone['withdrawn']['note']}"
            else:
                self.select(current, keep_scroll=True)
                if previous['answer'] is None and current['answer'] is not None:
                    self.notice = '別の画面で判断済みです。下書きは保持しています。←→で案件を移動できます'
                elif previous['answer'] is not None and current['answer'] is None:
                    self.view = 'pending'
                    self.notice = '回答が取り消され、判断待ちへ戻りました。下書きは保持しています'
                elif current['answer'] is None and current['revision'] > previous['revision']:
                    self.notice = f"内容が更新されました: {current['update_note']}。最新の内容を表示しています"
        elif items := self.visible():
            self.select(items[0])
        if old_ids and {item['id'] for item in fresh} - old_ids and not self.notice:
            self.notice = '新しい判断が届きました。閲覧中の案件と下書きは保持しています'

    def ordered_tasks(self):
        # task 画面の表示順 (lane 順、lane 内は一覧順)
        # 畳んだ完了は選べない (見えない行に選択が残らないようにする)
        return [task for key in LANES if key != 'done' or self.done_open for task in self.tasks if task['lane'] == key]

    def toggle_done(self):
        self.done_open = not self.done_open
        self.sync_task()

    def sync_task(self):
        # 一覧が変わっても同じ task id を保ち、消えたら範囲内に丸める
        ids = [task['id'] for task in self.ordered_tasks()]
        if self.task_id in ids:
            self.task_index = ids.index(self.task_id)
        else:
            self.task_index = max(0, min(self.task_index, len(ids) - 1))
        self.task_id = ids[self.task_index] if ids else None

    def move_task(self, direction):
        self.task_message = ''
        count = len(self.ordered_tasks())
        self.task_index = max(0, min(self.task_index + direction, count - 1))
        self.task_id = self.ordered_tasks()[self.task_index]['id'] if count else None

    def go_task(self):
        """選択中 task の担当 pane へ移る。TUI を終えるべきなら True"""
        tasks = self.ordered_tasks()
        if not tasks:
            return False
        if self.popup and self.dirty():
            self.task_message = '未保存の入力があるため移れません。判断の画面で保存するか破棄してください'
            return False
        ok, self.task_message = self.focus(tasks[self.task_index]['pane'])
        return ok and self.popup and not self.task_message.endswith(NO_TMUX_NOTE)

    def pr_rows(self):
        return [row for group in self.prs.get('groups', []) for row in group['prs']]

    def verify_entries(self):
        # 失敗・残作業は常に出し、記録上は残作業なし (settled) は見出しを開いたときだけ出す
        entries = (self.prs.get('verification') or {}).get('entries') or []
        return [entry for entry in entries if self.verify_open or entry['state'] != 'settled']

    def pr_expanded(self, group):
        # 初期表示は API の collapsed (app.py の PR_COLLAPSED_OWNERS)。人が開閉した group だけ上書きする
        return self.pr_toggled.get(group['repo'], not group['collapsed'])

    def pr_keys(self):
        # 選べるのは確認区画の見出し ('verify:head') と行 ('verify:<key>')、group の見出し ('group:<repo>')、開いている group の PR (url)
        verify = ['verify:head', *[f"verify:{entry['key']}" for entry in self.verify_entries()]] if (self.prs.get('verification') or {}).get('entries') else []
        return verify + [key for group in self.prs.get('groups', []) for key in
                [f"group:{group['repo']}", *([row['url'] for row in group['prs']] if self.pr_expanded(group) else [])]]

    def toggle_pr_group(self):
        if self.pr_url == 'verify:head':
            self.verify_open = not self.verify_open
            return
        group = next((group for group in self.prs.get('groups', []) if self.pr_url == f"group:{group['repo']}"
                      or any(row['url'] == self.pr_url for row in group['prs'])), None)
        if group:
            self.pr_toggled[group['repo']] = not self.pr_expanded(group)
            self.pr_url = f"group:{group['repo']}"

    def load_prs(self):
        try:
            self.prs = self.pr_status()
        except Exception as error:
            self.prs = {'available': False, 'reason': f'PR の状態を読めません: {error}', 'groups': []}
        urls = self.pr_keys()
        if self.pr_url not in urls:
            self.pr_url = urls[0] if urls else None

    def move_pr(self, direction):
        self.pr_message = ''
        urls = self.pr_keys()
        if urls:
            index = urls.index(self.pr_url) if self.pr_url in urls else 0
            self.pr_url = urls[max(0, min(index + direction, len(urls) - 1))]

    def selected_pr(self):
        return next((row for row in self.pr_rows() if row['url'] == self.pr_url), None)

    def open_pr(self):
        row = self.selected_pr()
        if self.pr_url == 'verify:head' or self.pr_url in {f"group:{group['repo']}" for group in self.prs.get('groups', [])}:
            self.toggle_pr_group()
        elif self.pr_url and self.pr_url.startswith('verify:'):
            entry = next((entry for entry in self.verify_entries() if f"verify:{entry['key']}" == self.pr_url), None)
            if entry and entry['prs']:
                self.open_url(entry['prs'][0]['url'])
                self.pr_message = self.notice
        elif row:
            self.open_url(row['url'])
            self.pr_message = self.notice

    def ask_merge(self):
        row = self.selected_pr()
        if not row:
            return
        if not row['mergeable']:
            self.pr_message = '止めているもの: ' + ' / '.join(row['blockers'])
        elif not row['head_sha']:
            self.pr_message = 'head SHA が不明のため merge を依頼できません'
        elif (row['url'], row['head_sha']) in self.merge_requested:
            self.pr_message = 'この head の merge は依頼済みです'
        else:
            self.mode = 'merge'

    def send_merge(self):
        self.mode = 'prs'
        row = self.selected_pr()
        if not row:
            return
        # 確認の間に状態が変わりうるので、送る直前に引き直して今も merge 可の同じ head か確かめる
        self.load_prs()
        fresh = next((other for other in self.pr_rows() if other['url'] == row['url']), None)
        if self.prs.get('stale'):
            self.pr_message = 'PR の状態が古くなっています。取得が回復してから再読込してください'
            return
        if not fresh or not fresh['mergeable'] or fresh['head_sha'] != row['head_sha']:
            self.pr_message = 'この PR は今は merge 可の状態ではありません。再読込してください'
            return
        try:
            run_id = self.merge_request(row['url'], row['head_sha'])
        except Exception as error:
            self.pr_message = f'merge を依頼できません: {error}'
            return
        self.merge_requested.add((row['url'], row['head_sha']))
        self.pr_message = f'窓口 {run_id} へ merge を依頼しました。実行は窓口が条件を確かめて行います'

    def select(self, item=None, *, keep_scroll=False):
        self.item = item if item is not None else next(iter(self.visible()), None)
        if not keep_scroll:
            self.scroll = 0
        if self.item is not None and self.item['answer'] is None:
            self.draft()

    def draft(self):
        if not self.item:
            return {'choice': None, 'memo': ''}
        if self.item['answer'] is not None:
            return self.drafts.get(self.item['id'], {'choice': None, 'memo': ''})
        return self.drafts.setdefault(self.item['id'], {'choice': None, 'memo': ''})

    def move_case(self, direction):
        items = self.visible()
        if not items:
            self.select()
            return
        current = next((index for index, item in enumerate(items) if self.item and item['id'] == self.item['id']), None)
        self.select(items[(current + direction) % len(items)] if current is not None else items[0 if direction > 0 else -1])

    def change_view(self):
        self.refresh()
        self.view = 'done' if self.view == 'pending' else 'pending'
        self.select()

    def change_filter(self):
        self.refresh()
        self.priority = FILTERS[(FILTERS.index(self.priority) + 1) % len(FILTERS)]
        items = self.visible()
        if not self.item or all(item['id'] != self.item['id'] for item in items):
            self.select(items[0] if items else None)

    def choose(self, number=None, direction=0):
        if not self.item or self.item['answer'] is not None:
            self.notice = '未判断の案件で候補を選択してください'
            return
        options = self.item['options']
        if number is None:
            index = next((index for index, option in enumerate(options) if option['id'] == self.draft()['choice']), None)
            number = (index + direction) % len(options) if index is not None else (0 if direction > 0 else len(options) - 1)
        if 0 <= number < len(options):
            self.draft()['choice'] = options[number]['id']
            self.jump_choice, self.notice = True, 'Enter で選択した回答を確定します'

    def save(self):
        if not self.item or self.item['answer'] is not None:
            self.notice = 'この案件は回答できません。←→で未判断の案件へ移動してください'
            return
        if self.clock() < self.hold_until:
            self.notice = '案件が切り替わりました。内容を確かめてから、もう一度 Enter を押してください'
            return
        draft = self.draft()
        if not draft['choice']:
            self.notice = '↑↓か数字で候補を選択してから Enter を押してください'
            return
        if len(draft['memo']) > 2000:
            self.notice = 'メモは 2,000 文字までです。入力は保持しています'
            return
        identifier = self.item['id']
        try:
            saved = self.store.answer(identifier, {**draft, 'revision': self.item['revision']})
        except Exception as error:
            self.notice = f'保存できません: {error}。入力は保持しています'
            return
        self.drafts.pop(identifier, None)
        self.item = saved
        self.refresh()
        self.select()
        self.notice = '回答を保存しました。依頼元の処理を待っています'
        return True

    def dirty(self):
        return any(draft['memo'] or draft['choice'] for draft in self.drafts.values())

    def revise(self, action):
        answer = self.item['answer'] if self.item else None
        if not answer:
            self.notice = '判断済みの案件で操作してください'
            return
        if action == 'undo' and not answer.get('can_undo'):
            self.notice = '処理開始後の回答は取り消せません'
            return
        if action == 'retry' and answer['status'] not in ('blocked', 'failed'):
            self.notice = '承認・条件待ち、または失敗した案件だけ再処理を依頼できます'
            return
        payload = {'decided_at': answer['decided_at']}
        if action == 'retry':
            payload['reported_at'] = answer['reported_at']
        try:
            updated = getattr(self.store, action)(self.item['id'], payload)
        except Exception as error:
            self.notice = f'変更できません: {error}。表示と下書きは保持しています'
            return
        if action == 'undo':
            self.drafts[updated['id']] = {'choice': answer['choice'], 'memo': answer['memo']}
            self.view = 'pending'
        self.item = updated
        self.refresh()
        self.scroll = 0
        self.notice = '回答を取り消し、判断待ちへ戻しました。候補とメモは下書きに残しています' if action == 'undo' else '再処理を依頼しました。依頼元の処理を待っています'

    def links(self):
        if not self.item:
            return []
        # files は index を target にし、開くときに serve と同じ Store.file で読む
        return [(link['label'], link['url']) for link in self.item.get('links', []) if http_url(link['url'])] + \
            [(f"ファイル: {entry['label']}", index) for index, entry in enumerate(self.item.get('files', []))]

    def view_file(self, index, page):
        try:
            page(self.store.file(self.item['id'], index, self.files_root)['content'])
            self.notice = ''
        except AppError as error:
            self.notice = f'ファイルを表示できません: {error}'
        except Exception as error:
            self.notice = f'pager を起動できません: {error}'

    def open_web(self):
        target = decision_url(self.web_url, self.item['id']) if self.item else None
        if not target:
            self.notice = 'Web を開くには起動時に --web-url を指定してください'
            return
        self.open_url(target)

    def open_url(self, target):
        if not http_url(target):
            self.notice = 'http(s) のリンクだけを開けます'
            return
        try:
            opened = webbrowser.open(target)
            self.notice = 'ブラウザで開きました' if opened else 'ブラウザを開けませんでした'
        except Exception as error:
            self.notice = f'ブラウザを開けません: {error}'


def detail_lines(desk, columns):
    lines, choice_positions = [], {}
    item = desk.item
    if not item:
        message = '判断を読み込めません。r で再試行してください' if desk.load_error else ('判断待ちの案件はありません' if desk.view == 'pending' else '判断済みの案件はありません')
        return [(message, curses.A_BOLD)], choice_positions

    def append(value='', attribute=0):
        lines.extend((line, attribute) for line in wrap(value, columns))

    def heading(value, kind):
        append(value, desk.heading_styles.get(kind, curses.A_BOLD))

    append(item['title'], curses.A_BOLD)
    status = STATUSES.get(item['answer']['status'], '判断済み') if item['answer'] else '判断待ち'
    append(f"[{PRIORITIES[item['priority']]}] {status}")
    if item['revision']:
        heading(f"更新あり  {item['updated_at']}", 'stopped')
        append(item['update_note'])
    if item['answer']:
        answer = item['answer']
        if answer.get('reason'):
            heading('止まった理由', 'stopped')
            append(answer['reason'])
        if answer.get('next_step'):
            heading('再開に必要なこと', 'stopped')
            append(answer['next_step'])
        if answer.get('can_undo'):
            append('u: 回答を取り消す (処理開始前のみ)')
        elif answer['status'] in ('blocked', 'failed'):
            append('t: 再処理を依頼する / 自動では再試行しません')
        else:
            append('処理開始後の回答は取り消せません')
    append(f"依頼元: {item['source']}  受付: {item['created_at']}")
    if item.get('deadline'):
        append(f"期限: {item['deadline']}")
    if item.get('urgency_reason'):
        append(item['urgency_reason'])
    for label, key in [('判断が必要な理由', 'reason'), ('背景', 'background')]:
        if item.get(key):
            append()
            heading(label, 'context')
            append(item[key])
    if item.get('image'):
        append()
        append(f"図・画像: {item['image']['alt']}")
        append('画像は w で対象案件の Web 画面から確認できます')
    if desk.links():
        append()
        append('関連リンク・ファイル (o で開く)', curses.A_BOLD)
        for link in item.get('links', []):
            if http_url(link['url']):
                append(f"{link['label']}: {link['url']}")
        for entry in item.get('files', []):
            append(f"ファイル: {entry['label']}: {entry['path']}")
    append()
    heading('依頼元の推奨', 'recommendation')
    append(item['recommendation'])
    append()
    heading('候補 (↑↓で選択、Enter で確定)', 'options')
    choice = desk.draft()['choice'] if item['answer'] is None else item['answer']['choice']
    for index, option in enumerate(item['options']):
        choice_positions[option['id']] = len(lines)
        marker = '●' if choice == option['id'] else ' '
        recommended = ' [推奨]' if item['recommended'] == option['id'] else ''
        append(f"{index + 1}. {marker} {option['title']}{recommended}", curses.A_BOLD if choice == option['id'] else 0)
        if option['benefits']:
            append(f"   利点: {option['benefits']}")
        if option['concerns']:
            append(f"   懸念: {option['concerns']}")
        append()
    append('判断のメモ (m で編集)', curses.A_BOLD)
    append(item['answer']['memo'] if item['answer'] else desk.draft()['memo'] or '未入力')
    if item['answer']:
        append(f"判断日時: {item['answer']['decided_at']}")
        if desk.drafts.get(item['id'], {}).get('memo'):
            append('別画面の回答前に入力したメモ (未保存)', curses.A_BOLD)
            append(desk.drafts[item['id']]['memo'])
    return lines, choice_positions


def task_lines(desk, columns):
    counts = {key: sum(task['lane'] == key for task in desk.tasks) for key in LANES}
    human = ('human_decision', 'human_action')
    # 人が動く lane を先に数える。並びの残りは LANES の順
    order = sorted(LANES, key=lambda key: key not in human)
    # 色は判断画面に合わせる (人が止めている = 止まった理由の色、回答済み = 推奨の色)。
    # 色を出せない端末でも記号と文字で区別できるよう、色は補助にとどめる
    styles = desk.heading_styles
    waiting = styles.get('stopped', curses.A_BOLD)
    answered = styles.get('recommendation', 0) & ~curses.A_BOLD
    lines, selected = [(' / '.join(f'{LANES[key]} {counts[key]}' for key in order), curses.A_BOLD)], None
    for key, label in LANES.items():
        folded = key == 'done' and not desk.done_open
        mark = ('▸' if folded else '▾') if key == 'done' else '▲' if key in human else '■'
        lines.append((f"{mark} {label} ({counts[key]})" + (' d で' + ('開く' if folded else '閉じる') if key == 'done' and counts[key] else ''), waiting if key in human and counts[key] else curses.A_BOLD))
        for task in desk.tasks:
            if task['lane'] != key or folded:
                continue
            start = len(lines)
            lines.append((f"{'>' if task['id'] == desk.task_id else ' '} {task['title']}", 0))
            updated = datetime.fromisoformat(task['updated_at']).astimezone().strftime('%m-%d %H:%M')
            parts = [f"担当 {task['pane']} {task['run']}".strip() if task['pane'] or task['run'] else '']
            claim = f"{task.get('claimed_by', '')} {task.get('claimed_at', '')}".strip()
            parts += [f"claim {claim}" if claim else '', f"機械 {task['machine']}" if task.get('machine') else '', f"残り {task['remaining']}" if task['remaining'] else '', f"結果 {task['result']}" if task['result'] else '']
            parts.append(f'更新 {updated}')
            lines.append(('    ' + ' / '.join(part for part in parts if part), 0))
            if task['decision_id']:
                decision = task['decision']
                # 取り下げは人の判断を待っていないので、回答済みと同じ落ち着いた色にする
                lines.append((f'    判断 {decision_text(task)}', answered if decision and (decision['answered'] or decision['withdrawn']) else waiting))
            if task['id'] == desk.task_id:
                selected = (start, len(lines) - 1)
    return lines, selected


VERIFY_WORDS = {'failed': '失敗', 'pending': '残作業', 'settled': '済', 'done': '済', 'none': '不要', 'unrecorded': '記録なし', 'ok': '済', 'ng': '失敗', 'todo': '残作業'}


def verify_age(updated_at, now):
    # 「記録 N 分前」(10 分以内は先頭に「更新」を付ける)。読めない日時は何も出さない
    try:
        minutes = max(0, int(now - datetime.fromisoformat(updated_at.replace('Z', '+00:00')).timestamp()) // 60)
    except (AttributeError, ValueError):
        return '', False
    return (f'記録 {minutes // 1440} 日前' if minutes >= 1440 else f'記録 {minutes // 60} 時間前' if minutes >= 60 else f'記録 {minutes} 分前'), minutes <= 10


def verify_env_text(name, env):
    text = f"{name}: {VERIFY_WORDS.get(env['state'], env['state'])}"
    detail = ' / '.join(part for part in (env.get('summary'), env.get('reason')) if part)
    runs = [url.split('://', 1)[-1][:60] for url in env.get('run_urls') or []]
    numbers = ' '.join('#' + url.rsplit('/', 1)[-1] for url in env.get('prs') or [])
    return ' '.join(part for part in (text, detail, *runs, f'({numbers})' if numbers else '') if part)


VERIFY_ITEM_LIMIT = 8


def verify_entry_lines(entry, now, columns=100):
    name = entry['change'] or entry['prs'][0]['title']
    numbers = ' '.join(f"#{pr['number']}" for pr in entry['prs'])
    age, fresh = verify_age(entry.get('updated_at'), now)
    first = f"{'更新 ' if fresh else ''}{VERIFY_WORDS[entry['state']]} {name}  (PR: {numbers})"
    stg, prod = verify_env_text('stg', entry['stg']), verify_env_text('prod', entry['prod'])
    second = f"{stg}  | {prod}  {age}".rstrip()
    # 1 行に収まらないときは stg と prod を分け、prod 欄が切れないようにする
    seconds = [second] if width('  ' + second) < columns else [stg, f'{prod}  {age}'.rstrip()]
    items = [f"{env_name} {VERIFY_WORDS.get(item['result'], item['result'])} {item['label']}"
             for env_name in ('stg', 'prod') for item in entry[env_name].get('items') or []]
    if len(items) > VERIFY_ITEM_LIMIT:
        items = [*items[:VERIFY_ITEM_LIMIT], f'他 {len(items) - VERIFY_ITEM_LIMIT} 件']
    return first, seconds, items


def verify_lines(desk, columns=100):
    # 先頭の見出しは「やることがあるか」を一目で示し、要対応の行だけ常に展開する
    entries = (desk.prs.get('verification') or {}).get('entries') or []
    if not entries:
        return [], None
    failed, pending = sum(entry['state'] == 'failed' for entry in entries), sum(entry['state'] == 'pending' for entry in entries)
    settled = len(entries) - failed - pending
    mark = '>' if desk.pr_url == 'verify:head' else ' '
    lines = [(f"{mark} {'▾' if desk.verify_open else '▸'} merge 後の確認: 要対応 {failed + pending} 件 (失敗 {failed} / 残作業 {pending}) / 記録上は残作業なし {settled} 件", curses.A_BOLD)]
    selected = (0, 0) if desk.pr_url == 'verify:head' else None
    now = desk.pr_now()
    for entry in desk.verify_entries():
        first, seconds, items = verify_entry_lines(entry, now, columns)
        start, active = len(lines), desk.pr_url == f"verify:{entry['key']}"
        lines += [(f"{'>' if active else ' '} {first}", 0), *[(f'  {second}', 0) for second in seconds]]
        if active:
            lines += [(f'    {item}', 0) for item in items]
            selected = (start, len(lines) - 1)
    return lines, selected


def pr_severity(row):
    if row['mergeable']:
        return 'ready'
    return 'wait' if all(blocker in PR_WAIT_BLOCKERS for blocker in row['blockers']) else 'blocked'


def pad(text, size):
    text = clip(text, size)
    return text + ' ' * (size - width(text))


def pr_widths(rows, columns):
    # 列幅は全 PR から決める (group の開閉で列が動かない)。止めているもの列は 40 セルか全体の半分まで
    number = max([4, *(len(f"#{row['number']}") for row in rows)])
    natural = max((width(' / '.join(row['blockers']) or 'merge 可') for row in rows), default=1)
    return number, max(8, min(natural, 40, (columns - 4 - number - 4) // 2))


def pr_header_line(widths, columns):
    number, blockers = widths
    return (clip(f"    {pad(' ' * (number - 4) + '番号', number + 2)}{pad('止めているもの', blockers + 2)}タイトル", columns), curses.A_DIM)


def fit_blockers(blockers, limit):
    # 入りきらない分は +N にまとめる。全部は選択中の下の行に出る
    shown, used = [], 0
    for index, blocker in enumerate(blockers):
        text = (' / ' if shown else '') + blocker
        left = len(blockers) - index - 1
        if used + width(text) + (width(f' +{left}') if left else 0) > limit:
            break
        shown.append(text)
        used += width(text)
    if not shown:
        left = len(blockers) - 1
        shown = [clip(blockers[0], limit - (width(f' +{left}') if left else 0))]
    return shown, len(blockers) - len(shown)


def pr_row_line(desk, row, widths, columns):
    """1 PR 1 行。正常 (属性 0) は無色で、記号と色は merge 可 / 待ち / 要対応のときだけ付ける。"""
    number, blocker_width = widths
    styles = desk.pr_styles
    severity = pr_severity(row)
    segments = [(f"{'>' if row['url'] == desk.pr_url else ' '} ", 0), (f'{PR_MARKS[severity]} ', styles.get(severity, 0)),
                (f"#{row['number']}".rjust(number) + '  ', 0)]
    used = 4 + number + 2
    if row['mergeable']:
        parts, hidden = ['merge 可'], 0
    else:
        parts, hidden = fit_blockers(row['blockers'], blocker_width)
    blockers = row['blockers'] or ['merge 可']
    cells = 0
    for index, text in enumerate(parts):
        name = 'ready' if row['mergeable'] else 'wait' if blockers[index] in PR_WAIT_BLOCKERS else 'blocked'
        segments.append((text, styles.get(name, 0)))
        cells += width(text)
    if hidden:
        segments.append((f' +{hidden}', 0))
        cells += width(f' +{hidden}')
    segments.append((' ' * (blocker_width + 2 - cells), 0))
    room = max(0, columns - used - blocker_width - 2)
    # 狭い端末ではタイトルより先に印が切れるので、短い印に替える
    requested = ('[merge 依頼済み] ' if room >= 24 else '[依頼] ') if (row['url'], row['head_sha']) in desk.merge_requested else ''
    segments.append((clip(requested + row['title'], room), 0))
    return ''.join(text for text, _ in segments), segments


def pr_lines(desk, columns=100):
    data = desk.prs
    block, block_selected = verify_lines(desk, columns)
    if not data['available']:
        # 先頭は見出し行 (draw が別に出す)。確認区画は PR 一覧が読めなくても出す
        return [(data['reason'], curses.A_BOLD), *block], ((block_selected[0] + 1, block_selected[1] + 1) if block_selected else None)
    rows = desk.pr_rows()
    fetched = datetime.fromisoformat(data['fetched_at']).astimezone().strftime('%m-%d %H:%M')
    heading = f"{len(rows)} 件 / merge 可 {sum(row['mergeable'] for row in rows)} 件 / 取得 {fetched} ({data['age_seconds'] // 60} 分前)"
    heading += ' [取得が止まっている可能性]' if data['stale'] else ''
    heading += '' if data['complete'] else ' [一部のみ]'
    lines, selected = [(heading, curses.A_BOLD), *block], ((block_selected[0] + 1, block_selected[1] + 1) if block_selected else None)
    widths = pr_widths(rows, columns)
    if rows:
        lines.append(pr_header_line(widths, columns))
    for group in data['groups']:
        expanded = desk.pr_expanded(group)
        key = f"group:{group['repo']}"
        # 開いていても畳んでいても件数を出す (全体を先に見せ、詳細は PR 行で見せる)
        title = f"{'>' if desk.pr_url == key else ' '} {'▾' if expanded else '▸'} {group['repo']}"
        title += f" ({group['total']} 件 / merge 可 {group['mergeable']} / ブロッカーあり {group['total'] - group['mergeable']})"
        lines.append((title, curses.A_BOLD))
        if desk.pr_url == key:
            selected = (len(lines) - 1, len(lines) - 1)
        for row in group['prs'] if expanded else []:
            if row['url'] == desk.pr_url:
                selected = (len(lines), len(lines))
            lines.append(pr_row_line(desk, row, widths, columns))
    return lines, selected


def draw(screen, desk):
    screen.erase()
    rows, columns = screen.getmaxyx()

    def put(y, x, value, attribute=0, maximum=None):
        if y < 0 or y >= rows or x < 0 or x >= columns - 1:
            return
        value = clip(value, min(columns - x - 1, maximum if maximum is not None else columns))
        try:
            screen.addstr(y, x, value, attribute)
        except curses.error:
            pass

    if rows < 10 or columns < 32:
        put(0, 0, 'Cue: 端末を広げてください', curses.A_BOLD)
        if desk.mode == 'quit':
            put(1, 0, ('戻る', '破棄して閉じる')[desk.menu_index], curses.A_REVERSE)
            put(2, 0, '↑↓ 選択 / Enter 決定')
        else:
            put(2, 0, 'q / Esc で終了')
        screen.noutrefresh()
        curses.doupdate()
        return 1
    pending = sum(item['answer'] is None for item in desk.items)
    put(0, 1, f'Cue   判断待ち {pending} / 判断済み {len(desk.items) - pending}', curses.A_BOLD)
    view = '判断待ち' if desk.view == 'pending' else '判断済み'
    priority = 'すべて' if desk.priority == 'all' else PRIORITIES[desk.priority]
    put(1, 1, f'{view}  優先度: {priority}   Tab: 切替 / f: 優先度')
    body_height = rows - 7
    sidebar = min(32, columns // 3) if columns >= 100 else 0
    start = sidebar + 2 if sidebar else 1
    body_width = columns - start - 2
    items = desk.visible()
    if sidebar:
        selected = next((index for index, item in enumerate(items) if desk.item and item['id'] == desk.item['id']), 0)
        first = max(0, selected - body_height // 6)
        for index, item in enumerate(items[first:first + body_height // 3]):
            active = desk.item and item['id'] == desk.item['id']
            attribute = curses.A_REVERSE if active else 0
            put(3 + index * 3, 1, f"[{PRIORITIES[item['priority']]}]" + (' 更新あり' if item['revision'] else ''), attribute, sidebar - 2)
            put(4 + index * 3, 1, item['title'], attribute, sidebar - 2)
    elif desk.item:
        index = next((index for index, item in enumerate(items) if item['id'] == desk.item['id']), None)
        put(2, 1, f"案件 {index + 1 if index is not None else '-'} / {len(items)}  ←→で移動")
    lines, choice_positions = detail_lines(desk, body_width)
    if desk.jump_choice and desk.draft()['choice'] in choice_positions:
        position = choice_positions[desk.draft()['choice']]
        if position < desk.scroll or position >= desk.scroll + body_height:
            desk.scroll = position
        desk.jump_choice = False
    desk.scroll = min(max(0, desk.scroll), max(0, len(lines) - body_height))
    for offset, (value, attribute) in enumerate(lines[desk.scroll:desk.scroll + body_height]):
        put(3 + offset, start, value, attribute, body_width)
    message = desk.load_error or desk.notice
    put(rows - 4, 1, message, curses.A_BOLD)
    put(rows - 3, 1, '↑↓ 選択  Enter 確定  ←→ 案件  m メモ  PgUp/PgDn スクロール  g 自分の PR')
    put(rows - 2, 1, 'Esc 閉じる  Tab 待ち/済み  u 取消  t 再処理  f 優先度  w Web  o リンク  b task  ? ヘルプ')
    if desk.mode:
        screen.erase()
        if desk.mode == 'quit':
            put(1, 2, '未保存の候補・メモを破棄しますか？', curses.A_BOLD)
            for index, label in enumerate(('戻る', '破棄して閉じる')):
                put(4 + index * 2, 2, label, curses.A_REVERSE if desk.menu_index == index else 0)
            put(rows - 2, 2, '↑↓ / ←→で選択、Enter で決定、Esc で閉じる')
        elif desk.mode == 'tasks':
            # 読み込み失敗を 0 件と見分けられるよう、件数の代わりに失敗を出す
            lines, selected = task_lines(desk, columns)
            put(0, 2, desk.task_error or 'task  ' + lines[0][0], curses.A_BOLD)
            lines = lines[1:]
            visible = max(1, rows - 3)
            if selected is not None:
                # 題名行から判断の行までがはみ出さないように追従する
                first, last = selected[0] - 1, selected[1] - 1
                desk.task_scroll = min(max(desk.task_scroll, last + 1 - visible), first)
                selected = first
            desk.task_scroll = min(max(0, desk.task_scroll), max(0, len(lines) - visible))
            for offset, (value, attribute) in enumerate(lines[desk.task_scroll:desk.task_scroll + visible]):
                put(1 + offset, 2, value, curses.A_REVERSE | curses.A_BOLD if desk.task_scroll + offset == selected else attribute)
            put(rows - 2, 2, desk.task_message, curses.A_BOLD)
            put(rows - 1, 2, '↑↓ 選択 / Enter 担当 pane へ移る / d 完了の開閉 / b で戻る')
        elif desk.mode in ('prs', 'merge'):
            lines, selected = pr_lines(desk, columns - 4)
            put(0, 2, '自分の PR  ' + lines[0][0], curses.A_BOLD)
            lines = lines[1:]
            visible = max(1, rows - 6)
            if selected is not None:
                first, last = selected[0] - 1, selected[1] - 1
                desk.pr_scroll = min(max(desk.pr_scroll, last + 1 - visible), first)
                selected = (first, last)
            desk.pr_scroll = min(max(0, desk.pr_scroll), max(0, len(lines) - visible))
            for offset, (value, attribute) in enumerate(lines[desk.pr_scroll:desk.pr_scroll + visible]):
                # 見出しまたは PR の行を反転させる (色に頼らない)
                inside = selected is not None and selected[0] <= desk.pr_scroll + offset <= selected[1]
                if isinstance(attribute, list):
                    # 選択中も欄ごとの色を残し、反転だけ足す
                    x = 2
                    for text, segment in attribute:
                        put(1 + offset, x, text, segment | (curses.A_REVERSE | curses.A_BOLD if inside else 0))
                        x += width(text)
                else:
                    put(1 + offset, 2, value, curses.A_REVERSE | curses.A_BOLD if inside else attribute)
            row = desk.selected_pr()
            # 行ではタイトルや止めているものが切れるので、選択中の PR の全文を固定の位置に 2 行まで折り返して出す
            wide = max(1, columns - 5)
            if row:
                for offset, text in enumerate(wrap(f"#{row['number']} {row['title']}", wide)[:2]):
                    put(rows - 5 + offset, 2, text, curses.A_DIM)
            if desk.mode == 'merge' and row:
                detail = f"#{row['number']} {row['title']} の merge を窓口へ依頼しますか？ (y: 依頼 / それ以外: 取り消し)"
            else:
                detail = desk.pr_message or (row and '止めているもの: ' + (' / '.join(row['blockers']) or 'なし (merge 可)')) or ''
            for offset, text in enumerate(wrap(detail, wide)[:2]):
                put(rows - 3 + offset, 2, text, curses.A_BOLD)
            put(rows - 1, 2, '↑↓ / j k 選択 / Enter・o ブラウザで開く (見出しは開閉) / c 開閉 / M merge 依頼 / r 再読込 / b 戻る')
        elif desk.mode == 'links':
            put(1, 2, '関連リンク・ファイルを開く', curses.A_BOLD)
            visible = max(1, (rows - 5) // 2)
            first = max(0, desk.menu_index - visible + 1)
            for offset, (label, target) in enumerate(desk.links()[first:first + visible]):
                put(3 + offset * 2, 2, label, curses.A_REVERSE if desk.menu_index == first + offset else 0)
            put(rows - 2, 2, '↑↓で選択、Enter で開く、Esc で閉じる')
        else:
            help_lines = ['Cue の操作', '', '↑↓ / j k: 候補を選択 (数字 1〜8 でも選択)', 'Enter: 選択した回答を保存し、次の未判断へ (選ぶまでは保存しない)', '←→ / p n: 案件を移動', 'PageUp / PageDown: 本文をスクロール', 'Tab: 判断待ち / 判断済みを切り替え', 'u: 処理開始前の回答を取り消す', 't: 停止した案件の再処理を依頼する', 'f: 優先度の絞り込み', 'm: $VISUAL / $EDITOR (既定 vi) でメモを編集', 'r: データを再取得', 'w: 対象案件の Web 画面を開く', 'o: 関連する PR / issue を開く、ファイルを $PAGER (既定 less) で読む', 'g: 自分の PR 一覧。↑↓ で選択、Enter / o でブラウザ (見出しは開閉)、c で group の開閉、M で merge を窓口へ依頼 (確認あり)、r で再読込', 'b: task (依頼の進み具合) を表示。↑↓ で選択、Enter で担当 pane へ移る、d で完了 (既定は畳む) を開閉', 'Esc: 未保存入力を破棄して即終了', 'q: 終了 (未保存入力があれば確認)', '', 'Enter / ? で戻る、Esc で終了']
            for index, line in enumerate(help_lines):
                put(index + 1, 2, line, curses.A_BOLD if index == 0 else 0)
    screen.noutrefresh()
    curses.doupdate()
    return body_height


def discard_input():
    try:
        curses.flushinp()
    except curses.error:
        pass


def handle_key(desk, key, page_height=10, edit=edit_with_editor, page=view_with_pager):
    if key == '\x1b':
        return False
    if desk.mode:
        if desk.mode == 'tasks':
            if key in ('b', 'q', '?'):
                desk.mode = None
            elif key in (curses.KEY_UP, 'k'):
                desk.move_task(-1)
            elif key in (curses.KEY_DOWN, 'j'):
                desk.move_task(1)
            elif key in ('\n', '\r', curses.KEY_ENTER):
                return not desk.go_task()
            elif key == 'd':
                desk.toggle_done()
            elif key == 'r':
                desk.refresh()
        elif desk.mode == 'merge':
            if key == 'y':
                desk.send_merge()
            else:
                desk.mode, desk.pr_message = 'prs', '取り消しました'
        elif desk.mode == 'prs':
            if key in ('b', 'q', '?'):
                desk.mode = None
            elif key in (curses.KEY_UP, 'k'):
                desk.move_pr(-1)
            elif key in (curses.KEY_DOWN, 'j'):
                desk.move_pr(1)
            elif key in ('\n', '\r', curses.KEY_ENTER, 'o'):
                desk.open_pr()
            elif key == 'c':
                desk.toggle_pr_group()
            elif key == 'M':
                desk.ask_merge()
            elif key == 'r':
                desk.load_prs()
        elif desk.mode == 'help':
            if key in ('\n', '\r', curses.KEY_ENTER, '?', 'q'):
                desk.mode = None
        elif key in (curses.KEY_UP, curses.KEY_LEFT, 'k'):
            desk.menu_index = (desk.menu_index - 1) % (2 if desk.mode == 'quit' else len(desk.links()))
        elif key in (curses.KEY_DOWN, curses.KEY_RIGHT, 'j'):
            desk.menu_index = (desk.menu_index + 1) % (2 if desk.mode == 'quit' else len(desk.links()))
        elif key in ('\n', '\r', curses.KEY_ENTER):
            if desk.mode == 'quit' and desk.menu_index == 1:
                return False
            target = desk.links()[desk.menu_index][1] if desk.mode == 'links' else None
            desk.mode = None
            if isinstance(target, int):
                desk.view_file(target, page)
            elif target is not None:
                desk.open_url(target)
        return True
    if key == 'q':
        if desk.dirty():
            desk.mode, desk.menu_index = 'quit', 0
        else:
            return False
    elif key in (curses.KEY_UP, 'k'):
        desk.choose(direction=-1)
    elif key in (curses.KEY_DOWN, 'j'):
        desk.choose(direction=1)
    elif key in (curses.KEY_LEFT, 'p'):
        desk.move_case(-1)
    elif key in (curses.KEY_RIGHT, 'n'):
        desk.move_case(1)
    elif isinstance(key, str) and key in '12345678':
        desk.choose(number=int(key) - 1)
    elif key in ('\n', '\r', curses.KEY_ENTER):
        if desk.save():
            # 同時に届いた Enter を次の案件の回答に使わない
            discard_input()
    elif key == '\t':
        desk.change_view()
    elif key == 'f':
        desk.change_filter()
    elif key == curses.KEY_NPAGE:
        desk.scroll += page_height
    elif key == curses.KEY_PPAGE:
        desk.scroll = max(0, desk.scroll - page_height)
    elif key == 'r':
        desk.refresh()
    elif key == 'u':
        desk.revise('undo')
    elif key == 't':
        desk.revise('retry')
    elif key == 'w':
        desk.open_web()
    elif key == 'o':
        if desk.links():
            desk.mode, desk.menu_index = 'links', 0
        else:
            desk.notice = '関連リンク・ファイルはありません'
    elif key == '?':
        desk.mode = 'help'
    elif key == 'b':
        desk.refresh()
        desk.mode, desk.task_scroll, desk.task_message, desk.done_open = 'tasks', 0, '', False
        desk.sync_task()
    elif key == 'g':
        desk.mode, desk.pr_scroll, desk.pr_message = 'prs', 0, ''
        desk.load_prs()
    elif key == 'm':
        if desk.item and desk.item['answer'] is None:
            try:
                desk.draft()['memo'] = edit(desk.draft()['memo'])
                desk.notice = 'メモは 2,000 文字までです。下書きは保持しています。m で修正してください' if len(desk.draft()['memo']) > 2000 else 'メモを下書きに反映しました。回答の確定時に保存します'
            except (Exception, KeyboardInterrupt) as error:
                desk.notice = str(error) or 'メモの編集を中止しました。元の入力を保持しています'
        else:
            desk.notice = '未判断の案件でメモを編集してください'
    return True


def run(store, *, web_url=None, files_root=None, prs=False):
    locale.setlocale(locale.LC_ALL, '')

    def interactive(screen):
        curses.set_escdelay(100)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.keypad(True)
        screen.timeout(1000)
        desk = Desk(store, web_url, popup=bool(os.environ.get('HERDR_PLUGIN_ENTRYPOINT_ID')), files_root=files_root)
        desk.heading_styles = heading_styles()
        desk.pr_styles = pr_styles()
        if prs:
            desk.mode = 'prs'
            desk.load_prs()
        next_refresh = time.monotonic() + 1

        def outside(function, value):
            curses.def_prog_mode()
            curses.endwin()
            try:
                return function(value)
            finally:
                curses.reset_prog_mode()
                screen.keypad(True)
                screen.timeout(1000)
                screen.clearok(True)
                try:
                    curses.curs_set(0)
                except curses.error:
                    pass

        while True:
            if time.monotonic() >= next_refresh:
                desk.refresh()
                next_refresh = time.monotonic() + 1
            if desk.switched:
                # 前の案件を見て打ったキーを、切り替わった先の案件に使わない
                desk.switched = False
                discard_input()
            page_height = draw(screen, desk)
            try:
                key = screen.get_wch()
            except curses.error:
                continue
            except KeyboardInterrupt:
                key = 'q'
            if not handle_key(desk, key, page_height, lambda memo: outside(edit_with_editor, memo), lambda content: outside(view_with_pager, content)):
                return 0

    return curses.wrapper(interactive)
