"""Harbor environment that runs a trial in a Tangle sandbox.

Harbor's ``EnvironmentType`` (harbor-miles-v0.20.0) has no ``tangle`` member.
Harbor does accept a custom environment through ``EnvironmentConfig.import_path``
(``module:ClassName``). This class is that environment: ``HARBOR_ENV_TYPE=tangle``
selects it from ``harbor_agent_function``.

Supported task definitions: a prebuilt ``docker_image`` in ``task.toml``.
Dockerfile builds are not implemented here: Tangle documents ``POST /v1/images``
as disabled (``IMAGE_BUILDS_DISABLED``), and the Python image builder's
``build()`` has no documented success path against the hosted API.

Create uses ``POST /v1/sandboxes`` through the SDK's ``fetch`` so the
documented ``privilege`` field can be sent. ``tangle_sandbox`` 0.2.1
``CreateSandboxOptions`` has no ``privilege`` field.

Harbor is imported at module load: Harbor's factory requires a
``BaseEnvironment`` subclass.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import tarfile
import tempfile
import uuid
from pathlib import Path

from harbor.environments.base import BaseEnvironment, ExecResult

from miles.rollout.agentic.credentials import resolve_provider_api_key

_DEFAULT_API_KEY_FILE = "~/.config/tangle/api_key"
_DEFAULT_BASE_URL = "https://sandbox.tangle.tools"
_PRIVILEGE = "root"
_RUNTIME = "docker"
_DELETE_AFTER_STOPPED_S = 600


def resolve_api_key() -> str:
    return resolve_provider_api_key("TANGLE_API_KEY", "TANGLE_API_KEY_FILE", _DEFAULT_API_KEY_FILE)


def api_base_url() -> str:
    return os.getenv("TANGLE_BASE_URL", "").strip() or os.getenv("SANDBOX_BASE_URL", "").strip() or _DEFAULT_BASE_URL


def trial_lifetime_s() -> int:
    # AGENT_TRIAL_TIMEOUT is the wall-clock cap harbor_agent_function puts on
    # one trial. Lifetime is a hard ceiling, so sit 30 minutes past it.
    return int(os.environ.get("AGENT_TRIAL_TIMEOUT", "7200")) + 30 * 60


def raise_for_fetch(response, action: str):
    if response.is_success:
        return response
    detail = response.text
    try:
        payload = response.json()
        detail = payload.get("message") or payload.get("code") or detail
    except Exception:
        pass
    raise RuntimeError(f"Tangle {action} failed ({response.status_code}): {detail}")


class TangleEnvironment(BaseEnvironment):
    """Harbor BaseEnvironment for Tangle. Instantiated by Harbor via import_path."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._client = None
        self._sandbox = None

    @staticmethod
    def type() -> str:
        return "tangle"

    def _validate_definition(self):
        if self.task_env_config.docker_image:
            return
        dockerfile = self.environment_dir / "Dockerfile"
        if dockerfile.is_file():
            raise RuntimeError(
                "Tangle Harbor environment currently starts from task.toml "
                "environment.docker_image. Building from a Dockerfile needs a "
                "working image-build API; Tangle documents POST /v1/images as "
                "IMAGE_BUILDS_DISABLED. TODO: add Dockerfile builds when that "
                "route is offered."
            )
        raise FileNotFoundError(f"{self.environment_dir}: Tangle needs environment.docker_image in task.toml")

    def _make_client(self):
        from tangle_sandbox import Sandbox

        return Sandbox(api_key=resolve_api_key(), base_url=api_base_url())

    def create_body(self) -> dict:
        lifetime = trial_lifetime_s()
        resources = {}
        cpus = self._override_cpus or getattr(self.task_env_config, "cpus", None)
        memory = self._override_memory_mb or getattr(self.task_env_config, "memory_mb", None)
        storage = self._override_storage_mb or getattr(self.task_env_config, "storage_mb", None)
        if cpus:
            resources["cpuCores"] = int(cpus)
        if memory:
            resources["memoryMB"] = int(memory)
        if storage:
            resources["diskGB"] = max(1, int(storage) // 1024)
        body = {
            "name": self.session_id[:256],
            "environment": self.task_env_config.docker_image,
            "runtime": _RUNTIME,
            "agent": False,
            "privilege": _PRIVILEGE,
            "metadata": {
                "harbor-session": self.session_id,
                "harbor-environment": self.environment_name,
            },
            "maxLifetimeSeconds": lifetime,
            "idleTimeoutSeconds": lifetime,
            "deleteAfterStoppedSeconds": _DELETE_AFTER_STOPPED_S,
            "egressPolicy": {"mode": "open"},
        }
        if resources:
            body["resources"] = resources
        if self._persistent_env:
            body["env"] = dict(self._persistent_env)
        return body

    async def start(self, force_build: bool) -> None:
        from tangle_sandbox import SandboxStatus, WaitForOptions

        del force_build  # prebuilt docker_image only; nothing to rebuild
        self._client = await asyncio.to_thread(self._make_client)
        body = self.create_body()
        key = str(uuid.uuid4())

        def _create():
            response = self._client.fetch(
                "POST",
                "/v1/sandboxes",
                json=body,
                headers={"Idempotency-Key": key},
            )
            raise_for_fetch(response, "create")
            sandbox_id = response.json()["id"]
            box = self._client.get(sandbox_id)
            if box is None:
                raise RuntimeError(f"Tangle create returned id {sandbox_id!r} but GET found no sandbox")
            box.wait_for(SandboxStatus.RUNNING, WaitForOptions(timeout_ms=180_000))
            return box

        self._sandbox = await asyncio.to_thread(_create)
        await self._upload_environment_dir_after_start()

    async def stop(self, delete: bool):
        sandbox = self._sandbox
        client = self._client
        self._sandbox = None
        try:
            if sandbox is not None:
                if delete:
                    await asyncio.to_thread(sandbox.delete)
                else:
                    await asyncio.to_thread(sandbox.stop)
        finally:
            if client is not None:
                await asyncio.to_thread(client.close)
            self._client = None

    def _require_sandbox(self):
        if self._sandbox is None:
            raise RuntimeError("Tangle sandbox is not started")
        return self._sandbox

    def _wrap_user(self, command: str, user: str | int | None) -> str:
        resolved = user if user is not None else self.default_user
        if resolved is None or resolved in ("root", 0, "0"):
            return command
        return f"runuser -u {shlex.quote(str(resolved))} -- bash -lc {shlex.quote(command)}"

    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        box = self._require_sandbox()
        merged = self._merge_env(env)
        timeout_ms = None if timeout_sec is None else int(timeout_sec * 1000)
        wrapped = self._wrap_user(command, user)
        effective_cwd = cwd or self.task_env_config.workdir

        def _run():
            return box.exec(wrapped, cwd=effective_cwd, env=merged or None, timeout_ms=timeout_ms)

        result = await asyncio.to_thread(_run)
        # SDK merges stderr into stdout and leaves stderr empty.
        return ExecResult(stdout=result.stdout, stderr=result.stderr or None, return_code=result.exit_code)

    async def upload_file(self, source_path: Path | str, target_path: str):
        box = self._require_sandbox()
        data = Path(source_path).read_bytes()
        parent = str(Path(target_path).parent)
        if parent not in (".", "/"):
            await asyncio.to_thread(box.fs.mkdir, parent, recursive=True)
        await asyncio.to_thread(box.fs.upload_data, target_path, data)

    async def upload_dir(self, source_dir: Path | str, target_dir: str):
        box = self._require_sandbox()
        source = Path(source_dir)
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "upload.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                tar.add(source, arcname=".")
            remote = f"/tmp/harbor-upload-{uuid.uuid4().hex}.tar.gz"
            await asyncio.to_thread(box.fs.mkdir, target_dir, recursive=True)
            await asyncio.to_thread(box.fs.upload_data, remote, archive.read_bytes())
            result = await self.exec(
                f"tar xzf {shlex.quote(remote)} -C {shlex.quote(target_dir)} && rm -f {shlex.quote(remote)}",
                timeout_sec=120,
                user="root",
            )
            if result.return_code != 0:
                raise RuntimeError(f"Tangle upload_dir failed: {result.stdout}")

    async def download_file(self, source_path: str, target_path: Path | str):
        box = self._require_sandbox()
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = await asyncio.to_thread(box.fs.download, source_path)
        if not isinstance(data, (bytes, bytearray)):
            raise RuntimeError(f"Tangle download of {source_path!r} did not return bytes")
        target.write_bytes(data)

    async def download_dir(self, source_dir: str, target_dir: Path | str):
        remote = f"/tmp/harbor-download-{uuid.uuid4().hex}.tar.gz"
        result = await self.exec(
            f"tar czf {shlex.quote(remote)} -C {shlex.quote(source_dir)} .",
            timeout_sec=120,
            user="root",
        )
        if result.return_code != 0:
            raise RuntimeError(f"Tangle download_dir failed: {result.stdout}")
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            local_tar = Path(tmp) / "download.tar.gz"
            await self.download_file(remote, local_tar)
            with tarfile.open(local_tar, "r:gz") as tar:
                tar.extractall(path=target, filter="data")
        await self.exec(f"rm -f {shlex.quote(remote)}", timeout_sec=30, user="root")
