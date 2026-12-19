import contextlib
import errno
import io
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import app  # noqa: E402
import cue_otel  # noqa: E402
from test_app import StoreTestCase, isolated_env  # noqa: E402
from test_checks import _cleanup_pid_file, _wait_pid_stopped  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def _git(repo, *args):
    result = subprocess.run(
        ['git', '-C', str(repo), *args],
        capture_output=True, text=True, check=True, timeout=10,
    )
    return result.stdout.strip()


def _write_exec(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _find_cargo():
    cargo = shutil.which('cargo')
    if cargo:
        return cargo
    candidate = Path.home() / '.cargo' / 'bin' / 'cargo'
    if candidate.is_file():
        return str(candidate)
    return None


def _extract_adapter_executable(cargo_json_stdout):
    executable = None
    for line in cargo_json_stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict) or msg.get('reason') != 'compiler-artifact':
            continue
        target = msg.get('target') or {}
        if target.get('name') == 'cue-core-adapter' and 'bin' in (target.get('kind') or ()):
            if msg.get('executable'):
                executable = msg['executable']
    return executable


def _ensure_current_adapter(root=ROOT):
    cargo = _find_cargo()
    if cargo is not None:
        manifest = root / 'core-rs' / 'Cargo.toml'
        build = subprocess.run(
            [
                cargo, 'build', '--manifest-path', str(manifest),
                '-p', 'cue-core-adapter', '--locked', '--message-format=json',
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if build.returncode != 0:
            raise AssertionError(f'cargo build failed:\n{build.stdout}\n{build.stderr}')
        exe = _extract_adapter_executable(build.stdout)
        if not exe:
            raise AssertionError(
                f'cue-core-adapter executable missing in cargo JSON output:\n{build.stdout}\n{build.stderr}'
            )
        bin_path = Path(exe)
        if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
            raise AssertionError(f'built adapter binary missing or not executable: {bin_path}')
        return bin_path
    for candidate in (
        root / 'core-rs' / 'target' / 'release' / 'cue-core-adapter',
        root / 'cue-core-adapter',
        root / 'core-rs' / 'target' / 'debug' / 'cue-core-adapter',
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


class FakeClock:
    def __init__(self, wall=1_700_000_000.0, mono=1000.0):
        self.wall = float(wall)
        self.mono = float(mono)

    def now(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += float(seconds)
        self.mono += float(seconds)


class CoreEngineConfigTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in ('DECISION_INBOX_CORE_ADAPTER', 'CUE_CHECKS_CONFIG', 'CUE_RUN_INBOX_BIN', 'CUE_CHECK_NOW'):
            os.environ.pop(key, None)

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test User')
        self.config = self.repo / 'checks.toml'
        _write_exec(self.repo / 'scripts' / 'ok.sh', '#!/bin/sh\nexit 0\n')
        _git(self.repo, 'add', 'scripts/ok.sh')
        _git(self.repo, 'commit', '-m', 'init script')

    def _commit_toml(self, toml_text):
        self.config.write_text(toml_text, encoding='utf-8')
        _git(self.repo, 'add', 'checks.toml')
        _git(self.repo, 'commit', '-m', 'update checks.toml')

    def test_parse_core_engine_config_defaults_and_strict_validation(self):
        expected_default = {k: 'python' for k in app.CORE_ENGINE_KEYS}
        self.assertEqual(app.parse_core_engine_config(None), expected_default)
        self.assertEqual(app.parse_core_engine_config({}), expected_default)

        partial = app.parse_core_engine_config({'c1': 'rust', 'c11': 'rust', 'c12': 'python'})
        self.assertEqual(
            partial,
            {'c1': 'rust', 'c2': 'python', 'c3': 'python', 'c4_c8': 'python', 'c10': 'python', 'c11': 'rust', 'c12': 'python'},
        )

        all_rust = app.parse_core_engine_config({k: 'rust' for k in app.CORE_ENGINE_KEYS})
        self.assertEqual(all_rust, {k: 'rust' for k in app.CORE_ENGINE_KEYS})

        for bad_raw in ('rust', ['rust'], 1, True):
            with self.assertRaises(app.CheckConfigError):
                app.parse_core_engine_config(bad_raw)

        for bad_dict in (
            {'c9': 'rust'},
            {'unknown': 'python'},
            {'c1': 'shadow'},
            {'c2': 'RUST'},
            {'c3': ''},
            {'c4_c8': True},
            {'c10': 1},
            {'c11': 1.5},
            {'c12': ['rust']},
            {'c1': {}},
        ):
            with self.assertRaises(app.CheckConfigError):
                app.parse_core_engine_config(bad_dict)

    def test_load_and_validate_checks_config_handles_core_engine(self):
        # 節なし・空テーブル・一部キーの受け入れ
        self._commit_toml('checks = []\n')
        _, _, _, _, ce_absent = app.load_and_validate_checks_config(self.config)
        self.assertEqual(ce_absent, {k: 'python' for k in app.CORE_ENGINE_KEYS})

        self._commit_toml('checks = []\n\n[core_engine]\n')
        _, _, _, _, ce_empty = app.load_and_validate_checks_config(self.config)
        self.assertEqual(ce_empty, {k: 'python' for k in app.CORE_ENGINE_KEYS})

        self._commit_toml('checks = []\n\n[core_engine]\nc2 = "rust"\nc4_c8 = "rust"\n')
        _, _, _, _, ce_partial = app.load_and_validate_checks_config(self.config)
        self.assertEqual(ce_partial['c2'], 'rust')
        self.assertEqual(ce_partial['c4_c8'], 'rust')
        self.assertEqual(ce_partial['c1'], 'python')

        # 未知キー・未知値・型違いは CheckConfigError
        for bad_toml in (
            'checks = []\ncore_engine = "rust"\n',
            'checks = []\n\n[core_engine]\nc9 = "rust"\n',
            'checks = []\n\n[core_engine]\nc2 = "shadow"\n',
            'checks = []\n\n[core_engine]\nc2 = true\n',
            'checks = []\n\n[core_engine]\nc2 = 1\n',
        ):
            self._commit_toml(bad_toml)
            with self.assertRaises(app.CheckConfigError):
                app.load_and_validate_checks_config(self.config)

    def test_lightweight_loader_falls_back_to_python_on_all_errors(self):
        # git 外の通常ディレクトリでも動く
        plain_toml = self.root / 'plain.toml'
        plain_toml.write_text('checks = []\n\n[core_engine]\nc11 = "rust"\nc12 = "rust"\n', encoding='utf-8')
        loaded = app.load_core_engine_config(plain_toml)
        self.assertEqual(loaded['c11'], 'rust')
        self.assertEqual(loaded['c12'], 'rust')
        self.assertEqual(loaded['c1'], 'python')

        expected_python = {k: 'python' for k in app.CORE_ENGINE_KEYS}
        self.assertEqual(app.load_core_engine_config(None), expected_python)
        self.assertEqual(app.load_core_engine_config(self.root / 'missing.toml'), expected_python)

        bad_toml = self.root / 'bad.toml'
        bad_toml.write_text('this = [not valid toml\n', encoding='utf-8')
        self.assertEqual(app.load_core_engine_config(bad_toml), expected_python)

        invalid_value_toml = self.root / 'invalid_val.toml'
        invalid_value_toml.write_text('[core_engine]\nc11 = "rust"\nc12 = "shadow"\n', encoding='utf-8')
        self.assertEqual(app.load_core_engine_config(invalid_value_toml), expected_python)

        unknown_key_toml = self.root / 'unknown_key.toml'
        unknown_key_toml.write_text('[core_engine]\nc11 = "rust"\nunknown = "rust"\n', encoding='utf-8')
        self.assertEqual(app.load_core_engine_config(unknown_key_toml), expected_python)

    def test_m1_non_regular_config_does_not_block(self):
        fifo_path = self.root / 'fifo.toml'
        os.mkfifo(fifo_path)
        res = subprocess.run(
            [
                sys.executable, '-c',
                'import json, sys; sys.path.insert(0, sys.argv[1]); import app; print(json.dumps(app.load_core_engine_config(sys.argv[2])))',
                str(ROOT), str(fifo_path),
            ],
            capture_output=True, text=True, timeout=1.5,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout), {k: 'python' for k in app.CORE_ENGINE_KEYS})

        # Strict loader also rejects FIFO without blocking
        self._commit_toml('checks = []\n')
        fifo_strict = self.repo / 'fifo_strict.toml'
        os.mkfifo(fifo_strict)
        with self.assertRaises(app.CheckConfigError):
            app.load_and_validate_checks_config(fifo_strict)

        # Even if path is swapped to a FIFO after git checkout/status checks and before strict read, strict loader must not block
        swap_code = """
import os, pathlib, sys
sys.path.insert(0, sys.argv[1])
import app
cfg = pathlib.Path(sys.argv[2])
orig_git = app._run_git_checked
def swapped_git(args, *a, **kw):
    out = orig_git(args, *a, **kw)
    if args and args[0] == 'status':
        cfg.unlink()
        os.mkfifo(cfg)
    return out
app._run_git_checked = swapped_git
try:
    app.load_and_validate_checks_config(cfg)
except app.CheckConfigError as exc:
    msg = str(exc)
    if 'checks.toml の読み込みに失敗しました' not in msg or 'not a regular file' not in msg:
        sys.stderr.write(f'unexpected CheckConfigError: {msg}\\n')
        sys.exit(2)
    sys.exit(0)
sys.exit(1)
"""
        res_strict = subprocess.run(
            [sys.executable, '-c', swap_code, str(ROOT), str(self.config)],
            capture_output=True, text=True, timeout=1.5,
        )
        self.assertEqual(res_strict.returncode, 0, res_strict.stderr)


class _TrackedPipeStream:
    """os.fdopen で所有権を引き継いだパイプ stream の close 回数と EBADF を記録する。"""

    def __init__(self, fd, mode):
        self.fd = fd
        self._raw = os.fdopen(fd, mode, buffering=0)
        self._lock = threading.Lock()
        self.close_calls = 0
        self.underlying_closes = 0
        self.close_errors = []

    def close(self):
        with self._lock:
            self.close_calls += 1
            was_closed = self._raw.closed
            try:
                self._raw.close()
            except OSError as exc:
                self.close_errors.append(exc)
                raise
            if not was_closed:
                self.underlying_closes += 1

    def __getattr__(self, name):
        return getattr(self._raw, name)


class _FakeAdapterProcess:
    """_invoke_core_adapter の境界試験用プロセススタブ。"""

    def __init__(self, pid, stdin, stdout, stderr, *, returncode=0, wait_fn=None):
        self.pid = pid
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self._wait_fn = wait_fn

    def wait(self, timeout=None):
        if self._wait_fn is not None:
            return self._wait_fn(timeout)
        return self.returncode

    def poll(self):
        return self.returncode


class CoreAdapterGlueTests(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in ('DECISION_INBOX_CORE_ADAPTER', 'CUE_CHECKS_CONFIG', 'CUE_RUN_INBOX_BIN', 'CUE_CHECK_NOW'):
            os.environ.pop(key, None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_resolve_core_adapter_path(self):
        self.assertEqual(app.resolve_core_adapter_path(), app.ROOT / 'cue-core-adapter')
        custom = self.root / 'custom-adapter'
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(custom)
        self.assertEqual(app.resolve_core_adapter_path(), custom)

    def test_adapter_error_conditions_and_bounded_process_group_cleanup(self):
        # 1. Binary missing
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.root / 'missing-adapter')
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

        # 2. Non-executable binary
        non_exec = self.root / 'non-exec'
        non_exec.write_text('#!/bin/sh\necho "{}"\n', encoding='utf-8')
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(non_exec)
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

        # 3. Non-zero exit code
        fail_bin = self.root / 'fail-bin'
        _write_exec(fail_bin, '#!/bin/sh\necho "bad err" >&2\necho \'{"ok":false,"error":{"code":"x","message":"y"}}\'\nexit 1\n')
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(fail_bin)
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

        # 4. Invalid JSON / non-object JSON / NaN / ok=false
        for body in ('{not json', '[]', '{"ok":true,"op":"due_info"}{"extra":1}', '{"ok":true,"op":"due_info","x":NaN}', '{"ok":false,"error":{"code":"bad","message":"no"}}', '{"ok":true,"op":"other"}'):
            stub = self.root / 'bad-json-bin'
            _write_exec(stub, f'#!/usr/bin/env python3\nimport sys; sys.stdin.read(); print({body!r})\n')
            os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub)
            with self.assertRaises(app.CoreAdapterError):
                app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

        # 5. Timeout kills entire process group including grandchildren (zombie-aware, no silent skip)
        pid_file = self.root / 'grandchild.pid'
        self.addCleanup(_cleanup_pid_file, pid_file)
        hang_stub = self.root / 'hang-stub'
        _write_exec(
            hang_stub,
            f"""#!/usr/bin/env python3
import os, subprocess, sys, time
sys.stdin.read()
proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
tmp_pid = {str(pid_file)!r} + '.tmp'
with open(tmp_pid, 'w', encoding='utf-8') as fh:
    fh.write(str(proc.pid))
os.replace(tmp_pid, {str(pid_file)!r})
time.sleep(60)
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(hang_stub)
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=0.6)
        self.assertTrue(pid_file.exists(), 'hang_stub did not spawn grandchild before timeout')
        gc_pid = int(pid_file.read_text(encoding='utf-8').strip())
        self.assertTrue(_wait_pid_stopped(gc_pid, timeout=2.0), f'grandchild pid {gc_pid} survived adapter timeout')

    def test_f11_adapter_exit_zero_reaps_grandchildren_holding_stdin_and_stdout(self):
        # (a) Grandchild holds stdout + stdin open after parent exits 0
        pid_stdout = self.root / 'gc_stdout.pid'
        self.addCleanup(_cleanup_pid_file, pid_stdout)
        stub_stdout = self.root / 'stub-gc-stdout'
        _write_exec(
            stub_stdout,
            f"""#!/usr/bin/env python3
import json, os, subprocess, sys, time
sys.stdin.read()
proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
tmp_pid = {str(pid_stdout)!r} + '.tmp'
with open(tmp_pid, 'w', encoding='utf-8') as fh:
    fh.write(str(proc.pid))
os.replace(tmp_pid, {str(pid_stdout)!r})
sys.stdout.write(json.dumps({{'ok': True, 'op': 'due_info'}}))
sys.stdout.flush()
sys.exit(0)
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub_stdout)
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=2.0)
        self.assertTrue(pid_stdout.exists())
        gc_pid1 = int(pid_stdout.read_text(encoding='utf-8').strip())
        self.assertTrue(_wait_pid_stopped(gc_pid1, timeout=2.0), f'grandchild {gc_pid1} holding stdout survived')

        # (b) Grandchild holds stdin open (closes stdout/stderr) with large payload blocking stdin writer
        pid_stdin_large = self.root / 'gc_stdin_large.pid'
        self.addCleanup(_cleanup_pid_file, pid_stdin_large)
        stub_stdin_large = self.root / 'stub-gc-stdin-large'
        _write_exec(
            stub_stdin_large,
            f"""#!/usr/bin/env python3
import json, os, subprocess, sys, time
proc = subprocess.Popen(
    [sys.executable, '-c', 'import time; time.sleep(60)'],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
tmp_pid = {str(pid_stdin_large)!r} + '.tmp'
with open(tmp_pid, 'w', encoding='utf-8') as fh:
    fh.write(str(proc.pid))
os.replace(tmp_pid, {str(pid_stdin_large)!r})
sys.stdout.write(json.dumps({{'ok': True, 'op': 'due_info'}}))
sys.stdout.flush()
sys.exit(0)
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub_stdin_large)
        large_payload = {'op': 'due_info', 'pad': 'x' * (512 * 1024)}
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter(large_payload, op='due_info', timeout=2.0)
        self.assertTrue(pid_stdin_large.exists())
        gc_pid2 = int(pid_stdin_large.read_text(encoding='utf-8').strip())
        self.assertTrue(_wait_pid_stopped(gc_pid2, timeout=2.0), f'grandchild {gc_pid2} holding stdin survived')

        # (c) Grandchild holds stdin open (closes stdout/stderr) with small payload
        pid_stdin_small = self.root / 'gc_stdin_small.pid'
        self.addCleanup(_cleanup_pid_file, pid_stdin_small)
        stub_stdin_small = self.root / 'stub-gc-stdin-small'
        _write_exec(
            stub_stdin_small,
            f"""#!/usr/bin/env python3
import json, os, subprocess, sys, time
proc = subprocess.Popen(
    [sys.executable, '-c', 'import time; time.sleep(60)'],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
tmp_pid = {str(pid_stdin_small)!r} + '.tmp'
with open(tmp_pid, 'w', encoding='utf-8') as fh:
    fh.write(str(proc.pid))
os.replace(tmp_pid, {str(pid_stdin_small)!r})
sys.stdout.write(json.dumps({{'ok': True, 'op': 'due_info'}}))
sys.stdout.flush()
sys.exit(0)
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub_stdin_small)
        app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=2.0)
        self.assertTrue(pid_stdin_small.exists())
        gc_pid3 = int(pid_stdin_small.read_text(encoding='utf-8').strip())
        self.assertTrue(_wait_pid_stopped(gc_pid3, timeout=2.0), f'grandchild {gc_pid3} holding stdin (small) survived')

    def _open_controlled_pipes(self):
        # 所有権を分離する:
        # - 子側端 (in_r, out_w, err_w) はテストが raw fd として所有し、1 回だけ os.close する。
        # - 親側端 (in_w, out_r, err_r) は os.fdopen へ所有権を移し、raw os.close は呼ばず stream.close() のみで閉じる。
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        child_fds = [in_r, out_w, err_w]
        parent_pending = [in_w, out_r, err_r]
        child_closes = {fd: 0 for fd in child_fds}
        streams = []
        spawned_threads = []

        def close_child_ends():
            errors = []
            while child_fds:
                fd = child_fds.pop()
                try:
                    os.close(fd)
                    child_closes[fd] += 1
                except OSError as exc:
                    errors.append((fd, exc))
            if errors:
                raise AssertionError(f'unexpected os.close errors on child pipe fds: {errors!r}')

        def cleanup_pipes():
            cleanup_errors = []
            try:
                close_child_ends()
            except BaseException as exc:
                cleanup_errors.append(exc)
            for thread in spawned_threads:
                if thread.ident is not None:
                    thread.join(timeout=2.0)
            while parent_pending:
                fd = parent_pending.pop()
                try:
                    os.close(fd)
                except OSError as exc:
                    cleanup_errors.append(exc)
            for stream in streams:
                if not stream.closed:
                    try:
                        stream.close()
                    except OSError as exc:
                        cleanup_errors.append(exc)
            self.assertEqual(cleanup_errors, [], f'pipe cleanup errors: {cleanup_errors!r}')
            for thread in spawned_threads:
                self.assertFalse(thread.is_alive(), 'pipe worker thread remained alive after test cleanup')
            for fd, count in child_closes.items():
                self.assertEqual(count, 1, f'child pipe fd {fd} closed {count} times')
            for stream in streams:
                self.assertTrue(stream.closed, f'parent pipe stream fd {stream.fd} remained open')
                self.assertEqual(stream.close_errors, [], f'parent pipe fd {stream.fd} close errors: {stream.close_errors!r}')
                self.assertEqual(stream.underlying_closes, 1, f'parent pipe fd {stream.fd} closed {stream.underlying_closes} times')

        self.addCleanup(cleanup_pipes)

        def wrap_parent(fd, mode):
            stream = _TrackedPipeStream(fd, mode)
            parent_pending.remove(fd)
            streams.append(stream)
            return stream

        stdin = wrap_parent(in_w, 'wb')
        stdout = wrap_parent(out_r, 'rb')
        stderr = wrap_parent(err_r, 'rb')
        return stdin, stdout, stderr, close_child_ends, spawned_threads

    @contextlib.contextmanager
    def _spy_pipe_threads(self, spawned, *, fail_on_call=None, fail_on_init=None):
        orig_thread_cls = threading.Thread
        orig_start = orig_thread_cls.start
        init_calls = [0]
        start_calls = [0]

        def spy_init(*args, **kwargs):
            if kwargs.get('target') in (app._write_stdin_pipe, app._drain_pipe):
                init_calls[0] += 1
                if fail_on_init is not None and init_calls[0] == fail_on_init:
                    raise MemoryError('simulated thread allocation failure')
            return orig_thread_cls(*args, **kwargs)

        def spy_start(thread_self, *args, **kwargs):
            is_pipe_worker = getattr(thread_self, '_target', None) in (app._write_stdin_pipe, app._drain_pipe)
            if is_pipe_worker:
                start_calls[0] += 1
                if fail_on_call is not None and start_calls[0] == fail_on_call:
                    raise RuntimeError('simulated thread launch failure')
            res = orig_start(thread_self, *args, **kwargs)
            if is_pipe_worker:
                spawned.append(thread_self)
            return res

        with contextlib.ExitStack() as stack:
            if fail_on_init is not None:
                stack.enter_context(mock.patch.object(app.threading, 'Thread', spy_init))
            stack.enter_context(mock.patch.object(orig_thread_cls, 'start', spy_start))
            yield

    def _assert_streams_closed_once(self, *streams):
        for stream in streams:
            self.assertTrue(stream.closed, f'parent pipe stream fd {stream.fd} remained open')
            self.assertEqual(stream.close_calls, 1, f'parent pipe fd {stream.fd} close_calls={stream.close_calls}')
            self.assertEqual(stream.underlying_closes, 1, f'parent pipe fd {stream.fd} closed {stream.underlying_closes} times')
            self.assertEqual(stream.close_errors, [], f'parent pipe fd {stream.fd} close errors: {stream.close_errors!r}')

    def test_m2_adapter_pipe_join_shares_single_deadline_within_real_deadline(self):
        # Controlled leader + real OS pipes: leader exits 0 immediately while pipes stay open,
        # deterministically exercising the pipe-join path without child-process startup jitter.
        stdin_stream, stdout_stream, stderr_stream, _close_child_ends, spawned_threads = self._open_controlled_pipes()
        proc = _FakeAdapterProcess(999_999, stdin_stream, stdout_stream, stderr_stream, returncode=0)

        cleanup_calls = []
        join_timeouts = []
        orig_join = threading.Thread.join

        def spy_join(thread_self, timeout=None):
            if timeout is not None:
                join_timeouts.append(float(timeout))
            return orig_join(thread_self, timeout=timeout)

        stub_bin = self.root / 'stub-controlled'
        _write_exec(stub_bin, '#!/bin/sh\nexit 0\n')
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub_bin)
        large_payload = {'op': 'due_info', 'pad': 'x' * (512 * 1024)}
        timeout_val = 0.25

        with mock.patch.object(app.subprocess, 'Popen', return_value=proc), \
                mock.patch.object(app, '_terminate_process_group', side_effect=lambda *a, **kw: cleanup_calls.append(a)), \
                mock.patch.object(app, '_pgid_alive', return_value=False), \
                self._spy_pipe_threads(spawned_threads), \
                mock.patch.object(threading.Thread, 'join', spy_join):
            t0 = time.monotonic()
            with self.assertRaises(app.CoreAdapterError) as ctx:
                app._invoke_core_adapter(large_payload, op='due_info', timeout=timeout_val)
            elapsed = time.monotonic() - t0

        self.assertIs(type(ctx.exception), app.CoreAdapterError)
        self.assertIn('kept stdin/stdout/stderr open after process exit', str(ctx.exception))
        self.assertEqual(len(spawned_threads), 3)
        self.assertGreaterEqual(len(cleanup_calls), 1)
        self.assertGreaterEqual(len(join_timeouts), 1)
        self.assertLessEqual(sum(join_timeouts), timeout_val + 0.02, f'join timeouts {join_timeouts} were not bounded by shared deadline')
        self.assertLessEqual(elapsed, timeout_val + 0.05, f'elapsed {elapsed:.3f}s exceeded real_deadline + 50ms')

    def test_m2_adapter_pipe_cleanup_no_leak_or_double_close_on_boundaries(self):
        stub_bin = self.root / 'stub-boundary'
        _write_exec(stub_bin, '#!/bin/sh\nexit 0\n')
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub_bin)

        # 1. Deadline elapsed (TimeoutExpired -> _terminate_process_group closes child ends)
        with self.subTest('timeout_expired'):
            stdin_s, stdout_s, stderr_s, close_child_ends, spawned = self._open_controlled_pipes()

            def wait_timeout(timeout=None):
                raise subprocess.TimeoutExpired(cmd=['stub'], timeout=timeout)

            proc = _FakeAdapterProcess(999_991, stdin_s, stdout_s, stderr_s, returncode=None, wait_fn=wait_timeout)
            with mock.patch.object(app.subprocess, 'Popen', return_value=proc), \
                    mock.patch.object(app, '_terminate_process_group', side_effect=lambda *_a, **_kw: close_child_ends()), \
                    self._spy_pipe_threads(spawned):
                with self.assertRaises(app.CoreAdapterTimeoutError):
                    app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=0.2)

            self.assertEqual(len(spawned), 3)
            self._assert_streams_closed_once(stdin_s, stdout_s, stderr_s)

        # 2. Adapter abnormal exit (non-zero returncode)
        with self.subTest('abnormal_exit'):
            stdin_s, stdout_s, stderr_s, close_child_ends, spawned = self._open_controlled_pipes()
            proc = _FakeAdapterProcess(
                999_992, stdin_s, stdout_s, stderr_s, returncode=1,
                wait_fn=lambda _timeout=None: (close_child_ends(), 1)[1],
            )
            with mock.patch.object(app.subprocess, 'Popen', return_value=proc), \
                    mock.patch.object(app, '_pgid_alive', return_value=False), \
                    self._spy_pipe_threads(spawned):
                with self.assertRaises(app.CoreAdapterError) as ctx:
                    app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=0.5)

            self.assertIn('exited with code 1', str(ctx.exception))
            self.assertEqual(len(spawned), 3)
            self._assert_streams_closed_once(stdin_s, stdout_s, stderr_s)

        # 3. Fail-closed on stdout pipe OSError / ValueError (must not succeed even if returncode == 0)
        for subtest_name, read_exc in (
            ('pipe_read_error_fail_closed', OSError(errno.EIO, 'pipe read failed')),
            ('pipe_read_value_error_fail_closed', ValueError('I/O operation on closed file.')),
        ):
            with self.subTest(subtest_name):
                stdin_s, stdout_s, stderr_s, close_child_ends, spawned = self._open_controlled_pipes()
                stdout_s.read = mock.MagicMock(side_effect=read_exc)
                proc = _FakeAdapterProcess(
                    999_993, stdin_s, stdout_s, stderr_s, returncode=0,
                    wait_fn=lambda _timeout=None: (close_child_ends(), 0)[1],
                )
                with mock.patch.object(app.subprocess, 'Popen', return_value=proc), \
                        mock.patch.object(app, '_pgid_alive', return_value=False), \
                        self._spy_pipe_threads(spawned):
                    with self.assertRaises(app.CoreAdapterError) as ctx:
                        app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=0.5)

                self.assertIn('failed to read complete stdout', str(ctx.exception))
                self.assertEqual(len(spawned), 3)
                self._assert_streams_closed_once(stdin_s, stdout_s, stderr_s)

        # 4. Thread-start failure cleans up process group, started threads, and unstarted stream
        with self.subTest('thread_start_failure'):
            stdin_s, stdout_s, stderr_s, close_child_ends, spawned = self._open_controlled_pipes()
            proc = _FakeAdapterProcess(999_994, stdin_s, stdout_s, stderr_s, returncode=None)
            with mock.patch.object(app.subprocess, 'Popen', return_value=proc), \
                    mock.patch.object(app, '_terminate_process_group', side_effect=lambda *_a, **_kw: close_child_ends()), \
                    self._spy_pipe_threads(spawned, fail_on_call=3):
                with self.assertRaises(RuntimeError):
                    app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=0.5)

            self.assertEqual(len(spawned), 2)
            self._assert_streams_closed_once(stdin_s, stdout_s, stderr_s)

        # 5. Thread-creation failure cleans up process group and streams even with uncreated (None) threads
        with self.subTest('thread_init_failure'):
            stdin_s, stdout_s, stderr_s, close_child_ends, spawned = self._open_controlled_pipes()
            proc = _FakeAdapterProcess(999_995, stdin_s, stdout_s, stderr_s, returncode=None)
            terminate_calls = []

            def spy_terminate(*_a, **_kw):
                terminate_calls.append(1)
                close_child_ends()

            with mock.patch.object(app.subprocess, 'Popen', return_value=proc), \
                    mock.patch.object(app, '_terminate_process_group', side_effect=spy_terminate), \
                    self._spy_pipe_threads(spawned, fail_on_init=2):
                with self.assertRaises(MemoryError):
                    app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=0.5)

            self.assertEqual(len(terminate_calls), 1)
            self.assertEqual(len(spawned), 0)
            self._assert_streams_closed_once(stdin_s, stdout_s, stderr_s)

    def test_d5_adapter_exit_zero_with_open_pipes_cleans_up_process_group(self):
        pid_file = self.root / 'gc_d5.pid'
        self.addCleanup(_cleanup_pid_file, pid_file)
        stub = self.root / 'stub-gc-d5'
        _write_exec(
            stub,
            f"""#!/bin/sh
sleep 60 &
gc_pid=$!
printf '%s' "$gc_pid" > {str(pid_file)!r}.tmp
mv {str(pid_file)!r}.tmp {str(pid_file)!r}
printf '{{"ok":true,"op":"due_info"}}'
exit 0
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub)
        large_payload = {'op': 'due_info', 'pad': 'x' * (512 * 1024)}
        with self.assertRaises(app.CoreAdapterError) as ctx:
            app._invoke_core_adapter(large_payload, op='due_info', timeout=2.0)
        self.assertIs(type(ctx.exception), app.CoreAdapterError)
        self.assertIn('kept stdin/stdout/stderr open after process exit', str(ctx.exception))
        self.assertTrue(pid_file.exists())
        gc_pid = int(pid_file.read_text(encoding='utf-8').strip())
        self.assertTrue(_wait_pid_stopped(gc_pid, timeout=2.0), f'grandchild {gc_pid} survived')


class CoreEngineStubRoutingTests(StoreTestCase):
    def _db_invariant_options(self):
        # check_tasks のみを直接 INSERT して check_event_keys の SQL 絞込みを検査するテストは親 tasks 行を作らない
        if self._testMethodName == 'test_f5_snapshot_sql_filtering_for_event_keys_list_wake_and_stagnation':
            return {'ignore_orphan_check_tasks': True}
        return {}

    def setUp(self):
        self._env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in ('DECISION_INBOX_CORE_ADAPTER', 'CUE_CHECKS_CONFIG', 'CUE_RUN_INBOX_BIN', 'CUE_CHECK_NOW'):
            os.environ.pop(key, None)

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'cue.sqlite3'
        self.repo = self.root / 'agents-main'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test User')
        self.config = self.repo / 'checks.toml'
        self.stub_log = self.root / 'stub-calls.jsonl'
        self.stub_bin = self.root / 'stub-adapter'
        self.wake_log = self.root / 'wake.jsonl'
        self.run_inbox = self.root / 'fake-run-inbox.sh'
        self._install_fake_run_inbox()

    def _install_fake_run_inbox(self):
        _write_exec(
            self.run_inbox,
            f"""#!/usr/bin/env python3
import json, sys
with open({str(self.wake_log)!r}, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps(sys.argv[1:]) + '\\n')
cmd = sys.argv[1] if len(sys.argv) > 1 else ''
if cmd == 'active':
    print('run-stub-1')
""",
        )

    def _commit_config(self, toml_text, scripts=None):
        if scripts:
            for rel, body in scripts.items():
                _write_exec(self.repo / rel, body)
                _git(self.repo, 'add', rel)
        self.config.write_text(toml_text, encoding='utf-8')
        _git(self.repo, 'add', 'checks.toml')
        _git(self.repo, 'commit', '-m', 'commit config')

    def _install_stub(self, *, fail_op=None, custom_handlers=None):
        handlers_json = json.dumps(custom_handlers or {})
        _write_exec(
            self.stub_bin,
            f"""#!/usr/bin/env python3
import base64, json, sys

log_path = {str(self.stub_log)!r}
fail_op = {fail_op!r}
custom = json.loads({handlers_json!r})
req = json.load(sys.stdin)
op = req.get('op') or ('difftest_run' if 'schema' in req and 'run' in req else 'unknown')
with open(log_path, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps({{'op': op, 'req': req}}) + '\\n')

if fail_op == op:
    sys.stderr.write(f'stub failed on {{op}}\\n')
    print(json.dumps({{'ok': False, 'error': {{'code': 'stub_fail', 'message': f'forced fail on {{op}}'}}}}))
    sys.exit(1)

if op in custom:
    print(json.dumps(custom[op]))
    sys.exit(0)

if op == 'validate_config':
    cfg = req['config']
    ce = {{'c1': 'python', 'c2': 'python', 'c3': 'python', 'c4_c8': 'python', 'c10': 'python', 'c11': 'python', 'c12': 'python'}}
    ce.update(cfg.get('core_engine') or {{}})
    checks = []
    for idx, c in enumerate(cfg['checks']):
        cmd = c['command'] if isinstance(c['command'], list) else [c['command']]
        real = req['command_context']['resolved_commands'][cmd[0]]['real_path']
        checks.append({{
            'name': c['name'],
            'interval': float(c['interval']),
            'command': json.dumps(cmd, ensure_ascii=False),
            'command_identity': json.dumps([real, *cmd[1:]], ensure_ascii=False),
            'argv': [real, *cmd[1:]],
            'timeout': float(c['timeout']),
            'skill': c['skill'],
            'env': c.get('env', {{}}),
            'fault_threshold': int(c.get('fault_threshold', 3)),
            'enabled': bool(c.get('enabled', True)),
            'toml_order': idx,
        }})
    stag_raw = cfg.get('task_stagnation') or {{}}
    stag_thresh = int(stag_raw.get('threshold_seconds', 7200))
    stag = {{
        'enabled': bool(stag_raw.get('enabled', False)),
        'threshold_seconds': stag_thresh,
        'active_threshold_seconds': int(stag_raw.get('active_threshold_seconds', stag_thresh)),
        'renotify_seconds': int(stag_raw.get('renotify_seconds', stag_thresh)),
    }}
    print(json.dumps({{'ok': True, 'op': 'validate_config', 'valid': True, 'checks': checks, 'task_stagnation': stag, 'core_engine': ce}}))
elif op == 'plan_mirror_sync':
    existing = {{r['name']: r for r in req['existing']}}
    ops = []
    seen = set()
    for c in req['checks']:
        seen.add(c['name'])
        action = 'update' if c['name'] in existing else 'insert'
        ops.append({{
            'action': action,
            'name': c['name'],
            'interval': c['interval'],
            'command': c['command'],
            'timeout': c['timeout'],
            'skill': c['skill'],
            'env': json.dumps(c['env'], ensure_ascii=False, sort_keys=True),
            'fault_threshold': c['fault_threshold'],
            'enabled': c['enabled'],
            'toml_order': c['toml_order'],
            'fault_count': 0,
            'prev_command': c['command_identity'],
        }})
    for name in existing:
        if name not in seen:
            ops.append({{'action': 'disable', 'name': name, 'enabled': False, 'fault_count': 0}})
    print(json.dumps({{'ok': True, 'op': 'plan_mirror_sync', 'count': len(ops), 'ops': ops}}))
elif op == 'select_due':
    due = [
        {{
            'name': c['name'], 'interval': c['interval'], 'toml_order': c['toml_order'],
            'priority_group': 0, 'clock_anomaly': False,
            'last_started': c.get('last_started'), 'last_actual_started_at': c.get('last_actual_started_at'),
            'last_outcome': c.get('last_outcome'), 'last_started_ts': None, 'last_actual_started_at_ts': None,
        }}
        for c in req['checks'] if c['enabled'] and c['toml_enabled']
    ]
    print(json.dumps({{'ok': True, 'op': 'select_due', 'count': len(due), 'due': due}}))
elif op == 'parse_events':
    raw = base64.b64decode(req['stdout_b64']).decode('utf-8')
    events = []
    for line in raw.splitlines():
        if line.strip():
            obj = json.loads(line)
            events.append({{'dedup_key': obj.get('key', ''), 'title': obj['title'], 'body': obj['body']}})
    print(json.dumps({{'ok': True, 'op': 'parse_events', 'valid': True, 'count': len(events), 'events': events}}))
elif op == 'difftest_run':
    print(json.dumps({{
        'outcome': 'ok_silent',
        'events': [],
        'events_deferred': 0,
        'tasks_created': [],
        'fault_task_created': False,
    }}))
elif op == 'detect_stagnation':
    print(json.dumps({{'ok': True, 'op': 'detect_stagnation', 'action': 'none', 'reason': 'no_candidates'}}))
elif op == 'wake_prepare':
    cands = [
        {{
            'task_id': r['task_id'], 'check_name': r['check_name'], 'kind': r['kind'],
            'dedup_key': r['dedup_key'], 'skill': r['skill'],
            'created_at': r['created_at'], 'last_wake_attempt_at': r['last_wake_attempt_at'],
        }}
        for r in req['rows']
        if r['needs_wake'] and r['task_id'] not in req['skip_task_ids'] and r['task'] and r['task']['lane'] == 'todo' and r['task']['pane'] == '' and r['task']['run'] == ''
    ]
    print(json.dumps({{
        'ok': True, 'op': 'wake_prepare',
        'recovery': {{'task_ids': [], 'items': [], 'sets_notified_at': False}},
        'delivery_enabled': req['delivery_enabled'],
        'selection_skipped': not req['delivery_enabled'],
        'candidates': cands if req['delivery_enabled'] else None,
    }}))
elif op == 'wake_evaluate_pass':
    transitions = []
    failed_ids = []
    for o in req['outcomes']:
        if o['attempt_at'] is None:
            continue
        if o['delivered']:
            transitions.append({{'task_id': o['task_id'], 'delivered': True, 'needs_wake': 0, 'notified_at': o['attempt_at'], 'last_wake_attempt_at': o['attempt_at'], 'preserves_notified_at': False}})
        else:
            failed_ids.append(o['task_id'])
            transitions.append({{'task_id': o['task_id'], 'delivered': False, 'needs_wake': 1, 'notified_at': None, 'last_wake_attempt_at': o['attempt_at'], 'preserves_notified_at': True}})
    print(json.dumps({{'ok': True, 'op': 'wake_evaluate_pass', 'transitions': transitions, 'failed_task_ids': failed_ids, 'truncated': False, 'attempted_count': len(transitions)}}))
elif op == 'wake_plan_delivery':
    c = req['candidate']
    body = f"check={{c['check_name']}} kind={{c['kind']}} task_id={{c['task_id']}} skill={{c['skill']}}"
    post = None
    if req['issue_result'] is not None:
        post = {{'issue_status': 'issued', 'should_send': True, 'send_periodic_args': ['--periodic', 'check'], 'send_message': f'[check] {{body}}', 'error': None}}
    print(json.dumps({{'ok': True, 'op': 'wake_plan_delivery', 'body': body, 'issue_periodic_args': ['--periodic', 'check'], 'issue_message': f'[check] {{body}}', 'post_issue': post}}))
elif op == 'wake_format_reasons':
    joined = '' if not req['reasons'] else ' reasons=[' + '; '.join(req['reasons']) + ']'
    print(json.dumps({{'ok': True, 'op': 'wake_format_reasons', 'sanitized': req['reasons'], 'formatted': joined, 'default_limit_formatted': joined}}))
elif op == 'finalize_tick':
    st = req['proposed_status']
    ec = req['proposed_exit_code']
    err = req['error_msg']
    if req['db_error'] is not None:
        if st != 'config_error':
            st = 'failed'
            ec = 1
        if err is None:
            err = req['db_error']
    body = {{'tick_id': req['tick_id'], 'status': st, 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': req['wake_failed'], 'unnotified_tasks': req['unnotified_tasks'], 'checks_deferred': req['checks_deferred']}}
    if err is not None:
        body['error'] = err
    print(json.dumps({{'ok': True, 'op': 'finalize_tick', 'tick_update': None if req['db_error'] else {{'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': req['proposed_status'], 'wake_failed': req['wake_failed'], 'unnotified_tasks': req['unnotified_tasks'], 'checks_deferred': req['checks_deferred']}}, 'result_body': body, 'exit_code': ec, 'end_wake_truncated': False, 'otel': {{'status': st, 'duration_sec': max(0.0, req['elapsed_sec']), 'duration_buckets': []}}}}))
elif op == 'select_prune_targets':
    print(json.dumps({{'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}}))
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)

    def _read_stub_ops(self):
        if not self.stub_log.exists():
            return []
        return [json.loads(line)['op'] for line in self.stub_log.read_text(encoding='utf-8').splitlines() if line.strip()]

    def test_no_core_engine_flag_does_not_invoke_adapter(self):
        self._install_stub(fail_op='validate_config')  # fail if ever called
        self._commit_config(
            '[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t1","body":"b1"}\'\n'},
        )
        clock = FakeClock()
        body, rc = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic,
        )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), [])

    def test_c1_routing_and_failure_becomes_config_error(self):
        self._commit_config(
            '[core_engine]\nc1 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        # Stub decides check skill='stub-skill' -> verify stub decision reaches DB
        self._install_stub(custom_handlers={
            'plan_mirror_sync': {
                'ok': True, 'op': 'plan_mirror_sync', 'count': 1,
                'ops': [{
                    'action': 'insert', 'name': 'c1', 'interval': 60.0,
                    'command': '["scripts/ok.sh"]', 'timeout': 10.0,
                    'skill': 'from-rust-stub', 'env': '{}', 'fault_threshold': 3,
                    'enabled': True, 'toml_order': 0, 'fault_count': 0,
                    'prev_command': str(self.repo / 'scripts/ok.sh'),
                }],
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['validate_config', 'plan_mirror_sync'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            skill = conn.execute('SELECT skill FROM checks WHERE name="c1"').fetchone()[0]
        self.assertEqual(skill, 'from-rust-stub')

        # Policy rejection (valid=False) in validate_config -> CheckConfigError -> status=config_error
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(custom_handlers={
            'validate_config': {
                'ok': True, 'op': 'validate_config', 'valid': False,
                'error': {'code': 'invalid_check', 'message': 'policy rejected by stub'},
            },
        })
        with contextlib.redirect_stderr(io.StringIO()):
            body_cfg_err, rc_cfg_err = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc_cfg_err, body_cfg_err['status']), (1, 'config_error'))
        self.assertIn('policy rejected by stub', body_cfg_err['error'])

        # Adapter error in validate_config -> CoreAdapterError propagates and tick row is finalized as failed (H3)
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(fail_op='validate_config')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])
            self.assertEqual(conn.execute('SELECT status FROM check_ticks ORDER BY id DESC LIMIT 1').fetchone()[0], 'failed')

        # Adapter failure in plan_mirror_sync -> CoreAdapterError propagates and tick row is finalized as failed
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(fail_op='plan_mirror_sync')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

    def test_c11_start_wake_uses_lightweight_loader_even_when_config_validation_fails(self):
        # checks.toml has c11="rust" AND invalid check (timeout=999) so step (4) fails with config_error,
        # yet step (3) start wake pass MUST still route through Rust wake_prepare via lightweight loader.
        self._commit_config(
            '[core_engine]\nc11 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 999\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub()
        clock = FakeClock()
        with contextlib.redirect_stderr(io.StringIO()):
            body, rc = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc, body['status']), (1, 'config_error'))
        self.assertEqual(self._read_stub_ops(), ['wake_prepare', 'wake_evaluate_pass'])

    def test_c2_routing_and_failure_propagates_without_fallback(self):
        self._commit_config(
            '[core_engine]\nc2 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        # Stub forces clock_anomaly=True -> reflected in check_runs
        self._install_stub(custom_handlers={
            'select_due': {
                'ok': True, 'op': 'select_due', 'count': 1,
                'due': [{
                    'name': 'c1', 'interval': 60.0, 'toml_order': 0,
                    'priority_group': 1, 'clock_anomaly': True,
                    'last_started': None, 'last_actual_started_at': None, 'last_outcome': None,
                    'last_started_ts': None, 'last_actual_started_at_ts': None,
                }],
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['select_due'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            ca = conn.execute('SELECT clock_anomaly FROM check_runs ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertEqual(ca, 1)

        # Adapter failure -> CoreAdapterError propagates (no fallback, tick row not left running)
        self._install_stub(fail_op='select_due')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            running = conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall()
        self.assertEqual(running, [])

    def test_c3_routing_valid_false_and_failure_propagates(self):
        self._commit_config(
            '[core_engine]\nc3 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"orig","body":"b1"}\'\n'},
        )
        # 1. Stub returns valid=True with stub title -> reflected in tasks
        self._install_stub(custom_handlers={
            'parse_events': {
                'ok': True, 'op': 'parse_events', 'valid': True, 'count': 1,
                'events': [{'dedup_key': 'k-stub', 'title': 'stub-title', 'body': 'stub-body'}],
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['parse_events'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            title = conn.execute('SELECT title FROM tasks').fetchone()[0]
        self.assertEqual(title, 'stub-title')

        # 2. Stub returns ok=True, valid=False -> normal failed_output (NOT CoreAdapterError)
        clock.advance(120)
        self._install_stub(custom_handlers={
            'parse_events': {'ok': True, 'op': 'parse_events', 'valid': False, 'error': {'code': 'invalid_json', 'message': 'bad'}},
        })
        body2, rc2 = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc2, body2['status']), (0, 'ok'))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            outcome = conn.execute('SELECT outcome FROM check_runs ORDER BY id DESC LIMIT 1').fetchone()[0]
        self.assertEqual(outcome, 'failed_output')

        # 3. Stub fails -> CoreAdapterError propagates (NOT swallowed as failed_output)
        clock.advance(120)
        self._install_stub(fail_op='parse_events')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)

    def test_c4_c8_routing_and_failure_propagates(self):
        self._commit_config(
            '[core_engine]\nc4_c8 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t","body":"b"}\'\n'},
        )
        self._install_stub(custom_handlers={
            'difftest_run': {
                'outcome': 'fired',
                'events': [{'dedup_key': 'k-c4', 'outcome': 'fired'}],
                'events_deferred': 0,
                'tasks_created': [{
                    'kind': 'event', 'dedup_key': 'k-c4', 'title': 'c4-stub-task',
                    'request': 'body-from-stub', 'lane': 'todo', 'task_kind': 'monitor',
                    'done_when': 'skill:s1 done', 'skill': 's1', 'needs_wake': 1,
                }],
                'fault_task_created': False,
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['difftest_run'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute('SELECT id, title FROM tasks').fetchone()
        self.assertEqual(len(row[0]), 32)  # Python-assigned UUID hex
        self.assertEqual(row[1], 'c4-stub-task')

        # Adapter failure in C4-C8 -> propagates CoreAdapterError (not retried away / not swallowed)
        clock.advance(120)
        self._install_stub(fail_op='difftest_run')
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)

    def test_c10_routing_and_failure_keeps_tick_alive_as_failed(self):
        self._commit_config(
            '[core_engine]\nc10 = "rust"\n\n[task_stagnation]\nenabled = true\nthreshold_seconds = 60\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub(custom_handlers={
            'detect_stagnation': {
                'ok': True, 'op': 'detect_stagnation', 'action': 'created',
                'oldest_task_id': 'old-1',
                'task': {
                    'check_name': 'task-stagnation', 'kind': 'stagnation', 'dedup_key': '',
                    'title': 'stub-stagnation', 'request': 'stub-req', 'remaining': 'stub-rem',
                    'lane': 'todo', 'task_kind': 'monitor', 'done_when': 'done', 'skill': '', 'needs_wake': 1,
                },
            },
        })
        clock = FakeClock()
        body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['detect_stagnation'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            title = conn.execute('SELECT title FROM tasks').fetchone()[0]
        self.assertEqual(title, 'stub-stagnation')

        # Adapter failure in C10 -> tick finishes with status=failed + error;
        # step (7) end wake still delivers an event created during step (6) AFTER start wake ran.
        clock.advance(120)
        self._commit_config(
            '[core_engine]\nc10 = "rust"\n\n[task_stagnation]\nenabled = true\nthreshold_seconds = 60\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"c10-end-wake","title":"t-end","body":"b-end"}\'\n'},
        )
        self.wake_log.unlink(missing_ok=True)
        self._install_stub(fail_op='detect_stagnation')
        with contextlib.redirect_stderr(io.StringIO()):
            body_err, rc_err = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc_err, body_err['status']), (1, 'failed'))
        self.assertIn('detect_stagnation', body_err['error'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            new_row = conn.execute(
                "SELECT task_id, needs_wake FROM check_tasks WHERE dedup_key='c10-end-wake'"
            ).fetchone()
        self.assertIsNotNone(new_row)
        new_task_id, needs_wake = new_row
        self.assertEqual(needs_wake, 0)
        self.assertTrue(self.wake_log.exists())
        wake_calls = [json.loads(line) for line in self.wake_log.read_text(encoding='utf-8').splitlines() if line.strip()]
        sent_for_new_task = [
            args for args in wake_calls
            if len(args) >= 5 and args[0] == 'send' and '--req' in args and args[args.index('--req') + 1] == new_task_id
        ]
        self.assertEqual(len(sent_for_new_task), 1, f'expected step (7) end wake send for {new_task_id}, got {wake_calls}')

    def test_c11_routing_and_failure_records_wake_failed_without_delivering(self):
        self._commit_config(
            '[core_engine]\nc11 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t1","body":"b1"}\'\n'},
        )
        # 1. Normal routing through wake_prepare, wake_plan_delivery, wake_evaluate_pass
        self._install_stub()
        clock = FakeClock()
        body, rc = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
        )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(body['wake_failed'], 0)
        ops = self._read_stub_ops()
        self.assertIn('wake_prepare', ops)
        self.assertIn('wake_plan_delivery', ops)
        self.assertIn('wake_evaluate_pass', ops)

        # 2. Failure in wake_prepare -> pass-level failure counted in wake_failed, no delivery, tick completes ok
        clock.advance(120)
        self.wake_log.unlink(missing_ok=True)
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(fail_op='wake_prepare')
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            body_fail, rc_fail = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc_fail, body_fail['status']), (0, 'ok'))
        self.assertGreaterEqual(body_fail['wake_failed'], 1)
        self.assertIn('warning: check tick wake issue', err_buf.getvalue())
        self.assertIn('wake_prepare', err_buf.getvalue())
        self.assertFalse(self.wake_log.exists())

        # 3. Failure in wake_plan_delivery -> wake_failed > 0, no run-inbox send, wake_format_reasons invoked
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE tasks SET lane='done'")
            conn.commit()
        clock.advance(120)
        self.wake_log.unlink(missing_ok=True)
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(fail_op='wake_plan_delivery')
        err_buf2 = io.StringIO()
        with contextlib.redirect_stderr(err_buf2):
            body_plan_fail, rc_plan_fail = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc_plan_fail, body_plan_fail['status']), (0, 'ok'))
        self.assertGreaterEqual(body_plan_fail['wake_failed'], 1)
        self.assertIn('wake_format_reasons', self._read_stub_ops())
        self.assertIn('wake_plan_delivery', err_buf2.getvalue())

    def test_c12_routing_finalize_prune_and_read_cli_vs_board(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t1","body":"b1"}\'\n'},
        )
        self._install_stub()
        clock = FakeClock()
        body, rc = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False,
        )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(self._read_stub_ops(), ['select_prune_targets', 'select_prune_targets', 'finalize_tick'])

        # finalize_tick failure -> DB row finalized as failed + error (never left 'running')
        clock.advance(120)
        self._install_stub(fail_op='finalize_tick')
        with contextlib.redirect_stderr(io.StringIO()):
            body_fin, rc_fin = app.run_check_tick(
                self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False,
            )
        self.assertEqual((rc_fin, body_fin['status']), (1, 'failed'))
        self.assertIn('finalize_tick', body_fin['error'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute('SELECT status, finished_at FROM check_ticks WHERE id=?', (body_fin['tick_id'],)).fetchone()
            self.assertEqual(row[0], 'failed')
            self.assertIsNotNone(row[1])
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

        # Read CLI uses CUE_CHECKS_CONFIG lightweight loader; board default does not call adapter
        self.stub_log.unlink(missing_ok=True)
        self._install_stub(custom_handlers={
            'check_list_data': {'ok': True, 'op': 'check_list_data', 'table_present': True, 'checks': []},
            'check_status_data': {
                'ok': True, 'op': 'check_status_data', 'tick_summary_applied': True,
                'last_ok_tick_at': None, 'recent_ticks': [],
                'running_leftover_count': 0, 'running_in_progress_count': 0, 'unnotified_tasks': 0,
                'last_completed_wake_failed': None, 'checks_deferred_24h': {'total': 0, 'ticks': 0},
                'events_deferred_24h': 0, 'max_overdue_sec': 0.0, 'max_overdue_check': None,
            },
            'check_event_keys': {'ok': True, 'op': 'check_event_keys', 'table_present': True, 'keys': ['k1']},
        })
        # Default check_list_data (as used by board Handler) stays python
        board_data = app.check_list_data(self.db)
        self.assertEqual(len(board_data['checks']), 1)
        self.assertEqual(self._read_stub_ops(), [])

        # CLI with CUE_CHECKS_CONFIG -> calls stub for check_list_data, check_status_data, check_event_keys
        cli_env = isolated_env(self.root)
        cli_env['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)
        cli_env['CUE_CHECKS_CONFIG'] = str(self.config)
        for cmd, stdin_data in (
            (['check', 'list', '--json'], None),
            (['check', 'status', '--json'], None),
            (['check', 'event-keys', '--check', 'c1'], '["k1"]'),
        ):
            res = subprocess.run(
                [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *cmd],
                input=stdin_data, capture_output=True, text=True, env=cli_env, timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._read_stub_ops(), ['check_list_data', 'check_status_data', 'check_event_keys'])

    def test_f2_wake_persists_per_attempt_when_evaluate_pass_fails_preventing_double_delivery(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            for idx, tid in enumerate(('t-wake-1', 't-wake-2'), start=1):
                conn.execute(
                    '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                       VALUES(?, 'title', 'req', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'done')''',
                    (tid,),
                )
                conn.execute(
                    '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                       VALUES(?, 'c1', 'event', ?, 's1', 1, NULL, NULL, ?)''',
                    (tid, f'k{idx}', f'2023-11-14T22:00:0{idx}+00:00'),
                )
        self._install_stub(fail_op='wake_evaluate_pass')
        clock = FakeClock()
        failed_ids, truncated, attempted = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: app._iso_utc(clock.now()),
            mono_fn=clock.monotonic,
            run_inbox_bin=str(self.run_inbox),
            engine='rust',
        )
        self.assertTrue(truncated)
        self.assertEqual(attempted, 2)
        self.assertIn('__wake_evaluate_pass__', failed_ids)
        # Delivery records were persisted immediately per attempt, so needs_wake=0 in DB
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(
                'SELECT task_id, needs_wake, notified_at, last_wake_attempt_at FROM check_tasks ORDER BY task_id'
            ).fetchall()
        self.assertEqual(len(rows), 2)
        for _tid, needs_wake, notified_at, last_attempt in rows:
            self.assertEqual(needs_wake, 0)
            self.assertIsNotNone(notified_at)
            self.assertIsNotNone(last_attempt)
        first_wake_count = len([l for l in self.wake_log.read_text(encoding='utf-8').splitlines() if l.strip()])
        # Second wake pass must NOT re-deliver t-wake-1 / t-wake-2
        self._install_stub()
        app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: app._iso_utc(clock.now()),
            mono_fn=clock.monotonic,
            run_inbox_bin=str(self.run_inbox),
            engine='rust',
        )
        second_wake_count = len([l for l in self.wake_log.read_text(encoding='utf-8').splitlines() if l.strip()])
        self.assertEqual(second_wake_count, first_wake_count)

    def test_f2_wake_prepare_failure_records_sentinel_and_counts_wake_failed(self):
        self._commit_config(
            '[core_engine]\nc11 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t1","body":"b1"}\'\n'},
        )
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                   VALUES('t-prep-fail', 'title', 'req', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'done')'''
            )
            conn.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                   VALUES('t-prep-fail', 'c1', 'event', 'k-prep-fail', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')'''
            )
        self.wake_log.unlink(missing_ok=True)
        self._install_stub(fail_op='wake_prepare')
        clock = FakeClock()
        failed_ids_out = set()
        failure_reasons = []
        failed_ids, truncated, attempted = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: app._iso_utc(clock.now()),
            mono_fn=clock.monotonic,
            run_inbox_bin=str(self.run_inbox),
            failed_ids_out=failed_ids_out,
            failure_reasons_out=failure_reasons,
            engine='rust',
        )
        self.assertEqual(failed_ids, {'__wake_prepare__'})
        self.assertEqual(failed_ids_out, {'__wake_prepare__'})
        self.assertTrue(truncated)
        self.assertEqual(attempted, 0)
        self.assertEqual(len(failure_reasons), 1)
        self.assertIn('wake_prepare', failure_reasons[0])
        self.assertFalse(self.wake_log.exists())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            needs_wake, notified_at, last_attempt = conn.execute(
                "SELECT needs_wake, notified_at, last_wake_attempt_at FROM check_tasks WHERE task_id='t-prep-fail'"
            ).fetchone()
        self.assertEqual((needs_wake, notified_at, last_attempt), (1, None, None))

        # run_check_tick の集計でも同じ番兵が wake_failed に計上される
        self._install_stub(fail_op='wake_prepare')
        with contextlib.redirect_stderr(io.StringIO()):
            body, rc = app.run_check_tick(
                self.db, self.config, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(body['wake_failed'], 1)
        self.assertFalse(self.wake_log.exists())

    def test_f2_wake_prepare_success_keeps_failed_ids_empty(self):
        app.ensure_check_schema(self.db)
        self._install_stub()
        clock = FakeClock()
        # needs_wake=0: nothing to wake, no failure recorded
        failed_ids, truncated, attempted = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: app._iso_utc(clock.now()),
            mono_fn=clock.monotonic,
            run_inbox_bin=str(self.run_inbox),
            engine='rust',
        )
        self.assertEqual(failed_ids, set())
        self.assertFalse(truncated)
        self.assertEqual(attempted, 0)
        # wake_prepare 成功時も failed_ids に何も入らない
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                   VALUES('t-prep-ok', 'title', 'req', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'done')'''
            )
            conn.execute(
                '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                   VALUES('t-prep-ok', 'c1', 'event', 'k-prep-ok', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')'''
            )
        failed_ids, truncated, attempted = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: app._iso_utc(clock.now()),
            mono_fn=clock.monotonic,
            run_inbox_bin=str(self.run_inbox),
            engine='rust',
        )
        self.assertEqual(failed_ids, set())
        self.assertFalse(truncated)
        self.assertEqual(attempted, 1)

    def test_f2_wake_stops_on_db_contention_after_delivery_write(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            for idx, tid in enumerate(('t-cont-1', 't-cont-2'), start=1):
                conn.execute(
                    '''INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when)
                       VALUES(?, 'title', 'req', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'done')''',
                    (tid,),
                )
                conn.execute(
                    '''INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at)
                       VALUES(?, 'c1', 'event', ?, 's1', 1, NULL, NULL, ?)''',
                    (tid, f'k{idx}', f'2023-11-14T22:00:0{idx}+00:00'),
                )
        self._install_stub()
        orig_check_db = app._check_db
        calls = [0]

        @contextlib.contextmanager
        def contended_db(dbp, *, busy_timeout_ms=5000):
            calls[0] += 1
            if calls[0] == 2:
                raise sqlite3.OperationalError('database is locked')
            with orig_check_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                yield conn

        delivered = []
        clock = FakeClock()
        with mock.patch.object(app, '_check_db', side_effect=contended_db):
            failed_ids, truncated, attempted = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: app._iso_utc(clock.now()),
                mono_fn=clock.monotonic,
                deliver_fn=lambda c, _t: delivered.append(c['task_id']) or True,
                stop_on_db_contention=True,
                engine='rust',
            )
        self.assertEqual(delivered, ['t-cont-1'])
        self.assertEqual((failed_ids, truncated, attempted), (set(), True, 1))
        self.assertEqual(self._read_stub_ops(), ['wake_prepare'])

    def test_f3_adapter_calls_clamped_by_remaining_budget_and_skip_launch_when_expired(self):
        # Slow stub sleeps 2s when called
        _write_exec(
            self.stub_bin,
            f"""#!/usr/bin/env python3
import json, sys, time
req = json.load(sys.stdin)
op = req.get('op') or ('difftest_run' if 'schema' in req and 'run' in req else 'unknown')
with open({str(self.stub_log)!r}, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps({{'op': op}}) + '\\n')
time.sleep(2.0)
print(json.dumps({{'ok': True, 'op': op}}))
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)

        # (a) _deliver_wake_run_inbox clamped to tight timeout (not 30s)
        t0 = time.monotonic()
        ok, err = app._deliver_wake_run_inbox(
            {'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'skill': 's1'},
            run_inbox_bin=str(self.run_inbox),
            run_id_box=['r1'],
            timeout=0.15,
            mono_fn=time.monotonic,
            engine='rust',
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(ok)
        self.assertLess(elapsed, 1.5)
        self.assertIn('timeout', err.lower())

        # Expired budget (timeout <= 0) must NOT launch adapter subprocess
        self.stub_log.unlink(missing_ok=True)
        ok_exp, err_exp = app._deliver_wake_run_inbox(
            {'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'skill': 's1'},
            run_inbox_bin=str(self.run_inbox),
            run_id_box=['r1'],
            timeout=0.0,
            mono_fn=time.monotonic,
            engine='rust',
        )
        self.assertFalse(ok_exp)
        self.assertEqual(err_exp, 'issue-periodic timeout')
        self.assertEqual(self._read_stub_ops(), [])

        # (b) run_wake_pass with pass_budget=0 must NOT launch wake_prepare subprocess (H6: matches Python)
        app.ensure_check_schema(self.db)
        self.stub_log.unlink(missing_ok=True)
        failed, truncated, attempted = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: '2023-11-14T22:00:00+00:00',
            mono_fn=time.monotonic,
            pass_budget=0.0,
            engine='rust',
        )
        self.assertEqual((failed, truncated, attempted), (set(), False, 0))
        self.assertEqual(self._read_stub_ops(), [])

        # (c) sync_checks_mirror / detect_task_stagnation / _commit_check_run_rust clamp by deadline
        self.stub_log.unlink(missing_ok=True)
        t1 = time.monotonic()
        with self.assertRaises(app.CoreAdapterError):
            app.sync_checks_mirror(
                self.db, [], '2023-11-14T22:00:00+00:00',
                deadline=time.monotonic() + 0.15, mono_fn=time.monotonic, engine='rust',
            )
        self.assertLess(time.monotonic() - t1, 1.5)

        self.stub_log.unlink(missing_ok=True)
        with self.assertRaises(app.CoreAdapterError):
            app.sync_checks_mirror(
                self.db, [], '2023-11-14T22:00:00+00:00',
                deadline=time.monotonic() - 0.1, mono_fn=time.monotonic, engine='rust',
            )
        self.assertEqual(self._read_stub_ops(), [])

        t2 = time.monotonic()
        with self.assertRaises(app.CoreAdapterError):
            app.detect_task_stagnation(
                self.db, 1700000000.0, {'enabled': True, 'threshold_seconds': 60},
                deadline=time.monotonic() + 0.15, mono_fn=time.monotonic, engine='rust',
            )
        self.assertLess(time.monotonic() - t2, 1.5)

        self.stub_log.unlink(missing_ok=True)
        with self.assertRaises(app.CoreAdapterError):
            app.detect_task_stagnation(
                self.db, 1700000000.0, {'enabled': True, 'threshold_seconds': 60},
                deadline=time.monotonic() - 0.1, mono_fn=time.monotonic, engine='rust',
            )
        self.assertEqual(self._read_stub_ops(), [])

    def test_f4_prune_filters_non_expired_rows_matches_python_and_respects_deadline(self):
        # Build two identical DBs with 5 expired runs, 3 non-expired runs, 5 expired empty ticks, 2 non-expired ticks
        db_py = self.register_db(self.root / 'prune_py.sqlite3')
        db_rs = self.register_db(self.root / 'prune_rs.sqlite3')
        cutoff_ts = 1_700_000_000.0
        cutoff_iso = app._iso_utc(cutoff_ts)

        def seed_prune_db(path):
            app.ensure_check_schema(path)
            with contextlib.closing(sqlite3.connect(path)) as conn, conn:
                for i in range(1, 11):
                    # Tick 10 (current_tick_id=10) is expired AND run-free so only current-ID guard keeps it out;
                    # ticks 8 and 9 are non-expired to test cutoff filtering.
                    ts = app._iso_utc(cutoff_ts + i if i in (8, 9) else cutoff_ts - (100 - i))
                    conn.execute(
                        "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, ?, ?, 'ok', 0, 0, 0, 0)",
                        (i, ts, ts),
                    )
                # Expired runs under ticks 1 and 2 (tick 1 & 2 won't be empty until runs are deleted)
                for rid, tid in ((1, 1), (2, 1), (3, 2), (4, 2), (5, 2)):
                    ts = app._iso_utc(cutoff_ts - 50 + rid)
                    cur = conn.execute(
                        "INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(?, ?, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)",
                        (rid, tid, ts, ts),
                    )
                    conn.execute(
                        "INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id) VALUES(?, 'k', 'fired', 't', NULL)",
                        (cur.lastrowid,),
                    )
                # Non-expired run under tick 6 (so tick 6 is expired by time, but has_runs=1!) and tick 8 (tick 9 stays run-free & non-expired)
                for rid, tid in ((6, 6), (7, 8), (8, 8)):
                    ts = app._iso_utc(cutoff_ts + rid)
                    conn.execute(
                        "INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(?, ?, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)",
                        (rid, tid, ts, ts),
                    )

        seed_prune_db(db_py)
        seed_prune_db(db_rs)

        # Custom stub implementing exact select_prune_targets semantics while logging every request
        self._install_stub(custom_handlers={})
        _write_exec(
            self.stub_bin,
            f"""#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
with open({str(self.stub_log)!r}, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps(req) + '\\n')
cutoff = req['cutoff_at']
cur_id = req['current_tick_id']
bs = req['batch_size']
run_ids = sorted(r['id'] for r in req['runs'] if r['started_at'] < cutoff)[:bs]
tick_ids = sorted(t['id'] for t in req['ticks'] if t['started_at'] < cutoff and t['id'] != cur_id and not t['has_runs'])[:bs]
print(json.dumps({{'ok': True, 'op': 'select_prune_targets', 'run_ids': run_ids, 'tick_ids': tick_ids}}))
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)

        self.assertTrue(app.prune_check_history(db_py, 10, cutoff_iso, batch_size=2, engine='python'))
        self.assertTrue(app.prune_check_history(db_rs, 10, cutoff_iso, batch_size=2, engine='rust'))

        # Verify no non-expired rows (or tick 6 with runs / current tick 10) were ever sent to adapter
        reqs = [json.loads(line) for line in self.stub_log.read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertGreater(len(reqs), 0)
        for req in reqs:
            self.assertLessEqual(len(req['runs']), 2)
            self.assertLessEqual(len(req['ticks']), 2)
            for r in req['runs']:
                self.assertLess(r['started_at'], cutoff_iso)
            for t in req['ticks']:
                self.assertLess(t['started_at'], cutoff_iso)
                self.assertNotEqual(t['id'], 10)
                self.assertNotEqual(t['id'], 6)

        def dump_tables(path):
            with contextlib.closing(sqlite3.connect(path)) as conn:
                return (
                    conn.execute('SELECT id FROM check_runs ORDER BY id').fetchall(),
                    conn.execute('SELECT run_id FROM check_run_events ORDER BY id').fetchall(),
                    conn.execute('SELECT id FROM check_ticks ORDER BY id').fetchall(),
                )

        self.assertEqual(dump_tables(db_rs), dump_tables(db_py))
        self.assertIn((10,), dump_tables(db_rs)[2])

        # Deadline expiration during adapter call must defer (return False, NOT raise CoreAdapterError),
        # delete nothing, and deterministically invoke the adapter (L6: FakeClock budget + call assert)
        db_dl = self.register_db(self.root / 'prune_dl.sqlite3')
        seed_prune_db(db_dl)
        clock_dl = FakeClock(mono=100.0)
        dl_calls = []

        def prune_timeout_at_deadline(*a, **kw):
            dl_calls.append(kw['timeout'])
            self.assertGreater(kw['timeout'], 0.0)
            self.assertLessEqual(kw['timeout'], 60.0)
            clock_dl.advance(65.0)  # caller deadline (+60.0s) expires during adapter call
            raise app.CoreAdapterTimeoutError('timed out at deadline')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=prune_timeout_at_deadline):
            res_dl = app.prune_check_history(
                db_dl, 10, cutoff_iso, batch_size=2,
                deadline=clock_dl.monotonic() + 60.0, mono_fn=clock_dl.monotonic, engine='rust',
            )
        self.assertFalse(res_dl)
        self.assertEqual(len(dl_calls), 1)
        with contextlib.closing(sqlite3.connect(db_dl)) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM check_runs').fetchone()[0], 8)

    def test_f5_snapshot_sql_filtering_for_event_keys_list_wake_and_stagnation(self):
        # 1. check_event_keys filters to target keys + closes read txn before adapter
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES('c1', 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')"
            )
            for i in range(150):
                conn.execute(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES(?, 'other', 'event', ?, 's', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')",
                    (f'other-{i}', f'k-{i}'),
                )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('ev-1', 'c1', 'event', 'hit-b', 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('ev-2', 'c1', 'event', 'hit-a', 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('ev-3', 'c1', 'event', 'extra-key', 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )

        txn_states = []
        orig_invoke = app._invoke_core_adapter

        def spy_invoke(payload, **kwargs):
            with contextlib.closing(sqlite3.connect(self.db)) as probe:
                txn_states.append(probe.in_transaction)
            return orig_invoke(payload, **kwargs)

        self._install_stub(custom_handlers={
            'check_event_keys': {'ok': True, 'op': 'check_event_keys', 'table_present': True, 'keys': ['hit-a', 'hit-b']},
            'check_list_data': {'ok': True, 'op': 'check_list_data', 'table_present': True, 'checks': []},
        })
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=spy_invoke):
            res_keys = app.check_event_keys(self.db, 'c1', ['hit-a', 'missing', 'hit-b'], engine='rust')
            app.check_list_data(self.db, engine='rust')
        self.assertEqual(res_keys, ['hit-a', 'hit-b'])
        calls = [json.loads(line) for line in self.stub_log.read_text(encoding='utf-8').splitlines() if line.strip()]
        ev_req = next(c['req'] for c in calls if c['op'] == 'check_event_keys')
        sent_dks = sorted(r['dedup_key'] for r in ev_req['check_tasks'])
        self.assertEqual(sent_dks, ['hit-a', 'hit-b'])

        # Verify the original _check_readonly_db context has exited BEFORE adapter runs
        orig_readonly = app._check_readonly_db
        read_contexts = []

        @contextlib.contextmanager
        def tracking_readonly_db(dbp):
            state = {'conn': None, 'exited': False}
            read_contexts.append(state)
            with orig_readonly(dbp) as conn:
                state['conn'] = conn
                try:
                    yield conn
                finally:
                    pass
            state['exited'] = True

        observed_ops = []

        def check_no_read_txn(payload, **kwargs):
            self.assertTrue(read_contexts, 'expected _check_readonly_db context before adapter call')
            latest = read_contexts[-1]
            self.assertTrue(latest['exited'], f"{payload['op']} invoked adapter while _check_readonly_db context was still open")
            if latest['conn'] is not None:
                with self.assertRaises(sqlite3.ProgrammingError):
                    latest['conn'].execute('SELECT 1')
            observed_ops.append(payload['op'])
            return orig_invoke(payload, **kwargs)

        with mock.patch.object(app, '_check_readonly_db', side_effect=tracking_readonly_db), \
                mock.patch.object(app, '_invoke_core_adapter', side_effect=check_no_read_txn):
            app.check_event_keys(self.db, 'c1', ['hit-a'], engine='rust')
            app.check_list_data(self.db, engine='rust')
        self.assertEqual(observed_ops, ['check_event_keys', 'check_list_data'])

        # 2. run_wake_pass ignores needs_wake=0 rows (even with corrupted timestamp)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('bad-hist', 't', 'r', '', '', '', '', 'done', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('bad-hist', 'c1', 'event', 'old', 's1', 0, NULL, NULL, 'not-a-timestamp')"
            )
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('good-wake', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('good-wake', 'c1', 'event', 'new', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        self.stub_log.unlink(missing_ok=True)
        self._install_stub()
        clock = FakeClock()
        app.run_wake_pass(
            self.db, now_iso_fn=lambda: app._iso_utc(clock.now()), mono_fn=clock.monotonic,
            run_inbox_bin=str(self.run_inbox), engine='rust',
        )
        wake_calls = [json.loads(line) for line in self.stub_log.read_text(encoding='utf-8').splitlines() if line.strip()]
        prep_rows = next(c['req']['rows'] for c in wake_calls if c['op'] == 'wake_prepare')
        self.assertEqual([r['task_id'] for r in prep_rows], ['good-wake'])

        # 3. detect_task_stagnation: disabled skips DB & adapter; enabled excludes lane='done'
        uninit_db = self.register_db(self.root / 'missing-stagnation.sqlite3')
        self.stub_log.unlink(missing_ok=True)
        res_disabled = app.detect_task_stagnation(
            uninit_db, 1700000000.0, {'enabled': False, 'threshold_seconds': 60}, engine='rust',
        )
        self.assertEqual(res_disabled, {'action': 'disabled'})
        self.assertFalse(uninit_db.exists())
        self.assertEqual(self._read_stub_ops(), [])

        self.stub_log.unlink(missing_ok=True)
        app.detect_task_stagnation(
            self.db, 1700000000.0, {'enabled': True, 'threshold_seconds': 60}, engine='rust',
        )
        stag_calls = [json.loads(line) for line in self.stub_log.read_text(encoding='utf-8').splitlines() if line.strip()]
        stag_cands = next(c['req']['candidates'] for c in stag_calls if c['op'] == 'detect_stagnation')
        self.assertTrue(all(c['lane'] != 'done' for c in stag_cands))
        self.assertNotIn('bad-hist', [c['task_id'] for c in stag_cands])

    def test_f8_adapter_response_contract_validation_fails_closed(self):
        # 1. Partial core_engine in validate_config -> CoreAdapterError, tick finalized as failed (no 'running' tick)
        self._commit_config(
            '[core_engine]\nc1 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub(custom_handlers={
            'validate_config': {
                'ok': True, 'op': 'validate_config', 'valid': True,
                'checks': [], 'task_stagnation': {'enabled': False, 'threshold_seconds': 7200},
                'core_engine': {'c1': 'rust'},  # missing c2..c12
            },
        })
        clock = FakeClock()
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])
            self.assertEqual(conn.execute('SELECT status FROM check_ticks ORDER BY id DESC LIMIT 1').fetchone()[0], 'failed')

        # 2. Unknown outcome in difftest_run -> CoreAdapterError (not KeyError), tick finalized as failed
        self._commit_config(
            '[core_engine]\nc4_c8 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
        )
        self._install_stub(custom_handlers={
            'difftest_run': {
                'outcome': 'unknown_bogus_outcome',
                'events': [], 'events_deferred': 0, 'tasks_created': [], 'fault_task_created': False,
            },
        })
        clock.advance(120)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

        # 3. Missing required fields on other ops raise CoreAdapterError (not KeyError / TypeError)
        app.ensure_check_schema(self.db)
        for bad_op, bad_resp, call_fn in (
            ('select_due', {'ok': True, 'op': 'select_due', 'due': [{'clock_anomaly': False}]},
             lambda: app.select_due_checks(self.db, [], 1700000000.0, engine='rust')),
            ('parse_events', {'ok': True, 'op': 'parse_events', 'valid': True, 'events': [{'dedup_key': 'k'}]},
             lambda: app.parse_check_jsonl(b'', engine='rust')),
            ('detect_stagnation', {'ok': True, 'op': 'detect_stagnation', 'action': 'created', 'oldest_task_id': 'x'},
             lambda: app.detect_task_stagnation(self.db, 1700000000.0, {'enabled': True, 'threshold_seconds': 60}, engine='rust')),
            ('wake_format_reasons', {'ok': True, 'op': 'wake_format_reasons'},
             lambda: app._format_wake_failure_reasons(['err'], engine='rust')),
            ('select_prune_targets', {'ok': True, 'op': 'select_prune_targets', 'run_ids': ['not-int'], 'tick_ids': []},
             lambda: app.prune_check_history(self.db, 1, '2020-01-01T00:00:00+00:00', engine='rust')),
            ('check_event_keys', {'ok': True, 'op': 'check_event_keys', 'table_present': True, 'keys': [123]},
             lambda: app.check_event_keys(self.db, 'c1', ['k1'], engine='rust')),
            ('check_list_data', {'ok': True, 'op': 'check_list_data', 'table_present': True, 'checks': 'bad'},
             lambda: app.check_list_data(self.db, engine='rust')),
            ('check_status_data', {'ok': True, 'op': 'check_status_data', 'last_ok_tick_at': None},
             lambda: app.check_status_data(self.db, engine='rust')),
        ):
            self._install_stub(custom_handlers={bad_op: bad_resp})
            with self.assertRaises(app.CoreAdapterError, msg=f'expected CoreAdapterError for {bad_op}'):
                call_fn()

    def test_f9_core_adapter_error_flushes_otel_metrics(self):
        self._commit_config(
            '[core_engine]\nc2 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub(fail_op='select_due')
        flushed = []

        class SpyOTel:
            enabled = True
            records = []

            def record_counter(self, name, value, attrs=None):
                self.records.append(('counter', name, value, dict(attrs or {})))

            def record_histogram(self, name, value, attrs=None, unit=None):
                self.records.append(('hist', name, value, dict(attrs or {})))

            def flush(self):
                flushed.append(list(self.records))

        clock = FakeClock()
        with mock.patch.object(cue_otel, '_otel_metrics_from_env', return_value=SpyOTel()), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0][0], ('counter', 'cue.tick.runs', 1, {'status': 'failed'}))

    def test_f10_finalize_tick_preserves_adapter_error_when_fallback_update_also_fails(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub(fail_op='finalize_tick')
        orig_check_db = app._check_db

        class FailingUpdateConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                if 'UPDATE check_ticks' in sql:
                    raise sqlite3.OperationalError('disk I/O error during fallback update')
                return self._inner.execute(sql, params)

            def __getattr__(self, item):
                return getattr(self._inner, item)

        @contextlib.contextmanager
        def failing_finalize_db(dbp, *, busy_timeout_ms=5000):
            with orig_check_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                yield FailingUpdateConn(conn)

        clock = FakeClock()
        with mock.patch.object(app, '_check_db', side_effect=failing_finalize_db), \
                contextlib.redirect_stderr(io.StringIO()):
            body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (1, 'failed'))
        self.assertIn('finalize_tick', body['error'])

    def test_f12_config_error_finalizes_with_python_c12_even_with_missing_adapter(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 999\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.root / 'missing-adapter')
        clock = FakeClock()
        with contextlib.redirect_stderr(io.StringIO()):
            body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (1, 'config_error'))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            status = conn.execute('SELECT status FROM check_ticks WHERE id=?', (body['tick_id'],)).fetchone()[0]
        self.assertEqual(status, 'config_error')

    def test_g1_prune_expired_budget_skips_launch_and_real_adapter_errors_still_fail(self):
        app.ensure_check_schema(self.db)
        self._install_stub()
        # 1. Expired budget before launch returns False without launching adapter (even on empty snapshot)
        res = app.prune_check_history(
            self.db, 1, '2020-01-01T00:00:00+00:00',
            deadline=time.monotonic() - 0.1, mono_fn=time.monotonic, engine='rust',
        )
        self.assertFalse(res)
        self.assertEqual(self._read_stub_ops(), [])

        # 2. Non-timeout errors (missing binary / non-zero exit / bad JSON) must fail-closed, NOT defer
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.root / 'missing-adapter')
        with self.assertRaises(app.CoreAdapterError):
            app.prune_check_history(
                self.db, 1, '2020-01-01T00:00:00+00:00',
                deadline=time.monotonic() + 5.0, mono_fn=time.monotonic, engine='rust',
            )
        self._install_stub(fail_op='select_prune_targets')
        with self.assertRaises(app.CoreAdapterError):
            app.prune_check_history(
                self.db, 1, '2020-01-01T00:00:00+00:00',
                deadline=time.monotonic() + 5.0, mono_fn=time.monotonic, engine='rust',
            )

    def test_g4_adapter_validation_catches_missing_keys_tick_id_mismatch_and_invalid_utf8(self):
        # 1. finalize_tick missing tick_update.unnotified_tasks or checks_deferred -> failed (never KeyError / running)
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        clock = FakeClock()
        for missing_key in ('unnotified_tasks', 'checks_deferred'):
            tu = {
                'tick_id': 1, 'finished_at': '2023-11-14T22:13:20+00:00',
                'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0,
            }
            del tu[missing_key]
            # Stub checks request tick_id dynamically by echoing tu with updated tick_id
            _write_exec(
                self.stub_bin,
                f"""#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
op = req.get('op')
if op == 'select_prune_targets':
    print(json.dumps({{'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}}))
elif op == 'finalize_tick':
    tu = {{'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}}
    tu.pop({missing_key!r}, None)
    rb = {{'tick_id': req['tick_id'], 'status': 'ok', 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}}
    print(json.dumps({{'ok': True, 'op': 'finalize_tick', 'tick_update': tu, 'result_body': rb, 'exit_code': 0, 'end_wake_truncated': False, 'otel': {{'status': 'ok', 'duration_sec': 0.1}}}}))
""",
            )
            os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)
            clock.advance(120)
            with contextlib.redirect_stderr(io.StringIO()):
                body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
            self.assertEqual((rc, body['status']), (1, 'failed'))
            self.assertIn(missing_key, body['error'])
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

        # 2. finalize_tick returning wrong tick_id must NOT overwrite other tick or leave current tick running
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(99, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', 'ok', 0, 0, 0, 0)"
            )
        _write_exec(
            self.stub_bin,
            """#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
op = req.get('op')
if op == 'select_prune_targets':
    print(json.dumps({'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}))
elif op == 'finalize_tick':
    wrong_id = 99
    tu = {'tick_id': wrong_id, 'finished_at': req['finished_at'], 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
    rb = {'tick_id': wrong_id, 'status': 'ok', 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
    print(json.dumps({'ok': True, 'op': 'finalize_tick', 'tick_update': tu, 'result_body': rb, 'exit_code': 0, 'end_wake_truncated': False, 'otel': {'status': 'ok', 'duration_sec': 0.1}}))
""",
        )
        clock.advance(120)
        with contextlib.redirect_stderr(io.StringIO()):
            body_bad_id, rc_bad_id = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc_bad_id, body_bad_id['status']), (1, 'failed'))
        self.assertIn('tick_id mismatch', body_bad_id['error'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT finished_at, status FROM check_ticks WHERE id=99").fetchone(), ('2023-11-14T22:00:01+00:00', 'ok'))
            self.assertEqual(conn.execute("SELECT status FROM check_ticks WHERE id=?", (body_bad_id['tick_id'],)).fetchone()[0], 'failed')
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

        # 3. check_status_data missing last_ok_tick_at or bad recent_ticks element, check_list_data shallow item, validate_config bad env/interval/timeout
        valid_status = {
            'ok': True, 'op': 'check_status_data', 'tick_summary_applied': True,
            'last_ok_tick_at': None, 'recent_ticks': [],
            'running_leftover_count': 0, 'running_in_progress_count': 0, 'unnotified_tasks': 0,
            'last_completed_wake_failed': None, 'checks_deferred_24h': {'total': 0, 'ticks': 0},
            'events_deferred_24h': 0, 'max_overdue_sec': 0.0, 'max_overdue_check': None,
        }
        missing_ok = dict(valid_status)
        del missing_ok['last_ok_tick_at']
        bad_recent = dict(valid_status, recent_ticks=[{'id': 1}])
        for op_name, bad_resp, call_fn in (
            ('check_status_data', missing_ok, lambda: app.check_status_data(self.db, engine='rust')),
            ('check_status_data', bad_recent, lambda: app.check_status_data(self.db, engine='rust')),
            ('check_list_data', {'ok': True, 'op': 'check_list_data', 'table_present': True, 'checks': [{}]},
             lambda: app.check_list_data(self.db, engine='rust')),
        ):
            self._install_stub(custom_handlers={op_name: bad_resp})
            with self.assertRaises(app.CoreAdapterError):
                call_fn()

        # H11: validate_config response validation starts from a valid baseline response and mutates one field per case
        self._commit_config(
            '[core_engine]\nc1 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
        )
        base_vc = {
            'ok': True, 'op': 'validate_config', 'valid': True,
            'task_stagnation': {
                'enabled': False,
                'threshold_seconds': 7200,
                'active_threshold_seconds': 7200,
                'renotify_seconds': 7200,
            },
            'core_engine': app.default_core_engine_config(),
        }
        good_chk = {
            'name': 'c1', 'interval': 60.0, 'command': '["scripts/ok.sh"]', 'command_identity': '["/x"]',
            'argv': ['/x'], 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 0,
        }
        self._install_stub(custom_handlers={'validate_config': {**base_vc, 'checks': [good_chk]}})
        loaded_ok = app.load_and_validate_checks_config(self.config)
        self.assertEqual(loaded_ok[2][0]['interval'], 60.0)
        for mutate in (
            {'interval': 0.0},
            {'timeout': 0.0},
            {'env': {'A': 123}},
        ):
            self._install_stub(custom_handlers={'validate_config': {**base_vc, 'checks': [{**good_chk, **mutate}]}})
            with self.assertRaises(app.CoreAdapterError):
                app.load_and_validate_checks_config(self.config)

        # 4. c3=rust, c4_c8=rust with invalid UTF-8 raw_stdout accepted by stub -> CoreAdapterError (not UnicodeDecodeError)
        self._install_stub(custom_handlers={'parse_events': {'ok': True, 'op': 'parse_events', 'valid': True, 'events': []}})
        chk = {
            'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'clock_anomaly': False,
        }
        with self.assertRaises(app.CoreAdapterError):
            app.commit_check_run(
                self.db, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00',
                exit_code=0, raw_stdout=b'\xff\xfe', raw_stderr=b'', timed_out=False, aborted=False,
                c3_engine='rust', c4_c8_engine='rust',
            )

    def test_g7_recovery_runs_with_delivery_disabled_and_zero_budget_and_wake_prepare_failure_warns(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-done', 't', 'r', '', '', '', '', 'done', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-done', 'c1', 'event', 'k-done', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        self._install_stub()
        failed, truncated, attempted = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: '2023-11-14T22:00:00+00:00',
            mono_fn=time.monotonic,
            pass_budget=0.0,
            delivery_enabled=False,
            engine='rust',
        )
        self.assertEqual((failed, truncated, attempted), (set(), False, 0))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            nw = conn.execute("SELECT needs_wake FROM check_tasks WHERE task_id='t-done'").fetchone()[0]
        self.assertEqual(nw, 0)

        # Missing adapter + wake_enabled=False: local recovery runs without calling adapter or recording wake failure
        self._commit_config(
            '[core_engine]\nc11 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE check_tasks SET needs_wake=1 WHERE task_id='t-done'")
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.root / 'missing-adapter')
        clock = FakeClock()
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(body['wake_failed'], 0)
        self.assertNotIn('warning: check tick wake issue', err_buf.getvalue())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            nw2 = conn.execute("SELECT needs_wake FROM check_tasks WHERE task_id='t-done'").fetchone()[0]
        self.assertEqual(nw2, 0)

    def test_g8_adapter_rejects_duplicate_json_keys(self):
        stub = self.root / 'dup-key-stub'
        _write_exec(
            stub,
            '#!/usr/bin/env python3\nimport sys; sys.stdin.read(); print(\'{"ok":false,"ok":true,"op":"due_info","x":1,"x":2}\')\n',
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(stub)
        with self.assertRaises(app.CoreAdapterError):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info')

    def test_g10_adapter_cleanup_and_commit_busy_timeout_stay_within_deadline(self):
        # 1. Adapter ignoring SIGTERM + tight deadline: cleanup must stay bounded within caller deadline
        sigterm_stub = self.root / 'sigterm-stub'
        _write_exec(
            sigterm_stub,
            '#!/usr/bin/env python3\nimport signal, sys, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nsys.stdin.read()\ntime.sleep(5)\n',
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(sigterm_stub)
        t0 = time.monotonic()
        with self.assertRaises(app.CoreAdapterTimeoutError), contextlib.redirect_stderr(io.StringIO()):
            app._invoke_core_adapter({'op': 'due_info'}, op='due_info', timeout=0.25)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.6, f'cleanup overran 0.25s deadline: {elapsed:.3f}s')

        # 2. commit_check_run (c3=rust, c4_c8=python): budget exhausted during parse skips DB write & lock wait
        app.ensure_check_schema(self.db)
        clock = FakeClock(mono=100.0)

        def slow_parse_stub(payload, **kwargs):
            clock.advance(0.95)
            return {'ok': True, 'op': 'parse_events', 'valid': True, 'events': []}

        observed_busy = []
        orig_check_db = app._check_db

        @contextlib.contextmanager
        def spy_check_db(dbp, *, busy_timeout_ms=5000):
            observed_busy.append(busy_timeout_ms)
            with orig_check_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                yield conn

        chk = {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'clock_anomaly': False}
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=slow_parse_stub), \
                mock.patch.object(app, '_check_db', side_effect=spy_check_db):
            # Budget 1.0s; parse consumes 0.95s -> remaining 0.05s caps busy_timeout_ms (<= 50ms, not 5000ms)
            app.commit_check_run(
                self.db, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00',
                exit_code=0, raw_stdout=b'', raw_stderr=b'', timed_out=False, aborted=False,
                busy_timeout_ms=5000, c3_engine='rust', c4_c8_engine='python',
                deadline=clock.monotonic() + 1.0, mono_fn=clock.monotonic,
            )
            self.assertEqual(len(observed_busy), 1)
            self.assertLessEqual(observed_busy[0], 55)

            # Budget completely exhausted during parse -> raises before opening DB
            observed_busy.clear()
            with self.assertRaises(sqlite3.OperationalError):
                app.commit_check_run(
                    self.db, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00',
                    exit_code=0, raw_stdout=b'', raw_stderr=b'', timed_out=False, aborted=False,
                    busy_timeout_ms=5000, c3_engine='rust', c4_c8_engine='python',
                    deadline=clock.monotonic() + 0.5, mono_fn=clock.monotonic,
                )
            self.assertEqual(observed_busy, [])

    def test_h1_finalize_tick_rejects_sqlite_int64_overflow_and_allows_max_boundary(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        clock = FakeClock()

        # Out-of-range int64 (2**63 = 9223372036854775808) in persisted counts must fail via adapter-error path (not OverflowError leaving tick 'running')
        for field in ('wake_failed', 'unnotified_tasks', 'checks_deferred'):
            _write_exec(
                self.stub_bin,
                f"""#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
op = req.get('op')
if op == 'select_prune_targets':
    print(json.dumps({{'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}}))
elif op == 'finalize_tick':
    tu = {{'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}}
    tu[{field!r}] = 9223372036854775808
    rb = {{'tick_id': req['tick_id'], 'status': 'ok', 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}}
    print(json.dumps({{'ok': True, 'op': 'finalize_tick', 'tick_update': tu, 'result_body': rb, 'exit_code': 0, 'end_wake_truncated': False, 'otel': {{'status': 'ok', 'duration_sec': 0.1}}}}))
""",
            )
            os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)
            clock.advance(120)
            with contextlib.redirect_stderr(io.StringIO()):
                body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
            self.assertEqual((rc, body['status']), (1, 'failed'))
            self.assertIn('expected int <= 9223372036854775807', body['error'])
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])
                self.assertEqual(conn.execute('SELECT status FROM check_ticks WHERE id=?', (body['tick_id'],)).fetchone()[0], 'failed')

        # Boundary: exact SQLITE_INT64_MAX (9223372036854775807) and explicit null checks_deferred remain accepted
        _write_exec(
            self.stub_bin,
            """#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
op = req.get('op')
if op == 'select_prune_targets':
    print(json.dumps({'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}))
elif op == 'finalize_tick':
    max_i64 = 9223372036854775807
    tu = {'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': 'ok', 'wake_failed': max_i64, 'unnotified_tasks': max_i64, 'checks_deferred': None}
    rb = {'tick_id': req['tick_id'], 'status': 'ok', 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': max_i64, 'unnotified_tasks': max_i64, 'checks_deferred': None}
    print(json.dumps({'ok': True, 'op': 'finalize_tick', 'tick_update': tu, 'result_body': rb, 'exit_code': 0, 'end_wake_truncated': False, 'otel': {'status': 'ok', 'duration_sec': 0.1}}))
""",
        )
        clock.advance(120)
        body_max, rc_max = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc_max, body_max['status']), (0, 'ok'))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute('SELECT wake_failed, unnotified_tasks, checks_deferred FROM check_ticks WHERE id=?', (body_max['tick_id'],)).fetchone()
        self.assertEqual(row, (9223372036854775807, 9223372036854775807, None))

    def test_h2_finalize_tick_rejects_mismatched_statuses_or_exit_code_before_db_write(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        clock = FakeClock()
        bad_combos = (
            ('failed', 'ok', 'ok', 0),
            ('ok', 'failed', 'ok', 1),
            ('ok', 'ok', 'failed', 0),
            ('ok', 'ok', 'ok', 1),
            ('failed', 'failed', 'failed', 0),
            ('aborted', 'aborted', 'aborted', 1),
            ('config_error', 'config_error', 'config_error', 0),
        )
        for tu_st, rb_st, otel_st, ec in bad_combos:
            _write_exec(
                self.stub_bin,
                f"""#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
op = req.get('op')
if op == 'select_prune_targets':
    print(json.dumps({{'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}}))
elif op == 'finalize_tick':
    tu = {{'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': {tu_st!r}, 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}}
    rb = {{'tick_id': req['tick_id'], 'status': {rb_st!r}, 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}}
    print(json.dumps({{'ok': True, 'op': 'finalize_tick', 'tick_update': tu, 'result_body': rb, 'exit_code': {ec}, 'end_wake_truncated': False, 'otel': {{'status': {otel_st!r}, 'duration_sec': 0.1}}}}))
""",
            )
            os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)
            clock.advance(120)
            with contextlib.redirect_stderr(io.StringIO()):
                body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
            self.assertEqual((rc, body['status']), (1, 'failed'), f'combo {(tu_st, rb_st, otel_st, ec)} should fail')
            self.assertIn('mismatch', body['error'])
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(conn.execute('SELECT status FROM check_ticks WHERE id=?', (body['tick_id'],)).fetchone()[0], 'failed')

    def test_h3_c1_missing_adapter_finalizes_tick_as_failed_and_propagates_not_config_error(self):
        self._commit_config(
            '[core_engine]\nc1 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.root / 'missing-adapter')
        clock = FakeClock()
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])
            self.assertEqual(conn.execute('SELECT status FROM check_ticks ORDER BY id DESC LIMIT 1').fetchone()[0], 'failed')
        self.assertIn('failed to validate checks config', err_buf.getvalue())

    def test_h4_select_due_stalled_adapter_timeout_with_remaining_budget_fails_closed(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES('c1', 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')"
            )
        checks_cfg = [{'name': 'c1', 'interval': 60.0, 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 0}]
        # J7: Deterministic remaining-budget timeout check via FakeClock + mock (no wall-clock dependency)
        clock_rem = FakeClock(mono=100.0)

        def timeout_with_remaining(*a, **kw):
            clock_rem.advance(4.0)  # 6.0s still remains (rem_at_call=10.0 <= 30.0)
            raise app.CoreAdapterTimeoutError('cutoff timeout')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=timeout_with_remaining):
            with self.assertRaises(app.CoreAdapterTimeoutError):
                app.select_due_checks(
                    self.db, checks_cfg, 1_700_000_000.0,
                    deadline=clock_rem.monotonic() + 10.0, mono_fn=clock_rem.monotonic, engine='rust',
                )

        # Contrast: when caller deadline HAS expired at timeout (FakeClock advances past deadline), local due fallback runs
        clock = FakeClock(mono=100.0)
        orig_invoke = app._invoke_core_adapter

        def timeout_after_deadline(*a, **kw):
            clock.advance(2.0)
            raise app.CoreAdapterTimeoutError('timed out')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=timeout_after_deadline):
            due = app.select_due_checks(
                self.db, checks_cfg, 1_700_000_000.0,
                deadline=clock.monotonic() + 1.0, mono_fn=clock.monotonic, engine='rust',
            )
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0]['name'], 'c1')

    def test_h6_wake_recovery_runs_with_delivery_enabled_and_zero_budget(self):
        app.ensure_check_schema(self.db)
        self._install_stub()

        def seed_tasks(include_todo):
            with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute('DELETE FROM check_tasks')
                conn.execute('DELETE FROM tasks')
                conn.execute(
                    "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-done', 't', 'r', '', '', '', '', 'done', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
                )
                conn.execute(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-done', 'c1', 'event', 'k-done', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
                )
                if include_todo:
                    conn.execute(
                        "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-todo', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:01+00:00', '', 'monitor', 'd')"
                    )
                    conn.execute(
                        "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-todo', 'c1', 'event', 'k-todo', 's1', 1, NULL, NULL, '2023-11-14T22:00:01+00:00')"
                    )

        # (a) delivery_enabled=True, pass_budget=0.0, done + todo -> recovers done (needs_wake=0), preserves truncated=True, zero fake failures
        for eng, expected in (('python', (set(), True, 0)), ('rust', (set(), True, 0))):
            seed_tasks(include_todo=True)
            self.stub_log.unlink(missing_ok=True)
            failed_out = set()
            reasons_out = []
            res = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=time.monotonic,
                pass_budget=0.0,
                delivery_enabled=True,
                failed_ids_out=failed_out,
                failure_reasons_out=reasons_out,
                engine=eng,
            )
            self.assertEqual(res, expected)
            self.assertEqual(failed_out, set())
            self.assertEqual(reasons_out, [])
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                done_nw, done_not = conn.execute("SELECT needs_wake, notified_at FROM check_tasks WHERE task_id='t-done'").fetchone()
                todo_nw = conn.execute("SELECT needs_wake FROM check_tasks WHERE task_id='t-todo'").fetchone()[0]
            self.assertEqual((done_nw, done_not, todo_nw), (0, None, 1))
            if eng == 'rust':
                self.assertEqual(self._read_stub_ops(), [])

        # (b) delivery_enabled=True, pass_budget=0.0, done only -> recovers done, returns (set(), False, 0) matching Python
        for eng in ('python', 'rust'):
            seed_tasks(include_todo=False)
            self.stub_log.unlink(missing_ok=True)
            res = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=time.monotonic,
                pass_budget=0.0,
                delivery_enabled=True,
                engine=eng,
            )
            self.assertEqual(res, (set(), False, 0))
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                done_nw = conn.execute("SELECT needs_wake FROM check_tasks WHERE task_id='t-done'").fetchone()[0]
            self.assertEqual(done_nw, 0)
            if eng == 'rust':
                self.assertEqual(self._read_stub_ops(), [])

    def test_h7_finalize_tick_cutoff_timeout_with_remaining_budget_fails_closed(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        clock = FakeClock()
        err_buf = io.StringIO()
        orig_run_cmd = app.run_check_command

        def cmd_leaves_ten_sec(*a, **kw):
            res = orig_run_cmd(*a, **kw)
            clock.advance(20.0)  # leaves 10.0s (<= 30s) for finalize_tick
            return res

        def finalize_timeout_with_remaining(payload, **kw):
            if payload.get('op') == 'finalize_tick':
                clock.advance(4.0)  # 6.0s > 0 still remains before tick_deadline
                raise app.CoreAdapterTimeoutError('core adapter timed out')
            return {'ok': True, 'op': payload.get('op'), 'run_ids': [], 'tick_ids': []}

        # J7: Deterministic remaining-budget finalize timeout (rem_at_call=10.0 <= 30.0, 6.0s left) -> MUST fail closed
        with mock.patch.object(app, 'run_check_command', side_effect=cmd_leaves_ten_sec), \
                mock.patch.object(app, '_invoke_core_adapter', side_effect=finalize_timeout_with_remaining), \
                contextlib.redirect_stderr(err_buf):
            body, rc = app.run_check_tick(
                self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic,
                tick_budget=30.0, finalize_reserve=10.0, wake_enabled=False,
            )
        self.assertEqual((rc, body['status']), (1, 'failed'))
        self.assertIn('timed out', body['error'])
        self.assertIn('failed to finalize check tick', err_buf.getvalue())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT status FROM check_ticks WHERE id=?', (body['tick_id'],)).fetchone()[0], 'failed')

        # Contrast boundary: when caller deadline HAS expired (_finalize_rem_sec() <= 0) on timeout, budget path preserves proposed status='ok'
        orig_invoke = app._invoke_core_adapter

        def finalize_timeout_after_deadline(payload, **kw):
            if payload.get('op') == 'finalize_tick':
                clock.advance(12.0)
                raise app.CoreAdapterTimeoutError('timed out at deadline')
            return {'ok': True, 'op': payload.get('op'), 'run_ids': [], 'tick_ids': []}

        clock.advance(120)
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=finalize_timeout_after_deadline):
            body_exp, rc_exp = app.run_check_tick(
                self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic,
                tick_budget=10.0, finalize_reserve=2.0, wake_enabled=False,
            )
        self.assertEqual((rc_exp, body_exp['status']), (0, 'ok'))

    def test_h9_finalize_tick_does_not_publish_ok_when_db_commit_fails(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub()
        app.ensure_check_schema(self.db)

        orig_check_db = app._check_db
        clock = FakeClock()

        @contextlib.contextmanager
        def fail_finalize_commit(dbp, *, busy_timeout_ms=5000):
            saw_finalize_update = [False]
            with orig_check_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                class SpyConn:
                    def execute(self, sql, params=()):
                        if 'UPDATE check_ticks' in sql:
                            saw_finalize_update[0] = True
                        return conn.execute(sql, params)

                    def __getattr__(self, item):
                        return getattr(conn, item)

                yield SpyConn()
                if saw_finalize_update[0]:
                    # Simulate commit I/O failure AFTER UPDATE executed and deadline expired
                    clock.advance(20.0)
                    raise sqlite3.OperationalError('disk I/O error on finalize commit')

        recorded = []

        class SpyOTel:
            enabled = True

            def record_counter(self, name, value, attrs=None):
                recorded.append(('counter', name, value, dict(attrs or {})))

            def record_histogram(self, name, value, attrs=None, unit=None):
                recorded.append(('hist', name, value, dict(attrs or {})))

            def flush(self):
                pass

        # Pre-seed check_ticks / checks via normal tick first? No, only wrap during finalize_tick (which passes finalize_busy_ms <= 1000 for tick_budget=10, finalize_reserve=1.0)
        with mock.patch.object(app, '_check_db', side_effect=fail_finalize_commit), \
                mock.patch.object(cue_otel, '_otel_metrics_from_env', return_value=SpyOTel()), \
                contextlib.redirect_stderr(io.StringIO()):
            body, rc = app.run_check_tick(
                self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic,
                tick_budget=10.0, finalize_reserve=1.0, wake_enabled=False,
            )
        self.assertEqual((rc, body['status']), (1, 'failed'))
        self.assertIn('disk I/O error on finalize commit', body['error'])
        self.assertIn(('counter', 'cue.tick.runs', 1, {'status': 'failed'}), recorded)
        self.assertFalse(any(r[3].get('status') == 'ok' for r in recorded))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            # Verify DB commit really rolled back (tick row remains 'running' because commit failed)
            self.assertEqual(conn.execute('SELECT status FROM check_ticks WHERE id=?', (body['tick_id'],)).fetchone()[0], 'running')

        # Also check commit failure while budget remains and db_error finalize_tick succeeds
        clock2 = FakeClock()

        @contextlib.contextmanager
        def fail_commit_with_budget(dbp, *, busy_timeout_ms=5000):
            saw_finalize_update = [False]
            with orig_check_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                class SpyConn:
                    def execute(self, sql, params=()):
                        if 'UPDATE check_ticks' in sql:
                            saw_finalize_update[0] = True
                        return conn.execute(sql, params)

                    def __getattr__(self, item):
                        return getattr(conn, item)

                yield SpyConn()
                if saw_finalize_update[0]:
                    raise sqlite3.OperationalError('commit failed before deadline')

        recorded.clear()
        with mock.patch.object(app, '_check_db', side_effect=fail_commit_with_budget), \
                mock.patch.object(cue_otel, '_otel_metrics_from_env', return_value=SpyOTel()), \
                contextlib.redirect_stderr(io.StringIO()):
            body2, rc2 = app.run_check_tick(
                self.db, self.config, now_fn=clock2.now, mono_fn=clock2.monotonic,
                tick_budget=10.0, finalize_reserve=1.0, wake_enabled=False,
            )
        self.assertEqual((rc2, body2['status']), (1, 'failed'))
        self.assertIn('commit failed before deadline', body2['error'])
        self.assertIn(('counter', 'cue.tick.runs', 1, {'status': 'failed'}), recorded)

    def test_j1_finalize_tick_rejects_mismatched_proposed_status_and_db_error_ok_claims(self):
        # Pattern 1 (CR#1): stagnation failure -> proposed_status='failed', stub returns ok/ok/ok + exit_code=0 -> must fail closed
        self._commit_config(
            '[core_engine]\nc10 = "rust"\nc12 = "rust"\n\n[task_stagnation]\nenabled = true\nthreshold_seconds = 60\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        _write_exec(
            self.stub_bin,
            """#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
op = req.get('op')
if op == 'detect_stagnation':
    print(json.dumps({'ok': False, 'op': op, 'error': {'code': 'boom', 'message': 'stagnation failed'}}))
    sys.exit(1)
elif op == 'select_prune_targets':
    print(json.dumps({'ok': True, 'op': op, 'run_ids': [], 'tick_ids': []}))
elif op == 'finalize_tick':
    tu = {'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
    rb = {'tick_id': req['tick_id'], 'status': 'ok', 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
    print(json.dumps({'ok': True, 'op': 'finalize_tick', 'tick_update': tu, 'result_body': rb, 'exit_code': 0, 'end_wake_truncated': False, 'otel': {'status': 'ok', 'duration_sec': 0.1}}))
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)
        clock = FakeClock()
        with contextlib.redirect_stderr(io.StringIO()):
            body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (1, 'failed'))
        self.assertIn('mismatch', body['error'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])
            self.assertEqual(conn.execute('SELECT status FROM check_ticks WHERE id=?', (body['tick_id'],)).fetchone()[0], 'failed')

        # Pattern 2 (CR#1 / L7): db_error path (expect_tick_update=False) where stub returns status='config_error' + exit_code=1
        # (passes generic status/exit_code and ok/aborted guards, rejected only by proposal-specific db_error check)
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        _write_exec(
            self.stub_bin,
            """#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
op = req.get('op')
if op == 'select_prune_targets':
    print(json.dumps({'ok': True, 'op': op, 'run_ids': [], 'tick_ids': []}))
elif op == 'finalize_tick':
    if req['db_error']:
        rb = {'tick_id': req['tick_id'], 'status': 'config_error', 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
        print(json.dumps({'ok': True, 'op': 'finalize_tick', 'tick_update': None, 'result_body': rb, 'exit_code': 1, 'end_wake_truncated': False, 'otel': {'status': 'config_error', 'duration_sec': 0.1}}))
    else:
        tu = {'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
        rb = {'tick_id': req['tick_id'], 'status': 'ok', 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
        print(json.dumps({'ok': True, 'op': 'finalize_tick', 'tick_update': tu, 'result_body': rb, 'exit_code': 0, 'end_wake_truncated': False, 'otel': {'status': 'ok', 'duration_sec': 0.1}}))
""",
        )
        orig_db = app._check_db

        @contextlib.contextmanager
        def fail_on_finalize_update(dbp, *, busy_timeout_ms=5000):
            saw = [False]
            with orig_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                class Spy:
                    def execute(self, sql, params=()):
                        if 'UPDATE check_ticks' in sql:
                            saw[0] = True
                        return conn.execute(sql, params)

                    def __getattr__(self, item):
                        return getattr(conn, item)

                yield Spy()
                if saw[0]:
                    raise sqlite3.OperationalError('disk full on finalize')

        clock.advance(120)
        with mock.patch.object(app, '_check_db', side_effect=fail_on_finalize_update), \
                contextlib.redirect_stderr(io.StringIO()):
            body2, rc2 = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc2, body2['status']), (1, 'failed'))
        self.assertIn('disk full on finalize', body2['error'])
        self.assertIn('status mismatch', body2['error'])

        # Direct validator checks for proposed_status / db_error combinations
        base_rb = {
            'tick_id': 1, 'status': 'ok',
            'started_at': '2023-11-14T22:00:00+00:00', 'finished_at': '2023-11-14T22:00:01+00:00',
            'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0,
        }
        with self.assertRaises(app.CoreAdapterError):
            app._adapter_validate_finalize_tick(
                {'tick_update': None, 'result_body': base_rb, 'exit_code': 0, 'end_wake_truncated': False, 'otel': {'status': 'ok', 'duration_sec': 0.1}},
                expect_tick_update=False, expected_tick_id=1, proposed_status='ok', proposed_exit_code=0,
            )
        with self.assertRaises(app.CoreAdapterError):
            app._adapter_validate_finalize_tick(
                {
                    'tick_update': {'tick_id': 1, 'finished_at': '2023-11-14T22:00:01+00:00', 'status': 'aborted', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0},
                    'result_body': {**base_rb, 'status': 'aborted'}, 'exit_code': 0, 'end_wake_truncated': False,
                    'otel': {'status': 'aborted', 'duration_sec': 0.1},
                },
                expect_tick_update=True, expected_tick_id=1, proposed_status='ok', proposed_exit_code=0,
            )

    def test_j5_wake_prepare_timeout_or_error_before_deadline_runs_local_recovery(self):
        app.ensure_check_schema(self.db)

        def seed():
            with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute('DELETE FROM check_tasks')
                conn.execute('DELETE FROM tasks')
                for tid, lane, pane in (('t-done', 'done', ''), ('t-claimed', 'todo', 'pane1'), ('t-todo', 'todo', '')):
                    conn.execute(
                        "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES(?, 't', 'r', ?, '', '', '', ?, NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')",
                        (tid, pane, lane),
                    )
                    conn.execute(
                        "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES(?, 'c1', 'event', ?, 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')",
                        (tid, f'k-{tid}'),
                    )

        for exc_cls in (app.CoreAdapterTimeoutError, app.CoreAdapterError):
            seed()
            clock = FakeClock(mono=100.0)
            failed_out, reasons_out = set(), []

            def fail_before_deadline(*a, **kw):
                clock.advance(0.5)  # 4.5s remaining out of 5.0s
                raise exc_cls('wake_prepare stalled/failed before deadline')

            with mock.patch.object(app, '_invoke_core_adapter', side_effect=fail_before_deadline):
                res = app.run_wake_pass(
                    self.db,
                    now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                    mono_fn=clock.monotonic,
                    pass_budget=5.0,
                    delivery_enabled=True,
                    failed_ids_out=failed_out,
                    failure_reasons_out=reasons_out,
                    engine='rust',
                )
            self.assertEqual(res, ({'__wake_prepare__'}, True, 0))
            self.assertEqual(failed_out, {'__wake_prepare__'})
            self.assertTrue(any('wake_prepare:' in r for r in reasons_out))
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                nw = dict(conn.execute('SELECT task_id, needs_wake FROM check_tasks').fetchall())
            self.assertEqual(nw, {'t-done': 0, 't-claimed': 0, 't-todo': 1})

        # CR#5 done-only case: wake_prepare timeout before pass deadline still clears done task needs_wake=0
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM check_tasks WHERE task_id != 't-done'")
            conn.execute("DELETE FROM tasks WHERE id != 't-done'")
            conn.execute("UPDATE check_tasks SET needs_wake = 1 WHERE task_id = 't-done'")
        clock2 = FakeClock(mono=100.0)
        failed_out2, reasons_out2 = set(), []
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=lambda *a, **kw: (_ for _ in ()).throw(app.CoreAdapterTimeoutError('cutoff'))):
            res2 = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=clock2.monotonic,
                pass_budget=5.0,
                delivery_enabled=True,
                failed_ids_out=failed_out2,
                failure_reasons_out=reasons_out2,
                engine='rust',
            )
        self.assertEqual(res2, ({'__wake_prepare__'}, True, 0))
        self.assertEqual(failed_out2, {'__wake_prepare__'})
        self.assertTrue(any('wake_prepare:' in r for r in reasons_out2))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT needs_wake FROM check_tasks WHERE task_id='t-done'").fetchone()[0], 0)

    def test_j5b_wake_prepare_timeout_after_spending_sufficient_budget_counts_failure(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-todo', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-todo', 'c1', 'event', 'k-todo', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        clock = FakeClock(mono=100.0)
        failed_out, reasons_out = set(), []

        def timeout_after_full_budget(payload, **kw):
            self.assertEqual(payload.get('op'), 'wake_prepare')
            self.assertGreater(kw['timeout'], 0.0)
            clock.advance(5.0)  # 十分な予算で起動した後、残予算を使い切って timeout
            raise app.CoreAdapterTimeoutError('wake_prepare hung with budget')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=timeout_after_full_budget):
            res = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=clock.monotonic,
                pass_budget=5.0,
                delivery_enabled=True,
                failed_ids_out=failed_out,
                failure_reasons_out=reasons_out,
                engine='rust',
            )
        self.assertEqual(res, ({'__wake_prepare__'}, True, 0))
        self.assertEqual(failed_out, {'__wake_prepare__'})
        self.assertTrue(any('wake_prepare:' in r for r in reasons_out))

    def test_j5c_wake_prepare_timeout_with_tiny_budget_is_not_counted(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-todo', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-todo', 'c1', 'event', 'k-todo', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        clock = FakeClock(mono=100.0)
        failed_out, reasons_out = set(), []

        def timeout_after_tiny_budget(payload, **kw):
            self.assertEqual(payload.get('op'), 'wake_prepare')
            self.assertLessEqual(kw['timeout'], app.CHECK_WAKE_PREPARE_MIN_LAUNCH_SEC)
            clock.advance(kw['timeout'])
            raise app.CoreAdapterTimeoutError('wake_prepare cutoff')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=timeout_after_tiny_budget), \
                mock.patch.object(app.time, 'monotonic', side_effect=clock.monotonic):
            res = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=clock.monotonic,
                pass_budget=app.CHECK_WAKE_PREPARE_MIN_LAUNCH_SEC,
                delivery_enabled=True,
                failed_ids_out=failed_out,
                failure_reasons_out=reasons_out,
                engine='rust',
            )
        self.assertEqual(res, (set(), True, 0))
        self.assertEqual(failed_out, set())
        self.assertEqual(reasons_out, [])

    def test_j5d_wake_prepare_failure_survives_recovery_contention(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-todo', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-todo', 'c1', 'event', 'k-todo', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        orig_db = app._check_db
        contended = [0]

        @contextlib.contextmanager
        def contended_recovery(dbp, *, busy_timeout_ms=5000):
            with orig_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                class Spy:
                    def execute(self, sql, params=()):
                        if 'UPDATE check_tasks' in sql:
                            contended[0] += 1
                            raise sqlite3.OperationalError('database is locked')
                        return conn.execute(sql, params)

                    def __getattr__(self, item):
                        return getattr(conn, item)

                yield Spy()

        failed_out, reasons_out = set(), []
        with mock.patch.object(app, '_check_db', side_effect=contended_recovery), \
                mock.patch.object(app, '_invoke_core_adapter', side_effect=app.CoreAdapterError('wake_prepare failed')):
            res = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=FakeClock(mono=100.0).monotonic,
                pass_budget=5.0,
                delivery_enabled=True,
                stop_on_db_contention=True,
                failed_ids_out=failed_out,
                failure_reasons_out=reasons_out,
                engine='rust',
            )
        self.assertEqual(res, ({'__wake_prepare__'}, True, 0))
        self.assertEqual(failed_out, {'__wake_prepare__'})
        self.assertTrue(any('wake_prepare:' in r for r in reasons_out))
        self.assertGreaterEqual(contended[0], 1)

    def test_j5f_initial_db_contention_returns_gracefully(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-todo', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-todo', 'c1', 'event', 'k-todo', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        orig_db = app._check_db
        contended = [0]

        @contextlib.contextmanager
        def contended_begin(dbp, *, busy_timeout_ms=5000):
            with orig_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                class Spy:
                    def execute(self, sql, params=()):
                        if 'BEGIN IMMEDIATE' in sql:
                            contended[0] += 1
                            raise sqlite3.OperationalError('database is locked')
                        return conn.execute(sql, params)

                    def __getattr__(self, item):
                        return getattr(conn, item)

                yield Spy()

        with mock.patch.object(app, '_check_db', side_effect=contended_begin):
            res = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=FakeClock(mono=100.0).monotonic,
                pass_budget=5.0,
                delivery_enabled=True,
                stop_on_db_contention=True,
                engine='rust',
            )
        self.assertEqual(contended[0], 1)
        self.assertEqual(res, (set(), True, 0))

    def test_j5e_wake_prepare_skip_excludes_failure_sentinel_ids(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('__wake_prepare__', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('__wake_prepare__', 'c1', 'event', 'k-sentinel', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        captured = {}

        def fake_adapter(payload, **kw):
            op = payload.get('op')
            if op == 'wake_prepare':
                captured['skip'] = list(payload['skip_task_ids'])
                captured['row_ids'] = [r['task_id'] for r in payload['rows']]
                candidates = []
                for r in payload['rows']:
                    if not r['needs_wake'] or r['task_id'] in payload['skip_task_ids']:
                        continue
                    candidates.append({
                        'task_id': r['task_id'], 'check_name': r['check_name'], 'kind': r['kind'],
                        'dedup_key': r['dedup_key'], 'skill': r['skill'],
                        'created_at': r['created_at'], 'last_wake_attempt_at': r['last_wake_attempt_at'],
                    })
                return {
                    'ok': True, 'op': 'wake_prepare', 'recovery': {'task_ids': [], 'items': [], 'sets_notified_at': False},
                    'candidates': candidates,
                }
            if op == 'wake_evaluate_pass':
                return {
                    'ok': True, 'op': 'wake_evaluate_pass',
                    'failed_task_ids': [], 'truncated': False, 'attempted_count': 1,
                }
            self.fail(f'unexpected adapter op: {op}')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=fake_adapter):
            res = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=FakeClock(mono=100.0).monotonic,
                skip_task_ids={'__wake_prepare__', '__wake_evaluate_pass__'},
                pass_budget=20.0,
                delivery_enabled=True,
                deliver_fn=lambda candidate, timeout: (True, ''),
                engine='rust',
            )
        self.assertIn('__wake_prepare__', captured['row_ids'])
        self.assertEqual(captured['skip'], [])
        self.assertEqual(res, (set(), False, 1))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute("SELECT needs_wake FROM check_tasks WHERE task_id='__wake_prepare__'").fetchone()[0],
                0,
            )

    def test_j9_wake_evaluate_pass_and_prune_timeout_with_remaining_budget_fail_closed(self):
        app.ensure_check_schema(self.db)
        cutoff_ts = 1_700_000_000.0
        cutoff_iso = app._iso_utc(cutoff_ts)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(1, ?, ?, 'ok', 0, 0, 0, 0)",
                (app._iso_utc(cutoff_ts - 100), app._iso_utc(cutoff_ts - 99)),
            )
            conn.execute(
                "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(1, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)",
                (app._iso_utc(cutoff_ts - 50), app._iso_utc(cutoff_ts - 49)),
            )
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t1', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t1', 'c1', 'event', 'k1', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )

        # 1. prune_check_history timeout with 4.0s remaining (rem=5.0 <= 30.0) MUST raise CoreAdapterTimeoutError
        clock_p = FakeClock(mono=100.0)
        run_calls = []

        def prune_timeout_with_rem(*a, **kw):
            run_calls.append(kw['timeout'])
            self.assertGreater(kw['timeout'], 0.0)
            self.assertLessEqual(kw['timeout'], 5.0)
            clock_p.advance(1.0)
            raise app.CoreAdapterTimeoutError('stalled prune adapter')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=prune_timeout_with_rem):
            with self.assertRaises(app.CoreAdapterTimeoutError):
                app.prune_check_history(self.db, 2, cutoff_iso, batch_size=200, deadline=105.0, mono_fn=clock_p.monotonic, engine='rust')
        self.assertEqual(len(run_calls), 1)

        # 1b. Contrast: prune_check_history timeout when deadline HAS expired returns False
        clock_p2 = FakeClock(mono=100.0)
        run_calls2 = []

        def prune_timeout_expired(*a, **kw):
            run_calls2.append(kw['timeout'])
            self.assertGreater(kw['timeout'], 0.0)
            self.assertLessEqual(kw['timeout'], 5.0)
            clock_p2.advance(5.0)
            raise app.CoreAdapterTimeoutError('expired prune adapter')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=prune_timeout_expired):
            self.assertFalse(
                app.prune_check_history(self.db, 2, cutoff_iso, batch_size=200, deadline=105.0, mono_fn=clock_p2.monotonic, engine='rust')
            )
        self.assertEqual(len(run_calls2), 1)

        # 1c. prune_check_history ticks-loop timeout with remaining budget MUST raise CoreAdapterTimeoutError
        db_ticks = self.register_db(self.root / 'j9_ticks_only.sqlite3')
        app.ensure_check_schema(db_ticks)
        with contextlib.closing(sqlite3.connect(db_ticks)) as conn, conn:
            conn.execute(
                "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(1, ?, ?, 'ok', 0, 0, 0, 0)",
                (app._iso_utc(cutoff_ts - 100), app._iso_utc(cutoff_ts - 99)),
            )
        clock_t = FakeClock(mono=100.0)
        tick_calls = []

        def prune_ticks_timeout_with_rem(payload, **kw):
            if not payload.get('ticks'):
                return {'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}
            tick_calls.append(kw.get('timeout'))
            self.assertGreater(kw['timeout'], 0.0)
            self.assertLessEqual(kw['timeout'], 5.0)
            clock_t.advance(1.0)
            raise app.CoreAdapterTimeoutError('stalled prune ticks adapter')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=prune_ticks_timeout_with_rem):
            with self.assertRaises(app.CoreAdapterTimeoutError):
                app.prune_check_history(db_ticks, 2, cutoff_iso, batch_size=200, deadline=105.0, mono_fn=clock_t.monotonic, engine='rust')
        self.assertEqual(len(tick_calls), 1)

        # 1d. Contrast: prune_check_history ticks-loop timeout when deadline HAS expired returns False
        clock_t2 = FakeClock(mono=100.0)
        tick_calls2 = []

        def prune_ticks_timeout_expired(payload, **kw):
            if not payload.get('ticks'):
                return {'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}
            tick_calls2.append(kw.get('timeout'))
            self.assertGreater(kw['timeout'], 0.0)
            self.assertLessEqual(kw['timeout'], 5.0)
            clock_t2.advance(5.0)
            raise app.CoreAdapterTimeoutError('expired prune ticks adapter')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=prune_ticks_timeout_expired):
            self.assertFalse(
                app.prune_check_history(db_ticks, 2, cutoff_iso, batch_size=200, deadline=105.0, mono_fn=clock_t2.monotonic, engine='rust')
            )
        self.assertEqual(len(tick_calls2), 1)

        # 2. wake_evaluate_pass timeout with 4.0s remaining (eval_rem=5.0 <= 30.0) MUST fail closed
        clock_w = FakeClock(mono=100.0)

        def wake_eval_timeout_with_rem(payload, **kw):
            if payload.get('op') == 'wake_prepare':
                return {
                    'ok': True, 'op': 'wake_prepare', 'recovery': {'task_ids': []},
                    'candidates': [{'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'dedup_key': 'k1', 'skill': 's1', 'created_at': '2023-11-14T22:00:00+00:00', 'last_wake_attempt_at': None}],
                }
            clock_w.advance(1.0)
            raise app.CoreAdapterTimeoutError('stalled wake_evaluate_pass')

        reasons_w = []
        failed_w = set()
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=wake_eval_timeout_with_rem):
            wres = app.run_wake_pass(
                self.db, now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=clock_w.monotonic, pass_budget=5.0, item_timeout=1.0,
                deliver_fn=lambda c, t: (True, ''),
                failed_ids_out=failed_w, failure_reasons_out=reasons_w, engine='rust',
            )
        self.assertEqual(wres, ({'__wake_evaluate_pass__'}, True, 1))
        self.assertEqual(failed_w, {'__wake_evaluate_pass__'})
        self.assertTrue(any('wake_evaluate_pass:' in r for r in reasons_w))

        # 2b. Contrast: wake_evaluate_pass timeout when pass deadline HAS expired preserves delivery outcome
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE check_tasks SET needs_wake = 1 WHERE task_id = 't1'")
        clock_w2 = FakeClock(mono=100.0)

        def wake_eval_timeout_expired(payload, **kw):
            if payload.get('op') == 'wake_prepare':
                return {
                    'ok': True, 'op': 'wake_prepare', 'recovery': {'task_ids': []},
                    'candidates': [{'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'dedup_key': 'k1', 'skill': 's1', 'created_at': '2023-11-14T22:00:00+00:00', 'last_wake_attempt_at': None}],
                }
            clock_w2.advance(5.0)
            raise app.CoreAdapterTimeoutError('expired wake_evaluate_pass')

        reasons_w2 = []
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=wake_eval_timeout_expired):
            wres2 = app.run_wake_pass(
                self.db, now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
                mono_fn=clock_w2.monotonic, pass_budget=5.0, item_timeout=1.0,
                deliver_fn=lambda c, t: (True, ''),
                failure_reasons_out=reasons_w2, engine='rust',
            )
        self.assertEqual(wres2, (set(), False, 1))
        self.assertEqual(reasons_w2, [])

    def test_j10_int64_bounds_enforced_for_mirror_stagnation_commit_and_prune(self):
        # 1. plan_mirror_sync returning fault_threshold=2**63 must fail with CoreAdapterError and finalize tick as failed (not OverflowError / running)
        self._commit_config(
            '[core_engine]\nc1 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        self._install_stub()
        clock = FakeClock()
        orig_invoke = app._invoke_core_adapter

        def mirror_overflow(payload, **kw):
            if payload.get('op') == 'plan_mirror_sync':
                return {
                    'ok': True, 'op': 'plan_mirror_sync', 'count': 1,
                    'ops': [{
                        'action': 'insert', 'name': 'c1', 'interval': 60.0, 'command': '["scripts/ok.sh"]',
                        'timeout': 10.0, 'skill': 's1', 'env': '{}', 'fault_threshold': 9223372036854775808,
                        'enabled': True, 'toml_order': 0, 'fault_count': 0, 'prev_command': '["/x"]',
                    }],
                }
            return orig_invoke(payload, **kw)

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=mirror_overflow), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT status FROM check_ticks").fetchall(), [('failed',)])

        # 2. detect_stagnation returning needs_wake=2**63 must finalize tick as failed (no OverflowError / running)
        self._commit_config(
            '[core_engine]\nc10 = "rust"\n\n[task_stagnation]\nenabled = true\nthreshold_seconds = 60\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )

        def stagnation_overflow(payload, **kw):
            if payload.get('op') == 'detect_stagnation':
                return {
                    'ok': True, 'op': 'detect_stagnation', 'action': 'created', 'oldest_task_id': 't0',
                    'task': {
                        'title': 'stag', 'request': 'req', 'remaining': 'rem', 'lane': 'todo',
                        'task_kind': 'monitor', 'done_when': 'dw', 'check_name': '__stagnation__',
                        'kind': 'stagnation', 'dedup_key': '', 'skill': 's1',
                        'needs_wake': 9223372036854775808,
                    },
                }
            return orig_invoke(payload, **kw)

        clock.advance(120)
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=stagnation_overflow), \
                contextlib.redirect_stderr(io.StringIO()):
            body_s, rc_s = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc_s, body_s['status']), (1, 'failed'))
        self.assertIn('expected int <= 9223372036854775807', body_s['error'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

        # 3. difftest_run returning events_deferred=2**63 must fail with CoreAdapterError and finalize tick as failed
        self._commit_config(
            '[core_engine]\nc4_c8 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )

        def commit_overflow(payload, **kw):
            if payload.get('op') is None:
                return {'outcome': 'ok_silent', 'events': [], 'events_deferred': 9223372036854775808, 'tasks_created': [], 'fault_task_created': False}
            return orig_invoke(payload, **kw)

        clock.advance(120)
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=commit_overflow), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

        # 4. select_prune_targets returning run_ids=[2**63] or tick_ids=[-(2**63)-1] must fail with CoreAdapterError and finalize tick as failed
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )

        def prune_overflow(payload, **kw):
            if payload.get('op') == 'select_prune_targets':
                return {'ok': True, 'op': 'select_prune_targets', 'run_ids': [9223372036854775808], 'tick_ids': []}
            return orig_invoke(payload, **kw)

        clock.advance(120)
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=prune_overflow), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(app.CoreAdapterError):
                app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

    def test_k2_finalize_tick_huge_int_duration_fails_closed(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        _write_exec(
            self.stub_bin,
            """#!/usr/bin/env python3
import json, sys
req = json.load(sys.stdin)
op = req.get('op')
if op == 'select_prune_targets':
    print(json.dumps({'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []}))
elif op == 'finalize_tick':
    tu = {'tick_id': req['tick_id'], 'finished_at': req['finished_at'], 'status': 'ok', 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
    rb = {'tick_id': req['tick_id'], 'status': 'ok', 'started_at': req['started_at'], 'finished_at': req['finished_at'], 'wake_failed': 0, 'unnotified_tasks': 0, 'checks_deferred': 0}
    print(json.dumps({'ok': True, 'op': 'finalize_tick', 'tick_update': tu, 'result_body': rb, 'exit_code': 0, 'end_wake_truncated': False, 'otel': {'status': 'ok', 'duration_sec': 10**400}}))
""",
        )
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.stub_bin)
        clock = FakeClock()
        with contextlib.redirect_stderr(io.StringIO()):
            body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (1, 'failed'))
        self.assertIn('expected finite number', body['error'])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT status FROM check_ticks WHERE id=?", (body['tick_id'],)).fetchone()[0], 'failed')
            self.assertEqual(conn.execute("SELECT * FROM check_ticks WHERE status='running'").fetchall(), [])

    def test_l2_rejects_non_one_needs_wake_from_adapter(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('old-todo', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('old-todo', 'c1', 'event', 'k-old', 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )

        for bad_nw in (2, 0):
            # 1. detect_stagnation returning needs_wake != 1 must raise CoreAdapterError and insert nothing
            self._install_stub(custom_handlers={
                'detect_stagnation': {
                    'ok': True, 'op': 'detect_stagnation', 'action': 'created', 'oldest_task_id': 'old-todo',
                    'task': {
                        'check_name': '__stagnation__', 'kind': 'stagnation', 'dedup_key': '',
                        'title': 'stag', 'request': 'req', 'remaining': 'rem', 'lane': 'todo',
                        'task_kind': 'monitor', 'done_when': 'dw', 'skill': '', 'needs_wake': bad_nw,
                    },
                },
            })
            with self.assertRaises(app.CoreAdapterError, msg=f'detect_stagnation must reject needs_wake={bad_nw}'):
                app.detect_task_stagnation(
                    self.db, 1700000000.0, {'enabled': True, 'threshold_seconds': 60}, engine='rust',
                )
            with contextlib.closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM check_tasks').fetchone()[0], 1)
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)

            # 2. commit_check_run (difftest_run) returning tasks_created with needs_wake != 1 must raise CoreAdapterError and rollback
            for task_kind in ('event', 'fault'):
                self._install_stub(custom_handlers={
                    'difftest_run': {
                        'outcome': 'fired' if task_kind == 'event' else 'failed_exit',
                        'events': [{'dedup_key': 'k-new', 'outcome': 'fired'}] if task_kind == 'event' else [],
                        'events_deferred': 0,
                        'tasks_created': [{
                            'kind': task_kind, 'dedup_key': 'k-new' if task_kind == 'event' else '',
                            'title': 't', 'request': 'r', 'lane': 'todo',
                            'task_kind': 'monitor', 'done_when': 'dw', 'skill': 's1', 'needs_wake': bad_nw,
                        }],
                        'fault_task_created': task_kind == 'fault',
                    },
                })
                chk = {'name': 'c1', 'skill': 's1', 'fault_threshold': 1, 'clock_anomaly': False}
                with self.assertRaises(app.CoreAdapterError, msg=f'commit_check_run must reject needs_wake={bad_nw} ({task_kind})'):
                    app.commit_check_run(
                        self.db, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
                        exit_code=0 if task_kind == 'event' else 1,
                        raw_stdout=b'{"key":"k-new","title":"t","body":"b"}\n' if task_kind == 'event' else b'',
                        raw_stderr=b'', timed_out=False, aborted=False,
                        c3_engine='python', c4_c8_engine='rust',
                    )
                with contextlib.closing(sqlite3.connect(self.db)) as conn:
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM check_tasks').fetchone()[0], 1)
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM check_runs').fetchone()[0], 0)

    def test_l3_select_due_single_oversized_entry_and_mid_batch_deadline(self):
        app.ensure_check_schema(self.db)
        # 1. Single check entry exceeding batch byte limit must fail closed with CoreAdapterError (no adapter call, no infinite loop)
        oversized_name = 'x' * (1024 * 1024)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES(?, 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')",
                (oversized_name,),
            )
        checks_cfg = [{'name': oversized_name, 'interval': 60.0, 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 0}]
        invoke_calls = []
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=lambda *a, **kw: invoke_calls.append(a)):
            with self.assertRaises(app.CoreAdapterError):
                app.select_due_checks(self.db, checks_cfg, 1_700_000_000.0, engine='rust')
        self.assertEqual(invoke_calls, [])

        # 2. Mid-batch deadline exhaustion: batch 1 succeeds, batch 2 hits expired deadline -> full local due fallback (no partial result)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM checks')
            batch_cfg = []
            # 1600 checks x 750-char names (~1.2 MB total -> 2 batches)
            for idx in range(1600):
                cname = f'chk_{idx:04d}_' + ('a' * 740)
                conn.execute(
                    "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES(?, 60, '[\"x\"]', 10, 's1', '{}', 3, 1, ?, '2023-11-14T22:00:00+00:00')",
                    (cname, 1600 - idx),
                )
                batch_cfg.append({'name': cname, 'interval': 60.0, 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 1600 - idx})

        clock = FakeClock(mono=100.0)
        batch_calls = [0]

        def batch_deadline_on_second(payload, **kw):
            batch_calls[0] += 1
            if batch_calls[0] == 1:
                return {
                    'ok': True, 'op': 'select_due', 'count': len(payload['checks']),
                    'due': [
                        {
                            'name': c['name'], 'interval': c['interval'], 'toml_order': c['toml_order'],
                            'priority_group': 0, 'clock_anomaly': False,
                            'last_started': None, 'last_actual_started_at': None, 'last_outcome': None,
                            'last_started_ts': None, 'last_actual_started_at_ts': None,
                        }
                        for c in payload['checks']
                    ],
                }
            clock.advance(10.0)
            raise app.CoreAdapterTimeoutError('batch 2 expired at deadline')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=batch_deadline_on_second):
            due_fallback = app.select_due_checks(
                self.db, batch_cfg, 1_700_000_000.0,
                deadline=clock.monotonic() + 5.0, mono_fn=clock.monotonic, engine='rust',
            )
        self.assertEqual(batch_calls[0], 2)
        self.assertEqual(len(due_fallback), 1600)
        self.assertEqual([d['name'] for d in due_fallback], [c['name'] for c in reversed(batch_cfg)])

        # 3. Stalled timeout on batch 2 while caller budget still remains -> raises CoreAdapterTimeoutError
        clock_stall = FakeClock(mono=100.0)
        stall_calls = [0]

        def batch_stall_on_second(payload, **kw):
            stall_calls[0] += 1
            if stall_calls[0] == 1:
                return {
                    'ok': True, 'op': 'select_due', 'count': len(payload['checks']),
                    'due': [
                        {
                            'name': c['name'], 'interval': c['interval'], 'toml_order': c['toml_order'],
                            'priority_group': 0, 'clock_anomaly': False,
                            'last_started': None, 'last_actual_started_at': None, 'last_outcome': None,
                            'last_started_ts': None, 'last_actual_started_at_ts': None,
                        }
                        for c in payload['checks']
                    ],
                }
            clock_stall.advance(1.0)
            raise app.CoreAdapterTimeoutError('stalled on batch 2')

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=batch_stall_on_second):
            with self.assertRaises(app.CoreAdapterTimeoutError):
                app.select_due_checks(
                    self.db, batch_cfg, 1_700_000_000.0,
                    deadline=clock_stall.monotonic() + 10.0, mono_fn=clock_stall.monotonic, engine='rust',
                )
        self.assertEqual(stall_calls[0], 2)

    def test_l4_prune_rejects_out_of_snapshot_or_duplicate_ids_without_deleting(self):
        cutoff_ts = 1_700_000_000.0
        cutoff_iso = app._iso_utc(cutoff_ts)

        def seed_l4_db(path):
            app.ensure_check_schema(path)
            with contextlib.closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('DELETE FROM check_run_events')
                conn.execute('DELETE FROM check_runs')
                conn.execute('DELETE FROM check_ticks')
                # Tick 1: expired and empty once run 1 is removed
                # Tick 2: fresh (current tick)
                # Tick 3: expired by time, but holds fresh run 23 so excluded from ticks_snapshot
                for tid, ts in (
                    (1, app._iso_utc(cutoff_ts - 100)),
                    (2, app._iso_utc(cutoff_ts + 100)),
                    (3, app._iso_utc(cutoff_ts - 90)),
                ):
                    conn.execute(
                        "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, ?, ?, 'ok', 0, 0, 0, 0)",
                        (tid, ts, ts),
                    )
                for rid, tid, ts in (
                    (1, 1, app._iso_utc(cutoff_ts - 50)),
                    (22, 2, app._iso_utc(cutoff_ts + 10)),
                    (23, 3, app._iso_utc(cutoff_ts + 20)),
                ):
                    conn.execute(
                        "INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(?, ?, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)",
                        (rid, tid, ts, ts),
                    )
                    conn.execute(
                        "INSERT INTO check_run_events(run_id, dedup_key, outcome, task_id, suppressed_by_task_id) VALUES(?, ?, 'fired', 't', NULL)",
                        (rid, f'k-{rid}'),
                    )

        # 1. Stub returning out-of-snapshot fresh run ID (22) must raise CoreAdapterError and delete nothing
        seed_l4_db(self.db)
        self._install_stub(custom_handlers={
            'select_prune_targets': {'ok': True, 'op': 'select_prune_targets', 'run_ids': [22], 'tick_ids': []},
        })
        with self.assertRaises(app.CoreAdapterError):
            app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust')
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT id FROM check_runs ORDER BY id')], [1, 22, 23])
            self.assertEqual([r[0] for r in conn.execute('SELECT run_id FROM check_run_events ORDER BY run_id')], [1, 22, 23])

        # 2. Stub returning duplicate in-snapshot run ID [1, 1] must raise CoreAdapterError and rollback
        self._install_stub(custom_handlers={
            'select_prune_targets': {'ok': True, 'op': 'select_prune_targets', 'run_ids': [1, 1], 'tick_ids': []},
        })
        with self.assertRaises(app.CoreAdapterError):
            app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust')
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT id FROM check_runs ORDER BY id')], [1, 22, 23])

        # 2b. Stub returning duplicate in-snapshot tick ID [1, 1] must raise CoreAdapterError and rollback
        seed_l4_db(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM check_run_events WHERE run_id=1")
            conn.execute("DELETE FROM check_runs WHERE id=1")
        with mock.patch.object(
            app, '_invoke_core_adapter',
            side_effect=lambda payload, **kw: {
                'ok': True, 'op': 'select_prune_targets',
                'run_ids': [r['id'] for r in payload['runs']],
                'tick_ids': [1, 1] if payload['ticks'] else [],
            },
        ):
            with self.assertRaises(app.CoreAdapterError):
                app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust')
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT id FROM check_ticks ORDER BY id')], [1, 2, 3])

        # 3. Stub returning out-of-snapshot tick ID (3, which still has run 23) must raise CoreAdapterError and keep tick 3
        with mock.patch.object(
            app, '_invoke_core_adapter',
            side_effect=lambda payload, **kw: {
                'ok': True, 'op': 'select_prune_targets',
                'run_ids': [r['id'] for r in payload['runs']],
                'tick_ids': [3] if payload['ticks'] else [],
            },
        ):
            with self.assertRaises(app.CoreAdapterError):
                app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust')
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT id FROM check_ticks ORDER BY id')], [1, 2, 3])
            self.assertEqual([r[0] for r in conn.execute('SELECT id FROM check_runs ORDER BY id')], [22, 23])

        # 4. Normal in-snapshot IDs delete expired empty tick 1 and expired run 1 while preserving tick 3 & fresh runs
        seed_l4_db(self.db)
        with mock.patch.object(
            app, '_invoke_core_adapter',
            side_effect=lambda payload, **kw: {
                'ok': True, 'op': 'select_prune_targets',
                'run_ids': [r['id'] for r in payload['runs']],
                'tick_ids': [t['id'] for t in payload['ticks']],
            },
        ):
            self.assertTrue(app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust'))
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT id FROM check_runs ORDER BY id')], [22, 23])
            self.assertEqual([r[0] for r in conn.execute('SELECT run_id FROM check_run_events ORDER BY run_id')], [22, 23])
            self.assertEqual([r[0] for r in conn.execute('SELECT id FROM check_ticks ORDER BY id')], [2, 3])

    def test_s1_check_status_data_rejects_old_adapter_without_tick_summary_applied(self):
        app.ensure_check_schema(self.db)
        now_ts = 1_700_000_000.0
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            for idx in range(1, 31):
                ts = app._iso_utc(now_ts - 3600 + idx)
                conn.execute(
                    "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, ?, ?, ?, ?, ?, ?, 0)",
                    (idx, ts, ts, 'ok' if idx == 1 else 'failed', 2 if idx == 2 else 0, 0, 1 if idx == 3 else 0),
                )

        # Old adapter response omitting `tick_summary_applied` (or setting it to False) must fail closed
        base_old_resp = {
            'ok': True,
            'op': 'check_status_data',
            'last_ok_tick_at': None,
            'recent_ticks': [],
            'running_leftover_count': 0,
            'running_in_progress_count': 0,
            'unnotified_tasks': 0,
            'last_completed_wake_failed': 0,
            'checks_deferred_24h': {'total': 0, 'ticks': 0},
            'events_deferred_24h': 0,
            'max_overdue_sec': 0.0,
            'max_overdue_check': None,
        }
        for bad_resp in (
            base_old_resp,
            dict(base_old_resp, tick_summary_applied=False),
            dict(base_old_resp, tick_summary_applied=1),
        ):
            self._install_stub(custom_handlers={'check_status_data': bad_resp})
            with self.assertRaises(app.CoreAdapterError):
                app.check_status_data(self.db, limit=5, now_fn=lambda: now_ts, engine='rust')

    def test_t2_check_status_data_without_tick_summary_rejects_unexpected_or_non_bool_applied(self):
        now_ts = 1_700_000_000.0
        base_resp = {
            'ok': True,
            'op': 'check_status_data',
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

        # Case 1: missing DB -> tick_summary is None; Case 2: DB exists without check_ticks -> tick_summary is None
        no_ticks_db = self.register_db(self.root / 'no_ticks.sqlite3')
        with contextlib.closing(sqlite3.connect(no_ticks_db)) as conn, conn:
            conn.execute('CREATE TABLE dummy(x INTEGER)')

        for target_db in (self.db, no_ticks_db):
            for ok_resp in (base_resp, dict(base_resp, tick_summary_applied=False)):
                self.stub_log.unlink(missing_ok=True)
                self._install_stub(custom_handlers={'check_status_data': ok_resp})
                got = app.check_status_data(target_db, limit=5, now_fn=lambda: now_ts, engine='rust')
                self.assertEqual(got['recent_ticks'], [])
                logged = [json.loads(line) for line in self.stub_log.read_text(encoding='utf-8').splitlines() if line.strip()]
                self.assertEqual(len(logged), 1)
                self.assertNotIn('tick_summary', logged[0]['req'])

            for bad_applied in (True, 1, 0, 'true', None):
                self.stub_log.unlink(missing_ok=True)
                self._install_stub(custom_handlers={'check_status_data': dict(base_resp, tick_summary_applied=bad_applied)})
                with self.assertRaises(app.CoreAdapterError):
                    app.check_status_data(target_db, limit=5, now_fn=lambda: now_ts, engine='rust')
                logged = [json.loads(line) for line in self.stub_log.read_text(encoding='utf-8').splitlines() if line.strip()]
                self.assertEqual(len(logged), 1)
                self.assertNotIn('tick_summary', logged[0]['req'])

    def test_c1_select_due_checks_deadline_expired_during_batch_build_falls_back_before_entry_size_error(self):
        app.ensure_check_schema(self.db)
        oversized_name = 'x' * 1_100_000
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES(?, 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')",
                (oversized_name,),
            )
        checks_cfg = [{
            'name': oversized_name, 'interval': 60.0, 'timeout': 10.0,
            'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 0,
        }]
        clock = FakeClock(mono=100.0)
        orig_dumps = app.json.dumps
        dump_calls = [0]

        def expire_during_encode(*args, **kwargs):
            dump_calls[0] += 1
            if dump_calls[0] == 2:
                clock.advance(2.0)  # expire deadline (100.5) while encoding the oversized entry
            return orig_dumps(*args, **kwargs)

        invoke_calls = []
        with mock.patch.object(app.time, 'monotonic', side_effect=clock.monotonic), \
                mock.patch.object(app.json, 'dumps', side_effect=expire_during_encode), \
                mock.patch.object(app, '_invoke_core_adapter', side_effect=lambda *a, **kw: invoke_calls.append(a)):
            due = app.select_due_checks(
                self.db, checks_cfg, 1_700_000_000.0,
                deadline=100.5, mono_fn=clock.monotonic, engine='rust',
            )
        self.assertEqual(dump_calls[0], 2, 'must reach oversized entry encoding before deadline fallback')
        self.assertEqual(invoke_calls, [])
        self.assertEqual([d['name'] for d in due], [oversized_name])

    def test_d4_ensure_current_adapter_rebuilds_via_cargo_even_when_release_binary_exists(self):
        fake_root = self.root / 'fake_repo'
        stale_release = fake_root / 'core-rs' / 'target' / 'release' / 'cue-core-adapter'
        _write_exec(stale_release, '#!/bin/sh\necho stale\n')
        (fake_root / 'core-rs').mkdir(parents=True, exist_ok=True)
        (fake_root / 'core-rs' / 'Cargo.toml').write_text('[workspace]\n', encoding='utf-8')
        fresh_debug = fake_root / 'core-rs' / 'target' / 'debug' / 'cue-core-adapter'
        _write_exec(fresh_debug, '#!/bin/sh\necho fresh\n')

        cargo_json = '\n'.join([
            json.dumps({
                'reason': 'compiler-artifact',
                'target': {'name': 'cue-core-adapter', 'kind': ['bin']},
                'executable': str(fresh_debug),
            }),
            json.dumps({'reason': 'build-finished', 'success': True}),
        ])
        fake_proc = subprocess.CompletedProcess(args=['cargo'], returncode=0, stdout=cargo_json, stderr='')
        with mock.patch('test_core_engine._find_cargo', return_value='/usr/bin/cargo'), \
                mock.patch('test_core_engine.subprocess.run', return_value=fake_proc) as run_mock:
            got = _ensure_current_adapter(root=fake_root)
        self.assertEqual(got, fresh_debug)
        self.assertTrue(run_mock.called)
        cmd = run_mock.call_args.args[0]
        self.assertIn('build', cmd)
        self.assertIn('--message-format=json', cmd)

    def test_d1_wake_prepare_preflight_rejects_invalid_last_wake_attempt_at_before_delivery(self):
        app.ensure_check_schema(self.db)

        def seed():
            with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute('DELETE FROM check_tasks')
                conn.execute('DELETE FROM tasks')
                conn.execute(
                    "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) "
                    "VALUES('t1', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
                )
                conn.execute(
                    "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) "
                    "VALUES('t-done', 't', 'r', '', '', '', '', 'done', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
                )
                conn.execute(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) "
                    "VALUES('t1', 'c1', 'event', 'k1', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
                )
                conn.execute(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) "
                    "VALUES('t-done', 'c1', 'event', 'k-done', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
                )

        bad_candidates = [
            (
                'non_str_last_attempt',
                {
                    'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'dedup_key': 'k1',
                    'skill': 's1', 'created_at': '2023-11-14T22:00:00+00:00',
                    'last_wake_attempt_at': 123,
                },
            ),
            (
                'missing_last_attempt_key',
                {
                    'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'dedup_key': 'k1',
                    'skill': 's1', 'created_at': '2023-11-14T22:00:00+00:00',
                },
            ),
            (
                'non_str_dedup_key',
                {
                    'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'dedup_key': 123,
                    'skill': 's1', 'created_at': '2023-11-14T22:00:00+00:00',
                    'last_wake_attempt_at': None,
                },
            ),
        ]
        for label, bad_cand in bad_candidates:
            with self.subTest(case=label):
                seed()
                delivered = []
                failed_out = set()
                reasons = []
                prep_resp = {
                    'ok': True,
                    'op': 'wake_prepare',
                    'recovery': {'task_ids': ['t-done']},
                    'candidates': [bad_cand],
                }
                self._install_stub(custom_handlers={
                    'wake_prepare': prep_resp,
                    'wake_evaluate_pass': {'ok': False, 'op': 'wake_evaluate_pass', 'error': {'code': 'invalid_request', 'message': 'invalid candidate'}},
                })
                clock = FakeClock()
                res = app.run_wake_pass(
                    self.db,
                    now_iso_fn=lambda: app._iso_utc(clock.now()),
                    mono_fn=clock.monotonic,
                    deliver_fn=lambda c, t: (delivered.append(c['task_id']) or True, ''),
                    failed_ids_out=failed_out,
                    failure_reasons_out=reasons,
                    engine='rust',
                )
                self.assertEqual(delivered, [], msg=f'{label}: must not deliver invalid candidate')
                self.assertEqual(res, ({'__wake_prepare__'}, True, 0))
                self.assertEqual(failed_out, {'__wake_prepare__'})
                self.assertTrue(any('wake_prepare:' in r for r in reasons))
                with contextlib.closing(sqlite3.connect(self.db)) as conn:
                    rows = {r[0]: (r[1], r[2], r[3]) for r in conn.execute('SELECT task_id, needs_wake, notified_at, last_wake_attempt_at FROM check_tasks')}
                self.assertEqual(rows['t-done'][0], 0, 'local recovery must clear ineligible task')
                self.assertEqual(rows['t1'], (1, None, None), 'eligible task must stay pending without attempt write')

        # Contrast: valid null and string last_wake_attempt_at both deliver cleanly
        for valid_last_attempt in (None, '2023-11-14T21:59:00+00:00'):
            seed()
            delivered = []
            reasons = []
            self._install_stub(custom_handlers={
                'wake_prepare': {
                    'ok': True,
                    'op': 'wake_prepare',
                    'recovery': {'task_ids': ['t-done']},
                    'candidates': [{
                        'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'dedup_key': 'k1',
                        'skill': 's1', 'created_at': '2023-11-14T22:00:00+00:00',
                        'last_wake_attempt_at': valid_last_attempt,
                    }],
                },
            })
            clock = FakeClock()
            res = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: app._iso_utc(clock.now()),
                mono_fn=clock.monotonic,
                deliver_fn=lambda c, t: (delivered.append(c['task_id']) or True, ''),
                failure_reasons_out=reasons,
                engine='rust',
            )
            self.assertEqual(delivered, ['t1'])
            self.assertEqual(res, (set(), False, 1))
            self.assertEqual(reasons, [])

    def test_d2_wake_prepare_preflight_rejects_duplicate_and_ineligible_candidates_before_delivery(self):
        app.ensure_check_schema(self.db)

        def seed():
            with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute('DELETE FROM check_tasks')
                conn.execute('DELETE FROM tasks')
                for tid, lane in (('t1', 'todo'), ('t2', 'todo'), ('t-done', 'done')):
                    conn.execute(
                        "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) "
                        "VALUES(?, 't', 'r', '', '', '', '', ?, NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')",
                        (tid, lane),
                    )
                    conn.execute(
                        "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) "
                        "VALUES(?, 'c1', 'event', ?, 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')",
                        (tid, f'k-{tid}'),
                    )

        def make_cand(tid):
            return {
                'task_id': tid, 'check_name': 'c1', 'kind': 'event', 'dedup_key': f'k-{tid}',
                'skill': 's1', 'created_at': '2023-11-14T22:00:00+00:00', 'last_wake_attempt_at': None,
            }

        for label, bad_cands, skip_ids in (
            ('duplicate_task_id', [make_cand('t1'), make_cand('t1')], ()),
            ('ineligible_done_task', [make_cand('t-done')], ()),
            ('unknown_task_id', [make_cand('t-missing')], ()),
            ('skipped_task_id', [make_cand('t1')], ('t1',)),
        ):
            with self.subTest(case=label):
                seed()
                delivered = []
                failed_out = set()
                reasons = []
                self._install_stub(custom_handlers={
                    'wake_prepare': {
                        'ok': True,
                        'op': 'wake_prepare',
                        'recovery': {'task_ids': ['t-done']},
                        'candidates': bad_cands,
                    },
                    'wake_evaluate_pass': {'ok': False, 'op': 'wake_evaluate_pass', 'error': {'code': 'invalid_request', 'message': 'duplicate or bad candidate'}},
                })
                clock = FakeClock()
                res = app.run_wake_pass(
                    self.db,
                    now_iso_fn=lambda: app._iso_utc(clock.now()),
                    mono_fn=clock.monotonic,
                    skip_task_ids=skip_ids,
                    deliver_fn=lambda c, t: (delivered.append(c['task_id']) or True, ''),
                    failed_ids_out=failed_out,
                    failure_reasons_out=reasons,
                    engine='rust',
                )
                self.assertEqual(delivered, [], msg=f'{label}: must not deliver invalid candidate list')
                self.assertEqual(res, ({'__wake_prepare__'}, True, 0))
                self.assertEqual(failed_out, {'__wake_prepare__'})
                self.assertTrue(any('wake_prepare:' in r for r in reasons))
                with contextlib.closing(sqlite3.connect(self.db)) as conn:
                    rows = {r[0]: (r[1], r[2]) for r in conn.execute('SELECT task_id, needs_wake, notified_at FROM check_tasks')}
                self.assertEqual(rows['t-done'], (0, None))
                self.assertEqual(rows['t1'], (1, None))
                self.assertEqual(rows['t2'], (1, None))

        # Contrast: distinct eligible ordered list delivers in order
        seed()
        delivered = []
        reasons = []
        self._install_stub(custom_handlers={
            'wake_prepare': {
                'ok': True,
                'op': 'wake_prepare',
                'recovery': {'task_ids': ['t-done']},
                'candidates': [make_cand('t2'), make_cand('t1')],
            },
        })
        clock = FakeClock()
        res = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: app._iso_utc(clock.now()),
            mono_fn=clock.monotonic,
            deliver_fn=lambda c, t: (delivered.append(c['task_id']) or True, ''),
            failure_reasons_out=reasons,
            engine='rust',
        )
        self.assertEqual(delivered, ['t2', 't1'])
        self.assertEqual(res, (set(), False, 2))
        self.assertEqual(reasons, [])



class CoreEngineRealAdapterIntegrationTests(StoreTestCase):
    adapter = None

    def _db_invariant_options(self):
        # check_tasks のみを直接 INSERT して check_event_keys の iterator 入力を検査するテストは親 tasks 行を作らない
        if self._testMethodName == 'test_m8_check_event_keys_rust_accepts_iterator_input':
            return {'ignore_orphan_check_tasks': True}
        return {}

    @classmethod
    def setUpClass(cls):
        cls.adapter = _ensure_current_adapter()
        if cls.adapter is None:
            raise unittest.SkipTest('cue-core-adapter binary and cargo are unavailable')

    def setUp(self):
        self.adapter = self.__class__.adapter
        self._env_patch = mock.patch.dict(os.environ, {'DECISION_INBOX_CORE_ADAPTER': str(self.adapter)}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        for key in ('CUE_CHECKS_CONFIG', 'CUE_CHECK_NOW', 'CUE_RUN_INBOX_BIN'):
            os.environ.pop(key, None)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'cue.sqlite3'
        self.repo = self.root / 'agents-main'
        self.repo.mkdir()
        _git(self.repo, 'init', '-b', 'main')
        _git(self.repo, 'config', 'user.email', 'test@example.com')
        _git(self.repo, 'config', 'user.name', 'Test User')
        self.config = self.repo / 'checks.toml'
        self.wake_log = self.root / 'wake.jsonl'
        self.run_inbox = self.root / 'fake-run-inbox.sh'
        _write_exec(
            self.run_inbox,
            f"""#!/usr/bin/env python3
import json, sys
with open({str(self.wake_log)!r}, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps(sys.argv[1:]) + '\\n')
if len(sys.argv) > 1 and sys.argv[1] == 'active':
    print('run-e2e-1')
""",
        )

    def _commit_config(self, toml_text, scripts=None):
        if scripts:
            for rel, content in scripts.items():
                _write_exec(self.repo / rel, content)
            _git(self.repo, 'add', *scripts.keys())
        self.config.write_text(toml_text, encoding='utf-8')
        _git(self.repo, 'add', 'checks.toml')
        _git(self.repo, 'commit', '-m', 'update checks')

    def test_full_tick_and_cli_with_all_cores_on_rust_and_user_version_2(self):
        _write_exec(
            self.repo / 'scripts' / 'ev.sh',
            '#!/bin/sh\necho \'{"key":"k1","title":"ev1","body":"hello"}\'\n',
        )
        _write_exec(
            self.repo / 'scripts' / 'bad.sh',
            '#!/bin/sh\necho "boom" >&2\nexit 2\n',
        )
        self.config.write_text(
            """
[core_engine]
c1 = "rust"
c2 = "rust"
c3 = "rust"
c4_c8 = "rust"
c10 = "rust"
c11 = "rust"
c12 = "rust"

[task_stagnation]
enabled = true
threshold_seconds = 60

[[checks]]
name = "ev"
interval = 60
command = "scripts/ev.sh"
timeout = 10
skill = "ev-skill"

[[checks]]
name = "bad"
interval = 60
command = "scripts/bad.sh"
timeout = 10
skill = "bad-skill"
fault_threshold = 2
""".lstrip(),
            encoding='utf-8',
        )
        _git(self.repo, 'add', 'scripts/ev.sh', 'scripts/bad.sh', 'checks.toml')
        _git(self.repo, 'commit', '-m', 'add checks')

        # Pre-populate DB using Python defaults first (verify existing DB compatibility & user_version=2)
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)

        clock = FakeClock(wall=1_700_000_000.0, mono=100.0)
        # Tick 1: ev fires k1, bad fails once (fault_count=1), wake sends k1
        b1, rc1 = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic,
        )
        self.assertEqual((rc1, b1['status'], b1['wake_failed']), (0, 'ok', 0))

        # Tick 2 (+70s): ev suppressed on k1, bad hits fault_threshold=2 -> fault task, stagnation creates notice
        clock.advance(70)
        b2, rc2 = app.run_check_tick(
            self.db, self.config, run_inbox_bin=str(self.run_inbox),
            now_fn=clock.now, mono_fn=clock.monotonic,
        )
        self.assertEqual((rc2, b2['status'], b2['wake_failed']), (0, 'ok', 0))

        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)
            kinds = sorted(r[0] for r in conn.execute('SELECT kind FROM check_tasks'))
        self.assertEqual(kinds, ['event', 'fault', 'stagnation'])

        # Compare CLI outputs (rust vs python)
        env_rust = isolated_env(self.root)
        env_rust['DECISION_INBOX_CORE_ADAPTER'] = str(self.adapter)
        env_rust['CUE_CHECKS_CONFIG'] = str(self.config)
        env_py = isolated_env(self.root)
        env_py.pop('CUE_CHECKS_CONFIG', None)
        env_py.pop('DECISION_INBOX_CORE_ADAPTER', None)
        for cmd, stdin_data in (
            (['check', 'list', '--json'], None),
            (['check', 'status', '--json'], None),
            (['check', 'event-keys', '--check', 'ev'], '["k1","missing"]'),
        ):
            r_rust = subprocess.run(
                [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *cmd],
                input=stdin_data, capture_output=True, text=True, env={**env_rust, 'CUE_CHECK_NOW': '1700000100.0'}, timeout=15,
            )
            r_py = subprocess.run(
                [sys.executable, str(ROOT / 'app.py'), '--db', str(self.db), *cmd],
                input=stdin_data, capture_output=True, text=True, env={**env_py, 'CUE_CHECK_NOW': '1700000100.0'}, timeout=15,
            )
            self.assertEqual(r_rust.returncode, 0, r_rust.stderr)
            self.assertEqual(r_py.returncode, 0, r_py.stderr)
            self.assertEqual(json.loads(r_rust.stdout), json.loads(r_py.stdout))

    def test_f1_commit_exact_65536_compact_and_multi_event_no_reencode_expansion(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES('c1', 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')"
            )
        chk = {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'clock_anomaly': False}

        # (a) Exact 65,536-byte compact single event (also check 65,535 and 65,537)
        prefix = '{"key":"k64k","title":"t","body":"'
        suffix = '"}'
        for target_len, expected_outcome in ((65535, 'fired'), (65536, 'fired'), (65537, 'failed_output')):
            pad_len = target_len - len(prefix) - len(suffix)
            raw_stdout = (prefix + ('a' * pad_len) + suffix).encode('utf-8')
            self.assertEqual(len(raw_stdout), target_len)

            db_py = self.register_db(self.root / f'f1_py_{target_len}.sqlite3')
            db_rs = self.register_db(self.root / f'f1_rs_{target_len}.sqlite3')
            shutil.copyfile(self.db, db_py)
            shutil.copyfile(self.db, db_rs)
            res_py = app.commit_check_run(
                db_py, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
                exit_code=0, raw_stdout=raw_stdout, raw_stderr=b'', timed_out=False, aborted=False,
                c3_engine='python', c4_c8_engine='python',
            )
            res_rs = app.commit_check_run(
                db_rs, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
                exit_code=0, raw_stdout=raw_stdout, raw_stderr=b'', timed_out=False, aborted=False,
                c3_engine='python', c4_c8_engine='rust',
            )
            self.assertEqual(res_py['outcome'], expected_outcome)
            self.assertEqual(res_rs['outcome'], res_py['outcome'])
            self.assertEqual(len(res_rs['created_task_ids']), len(res_py['created_task_ids']))

        # (b) Multi-event compact payload under 65,536 bytes whose default-separator json.dumps exceeds 65,536 bytes
        lines = [json.dumps({'key': f'k-{i:04d}', 'title': 't', 'body': 'b' * 35}, separators=(',', ':')) for i in range(850)]
        raw_multi = ('\n'.join(lines)).encode('utf-8')
        self.assertLess(len(raw_multi), 65536)
        _, parsed_events = app.parse_check_jsonl(raw_multi, engine='python')
        reencoded = '\n'.join(
            json.dumps({**({'key': k} if k else {}), 'title': t, 'body': b}, ensure_ascii=False)
            for k, t, b in parsed_events
        ).encode('utf-8')
        self.assertGreater(len(reencoded), 65536)

        db_m_py = self.register_db(self.root / 'f1_multi_py.sqlite3')
        db_m_rs = self.register_db(self.root / 'f1_multi_rs.sqlite3')
        shutil.copyfile(self.db, db_m_py)
        shutil.copyfile(self.db, db_m_rs)
        m_py = app.commit_check_run(
            db_m_py, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
            exit_code=0, raw_stdout=raw_multi, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='python',
        )
        m_rs = app.commit_check_run(
            db_m_rs, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
            exit_code=0, raw_stdout=raw_multi, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='rust',
        )
        self.assertEqual(m_rs['outcome'], m_py['outcome'])
        self.assertEqual(m_rs['events_deferred'], m_py['events_deferred'])
        self.assertEqual(len(m_rs['created_task_ids']), len(m_py['created_task_ids']))

    def test_f5_wake_and_stagnation_with_real_adapter_ignore_historical_done_and_needs_wake_zero(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('old-bad', 't', 'r', '', '', '', '', 'done', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('old-bad', 'c1', 'event', 'old', 's1', 0, NULL, NULL, 'not-a-timestamp')"
            )
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('live-wake', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('live-wake', 'c1', 'event', 'k-live', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        clock = FakeClock(wall=1_700_000_500.0, mono=100.0)
        failed, truncated, attempted = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: app._iso_utc(clock.now()),
            mono_fn=clock.monotonic,
            run_inbox_bin=str(self.run_inbox),
            engine='rust',
        )
        self.assertEqual((failed, truncated, attempted), (set(), False, 1))
        stag = app.detect_task_stagnation(
            self.db, clock.now(), {'enabled': True, 'threshold_seconds': 60}, engine='rust',
        )
        self.assertEqual(stag['action'], 'created')

        # doing with fresh claimed_at does not notify; worker ignores updated_at and notifies by created_at (engine='rust')
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            t_old = app._iso_utc(clock.now() - 500)
            t_fresh = app._iso_utc(clock.now() - 10)
            t_stalled = app._iso_utc(clock.now() - 70)
            conn.execute("UPDATE tasks SET lane='done', updated_at=? WHERE id IN ('live-wake', ?)", (t_old, stag['task_id']))
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when, claimed_at) VALUES('doing-fresh', 't', 'r', '', '', '', '', 'doing', NULL, ?, ?, '', 'monitor', 'd', ?)",
                (t_old, t_old, t_fresh),
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('doing-fresh', 'c1', 'fault', '', 's1', 0, NULL, NULL, ?)",
                (t_old,),
            )
        stag_active = app.detect_task_stagnation(
            self.db, clock.now(), {'enabled': True, 'threshold_seconds': 60}, engine='rust',
        )
        self.assertEqual(stag_active, {'action': 'none', 'reason': 'within_threshold', 'oldest_task_id': 'doing-fresh'})

        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('worker-stalled', 't', 'r', '', '', '', '', 'worker', NULL, ?, ?, '', 'monitor', 'd')",
                (t_stalled, t_fresh),
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('worker-stalled', 'c1', 'fault', '', 's1', 0, NULL, NULL, ?)",
                (t_stalled,),
            )
        stag_stalled = app.detect_task_stagnation(
            self.db, clock.now(), {'enabled': True, 'threshold_seconds': 60}, engine='rust',
        )
        self.assertEqual(stag_stalled['action'], 'created')
        self.assertEqual(stag_stalled['oldest_task_id'], 'worker-stalled')

    def test_f6_commit_bounds_open_tasks_and_handles_over_3600_open_tasks(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES('c1', 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')"
            )
            # 3,800 unrelated open tasks with 200-char dedup_key -> full open_tasks JSON > 1.2 MiB (> 1 MiB limit!)
            for i in range(3800):
                tid = f'open-{i:05d}'
                dk = f'unrelated-{i:05d}-' + ('x' * 180)
                conn.execute(
                    "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES(?, 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')",
                    (tid,),
                )
                conn.execute(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES(?, 'c1', 'event', ?, 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')",
                    (tid, dk),
                )
            # Add one matching open task for suppression check and one open fault check later
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('sup-target', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('sup-target', 'c1', 'event', 'existing-key', 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )

        chk = {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'clock_anomaly': False}

        # (a) ok_silent on >3,600 open tasks works for both c3=python and c3=rust without 1 MiB stdin error
        for c3_eng in ('python', 'rust'):
            res_silent = app.commit_check_run(
                self.db, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
                exit_code=0, raw_stdout=b'', raw_stderr=b'', timed_out=False, aborted=False,
                c3_engine=c3_eng, c4_c8_engine='rust',
            )
            self.assertEqual(res_silent['outcome'], 'ok_silent')

        # (b) fired + suppressed on >3,600 open tasks matches Python commit_check_run
        mixed_stdout = (
            '{"key":"existing-key","title":"t1","body":"b1"}\n'
            '{"key":"brand-new-key","title":"t2","body":"b2"}\n'
        ).encode('utf-8')
        db_py = self.register_db(self.root / 'f6_py.sqlite3')
        db_rs = self.register_db(self.root / 'f6_rs.sqlite3')
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        shutil.copyfile(self.db, db_py)
        shutil.copyfile(self.db, db_rs)
        r_py = app.commit_check_run(
            db_py, 2, chk, '2023-11-14T22:01:00+00:00', '2023-11-14T22:01:01+00:00', '2023-11-14T22:01:02+00:00',
            exit_code=0, raw_stdout=mixed_stdout, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='python',
        )
        r_rs = app.commit_check_run(
            db_rs, 2, chk, '2023-11-14T22:01:00+00:00', '2023-11-14T22:01:01+00:00', '2023-11-14T22:01:02+00:00',
            exit_code=0, raw_stdout=mixed_stdout, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='rust', c4_c8_engine='rust',
        )
        self.assertEqual(r_rs['outcome'], r_py['outcome'])
        self.assertEqual(r_rs['outcome'], 'mixed')
        self.assertEqual(len(r_rs['created_task_ids']), 1)

        # (c) Compare real adapter decision on full vs bounded open_tasks (50 unrelated tasks so full fits in 1 MiB)
        small_open_tasks = [
            {'task_id': f'u-{i}', 'check_name': 'c1', 'kind': 'event', 'dedup_key': f'unrel-{i}', 'lane': 'todo'}
            for i in range(50)
        ] + [
            {'task_id': 'match-ev', 'check_name': 'c1', 'kind': 'event', 'dedup_key': 'existing-key', 'lane': 'todo'},
            {'task_id': 'match-fault', 'check_name': 'c1', 'kind': 'fault', 'dedup_key': '', 'lane': 'todo'},
        ]
        bounded_open_tasks = [
            t for t in small_open_tasks
            if (t['kind'] == 'fault' and t['dedup_key'] == '') or (t['kind'] == 'event' and t['dedup_key'] in {'existing-key', 'brand-new-key'})
        ]
        base_case = {
            'schema': 1,
            'tick': {'started_at': '2023-11-14T22:01:00+00:00'},
            'run': {
                'check_name': 'c1', 'started_at': '2023-11-14T22:01:01+00:00',
                'finished_at': '2023-11-14T22:01:02+00:00', 'exit_code': 0, 'aborted': False,
                'stdout_excerpt': mixed_stdout.decode('utf-8'), 'stderr_excerpt': '',
                'clock_anomaly': 0, 'fidelity': {'timed_out': False},
            },
            'checks': [{'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'fault_count': 0}],
        }
        full_dec = app._invoke_core_adapter({**base_case, 'open_tasks': small_open_tasks}, op=None)
        bounded_dec = app._invoke_core_adapter({**base_case, 'open_tasks': bounded_open_tasks}, op=None)
        self.assertEqual(bounded_dec, full_dec)

    def test_package_release_bundles_executable_cue_core_adapter_and_responds_to_due_info(self):
        import tarfile

        pkg_root = self.root / 'pkg-repo'
        pkg_root.mkdir()
        for rel in (
            'app.py', 'cue_claims.py', 'cue_gauges.py', 'cue_model.py', 'cue_otel.py', 'cue_store.py', 'cue_tui.py', 'cue_web.py', 'assets/demo-flow.svg',
            'herdr-plugin/cue_plugin.py', 'herdr-plugin/herdr-plugin.toml',
            'scripts/package-release.sh',
        ):
            dst = pkg_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, dst)
        shutil.copy2(self.adapter, pkg_root / 'cue-core-adapter')
        (pkg_root / 'cue-core-adapter').chmod(0o755)
        (pkg_root / 'frontend').mkdir(parents=True, exist_ok=True)

        fake_bin = self.root / 'fake-bin'
        fake_bin.mkdir()
        _write_exec(
            fake_bin / 'npm',
            f"""#!/usr/bin/env python3
from pathlib import Path
import sys
root = Path({str(pkg_root)!r})
if 'build' in sys.argv:
    for rel in ('frontend/dist/index.html', 'frontend/dist/assets/app.js', 'frontend/dist/assets/app.css'):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('stub', encoding='utf-8')
""",
        )
        out_dir = self.root / 'release-out'
        pkg_env = dict(os.environ, PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
        release_platforms = {
            ('Linux', 'x86_64'): 'linux-x86_64',
            ('Linux', 'aarch64'): 'linux-aarch64',
            ('Darwin', 'arm64'): 'darwin-arm64',
        }
        try:
            release_platform = release_platforms[(platform.system(), platform.machine())]
        except KeyError:
            self.skipTest('no release archive is published for this host platform')
        res = subprocess.run(
            ['bash', str(pkg_root / 'scripts/package-release.sh'), str(out_dir), release_platform],
            capture_output=True, text=True, env=pkg_env, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

        rejected = subprocess.run(
            ['bash', str(pkg_root / 'scripts/package-release.sh'), str(out_dir), 'windows-x86_64'],
            capture_output=True, text=True, env=pkg_env, timeout=30,
        )
        self.assertNotEqual(rejected.returncode, 0)

        archive = out_dir / f'decision-inbox-{release_platform}.tar.gz'
        self.assertTrue(archive.is_file())
        with tarfile.open(archive, 'r:gz') as tf:
            modes = {m.name: (m.mode & 0o777) for m in tf.getmembers()}
        self.assertEqual(modes['app.py'], 0o755)
        self.assertEqual(modes['cue-core-adapter'], 0o755)
        self.assertEqual(modes['cue_claims.py'], 0o644)
        self.assertEqual(modes['cue_gauges.py'], 0o644)
        self.assertEqual(modes['cue_model.py'], 0o644)
        self.assertEqual(modes['cue_otel.py'], 0o644)
        self.assertEqual(modes['cue_store.py'], 0o644)
        self.assertEqual(modes['cue_tui.py'], 0o644)
        self.assertEqual(modes['cue_web.py'], 0o644)

        extracted = self.root / 'extracted'
        extracted.mkdir()
        with tarfile.open(archive, 'r:gz') as tf:
            tf.extractall(extracted)
        adapter_bin = extracted / 'cue-core-adapter'
        self.assertTrue(os.access(adapter_bin, os.X_OK))
        smoke_req = json.dumps({
            'op': 'due_info',
            'tick_started_ts': 1700000270.0,
            'row': {
                'interval': 300,
                'last_started': '2023-11-14T22:13:20.000000+00:00',
                'last_actual_started_at': '2023-11-14T22:13:20.000000+00:00',
                'last_outcome': 'ok_silent',
            },
        })
        smoke_res = subprocess.run(
            [str(adapter_bin)], input=smoke_req, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(smoke_res.returncode, 0, smoke_res.stderr)
        parsed = json.loads(smoke_res.stdout)
        self.assertTrue(parsed['ok'])
        self.assertEqual(parsed['op'], 'due_info')
        self.assertTrue(parsed['is_due'])
        app_smoke_res = subprocess.run(
            [sys.executable, str(extracted / 'app.py'), '--help'],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(app_smoke_res.returncode, 0, app_smoke_res.stderr)

    def test_g1_prune_budget_timeout_defers_to_next_tick_matching_python(self):
        cutoff_ts = 1_700_000_000.0
        cutoff_iso = app._iso_utc(cutoff_ts)

        def seed_many(path, n_runs=400):
            app.ensure_check_schema(path)
            with contextlib.closing(sqlite3.connect(path)) as conn, conn:
                conn.execute(
                    "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(1, ?, ?, 'ok', 0, 0, 0, 0)",
                    (app._iso_utc(cutoff_ts - 100), app._iso_utc(cutoff_ts - 99)),
                )
                conn.execute(
                    "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(2, ?, ?, 'running', 0, 0, NULL, 0)",
                    (app._iso_utc(cutoff_ts + 100), app._iso_utc(cutoff_ts + 100)),
                )
                conn.executemany(
                    "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(1, 'c1', ?, ?, 0, 'ok_silent', '', '', 0, 0)",
                    [(app._iso_utc(cutoff_ts - 50), app._iso_utc(cutoff_ts - 49)) for _ in range(n_runs)],
                )

        db_py = self.register_db(self.root / 'g1_py.sqlite3')
        db_rs = self.register_db(self.root / 'g1_rs.sqlite3')
        seed_many(db_py)
        seed_many(db_rs)
        # H12: Deterministic deadline expiration after 1 batch via injected clock + DB wrapper (independent of SQLite speed)
        orig_check_db = app._check_db
        for path, eng in ((db_py, 'python'), (db_rs, 'rust')):
            clock_prune = FakeClock(mono=100.0)
            batch_commits = [0]

            @contextlib.contextmanager
            def advance_after_first_batch(dbp, *, busy_timeout_ms=5000):
                with orig_check_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                    yield conn
                batch_commits[0] += 1
                if batch_commits[0] == 1:
                    clock_prune.advance(100.0)

            with mock.patch.object(app, '_check_db', side_effect=advance_after_first_batch):
                self.assertFalse(
                    app.prune_check_history(
                        path, 2, cutoff_iso, batch_size=200,
                        deadline=clock_prune.monotonic() + 60.0, mono_fn=clock_prune.monotonic, engine=eng,
                    )
                )
            with contextlib.closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM check_runs').fetchone()[0], 200)
                self.assertEqual([r[0] for r in conn.execute('SELECT id FROM check_ticks ORDER BY id')], [1, 2])

        # End-to-end tick: when step (8) prune hits caller end_work_deadline, prune is deferred and tick completes ok (rc=0)
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        app.ensure_check_schema(self.db)
        clock = FakeClock()
        # Seed an expired run so prune runs
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(999, '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:01+00:00', 'ok', 0, 0, 0, 0)"
            )
            conn.execute(
                "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(999, 'c1', '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:01+00:00', 0, 'ok_silent', '', '', 0, 0)"
            )
        orig_run_cmd = app.run_check_command
        orig_invoke = app._invoke_core_adapter
        prune_calls = []
        finalize_calls = []

        def slow_cmd(*a, **kw):
            res = orig_run_cmd(*a, **kw)
            clock.advance(9.0)  # leaves 60.0s until end_work_deadline when step (8) starts (budget=70s, reserve=1s)
            return res

        def prune_timeout_at_deadline(payload, **kw):
            if payload.get('op') == 'select_prune_targets':
                prune_calls.append(kw['timeout'])
                self.assertGreater(kw['timeout'], 0.0)
                self.assertLessEqual(kw['timeout'], 60.0)
                clock.advance(60.5)  # caller end_work_deadline (69.0) expires while tick_deadline (70.0) still has 0.5s for rust finalize_tick
                raise app.CoreAdapterTimeoutError('prune timed out at deadline')
            if payload.get('op') == 'finalize_tick':
                finalize_calls.append(kw['timeout'])
                return {
                    'ok': True,
                    'op': 'finalize_tick',
                    'tick_update': {
                        'tick_id': payload['tick_id'],
                        'finished_at': payload['finished_at'],
                        'status': payload['proposed_status'],
                        'wake_failed': payload['wake_failed'],
                        'unnotified_tasks': payload['unnotified_tasks'],
                        'checks_deferred': payload['checks_deferred'],
                    },
                    'result_body': {
                        'tick_id': payload['tick_id'],
                        'status': payload['proposed_status'],
                        'started_at': payload['started_at'],
                        'finished_at': payload['finished_at'],
                        'wake_failed': payload['wake_failed'],
                        'unnotified_tasks': payload['unnotified_tasks'],
                        'checks_deferred': payload['checks_deferred'],
                    },
                    'exit_code': payload['proposed_exit_code'],
                    'end_wake_truncated': False,
                    'otel': {
                        'status': payload['proposed_status'],
                        'duration_sec': payload['elapsed_sec'],
                    },
                }
            return orig_invoke(payload, **kw)

        with mock.patch.object(app, 'run_check_command', side_effect=slow_cmd), \
                mock.patch.object(app, '_invoke_core_adapter', side_effect=prune_timeout_at_deadline):
            body, rc = app.run_check_tick(
                self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic,
                tick_budget=70.0, finalize_reserve=1.0, wake_enabled=False,
            )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(len(prune_calls), 1)
        self.assertEqual(len(finalize_calls), 1)
        self.assertGreater(finalize_calls[0], 0.0)
        self.assertLessEqual(finalize_calls[0], 1.0)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute('SELECT status FROM check_ticks WHERE id=?', (body['tick_id'],)).fetchone()[0], 'ok')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM check_runs WHERE tick_id=999').fetchone()[0], 1)

    def test_g2_finalize_tick_expired_deadline_preserves_aborted_status_matching_python(self):
        self._commit_config(
            '[core_engine]\nc12 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        db_py = self.register_db(self.root / 'g2_py.sqlite3')
        db_rs = self.register_db(self.root / 'g2_rs.sqlite3')
        cfg_py = self.repo / 'checks_py.toml'
        cfg_py.write_text('[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n', encoding='utf-8')
        _git(self.repo, 'add', 'checks_py.toml')
        _git(self.repo, 'commit', '-m', 'add py cfg')

        for path, cfg in ((db_py, cfg_py), (db_rs, self.config)):
            clock = FakeClock()

            def wake_exceeds_deadline(*a, **kw):
                clock.advance(12.0)  # exceeds tick_budget=10.0!
                return set(), False, 0

            with mock.patch.object(app, 'run_wake_pass', side_effect=wake_exceeds_deadline):
                body, rc = app.run_check_tick(
                    path, cfg, now_fn=clock.now, mono_fn=clock.monotonic,
                    tick_budget=10.0, wake_enabled=True,
                )
            self.assertEqual((rc, body['status']), (0, 'aborted'))
            with contextlib.closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('SELECT status FROM check_ticks WHERE id=?', (body['tick_id'],)).fetchone()[0], 'aborted')

    def test_g3_select_due_expired_end_work_deadline_defers_as_aborted_matching_python(self):
        self._commit_config(
            '[core_engine]\nc2 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        cfg_py = self.repo / 'checks_py_g3.toml'
        cfg_py.write_text('[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n', encoding='utf-8')
        _git(self.repo, 'add', 'checks_py_g3.toml')
        _git(self.repo, 'commit', '-m', 'add g3 py cfg')

        results = {}
        for label, cfg in (('py', cfg_py), ('rs', self.config)):
            db_p = self.register_db(self.root / f'g3_{label}.sqlite3')
            clock = FakeClock()
            orig_sync = app.sync_checks_mirror

            def sync_hits_end_work(*a, **kw):
                res = orig_sync(*a, **kw)
                clock.advance(9.1)  # past end_work_deadline (9.0), before tick_deadline (10.0)
                return res

            with mock.patch.object(app, 'sync_checks_mirror', side_effect=sync_hits_end_work):
                body, rc = app.run_check_tick(
                    db_p, cfg, now_fn=clock.now, mono_fn=clock.monotonic,
                    tick_budget=10.0, finalize_reserve=1.0, wake_enabled=False,
                )
            results[label] = (body['status'], rc, body['checks_deferred'])
        self.assertEqual(results['py'], ('aborted', 0, 1))
        self.assertEqual(results['rs'], results['py'])

    def test_g5_wake_evaluate_pass_budget_exhausted_after_delivery_matches_python(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-g5', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-g5', 'c1', 'event', 'k-g5', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )

        results = {}
        for eng in ('python', 'rust'):
            with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute("UPDATE check_tasks SET needs_wake=1, notified_at=NULL, last_wake_attempt_at=NULL WHERE task_id='t-g5'")
            clock = FakeClock()

            def slow_deliver(_cand, _t):
                clock.advance(0.35)
                return True

            results[eng] = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: app._iso_utc(clock.now()),
                mono_fn=clock.monotonic,
                pass_budget=0.35,
                item_timeout=0.25,
                deliver_fn=slow_deliver,
                engine=eng,
            )
        self.assertEqual(results['python'], (set(), False, 1))
        self.assertEqual(results['rust'], results['python'])

        # 2 candidates: 1st consumes wall-clock budget while FakeClock doesn't advance -> 2nd slot still valid truncated
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE check_tasks SET needs_wake=1, notified_at=NULL, last_wake_attempt_at=NULL WHERE task_id='t-g5'")
            conn.execute(
                "INSERT OR REPLACE INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-g5-2', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:01+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-g5-2', 'c1', 'event', 'k-g5-2', 's1', 1, NULL, NULL, '2023-11-14T22:00:01+00:00')"
            )
        clock_wall = FakeClock()

        def sleep_deliver(_cand, _t):
            time.sleep(0.36)
            return True

        res_wall = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: app._iso_utc(clock_wall.now()),
            mono_fn=clock_wall.monotonic,
            pass_budget=0.35,
            item_timeout=0.25,
            deliver_fn=sleep_deliver,
            engine='rust',
        )
        self.assertEqual(res_wall, (set(), True, 1))

    def test_g6_start_wake_records_failed_ids_and_reasons_before_db_write(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-g6', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-g6', 'c1', 'event', 'k-g6', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )

        orig_check_db = app._check_db
        for eng in ('python', 'rust'):
            calls = [0]

            @contextlib.contextmanager
            def fail_attempt_write(dbp, *, busy_timeout_ms=5000):
                calls[0] += 1
                # python: call 1=recovery, call 2=candidates, call 3=attempt update
                # rust: call 1=prepare+recovery, call 2=attempt update
                fail_at = 3 if eng == 'python' else 2
                if calls[0] == fail_at:
                    raise sqlite3.OperationalError('database is locked')
                with orig_check_db(dbp, busy_timeout_ms=busy_timeout_ms) as conn:
                    yield conn

            failed_out = set()
            reasons_out = []
            clock = FakeClock()
            with mock.patch.object(app, '_check_db', side_effect=fail_attempt_write), \
                    self.assertRaises(sqlite3.OperationalError):
                app.run_wake_pass(
                    self.db,
                    now_iso_fn=lambda: app._iso_utc(clock.now()),
                    mono_fn=clock.monotonic,
                    deliver_fn=lambda _c, _t: (False, 'boom'),
                    stop_on_db_contention=False,
                    failed_ids_out=failed_out,
                    failure_reasons_out=reasons_out,
                    engine=eng,
                )
            self.assertEqual(failed_out, {'t-g6'})
            self.assertEqual(reasons_out, ['t-g6: boom'])

    def test_g11_wake_delivery_accepts_check_name_with_nbsp_matching_python(self):
        check_name = 'daily\u00a0probe'
        self._commit_config(
            f'[core_engine]\nc1 = "rust"\nc11 = "rust"\n\n[[checks]]\nname = "{check_name}"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\necho \'{"key":"k1","title":"t1","body":"b1"}\'\n'},
        )
        cfg_py = self.repo / 'checks_g11_py.toml'
        cfg_py.write_text(
            f'[[checks]]\nname = "{check_name}"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            encoding='utf-8',
        )
        _git(self.repo, 'add', 'checks_g11_py.toml')
        _git(self.repo, 'commit', '-m', 'add g11 py cfg')

        sent_logs = {}
        for label, cfg in (('py', cfg_py), ('rs', self.config)):
            self.wake_log.unlink(missing_ok=True)
            db_p = self.register_db(self.root / f'g11_{label}.sqlite3')
            clock = FakeClock()
            body, rc = app.run_check_tick(
                db_p, cfg, run_inbox_bin=str(self.run_inbox),
                now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=True,
            )
            self.assertEqual((rc, body['status'], body['wake_failed']), (0, 'ok', 0))
            with contextlib.closing(sqlite3.connect(db_p)) as conn:
                tid = conn.execute('SELECT task_id FROM check_tasks').fetchone()[0]
            sent_logs[label] = [
                [arg.replace(tid, 'TASK_ID') for arg in json.loads(line)]
                for line in self.wake_log.read_text(encoding='utf-8').splitlines() if line.strip()
            ]
        self.assertEqual(sent_logs['rs'], sent_logs['py'])
        self.assertTrue(any(check_name in ' '.join(args) for args in sent_logs['rs']))

    def test_g12_check_status_data_bounds_check_runs_snapshot_to_24h(self):
        app.ensure_check_schema(self.db)
        now_ts = 1_700_000_000.0
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(1, ?, ?, 'ok', 0, 0, 0, 0)",
                (app._iso_utc(now_ts - 60), app._iso_utc(now_ts - 59)),
            )
            # 1,500 old rows (> 24h old) + 3 recent rows (< 24h old)
            old_rows = [
                (1, 'c1', app._iso_utc(now_ts - 90000 - i), app._iso_utc(now_ts - 90000 - i + 1), 0, 'ok_silent', 5)
                for i in range(1500)
            ]
            conn.executemany(
                "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(?, ?, ?, ?, ?, ?, '', '', ?, 0)",
                old_rows,
            )
            for i in range(3):
                conn.execute(
                    "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(1, 'c1', ?, ?, 0, 'ok_silent', '', '', 2, 0)",
                    (app._iso_utc(now_ts - 100 + i), app._iso_utc(now_ts - 99 + i)),
                )

        sent_counts = []
        orig_invoke = app._invoke_core_adapter

        def spy_status(payload, **kwargs):
            if payload.get('op') == 'check_status_data':
                sent_counts.append(len(payload['check_runs']))
            return orig_invoke(payload, **kwargs)

        py_status = app.check_status_data(self.db, now_fn=lambda: now_ts, engine='python')
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=spy_status):
            rs_status = app.check_status_data(self.db, now_fn=lambda: now_ts, engine='rust')
        self.assertEqual(sent_counts, [3])
        self.assertEqual(rs_status, py_status)
        self.assertEqual(rs_status['events_deferred_24h'], 6)

    def test_g15_parse_check_jsonl_rejects_lone_surrogate_in_ignored_field_parity(self):
        bad_payload = b'{"title":"t","body":"b","extra":"\\ud800"}\n'
        bad_nested = b'{"title":"t","body":"b","extra":["\\udfff"]}\n'
        good_payload = b'{"key":"k1","title":"t","body":"b","extra":{"ok":true}}\n'

        for payload in (bad_payload, bad_nested):
            self.assertEqual(app.parse_check_jsonl(payload, engine='python'), (False, None))
            self.assertEqual(app.parse_check_jsonl(payload, engine='rust'), (False, None))

        self.assertEqual(app.parse_check_jsonl(good_payload, engine='python'), (True, [('k1', 't', 'b')]))
        self.assertEqual(app.parse_check_jsonl(good_payload, engine='rust'), (True, [('k1', 't', 'b')]))

        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES('c1', 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(1, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', 'ok', 0, 0, 0, 0)"
            )
        chk = {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'clock_anomaly': False}
        res_py_rust_commit = app.commit_check_run(
            self.db, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00',
            exit_code=0, raw_stdout=bad_payload, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='rust',
        )
        res_py_py_commit = app.commit_check_run(
            self.db, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00',
            exit_code=0, raw_stdout=bad_payload, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='python',
        )
        self.assertEqual(res_py_rust_commit['outcome'], 'failed_output')
        self.assertEqual(res_py_py_commit['outcome'], 'failed_output')

    def test_h5_c3_python_c4_rust_accepts_150_nested_ignored_array_and_64k_boundaries(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES('c1', 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')"
            )
        chk = {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'clock_anomaly': False}

        # 150-level nested ignored array passes Python C3 and must be committed by Rust C4-C8
        nested_line = (
            '{"key":"k-deep-150","title":"deep title","body":"deep body","extra":'
            + ('[' * 150) + '1' + (']' * 150)
            + '}\n'
        ).encode('utf-8')
        self.assertLess(len(nested_line), 65536)
        self.assertEqual(app.parse_check_jsonl(nested_line, engine='python')[0], True)

        db_py = self.register_db(self.root / 'h5_py.sqlite3')
        db_rs = self.register_db(self.root / 'h5_rs.sqlite3')
        shutil.copyfile(self.db, db_py)
        shutil.copyfile(self.db, db_rs)
        r_py = app.commit_check_run(
            db_py, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
            exit_code=0, raw_stdout=nested_line, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='python',
        )
        r_rs = app.commit_check_run(
            db_rs, 1, chk, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
            exit_code=0, raw_stdout=nested_line, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='rust',
        )
        self.assertEqual(r_py['outcome'], 'fired')
        self.assertEqual(r_rs['outcome'], r_py['outcome'])
        self.assertEqual(len(r_rs['created_task_ids']), 1)

        # 65,536 vs 65,537 bytes boundary combined with 150-level nested ignored array
        prefix = '{"key":"k-deep-64k","title":"t","body":"'
        mid = '","extra":' + ('[' * 150) + '1' + (']' * 150) + '}'
        for total_len, expected in ((65536, 'fired'), (65537, 'failed_output')):
            pad = total_len - len(prefix) - len(mid)
            payload = (prefix + ('a' * pad) + mid).encode('utf-8')
            self.assertEqual(len(payload), total_len)
            db_b_py = self.register_db(self.root / f'h5_b_py_{total_len}.sqlite3')
            db_b_rs = self.register_db(self.root / f'h5_b_rs_{total_len}.sqlite3')
            shutil.copyfile(self.db, db_b_py)
            shutil.copyfile(self.db, db_b_rs)
            rb_py = app.commit_check_run(
                db_b_py, 2, chk, '2023-11-14T22:01:00+00:00', '2023-11-14T22:01:01+00:00', '2023-11-14T22:01:02+00:00',
                exit_code=0, raw_stdout=payload, raw_stderr=b'', timed_out=False, aborted=False,
                c3_engine='python', c4_c8_engine='python',
            )
            rb_rs = app.commit_check_run(
                db_b_rs, 2, chk, '2023-11-14T22:01:00+00:00', '2023-11-14T22:01:01+00:00', '2023-11-14T22:01:02+00:00',
                exit_code=0, raw_stdout=payload, raw_stderr=b'', timed_out=False, aborted=False,
                c3_engine='python', c4_c8_engine='rust',
            )
            self.assertEqual(rb_py['outcome'], expected)
            self.assertEqual(rb_rs['outcome'], rb_py['outcome'])

    def test_h5b_c3_nesting_depth_parity_python_and_rust(self):
        # 150-level and max-depth (256 = root object + 255 nested) must be accepted by both engines;
        # depth 257 (= root object + 256 nested) must be rejected by both engines.
        for inner_depth, expected_ok in ((150, True), (255, True), (256, False)):
            arr_line = (
                f'{{"key":"k-arr-{inner_depth}","title":"t","body":"b","extra":'
                + ('[' * inner_depth) + '1' + (']' * inner_depth)
                + '}\n'
            ).encode('utf-8')
            obj_line = (
                f'{{"key":"k-obj-{inner_depth}","title":"t","body":"b","extra":'
                + ('{"a":' * inner_depth) + '1' + ('}' * inner_depth)
                + '}\n'
            ).encode('utf-8')
            for kind, payload in (('array', arr_line), ('object', obj_line)):
                with self.subTest(kind=kind, inner_depth=inner_depth):
                    py_res = app.parse_check_jsonl(payload, engine='python')
                    rs_res = app.parse_check_jsonl(payload, engine='rust')
                    self.assertEqual(py_res[0], expected_ok)
                    self.assertEqual(rs_res, py_res)

    def test_h10_c1_rejects_control_chars_in_check_name_and_accepts_printable_and_zs(self):
        # Both Python and Rust C1 must reject control characters while accepting printable and Unicode Zs names
        for c1_line in ('', '[core_engine]\nc1 = "rust"\nc11 = "rust"\n\n'):
            for good_name in ('daily probe', 'daily\\u00a0probe', '監視\\u3000チェック'):
                self._commit_config(
                    f'{c1_line}[[checks]]\nname = "{good_name}"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
                    {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
                )
                _, _, checks_cfg, _, _ = app.load_and_validate_checks_config(self.config)
                self.assertEqual(len(checks_cfg), 1)

            for bad_name in ('bad\\nname', 'bad\\rname', 'bad\\tname', 'bad\\u001bname', 'bad\\u202ename', 'bad\\u2028name'):
                self._commit_config(
                    f'{c1_line}[[checks]]\nname = "{bad_name}"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
                )
                with self.assertRaises(app.CheckConfigError, msg=f'expected {bad_name!r} rejected (c1={c1_line!r})'):
                    app.load_and_validate_checks_config(self.config)

    def test_j2_c1_rust_non_json_toml_values_raise_check_config_error(self):
        cases = (
            ('timeout_nan', 'name = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = nan\nskill = "s1"\n'),
            ('timeout_inf', 'name = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = inf\nskill = "s1"\n'),
            ('interval_nan', 'name = "c1"\ninterval = nan\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n'),
            ('timeout_date', 'name = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 2026-01-01\nskill = "s1"\n'),
            ('name_datetime', 'name = 2026-01-01T00:00:00Z\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n'),
        )
        for label, toml_body in cases:
            for c1 in ('python', 'rust'):
                db_case = self.register_db(self.root / f'j2_{label}_{c1}.sqlite3')
                self._commit_config(
                    f'[core_engine]\nc1 = "{c1}"\n\n[[checks]]\n{toml_body}',
                    {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
                )
                clock = FakeClock()
                with contextlib.redirect_stderr(io.StringIO()):
                    body, rc = app.run_check_tick(
                        db_case, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False,
                    )
                self.assertEqual((rc, body['status']), (1, 'config_error'), f'{label} c1={c1}')
                with contextlib.closing(sqlite3.connect(db_case)) as conn:
                    st = conn.execute('SELECT status FROM check_ticks ORDER BY id DESC LIMIT 1').fetchone()[0]
                self.assertEqual(st, 'config_error', f'{label} c1={c1}')

    def test_j3_python_c3_rejects_lone_surrogate_in_overwritten_duplicate_key(self):
        bad_cases = (
            b'{"title":"t","body":"b","x":"\\ud800","x":"ok"}\n',
            b'{"title":"\\ud800","title":"t","body":"b"}\n',
            b'{"title":"t","body":"b","meta":{"a":"\\udc00","a":"clean"}}\n',
            b'{"title":"t","body":"b","arr":["\\ud800"],"arr":["clean"]}\n',
            b'{"title":"t","body":"b","\\ud800":"first","\\ud800":"second"}\n',
        )
        for raw in bad_cases:
            self.assertEqual(app.parse_check_jsonl(raw, engine='python'), (False, None), raw)
            self.assertEqual(app.parse_check_jsonl(raw, engine='rust'), (False, None), raw)

        # Normal duplicate key without surrogates remains accepted identically by Python and Rust
        normal_dup = b'{"title":"first","title":"last","body":"b","x":1,"x":2}\n'
        self.assertEqual(app.parse_check_jsonl(normal_dup, engine='python'), (True, [('', 'last', 'b')]))
        self.assertEqual(app.parse_check_jsonl(normal_dup, engine='rust'), (True, [('', 'last', 'b')]))

    def test_j4_commit_check_run_rust_accepts_open_tasks_over_1mib_and_caps_at_64mib(self):
        # Case 1 (CR#4): 600-char check name + 1700 events each with 1 open task (> 1 MiB commit_req)
        long_name = 'c' * 600
        db_long = self.register_db(self.root / 'j4_long.sqlite3')
        app.ensure_check_schema(db_long)
        lines_long = [f'{{"key":"k{i:04d}","title":"t","body":""}}' for i in range(1700)]
        raw_long = '\n'.join(lines_long).encode('utf-8')
        self.assertLessEqual(len(raw_long), app.CHECK_STDOUT_LIMIT)
        with contextlib.closing(sqlite3.connect(db_long)) as conn:
            with conn:
                conn.execute(
                    "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES(?, 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')",
                    (long_name,),
                )
                conn.executemany(
                    "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES(?, 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')",
                    [(f'{i:032x}',) for i in range(1700)],
                )
                conn.executemany(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES(?, ?, 'event', ?, 's1', 0, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00')",
                    [(f'{i:032x}', long_name, f'k{i:04d}') for i in range(1700)],
                )
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        chk_long = {'name': long_name, 'skill': 's1', 'fault_threshold': 3, 'clock_anomaly': False}
        db_long_py = self.register_db(self.root / 'j4_long_py.sqlite3')
        shutil.copyfile(db_long, db_long_py)
        r_long_py = app.commit_check_run(
            db_long_py, 1, chk_long, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
            exit_code=0, raw_stdout=raw_long, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='python',
        )
        r_long_rs = app.commit_check_run(
            db_long, 1, chk_long, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
            exit_code=0, raw_stdout=raw_long, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='rust',
        )
        self.assertEqual(r_long_py['outcome'], 'suppressed')
        self.assertEqual(r_long_rs['outcome'], r_long_py['outcome'])

        # Case 2 (CR#4): short check name + 10,000 duplicate open tasks for same key (> 1 MiB commit_req)
        db_dup = self.register_db(self.root / 'j4_dup.sqlite3')
        app.ensure_check_schema(db_dup)
        with contextlib.closing(sqlite3.connect(db_dup)) as conn:
            with conn:
                conn.execute("INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES('c1', 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')")
                conn.executemany(
                    "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES(?, 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')",
                    [(f'{i:032x}',) for i in range(10000)],
                )
                conn.executemany(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES(?, 'c1', 'event', 'k1', 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')",
                    [(f'{i:032x}',) for i in range(10000)],
                )
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        chk_dup = {'name': 'c1', 'skill': 's1', 'fault_threshold': 3, 'clock_anomaly': False}
        db_dup_py = self.register_db(self.root / 'j4_dup_py.sqlite3')
        shutil.copyfile(db_dup, db_dup_py)
        raw_dup = b'{"key":"k1","title":"t","body":"b"}\n'
        r_dup_py = app.commit_check_run(
            db_dup_py, 1, chk_dup, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
            exit_code=0, raw_stdout=raw_dup, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='python',
        )
        r_dup_rs = app.commit_check_run(
            db_dup, 1, chk_dup, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:01+00:00', '2023-11-14T22:00:02+00:00',
            exit_code=0, raw_stdout=raw_dup, raw_stderr=b'', timed_out=False, aborted=False,
            c3_engine='python', c4_c8_engine='rust',
        )
        self.assertEqual(r_dup_py['outcome'], 'suppressed')
        self.assertEqual(r_dup_rs['outcome'], r_dup_py['outcome'])

    def test_j11_c1_rejects_control_chars_in_skill_matching_c11(self):
        for c1_line in ('', '[core_engine]\nc1 = "rust"\nc11 = "rust"\n\n'):
            for good_skill in ('s1', 'skill one', 'skill\\u00a0one'):
                self._commit_config(
                    f'{c1_line}[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "{good_skill}"\n',
                    {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
                )
                _, _, checks_cfg, _, _ = app.load_and_validate_checks_config(self.config)
                self.assertEqual(len(checks_cfg), 1)
                w = app._invoke_core_adapter({
                    'op': 'wake_plan_delivery',
                    'candidate': {'task_id': 't1', 'check_name': 'c1', 'kind': 'event', 'skill': checks_cfg[0]['skill']},
                    'issue_result': None,
                }, op='wake_plan_delivery')
                self.assertTrue(w['ok'])

            for bad_skill in ('s1\\ninjected', 's1\\rs2', 's1\\ts2', 's1\\u001bs2', 's1\\u202es2', 's1\\u2028s2'):
                self._commit_config(
                    f'{c1_line}[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "{bad_skill}"\n',
                )
                with self.assertRaises(app.CheckConfigError, msg=f'expected skill {bad_skill!r} rejected (c1={c1_line!r})'):
                    app.load_and_validate_checks_config(self.config)

    def test_l1_config_text_error_includes_char_and_requirement(self):
        for c1_line in ('', '[core_engine]\nc1 = "rust"\n\n'):
            for field, toml_entry in (
                ('skill', 'name = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "triage\\ue000daily"\n'),
                ('name', 'name = "bad\\ue000name"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n'),
            ):
                self._commit_config(
                    f'{c1_line}[[checks]]\n{toml_entry}',
                    {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
                )
                with self.assertRaises(app.CheckConfigError) as ctx:
                    app.load_and_validate_checks_config(self.config)
                msg = str(ctx.exception)
                self.assertIn('U+E000', msg, f'{field} error (c1={c1_line!r}) missing U+E000: {msg}')
                self.assertIn('printable', msg, f'{field} error (c1={c1_line!r}) missing printable: {msg}')
                self.assertIn('Zs', msg, f'{field} error (c1={c1_line!r}) missing Zs: {msg}')

                with contextlib.redirect_stderr(io.StringIO()):
                    body, rc = app.run_check_tick(self.db, self.config, wake_enabled=False)
                self.assertEqual((rc, body['status']), (1, 'config_error'))
                self.assertIn('U+E000', body['error'])
                self.assertIn('printable', body['error'])
                self.assertIn('Zs', body['error'])

            # Blank string must report printable/Zs requirement without fabricating a rejected char
            self._commit_config(
                f'{c1_line}[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "   "\n',
            )
            with self.assertRaises(app.CheckConfigError) as blank_ctx:
                app.load_and_validate_checks_config(self.config)
            blank_msg = str(blank_ctx.exception)
            self.assertIn('printable', blank_msg)
            self.assertIn('Zs', blank_msg)
            self.assertNotIn('U+', blank_msg)

    def test_m3_c1_rust_rejects_dirty_ledger_command_via_inode_matching_python(self):
        ledger = self.repo / 'handovers'
        ledger.mkdir(exist_ok=True)
        cmd_file = ledger / 'command.md'
        cmd_file.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        alias = self.repo / 'alias.md'
        alias.symlink_to(cmd_file)
        _git(self.repo, 'add', 'handovers/command.md', 'alias.md')
        _git(self.repo, 'commit', '-m', 'add ledger command and symlink alias')

        for c1_eng in ('python', 'rust'):
            self._commit_config(
                f'[core_engine]\nc1 = "{c1_eng}"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "alias.md"\ntimeout = 10\nskill = "s1"\n',
            )
            _, _, checks_cfg, _, _ = app.load_and_validate_checks_config(self.config)
            self.assertEqual(len(checks_cfg), 1)
            cmd_file.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
            with self.assertRaisesRegex(app.CheckConfigError, 'tracked ファイルに未コミット', msg=f'c1={c1_eng}'):
                app.load_and_validate_checks_config(self.config)
            cmd_file.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')

    def test_m5_wake_delivery_accepts_saved_skill_with_tab_parity(self):
        app.ensure_check_schema(self.db)
        tab_skill = 'legacy\tskill'
        fake_inbox = self.root / 'fake-run-inbox'
        inbox_log = self.root / 'inbox.log'
        _write_exec(
            fake_inbox,
            f"""#!/usr/bin/env python3
import json, sys
with open({str(inbox_log)!r}, 'a', encoding='utf-8') as fh:
    fh.write(json.dumps(sys.argv[1:]) + '\\n')
""",
        )
        for eng in ('python', 'rust'):
            inbox_log.unlink(missing_ok=True)
            with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                conn.execute('DELETE FROM check_tasks')
                conn.execute('DELETE FROM tasks')
                conn.execute(
                    "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-tab', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
                )
                conn.execute(
                    "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-tab', 'c1', 'event', 'k-tab', ?, 1, NULL, NULL, '2023-11-14T22:00:00+00:00')",
                    (tab_skill,),
                )
            failed, truncated, attempted = app.run_wake_pass(
                self.db,
                now_iso_fn=lambda: '2023-11-14T22:00:10+00:00',
                mono_fn=time.monotonic,
                run_inbox_bin=str(fake_inbox),
                wake_run_id='r-tab',
                engine=eng,
            )
            self.assertEqual((failed, truncated, attempted), (set(), False, 1), f'eng={eng}')
            logged = [json.loads(line) for line in inbox_log.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(len(logged), 2, f'eng={eng}: {logged}')
            self.assertEqual(
                logged[0],
                ['issue-periodic', '--run', 'r-tab', '--req', 't-tab', '--periodic', 'check', '[check] check=c1 kind=event task_id=t-tab skill=legacy\tskill'],
            )
            self.assertEqual(
                logged[1],
                ['send', '--run', 'r-tab', '--req', 't-tab', '--periodic', 'check', '[check] check=c1 kind=event task_id=t-tab skill=legacy\tskill'],
            )

    def test_m6_no_wake_skips_adapter_and_runs_local_recovery(self):
        self._commit_config(
            '[core_engine]\nc11 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-done', 't', 'r', '', '', '', '', 'done', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-done', 'c1', 'event', 'k-done', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-todo', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-todo', 'c1', 'event', 'k-todo', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        # Missing/unlaunchable adapter must not be called or record wake failure when delivery_enabled=False
        os.environ['DECISION_INBOX_CORE_ADAPTER'] = str(self.root / 'missing-adapter')
        failed_out, reasons_out = set(), []
        res = app.run_wake_pass(
            self.db,
            now_iso_fn=lambda: '2023-11-14T22:00:05+00:00',
            mono_fn=time.monotonic,
            delivery_enabled=False,
            failed_ids_out=failed_out,
            failure_reasons_out=reasons_out,
            engine='rust',
        )
        self.assertEqual(res, (set(), False, 0))
        self.assertEqual(failed_out, set())
        self.assertEqual(reasons_out, [])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            nw = dict(conn.execute('SELECT task_id, needs_wake FROM check_tasks').fetchall())
        self.assertEqual(nw, {'t-done': 0, 't-todo': 1})

        # Tick with --no-wake (wake_enabled=False) also completes with wake_failed=0 and no stderr warning
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE check_tasks SET needs_wake=1 WHERE task_id='t-done'")
        clock = FakeClock()
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            body, rc = app.run_check_tick(self.db, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False)
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(body['wake_failed'], 0)
        self.assertNotIn('wake issue', err_buf.getvalue())
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            nw2 = dict(conn.execute('SELECT task_id, needs_wake FROM check_tasks').fetchall())
        self.assertEqual(nw2, {'t-done': 0, 't-todo': 1})

    def test_m7_wake_prepare_failure_counts_wake_failed_and_allows_end_pass_delivery(self):
        self._commit_config(
            '[core_engine]\nc11 = "rust"\n\n[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
        )
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO tasks(id, title, request, pane, run, result, remaining, lane, decision_id, created_at, updated_at, machine, kind, done_when) VALUES('t-m7', 't', 'r', '', '', '', '', 'todo', NULL, '2023-11-14T22:00:00+00:00', '2023-11-14T22:00:00+00:00', '', 'monitor', 'd')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t-m7', 'c1', 'event', 'k-m7', 's1', 1, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        orig_invoke = app._invoke_core_adapter
        prep_calls = [0]

        def fail_first_prepare_only(payload, **kw):
            if payload.get('op') == 'wake_prepare':
                prep_calls[0] += 1
                if prep_calls[0] == 1:
                    raise app.CoreAdapterError('transient wake_prepare outage')
            return orig_invoke(payload, **kw)

        delivered = []
        clock = FakeClock()
        err_buf = io.StringIO()
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=fail_first_prepare_only), \
                contextlib.redirect_stderr(err_buf):
            body, rc = app.run_check_tick(
                self.db, self.config,
                now_fn=clock.now, mono_fn=clock.monotonic,
                deliver_fn=lambda cand, _t: delivered.append(cand['task_id']) or True,
                wake_enabled=True,
            )
        self.assertEqual((rc, body['status']), (0, 'ok'))
        self.assertEqual(prep_calls[0], 2)
        self.assertEqual(delivered, ['t-m7'])
        self.assertEqual(body['wake_failed'], 1)
        self.assertEqual(body['unnotified_tasks'], 0)
        self.assertIn('wake_prepare:', err_buf.getvalue())
        self.assertIn('warning: check tick wake issue (wake_failed=1, truncated=True, unnotified=0)', err_buf.getvalue())

    def test_m8_check_event_keys_rust_accepts_iterator_input(self):
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t1', 'c1', 'event', 'k1', 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
            conn.execute(
                "INSERT INTO check_tasks(task_id, check_name, kind, dedup_key, skill, needs_wake, notified_at, last_wake_attempt_at, created_at) VALUES('t2', 'c1', 'event', 'k2', 's1', 0, NULL, NULL, '2023-11-14T22:00:00+00:00')"
            )
        py_res = app.check_event_keys(self.db, 'c1', iter(['k2', 'k_missing', 'k1', 'k2']), engine='python')
        rs_res = app.check_event_keys(self.db, 'c1', (k for k in ('k2', 'k_missing', 'k1', 'k2')), engine='rust')
        self.assertEqual(py_res, ['k2', 'k1'])
        self.assertEqual(rs_res, py_res)

    def test_m9_check_status_data_bounds_check_ticks_snapshot_and_matches_python(self):
        app.ensure_check_schema(self.db)
        now_ts = 1_700_000_000.0
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            # 3,000 ticks spanning > 24h and < 24h, with mixed ok / failed / skipped / leftover running / current running
            rows = []
            for idx in range(1, 3001):
                if idx <= 2500:
                    ts = app._iso_utc(now_ts - 200_000 + idx)
                else:
                    ts = app._iso_utc(now_ts - 3600 + (idx - 2500))
                if idx == 1200:
                    status, wf, deferred = 'running', 0, 1
                elif idx == 2999:
                    status, wf, deferred = 'skipped', 0, None
                elif idx == 3000:
                    status, wf, deferred = 'running', 0, 2
                elif idx % 10 == 0:
                    status, wf, deferred = 'failed', 3, 4
                else:
                    status, wf, deferred = 'ok', 0, 1 if idx % 3 == 0 else 0
                fin = None if status == 'running' else ts
                rows.append((idx, ts, fin, status, wf, idx % 5, deferred, idx % 2))
            conn.executemany(
                'INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, ?, ?, ?, ?, ?, ?, ?)',
                rows,
            )

        sent_tick_counts = []
        orig_invoke = app._invoke_core_adapter

        def spy_status(payload, **kwargs):
            if payload.get('op') == 'check_status_data':
                sent_tick_counts.append(len(payload['check_ticks']))
            return orig_invoke(payload, **kwargs)

        py_status = app.check_status_data(self.db, limit=20, now_fn=lambda: now_ts, engine='python')
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=spy_status):
            rs_status = app.check_status_data(self.db, limit=20, now_fn=lambda: now_ts, engine='rust')
        self.assertEqual(sent_tick_counts, [20])
        self.assertEqual(rs_status, py_status)

    def test_m12_select_due_checks_expired_deadline_falls_back_before_entry_size_error(self):
        app.ensure_check_schema(self.db)
        oversized_name = 'x' * (1_100_000)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES(?, 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')",
                (oversized_name,),
            )
        checks_cfg = [{'name': oversized_name, 'interval': 60.0, 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 0}]
        clock = FakeClock(mono=100.0)
        invoke_calls = []
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=lambda *a, **kw: invoke_calls.append(a)):
            due = app.select_due_checks(
                self.db, checks_cfg, 1_700_000_000.0,
                deadline=clock.monotonic() - 1.0, mono_fn=clock.monotonic, engine='rust',
            )
        self.assertEqual(invoke_calls, [])
        self.assertEqual([d['name'] for d in due], [oversized_name])

    def test_m13_select_due_single_entry_between_batch_target_and_hard_limit(self):
        app.ensure_check_schema(self.db)
        tick_ts = 1_700_000_000.0
        long_name = 'n' * (980 * 1024)
        normal_name = 'normal_check'
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            for cname, order in ((long_name, 0), (normal_name, 1)):
                conn.execute(
                    "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES(?, 60, '[\"x\"]', 10, 's1', '{}', 3, 1, ?, '2023-11-14T22:00:00+00:00')",
                    (cname, order),
                )
        checks_cfg = [
            {'name': long_name, 'interval': 60.0, 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 0},
            {'name': normal_name, 'interval': 60.0, 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 1},
        ]
        due_py = app.select_due_checks(self.db, checks_cfg, tick_ts, engine='python')
        sent_batches = []
        orig_invoke = app._invoke_core_adapter

        def spy_select_due(payload, **kw):
            if payload.get('op') == 'select_due':
                raw_len = len(json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
                sent_batches.append((len(payload['checks']), raw_len))
            return orig_invoke(payload, **kw)

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=spy_select_due):
            due_rs = app.select_due_checks(self.db, checks_cfg, tick_ts, engine='rust')
        self.assertEqual(len(sent_batches), 2)
        self.assertEqual([cnt for cnt, _ in sent_batches], [1, 1])
        self.assertGreater(sent_batches[0][1], 960 * 1024)
        self.assertLessEqual(sent_batches[0][1], 1024 * 1024)
        self.assertEqual([d['name'] for d in due_rs], [d['name'] for d in due_py])

        # Single entry exceeding 1MiB hard limit must still fail closed with CoreAdapterError
        too_big = 'b' * (1024 * 1024)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM checks')
            conn.execute(
                "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES(?, 60, '[\"x\"]', 10, 's1', '{}', 3, 1, 0, '2023-11-14T22:00:00+00:00')",
                (too_big,),
            )
        too_big_cfg = [{'name': too_big, 'interval': 60.0, 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 0}]
        with self.assertRaises(app.CoreAdapterError):
            app.select_due_checks(self.db, too_big_cfg, tick_ts, engine='rust')

    def test_m14_prune_rejects_empty_ids_when_snapshot_non_empty(self):
        cutoff_iso = '2025-12-31T12:00:00+00:00'

        def seed_non_empty(path, *, include_runs=True):
            app.ensure_check_schema(path)
            with contextlib.closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('DELETE FROM check_run_events')
                conn.execute('DELETE FROM check_runs')
                conn.execute('DELETE FROM check_ticks')
                conn.execute(
                    "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(1, '2025-12-31T10:00:00+00:00', '2025-12-31T10:00:01+00:00', 'ok', 0, 0, 0, 0)"
                )
                conn.execute(
                    "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(2, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:01+00:00', 'running', 0, 0, NULL, 0)"
                )
                if include_runs:
                    conn.execute(
                        "INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(10, 1, 'c1', '2025-12-31T10:00:00+00:00', '2025-12-31T10:00:01+00:00', 0, 'ok_silent', '', '', 0, 0)"
                    )

        # 1. Stub returning empty run_ids for non-empty runs_snapshot must raise CoreAdapterError
        seed_non_empty(self.db, include_runs=True)
        with mock.patch.object(
            app, '_invoke_core_adapter',
            return_value={'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []},
        ):
            with self.assertRaises(app.CoreAdapterError):
                app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust')

        # 2. Stub returning empty tick_ids for non-empty ticks_snapshot must raise CoreAdapterError
        seed_non_empty(self.db, include_runs=False)
        with mock.patch.object(
            app, '_invoke_core_adapter',
            return_value={'ok': True, 'op': 'select_prune_targets', 'run_ids': [], 'tick_ids': []},
        ):
            with self.assertRaises(app.CoreAdapterError):
                app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust')

        # 3. Real adapter with text < cutoff but instant > cutoff (-05:00 offset) must fail closed (not silently return True)
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM check_run_events')
            conn.execute('DELETE FROM check_runs')
            conn.execute('DELETE FROM check_ticks')
            conn.execute(
                "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(1, '2025-12-31T10:00:00-05:00', '2025-12-31T10:00:01-05:00', 'ok', 0, 0, 0, 0)"
            )
            conn.execute(
                "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(2, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:01+00:00', 'running', 0, 0, NULL, 0)"
            )
            conn.execute(
                "INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(10, 1, 'c1', '2025-12-31T10:00:00-05:00', '2025-12-31T10:00:01-05:00', 0, 'ok_silent', '', '', 0, 0)"
            )
        with self.assertRaises(app.CoreAdapterError):
            app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust')

        # 4. Empty DB (empty snapshots) still returns True normally
        app.ensure_check_schema(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM check_run_events')
            conn.execute('DELETE FROM check_runs')
            conn.execute('DELETE FROM check_ticks')
        self.assertTrue(app.prune_check_history(self.db, 2, cutoff_iso, batch_size=10, engine='rust'))

    def test_l3_select_due_2000_long_names_and_batch_boundaries_match_python(self):
        # Build 2,000 checks with 600-char names and varied history/groups/timestamps so cross-batch sorting is tested
        app.ensure_check_schema(self.db)
        tick_ts = 1_700_000_000.0
        n_checks = 2000
        checks_cfg = []
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            for i in range(n_checks):
                name = f'chk_{i:04d}_' + ('n' * 591)
                assert len(name) == 600
                toml_order = (i * 7919) % n_checks
                db_enabled = 0 if i % 50 == 13 else 1
                toml_enabled = False if i % 50 == 29 else True
                mod = i % 5
                if mod == 0:
                    # group 0: no history
                    ls, la, lo = None, None, None
                elif mod == 1:
                    # group 1: clock anomaly (last_started > tick_ts)
                    ls = app._iso_utc(tick_ts + 10.0 + (i % 40))
                    la = app._iso_utc(tick_ts - 100.0)
                    lo = 'ok_silent'
                elif mod == 2:
                    # group 2: due normal (success outcome, old last_started)
                    ls = app._iso_utc(tick_ts - 200.0 - (i % 100))
                    la = app._iso_utc(tick_ts - 190.0 - (i % 30))
                    lo = 'ok_silent'
                elif mod == 3:
                    # group 2: due normal (failure outcome, old last_actual_started_at)
                    ls = app._iso_utc(tick_ts - 150.0)
                    la = app._iso_utc(tick_ts - 200.0 - (i % 80))
                    lo = 'failed_exit'
                else:
                    # not due
                    ls = app._iso_utc(tick_ts - 10.0)
                    la = app._iso_utc(tick_ts - 10.0)
                    lo = 'ok_silent'
                conn.execute(
                    'INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, last_started, last_actual_started_at, last_outcome, updated_at) '
                    'VALUES(?, 60, \'["x"]\', 10, \'s1\', \'{}\', 3, ?, ?, ?, ?, ?, ?)',
                    (name, db_enabled, toml_order, ls, la, lo, app._iso_utc(tick_ts - 300)),
                )
                checks_cfg.append({
                    'name': name, 'interval': 60.0, 'timeout': 10.0, 'skill': 's1',
                    'env': {}, 'fault_threshold': 3, 'enabled': toml_enabled, 'toml_order': toml_order,
                })

        due_py = app.select_due_checks(self.db, checks_cfg, tick_ts, engine='python')
        sent_sizes = []
        orig_invoke = app._invoke_core_adapter

        def spy_invoke(payload, **kw):
            if payload.get('op') == 'select_due':
                raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
                sent_sizes.append(len(raw))
            return orig_invoke(payload, **kw)

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=spy_invoke):
            due_rs = app.select_due_checks(self.db, checks_cfg, tick_ts, engine='rust')

        self.assertGreater(len(sent_sizes), 1, f'expected multiple batches, got {sent_sizes}')
        for sz in sent_sizes:
            self.assertLess(sz, 1024 * 1024)
        self.assertEqual([d['name'] for d in due_rs], [d['name'] for d in due_py])
        self.assertEqual([d['clock_anomaly'] for d in due_rs], [d['clock_anomaly'] for d in due_py])

        # Boundary checks right around batch byte limit
        limit = getattr(app, 'CHECK_SELECT_DUE_MAX_BYTES', 960 * 1024)
        sample_row = {
            'name': 'probe', 'interval': 60.0, 'last_started': None, 'last_actual_started_at': None,
            'last_outcome': None, 'toml_order': 0, 'enabled': True, 'toml_enabled': True,
        }
        header_len = len(json.dumps({'op': 'select_due', 'tick_started_ts': tick_ts, 'checks': []}, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
        sample_len = len(json.dumps(sample_row, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
        # Make two checks whose combined serialized size is exactly limit, and a third that pushes over limit
        base_overhead = header_len + 2 * (sample_len - len('probe')) + 1
        pad_each = (limit - base_overhead) // 2
        rem_pad = (limit - base_overhead) % 2
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute('DELETE FROM checks')
            bnd_cfg = []
            for idx, name_len in enumerate((pad_each, pad_each + rem_pad, 20)):
                cname = f'b{idx}_' + ('z' * (name_len - 3))
                conn.execute(
                    "INSERT INTO checks(name, interval, command, timeout, skill, env, fault_threshold, enabled, toml_order, updated_at) VALUES(?, 60, '[\"x\"]', 10, 's1', '{}', 3, 1, ?, ?)",
                    (cname, 3 - idx, app._iso_utc(tick_ts - 100)),
                )
                bnd_cfg.append({'name': cname, 'interval': 60.0, 'timeout': 10.0, 'skill': 's1', 'env': {}, 'fault_threshold': 3, 'enabled': True, 'toml_order': 3 - idx})

        bnd_py = app.select_due_checks(self.db, bnd_cfg, tick_ts, engine='python')
        bnd_sizes = []

        def spy_bnd(payload, **kw):
            if payload.get('op') == 'select_due':
                raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
                bnd_sizes.append((len(payload['checks']), len(raw)))
            return orig_invoke(payload, **kw)

        with mock.patch.object(app, '_invoke_core_adapter', side_effect=spy_bnd):
            bnd_rs = app.select_due_checks(self.db, bnd_cfg, tick_ts, engine='rust')
        self.assertEqual(len(bnd_sizes), 2)
        self.assertEqual([cnt for cnt, _ in bnd_sizes], [2, 1])
        self.assertEqual(bnd_sizes[0][1], limit)
        self.assertLess(bnd_sizes[0][1], 1024 * 1024)
        self.assertEqual([d['name'] for d in bnd_rs], [d['name'] for d in bnd_py])

    def test_s1_check_status_data_real_adapter_tick_summary_applied_and_no_summary_compat(self):
        app.ensure_check_schema(self.db)
        now_ts = 1_700_000_000.0
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            rows = []
            for idx in range(1, 31):
                ts = app._iso_utc(now_ts - 3600 + idx)
                status = 'ok' if idx == 1 else ('running' if idx == 2 else 'failed')
                wf = 3 if idx == 3 else 0
                deferred = 4 if idx == 4 else 0
                rows.append((idx, ts, None if status == 'running' else ts, status, wf, 0, deferred, 0))
            conn.executemany(
                'INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, ?, ?, ?, ?, ?, ?, ?)',
                rows,
            )

        raw_responses = []
        orig_invoke = app._invoke_core_adapter

        def capture_resp(payload, **kw):
            resp = orig_invoke(payload, **kw)
            raw_responses.append((payload, resp))
            return resp

        py_status = app.check_status_data(self.db, limit=5, now_fn=lambda: now_ts, engine='python')
        with mock.patch.object(app, '_invoke_core_adapter', side_effect=capture_resp):
            rs_status = app.check_status_data(self.db, limit=5, now_fn=lambda: now_ts, engine='rust')
        self.assertEqual(rs_status, py_status)
        self.assertEqual(len(raw_responses), 1)
        self.assertIn('tick_summary', raw_responses[0][0])
        self.assertIs(raw_responses[0][1].get('tick_summary_applied'), True)

        # Reverse direction (old app.py x new adapter: request without tick_summary) still works and omits tick_summary_applied
        no_summary_req = {k: v for k, v in raw_responses[0][0].items() if k != 'tick_summary'}
        no_summary_resp = orig_invoke(no_summary_req, op='check_status_data')
        self.assertTrue(no_summary_resp['ok'])
        self.assertNotIn('tick_summary_applied', no_summary_resp)

    def test_t1_check_status_data_text_cutoff_matches_python_and_rejects_contradiction(self):
        app.ensure_check_schema(self.db)
        patterns = [
            ('no_micros_at_cutoff', 1_700_100_000.0, '2023-11-15T02:00:00+00:00', {'total': 4, 'ticks': 1}),
            ('single_frac_at_cutoff', 1_700_100_000.5, '2023-11-15T02:00:00.5+00:00', {'total': 4, 'ticks': 1}),
            ('neg_offset_in_window', 1_700_100_000.0, '2023-11-15T01:00:00.000000-05:00', {'total': 4, 'ticks': 1}),
            ('neg_2359_space_in_window', 1_700_100_000.0, '2023-11-14 02:01:00-23:59', {'total': 4, 'ticks': 1}),
            ('basic_format_at_cutoff', 1_700_100_000.0, '20231115T020000Z', {'total': 4, 'ticks': 1}),
            ('1us_before_cutoff', 1_700_100_000.0, '2023-11-15T01:59:59.999999+00:00', {'total': 0, 'ticks': 0}),
            ('pre_0001_cutoff', -62_135_596_700.0, '0001-01-01T00:00:00Z', {'total': 4, 'ticks': 1}),
        ]
        for label, now_ts, started_at, expected in patterns:
            with self.subTest(pattern=label):
                with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
                    conn.execute('DELETE FROM check_ticks')
                    conn.execute('DELETE FROM check_runs')
                    conn.execute(
                        "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(1, ?, ?, 'failed', 0, 0, 4, 0)",
                        (started_at, started_at),
                    )
                    conn.execute(
                        "INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(1, 1, 'c1', ?, ?, 0, 'ok_silent', '', '', 4, 0)",
                        (started_at, started_at),
                    )
                py_status = app.check_status_data(self.db, limit=5, now_fn=lambda: now_ts, engine='python')
                rs_status = app.check_status_data(self.db, limit=5, now_fn=lambda: now_ts, engine='rust')
                self.assertEqual(rs_status, py_status, msg=f'pattern={label}')
                self.assertEqual(rs_status['checks_deferred_24h'], expected, msg=f'pattern={label}')
                self.assertEqual(rs_status['events_deferred_24h'], expected['total'], msg=f'pattern={label}')

        # Mixed-format rows in the same DB (different ISO formats, inside and outside 24h)
        # must work identically without schema changes.
        now_ts = 1_700_100_000.0  # cutoff = 2023-11-15T02:00:00Z
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 2)
            tick_cols = [r[1] for r in conn.execute('PRAGMA table_info(check_ticks)').fetchall()]
            self.assertEqual(
                tick_cols,
                ['id', 'started_at', 'finished_at', 'status', 'wake_failed', 'unnotified_tasks', 'checks_deferred', 'wake_disabled'],
            )
            conn.execute('DELETE FROM check_ticks')
            conn.execute('DELETE FROM check_runs')
            mixed_rows = [
                # (id, started_at, deferred, in_window)
                (1, '2023-11-15T02:00:00+00:00', 2, True),          # exact cutoff
                (2, '20231115T020000Z', 3, True),                   # basic format at cutoff
                (3, '2023-11-14 02:01:00-23:59', 1, True),          # space + -23:59 -> 2023-11-15T02:00:00Z
                (4, '2023-11-15T11:30:00.1234567+09:00', 4, True),  # 7 fractional digits + +09:00 -> 02:30:00Z
                (5, '2023-11-15T01:59:59.999999Z', 5, False),       # 1us before cutoff
                (6, '2023-11-15', 7, False),                        # date-only -> 00:00:00Z (outside)
                (7, '2023-11-14T22:00:00-03:00', 9, False),         # 01:00:00Z (outside)
            ]
            for rid, ts_val, deferred, _ in mixed_rows:
                conn.execute(
                    "INSERT INTO check_ticks(id, started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred, wake_disabled) VALUES(?, ?, ?, 'ok', 0, 0, ?, 0)",
                    (rid, ts_val, ts_val, deferred),
                )
                conn.execute(
                    "INSERT INTO check_runs(id, tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) VALUES(?, ?, 'c1', ?, ?, 0, 'ok_silent', '', '', ?, 0)",
                    (rid, rid, ts_val, ts_val, deferred),
                )
        py_mixed = app.check_status_data(self.db, limit=10, now_fn=lambda: now_ts, engine='python')
        rs_mixed = app.check_status_data(self.db, limit=10, now_fn=lambda: now_ts, engine='rust')
        self.assertEqual(rs_mixed, py_mixed)
        self.assertEqual(rs_mixed['checks_deferred_24h'], {'total': 10, 'ticks': 4})
        self.assertEqual(rs_mixed['events_deferred_24h'], 10)

        # Genuine contradiction (in-window tick present, yet tick_summary reports smaller deferred count) must fail closed
        now_ts = 1_700_100_000.0
        in_window_ts = app._iso_utc(now_ts - 86400.0)
        for bad_deferred in ({'total': 3, 'ticks': 1}, {'total': 4, 'ticks': 0}):
            bad_req = {
                'op': 'check_status_data',
                'now_ts': now_ts,
                'limit': 5,
                'check_ticks': [{
                    'id': 1,
                    'started_at': in_window_ts,
                    'finished_at': in_window_ts,
                    'status': 'failed',
                    'wake_failed': 0,
                    'unnotified_tasks': 0,
                    'checks_deferred': 4,
                    'wake_disabled': 0,
                }],
                'tick_summary': {
                    'last_ok_tick_at': None,
                    'running_leftover_count': 0,
                    'running_in_progress_count': 0,
                    'last_completed_wake_failed': 0,
                    'checks_deferred_24h': bad_deferred,
                },
                'unnotified_tasks': 0,
                'check_runs': [],
                'checks': [],
            }
            with self.assertRaises(app.CoreAdapterError):
                app._invoke_core_adapter(bad_req, op='check_status_data')

    def test_t2_timestamp_acceptance_parity_and_fail_closed(self):
        # Valid formats must parse to identical epoch values on both Python and Rust
        valid_cases = [
            '0001-01-01T00:00:00Z',
            '9999-12-31T23:59:59.999999Z',
            '9999-12-31T23:59:59.999999-00:00:00.000001',
            '2026-01-02',
            '20260102',
            '2026-01-02T03Z',
            '2026-01-02T03:04Z',
            '2026-01-02T03:04.5Z',
            '2026-01-02T03:04:05.1234567Z',
            '2026-01-02 03:04:05-05:30',
            '20260102T030405+0900',
            '2026-01-02T03.5Z',
            '2026-01-02T03,5',
            '2026-01-02T03:04:05+00:00',
            '2026-01-02T03:04:05+00:00.5',
            '2026-01-02T03:04:05+00:00:00.5',
            '2026-01-02T03:04:05+01:00.5',
            '2026-01-02T03:04:05-01:00:00.5',
            '2026-01-02T03:04:05+00:30.5',
            '2026-01-02T03:04:05-00:30.5',
        ]
        for ts in valid_cases:
            with self.subTest(valid_ts=ts):
                py_ts = app._parse_iso_ts(ts)
                resp = app._invoke_core_adapter({
                    'op': 'due_info',
                    'tick_started_ts': 0.0,
                    'row': {
                        'interval': 60.0,
                        'last_started': ts,
                        'last_actual_started_at': ts,
                        'last_outcome': 'ok_silent',
                    },
                }, op='due_info')
                self.assertTrue(resp['ok'])
                self.assertEqual(resp['last_started_ts'], py_ts)

        # 'Z', '+00:00', '-00:00', '+00', naive, and zero-offset fractional must all agree
        z_ts = app._parse_iso_ts('2026-01-02T03:04:05Z')
        for equiv_ts in (
            '2026-01-02T03:04:05+00:00',
            '2026-01-02T03:04:05-00:00',
            '2026-01-02T03:04:05+00',
            '2026-01-02T03:04:05',
            '2026-01-02T03:04:05+00:00.5',
            '2026-01-02T03:04:05-00:00:00.5',
        ):
            with self.subTest(equiv_ts=equiv_ts):
                self.assertEqual(app._parse_iso_ts(equiv_ts), z_ts)

        # Invalid/out-of-range formats must fail closed on both Python and Rust
        invalid_cases = [
            '2026-01-02T23:59:59+09:60',
            '2026-01-02T23:59:59+09:00:60',
            '2026-01-02T23:59:59+0960',
            '2026-01-02T23:59:59+090060',
            '9999-12-31T23:59:59-01:00',
            '9999-12-31T23:59:58.999999-00:00:01.500000',
            '0001-01-01T00:00:00+01:00',
            '0001-01-01T00:00:01.000000+00:00:01.500000',
            '0000-12-31T23:59:59Z',
            '0000-12-31T23:59:59-01:00',
            '10000-01-01T00:00:00Z',
            '2023-02-29T00:00:00Z',
            '2026-01-02T03:04:05.Z',
            '2026-01-02T03:04:05+00:00.',
            '2026-01-02T03:0405Z',
            '2026-01-02T0304:05Z',
            '2026-01-02T03:04:05z',
            '2026-01-02\n',
            '2026-W01-1',
            '2026-01-02Z',
            '٢٠٢٦-٠١-٠٢',
        ]
        for ts in invalid_cases:
            with self.subTest(invalid_ts=ts):
                with self.assertRaises(ValueError):
                    app._parse_iso_ts(ts)
                with self.assertRaises(app.CoreAdapterError):
                    app._invoke_core_adapter({
                        'op': 'due_info',
                        'tick_started_ts': 0.0,
                        'row': {
                            'interval': 60.0,
                            'last_started': ts,
                            'last_actual_started_at': ts,
                            'last_outcome': 'ok_silent',
                        },
                    }, op='due_info')

    def test_d3_check_status_data_rejects_impossible_checks_deferred_remainder(self):
        now_ts = 1_700_100_000.0
        in_window_ts = app._iso_utc(now_ts - 10.0)
        for bad_deferred in (
            {'total': 5, 'ticks': 2},
            {'total': 6, 'ticks': 1},
            {'total': 6, 'ticks': 3},
        ):
            bad_req = {
                'op': 'check_status_data',
                'now_ts': now_ts,
                'limit': 1,
                'check_ticks': [{
                    'id': 10,
                    'started_at': in_window_ts,
                    'finished_at': None,
                    'status': 'running',
                    'wake_failed': 0,
                    'unnotified_tasks': 0,
                    'checks_deferred': 5,
                    'wake_disabled': 0,
                }],
                'tick_summary': {
                    'last_ok_tick_at': None,
                    'running_leftover_count': 0,
                    'running_in_progress_count': 1,
                    'last_completed_wake_failed': None,
                    'checks_deferred_24h': bad_deferred,
                },
                'unnotified_tasks': 0,
                'check_runs': [],
                'checks': [],
            }
            with self.assertRaises(app.CoreAdapterError, msg=f'expected rejection for {bad_deferred}'):
                app._invoke_core_adapter(bad_req, op='check_status_data')

    def test_cr5_validate_config_parse_failures_classify_as_config_error(self):
        nested_200 = '[' + '.'.join(['k'] * 200) + ']\nx = 1\n'
        nested_127 = '[' + '.'.join(['k'] * 127) + ']\nx = 1\n'
        nested_128 = '[' + '.'.join(['k'] * 128) + ']\nx = 1\n'
        inline_nested_200 = '{k = ' * 199 + '{k = 1' + '}' * 200
        bad_cases = (
            (
                'interval_10_pow_400',
                f'[[checks]]\nname = "c1"\ninterval = 1{"0" * 400}\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            ),
            (
                'interval_neg_10_pow_400',
                f'[[checks]]\nname = "c1"\ninterval = -1{"0" * 400}\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            ),
            (
                'nested_200_top_level',
                f'checks = []\n{nested_200}',
            ),
            (
                'nested_200_in_check_entry',
                f'[[checks]]\nname = "c1"\ninterval = 60\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\nextra = {inline_nested_200}\n',
            ),
            (
                'nested_127_boundary',
                f'checks = []\n{nested_127}',
            ),
            (
                'nested_128_boundary',
                f'checks = []\n{nested_128}',
            ),
            (
                'interval_neg_5_control',
                '[[checks]]\nname = "c1"\ninterval = -5\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
            ),
        )
        for label, toml_body in bad_cases:
            for c1 in ('python', 'rust'):
                db_case = self.register_db(self.root / f'cr5_{label}_{c1}.sqlite3')
                self._commit_config(
                    f'[core_engine]\nc1 = "{c1}"\n\n{toml_body}',
                    {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
                )
                with self.assertRaises(app.CheckConfigError, msg=f'{label} c1={c1}'):
                    app.load_and_validate_checks_config(self.config)
                clock = FakeClock()
                with contextlib.redirect_stderr(io.StringIO()):
                    body, rc = app.run_check_tick(
                        db_case, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False,
                    )
                self.assertEqual((rc, body['status']), (1, 'config_error'), f'{label} c1={c1}')
                with contextlib.closing(sqlite3.connect(db_case)) as conn:
                    st = conn.execute('SELECT status FROM check_ticks ORDER BY id DESC LIMIT 1').fetchone()[0]
                self.assertEqual(st, 'config_error', f'{label} c1={c1}')

        # Boundary & control: valid finite large integer (10**18) and normal config remain valid / ok
        for label, interval_lit, expected_interval in (
            ('normal_60', '60', 60.0),
            ('large_finite_10_pow_18', f'1{"0" * 18}', 1e18),
        ):
            for c1 in ('python', 'rust'):
                db_case = self.register_db(self.root / f'cr5_ok_{label}_{c1}.sqlite3')
                self._commit_config(
                    f'[core_engine]\nc1 = "{c1}"\n\n[[checks]]\nname = "c1"\ninterval = {interval_lit}\ncommand = "scripts/ok.sh"\ntimeout = 10\nskill = "s1"\n',
                    {'scripts/ok.sh': '#!/bin/sh\nexit 0\n'},
                )
                _, _, checks_cfg, _, _ = app.load_and_validate_checks_config(self.config)
                self.assertEqual(checks_cfg[0]['interval'], expected_interval, f'{label} c1={c1}')
                clock = FakeClock()
                body, rc = app.run_check_tick(
                    db_case, self.config, now_fn=clock.now, mono_fn=clock.monotonic, wake_enabled=False,
                )
                self.assertEqual((rc, body['status']), (0, 'ok'), f'{label} c1={c1}')

        # Non-validate_config ops still raise CoreAdapterError on non-finite numbers
        for bad_req, op_name in (
            (
                {'op': 'due_info', 'tick_started_ts': 10**400, 'row': {'interval': 300}},
                'due_info',
            ),
            (
                {'op': 'select_due', 'tick_started_ts': 1000.0, 'checks': [{'name': 'a', 'interval': 10**400}]},
                'select_due',
            ),
            (
                {
                    'op': 'detect_stagnation',
                    'config': {'enabled': True, 'threshold_seconds': 7200},
                    'now_ts': 10**400,
                    'candidates': [],
                    'open_notice': None,
                    'last_done_at': None,
                },
                'detect_stagnation',
            ),
        ):
            with self.assertRaises(app.CoreAdapterError, msg=f'expected CoreAdapterError for {op_name}'):
                app._invoke_core_adapter(bad_req, op=op_name)

    def test_must1_s1_cutoff_rounding_ties_even_and_year_9999_parity(self):
        # 1) ties-even rounding helper must match CPython datetime.fromtimestamp / Rust round_ts_micros_ties_even
        rounding_cases = (
            (1_700_000_000.000_001_4, 1_700_000_000.000_001),
            (1_776_000_000.000_001_4, 1_776_000_000.000_001),
            (1_776_000_000.000_002_6, 1_776_000_000.000_003),
            (0.000_000_5, 0.0),
            (0.000_001_5, 0.000_002),
            (-0.000_000_5, 0.0),
            (-0.000_001_5, -0.000_002),
            (253_402_214_399.999_97, 253_402_214_399.999_97),
        )
        for raw_ts, expected in rounding_cases:
            rounded = app._round_ts_micros_ties_even(raw_ts)
            self.assertEqual(rounded, expected, f'raw_ts={raw_ts!r}')

        # 2) check_status_data parity on modern epoch values where round(ts * 1e6) diverged from trunc+frac
        for now_ts, expected_cutoff_iso in (
            (1_700_086_400.000_001_4, '2023-11-14T22:13:20.000001+00:00'),
            (1_776_086_400.000_001_4, '2026-04-12T13:20:00.000001+00:00'),
            (1_776_086_400.000_002_6, '2026-04-12T13:20:00.000003+00:00'),
        ):
            db_case = self.register_db(self.root / f'must1_{now_ts!r}.sqlite3')
            app.ensure_check_schema(db_case)
            cutoff_ts = app._parse_iso_ts(expected_cutoff_iso)
            below_iso = app._iso_utc(cutoff_ts - 1e-6)
            above_iso = app._iso_utc(cutoff_ts + 1e-6)
            with contextlib.closing(sqlite3.connect(db_case)) as conn:
                with conn:
                    conn.execute(
                        "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                        "VALUES (?, ?, 'ok', 0, 0, 2)",
                        (below_iso, below_iso),
                    )
                    conn.execute(
                        "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                        "VALUES (?, ?, 'ok', 0, 0, 3)",
                        (expected_cutoff_iso, expected_cutoff_iso),
                    )
                    conn.execute(
                        "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                        "VALUES (?, ?, 'ok', 0, 0, 4)",
                        (above_iso, above_iso),
                    )
                    conn.execute(
                        "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) "
                        "VALUES (1, 'c1', ?, ?, 0, 'ok_silent', '', '', 5, 0)",
                        (below_iso, below_iso),
                    )
                    conn.execute(
                        "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) "
                        "VALUES (2, 'c1', ?, ?, 0, 'ok_silent', '', '', 7, 0)",
                        (expected_cutoff_iso, expected_cutoff_iso),
                    )
            py_res = app.check_status_data(db_case, now_fn=lambda t=now_ts: t, engine='python')
            rs_res = app.check_status_data(db_case, now_fn=lambda t=now_ts: t, engine='rust')
            self.assertEqual(py_res, rs_res, f'now_ts={now_ts!r}')
            self.assertEqual(py_res['checks_deferred_24h'], {'total': 7, 'ticks': 2})
            self.assertEqual(py_res['events_deferred_24h'], 7)

        # 3) S1: |total_micros| > 2^53 avoids double rounding up to MAX_UTC_TIMESTAMP_SECONDS_EXCLUSIVE
        year9999_iso = '9999-12-31T23:59:59.999984Z'
        year9999_ts = app._parse_iso_ts(year9999_iso)
        self.assertLess(year9999_ts, app._MAX_UTC_TIMESTAMP_EXCLUSIVE)
        due_py = app.check_due_info(
            {
                'interval': 60.0,
                'last_started': year9999_iso,
                'last_actual_started_at': year9999_iso,
                'last_outcome': 'ok_silent',
            },
            year9999_ts,
        )
        due_rs = app._invoke_core_adapter(
            {
                'op': 'due_info',
                'tick_started_ts': year9999_ts,
                'row': {
                    'interval': 60.0,
                    'last_started': year9999_iso,
                    'last_actual_started_at': year9999_iso,
                    'last_outcome': 'ok_silent',
                },
            },
            op='due_info',
        )
        self.assertEqual(due_rs['is_due'], due_py[0])
        self.assertEqual(due_rs['priority_group'], due_py[1])
        self.assertEqual(due_rs['last_started_ts'], year9999_ts)
        self.assertEqual(due_rs['last_actual_started_at_ts'], year9999_ts)
        db_9999 = self.register_db(self.root / 's1_9999.sqlite3')
        app.ensure_check_schema(db_9999)
        with contextlib.closing(sqlite3.connect(db_9999)) as conn:
            with conn:
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 0, 0, 1)",
                    ('9999-12-30T23:59:59.999984Z', '9999-12-30T23:59:59.999984Z'),
                )
        st_py = app.check_status_data(db_9999, now_fn=lambda: year9999_ts, engine='python')
        st_rs = app.check_status_data(db_9999, now_fn=lambda: year9999_ts, engine='rust')
        self.assertEqual(st_py, st_rs)

    def test_must2_c3_rejects_4301_digit_integers_and_accepts_4300_and_floats(self):
        cases = (
            ('pos_4300', '9' * 4300, True),
            ('neg_4300', '-' + ('9' * 4300), True),
            ('pos_4301', '9' * 4301, False),
            ('neg_4301', '-' + ('9' * 4301), False),
            ('frac_4301', ('9' * 4301) + '.0', True),
            ('exp_4301', ('9' * 4301) + 'e0', True),
        )
        for label, num_lit, expected_ok in cases:
            payload = f'{{"title":"t-{label}","body":"b","extra":{num_lit}}}\n'.encode('utf-8')
            self.assertLess(len(payload), app.CHECK_STDOUT_LIMIT)
            with self.subTest(label=label):
                if expected_ok:
                    ev_py = app.parse_check_jsonl(payload, engine='python')
                    ev_rs = app.parse_check_jsonl(payload, engine='rust')
                    self.assertEqual(ev_rs, ev_py)
                    self.assertEqual(ev_py, (True, [('', f't-{label}', 'b')]))
                else:
                    self.assertEqual(app.parse_check_jsonl(payload, engine='python'), (False, None))
                    self.assertEqual(app.parse_check_jsonl(payload, engine='rust'), (False, None))

    def test_must4_s2_status_invalid_now_ts_and_corrupted_rows_fail_closed_parity(self):
        db_bad_now = self.register_db(self.root / 'must4_bad_now.sqlite3')
        app.ensure_check_schema(db_bad_now)
        for bad_now in (
            float('nan'),
            float('inf'),
            float('-inf'),
            -62_135_596_801.0,
            253_402_300_800.0,
            253_403_300_800.0,
        ):
            for eng in ('python', 'rust'):
                with self.subTest(bad_now=bad_now, eng=eng):
                    with self.assertRaises(app.CoreAdapterError):
                        app.check_status_data(db_bad_now, now_fn=lambda t=bad_now: t, engine=eng)

        now_ts = 1_700_100_000.0
        valid_recent_iso = app._iso_utc(now_ts - 60.0)
        valid_old_iso = app._iso_utc(now_ts - 200_000.0)
        db_corrupt = self.register_db(self.root / 'must4_corrupt.sqlite3')
        app.ensure_check_schema(db_corrupt)
        with contextlib.closing(sqlite3.connect(db_corrupt)) as conn:
            with conn:
                # Valid old ok tick + valid recent ok tick
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 0, 0, 1)",
                    (valid_old_iso, valid_old_iso),
                )
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 0, 0, 3)",
                    (valid_recent_iso, valid_recent_iso),
                )
                # Corrupted ticks inside recent_ticks:
                # 1) NULL deferred + bad started_at
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES ('not-a-ts', NULL, 'ok', 0, 0, NULL)"
                )
                # 2) < prefilter_date + bad started_at + non-null deferred
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES ('1999-99-99', NULL, 'ok', 0, 0, 5)"
                )
                # 3) >= prefilter_date + bad started_at + non-null deferred
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES ('9999-bad-ts', NULL, 'ok', 0, 0, 5)"
                )
                # 4) valid started_at + bad finished_at
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, 'bad-finished-at', 'ok', 0, 0, 4)",
                    (valid_recent_iso,),
                )
                # 5) negative checks_deferred
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 0, 0, -7)",
                    (valid_recent_iso, valid_recent_iso),
                )
                # check_runs: valid + bad started_at (null & non-null) + negative events_deferred
                conn.execute(
                    "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) "
                    "VALUES (1, 'c1', ?, ?, 0, 'ok_silent', '', '', 6, 0)",
                    (valid_recent_iso, valid_recent_iso),
                )
                conn.execute(
                    "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) "
                    "VALUES (2, 'c1', 'not-a-ts', 'not-a-ts', 0, 'ok_silent', '', '', 9, 0)"
                )
                conn.execute(
                    "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) "
                    "VALUES (3, 'c1', '9999-bad', '9999-bad', 0, 'ok_silent', '', '', 5, 0)"
                )
                conn.execute(
                    "INSERT INTO check_runs(tick_id, check_name, started_at, finished_at, exit_code, outcome, stdout_excerpt, stderr_excerpt, events_deferred, clock_anomaly) "
                    "VALUES (4, 'c1', ?, ?, 0, 'ok_silent', '', '', -4, 0)",
                    (valid_recent_iso, valid_recent_iso),
                )
                # checks: 1 valid overdue check + 1 check with corrupt last_started
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_valid', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 0, ?, ?, ?, 'ok_silent')",
                    (valid_recent_iso, valid_recent_iso, valid_recent_iso),
                )
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_corrupt', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 1, 'bad-last-started', 'bad-last-started', 'bad-last-started', 'ok_silent')"
                )

        for lim in (20, 1):
            py_res = app.check_status_data(db_corrupt, limit=lim, now_fn=lambda: now_ts, engine='python')
            rs_res = app.check_status_data(db_corrupt, limit=lim, now_fn=lambda: now_ts, engine='rust')
            self.assertEqual(py_res, rs_res, f'limit={lim}')
            self.assertEqual(py_res['checks_deferred_24h'], {'total': 3, 'ticks': 1})
            self.assertEqual(py_res['events_deferred_24h'], 6)
            self.assertEqual(py_res['max_overdue_check'], 'c_valid')
            self.assertEqual(py_res['max_overdue_sec'], 50.0)
            self.assertEqual(len(py_res['recent_ticks']), min(2, lim))

    def test_must4_round2_checks_enabled_and_last_cols_fail_closed_parity(self):
        now_ts = 1_700_100_000.0
        valid_iso_60 = app._iso_utc(now_ts - 60.0)
        valid_iso_50 = app._iso_utc(now_ts - 50.0)
        valid_iso_40 = app._iso_utc(now_ts - 40.0)
        valid_iso_120 = app._iso_utc(now_ts - 120.0)

        # 1) Standard ensure_check_schema DB: invalid enabled & BLOB/int last_* columns
        db_normal = self.register_db(self.root / 'must4_r2_normal.sqlite3')
        app.ensure_check_schema(db_normal)
        with contextlib.closing(sqlite3.connect(db_normal)) as conn:
            with conn:
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_disabled, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 0, 0, 0, 1)",
                    (valid_iso_60, valid_iso_60),
                )
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_disabled, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 1, 0, 0, 2)",
                    (valid_iso_40, valid_iso_40),
                )
                # Valid enabled=1 check -> overdue = 60 - 10 = 50.0
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_valid_ok', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 0, ?, ?, ?, 'ok_silent')",
                    (valid_iso_50, valid_iso_60, valid_iso_50),
                )
                # Valid unrun check (NULL last_*) -> skipped cleanly
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_valid_unrun', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 1, ?, NULL, NULL, NULL)",
                    (valid_iso_50,),
                )
                # Valid disabled check -> ignored cleanly
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_disabled', 0, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 2, ?, ?, ?, 'ok_silent')",
                    (valid_iso_120, valid_iso_120, valid_iso_120),
                )
                # Out-of-domain / wrong-type enabled values
                for idx, bad_enabled in enumerate((2, -1, 'yes', b'\x01'), start=3):
                    conn.execute(
                        "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                        "VALUES (?, ?, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, ?, ?, ?, ?, 'ok_silent')",
                        (f'c_bad_en_{idx}', bad_enabled, idx, valid_iso_120, valid_iso_120, valid_iso_120),
                    )
                # BLOB / int in last_* columns (enabled=1, enabled=0, and mixed NULL)
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_blob_started', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 10, ?, ?, ?, 'ok_silent')",
                    (valid_iso_50, sqlite3.Binary(b'\xff'), valid_iso_50),
                )
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_blob_actual', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 11, ?, ?, ?, 'ok_silent')",
                    (valid_iso_50, valid_iso_120, sqlite3.Binary(b'\xff')),
                )
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_blob_outcome', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 12, ?, ?, ?, ?)",
                    (valid_iso_50, valid_iso_120, valid_iso_120, sqlite3.Binary(b'\xff')),
                )
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_blob_disabled', 0, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 13, ?, ?, ?, 'ok_silent')",
                    (valid_iso_50, sqlite3.Binary(b'\xff'), valid_iso_120),
                )
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_blob_partial_none', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 14, ?, ?, NULL, NULL)",
                    (valid_iso_50, sqlite3.Binary(b'\xff')),
                )
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, command, timeout, skill, env, fault_threshold, toml_order, updated_at, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_int_started', 1, 10, '[\"scripts/ok.sh\"]', 10, 's1', '{}', 3, 15, ?, 12345, ?, 'ok_silent')",
                    (valid_iso_50, valid_iso_120),
                )

        for lim in (20, 1):
            py_res = app.check_status_data(db_normal, limit=lim, now_fn=lambda: now_ts, engine='python')
            rs_res = app.check_status_data(db_normal, limit=lim, now_fn=lambda: now_ts, engine='rust')
            self.assertEqual(py_res, rs_res, f'db_normal limit={lim}')
            self.assertEqual(py_res['max_overdue_check'], 'c_valid_ok')
            self.assertEqual(py_res['max_overdue_sec'], 50.0)
            self.assertEqual(py_res['checks_deferred_24h'], {'total': 3, 'ticks': 2})
            self.assertEqual([t['wake_disabled'] for t in py_res['recent_ticks']], [0, 1] if lim == 20 else [1])

        # 2) Non-NOT-NULL / untyped checks table: enabled=NULL/1.0/'1'
        db_nullable = self.register_db(self.root / 'must4_r2_checks_nullable.sqlite3')
        with contextlib.closing(sqlite3.connect(db_nullable)) as conn:
            with conn:
                conn.execute(
                    "CREATE TABLE checks ("
                    "name TEXT PRIMARY KEY, enabled, interval REAL, "
                    "last_started, last_actual_started_at, last_outcome)"
                )
                conn.execute(
                    "INSERT INTO checks(name, enabled, interval, last_started, last_actual_started_at, last_outcome) "
                    "VALUES ('c_valid', 1, 10, ?, ?, 'ok_silent')",
                    (valid_iso_40, valid_iso_40),
                )
                for name, bad_en in (('c_en_null', None), ('c_en_float', 1.0), ('c_en_str1', '1')):
                    conn.execute(
                        "INSERT INTO checks(name, enabled, interval, last_started, last_actual_started_at, last_outcome) "
                        "VALUES (?, ?, 10, ?, ?, 'ok_silent')",
                        (name, bad_en, valid_iso_120, valid_iso_120),
                    )

        py_null = app.check_status_data(db_nullable, limit=20, now_fn=lambda: now_ts, engine='python')
        rs_null = app.check_status_data(db_nullable, limit=20, now_fn=lambda: now_ts, engine='rust')
        self.assertEqual(py_null, rs_null)
        self.assertEqual(py_null['max_overdue_check'], 'c_valid')
        self.assertEqual(py_null['max_overdue_sec'], 30.0)

    def test_must4_round2_wake_disabled_fail_closed_parity(self):
        now_ts = 1_700_100_000.0
        valid_iso_60 = app._iso_utc(now_ts - 60.0)
        valid_iso_50 = app._iso_utc(now_ts - 50.0)
        valid_iso_40 = app._iso_utc(now_ts - 40.0)

        # 1) Non-NOT-NULL / untyped check_ticks table: wake_disabled=None/1.0/2/-1/'yes'/blob
        db_nullable = self.register_db(self.root / 'must4_r2_ticks_nullable.sqlite3')
        with contextlib.closing(sqlite3.connect(db_nullable)) as conn:
            with conn:
                conn.execute(
                    "CREATE TABLE check_ticks ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT, finished_at TEXT, "
                    "status TEXT, wake_disabled, wake_failed INTEGER, unnotified_tasks INTEGER, checks_deferred INTEGER)"
                )
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_disabled, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 0, 0, 0, 2)",
                    (valid_iso_60, valid_iso_60),
                )
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_disabled, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 1, 0, 0, 4)",
                    (valid_iso_40, valid_iso_40),
                )
                for bad_wd, deferred in ((None, 99), (1.0, 88), (2, 77), (-1, 66), ('yes', 55), (sqlite3.Binary(b'\x01'), 44)):
                    conn.execute(
                        "INSERT INTO check_ticks(started_at, finished_at, status, wake_disabled, wake_failed, unnotified_tasks, checks_deferred) "
                        "VALUES (?, ?, 'ok', ?, 0, 0, ?)",
                        (valid_iso_50, valid_iso_50, bad_wd, deferred),
                    )

        py_null = app.check_status_data(db_nullable, limit=20, now_fn=lambda: now_ts, engine='python')
        rs_null = app.check_status_data(db_nullable, limit=20, now_fn=lambda: now_ts, engine='rust')
        self.assertEqual(py_null, rs_null)
        self.assertEqual(py_null['checks_deferred_24h'], {'total': 6, 'ticks': 2})
        self.assertEqual([t['wake_disabled'] for t in py_null['recent_ticks']], [0, 1])
        self.assertTrue(
            all(isinstance(t['wake_disabled'], int) and not isinstance(t['wake_disabled'], bool) for t in py_null['recent_ticks'])
        )

        # 2) Legacy check_ticks without wake_disabled column still defaults cleanly to 0
        db_legacy = self.register_db(self.root / 'must4_r2_legacy.sqlite3')
        with contextlib.closing(sqlite3.connect(db_legacy)) as conn:
            with conn:
                conn.execute(
                    "CREATE TABLE check_ticks ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT, "
                    "status TEXT NOT NULL, wake_failed INTEGER NOT NULL DEFAULT 0, "
                    "unnotified_tasks INTEGER NOT NULL DEFAULT 0, checks_deferred INTEGER)"
                )
                conn.execute(
                    "INSERT INTO check_ticks(started_at, finished_at, status, wake_failed, unnotified_tasks, checks_deferred) "
                    "VALUES (?, ?, 'ok', 0, 0, 2)",
                    (valid_iso_50, valid_iso_50),
                )
        py_leg = app.check_status_data(db_legacy, limit=20, now_fn=lambda: now_ts, engine='python')
        rs_leg = app.check_status_data(db_legacy, limit=20, now_fn=lambda: now_ts, engine='rust')
        self.assertEqual(py_leg, rs_leg)
        self.assertEqual([t['wake_disabled'] for t in py_leg['recent_ticks']], [0])


if __name__ == '__main__':
    unittest.main()
