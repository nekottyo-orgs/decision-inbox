"""Cue のデータ定義、定数、エラー、入力検証とスキーマ。"""
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import urlsplit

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


class AppError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class LaneConflict(AppError):
    """reconcile-lane の比較条件の不一致。409 は他の断りにも使うので、CLI が exit 3 に分けるための専用の型"""


class CoreAdapterError(Exception):
    """cue-core-adapter の呼び出し失敗・不正応答・ok=false 応答。"""


class CoreAdapterTimeoutError(CoreAdapterError):
    """cue-core-adapter の呼び出し前に予算切れ、または実行が timeout で打ち切られた。"""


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


# merge 後の stg/prod 確認の記録 (pr_verifications 表)。検査と、表の行の読み取りだけを持つ。保存は Store、導出は app.py
# 番号は先頭 0 無しの 10 桁まで (GitHub の番号は 1 以上)。桁が多いと int が SQLite の INTEGER (64 bit) を超えて OverflowError になる
PR_PULL_URL = re.compile(r'https://github\.com/([\w.-]+)/([\w.-]+)/pull/([1-9][0-9]{0,9})')
PR_VERIFY_STATES = ('pending', 'done', 'failed', 'none')
PR_VERIFY_RESULTS = ('ok', 'ng', 'todo')
PR_VERIFY_FIELDS = ('url', 'title', 'change', 'env', 'state', 'summary', 'run_url', 'items', 'reason', 'merged_at')


def verify_text(value, limit, name):
    if not isinstance(value, str):
        raise ValueError(f'{name} は文字列で指定してください')
    return ''.join(ch if ch.isprintable() else ' ' for ch in value)[:limit].strip()


def verify_clean(value, limit):
    # 保存済みの値が書き込み側 verify_text を通しても変わらないか。孤立 surrogate・制御文字は変わるので false (json.dumps(...).encode() が落ちる元)
    return isinstance(value, str) and verify_text(value, limit, '') == value


