#!/usr/bin/env python3
"""Local decision inbox, using only the Python standard library."""
import argparse
import atexit
import base64
from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timedelta, timezone
import errno
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unicodedata
import urllib.error
from urllib.parse import parse_qs, unquote, urlsplit
import urllib.request
import uuid

APP_PATH = Path(__file__).resolve()
ROOT = APP_PATH.parent
MAX_BODY = 131072
ASSETS = {'/assets/demo-flow.svg': ('assets/demo-flow.svg', 'image/svg+xml')}
LANES = {'todo': '未着手', 'doing': '着手済み', 'human_decision': '人の判断待ち', 'worker': 'worker 作業中', 'human_action': '人の操作待ち', 'done': '完了'}
RECONCILE_HELP = 'reconciler だけが使う。lane と機械の欄 (machine) を同時に書く。remaining は変えない。reconciler が lane を書く経路はこれだけ (着手と解放は task claim / release)。指定した --from 系の条件が一致するときだけ書く (一致しなければ exit 3)'
LANE_REFUSED = 'lane は reconciler が書く。手で打っても次の reconcile が派生値に戻す'
# lane と machine は add / update の項目に入れない。lane は reconcile_lane と claim / release だけが書く
TASK_FIELDS = ('title', 'request', 'pane', 'run', 'result', 'remaining', 'decision_id', 'kind', 'done_when')
# 依頼の種類。判断 / 監視 / 調査 / 実装
TASK_KINDS = ('decision', 'monitor', 'research', 'implement')
SESSION_ROLES = ('frontdesk', 'worker', 'cue_worker')
SESSION_CLIS = ('claude', 'codex')
SESSION_CLOSE_REASONS = ('normal', 'replaced', 'crashed', 'closed')
SESSION_METRICS = ('turn_count', 'input_tokens', 'elapsed_seconds')
POST_STATES = ('unreceived', 'received')
POST_CLASSIFICATIONS = ('expected', 'unexpected')
# 人待ち理由で止まっている lane。投稿の分類 (想定内) は投稿時点のこの集合から導く (設計 Q13)
WAITING_LANES = ('human_decision', 'human_action')
# add の再送判定で比べる登録内容。result / remaining / decision_id は update で進むので比べない
TASK_IDENTITY = ('title', 'request', 'pane', 'run')
TASK_LIMITS = {'title': 200, 'request': 1000, 'pane': 200, 'run': 200, 'result': 2048, 'remaining': 2000, 'machine': 500, 'done_when': 1000}
WEB_ROOT = ROOT / 'frontend' / 'dist'
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'), '/index.html': ('index.html', 'text/html; charset=utf-8'), '/assets/app.js': ('assets/app.js', 'text/javascript; charset=utf-8'), '/assets/app.css': ('assets/app.css', 'text/css; charset=utf-8')}


class AppError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class LaneConflict(AppError):
    """reconcile-lane の比較条件の不一致。409 は他の断りにも使うので、CLI が exit 3 に分けるための専用の型"""


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def timestamp_after(previous, current=None):
    current = utc_now() if current is None else current
    if current <= previous:
        with suppress(ValueError):
            return (datetime.fromisoformat(previous) + timedelta(microseconds=1)).isoformat(timespec='microseconds')
    return current


JSON_TYPES = {str: 'string', list: 'array', dict: 'object', bool: 'boolean', int: 'number', float: 'number', type(None): 'null'}


def field(kind=None, required=False, values=None, fields=None, nullable=False, note=''):
    """項目の定義。kind は str / list / dict (None なら型を問わない)、fields は dict 自身か list の各要素が持つ項目"""
    return {'kind': kind, 'required': required, 'values': values, 'fields': fields, 'nullable': nullable, 'note': note}


def type_text(rule):
    if rule['values']:
        return ' / '.join(rule['values'])
    text = JSON_TYPES.get(rule['kind'], '') if rule['kind'] else ''
    if rule['fields'] is not None:
        names = ', '.join(key + ('' if item['required'] else '?') + (': ' + type_text(item) if type_text(item) else '') for key, item in rule['fields'].items())
        text = '{' + names + '}' if rule['kind'] is not list else '[{' + names + '}]'
    return text + (' | null' if rule['nullable'] else '')


def shape_problems(value, fields, path=''):
    """型違い・必須欠落・未知の項目・許されない値を、見つけた分すべて文章で返す"""
    if not isinstance(value, dict):
        return [f"{path or 'JSON'} は {type_text(field(dict, fields=fields))} を指定してください (受け取った型: {JSON_TYPES.get(type(value), type(value).__name__)})"]
    problems = []
    for key, rule in fields.items():
        here = f'{path}.{key}' if path else key
        if key not in value:
            if rule['required']:
                problems.append(f'{here} は必須です' + (f' ({type_text(rule)})' if type_text(rule) else ''))
            continue
        item = value[key]
        received = JSON_TYPES.get(type(item), type(item).__name__)
        if item is None and rule['nullable']:
            continue
        if rule['values'] is not None:
            if item not in rule['values']:
                problems.append(f"{here} は {type_text(rule)} のいずれかを指定してください (受け取った型: {received}, 値: {json.dumps(item, ensure_ascii=False)[:40]})")
        elif rule['kind'] and not isinstance(item, rule['kind']):
            problems.append(f'{here} は {type_text(rule)} を指定してください (受け取った型: {received})')
        elif rule['fields'] is not None and rule['kind'] is list:
            for index, element in enumerate(item):
                problems += shape_problems(element, rule['fields'], f'{here}[{index}]')
        elif rule['fields'] is not None:
            problems += shape_problems(item, rule['fields'], here)
    problems += [f"{path + '.' if path else ''}{key} は未知の項目です (指定できるのは {', '.join(fields)})" for key in sorted(value.keys() - fields.keys())]
    return problems


def check_shape(value, fields):
    problems = shape_problems(value, fields)
    if problems:
        raise AppError(400, 'JSON の項目を確認してください: ' + '; '.join(problems))


def object_fields(value, required, optional=()):
    check_shape(value, {**{key: field() for key in optional}, **{key: field(required=True) for key in required}})


def text(value, name, maximum, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()) or '\x00' in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise AppError(400, f'{name} の型または文字数が不正です')
    return value


def parse_iso_timestamp(value, name):
    text(value, name, 64)
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise AppError(400, f'{name} は timezone 付き ISO 8601 で指定してください') from None


def url(value, image=False):
    text(value, 'URL', 2048)
    if image and value in ASSETS:
        return value
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or '\\' in value:
        raise AppError(400, 'URL が不正です')
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError()
        parsed.port
    except ValueError:
        raise AppError(400, 'http(s) URL を指定してください') from None
    return value


PRIORITIES = ('urgent', 'normal', 'later')
LINK_KINDS = ('pr', 'issue', 'other')
# add / POST /api/decisions / update が受ける項目。型・必須・許す値の検査と add --help の一覧は、どちらもこの表から作る。文字数や URL の形は validate_request が見る
REQUEST_FIELDS = {
    'title': field(str, True), 'source': field(str, True), 'reason': field(str, True),
    'options': field(list, True, fields={key: field(str, True) for key in ('id', 'title', 'benefits', 'concerns')}, note='候補。id は重複しない値'),
    'recommended': field(str, True, note='options のどれかの id'),
    'recommendation': field(str, True),
    'background': field(str), 'priority': field(str, values=PRIORITIES, note='既定 normal'), 'urgency_reason': field(str),
    'deadline': field(str, nullable=True, note='timezone 付き ISO 8601'),
    'links': field(list, fields={'url': field(str, True), 'label': field(str, True), 'kind': field(str, True, values=LINK_KINDS)}, note='url は http(s)'),
    'files': field(list, fields={'path': field(str, True), 'label': field(str, True)}, note='path は .. を含まない絶対パス'),
    'image': field(dict, nullable=True, fields={'url': field(str, True), 'alt': field(str, True)}),
    'request_key': field(str, note='英数字と _ . : / -。元依頼ごとに一定にして、再送でも変えない'),
}
CHANGEABLE_FIELDS = tuple(key for key in REQUEST_FIELDS if key != 'request_key')
ADD_EXAMPLE = {
    'title': 'レビューの進め方を決める', 'source': 'frontdesk', 'reason': 'どちらで進めるかが決まらず作業が止まっている',
    'options': [{'id': 'minimal', 'title': '影響範囲を限定する', 'benefits': '確認が早い', 'concerns': '追加作業が残る'}, {'id': 'full', 'title': 'まとめて対応する', 'benefits': '残作業が減る', 'concerns': '公開が遅れる'}],
    'recommended': 'minimal', 'recommendation': '現在の作業への影響を抑えるため',
}


def add_help():
    def lines(required):
        return [f"  {key}: {type_text(rule)}" + (f"  ({rule['note']})" if rule['note'] else '') for key, rule in REQUEST_FIELDS.items() if rule['required'] is required]
    return '\n'.join(['JSON の最上位は object。未知の項目は拒否する。型・必須・許す値の不正は、error に項目名・期待する型・受け取った型を全件並べる。文字数・件数・URL の形の不正は 1 件ずつ返す', '', '必須の項目:', *lines(True), '任意の項目:', *lines(False), '', '最小の例 (そのまま add を通る):', json.dumps(ADD_EXAMPLE, ensure_ascii=False, indent=2)])


def validate_request(payload):
    check_shape(payload, REQUEST_FIELDS)
    item = {key: text(payload[key], key, maximum) for key, maximum in [('title', 200), ('source', 200), ('reason', 4000), ('recommendation', 4000)]}
    for key, maximum in [('background', 12000), ('urgency_reason', 2000)]:
        item[key] = text(payload.get(key, ''), key, maximum, empty=True)
    item['priority'] = payload.get('priority', 'normal')
    deadline = payload.get('deadline')
    if deadline is not None:
        text(deadline, 'deadline', 64)
        try:
            parsed = datetime.fromisoformat(deadline)
            if parsed.tzinfo is None:
                raise ValueError()
            deadline = parsed.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            raise AppError(400, '期限は timezone 付き ISO 8601 で指定してください') from None
    item['deadline'] = deadline
    options = payload['options']
    if not 2 <= len(options) <= 8:
        raise AppError(400, '候補は 2〜8 件を指定してください')
    ids = set()
    item['options'] = []
    for option in options:
        identifier = text(option['id'], '候補 ID', 64)
        if not re.fullmatch(r'[A-Za-z0-9_-]+', identifier) or identifier in ids:
            raise AppError(400, '候補 ID が不正または重複しています')
        ids.add(identifier)
        item['options'].append({'id': identifier, 'title': text(option['title'], '候補名', 300), 'benefits': text(option['benefits'], '利点', 2000, empty=True), 'concerns': text(option['concerns'], '懸念', 2000, empty=True)})
    if payload['recommended'] not in ids:
        raise AppError(400, '推奨候補が見つかりません')
    item['recommended'] = payload['recommended']
    links = payload.get('links', [])
    if len(links) > 20:
        raise AppError(400, '関連リンクは 20 件までです')
    item['links'] = []
    for link in links:
        item['links'].append({'url': url(link['url']), 'label': text(link['label'], 'リンク名', 200), 'kind': link['kind']})
    files = payload.get('files', [])
    if len(files) > 20:
        raise AppError(400, 'ファイルは 20 件までです')
    # 中身や存在は読むときに見る。登録時に見ると、下書きを消した後の update や再送が通らなくなる
    if files:
        item['files'] = []
        for entry in files:
            path = text(entry['path'], 'ファイルのパス', 4096)
            if not path.startswith('/') or '..' in path.split('/'):
                raise AppError(400, 'ファイルは .. を含まない絶対パスで指定してください')
            item['files'].append({'path': path, 'label': text(entry['label'], 'ファイル名', 200)})
    image = payload.get('image')
    if image is not None:
        image = {'url': url(image['url'], image=True), 'alt': text(image['alt'], '画像の説明', 1000)}
    item['image'] = image
    if 'request_key' in payload:
        item['request_key'] = text(payload['request_key'], 'request_key', 200)
        if not re.fullmatch(r'[A-Za-z0-9_.:/-]+', item['request_key']):
            raise AppError(400, 'request_key は英数字と _ . : / - で指定してください')
    if len(json.dumps(item, ensure_ascii=False).encode()) > MAX_BODY:
        raise AppError(413, '依頼のサイズが上限を超えています')
    return item


FILE_LIMIT = 262144


FILES_ROOTS = ('~/.agents/state/runs', '~/.ghq/github.com/nekottyo/obsidian-vault/nekottyo/claude-knowledge/review-repo')


def files_root(value=None):
    """読める root の一覧。launchd と plugin は flag を渡せないので、既定値に必要な場所を並べておく"""
    env = os.environ.get('CUE_FILES_ROOT')
    values = value or (env.split(os.pathsep) if env else FILES_ROOTS)
    if isinstance(values, (str, Path)):
        values = [values]
    return [Path(item).expanduser() for item in values if item]


def web_allowed_hosts(value=None):
    """CUE_WEB_ALLOWED_HOSTS の許可 Host。カンマ区切りで、空なら loopback だけを許可する"""
    if value is None:
        value = os.environ.get('CUE_WEB_ALLOWED_HOSTS')
    return [item.strip() for item in (value or '').split(',') if item.strip()]


def host_matches_allowed(host, allowed):
    """ポート無しの要素はホスト部だけ、ポート付きの要素は Host 全体で一致させる"""
    hostname = host
    if host.startswith('['):
        end = host.find(']')
        if end >= 0:
            hostname = host[:end + 1]
    elif host.count(':') == 1:
        hostname = host.rsplit(':', 1)[0]
    for item in allowed:
        if item.startswith('[') and item.endswith(']'):
            # ブラケット付き IPv6 は ']' で終わる要素だけをポート無しとして扱う
            if hostname == item:
                return True
        elif ':' in item:
            if host == item:
                return True
        elif hostname == item:
            return True
    return False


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


def canonical(item):
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


TASK_PATH_PREFIX = '/api/tasks/'


def task_path_id(path, suffix):
    """'/api/tasks/<id><suffix>' の id を返す。id は 1 文字以上で '/' を含める。

    以前は `re.fullmatch(r'/api/tasks/(.+)/thread', path)` で切り出していた。
    同じ受理集合のまま、長い不正な path で後戻りが増えないよう固定の前後で切り出す。
    旧正規表現の `.` は改行に一致しないため、id 中の改行は受け付けない。
    """
    if not path.startswith(TASK_PATH_PREFIX) or not path.endswith(suffix):
        return None
    identifier = path[len(TASK_PATH_PREFIX):-len(suffix)]
    if not identifier or '\n' in identifier:
        return None
    return identifier


def validate_task(payload):
    """payload に入った項目だけを検査して返す。decision_id の存在確認は Store.check_decision が行う"""
    item = {}
    if 'id' in payload:
        item['id'] = text(payload['id'], 'id', 200)
        if not re.fullmatch(r'[A-Za-z0-9_.:/-]+', item['id']):
            raise AppError(400, 'id は英数字と _ . : / - で指定してください')
    for key, maximum in TASK_LIMITS.items():
        if key in payload:
            item[key] = text(payload[key], key, maximum, empty=key not in ('title', 'done_when'))
    if 'kind' in payload:
        if not isinstance(payload['kind'], str) or payload['kind'] not in TASK_KINDS:
            raise AppError(400, 'kind は ' + ' / '.join(TASK_KINDS) + ' のいずれかを指定してください')
        item['kind'] = payload['kind']
    if 'decision_id' in payload:
        value = payload['decision_id']
        if value in ('', None):
            item['decision_id'] = None
        else:
            if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{32}', value):
                raise AppError(400, 'decision_id の形式が不正です')
            item['decision_id'] = value
    return item


# 依頼の種類ごとの必須。implement は完了の条件に PR か issue の URL (ADR-321 Q19)、decision は判断の ID。
# 番号だけの「PR 305」は repo が分からず、誰も辿れないので断る
PR_URL = re.compile(r'https://github\.com/[\w.-]+/[\w.-]+/(?:pull|issues)/[0-9]+(?![A-Za-z0-9_])')


def check_task_rules(kind, done_when, decision_id):
    # kind が空の legacy 行は対象外。add は kind を必須にしているので、ここへは来ない
    if kind == 'implement' and not PR_URL.search(done_when or ''):
        raise AppError(400, 'kind が implement のときは done_when に PR か issue の URL (https://github.com/<org>/<repo>/pull/<番号>) を書いてください')
    if kind == 'decision' and not decision_id:
        raise AppError(400, 'kind が decision のときは decision_id が必要です。先に判断を登録して --decision で指定してください')


def parse_json(raw):
    def pairs(entries):
        result = {}
        for key, value in entries:
            if key in result:
                raise ValueError('Duplicate JSON field')
            result[key] = value
        return result
    def invalid_constant(value):
        raise ValueError('Invalid JSON constant')
    try:
        return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)
    except (ValueError, UnicodeError, RecursionError):
        raise AppError(400, '有効な JSON を指定してください') from None


SCHEMA = '''CREATE TABLE decisions (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload TEXT NOT NULL,
    choice TEXT, memo TEXT, decided_at TEXT,
    status TEXT CHECK(status IN ('pending','processing','completed','blocked','failed')),
    worker TEXT, token TEXT, lease_until REAL, request_key TEXT UNIQUE,
    reason TEXT NOT NULL DEFAULT '', next_step TEXT NOT NULL DEFAULT '', reported_at TEXT,
    CHECK((choice IS NULL AND status IS NULL) OR (choice IS NOT NULL AND status IS NOT NULL)))'''
LEGACY_COLUMNS = 'id,created_at,payload,choice,memo,decided_at,status,worker,token,lease_until'


def validate_lease(seconds):
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise AppError(400, 'lease_seconds は 1〜3600 の整数を指定してください')
    return seconds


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
            if version != 2:
                connection.execute('PRAGMA user_version=2')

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

    def changes(self, connection, identifier=None):
        """decision_id ごとの decision_changes の行 (記録順)。identifier が無ければ全件"""
        where, params = (' WHERE decision_id=?', (identifier,)) if identifier else ('', ())
        found = {}
        # TUI が毎秒呼ぶ list() で変更前の payload まで読まないよう before は引かない
        for row in connection.execute('SELECT decision_id,event,recorded_at,note FROM decision_changes' + where + ' ORDER BY id', params):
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
            connection.execute('INSERT INTO decisions(id,created_at,payload,request_key) VALUES(?,?,?,?)', (identifier, utc_now(), expected, item.get('request_key')))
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
        object_fields(payload, ('choice',), ('memo', 'revision'))
        choice = text(payload['choice'], '回答', 64)
        memo = text(payload.get('memo', ''), 'メモ', 2000, empty=True)
        revision = payload.get('revision')
        # null を未指定扱いにすると古い版への回答が黙って通る
        if 'revision' in payload and (type(revision) is not int or revision < 0):
            raise AppError(400, 'revision は 0 以上の整数を指定してください')
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            item = self.fetch(connection, identifier)
            if item['withdrawn'] is not None:
                raise AppError(409, 'この判断は取り下げられました')
            if item['answer'] is not None:
                raise AppError(409, '別の画面で判断済みです。入力は保存していません')
            if revision is not None and revision != item['revision']:
                raise AppError(409, '内容が更新されています。最新の内容を確認してから回答してください')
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
            connection.execute("INSERT INTO decision_changes(decision_id,event,recorded_at,note,before) VALUES(?,'update',?,?,?)", (identifier, utc_now(), note, before))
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
            connection.execute("INSERT INTO decision_changes(decision_id,event,recorded_at,note) VALUES(?,'withdraw',?,?)", (identifier, utc_now(), note))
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
            now = utc_now()
            # 新しい task は todo で始まり、以後の lane は reconciler が写す
            names = ','.join(('id', *TASK_FIELDS, 'lane', 'created_at', 'updated_at'))
            connection.execute(f'INSERT INTO tasks({names}) VALUES({",".join("?" * (len(TASK_FIELDS) + 4))})',
                               (item['id'], *(item[key] for key in TASK_FIELDS), 'todo', now, now))
            created = dict(connection.execute('SELECT * FROM tasks WHERE id=?', (item['id'],)).fetchone())
        if not self.suppress_task_created_otel:
            _emit_task_created(created['kind'], source='add_task')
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
                       expect_remaining=None, expect_decision_id=None, expect_updated_at=None):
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
        where = 'id=?' + ''.join(f' AND {key} IS ?' for key in conditions)
        if expect_remaining is not None and lane == 'done':
            # 紐付いた判断の状態は task の更新時刻と独立して変わる。
            where += ''' AND (decision_id IS NULL OR EXISTS (
                SELECT 1 FROM decisions WHERE id=tasks.decision_id AND (status='completed' OR EXISTS (
                    SELECT 1 FROM decision_changes WHERE decision_id=tasks.decision_id AND event='withdraw'
                ))
            ))'''
        params = (identifier, *conditions.values())
        assignment = {'lane': lane, 'machine': machine}
        # 完了したら claim は解除する。result を記録して done にする従来フローでも同じ経路を通る
        if lane == 'done':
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
                if conditions.keys() == {'lane'}:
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
            if not connection.execute('DELETE FROM tasks WHERE id=?', (identifier,)).rowcount:
                raise AppError(404, 'task が見つかりません')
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
                                        (payload['run_id'], payload['role'], payload['pane'], payload['socket'], utc_now()))
            return dict(connection.execute('SELECT * FROM runs WHERE id=?', (cursor.lastrowid,)).fetchone())

    def close_run(self, run_id, role):
        text(run_id, 'run_id', 200)
        text(role, 'role', 200)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT id FROM runs WHERE run_id=? AND role=? AND closed_at IS NULL', (run_id, role)).fetchone()
            if not row:
                raise AppError(404, '開いた run が見つかりません')
            connection.execute('UPDATE runs SET closed_at=? WHERE id=?', (utc_now(), row['id']))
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
                    (run_id, role, req_id, pane, socket, cli, native_session_id, utc_now()),
                )
            except sqlite3.IntegrityError:
                raise AppError(409, '同じ条件の開いた session があります') from None
            return dict(connection.execute('SELECT * FROM sessions WHERE id=?', (cursor.lastrowid,)).fetchone())

    def close_session(self, *, cli=None, native_session_id=None, run_id=None, pane=None, socket=None, role=None, reason=None):
        reason = text(reason, 'reason', 64)
        if reason not in SESSION_CLOSE_REASONS:
            raise AppError(400, 'reason は ' + ' / '.join(SESSION_CLOSE_REASONS) + ' のいずれかを指定してください')
        has_native = cli is not None or native_session_id is not None
        has_slot = any(value is not None for value in (run_id, pane, socket, role))
        if has_native and has_slot:
            raise AppError(400, '--session-id / --cli と --pane / --socket / --run-id は同時に指定できません')
        if has_native:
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
            raise AppError(400, '--session-id と --cli の組か、--pane・--socket・--run-id の組を指定してください')
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            rows = connection.execute(f'SELECT id FROM sessions WHERE {where} AND closed_at IS NULL', params).fetchall()
            if not rows:
                raise AppError(404, '開いた session が見つかりません')
            if len(rows) > 1:
                raise AppError(409, '複数の開いた session が一致します。--role か --session-id と --cli で絞り込んでください')
            target_id = rows[0]['id']
            connection.execute('UPDATE sessions SET closed_at=?, close_reason=? WHERE id=? AND closed_at IS NULL',
                               (utc_now(), reason, target_id))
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
            if observed > parse_iso_timestamp(utc_now(), 'now'):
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
        now = utc_now()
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
        now = utc_now()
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
            now = utc_now()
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
                 target['target_socket'], target['target_session'], utc_now()))
            return dict(connection.execute('SELECT * FROM posts WHERE id=?', (cursor.lastrowid,)).fetchone())

    def receive_post(self, post_id, payload):
        """配送試行の受領を記録する。完全 Pull 配送側が宛先 worker の受領を確認したときに呼ぶ接続点で、
        worker inbox ファイルへの実体化は Cue の外にある。受領済みへの再受領は 409
        (proofs/DeliveryAttempt.lean の receivedIsTerminal)。"""
        object_fields(payload, (), ('received_by',))
        received_by = text(payload.get('received_by', ''), 'received_by', 200, empty=True)
        with self.db() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT * FROM posts WHERE id=?', (post_id,)).fetchone()
            if not row:
                raise AppError(404, '配送試行が見つかりません')
            if row['state'] != 'unreceived':
                raise AppError(409, 'この配送試行は受領済みです')
            connection.execute("UPDATE posts SET state='received', received_at=?, received_by=? WHERE id=? AND state='unreceived'",
                               (utc_now(), received_by, post_id))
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
            claimed_at = now if now is not None else utc_now()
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


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_close(self):
        super().server_close()
        if getattr(self, 'demo_directory', None):
            self.demo_directory.cleanup()


class Handler(BaseHTTPRequestHandler):
    server_version = 'DecisionInbox/1.0'

    def end_headers(self):
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' http: https:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        super().end_headers()

    def json_response(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def check_host(self):
        port = self.server.server_port
        hosts = {f'127.0.0.1:{port}', f'localhost:{port}'}
        if port == 80:
            hosts |= {'127.0.0.1', 'localhost'}
        values = self.headers.get_all('Host', [])
        if len(values) != 1:
            raise AppError(403, '許可されていない Host です')
        host = values[0]
        local = host in hosts
        if not local and not host_matches_allowed(host, self.server.allowed_hosts):
            raise AppError(403, '許可されていない Host です')
        fetch_sites = self.headers.get_all('Sec-Fetch-Site', [])
        if len(fetch_sites) > 1:
            raise AppError(403, '同一 origin から操作してください')
        fetch_site = fetch_sites[0] if fetch_sites else None
        if fetch_site not in (None, 'same-origin', 'none'):
            # 他サイトからのリンク遷移 (GET + Sec-Fetch-Mode: navigate) は操作ではなく単なるページ表示なので通す。
            # ページ表示後の API 呼び出しは同一 origin の fetch として別途この検査を受ける。
            # POST 等の操作や Sec-Fetch-Mode 欠落・navigate 以外・複数指定時は fail-closed で 403 にする。
            fetch_modes = self.headers.get_all('Sec-Fetch-Mode', [])
            if not (self.command == 'GET' and len(fetch_modes) == 1 and fetch_modes[0] == 'navigate'):
                raise AppError(403, '同一 origin から操作してください')
        expected_origins = {'http://' + host}
        if not local:
            # TLS は前段で終端するので、公開 Host のブラウザ Origin は https になる
            expected_origins.add('https://' + host)
        origins = self.headers.get_all('Origin', [])
        if origins and (len(origins) != 1 or origins[0] not in expected_origins):
            raise AppError(403, '同一 origin から操作してください')

    def body(self):
        if self.headers.get('Transfer-Encoding') is not None:
            raise AppError(400, 'Transfer-Encoding は対応していません')
        if len(self.headers.get_all('Content-Type', [])) != 1 or self.headers.get_content_type() != 'application/json':
            raise AppError(415, 'Content-Type は application/json を指定してください')
        lengths = self.headers.get_all('Content-Length', [])
        if len(lengths) != 1 or len(lengths[0]) > 10 or not re.fullmatch(r'[0-9]+', lengths[0]):
            raise AppError(400, 'Content-Length が不正です')
        size = int(lengths[0])
        if size > MAX_BODY:
            raise AppError(413, '送信サイズが上限を超えています')
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise AppError(400, 'JSON の受信が完了していません')
        return parse_json(raw)

    def handle_action(self):
        try:
            self.connection.settimeout(10)
            self.check_host()
            if not self.path.startswith('/') or self.path.startswith('//'):
                raise AppError(404, '見つかりません')
            parsed = urlsplit(self.path)
            path = parsed.path
            store = self.server.store
            if self.command == 'GET':
                if path == '/api/decisions':
                    return self.json_response(200, {'decisions': store.list(), 'demo': self.server.demo})
                if path == '/api/tasks':
                    # 書き込みは CLI に一本化しているので、HTTP は一覧の GET だけを出す。
                    # stale_seconds で doing の古い claim だけに絞れる (回収は消費側)
                    query = parse_qs(parsed.query, keep_blank_values=True)
                    stale = query.pop('stale_seconds', None)
                    lane = query.pop('lane', None)
                    if query:
                        raise AppError(400, '未知の query です')
                    lane = lane[0] if lane is not None else None
                    stale = stale[0] if stale is not None else None
                    if stale is not None:
                        try:
                            stale = int(stale)
                        except ValueError:
                            raise AppError(400, 'stale_seconds は 0 以上の整数を指定してください') from None
                    return self.json_response(200, task_lanes(store, lane, stale))
                if path == '/api/board':
                    board = store.affiliation()
                    board['posts'] = store.posts()['posts']
                    board['unread'] = store.unread()
                    board['demo'] = self.server.demo
                    return self.json_response(200, board)
                if path == '/api/checks':
                    # Board の check 一覧。checks.toml の正は tick が checks へ写し、
                    # 直近の実行は check_runs から読む。読み取り専用で設定は変えない。
                    return self.json_response(200, check_list_data(store.path))
                identifier = task_path_id(path, '/thread')
                if identifier is not None:
                    return self.json_response(200, store.thread(unquote(identifier)))
                match = re.fullmatch(r'/api/decisions/([a-f0-9]{32})', path)
                if match:
                    return self.json_response(200, store.get(match[1]))
                match = re.fullmatch(r'/api/decisions/([a-f0-9]{32})/files/([0-9]{1,2})', path)
                if match:
                    return self.json_response(200, store.file(match[1], int(match[2]), self.server.files_root))
                if path in ASSETS:
                    filename, content_type = ASSETS[path]
                    body = (ROOT / filename).read_bytes()
                elif path in STATIC:
                    filename, content_type = STATIC[path]
                    if not (WEB_ROOT / 'index.html').is_file():
                        raise AppError(503, 'UI が未ビルドです。frontend で npm ci && npm run build を実行してください')
                    body = (WEB_ROOT / filename).read_bytes()
                else:
                    raise AppError(404, '見つかりません')
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.command == 'POST':
                payload = self.body()
                if path == '/api/decisions':
                    return self.json_response(201, store.add(payload))
                identifier = task_path_id(path, '/posts')
                if identifier is not None:
                    return self.json_response(201, store.create_post(unquote(identifier), payload))
                match = re.fullmatch(r'/api/posts/([0-9]+)/receive', path)
                if match:
                    return self.json_response(200, store.receive_post(int(match[1]), payload))
                if path == '/api/claim':
                    object_fields(payload, ('worker',), ('lease_seconds', 'key_prefix'))
                    if 'key_prefix' in payload and payload['key_prefix'] is None:
                        # null を未指定扱いにすると全件 claim になり、絞り込みが黙って外れる
                        raise AppError(400, 'key_prefix は文字列で指定してください')
                    return self.json_response(200, store.claim(payload['worker'], payload.get('lease_seconds', 300), payload.get('key_prefix')))
                match = re.fullmatch(r'/api/decisions/([a-f0-9]{32})/(answer|complete|undo|report|retry|close|renew|update|withdraw)', path)
                if match:
                    if match[2] == 'complete':
                        object_fields(payload, ('token',))
                        result = store.complete(match[1], payload['token'])
                    else:
                        result = getattr(store, match[2])(match[1], payload)
                    return self.json_response(200, result)
            raise AppError(404, '見つかりません')
        except AppError as error:
            self.json_response(error.status, {'error': str(error)})
        except (sqlite3.Error, OSError, ValueError) as error:
            self.log_error('Request failed: %s', type(error).__name__)
            try:
                self.json_response(500, {'error': '保存または読み込みに失敗しました。もう一度お試しください'})
            except OSError:
                pass

    do_GET = handle_action
    do_POST = handle_action


def make_server(db_path, port=0, demo=False, root=None):
    directory = tempfile.TemporaryDirectory(prefix='decision-inbox-demo-') if demo else None
    try:
        store = Store(Path(directory.name) / 'demo.sqlite3' if directory else db_path)
        if demo:
            seed_demo(store)
        server = LocalServer(('127.0.0.1', port), Handler)
    except BaseException:
        if directory:
            directory.cleanup()
        raise
    server.store = store
    server.demo = demo
    server.demo_directory = directory
    server.files_root = files_root(root)
    server.allowed_hosts = web_allowed_hosts()
    return server


def default_db():
    override = os.environ.get('DECISION_INBOX_DB')
    if override:
        return Path(override).expanduser()
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'decision-inbox' / 'decisions.sqlite3'
    return Path(os.environ.get('XDG_DATA_HOME', str(Path.home() / '.local' / 'share'))) / 'decision-inbox' / 'decisions.sqlite3'


def tui_web_url(value):
    if value is None:
        return None
    url(value)
    if urlsplit(value).hostname not in ('localhost', '127.0.0.1', '::1'):
        raise AppError(400, 'Web の URL は loopback の http(s) URL を指定してください')
    return value


def positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError('秒数は正の有限値を指定してください')
    return seconds


def watch_ready(store, interval, timeout, key_prefix=None):
    deadline = time.monotonic() + timeout
    previous = set()
    try:
        while True:
            ready = store.ready(key_prefix)
            added = [identifier for identifier in ready if identifier not in previous]
            for offset in range(0, len(added), 100):
                print(json.dumps({'event': 'cue.ready', 'decision_ids': added[offset:offset + 100]}), flush=True)
            previous = set(ready)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))
    except KeyboardInterrupt:
        pass
    return 0


def decision_text(task):
    if not task['decision_id']:
        return ''
    decision = task['decision']
    if decision is None:
        return f"{task['decision_id']} (見つかりません)"
    state = '取り下げ' if decision['withdrawn'] else '回答済み' if decision['answered'] else '未回答'
    return f"{state} {decision['title']}  [{task['decision_id']}]"


def format_tasks(store, lane=None, stale_seconds=None):
    lines = []
    tasks = store.tasks(lane, stale_seconds)
    for key, label in LANES.items():
        if lane in (None, key):
            group = [task for task in tasks if task['lane'] == key]
            lines.append(f'## {label} ({len(group)})')
            for task in group:
                lines.append(f"- {task['title']}  [{task['id']}]")
                updated = datetime.fromisoformat(task['updated_at']).astimezone().strftime('%m-%d %H:%M')
                claim = f"{task.get('claimed_by', '')} {task.get('claimed_at', '')}".strip()
                parts = [('依頼', task['request']), ('担当', f"{task['pane']} {task['run']}".strip()), ('claim', claim), ('結果', task['result']), ('種類', task.get('kind', '')), ('完了の条件', task.get('done_when', '')), ('機械', task.get('machine', '')), ('残り', task['remaining']), ('判断', decision_text(task)), ('更新', updated)]
                lines.append('  ' + ' / '.join(f'{name}: {value}' for name, value in parts if value))
    return '\n'.join(lines)


def run_task(store, args):
    if args.task_command == 'add':
        payload = {'id': args.id, 'title': args.title, 'request': args.request, 'pane': args.pane, 'run': args.run, 'result': args.result, 'remaining': args.remaining, 'decision_id': args.decision, 'kind': args.kind, 'done_when': args.done_when}
        if args.lane is not None:
            payload['lane'] = args.lane
        return store.add_task({key: value for key, value in payload.items() if value is not None})
    if args.task_command == 'move':
        return store.update_task(args.id, {'lane': args.lane})
    if args.task_command == 'reconcile-lane':
        return store.reconcile_lane(
            args.id, args.lane, args.machine, args.expect, pane=args.pane, expect_pane=args.expect_pane,
            expect_machine=args.expect_machine, expect_run=args.expect_run,
            expect_request=args.expect_request, expect_kind=args.expect_kind,
            expect_remaining=args.expect_remaining, expect_decision_id=args.expect_decision_id,
            expect_updated_at=args.expect_updated_at,
        )
    if args.task_command == 'update':
        payload = {'title': args.title, 'request': args.request, 'pane': args.pane, 'run': args.run, 'result': args.result, 'remaining': args.remaining, 'decision_id': args.decision, 'kind': args.kind, 'done_when': args.done_when}
        return store.update_task(args.id, {key: value for key, value in payload.items() if value is not None})
    if args.task_command == 'delete':
        return store.delete_task(args.id)
    if args.task_command == 'claim':
        return store.claim_task(args.id, args.worker)
    if args.task_command == 'release':
        return store.release_task(args.id, args.worker)
    if args.task_command == 'stale':
        # stale は doing のまま古い claim だけを一覧にする。回収は消費側が行う
        args.lane = 'doing'
        args.stale_seconds = args.seconds
        return task_lanes(store, 'doing', args.seconds) if args.json else None
    if args.task_command == 'list' and args.stale_seconds is not None and args.lane is None:
        # stale の一覧は doing だけを出す (全 lane の空の見出しを並べない)
        args.lane = 'doing'
    return task_lanes(store, args.lane, getattr(args, 'stale_seconds', None)) if args.json else None


