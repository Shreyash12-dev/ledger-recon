"""Shared test configuration.

No test may reach a hosted model: every provider key named in config/agent.yaml
is blanked for every test, so a key in the developer's environment or ``.env``
(which never overrides a variable that is already set) cannot leak into a run.

Hypothesis profiles: ``dev`` (default) explores randomly; ``ci`` is derandomized
so a CI failure reproduces locally with ``HYPOTHESIS_PROFILE=ci``.
"""

import os
from pathlib import Path

import pytest
import yaml
from hypothesis import HealthCheck, settings

settings.register_profile("dev", max_examples=200)
settings.register_profile(
    "ci",
    max_examples=1000,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))

AGENT_CONFIG = Path(__file__).resolve().parents[1] / "config" / "agent.yaml"
KEY_VARIABLES = sorted(
    provider["api_key_env"]
    for provider in yaml.safe_load(AGENT_CONFIG.read_text(encoding="utf-8"))["providers"].values()
    if provider.get("api_key_env")
)


@pytest.fixture(autouse=True)
def no_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in KEY_VARIABLES:
        monkeypatch.setenv(variable, "")
