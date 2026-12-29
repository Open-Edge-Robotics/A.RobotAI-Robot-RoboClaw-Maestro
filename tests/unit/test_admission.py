import pytest

from robo_claw_maestro.application.admission import (
    STEP_OVERLAP,
    STEP_PRECONDITION,
    STEP_VALIDATION,
    admit_subtree,
)
from robo_claw_maestro.application.evidence import (
    REPORTED_SUCCESS,
    UNKNOWN,
    ActionEvidence,
    ConditionEvidence,
    EvidenceRecord,
)

pytestmark = pytest.mark.unit

SKILLS = {"r1": {"navigate_to", "clear_table"}, "r2": {"navigate_to", "clear_table"}}
UNSURE = {"running": 0.5, "succeeded": 0.3, "failed": 0.15, "stopped": 0.05}
ENDED = {"running": 0.0, "succeeded": 0.01, "failed": 0.98, "stopped": 0.01}


def _record(belief=UNSURE, observed=None):
    conditions = ()
    if observed is not None:
        conditions = (ConditionEvidence("table_cleared", observed, "camera", 2.0),)
    return EvidenceRecord(
        goal="clear",
        actions=(
            ActionEvidence("nav", "navigate_to", "r1", "r1_at_kitchen", REPORTED_SUCCESS),
            ActionEvidence(
                "clear", "clear_table", "r1", "table_cleared", UNKNOWN, belief, ("table",)
            ),
        ),
        conditions=conditions,
    )


def _clear(robot="r2", **extra):
    node = {
        "type": "Action",
        "name": "clear again",
        "robot_id": robot,
        "skill": "clear_table",
        "postcondition": {"condition": "EffectObserved", "params": {"effect": "table_cleared"}},
    }
    node.update(extra)
    return node


def _guarded(action):
    return {
        "type": "Fallback",
        "children": [
            {
                "type": "Condition",
                "condition": "EffectObserved",
                "params": {"effect": "table_cleared"},
            },
            action,
        ],
    }


def test_views_keep_unknown_apart():
    record = _record()
    assert record.summary()["unknown"][0]["task_id"] == "clear"
    raw = {item["task_id"]: item for item in record.raw_view()["history"]}
    assert raw["clear"]["status"] == "FAILED"
    assert record.held_resources() == {"table": "clear"}


def test_step1_rejects_unknown_skill_and_held_resource():
    bad = _clear(skill="fly")
    assert STEP_VALIDATION in admit_subtree(bad, _record(), SKILLS).steps_failed
    held = _clear(params={"resources": ["table"]})
    result = admit_subtree(_guarded(held), _record(ENDED), SKILLS)
    assert STEP_VALIDATION in result.steps_failed


def test_step2_unsafe_new_attempt_rejected_until_confirmed():
    result = admit_subtree(_clear(), _record(), SKILLS, unsafe_skills={"clear_table"})
    assert STEP_OVERLAP in result.steps_failed
    assert result.new_attempts[0].overlaps == "clear"
    confirmed = admit_subtree(_clear(), _record(ENDED), SKILLS, unsafe_skills={"clear_table"})
    assert confirmed.admitted
    assert len(confirmed.new_attempts) == 1


def test_step2_observed_effect_needs_guard():
    record = _record(ENDED, observed=True)
    assert STEP_OVERLAP in admit_subtree(_clear(), record, SKILLS).steps_failed
    assert admit_subtree(_guarded(_clear()), record, SKILLS).admitted


def test_step3_preconditions_and_assumptions():
    pre = {"condition": "EffectObserved", "params": {"effect": "r2_at_kitchen"}}
    result = admit_subtree(_clear(preconditions=[pre]), _record(ENDED), SKILLS)
    assert STEP_PRECONDITION in result.steps_failed
    nav = {
        "type": "Action",
        "name": "go",
        "robot_id": "r2",
        "skill": "navigate_to",
        "postcondition": {"condition": "EffectObserved", "params": {"effect": "r2_at_kitchen"}},
    }
    seq = {"type": "Sequence", "children": [nav, _clear(preconditions=[pre])]}
    assert admit_subtree(seq, _record(ENDED), SKILLS).admitted
    assumes = _clear(assumes=[{"task_id": "clear", "outcome": "failed"}])
    assert STEP_PRECONDITION in admit_subtree(assumes, _record(ENDED), SKILLS).steps_failed
