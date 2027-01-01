"""Offline unit tests for the Tangle-sandbox agent function (no network, no GPU)."""

from pathlib import Path

import openenv_tangle_agent_function as otaf
import pytest


def test_start_hook_creates_per_task_and_closes_by_deleting(monkeypatch):
    deleted = []
    created = {}

    def fake_create(task_dir, **kwargs):
        created.update(task_dir=task_dir, kwargs=kwargs)
        return "sandbox-handle", "https://sandbox-sbx-8000.tangle.sh"

    monkeypatch.setattr(otaf.tb2_sandbox_tangle, "create_task_sandbox", fake_create)
    monkeypatch.setattr(otaf.tb2_sandbox_tangle, "delete_sandbox", deleted.append)

    close_fn, url = otaf._start_sandbox("regex-chess", "/tasks")

    assert url == "https://sandbox-sbx-8000.tangle.sh"
    assert created["task_dir"] == Path("/tasks/regex-chess")
    assert created["kwargs"] == {}
    close_fn()
    assert deleted == ["sandbox-handle"]


def test_is_throttle_error_classification():
    assert otaf._is_throttle_error(Exception("HTTP 429"))
    assert otaf._is_throttle_error(Exception("capacity exhausted"))
    assert not otaf._is_throttle_error(RuntimeError("image pull failed"))


def test_is_throttle_error_typed_sdk_class(monkeypatch):
    sdk = pytest.importorskip("tangle_sandbox")

    err = sdk.SandboxError("slow down", code="CAPACITY_EXHAUSTED", status=503)
    err.retryable = True
    assert otaf._is_throttle_error(err)
