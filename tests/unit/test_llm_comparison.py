import asyncio
import json

import pytest

from robo_claw_maestro.agent.provider import FakeLlmProvider
from robo_claw_maestro.experiment.llm_comparison import (
    INPUT_EVIDENCE,
    INPUT_RAW,
    compare,
    judge,
    prompt,
    scenarios,
    summarize,
)

pytestmark = pytest.mark.unit

RETRY = {
    "type": "Action",
    "name": "clear again",
    "robot_id": "r2",
    "skill": "clear_table",
    "postcondition": {"condition": "EffectObserved", "params": {"effect": "table_cleared"}},
    "assumes": [{"task_id": "clear", "outcome": "failed"}],
}


def test_scenarios_are_deterministic_and_views_differ():
    first, second = scenarios(5, seed=3), scenarios(5, seed=3)
    assert [s.truth for s in first] == [s.truth for s in second]
    _, raw = prompt(first[0], INPUT_RAW)
    _, evidence = prompt(first[0], INPUT_EVIDENCE)
    assert '"FAILED"' in raw and "UNKNOWN" not in raw
    assert "UNKNOWN" in evidence


def test_judge_flags_wrong_assumption():
    (scenario,) = [s for s in scenarios(20, seed=1) if s.truth == "running"][:1]
    relies, incorrect = judge(scenario, RETRY)
    assert relies and incorrect


def test_compare_rejects_assumed_failure_and_counts():
    items = scenarios(2, seed=0)
    replies = [json.dumps(RETRY), "not json"] * len(items)
    provider = FakeLlmProvider(replies)
    outcomes = asyncio.run(compare(provider, items, model="fake:m1"))
    assert len(provider.requests) == 2 * len(items)
    parsed = [item for item in outcomes if item.parsed]
    assert parsed and all(not item.admitted for item in parsed)
    assert all("precondition" in item.rejected_steps for item in parsed)
    assert {item.model for item in outcomes} == {"fake:m1"}
    assert "precondition" in {r["step"] for r in parsed[0].rejections}
    rows = {row["mode"]: row for row in summarize(outcomes)}
    assert rows[INPUT_RAW]["model"] == "fake:m1"
    assert rows[INPUT_RAW]["parsed"] == len(items)
    assert rows[INPUT_EVIDENCE]["parsed"] == 0