def task_lanes(store, lane=None, stale_seconds=None):
    if lane is None and stale_seconds is not None:
        # stale の一覧は doing だけを出す (全 lane の空の見出しを並べない)
        lane = 'doing'
    tasks = store.tasks(lane, stale_seconds)
    return {'lanes': [{'id': key, 'label': label, 'tasks': [task for task in tasks if task['lane'] == key]} for key, label in LANES.items() if lane in (None, key)]}


def hooks_dir():
    override = os.environ.get('DECISION_INBOX_HOOKS_DIR')
    if override:
        return Path(override).expanduser().absolute()
    return Path(os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')).expanduser().absolute() / 'decision-inbox' / 'hooks'


def pre_add_hook():
    path = hooks_dir() / 'pre-add'
    return path if path.is_file() and os.access(path, os.X_OK) else None


def claims_dir(db):
    override = os.environ.get('DECISION_INBOX_CLAIMS_DIR')
    return Path(override).expanduser().absolute() if override else Path(db).expanduser().absolute().parent / 'claims'


PRE_ADD_TIMEOUT = 10


def kill_pre_add(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run_pre_add(item):
    # 登録の可否は呼び出し元 (agent の pane) の env で決まるので、CLI だけが呼ぶ。HTTP は server の env しか持たない
    hook = pre_add_hook()
    if hook is None:
        return
    # stderr は一時ファイルに逃がし、先頭だけ読む。PIPE だと饒舌な hook の出力を全量メモリに溜める
    try:
        errors = tempfile.TemporaryFile()
    except OSError as error:
        # 検査できない状態は起動失敗と同じく素通りさせない
        raise AppError(400, f'pre-add が登録を断りました: 一時ファイルを作れませんでした ({error.strerror or error})') from None
    with errors:
        try:
            # 別の process group で起動し、打ち切るときに hook が起こした子もまとめて止める
            process = subprocess.Popen([str(hook)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True)
        except OSError as error:
            # 起動できない hook は検査が効いていない状態なので、素通りさせず登録しない
            raise AppError(400, f'pre-add が登録を断りました: 起動に失敗しました ({error.strerror or error})') from None
        try:
            process.communicate(json.dumps(item, ensure_ascii=False).encode(), timeout=PRE_ADD_TIMEOUT)
        except subprocess.TimeoutExpired:
            # 止まった hook で全 pane の add が詰まらないよう打ち切る。検査が終わっていないので登録はしない
            kill_pre_add(process)
            raise AppError(400, f'pre-add が登録を断りました: {PRE_ADD_TIMEOUT} 秒で終わりませんでした') from None
        except KeyboardInterrupt:
            # Ctrl-C でも hook と子を残さない
            kill_pre_add(process)
            raise
        if process.returncode != 0:
            # 背景の子が stderr を握ったまま書くと共有 offset が動くので、offset を使わず先頭から読む
            raise AppError(400, 'pre-add が登録を断りました: ' + os.pread(errors.fileno(), 2000, 0).decode(errors='replace')[:500])


def require_run_prefix(store, item):
    # pre-add の有無・場所に依らず効く層 (runs 表は --db が指す DB のものを引くので、別 DB を指すと素通りするが登録先も同じ別 DB)。呼び出し pane が開いた run の行を持つのに、request_key が
    # その run の frontdesk-<run>/ で始まらない add を断る。行の無い pane (他用途) は通す。HTTP は pane を知らないので対象外
    pane = os.environ.get('HERDR_PANE_ID')
    if not pane:
        return
    socket = os.environ.get('HERDR_SOCKET_PATH') or os.path.expanduser('~/.config/herdr/herdr.sock')
    runs = store.open_run_ids(pane, socket)
    key = item.get('request_key')
    if runs and not (isinstance(key, str) and any(key.startswith(f'frontdesk-{run}/') and len(key) > len(f'frontdesk-{run}/') for run in runs)):
        wants = ' か '.join(f'frontdesk-{run}/<名前>' for run in runs)
        raise AppError(400, f'この pane は run {", ".join(runs)} に開いており、request_key は {wants} の形が要ります')


def open_temp(directory):
    # 末尾を .json にしない。claims の列挙と掃除が書きかけを拾わないため
    path = Path(directory) / f'.claim-{secrets.token_hex(8)}.tmp'
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), path


def write_synced(descriptor, data):
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())


def fsync_dir(path):
    # 一時ファイルの fsync だけでは link / replace で増えた名前が電源断で消えうる
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def unlink_temp(path, what='token を含む一時ファイル'):
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        # 警告は出せたら出す。2>&- で stderr が None だと print は stdout に書いて結果の JSON を壊し、
        # 書き込みの失敗を投げると finally から claim の結果や元の例外を潰す
        if sys.stderr is not None:
            with suppress(OSError, ValueError):
                print(json.dumps({'warning': f'{what}を消せませんでした: {path} ({error.strerror or error})'}, ensure_ascii=False), file=sys.stderr)


TOKEN_FILE_LIMIT = 65536


def read_token_file(path, identifier):
    try:
        # O_NONBLOCK で開く。書き手の無い FIFO だと通常の open が戻らない
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError
            raw = handle.read(TOKEN_FILE_LIMIT + 1)
        # 上限で切ってから decode すると、切れ目の後ろが壊れていても通ってしまう
        if len(raw) > TOKEN_FILE_LIMIT:
            raise ValueError
        data = json.loads(raw)
    # 64 KiB 以内でも入れ子が深いと json が RecursionError を出す。claims の列挙で飛ばせるよう 400 に揃える
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise AppError(400, 'token ファイルを読めません') from None
    if not isinstance(data, dict) or not isinstance(data.get('token'), str):
        raise AppError(400, 'token ファイルの形式が不正です')
    if identifier is not None and data.get('id') != identifier:
        raise AppError(400, 'token ファイルの id が --id と一致しません')
    return data


# run-inbox.sh の publish が作る "<prio>-<micros>-<tag>-<from>-<rand>.msg"
MSG_NAME = re.compile(r'[01]-[0-9]+-([a-z]+)-([A-Za-z0-9:_.]+)-([A-Za-z0-9]+)\.msg')
MSG_STATES = ('new', 'held', 'done')
MSG_WAIT = re.compile(r'(decision|pr|msg)=\S+')
MSG_REQ = re.compile(r'[A-Za-z0-9._:/-]+')
INBOX_WAIT = re.compile(rb'(decision=[0-9a-f]{32}|pr=https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+|msg=[A-Za-z0-9_.:/-]+)')
INBOX_HEADER_LIMIT = 65536
CLAIM_FILE = re.compile(r'([0-9a-f]{32})-[0-9a-f]{16}\.json')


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


def sweep_claims(store, directory, now):
    # lease 期限から 24 時間は残す。session が消えた後に claims --id で探す余地を残すため
    for path in Path(directory).glob('*.json'):
        # claims_dir は env で他のファイルがある場所を指せるので、auto が作った名前と中身のものだけを消す
        name = CLAIM_FILE.fullmatch(path.name)
        try:
            data = read_token_file(path, name and name[1])
            expires = datetime.fromisoformat(data['expires_at']).timestamp()
        except (AppError, KeyError, TypeError, ValueError):
            continue
        if not name or not isinstance(data.get('worker'), str):
            continue
        # --token や HTTP の renew はファイルの expires_at を書き換えないので DB の lease も見る。
        # この DB に無い判断 (claims_dir を共有する別 DB の claim) は失効を確かめられないので残す
        lease = store.lease_of(data['id'], data['token'])
        if lease is not None and max(expires, lease) + 86400 < now:
            path.unlink(missing_ok=True)


def claim_to_file(store, args):
    # 空文字を従来の経路へ落とすと、空の変数からパスを組んだ呼び手の token が stdout に出る
    if not args.token_file:
        raise AppError(400, '--token-file には auto かパスを指定してください')
    directory = claims_dir(args.db)
    if args.token_file == 'auto':
        # 作るのは claims_dir だけにする。中間ディレクトリまで作ると、その名前を持つ祖先すべてを
        # commit 前に fsync しないと電源断で token ファイルへ辿れなくなる
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
        except FileNotFoundError:
            raise AppError(400, f'claims_dir の親ディレクトリがありません: {directory.parent}') from None
        sweep_claims(store, directory, time.time())
        target = None
    else:
        target = Path(args.token_file).expanduser().absolute()
    # claim より先に開く。開けないなら claim せず、token の行き場が無い claim を作らない
    descriptor, temp = open_temp(directory if target is None else target.parent)
    published = []

    def save(result):
        nonlocal descriptor
        # claim ごとに別のファイル名にする。worker 名で固定すると、同じ worker 名で再 claim されたとき
        # 旧プロセスが新しい token を読んで照合を通る経路ができる
        final = target or directory / f"{result['decision']['id']}-{secrets.token_hex(8)}.json"
        handle, descriptor = descriptor, None
        write_synced(handle, {'id': result['decision']['id'], 'token': result['token'], 'worker': result['worker'], 'expires_at': result['expires_at']})
        # rename でなく link にする。宛先が既にあれば上書きせず失敗させ、他の claim のファイルを壊さない
        os.link(temp, final)
        # 一時名は link の直後に消す。commit の直後に落ちると finally が走らず、有効な token の入った
        # .claim-*.tmp が残る (列挙にも掃除にも掛からない)。ここで失敗しても finally がもう一度試して警告する
        published.append(final)
        with suppress(OSError):
            temp.unlink(missing_ok=True)
        fsync_dir(final.parent)
        # claims_dir は対象なしの claim でも作られるので、作った回に限らず親も毎回 fsync する
        if target is None:
            fsync_dir(directory.parent)
        result['token_file'] = str(final)

    try:
        result = store.claim(args.worker, args.lease_seconds, args.key_prefix, on_claim=save)
    except BaseException:
        for path in published:
            # 後始末の失敗で元の例外を隠さない
            with suppress(OSError):
                path.unlink(missing_ok=True)
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)
        # commit 後に一時名を消せなくても claim は成立しているので、結果は失わず警告だけ出す
        unlink_temp(temp)
    result.pop('token', None)
    return result


def renew_with_file(store, args):
    path = args.token_file
    data = read_token_file(path, args.id)

    def save(result):
        # 書き込みロックの中で読み直す。ファイルが別経路で消え、同じ PATH に別の claim が入っていたら上書きしない
        if read_token_file(path, args.id)['token'] != data['token']:
            raise AppError(409, 'token ファイルが別の claim のものに置き換わっています')
        descriptor, temp = open_temp(path.parent)
        try:
            write_synced(descriptor, {**data, 'expires_at': result['expires_at']})
            os.replace(temp, path)
            fsync_dir(path.parent)
        finally:
            unlink_temp(temp)

    return store.renew(args.id, {'token': data['token'], 'lease_seconds': args.lease_seconds}, on_renew=save)


def token_from(args):
    return read_token_file(args.token_file, args.id)['token'] if args.token_file else args.token


def list_claims(store, directory, identifier=None):
    claims = []
    for path in sorted(Path(directory).glob('*.json')) if Path(directory).is_dir() else []:
        try:
            data = read_token_file(path, None)
        except AppError:
            continue
        if identifier is not None and data.get('id') != identifier:
            continue
        claims.append({'id': data.get('id'), 'token_file': str(path), 'worker': data.get('worker'), 'expires_at': data.get('expires_at'),
                       'active': isinstance(data.get('id'), str) and store.holder(data['id'], data['token'])})
    return {'claims': claims}


OTEL_HTTP_TIMEOUT_SEC = 1.5
OTEL_EXPORT_DEADLINE_SEC = 2.0
OTEL_RESPONSE_MAX_BYTES = 65536
OTEL_DURATION_BUCKETS = (0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)
OTEL_SCOPE_NAME = 'cue'


# OTel の warning は本体処理 (check tick など) を stderr の backpressure で止めないよう、
# 上限付きキュー + daemon thread で非同期に書く。キューがあふれたら警告は落とす (fail-open)。
_OTEL_WARN_MAX_QUEUE = 64
_OTEL_WARN_QUEUE = deque()
_OTEL_WARN_COND = threading.Condition()
_OTEL_WARN_THREAD = None
_OTEL_WARN_PENDING = 0


def _otel_warn_fd(stream):
    fileno = getattr(stream, 'fileno', None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except (OSError, ValueError):
        return None
    if isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0:
        return fd
    return None


def _write_otel_warn(stream, message):
    fd = _otel_warn_fd(stream)
    if fd is not None:
        if getattr(stream, 'closed', False):
            return
        encoding = getattr(stream, 'encoding', None) or 'utf-8'
        errors = getattr(stream, 'errors', None) or 'backslashreplace'
        data = f'warning: {message}\n'.encode(encoding, errors)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                break
            view = view[written:]
        return
    print(f'warning: {message}', file=stream)


def _otel_warn_worker():
    global _OTEL_WARN_PENDING
    while True:
        with _OTEL_WARN_COND:
            while not _OTEL_WARN_QUEUE:
                _OTEL_WARN_COND.wait()
            stream, message = _OTEL_WARN_QUEUE.popleft()
        try:
            with suppress(Exception):
                _write_otel_warn(stream, message)
        finally:
            with _OTEL_WARN_COND:
                _OTEL_WARN_PENDING -= 1
                _OTEL_WARN_COND.notify_all()


def _otel_warn(message):
    """OTel 警告をキューに積む。呼び出し側は stderr の書き込み完了を待たない。"""
    global _OTEL_WARN_THREAD, _OTEL_WARN_PENDING
    stream = sys.stderr
    if stream is None:
        return
    with _OTEL_WARN_COND:
        # キュー満杯判定より先にワーカー生存を確認・起動し、死亡時に満杯で復旧不能になるのを防ぐ。
        # キュー積込・保留加算より前に起動するため、BaseException でも状態が汚れない。
        thread = _OTEL_WARN_THREAD
        if thread is None or not thread.is_alive():
            try:
                thread = threading.Thread(target=_otel_warn_worker, name='otel-warn', daemon=True)
                thread.start()
            except Exception:
                # 警告経路の失敗で本体を止めない。
                return
            _OTEL_WARN_THREAD = thread
        if len(_OTEL_WARN_QUEUE) >= _OTEL_WARN_MAX_QUEUE:
            return
        _OTEL_WARN_QUEUE.append((stream, message))
        _OTEL_WARN_PENDING += 1
        _OTEL_WARN_COND.notify()


def _otel_warn_drain(timeout=2.0):
    """テストと終了処理用。未完了の警告が書き終わるまで待つ (timeout で打ち切る)。"""
    global _OTEL_WARN_PENDING
    end = time.monotonic() + timeout
    with _OTEL_WARN_COND:
        while _OTEL_WARN_PENDING:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            _OTEL_WARN_COND.wait(remaining)


atexit.register(_otel_warn_drain)


def _otel_endpoint_scrub_candidates(endpoint):
    if not endpoint:
        return ()
    raw_urls = {endpoint}
    parsed = urlsplit(endpoint)
    if parsed.scheme or parsed.netloc:
        raw_urls.add(parsed.geturl())
        raw_urls.add(parsed._replace(netloc=parsed.netloc.lower()).geturl())
    metrics_suffix = '/v1/metrics'
    for value in list(raw_urls):
        if value.endswith(metrics_suffix) and len(value) > len(metrics_suffix):
            raw_urls.add(value[:-len(metrics_suffix)])
    path = parsed.path
    for path_candidate in (
        path,
        path[:-len(metrics_suffix)] if path.endswith(metrics_suffix) else None,
    ):
        if path_candidate and path_candidate not in ('', '/', metrics_suffix):
            raw_urls.add(path_candidate)

    candidates = set()
    for value in raw_urls:
        if not value:
            continue
        candidates.add(value)
        candidates.add(repr(value)[1:-1])
        # 外側の repr がシングルクォートを選択した場合のエスケープ形 (' -> \') も含める
        candidates.add(repr(value + '"')[1:-1][:-1])
    return tuple(sorted((c for c in candidates if c), key=len, reverse=True))


def _scrub_otel_endpoint(text, endpoint):
    if not text or not endpoint:
        return text
    # endpoint の path にトークンを埋める運用がありうる。例外の repr や partialSuccess の
    # errorMessage に URL / path が混ざっても warning に残さないよう伏せる。
    for value in _otel_endpoint_scrub_candidates(endpoint):
        text = text.replace(value, '<endpoint>')
    return text


def _format_otel_export_error(error, endpoint=None):
    if isinstance(error, urllib.error.HTTPError):
        message = f'HTTP {error.code}: {error.reason!r}'
    else:
        message = repr(error)
    message = _scrub_otel_endpoint(message, endpoint)
    return f'failed to export OTel metrics: {message}'


def _otel_config_from_env():
    """OTEL_EXPORTER_OTLP_* 環境変数から OTLP/HTTP JSON 設定を読む。未設定・不正時は無効化する。"""
    endpoint = os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT') or ''
    if not endpoint:
        return None
    protocol = os.environ.get('OTEL_EXPORTER_OTLP_PROTOCOL')
    if protocol is not None and protocol != '' and protocol != 'http/json':
        _otel_warn(
            f'unsupported OTEL_EXPORTER_OTLP_PROTOCOL={protocol!r}; only http/json is supported, disabling OTel',
        )
        return None
    try:
        if any(ord(c) <= 0x20 or ord(c) >= 0x7f for c in endpoint):
            raise ValueError('control, whitespace, or non-ASCII characters are not allowed')
        parsed = urlsplit(endpoint)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise ValueError('invalid scheme or host')
        if parsed.username is not None or parsed.password is not None:
            raise ValueError('userinfo is not allowed')
        # urlsplit は '?' / '#' を query / fragment に切り出すが、末尾の裸の '?' / '#' は
        # 空の query / fragment になり parsed.query / parsed.fragment では検出できない。
        # 生文字列に区切りが含まれる時点で endpoint として不正なので、生文字列で弾く。
        # この検査は parsed.query / parsed.fragment の検査を包含する (どちらかが非空なら
        # 元の文字列に区切りがある) ため、二重の条件は置かない。
        if '?' in endpoint or '#' in endpoint:
            raise ValueError('query and fragment are not allowed')
        # 不正なポート (非数値・範囲外) は parsed.port へのアクセスで ValueError になる。
        # 値自体は使わず、この式で検証だけ行う。
        parsed.port
    except ValueError:
        # endpoint の値は warning に出さない。scheme 欠落のような malformed な値では
        # userinfo のマスクが効かず秘密が平文で残るため、値そのものを不掲載にする
        _otel_warn('invalid OTEL_EXPORTER_OTLP_ENDPOINT; disabling OTel')
        return None
    metrics_url = endpoint.rstrip('/') + '/v1/metrics'
    service_name = os.environ.get('OTEL_SERVICE_NAME') or 'cue'
    return {'url': metrics_url, 'service_name': service_name}


def _otlp_attributes(attrs):
    items = []
    for key, value in attrs.items():
        if isinstance(value, bool):
            val_obj = {'boolValue': value}
        elif isinstance(value, int):
            val_obj = {'intValue': str(value)}
        elif isinstance(value, float):
            val_obj = {'doubleValue': value}
        else:
            val_obj = {'stringValue': str(value)}
        items.append({'key': str(key), 'value': val_obj})
    return items


class _OTelNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """OTLP 送出で 3xx リダイレクトを追従せず HTTPError として拒否する。"""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_300 = http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _parse_otlp_partial_success_warning(raw_body, endpoint=None):
    if not raw_body:
        return None
    try:
        data = json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    partial = data.get('partialSuccess')
    if not isinstance(partial, dict):
        return None
    rejected_raw = partial.get('rejectedDataPoints')
    if isinstance(rejected_raw, bool) or rejected_raw is None:
        return None
    try:
        rejected = int(rejected_raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if rejected <= 0:
        return None
    err_msg = partial.get('errorMessage')
    if err_msg is not None and err_msg != '':
        warning = f'OTel partial success: rejectedDataPoints={rejected}, errorMessage={err_msg!r}'
    else:
        warning = f'OTel partial success: rejectedDataPoints={rejected}'
    return _scrub_otel_endpoint(warning, endpoint)


def _post_otlp_json(metrics_url, body_bytes, *, timeout=OTEL_HTTP_TIMEOUT_SEC):
    req = urllib.request.Request(
        metrics_url,
        data=body_bytes,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    opener = urllib.request.build_opener(_OTelNoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as response:
            if response.status >= 400:
                raise urllib.error.HTTPError(metrics_url, response.status, response.reason, response.headers, None)
            if response.status == 200:
                # 200 の場合のみ partialSuccess 検出のため上限付きで読み取る
                raw_body = response.read(OTEL_RESPONSE_MAX_BYTES)
                return _parse_otlp_partial_success_warning(raw_body, endpoint=metrics_url)
            return None
    except urllib.error.HTTPError as error:
        with suppress(Exception):
            error.close()
        raise


_OTEL_EXPORT_LOCK = threading.Lock()
_OTEL_EXPORT_IN_FLIGHT = False
_OTEL_EXPORT_SKIPPED = 0
_OTEL_EXPORT_STARTED_AT = None
_OTEL_EXPORT_DEADLINE = OTEL_EXPORT_DEADLINE_SEC
_OTEL_EXPORT_GENERATION = 0
_OTEL_EXPORT_LIVE_THREADS = 0
# export 用スレッドが DNS 解決などで永久に戻らない場合に備え、開始から先行 export 自身の
# deadline のこの倍数を超えたら stale とみなしてフラグを強制解放する。通常の deadline 超過
# (thread.join が戻るケース) では stale 扱いにしない十分大きな値にする。
OTEL_EXPORT_STALE_DEADLINE_FACTOR = 10
# stale 解放を繰り返しても滞留 export スレッドが無制限に増えないよう、同時生存数に上限を置く。
OTEL_EXPORT_MAX_LIVE_THREADS = 4


def _export_otlp_json(metrics_url, body_bytes, *, timeout=OTEL_HTTP_TIMEOUT_SEC, deadline=OTEL_EXPORT_DEADLINE_SEC):
    global _OTEL_EXPORT_IN_FLIGHT, _OTEL_EXPORT_SKIPPED, _OTEL_EXPORT_STARTED_AT
    global _OTEL_EXPORT_DEADLINE, _OTEL_EXPORT_GENERATION, _OTEL_EXPORT_LIVE_THREADS
    stale_released = False
    with _OTEL_EXPORT_LOCK:
        skipped = 0
        if _OTEL_EXPORT_IN_FLIGHT:
            # stale 判定は先行 export 自身の deadline のみから決める (非正値で即 stale 化しない)。
            stale_deadline = _OTEL_EXPORT_DEADLINE if _OTEL_EXPORT_DEADLINE > 0 else OTEL_EXPORT_DEADLINE_SEC
            stale_after = stale_deadline * OTEL_EXPORT_STALE_DEADLINE_FACTOR
            started_at = _OTEL_EXPORT_STARTED_AT
            if (
                _OTEL_EXPORT_LIVE_THREADS < OTEL_EXPORT_MAX_LIVE_THREADS
                and started_at is not None
                and time.monotonic() - started_at > stale_after
            ):
                # in-flight のまま戻らない旧スレッドを諦め、新しい export を開始できるようにする。
                _OTEL_EXPORT_IN_FLIGHT = False
                stale_released = True
            else:
                # 前の export がまだ終わっていない間、または stale 滞留スレッドが上限に達している間は
                # 新しい export を開始せず skip として数える。
                # stale 解放を含めても同時生存する export thread は最大 OTEL_EXPORT_MAX_LIVE_THREADS に制限される。
                _OTEL_EXPORT_SKIPPED += 1
                skipped = _OTEL_EXPORT_SKIPPED
        if not _OTEL_EXPORT_IN_FLIGHT:
            _OTEL_EXPORT_IN_FLIGHT = True
            # skip カウンタは export のエピソードごとに数え直す (新しい export が
            # 開始できたら、次に固まったときの「初回 skip」で改めて warning を出すため)
            _OTEL_EXPORT_SKIPPED = 0
            _OTEL_EXPORT_GENERATION += 1
            generation = _OTEL_EXPORT_GENERATION
            _OTEL_EXPORT_STARTED_AT = time.monotonic()
            _OTEL_EXPORT_DEADLINE = deadline
            _OTEL_EXPORT_LIVE_THREADS += 1
    if skipped:
        # skip が続くこと自体は運用者が気づけるよう、初回と節目だけ warning を出す
        if skipped == 1 or skipped % 100 == 0:
            _otel_warn(f'OTel export skipped: previous export still in flight (skipped in current episode: {skipped})')
        return None

    result = {}

    def _run():
        global _OTEL_EXPORT_IN_FLIGHT, _OTEL_EXPORT_LIVE_THREADS
        try:
            result['partial_warning'] = _post_otlp_json(metrics_url, body_bytes, timeout=timeout)
        except Exception as exc:
            result['error'] = exc
        finally:
            with _OTEL_EXPORT_LOCK:
                _OTEL_EXPORT_LIVE_THREADS = max(0, _OTEL_EXPORT_LIVE_THREADS - 1)
                # 旧世代のスレッドが遅れて終了しても、stale 解放後に始まった新しい
                # export のフラグを消さない。
                if _OTEL_EXPORT_GENERATION == generation:
                    _OTEL_EXPORT_IN_FLIGHT = False

    try:
        if stale_released:
            _otel_warn('OTel export in-flight flag was stale; releasing it and starting a new export')
        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
    except BaseException:
        with _OTEL_EXPORT_LOCK:
            _OTEL_EXPORT_LIVE_THREADS = max(0, _OTEL_EXPORT_LIVE_THREADS - 1)
            if _OTEL_EXPORT_GENERATION == generation:
                _OTEL_EXPORT_IN_FLIGHT = False
        raise
    thread.join(timeout=deadline)
    if thread.is_alive():
        raise TimeoutError(f'OTel export exceeded {deadline}s deadline')
    if 'error' in result:
        raise result['error']
    return result.get('partial_warning')


class _OTelMetricsBatch:
    """1 tick または単発操作分のデルタメトリクスを集約し、fail-open で OTLP/HTTP JSON 送出する。"""

    def __init__(self, config, *, timeout=OTEL_HTTP_TIMEOUT_SEC, deadline=OTEL_EXPORT_DEADLINE_SEC):
        self.enabled = config is not None
        self.url = config['url'] if config else None
        self.service_name = config['service_name'] if config else 'cue'
        self.timeout = timeout
        self.deadline = deadline
        self.start_time_ns = time.time_ns() if self.enabled else 0
        self._counters = {}
        self._histograms = {}
        self._gauges = {}

    def record_counter(self, name, value=1, attributes=None, *, unit=''):
        if not self.enabled:
            return
        try:
            attr_key = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
            key = (name, unit, attr_key)
            self._counters[key] = self._counters.get(key, 0) + int(value)
        except Exception as error:
            _otel_warn(f'failed to record OTel counter {name!r}: {error!r}')

    def record_gauge(self, name, value, attributes=None, *, unit=''):
        """Observe a gauge value; rejects booleans and non-finite floats without raising."""
        if not self.enabled:
            return
        try:
            if isinstance(value, bool):
                raise ValueError(f'boolean value is not valid for gauge {name!r}')
            if isinstance(value, int):
                stored = int(value)
            else:
                stored = float(value)
                if not math.isfinite(stored):
                    return
            attr_key = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
            key = (name, unit, attr_key)
            self._gauges[key] = stored
        except Exception as error:
            _otel_warn(f'failed to record OTel gauge {name!r}: {error!r}')

    def record_histogram(self, name, value, attributes=None, *, unit='s'):
        if not self.enabled:
            return
        try:
            val = float(value)
            if not math.isfinite(val):
                return
            if val < 0.0:
                val = 0.0
            attr_key = tuple(sorted((str(k), str(v)) for k, v in (attributes or {}).items()))
            key = (name, unit, attr_key)
            entry = self._histograms.get(key)
            if entry is None:
                entry = {
                    'count': 0,
                    'sum': 0.0,
                    'min': val,
                    'max': val,
                    'buckets': [0] * (len(OTEL_DURATION_BUCKETS) + 1),
                }
                self._histograms[key] = entry
            idx = len(OTEL_DURATION_BUCKETS)
            for bucket_i, bound in enumerate(OTEL_DURATION_BUCKETS):
                if val <= bound:
                    idx = bucket_i
                    break
            entry['buckets'][idx] += 1
            entry['count'] += 1
            entry['sum'] += val
            entry['min'] = min(entry['min'], val)
            entry['max'] = max(entry['max'], val)
        except Exception as error:
            _otel_warn(f'failed to record OTel histogram {name!r}: {error!r}')

    def build_payload(self, end_time_ns=None):
        end_ns = max(self.start_time_ns, time.time_ns() if end_time_ns is None else int(end_time_ns))
        start_str = str(self.start_time_ns)
        end_str = str(end_ns)
        metrics = []

        counter_groups = {}
        for (name, unit, attr_key), total in self._counters.items():
            counter_groups.setdefault((name, unit), []).append((attr_key, total))
        for (name, unit), points in counter_groups.items():
            metric = {
                'name': name,
                'sum': {
                    'dataPoints': [
                        {
                            'attributes': _otlp_attributes(dict(attr_key)),
                            'startTimeUnixNano': start_str,
                            'timeUnixNano': end_str,
                            'asInt': str(total),
                        }
                        for attr_key, total in points
                    ],
                    'aggregationTemporality': 1,
                    'isMonotonic': True,
                },
            }
            if unit:
                metric['unit'] = unit
            metrics.append(metric)

        hist_groups = {}
        for (name, unit, attr_key), entry in self._histograms.items():
            hist_groups.setdefault((name, unit), []).append((attr_key, entry))
        for (name, unit), points in hist_groups.items():
            metric = {
                'name': name,
                'histogram': {
                    'dataPoints': [
                        {
                            'attributes': _otlp_attributes(dict(attr_key)),
                            'startTimeUnixNano': start_str,
                            'timeUnixNano': end_str,
                            'count': str(entry['count']),
                            'sum': entry['sum'],
                            'min': entry['min'],
                            'max': entry['max'],
                            'bucketCounts': [str(c) for c in entry['buckets']],
                            'explicitBounds': list(OTEL_DURATION_BUCKETS),
                        }
                        for attr_key, entry in points
                    ],
                    'aggregationTemporality': 1,
                },
            }
            if unit:
                metric['unit'] = unit
            metrics.append(metric)

        gauge_groups = {}
        for (name, unit, attr_key), val in self._gauges.items():
            gauge_groups.setdefault((name, unit), []).append((attr_key, val))
        for (name, unit), points in sorted(gauge_groups.items()):
            data_points = []
            for attr_key, val in sorted(points, key=lambda item: item[0]):
                dp = {
                    'attributes': _otlp_attributes(dict(attr_key)),
                    'timeUnixNano': end_str,
                }
                if isinstance(val, int) and not isinstance(val, bool):
                    dp['asInt'] = str(val)
                else:
                    dp['asDouble'] = val
                data_points.append(dp)
            metric = {
                'name': name,
                'gauge': {'dataPoints': data_points},
            }
            if unit:
                metric['unit'] = unit
            metrics.append(metric)

        return {
            'resourceMetrics': [
                {
                    'resource': {
                        'attributes': _otlp_attributes({'service.name': self.service_name}),
                    },
                    'scopeMetrics': [
                        {
                            'scope': {'name': OTEL_SCOPE_NAME},
                            'metrics': metrics,
                        }
                    ],
                }
            ]
        }

    def flush(self):
        if not self.enabled or (not self._counters and not self._histograms and not self._gauges):
            return
        try:
            payload = self.build_payload()
            body = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
            partial_warning = _export_otlp_json(
                self.url,
                body,
                timeout=self.timeout,
                deadline=self.deadline,
            )
            if partial_warning:
                _otel_warn(_scrub_otel_endpoint(partial_warning, self.url))
        except Exception as error:
            _otel_warn(_format_otel_export_error(error, endpoint=self.url))


def _otel_metrics_from_env():
    try:
        return _OTelMetricsBatch(_otel_config_from_env())
    except Exception as error:
        _otel_warn(f'failed to initialize OTel metrics: {error!r}')
        return _OTelMetricsBatch(None)


def _emit_task_created(kind, *, source='add_task'):
    batch = _otel_metrics_from_env()
    if not batch.enabled:
        return
    batch.record_counter('cue.tasks.created', 1, {'kind': kind, 'source': source})
    batch.flush()


CHECK_TICK_BUDGET_SEC = 240.0
CHECK_FINALIZE_RESERVE_SEC = 2.0
CHECK_COMMIT_RESERVE_SEC = 2.0
CHECK_COMMIT_BUSY_TIMEOUT_MS = 5000
CHECK_WAKE_PASS_BUDGET_SEC = 20.0
CHECK_WAKE_ITEM_TIMEOUT_SEC = 5.0
CHECK_WAKE_CB_LIMIT = 2
CHECK_GIT_TIMEOUT_SEC = 5.0
CHECK_MAX_TIMEOUT_SEC = 180.0
CHECK_MAX_FAULT_THRESHOLD = (1 << 63) - 1
CHECK_KILL_GRACE_SEC = 5.0
CHECK_INTERRUPT_KILL_GRACE_SEC = 0.5
CHECK_KILL_WAIT_SEC = 1.0
CHECK_DRAIN_JOIN_SEC = 0.5
CHECK_STDOUT_LIMIT = 65536
CHECK_STDERR_LIMIT = 65536
CHECK_EXCERPT_LIMIT = 4096
CHECK_EVENT_CAP = 20
CHECK_RETENTION_DAYS = 30
CHECK_PRUNE_BATCH = 200
CHECK_FAULT_SKILL = 'check-fault'
CHECK_KEY_RE = re.compile(r'^[A-Za-z0-9._/-]{1,200}$')
CHECK_SUCCESS_OUTCOMES = ('ok_silent', 'fired', 'suppressed', 'mixed')
CHECK_FAILURE_OUTCOMES = ('failed_exit', 'failed_timeout', 'failed_output')
CHECK_ALL_OUTCOMES = (*CHECK_SUCCESS_OUTCOMES, *CHECK_FAILURE_OUTCOMES, 'aborted')
CHECK_ALLOWED_KEYS = frozenset({'name', 'interval', 'command', 'timeout', 'skill', 'env', 'fault_threshold', 'enabled'})
# check 由来タスクの滞留検出。設定が無ければ無効で、閾値だけ既定 2 時間。tasks / check_tasks へ行を足すだけで
# 既存の表・user_version は変えない。候補は check 由来の todo タスク (通知そのものは候補にしない)。
CHECK_STAGNATION_KIND = 'stagnation'
CHECK_STAGNATION_CHECK_NAME = 'task-stagnation'
CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC = 7200
CHECK_STAGNATION_MAX_THRESHOLD_SEC = (1 << 63) - 1
CHECK_STAGNATION_ALLOWED_KEYS = frozenset({'enabled', 'threshold_seconds'})
CHECK_STAGNATION_TITLE = '[task-stagnation] check 由来の todo タスクが滞留しています'
CHECK_STAGNATION_DONE_WHEN = '滞留している check 由来の todo タスクを処理して done にする'
CORE_ENGINE_KEYS = ('c1', 'c2', 'c3', 'c4_c8', 'c10', 'c11', 'c12')
CORE_ENGINE_VALUES = frozenset({'python', 'rust'})
CHECK_ADAPTER_TIMEOUT_SEC = 30.0
CHECK_ADAPTER_DRAIN_GRACE_SEC = 0.05
CHECK_ADAPTER_STDIN_LIMIT = 1024 * 1024
CHECK_ADAPTER_STDOUT_LIMIT = 64 * 1024 * 1024
CHECK_ADAPTER_STDERR_LIMIT = 65536
CHECK_SELECT_DUE_MAX_BYTES = 960 * 1024


class CheckConfigError(Exception):
    """checkout 検査または checks.toml の検証失敗。tick 全体を config_error として止める。"""


class CoreAdapterError(Exception):
    """cue-core-adapter の呼び出し失敗・不正応答・ok=false 応答。"""


class CoreAdapterTimeoutError(CoreAdapterError):
    """cue-core-adapter の呼び出し前に予算切れ、または実行が timeout で打ち切られた。"""


def default_core_engine_config():
    return {key: 'python' for key in CORE_ENGINE_KEYS}


def parse_core_engine_config(raw):
    """checks.toml の [core_engine] を厳密に検査する。省略時は全て python。"""
    if raw is None:
        return default_core_engine_config()
    if not isinstance(raw, dict):
        raise CheckConfigError('checks.toml の core_engine はテーブルである必要があります')
    unknown_keys = set(raw) - set(CORE_ENGINE_KEYS)
    if unknown_keys:
        raise CheckConfigError(f'core_engine に未知の項目があります: {", ".join(sorted(unknown_keys))}')
    result = default_core_engine_config()
    for key, value in raw.items():
        if type(value) is not str or value not in CORE_ENGINE_VALUES:
            raise CheckConfigError(f'core_engine.{key} は "python" または "rust" である必要があります')
        result[key] = value
    return result


def _validate_core_engine_arg(engine):
    if engine not in CORE_ENGINE_VALUES:
        raise ValueError(f'invalid core engine {engine!r}; expected "python" or "rust"')
    return engine


def _read_regular_text_nonblocking(path):
    """FIFO 等の非通常ファイルでブロックせず UTF-8 テキストを読む。"""
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, 'not a regular file', os.fspath(path))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, 'r', encoding='utf-8') as handle:
        return handle.read()


def load_core_engine_config(config_path):
    """[core_engine] だけを読む軽量ローダ (git 検査なし)。失敗時は全て python に倒す。"""
    if not config_path:
        return default_core_engine_config()
    try:
        path = Path(config_path).expanduser()
        raw_text = _read_regular_text_nonblocking(path)
        parsed = tomllib.loads(raw_text)
        if not isinstance(parsed, dict):
            return default_core_engine_config()
        return parse_core_engine_config(parsed.get('core_engine'))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, CheckConfigError, ValueError, TypeError):
        return default_core_engine_config()


def parse_task_stagnation_config(raw):
    """checks.toml の [task_stagnation] を検査する。無ければ無効・既定閾値。"""
    if raw is None:
        return {'enabled': False, 'threshold_seconds': CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC}
    if not isinstance(raw, dict):
        raise CheckConfigError('checks.toml の task_stagnation はテーブルである必要があります')
    unknown_keys = set(raw) - CHECK_STAGNATION_ALLOWED_KEYS
    if unknown_keys:
        raise CheckConfigError(f'task_stagnation に未知の項目があります: {", ".join(sorted(unknown_keys))}')

    enabled = raw.get('enabled', False)
    if not isinstance(enabled, bool):
        raise CheckConfigError('task_stagnation.enabled は真偽値である必要があります')

    threshold = raw.get('threshold_seconds', CHECK_STAGNATION_DEFAULT_THRESHOLD_SEC)
    if (
        isinstance(threshold, bool) or not isinstance(threshold, int)
        or not (1 <= threshold <= CHECK_STAGNATION_MAX_THRESHOLD_SEC)
    ):
        raise CheckConfigError(
            f'task_stagnation.threshold_seconds は 1 以上 {CHECK_STAGNATION_MAX_THRESHOLD_SEC} 以下の整数である必要があります'
        )
    return {'enabled': enabled, 'threshold_seconds': threshold}


def _parse_check_now_env():
    """テスト用の現在時刻注入 (CUE_CHECK_NOW: epoch 秒または timezone 付き ISO 8601)。"""
    raw = os.environ.get('CUE_CHECK_NOW')
    if not raw:
        return None
    try:
        value = float(raw)
        if math.isfinite(value):
            return value
    except ValueError:
        pass
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def _iso_utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec='microseconds')


