"""Scripted-caller conversations against the real LLM, in AgentSession text mode.

Every test needs ANTHROPIC_API_KEY and is skipped without it. Each golden scenario
(evals/scenarios.py) is executed and scored by the eval runner (evals/runner.py):
the real DavidAgent, an in-memory SqliteClaimStore with the seed policies and a
fixed today. They are non-deterministic by nature: the checks target tools and
stored state, not exact wording. The release gate is `python -m evals.run_evals`.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from evals.runner import run_scenario
from evals.scenarios import SCENARIOS, Scenario
from insurenow.config import Settings

NO_KEY = not os.environ.get("ANTHROPIC_API_KEY")

pytestmark = [
    pytest.mark.llm,
    pytest.mark.skipif(NO_KEY, reason="ANTHROPIC_API_KEY is not set; real-LLM conversation tests skipped"),
]


def _settings() -> Settings:
    model = os.environ.get("LLM_MODEL") or Settings.__dataclass_fields__["llm_model"].default
    return Settings("", "", "", llm_model=model)


@pytest.mark.parametrize("sc", SCENARIOS, ids=[s.id for s in SCENARIOS])
def test_scenario(sc: Scenario) -> None:
    result = asyncio.run(run_scenario(sc, _settings()))
    assert result.passed, result.failures
