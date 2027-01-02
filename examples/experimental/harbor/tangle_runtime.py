"""Tangle SDK 0.2.1 helpers used by the Harbor environment.

``box.exec`` waits at most 600s. Longer or untimed commands go through
``box.process.spawn``. Filesystem calls are limited to ``/home/agent``;
paths outside that tree are staged there and copied with a shell command.
"""

from __future__ import annotations

import shlex
import uuid
from pathlib import PurePosixPath

EXEC_MAX_MS = 600_000
WORKSPACE = "/home/agent"
STAGE_DIR = "/home/agent/.miles-transfer"


def uses_spawn(timeout_ms: int | None) -> bool:
    """True when ``box.exec`` cannot wait for this command."""
    return timeout_ms is None or timeout_ms > EXEC_MAX_MS


def run_command(box, command: str, *, cwd: str | None, env: dict[str, str] | None, timeout_ms: int | None):
    """Run *command* and return ``(exit_code, stdout, stderr)``."""
    if uses_spawn(timeout_ms):
        return _spawn_wait(box, command, cwd=cwd, env=env, timeout_ms=timeout_ms)
    result = box.exec(command, cwd=cwd, env=env, timeout_ms=timeout_ms)
    return result.exit_code, result.stdout, result.stderr or ""


def _spawn_wait(box, command: str, *, cwd: str | None, env: dict[str, str] | None, timeout_ms: int | None):
    kwargs = {}
    if cwd:
        kwargs["cwd"] = cwd
    if env:
        kwargs["env"] = env
    if timeout_ms is not None:
        kwargs["timeout_ms"] = timeout_ms
    proc = box.process.spawn(command, **kwargs)
    stdout = []
    stderr = []
    for entry in proc.logs():
        if entry.type == "stdout" and entry.data:
            stdout.append(entry.data)
        elif entry.type == "stderr" and entry.data:
            stderr.append(entry.data)
    return proc.wait(), "".join(stdout), "".join(stderr)


def normalize_remote_path(path: str) -> str:
    """Absolute POSIX path. A relative path resolves under ``/home/agent``."""
    raw = path if path.startswith("/") else f"{WORKSPACE}/{path}"
    parts: list[str] = []
    for part in PurePosixPath(raw).parts:
        if part in ("/", ".", ""):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/" + "/".join(parts)


def fs_allows(path: str) -> bool:
    """True when a Tangle ``fs`` call may touch *path*."""
    normalized = normalize_remote_path(path)
    return normalized == WORKSPACE or normalized.startswith(WORKSPACE + "/")


def stage_path(suffix: str = "") -> str:
    return f"{STAGE_DIR}/{uuid.uuid4().hex}{suffix}"


def upload_bytes(box, target_path: str, data: bytes) -> None:
    """Write *data* to *target_path*, staging through ``/home/agent`` when needed."""
    target = normalize_remote_path(target_path)
    parent = str(PurePosixPath(target).parent)
    if fs_allows(target):
        if parent not in (".", "/"):
            box.fs.mkdir(parent, recursive=True)
        box.fs.upload_data(target, data)
        return
    box.fs.mkdir(STAGE_DIR, recursive=True)
    staged = stage_path()
    box.fs.upload_data(staged, data)
    command = (
        f"mkdir -p {shlex.quote(parent)} && "
        f"cp {shlex.quote(staged)} {shlex.quote(target)} && "
        f"rm -f {shlex.quote(staged)}"
    )
    exit_code, stdout, _stderr = run_command(box, command, cwd=None, env=None, timeout_ms=120_000)
    if exit_code != 0:
        raise RuntimeError(f"Tangle upload of {target!r} failed: {stdout}")


def download_bytes(box, source_path: str) -> bytes:
    """Read *source_path*, staging through ``/home/agent`` when needed."""
    source = normalize_remote_path(source_path)
    if fs_allows(source):
        data = box.fs.download(source)
        if not isinstance(data, (bytes, bytearray)):
            raise RuntimeError(f"Tangle download of {source!r} did not return bytes")
        return bytes(data)
    box.fs.mkdir(STAGE_DIR, recursive=True)
    staged = stage_path()
    command = f"cp {shlex.quote(source)} {shlex.quote(staged)}"
    exit_code, stdout, _stderr = run_command(box, command, cwd=None, env=None, timeout_ms=120_000)
    if exit_code != 0:
        raise RuntimeError(f"Tangle download of {source!r} failed: {stdout}")
    try:
        data = box.fs.download(staged)
        if not isinstance(data, (bytes, bytearray)):
            raise RuntimeError(f"Tangle download of {source!r} did not return bytes")
        return bytes(data)
    finally:
        run_command(box, f"rm -f {shlex.quote(staged)}", cwd=None, env=None, timeout_ms=30_000)


def ensure_dir(box, path: str) -> None:
    """Create *path*. Uses ``fs.mkdir`` under ``/home/agent``, else a shell mkdir."""
    target = normalize_remote_path(path)
    if fs_allows(target):
        box.fs.mkdir(target, recursive=True)
        return
    exit_code, stdout, _stderr = run_command(
        box, f"mkdir -p {shlex.quote(target)}", cwd=None, env=None, timeout_ms=30_000
    )
    if exit_code != 0:
        raise RuntimeError(f"Tangle mkdir of {target!r} failed: {stdout}")
