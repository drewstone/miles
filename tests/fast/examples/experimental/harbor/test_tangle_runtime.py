"""Offline checks of the Tangle 0.2.1 Harbor helpers. No Harbor import."""

from types import SimpleNamespace

import pytest
import tangle_runtime as runtime


def test_uses_spawn_for_untimed_and_over_600s():
    assert runtime.uses_spawn(None)
    assert runtime.uses_spawn(600_001)
    assert not runtime.uses_spawn(600_000)
    assert not runtime.uses_spawn(120_000)


def test_fs_allows_only_home_agent():
    assert runtime.fs_allows("/home/agent")
    assert runtime.fs_allows("/home/agent/notes.txt")
    assert runtime.fs_allows("notes.txt")
    assert not runtime.fs_allows("/tmp/harbor.tar.gz")
    assert not runtime.fs_allows("/tests/test.sh")
    assert not runtime.fs_allows("/home/agent/../etc/passwd")


def test_run_command_execs_short_timeouts():
    seen = {}

    class _Box:
        def exec(self, command, cwd=None, env=None, timeout_ms=None):
            seen.update(command=command, cwd=cwd, env=env, timeout_ms=timeout_ms)
            return SimpleNamespace(exit_code=0, stdout="ok", stderr="")

        @property
        def process(self):
            raise AssertionError("short commands stay on box.exec")

    exit_code, stdout, stderr = runtime.run_command(_Box(), "pwd", cwd="/app", env={"A": "1"}, timeout_ms=120_000)
    assert (exit_code, stdout, stderr) == (0, "ok", "")
    assert seen["timeout_ms"] == 120_000


def test_run_command_spawns_untimed():
    spawned = []

    class _Proc:
        def logs(self):
            yield SimpleNamespace(type="stdout", data="done")
            yield SimpleNamespace(type="stderr", data="")

        def wait(self):
            return 0

    class _Process:
        def spawn(self, command, cwd=None, env=None, timeout_ms=None):
            spawned.append((command, cwd, env, timeout_ms))
            return _Proc()

    class _Box:
        process = _Process()

        def exec(self, *args, **kwargs):
            raise AssertionError("untimed commands use process.spawn")

    exit_code, stdout, stderr = runtime.run_command(_Box(), "make test", cwd="/app", env=None, timeout_ms=None)
    assert (exit_code, stdout, stderr) == (0, "done", "")
    assert spawned == [("make test", "/app", None, None)]


def test_upload_bytes_stages_paths_outside_home_agent():
    uploaded = []
    commands = []

    class _Fs:
        def mkdir(self, path, recursive=False):
            uploaded.append(("mkdir", path, recursive))

        def upload_data(self, path, data):
            uploaded.append(("upload", path, data))

    class _Box:
        fs = _Fs()

        def exec(self, command, cwd=None, env=None, timeout_ms=None):
            commands.append(command)
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

    runtime.upload_bytes(_Box(), "/tests/secret.txt", b"abc")
    assert uploaded[0] == ("mkdir", runtime.STAGE_DIR, True)
    assert uploaded[1][0] == "upload"
    assert uploaded[1][1].startswith(runtime.STAGE_DIR + "/")
    assert uploaded[1][2] == b"abc"
    assert commands and "cp " in commands[0] and "/tests/secret.txt" in commands[0]


def test_download_bytes_reads_home_agent_directly():
    class _Fs:
        def download(self, path):
            assert path == "/home/agent/out.txt"
            return b"hello"

    class _Box:
        fs = _Fs()

        def exec(self, *args, **kwargs):
            raise AssertionError("workspace downloads stay on fs")

    assert runtime.download_bytes(_Box(), "/home/agent/out.txt") == b"hello"


def test_ensure_dir_uses_shell_outside_home_agent():
    commands = []

    class _Box:
        @property
        def fs(self):
            raise AssertionError("paths outside /home/agent cannot use fs.mkdir")

        def exec(self, command, cwd=None, env=None, timeout_ms=None):
            commands.append(command)
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

    runtime.ensure_dir(_Box(), "/app")
    assert commands == ["mkdir -p /app"]


def test_upload_bytes_raises_when_copy_fails():
    class _Fs:
        def mkdir(self, path, recursive=False):
            return None

        def upload_data(self, path, data):
            return None

    class _Box:
        fs = _Fs()

        def exec(self, command, cwd=None, env=None, timeout_ms=None):
            return SimpleNamespace(exit_code=1, stdout="permission denied", stderr="")

    with pytest.raises(RuntimeError, match="permission denied"):
        runtime.upload_bytes(_Box(), "/root/x", b"x")