def _parse_iso_ts(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def _has_surrogate(value):
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _raise_on_non_dict_surrogate(value):
    if type(value) is str:
        if _has_surrogate(value):
            raise ValueError('lone surrogate in JSON')
    elif type(value) is list:
        stack = [value]
        while stack:
            cur = stack.pop()
            for elem in cur:
                if type(elem) is str:
                    if _has_surrogate(elem):
                        raise ValueError('lone surrogate in JSON')
                elif type(elem) is list:
                    stack.append(elem)


def _json_pairs_reject_surrogates(pairs):
    out = {}
    for key, val in pairs:
        if _has_surrogate(key):
            raise ValueError('lone surrogate in JSON key')
        _raise_on_non_dict_surrogate(val)
        out[key] = val
    return out


def _first_invalid_config_text_char(value):
    for ch in value:
        if ch == '\x00' or (0xD800 <= ord(ch) <= 0xDFFF) or not (ch.isprintable() or unicodedata.category(ch) == 'Zs'):
            return ch
    return None


def _is_valid_config_text(value):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and _first_invalid_config_text_char(value) is None
    )


def _config_text_error(label, value):
    req = '非空で printable または Zs の文字のみを含む文字列'
    if isinstance(value, str):
        bad_ch = _first_invalid_config_text_char(value)
        if bad_ch is not None:
            return f'{label} に拒否された文字 U+{ord(bad_ch):04X} が含まれています ({req}である必要があります)'
    return f'{label} は{req}である必要があります'


def _json_contains_surrogate(root):
    stack = [root]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _has_surrogate(item):
                return True
        elif isinstance(item, dict):
            for key, val in item.items():
                if isinstance(key, str) and _has_surrogate(key):
                    return True
                if isinstance(val, (str, dict, list)):
                    stack.append(val)
        elif isinstance(item, list):
            for elem in item:
                if isinstance(elem, (str, dict, list)):
                    stack.append(elem)
    return False


def _excerpt_4k(raw):
    """バイト列を最大 4KiB の有効な UTF-8 文字列抜粋にする。"""
    if not raw:
        return ''
    text_out = raw[:CHECK_EXCERPT_LIMIT].decode('utf-8', errors='replace')
    encoded = text_out.encode('utf-8')
    if len(encoded) <= CHECK_EXCERPT_LIMIT:
        return text_out
    # U+FFFD 置換で 4KiB をわずかに超えた場合だけ末尾文字を削って 4KiB 以内に収める
    while len(text_out.encode('utf-8')) > CHECK_EXCERPT_LIMIT:
        text_out = text_out[:-1]
    return text_out


def _resolve_check_db_path(db_path):
    """DB パスの symlink を解決した実体パスを返す。"""
    return Path(db_path).expanduser().resolve()


def check_lock_path(db_path):
    """DB と同じ永続ディレクトリに置く固定パスの flock 用 lockfile。終了時に unlink しない。"""
    target = _resolve_check_db_path(db_path)
    return target.parent / (target.name + '.check.lock')


def default_run_inbox_bin():
    override = os.environ.get('CUE_RUN_INBOX_BIN')
    if override:
        return override
    candidate = Path.home() / '.claude' / 'skills' / 'herdr-orchestrate' / 'scripts' / 'run-inbox.sh'
    return str(candidate) if candidate.exists() else 'run-inbox.sh'


@contextmanager
def _check_db(db_path, *, busy_timeout_ms=5000):
    """check runner 用の DB 接続。WAL 切替や DDL は行わない (flock 取得後の初期化のみが行う)。"""
    resolved = _resolve_check_db_path(db_path)
    timeout_ms = max(0, int(busy_timeout_ms))
    connection = sqlite3.connect(str(resolved), timeout=timeout_ms / 1000.0)
    connection.row_factory = sqlite3.Row
    connection.execute(f'PRAGMA busy_timeout={timeout_ms}')
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def ensure_check_schema(db_path):
    """flock 取得後の (1)〜(2) の間でのみ呼ぶ。WAL 切替と additive テーブル作成を行う (user_version は 2 のまま)。"""
    resolved = _resolve_check_db_path(db_path)
    Store(resolved)
    connection = sqlite3.connect(str(resolved), timeout=5.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA busy_timeout=5000')
        connection.execute('PRAGMA journal_mode=WAL')
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('''CREATE TABLE IF NOT EXISTS checks (
                name TEXT PRIMARY KEY,
                interval REAL NOT NULL,
                command TEXT NOT NULL,
                timeout REAL NOT NULL,
                skill TEXT NOT NULL,
                env TEXT NOT NULL DEFAULT '{}',
                fault_threshold INTEGER NOT NULL DEFAULT 3,
                enabled INTEGER NOT NULL DEFAULT 1,
                toml_order INTEGER NOT NULL DEFAULT 0,
                last_started TEXT,
                last_actual_started_at TEXT,
                last_outcome TEXT,
                fault_count INTEGER NOT NULL DEFAULT 0,
                prev_command TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL)''')
            connection.execute('''CREATE TABLE IF NOT EXISTS check_runs (
                id INTEGER PRIMARY KEY,
                tick_id INTEGER NOT NULL,
                check_name TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                exit_code INTEGER,
                outcome TEXT NOT NULL,
                stdout_excerpt TEXT NOT NULL DEFAULT '',
                stderr_excerpt TEXT NOT NULL DEFAULT '',
                events_deferred INTEGER NOT NULL DEFAULT 0,
                clock_anomaly INTEGER NOT NULL DEFAULT 0)''')
            connection.execute('CREATE INDEX IF NOT EXISTS check_runs_started ON check_runs(started_at)')
            connection.execute('CREATE INDEX IF NOT EXISTS check_runs_check ON check_runs(check_name, id)')
            connection.execute('CREATE INDEX IF NOT EXISTS check_runs_tick ON check_runs(tick_id)')
            connection.execute('''CREATE TABLE IF NOT EXISTS check_run_events (
                id INTEGER PRIMARY KEY,
                run_id INTEGER NOT NULL,
                dedup_key TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL,
                task_id TEXT,
                suppressed_by_task_id TEXT)''')
            connection.execute('CREATE INDEX IF NOT EXISTS check_run_events_run ON check_run_events(run_id)')
            connection.execute('''CREATE TABLE IF NOT EXISTS check_ticks (
                id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                status TEXT NOT NULL,
                wake_failed INTEGER NOT NULL DEFAULT 0,
                unnotified_tasks INTEGER NOT NULL DEFAULT 0,
                checks_deferred INTEGER,
                wake_disabled INTEGER NOT NULL DEFAULT 0)''')
            if 'wake_disabled' not in {row['name'] for row in connection.execute('PRAGMA table_info(check_ticks)')}:
                connection.execute('ALTER TABLE check_ticks ADD COLUMN wake_disabled INTEGER NOT NULL DEFAULT 0')
            connection.execute('CREATE INDEX IF NOT EXISTS check_ticks_started ON check_ticks(started_at)')
            connection.execute('''CREATE TABLE IF NOT EXISTS check_tasks (
                task_id TEXT PRIMARY KEY,
                check_name TEXT NOT NULL,
                kind TEXT NOT NULL,
                dedup_key TEXT NOT NULL DEFAULT '',
                skill TEXT NOT NULL,
                needs_wake INTEGER NOT NULL DEFAULT 1,
                notified_at TEXT,
                last_wake_attempt_at TEXT,
                created_at TEXT NOT NULL)''')
            connection.execute('CREATE INDEX IF NOT EXISTS check_tasks_dedup ON check_tasks(check_name, kind, dedup_key)')
            connection.execute('CREATE INDEX IF NOT EXISTS check_tasks_wake ON check_tasks(needs_wake) WHERE needs_wake=1')
    finally:
        connection.close()


def _record_skipped_tick(db_path, started_iso, *, wake_enabled=True):
    """ロック不取得時の最小 skip 記録。DDL・WAL 切替は行わず、競合で書けない場合は stderr に残して終了する。"""
    resolved = _resolve_check_db_path(db_path)
    if not resolved.exists():
        print('warning: check tick skipped (lock held, DB not initialized)', file=sys.stderr)
        return None
    connection = None
    try:
        # ブロックし続けないよう短い timeout にする
        connection = sqlite3.connect(str(resolved), timeout=0.5)
        connection.execute('PRAGMA busy_timeout=500')
        with connection:
            tick_columns = {row[1] for row in connection.execute('PRAGMA table_info(check_ticks)')}
            if 'wake_disabled' in tick_columns:
                cursor = connection.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, ?, 'skipped', 0, 0, NULL, ?)",
                    (started_iso, started_iso, int(not wake_enabled)),
                )
            else:
                cursor = connection.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) VALUES(?, ?, 'skipped', 0, 0, NULL)",
                    (started_iso, started_iso),
                )
            return cursor.lastrowid
    except sqlite3.Error as error:
        print(f'warning: check tick skipped (failed to record skip: {error})', file=sys.stderr)
        return None
    finally:
        if connection is not None:
            with suppress(sqlite3.Error):
                connection.close()


def _pgid_alive(pgid):
    """プロセスグループ pgid に残存プロセスがあるか確認する。"""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_process_group(
    process, grace_sec, *, kill_wait_sec=CHECK_KILL_WAIT_SEC,
    deadline=None, tail_reserve_sec=0.0, mono_fn=time.monotonic,
):
    """プロセスグループ全体へ SIGTERM → grace_sec 猶予後に残存があれば SIGKILL。
    deadline (mono_fn 基準の絶対期限) が指定されている場合、SIGTERM 猶予と SIGKILL 後の回収待ちを
    その絶対期限内に収める。各フェーズ開始時点の単一時刻サンプルと deadline の最小値でフェーズ期限を決め、
    開始遅延や後から取った時刻への加算で cleanup 窓が後ろへずれないようにする。"""
    pgid = process.pid
    with suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pgid, signal.SIGTERM)

    grace_cap = max(0.0, float(grace_sec))
    kill_wait_cap = max(0.0, float(kill_wait_sec))
    tail_cap = max(0.0, float(tail_reserve_sec))

    term_start = mono_fn()
    if deadline is None:
        grace_budget = grace_cap
        kill_wait_budget = kill_wait_cap
        term_deadline = term_start + grace_budget
    else:
        cleanup_rem = max(0.0, deadline - term_start)
        total_cap = grace_cap + kill_wait_cap + tail_cap
        if total_cap <= 0 or cleanup_rem <= 0:
            grace_budget = 0.0
            kill_wait_budget = 0.0
        elif cleanup_rem >= total_cap:
            grace_budget = grace_cap
            kill_wait_budget = kill_wait_cap
        else:
            scale = cleanup_rem / total_cap
            grace_budget = grace_cap * scale
            kill_wait_budget = kill_wait_cap * scale
        term_deadline = min(term_start + grace_budget, deadline)

    term_real_deadline = time.monotonic() + max(0.0, term_deadline - term_start)
    while True:
        remaining = min(term_deadline - mono_fn(), term_real_deadline - time.monotonic())
        if process.returncode is None:
            if remaining > 0:
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    break
            else:
                process.poll()
                if process.returncode is None:
                    break
        # リーダー終了済み (reap 済み)。グループ内の子孫残存を killpg(pgid, 0) で確認する
        if not _pgid_alive(pgid):
            return
        remaining = min(term_deadline - mono_fn(), term_real_deadline - time.monotonic())
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))

    if process.returncode is None or _pgid_alive(pgid):
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pgid, signal.SIGKILL)
    kill_wait_start = mono_fn()
    kill_wait_deadline = kill_wait_start + kill_wait_budget
    if deadline is not None:
        kill_wait_deadline = min(kill_wait_deadline, deadline)
    kill_wait_effective = max(0.0, kill_wait_deadline - kill_wait_start)
    kill_wait_real_deadline = time.monotonic() + kill_wait_effective
    leader_wait_timed_out = False
    if process.returncode is None:
        wait_remaining = min(
            kill_wait_deadline - mono_fn(),
            kill_wait_real_deadline - time.monotonic(),
        )
        if wait_remaining > 0:
            try:
                process.wait(timeout=wait_remaining)
            except subprocess.TimeoutExpired:
                leader_wait_timed_out = True
            except OSError:
                pass
        else:
            process.poll()
            if process.returncode is None:
                leader_wait_timed_out = True
    while _pgid_alive(pgid):
        wait_remaining = min(
            kill_wait_deadline - mono_fn(),
            kill_wait_real_deadline - time.monotonic(),
        )
        if wait_remaining <= 0:
            break
        time.sleep(min(0.01, wait_remaining))
    if leader_wait_timed_out or process.returncode is None or _pgid_alive(pgid):
        print(
            f'warning: process group {pgid} did not terminate within {kill_wait_effective:.2f}s after SIGKILL',
            file=sys.stderr,
        )


def _run_subprocess_bounded(argv, *, cwd=None, env=None, timeout=5.0, kill_grace=0.5):
    """プロセスグループで実行し、タイムアウトや割り込み時はグループごと確実に終了させる。"""
    try:
        process = subprocess.Popen(
            argv, cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        return None, b'', str(error).encode('utf-8', errors='replace'), False
    try:
        out, err = process.communicate(timeout=max(0.01, timeout))
        return process.returncode, out, err, False
    except subprocess.TimeoutExpired:
        _terminate_process_group(process, kill_grace)
        with suppress(OSError, ValueError):
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()
        return None, b'', b'timeout', True
    except BaseException:
        # KeyboardInterrupt 等で抜ける前にプロセスグループを上限付きで停止・回収する
        _terminate_process_group(process, min(kill_grace, CHECK_INTERRUPT_KILL_GRACE_SEC))
        with suppress(OSError, ValueError):
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()
        raise


def resolve_core_adapter_path():
    """cue-core-adapter バイナリのパスを解決する。"""
    override = os.environ.get('DECISION_INBOX_CORE_ADAPTER')
    if override:
        return Path(override).expanduser()
    return ROOT / 'cue-core-adapter'


def _reject_adapter_json_constant(value):
    raise ValueError(f'non-standard JSON constant: {value}')


def _parse_adapter_finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f'non-finite JSON float: {token}')
    return value


def _reject_adapter_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key: {key!r}')
        result[key] = value
    return result


def _write_stdin_pipe(stream, data, state):
    try:
        view = memoryview(data)
        offset = 0
        while offset < len(data):
            written = stream.write(view[offset:offset + 65536])
            if written is None:
                written = len(view[offset:offset + 65536])
            offset += written
        stream.flush()
    except (BrokenPipeError, OSError, ValueError) as error:
        state['error'] = error
    finally:
        with suppress(OSError, ValueError):
            stream.close()


def _adapter_require_dict(val, ctx):
    if not isinstance(val, dict):
        raise CoreAdapterError(f'{ctx}: expected object')
    return val


def _adapter_require_list(val, ctx):
    if not isinstance(val, list):
        raise CoreAdapterError(f'{ctx}: expected list')
    return val


def _adapter_require_str(val, ctx):
    if not isinstance(val, str):
        raise CoreAdapterError(f'{ctx}: expected string')
    return val


def _adapter_require_bool(val, ctx):
    if not isinstance(val, bool):
        raise CoreAdapterError(f'{ctx}: expected bool')
    return val


SQLITE_INT64_MIN = -(1 << 63)
SQLITE_INT64_MAX = (1 << 63) - 1


def _adapter_require_int(val, ctx, *, min_value=None, max_value=None):
    if isinstance(val, bool) or not isinstance(val, int):
        raise CoreAdapterError(f'{ctx}: expected int')
    if min_value is not None and val < min_value:
        raise CoreAdapterError(f'{ctx}: expected int >= {min_value}')
    if max_value is not None and val > max_value:
        raise CoreAdapterError(f'{ctx}: expected int <= {max_value}')
    return val


def _adapter_require_key(mapping, key, ctx):
    if key not in mapping:
        raise CoreAdapterError(f'{ctx}: missing required key {key!r}')
    return mapping[key]


def _adapter_require_num(val, ctx, *, min_value=None, exclusive_min=None):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise CoreAdapterError(f'{ctx}: expected finite number')
    try:
        fval = float(val)
    except OverflowError as error:
        raise CoreAdapterError(f'{ctx}: expected finite number') from error
    if not math.isfinite(fval):
        raise CoreAdapterError(f'{ctx}: expected finite number')
    if min_value is not None and fval < min_value:
        raise CoreAdapterError(f'{ctx}: expected number >= {min_value}')
    if exclusive_min is not None and fval <= exclusive_min:
        raise CoreAdapterError(f'{ctx}: expected number > {exclusive_min}')
    return fval


def _require_new_task_needs_wake(val, ctx):
    needs_wake = _adapter_require_int(val, ctx, min_value=0, max_value=SQLITE_INT64_MAX)
    if needs_wake != 1:
        raise CoreAdapterError(f'{ctx}: expected 1, got {needs_wake}')
    return needs_wake


def _adapter_validate_core_engine(ce_val):
    _adapter_require_dict(ce_val, 'validate_config.core_engine')
    if set(ce_val.keys()) != set(CORE_ENGINE_KEYS):
        raise CoreAdapterError('validate_config.core_engine: must contain exact 7 core keys')
    for key, val in ce_val.items():
        if not isinstance(val, str) or val not in ('python', 'rust'):
            raise CoreAdapterError(f'validate_config.core_engine.{key}: invalid engine {val!r}')
    return dict(ce_val)


