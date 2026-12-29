import pytest

from robo_claw_maestro.application.recovery_policy import (
    BackupOption,
    CheckResult,
    CostSettings,
    DeadlineState,
    Decision,
    EvidenceRules,
    ExpectedCostPolicy,
    HoldForPerson,
    Situation,
    TimeoutAsFailure,
    build_policy,
    effect_check,
    record_check,
)

pytestmark = pytest.mark.unit

RUNNING = {"running": 0.97, "succeeded": 0.01, "failed": 0.01, "stopped": 0.01}
ENDED = {"running": 0.01, "succeeded": 0.01, "failed": 0.97, "stopped": 0.01}
UNCLEAR = {"running": 0.05, "succeeded": 0.5, "failed": 0.4, "stopped": 0.05}


def _situation(belief, **kw):
    values = dict(
        skill="clear_table",
        belief=belief,
        elapsed_sec=30.0,
        review_sec=2.0,
        checks=(record_check(), effect_check()),
    )
    values.update(kw)
    return Situation(**values)


def test_bayes_update_on_record_answer():
    source = record_check()
    posterior = source.update(UNCLEAR, "succeeded")
    assert posterior["succeeded"] > 0.95
    assert source.update(UNCLEAR, "none") == pytest.approx(UNCLEAR)
    assert sum(source.predictive(UNCLEAR).values()) == pytest.approx(1.0)


def test_p5_waits_while_running():
    choice = ExpectedCostPolicy().decide(_situation(RUNNING))
    assert choice.decision == Decision.WAIT


def test_p5_checks_when_outcome_unclear():
    choice = ExpectedCostPolicy().decide(_situation(UNCLEAR))
    assert choice.decision == Decision.CHECK
    assert choice.target == "record"


def test_p5_retries_a_safe_skill_that_ended():
    choice = ExpectedCostPolicy().decide(_situation(ENDED, checks=(), skill="navigate_to"))
    assert choice.decision == Decision.RETRY


def test_p5_never_retries_unsafe_skill_without_confirmation():
    situation = _situation(UNCLEAR, unsafe=True, checks=())
    costs = ExpectedCostPolicy().recovery_costs(situation, UNCLEAR)
    assert "retry" not in costs
    assert ExpectedCostPolicy().decide(situation).decision != Decision.RETRY
    confirmed = {"running": 0.01, "succeeded": 0.01, "failed": 0.97, "stopped": 0.01}
    assert "retry" in ExpectedCostPolicy().recovery_costs(situation, confirmed)


def test_p5_unsafe_backup_needs_staging():
    situation = _situation(
        UNCLEAR,
        unsafe=True,
        checks=(),
        backups=(BackupOption("r2", 10.0, 500.0, staged=False),),
    )
    assert not any(
        key.startswith("backup") for key in ExpectedCostPolicy().recovery_costs(situation, UNCLEAR)
    )
    staged = _situation(
        UNCLEAR, unsafe=True, checks=(), backups=(BackupOption("r2", 10.0, 500.0, staged=True),)
    )
    assert any(
        key.startswith("backup") for key in ExpectedCostPolicy().recovery_costs(staged, UNCLEAR)
    )


def test_p5_drops_checks_slower_than_commit_time():
    deadline = DeadlineState(commit_in_sec=3.0, running_success_by_deadline=0.5)
    situation = _situation(UNCLEAR, deadline=deadline)
    assert ExpectedCostPolicy()._checks(situation) == []


def test_p5_escalates_after_commit_time():
    deadline = DeadlineState(commit_in_sec=-1.0, running_success_by_deadline=0.5)
    choice = ExpectedCostPolicy().decide(_situation(UNCLEAR, deadline=deadline))
    assert choice.decision == Decision.ESCALATE
    assert choice.deadline_at_risk


def test_p1_retries_after_timeout():
    policy = TimeoutAsFailure(timeout_sec=30)
    assert policy.decide(_situation(RUNNING, elapsed_sec=10)).decision == Decision.WAIT
    assert policy.decide(_situation(RUNNING, elapsed_sec=31)).decision == Decision.RETRY


def test_p3_always_escalates():
    assert HoldForPerson().decide(_situation(RUNNING)).decision == Decision.ESCALATE


def test_p4_rules():
    policy = EvidenceRules(timeout_sec=60, recheck_sec=10, max_wait_sec=180)
    assert policy.decide(_situation(UNCLEAR, elapsed_sec=10)).decision == Decision.WAIT
    first = policy.decide(_situation(UNCLEAR, elapsed_sec=61))
    assert (first.decision, first.target) == (Decision.CHECK, "record")
    ended = _situation(UNCLEAR, elapsed_sec=62, history=(CheckResult("record", "ended", 61.5),))
    assert policy.decide(ended).decision == Decision.RETRY
    running = _situation(
        UNCLEAR,
        elapsed_sec=62,
        history=(CheckResult("record", "running", 61.5), CheckResult("effect", "false", 61.8)),
    )
    assert policy.decide(running).decision == Decision.WAIT
    late = _situation(
        UNCLEAR,
        unsafe=True,
        elapsed_sec=200,
        history=(CheckResult("record", "running", 195), CheckResult("effect", "false", 195)),
    )
    assert policy.decide(late).decision == Decision.ESCALATE


def test_build_policy_names():
    assert build_policy("P1", timeout_sec=5).timeout_sec == 5
    assert isinstance(build_policy("P5", costs=CostSettings()), ExpectedCostPolicy)
