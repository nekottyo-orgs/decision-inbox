"""Cue の永続化 Store (decisions / tasks / runs / sessions / messages / posts / pr_verifications / send_log / completion_checks) とデモ投入。"""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import time
import uuid

import cue_model
from cue_model import (
    CHANGEABLE_FIELDS,
    LANES,
    LANE_REFUSED,
    LEGACY_COLUMNS,
    SCHEMA,
    SESSION_CLIS,
    SESSION_CLOSE_REASONS,
    SESSION_METRICS,
    SESSION_ROLES,
    TASK_FIELDS,
    TASK_IDENTITY,
    TASK_KINDS,
    TASK_LIMITS,
    WAITING_LANES,
    AppError,
    LaneConflict,
    check_task_rules,
    object_fields,
    parse_iso_timestamp,
    text,
    timestamp_after,
    validate_lease,
    validate_request,
    validate_task,
)
import cue_otel

FILE_LIMIT = 262144
BACKUP_NAME = re.compile(r'cue-backup-[0-9]{8}T[0-9]{12}Z\.sqlite3')


def read_text_file(path, root):
    """root (1 つか一覧) の下にある UTF-8 テキストだけを返す。登録された path は外部入力なので、symlink と .. を realpath で解いてから比べる"""
    roots = [os.path.realpath(item) for item in ([root] if isinstance(root, (str, Path)) else root)]
    real = os.path.realpath(path)
    if not any(os.path.commonpath([item, real]) == item for item in roots):
        raise AppError(403, f'{"、".join(roots)} の外にあるファイルは表示しません')
    try:
        # FIFO を開いて待たないよう O_NONBLOCK で開き、通常ファイルかは開いた fd で確かめる
        with open(os.open(real, os.O_RDONLY | os.O_NONBLOCK), 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise AppError(400, '通常のファイルではないため表示しません')
            raw = handle.read(FILE_LIMIT + 1)
    except FileNotFoundError:
        raise AppError(404, 'ファイルが見つかりません') from None
    except IsADirectoryError:
        raise AppError(400, '通常のファイルではないため表示しません') from None
    except PermissionError:
        raise AppError(403, 'ファイルを読む権限がありません') from None
    except NotADirectoryError:
        raise AppError(404, 'ファイルが見つかりません') from None
    except OSError as error:
        # symlink ループや長すぎる名前など。素の OSError で漏らすと Web は 500、TUI は pager の失敗と誤って出る
        raise AppError(400, f'ファイルを開けません ({error.strerror})') from None
    if len(raw) > FILE_LIMIT:
        raise AppError(413, f'{FILE_LIMIT // 1024} KiB を超えるファイルは表示しません')
    try:
        content = raw.decode('utf-8')
    except UnicodeDecodeError:
        content = '\x00'
    if '\x00' in content:
        raise AppError(415, 'UTF-8 のテキストではないため表示しません')
    return content


def _table_exists(connection, name):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def canonical(item):
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


# 旧 release に戻した間に取り下げ済みへ回答されると、回答済みかつ取り下げ済みの行ができる。claim / watch に渡さない
NOT_WITHDRAWN = " AND NOT EXISTS(SELECT 1 FROM decision_changes WHERE decision_id=decisions.id AND event='withdraw')"


def prefix_clause(key_prefix):
    if key_prefix is None:
        return '', ()
    key_prefix = text(key_prefix, 'key_prefix', 200)
    if not re.fullmatch(r'[A-Za-z0-9_.:/-]+', key_prefix):
        raise AppError(400, 'key_prefix は英数字と _ . : / - で指定してください')
    # LIKE はワイルドカードの扱いが紛れるため substr で前方一致を取る
    return ' AND substr(request_key,1,?)=?', (len(key_prefix), key_prefix)


# 残件なしとみなす「なし」直後の区切り文字 (空白・括弧・句読点)。改行は別途拒否する
NO_REMAINING_DELIMITERS = (' ', '　', '\t', '(', '（', '[', '【', '。', '、', '.', ',')
# LIKE はワイルドカードの扱いが紛れるため prefix_clause と同様に substr で前方一致を取る
NO_REMAINING_SQL = (
    " AND instr(remaining, char(10)) = 0 AND instr(remaining, char(13)) = 0"
    " AND (TRIM(remaining, ' ' || char(9) || '　') = '' OR remaining = 'なし'"
    f" OR (substr(remaining, 1, 2) = 'なし' AND substr(remaining, 3, 1) IN ({','.join('?' for _ in NO_REMAINING_DELIMITERS)})))"
)


# run-inbox.sh の publish が作る "<prio>-<micros>-<tag>-<from>-<rand>.msg"
MSG_NAME = re.compile(r'[01]-[0-9]+-([a-z]+)-([A-Za-z0-9:_.]+)-([A-Za-z0-9]+)\.msg')
MSG_STATES = ('new', 'held', 'done')
MSG_WAIT = re.compile(r'(decision|pr|msg)=\S+')
MSG_REQ = re.compile(r'[A-Za-z0-9._:/-]+')
INBOX_WAIT = re.compile(rb'(decision=[0-9a-f]{32}|pr=https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+|msg=[A-Za-z0-9_.:/-]+)')
INBOX_HEADER_LIMIT = 65536


@contextmanager
def open_message_file(directory, name):
    try:
        # 送り手が置いたリンクをたどらず、FIFO でも待ち続けない。
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(descriptor, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError
            yield handle
    except OSError:
        raise AppError(400, f'msg のファイルを読めません: {name}') from None


def message_request(handle):
    remaining = INBOX_HEADER_LIMIT
    while remaining > 0:
        line = handle.readline(remaining + 1)
        remaining -= len(line)
        if remaining < 0 or line in (b'', b'\n', b'\r\n'):
            return None
        if line.startswith(b'req: '):
            req = line[5:].rstrip(b'\r\n').decode('ascii', errors='replace')
            return req if len(req) <= 200 and MSG_REQ.fullmatch(req) else None
    return None


def inbox_messages(inbox):
    def version(info):
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns

    # hold は待ち先を CLI 引数で受け取る。個別の msg move より長い既存値も、OS の引数上限まで読む。
    wait_limit = os.sysconf('SC_ARG_MAX')
    messages = {}
    try:
        with ExitStack() as files:
            boxes = {}
            for name in ('new', 'hold'):
                box = inbox / name
                fd = os.open(box, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                files.callback(os.close, fd)
                boxes[box] = fd, version(os.fstat(fd))
            for box, (fd, _) in boxes.items():
                for msg in sorted(os.listdir(fd)):
                    if not msg.endswith('.msg'):
                        continue
                    match = MSG_NAME.fullmatch(msg)
                    if len(msg) > 200 or not match:
                        raise AppError(400, f'{box.name}/ に不正な msg 名があります')
                    if msg in messages:
                        raise AppError(409, f'new/ と hold/ に同じ msg があります: {msg}')
                    with open_message_file(fd, msg) as handle:
                        req = message_request(handle)
                    fields = {'state': 'new' if box.name == 'new' else 'held', 'req': req}
                    if box.name == 'hold':
                        with open_message_file(fd, msg + '.wait') as handle:
                            wait = handle.readline(wait_limit + 2).rstrip(b'\n')
                        if len(wait) > wait_limit or not INBOX_WAIT.fullmatch(wait):
                            raise AppError(400, f'hold/ に不正な待ち先があります: {msg}')
                        fields['wait'] = wait.decode('ascii')
                    messages[msg] = (match.group(1, 2), fields)
            # new/ から hold/ へ移動するときは .wait が先に置かれる。ここで検出した置き場の変更は次の同期に任せる。
            if any(version(box.lstat()) != before for box, (_, before) in boxes.items()):
                raise AppError(409, '走査中に inbox が更新されました。次の同期で再試行してください')
    except OSError:
        raise AppError(400, 'inbox の new/ と hold/ を読み取れるディレクトリにしてください') from None
    return messages


class Store:
    def __init__(self, path, readonly=False):
        self.path = str(path)
        self.readonly = readonly
        # demo seed は合成タスクを大量に作るため、その間だけ tasks.created の送出を止める。
        # 通常の add_task 経路では False のままで、挙動は変えない。
        self.suppress_task_created_otel = False
        if readonly:
            return
        parent = Path(path).parent
        if not parent.exists():
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            version = connection.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1, 2):
                raise AppError(500, '未対応の DB バージョンです')
            exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()
            if not exists:
                connection.execute(SCHEMA)
            else:
                columns = {row['name'] for row in connection.execute('PRAGMA table_info(decisions)')}
                if columns == set(LEGACY_COLUMNS.split(',')):
                    self.backup(self.path + '.pre-v2-' + uuid.uuid4().hex + '.sqlite3')
                    connection.execute('ALTER TABLE decisions RENAME TO decisions_legacy')
                    connection.execute(SCHEMA)
                    connection.execute(f'INSERT INTO decisions({LEGACY_COLUMNS}) SELECT {LEGACY_COLUMNS} FROM decisions_legacy')
                    connection.execute('DROP TABLE decisions_legacy')
                elif columns != set(LEGACY_COLUMNS.split(',')) | {'request_key', 'reason', 'next_step', 'reported_at'}:
                    raise AppError(500, '未対応の DB 形式です')
            connection.execute('''CREATE TABLE IF NOT EXISTS answer_history (
                id INTEGER PRIMARY KEY, decision_id TEXT NOT NULL, event TEXT NOT NULL,
                recorded_at TEXT NOT NULL, answer TEXT NOT NULL)''')
            # user_version は 2 のまま上げない。旧 release の Store は 0/1/2 以外を 500 で拒否するため、
            # 上げると release を戻せなくなる。表は IF NOT EXISTS で足すだけにする。
            # lane に CHECK を付けないのは、lane の追加・改名で表の作り直しを避けるため。
            connection.execute('''CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, request TEXT NOT NULL DEFAULT '',
                pane TEXT NOT NULL DEFAULT '', run TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '',
                remaining TEXT NOT NULL DEFAULT '', lane TEXT NOT NULL, decision_id TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''')
            # machine (機械の欄) は reconciler だけが書く。既存の tasks 表へは列を足すだけ。DEFAULT '' があるので旧 release の INSERT も通る
            if 'machine' not in {row['name'] for row in connection.execute('PRAGMA table_info(tasks)')}:
                connection.execute("ALTER TABLE tasks ADD COLUMN machine TEXT NOT NULL DEFAULT ''")
            # kind / done_when も同じ流儀で足す。legacy 行は空のまま読み、add だけが必須にする
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(tasks)')}
            for column in ('kind', 'done_when'):
                if column not in columns:
                    connection.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            # claim (着手) の欄も同じく足すだけ。未 claim は空文字で、旧 release の INSERT も DEFAULT で通る。
            # 既存の行は空のまま読み、claim した行だけが doing と claimed_by / claimed_at を持つ
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(tasks)')}
            for column in ('claimed_by', 'claimed_at'):
                if column not in columns:
                    connection.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            # 更新・取り下げは decisions に列を足さず別表に積む。decisions の列や状態の CHECK を変えると
            # 旧 release が開けなくなるため。取り下げ済み = withdraw 行があること。旧 release に戻すと
            # この表は読まれず、取り下げ済みの判断が未回答として再表示される
            connection.execute('''CREATE TABLE IF NOT EXISTS decision_changes (
                id INTEGER PRIMARY KEY, decision_id TEXT NOT NULL, event TEXT NOT NULL,
                recorded_at TEXT NOT NULL, note TEXT NOT NULL, before TEXT)''')
            connection.execute("CREATE INDEX IF NOT EXISTS decision_changes_withdrawn ON decision_changes(decision_id) WHERE event='withdraw'")
            # runs も同じく IF NOT EXISTS で足すだけで、user_version は上げない (理由は tasks と同じ)。
            # 開いた行 = closed_at が NULL。同じ run_id と role の開いた行は 1 つだけにする
            connection.execute('''CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, role TEXT NOT NULL, pane TEXT NOT NULL, socket TEXT NOT NULL,
                opened_at TEXT NOT NULL, closed_at TEXT)''')
            connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS runs_open ON runs(run_id, role) WHERE closed_at IS NULL')
            # messages も同じく足すだけ。本文は持たない (本文はファイルが運ぶ外部入力で、これは窓口側が取り込む写し)
            connection.execute('''CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, msg TEXT NOT NULL, tag TEXT NOT NULL, from_pane TEXT NOT NULL, req TEXT,
                state TEXT NOT NULL, wait TEXT, received_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(run_id, msg))''')
            # sessions も同じく IF NOT EXISTS で足すだけで、user_version は上げない (理由は tasks / runs と同じ)。
            # 開いた行 = closed_at が NULL。開いた状態で (cli, native_session_id) と (run_id, role, pane, socket) をそれぞれ一意にする
            connection.execute('''CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, role TEXT NOT NULL,
                req_id TEXT NOT NULL DEFAULT '', pane TEXT NOT NULL, socket TEXT NOT NULL,
                cli TEXT NOT NULL, native_session_id TEXT NOT NULL,
                opened_at TEXT NOT NULL, closed_at TEXT, close_reason TEXT NOT NULL DEFAULT '')''')
            columns = {row['name'] for row in connection.execute('PRAGMA table_info(sessions)')}
            for column in SESSION_METRICS:
                if column not in columns:
                    connection.execute(f'ALTER TABLE sessions ADD COLUMN {column} INTEGER')
            connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS sessions_open_native ON sessions(cli, native_session_id) WHERE closed_at IS NULL')
            connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS sessions_open_slot ON sessions(run_id, role, pane, socket) WHERE closed_at IS NULL')
            # posts も同じく IF NOT EXISTS で足すだけ (理由は tasks / runs と同じ)。依頼 thread への人の投稿を
            # 配送試行として記録する。状態遷移は proofs/DeliveryAttempt.lean で形式化済み
            connection.execute('''CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, body TEXT NOT NULL,
                classification TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'unreceived',
                target_run TEXT NOT NULL DEFAULT '', target_pane TEXT NOT NULL DEFAULT '',
                target_socket TEXT NOT NULL DEFAULT '', target_session TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL, received_at TEXT, received_by TEXT NOT NULL DEFAULT '')''')
            connection.execute('CREATE INDEX IF NOT EXISTS posts_task ON posts(task_id, id)')
            connection.execute("CREATE INDEX IF NOT EXISTS posts_unreceived ON posts(state) WHERE state='unreceived'")
            # pr_verifications も IF NOT EXISTS で足すだけ (理由は tasks / runs と同じ)。merge 後の stg/prod 確認の記録で、
            # 書き手は Cue 自身だけ。env は JSON 文字列 (NULL = 記録なし)、change の空文字 = 束ねない。旧 release に戻すとこの表は読まれない
            connection.execute('''CREATE TABLE IF NOT EXISTS pr_verifications (
                pr_key TEXT PRIMARY KEY, repo TEXT NOT NULL, number INTEGER NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL,
                change TEXT NOT NULL DEFAULT '', merged_at TEXT NOT NULL, updated_at TEXT NOT NULL, stg TEXT, prod TEXT)''')
            # send_log と completion_checks も IF NOT EXISTS で足すだけ (理由は tasks / runs と同じ)。本文列は持たない。
            # tasks への参照は持たず、task の有無や削除に記録が左右されない。性質は proofs/RecordLedger.lean で検査済み
            connection.execute('''CREATE TABLE IF NOT EXISTS send_log (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, at INTEGER NOT NULL, req TEXT NOT NULL, pane TEXT NOT NULL,
                cli TEXT NOT NULL, rc INTEGER NOT NULL, kind TEXT NOT NULL, session_id TEXT NOT NULL, mode TEXT NOT NULL,
                socket TEXT NOT NULL, UNIQUE(run_id, at, req, pane))''')
            connection.execute('''CREATE TABLE IF NOT EXISTS completion_checks (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, msg TEXT NOT NULL, target TEXT NOT NULL, head TEXT NOT NULL,
                evidence TEXT NOT NULL, exception_reason TEXT NOT NULL, recorded_at TEXT NOT NULL, UNIQUE(run_id, msg, target))''')
            if version != 2:
                connection.execute('PRAGMA user_version=2')

    def record_send(self, payload):
        """worker への送信 1 件を記録する。(run_id, at, req, pane) が同じで内容も同じなら何もせず、内容が違えば 409。"""
        optional = ('kind', 'session_id', 'mode', 'socket')
        object_fields(payload, ('run_id', 'at', 'req', 'pane', 'cli', 'rc'), optional)
        row = {name: text(payload[name], name, 200) for name in ('run_id', 'req', 'pane', 'cli')}
        row.update({name: text(payload.get(name, ''), name, 1024, empty=True) for name in optional})
        for name, low, high in (('at', 1, 2**63 - 1), ('rc', 0, 255)):
            if type(payload[name]) is not int or not low <= payload[name] <= high:
                raise AppError(400, f'{name} は {low} 以上 {high} 以下の整数を指定してください')
            row[name] = payload[name]
        key = (row['run_id'], row['at'], row['req'], row['pane'])
        query = 'SELECT * FROM send_log WHERE run_id=? AND at=? AND req=? AND pane=?'
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            stored = connection.execute(query, key).fetchone()
            if stored is None:
                connection.execute(f"INSERT INTO send_log({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
                stored = connection.execute(query, key).fetchone()
            elif any(stored[name] != value for name, value in row.items()):
                raise AppError(409, '同じ run_id / at / req / pane に内容の違う送信記録があります')
            return dict(stored)

    def record_completion_check(self, payload):
        """完了確認 1 件を (run_id, msg, target) ごとに置き換えて保存する。解除理由の記録は target が空。

        recorded_at 以外が同じ再送は何も書かず、最初の記録時刻を残す。
        """
        object_fields(payload, ('run_id', 'msg'), ('target', 'head', 'evidence', 'exception_reason', 'recorded_at'))
        row = {'run_id': text(payload['run_id'], 'run_id', 200), 'msg': text(payload['msg'], 'msg', 512)}
        for name, maximum in (('target', 2048), ('head', 46), ('evidence', 16000), ('exception_reason', 4000)):
            row[name] = text(payload.get(name, ''), name, maximum, empty=True)
        if row['exception_reason']:
            if not row['exception_reason'].strip():
                raise AppError(400, 'exception_reason は空白以外の文字を含めて指定してください')
            if row['target'] or row['head'] or row['evidence']:
                raise AppError(400, 'exception_reason は target / head / evidence と同時に指定できません')
        elif not row['target'].strip() or not row['evidence'].strip():
            raise AppError(400, 'target と evidence の組か exception_reason を指定してください')
        # draft の PR は現行の completion-checks と同じく draft の印 (と確認した head) を残す
        if row['head'] and not re.fullmatch('(draft )?[0-9a-f]{40}|draft', row['head']):
            raise AppError(400, 'head は 40 桁の小文字 16 進数、draft、draft <40 桁> のいずれかを指定してください')
        recorded_at = payload.get('recorded_at')
        recorded_at = cue_model.utc_now() if recorded_at is None else parse_iso_timestamp(recorded_at, 'recorded_at').isoformat()
        key = (row['run_id'], row['msg'], row['target'])
        query = 'SELECT * FROM completion_checks WHERE run_id=? AND msg=? AND target=?'
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            stored = connection.execute(query, key).fetchone()
            if stored is None or any(stored[name] != value for name, value in row.items()):
                row['recorded_at'] = recorded_at
                connection.execute(f"INSERT OR REPLACE INTO completion_checks({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
                stored = connection.execute(query, key).fetchone()
            return dict(stored)

    def _record_rows(self, table, filters, order):
        where = {name: value for name, value in filters.items() if value is not None}
        for name, value in where.items():
            text(value, name, 2048, empty=True)
        with self.db() as connection:
            # 読み取り専用では表を作らないので、この version が一度も書き込みで開いていない DB には表が無い
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return []
            clause = ' AND '.join(f'{name}=?' for name in where)
            return [dict(row) for row in connection.execute(f'SELECT * FROM {table} WHERE {clause} ORDER BY {order}', tuple(where.values()))]

    def sends(self, run_id, req=None):
        return {'sends': self._record_rows('send_log', {'run_id': run_id, 'req': req}, 'at,id')}

    def completion_checks(self, run_id, msg=None, target=None):
        return {'checks': self._record_rows('completion_checks', {'run_id': run_id, 'msg': msg, 'target': target}, 'id')}

    def record_pr_verification(self, payload, now=None):
        """PR の指定 env の確認状況を丸ごと置換して保存し、保存後の record を返す。入力が不正なら ValueError。
        他の env は残し、内容が同一なら書かず updated_at も変えない。"""
        data = cue_model.verify_payload(payload)
        stamp = cue_model.verify_stamp(datetime.fromtimestamp(time.time() if now is None else now, timezone.utc))
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            old = connection.execute('SELECT * FROM pr_verifications WHERE pr_key=?', (data['key'],)).fetchone()
            old = dict(old) if old else None
            # 既存行は外部から壊されうる。読めない値は引き継がず、payload か現在時刻で置き換える
            readable = old is not None and cue_model.verify_row_record(old) is not None
            kept = old or {}
            # title / change も verify_row_record と同じ基準 (verify_clean) で読めるものだけ引き継ぐ
            old_title = kept['title'] if cue_model.verify_clean(kept.get('title'), 200) and kept['title'] else None
            old_change = kept['change'] if cue_model.verify_clean(kept.get('change'), 200) else ''
            old_merged = kept.get('merged_at')
            try:
                cue_model.verify_time(old_merged, 'merged_at')
            except ValueError:
                old_merged = None
            if 'title' not in data and old_title is None:
                raise ValueError('新しい PR には title が必要です')
            row = {'pr_key': data['key'], 'repo': data['repo'], 'number': data['number'], 'url': data['url'],
                   'title': data.get('title', old_title),
                   'change': (data['change'] or '') if 'change' in data else old_change,
                   'merged_at': data.get('merged_at') or old_merged or stamp, 'updated_at': stamp,
                   'stg': (old or {}).get('stg'), 'prod': (old or {}).get('prod')}
            row[data['env_name']] = json.dumps(data['env'], ensure_ascii=False)
            if not readable or {**old, 'updated_at': stamp} != row:
                connection.execute(f"INSERT OR REPLACE INTO pr_verifications({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
            else:
                row = old
        record = cue_model.verify_row_record(row)
        assert record is not None  # 上で検査済みの値だけで組み立てているので読める
        return record

    def pr_verification_rows(self):
        """保存済みの record。readonly でも使え、表が無い旧 DB は空。壊れた行 (型・時刻) は捨て、壊れた env は捨てず「読めない」pending にする (兄弟 env と行は残す)。"""
        try:
            with self.db() as connection:
                rows = [dict(row) for row in connection.execute('SELECT * FROM pr_verifications')]
        except sqlite3.OperationalError as error:
            if 'no such table' in str(error):
                return []
            raise
        return [record for record in map(cue_model.verify_row_record, rows) if record]

    @contextmanager
    def db(self):
        target = Path(self.path).resolve().as_uri() + '?mode=ro' if self.readonly else self.path
        connection = sqlite3.connect(target, timeout=10, uri=self.readonly)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def backup(self, output):
        output = Path(output).expanduser().absolute()
        if output.resolve() == Path(self.path).resolve() or output.exists() or output.is_symlink():
            raise AppError(409, 'バックアップ先は既存ファイルや元 DB と別のパスを指定してください')
        descriptor, temporary = tempfile.mkstemp(prefix='.cue-backup-', dir=output.parent)
        os.close(descriptor)
        try:
            source = sqlite3.connect(Path(self.path).resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
            try:
                destination = sqlite3.connect(temporary)
                try:
                    source.backup(destination)
                    # 単一ファイルで復元できるよう、コピー元の WAL 設定を持ち込まない。
                    destination.execute('PRAGMA journal_mode=DELETE')
                    if destination.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                        raise AppError(500, 'バックアップの整合性を確認できませんでした')
                finally:
                    destination.close()
            finally:
                source.close()
            with open(temporary, 'rb') as handle:
                os.fsync(handle.fileno())
            try:
                os.link(temporary, output)
            except FileExistsError:
                raise AppError(409, 'バックアップ先が既に存在します') from None
        finally:
            for suffix in ('', '-wal', '-shm', '-journal'):
                try:
                    os.unlink(temporary + suffix)
                except FileNotFoundError:
                    pass
        return {'backup': str(output)}

    def backup_into(self, directory, keep):
        """directory へ日時の名前で控え、この形式の名前の控えを新しい順に keep 個だけ残す"""
        directory = Path(directory).expanduser().absolute()
        if keep < 1:
            raise AppError(400, '--keep は 1 以上を指定してください')
        # 外した外付けディスクの代わりに本体へ書かないよう、保存先は作らない
        if not directory.is_dir():
            raise AppError(400, 'バックアップ先のディレクトリがありません')
        lock = os.open(directory, os.O_RDONLY)
        try:
            # 同時に走ると互いの控えを古い物として消し合い、1個も残らないことがある
            fcntl.flock(lock, fcntl.LOCK_EX)
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
            result = self.backup(directory / f'cue-backup-{stamp}.sqlite3')
            # 時計が戻っていても、今作った控えは消さない。控えを --db で開いて使っている場合の元 DB も消さない
            kept = (Path(result['backup']), Path(self.path))
            others = sorted((path for path in directory.iterdir()
                             if BACKUP_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink()
                             and not any(path.samefile(other) for other in kept)),
                            key=lambda path: path.name, reverse=True)
            removed = others[keep - 1:]
            for path in removed:
                path.unlink(missing_ok=True)
        finally:
            os.close(lock)
        return {**result, 'removed': [str(path) for path in removed]}

    def changes(self, connection, identifier=None):
        """decision_id ごとの update / withdraw / undo の行 (同じ event の中では記録順)。identifier が無ければ全件"""
        where, params = (' WHERE decision_id=?', (identifier,)) if identifier else ('', ())
        found = {}
        # TUI が毎秒呼ぶ list() で変更前の payload まで読まないよう before は引かない
        for row in connection.execute(f'''SELECT id,decision_id,event,recorded_at,note FROM decision_changes{where}
                UNION ALL SELECT id,decision_id,event,recorded_at,NULL FROM answer_history{where or ' WHERE 1'} AND event='undo' ORDER BY id''', params * 2):
            found.setdefault(row['decision_id'], []).append(row)
        return found

    def fetch(self, connection, identifier):
        row = connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone()
        return self.public(row, self.changes(connection, identifier).get(identifier, []))

    def public(self, row, changes):
        if row is None:
            raise AppError(404, '案件が見つかりません')
        # files は指定時だけ保存する (既存行の canonical を変えないため)。読む側には常に配列で渡す
        item = {'files': [], **json.loads(row['payload'])}
        updates = [change for change in changes if change['event'] == 'update']
        withdrawn = next((change for change in changes if change['event'] == 'withdraw'), None)
        item.update(id=row['id'], created_at=row['created_at'], answer=None, revision=len(updates),
                    updated_at=updates[-1]['recorded_at'] if updates else None, update_note=updates[-1]['note'] if updates else None,
                    undo_count=sum(change['event'] == 'undo' for change in changes),
                    withdrawn={'note': withdrawn['note'], 'withdrawn_at': withdrawn['recorded_at']} if withdrawn else None)
        if row['choice'] is not None:
            item['answer'] = {
                'choice': row['choice'], 'memo': row['memo'], 'decided_at': row['decided_at'], 'status': row['status'],
                'reason': row['reason'], 'next_step': row['next_step'], 'reported_at': row['reported_at'],
                'lease_until': row['lease_until'],
                'can_undo': row['status'] == 'pending' and row['worker'] is None and row['token'] is None and row['lease_until'] is None,
            }
        return item

    def stamp(self, connection, identifier, previous=''):
        latest = connection.execute('SELECT MAX(recorded_at) FROM answer_history WHERE decision_id=?', (identifier,)).fetchone()[0]
        return timestamp_after(max(previous, latest or ''))

    def record(self, connection, row, event):
        connection.execute('INSERT INTO answer_history(decision_id,event,recorded_at,answer) VALUES(?,?,?,?)',
                           (row['id'], event, self.stamp(connection, row['id'], max(row['decided_at'] or '', row['reported_at'] or '')), json.dumps(self.public(row, [])['answer'], ensure_ascii=False)))

    def active(self, row, token):
        self.public(row, [])
        text(token, 'token', 200)
        now = time.time()
        if not token.isascii() or row['status'] != 'processing' or not row['token'] or not secrets.compare_digest(row['token'], token) or row['lease_until'] is None or row['lease_until'] <= now:
            raise AppError(409, 'claim token が無効または期限切れです')
        return now

    def add(self, payload):
        item = validate_request(payload)
        expected = canonical(item)
        identifier = uuid.uuid4().hex
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if 'request_key' in item:
                row = connection.execute('SELECT * FROM decisions WHERE request_key=?', (item['request_key'],)).fetchone()
                if row:
                    changes = self.changes(connection, row['id']).get(row['id'], [])
                    if any(change['event'] == 'withdraw' for change in changes):
                        raise AppError(409, 'この request_key の判断は取り下げ済みです。置き換えるときは新しい request_key で add してください')
                    # update 前の内容での再送も同じ依頼として受ける
                    known = [row['payload']] + [value for value, in connection.execute("SELECT before FROM decision_changes WHERE decision_id=? AND event='update'", (row['id'],))]
                    if expected not in [canonical(json.loads(value)) for value in known]:
                        raise AppError(409, '同じ request_key に異なる依頼が登録されています')
                    return self.public(row, changes)
            connection.execute('INSERT INTO decisions(id,created_at,payload,request_key) VALUES(?,?,?,?)', (identifier, cue_model.utc_now(), expected, item.get('request_key')))
        return self.get(identifier)

    def list(self, include_withdrawn=False):
        with self.db() as connection:
            # 履歴と本文を同じ読み取り時点にそろえる
            connection.execute('BEGIN')
            changes = self.changes(connection)
            items = [self.public(row, changes.get(row['id'], [])) for row in connection.execute('SELECT * FROM decisions ORDER BY created_at,id')]
        # 窓口は answer が null の判断を未判断として人に案内するため、取り下げ済みは既定で外す
        return [item for item in items if include_withdrawn or item['withdrawn'] is None]

    def ready(self, key_prefix=None):
        clause, params = prefix_clause(key_prefix)
        with self.db() as connection:
            return [row['id'] for row in connection.execute("SELECT id FROM decisions WHERE (status='pending' OR (status='processing' AND lease_until<=?))" + NOT_WITHDRAWN + clause + " ORDER BY decided_at,id", (time.time(), *params))]

    def get(self, identifier):
        with self.db() as connection:
            connection.execute('BEGIN')
            return self.fetch(connection, identifier)

    def answer(self, identifier, payload):
        object_fields(payload, ('choice',), ('memo', 'revision', 'undo_count'))
        choice = text(payload['choice'], '回答', 64)
        memo = text(payload.get('memo', ''), 'メモ', 2000, empty=True)
        # null を未指定扱いにすると、古いバージョンへの回答が黙って通る
        for name in ('revision', 'undo_count'):
            if name in payload and (type(payload[name]) is not int or payload[name] < 0):
                raise AppError(400, f'{name} は 0 以上の整数を指定してください')
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            item = self.fetch(connection, identifier)
            if item['withdrawn'] is not None:
                raise AppError(409, 'この判断は取り下げられました')
            if item['answer'] is not None:
                raise AppError(409, '別の画面で判断済みです。入力は保存していません')
            if payload.get('revision', item['revision']) != item['revision']:
                raise AppError(409, '内容が更新されています。最新の内容を確認してから回答してください')
            # 取り消しは revision を変えないので、離れた画面から遅れて届いた取り消し前の回答は revision では断れない
            if payload.get('undo_count', item['undo_count']) != item['undo_count']:
                raise AppError(409, '回答が取り消されています。最新の内容を確認してから回答してください')
            if choice not in {option['id'] for option in item['options']}:
                raise AppError(400, '選択した候補が見つかりません')
            connection.execute("UPDATE decisions SET choice=?,memo=?,decided_at=?,status='pending' WHERE id=? AND choice IS NULL", (choice, memo, self.stamp(connection, identifier), identifier))
            # task の lane はここで書かない。回答済みは decisions 表の事実として残り、reconciler が写す
        return self.get(identifier)

    def undo(self, identifier, payload):
        object_fields(payload, ('decided_at',))
        expected = text(payload['decided_at'], 'decided_at', 64)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone()
            answer = self.public(row, [])['answer']
            if not answer or not answer['can_undo'] or row['decided_at'] != expected:
                raise AppError(409, '回答が変更済み、または処理開始済みのため取り消せません')
            self.record(connection, row, 'undo')
            connection.execute('UPDATE decisions SET choice=NULL,memo=NULL,decided_at=NULL,status=NULL WHERE id=?', (identifier,))
        return self.get(identifier)

    def update(self, identifier, payload):
        object_fields(payload, ('note', 'changes'))
        note = text(payload['note'], 'note', 2000)
        changes = payload['changes']
        if isinstance(changes, dict) and 'request_key' in changes:
            raise AppError(400, 'request_key は変更できません。別の依頼は新しい request_key で add してください')
        object_fields(changes, (), CHANGEABLE_FIELDS)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone()
            item = self.public(row, self.changes(connection, identifier).get(identifier, []))
            if item['withdrawn'] is not None:
                raise AppError(409, 'この判断は取り下げ済みのため更新できません')
            if item['answer'] is not None:
                raise AppError(409, '回答済みの判断は更新できません。回答を確認してください')
            before = canonical(json.loads(row['payload']))
            after = canonical(validate_request({**json.loads(row['payload']), **changes}))
            if after == before:
                return item
            connection.execute('UPDATE decisions SET payload=? WHERE id=? AND choice IS NULL', (after, identifier))
            connection.execute("INSERT INTO decision_changes(decision_id,event,recorded_at,note,before) VALUES(?,'update',?,?,?)", (identifier, cue_model.utc_now(), note, before))
            return self.fetch(connection, identifier)

    def withdraw(self, identifier, payload):
        object_fields(payload, ('note',))
        note = text(payload['note'], 'note', 2000)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            item = self.fetch(connection, identifier)
            if item['withdrawn'] is not None:
                return item
            # claim は回答済みしか拾わないので、未回答に限れば処理中の worker と重ならない
            if item['answer'] is not None:
                raise AppError(409, '回答済みの判断は取り下げられません。claim 中なら token を持つ worker が report または complete で閉じてください')
            connection.execute("INSERT INTO decision_changes(decision_id,event,recorded_at,note) VALUES(?,'withdraw',?,?)", (identifier, cue_model.utc_now(), note))
            return self.fetch(connection, identifier)

    def file(self, identifier, index, root):
        """登録済みの files[index] を表示のたびに読む。任意のパスは受けない"""
        files = self.get(identifier)['files']
        if not 0 <= index < len(files):
            raise AppError(404, 'ファイルが見つかりません')
        return {**files[index], 'content': read_text_file(files[index]['path'], root)}

    def check_decision(self, connection, item):
        if item.get('decision_id') and not connection.execute('SELECT 1 FROM decisions WHERE id=?', (item['decision_id'],)).fetchone():
            raise AppError(404, '関連する判断が見つかりません')

    def add_task(self, payload):
        self.refuse_lane(payload)
        object_fields(payload, ('id', 'title', 'kind', 'done_when'), ('request', 'pane', 'run', 'result', 'remaining', 'decision_id'))
        item = validate_task(payload)
        item = {'request': '', 'pane': '', 'run': '', 'result': '', 'remaining': '', 'decision_id': None, **item}
        created = None
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            self.check_decision(connection, item)
            row = connection.execute('SELECT * FROM tasks WHERE id=?', (item['id'],)).fetchone()
            if row:
                if any(row[key] != item[key] for key in TASK_IDENTITY):
                    raise AppError(409, '同じ id に異なる task が登録されています')
                return dict(row)
            # 再送は既存を返す約束なので、規則の検査は新規に作る場合だけ行う (この規則より前の行への再送を断らない)
            check_task_rules(item['kind'], item['done_when'], item['decision_id'])
            now = cue_model.utc_now()
            # 新しい task は todo で始まり、以後の lane は reconciler が写す
            names = ','.join(('id', *TASK_FIELDS, 'lane', 'created_at', 'updated_at'))
            connection.execute(f'INSERT INTO tasks({names}) VALUES({",".join("?" * (len(TASK_FIELDS) + 4))})',
                               (item['id'], *(item[key] for key in TASK_FIELDS), 'todo', now, now))
            created = dict(connection.execute('SELECT * FROM tasks WHERE id=?', (item['id'],)).fetchone())
        if not self.suppress_task_created_otel:
            cue_otel._emit_task_created(created['kind'], source='add_task')
        return created

    @staticmethod
    def refuse_lane(payload):
        # 断る場所は CLI でなく Store: HTTP でもスクリプトでも、lane と machine を書く経路を reconcile_lane に絞る
        if isinstance(payload, dict) and ('lane' in payload or 'machine' in payload):
            raise AppError(400, LANE_REFUSED)

    def update_task(self, identifier, payload):
        self.refuse_lane(payload)
        object_fields(payload, (), TASK_FIELDS)
        if not payload:
            raise AppError(400, '更新する項目を指定してください')
        item = validate_task(payload)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM tasks WHERE id=?', (identifier,)).fetchone()
            if not row:
                raise AppError(404, 'task が見つかりません')
            self.check_decision(connection, item)
            # 規則に関わる項目を書き換えるときだけ、書き換え後の行で検査する。result などの更新は止めない
            if {'kind', 'done_when', 'decision_id'} & item.keys():
                after = {**dict(row), **item}
                check_task_rules(after['kind'], after['done_when'], after['decision_id'])
            columns = ''.join(f'{key}=?,' for key in item)
            connection.execute(f'UPDATE tasks SET {columns}updated_at=? WHERE id=?',
                               (*item.values(), timestamp_after(row['updated_at']), identifier))
            return dict(connection.execute('SELECT * FROM tasks WHERE id=?', (identifier,)).fetchone())

    def reconcile_lane(self, identifier, lane, machine='', expect=None, *, pane=None, expect_pane=None,
                       expect_machine=None, expect_run=None, expect_request=None, expect_kind=None,
                       expect_remaining=None, expect_decision_id=None, expect_updated_at=None,
                       bulk_decision_id=None, require_no_remaining=False):
        """reconciler が観測した値が現在も一致する場合だけ、指定された担当の欄をまとめて書く。"""
        for name, value, optional in (('lane', lane, False), ('--from', expect, True)):
            if value not in LANES and not (optional and value is None):
                raise AppError(400, f'{name} は ' + ' / '.join(LANES) + ' のいずれかを指定してください')
        machine = text(machine, 'machine', TASK_LIMITS['machine'], empty=True)
        if pane is not None:
            text(pane, 'pane', TASK_LIMITS['pane'], empty=True)
            if any(value is None for value in (expect, expect_pane, expect_machine)):
                raise AppError(400, '--pane には --from、--from-pane、--from-machine が必要です')
        scope = (expect_run, expect_request, expect_kind)
        if scope != (None, None, None) and None in scope:
            raise AppError(400, '--from-run、--from-request、--from-kind は一緒に指定してください')
        if expect_kind is not None and expect_kind not in (*TASK_KINDS, ''):
            raise AppError(400, '--from-kind は ' + ' / '.join(TASK_KINDS) + ' または空文字を指定してください')
        conditions = {'lane': expect, 'pane': expect_pane, 'machine': expect_machine,
                      'run': expect_run, 'request': expect_request, 'kind': expect_kind}
        for key in ('pane', 'machine', 'run', 'request'):
            if conditions[key] is not None:
                text(conditions[key], '--from-' + key, TASK_LIMITS[key], empty=True)
        conditions = {key: value for key, value in conditions.items() if value is not None}
        snapshot = (expect_remaining, expect_decision_id, expect_updated_at)
        if snapshot != (None, None, None):
            if None in snapshot:
                raise AppError(400, '--from-remaining、--from-decision-id、--from-updated-at は一緒に指定してください')
            conditions.update(validate_task({'remaining': expect_remaining, 'decision_id': expect_decision_id}))
            conditions['updated_at'] = text(expect_updated_at, '--from-updated-at', 64)
        if bulk_decision_id is not None:
            # 一括クローズの根拠は、その判断自身に紐付く task の done でのみ使う (下の SQL で choice と状態を確認する)
            bulk_decision_id = text(bulk_decision_id, '--bulk-decision', 64)
            if lane != 'done' or expect_remaining is None:
                raise AppError(400, '--bulk-decision は --from-remaining と一緒に done への遷移でのみ指定してください')
            if expect_decision_id != bulk_decision_id:
                raise AppError(400, '--bulk-decision は --from-decision-id と同じ判断を指定してください')
        if require_no_remaining and lane != 'done':
            raise AppError(400, '--require-no-remaining は done への遷移でのみ指定してください')
        where = 'id=?' + ''.join(f' AND {key} IS ?' for key in conditions)
        extra_params = []
        if require_no_remaining:
            where += NO_REMAINING_SQL
            extra_params.extend(NO_REMAINING_DELIMITERS)
        if expect_remaining is not None and lane == 'done':
            # 紐付いた判断の状態は task の更新時刻と独立して変わる。
            where += ''' AND (decision_id IS NULL OR EXISTS (
                SELECT 1 FROM decisions WHERE id=tasks.decision_id AND (status='completed' OR EXISTS (
                    SELECT 1 FROM decision_changes WHERE decision_id=tasks.decision_id AND event='withdraw'
                ))
            )'''
            if bulk_decision_id is not None:
                # 一括クローズの根拠自身は、閉じる作業の完了を待つ間 blocked で残る (ADR-295 追補)。
                # 根拠がその判断で choice と状態が合うときだけ未完了でも通す。確認は同じ transaction の SQL で行う
                where += ''' OR (decision_id=? AND EXISTS (
                    SELECT 1 FROM decisions WHERE id=tasks.decision_id AND choice='bulk_close'
                        AND status IN ('processing', 'blocked', 'completed')
                ))'''
                extra_params.append(bulk_decision_id)
            where += ')'
        params = (identifier, *conditions.values(), *extra_params)
        assignment = {'lane': lane, 'machine': machine}
        # doing 以外に移すときは claim を解除する (claim した行だけが doing と claimed_by / claimed_at を持つ)。
        # result を記録して done にする従来フローでも同じ経路を通る
        if lane != 'doing':
            assignment['claimed_by'] = ''
            assignment['claimed_at'] = ''
        if pane is not None:
            assignment['pane'] = pane
        columns = ','.join(f'{key}=?' for key in assignment)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute(f'SELECT * FROM tasks WHERE {where}', params).fetchone()
            if not row:
                current = connection.execute('SELECT lane FROM tasks WHERE id=?', (identifier,)).fetchone()
                if not current:
                    raise AppError(404, 'task が見つかりません')
                if conditions.keys() == {'lane'} and not require_no_remaining:
                    raise LaneConflict(409, f'lane が違うため書きませんでした (今は {current["lane"]}、--from は {expect})')
                raise LaneConflict(409, 'task が比較条件と一致しないため書きませんでした')
            # 再試行で同じ担当を書き込む場合は活動時刻を進めない。
            if pane is not None and all(row[key] == value for key, value in assignment.items()):
                return dict(row)
            connection.execute(f'UPDATE tasks SET {columns},updated_at=? WHERE {where}',
                               (*assignment.values(), timestamp_after(row['updated_at']), *params))
            return dict(connection.execute('SELECT * FROM tasks WHERE id=?', (identifier,)).fetchone())

    def delete_task(self, identifier):
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if not connection.execute('DELETE FROM tasks WHERE id=?', (identifier,)).rowcount:
                raise AppError(404, 'task が見つかりません')
            connection.execute('DELETE FROM posts WHERE task_id=?', (identifier,))
            if _table_exists(connection, 'check_tasks'):
                connection.execute('DELETE FROM check_tasks WHERE task_id=?', (identifier,))
        return {'deleted': identifier}

    def open_run(self, payload):
        object_fields(payload, ('run_id', 'role', 'pane', 'socket'), ())
        # text() でサロゲートも断る。socket のパスに decode できないバイトがあると SQLite が bind できない
        for key, value in payload.items():
            text(value, key, 200)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if connection.execute('SELECT 1 FROM runs WHERE run_id=? AND role=? AND closed_at IS NULL', (payload['run_id'], payload['role'])).fetchone():
                raise AppError(409, '同じ run_id と role の開いた run があります')
            cursor = connection.execute('INSERT INTO runs(run_id,role,pane,socket,opened_at) VALUES(?,?,?,?,?)',
                                        (payload['run_id'], payload['role'], payload['pane'], payload['socket'], cue_model.utc_now()))
            return dict(connection.execute('SELECT * FROM runs WHERE id=?', (cursor.lastrowid,)).fetchone())

    def close_run(self, run_id, role):
        text(run_id, 'run_id', 200)
        text(role, 'role', 200)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT id FROM runs WHERE run_id=? AND role=? AND closed_at IS NULL', (run_id, role)).fetchone()
            if not row:
                raise AppError(404, '開いた run が見つかりません')
            connection.execute('UPDATE runs SET closed_at=? WHERE id=?', (cue_model.utc_now(), row['id']))
            return dict(connection.execute('SELECT * FROM runs WHERE id=?', (row['id'],)).fetchone())

    def open_run_ids(self, pane, socket):
        # 長さの検査をする runs() と違い、env の値をそのまま引く (長すぎる値は行に当たらないだけ)
        with self.db() as connection:
            return sorted({row['run_id'] for row in connection.execute('SELECT run_id FROM runs WHERE pane=? AND socket=? AND closed_at IS NULL', (pane, socket))})

    def runs(self, run_id=None, pane=None, socket=None, include_closed=False):
        if run_id is None and (pane is None or socket is None):
            raise AppError(400, '--run-id か、--pane と --socket の組を指定してください')
        if run_id is not None and (pane is not None or socket is not None):
            raise AppError(400, '--run-id と --pane / --socket は同時に指定できません')
        for name, value in (('run_id', run_id), ('pane', pane), ('socket', socket)):
            if value is not None:
                text(value, name, 200)
        where, values = ('run_id=?', (run_id,)) if run_id is not None else ('pane=? AND socket=?', (pane, socket))
        with self.db() as connection:
            rows = connection.execute(f"SELECT * FROM runs WHERE {where}{'' if include_closed else ' AND closed_at IS NULL'} ORDER BY id", values)
            return {'runs': [dict(row) for row in rows]}

    def open_session(self, payload):
        object_fields(payload, ('run_id', 'role', 'pane', 'socket', 'cli', 'native_session_id'), ('req_id',))
        run_id = text(payload['run_id'], 'run_id', 200)
        role = text(payload['role'], 'role', 64)
        if role not in SESSION_ROLES:
            raise AppError(400, 'role は ' + ' / '.join(SESSION_ROLES) + ' のいずれかを指定してください')
        req_id = text(payload.get('req_id', ''), 'req_id', 200, empty=True)
        pane = text(payload['pane'], 'pane', 200)
        socket = text(payload['socket'], 'socket', 200)
        cli = text(payload['cli'], 'cli', 64)
        if cli not in SESSION_CLIS:
            raise AppError(400, 'cli は ' + ' / '.join(SESSION_CLIS) + ' のいずれかを指定してください')
        native_session_id = text(payload['native_session_id'], 'native_session_id', 200)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if connection.execute('SELECT 1 FROM sessions WHERE cli=? AND native_session_id=? AND closed_at IS NULL', (cli, native_session_id)).fetchone():
                raise AppError(409, '同じ cli と native_session_id の開いた session があります')
            if connection.execute('SELECT 1 FROM sessions WHERE run_id=? AND role=? AND pane=? AND socket=? AND closed_at IS NULL', (run_id, role, pane, socket)).fetchone():
                raise AppError(409, '同じ run_id・role・pane・socket の開いた session があります')
            try:
                cursor = connection.execute(
                    'INSERT INTO sessions(run_id,role,req_id,pane,socket,cli,native_session_id,opened_at) VALUES(?,?,?,?,?,?,?,?)',
                    (run_id, role, req_id, pane, socket, cli, native_session_id, cue_model.utc_now()),
                )
            except sqlite3.IntegrityError:
                raise AppError(409, '同じ条件の開いた session があります') from None
            return dict(connection.execute('SELECT * FROM sessions WHERE id=?', (cursor.lastrowid,)).fetchone())

    def close_session(self, *, row_id=None, cli=None, native_session_id=None, run_id=None, pane=None, socket=None, role=None, reason=None):
        reason = text(reason, 'reason', 64)
        if reason not in SESSION_CLOSE_REASONS:
            raise AppError(400, 'reason は ' + ' / '.join(SESSION_CLOSE_REASONS) + ' のいずれかを指定してください')
        has_native = cli is not None or native_session_id is not None
        has_slot = any(value is not None for value in (run_id, pane, socket, role))
        if has_native and has_slot:
            raise AppError(400, '--session-id / --cli と --pane / --socket / --run-id は同時に指定できません')
        if row_id is not None:
            if has_native or has_slot:
                raise AppError(400, '--id は他の session 選択条件と同時に指定できません')
            if type(row_id) is not int or not 1 <= row_id < 2**63:
                raise AppError(400, 'id は正の SQLite 整数を指定してください')
            where, params = 'id=?', (row_id,)
        elif has_native:
            if cli is None or native_session_id is None:
                raise AppError(400, '--session-id と --cli は一緒に指定してください')
            cli = text(cli, 'cli', 64)
            if cli not in SESSION_CLIS:
                raise AppError(400, 'cli は ' + ' / '.join(SESSION_CLIS) + ' のいずれかを指定してください')
            native_session_id = text(native_session_id, 'native_session_id', 200)
            where, params = 'cli=? AND native_session_id=?', (cli, native_session_id)
        elif has_slot:
            if pane is None or socket is None or run_id is None:
                raise AppError(400, '--pane・--socket・--run-id は一緒に指定してください')
            run_id = text(run_id, 'run_id', 200)
            pane = text(pane, 'pane', 200)
            socket = text(socket, 'socket', 200)
            if role is not None:
                role = text(role, 'role', 64)
                if role not in SESSION_ROLES:
                    raise AppError(400, 'role は ' + ' / '.join(SESSION_ROLES) + ' のいずれかを指定してください')
                where, params = 'run_id=? AND role=? AND pane=? AND socket=?', (run_id, role, pane, socket)
            else:
                where, params = 'run_id=? AND pane=? AND socket=?', (run_id, pane, socket)
        else:
            raise AppError(400, '--id、--session-id と --cli の組、または --pane・--socket・--run-id の組を指定してください')
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            rows = connection.execute(f'SELECT id FROM sessions WHERE {where} AND closed_at IS NULL', params).fetchall()
            if not rows:
                raise AppError(404, '開いた session が見つかりません')
            if len(rows) > 1:
                raise AppError(409, '複数の開いた session が一致します。--role か --session-id と --cli で絞り込んでください')
            target_id = rows[0]['id']
            connection.execute('UPDATE sessions SET closed_at=?, close_reason=? WHERE id=? AND closed_at IS NULL',
                               (cue_model.utc_now(), reason, target_id))
            return dict(connection.execute('SELECT * FROM sessions WHERE id=?', (target_id,)).fetchone())

    def sample_session(self, session_id, observed_at, *, turn_count=None, input_tokens=None):
        if type(session_id) is not int or not 1 <= session_id < 2**63:
            raise AppError(400, 'id は正の SQLite 整数を指定してください')
        if turn_count is None and input_tokens is None:
            raise AppError(400, 'turn_count または input_tokens を指定してください')
        for name, value in (('turn_count', turn_count), ('input_tokens', input_tokens)):
            if value is not None and (type(value) is not int or not 0 <= value < 2**63):
                raise AppError(400, f'{name} は非負の SQLite 整数を指定してください')
        observed = parse_iso_timestamp(observed_at, 'observed_at')
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            session = connection.execute('SELECT opened_at, closed_at FROM sessions WHERE id=?', (session_id,)).fetchone()
            if session is None:
                raise AppError(404, 'session が見つかりません')
            if session['closed_at'] is not None and observed > parse_iso_timestamp(session['closed_at'], 'closed_at'):
                raise AppError(409, 'observed_at が session の終了時刻より後です')
            if observed > parse_iso_timestamp(cue_model.utc_now(), 'now'):
                raise AppError(400, 'observed_at が現在時刻より後です')
            age = observed - parse_iso_timestamp(session['opened_at'], 'opened_at')
            elapsed = max(0, age.days * 86400 + age.seconds)
            connection.execute('''UPDATE sessions SET
                turn_count=COALESCE(MAX(turn_count, :turns), turn_count, :turns),
                input_tokens=COALESCE(MAX(input_tokens, :tokens), input_tokens, :tokens),
                elapsed_seconds=MAX(COALESCE(elapsed_seconds, 0), :elapsed)
                WHERE id=:id''', {'turns': turn_count, 'tokens': input_tokens, 'elapsed': elapsed, 'id': session_id})
            return dict(connection.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone())

    def sessions(self, *, run_id=None, cli=None, open_only=False, since=None, until=None):
        clauses = []
        params = []
        if run_id is not None:
            clauses.append('run_id=?')
            params.append(text(run_id, 'run_id', 200))
        if cli is not None:
            cli = text(cli, 'cli', 64)
            if cli not in SESSION_CLIS:
                raise AppError(400, 'cli は ' + ' / '.join(SESSION_CLIS) + ' のいずれかを指定してください')
            clauses.append('cli=?')
            params.append(cli)
        if open_only:
            clauses.append('closed_at IS NULL')
        since_dt = parse_iso_timestamp(since, 'since') if since is not None else None
        until_dt = parse_iso_timestamp(until, 'until') if until is not None else None
        if since_dt is not None and until_dt is not None and since_dt > until_dt:
            raise AppError(400, 'since は until 以下を指定してください')
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        with self.db() as connection:
            rows = [dict.fromkeys(SESSION_METRICS) | dict(row)
                    for row in connection.execute(f'SELECT * FROM sessions{where} ORDER BY id', params)]
        if since_dt is not None or until_dt is not None:
            filtered = []
            for row in rows:
                opened_dt = datetime.fromisoformat(row['opened_at']).astimezone(timezone.utc)
                closed_dt = datetime.fromisoformat(row['closed_at']).astimezone(timezone.utc) if row['closed_at'] is not None else None
                if since_dt is not None and closed_dt is not None and closed_dt < since_dt:
                    continue
                if until_dt is not None and opened_dt > until_dt:
                    continue
                filtered.append(row)
            rows = filtered
        return {'sessions': rows}

    def _message_fields(self, payload):
        object_fields(payload, ('run_id', 'msg', 'state'), ('wait', 'req'))
        text(payload['run_id'], 'run_id', 200)
        text(payload['msg'], 'msg', 200)
        found = MSG_NAME.fullmatch(payload['msg'])
        if not found:
            raise AppError(400, 'msg の形が不正です')
        if payload['state'] not in MSG_STATES:
            raise AppError(400, 'state は ' + ' / '.join(MSG_STATES) + ' のいずれかを指定してください')
        wait = payload.get('wait')
        if (payload['state'] == 'held') != (wait is not None):
            raise AppError(400, 'wait は state が held のときだけ必要です')
        if wait is not None and (len(text(wait, 'wait', 500)) > 500 or not MSG_WAIT.fullmatch(wait)):
            raise AppError(400, 'wait は decision= / pr= / msg= の形で指定してください')
        req = payload.get('req')
        if req is not None and (len(text(req, 'req', 200)) > 200 or not MSG_REQ.fullmatch(req)):
            raise AppError(400, 'req の形が不正です')
        return found.group(1), found.group(2)

    def import_message(self, payload):
        tag, sender = self._message_fields(payload)
        now = cue_model.utc_now()
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            cursor = connection.execute('INSERT INTO messages(run_id,msg,tag,from_pane,req,state,wait,received_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id,msg) DO NOTHING',
                                        (payload['run_id'], payload['msg'], tag, sender, payload.get('req'), payload['state'], payload.get('wait'), now, now))
            row = connection.execute('SELECT * FROM messages WHERE run_id=? AND msg=?', (payload['run_id'], payload['msg'])).fetchone()
            return {'imported': bool(cursor.rowcount), 'message': dict(row)}

    def _upsert_message(self, connection, payload, tags, now, *, touch=True):
        tag, sender = tags
        connection.execute('''INSERT INTO messages(run_id,msg,tag,from_pane,req,state,wait,received_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(run_id,msg) DO UPDATE SET state=excluded.state, wait=excluded.wait, updated_at=excluded.updated_at, req=COALESCE(excluded.req, req)
            WHERE ? OR state IS NOT excluded.state OR wait IS NOT excluded.wait OR req IS NOT COALESCE(excluded.req, req)''',
                            (payload['run_id'], payload['msg'], tag, sender, payload.get('req'), payload['state'], payload.get('wait'), now, now, touch))

    def move_message(self, payload):
        tags = self._message_fields(payload)
        now = cue_model.utc_now()
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            self._upsert_message(connection, payload, tags, now)
            return dict(connection.execute('SELECT * FROM messages WHERE run_id=? AND msg=?', (payload['run_id'], payload['msg'])).fetchone())

    def sync_messages(self, run_id, inbox):
        text(run_id, 'run_id', 200)
        with self.db() as connection:
            # 読み取りの前に lock を取り、先に走査した同期が後から新しい結果を上書きするのを防ぐ。
            connection.execute('BEGIN IMMEDIATE')
            messages = inbox_messages(inbox)
            now = cue_model.utc_now()
            for msg, (tags, fields) in messages.items():
                self._upsert_message(connection, {'run_id': run_id, 'msg': msg, **fields}, tags, now, touch=False)
            active = connection.execute("SELECT id,msg FROM messages WHERE run_id=? AND state!='done'", (run_id,))
            done_ids = [(now, row['id']) for row in active if row['msg'] not in messages]
            connection.executemany("UPDATE messages SET state='done', wait=NULL, updated_at=? WHERE id=?", done_ids)
            return {'targets': len(messages), 'done': len(done_ids)}

    def messages(self, run_id, state=None):
        text(run_id, 'run_id', 200)
        if state is not None and state not in MSG_STATES:
            raise AppError(400, 'state は ' + ' / '.join(MSG_STATES) + ' のいずれかを指定してください')
        with self.db() as connection:
            rows = connection.execute('SELECT * FROM messages WHERE run_id=?' + ('' if state is None else ' AND state=?') + ' ORDER BY id', (run_id,) if state is None else (run_id, state))
            return {'messages': [dict(row) for row in rows]}

    def affiliation(self):
        """所属記録の観測用に runs と sessions の全行を返す (Board の所属マップと run タイムライン)。"""
        with self.db() as connection:
            runs = [dict(row) for row in connection.execute('SELECT * FROM runs ORDER BY id')]
            sessions = [dict(row) for row in connection.execute('SELECT * FROM sessions ORDER BY id')]
        return {'runs': runs, 'sessions': sessions}

    def posts(self, task_id=None):
        with self.db() as connection:
            if task_id is None:
                rows = connection.execute('SELECT * FROM posts ORDER BY id')
            else:
                rows = connection.execute('SELECT * FROM posts WHERE task_id=? ORDER BY id', (task_id,))
            return {'posts': [dict(row) for row in rows]}

    def unread(self):
        """未読は新しい仕組みではなく既存状態の表示: 未受領の配送試行と未回答の判断待ちの件数 (設計 Q9)。"""
        with self.db() as connection:
            posts = connection.execute("SELECT COUNT(*) FROM posts WHERE state='unreceived'").fetchone()[0]
        decisions = sum(1 for item in self.list() if item['answer'] is None)
        return {'posts': posts, 'decisions': decisions}

    def create_post(self, task_id, payload):
        """依頼 thread への人の投稿を配送試行として記録する (設計 Q6 / Q12 / Q13)。

        分類は投稿時点の lane が人待ちかどうかだけから導き、投稿者は選ばない。宛先は
        依頼の担当 pane (tasks.pane) を引き、同じ run の所属記録でその pane に開いている
        worker / cue_worker session が一意に定まる場合だけ、その写しを記録する。
        担当 pane が空・該当なし・複数ある場合は宛先なしで、未受領のまま残る。
        状態遷移の性質は proofs/DeliveryAttempt.lean で検査済み (宛先の導出規則は
        モデルの外。モデルは宛先を与えられるものとして扱う)。
        """
        object_fields(payload, ('body',), ())
        body = text(payload['body'], 'body', 4000)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            task = connection.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not task:
                raise AppError(404, 'task が見つかりません')
            classification = 'expected' if task['lane'] in WAITING_LANES else 'unexpected'
            target = {'target_run': '', 'target_pane': '', 'target_socket': '', 'target_session': ''}
            if task['run'] and task['pane']:
                sessions = connection.execute(
                    "SELECT * FROM sessions WHERE run_id=? AND pane=? AND role IN ('worker','cue_worker') AND closed_at IS NULL ORDER BY id",
                    (task['run'], task['pane'])).fetchall()
                if len(sessions) == 1:
                    session = sessions[0]
                    target = {'target_run': session['run_id'], 'target_pane': session['pane'],
                              'target_socket': session['socket'], 'target_session': session['native_session_id']}
            cursor = connection.execute(
                'INSERT INTO posts(task_id,body,classification,state,target_run,target_pane,target_socket,target_session,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
                (task_id, body, classification, 'unreceived', target['target_run'], target['target_pane'],
                 target['target_socket'], target['target_session'], cue_model.utc_now()))
            return dict(connection.execute('SELECT * FROM posts WHERE id=?', (cursor.lastrowid,)).fetchone())

    def receive_post(self, post_id, payload):
        """配送試行の受領を記録する。完全 Pull 配送側が宛先 worker の受領を確認したときに呼ぶ接続点で、
        worker inbox ファイルへの実体化は Cue の外にある。任意の task_id が渡された場合は対象 post の
        task_id と一致することを検証し、id 再利用による stale ack を 409 で拒否する。受領済みへの
        再受領も 409 (proofs/DeliveryAttempt.lean の receivedIsTerminal)。"""
        object_fields(payload, (), ('received_by', 'task_id'))
        received_by = text(payload.get('received_by', ''), 'received_by', 200, empty=True)
        expected_task_id = text(payload['task_id'], 'task_id', 200) if 'task_id' in payload else None
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM posts WHERE id=?', (post_id,)).fetchone()
            if not row:
                raise AppError(404, '配送試行が見つかりません')
            if expected_task_id is not None and row['task_id'] != expected_task_id:
                raise AppError(409, '配送試行の task_id が一致しません')
            if row['state'] != 'unreceived':
                raise AppError(409, 'この配送試行は受領済みです')
            connection.execute("UPDATE posts SET state='received', received_at=?, received_by=? WHERE id=? AND state='unreceived'",
                               (cue_model.utc_now(), received_by, post_id))
            return dict(connection.execute('SELECT * FROM posts WHERE id=?', (post_id,)).fetchone())

    def thread(self, task_id):
        """依頼 thread の材料を返す。task と、その run の所属記録 (sessions)、窓口が受けた
        msg (本文は持たずメタデータと状態だけ)、この task への投稿 (配送試行) を分けて返し、
        時系列への混合は表示側が行う (設計 Q7 / Q14)。判断は tasks() と同じ要約の形。"""
        with self.db() as connection:
            row = connection.execute('''SELECT tasks.*, decisions.payload AS decision_payload, decisions.choice AS decision_choice,
                EXISTS(SELECT 1 FROM decision_changes WHERE decision_id=tasks.decision_id AND event='withdraw') AS decision_withdrawn
                FROM tasks LEFT JOIN decisions ON decisions.id=tasks.decision_id WHERE tasks.id=?''', (task_id,)).fetchone()
            if not row:
                raise AppError(404, 'task が見つかりません')
            task = dict(row)
            payload, choice, withdrawn = task.pop('decision_payload'), task.pop('decision_choice'), task.pop('decision_withdrawn')
            task['decision'] = {'title': json.loads(payload)['title'], 'answered': choice is not None, 'withdrawn': bool(withdrawn)} if payload else None
            messages, sessions = [], []
            if task['run']:
                messages = [dict(item) for item in connection.execute('SELECT * FROM messages WHERE run_id=? ORDER BY id', (task['run'],))]
                sessions = [dict(item) for item in connection.execute('SELECT * FROM sessions WHERE run_id=? ORDER BY id', (task['run'],))]
            posts = [dict(item) for item in connection.execute('SELECT * FROM posts WHERE task_id=? ORDER BY id', (task_id,))]
        return {'task': task, 'messages': messages, 'posts': posts, 'sessions': sessions}

    def _task_rows(self, connection, where='', params=(), order='tasks.created_at,tasks.id'):
        query = '''SELECT tasks.*, decisions.payload AS decision_payload, decisions.choice AS decision_choice,
            EXISTS(SELECT 1 FROM decision_changes WHERE decision_id=tasks.decision_id AND event='withdraw') AS decision_withdrawn
            FROM tasks LEFT JOIN decisions ON decisions.id=tasks.decision_id'''
        if where:
            query += ' WHERE ' + where
        query += ' ORDER BY ' + order
        rows = [dict(row) for row in connection.execute(query, params)]
        # web / CLI / TUI が同じ形で判断の題名と回答の有無を出せるよう、ここで 1 度だけ引く
        for row in rows:
            payload, choice, withdrawn = row.pop('decision_payload'), row.pop('decision_choice'), row.pop('decision_withdrawn')
            row['decision'] = {'title': json.loads(payload)['title'], 'answered': choice is not None, 'withdrawn': bool(withdrawn)} if payload else None
        return rows

    def tasks(self, lane=None, stale_seconds=None, now=None):
        if lane is not None and lane not in LANES:
            raise AppError(400, 'lane は ' + ' / '.join(LANES) + ' のいずれかを指定してください')
        if stale_seconds is not None:
            if type(stale_seconds) is not int or stale_seconds < 0:
                raise AppError(400, 'stale_seconds は 0 以上の整数を指定してください')
            if lane not in (None, 'doing'):
                raise AppError(400, 'stale_seconds は lane doing のときだけ指定できます')
            moment = datetime.fromisoformat(now) if now is not None else datetime.now(timezone.utc)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            # 秒数が datetime の範囲を超えると timedelta の生成や減算が OverflowError になる。
            # HTTP / CLI が traceback を出さず 400 で断れるよう、ここで AppError に揃える
            try:
                cutoff = (moment - timedelta(seconds=stale_seconds)).astimezone(timezone.utc).isoformat(timespec='microseconds')
            except OverflowError:
                raise AppError(400, 'stale_seconds が大きすぎます') from None
            with self.db() as connection:
                # 回収するかどうかは消費側が決める。ここでは DB の事実 (doing と古い claimed_at) だけを返す
                return self._task_rows(connection, "tasks.lane='doing' AND tasks.claimed_at<>'' AND tasks.claimed_at<=?",
                                       (cutoff,), 'tasks.claimed_at,tasks.id')
        with self.db() as connection:
            rows = self._task_rows(connection)
        order = list(LANES)
        rows = [row for row in rows if lane is None or row['lane'] == lane]
        return sorted(rows, key=lambda row: order.index(row['lane']) if row['lane'] in order else len(order))

    def stale_tasks(self, older_than_seconds, now=None):
        return self.tasks(stale_seconds=older_than_seconds, now=now)

    def claim_task(self, identifier, worker, now=None):
        """todo の task を doing へ原子的に移す。claim 済み (doing) の task は 409 で断る。"""
        text(worker, 'worker', 200)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM tasks WHERE id=?', (identifier,)).fetchone()
            if not row:
                raise AppError(404, 'task が見つかりません')
            if row['lane'] != 'todo':
                raise AppError(409, f"lane が {row['lane']} のため claim できません (todo のときだけ claim できます)")
            claimed_at = now if now is not None else cue_model.utc_now()
            # 条件付き UPDATE で todo のときだけ書き、既に進んだ行は上書きしない
            cursor = connection.execute(
                "UPDATE tasks SET lane='doing',claimed_by=?,claimed_at=?,updated_at=? WHERE id=? AND lane='todo'",
                (worker, claimed_at, timestamp_after(row['updated_at']), identifier))
            if not cursor.rowcount:
                raise AppError(409, 'lane が変わったため claim できません')
            return dict(connection.execute('SELECT * FROM tasks WHERE id=?', (identifier,)).fetchone())

    def release_task(self, identifier, worker=None):
        """doing の claim を todo に戻して解放する。worker を渡すと claim した相手と照合する。"""
        if worker is not None:
            text(worker, 'worker', 200)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM tasks WHERE id=?', (identifier,)).fetchone()
            if not row:
                raise AppError(404, 'task が見つかりません')
            if row['lane'] != 'doing':
                raise AppError(409, f"lane が {row['lane']} のため release できません (doing のときだけ解放できます)")
            if worker is not None and row['claimed_by'] != worker:
                raise AppError(409, 'claim した worker と違うため release できません')
            connection.execute("UPDATE tasks SET lane='todo',claimed_by='',claimed_at='',updated_at=? WHERE id=? AND lane='doing'",
                               (timestamp_after(row['updated_at']), identifier))
            return dict(connection.execute('SELECT * FROM tasks WHERE id=?', (identifier,)).fetchone())

    def claim(self, worker, lease_seconds=300, key_prefix=None, on_claim=None):
        text(worker, 'worker', 200)
        validate_lease(lease_seconds)
        clause, params = prefix_clause(key_prefix)
        token = secrets.token_urlsafe(32)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            now = time.time()
            expires = now + lease_seconds
            row = connection.execute("SELECT * FROM decisions WHERE (status='pending' OR (status='processing' AND lease_until<=?))" + NOT_WITHDRAWN + clause + " ORDER BY decided_at,id LIMIT 1", (now, *params)).fetchone()
            if row is None:
                return {'decision': None}
            connection.execute("UPDATE decisions SET status='processing',worker=?,token=?,lease_until=? WHERE id=?", (worker, token, expires, row['id']))
            result = {'decision': self.fetch(connection, row['id']), 'token': token, 'worker': worker, 'expires_at': datetime.fromtimestamp(expires, timezone.utc).isoformat()}
            # commit の前に呼ぶ。on_claim が失敗すれば claim ごと rollback され、token を失った claim が残らない
            if on_claim:
                on_claim(result)
                # 書き込みに lease 以上かかると、成功を返しても complete / renew が token を断る claim になる
                if time.time() >= expires:
                    raise AppError(409, 'token ファイルの書き込み中に lease が切れました')
        # 読み取りロックで commit が待たされる間に失効した行は、次の claim で再取得できる
        if time.time() >= expires:
            raise AppError(409, 'claim は保存しましたが lease は既に切れています。この token は使えません')
        return result

    def report(self, identifier, payload):
        object_fields(payload, ('token', 'status', 'reason', 'next_step'))
        if payload['status'] not in ('blocked', 'failed'):
            raise AppError(400, '報告状態は blocked または failed を指定してください')
        reason = text(payload['reason'], 'reason', 4000)
        next_step = text(payload['next_step'], 'next_step', 4000)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone()
            self.active(row, payload['token'])
            connection.execute('UPDATE decisions SET status=?,reason=?,next_step=?,reported_at=?,token=NULL,lease_until=NULL WHERE id=?',
                               (payload['status'], reason, next_step, self.stamp(connection, identifier), identifier))
            self.record(connection, connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone(), 'report')
        return self.get(identifier)

    def retry(self, identifier, payload):
        return self._update_stopped(identifier, payload, 'retry', '再試行できない',
                                    "UPDATE decisions SET status='pending',reason='',next_step='',reported_at=NULL WHERE id=?")

    def close(self, identifier, payload):
        # 終端は completed を流用する。status の CHECK を変えると旧 release が開けなくなるため。
        # 閉じた判断は reason / reported_at が残ったままの completed で、通常の完了 (reason 空) と見分けられる。
        return self._update_stopped(identifier, payload, 'close', '閉じられない',
                                    "UPDATE decisions SET status='completed' WHERE id=?")

    def _update_stopped(self, identifier, payload, event, invalid_state, update_sql):
        object_fields(payload, ('decided_at', 'reported_at'))
        decided_at = text(payload['decided_at'], 'decided_at', 64)
        reported_at = text(payload['reported_at'], 'reported_at', 64)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone()
            self.public(row, [])
            if row['status'] not in ('blocked', 'failed') or row['decided_at'] != decided_at or row['reported_at'] != reported_at:
                raise AppError(409, f'停止理由が変更済み、または{invalid_state}状態です')
            self.record(connection, row, event)
            connection.execute(update_sql, (identifier,))
        return self.get(identifier)

    def renew(self, identifier, payload, on_renew=None):
        object_fields(payload, ('token',), ('lease_seconds',))
        seconds = validate_lease(payload.get('lease_seconds', 300))
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone()
            now = self.active(row, payload['token'])
            expires = max(row['lease_until'], now + seconds)
            connection.execute('UPDATE decisions SET lease_until=? WHERE id=?', (expires, identifier))
            result = {'decision': self.fetch(connection, identifier), 'expires_at': datetime.fromtimestamp(expires, timezone.utc).isoformat()}
            # commit の前に呼ぶ。書き込みロックの中なので complete / report / 他の renew とファイル操作の順序が DB と揃う
            if on_renew:
                on_renew(result)
                # claim と同じく、ファイル更新に lease 以上かかったら延長を成功扱いにしない
                if time.time() >= expires:
                    raise AppError(409, 'token ファイルの更新中に lease が切れました')
        # commit は読み手のロック解放を busy timeout まで待つことがあり、その間に短い lease は切れうる
        if time.time() >= expires:
            raise AppError(409, '延長は保存しましたが lease は既に切れています。この token は使えません')
        return result

    def lease_of(self, identifier, token):
        """claims_dir の掃除用。この DB に無い判断は None、あれば token が一致する claim の lease_until (無ければ 0)"""
        with self.db() as connection:
            row = connection.execute('SELECT token, lease_until FROM decisions WHERE id=?', (identifier,)).fetchone()
        if row is None:
            return None
        matches = row['token'] and token.isascii() and secrets.compare_digest(row['token'], token)
        return (row['lease_until'] or 0) if matches else 0

    def holder(self, identifier, token):
        # claims の active 判定。ファイルの expires_at でなく DB の現在の token と lease で決める
        with self.db() as connection:
            row = connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone()
        try:
            self.active(row, token)
        except AppError:
            return False
        return True

    def complete(self, identifier, token):
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM decisions WHERE id=?', (identifier,)).fetchone()
            self.active(row, token)
            connection.execute("UPDATE decisions SET status='completed',token=NULL,lease_until=NULL WHERE id=?", (identifier,))
        return self.get(identifier)


def seed_demo(store):
    # seed が作る合成タスクは実利用の判断ではないため、tasks.created の OTel 送出を抑止する。
    # 起動時に export deadline 分待たされるのを避ける (通常の add_task では送出する)。
    store.suppress_task_created_otel = True
    try:
        _seed_demo(store)
    finally:
        store.suppress_task_created_otel = False


def _seed_demo(store):
    names = [
        ('レビュー指摘にどう対応するか', '開発チーム', 'urgent', '共通化を今回の修正に含めるか決めてください。', 'レビューで 3 か所の重複が指摘されました。明日のリリースへの影響を抑えたい状況です。'),
        ('段階的な公開の範囲を決める', 'プロダクトチーム', 'normal', '最初に公開する利用者の範囲を決めてください。', '基本動作の確認は完了しています。大量データの操作感は未確認です。'),
        ('導入ガイドの見せ方を選ぶ', 'サポートチーム', 'later', '詳しい手順をどこに置くか決めてください。', '問い合わせの多い手順は 4 ステップです。'),
        ('出力ファイルの既定形式を選ぶ', '分析チーム', 'normal', '既存の連携を踏まえて既定形式を決めてください。', '自動処理で利用するお客様がいます。')
    ]
    added = []
    for index, (title, source, priority, reason, background) in enumerate(names):
        item = store.add({'title': title, 'source': source, 'priority': priority, 'reason': reason, 'background': background, 'urgency_reason': '修正方針が決まるまでレビューが停止中' if index == 0 else '', 'options': [{'id': 'minimal', 'title': '影響範囲を限定して進める', 'benefits': '確認範囲を絞れる', 'concerns': '追加作業が残る'}, {'id': 'full', 'title': '今回まとめて対応する', 'benefits': '残作業を減らせる', 'concerns': '公開が遅れる可能性'}], 'recommended': 'minimal', 'recommendation': '現在の作業への影響を限定するため。', 'links': [{'url': 'https://github.com/example/repo/pull/1', 'label': '対象の PR (デモ)', 'kind': 'pr'}, {'url': 'https://github.com/example/repo/issues/2', 'label': '関連 issue (デモ)', 'kind': 'issue'}] if index == 0 else [], 'image': {'url': '/assets/demo-flow.svg', 'alt': '必要な修正を確認し、公開後に共通化を進める流れ'} if index == 0 else None})
        added.append(item)
        if index == 3:
            store.answer(item['id'], {'choice': 'minimal', 'memo': '既存の連携を優先'})
            store.claim('demo-worker', 300)
    # Board (所属マップ・依頼 thread・配送試行) のデモ。1 件目の判断に依頼を紐付け、同じ run に窓口と worker の所属を載せる
    store.open_run({'run_id': 'run-demo-1', 'role': 'frontdesk', 'pane': 'w1:p1', 'socket': '/tmp/demo.sock'})
    store.open_session({'run_id': 'run-demo-1', 'role': 'frontdesk', 'pane': 'w1:p1', 'socket': '/tmp/demo.sock', 'cli': 'claude', 'native_session_id': 'uuid-demo-frontdesk'})
    store.open_session({'run_id': 'run-demo-1', 'role': 'worker', 'req_id': 'demo-decision', 'pane': 'w1:p2', 'socket': '/tmp/demo.sock', 'cli': 'claude', 'native_session_id': 'uuid-demo-worker'})
    task = store.add_task({'id': 'demo-decision', 'title': 'レビュー指摘への対応判断', 'kind': 'decision', 'done_when': '判断への回答が記録される', 'request': '窓口 run-demo-1', 'pane': 'w1:p2', 'run': 'run-demo-1', 'decision_id': added[0]['id']})
    store.reconcile_lane(task['id'], 'human_decision')
    store.import_message({'run_id': 'run-demo-1', 'msg': '1-1730000000000000-report-w1:p1-ab12.msg', 'state': 'held', 'wait': f"decision={added[0]['id']}", 'req': 'demo-decision'})
    store.create_post('demo-decision', {'body': '判断待ちの件、確認しました。推奨どおり影響範囲を限定する方向でお願いします。'})
    other = store.add_task({'id': 'demo-implement', 'title': '所属記録の読み取り API を実装する', 'kind': 'implement', 'done_when': 'https://github.com/example/repo/pull/42 が merge される', 'request': '窓口 run-demo-1', 'pane': 'w1:p2', 'run': 'run-demo-1'})
    store.reconcile_lane(other['id'], 'worker')
    store.create_post('demo-implement', {'body': '進み具合を教えてください。'})
