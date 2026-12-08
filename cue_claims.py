"""Cue の pre-add hook 実行と claim / token ファイル操作。"""
from contextlib import suppress
from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time

from cue_model import AppError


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


CLAIM_FILE = re.compile(r'([0-9a-f]{32})-[0-9a-f]{16}\.json')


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
