"""Tangle materialization of the per-task Terminal-Bench-2 sandbox recipe.

The recipe itself — the shell layers that turn a task's official image into a
combined task+env-server image — lives in ``tb2_sandbox_recipe`` (sibling
module) and is provider-agnostic. This module is everything Tangle-specific
about turning that recipe into a running cloud sandbox on
`Tangle Sandbox <https://docs.tangle.tools/sandbox/overview>`_:

  ``create_task_sandbox(...)``  start a sandbox from the task's official
      container image (``POST /v1/sandboxes`` with ``environment`` set to
      that image), exec the recipe layers, start the env server, publish
      port 8000 with a preview link, wait for /health, return
      ``(sandbox, base_url)``. The Python SDK's ``create()`` does not send
      the REST ``privilege`` field, so this create goes through
      ``client.fetch`` and then ``client.get`` / ``wait_for``. Commands in
      a TB2 task image need root (apt-get); the create asks for
      ``privilege: "root"``.

Lifetime: Tangle's ``maxLifetimeSeconds`` is a hard ceiling that activity
does not extend, so it must outlast one episode. ``idleTimeoutSeconds`` is
set to the same value so a live episode is not stopped for looking idle
while the OpenEnv client talks through the preview link. A dead caller
stops producing activity and the idle timer (or the lifetime) stops the
sandbox; ``deleteAfterStoppedSeconds`` then deletes it.

There is no bake step: each create starts from the official image and
re-runs the recipe layers. Tangle documents ``POST /v1/images`` as
disabled (``IMAGE_BUILDS_DISABLED``), so this module does not call the
SDK image builder.

All tangle_sandbox imports are lazy (in-function), mirroring the sibling
provider modules: offline unit tests and non-sandbox launches must not
require the SDK.
"""

import os
import shlex
import threading
import uuid
from pathlib import Path

from tb2_sandbox_recipe import (
    COMMAND_TIMEOUT_S,
    resolve_docker_image,
    sandbox_labels,
    server_cmd,
    server_layer_commands,
    task_env_resources,
    wait_server_ready,
)
from miles.rollout.agentic.credentials import resolve_provider_api_key

# Every knob describing ONE Tangle sandbox lives here, next to the create
# that uses it; the backend module keeps only the fan-out knobs. Read at
# import: a rollout worker is a fresh process per run.
_READY_TIMEOUT_S = float(os.getenv("OPENENV_TANGLE_READY_TIMEOUT_S", "300"))
# Hard ceiling. Default sits past OPENENV_MAX_ROLLOUT_TIME_SECONDS (3600)
# plus the same 30 minutes of slack the E2B backend uses.
_SANDBOX_TTL_S = int(os.getenv("OPENENV_TANGLE_SANDBOX_TTL_S", "5400"))
_DELETE_AFTER_STOPPED_S = int(os.getenv("OPENENV_TANGLE_DELETE_AFTER_STOPPED_S", "600"))
# Recipe layers (apt, uv) can outlast the Python exec connection. 0.2.1
# documents that box.exec waits at most 600s; longer work uses process.spawn.
_EXEC_MAX_MS = 600_000
_LAYER_TIMEOUT_MS = int(os.getenv("OPENENV_TANGLE_LAYER_TIMEOUT_MS", "1800000"))
_CREATE_TIMEOUT_MS = int(os.getenv("OPENENV_TANGLE_CREATE_TIMEOUT_MS", "180000"))

_DEFAULT_API_KEY_FILE = "~/.config/tangle/api_key"
_DEFAULT_BASE_URL = "https://sandbox.tangle.tools"
_ENV_SERVER_PORT = 8000
# REST create field. Documented on POST /v1/sandboxes; absent from
# tangle_sandbox.CreateSandboxOptions in 0.2.1.
_PRIVILEGE = "root"
_RUNTIME = "docker"


def resolve_api_key() -> str:
    """The Tangle API key: TANGLE_API_KEY, else the key file."""
    return resolve_provider_api_key("TANGLE_API_KEY", "TANGLE_API_KEY_FILE", _DEFAULT_API_KEY_FILE)


def base_url() -> str:
    """Sandbox API host: TANGLE_BASE_URL, else SANDBOX_BASE_URL, else production."""
    return os.getenv("TANGLE_BASE_URL", "").strip() or os.getenv("SANDBOX_BASE_URL", "").strip() or _DEFAULT_BASE_URL


_client_lock = threading.Lock()
_client = None


def make_client():
    """The process's Tangle client. Built once: the SDK owns a connection pool."""
    global _client
    with _client_lock:
        if _client is None:
            from tangle_sandbox import Sandbox

            _client = Sandbox(api_key=resolve_api_key(), base_url=base_url(), timeout_ms=_CREATE_TIMEOUT_MS)
        return _client


