"""Recovery policies for actions whose outcome is unknown (paper §4.4, Phase C).

A policy looks at one unknown action and picks a decision:

* ``wait``     - do nothing until the next review (``review_sec`` later);
* ``check``    - obtain evidence from one source (execution record, effect observation);
* ``retry``    - start a new attempt on the same robot;
* ``backup``   - start a recovery plan on another robot;
* ``escalate`` - hand the decision to a person.

Five policies are compared in Phase C:

* P1 :class:`TimeoutAsFailure`   - after a fixed timeout the action is taken to have failed.
* P2 :class:`AckAsCompletion`    - an acknowledged action is taken to have succeeded.
* P3 :class:`HoldForPerson`      - every unknown outcome goes to a person (current system).
* P4 :class:`EvidenceRules`      - fixed-timeout check and rules, without the belief model.
* P5 :class:`ExpectedCostPolicy` - the proposed expected-cost policy with one-step
  look-ahead for checks and the deadline terms of Eq. (cost-deadline).

Policies are pure: they read a :class:`Situation` and return a :class:`Choice`. The
:class:`~robo_claw_maestro.application.recovery.RecoveryController` builds the situation,
runs the decision, and records it.

Two constraints are applied before costs are compared (paper §3.3):

1. Dependent actions are never started by a policy (they are not decisions here).
2. For a skill that is unsafe to repeat, retry and (non-staged) backup are removed until
   the belief that the action failed or stopped is at least ``1 - delta``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from robo_claw_maestro.ports.evidence import (
    RECORD_ENDED,
    RECORD_NONE,
    RECORD_RUNNING,
    RECORD_SUCCEEDED,
)

RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
STOPPED = "stopped"
STATES = (RUNNING, SUCCEEDED, FAILED, STOPPED)

EFFECT_TRUE = "true"
EFFECT_FALSE = "false"


class Decision(StrEnum):
    WAIT = "wait"
    CHECK = "check"
    RETRY = "retry"
    BACKUP = "backup"
    ESCALATE = "escalate"


class PolicyName(StrEnum):
    P1 = "timeout_as_failure"
    P2 = "ack_as_completion"
    P3 = "hold_for_person"
    P4 = "evidence_rules"
    P5 = "expected_cost"


# Order used to break cost ties: cheaper-to-undo decisions first.
_TIE_ORDER = {
    Decision.WAIT: 0,
    Decision.CHECK: 1,
    Decision.BACKUP: 2,
    Decision.RETRY: 3,
    Decision.ESCALATE: 4,
}


# ------------------------------------------------------------------ belief helpers
def normalize(belief: Mapping[str, float]) -> dict[str, float]:
    clipped = {s: max(0.0, float(belief.get(s, 0.0))) for s in STATES}
    total = sum(clipped.values())
    if total <= 1e-12:
        return {s: 1.0 / len(STATES) for s in STATES}
    return {s: value / total for s, value in clipped.items()}


def p_active(belief: Mapping[str, float]) -> float:
    """``P_act = b(running) + b(succeeded)``: a new attempt would be a duplicate."""
    return float(belief.get(RUNNING, 0.0)) + float(belief.get(SUCCEEDED, 0.0))


def confirmed_ended(belief: Mapping[str, float], delta: float) -> bool:
    """``b(failed) + b(stopped) >= 1 - delta``: a new attempt of an unsafe skill is allowed."""
    return float(belief.get(FAILED, 0.0)) + float(belief.get(STOPPED, 0.0)) >= 1.0 - delta


# ------------------------------------------------------------------- check sources
@dataclass(frozen=True, slots=True)
class CheckSource:
    """One way to obtain evidence, with its cost, duration and likelihood ``P(y | z)``."""

    name: str
    kind: str  # "record" | "effect"
    cost: float
    timeout_sec: float
    likelihood: Mapping[str, Mapping[str, float]]  # y -> z -> P(y | z)
    # Results that settle the action as succeeded (the controller accepts them at once).
    resolves: frozenset[str] = frozenset()

    def predictive(self, belief: Mapping[str, float]) -> dict[str, float]:
        """``P(y) = sum_z P(y | z) b(z)`` for every possible result."""
        return {
            y: sum(float(row.get(z, 0.0)) * float(belief.get(z, 0.0)) for z in STATES)
            for y, row in self.likelihood.items()
        }

    def update(self, belief: Mapping[str, float], result: str) -> dict[str, float]:
        """Bayes' rule ``b'(z) ∝ P(y | z) b(z)`` (Eq. bayes)."""
        row = self.likelihood.get(result)
        if row is None:
            return normalize(belief)
        return normalize({z: float(row.get(z, 0.0)) * float(belief.get(z, 0.0)) for z in STATES})


def record_check(
    *,
    cost: float = 1.0,
    timeout_sec: float = 4.0,
    reliability: float = 0.99,
    p_no_answer: float = 0.1,
    name: str = "record",
) -> CheckSource:
    """Execution-record query: answers running / succeeded / ended, or nothing.

    ``reliability`` is the probability that an answer names the true class; a failed and a
    stopped action both answer ``ended``. ``p_no_answer`` covers an unreachable robot or a
    lost record; such a result carries no information.
    """
    truth = {RUNNING: RECORD_RUNNING, SUCCEEDED: RECORD_SUCCEEDED, FAILED: RECORD_ENDED}
    truth[STOPPED] = RECORD_ENDED
    answers = (RECORD_RUNNING, RECORD_SUCCEEDED, RECORD_ENDED)
    wrong = (1.0 - reliability) / (len(answers) - 1)
    table: dict[str, dict[str, float]] = {}
    for y in answers:
        table[y] = {
            z: (1.0 - p_no_answer) * (reliability if truth[z] == y else wrong) for z in STATES
        }
    table[RECORD_NONE] = dict.fromkeys(STATES, p_no_answer)
    return CheckSource(name, "record", cost, timeout_sec, table, frozenset({RECORD_SUCCEEDED}))


def effect_check(
    *,
    cost: float = 5.0,
    timeout_sec: float = 4.0,
    eps_false_negative: float = 0.05,
    eps_false_positive: float = 0.05,
    name: str = "effect",
) -> CheckSource:
    """Fresh observation of the intended effect: only ``succeeded`` establishes it."""
    table = {
        EFFECT_TRUE: {
            z: (1.0 - eps_false_negative) if z == SUCCEEDED else eps_false_positive for z in STATES
        },
        EFFECT_FALSE: {
            z: eps_false_negative if z == SUCCEEDED else 1.0 - eps_false_positive for z in STATES
        },
    }
    return CheckSource(name, "effect", cost, timeout_sec, table, frozenset({EFFECT_TRUE}))


# ----------------------------------------------------------------------- situation
@dataclass(frozen=True, slots=True)
class BackupOption:
    """A recovery plan on another robot.

    ``staged``: the plan starts with steps whose duplicate is cheap (navigation) and runs
    the unsafe step only after its own fresh observation shows the effect is absent and the
    shared resource is free. Committing it is therefore itself a check (paper §4.4).
    ``commit_in_sec`` is ``t_commit - now`` for this plan, ``None`` without a deadline.
    """

    robot_id: str
    attempt_cost: float
    duplicate_cost: float
    staged: bool = False
    commit_in_sec: float | None = None


@dataclass(frozen=True, slots=True)
class DeadlineState:
    """Deadline terms for one unknown action.

    ``commit_in_sec``: ``max_rho t_commit_rho - now``; ``None`` when no plan is known.
    ``running_success_by_deadline``: the fraction of the ``running`` mass that will succeed
    and be observed by ``t_D``, so ``P^D = b(succeeded) + b(running) * that``.
    """

    commit_in_sec: float | None
    running_success_by_deadline: float
    quantile: float = 0.95

    def p_deadline(self, belief: Mapping[str, float]) -> float:
        return float(belief.get(SUCCEEDED, 0.0)) + float(belief.get(RUNNING, 0.0)) * (
            self.running_success_by_deadline
        )


@dataclass(frozen=True, slots=True)
class CheckResult:
    source: str
    result: str
    at_elapsed_sec: float


@dataclass(frozen=True, slots=True)
class Situation:
    """Everything a policy may use for one decision about one unknown action."""

    skill: str
    belief: Mapping[str, float]
    elapsed_sec: float  # since the action was accepted
    review_sec: float  # Δ: interval until the decision is reviewed again
    unsafe: bool = False
    checks: Sequence[CheckSource] = ()
    retry_available: bool = True
    retry_attempt_cost: float = 10.0
    retry_duplicate_cost: float = 10.0
    backups: Sequence[BackupOption] = ()
    acknowledged: bool = False
    deadline: DeadlineState | None = None
    history: Sequence[CheckResult] = ()
    escalation_available: bool = True


@dataclass(frozen=True, slots=True)
class Choice:
    decision: Decision
    target: str = ""  # check source name or backup robot id
    reason: str = ""
    costs: Mapping[str, float] = field(default_factory=dict)
    deadline_at_risk: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision.value,
            "target": self.target,
            "reason": self.reason,
            "costs": {key: round(value, 3) for key, value in self.costs.items()},
            "deadline_at_risk": self.deadline_at_risk,
        }


class RecoveryPolicy(Protocol):
    name: PolicyName

    def decide(self, situation: Situation) -> Choice: ...


# ----------------------------------------------------------------- cost settings
@dataclass(frozen=True, slots=True)
class CostSettings:
    """Cost constants of §4.4 that do not depend on the skill (design parameters)."""

    delay_per_sec: float = 1.0  # c^delay
    human: float = 300.0  # c^hum
    miss: float = 1000.0  # c^miss
    confirm_delta: float = 0.05  # delta for unsafe skills
    accept_threshold: float = 0.95  # P5 accepts a success when b(succeeded) reaches this
    wrong_accept: float = 1000.0  # cost of accepting a success that is not true


# ------------------------------------------------------------------------ helpers
def _key(decision: Decision, target: str = "") -> str:
    return f"{decision.value}:{target}" if target else decision.value


def _best(costs: Mapping[str, float]) -> str:
    def order(item: tuple[str, float]) -> tuple[float, int, str]:
        name, value = item
        decision = Decision(name.split(":", 1)[0])
        return (round(value, 9), _TIE_ORDER[decision], name)

    return min(costs.items(), key=order)[0]


def _choice(key: str, costs: Mapping[str, float], reason: str, risk: bool = False) -> Choice:
    decision, _, target = key.partition(":")
    return Choice(Decision(decision), target, reason, dict(costs), risk)


def _first_backup(situation: Situation, *, allow_unsafe: bool) -> BackupOption | None:
    for option in situation.backups:
        if allow_unsafe or not situation.unsafe or option.staged:
            return option
    return None


# ---------------------------------------------------------------------- policies
@dataclass(frozen=True, slots=True)
class ExpectedCostPolicy:
    """P5: expected cost with one-step look-ahead (Eqs. cost-direct, cost-check, cost-deadline).

    ``wait`` is costed as a deferred decision. While the action is running, waiting costs
    nothing: the robot will report. For the remaining mass (succeeded but unobserved,
    failed, stopped) nothing new happens by waiting, so waiting costs the delay
    ``c_delay * Δ`` on top of the decision it postpones::

        J(wait) = (1 - b(running)) * (c_delay * Δ + min_{a != wait} J(a | b_ended))

    where ``b_ended`` is the belief without the running mass. The paper's form
    ``(1 - P_act) c_delay Δ`` charges nothing for an unobserved success, so a myopic
    policy would wait forever on a success that blocks the dependent actions.
    A check result that settles the action (record ``succeeded``, effect ``true``) costs
    nothing after the check.
    """

    costs: CostSettings = CostSettings()
    name: PolicyName = PolicyName.P5

    def recovery_costs(self, situation: Situation, belief: Mapping[str, float]) -> dict[str, float]:
        """Expected costs of retry, backup and escalate (Eq. cost-direct)."""
        c = self.costs
        active = p_active(belief)
        deadline = situation.deadline
        confirmed = confirmed_ended(belief, c.confirm_delta)
        penalty = c.miss * (1.0 - deadline.quantile) if deadline is not None else 0.0
        result: dict[str, float] = {}
        if situation.retry_available and (not situation.unsafe or confirmed):
            result[_key(Decision.RETRY)] = (
                situation.retry_attempt_cost + active * situation.retry_duplicate_cost + penalty
            )
        for option in situation.backups:
            if situation.unsafe and not (confirmed or option.staged):
                continue
            late = option.commit_in_sec is not None and option.commit_in_sec < 0
            result[_key(Decision.BACKUP, option.robot_id)] = (
                option.attempt_cost + active * option.duplicate_cost + (c.miss if late else penalty)
            )
        if situation.escalation_available:
            result[_key(Decision.ESCALATE)] = c.human
        return result

    def wait_cost(
        self, situation: Situation, belief: Mapping[str, float], *, with_checks: bool
    ) -> float:
        c = self.costs
        deadline = situation.deadline
        commit_in = deadline.commit_in_sec if deadline is not None else None
        if commit_in is not None and situation.review_sec > commit_in:
            # Waiting past the last commit time gives up the last recovery (Eq. cost-deadline).
            return c.miss * (1.0 - deadline.p_deadline(belief))
        running = float(belief.get(RUNNING, 0.0))
        if running >= 1.0 - 1e-9:
            return 0.0
        ended = normalize({**belief, RUNNING: 0.0})
        options = list(self.recovery_costs(situation, ended).values())
        if with_checks:
            options += [
                self.check_cost(situation, source, ended) for source in self._checks(situation)
            ]
        postponed = min(options) if options else 0.0
        return (1.0 - running) * (c.delay_per_sec * situation.review_sec + postponed)

    def check_cost(
        self, situation: Situation, source: CheckSource, belief: Mapping[str, float]
    ) -> float:
        """``c_chk + sum_y P(y) min_{a != check} J(a | b'_y)`` (Eq. cost-check)."""
        total = source.cost
        for result, probability in source.predictive(belief).items():
            if probability <= 0:
                continue
            posterior = source.update(belief, result)
            if (
                result in source.resolves
                and posterior.get(SUCCEEDED, 0.0) >= self.costs.accept_threshold
            ):
                # Accepted at once; the cost is the risk that the success is not true.
                total += probability * (1.0 - posterior[SUCCEEDED]) * self.costs.wrong_accept
                continue
            options = self.recovery_costs(situation, posterior)
            options[_key(Decision.WAIT)] = self.wait_cost(situation, posterior, with_checks=False)
            total += probability * min(options.values())
        return total

    def _checks(self, situation: Situation) -> list[CheckSource]:
        deadline = situation.deadline
        commit_in = deadline.commit_in_sec if deadline is not None else None
        # A check is allowed only if its result arrives before the decision it informs.
        return [
            source
            for source in situation.checks
            if commit_in is None or source.timeout_sec <= commit_in
        ]

    def decide(self, situation: Situation) -> Choice:
        belief = normalize(situation.belief)
        situation = _with_belief(situation, belief)
        deadline = situation.deadline
        risk = (
            deadline is not None
            and deadline.commit_in_sec is not None
            and deadline.commit_in_sec < 0
        )
        costs = self.recovery_costs(situation, belief)
        costs[_key(Decision.WAIT)] = self.wait_cost(situation, belief, with_checks=True)
        for source in self._checks(situation):
            costs[_key(Decision.CHECK, source.name)] = self.check_cost(situation, source, belief)
        if risk and situation.escalation_available:
            # t_commit passed and the goal is not established: report now, not at t_D.
            return _choice(
                _key(Decision.ESCALATE),
                costs,
                "latest commit time passed; the deadline can no longer be guaranteed",
                True,
            )
        return _choice(_best(costs), costs, "lowest expected cost", risk)


def _with_belief(situation: Situation, belief: Mapping[str, float]) -> Situation:
    values = {name: getattr(situation, name) for name in situation.__dataclass_fields__}
    values["belief"] = belief
    return Situation(**values)


@dataclass(frozen=True, slots=True)
class TimeoutAsFailure:
    """P1: after ``timeout_sec`` the unknown action is treated as failed."""

    timeout_sec: float = 60.0
    name: PolicyName = PolicyName.P1

    def decide(self, situation: Situation) -> Choice:
        if situation.elapsed_sec < self.timeout_sec:
            return Choice(Decision.WAIT, reason=f"timeout {self.timeout_sec:g}s not reached")
        if situation.retry_available:
            return Choice(Decision.RETRY, reason="timeout: treated as failure")
        option = _first_backup(situation, allow_unsafe=True)
        if option is not None:
            return Choice(Decision.BACKUP, option.robot_id, "timeout: treated as failure")
        return Choice(Decision.ESCALATE, reason="timeout and no recovery available")


@dataclass(frozen=True, slots=True)
class AckAsCompletion:
    """P2: an acknowledged action is taken to have established its effect.

    The controller applies the ``accept`` itself when ``acknowledged`` is set; this policy
    then only handles commands that were never acknowledged, like P1.
    """

    timeout_sec: float = 60.0
    name: PolicyName = PolicyName.P2

    def decide(self, situation: Situation) -> Choice:
        return TimeoutAsFailure(self.timeout_sec).decide(situation)


@dataclass(frozen=True, slots=True)
class HoldForPerson:
    """P3: every unknown outcome is held until a person resolves it."""

    name: PolicyName = PolicyName.P3

    def decide(self, situation: Situation) -> Choice:
        return Choice(Decision.ESCALATE, reason="unknown outcome held for a person")


@dataclass(frozen=True, slots=True)
class EvidenceRules:
    """P4: evidence record and condition rules, a check after a fixed timeout, no model.

    * Before ``timeout_sec``: wait.
    * Then check (record first, then the effect), again every ``recheck_sec``.
    * ``ended`` (record): retry on the same robot, else back up.
    * ``running`` (record) or effect not observed: wait, until ``max_wait_sec``; then a
      safe skill is retried and an unsafe one escalated.
    * No source answers: escalate.
    Success answers (record ``succeeded``, effect ``true``) are accepted by the controller.
    """

    timeout_sec: float = 60.0
    recheck_sec: float = 10.0
    max_wait_sec: float = 180.0
    name: PolicyName = PolicyName.P4

    def decide(self, situation: Situation) -> Choice:
        if situation.elapsed_sec < self.timeout_sec:
            return Choice(Decision.WAIT, reason=f"timeout {self.timeout_sec:g}s not reached")
        last = {item.source: item for item in situation.history}
        recent = [
            item
            for item in situation.history
            if situation.elapsed_sec - item.at_elapsed_sec < self.recheck_sec
        ]
        if any(item.result == RECORD_ENDED for item in recent):
            if situation.retry_available:
                return Choice(Decision.RETRY, reason="record: the action ended")
            option = _first_backup(situation, allow_unsafe=True)
            if option is not None:
                return Choice(Decision.BACKUP, option.robot_id, "record: the action ended")
            return Choice(Decision.ESCALATE, reason="the action ended and no recovery exists")
        pending = [
            source
            for source in situation.checks
            if source.name not in last
            or situation.elapsed_sec - last[source.name].at_elapsed_sec >= self.recheck_sec
        ]
        answered = [item for item in recent if item.result != RECORD_NONE]
        if pending and not answered:
            return Choice(Decision.CHECK, pending[0].name, "fixed-timeout check")
        if not answered and situation.history:
            return Choice(Decision.ESCALATE, reason="no source answered")
        if not situation.checks and not situation.history:
            return Choice(Decision.ESCALATE, reason="no evidence source")
        if situation.elapsed_sec < self.max_wait_sec:
            return Choice(Decision.WAIT, reason="evidence: still running or effect not seen")
        if not situation.unsafe and situation.retry_available:
            return Choice(Decision.RETRY, reason="maximum wait reached")
        option = _first_backup(situation, allow_unsafe=False)
        if option is not None:
            return Choice(Decision.BACKUP, option.robot_id, "maximum wait reached")
        return Choice(Decision.ESCALATE, reason="maximum wait reached for an unsafe skill")


def build_policy(name: str, *, costs: CostSettings | None = None, **kwargs: float) -> Any:
    """Policy by name (``P1`` ... ``P5`` or the long name)."""
    key = name.strip()
    aliases = {member.name: member for member in PolicyName}
    aliases.update({member.value: member for member in PolicyName})
    if key not in aliases:
        raise ValueError(f"unknown recovery policy: {name}")
    member = aliases[key]
    if member is PolicyName.P1:
        return TimeoutAsFailure(**kwargs)
    if member is PolicyName.P2:
        return AckAsCompletion(**kwargs)
    if member is PolicyName.P3:
        return HoldForPerson()
    if member is PolicyName.P4:
        return EvidenceRules(**kwargs)
    return ExpectedCostPolicy(costs or CostSettings())
