"""Cue の Web / Board HTTP サーバ、API ハンドラ、Host / Origin 検査。"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import parse_qs, unquote, urlsplit

from cue_model import ASSETS, MAX_BODY, PR_PULL_URL, AppError, CoreAdapterError, object_fields, parse_json
from cue_store import Store, seed_demo

ROOT = Path(__file__).resolve().parent
WEB_ROOT = ROOT / 'frontend' / 'dist'
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'), '/index.html': ('index.html', 'text/html; charset=utf-8'), '/assets/app.js': ('assets/app.js', 'text/javascript; charset=utf-8'), '/assets/app.css': ('assets/app.css', 'text/css; charset=utf-8')}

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


def lower_host(value):
    """ホスト部だけを小文字にする。ポートとブラケットの表記はそのまま残す"""
    if value.startswith('['):
        end = value.find(']')
        if end >= 0:
            return value[:end + 1].lower() + value[end + 1:]
        return value.lower()
    if value.count(':') == 1:
        hostname, port = value.rsplit(':', 1)
        return hostname.lower() + ':' + port
    return value.lower()


def host_matches_allowed(host, allowed):
    """ポート無しの要素はホスト部だけ、ポート付きの要素は Host 全体で一致させる"""
    hostname = host
    if host.startswith('['):
        end = host.find(']')
        if end >= 0:
            hostname = host[:end + 1]
    elif host.count(':') == 1:
        hostname = host.rsplit(':', 1)[0]
    host = lower_host(host)
    hostname = lower_host(hostname)
    for item in allowed:
        item = lower_host(item)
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


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_close(self):
        super().server_close()
        if getattr(self, 'demo_directory', None):
            self.demo_directory.cleanup()


class Handler(BaseHTTPRequestHandler):
    server_version = 'DecisionInbox/1.0'

    def _require_dep(self, name):
        dep = getattr(self.server, name, None)
        if dep is None:
            raise ValueError(f'{name} is not configured')
        return dep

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
        local = lower_host(host) in hosts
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
        expected_origins = {'http://' + lower_host(host)}
        if not local:
            # TLS は前段で終端するので、公開 Host のブラウザ Origin は https になる
            expected_origins.add('https://' + lower_host(host))
        origins = self.headers.get_all('Origin', [])
        if origins and (len(origins) != 1 or origins[0].lower() not in expected_origins):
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
                    return self.json_response(200, self._require_dep('task_lanes')(store, lane, stale))
                if path == '/api/board':
                    board = store.affiliation()
                    board['posts'] = store.posts()['posts']
                    board['unread'] = store.unread()
                    board['demo'] = self.server.demo
                    return self.json_response(200, board)
                if path == '/api/checks':
                    # Board の check 一覧。checks.toml の正は tick が checks へ写し、
                    # 直近の実行は check_runs から読む。読み取り専用で設定は変えない。
                    return self.json_response(200, self._require_dep('check_list_data')(store.path))
                if path == '/api/pr-status':
                    # 保存済みの snapshot を読むだけで、GitHub へは問い合わせない。
                    return self.json_response(200, self._require_dep('pr_status_data')(store.path, store.list()))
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
                if path == '/api/pr-merge-request':
                    # 画面の表示は古い可能性があるので、依頼の直前に snapshot から導き直して確かめる
                    object_fields(payload, ('url', 'head_sha'))
                    if not (isinstance(payload['url'], str) and PR_PULL_URL.fullmatch(payload['url'])
                            and isinstance(payload['head_sha'], str) and re.fullmatch(r'[0-9a-f]{40}', payload['head_sha'])):
                        raise AppError(400, 'url は PR の URL、head_sha は 40 桁の 16 進で指定してください')
                    status = self._require_dep('pr_status_data')(store.path, store.list(), verification=False)
                    if status['stale']:
                        raise AppError(409, 'PR の状態が古くなっています。取得が回復してから一覧を再読込してください')
                    rows = [row for group in status['groups'] for row in group['prs']]
                    row = next((row for row in rows if row['url'] == payload['url']), None)
                    if not row or not row['mergeable'] or row['head_sha'] != payload['head_sha']:
                        raise AppError(409, 'この PR は今は merge 可の状態ではありません。一覧を再読込してください')
                    return self.json_response(200, {'run_id': self._require_dep('request_merge')(row['url'], row['head_sha'])})
                if path == '/api/pr-verification':
                    try:
                        return self.json_response(200, store.record_pr_verification(payload))
                    except ValueError as error:
                        raise AppError(400, str(error)) from None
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
        except (sqlite3.Error, OSError, ValueError, CoreAdapterError) as error:
            self.log_error('Request failed: %s', type(error).__name__)
            try:
                self.json_response(500, {'error': '保存または読み込みに失敗しました。もう一度お試しください'})
            except OSError:
                pass

    do_GET = handle_action
    do_POST = handle_action


def make_server(
    db_path,
    port=0,
    demo=False,
    root=None,
    *,
    task_lanes=None,
    check_list_data=None,
    pr_status_data=None,
    request_merge=None,
):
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
    server.task_lanes = task_lanes
    server.check_list_data = check_list_data
    server.pr_status_data = pr_status_data
    server.request_merge = request_merge
    return server
