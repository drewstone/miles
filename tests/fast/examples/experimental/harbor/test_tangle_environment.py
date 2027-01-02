"""Offline checks of the Tangle Harbor environment helpers.

The environment class itself imports Harbor's BaseEnvironment. Helper tests
do not need Harbor; class tests skip when Harbor is not installed.
"""

from pathlib import Path

import pytest

pytest.importorskip("harbor")

import tangle_environment as tangle  # noqa: E402


def test_resolve_api_key_from_env(monkeypatch):
    monkeypatch.setenv("TANGLE_API_KEY", "sk-tan-env")
    assert tangle.resolve_api_key() == "sk-tan-env"


def test_api_base_url_default(monkeypatch):
    monkeypatch.delenv("TANGLE_BASE_URL", raising=False)
    monkeypatch.delenv("SANDBOX_BASE_URL", raising=False)
    assert tangle.api_base_url() == "https://sandbox.tangle.tools"


def test_trial_lifetime_outlasts_the_trial_cap(monkeypatch):
    monkeypatch.setenv("AGENT_TRIAL_TIMEOUT", "1200")
    assert tangle.trial_lifetime_s() == 1200 + 30 * 60


def test_dockerfile_only_tasks_are_rejected(tmp_path: Path):
    env = tangle.TangleEnvironment.__new__(tangle.TangleEnvironment)
    env.environment_dir = tmp_path
    env.task_env_config = type("Cfg", (), {"docker_image": None})()
    (tmp_path / "Dockerfile").write_text("FROM ubuntu:22.04\n")
    with pytest.raises(RuntimeError, match="IMAGE_BUILDS_DISABLED"):
        env._validate_definition()