def verify_time(value, name):
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00')) if isinstance(value, str) else None
        if moment is None:
            raise ValueError
        # タイムゾーン無しは UTC とみなす
        return (moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError(f'{name} は ISO 8601 の日時で指定してください') from None


def verify_stamp(moment):
    # strftime の %Y は platform により年 1000 未満を 0 埋めしない (reader が拒否する)。isoformat は常に 4 桁
    return moment.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def verify_env(payload):
    state = payload.get('state')
    if state not in PR_VERIFY_STATES:
        raise ValueError('state は ' + ' / '.join(PR_VERIFY_STATES) + ' のどれかで指定してください')
    run_url = payload.get('run_url')
    if run_url is not None:
        try:
            # https のみ。userinfo・空 host・バックスラッシュ・範囲外 port は url() が断る
            if not (isinstance(run_url, str) and run_url.startswith('https://') and run_url.isprintable() and url(run_url)):
                raise ValueError
        except (AppError, ValueError):
            raise ValueError('run_url は https の URL で指定してください') from None
    items = payload.get('items', [])
    if not isinstance(items, list) or len(items) > 20:
        raise ValueError('items は 20 件までの配列で指定してください')
    clean_items = []
    for item in items:
        if not (isinstance(item, dict) and set(item) == {'label', 'result'} and item['result'] in PR_VERIFY_RESULTS):
            raise ValueError('items は {label, result: ' + '|'.join(PR_VERIFY_RESULTS) + '} の配列で指定してください')
        label = verify_text(item['label'], 200, 'label')
        if not label:
            raise ValueError('label は空にできません')
        clean_items.append({'label': label, 'result': item['result']})
    reason = verify_text(payload.get('reason', ''), 400, 'reason')
    if state == 'none' and not reason:
        raise ValueError('state が none のときは reason (確かめることが無い理由) が必要です')
    return {'state': state, 'summary': verify_text(payload.get('summary', ''), 400, 'summary'), 'run_url': run_url,
            'items': clean_items, 'reason': reason}


def verify_payload(payload):
    """record_pr_verification の入力を検査して正規化する。不正なら ValueError。title / change / merged_at は有無を区別する。"""
    if not isinstance(payload, dict):
        raise ValueError('body は object で指定してください')
    unknown = sorted(set(payload) - set(PR_VERIFY_FIELDS))
    if unknown:
        raise ValueError('未知の項目です: ' + ', '.join(unknown)[:200])
    found = PR_PULL_URL.fullmatch(payload['url']) if isinstance(payload.get('url'), str) else None
    if not found:
        raise ValueError('url は PR の URL (https://github.com/owner/name/pull/N) で指定してください')
    if payload.get('env') not in ('stg', 'prod'):
        raise ValueError('env は stg か prod で指定してください')
    result = {'key': '/'.join(found.groups()[:2]).lower() + '#' + found[3], 'repo': f'{found[1]}/{found[2]}', 'number': int(found[3]),
              'url': payload['url'], 'env_name': payload['env'], 'env': verify_env(payload)}
    if 'title' in payload:
        result['title'] = verify_text(payload['title'], 200, 'title')
        if not result['title']:
            raise ValueError('title は空にできません')
    if 'change' in payload:
        result['change'] = None if payload['change'] is None else verify_text(payload['change'], 200, 'change') or None
    if 'merged_at' in payload:
        result['merged_at'] = verify_stamp(verify_time(payload['merged_at'], 'merged_at'))
    return result


def verify_valid_env(raw):
    """保存済みの env は外部から壊されうる。キー欠落・型違い・壊れた項目が 1 つでもあれば None (呼び出し側が「読めない」pending にする)。"""
    if not (isinstance(raw, dict) and raw.get('state') in PR_VERIFY_STATES and verify_clean(raw.get('summary'), 400)
            and verify_clean(raw.get('reason'), 400) and 'run_url' in raw
            and (raw['run_url'] is None or (isinstance(raw['run_url'], str) and raw['run_url'].isprintable()))
            and isinstance(raw.get('items'), list)):
        return None
    if not all(isinstance(item, dict) and verify_clean(item.get('label'), 200) and item.get('result') in PR_VERIFY_RESULTS for item in raw['items']):
        return None
    items = [{'label': item['label'], 'result': item['result']} for item in raw['items']]
    return {'state': raw['state'], 'summary': raw['summary'], 'run_url': raw['run_url'], 'items': items, 'reason': raw['reason']}


VERIFY_BROKEN_ENV = {'state': 'pending', 'summary': '記録を読めません (DB の値が壊れています)', 'run_url': None, 'items': [], 'reason': ''}


def verify_row_record(row):
    """pr_verifications の行 (dict) を record にする。env の JSON が壊れていたらその env を「読めない」pending にする (兄弟 env と行は残す)。行の型が違えば None。"""
    try:
        if not (all(isinstance(row.get(k), str) for k in ('repo', 'title', 'url', 'change', 'merged_at', 'updated_at')) and type(row.get('number')) is int):
            return None
        # 通すと変わる文字列 (孤立 surrogate・制御文字など) の行は壊れた行として捨てる。repo / url は書き込み側で切らないので長さは自身
        if not (verify_clean(row['title'], 200) and verify_clean(row['change'], 200)
                and verify_clean(row['repo'], len(row['repo'])) and verify_clean(row['url'], len(row['url']))):
            return None
        verify_time(row['merged_at'], 'merged_at'), verify_time(row['updated_at'], 'updated_at')
    except (ValueError, TypeError, AttributeError):
        return None

    def env(text):
        # NULL は記録なし。値があるのに読めないものは捨てず、要対応 (pending) として見せる (消すと残作業が見えなくなる)
        if text is None:
            return None
        try:
            return verify_valid_env(json.loads(text)) or VERIFY_BROKEN_ENV
        except (TypeError, ValueError, RecursionError):
            return VERIFY_BROKEN_ENV
    return {'repo': row['repo'], 'number': row['number'], 'title': row['title'], 'url': row['url'], 'change': row['change'] or None,
            'merged_at': row['merged_at'], 'updated_at': row['updated_at'], 'stg': env(row.get('stg')), 'prod': env(row.get('prod'))}
