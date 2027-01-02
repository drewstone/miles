"""Tests for the Tangle sandbox half: key supply, create body, client reuse.

Runs on every PR (stage-a-cpu, by the tests/fast/ convention); locally:

    pytest tests/fast/examples/experimental/openenv -q
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import tb2_sandbox_tangle as sandbox


def _task_dir(tmp_path: Path) -> Path:
    task = tmp_path / "fix-git"
    task.mkdir()
    (task / "task.toml").write_text(
        '[environment]\ndocker_image = "alexgshaw/fix-git:latest"\ncpus = 1\nmemory_mb = 2048\nstorage_mb = 10240\n'
    )
    return task


def test_resolve_api_key_env_value_wins(monkeypatch, tmp_path: Path):
    key_file = tmp_path / "api_key"
    key_file.write_text("sk-tan-from-file\n")
    monkeypatch.setenv("TANGLE_API_KEY", "sk-tan-from-env")
    monkeypatch.setenv("TANGLE_API_KEY_FILE", str(key_file))
    assert sandbox.resolve_api_key() == "sk-tan-from-env"


def test_resolve_api_key_falls_back_to_file(monkeypatch, tmp_path: Path):
    key_file = tmp_path / "api_key"
    key_file.write_text("sk-tan-from-file\n")
    monkeypatch.delenv("TANGLE_API_KEY", raising=False)
    monkeypatch.setenv("TANGLE_API_KEY_FILE", str(key_file))
    assert sandbox.resolve_api_key() == "sk-tan-from-file"


def test_base_url_prefers_tangle_base_url(monkeypatch):
    monkeypatch.setenv("TANGLE_BASE_URL", "https://sandbox.example.test")
    monkeypatch.setenv("SANDBOX_BASE_URL", "https://other.example.test")
    assert sandbox.base_url() == "https://sandbox.example.test"


def test_make_client_reuses_one_client(monkeypatch):
    monkeypatch.setattr(sandbox, "_client", None)
    monkeypatch.setenv("TANGLE_API_KEY", "sk-tan-test")
    built = []

    class _Sandbox:
        def __init__(self, **kwargs):
            built.append(kwargs)

    fake = type(sys)("tangle_sandbox")
    fake.Sandbox = _Sandbox
    monkeypatch.setitem(sys.modules, "tangle_sandbox", fake)

    clients = [sandbox.make_client() for _ in range(3)]
    assert len(built) == 1
    assert all(c is clients[0] for c in clients)
    assert built[0]["api_key"] == "sk-tan-test"
    assert built[0]["base_url"] == "https://sandbox.tangle.tools"


def test_create_body_uses_documented_rest_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sandbox,
        "task_resources",
        lambda task_dir: SimpleNamespace(cpu_cores=1, memory_mb=2048, disk_gb=10),
    )
    body = sandbox._create_body(_task_dir(tmp_path))
    assert body["environment"] == "alexgshaw/fix-git:latest"
    assert body["runtime"] == "docker"
    assert body["agent"] is False
    assert body["privilege"] == "root"
    assert body["resources"] == {"cpuCores": 1, "memoryMB": 2048, "diskGB": 10}
    assert body["metadata"]["openenv-tbench2-task"] == "fix-git"
    assert body["maxLifetimeSeconds"] == sandbox._SANDBOX_TTL_S
    assert body["idleTimeoutSeconds"] == sandbox._SANDBOX_TTL_S
    assert body["egressPolicy"] == {"mode": "open"}


def test_create_sandbox_posts_privilege_and_waits(monkeypatch):
    waited = {}

    class _Status:
        RUNNING = "running"

    class _Wait:
        def __init__(self, timeout_ms):
            self.timeout_ms = timeout_ms

    class _Box:
        def wait_for(self, status, options):
            waited["status"] = status
            waited["timeout_ms"] = options.timeout_ms

    class _Response:
        is_success = True
        status_code = 201
        text = ""

        def json(self):
            return {"id": "sbx_1", "status": "running"}

    class _Client:
        def fetch(self, method, path, json=None, headers=None, timeout=None):
            self.seen = dict(method=method, path=path, json=json, headers=headers)
            return _Response()

        def get(self, sandbox_id):
            assert sandbox_id == "sbx_1"
            return _Box()

    fake = type(sys)("tangle_sandbox")
    fake.SandboxStatus = _Status
    fake.WaitForOptions = _Wait
    monkeypatch.setitem(sys.modules, "tangle_sandbox", fake)

    client = _Client()
    box = sandbox.create_sandbox(client, {"privilege": "root", "agent": False})
    assert isinstance(box, _Box)
    assert client.seen["method"] == "POST"
    assert client.seen["path"] == "/v1/sandboxes"
    assert client.seen["json"]["privilege"] == "root"
    assert "Idempotency-Key" in client.seen["headers"]
    assert waited["status"] == "running"


def test_create_task_sandbox_runs_recipe_then_preview(monkeypatch, tmp_path):
    task = _task_dir(tmp_path)
    spawned = []
    deleted = []

    class _Box:
        def process(self):
            raise AssertionError("use .process attribute")

        def delete(self):
            deleted.append(True)

    box = _Box()
    box.process = SimpleNamespace(spawn=lambda cmd: spawned.append(cmd))

    monkeypatch.setattr(sandbox, "create_sandbox", lambda client, body, ready_timeout_s=300: box)
    monkeypatch.setattr(sandbox, "server_layer_commands", lambda task_dir: ["echo layer"])
    monkeypatch.setattr(sandbox, "_exec_checked", lambda box, command, timeout_ms: "ok")
    monkeypatch.setattr(sandbox, "preview_url", lambda box, ready_timeout_s=300: "https://sandbox-sbx-8000.tangle.sh")
    monkeypatch.setattr(sandbox, "wait_server_ready", lambda url, timeout_s=300: None)
    monkeypatch.setattr(sandbox, "make_client", lambda: object())

    got, url = sandbox.create_task_sandbox(task)
    assert got is box
    assert url == "https://sandbox-sbx-8000.tangle.sh"
    assert spawned and "openenv-server.log" in spawned[0]
    assert deleted == []


def test_exec_checked_uses_exec_within_600s():
    calls = []

    class _Box:
        def exec(self, command, timeout_ms=None):
            calls.append(("exec", command, timeout_ms))
            return SimpleNamespace(exit_code=0, stdout="ok")

        @property
        def process(self):
            raise AssertionError("short commands stay on box.exec")

    assert sandbox._exec_checked(_Box(), "echo hi", timeout_ms=120_000) == "ok"
    assert calls == [("exec", "echo hi", 120_000)]


def test_exec_checked_spawns_long_and_untimed_commands():
    spawned = []

    class _Proc:
        def logs(self):
            yield SimpleNamespace(type="stdout", data="layer-out")

        def wait(self):
            return 0

    class _Process:
        def spawn(self, command, timeout_ms=None):
            spawned.append((command, timeout_ms))
            return _Proc()

    class _Box:
        process = _Process()

        def exec(self, *args, **kwargs):
            raise AssertionError("long or untimed commands use process.spawn")

    box = _Box()
    assert sandbox._exec_checked(box, "apt-get update", timeout_ms=1_800_000) == "layer-out"
    assert sandbox._exec_checked(box, "sleep 1", timeout_ms=None) == "layer-out"
    assert spawned == [("apt-get update", 1_800_000), ("sleep 1", None)]


def test_create_task_sandbox_deletes_on_failure(monkeypatch, tmp_path):
    task = _task_dir(tmp_path)
    deleted = []

    class _Box:
        def delete(self):
            deleted.append(True)

    monkeypatch.setattr(sandbox, "create_sandbox", lambda *a, **k: _Box())
    monkeypatch.setattr(sandbox, "server_layer_commands", lambda task_dir: ["false"])
    monkeypatch.setattr(sandbox, "_exec_checked", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("layer failed")))
    monkeypatch.setattr(sandbox, "make_client", lambda: object())

    with pytest.raises(RuntimeError, match="layer failed"):
        sandbox.create_task_sandbox(task)
    assert deleted == [True]