def _adapter_validate_finalize_tick(
    resp,
    *,
    expect_tick_update,
    expected_tick_id=None,
    proposed_status=None,
    proposed_exit_code=None,
):
    valid_statuses = ('ok', 'aborted', 'config_error', 'failed')
    tu = _adapter_require_key(resp, 'tick_update', 'finalize_tick')
    tu_status = None
    if expect_tick_update:
        _adapter_require_dict(tu, 'finalize_tick.tick_update')
        tu_tick_id = _adapter_require_int(
            _adapter_require_key(tu, 'tick_id', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.tick_id',
            min_value=SQLITE_INT64_MIN,
            max_value=SQLITE_INT64_MAX,
        )
        if expected_tick_id is not None and tu_tick_id != expected_tick_id:
            raise CoreAdapterError(
                f'finalize_tick.tick_update.tick_id mismatch: expected {expected_tick_id}, got {tu_tick_id}'
            )
        _adapter_require_str(
            _adapter_require_key(tu, 'finished_at', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.finished_at',
        )
        tu_status = _adapter_require_str(
            _adapter_require_key(tu, 'status', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.status',
        )
        if tu_status not in valid_statuses:
            raise CoreAdapterError(f'finalize_tick.tick_update.status: invalid {tu_status!r}')
        _adapter_require_int(
            _adapter_require_key(tu, 'wake_failed', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.wake_failed',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        _adapter_require_int(
            _adapter_require_key(tu, 'unnotified_tasks', 'finalize_tick.tick_update'),
            'finalize_tick.tick_update.unnotified_tasks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        deferred = _adapter_require_key(tu, 'checks_deferred', 'finalize_tick.tick_update')
        if deferred is not None:
            _adapter_require_int(
                deferred,
                'finalize_tick.tick_update.checks_deferred',
                min_value=0,
                max_value=SQLITE_INT64_MAX,
            )
    elif tu is not None:
        raise CoreAdapterError('finalize_tick.tick_update: expected null on db_error')

    rb = _adapter_require_dict(
        _adapter_require_key(resp, 'result_body', 'finalize_tick'),
        'finalize_tick.result_body',
    )
    rb_tick_id = _adapter_require_int(
        _adapter_require_key(rb, 'tick_id', 'finalize_tick.result_body'),
        'finalize_tick.result_body.tick_id',
        min_value=SQLITE_INT64_MIN,
        max_value=SQLITE_INT64_MAX,
    )
    if expected_tick_id is not None and rb_tick_id != expected_tick_id:
        raise CoreAdapterError(
            f'finalize_tick.result_body.tick_id mismatch: expected {expected_tick_id}, got {rb_tick_id}'
        )
    rb_status = _adapter_require_str(
        _adapter_require_key(rb, 'status', 'finalize_tick.result_body'),
        'finalize_tick.result_body.status',
    )
    if rb_status not in valid_statuses:
        raise CoreAdapterError(f'finalize_tick.result_body.status: invalid {rb_status!r}')
    _adapter_require_str(
        _adapter_require_key(rb, 'started_at', 'finalize_tick.result_body'),
        'finalize_tick.result_body.started_at',
    )
    _adapter_require_str(
        _adapter_require_key(rb, 'finished_at', 'finalize_tick.result_body'),
        'finalize_tick.result_body.finished_at',
    )
    _adapter_require_int(
        _adapter_require_key(rb, 'wake_failed', 'finalize_tick.result_body'),
        'finalize_tick.result_body.wake_failed',
        min_value=0,
        max_value=SQLITE_INT64_MAX,
    )
    rb_unnotified = _adapter_require_key(rb, 'unnotified_tasks', 'finalize_tick.result_body')
    if expect_tick_update:
        _adapter_require_int(
            rb_unnotified,
            'finalize_tick.result_body.unnotified_tasks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
    elif rb_unnotified is not None:
        _adapter_require_int(
            rb_unnotified,
            'finalize_tick.result_body.unnotified_tasks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
    rb_deferred = _adapter_require_key(rb, 'checks_deferred', 'finalize_tick.result_body')
    if rb_deferred is not None:
        _adapter_require_int(
            rb_deferred,
            'finalize_tick.result_body.checks_deferred',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
    if rb.get('error') is not None:
        _adapter_require_str(rb.get('error'), 'finalize_tick.result_body.error')

    ec = _adapter_require_int(_adapter_require_key(resp, 'exit_code', 'finalize_tick'), 'finalize_tick.exit_code')
    if ec not in (0, 1):
        raise CoreAdapterError(f'finalize_tick.exit_code: invalid {ec!r}')
    _adapter_require_bool(
        _adapter_require_key(resp, 'end_wake_truncated', 'finalize_tick'),
        'finalize_tick.end_wake_truncated',
    )
    otel_obj = _adapter_require_dict(_adapter_require_key(resp, 'otel', 'finalize_tick'), 'finalize_tick.otel')
    otel_st = _adapter_require_str(_adapter_require_key(otel_obj, 'status', 'finalize_tick.otel'), 'finalize_tick.otel.status')
    if otel_st not in valid_statuses:
        raise CoreAdapterError(f'finalize_tick.otel.status: invalid {otel_st!r}')
    _adapter_require_num(
        _adapter_require_key(otel_obj, 'duration_sec', 'finalize_tick.otel'),
        'finalize_tick.otel.duration_sec',
        min_value=0.0,
    )

    if expect_tick_update and (tu_status != rb_status or otel_st != rb_status):
        raise CoreAdapterError(
            f'finalize_tick status mismatch: tick_update={tu_status!r}, result_body={rb_status!r}, otel={otel_st!r}'
        )
    if not expect_tick_update and otel_st != rb_status:
        raise CoreAdapterError(
            f'finalize_tick status mismatch: result_body={rb_status!r}, otel={otel_st!r}'
        )
    expected_ec = 0 if rb_status in ('ok', 'aborted') else 1
    if ec != expected_ec:
        raise CoreAdapterError(
            f'finalize_tick exit_code mismatch: status={rb_status!r}, exit_code={ec!r}'
        )
    if expect_tick_update:
        if proposed_status is not None and rb_status != proposed_status:
            raise CoreAdapterError(
                f'finalize_tick status mismatch: expected proposed_status={proposed_status!r}, got {rb_status!r}'
            )
        if proposed_exit_code is not None and ec != proposed_exit_code:
            raise CoreAdapterError(
                f'finalize_tick exit_code mismatch: expected proposed_exit_code={proposed_exit_code!r}, got {ec!r}'
            )
    else:
        if rb_status in ('ok', 'aborted') or ec == 0:
            raise CoreAdapterError(
                f'finalize_tick status mismatch: cannot report {rb_status!r} / exit_code={ec!r} on db_error'
            )
        if proposed_status is not None:
            expected_db_err_status = 'config_error' if proposed_status == 'config_error' else 'failed'
            if rb_status != expected_db_err_status:
                raise CoreAdapterError(
                    f'finalize_tick db_error status mismatch: expected {expected_db_err_status!r}, got {rb_status!r}'
                )


def _invoke_core_adapter(payload, *, op=None, timeout=CHECK_ADAPTER_TIMEOUT_SEC):
    """cue-core-adapter を有界なプロセス寿命と出力上限で起動し、JSON 1 件をやり取りする。"""
    if timeout is None:
        timeout_val = CHECK_ADAPTER_TIMEOUT_SEC
    else:
        timeout_f = float(timeout)
        if not math.isfinite(timeout_f):
            raise CoreAdapterError(f'core adapter invalid timeout ({timeout_f!r})')
        if timeout_f <= 0.0:
            raise CoreAdapterTimeoutError(f'core adapter budget exhausted before launch ({timeout_f:.3f}s)')
        timeout_val = min(CHECK_ADAPTER_TIMEOUT_SEC, timeout_f)

    real_deadline = time.monotonic() + timeout_val

    try:
        payload_bytes = json.dumps(
            payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False,
        ).encode('utf-8')
    except (TypeError, ValueError) as error:
        raise CoreAdapterError(f'failed to encode core adapter request: {error}') from error

    if time.monotonic() >= real_deadline:
        raise CoreAdapterTimeoutError(f'core adapter budget exhausted before launch ({timeout_val:.3f}s)')

    adapter_path = resolve_core_adapter_path()
    try:
        process = subprocess.Popen(
            [str(adapter_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        raise CoreAdapterError(f'failed to launch core adapter {adapter_path}: {error}') from error

    in_state = {'error': None}
    out_state = {'chunks': [], 'eof': False, 'error': False}
    err_state = {'chunks': [], 'eof': False, 'error': False}
    in_thread = threading.Thread(target=_write_stdin_pipe, args=(process.stdin, payload_bytes, in_state), daemon=True)
    out_thread = threading.Thread(target=_drain_pipe, args=(process.stdout, CHECK_ADAPTER_STDOUT_LIMIT + 1, out_state), daemon=True)
    err_thread = threading.Thread(target=_drain_pipe, args=(process.stderr, CHECK_ADAPTER_STDERR_LIMIT, err_state), daemon=True)
    in_thread.start()
    out_thread.start()
    err_thread.start()

    cleanup_reserve = min(0.5, timeout_val * 0.35)
    wait_deadline = max(time.monotonic(), real_deadline - cleanup_reserve)

    def _cleanup_adapter_group(grace, *, deadline=None):
        dl = real_deadline if deadline is None else deadline
        rem_total = max(0.0, dl - time.monotonic())
        tail_reserve = min(CHECK_DRAIN_JOIN_SEC, rem_total * 0.25)
        _terminate_process_group(
            process,
            grace,
            kill_wait_sec=CHECK_KILL_WAIT_SEC,
            deadline=dl,
            tail_reserve_sec=tail_reserve,
            mono_fn=time.monotonic,
        )
        for thread, stream in ((out_thread, process.stdout), (err_thread, process.stderr), (in_thread, process.stdin)):
            if thread.is_alive():
                rem_t = max(0.0, dl - time.monotonic())
                if rem_t > 0:
                    thread.join(timeout=rem_t)
            # スレッドがまだ生きている間に stream を close しない
            if not thread.is_alive() and stream is not None:
                with suppress(OSError, ValueError):
                    stream.close()

    try:
        wait_rem = max(0.0, wait_deadline - time.monotonic())
        try:
            process.wait(timeout=wait_rem)
        except subprocess.TimeoutExpired as error:
            _cleanup_adapter_group(0.5)
            raise CoreAdapterTimeoutError(f'core adapter timed out after {timeout_val:.2f}s') from error

        join_now = time.monotonic()
        join_deadline = min(
            join_now + CHECK_DRAIN_JOIN_SEC,
            max(real_deadline, join_now + CHECK_ADAPTER_DRAIN_GRACE_SEC),
        )
        for thread in (out_thread, err_thread, in_thread):
            if not thread.is_alive():
                continue
            rem_join = join_deadline - time.monotonic()
            if rem_join <= 0:
                break
            thread.join(timeout=rem_join)
        if out_thread.is_alive() or err_thread.is_alive() or in_thread.is_alive():
            _cleanup_adapter_group(0.2)
            raise CoreAdapterError('core adapter kept stdin/stdout/stderr open after process exit')
        if _pgid_alive(process.pid):
            _cleanup_adapter_group(0.2)
    except CoreAdapterError:
        raise
    except BaseException:
        _cleanup_adapter_group(
            CHECK_INTERRUPT_KILL_GRACE_SEC,
            deadline=min(
                real_deadline,
                time.monotonic() + CHECK_INTERRUPT_KILL_GRACE_SEC + CHECK_KILL_WAIT_SEC + CHECK_DRAIN_JOIN_SEC,
            ),
        )
        raise

    raw_stdout = b''.join(out_state['chunks'])
    raw_stderr = b''.join(err_state['chunks'])
    if out_state['error'] or not out_state['eof']:
        raise CoreAdapterError('failed to read complete stdout from core adapter')
    if len(raw_stdout) > CHECK_ADAPTER_STDOUT_LIMIT:
        raise CoreAdapterError('core adapter stdout exceeded size limit')
    if process.returncode != 0:
        detail = raw_stderr.decode('utf-8', errors='replace').strip()
        raise CoreAdapterError(f'core adapter exited with code {process.returncode}: {detail or "no stderr"}')

    try:
        stdout_text = raw_stdout.decode('utf-8')
        parsed = json.loads(
            stdout_text,
            parse_constant=_reject_adapter_json_constant,
            parse_float=_parse_adapter_finite_float,
            object_pairs_hook=_reject_adapter_duplicate_keys,
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise CoreAdapterError(f'core adapter returned invalid JSON: {error}') from error

    if not isinstance(parsed, dict):
        raise CoreAdapterError('core adapter response must be a JSON object')

    if op is not None:
        if parsed.get('ok') is not True:
            err_obj = parsed.get('error')
            if isinstance(err_obj, dict):
                msg = f"{err_obj.get('code', 'error')}: {err_obj.get('message', '')}"
            else:
                msg = repr(parsed)
            raise CoreAdapterError(f'core adapter {op} failed: {msg}')
        if parsed.get('op') != op:
            raise CoreAdapterError(f'core adapter op mismatch: expected {op!r}, got {parsed.get("op")!r}')
    else:
        if parsed.get('ok') is False or not isinstance(parsed.get('outcome'), str):
            raise CoreAdapterError(f'core adapter difftest run case failed: {parsed!r}')
    return parsed


def _run_git_checked(args, cwd, deadline, mono_fn):
    remaining = deadline - mono_fn()
    if remaining <= 0:
        raise CheckConfigError('git checkout 検査が 5 秒の上限を超過しました')
    rc, out, err, timed_out = _run_subprocess_bounded(['git', '-C', str(cwd), *args], timeout=remaining, kill_grace=0.5)
    if timed_out or mono_fn() > deadline:
        raise CheckConfigError('git checkout 検査が 5 秒の上限を超過しました')
    if rc != 0:
        detail = err.decode('utf-8', errors='replace').strip()
        raise CheckConfigError(f'git checkout 検査に失敗しました: {detail or rc}')
    return out


def load_and_validate_checks_config(config_path, *, mono_fn=time.monotonic, git_timeout=CHECK_GIT_TIMEOUT_SEC, engine=None):
    """checkout の整合性 (main ブランチ・台帳以外の tracked clean・合計 5 秒上限) と全設定を検証する。"""
    path = Path(config_path).expanduser()
    if not path.is_file():
        raise CheckConfigError(f'checks.toml が見つかりません: {config_path}')
    config_dir = path.parent.resolve()
    git_deadline = mono_fn() + git_timeout
    top_out = os.fsdecode(_run_git_checked(['rev-parse', '--show-toplevel'], config_dir, git_deadline, mono_fn)).strip()
    if not top_out:
        raise CheckConfigError('checks.toml のディレクトリが git リポジトリではありません')
    checkout_root = os.path.realpath(top_out)
    real_config = os.path.realpath(path)
    try:
        if os.path.commonpath([checkout_root, real_config]) != checkout_root:
            raise CheckConfigError('checks.toml の実体が checkout 配下にありません')
    except ValueError:
        raise CheckConfigError('checks.toml の実体が checkout 配下にありません') from None

    branch = os.fsdecode(_run_git_checked(['symbolic-ref', '--quiet', '--short', 'HEAD'], checkout_root, git_deadline, mono_fn)).strip()
    if branch != 'main':
        raise CheckConfigError(f'checkout のブランチが main ではありません: {branch or "(detached)"}')

    status = _run_git_checked(
        ['status', '--porcelain=v2', '-z', '--untracked-files=no', '--no-renames', '--no-show-stash'],
        checkout_root, git_deadline, mono_fn,
    )
    dirty_error = 'checkout の tracked ファイルに未コミットの変更があります'
    records = status.split(b'\0')
    if records.pop():
        raise CheckConfigError(dirty_error)

    def file_identity(path):
        try:
            info = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            raise CheckConfigError(dirty_error) from None
        return info.st_dev, info.st_ino

    dirty_ledger_files = set()
    for record in records:
        fields = record.split(b' ', 8)
        if len(fields) != 9 or fields[0] != b'1' or any(mode not in (b'000000', b'100644') for mode in fields[3:6]):
            raise CheckConfigError(dirty_error)
        rel = fields[8]
        if not rel.startswith((b'handovers/', b'kanban/')) or not rel.endswith(b'.md'):
            raise CheckConfigError(dirty_error)
        ledger_path = os.path.join(checkout_root, os.fsdecode(rel))
        # ステージ済みの削除の跡にできた未追跡ファイルは status に現れない。
        try:
            info = os.lstat(ledger_path)
        except (FileNotFoundError, NotADirectoryError):
            if fields[5] == b'000000':
                continue
            raise CheckConfigError(dirty_error) from None
        except OSError:
            raise CheckConfigError(dirty_error) from None
        # core.filemode=false では Git のモードに実行権限の変更が現れない。
        if fields[5] != b'100644' or not stat.S_ISREG(info.st_mode) or os.access(ledger_path, os.X_OK):
            raise CheckConfigError(dirty_error)
        dirty_ledger_files.add((info.st_dev, info.st_ino))

    # 表記違いや別名を通じて同じ台帳ファイルを設定・コマンドとして使う場合も拒否する。
    if dirty_ledger_files and file_identity(real_config) in dirty_ledger_files:
        raise CheckConfigError(dirty_error)

    try:
        raw_text = _read_regular_text_nonblocking(path)
        parsed = tomllib.loads(raw_text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise CheckConfigError(f'checks.toml の読み込みに失敗しました: {error}') from None

    c1_engine = engine
    if c1_engine is None:
        if (
            isinstance(parsed, dict)
            and isinstance(parsed.get('core_engine'), dict)
            and parsed['core_engine'].get('c1') == 'rust'
        ):
            c1_engine = 'rust'
        else:
            c1_engine = 'python'
    else:
        _validate_core_engine_arg(c1_engine)

    if c1_engine == 'rust':
        resolved_commands = {}
        if isinstance(parsed, dict) and isinstance(parsed.get('checks'), list):
            for entry in parsed['checks']:
                if not isinstance(entry, dict):
                    continue
                cmd_raw = entry.get('command')
                cmd_path = None
                if isinstance(cmd_raw, str):
                    if cmd_raw.strip() and '\x00' not in cmd_raw:
                        cmd_path = cmd_raw
                elif (
                    isinstance(cmd_raw, list)
                    and cmd_raw
                    and all(isinstance(part, str) and '\x00' not in part for part in cmd_raw)
                ):
                    if cmd_raw[0].strip():
                        cmd_path = cmd_raw[0]
                if cmd_path is not None and cmd_path not in resolved_commands:
                    candidate = Path(cmd_path) if os.path.isabs(cmd_path) else (config_dir / cmd_path)
                    real_cmd = os.path.realpath(candidate)
                    if dirty_ledger_files and file_identity(real_cmd) in dirty_ledger_files:
                        raise CheckConfigError(dirty_error)
                    resolved_commands[cmd_path] = {
                        'real_path': real_cmd,
                        'is_file': os.path.isfile(real_cmd),
                    }
        try:
            json.dumps(
                parsed,
                ensure_ascii=False,
                separators=(',', ':'),
                allow_nan=False,
            ).encode('utf-8')
        except (TypeError, ValueError, RecursionError) as error:
            raise CheckConfigError(
                f'checks.toml に JSON で表現できない設定値が含まれています: {error}'
            ) from None
        resp = _invoke_core_adapter(
            {
                'op': 'validate_config',
                'config': parsed,
                'command_context': {
                    'checkout_root': checkout_root,
                    'resolved_commands': resolved_commands,
                },
            },
            op='validate_config',
        )
        valid_flag = _adapter_require_bool(resp.get('valid'), 'validate_config.valid')
        if valid_flag is False:
            err_obj = resp.get('error')
            err_msg = (
                err_obj.get('message')
                if isinstance(err_obj, dict) and isinstance(err_obj.get('message'), str)
                else None
            )
            raise CheckConfigError(err_msg or 'checks.toml の検証に失敗しました')
        checks_val = _adapter_require_list(resp.get('checks'), 'validate_config.checks')
        for idx, item in enumerate(checks_val):
            _adapter_require_dict(item, f'validate_config.checks[{idx}]')
            _adapter_require_str(item.get('name'), f'validate_config.checks[{idx}].name')
            _adapter_require_num(item.get('interval'), f'validate_config.checks[{idx}].interval', exclusive_min=0.0)
            _adapter_require_str(item.get('command'), f'validate_config.checks[{idx}].command')
            _adapter_require_str(item.get('command_identity'), f'validate_config.checks[{idx}].command_identity')
            argv_val = _adapter_require_list(item.get('argv'), f'validate_config.checks[{idx}].argv')
            for arg_i, arg in enumerate(argv_val):
                _adapter_require_str(arg, f'validate_config.checks[{idx}].argv[{arg_i}]')
            _adapter_require_num(item.get('timeout'), f'validate_config.checks[{idx}].timeout', exclusive_min=0.0)
            _adapter_require_str(item.get('skill'), f'validate_config.checks[{idx}].skill')
            env_dict = _adapter_require_dict(item.get('env'), f'validate_config.checks[{idx}].env')
            for env_k, env_v in env_dict.items():
                _adapter_require_str(env_k, f'validate_config.checks[{idx}].env key')
                _adapter_require_str(env_v, f'validate_config.checks[{idx}].env[{env_k!r}]')
            _adapter_require_int(item.get('fault_threshold'), f'validate_config.checks[{idx}].fault_threshold', min_value=1, max_value=SQLITE_INT64_MAX)
            _adapter_require_bool(item.get('enabled'), f'validate_config.checks[{idx}].enabled')
            _adapter_require_int(item.get('toml_order'), f'validate_config.checks[{idx}].toml_order', min_value=0, max_value=SQLITE_INT64_MAX)
        stag_val = _adapter_require_dict(resp.get('task_stagnation'), 'validate_config.task_stagnation')
        _adapter_require_bool(stag_val.get('enabled'), 'validate_config.task_stagnation.enabled')
        _adapter_require_int(stag_val.get('threshold_seconds'), 'validate_config.task_stagnation.threshold_seconds', min_value=1, max_value=SQLITE_INT64_MAX)
        ce_val = _adapter_validate_core_engine(resp.get('core_engine'))

        return checkout_root, config_dir, checks_val, stag_val, ce_val

    if not isinstance(parsed, dict):
        raise CheckConfigError('checks.toml の最上位はテーブルである必要があります')
    unknown_top = set(parsed) - {'checks', 'task_stagnation', 'core_engine'}
    if unknown_top:
        raise CheckConfigError(f'checks.toml に未知の最上位キーがあります: {", ".join(sorted(unknown_top))}')
    raw_checks = parsed.get('checks')
    if not isinstance(raw_checks, list):
        raise CheckConfigError('checks.toml には [[checks]] 配列が必要です')
    stagnation_cfg = parse_task_stagnation_config(parsed.get('task_stagnation'))
    core_engine_cfg = parse_core_engine_config(parsed.get('core_engine'))

    validated = []
    seen_names = set()
    for index, entry in enumerate(raw_checks):
        if not isinstance(entry, dict):
            raise CheckConfigError(f'checks[{index}] はテーブルである必要があります')
        unknown_keys = set(entry) - CHECK_ALLOWED_KEYS
        if unknown_keys:
            raise CheckConfigError(f'checks[{index}] に未知の項目があります: {", ".join(sorted(unknown_keys))}')

        name = entry.get('name')
        if not _is_valid_config_text(name):
            raise CheckConfigError(_config_text_error(f'checks[{index}].name', name))
        if name in seen_names:
            raise CheckConfigError(f'checks.toml 内で name が重複しています: {name}')
        seen_names.add(name)

        timeout = entry.get('timeout')
        try:
            timeout_val = None if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) else float(timeout)
        except OverflowError:
            timeout_val = None
        if timeout_val is None or not math.isfinite(timeout_val) or not (0 < timeout_val <= CHECK_MAX_TIMEOUT_SEC):
            raise CheckConfigError(f'check {name!r} の timeout は 0 < timeout <= {int(CHECK_MAX_TIMEOUT_SEC)} である必要があります')

        interval = entry.get('interval')
        try:
            interval_val = None if isinstance(interval, bool) or not isinstance(interval, (int, float)) else float(interval)
        except OverflowError:
            interval_val = None
        if interval_val is None or not math.isfinite(interval_val) or interval_val <= 0:
            raise CheckConfigError(f'check {name!r} の interval は正の数である必要があります')

        fault_threshold = entry.get('fault_threshold', 3)
        if isinstance(fault_threshold, bool) or not isinstance(fault_threshold, int) or not (1 <= fault_threshold <= CHECK_MAX_FAULT_THRESHOLD):
            raise CheckConfigError(
                f'check {name!r} の fault_threshold は 1 以上 {CHECK_MAX_FAULT_THRESHOLD} 以下の整数である必要があります'
            )

        skill = entry.get('skill')
        if not _is_valid_config_text(skill):
            raise CheckConfigError(_config_text_error(f'check {name!r} の skill', skill))

        enabled = entry.get('enabled', True)
        if not isinstance(enabled, bool):
            raise CheckConfigError(f'check {name!r} の enabled は真偽値である必要があります')

        env_raw = entry.get('env', {})
        if not isinstance(env_raw, dict):
            raise CheckConfigError(f'check {name!r} の env はテーブルである必要があります')
        env_clean = {}
        for env_key, env_val in env_raw.items():
            if (
                not isinstance(env_key, str) or not env_key or '\x00' in env_key or '=' in env_key or _has_surrogate(env_key)
                or not isinstance(env_val, str) or '\x00' in env_val or _has_surrogate(env_val)
            ):
                raise CheckConfigError(f'check {name!r} の env は有効なキーと文字列の組である必要があります')
            env_clean[env_key] = env_val

        command_raw = entry.get('command')
        if isinstance(command_raw, str):
            if not command_raw.strip() or '\x00' in command_raw:
                raise CheckConfigError(f'check {name!r} の command が不正です')
            cmd_path = command_raw
            cmd_args = []
        elif isinstance(command_raw, list) and command_raw and all(isinstance(part, str) and '\x00' not in part for part in command_raw):
            if not command_raw[0].strip():
                raise CheckConfigError(f'check {name!r} の command[0] が空です')
            cmd_path = command_raw[0]
            cmd_args = command_raw[1:]
        else:
            raise CheckConfigError(f'check {name!r} の command はパス文字列または非空の文字列配列である必要があります')

        candidate = Path(cmd_path) if os.path.isabs(cmd_path) else (config_dir / cmd_path)
        real_cmd = os.path.realpath(candidate)
        try:
            inside = os.path.commonpath([checkout_root, real_cmd]) == checkout_root and real_cmd != checkout_root
        except ValueError:
            inside = False
        if not inside:
            raise CheckConfigError(f'check {name!r} の command は checkout 配下を指す必要があります: {cmd_path}')
        if dirty_ledger_files and file_identity(real_cmd) in dirty_ledger_files:
            raise CheckConfigError(dirty_error)
        if not os.path.isfile(real_cmd):
            raise CheckConfigError(f'check {name!r} の command ファイルが見つかりません: {cmd_path}')

        resolved_argv = [real_cmd, *cmd_args]
        # 文字列形 ('["probe"]') と配列形 (["probe"]) が衝突しないよう、配列 JSON として一意に表現する
        canonical_cmd = json.dumps([cmd_path, *cmd_args], ensure_ascii=False)
        command_identity = json.dumps(resolved_argv, ensure_ascii=False)

        validated.append({
            'name': name,
            'interval': interval_val,
            'command': canonical_cmd,
            'command_identity': command_identity,
            'argv': resolved_argv,
            'timeout': timeout_val,
            'skill': skill,
            'env': env_clean,
            'fault_threshold': fault_threshold,
            'enabled': enabled,
            'toml_order': index,
        })

    return checkout_root, config_dir, validated, stagnation_cfg, core_engine_cfg


def detect_task_stagnation(
    db_path, now_ts, config, *,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    deadline=None, mono_fn=time.monotonic, engine='python',
):
    """check 由来の todo タスク (通知を除く) で最古の age が閾値を超えたら滞留通知を 1 件だけ保つ。

    無効設定・候補なし・閾値以内は何もしない。未完了の通知があれば新規起票せず内容だけ更新する。
    直近の通知が done になり threshold_seconds 未満しか経っていなければ起票しない (再通知の間隔)。
    通知そのもの (kind=stagnation) は候補から外し、自己を滞留と誤認しない。
    """
    _validate_core_engine_arg(engine)
    if not config['enabled']:
        return {'action': 'disabled'}
    if engine == 'rust':
        threshold = int(config['threshold_seconds'])
        now_iso = _iso_utc(float(now_ts))
        real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None
        with _check_db(db_path, busy_timeout_ms=busy_timeout_ms) as connection:
            connection.execute('BEGIN IMMEDIATE')
            candidates = [
                {
                    'task_id': row['task_id'],
                    'kind': row['kind'],
                    'lane': row['lane'],
                    'created_at': row['created_at'],
                }
                for row in connection.execute(
                    '''SELECT ct.task_id, ct.kind, t.lane, ct.created_at
                       FROM check_tasks ct
                       JOIN tasks t ON t.id = ct.task_id
                       WHERE t.lane != 'done'
                       ORDER BY ct.created_at ASC, t.id ASC'''
                )
            ]
            open_row = connection.execute(
                '''SELECT t.id AS task_id, t.request, t.updated_at, ct.kind, t.lane
                   FROM check_tasks ct
                   JOIN tasks t ON t.id = ct.task_id
                   WHERE ct.kind = ? AND t.lane != 'done'
                   ORDER BY ct.created_at ASC, t.id ASC LIMIT 1''',
                (CHECK_STAGNATION_KIND,),
            ).fetchone()
            open_notice = (
                {
                    'task_id': open_row['task_id'],
                    'request': open_row['request'],
                    'kind': open_row['kind'],
                    'lane': open_row['lane'],
                }
                if open_row is not None
                else None
            )
            last_done = connection.execute(
                '''SELECT MAX(t.updated_at) AS done_at
                   FROM check_tasks ct
                   JOIN tasks t ON t.id = ct.task_id
                   WHERE ct.kind = ? AND t.lane = 'done' ''',
                (CHECK_STAGNATION_KIND,),
            ).fetchone()
            last_done_at = last_done['done_at'] if (last_done is not None and last_done['done_at']) else None

            adapter_timeout = CHECK_ADAPTER_TIMEOUT_SEC
            if deadline is not None:
                rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
                if rem <= 0:
                    raise CoreAdapterError('detect_stagnation deadline exceeded')
                adapter_timeout = min(CHECK_ADAPTER_TIMEOUT_SEC, rem)

            resp = _invoke_core_adapter(
                {
                    'op': 'detect_stagnation',
                    'config': {'enabled': bool(config['enabled']), 'threshold_seconds': threshold},
                    'now_ts': float(now_ts),
                    'candidates': candidates,
                    'open_notice': open_notice,
                    'last_done_at': last_done_at,
                },
                op='detect_stagnation',
                timeout=adapter_timeout,
            )
            action = _adapter_require_str(resp.get('action'), 'detect_stagnation.action')
            if action == 'disabled':
                return {'action': 'disabled'}
            if action == 'none':
                reason = _adapter_require_str(resp.get('reason'), 'detect_stagnation.reason')
                out = {'action': 'none', 'reason': reason}
                if resp.get('oldest_task_id') is not None:
                    out['oldest_task_id'] = _adapter_require_str(resp.get('oldest_task_id'), 'detect_stagnation.oldest_task_id')
                return out
            if action == 'suppressed':
                return {
                    'action': 'suppressed',
                    'reason': _adapter_require_str(resp.get('reason'), 'detect_stagnation.reason'),
                    'last_done_at': _adapter_require_str(resp.get('last_done_at'), 'detect_stagnation.last_done_at'),
                    'oldest_task_id': _adapter_require_str(resp.get('oldest_task_id'), 'detect_stagnation.oldest_task_id'),
                }
            if action == 'updated':
                req_changed = _adapter_require_bool(resp.get('request_changed'), 'detect_stagnation.request_changed')
                task_id_upd = _adapter_require_str(resp.get('task_id'), 'detect_stagnation.task_id')
                oldest_id = _adapter_require_str(resp.get('oldest_task_id'), 'detect_stagnation.oldest_task_id')
                req_text = _adapter_require_str(resp.get('request'), 'detect_stagnation.request')
                if req_changed:
                    if open_row is None:
                        raise CoreAdapterError('detect_stagnation returned updated without open_notice')
                    connection.execute(
                        'UPDATE tasks SET request=?, updated_at=? WHERE id=?',
                        (req_text, timestamp_after(open_row['updated_at'], now_iso), task_id_upd),
                    )
                return {
                    'action': 'updated',
                    'task_id': task_id_upd,
                    'oldest_task_id': oldest_id,
                }
            if action == 'created':
                oldest_id = _adapter_require_str(resp.get('oldest_task_id'), 'detect_stagnation.oldest_task_id')
                task = _adapter_require_dict(resp.get('task'), 'detect_stagnation.task')
                title = _adapter_require_str(task.get('title'), 'detect_stagnation.task.title')
                request_txt = _adapter_require_str(task.get('request'), 'detect_stagnation.task.request')
                remaining_txt = _adapter_require_str(task.get('remaining'), 'detect_stagnation.task.remaining')
                lane = _adapter_require_str(task.get('lane'), 'detect_stagnation.task.lane')
                task_kind = _adapter_require_str(task.get('task_kind'), 'detect_stagnation.task.task_kind')
                done_when = _adapter_require_str(task.get('done_when'), 'detect_stagnation.task.done_when')
                check_name = _adapter_require_str(task.get('check_name'), 'detect_stagnation.task.check_name')
                kind = _adapter_require_str(task.get('kind'), 'detect_stagnation.task.kind')
                dedup_key = _adapter_require_str(task.get('dedup_key'), 'detect_stagnation.task.dedup_key')
                skill = _adapter_require_str(task.get('skill'), 'detect_stagnation.task.skill')
                needs_wake = _require_new_task_needs_wake(task.get('needs_wake'), 'detect_stagnation.task.needs_wake')
                task_id = uuid.uuid4().hex
                connection.execute(
                    '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                       VALUES(?, ?, ?, '', '', '', ?, ?, NULL, ?, ?, '', ?, ?)''',
                    (
                        task_id, title, request_txt, remaining_txt,
                        lane, now_iso, now_iso, task_kind, done_when,
                    ),
                )
                connection.execute(
                    '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                       VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, ?)''',
                    (
                        task_id, check_name, kind, dedup_key,
                        skill, needs_wake, now_iso,
                    ),
                )
                return {'action': 'created', 'task_id': task_id, 'oldest_task_id': oldest_id}
            raise CoreAdapterError(f'detect_stagnation returned unexpected action {action!r}')

    if not config['enabled']:
        return {'action': 'disabled'}
    threshold = int(config['threshold_seconds'])
    now_iso = _iso_utc(now_ts)
    with _check_db(db_path, busy_timeout_ms=busy_timeout_ms) as connection:
        connection.execute('BEGIN IMMEDIATE')
        candidate_sql = '''FROM check_tasks ct
            JOIN tasks t ON t.id = ct.task_id
            WHERE ct.kind != ? AND t.lane = 'todo' '''
        oldest = connection.execute(
            'SELECT t.id AS task_id, ct.check_name, ct.kind, ct.created_at ' + candidate_sql +
            'ORDER BY ct.created_at ASC, t.id ASC LIMIT 1',
            (CHECK_STAGNATION_KIND,),
        ).fetchone()
        if oldest is None:
            return {'action': 'none', 'reason': 'no_candidates'}
        try:
            age = float(now_ts) - _parse_iso_ts(oldest['created_at'])
        except (TypeError, ValueError, OverflowError):
            return {'action': 'none', 'reason': 'invalid_created_at'}
        if age <= threshold:
            return {'action': 'none', 'reason': 'within_threshold', 'oldest_task_id': oldest['task_id']}

        total = connection.execute(
            'SELECT COUNT(*) ' + candidate_sql, (CHECK_STAGNATION_KIND,),
        ).fetchone()[0]
        # check 名は改行を含み得るため通知本文に載せない。固定文と ID・時刻・件数だけにする。
        request = '\n'.join((
            f'threshold_seconds={threshold}',
            f'oldest_task_id={oldest["task_id"]}',
            f'oldest_created_at={oldest["created_at"]}',
            f'age_seconds={int(age)}',
            f'todo_check_tasks={int(total)}',
        )).replace('\x00', '')[:TASK_LIMITS['request']]
        remaining = f'oldest={oldest["task_id"]} age={int(age)}s todo={int(total)}'[:TASK_LIMITS['remaining']]

        open_notice = connection.execute(
            '''SELECT t.id AS task_id, t.request, t.updated_at
               FROM check_tasks ct
               JOIN tasks t ON t.id = ct.task_id
               WHERE ct.kind = ? AND t.lane != 'done'
               ORDER BY ct.created_at ASC, t.id ASC LIMIT 1''',
            (CHECK_STAGNATION_KIND,),
        ).fetchone()
        if open_notice is not None:
            # 通知本文は detector が所有するが、remaining は処理者の進捗なので上書きしない。
            # updated_at は同時に別 writer が進めていても巻き戻さない。
            if open_notice['request'] != request:
                connection.execute(
                    'UPDATE tasks SET request=?, updated_at=? WHERE id=?',
                    (request, timestamp_after(open_notice['updated_at'], now_iso), open_notice['task_id']),
                )
            return {'action': 'updated', 'task_id': open_notice['task_id'], 'oldest_task_id': oldest['task_id']}

        # 再通知の間隔: 直近に done になった通知の完了時刻 (done への遷移で進む tasks.updated_at) から
        # threshold_seconds 未満なら、同じ滞留状態に対して新しい通知を起票しない。専用の設定や列は持たない。
        last_done = connection.execute(
            '''SELECT MAX(t.updated_at) AS done_at
               FROM check_tasks ct
               JOIN tasks t ON t.id = ct.task_id
               WHERE ct.kind = ? AND t.lane = 'done' ''',
            (CHECK_STAGNATION_KIND,),
        ).fetchone()
        if last_done is not None and last_done['done_at']:
            try:
                since_done = float(now_ts) - _parse_iso_ts(last_done['done_at'])
            except (TypeError, ValueError, OverflowError):
                # done 時刻が読めないときは通知を落とさない側に倒す (起票する)
                since_done = None
            if since_done is not None and since_done < threshold:
                return {
                    'action': 'suppressed',
                    'reason': 'renotify_interval',
                    'last_done_at': last_done['done_at'],
                    'oldest_task_id': oldest['task_id'],
                }

        task_id = uuid.uuid4().hex
        connection.execute(
            '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
               VALUES(?, ?, ?, '', '', '', ?, 'todo', NULL, ?, ?, '', 'monitor', ?)''',
            (task_id, CHECK_STAGNATION_TITLE, request, remaining, now_iso, now_iso, CHECK_STAGNATION_DONE_WHEN),
        )
        connection.execute(
            '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
               VALUES(?, ?, ?, '', '', 1, NULL, NULL, ?)''',
            (task_id, CHECK_STAGNATION_CHECK_NAME, CHECK_STAGNATION_KIND, now_iso),
        )
        return {'action': 'created', 'task_id': task_id, 'oldest_task_id': oldest['task_id']}


def sync_checks_mirror(
    db_path, checks_cfg, now_iso, *,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    deadline=None, mono_fn=time.monotonic, engine='python',
):
    """TOML 定義を checks テーブルへ鏡同期する。TOML に無い定義は無効化し履歴を残す。
    command 変更または無効化時のみ fault_count を 0 に戻す (env / timeout のみの変更では戻さない)。"""
    _validate_core_engine_arg(engine)
    real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None
    with _check_db(db_path, busy_timeout_ms=busy_timeout_ms) as connection:
        connection.execute('BEGIN IMMEDIATE')
        if engine == 'rust':
            existing_rows = [
                {
                    'name': row['name'],
                    'interval': row['interval'],
                    'command': row['command'],
                    'timeout': row['timeout'],
                    'skill': row['skill'],
                    'env': row['env'],
                    'fault_threshold': row['fault_threshold'],
                    'enabled': row['enabled'],
                    'toml_order': row['toml_order'],
                    'fault_count': row['fault_count'],
                    'prev_command': row['prev_command'],
                }
                for row in connection.execute('SELECT * FROM checks')
            ]
            adapter_timeout = CHECK_ADAPTER_TIMEOUT_SEC
            if deadline is not None:
                rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
                if rem <= 0:
                    raise CoreAdapterError('plan_mirror_sync deadline exceeded')
                adapter_timeout = min(CHECK_ADAPTER_TIMEOUT_SEC, rem)
            resp = _invoke_core_adapter(
                {
                    'op': 'plan_mirror_sync',
                    'existing': existing_rows,
                    'checks': checks_cfg,
                },
                op='plan_mirror_sync',
                timeout=adapter_timeout,
            )
            ops = _adapter_require_list(resp.get('ops'), 'plan_mirror_sync.ops')
            for idx, op in enumerate(ops):
                _adapter_require_dict(op, f'plan_mirror_sync.ops[{idx}]')
                action = _adapter_require_str(op.get('action'), f'plan_mirror_sync.ops[{idx}].action')
                name = _adapter_require_str(op.get('name'), f'plan_mirror_sync.ops[{idx}].name')
                if action == 'insert':
                    connection.execute(
                        '''INSERT INTO checks(
                               name, interval, command, timeout, skill, env, fault_threshold, enabled,
                               toml_order, last_started, last_actual_started_at, last_outcome,
                               fault_count, prev_command, updated_at)
                           VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?)''',
                        (
                            name,
                            _adapter_require_num(op.get('interval'), f'plan_mirror_sync.ops[{idx}].interval'),
                            _adapter_require_str(op.get('command'), f'plan_mirror_sync.ops[{idx}].command'),
                            _adapter_require_num(op.get('timeout'), f'plan_mirror_sync.ops[{idx}].timeout'),
                            _adapter_require_str(op.get('skill'), f'plan_mirror_sync.ops[{idx}].skill'),
                            _adapter_require_str(op.get('env'), f'plan_mirror_sync.ops[{idx}].env'),
                            _adapter_require_int(op.get('fault_threshold'), f'plan_mirror_sync.ops[{idx}].fault_threshold', min_value=1, max_value=SQLITE_INT64_MAX),
                            1 if _adapter_require_bool(op.get('enabled'), f'plan_mirror_sync.ops[{idx}].enabled') else 0,
                            _adapter_require_int(op.get('toml_order'), f'plan_mirror_sync.ops[{idx}].toml_order', min_value=0, max_value=SQLITE_INT64_MAX),
                            _adapter_require_int(op.get('fault_count'), f'plan_mirror_sync.ops[{idx}].fault_count', min_value=0, max_value=SQLITE_INT64_MAX),
                            _adapter_require_str(op.get('prev_command'), f'plan_mirror_sync.ops[{idx}].prev_command'),
                            now_iso,
                        ),
                    )
                elif action == 'update':
                    connection.execute(
                        '''UPDATE checks
                           SET interval=?, command=?, timeout=?, skill=?, env=?, fault_threshold=?,
                               enabled=?, toml_order=?, fault_count=?, prev_command=?, updated_at=?
                           WHERE name=?''',
                        (
                            _adapter_require_num(op.get('interval'), f'plan_mirror_sync.ops[{idx}].interval'),
                            _adapter_require_str(op.get('command'), f'plan_mirror_sync.ops[{idx}].command'),
                            _adapter_require_num(op.get('timeout'), f'plan_mirror_sync.ops[{idx}].timeout'),
                            _adapter_require_str(op.get('skill'), f'plan_mirror_sync.ops[{idx}].skill'),
                            _adapter_require_str(op.get('env'), f'plan_mirror_sync.ops[{idx}].env'),
                            _adapter_require_int(op.get('fault_threshold'), f'plan_mirror_sync.ops[{idx}].fault_threshold', min_value=1, max_value=SQLITE_INT64_MAX),
                            1 if _adapter_require_bool(op.get('enabled'), f'plan_mirror_sync.ops[{idx}].enabled') else 0,
                            _adapter_require_int(op.get('toml_order'), f'plan_mirror_sync.ops[{idx}].toml_order', min_value=0, max_value=SQLITE_INT64_MAX),
                            _adapter_require_int(op.get('fault_count'), f'plan_mirror_sync.ops[{idx}].fault_count', min_value=0, max_value=SQLITE_INT64_MAX),
                            _adapter_require_str(op.get('prev_command'), f'plan_mirror_sync.ops[{idx}].prev_command'),
                            now_iso, name,
                        ),
                    )
                elif action == 'disable':
                    connection.execute(
                        'UPDATE checks SET enabled=?, fault_count=?, updated_at=? WHERE name=?',
                        (
                            1 if _adapter_require_bool(op.get('enabled'), f'plan_mirror_sync.ops[{idx}].enabled') else 0,
                            _adapter_require_int(op.get('fault_count'), f'plan_mirror_sync.ops[{idx}].fault_count', min_value=0, max_value=SQLITE_INT64_MAX),
                            now_iso, name,
                        ),
                    )
                else:
                    raise CoreAdapterError(f'plan_mirror_sync returned unknown action {action!r}')
            return

        existing = {row['name']: dict(row) for row in connection.execute('SELECT * FROM checks')}
        seen = set()
        for item in checks_cfg:
            name = item['name']
            seen.add(name)
            env_json = json.dumps(item['env'], ensure_ascii=False, sort_keys=True)
            enabled_int = 1 if item['enabled'] else 0
            if name in existing:
                prev = existing[name]
                command_changed = prev['prev_command'] != item['command_identity']
                fault_count = 0 if (command_changed or not item['enabled']) else prev['fault_count']
                connection.execute(
                    '''UPDATE checks
                       SET interval=?, command=?, timeout=?, skill=?, env=?, fault_threshold=?,
                           enabled=?, toml_order=?, fault_count=?, prev_command=?, updated_at=?
                       WHERE name=?''',
                    (
                        item['interval'], item['command'], item['timeout'], item['skill'], env_json,
                        item['fault_threshold'], enabled_int, item['toml_order'], fault_count,
                        item['command_identity'], now_iso, name,
                    ),
                )
            else:
                connection.execute(
                    '''INSERT INTO checks(
                           name, interval, command, timeout, skill, env, fault_threshold, enabled,
                           toml_order, last_started, last_actual_started_at, last_outcome,
                           fault_count, prev_command, updated_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0, ?, ?)''',
                    (
                        name, item['interval'], item['command'], item['timeout'], item['skill'], env_json,
                        item['fault_threshold'], enabled_int, item['toml_order'], item['command_identity'], now_iso,
                    ),
                )
        for name in existing:
            if name not in seen:
                connection.execute(
                    'UPDATE checks SET enabled=0, fault_count=0, updated_at=? WHERE name=?',
                    (now_iso, name),
                )


def check_grace_seconds(interval):
    """proofs/CheckRunner.lean の grace(interval) = min(30, floor(interval / 10)) と一致する整数秒 grace を返す。"""
    return float(min(30, max(0, math.floor(float(interval) / 10.0))))


def check_due_info(row, tick_started_ts):
    """due 判定と優先群・巻き戻りフラグを返す: (is_due, priority_group, clock_anomaly, ls_ts, la_ts)。
    整数秒の時刻・interval に対して proofs/CheckRunner.lean の isDue / isClockAnomaly / dueBase と一致させる。"""
    last_started = row['last_started']
    last_actual = row['last_actual_started_at']
    last_outcome = row['last_outcome']
    ls_ts = _parse_iso_ts(last_started) if last_started is not None else None
    la_ts = _parse_iso_ts(last_actual) if last_actual is not None else None

    if ls_ts is None or la_ts is None or last_outcome is None:
        return True, 0, False, ls_ts, la_ts

    if ls_ts > tick_started_ts or la_ts > tick_started_ts:
        return True, 1, True, ls_ts, la_ts

    base_ts = ls_ts if last_outcome in CHECK_SUCCESS_OUTCOMES else la_ts
    grace = check_grace_seconds(row['interval'])
    due = tick_started_ts >= base_ts + float(row['interval']) - grace
    return due, 2, False, ls_ts, la_ts


def select_due_checks(db_path, checks_cfg, tick_started_ts, *, deadline=None, mono_fn=time.monotonic, engine='python'):
    """有効な check のうち tick_started_ts 時点で due なものを規定の実行順に並べて返す。"""
    _validate_core_engine_arg(engine)
    cfg_by_name = {item['name']: item for item in checks_cfg}
    with _check_db(db_path) as connection:
        rows = [dict(row) for row in connection.execute('SELECT * FROM checks WHERE enabled=1')]

    if engine == 'rust':
        real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None

        def _select_due_rem():
            return min(deadline - mono_fn(), real_deadline - time.monotonic())

        use_local_due = deadline is not None and _select_due_rem() <= 0
        collected = []
        seen_names = set()
        if not use_local_due:
            row_by_name = {row['name']: row for row in rows}
            adapter_checks = []
            for row in rows:
                cfg = cfg_by_name.get(row['name'])
                if cfg is None:
                    continue
                adapter_checks.append({
                    'name': row['name'],
                    'interval': row['interval'],
                    'last_started': row['last_started'],
                    'last_actual_started_at': row['last_actual_started_at'],
                    'last_outcome': row['last_outcome'],
                    'toml_order': int(row['toml_order']),
                    'enabled': bool(row['enabled']),
                    'toml_enabled': bool(cfg['enabled']),
                })

            def _json_byte_len(obj):
                try:
                    return len(
                        json.dumps(obj, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
                    )
                except (TypeError, ValueError) as error:
                    raise CoreAdapterError(f'failed to encode select_due request: {error}') from error

            tick_started_val = float(tick_started_ts)
            header_bytes = _json_byte_len({
                'op': 'select_due',
                'tick_started_ts': tick_started_val,
                'checks': [],
            })
            batches = []
            if not adapter_checks:
                batches.append([])
            else:
                cur_batch = []
                cur_bytes = header_bytes
                for item in adapter_checks:
                    item_bytes = _json_byte_len(item)
                    single_bytes = header_bytes + item_bytes
                    if single_bytes > CHECK_ADAPTER_STDIN_LIMIT:
                        if deadline is not None and _select_due_rem() <= 0:
                            use_local_due = True
                            break
                        raise CoreAdapterError(
                            f"select_due entry for check {item['name']!r} exceeds adapter stdin limit "
                            f'({single_bytes} > {CHECK_ADAPTER_STDIN_LIMIT} bytes)'
                        )
                    if single_bytes > CHECK_SELECT_DUE_MAX_BYTES:
                        if cur_batch:
                            batches.append(cur_batch)
                            cur_batch = []
                            cur_bytes = header_bytes
                        batches.append([item])
                        continue
                    needed = item_bytes if not cur_batch else item_bytes + 1
                    if cur_batch and cur_bytes + needed > CHECK_SELECT_DUE_MAX_BYTES:
                        batches.append(cur_batch)
                        cur_batch = [item]
                        cur_bytes = header_bytes + item_bytes
                    else:
                        cur_batch.append(item)
                        cur_bytes += needed
                if not use_local_due and cur_batch:
                    batches.append(cur_batch)

            for batch in ([] if use_local_due else batches):
                adapter_timeout = CHECK_ADAPTER_TIMEOUT_SEC
                if deadline is not None:
                    rem = _select_due_rem()
                    if rem <= 0:
                        use_local_due = True
                        break
                    adapter_timeout = min(CHECK_ADAPTER_TIMEOUT_SEC, rem)
                try:
                    resp = _invoke_core_adapter(
                        {
                            'op': 'select_due',
                            'tick_started_ts': tick_started_val,
                            'checks': batch,
                        },
                        op='select_due',
                        timeout=adapter_timeout,
                    )
                except CoreAdapterTimeoutError:
                    if deadline is not None and _select_due_rem() <= 0:
                        use_local_due = True
                        break
                    raise

                due_list = _adapter_require_list(resp.get('due'), 'select_due.due')
                batch_names = {c['name'] for c in batch}
                for idx, item in enumerate(due_list):
                    _adapter_require_dict(item, f'select_due.due[{idx}]')
                    name = _adapter_require_str(item.get('name'), f'select_due.due[{idx}].name')
                    clock_anomaly = _adapter_require_bool(item.get('clock_anomaly'), f'select_due.due[{idx}].clock_anomaly')
                    priority_group = _adapter_require_int(
                        item.get('priority_group'), f'select_due.due[{idx}].priority_group', min_value=0, max_value=2,
                    )
                    toml_order = _adapter_require_int(
                        item.get('toml_order'), f'select_due.due[{idx}].toml_order',
                        min_value=SQLITE_INT64_MIN, max_value=SQLITE_INT64_MAX,
                    )
                    ls_ts_raw = item.get('last_started_ts')
                    ls_ts = None if ls_ts_raw is None else _adapter_require_num(
                        ls_ts_raw, f'select_due.due[{idx}].last_started_ts',
                    )
                    la_ts_raw = item.get('last_actual_started_at_ts')
                    la_ts = None if la_ts_raw is None else _adapter_require_num(
                        la_ts_raw, f'select_due.due[{idx}].last_actual_started_at_ts',
                    )
                    if name not in row_by_name or name not in cfg_by_name or name not in batch_names:
                        raise CoreAdapterError(f'select_due returned unknown check name {name!r}')
                    if name in seen_names:
                        raise CoreAdapterError(f'select_due returned duplicate check name {name!r}')
                    seen_names.add(name)
                    row = row_by_name[name]
                    cfg = cfg_by_name[name]
                    ls_key = (0, 0.0) if ls_ts is None else (1, ls_ts)
                    la_key = (0, 0.0) if la_ts is None else (1, la_ts)
                    collected.append((
                        (priority_group, ls_key, la_key, toml_order),
                        {
                            **cfg,
                            'clock_anomaly': clock_anomaly,
                            'last_started': row['last_started'],
                            'last_actual_started_at': row['last_actual_started_at'],
                            'last_outcome': row['last_outcome'],
                            'fault_count': row['fault_count'],
                        },
                    ))
        if not use_local_due:
            collected.sort(key=lambda pair: pair[0])
            return [entry for _, entry in collected]

    due_entries = []
    for row in rows:
        cfg = cfg_by_name.get(row['name'])
        if cfg is None or not cfg['enabled']:
            continue
        is_due, group, anomaly, ls_ts, la_ts = check_due_info(row, tick_started_ts)
        if not is_due:
            continue
        ls_key = (0, 0.0) if ls_ts is None else (1, ls_ts)
        la_key = (0, 0.0) if la_ts is None else (1, la_ts)
        due_entries.append((
            (group, ls_key, la_key, int(row['toml_order'])),
            {
                **cfg,
                'clock_anomaly': anomaly,
                'last_started': row['last_started'],
                'last_actual_started_at': row['last_actual_started_at'],
                'last_outcome': row['last_outcome'],
                'fault_count': row['fault_count'],
            },
        ))
    due_entries.sort(key=lambda pair: pair[0])
    return [entry for _, entry in due_entries]


def parse_check_jsonl(raw_stdout, *, engine='python', timeout=CHECK_ADAPTER_TIMEOUT_SEC):
    """stdout バイト列を DB 書き込み前に全行まとめて検証する。
    違反があれば (False, None)、正常なら (True, [(dedup_key, title, body), ...]) を返す。"""
    _validate_core_engine_arg(engine)
    if engine == 'rust':
        bounded_stdout = raw_stdout[:CHECK_STDOUT_LIMIT + 1]
        stdout_b64 = base64.b64encode(bounded_stdout).decode('ascii')
        resp = _invoke_core_adapter(
            {'op': 'parse_events', 'stdout_b64': stdout_b64},
            op='parse_events',
            timeout=timeout,
        )
        valid_flag = _adapter_require_bool(resp.get('valid'), 'parse_events.valid')
        if not valid_flag:
            return False, None
        raw_events = _adapter_require_list(resp.get('events'), 'parse_events.events')
        out_events = []
        for idx, ev in enumerate(raw_events):
            _adapter_require_dict(ev, f'parse_events.events[{idx}]')
            out_events.append((
                _adapter_require_str(ev.get('dedup_key'), f'parse_events.events[{idx}].dedup_key'),
                _adapter_require_str(ev.get('title'), f'parse_events.events[{idx}].title'),
                _adapter_require_str(ev.get('body'), f'parse_events.events[{idx}].body'),
            ))
        return True, out_events

    if len(raw_stdout) > CHECK_STDOUT_LIMIT:
        return False, None
    try:
        decoded = raw_stdout.decode('utf-8')
    except UnicodeDecodeError:
        return False, None

    def _reject_constant(_value):
        raise ValueError('invalid JSON constant')

    events = []
    seen_keys = set()
    for raw_line in decoded.split('\n'):
        line = raw_line.rstrip('\r')
        if not line.strip():
            continue
        try:
            obj = json.loads(
                line,
                parse_constant=_reject_constant,
                object_pairs_hook=_json_pairs_reject_surrogates,
            )
        except (ValueError, RecursionError):
            return False, None
        if type(obj) is not dict or _json_contains_surrogate(obj):
            return False, None
        if 'title' not in obj or 'body' not in obj:
            return False, None
        title = obj['title']
        body = obj['body']
        if type(title) is not str or not (1 <= len(title) <= 200) or '\x00' in title or _has_surrogate(title):
            return False, None
        if type(body) is not str or _has_surrogate(body):
            return False, None
        if 'key' in obj:
            key = obj['key']
            if type(key) is not str or not key or not CHECK_KEY_RE.fullmatch(key):
                return False, None
            dedup_key = key
        else:
            dedup_key = ''
        if dedup_key in seen_keys:
            return False, None
        seen_keys.add(dedup_key)
        events.append((dedup_key, title, body))
    return True, events


def _drain_pipe(stream, limit, state):
    total = 0
    try:
        while True:
            data = stream.read(4096)
            if not data:
                state['eof'] = True
                break
            if total < limit:
                take = data[:limit - total]
                state['chunks'].append(take)
                total += len(take)
    except OSError:
        state['error'] = True
    finally:
        with suppress(OSError):
            stream.close()


def run_check_command(
    chk, config_dir, tick_deadline, *, db_path,
    mono_fn=time.monotonic, kill_grace=CHECK_KILL_GRACE_SEC,
    cleanup_deadline=None, launch_state=None,
):
    """1 check の command を独立プロセスグループで実行し、(exit_code, raw_stdout, raw_stderr, timed_out, aborted) を返す。

    Policy:
    - wait_until = min(cmd_mono_start + timeout, tick_deadline) をプロセス終了と stdout/stderr の EOF 回収の両方に適用する。
    - wait_until 以降に観測された正常終了 (wait_budget == 0.0 で既に終了していた子を TimeoutExpired なしで回収した場合を含む) は
      TimeoutExpired と同一の deadline miss として分類し (command timeout が支配的なら failed_timeout、そうでなければ aborted)、
      exit code を捨てる。
    - helper が stdout/stderr を開いたまま等で EOF 回収が wait_until 内に完了しない場合も、不完全な出力を parse せず
      プロセスグループを終了させ deadline miss (または失敗) として記録する。
    - cleanup_deadline が指定されている場合、SIGTERM 猶予・SIGKILL 後の回収待ち・drain thread join の合計を
      cleanup_deadline 内に収め、後続の commit 予約予算を圧迫しない。
    - KeyboardInterrupt 等の割り込み時は、tick lock 解放前にプロセスグループを上限付きで終了・回収してから再送出する。
    """
    cmd_env = {
        **os.environ,
        **chk['env'],
        'CUE_CHECK_PYTHON': sys.executable,
        'CUE_CHECK_CLI': str(APP_PATH),
        'CUE_CHECK_DB': str(db_path),
        'CUE_CHECK_NAME': chk['name'],
    }
    cmd_mono_start = mono_fn()
    if cmd_mono_start >= tick_deadline:
        if launch_state is not None:
            launch_state['refused'] = True
        return None, b'', b'', False, True
    timeout_at = cmd_mono_start + chk['timeout']
    wait_until = min(timeout_at, tick_deadline)

    def _classify_deadline_miss():
        # 先に到来した (支配的な) deadline で分類する。
        # 同時 (timeout_at == tick_deadline) は優先順位 failed_timeout > aborted に従い failed_timeout。
        if timeout_at <= tick_deadline:
            return True, False
        return False, True

    out_state = {'chunks': [], 'eof': False, 'error': False}
    err_state = {'chunks': [], 'eof': False, 'error': False}
    out_thread = None
    err_thread = None
    timed_out = False
    aborted = False
    capture_incomplete = False
    try:
        process = subprocess.Popen(
            chk['argv'],
            cwd=str(config_dir),
            env=cmd_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        return None, b'', str(error).encode('utf-8', errors='replace'), False, False

    def _cleanup_group():
        _terminate_process_group(
            process,
            kill_grace,
            kill_wait_sec=CHECK_KILL_WAIT_SEC,
            deadline=cleanup_deadline,
            tail_reserve_sec=0.0 if cleanup_deadline is None else CHECK_DRAIN_JOIN_SEC,
            mono_fn=mono_fn,
        )

    try:
        out_thread = threading.Thread(target=_drain_pipe, args=(process.stdout, CHECK_STDOUT_LIMIT + 1, out_state), daemon=True)
        err_thread = threading.Thread(target=_drain_pipe, args=(process.stderr, CHECK_STDERR_LIMIT, err_state), daemon=True)
        out_thread.start()
        err_thread.start()

        wait_budget = max(0.0, wait_until - mono_fn())
        try:
            process.wait(timeout=wait_budget)
        except subprocess.TimeoutExpired:
            timed_out, aborted = _classify_deadline_miss()
            _cleanup_group()
        else:
            now_m = mono_fn()
            if now_m >= wait_until:
                # wait_until 以降に観測された完了は TimeoutExpired と同じく deadline miss とし exit code を捨てる
                timed_out, aborted = _classify_deadline_miss()
                _cleanup_group()
            else:
                # stdout / stderr の EOF 回収にも同じ wait_until を適用する
                for thread in (out_thread, err_thread):
                    pipe_rem = max(0.0, wait_until - mono_fn())
                    thread.join(timeout=pipe_rem)
                    if thread.is_alive():
                        break
                now_m = mono_fn()
                if out_thread.is_alive() or err_thread.is_alive():
                    # pipe が deadline までに EOF へ到達しなかった: グループを停止し不完全出力を parse させない
                    timed_out, aborted = _classify_deadline_miss()
                    _cleanup_group()
                elif not out_state['eof'] or not err_state['eof']:
                    # EOF に到達しない読み取り異常: 空出力を ok_silent と誤認させない
                    capture_incomplete = True
                    _cleanup_group()
                elif now_m >= wait_until:
                    timed_out, aborted = _classify_deadline_miss()
                    _cleanup_group()

        # グループ停止後の drain thread 終了を上限付きで待ち、抜粋を可能な限り回収する
        if cleanup_deadline is None:
            drain_real_deadline = time.monotonic() + CHECK_DRAIN_JOIN_SEC
            for thread in (out_thread, err_thread):
                if thread.is_alive():
                    thread.join(timeout=max(0.0, drain_real_deadline - time.monotonic()))
        else:
            drain_mono_start = mono_fn()
            drain_mono_deadline = min(drain_mono_start + CHECK_DRAIN_JOIN_SEC, cleanup_deadline)
            drain_real_deadline = time.monotonic() + max(0.0, drain_mono_deadline - drain_mono_start)
            for thread in (out_thread, err_thread):
                if thread.is_alive():
                    rem_t = min(
                        max(0.0, drain_mono_deadline - mono_fn()),
                        max(0.0, drain_real_deadline - time.monotonic()),
                    )
                    if rem_t <= 0:
                        break
                    thread.join(timeout=rem_t)
    except BaseException:
        _terminate_process_group(process, min(kill_grace, CHECK_INTERRUPT_KILL_GRACE_SEC))
        for thread, stream in ((out_thread, process.stdout), (err_thread, process.stderr)):
            if thread is not None and thread.is_alive():
                thread.join(timeout=CHECK_DRAIN_JOIN_SEC)
            if (thread is None or thread.ident is None) and stream is not None:
                with suppress(OSError, ValueError):
                    stream.close()
        raise

    raw_stdout = b''.join(list(out_state['chunks']))
    raw_stderr = b''.join(list(err_state['chunks']))
    exit_code = None if (timed_out or aborted or capture_incomplete) else process.returncode
    return exit_code, raw_stdout, raw_stderr, timed_out, aborted


def _is_sqlite_retryable_contention(error):
    if not isinstance(error, sqlite3.OperationalError):
        return False
    errcode = getattr(error, 'sqlite_errorcode', None)
    if errcode is not None and (errcode & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return True
    msg = str(error).lower()
    return 'locked' in msg or 'busy' in msg


def _commit_check_run_rust(
    db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
    *, exit_code, raw_stdout, raw_stderr, timed_out, aborted,
    busy_timeout_ms, c3_engine, deadline=None, mono_fn=time.monotonic,
):
    stdout_excerpt = _excerpt_4k(raw_stdout)
    stderr_excerpt = _excerpt_4k(raw_stderr)
    clock_anomaly_int = 1 if chk['clock_anomaly'] else 0
    real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None

    def _commit_rem_timeout():
        if deadline is None:
            return CHECK_ADAPTER_TIMEOUT_SEC
        rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
        if rem <= 0:
            raise CoreAdapterTimeoutError('commit_check_run deadline exceeded')
        return min(CHECK_ADAPTER_TIMEOUT_SEC, rem)

    parsed_events_payload = None
    if timed_out or aborted or exit_code != 0:
        case_stdout = stdout_excerpt
        event_keys = []
    else:
        parse_timeout = CHECK_ADAPTER_TIMEOUT_SEC if c3_engine == 'python' else _commit_rem_timeout()
        valid, events = parse_check_jsonl(raw_stdout, engine=c3_engine, timeout=parse_timeout)
        if not valid:
            case_stdout = '{invalid'
            event_keys = []
        else:
            # C3 検証済みの events をそのまま commit へ渡し、ネスト上限や 64 KiB 制限の再適用を避ける
            try:
                raw_stdout.decode('utf-8')
            except UnicodeDecodeError as error:
                raise CoreAdapterError(f'parse_events accepted non-UTF-8 stdout: {error}') from error
            case_stdout = stdout_excerpt
            event_keys = [k for k, _t, _b in events]
            parsed_events_payload = [
                {'dedup_key': k, 'title': t, 'body': b}
                for k, t, b in events
            ]

    unique_event_keys = list(dict.fromkeys(event_keys))

    effective_busy_ms = busy_timeout_ms
    if deadline is not None:
        rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
        if rem <= 0:
            raise CoreAdapterTimeoutError('commit_check_run deadline exceeded')
        effective_busy_ms = min(max(0, int(busy_timeout_ms)), max(0, int(rem * 1000)))

    with _check_db(db_path, busy_timeout_ms=effective_busy_ms) as connection:
        connection.execute('BEGIN IMMEDIATE')
        cur_row = connection.execute(
            'SELECT fault_count, fault_threshold FROM checks WHERE name=?',
            (chk['name'],),
        ).fetchone()
        cur_fc = cur_row['fault_count'] if cur_row is not None else 0
        threshold = cur_row['fault_threshold'] if cur_row is not None else chk['fault_threshold']
        if not unique_event_keys:
            open_task_rows = [
                dict(row)
                for row in connection.execute(
                    '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, t.lane
                       FROM check_tasks ct
                       JOIN tasks t ON t.id = ct.task_id
                       WHERE ct.check_name=? AND t.lane != 'done'
                         AND ct.kind='fault' AND ct.dedup_key=''
                       ORDER BY ct.created_at ASC, ct.task_id ASC''',
                    (chk['name'],),
                )
            ]
        elif len(unique_event_keys) <= 500:
            marks = ','.join('?' * len(unique_event_keys))
            open_task_rows = [
                dict(row)
                for row in connection.execute(
                    f'''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, t.lane
                        FROM check_tasks ct
                        JOIN tasks t ON t.id = ct.task_id
                        WHERE ct.check_name=? AND t.lane != 'done'
                          AND ((ct.kind='fault' AND ct.dedup_key='')
                               OR (ct.kind='event' AND ct.dedup_key IN ({marks})))
                        ORDER BY ct.created_at ASC, ct.task_id ASC''',
                    (chk['name'], *unique_event_keys),
                )
            ]
        else:
            raw_open = list(connection.execute(
                '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, t.lane, ct.created_at
                   FROM check_tasks ct
                   JOIN tasks t ON t.id = ct.task_id
                   WHERE ct.check_name=? AND t.lane != 'done'
                     AND ct.kind='fault' AND ct.dedup_key='' ''',
                (chk['name'],),
            ))
            for start in range(0, len(unique_event_keys), 500):
                chunk = unique_event_keys[start:start + 500]
                marks = ','.join('?' * len(chunk))
                raw_open.extend(connection.execute(
                    f'''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, t.lane, ct.created_at
                        FROM check_tasks ct
                        JOIN tasks t ON t.id = ct.task_id
                        WHERE ct.check_name=? AND t.lane != 'done'
                          AND ct.kind='event' AND ct.dedup_key IN ({marks})''',
                    (chk['name'], *chunk),
                ))
            raw_open.sort(key=lambda r: (r['created_at'], r['task_id']))
            open_task_rows = [
                {
                    'task_id': r['task_id'],
                    'check_name': r['check_name'],
                    'kind': r['kind'],
                    'dedup_key': r['dedup_key'],
                    'lane': r['lane'],
                }
                for r in raw_open
            ]

        commit_req = {
            'schema': 1,
            'tick': {'started_at': tick_started_iso},
            'run': {
                'check_name': chk['name'],
                'started_at': actual_started_iso,
                'finished_at': finished_iso,
                'exit_code': exit_code,
                'aborted': bool(aborted),
                'stdout_excerpt': case_stdout,
                'stderr_excerpt': stderr_excerpt,
                'clock_anomaly': clock_anomaly_int,
                'fidelity': {'timed_out': bool(timed_out)},
            },
            'checks': [
                {
                    'name': chk['name'],
                    'skill': chk['skill'],
                    'fault_threshold': int(threshold),
                    'fault_count': int(cur_fc),
                }
            ],
            'open_tasks': open_task_rows,
        }
        if parsed_events_payload is not None:
            commit_req['parsed_events'] = parsed_events_payload

        decision = _invoke_core_adapter(
            commit_req,
            op=None,
            timeout=_commit_rem_timeout(),
        )

        outcome = _adapter_require_str(decision.get('outcome'), 'difftest_run.outcome')
        if outcome not in CHECK_ALL_OUTCOMES:
            raise CoreAdapterError(f'difftest_run returned unknown outcome {outcome!r}')
        tasks_created_spec = _adapter_require_list(decision.get('tasks_created'), 'difftest_run.tasks_created')
        events_spec = _adapter_require_list(decision.get('events'), 'difftest_run.events')
        events_deferred = _adapter_require_int(decision.get('events_deferred'), 'difftest_run.events_deferred', min_value=0, max_value=SQLITE_INT64_MAX)
        fault_task_created = _adapter_require_bool(decision.get('fault_task_created'), 'difftest_run.fault_task_created')

        if outcome == 'aborted':
            cursor = connection.execute(
                '''INSERT INTO check_runs(
                       tick_id, check_name, started_at, finished_at, exit_code, outcome,
                       stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
                   VALUES(?, ?, ?, ?, NULL, 'aborted', ?, ?, 0, ?)''',
                (tick_id, chk['name'], actual_started_iso, finished_iso, stdout_excerpt, stderr_excerpt, clock_anomaly_int),
            )
            return {'run_id': cursor.lastrowid, 'outcome': 'aborted', 'events_deferred': 0, 'created_task_ids': []}

        created_task_ids = []
        fired_task_id_by_key = {}
        for idx, task in enumerate(tasks_created_spec):
            _adapter_require_dict(task, f'difftest_run.tasks_created[{idx}]')
            t_kind = _adapter_require_str(task.get('kind'), f'difftest_run.tasks_created[{idx}].kind')
            if t_kind not in ('event', 'fault'):
                raise CoreAdapterError(f'difftest_run.tasks_created[{idx}].kind: invalid {t_kind!r}')
            t_dk = _adapter_require_str(task.get('dedup_key'), f'difftest_run.tasks_created[{idx}].dedup_key')
            t_title = _adapter_require_str(task.get('title'), f'difftest_run.tasks_created[{idx}].title')
            t_request = _adapter_require_str(task.get('request'), f'difftest_run.tasks_created[{idx}].request')
            t_lane = _adapter_require_str(task.get('lane'), f'difftest_run.tasks_created[{idx}].lane')
            t_task_kind = _adapter_require_str(task.get('task_kind'), f'difftest_run.tasks_created[{idx}].task_kind')
            t_done_when = _adapter_require_str(task.get('done_when'), f'difftest_run.tasks_created[{idx}].done_when')
            t_skill = _adapter_require_str(task.get('skill'), f'difftest_run.tasks_created[{idx}].skill')
            t_needs_wake = _require_new_task_needs_wake(task.get('needs_wake'), f'difftest_run.tasks_created[{idx}].needs_wake')
            task_id = uuid.uuid4().hex
            connection.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                   VALUES(?, ?, ?, '', '', '', '', ?, NULL, ?, ?, '', ?, ?)''',
                (task_id, t_title, t_request, t_lane, finished_iso, finished_iso, t_task_kind, t_done_when),
            )
            connection.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, ?)''',
                (task_id, chk['name'], t_kind, t_dk, t_skill, t_needs_wake, finished_iso),
            )
            created_task_ids.append(task_id)
            if t_kind == 'event':
                fired_task_id_by_key[t_dk] = task_id

        open_event_id_by_key = {}
        has_open_fault = False
        for row in open_task_rows:
            if row['kind'] == 'event' and row['dedup_key'] not in open_event_id_by_key:
                open_event_id_by_key[row['dedup_key']] = row['task_id']
            elif row['kind'] == 'fault' and row['dedup_key'] == '':
                has_open_fault = True

        run_events = []
        for idx, ev in enumerate(events_spec):
            _adapter_require_dict(ev, f'difftest_run.events[{idx}]')
            dk = _adapter_require_str(ev.get('dedup_key'), f'difftest_run.events[{idx}].dedup_key')
            ev_outcome = _adapter_require_str(ev.get('outcome'), f'difftest_run.events[{idx}].outcome')
            if ev_outcome == 'fired':
                if dk not in fired_task_id_by_key:
                    raise CoreAdapterError(f'difftest_run.events[{idx}]: fired dedup_key {dk!r} missing from tasks_created')
                run_events.append((dk, 'fired', fired_task_id_by_key[dk], None))
            elif ev_outcome == 'suppressed':
                if dk not in open_event_id_by_key:
                    raise CoreAdapterError(f'difftest_run.events[{idx}]: suppressed dedup_key {dk!r} missing from open_tasks')
                run_events.append((dk, 'suppressed', None, open_event_id_by_key[dk]))
            else:
                raise CoreAdapterError(f'unexpected event outcome {ev_outcome!r}')

        if outcome in CHECK_SUCCESS_OUTCOMES:
            new_fault_count = 0
        elif fault_task_created or has_open_fault:
            new_fault_count = 0
        else:
            new_fault_count = cur_fc + 1

        cursor = connection.execute(
            '''INSERT INTO check_runs(
                   tick_id, check_name, started_at, finished_at, exit_code, outcome,
                   stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (tick_id, chk['name'], actual_started_iso, finished_iso, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly_int),
        )
        run_id = cursor.lastrowid
        if run_events:
            connection.executemany(
                'INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id) VALUES(?, ?, ?, ?, ?)',
                [(run_id, dk, ev_out, tid, sup_id) for dk, ev_out, tid, sup_id in run_events],
            )
        connection.execute(
            '''UPDATE checks
               SET last_started=?, last_actual_started_at=?, last_outcome=?, fault_count=?, updated_at=?
               WHERE name=?''',
            (tick_started_iso, actual_started_iso, outcome, new_fault_count, finished_iso, chk['name']),
        )
        return {'run_id': run_id, 'outcome': outcome, 'events_deferred': events_deferred, 'created_task_ids': created_task_ids}


def commit_check_run(
    db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
    *, exit_code, raw_stdout, raw_stderr, timed_out, aborted,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    c3_engine='python', c4_c8_engine='python',
    deadline=None, mono_fn=time.monotonic,
):
    """1 回の check 実行結果を 1 つの BEGIN IMMEDIATE トランザクションで確定する。
    aborted の場合は check_runs の INSERT のみを行い、checks の実行状態カラムは一切更新しない。"""
    _validate_core_engine_arg(c3_engine)
    _validate_core_engine_arg(c4_c8_engine)
    if c4_c8_engine == 'rust':
        return _commit_check_run_rust(
            db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
            exit_code=exit_code, raw_stdout=raw_stdout, raw_stderr=raw_stderr,
            timed_out=timed_out, aborted=aborted,
            busy_timeout_ms=busy_timeout_ms, c3_engine=c3_engine,
            deadline=deadline, mono_fn=mono_fn,
        )

    stdout_excerpt = _excerpt_4k(raw_stdout)
    stderr_excerpt = _excerpt_4k(raw_stderr)
    clock_anomaly_int = 1 if chk['clock_anomaly'] else 0
    real_deadline = time.monotonic() + max(0.0, deadline - mono_fn()) if deadline is not None else None

    # outcome 優先順位: failed_timeout > aborted > failed_exit > failed_output > 正常系
    events = None
    if timed_out:
        pre_outcome = 'failed_timeout'
    elif aborted:
        pre_outcome = 'aborted'
    elif exit_code != 0:
        pre_outcome = 'failed_exit'
    else:
        parse_timeout = CHECK_ADAPTER_TIMEOUT_SEC
        if c3_engine == 'rust' and deadline is not None:
            rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
            if rem <= 0:
                raise CoreAdapterTimeoutError('parse_events deadline exceeded')
            parse_timeout = min(CHECK_ADAPTER_TIMEOUT_SEC, rem)
        valid, events = parse_check_jsonl(raw_stdout, engine=c3_engine, timeout=parse_timeout)
        pre_outcome = None if valid else 'failed_output'

    effective_busy_ms = busy_timeout_ms
    if deadline is not None:
        rem = min(deadline - mono_fn(), real_deadline - time.monotonic())
        if rem <= 0:
            raise sqlite3.OperationalError('commit deadline exceeded before write')
        effective_busy_ms = min(max(0, int(busy_timeout_ms)), max(0, int(rem * 1000)))

    with _check_db(db_path, busy_timeout_ms=effective_busy_ms) as connection:
        connection.execute('BEGIN IMMEDIATE')
        if pre_outcome == 'aborted':
            cursor = connection.execute(
                '''INSERT INTO check_runs(
                       tick_id, check_name, started_at, finished_at, exit_code, outcome,
                       stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
                   VALUES(?, ?, ?, ?, NULL, 'aborted', ?, ?, 0, ?)''',
                (tick_id, chk['name'], actual_started_iso, finished_iso, stdout_excerpt, stderr_excerpt, clock_anomaly_int),
            )
            return {'run_id': cursor.lastrowid, 'outcome': 'aborted', 'events_deferred': 0, 'created_task_ids': []}

        created_task_ids = []
        run_events = []
        events_deferred = 0

        if pre_outcome is None:
            fired_count = 0
            suppressed_count = 0
            for dedup_key, title, body in events:
                existing_row = connection.execute(
                    '''SELECT ct.task_id
                       FROM check_tasks ct
                       JOIN tasks t ON t.id = ct.task_id
                       WHERE ct.check_name=? AND ct.kind='event' AND ct.dedup_key=? AND t.lane != 'done'
                       ORDER BY ct.created_at ASC, ct.task_id ASC
                       LIMIT 1''',
                    (chk['name'], dedup_key),
                ).fetchone()
                if existing_row is not None:
                    suppressed_count += 1
                    run_events.append((dedup_key, 'suppressed', None, existing_row['task_id']))
                elif fired_count < CHECK_EVENT_CAP:
                    task_id = uuid.uuid4().hex
                    safe_request = body.replace('\x00', '')[:TASK_LIMITS['request']]
                    done_when = f"skill:{chk['skill']} の手順で対応し完了する"[:TASK_LIMITS['done_when']]
                    connection.execute(
                        '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                           VALUES(?, ?, ?, '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor', ?)''',
                        (task_id, title, safe_request, finished_iso, finished_iso, done_when),
                    )
                    connection.execute(
                        '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                           VALUES(?, ?, 'event', ?, ?, 1, NULL, NULL, ?)''',
                        (task_id, chk['name'], dedup_key, chk['skill'], finished_iso),
                    )
                    fired_count += 1
                    created_task_ids.append(task_id)
                    run_events.append((dedup_key, 'fired', task_id, None))
                else:
                    events_deferred += 1

            if fired_count > 0 and suppressed_count > 0:
                outcome = 'mixed'
            elif fired_count > 0:
                outcome = 'fired'
            elif suppressed_count > 0:
                outcome = 'suppressed'
            else:
                outcome = 'ok_silent'
            new_fault_count = 0
        else:
            outcome = pre_outcome
            open_fault = connection.execute(
                '''SELECT ct.task_id
                   FROM check_tasks ct
                   JOIN tasks t ON t.id = ct.task_id
                   WHERE ct.check_name=? AND ct.kind='fault' AND ct.dedup_key='' AND t.lane != 'done'
                   LIMIT 1''',
                (chk['name'],),
            ).fetchone()
            if open_fault is not None:
                # 未完了の故障タスクが存在する間は fault_count を進めない (0 のまま維持する)
                new_fault_count = 0
            else:
                cur_row = connection.execute('SELECT fault_count, fault_threshold FROM checks WHERE name=?', (chk['name'],)).fetchone()
                cur_fc = cur_row['fault_count'] if cur_row is not None else 0
                threshold = cur_row['fault_threshold'] if cur_row is not None else chk['fault_threshold']
                next_fc = cur_fc + 1
                if next_fc >= threshold:
                    task_id = uuid.uuid4().hex
                    fault_title = f"[check-fault] {chk['name']} ({outcome})"[:TASK_LIMITS['title']]
                    fault_body = f"check={chk['name']} outcome={outcome} exit_code={exit_code}\n{stderr_excerpt}".strip()[:TASK_LIMITS['request']]
                    done_when = f"skill:{CHECK_FAULT_SKILL} の手順で {chk['name']} の故障を解消する"[:TASK_LIMITS['done_when']]
                    connection.execute(
                        '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                           VALUES(?, ?, ?, '', '', '', '', 'todo', NULL, ?, ?, '', 'monitor', ?)''',
                        (task_id, fault_title, fault_body, finished_iso, finished_iso, done_when),
                    )
                    connection.execute(
                        '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                           VALUES(?, ?, 'fault', '', ?, 1, NULL, NULL, ?)''',
                        (task_id, chk['name'], CHECK_FAULT_SKILL, finished_iso),
                    )
                    created_task_ids.append(task_id)
                    new_fault_count = 0
                else:
                    new_fault_count = next_fc

        cursor = connection.execute(
            '''INSERT INTO check_runs(
                   tick_id, check_name, started_at, finished_at, exit_code, outcome,
                   stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (tick_id, chk['name'], actual_started_iso, finished_iso, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly_int),
        )
        run_id = cursor.lastrowid
        if run_events:
            connection.executemany(
                'INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id) VALUES(?, ?, ?, ?, ?)',
                [(run_id, dk, ev_out, tid, sup_id) for dk, ev_out, tid, sup_id in run_events],
            )
        connection.execute(
            '''UPDATE checks
               SET last_started=?, last_actual_started_at=?, last_outcome=?, fault_count=?, updated_at=?
               WHERE name=?''',
            (tick_started_iso, actual_started_iso, outcome, new_fault_count, finished_iso, chk['name']),
        )
        return {'run_id': run_id, 'outcome': outcome, 'events_deferred': events_deferred, 'created_task_ids': created_task_ids}


def _deliver_wake_run_inbox(candidate, *, run_inbox_bin, run_id_box, timeout, mono_fn, engine='python'):
    """窓口の run-inbox へ 1 件投入する (本文に非信頼テキストは混ぜない)。"""
    _validate_core_engine_arg(engine)
    deadline = mono_fn() + timeout
    real_deadline = time.monotonic() + max(0.0, float(timeout))

    def _rem_budget():
        return min(deadline - mono_fn(), real_deadline - time.monotonic())

    target_run = run_id_box[0]
    if not target_run:
        rem = deadline - mono_fn()
        if rem <= 0:
            return False, 'active timeout'
        rc, out, err, timed_out = _run_subprocess_bounded([run_inbox_bin, 'active'], timeout=rem, kill_grace=0.2)
        if timed_out or rc != 0:
            return False, f"run-inbox active failed (rc={rc}): {err.decode('utf-8', errors='replace').strip()}"
        resolved = out.decode('utf-8', errors='replace').strip().splitlines()
        if not resolved or not resolved[0].strip():
            return False, 'run-inbox active returned empty run id'
        target_run = resolved[0].strip()
        run_id_box[0] = target_run

    if engine == 'rust':
        rem = _rem_budget()
        if rem <= 0:
            return False, 'issue-periodic timeout'
        cand_payload = {
            'task_id': candidate['task_id'],
            'check_name': candidate['check_name'],
            'kind': candidate['kind'],
            'skill': candidate['skill'],
        }
        try:
            plan1 = _invoke_core_adapter(
                {'op': 'wake_plan_delivery', 'candidate': cand_payload, 'issue_result': None},
                op='wake_plan_delivery',
                timeout=rem,
            )
            issue_args = _adapter_require_list(plan1.get('issue_periodic_args'), 'wake_plan_delivery.issue_periodic_args')
            for idx, arg in enumerate(issue_args):
                _adapter_require_str(arg, f'wake_plan_delivery.issue_periodic_args[{idx}]')
            issue_msg = _adapter_require_str(plan1.get('issue_message'), 'wake_plan_delivery.issue_message')
        except CoreAdapterError as error:
            if _rem_budget() <= 0 or 'timed out' in str(error) or 'budget exhausted' in str(error):
                return False, 'issue-periodic timeout'
            return False, f'core adapter error: {error}'

        rem_issue = _rem_budget()
        if rem_issue <= 0:
            return False, 'issue-periodic timeout'
        args = ['--run', target_run, '--req', candidate['task_id']]
        automation_env = os.environ.copy()
        automation_env.pop('HERDR_PANE_ID', None)
        rc, _out, err, timed_out = _run_subprocess_bounded(
            [run_inbox_bin, 'issue-periodic', *args, *issue_args, issue_msg],
            env=automation_env,
            timeout=rem_issue,
            kill_grace=0.2,
        )
        if timed_out:
            return False, 'issue-periodic timeout'
        err_text = err.decode('utf-8', errors='replace')
        rem_after = _rem_budget()
        if rem_after <= 0:
            issue_err_stripped = err_text.strip()
            if rc != 0 and (
                rc != 2 or issue_err_stripped.partition('\n')[0] not in (
                    '--periodic は health / drift / review',
                    '不明なオプション: --periodic',
                )
            ):
                return False, f'run-inbox issue-periodic failed (rc={rc}): {issue_err_stripped}'
            return False, 'send timeout'
        try:
            plan2 = _invoke_core_adapter(
                {
                    'op': 'wake_plan_delivery',
                    'candidate': cand_payload,
                    'issue_result': {
                        'timed_out': False,
                        'exit_code': rc,
                        'stderr': err_text,
                        'remaining_after_issue': float(rem_after),
                    },
                },
                op='wake_plan_delivery',
                timeout=rem_after,
            )
            post_issue = _adapter_require_dict(plan2.get('post_issue'), 'wake_plan_delivery.post_issue')
            should_send = _adapter_require_bool(post_issue.get('should_send'), 'wake_plan_delivery.post_issue.should_send')
            if not should_send:
                err_val = post_issue.get('error')
                if err_val is not None:
                    _adapter_require_str(err_val, 'wake_plan_delivery.post_issue.error')
                return False, err_val or 'wake_plan_delivery rejected send'
            send_args = _adapter_require_list(post_issue.get('send_periodic_args'), 'wake_plan_delivery.post_issue.send_periodic_args')
            for idx, arg in enumerate(send_args):
                _adapter_require_str(arg, f'wake_plan_delivery.post_issue.send_periodic_args[{idx}]')
            send_msg = _adapter_require_str(post_issue.get('send_message'), 'wake_plan_delivery.post_issue.send_message')
        except CoreAdapterError as error:
            if _rem_budget() <= 0 or 'timed out' in str(error) or 'budget exhausted' in str(error):
                return False, 'send timeout'
            return False, f'core adapter error: {error}'

        rem_send = _rem_budget()
        if rem_send <= 0:
            return False, 'send timeout'
        rc, _out, err, timed_out = _run_subprocess_bounded(
            [run_inbox_bin, 'send', *args, *send_args, send_msg],
            env=automation_env,
            timeout=rem_send,
            kill_grace=0.2,
        )
        if timed_out or rc != 0:
            return False, f"run-inbox send failed (rc={rc}): {err.decode('utf-8', errors='replace').strip()}"
        return True, ''

    rem = deadline - mono_fn()
    if rem <= 0:
        return False, 'issue-periodic timeout'

    # 非信頼データ (title / body) は載せず、静的メタデータだけを発行と送信で揃える
    args = ['--run', target_run, '--req', candidate['task_id']]
    periodic = ['--periodic', 'check']
    body = f"check={candidate['check_name']} kind={candidate['kind']} task_id={candidate['task_id']} skill={candidate['skill']}"
    message = f'[check] {body}'
    # 手動 tick でも発行元は Cue なので、起動した pane の所属を通知に引き継がない
    automation_env = os.environ.copy()
    automation_env.pop('HERDR_PANE_ID', None)
    rc, _out, err, timed_out = _run_subprocess_bounded(
        [run_inbox_bin, 'issue-periodic', *args, *periodic, message],
        env=automation_env,
        timeout=rem,
        kill_grace=0.2,
    )
    issue_error = err.decode('utf-8', errors='replace').strip()
    if timed_out:
        return False, 'issue-periodic timeout'
    if rc != 0:
        # 旧受信側へも通知を届けるため、機能未対応を明示した場合に限り従来の送信に戻す
        if rc != 2 or issue_error.partition('\n')[0] not in (
            '--periodic は health / drift / review',
            # #829 より前の version はサブコマンド検査より先にオプション解析で止まる
            '不明なオプション: --periodic',
        ):
            return False, f'run-inbox issue-periodic failed (rc={rc}): {issue_error}'
        periodic = []
        message = f'[info] {body}'

    rem = deadline - mono_fn()
    if rem <= 0:
        return False, 'send timeout'
    rc, _out, err, timed_out = _run_subprocess_bounded(
        [run_inbox_bin, 'send', *args, *periodic, message],
        env=automation_env,
        timeout=rem,
        kill_grace=0.2,
    )
    if timed_out or rc != 0:
        return False, f"run-inbox send failed (rc={rc}): {err.decode('utf-8', errors='replace').strip()}"
    return True, ''


CHECK_WAKE_REASON_LOG_LIMIT = 200


def _sanitize_wake_failure_reason(reason, limit=CHECK_WAKE_REASON_LOG_LIMIT):
    """配送失敗の理由を 1 行のログ断片にする (改行・制御文字の偽装と長大な行を防ぐ)。"""
    text = ''.join(ch if ch.isprintable() else ' ' for ch in str(reason))
    text = ' '.join(text.split())
    if len(text) > limit:
        text = text[:max(0, limit - 3)] + '...'
    return text


def _format_wake_failure_reasons(reasons, *, engine='python', timeout=CHECK_ADAPTER_TIMEOUT_SEC):
    _validate_core_engine_arg(engine)
    if engine == 'rust':
        resp = _invoke_core_adapter(
            {
                'op': 'wake_format_reasons',
                'reasons': [str(r) for r in reasons],
                'limit': CHECK_WAKE_REASON_LOG_LIMIT,
            },
            op='wake_format_reasons',
            timeout=timeout,
        )
        return _adapter_require_str(resp.get('formatted'), 'wake_format_reasons.formatted')
    if not reasons:
        return ''
    return ' reasons=[' + '; '.join(_sanitize_wake_failure_reason(r) for r in reasons) + ']'


def run_wake_pass(
    db_path, *, now_iso_fn, mono_fn=time.monotonic,
    run_inbox_bin=None, wake_run_id=None, skip_task_ids=None,
    pass_budget=CHECK_WAKE_PASS_BUDGET_SEC, item_timeout=CHECK_WAKE_ITEM_TIMEOUT_SEC,
    cb_limit=CHECK_WAKE_CB_LIMIT, deliver_fn=None,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    stop_on_db_contention=False,
    failed_ids_out=None,
    delivery_enabled=True,
    failure_reasons_out=None,
    engine='python',
):
    """1 回の wake パスを実行する。
    (1) I/O ループ前に回収 (claim 済み・終了済みの needs_wake=0) を無条件に一括 UPDATE。
    (2) トランザクション外で run-inbox 投入 (1 件 5 秒、パス合計 20 秒、2 件連続失敗で CB)。
    delivery_enabled=False では回収だけ行い、候補取得・配送・打ち切り判定をしない。
    戻り値: (failed_task_ids: set[str], truncated_by_budget: bool, attempted_count: int)。"""
    pass_budget_pos = max(0.0, float(pass_budget))
    pass_deadline = mono_fn() + pass_budget_pos
    pass_real_deadline = time.monotonic() + pass_budget_pos
    skip = set(skip_task_ids or ())
    _validate_core_engine_arg(engine)

    def _wake_rem_sec():
        return min(pass_deadline - mono_fn(), pass_real_deadline - time.monotonic())

    def _wake_db_busy_ms():
        rem = _wake_rem_sec()
        if rem <= 0:
            return 0
        return min(max(0, int(busy_timeout_ms)), int(rem * 1000))

    if engine == 'rust':
        rows_payload = []

        def _run_local_recovery(conn):
            conn.execute(
                '''UPDATE check_tasks
                   SET needs_wake = 0
                   WHERE needs_wake = 1
                     AND NOT EXISTS (
                         SELECT 1 FROM tasks
                         WHERE tasks.id = check_tasks.task_id
                           AND tasks.lane = 'todo'
                           AND tasks.pane = ''
                           AND tasks.run = ''
                     )'''
            )

        if not delivery_enabled:
            try:
                with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    _run_local_recovery(connection)
            except sqlite3.Error as db_error:
                if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
                    return set(), True, 0
                raise
            return set(), False, 0

        local_recovery_done = False
        try:
            with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
                connection.execute('BEGIN IMMEDIATE')
                raw_rows = connection.execute(
                    '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, ct.skill,
                              ct.needs_wake, ct.notified_at, ct.last_wake_attempt_at, ct.created_at,
                              t.lane AS task_lane, t.pane AS task_pane, t.run AS task_run
                       FROM check_tasks ct
                       LEFT JOIN tasks t ON t.id = ct.task_id
                       WHERE ct.needs_wake = 1'''
                ).fetchall()
                for row in raw_rows:
                    task_obj = None
                    if row['task_lane'] is not None:
                        task_obj = {
                            'lane': row['task_lane'],
                            'pane': row['task_pane'],
                            'run': row['task_run'],
                        }
                    rows_payload.append({
                        'task_id': row['task_id'],
                        'check_name': row['check_name'],
                        'kind': row['kind'],
                        'dedup_key': row['dedup_key'],
                        'skill': row['skill'],
                        'needs_wake': int(row['needs_wake']),
                        'notified_at': row['notified_at'],
                        'last_wake_attempt_at': row['last_wake_attempt_at'],
                        'created_at': row['created_at'],
                        'task': task_obj,
                    })
                eligible_ids = {
                    r['task_id']
                    for r in rows_payload
                    if r['needs_wake']
                    and r['task_id'] not in skip
                    and r['task'] is not None
                    and r['task']['lane'] == 'todo'
                    and r['task']['pane'] == ''
                    and r['task']['run'] == ''
                }
                budget_exhausted_on_prepare = False
                try:
                    prep_rem = _wake_rem_sec()
                    if prep_rem <= 0:
                        _run_local_recovery(connection)
                        local_recovery_done = True
                        budget_exhausted_on_prepare = True
                    if not local_recovery_done:
                        try:
                            prep = _invoke_core_adapter(
                                {
                                    'op': 'wake_prepare',
                                    'rows': rows_payload,
                                    'skip_task_ids': list(skip),
                                    'delivery_enabled': bool(delivery_enabled),
                                },
                                op='wake_prepare',
                                timeout=prep_rem,
                            )
                        except CoreAdapterTimeoutError:
                            if _wake_rem_sec() <= 0:
                                _run_local_recovery(connection)
                                local_recovery_done = True
                                budget_exhausted_on_prepare = True
                            else:
                                raise
                    if not local_recovery_done:
                        recovery_obj = _adapter_require_dict(prep.get('recovery'), 'wake_prepare.recovery')
                        recovery_ids = _adapter_require_list(recovery_obj.get('task_ids'), 'wake_prepare.recovery.task_ids')
                        for idx, tid in enumerate(recovery_ids):
                            _adapter_require_str(tid, f'wake_prepare.recovery.task_ids[{idx}]')
                        candidates = _adapter_require_list(prep.get('candidates'), 'wake_prepare.candidates')
                        seen_candidate_ids = set()
                        for idx, cand in enumerate(candidates):
                            cand_ctx = f'wake_prepare.candidates[{idx}]'
                            _adapter_require_dict(cand, cand_ctx)
                            tid = _adapter_require_str(cand.get('task_id'), f'{cand_ctx}.task_id')
                            if tid in seen_candidate_ids:
                                raise CoreAdapterError(f'{cand_ctx}.task_id duplicate: {tid!r}')
                            if tid not in eligible_ids:
                                raise CoreAdapterError(f'{cand_ctx}.task_id is not eligible: {tid!r}')
                            seen_candidate_ids.add(tid)
                            _adapter_require_str(cand.get('check_name'), f'{cand_ctx}.check_name')
                            _adapter_require_str(cand.get('kind'), f'{cand_ctx}.kind')
                            _adapter_require_str(
                                _adapter_require_key(cand, 'dedup_key', cand_ctx),
                                f'{cand_ctx}.dedup_key',
                            )
                            _adapter_require_str(cand.get('skill'), f'{cand_ctx}.skill')
                            _adapter_require_str(cand.get('created_at'), f'{cand_ctx}.created_at')
                            last_attempt = _adapter_require_key(cand, 'last_wake_attempt_at', cand_ctx)
                            if last_attempt is not None:
                                _adapter_require_str(last_attempt, f'{cand_ctx}.last_wake_attempt_at')
                except CoreAdapterError as adapter_error:
                    if not local_recovery_done:
                        _run_local_recovery(connection)
                        local_recovery_done = True
                    if failure_reasons_out is not None:
                        failure_reasons_out.append(f'wake_prepare: {adapter_error}')
                    return set(), True, 0

                if not local_recovery_done:
                    for tid in recovery_ids:
                        connection.execute('UPDATE check_tasks SET needs_wake = 0 WHERE task_id = ?', (tid,))
        except sqlite3.Error as db_error:
            if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
                return set(), True, 0
            raise

        if budget_exhausted_on_prepare:
            return set(), bool(eligible_ids), 0

        outcomes = []
        delivery_failed_ids = set()
        delivery_reasons = []
        consecutive_failures = 0
        attempted = 0
        loop_truncated = False
        run_id_box = [wake_run_id or os.environ.get('CUE_WAKE_RUN_ID') or None]
        inbox_bin = run_inbox_bin or default_run_inbox_bin()

        for candidate in candidates:
            remaining = _wake_rem_sec()
            if remaining < item_timeout or remaining <= 0:
                loop_truncated = True
                outcome_rem = remaining if remaining < item_timeout else (item_timeout - 1e-9)
                outcomes.append({
                    'task_id': candidate['task_id'],
                    'delivered': False,
                    'attempt_at': None,
                    'remaining_budget_sec': float(outcome_rem),
                })
                break
            attempted += 1
            attempt_iso = now_iso_fn()
            if deliver_fn is not None:
                delivered = deliver_fn(candidate, item_timeout)
                if isinstance(delivered, tuple):
                    ok = bool(delivered[0])
                    reason = str(delivered[1]) if len(delivered) > 1 and delivered[1] is not None else ''
                else:
                    ok = bool(delivered)
                    reason = '' if ok else 'deliver_fn returned false'
            else:
                ok, reason = _deliver_wake_run_inbox(
                    candidate, run_inbox_bin=inbox_bin, run_id_box=run_id_box,
                    timeout=min(item_timeout, max(0.0, _wake_rem_sec())), mono_fn=mono_fn, engine='rust',
                )
            outcomes.append({
                'task_id': candidate['task_id'],
                'delivered': bool(ok),
                'attempt_at': attempt_iso,
                'remaining_budget_sec': float(remaining),
            })
            if ok:
                consecutive_failures = 0
            else:
                reason_line = f"{candidate['task_id']}: {reason or 'unknown failure reason'}"
                delivery_failed_ids.add(candidate['task_id'])
                delivery_reasons.append(reason_line)
                if failed_ids_out is not None:
                    failed_ids_out.add(candidate['task_id'])
                if failure_reasons_out is not None:
                    failure_reasons_out.append(reason_line)
                consecutive_failures += 1
            # 配送 attempt ごとに即時永続化し、後続の wake_evaluate_pass 失敗でも記録を失わない
            try:
                with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
                    connection.execute('BEGIN IMMEDIATE')
                    if ok:
                        connection.execute(
                            'UPDATE check_tasks SET needs_wake=0, notified_at=?, last_wake_attempt_at=? WHERE task_id=?',
                            (attempt_iso, attempt_iso, candidate['task_id']),
                        )
                    else:
                        connection.execute(
                            'UPDATE check_tasks SET last_wake_attempt_at=? WHERE task_id=?',
                            (attempt_iso, candidate['task_id']),
                        )
            except sqlite3.Error as db_error:
                if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
                    return delivery_failed_ids, True, attempted
                raise
            if consecutive_failures >= cb_limit:
                break

        eval_rem = _wake_rem_sec()
        if eval_rem <= 0:
            return set(delivery_failed_ids), loop_truncated, attempted

        try:
            decision = _invoke_core_adapter(
                {
                    'op': 'wake_evaluate_pass',
                    'candidates': candidates,
                    'outcomes': outcomes,
                    'item_timeout_sec': float(item_timeout),
                    'cb_limit': int(cb_limit),
                },
                op='wake_evaluate_pass',
                timeout=eval_rem,
            )
            raw_failed_ids = _adapter_require_list(decision.get('failed_task_ids'), 'wake_evaluate_pass.failed_task_ids')
            for idx, tid in enumerate(raw_failed_ids):
                _adapter_require_str(tid, f'wake_evaluate_pass.failed_task_ids[{idx}]')
            truncated = _adapter_require_bool(decision.get('truncated'), 'wake_evaluate_pass.truncated')
            attempted_count = _adapter_require_int(decision.get('attempted_count'), 'wake_evaluate_pass.attempted_count', min_value=0, max_value=SQLITE_INT64_MAX)
        except CoreAdapterTimeoutError as adapter_error:
            if _wake_rem_sec() <= 0:
                return set(delivery_failed_ids), loop_truncated, attempted
            failed_ids = set(delivery_failed_ids)
            if not failed_ids:
                failed_ids = {'__wake_evaluate_pass__'}
                if failed_ids_out is not None:
                    failed_ids_out.update(failed_ids)
            if failure_reasons_out is not None:
                failure_reasons_out.append(f'wake_evaluate_pass: {adapter_error}')
            return failed_ids, True, attempted
        except CoreAdapterError as adapter_error:
            failed_ids = set(delivery_failed_ids)
            if not failed_ids:
                failed_ids = {'__wake_evaluate_pass__'}
                if failed_ids_out is not None:
                    failed_ids_out.update(failed_ids)
            if failure_reasons_out is not None:
                failure_reasons_out.append(f'wake_evaluate_pass: {adapter_error}')
            return failed_ids, True, attempted

        failed_ids = set(raw_failed_ids)
        if failed_ids_out is not None:
            failed_ids_out.update(failed_ids)

        return failed_ids, truncated, attempted_count

    # 回収 (wake I/O ループの前に無条件で実行。notified_at は NULL のまま維持)
    try:
        with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute(
                '''UPDATE check_tasks
                   SET needs_wake = 0
                   WHERE needs_wake = 1
                     AND NOT EXISTS (
                         SELECT 1 FROM tasks
                         WHERE tasks.id = check_tasks.task_id
                           AND tasks.lane = 'todo'
                           AND tasks.pane = ''
                           AND tasks.run = ''
                     )'''
            )

        if not delivery_enabled:
            # 配送を無効化しても回収 (claim 済み・終了済みの needs_wake=0) は維持する。
            return set(), False, 0

        # 候補取得 (I/O 中はトランザクションを保持しない)
        with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
            candidates = [
                dict(row)
                for row in connection.execute(
                    '''SELECT ct.task_id, ct.check_name, ct.kind, ct.dedup_key, ct.skill,
                              ct.created_at, ct.last_wake_attempt_at
                       FROM check_tasks ct
                       JOIN tasks t ON t.id = ct.task_id
                       WHERE ct.needs_wake = 1
                         AND t.lane = 'todo'
                         AND t.pane = ''
                         AND t.run = ''
                       ORDER BY COALESCE(ct.last_wake_attempt_at, ct.created_at) ASC,
                                CASE WHEN ct.kind = 'fault' THEN 0 ELSE 1 END ASC,
                                ct.task_id ASC'''
                )
            ]
    except sqlite3.Error as db_error:
        if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
            return set(), True, 0
        raise

    candidates = [item for item in candidates if item['task_id'] not in skip]
    failed_ids = set()
    truncated = False
    consecutive_failures = 0
    attempted = 0
    run_id_box = [wake_run_id or os.environ.get('CUE_WAKE_RUN_ID') or None]
    inbox_bin = run_inbox_bin or default_run_inbox_bin()

    for candidate in candidates:
        remaining = pass_deadline - mono_fn()
        if remaining < item_timeout:
            truncated = True
            break
        attempted += 1
        attempt_iso = now_iso_fn()
        if deliver_fn is not None:
            delivered = deliver_fn(candidate, item_timeout)
            if isinstance(delivered, tuple):
                ok = bool(delivered[0])
                reason = str(delivered[1]) if len(delivered) > 1 and delivered[1] is not None else ''
            else:
                ok = bool(delivered)
                reason = '' if ok else 'deliver_fn returned false'
        else:
            ok, reason = _deliver_wake_run_inbox(
                candidate, run_inbox_bin=inbox_bin, run_id_box=run_id_box, timeout=item_timeout, mono_fn=mono_fn,
            )
        if ok:
            consecutive_failures = 0
        else:
            failed_ids.add(candidate['task_id'])
            if failed_ids_out is not None:
                failed_ids_out.add(candidate['task_id'])
            if failure_reasons_out is not None:
                failure_reasons_out.append(
                    f"{candidate['task_id']}: {reason or 'unknown failure reason'}"
                )
            consecutive_failures += 1
        try:
            with _check_db(db_path, busy_timeout_ms=_wake_db_busy_ms()) as connection:
                connection.execute('BEGIN IMMEDIATE')
                if ok:
                    connection.execute(
                        'UPDATE check_tasks SET needs_wake=0, notified_at=?, last_wake_attempt_at=? WHERE task_id=?',
                        (attempt_iso, attempt_iso, candidate['task_id']),
                    )
                else:
                    connection.execute(
                        'UPDATE check_tasks SET last_wake_attempt_at=? WHERE task_id=?',
                        (attempt_iso, candidate['task_id']),
                    )
        except sqlite3.Error as db_error:
            if stop_on_db_contention and _is_sqlite_retryable_contention(db_error):
                return failed_ids, True, attempted
            raise
        if consecutive_failures >= cb_limit:
            break

    return failed_ids, truncated, attempted


def _commit_check_run_with_retry(
    db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
    *, exit_code, raw_stdout, raw_stderr, timed_out, aborted,
    retry_deadline, mono_fn, busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    c3_engine='python', c4_c8_engine='python',
):
    """SQLite の一時的な書き込み競合 (locked / busy) に対し、command を再実行せず残り budget 内で commit を再試行する。
    rem <= 0 では commit を試行しない (初回を含む)。各試行の busy timeout は残り時間で clamp する。
    初回時点で既に rem <= 0 の場合は commit を呼ばず、期限超過を表す sqlite3.OperationalError を送出する。"""
    retry_mono_start = mono_fn()
    retry_budget = max(0.0, retry_deadline - retry_mono_start)
    retry_real_deadline = time.monotonic() + retry_budget
    last_error = None
    while True:
        mono_rem = retry_deadline - mono_fn()
        real_rem = retry_real_deadline - time.monotonic()
        rem = min(mono_rem, real_rem)
        if rem <= 0:
            if last_error is not None:
                raise last_error
            raise sqlite3.OperationalError(
                'commit retry deadline exceeded before the first attempt'
            )
        attempt_busy_ms = min(max(0, int(busy_timeout_ms)), max(0, int(rem * 1000))) if rem > 0 else 0
        try:
            commit_kwargs = {'busy_timeout_ms': attempt_busy_ms}
            if c3_engine != 'python':
                commit_kwargs['c3_engine'] = c3_engine
            if c4_c8_engine != 'python':
                commit_kwargs['c4_c8_engine'] = c4_c8_engine
            if c3_engine != 'python' or c4_c8_engine != 'python':
                commit_kwargs['deadline'] = retry_deadline
                commit_kwargs['mono_fn'] = mono_fn
            return commit_check_run(
                db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_iso,
                exit_code=exit_code, raw_stdout=raw_stdout, raw_stderr=raw_stderr,
                timed_out=timed_out, aborted=aborted,
                **commit_kwargs,
            )
        except sqlite3.Error as db_error:
            if not _is_sqlite_retryable_contention(db_error):
                raise
            last_error = db_error
            mono_rem = retry_deadline - mono_fn()
            real_rem = retry_real_deadline - time.monotonic()
            rem = min(mono_rem, real_rem)
            if rem <= 0 or int(rem * 1000) <= 0:
                raise
            time.sleep(min(0.05, rem / 2.0))
            mono_rem = retry_deadline - mono_fn()
            real_rem = retry_real_deadline - time.monotonic()
            if min(mono_rem, real_rem) <= 0:
                raise


def prune_check_history(
    db_path, current_tick_id, cutoff_iso, *,
    batch_size=CHECK_PRUNE_BATCH, deadline=None, mono_fn=time.monotonic,
    busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    engine='python',
):
    """30 日を超えた check_runs / check_run_events / check_ticks を小さいバッチに分けて削除する。
    deadline が指定されている場合は残り budget 内のバッチのみ実行し、DB 待ちも残り budget 内に抑え、
    保持される run を持つ親 tick は削除しない。"""
    _validate_core_engine_arg(engine)
    real_deadline = None
    first_mono = None
    if deadline is not None:
        first_mono = mono_fn()
        real_deadline = time.monotonic() + max(0.0, deadline - first_mono)

    def _batch_busy_ms():
        nonlocal first_mono
        if deadline is None:
            return max(0, int(busy_timeout_ms))
        if first_mono is not None:
            now_m = first_mono
            first_mono = None
        else:
            now_m = mono_fn()
        rem = min(deadline - now_m, real_deadline - time.monotonic())
        if rem <= 0:
            return None
        return min(max(0, int(busy_timeout_ms)), int(rem * 1000))

    def _remaining_deadline_sec():
        if deadline is None:
            return None
        return min(deadline - mono_fn(), real_deadline - time.monotonic())

    def _validate_prune_ids(raw_ids, allowed_ids, field_name):
        ids = []
        seen = set()
        for idx, raw_id in enumerate(raw_ids):
            val = _adapter_require_int(
                raw_id,
                f'select_prune_targets.{field_name}[{idx}]',
                min_value=SQLITE_INT64_MIN,
                max_value=SQLITE_INT64_MAX,
            )
            if val not in allowed_ids:
                raise CoreAdapterError(f'select_prune_targets.{field_name}[{idx}]: id {val} not in snapshot')
            if val in seen:
                raise CoreAdapterError(f'select_prune_targets.{field_name}[{idx}]: duplicate id {val}')
            seen.add(val)
            ids.append(val)
        return ids

    while True:
        batch_busy_ms = _batch_busy_ms()
        if batch_busy_ms is None:
            return False
        try:
            with _check_db(db_path, busy_timeout_ms=batch_busy_ms) as connection:
                connection.execute('BEGIN IMMEDIATE')
                if engine == 'rust':
                    runs_snapshot = [
                        {'id': row['id'], 'tick_id': row['tick_id'], 'started_at': row['started_at']}
                        for row in connection.execute(
                            'SELECT id, tick_id, started_at FROM check_runs WHERE started_at < ? ORDER BY id LIMIT ?',
                            (cutoff_iso, batch_size),
                        )
                    ]
                    rem = _remaining_deadline_sec()
                    if rem is not None and rem <= 0:
                        return False
                    try:
                        resp = _invoke_core_adapter(
                            {
                                'op': 'select_prune_targets',
                                'cutoff_at': cutoff_iso,
                                'current_tick_id': int(current_tick_id),
                                'batch_size': int(batch_size),
                                'runs': runs_snapshot,
                                'ticks': [],
                            },
                            op='select_prune_targets',
                            timeout=CHECK_ADAPTER_TIMEOUT_SEC if rem is None else rem,
                        )
                    except CoreAdapterTimeoutError:
                        if deadline is not None and _remaining_deadline_sec() <= 0:
                            return False
                        raise
                    raw_run_ids = _adapter_require_list(resp.get('run_ids'), 'select_prune_targets.run_ids')
                    run_ids = _validate_prune_ids(raw_run_ids, {row['id'] for row in runs_snapshot}, 'run_ids')
                    if runs_snapshot and not run_ids:
                        raise CoreAdapterError('select_prune_targets returned empty run_ids for non-empty snapshot')
                    rem_after = _remaining_deadline_sec()
                    if rem_after is not None and rem_after <= 0:
                        return False
                else:
                    run_ids = [
                        row['id']
                        for row in connection.execute(
                            'SELECT id FROM check_runs WHERE started_at < ? ORDER BY id LIMIT ?',
                            (cutoff_iso, batch_size),
                        )
                    ]
                if not run_ids:
                    break
                marks = ','.join('?' * len(run_ids))
                connection.execute(f'DELETE FROM check_run_events WHERE run_id IN ({marks})', run_ids)
                connection.execute(f'DELETE FROM check_runs WHERE id IN ({marks})', run_ids)
        except sqlite3.Error as db_error:
            if deadline is not None and _is_sqlite_retryable_contention(db_error):
                return False
            raise

    while True:
        batch_busy_ms = _batch_busy_ms()
        if batch_busy_ms is None:
            return False
        try:
            with _check_db(db_path, busy_timeout_ms=batch_busy_ms) as connection:
                connection.execute('BEGIN IMMEDIATE')
                if engine == 'rust':
                    ticks_snapshot = [
                        {'id': row['id'], 'started_at': row['started_at'], 'has_runs': False}
                        for row in connection.execute(
                            '''SELECT ct.id, ct.started_at
                               FROM check_ticks ct
                               WHERE ct.started_at < ?
                                 AND ct.id != ?
                                 AND NOT EXISTS (SELECT 1 FROM check_runs cr WHERE cr.tick_id = ct.id)
                               ORDER BY ct.id LIMIT ?''',
                            (cutoff_iso, current_tick_id, batch_size),
                        )
                    ]
                    rem = _remaining_deadline_sec()
                    if rem is not None and rem <= 0:
                        return False
                    try:
                        resp = _invoke_core_adapter(
                            {
                                'op': 'select_prune_targets',
                                'cutoff_at': cutoff_iso,
                                'current_tick_id': int(current_tick_id),
                                'batch_size': int(batch_size),
                                'runs': [],
                                'ticks': ticks_snapshot,
                            },
                            op='select_prune_targets',
                            timeout=CHECK_ADAPTER_TIMEOUT_SEC if rem is None else rem,
                        )
                    except CoreAdapterTimeoutError:
                        if deadline is not None and _remaining_deadline_sec() <= 0:
                            return False
                        raise
                    raw_tick_ids = _adapter_require_list(resp.get('tick_ids'), 'select_prune_targets.tick_ids')
                    tick_ids = _validate_prune_ids(raw_tick_ids, {row['id'] for row in ticks_snapshot}, 'tick_ids')
                    if ticks_snapshot and not tick_ids:
                        raise CoreAdapterError('select_prune_targets returned empty tick_ids for non-empty snapshot')
                    rem_after = _remaining_deadline_sec()
                    if rem_after is not None and rem_after <= 0:
                        return False
                else:
                    tick_ids = [
                        row['id']
                        for row in connection.execute(
                            '''SELECT id FROM check_ticks
                               WHERE started_at < ?
                                 AND id != ?
                                 AND NOT EXISTS (SELECT 1 FROM check_runs WHERE check_runs.tick_id = check_ticks.id)
                               ORDER BY id LIMIT ?''',
                            (cutoff_iso, current_tick_id, batch_size),
                        )
                    ]
                if not tick_ids:
                    break
                marks = ','.join('?' * len(tick_ids))
                connection.execute(f'DELETE FROM check_ticks WHERE id IN ({marks})', tick_ids)
        except sqlite3.Error as db_error:
            if deadline is not None and _is_sqlite_retryable_contention(db_error):
                return False
            raise
    return True


def run_check_tick(
    db_path, config_path, *,
    run_inbox_bin=None, wake_run_id=None,
    now_fn=None, mono_fn=time.monotonic,
    tick_budget=CHECK_TICK_BUDGET_SEC,
    wake_pass_budget=CHECK_WAKE_PASS_BUDGET_SEC,
    wake_item_timeout=CHECK_WAKE_ITEM_TIMEOUT_SEC,
    kill_grace=CHECK_KILL_GRACE_SEC,
    finalize_reserve=None,
    commit_reserve=None,
    commit_busy_timeout_ms=CHECK_COMMIT_BUSY_TIMEOUT_MS,
    deliver_fn=None,
    wake_enabled=True,
):
    """app.py check tick の本体。設計書 (issue-701-v9) の処理順 (1)〜(9) を厳密に実行する。"""
    db_path = _resolve_check_db_path(db_path)
    if tick_budget is None:
        tick_budget = CHECK_TICK_BUDGET_SEC
    if wake_pass_budget is None:
        wake_pass_budget = CHECK_WAKE_PASS_BUDGET_SEC
    if wake_item_timeout is None:
        wake_item_timeout = CHECK_WAKE_ITEM_TIMEOUT_SEC
    if kill_grace is None:
        kill_grace = CHECK_KILL_GRACE_SEC

    otel = _otel_metrics_from_env()

    mono_start = mono_fn()
    tick_deadline = mono_start + tick_budget
    env_now = _parse_check_now_env() if now_fn is None else None
    if now_fn is not None:
        tick_started_ts = float(now_fn())
        wall_now_fn = lambda: float(now_fn())
    elif env_now is not None:
        tick_started_ts = env_now
        wall_now_fn = lambda: tick_started_ts + max(0.0, mono_fn() - mono_start)
    else:
        tick_started_ts = time.time()
        wall_now_fn = time.time
    tick_started_iso = _iso_utc(tick_started_ts)
    now_iso_fn = lambda: _iso_utc(wall_now_fn())

    # (1) flock 取得 (DB と同じ永続ディレクトリの固定 lockfile。終了時に unlink しない)
    lock_file = check_lock_path(db_path)
    lock_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    tick_result = None
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise
            # ロック不取得: WAL 切替・DDL を行わず最小の skip 記録だけ行う
            skip_id = _record_skipped_tick(db_path, tick_started_iso, wake_enabled=wake_enabled)
            if otel.enabled:
                otel.record_counter('cue.tick.runs', 1, {'status': 'skipped'})
                otel.record_histogram('cue.tick.duration', max(0.0, mono_fn() - mono_start), {'status': 'skipped'}, unit='s')
            tick_result = ({
                'tick_id': skip_id, 'status': 'skipped', 'started_at': tick_started_iso,
                'finished_at': tick_started_iso, 'wake_failed': 0, 'unnotified_tasks': 0,
                'checks_deferred': None,
            }, 0)
            return tick_result

        # (1) と (2) の間: WAL 切替と additive テーブル作成はここでのみ行う
        ensure_check_schema(db_path)

        # (2) check_ticks に status='running' で INSERT
        with _check_db(db_path) as connection:
            connection.execute('BEGIN IMMEDIATE')
            cursor = connection.execute(
                "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, NULL, 'running', 0, 0, NULL, ?)",
                (tick_started_iso, int(not wake_enabled)),
            )
            tick_id = cursor.lastrowid

        all_failed = set()
        wake_failure_reasons = []
        any_wake_truncated = False
        engine_cfg = load_core_engine_config(config_path)

        def _finalize_tick(status, exit_code, checks_deferred_val, *, error_msg=None, end_wake_skipped=False, c12_engine=None):
            nonlocal any_wake_truncated
            finished_iso = now_iso_fn()
            finalize_rem = tick_deadline - mono_fn()
            finalize_real_deadline = time.monotonic() + max(0.0, finalize_rem)
            finalize_busy_ms = min(CHECK_COMMIT_BUSY_TIMEOUT_MS, max(0, int(finalize_rem * 1000)))
            use_c12 = engine_cfg['c12'] if c12_engine is None else c12_engine
            unnotified = None
            result_status = status
            result_exit_code = exit_code
            result_error = error_msg
            result_body = None
            otel_status = None
            otel_duration = None
            end_wake_truncated = False
            adapter_failed = False

            def _finalize_rem_sec():
                return min(tick_deadline - mono_fn(), finalize_real_deadline - time.monotonic())

            def _is_finalize_budget_timeout(err):
                return isinstance(err, CoreAdapterTimeoutError) and _finalize_rem_sec() <= 0

            def _apply_local_db_error_fallback(db_err):
                nonlocal result_status, result_exit_code, result_error
                if result_status != 'config_error':
                    result_status = 'failed'
                    result_exit_code = 1
                if result_error is None:
                    result_error = str(db_err)

            if use_c12 == 'rust':
                pending_resp = None
                try:
                    with _check_db(db_path, busy_timeout_ms=finalize_busy_ms) as connection:
                        connection.execute('BEGIN IMMEDIATE')
                        unnotified = connection.execute('SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1').fetchone()[0]
                        elapsed_sec = max(0.0, mono_fn() - mono_start)
                        fin_rem = _finalize_rem_sec()
                        if fin_rem <= 0:
                            connection.execute(
                                'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                                (finished_iso, status, len(all_failed), unnotified, checks_deferred_val, tick_id),
                            )
                        else:
                            try:
                                resp = _invoke_core_adapter(
                                    {
                                        'op': 'finalize_tick',
                                        'tick_id': tick_id,
                                        'proposed_status': status,
                                        'proposed_exit_code': exit_code,
                                        'started_at': tick_started_iso,
                                        'finished_at': finished_iso,
                                        'checks_deferred': checks_deferred_val,
                                        'wake_failed': len(all_failed),
                                        'unnotified_tasks': unnotified,
                                        'elapsed_sec': elapsed_sec,
                                        'error_msg': error_msg,
                                        'db_error': None,
                                        'end_wake_skipped': bool(end_wake_skipped),
                                    },
                                    op='finalize_tick',
                                    timeout=fin_rem,
                                )
                                _adapter_validate_finalize_tick(
                                    resp,
                                    expect_tick_update=True,
                                    expected_tick_id=tick_id,
                                    proposed_status=status,
                                    proposed_exit_code=exit_code,
                                )
                            except CoreAdapterError as adapter_error:
                                if _is_finalize_budget_timeout(adapter_error):
                                    connection.execute(
                                        'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                                        (finished_iso, status, len(all_failed), unnotified, checks_deferred_val, tick_id),
                                    )
                                else:
                                    adapter_failed = True
                                    result_status = 'failed'
                                    result_exit_code = 1
                                    result_error = f'{error_msg}; {adapter_error}' if error_msg is not None else str(adapter_error)
                                    print(f'error: failed to finalize check tick {tick_id} via core adapter: {adapter_error}', file=sys.stderr)
                                    connection.execute(
                                        'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                                        (finished_iso, 'failed', len(all_failed), unnotified, checks_deferred_val, tick_id),
                                    )
                            else:
                                tu = resp['tick_update']
                                connection.execute(
                                    'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                                    (tu['finished_at'], tu['status'], tu['wake_failed'], tu['unnotified_tasks'], tu['checks_deferred'], tick_id),
                                )
                                pending_resp = resp
                except sqlite3.Error as db_error:
                    print(f'error: failed to finalize check tick {tick_id}: {db_error}', file=sys.stderr)
                    if not adapter_failed:
                        fin_rem = _finalize_rem_sec()
                        if fin_rem <= 0:
                            _apply_local_db_error_fallback(db_error)
                        else:
                            try:
                                resp = _invoke_core_adapter(
                                    {
                                        'op': 'finalize_tick',
                                        'tick_id': tick_id,
                                        'proposed_status': status,
                                        'proposed_exit_code': exit_code,
                                        'started_at': tick_started_iso,
                                        'finished_at': finished_iso,
                                        'checks_deferred': checks_deferred_val,
                                        'wake_failed': len(all_failed),
                                        'unnotified_tasks': unnotified,
                                        'elapsed_sec': max(0.0, mono_fn() - mono_start),
                                        'error_msg': error_msg,
                                        'db_error': str(db_error),
                                        'end_wake_skipped': bool(end_wake_skipped),
                                    },
                                    op='finalize_tick',
                                    timeout=fin_rem,
                                )
                                _adapter_validate_finalize_tick(
                                    resp,
                                    expect_tick_update=False,
                                    expected_tick_id=tick_id,
                                    proposed_status=status,
                                    proposed_exit_code=exit_code,
                                )
                                result_body = resp['result_body']
                                result_status = result_body['status']
                                result_exit_code = int(resp['exit_code'])
                                result_error = result_body.get('error')
                                end_wake_truncated = bool(resp['end_wake_truncated'])
                                otel_status = resp['otel']['status']
                                otel_duration = float(resp['otel']['duration_sec'])
                            except CoreAdapterError as adapter_error:
                                if _is_finalize_budget_timeout(adapter_error):
                                    _apply_local_db_error_fallback(db_error)
                                else:
                                    print(f'error: failed to finalize check tick {tick_id} via core adapter: {adapter_error}', file=sys.stderr)
                                    result_status = 'failed'
                                    result_exit_code = 1
                                    result_error = f'{error_msg}; {db_error}; {adapter_error}' if error_msg is not None else f'{db_error}; {adapter_error}'
                    else:
                        if result_status != 'config_error':
                            result_status = 'failed'
                            result_exit_code = 1
                        result_error = f'{result_error}; {db_error}' if result_error is not None else str(db_error)
                else:
                    if pending_resp is not None:
                        result_body = pending_resp['result_body']
                        result_status = result_body['status']
                        result_exit_code = int(pending_resp['exit_code'])
                        result_error = result_body.get('error')
                        end_wake_truncated = bool(pending_resp['end_wake_truncated'])
                        otel_status = pending_resp['otel']['status']
                        otel_duration = float(pending_resp['otel']['duration_sec'])
            else:
                try:
                    with _check_db(db_path, busy_timeout_ms=finalize_busy_ms) as connection:
                        connection.execute('BEGIN IMMEDIATE')
                        unnotified = connection.execute('SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1').fetchone()[0]
                        connection.execute(
                            'UPDATE check_ticks SET finished_at=?, status=?, wake_failed=?, unnotified_tasks=?, checks_deferred=? WHERE id=?',
                            (finished_iso, status, len(all_failed), unnotified, checks_deferred_val, tick_id),
                        )
                except sqlite3.Error as db_error:
                    print(f'error: failed to finalize check tick {tick_id}: {db_error}', file=sys.stderr)
                    _apply_local_db_error_fallback(db_error)

            if result_body is None:
                if end_wake_skipped and (unnotified is None or unnotified > 0):
                    end_wake_truncated = True
                result_body = {
                    'tick_id': tick_id, 'status': result_status, 'started_at': tick_started_iso,
                    'finished_at': finished_iso, 'wake_failed': len(all_failed),
                    'unnotified_tasks': unnotified, 'checks_deferred': checks_deferred_val,
                }
                if result_error is not None:
                    result_body['error'] = result_error
                otel_status = result_status
                otel_duration = max(0.0, mono_fn() - mono_start)

            if end_wake_truncated:
                any_wake_truncated = True

            if all_failed or (wake_enabled and any_wake_truncated):
                if engine_cfg['c11'] == 'rust':
                    fmt_rem = _finalize_rem_sec()
                    if fmt_rem <= 0:
                        formatted_reasons = _format_wake_failure_reasons(wake_failure_reasons)
                    else:
                        try:
                            formatted_reasons = _format_wake_failure_reasons(wake_failure_reasons, engine='rust', timeout=fmt_rem)
                        except CoreAdapterError as adapter_error:
                            if _is_finalize_budget_timeout(adapter_error):
                                formatted_reasons = _format_wake_failure_reasons(wake_failure_reasons)
                            else:
                                combined_reasons = [*wake_failure_reasons, f'wake_format_reasons failed: {adapter_error}']
                                formatted_reasons = ' reasons=[' + '; '.join(_sanitize_wake_failure_reason(r) for r in combined_reasons) + ']'
                else:
                    formatted_reasons = _format_wake_failure_reasons(wake_failure_reasons)
                print(
                    f'warning: check tick wake issue (wake_failed={len(all_failed)}, truncated={any_wake_truncated}, unnotified={unnotified})'
                    f'{formatted_reasons}',
                    file=sys.stderr,
                )

            if otel.enabled:
                otel.record_counter('cue.tick.runs', 1, {'status': otel_status})
                otel.record_histogram('cue.tick.duration', otel_duration, {'status': otel_status}, unit='s')
            return result_body, result_exit_code

        # (3) tick 開始時 wake (config 検査より前に行う)
        try:
            start_wake_kwargs = {'engine': 'rust'} if engine_cfg['c11'] == 'rust' else {}
            start_failed, start_truncated, _ = run_wake_pass(
                db_path, now_iso_fn=now_iso_fn, mono_fn=mono_fn,
                run_inbox_bin=run_inbox_bin, wake_run_id=wake_run_id,
                pass_budget=wake_pass_budget, item_timeout=wake_item_timeout,
                deliver_fn=deliver_fn,
                busy_timeout_ms=commit_busy_timeout_ms,
                failed_ids_out=all_failed,
                delivery_enabled=wake_enabled,
                failure_reasons_out=wake_failure_reasons,
                **start_wake_kwargs,
            )
        except sqlite3.Error as db_error:
            any_wake_truncated = True
            print(f'error: failed during start wake pass for check tick {tick_id}: {db_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(db_error))
            return tick_result
        all_failed |= start_failed
        any_wake_truncated = start_truncated

        # (4) checkout 検査と TOML 読込・検証
        try:
            if not config_path:
                raise CheckConfigError('--config または CUE_CHECKS_CONFIG を指定してください')
            loaded_cfg = load_and_validate_checks_config(config_path, mono_fn=mono_fn)
            if len(loaded_cfg) == 4:
                _checkout_root, config_dir, checks_cfg, stagnation_cfg = loaded_cfg
            else:
                _checkout_root, config_dir, checks_cfg, stagnation_cfg, engine_cfg = loaded_cfg
        except CheckConfigError as error:
            # config_error: (5)〜(8) を飛ばし、(9) は必ず実行。軽量ローダの未検証 c12 は使わない。
            print(f'error: check tick config_error: {error}', file=sys.stderr)
            tick_result = _finalize_tick('config_error', 1, None, error_msg=str(error), c12_engine='python')
            return tick_result
        except CoreAdapterError as adapter_error:
            print(f'error: failed to validate checks config for check tick {tick_id}: {adapter_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(adapter_error), c12_engine='python')
            raise

        effective_reserve = (
            min(CHECK_FINALIZE_RESERVE_SEC, max(0.0, float(tick_budget) * 0.1))
            if finalize_reserve is None
            else max(0.0, float(finalize_reserve))
        )
        end_work_deadline = tick_deadline - effective_reserve

        # (5) checks テーブルの鏡同期 (DB 待ち時間は end_work_deadline までの残り作業時間で上限する)
        mirror_rem = end_work_deadline - mono_fn()
        if mirror_rem <= 0:
            tick_result = _finalize_tick('aborted', 0, None)
            return tick_result
        mirror_busy_ms = min(max(0, int(commit_busy_timeout_ms)), max(0, int(mirror_rem * 1000)))
        try:
            sync_kwargs = (
                {'engine': 'rust', 'deadline': end_work_deadline, 'mono_fn': mono_fn}
                if engine_cfg['c1'] == 'rust'
                else {}
            )
            sync_checks_mirror(
                db_path, checks_cfg, now_iso_fn(),
                busy_timeout_ms=mirror_busy_ms,
                **sync_kwargs,
            )
        except sqlite3.Error as db_error:
            print(f'error: failed to sync checks mirror for check tick {tick_id}: {db_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(db_error))
            return tick_result
        except CoreAdapterError as adapter_error:
            print(f'error: failed to sync checks mirror for check tick {tick_id}: {adapter_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(adapter_error))
            raise

        # (6) due な check の実行
        try:
            select_kwargs = (
                {'engine': 'rust', 'deadline': end_work_deadline, 'mono_fn': mono_fn}
                if engine_cfg['c2'] == 'rust'
                else {}
            )
            due_checks = select_due_checks(db_path, checks_cfg, tick_started_ts, **select_kwargs)
        except CoreAdapterError as adapter_error:
            print(f'error: failed to select due checks for check tick {tick_id}: {adapter_error}', file=sys.stderr)
            tick_result = _finalize_tick('failed', 1, None, error_msg=str(adapter_error))
            raise
        work_budget = max(0.0, end_work_deadline - mono_start)
        effective_commit_reserve = (
            min(CHECK_COMMIT_RESERVE_SEC, work_budget * 0.1)
            if commit_reserve is None
            else max(0.0, float(commit_reserve))
        )
        commit_start_deadline = end_work_deadline - effective_commit_reserve
        pre_commit_budget = max(0.0, commit_start_deadline - mono_start)
        max_cleanup_sec = max(0.0, float(kill_grace)) + CHECK_KILL_WAIT_SEC + CHECK_DRAIN_JOIN_SEC
        effective_cleanup_reserve = min(max_cleanup_sec, pre_commit_budget * 0.5)
        exec_deadline = commit_start_deadline - effective_cleanup_reserve
        checks_deferred = 0
        tick_status = 'ok'
        tick_exit_code = 0

        if (exec_deadline - mono_fn()) <= 0:
            # step (6) 開始時点で実行・cleanup・保存予算の残り時間 0 以下: 0 件実行、全件 checks_deferred、status=aborted
            checks_deferred = len(due_checks)
            tick_status = 'aborted'
        else:
            for idx, chk in enumerate(due_checks):
                remaining = exec_deadline - mono_fn()
                if idx == 0:
                    if remaining <= 0:
                        checks_deferred += len(due_checks) - idx
                        tick_status = 'aborted'
                        break
                else:
                    if remaining < chk['timeout']:
                        checks_deferred += 1
                        continue

                actual_started_iso = now_iso_fn()
                launch_state = {'refused': False}
                cmd_mono_start = mono_fn() if otel.enabled else None
                exit_code, raw_stdout, raw_stderr, timed_out, aborted = run_check_command(
                    chk, config_dir, exec_deadline, db_path=db_path,
                    mono_fn=mono_fn, kill_grace=kill_grace,
                    cleanup_deadline=commit_start_deadline, launch_state=launch_state,
                )
                if aborted and launch_state['refused']:
                    # 起動直前ガードで未着手となった due check は step (6) 開始時・ループ前ガードと
                    # 同一規則 (issue-701-v9) で記録せず checks_deferred に計上する。
                    checks_deferred += len(due_checks) - idx
                    if idx == 0:
                        tick_status = 'aborted'
                    break
                cmd_duration = max(0.0, mono_fn() - cmd_mono_start) if otel.enabled else None
                finished_run_iso = now_iso_fn()
                try:
                    retry_kwargs = {}
                    if engine_cfg['c3'] != 'python':
                        retry_kwargs['c3_engine'] = engine_cfg['c3']
                    if engine_cfg['c4_c8'] != 'python':
                        retry_kwargs['c4_c8_engine'] = engine_cfg['c4_c8']
                    run_result = _commit_check_run_with_retry(
                        db_path, tick_id, chk, tick_started_iso, actual_started_iso, finished_run_iso,
                        exit_code=exit_code, raw_stdout=raw_stdout, raw_stderr=raw_stderr,
                        timed_out=timed_out, aborted=aborted,
                        retry_deadline=end_work_deadline, mono_fn=mono_fn,
                        busy_timeout_ms=commit_busy_timeout_ms,
                        **retry_kwargs,
                    )
                except sqlite3.Error as db_error:
                    if otel.enabled:
                        otel.record_histogram('cue.check.duration', cmd_duration, {'check': chk['name']}, unit='s')
                    print(f"error: failed to commit check run {chk['name']!r}: {db_error}", file=sys.stderr)
                    checks_deferred += len(due_checks) - idx - 1
                    tick_status = 'failed'
                    tick_exit_code = 1
                    break
                except CoreAdapterError as adapter_error:
                    if otel.enabled:
                        otel.record_histogram('cue.check.duration', cmd_duration, {'check': chk['name']}, unit='s')
                    print(f"error: failed to commit check run {chk['name']!r}: {adapter_error}", file=sys.stderr)
                    checks_deferred += len(due_checks) - idx - 1
                    tick_result = _finalize_tick('failed', 1, checks_deferred, error_msg=str(adapter_error))
                    raise

                if otel.enabled:
                    otel.record_counter('cue.check.runs', 1, {'check': chk['name'], 'outcome': run_result['outcome']})
                    otel.record_histogram('cue.check.duration', cmd_duration, {'check': chk['name']}, unit='s')
                    created_count = len(run_result.get('created_task_ids', ()))
                    if created_count > 0:
                        otel.record_counter('cue.tasks.created', created_count, {'kind': 'monitor', 'source': 'check'})

                if run_result['outcome'] == 'aborted':
                    checks_deferred += len(due_checks) - idx - 1
                    tick_status = 'aborted'
                    break

        # (6.5) check 由来 todo タスクの滞留検出 (step (6) が ok の残り予算内で行う)
        # 検出より先に終了時 wake の予算 (wake_pass_budget) を確保し、検出はその手前までに制限する。
        # 確保分しか残っていない tick では検出を次の tick に回す (候補は残るので通知は失われない)。
        stagnation_failed = None
        end_wake_reserve = max(0.0, float(wake_pass_budget))
        stagnation_deadline = end_work_deadline - end_wake_reserve
        if tick_status == 'ok':
            stagnation_rem = stagnation_deadline - mono_fn()
            if stagnation_rem > 0:
                stagnation_busy_ms = min(
                    max(0, int(commit_busy_timeout_ms)), max(0, int(stagnation_rem * 1000)),
                )
                try:
                    stag_kwargs = (
                        {'engine': 'rust', 'deadline': stagnation_deadline, 'mono_fn': mono_fn}
                        if engine_cfg['c10'] == 'rust'
                        else {}
                    )
                    stagnation_result = detect_task_stagnation(
                        db_path, tick_started_ts, stagnation_cfg,
                        busy_timeout_ms=stagnation_busy_ms,
                        **stag_kwargs,
                    )
                    if otel.enabled and isinstance(stagnation_result, dict) and stagnation_result.get('action') == 'created':
                        otel.record_counter('cue.tasks.created', 1, {'kind': 'monitor', 'source': 'stagnation'})
                except (sqlite3.Error, CoreAdapterError) as err:
                    # 任意の検出失敗で、確定済み check タスクの終了時 wake まで落とさない。
                    # 失敗は tick の最終 status に残す。
                    print(f'error: failed to detect task stagnation for check tick {tick_id}: {err}', file=sys.stderr)
                    stagnation_failed = str(err)

        # (7) tick 終了時 wake と (8) prune (step (6) が aborted / failed の場合は飛ばす。
        # end 側の任意作業は tick の残り budget (finalize 予約を除く) 内に制限する)
        end_wake_skipped_by_budget = False
        if tick_status == 'ok':
            remaining_for_end = max(0.0, end_work_deadline - mono_fn())
            if remaining_for_end > 0:
                end_wake_budget = min(wake_pass_budget, remaining_for_end)
                end_wake_kwargs = {'engine': 'rust'} if engine_cfg['c11'] == 'rust' else {}
                end_failed, end_truncated, _ = run_wake_pass(
                    db_path, now_iso_fn=now_iso_fn, mono_fn=mono_fn,
                    run_inbox_bin=run_inbox_bin, wake_run_id=wake_run_id,
                    skip_task_ids=start_failed,
                    pass_budget=end_wake_budget, item_timeout=wake_item_timeout,
                    deliver_fn=deliver_fn,
                    busy_timeout_ms=commit_busy_timeout_ms,
                    stop_on_db_contention=True,
                    delivery_enabled=wake_enabled,
                    failure_reasons_out=wake_failure_reasons,
                    **end_wake_kwargs,
                )
                all_failed |= end_failed
                any_wake_truncated = any_wake_truncated or end_truncated
            else:
                end_wake_skipped_by_budget = True

            if mono_fn() < end_work_deadline:
                cutoff_iso = _iso_utc(tick_started_ts - CHECK_RETENTION_DAYS * 86400)
                try:
                    prune_kwargs = {'engine': 'rust'} if engine_cfg['c12'] == 'rust' else {}
                    prune_check_history(
                        db_path, tick_id, cutoff_iso,
                        deadline=end_work_deadline, mono_fn=mono_fn,
                        **prune_kwargs,
                    )
                except CoreAdapterError as adapter_error:
                    print(f'error: failed to prune check history for check tick {tick_id}: {adapter_error}', file=sys.stderr)
                    tick_result = _finalize_tick('failed', 1, checks_deferred, end_wake_skipped=end_wake_skipped_by_budget, error_msg=str(adapter_error))
                    raise

        if stagnation_failed is not None and tick_status == 'ok':
            tick_status = 'failed'
            tick_exit_code = 1

        # (9) check_ticks を最終 status に UPDATE (DB 待ちも公称 tick_deadline 内に制限)
        tick_result = _finalize_tick(
            tick_status, tick_exit_code, checks_deferred,
            end_wake_skipped=end_wake_skipped_by_budget,
            error_msg=stagnation_failed if stagnation_failed is not None and tick_status == 'failed' else None,
        )
        return tick_result
    finally:
        with suppress(OSError):
            os.close(lock_fd)
        if tick_result is not None:
            if otel.enabled:
                _record_cue_task_gauges(otel, db_path, now_fn=wall_now_fn)
            otel.flush()


CUE_GAUGE_REQUIRED_TABLES = ('tasks', 'check_tasks', 'check_runs')


def _cue_age_from_epoch(value, now_epoch):
    """Return whole seconds since a Unix epoch timestamp, or None when missing."""
    if value is None:
        return None
    return max(0, now_epoch - int(value))


def _collect_cue_check_bucket(connection, sql, check_names):
    """Run a per-check (check_name, count, oldest_epoch) query and zero-fill known checks."""
    counts = {check_name: 0 for check_name in check_names}
    oldest_epochs = {}
    for check_name, count, oldest in connection.execute(sql):
        counts[check_name] = int(count)
        oldest_epochs[check_name] = oldest
        check_names.add(check_name)
    for check_name in check_names:
        counts.setdefault(check_name, 0)
    return counts, oldest_epochs


def _collect_cue_task_gauges(connection, now_epoch):
    """Aggregate Cue task backlog gauges read-only, matching homelab cue_collector.py."""
    tasks = {
        (check_name, lane): int(count)
        for check_name, lane, count in connection.execute(
            """
            SELECT COALESCE(ct.check_name, 'none') AS check_name, t.lane, COUNT(*)
            FROM tasks AS t
            LEFT JOIN check_tasks AS ct ON ct.task_id = t.id
            GROUP BY COALESCE(ct.check_name, 'none'), t.lane
            """
        )
    }

    # Include every check known from check_tasks, check_runs, or tasks (including 'none')
    # so quiet checks emit 0 series instead of vanishing.
    check_names = {
        row[0] for row in connection.execute('SELECT DISTINCT check_name FROM check_tasks')
    }
    check_names.update(
        row[0] for row in connection.execute('SELECT DISTINCT check_name FROM check_runs')
    )
    check_names.update(check_name for check_name, _ in tasks)
    # Zero-fill missing (check, lane) pairs so Prometheus doesn't see stale lookback values via OTLP push.
    for check_name in check_names:
        for lane in LANES:
            tasks.setdefault((check_name, lane), 0)

    claimed, oldest_claim_epochs = _collect_cue_check_bucket(
        connection,
        """
        SELECT COALESCE(ct.check_name, 'none') AS check_name,
               COUNT(*),
               MIN(CASE WHEN t.claimed_at <> ''
                        THEN CAST(strftime('%s', t.claimed_at) AS INTEGER) END)
        FROM tasks AS t
        LEFT JOIN check_tasks AS ct ON ct.task_id = t.id
        WHERE t.lane = 'doing' AND t.claimed_by <> ''
        GROUP BY COALESCE(ct.check_name, 'none')
        """,
        check_names,
    )
    oldest_claim = {
        check_name: 0 if (age := _cue_age_from_epoch(oldest_claim_epochs.get(check_name), now_epoch)) is None else age
        for check_name in check_names
    }

    # Include every claimant ever seen in tasks (claimed_by <> '') so released/non-doing
    # claimants emit 0 instead of vanishing into Prometheus lookback staleness.
    claimed_by = {
        claimant: int(count)
        for claimant, count in connection.execute(
            """
            SELECT claimed_by, SUM(CASE WHEN lane = 'doing' THEN 1 ELSE 0 END)
            FROM tasks
            WHERE claimed_by <> ''
            GROUP BY claimed_by
            """
        )
    }

    unprocessed, oldest_unprocessed_epochs = _collect_cue_check_bucket(
        connection,
        """
        SELECT COALESCE(ct.check_name, 'none') AS check_name,
               COUNT(*),
               MIN(CAST(strftime('%s', t.updated_at) AS INTEGER))
        FROM tasks AS t
        LEFT JOIN check_tasks AS ct ON ct.task_id = t.id
        WHERE t.lane = 'todo' AND (t.result IS NULL OR t.result = '')
        GROUP BY COALESCE(ct.check_name, 'none')
        """,
        check_names,
    )
    oldest_unprocessed = {
        check_name: 0 if (age := _cue_age_from_epoch(oldest_unprocessed_epochs.get(check_name), now_epoch)) is None else age
        for check_name in check_names
    }

    todo, oldest_todo_epochs = _collect_cue_check_bucket(
        connection,
        """
        SELECT COALESCE(ct.check_name, 'none') AS check_name,
               COUNT(*),
               MIN(CAST(strftime('%s', t.created_at) AS INTEGER))
        FROM tasks AS t
        LEFT JOIN check_tasks AS ct ON ct.task_id = t.id
        WHERE t.lane = 'todo'
        GROUP BY COALESCE(ct.check_name, 'none')
        """,
        check_names,
    )
    valid_todo_epochs = [int(ep) for ep in oldest_todo_epochs.values() if ep is not None]
    oldest_todo_epoch = min(valid_todo_epochs) if valid_todo_epochs else None
    oldest_todo_age = _cue_age_from_epoch(oldest_todo_epoch, now_epoch)
    if oldest_todo_age is None:
        oldest_todo_age = 0

    unnotified = connection.execute(
        'SELECT COUNT(*) FROM check_tasks WHERE needs_wake = 1'
    ).fetchone()[0]

    last_run_age = {}
    for check_name, finished_epoch in connection.execute(
        """
        SELECT check_name, MAX(CAST(strftime('%s', finished_at) AS INTEGER))
        FROM check_runs
        GROUP BY check_name
        """
    ):
        age = _cue_age_from_epoch(finished_epoch, now_epoch)
        if age is not None:
            last_run_age[check_name] = age

    return {
        'tasks': tasks,
        'claimed': claimed,
        'claimed_by': claimed_by,
        'unprocessed': unprocessed,
        'todo': todo,
        'oldest_claim_age': oldest_claim,
        'oldest_unprocessed_age': oldest_unprocessed,
        'oldest_todo_age': oldest_todo_age,
        'check_tasks_unnotified': int(unnotified or 0),
        'check_last_run_age': last_run_age,
    }


def _record_cue_task_gauges(otel, db_path, *, now_fn=time.time):
    """Read-only でタスク滞留 gauge を集計し、OTel バッチに積む (観測失敗で tick を止めず、不正な 0 も送らない)。"""
    if not otel.enabled:
        return
    try:
        now_epoch = int(now_fn())
        with _check_readonly_db(db_path) as connection:
            if connection is None:
                return
            connection.execute('BEGIN')
            for table in CUE_GAUGE_REQUIRED_TABLES:
                if not _table_exists(connection, table):
                    return
            metrics = _collect_cue_task_gauges(connection, now_epoch)
    except Exception as error:
        _otel_warn(f'failed to collect Cue task gauges: {error!r}')
        return
    try:
        labeled_series = (
            ('cue_tasks', metrics['tasks'], ('check', 'lane')),
            ('cue_tasks_claimed', metrics['claimed'], ('check',)),
            ('cue_tasks_claimed_by', metrics['claimed_by'], ('claimed_by',)),
            ('cue_tasks_unprocessed', metrics['unprocessed'], ('check',)),
            ('cue_tasks_todo', metrics['todo'], ('check',)),
            ('cue_task_oldest_claim_age_seconds', metrics['oldest_claim_age'], ('check',)),
            ('cue_task_oldest_unprocessed_age_seconds', metrics['oldest_unprocessed_age'], ('check',)),
            ('cue_check_last_run_age_seconds', metrics['check_last_run_age'], ('check',)),
        )
        for name, mapping, label_names in labeled_series:
            for key, value in sorted(mapping.items()):
                label_values = key if isinstance(key, tuple) else (key,)
                otel.record_gauge(name, value, dict(zip(label_names, label_values)))
        otel.record_gauge('cue_task_oldest_todo_age_seconds', metrics['oldest_todo_age'])
        otel.record_gauge('cue_check_tasks_unnotified', metrics['check_tasks_unnotified'])
    except Exception as error:
        _otel_warn(f'failed to record Cue task gauges: {error!r}')


@contextmanager
def _check_readonly_db(db_path):
    """読み取り専用の接続。WAL 切替・DDL・DB 新規作成を行わない。"""
    target = _resolve_check_db_path(db_path)
    try:
        target.stat()
    except (FileNotFoundError, NotADirectoryError):
        yield None
        return
    connection = sqlite3.connect(target.as_uri() + '?mode=ro', timeout=5.0, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        with suppress(sqlite3.Error):
            connection.rollback()
        connection.close()


def _table_exists(connection, name):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def check_event_keys(db_path, check_name, keys, *, engine='python'):
    _validate_core_engine_arg(engine)
    if engine == 'rust':
        raw_keys = list(keys)
        unique_keys = list(dict.fromkeys(raw_keys))
        with _check_readonly_db(db_path) as connection:
            if connection is None:
                check_tasks = None
            else:
                connection.execute('BEGIN')
                if not _table_exists(connection, 'check_tasks'):
                    check_tasks = None
                elif not unique_keys:
                    check_tasks = []
                else:
                    matched_keys = []
                    for start in range(0, len(unique_keys), 500):
                        chunk = unique_keys[start:start + 500]
                        marks = ','.join('?' * len(chunk))
                        matched_keys.extend(
                            row['dedup_key']
                            for row in connection.execute(
                                f'''SELECT DISTINCT dedup_key
                                    FROM check_tasks
                                    WHERE check_name=? AND kind='event' AND dedup_key IN ({marks})''',
                                (check_name, *chunk),
                            )
                        )
                    check_tasks = [
                        {'check_name': check_name, 'kind': 'event', 'dedup_key': dk}
                        for dk in matched_keys
                    ]
        resp = _invoke_core_adapter(
            {
                'op': 'check_event_keys',
                'check_name': check_name,
                'keys': raw_keys,
                'check_tasks': check_tasks,
            },
            op='check_event_keys',
        )
        _adapter_require_bool(resp.get('table_present'), 'check_event_keys.table_present')
        out_keys = _adapter_require_list(resp.get('keys'), 'check_event_keys.keys')
        for idx, k in enumerate(out_keys):
            _adapter_require_str(k, f'check_event_keys.keys[{idx}]')
        return out_keys

    with _check_readonly_db(db_path) as connection:
        if connection is None:
            return []
        connection.execute('BEGIN')
        if not _table_exists(connection, 'check_tasks'):
            return []
        # 完了後も照合するため、起票時に確定した行をタスクの lane によらず読む。
        confirmed = []
        for key in dict.fromkeys(keys):
            row = connection.execute(
                "SELECT 1 FROM check_tasks WHERE check_name=? AND kind='event' AND dedup_key=? LIMIT 1",
                (check_name, key),
            ).fetchone()
            if row is not None:
                confirmed.append(key)
        return confirmed


def _latest_check_runs(connection):
    """check ごとの直近の実行 (check_runs の最大 id) を返す。Board の読み取り専用表示に使う。"""
    if not _table_exists(connection, 'check_runs'):
        return {}
    rows = connection.execute(
        '''SELECT check_name, started_at, finished_at, exit_code, outcome
           FROM check_runs
           WHERE id IN (SELECT MAX(id) FROM check_runs GROUP BY check_name)'''
    ).fetchall()
    return {
        row['check_name']: {
            'started_at': row['started_at'],
            'finished_at': row['finished_at'],
            'exit_code': row['exit_code'],
            'outcome': row['outcome'],
        }
        for row in rows
    }


CHECK_LIST_FIELDS = (
    'name', 'enabled', 'interval', 'command', 'skill', 'timeout', 'fault_threshold',
)


def check_list_data(db_path, *, include_diagnostics=False, engine='python'):
    """Board が表示する項目だけを返す。env などの内部 mirror 設定は公開しない。

    CLI の `check list` は include_diagnostics=True で故障回数も返し、故障の診断表示を保つ。
    HTTP API の既定の戻り値には含めない。
    """
    _validate_core_engine_arg(engine)
    if engine == 'rust':
        with _check_readonly_db(db_path) as connection:
            if connection is None:
                checks_rows = None
                run_rows = None
            else:
                connection.execute('BEGIN')
                if _table_exists(connection, 'checks'):
                    checks_rows = [
                        {
                            'name': row['name'],
                            'enabled': row['enabled'],
                            'interval': row['interval'],
                            'command': row['command'],
                            'skill': row['skill'],
                            'timeout': row['timeout'],
                            'fault_threshold': row['fault_threshold'],
                            'fault_count': row['fault_count'],
                            'toml_order': row['toml_order'],
                        }
                        for row in connection.execute(
                            'SELECT name, enabled, interval, command, skill, timeout, fault_threshold, fault_count, toml_order FROM checks'
                        )
                    ]
                else:
                    checks_rows = None
                if _table_exists(connection, 'check_runs'):
                    run_rows = [
                        {
                            'id': row['id'],
                            'check_name': row['check_name'],
                            'started_at': row['started_at'],
                            'finished_at': row['finished_at'],
                            'exit_code': row['exit_code'],
                            'outcome': row['outcome'],
                        }
                        for row in connection.execute(
                            '''SELECT id, check_name, started_at, finished_at, exit_code, outcome
                               FROM check_runs
                               WHERE id IN (SELECT MAX(id) FROM check_runs GROUP BY check_name)'''
                        )
                    ]
                else:
                    run_rows = None
        resp = _invoke_core_adapter(
            {
                'op': 'check_list_data',
                'include_diagnostics': bool(include_diagnostics),
                'checks': checks_rows,
                'check_runs': run_rows,
            },
            op='check_list_data',
        )
        _adapter_require_bool(_adapter_require_key(resp, 'table_present', 'check_list_data'), 'check_list_data.table_present')
        checks_out = _adapter_require_list(_adapter_require_key(resp, 'checks', 'check_list_data'), 'check_list_data.checks')
        for idx, item in enumerate(checks_out):
            ctx = f'check_list_data.checks[{idx}]'
            _adapter_require_dict(item, ctx)
            _adapter_require_str(_adapter_require_key(item, 'name', ctx), f'{ctx}.name')
            _adapter_require_bool(_adapter_require_key(item, 'enabled', ctx), f'{ctx}.enabled')
            _adapter_require_num(_adapter_require_key(item, 'interval', ctx), f'{ctx}.interval', exclusive_min=0.0)
            _adapter_require_str(_adapter_require_key(item, 'command', ctx), f'{ctx}.command')
            _adapter_require_str(_adapter_require_key(item, 'skill', ctx), f'{ctx}.skill')
            _adapter_require_num(_adapter_require_key(item, 'timeout', ctx), f'{ctx}.timeout', exclusive_min=0.0)
            _adapter_require_int(_adapter_require_key(item, 'fault_threshold', ctx), f'{ctx}.fault_threshold', min_value=1, max_value=SQLITE_INT64_MAX)
            last_run = _adapter_require_key(item, 'last_run', ctx)
            if last_run is not None:
                lr_ctx = f'{ctx}.last_run'
                _adapter_require_dict(last_run, lr_ctx)
                _adapter_require_str(_adapter_require_key(last_run, 'started_at', lr_ctx), f'{lr_ctx}.started_at')
                _adapter_require_str(_adapter_require_key(last_run, 'finished_at', lr_ctx), f'{lr_ctx}.finished_at')
                lr_ec = _adapter_require_key(last_run, 'exit_code', lr_ctx)
                if lr_ec is not None:
                    _adapter_require_int(lr_ec, f'{lr_ctx}.exit_code', min_value=SQLITE_INT64_MIN, max_value=SQLITE_INT64_MAX)
                _adapter_require_str(_adapter_require_key(last_run, 'outcome', lr_ctx), f'{lr_ctx}.outcome')
            if include_diagnostics:
                _adapter_require_int(_adapter_require_key(item, 'fault_count', ctx), f'{ctx}.fault_count', min_value=0, max_value=SQLITE_INT64_MAX)
            elif 'fault_count' in item:
                raise CoreAdapterError(f'{ctx}: unexpected fault_count when include_diagnostics=false')
        return {'checks': checks_out}

    with _check_readonly_db(db_path) as connection:
        if connection is None:
            return {'checks': []}
        connection.execute('BEGIN')
        if not _table_exists(connection, 'checks'):
            return {'checks': []}
        latest_runs = _latest_check_runs(connection)
        rows = connection.execute(
            'SELECT name, enabled, interval, command, skill, timeout, fault_threshold, fault_count '
            'FROM checks ORDER BY enabled DESC, toml_order ASC, name ASC'
        ).fetchall()
        items = []
        for row in rows:
            item = {key: row[key] for key in CHECK_LIST_FIELDS}
            item['enabled'] = bool(item['enabled'])
            item['last_run'] = latest_runs.get(item['name'])
            if include_diagnostics:
                item['fault_count'] = row['fault_count']
            items.append(item)
        return {'checks': items}


def format_check_list(data):
    checks = data['checks']
    if not checks:
        return '登録されている check はありません'
    lines = []
    for item in checks:
        state = 'enabled' if item['enabled'] else 'disabled'
        last_run = item['last_run'] or {}
        outcome = last_run.get('outcome') or '-'
        started = last_run.get('started_at') or '-'
        # CLI は診断用に故障回数も表示する。HTTP API 向けの data はここを通らない。
        if 'fault_count' in item:
            faults = f" faults={item['fault_count']}/{item['fault_threshold']}"
        else:
            faults = f" fault_threshold={item['fault_threshold']}"
        lines.append(
            f"- {item['name']} [{state}] interval={item['interval']}s timeout={item['timeout']}s "
            f"skill={item['skill']} last={outcome} ({started}){faults}"
        )
    return '\n'.join(lines)


def check_status_data(db_path, *, limit=20, now_fn=None, engine='python'):
    _validate_core_engine_arg(engine)
    env_now = _parse_check_now_env() if now_fn is None else None
    now_ts = float(now_fn()) if now_fn is not None else (env_now if env_now is not None else time.time())
    if engine == 'rust':
        try:
            cutoff_24h = _iso_utc(now_ts - 86400)
        except (ValueError, OverflowError, OSError):
            cutoff_24h = None
        with _check_readonly_db(db_path) as connection:
            if connection is None:
                check_ticks = None
                tick_summary = None
                unnotified_tasks = None
                check_runs = None
                checks_rows = None
            else:
                connection.execute('BEGIN')
                if _table_exists(connection, 'check_ticks'):
                    effective_limit = max(1, int(limit))
                    tick_columns = {row['name'] for row in connection.execute('PRAGMA table_info(check_ticks)')}
                    wake_disabled_col = 'wake_disabled' if 'wake_disabled' in tick_columns else '0 AS wake_disabled'
                    check_ticks = [
                        {
                            'id': row['id'],
                            'started_at': row['started_at'],
                            'finished_at': row['finished_at'],
                            'status': row['status'],
                            'wake_failed': row['wake_failed'],
                            'unnotified_tasks': row['unnotified_tasks'],
                            'checks_deferred': row['checks_deferred'],
                            'wake_disabled': row['wake_disabled'],
                        }
                        for row in connection.execute(
                            f'SELECT id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, {wake_disabled_col} FROM check_ticks ORDER BY id DESC LIMIT ?',
                            (effective_limit,),
                        )
                    ]
                    if cutoff_24h is not None:
                        ok_row = connection.execute(
                            "SELECT COALESCE(finished_at, started_at) AS ts FROM check_ticks WHERE status='ok' ORDER BY id DESC LIMIT 1"
                        ).fetchone()
                        latest_holder = connection.execute(
                            "SELECT id, status FROM check_ticks WHERE status != 'skipped' ORDER BY id DESC LIMIT 1"
                        ).fetchone()
                        if latest_holder is not None:
                            running_leftover = connection.execute(
                                "SELECT COUNT(*) FROM check_ticks WHERE status='running' AND id < ?",
                                (latest_holder['id'],),
                            ).fetchone()[0]
                            running_in_progress = 1 if latest_holder['status'] == 'running' else 0
                        else:
                            running_leftover = 0
                            running_in_progress = 0
                        completed_row = connection.execute(
                            "SELECT wake_failed FROM check_ticks WHERE status IN ('ok', 'aborted', 'config_error', 'failed') ORDER BY id DESC LIMIT 1"
                        ).fetchone()
                        def_row = connection.execute(
                            '''SELECT COALESCE(SUM(checks_deferred), 0) AS total,
                                      SUM(CASE WHEN checks_deferred > 0 THEN 1 ELSE 0 END) AS ticks
                               FROM check_ticks
                               WHERE started_at >= ? AND checks_deferred IS NOT NULL''',
                            (cutoff_24h,),
                        ).fetchone()
                        tick_summary = {
                            'last_ok_tick_at': ok_row['ts'] if ok_row else None,
                            'running_leftover_count': int(running_leftover),
                            'running_in_progress_count': int(running_in_progress),
                            'last_completed_wake_failed': int(completed_row['wake_failed']) if completed_row else None,
                            'checks_deferred_24h': {
                                'total': int(def_row['total'] or 0),
                                'ticks': int(def_row['ticks'] or 0),
                            },
                        }
                    else:
                        tick_summary = None
                else:
                    check_ticks = None
                    tick_summary = None
                if _table_exists(connection, 'check_tasks'):
                    unnotified_tasks = connection.execute(
                        'SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1'
                    ).fetchone()[0]
                else:
                    unnotified_tasks = None
                if _table_exists(connection, 'check_runs'):
                    if cutoff_24h is not None:
                        run_cursor = connection.execute(
                            'SELECT started_at, events_deferred FROM check_runs WHERE started_at >= ?',
                            (cutoff_24h,),
                        )
                    else:
                        run_cursor = connection.execute('SELECT started_at, events_deferred FROM check_runs')
                    check_runs = [
                        {
                            'started_at': row['started_at'],
                            'events_deferred': row['events_deferred'],
                        }
                        for row in run_cursor
                    ]
                else:
                    check_runs = None
                if _table_exists(connection, 'checks'):
                    checks_rows = [
                        {
                            'name': row['name'],
                            'enabled': row['enabled'],
                            'interval': row['interval'],
                            'last_started': row['last_started'],
                            'last_actual_started_at': row['last_actual_started_at'],
                            'last_outcome': row['last_outcome'],
                        }
                        for row in connection.execute(
                            'SELECT name, enabled, interval, last_started, last_actual_started_at, last_outcome FROM checks'
                        )
                    ]
                else:
                    checks_rows = None
        status_payload = {
            'op': 'check_status_data',
            'now_ts': now_ts,
            'limit': int(limit),
            'check_ticks': check_ticks,
            'unnotified_tasks': unnotified_tasks,
            'check_runs': check_runs,
            'checks': checks_rows,
        }
        if tick_summary is not None:
            status_payload['tick_summary'] = tick_summary
        resp = _invoke_core_adapter(
            status_payload,
            op='check_status_data',
        )
        if tick_summary is not None:
            applied = _adapter_require_bool(
                _adapter_require_key(resp, 'tick_summary_applied', 'check_status_data'),
                'check_status_data.tick_summary_applied',
            )
            if applied is not True:
                raise CoreAdapterError('check_status_data.tick_summary_applied: expected true when tick_summary is sent')
        elif 'tick_summary_applied' in resp:
            applied = _adapter_require_bool(
                resp['tick_summary_applied'],
                'check_status_data.tick_summary_applied',
            )
            if applied is not False:
                raise CoreAdapterError('check_status_data.tick_summary_applied: unexpected true without tick_summary')
        last_ok_tick_at = _adapter_require_key(resp, 'last_ok_tick_at', 'check_status_data')
        if last_ok_tick_at is not None:
            _adapter_require_str(last_ok_tick_at, 'check_status_data.last_ok_tick_at')
        recent_ticks = _adapter_require_list(
            _adapter_require_key(resp, 'recent_ticks', 'check_status_data'),
            'check_status_data.recent_ticks',
        )
        for idx, tick in enumerate(recent_ticks):
            t_ctx = f'check_status_data.recent_ticks[{idx}]'
            _adapter_require_dict(tick, t_ctx)
            _adapter_require_int(_adapter_require_key(tick, 'id', t_ctx), f'{t_ctx}.id', min_value=SQLITE_INT64_MIN, max_value=SQLITE_INT64_MAX)
            _adapter_require_str(_adapter_require_key(tick, 'started_at', t_ctx), f'{t_ctx}.started_at')
            fin_at = _adapter_require_key(tick, 'finished_at', t_ctx)
            if fin_at is not None:
                _adapter_require_str(fin_at, f'{t_ctx}.finished_at')
            t_status = _adapter_require_str(_adapter_require_key(tick, 'status', t_ctx), f'{t_ctx}.status')
            if t_status not in ('running', 'skipped', 'ok', 'aborted', 'config_error', 'failed'):
                raise CoreAdapterError(f'{t_ctx}.status: invalid {t_status!r}')
            _adapter_require_int(_adapter_require_key(tick, 'wake_failed', t_ctx), f'{t_ctx}.wake_failed', min_value=0, max_value=SQLITE_INT64_MAX)
            _adapter_require_int(_adapter_require_key(tick, 'unnotified_tasks', t_ctx), f'{t_ctx}.unnotified_tasks', min_value=0, max_value=SQLITE_INT64_MAX)
            t_deferred = _adapter_require_key(tick, 'checks_deferred', t_ctx)
            if t_deferred is not None:
                _adapter_require_int(t_deferred, f'{t_ctx}.checks_deferred', min_value=0, max_value=SQLITE_INT64_MAX)
            t_wd = _adapter_require_int(_adapter_require_key(tick, 'wake_disabled', t_ctx), f'{t_ctx}.wake_disabled', min_value=0, max_value=1)
            if t_wd not in (0, 1):
                raise CoreAdapterError(f'{t_ctx}.wake_disabled: expected 0 or 1, got {t_wd!r}')
        running_leftover = _adapter_require_int(
            _adapter_require_key(resp, 'running_leftover_count', 'check_status_data'),
            'check_status_data.running_leftover_count',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        running_in_prog = _adapter_require_int(
            _adapter_require_key(resp, 'running_in_progress_count', 'check_status_data'),
            'check_status_data.running_in_progress_count',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        unnotified_out = _adapter_require_int(
            _adapter_require_key(resp, 'unnotified_tasks', 'check_status_data'),
            'check_status_data.unnotified_tasks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        last_comp_wf = _adapter_require_key(resp, 'last_completed_wake_failed', 'check_status_data')
        if last_comp_wf is not None:
            _adapter_require_int(last_comp_wf, 'check_status_data.last_completed_wake_failed', min_value=0, max_value=SQLITE_INT64_MAX)
        checks_def_24h = _adapter_require_dict(
            _adapter_require_key(resp, 'checks_deferred_24h', 'check_status_data'),
            'check_status_data.checks_deferred_24h',
        )
        _adapter_require_int(
            _adapter_require_key(checks_def_24h, 'total', 'check_status_data.checks_deferred_24h'),
            'check_status_data.checks_deferred_24h.total',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        _adapter_require_int(
            _adapter_require_key(checks_def_24h, 'ticks', 'check_status_data.checks_deferred_24h'),
            'check_status_data.checks_deferred_24h.ticks',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        events_def_24h = _adapter_require_int(
            _adapter_require_key(resp, 'events_deferred_24h', 'check_status_data'),
            'check_status_data.events_deferred_24h',
            min_value=0,
            max_value=SQLITE_INT64_MAX,
        )
        max_overdue_sec = _adapter_require_num(
            _adapter_require_key(resp, 'max_overdue_sec', 'check_status_data'),
            'check_status_data.max_overdue_sec',
            min_value=0.0,
        )
        max_overdue_check = _adapter_require_key(resp, 'max_overdue_check', 'check_status_data')
        if max_overdue_check is not None:
            _adapter_require_str(max_overdue_check, 'check_status_data.max_overdue_check')
        return {
            'last_ok_tick_at': last_ok_tick_at,
            'recent_ticks': recent_ticks,
            'running_leftover_count': running_leftover,
            'running_in_progress_count': running_in_prog,
            'unnotified_tasks': unnotified_out,
            'last_completed_wake_failed': last_comp_wf,
            'checks_deferred_24h': checks_def_24h,
            'events_deferred_24h': events_def_24h,
            'max_overdue_sec': max_overdue_sec,
            'max_overdue_check': max_overdue_check,
        }

    cutoff_24h = _iso_utc(now_ts - 86400)

    empty = {
        'last_ok_tick_at': None,
        'recent_ticks': [],
        'running_leftover_count': 0,
        'running_in_progress_count': 0,
        'unnotified_tasks': 0,
        'last_completed_wake_failed': None,
        'checks_deferred_24h': {'total': 0, 'ticks': 0},
        'events_deferred_24h': 0,
        'max_overdue_sec': 0.0,
        'max_overdue_check': None,
    }
    with _check_readonly_db(db_path) as connection:
        if connection is None:
            return empty
        # 最初の table probe の前に read transaction を開始し、全クエリを単一スナップショットから読む
        connection.execute('BEGIN')
        if _table_exists(connection, 'check_ticks'):
            ok_row = connection.execute(
                "SELECT COALESCE(finished_at, started_at) AS ts FROM check_ticks WHERE status='ok' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            empty['last_ok_tick_at'] = ok_row['ts'] if ok_row else None

            tick_columns = {row['name'] for row in connection.execute('PRAGMA table_info(check_ticks)')}
            wake_disabled_col = 'wake_disabled' if 'wake_disabled' in tick_columns else '0 AS wake_disabled'
            ticks = [
                dict(row)
                for row in connection.execute(
                    f'SELECT id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, {wake_disabled_col} FROM check_ticks ORDER BY id DESC LIMIT ?',
                    (max(1, int(limit)),),
                )
            ]
            ticks.reverse()
            empty['recent_ticks'] = ticks
            # flock で直列化された後続の非 skipped tick が存在する場合のみ、それ以前の running 行を異常終了の残留と確定できる。
            # 最新の非 skipped tick が running の場合は正常に実行中であり得るため異常終了と断定しない。
            latest_holder = connection.execute(
                "SELECT id, status FROM check_ticks WHERE status != 'skipped' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if latest_holder is not None:
                empty['running_leftover_count'] = connection.execute(
                    "SELECT COUNT(*) FROM check_ticks WHERE status='running' AND id < ?",
                    (latest_holder['id'],),
                ).fetchone()[0]
                empty['running_in_progress_count'] = 1 if latest_holder['status'] == 'running' else 0

            completed_row = connection.execute(
                "SELECT wake_failed FROM check_ticks WHERE status IN ('ok', 'aborted', 'config_error', 'failed') ORDER BY id DESC LIMIT 1"
            ).fetchone()
            empty['last_completed_wake_failed'] = completed_row['wake_failed'] if completed_row else None

            def_row = connection.execute(
                '''SELECT COALESCE(SUM(checks_deferred), 0) AS total,
                          SUM(CASE WHEN checks_deferred > 0 THEN 1 ELSE 0 END) AS ticks
                   FROM check_ticks
                   WHERE started_at >= ? AND checks_deferred IS NOT NULL''',
                (cutoff_24h,),
            ).fetchone()
            empty['checks_deferred_24h'] = {'total': int(def_row['total'] or 0), 'ticks': int(def_row['ticks'] or 0)}

        if _table_exists(connection, 'check_tasks'):
            empty['unnotified_tasks'] = connection.execute(
                'SELECT COUNT(*) FROM check_tasks WHERE needs_wake=1'
            ).fetchone()[0]

        if _table_exists(connection, 'check_runs'):
            ev_row = connection.execute(
                'SELECT COALESCE(SUM(events_deferred), 0) AS total FROM check_runs WHERE started_at >= ?',
                (cutoff_24h,),
            ).fetchone()
            empty['events_deferred_24h'] = int(ev_row['total'] or 0)

        if _table_exists(connection, 'checks'):
            max_overdue = 0.0
            max_name = None
            for row in connection.execute(
                'SELECT name, interval, last_started, last_actual_started_at, last_outcome FROM checks WHERE enabled=1'
            ):
                if row['last_started'] is None or row['last_actual_started_at'] is None or row['last_outcome'] is None:
                    continue
                base_iso = row['last_started'] if row['last_outcome'] in CHECK_SUCCESS_OUTCOMES else row['last_actual_started_at']
                overdue = (now_ts - _parse_iso_ts(base_iso)) - float(row['interval'])
                if overdue > max_overdue:
                    max_overdue = overdue
                    max_name = row['name']
            empty['max_overdue_sec'] = round(max_overdue, 3)
            empty['max_overdue_check'] = max_name

    return empty


def format_check_status(data):
    lines = [
        f"last_ok_tick_at: {data['last_ok_tick_at'] or 'none'}",
        f"unnotified_tasks: {data['unnotified_tasks']}",
        f"last_completed_wake_failed: {data['last_completed_wake_failed'] if data['last_completed_wake_failed'] is not None else 'none'}",
        f"checks_deferred_24h: total={data['checks_deferred_24h']['total']} ticks={data['checks_deferred_24h']['ticks']}",
        f"events_deferred_24h: {data['events_deferred_24h']}",
        f"max_overdue: {data['max_overdue_sec']}s" + (f" ({data['max_overdue_check']})" if data['max_overdue_check'] else ''),
    ]
    if data['running_leftover_count'] > 0:
        lines.append(f"WARNING: running 残留 tick が {data['running_leftover_count']} 件あります (異常終了の痕跡)")
    if data.get('running_in_progress_count', 0) > 0:
        lines.append('running_in_progress: 1 (最新 tick が status=running です。実行中の可能性があります)')
    if data['recent_ticks']:
        lines.append('recent_ticks:')
        for tick in data['recent_ticks']:
            deferred = '-' if tick['checks_deferred'] is None else str(tick['checks_deferred'])
            lines.append(
                f"  #{tick['id']} {tick['started_at']} status={tick['status']} "
                f"wake_failed={tick['wake_failed']} unnotified={tick['unnotified_tasks']} deferred={deferred}"
            )
    else:
        lines.append('recent_ticks: (none)')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Local decision inbox')
    parser.add_argument('--db', type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve')
    serve.add_argument('--port', type=int, default=4317)
    serve.add_argument('--demo', action='store_true')
    serve.add_argument('--files-root', action='append', help='判断の files を読める場所。繰り返し指定できる (既定は CUE_FILES_ROOT を : で区切ったもの、無ければ FILES_ROOTS)')
    epilog_format = argparse.RawDescriptionHelpFormatter
    add = commands.add_parser('add', help='判断を登録する', formatter_class=epilog_format, epilog=add_help())
    add.add_argument('--file', type=Path, required=True, help='登録する判断の JSON ファイル')
    listing = commands.add_parser('list', help='判断の一覧を JSON で出す', formatter_class=epilog_format, epilog='出力は JSON の object で、配列ではない: {"decisions": [判断, ...], "demo": false}。jq なら .decisions[]\n判断は登録時の項目に id, created_at, answer (未回答は null), revision, withdrawn (取り下げ済みでなければ null) などが付く')
    listing.add_argument('--include-withdrawn', action='store_true')
    update = commands.add_parser('update', help='未回答の判断の内容を差し替える')
    update.add_argument('--id', required=True)
    update.add_argument('--note', required=True)
    update.add_argument('--file', type=Path, required=True, help='変更する項目だけの JSON オブジェクト')
    withdraw = commands.add_parser('withdraw', help='未回答の判断を取り下げる')
    withdraw.add_argument('--id', required=True)
    withdraw.add_argument('--note', required=True)
    watch = commands.add_parser('watch', help='処理可能な回答の ID を JSONL で通知する')
    watch.add_argument('--interval', type=positive_seconds, default=2)
    watch.add_argument('--timeout', type=positive_seconds, default=1740)
    watch.add_argument('--key-prefix')
    tui = commands.add_parser('tui', help='判断を端末で確認して回答する')
    tui.add_argument('--web-url', default=os.environ.get('CUE_WEB_URL') or None)
    tui.add_argument('--files-root', action='append', help='serve と同じ')
    claim = commands.add_parser('claim')
    claim.add_argument('--worker', required=True)
    claim.add_argument('--lease-seconds', type=int, default=300)
    claim.add_argument('--key-prefix')
    claim.add_argument('--token-file', help='token を stdout に出さずファイルへ保存する。auto は claims_dir に claim ごとの新しいファイルを作る')
    claims = commands.add_parser('claims', help='claims_dir の token ファイルを列挙する (token の値は出さない)')
    claims.add_argument('--id')
    commands.add_parser('hooks', help='pre-add の実行パスを JSON で出す')
    complete = commands.add_parser('complete')
    complete.add_argument('--id', required=True)
    undo = commands.add_parser('undo')
    undo.add_argument('--id', required=True)
    undo.add_argument('--decided-at', required=True)
    report = commands.add_parser('report')
    report.add_argument('--id', required=True)
    report.add_argument('--status', choices=('blocked', 'failed'), required=True)
    report.add_argument('--reason', required=True)
    report.add_argument('--next-step', required=True)
    retry = commands.add_parser('retry')
    retry.add_argument('--id', required=True)
    retry.add_argument('--decided-at', required=True)
    retry.add_argument('--reported-at', required=True)
    close = commands.add_parser('close', help='停止した判断を完了扱いで閉じる')
    close.add_argument('--id', required=True)
    close.add_argument('--decided-at', required=True)
    close.add_argument('--reported-at', required=True)
    renew = commands.add_parser('renew')
    renew.add_argument('--id', required=True)
    renew.add_argument('--lease-seconds', type=int, default=300)
    backup = commands.add_parser('backup')
    backup.add_argument('--output', type=Path, required=True)
    task = commands.add_parser('task', help='依頼の進み具合を管理する')
    task_commands = task.add_subparsers(dest='task_command', required=True)
    for name in ('add', 'move', 'reconcile-lane', 'update', 'delete', 'list', 'claim', 'release', 'stale'):
        # move と add の --lane は Store が断る。error の文を出すため parser には残す (help には出さない)
        sub = task_commands.add_parser(
            name,
            formatter_class=epilog_format,
            help={'claim': 'todo の task を doing にして claimed_by / claimed_at を記録する (競合したら失敗)',
                  'release': 'doing の claim を解放して todo に戻す',
                  'stale': 'doing のまま claimed_at から指定秒数経過した task を引く (回収は消費側)'}.get(name, RECONCILE_HELP if name == 'reconcile-lane' else None),
            description=RECONCILE_HELP if name == 'reconcile-lane' else None,
            epilog='既定は lane ごとの文字の一覧。--json は {"lanes": [{"id": "lane 名", "label": "表示名", "tasks": [task, ...]}, ...]} (lane は ' + ' / '.join(LANES) + ' の順)' if name in ('list', 'stale') else None,
        )
        if name not in ('list', 'stale'):
            sub.add_argument('--id', required=True)
        if name == 'add':
            sub.add_argument('--title', required=True)
        if name == 'update':
            sub.add_argument('--title')
        if name in ('add', 'update'):
            for option in ('request', 'pane', 'run', 'result', 'remaining', 'decision'):
                sub.add_argument('--' + option)
            # choices にせず Store の検査に任せる (error は JSON で exit 1)
            sub.add_argument('--kind', help='種類 (add では必須): ' + ' / '.join(TASK_KINDS) + ' (判断 / 監視 / 調査 / 実装)')
            sub.add_argument('--done-when', help='完了の条件 (add では必須。1〜1000 字)')
        if name in ('add', 'move', 'reconcile-lane'):
            sub.add_argument('--lane', required=name == 'reconcile-lane', help=None if name == 'reconcile-lane' else argparse.SUPPRESS)
        if name == 'reconcile-lane':
            sub.add_argument('--from', dest='expect', help='書く前の lane。今の lane が違えば何も書かず exit 3 (競合)。省くと lane を確かめずに書く')
            sub.add_argument('--machine', default='', help='機械の欄。停止の疑い (機械判定の日付) や Cue 回答済みの印。省くと空にする')
            sub.add_argument('--pane', help='更新する pane。--from / --from-pane / --from-machine が必要。空文字で解除')
            for key in ('pane', 'machine', 'run', 'request', 'kind'):
                scope_help = '。--from-run / --from-request / --from-kind は一緒に指定' if key in ('run', 'request', 'kind') else ''
                sub.add_argument('--from-' + key, dest='expect_' + key, help=f'書く前の {key}。空文字も比較する{scope_help}')
            snapshot_help = '。--from-remaining / --from-decision-id / --from-updated-at は一緒に指定'
            sub.add_argument('--from-remaining', dest='expect_remaining', help='書く前の remaining。空文字も比較する' + snapshot_help)
            sub.add_argument('--from-decision-id', dest='expect_decision_id', help='書く前の decision_id。空文字は関連付けなし' + snapshot_help)
            sub.add_argument('--from-updated-at', dest='expect_updated_at', help='書く前の updated_at' + snapshot_help)
        if name == 'claim':
            sub.add_argument('--worker', '--by', dest='worker', required=True, help='claim する worker。claimed_by に記録する')
        if name == 'release':
            sub.add_argument('--worker', '--by', dest='worker', help='claim した worker。指定すると claimed_by と照合する')
        if name == 'list':
            sub.add_argument('--lane')
            sub.add_argument('--stale-seconds', '--stale', '--older-than', dest='stale_seconds', type=int, help='lane doing のうち claimed_at から指定秒数経過した task だけを出す')
            sub.add_argument('--json', action='store_true')
        if name == 'stale':
            sub.add_argument('--seconds', '--older-than', dest='seconds', type=int, required=True, help='claimed_at から経過した秒数 (0 以上)')
            sub.add_argument('--json', action='store_true')
    run = commands.add_parser('run', help='agent の実行 (run) と pane の対応を記録する')
    run_commands = run.add_subparsers(dest='run_command', required=True)
    for name in ('open', 'close', 'show'):
        sub = run_commands.add_parser(name, help={'open': 'run を開く。同じ run_id と role の開いた行があれば断る', 'close': 'run を閉じて closed_at を入れる', 'show': 'run_id か pane と socket の組で引く。既定は開いた行だけ'}[name])
        if name == 'show':
            sub.add_argument('--run-id')
            sub.add_argument('--pane')
            sub.add_argument('--socket')
            sub.add_argument('--all', action='store_true', help='閉じた行も出す')
        else:
            sub.add_argument('--run-id', required=True)
            sub.add_argument('--role', required=True)
        if name == 'open':
            sub.add_argument('--pane', required=True)
            sub.add_argument('--socket', required=True)
    session = commands.add_parser('session', help='セッションの所属と累積計測を sessions 表に記録する')
    session_commands = session.add_subparsers(dest='session_command', required=True)
    for name in ('open', 'close', 'sample', 'list'):
        sub = session_commands.add_parser(
            name,
            formatter_class=epilog_format,
            help={'open': 'session を開く。開いた重複があれば断る', 'close': '開いた session に closed_at と close_reason を入れる', 'sample': 'session ごとの累積計測を記録する', 'list': '累積計測を含む session の一覧を id 順に出す'}[name],
            epilog='出力は {"sessions": [session, ...]} (id 順)' if name == 'list' else None,
        )
        if name == 'open':
            sub.add_argument('--run-id', required=True)
            # choices にせず Store の検査に任せる (error は JSON で exit 1)
            sub.add_argument('--role', required=True, help=' / '.join(SESSION_ROLES))
            sub.add_argument('--cli', required=True, help=' / '.join(SESSION_CLIS))
            sub.add_argument('--session-id', required=True, help='CLI 固有のセッション ID (UUID 等)')
            sub.add_argument('--pane', required=True)
            sub.add_argument('--socket', required=True)
            sub.add_argument('--req', help='関連する依頼 id (task id)')
        elif name == 'close':
            sub.add_argument('--session-id', help='--cli と組で指定する')
            sub.add_argument('--cli', help='--session-id と組で指定する (' + ' / '.join(SESSION_CLIS) + ')')
            sub.add_argument('--pane', help='--socket・--run-id と組で指定する')
            sub.add_argument('--socket', help='--pane・--run-id と組で指定する')
            sub.add_argument('--run-id', help='--pane・--socket と組で指定する')
            sub.add_argument('--role', help='--pane・--socket・--run-id で role を絞り込む (' + ' / '.join(SESSION_ROLES) + ')')
            sub.add_argument('--reason', required=True, help=' / '.join(SESSION_CLOSE_REASONS))
        elif name == 'sample':
            sub.add_argument('--id', required=True, type=int, help='session list の行 ID')
            sub.add_argument('--observed-at', required=True, help='観測時刻 (timezone 付き ISO 8601)')
            sub.add_argument('--turn-count', type=int, help='累積 turn 数 (--input-tokens と少なくとも一方を指定)')
            sub.add_argument('--input-tokens', type=int, help='累積入力 token 数 (--turn-count と少なくとも一方を指定)')
        else:
            sub.add_argument('--run-id')
            sub.add_argument('--cli', help=' / '.join(SESSION_CLIS))
            sub.add_argument('--open-only', action='store_true', help='開いた行だけを出す')
            sub.add_argument('--since', help='この時刻以降に開いていた行を出す (timezone 付き ISO 8601)')
            sub.add_argument('--until', help='この時刻以前に開いた行を出す (timezone 付き ISO 8601)')
    msg = commands.add_parser('msg', help='窓口が受けた msg の状態を messages 表に記録する (本文はファイルが運ぶ)')
    msg_commands = msg.add_subparsers(dest='msg_command', required=True)
    for name in ('import', 'move', 'list', 'sync'):
        sub = msg_commands.add_parser(name, help={'import': 'msg を取り込む。あれば何もしない (冪等)', 'move': 'msg の状態を更新する。無ければ入れる', 'list': 'run の msg を id 順に出す', 'sync': 'inbox の new/ と hold/ から run の msg を同期する'}[name])
        sub.add_argument('--run-id', required=True)
        if name == 'list':
            # choices にせず Store の検査に任せる (error は JSON で exit 1)
            sub.add_argument('--state', help=' / '.join(MSG_STATES))
        elif name == 'sync':
            sub.add_argument('--inbox', required=True, type=Path, help='対象 run の inbox ディレクトリ')
        else:
            sub.add_argument('--msg', required=True)
            sub.add_argument('--state', required=True, help=' / '.join(MSG_STATES))
            sub.add_argument('--wait', help='state が held のときだけ。decision=ID / pr=URL / msg=名前')
            sub.add_argument('--req', help='msg の req: ヘッダの依頼 id (task id)')
    check = commands.add_parser('check', help='定期監視 check の実行と状態確認を行う')
    check_commands = check.add_subparsers(dest='check_command', required=True)
    check_tick = check_commands.add_parser('tick', help='due な check を実行し、タスク登録と run-inbox 通知を行う')
    check_tick.add_argument('--config', type=Path, default=None, help='checks.toml の絶対パス (既定は環境変数 CUE_CHECKS_CONFIG)')
    check_tick.add_argument('--run-inbox', dest='run_inbox', default=None, help='run-inbox.sh のパス (既定は CUE_RUN_INBOX_BIN)')
    check_tick.add_argument('--run', dest='wake_run', default=None, help='通知先の run id (省略時は run-inbox.sh active で解決)')
    check_tick.add_argument('--no-wake', dest='no_wake', action='store_true', help='wake の run-inbox 配送を行わない (needs_wake の回収のみ)')
    check_list = check_commands.add_parser('list', help='checks テーブルの鏡一覧を表示する')
    check_list.add_argument('--json', action='store_true', help='JSON で出力する')
    check_status = check_commands.add_parser('status', help='tick 履歴・未通知タスク・遅延などの稼働状態を表示する')
    check_status.add_argument('--limit', type=int, default=20, help='直近 tick 表示件数 (既定 20)')
    check_status.add_argument('--json', action='store_true', help='JSON で出力する')
    check_event_lookup = check_commands.add_parser('event-keys', help='標準入力の JSON 配列から起票済みのイベントキーを返す')
    check_event_lookup.add_argument('--check', required=True, help='照合するチェック名')
    for sub in (complete, report, renew):
        group = sub.add_mutually_exclusive_group(required=True)
        group.add_argument('--token')
        group.add_argument('--token-file', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.db is None:
            if args.command == 'check' and args.check_command == 'event-keys':
                raise AppError(400, '起票済みのキーを照合する DB を --db で指定してください')
            args.db = default_db()
        if args.command == 'hooks':
            # Store を開かない。対応版かを確かめるだけの呼び出しで DB を作ったり移行したりしないため
            hook = pre_add_hook()
            print(json.dumps({'pre_add': hook and str(hook)}, ensure_ascii=False))
            return 0
        if args.command == 'check':
            # Store を先に開かない。skip 経路と読み取り専用経路で WAL 切替・DDL を起こさないため
            if args.check_command == 'tick':
                config = args.config or (Path(os.environ['CUE_CHECKS_CONFIG']) if os.environ.get('CUE_CHECKS_CONFIG') else None)
                result, exit_code = run_check_tick(
                    args.db, config,
                    run_inbox_bin=args.run_inbox,
                    wake_run_id=args.wake_run,
                    wake_enabled=not args.no_wake,
                )
                print(json.dumps(result, ensure_ascii=False))
                return exit_code
            if args.check_command == 'list':
                c12_engine = load_core_engine_config(os.environ.get('CUE_CHECKS_CONFIG'))['c12']
                data = check_list_data(args.db, include_diagnostics=True, engine=c12_engine)
                print(json.dumps(data, ensure_ascii=False) if args.json else format_check_list(data))
                return 0
            if args.check_command == 'event-keys':
                if not args.check.strip() or '\x00' in args.check or _has_surrogate(args.check):
                    raise AppError(400, '--check に空白以外の文字を含むチェック名を指定してください')
                try:
                    keys = json.load(sys.stdin)
                except (ValueError, RecursionError):
                    keys = None
                if not isinstance(keys, list) or any(not isinstance(key, str) or not CHECK_KEY_RE.fullmatch(key) for key in keys):
                    raise AppError(400, '標準入力にはイベントキーの JSON 配列を指定してください')
                c12_engine = load_core_engine_config(os.environ.get('CUE_CHECKS_CONFIG'))['c12']
                print(json.dumps(check_event_keys(args.db, args.check, keys, engine=c12_engine)))
                return 0
            if args.limit < 1:
                raise AppError(400, '--limit は 1 以上の整数を指定してください')
            c12_engine = load_core_engine_config(os.environ.get('CUE_CHECKS_CONFIG'))['c12']
            data = check_status_data(args.db, limit=args.limit, engine=c12_engine)
            print(json.dumps(data, ensure_ascii=False) if args.json else format_check_status(data))
            return 0
        if args.command == 'tui':
            web_url = tui_web_url(args.web_url)
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise AppError(400, 'TUI は対話可能な端末から起動してください')
            try:
                from cue_tui import run
            except ImportError:
                raise AppError(400, 'この環境では TUI を利用できません') from None
            return run(Store(args.db), web_url=web_url, files_root=files_root(args.files_root))
        if args.command == 'serve':
            if not 0 <= args.port <= 65535:
                raise AppError(400, 'port は 0〜65535 を指定してください')
            with make_server(args.db, args.port, args.demo, args.files_root) as server:
                print(f'Listening on http://127.0.0.1:{server.server_port}/' + (' (demo)' if args.demo else ''), flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
            return 0
        store = Store(args.db, readonly=args.command in ('watch', 'backup'))
        if args.command == 'run':
            if args.run_command == 'open':
                result = store.open_run({'run_id': args.run_id, 'role': args.role, 'pane': args.pane, 'socket': args.socket})
            elif args.run_command == 'close':
                result = store.close_run(args.run_id, args.role)
            else:
                result = store.runs(args.run_id, args.pane, args.socket, args.all)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'session':
            if args.session_command == 'open':
                payload = {
                    'run_id': args.run_id, 'role': args.role, 'pane': args.pane,
                    'socket': args.socket, 'cli': args.cli, 'native_session_id': args.session_id,
                }
                if args.req is not None:
                    payload['req_id'] = args.req
                result = store.open_session(payload)
            elif args.session_command == 'close':
                result = store.close_session(
                    cli=args.cli, native_session_id=args.session_id,
                    run_id=args.run_id, pane=args.pane, socket=args.socket,
                    role=args.role, reason=args.reason,
                )
            elif args.session_command == 'sample':
                result = store.sample_session(
                    args.id, args.observed_at, turn_count=args.turn_count, input_tokens=args.input_tokens,
                )
            else:
                result = store.sessions(
                    run_id=args.run_id, cli=args.cli, open_only=args.open_only,
                    since=args.since, until=args.until,
                )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'msg':
            if args.msg_command == 'list':
                result = store.messages(args.run_id, args.state)
            elif args.msg_command == 'sync':
                result = store.sync_messages(args.run_id, args.inbox)
            else:
                payload = {'run_id': args.run_id, 'msg': args.msg, 'state': args.state, **{k: v for k, v in (('wait', args.wait), ('req', args.req)) if v is not None}}
                result = (store.import_message if args.msg_command == 'import' else store.move_message)(payload)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'task':
            result = run_task(store, args)
            if result is None:
                print(format_tasks(store, args.lane, getattr(args, 'stale_seconds', None)))
                return 0
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == 'watch':
            return watch_ready(store, args.interval, args.timeout, args.key_prefix)
        if args.command in ('add', 'update'):
            with args.file.open('rb') as handle:
                raw = handle.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise AppError(413, '送信サイズが上限を超えています')
            if args.command == 'add':
                payload = parse_json(raw)
                item = validate_request(payload)
                run_pre_add(item)
                require_run_prefix(store, item)
                result = store.add(payload)
            else:
                result = store.update(args.id, {'note': args.note, 'changes': parse_json(raw)})
        elif args.command == 'withdraw':
            result = store.withdraw(args.id, {'note': args.note})
        elif args.command == 'list':
            result = {'decisions': store.list(args.include_withdrawn), 'demo': False}
        elif args.command == 'claim':
            result = claim_to_file(store, args) if args.token_file is not None else store.claim(args.worker, args.lease_seconds, args.key_prefix)
        elif args.command == 'claims':
            result = list_claims(store, claims_dir(args.db), args.id)
        elif args.command == 'undo':
            result = store.undo(args.id, {'decided_at': args.decided_at})
        elif args.command == 'report':
            result = store.report(args.id, {'token': token_from(args), 'status': args.status, 'reason': args.reason, 'next_step': args.next_step})
            if args.token_file:
                unlink_temp(args.token_file, 'token ファイル')
        elif args.command == 'retry':
            result = store.retry(args.id, {'decided_at': args.decided_at, 'reported_at': args.reported_at})
        elif args.command == 'close':
            result = store.close(args.id, {'decided_at': args.decided_at, 'reported_at': args.reported_at})
        elif args.command == 'renew':
            if args.token_file:
                result = renew_with_file(store, args)
            else:
                result = store.renew(args.id, {'token': args.token, 'lease_seconds': args.lease_seconds})
        elif args.command == 'backup':
            result = store.backup(args.output)
        else:
            result = store.complete(args.id, token_from(args))
            # DB は commit 済みなので、消せなくても失敗にしない。呼び手が失敗とみなして再試行しても
            # token は既に無効で断られる。auto の file は残っても sweep_claims が lease 期限から 24 時間後に消す (明示パスは消えない)
            if args.token_file:
                unlink_temp(args.token_file, 'token ファイル')
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (AppError, CoreAdapterError, sqlite3.Error, OSError) as error:
        message = str(error) if isinstance(error, (AppError, CoreAdapterError)) else 'データの読み書きに失敗しました'
        print(json.dumps({'error': message}, ensure_ascii=False), file=sys.stderr)
        # 競合 (reconcile-lane の比較条件の不一致) だけ 3 にし、task 無しなどの 1 と呼び手が分けられるようにする (2 は argparse)
        return 3 if isinstance(error, LaneConflict) else 1


if __name__ == '__main__':
    raise SystemExit(main())
