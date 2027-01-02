"""Tangle-sandbox variant of the OpenEnv tbench2 agent function.

A drop-in alternative to ``openenv_agent_function.run`` for
``--custom-agent-function-path``: instead of sharing one env server
(OPENENV_ENV_URL), every episode gets its OWN Tangle cloud sandbox — started
from the task's OFFICIAL image, with the env-server recipe applied after
create, deleted when the episode ends.

The agent loop and training wrapper live in ``openenv_agent_function``
(sibling module) and are reused unchanged; this module only supplies its own
``run_episode``. The image recipe lives in ``tb2_sandbox_recipe`` and its
Tangle materialization in ``tb2_sandbox_tangle``.

Env vars (the agent-loop ones in ``openenv_agent_function`` apply too):
  OPENENV_TB2_TASKS_DIR        path to a terminal-bench-2 checkout
  TANGLE_API_KEY               the Tangle API key
  TANGLE_API_KEY_FILE          fallback key file (default ~/.config/tangle/api_key)
  TANGLE_BASE_URL / SANDBOX_BASE_URL
                     Sandbox API host (default https://sandbox.tangle.tools)
  OPENENV_TANGLE_CREATE_CONCURRENCY  max in-flight sandbox creates (default 4)
  OPENENV_TANGLE_CREATE_MAX_RETRIES  how many throttled creates to retry (default 8)

Everything describing ONE sandbox is documented and read in
``tb2_sandbox_tangle``.
"""

import logging
from pathlib import Path
from typing import Any

import openenv_sandbox_common as common
import tb2_sandbox_tangle

logger = logging.getLogger(__name__)


def _is_throttle_error(exc: BaseException) -> bool:
    """True when a sandbox create failed only because Tangle would not seat it yet."""
    try:
        from tangle_sandbox import SandboxError

        if isinstance(exc, SandboxError) and (exc.retryable or exc.status == 429):
            return True
        code = getattr(exc, "code", None)
        if code in {"CAPACITY_EXHAUSTED", "QUOTA_EXCEEDED", "RATE_LIMITED"}:
            return True
    except ImportError:  # pragma: no cover - only without the tangle SDK
        pass
    return common.throttle_text(exc, "capacity", "quota")


def _start_sandbox(task_id: str, tasks_dir: str) -> tuple[Any, str]:
    sandbox, url = tb2_sandbox_tangle.create_task_sandbox(Path(tasks_dir) / task_id)
    return (lambda: tb2_sandbox_tangle.delete_sandbox(sandbox)), url


BACKEND = common.SandboxBackend(
    provider="Tangle",
    start_sandbox=_start_sandbox,
    is_throttle=_is_throttle_error,
    logger=logger,
    **common.backend_knobs("TANGLE"),
)

run_episode = BACKEND.run_episode
run = BACKEND.run
