import fcntl
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from threading import Thread
import tomllib
import unittest

from test_app import request_payload

ROOT = Path(__file__).resolve().parents[1]
UPDATER = ROOT / 'scripts/update-release.py'


def load_updater():
    spec = importlib.util.spec_from_file_location('update_release', UPDATER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


UPDATER_MODULE = load_updater()
try:
    ARCHIVE_NAME = UPDATER_MODULE.archive_name()
except UPDATER_MODULE.UpdateError:
    raise unittest.SkipTest('no release archive is published for this host platform')
FILES = (
    'app.py', 'cue_claims.py', 'cue_gauges.py', 'cue_model.py', 'cue_otel.py', 'cue_store.py', 'cue_tui.py', 'cue_web.py', 'cue-core-adapter', 'assets/demo-flow.svg',
    'frontend/dist/index.html', 'frontend/dist/assets/app.js', 'frontend/dist/assets/app.css',
    'herdr-plugin/cue_plugin.py', 'herdr-plugin/herdr-plugin.toml',
)


class ReleaseUpdateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.root = self.temp / 'cue'
        self.old = self.root / 'releases' / 'old'
        self.old.mkdir(parents=True)
        self.current = self.root / 'current'
        self.current.symlink_to('releases/old')
        self.cli = self.temp / 'decision-inbox'
        self.cli.symlink_to(self.current / 'app.py')
        self.db = self.temp / 'outside.sqlite3'
        self.payload = self.temp / 'payload'
        self.payload.mkdir()
        self.archive = self.temp / ARCHIVE_NAME
        self.checksum = self.temp / f'{ARCHIVE_NAME}.sha256'
        for name in FILES:
            target = self.payload / name
            target.parent.mkdir(exist_ok=True, parents=True)
            if (ROOT / name).is_file():
                target.write_bytes((ROOT / name).read_bytes())
            else:
                target.write_text(name, encoding='utf-8')
        (self.payload / 'app.py').chmod(0o755)
        (self.payload / 'cue-core-adapter').chmod(0o755)
        for name in FILES:
            target = self.old / name
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes((self.payload / name).read_bytes())
        (self.old / 'app.py').chmod(0o755)
        (self.old / 'cue-core-adapter').chmod(0o755)
        subprocess.run([sys.executable, self.old / 'app.py', '--db', self.db, 'list'],
                       check=True, stdout=subprocess.DEVNULL)
        self.baseline = self.db.read_bytes()
        self.env = dict(os.environ, CUE_TEST_FIXTURE=str(self.temp))
        self.env['PATH'] = f"{self.temp}{os.pathsep}{self.env['PATH']}"
        self.stub('gh', '''
if sys.argv[1:3] == ['release', 'view']:
    print(json.dumps({'tagName': 'v0.0.1', 'isDraft': False}))
elif sys.argv[1] == 'api':
    print('a' * 40)
elif sys.argv[1:3] == ['release', 'download']:
    target = Path(sys.argv[sys.argv.index('--dir') + 1])
    patterns = [sys.argv[i + 1] for i, arg in enumerate(sys.argv) if arg == '--pattern']
    for name in patterns:
        shutil.copyfile(root / name, target / name)
else:
    sys.exit(5)
''')
        self.stub('herdr', '''
if sys.argv[1:3] == ['plugin', 'link']:
    destination = str(Path(sys.argv[3]).resolve())
    with (root / 'changes').open('a') as log:
        log.write(destination + '\\n')
    (root / 'plugin').write_text(destination)
else:
    plugin = {'plugin_id': 'nekottyo.cue', 'enabled': True,
              'plugin_root': (root / 'plugin').read_text()}
    print(json.dumps({'result': {'plugins': [plugin]}}))
''')
        self.stub('launchctl', r'''
if sys.argv[1] == 'print':
    script = ('/tmp/unrelated/app.py' if os.getenv('CUE_TEST_WRONG_SERVICE')
              else str(root / 'cue/current/app.py'))
    bytecode = os.environ.get('CUE_TEST_BYTECODE_ENV', '1')
    if bytecode != 'absent':
        print('PYTHONDONTWRITEBYTECODE => ' + bytecode)
    print('program = ' + sys.executable)
    print('state = running')
    print('pid = ' + (root / 'service-pid').read_text())
    print('arguments = {')
    for arg in (sys.executable, script, '--db', str(root / 'outside.sqlite3'),
                'serve', '--port', os.environ.get('CUE_TEST_PORT', '16317')):
        print('\t' + arg)
    print('}')
    sys.exit(0)
with (root / 'restarts').open('a') as log:
    log.write(' '.join(sys.argv[1:]) + '\n')
if os.getenv('CUE_TEST_FOREIGN_RESTART'):
    current = root / 'cue/current'
    current.unlink()
    current.symlink_to('releases/foreign')
if os.getenv('CUE_TEST_RESTART_FAIL') and (root / 'cue/current').resolve().name != 'old':
    sys.exit(2)
if not os.getenv('CUE_TEST_RESTART_NOOP') or (root / 'cue/current').resolve().name == 'old':
    pid = root / 'service-pid'
    pid.write_text(str(int(pid.read_text()) + 1))
''')
        self.stub('lsof', '''
pid = sys.argv[sys.argv.index('-p') + 1]
if pid != (root / 'service-pid').read_text():
    sys.exit(1)
if os.getenv('CUE_TEST_UNBOUND_RESTART') and (root / 'cue/current').resolve().name != 'old':
    sys.exit(1)
port = os.environ['CUE_TEST_PORT']
print(f'p{pid}')
print('f3')
print(f'n127.0.0.1:{port}')
''')
        (self.temp / 'service-pid').write_text('1000')
        (self.temp / 'plugin').write_text(str(self.old / 'herdr-plugin'))
        self.make_archive()

    def stub(self, name, code):
        stub = self.temp / name
        stub.write_text(
            f'#!{sys.executable}\nimport json, os, shutil, sys\nfrom pathlib import Path\n'
            'root = Path(os.environ["CUE_TEST_FIXTURE"])\n' + code, encoding='utf-8')
        stub.chmod(0o755)

    def make_archive(self, extra=None):
        with tarfile.open(self.archive, 'w:gz') as archive:
            for name in FILES:
                archive.add(self.payload / name, arcname=name)
            if extra:
                archive.add(self.payload / 'app.py', arcname=extra)
        self.checksum.write_text(
            hashlib.sha256(self.archive.read_bytes()).hexdigest()
            + f'  {ARCHIVE_NAME}\n', encoding='ascii')

    def test_web_rejects_paths_outside_static_root_and_serves_assets(self):
        (self.old / 'secret.txt').write_text('outside the static root', encoding='utf-8')
        port = self.start_web()
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            connection.request('GET', '/../../secret.txt')
            response = connection.getresponse()
            self.assertEqual(response.status, 404)
            self.assertNotIn(b'outside the static root', response.read())
        finally:
            connection.close()
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            connection.request('GET', '/assets/app.js')
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), (self.payload / 'frontend/dist/assets/app.js').read_bytes())
        finally:
            connection.close()

    def start_web(self):
        current = self.current

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/api/decisions':
                    content = b'{"decisions": []}'
                else:
                    file = 'index.html' if self.path == '/' else self.path.lstrip('/')
                    base = os.path.realpath(current / 'frontend/dist')
                    target = os.path.realpath(os.path.join(base, file))
                    # realpath で symlink と .. を解いた後、基準ディレクトリ配下か
                    # prefix で確かめる (CodeQL が認識する SafeAccessCheck に合わせる)。
                    if not target.startswith(base + os.sep):
                        self.send_error(404)
                        return
                    content = Path(target).read_bytes()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_port

    def update(self, port=16317, runner=()):
        return subprocess.run([
            sys.executable, *runner, UPDATER, 'v0.0.1', '--root', self.root,
            '--cli', self.cli, '--db', self.db, '--service', 'com.example.cue', '--port', str(port),
        ], env=dict(self.env, CUE_TEST_PORT=str(port)), text=True, capture_output=True, timeout=45)

    def assert_preserved(self):
        self.assertEqual(os.readlink(self.current), 'releases/old')
        self.assertEqual(self.db.read_bytes(), self.baseline)

    def test_checksum_failure_keeps_current_and_does_not_relink(self):
        self.checksum.write_text('0' * 64 + f'  {ARCHIVE_NAME}\n', encoding='ascii')
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SHA-256', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())

    def test_checksum_naming_another_platform_archive_is_rejected(self):
        other = next(name for name in UPDATER_MODULE.ARCHIVES.values() if name != ARCHIVE_NAME)
        self.make_archive()
        self.checksum.write_text(
            hashlib.sha256(self.archive.read_bytes()).hexdigest()
            + f'  {other}\n', encoding='ascii')
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SHA-256', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())


    def test_success_and_retry_keep_backup_and_do_not_restart_twice(self):
        port = self.start_web()
        result = self.update(port)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.current.resolve().name, 'a' * 40)
        self.assertEqual(self.cli.resolve(), self.current.resolve() / 'app.py')
        self.assertEqual(self.db.read_bytes(), self.baseline)
        backups = list((self.root / 'backups').glob('*/decisions.sqlite3'))
        self.assertEqual(len(backups), 1)
        self.assertEqual((self.temp / 'plugin').read_text(),
                         str(self.current.resolve() / 'herdr-plugin'))
        self.assertEqual(len((self.temp / 'restarts').read_text().splitlines()), 1)
        result = self.update(port)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Already active', result.stdout)
        self.assertEqual(backups, list((self.root / 'backups').glob('*/decisions.sqlite3')))
        self.assertEqual(len((self.temp / 'restarts').read_text().splitlines()), 1)

    def test_only_a_completed_update_removes_old_backups(self):
        backups = self.root / 'backups'
        old = [backups / f'before-release-{index}' for index in range(6)]
        for index, directory in enumerate(old):
            directory.mkdir(parents=True)
            copy = directory / 'decisions.sqlite3'
            copy.write_bytes(b'old')
            os.utime(copy, (1000 + index, 1000 + index))
        extra = old[0] / 'notes.txt'
        extra.write_text('手で置いたファイル', encoding='utf-8')
        manual = backups / 'manual'
        manual.mkdir()
        port = self.start_web()
        failing = dict(self.env)
        self.env['CUE_TEST_RESTART_FAIL'] = '1'
        self.assertNotEqual(self.update(port).returncode, 0)
        self.assertTrue(all(directory.is_dir() for directory in old))
        for directory in backups.glob('before-release-*'):
            if directory not in old:
                (directory / 'decisions.sqlite3').unlink()
                directory.rmdir()
        self.env = failing
        result = self.update(port)
        self.assertEqual(result.returncode, 0, result.stderr)
        # 今回の1個と、古い物のうち新しい4個が残る。知らないファイルが入った物には触らない
        self.assertEqual([directory.is_dir() for directory in old], [True, False, True, True, True, True])
        self.assertTrue(extra.is_file())
        self.assertTrue(manual.is_dir())
        self.assertEqual(len(list(backups.glob('before-release-*/decisions.sqlite3'))), 6)

    def old_backups(self, count):
        directories = [self.root / 'backups' / f'before-release-{index}' for index in range(count)]
        for index, directory in enumerate(directories):
            directory.mkdir(parents=True)
            (directory / 'decisions.sqlite3').write_bytes(b'old')
            os.utime(directory / 'decisions.sqlite3', (1000 + index, 1000 + index))
        return directories

    def test_failing_to_remove_old_backups_does_not_fail_the_update(self):
        oldest = self.old_backups(5)[0]
        oldest.chmod(0o500)
        self.addCleanup(oldest.chmod, 0o700)
        result = self.update(self.start_web())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('could not remove old DB backups', result.stderr)
        self.assertTrue((oldest / 'decisions.sqlite3').is_file())

    def test_prune_does_not_follow_a_linked_backup_directory(self):
        created = self.old_backups(6)[-1] / 'decisions.sqlite3'
        outside = self.temp / 'outside'
        outside.mkdir()
        (outside / 'decisions.sqlite3').write_bytes(b'outside')
        os.utime(outside / 'decisions.sqlite3', (1, 1))
        (self.root / 'backups' / 'before-release-link').symlink_to(outside)
        UPDATER_MODULE.prune_backups(self.root / 'backups', created)
        self.assertTrue((outside / 'decisions.sqlite3').is_file())
        self.assertEqual(len(list((self.root / 'backups').glob('before-release-*/decisions.sqlite3'))), 6)

    def test_restart_failure_restores_current_and_plugin(self):
        port = self.start_web()
        self.env['CUE_TEST_RESTART_FAIL'] = '1'
        result = self.update(port)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Restored previous current link', result.stderr)
        self.assert_preserved()
        self.assertEqual((self.temp / 'plugin').read_text(),
                         str(self.old.resolve() / 'herdr-plugin'))
        self.assertEqual(len((self.temp / 'restarts').read_text().splitlines()), 2)
        self.assertEqual(len(list((self.root / 'backups').glob('*/decisions.sqlite3'))), 1)

    def test_unexpected_archive_path_keeps_current(self):
        self.make_archive(extra='../extra')
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Unexpected archive entry', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.root / 'extra').exists())

    def make_existing_release(self, extras=()):
        candidate = self.root / 'releases' / ('a' * 40)
        for name in FILES:
            target = candidate / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((self.payload / name).read_bytes())
        (candidate / 'app.py').chmod(0o755)
        (candidate / 'cue-core-adapter').chmod(0o755)
        for name in extras:
            target = candidate / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('unexpected', encoding='utf-8')
        return candidate

    def test_existing_release_with_matching_files_is_reused(self):
        self.make_existing_release()
        port = self.start_web()
        result = self.update(port)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.current.resolve().name, 'a' * 40)

    def test_missing_bytecode_env_fails_closed_and_preserves_current_and_db(self):
        for value in ('absent', '0'):
            with self.subTest(value=value):
                self.env['CUE_TEST_BYTECODE_ENV'] = value
                result = self.update()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('PYTHONDONTWRITEBYTECODE', result.stderr)
                self.assert_preserved()
                self.assertFalse((self.temp / 'changes').exists())
                self.assertFalse((self.temp / 'restarts').exists())
                del self.env['CUE_TEST_BYTECODE_ENV']

    def test_running_existing_release_without_pycache_is_reused_as_already_active(self):
        candidate = self.make_existing_release()
        self.current.unlink()
        self.current.symlink_to(f'releases/{candidate.name}')
        (self.temp / 'plugin').write_text(str(candidate / 'herdr-plugin'))
        port = self.start_web()
        result = self.update(port)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Already active', result.stdout)
        self.assertEqual(os.readlink(self.current), f'releases/{candidate.name}')
        self.assertEqual(self.db.read_bytes(), self.baseline)
        self.assertFalse((self.temp / 'restarts').exists())

    def test_cli_and_plugin_without_dash_b_write_no_bytecode_and_are_reused(self):
        candidate = self.make_existing_release()
        self.current.unlink()
        self.current.symlink_to(f'releases/{candidate.name}')
        (self.temp / 'plugin').write_text(str(candidate / 'herdr-plugin'))

        # 通常の CLI (current/app.py への symlink 先) を -B なしで実行する。
        listed = subprocess.run(
            [sys.executable, candidate / 'app.py', '--db', self.db, 'list'],
            check=False, text=True, capture_output=True)
        self.assertEqual(listed.returncode, 0, listed.stderr)

        # Herdr プラグインも -B なしで起動し、app の import 経路を通す。
        plugin = subprocess.run(
            [sys.executable, candidate / 'herdr-plugin/cue_plugin.py'],
            check=False, text=True, capture_output=True)
        self.assertEqual(plugin.returncode, 2)
        self.assertIn('Usage:', plugin.stderr)

        self.assertEqual(list(candidate.rglob('__pycache__')), [])
        self.assertEqual(list(candidate.rglob('*.pyc')), [])

        # 起動経路側の二重化として、プラグイン定義の両 command に -B がある。
        manifest = tomllib.loads((candidate / 'herdr-plugin/herdr-plugin.toml').read_text(encoding='utf-8'))
        commands = [action['command'] for action in manifest['actions']]
        commands.extend(pane['command'] for pane in manifest['panes'])
        for command in commands:
            self.assertEqual(command[:3], ['python3', '-B', 'cue_plugin.py'], command)

        result = self.update(self.start_web())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Already active', result.stdout)
        self.assertEqual(os.readlink(self.current), f'releases/{candidate.name}')
        self.assertEqual(self.db.read_bytes(), self.baseline)
        self.assertFalse((self.temp / 'restarts').exists())

    def test_existing_release_with_extra_file_is_rejected(self):
        self.make_existing_release(extras=('notes.txt',))
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('differs from the verified archive', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())

    def test_existing_release_with_extra_file_in_subdirectory_is_rejected(self):
        self.make_existing_release(extras=('frontend/dist/extra.js',))
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('differs from the verified archive', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())

    def test_existing_release_with_hidden_extra_file_is_rejected(self):
        self.make_existing_release(extras=('.hidden',))
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('differs from the verified archive', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())

    def test_existing_release_with_unexpected_symlink_is_rejected(self):
        candidate = self.make_existing_release()
        (candidate / 'notes.txt').symlink_to(self.payload / 'app.py')
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('differs from the verified archive', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())

    def test_existing_release_with_empty_directory_is_rejected(self):
        candidate = self.make_existing_release()
        (candidate / 'empty').mkdir()
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('differs from the verified archive', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())

    def test_incompatible_candidate_keeps_current_and_preserves_backup(self):
        (self.payload / 'app.py').write_text('raise SystemExit(1)\n', encoding='utf-8')
        self.make_archive()
        result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('CLI could not open the DB copy', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())
        self.assertEqual(len(list((self.root / 'backups').glob('*/decisions.sqlite3'))), 1)

    def test_another_update_cannot_change_current(self):
        with (self.root / '.update-release.lock').open('a') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Another release update', result.stderr)
        self.assert_preserved()


    def test_candidate_must_show_existing_decisions(self):
        request = self.temp / 'request.json'
        request.write_text(json.dumps(request_payload()), encoding='utf-8')
        subprocess.run([sys.executable, self.old / 'app.py', '--db', self.db, 'add',
                        '--file', request], check=True, stdout=subprocess.DEVNULL)
        self.baseline = self.db.read_bytes()
        app = self.payload / 'app.py'
        app.write_text(app.read_text().replace(
            '    raise SystemExit(main())',
            '    if sys.argv[-2:] == ["list", "--include-withdrawn"]:\n'
            f"        print({json.dumps(dict(decisions=[], demo=False))!r})\n"
            '        raise SystemExit(0)\n'
            '    raise SystemExit(main())',
        ))
        self.make_archive()
        result = self.update(self.start_web())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Candidate did not preserve', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())

    def test_current_changed_during_restart_is_not_reported_successful(self):
        foreign = self.root / 'releases/foreign'
        import shutil
        shutil.copytree(self.old, foreign)
        self.env['CUE_TEST_FOREIGN_RESTART'] = '1'
        result = self.update(self.start_web())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('current changed outside this update', result.stderr)
        self.assertEqual(self.current.resolve(), foreign.resolve())
        self.assertEqual(len((self.temp / 'restarts').read_text().splitlines()), 1)

    def test_same_running_pid_after_restart_is_not_success(self):
        self.env['CUE_TEST_RESTART_NOOP'] = '1'
        result = self.update(self.start_web())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('LaunchAgent did not start a new process', result.stderr)
        self.assertIn('Restored previous current link', result.stderr)
        self.assert_preserved()

    def test_matching_web_from_another_process_is_not_success(self):
        self.env['CUE_TEST_UNBOUND_RESTART'] = '1'
        result = self.update(self.start_web())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Cue LaunchAgent does not own the Web listener', result.stderr)
        self.assertIn('Restored previous current link', result.stderr)
        self.assert_preserved()

    def test_wrong_launch_agent_is_not_restarted(self):
        self.env['CUE_TEST_WRONG_SERVICE'] = '1'
        result = self.update(self.start_web())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('LaunchAgent', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())
        self.assertFalse((self.temp / 'restarts').exists())


    def update_at_replace(self, fault):
        port = self.start_web()
        return self.update(port, ('-c', """
import os
from pathlib import Path
import runpy
import signal
import sys

fault = sys.argv.pop(1)
updater = sys.argv.pop(1)
real_replace = os.replace

def replace(source, destination, *args, **kwargs):
    if Path(source).name == 'current-next' and Path(destination).name == 'current':
        os.replace = real_replace
        if fault == 'before':
            raise OSError('injected rename failure')
        real_replace(source, destination, *args, **kwargs)
        signal.raise_signal(signal.SIGINT)
        return
    return real_replace(source, destination, *args, **kwargs)

os.replace = replace
runpy.run_path(updater, run_name='__main__')
""", fault))

    def test_interrupt_after_atomic_replace_restores_previous_current(self):
        result = self.update_at_replace('after')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Restored previous current link', result.stderr)
        self.assertIn('interrupted', result.stderr)
        self.assert_preserved()

    def test_failed_replace_keeps_previous_without_restarting(self):
        result = self.update_at_replace('before')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('injected rename failure', result.stderr)
        self.assert_preserved()
        self.assertFalse((self.temp / 'changes').exists())
        self.assertFalse((self.temp / 'restarts').exists())

    def test_unpack_sets_executable_bit_on_cue_core_adapter_and_reused_candidate_checks_x_ok(self):
        import importlib.util
        import stat

        spec = importlib.util.spec_from_file_location('update_release_mod', UPDATER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Build an archive where cue-core-adapter is stored as 0o644 inside tar
        (self.payload / 'cue-core-adapter').chmod(0o644)
        self.make_archive()
        dest = self.temp / 'unpacked_dest'
        mod.unpack(self.archive, dest)
        adapter_path = dest / 'cue-core-adapter'
        self.assertTrue(os.access(adapter_path, os.X_OK))
        self.assertEqual(stat.S_IMODE(adapter_path.stat().st_mode), 0o755)

        # Legacy pre-adapter archive (without cue-core-adapter) must be accepted by unpack & full update
        legacy_archive = self.temp / 'legacy-no-adapter.tar.gz'
        legacy_files = [name for name in FILES if name != 'cue-core-adapter']
        with tarfile.open(legacy_archive, 'w:gz') as archive:
            for name in legacy_files:
                archive.add(self.payload / name, arcname=name)
        legacy_dest = self.temp / 'unpacked_legacy'
        mod.unpack(legacy_archive, legacy_dest)
        self.assertTrue(os.access(legacy_dest / 'app.py', os.X_OK))
        self.assertFalse((legacy_dest / 'cue-core-adapter').exists())

        # Missing a base required file (e.g. cue_tui.py) must still fail unpack
        bad_archive = self.temp / 'missing-tui.tar.gz'
        with tarfile.open(bad_archive, 'w:gz') as archive:
            for name in FILES:
                if name != 'cue_tui.py':
                    archive.add(self.payload / name, arcname=name)
        with self.assertRaises(mod.UpdateError):
            mod.unpack(bad_archive, self.temp / 'unpacked_missing')

        # Existing candidate directory with non-executable cue-core-adapter must be rejected for new-format archive
        existing_candidate = self.root / 'releases' / ('a' * 40)
        shutil.copytree(dest, existing_candidate)
        (existing_candidate / 'cue-core-adapter').chmod(0o644)
        port = self.start_web()
        result = self.update(port)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('differs from the verified archive', result.stderr)
        self.assert_preserved()

    def test_pre_adapter_release_archive_full_update_succeeds(self):
        legacy_files = [name for name in FILES if name != 'cue-core-adapter']
        with tarfile.open(self.archive, 'w:gz') as archive:
            for name in legacy_files:
                archive.add(self.payload / name, arcname=name)
        self.checksum.write_text(
            hashlib.sha256(self.archive.read_bytes()).hexdigest()
            + f'  {ARCHIVE_NAME}\n', encoding='ascii')
        port = self.start_web()
        result = self.update(port)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.current.resolve().name, 'a' * 40)
        self.assertFalse((self.current.resolve() / 'cue-core-adapter').exists())


class ArchiveNameTest(unittest.TestCase):
    def test_supported_platforms(self):
        cases = {
            ('Darwin', 'arm64'): 'decision-inbox-darwin-arm64.tar.gz',
            ('Linux', 'aarch64'): 'decision-inbox-linux-aarch64.tar.gz',
            ('Linux', 'x86_64'): 'decision-inbox-linux-x86_64.tar.gz',
        }
        for (system, machine), expected in cases.items():
            with self.subTest(system=system, machine=machine):
                self.assertEqual(UPDATER_MODULE.archive_name(system, machine), expected)

    def test_unsupported_platforms_fail_closed(self):
        for system, machine in (('Darwin', 'x86_64'), ('FreeBSD', 'amd64'),
                                ('Linux', 'armv7l'), ('Windows', 'AMD64')):
            with self.subTest(system=system, machine=machine):
                with self.assertRaises(UPDATER_MODULE.UpdateError):
                    UPDATER_MODULE.archive_name(system, machine)


if __name__ == '__main__':
    unittest.main()