def task_resources(task_dir: Path):
    from tangle_sandbox import SandboxResources

    cpus, memory_mb, storage_mb = task_env_resources(task_dir)
    return SandboxResources(cpu_cores=cpus, memory_mb=memory_mb, disk_gb=max(1, storage_mb // 1024))


def _create_body(task_dir: Path, docker_image: str | None = None) -> dict:
    resources = task_resources(task_dir)
    body = {
        "name": f"tb2-{task_dir.name}",
        "environment": resolve_docker_image(task_dir, docker_image),
        "runtime": _RUNTIME,
        "agent": False,
        "privilege": _PRIVILEGE,
        "resources": {
            "cpuCores": resources.cpu_cores,
            "memoryMB": resources.memory_mb,
            "diskGB": resources.disk_gb,
        },
        "metadata": sandbox_labels(task_dir),
        "maxLifetimeSeconds": _SANDBOX_TTL_S,
        "idleTimeoutSeconds": _SANDBOX_TTL_S,
        "deleteAfterStoppedSeconds": _DELETE_AFTER_STOPPED_S,
        "egressPolicy": {"mode": "open"},
    }
    return body


def _raise_for_fetch(response, action: str):
    if response.is_success:
        return response
    detail = response.text
    try:
        payload = response.json()
        detail = payload.get("message") or payload.get("code") or detail
    except Exception:
        pass
    raise RuntimeError(f"Tangle {action} failed ({response.status_code}): {detail}")


def create_sandbox(client, body: dict, *, ready_timeout_s: float = _READY_TIMEOUT_S):
    """Create one sandbox through POST /v1/sandboxes and wait until it runs.

    Uses ``client.fetch`` so the documented ``privilege`` field can be sent.
    ``Sandbox.create()`` in tangle-sandbox 0.2.1 does not accept that field.
    """
    from tangle_sandbox import SandboxStatus, WaitForOptions

    key = str(uuid.uuid4())
    response = client.fetch(
        "POST",
        "/v1/sandboxes",
        json=body,
        headers={"Idempotency-Key": key},
        timeout=_CREATE_TIMEOUT_MS / 1000.0,
    )
    _raise_for_fetch(response, "create")
    sandbox_id = response.json()["id"]
    box = client.get(sandbox_id)
    if box is None:
        raise RuntimeError(f"Tangle create returned id {sandbox_id!r} but GET found no sandbox")
    box.wait_for(SandboxStatus.RUNNING, WaitForOptions(timeout_ms=int(ready_timeout_s * 1000)))
    return box


def _spawn_wait(box, command: str, *, timeout_ms: int | None) -> tuple[int, str]:
    """Run *command* as a background process and collect its output.

    ``box.process.spawn`` is the 0.2.1 path for commands that outlast the
    600s ``box.exec`` connection, and for commands with no timeout.
    """
    kwargs = {}
    if timeout_ms is not None:
        kwargs["timeout_ms"] = timeout_ms
    proc = box.process.spawn(command, **kwargs)
    chunks = []
    for entry in proc.logs():
        if entry.type in ("stdout", "stderr") and entry.data:
            chunks.append(entry.data)
    return proc.wait(), "".join(chunks)


def _exec_checked(box, command: str, *, timeout_ms: int | None) -> str:
    if timeout_ms is None or timeout_ms > _EXEC_MAX_MS:
        exit_code, stdout = _spawn_wait(box, command, timeout_ms=timeout_ms)
    else:
        result = box.exec(command, timeout_ms=timeout_ms)
        exit_code, stdout = result.exit_code, result.stdout
    if exit_code != 0:
        raise RuntimeError(f"Tangle exec failed ({exit_code}): {stdout}")
    return stdout


def preview_url(box, port: int = _ENV_SERVER_PORT, *, ready_timeout_s: float = _READY_TIMEOUT_S) -> str:
    """Public HTTPS URL for *port*. Documented SDK: preview_links.create / wait_until_ready."""
    link = box.preview_links.create(port)
    ready = box.preview_links.wait_until_ready(link.preview_id, timeout_ms=int(ready_timeout_s * 1000))
    return ready.url


def create_task_sandbox(
    task_dir: Path,
    *,
    command_timeout_s: int = COMMAND_TIMEOUT_S,
    ready_timeout_s: float = _READY_TIMEOUT_S,
    client=None,
):
    """Create ONE per-episode sandbox for *task_dir*.

    Returns ``(sandbox, base_url)``. Caller must ``sandbox.delete()`` when
    the episode ends.
    """
    task_dir = Path(task_dir)
    client = client or make_client()
    box = create_sandbox(client, _create_body(task_dir), ready_timeout_s=ready_timeout_s)
    try:
        for command in server_layer_commands(task_dir):
            _exec_checked(box, command, timeout_ms=_LAYER_TIMEOUT_MS)
        cmd = server_cmd(command_timeout_s, default_task_id=task_dir.name)
        box.process.spawn(
            f"nohup bash -c {shlex.quote(cmd)} > /tmp/openenv-server.log 2>&1 &",
        )
        url = preview_url(box, ready_timeout_s=ready_timeout_s)
        wait_server_ready(url, timeout_s=ready_timeout_s)
        return box, url
    except Exception:
        try:
            box.delete()
        except Exception:
            pass  # cleanup must not mask the real failure; lifetime/idle timers reclaim it
        raise


def delete_sandbox(sandbox) -> None:
    sandbox.delete()
