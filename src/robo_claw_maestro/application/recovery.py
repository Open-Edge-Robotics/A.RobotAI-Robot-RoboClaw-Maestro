"""Recovery of actions whose outcome is unknown (paper §4.1 Algorithm 1, §4.4).

When a dispatch ends in ``UNKNOWN`` (transport error, lost or withheld result), the
behavior tree runner hands the action to :class:`RecoveryController`. The controller

1. keeps the belief over the hidden state (running / succeeded / failed / stopped) up to
   date: it evolves with the elapsed time (hidden-outcome model) and is updated with
   Bayes' rule when evidence arrives;
2. asks the recovery policy for a decision at every review (``review_sec``);
3. carries out ``wait`` and ``check`` itself and returns any other decision to the runner:
   a known success, a retry, a backup, or a hold for a person.

Evidence never comes from the dispatch history alone: a success is accepted only from a
robot report (record answer, late result), a fresh observation of the effect, or a person.
Each decision is published as a ``recovery.decision`` event with the belief and the
expected costs, so a mission can be explained after the fact.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from robo_claw_maestro.domain.mission import Mission
from robo_claw_maestro.domain.robot import Robot, RobotConnectionState
from robo_claw_maestro.domain.task import Task
from robo_claw_maestro.ports.evidence import (
    RECORD_ENDED,
    RECORD_NONE,
    RECORD_SUCCEEDED,
    ConditionObserver,
    EscalationHandler,
    ExecutionRecordSource,
)

from .deadline import (
    DeadlineMonitor,
    DurationEstimator,
    FixedDurations,
    TimingSettings,
    mission_deadline,
    recovery_steps,
)
from .recovery_policy import (
    EFFECT_FALSE,
    EFFECT_TRUE,
    FAILED,
    RUNNING,
    STATES,
    SUCCEEDED,
    BackupOption,
    CheckResult,
    CheckSource,
    Choice,
    DeadlineState,
    Decision,
    PolicyName,
    RecoveryPolicy,
    Situation,
    effect_check,
    normalize,
    record_check,
)

Emit = Callable[[str, dict[str, Any]], None]


class ResolutionKind(StrEnum):
    SUCCEEDED = "succeeded"  # evidence that the effect is established
    RETRY = "retry"  # start a new attempt on the same robot
    BACKUP = "backup"  # run the recovery plan on another robot
    HELD = "held"  # left unknown for a person (no escalation handler or no answer)
    FAILED = "failed"  # known failure and no recovery is allowed


# How a success was established; the runner maps these to task transitions.
EVIDENCE_OBSERVED = "observed"  # fresh observation of the effect (a fact)
EVIDENCE_RECORD = "record"  # the robot's execution record (a report)
EVIDENCE_LATE = "late_result"  # the final result arrived after the transport error
EVIDENCE_HUMAN = "human"  # a person confirmed it
EVIDENCE_ACK = "acknowledged"  # P2 only: acknowledgement taken as completion
REPORTED_EVIDENCE = frozenset({EVIDENCE_RECORD, EVIDENCE_LATE, EVIDENCE_ACK})


@dataclass(frozen=True, slots=True)
class Resolution:
    kind: ResolutionKind
    message: str
    evidence: str = ""
    robot_id: str = ""
    staged: bool = False


@dataclass(frozen=True, slots=True)
class SkillCosts:
    """Skill-dependent constants: attempt cost, duplicate cost, unsafe-to-repeat flag.

    Missing attempt costs are taken from the median duration (robot time, seconds).
    """

    attempt: Mapping[str, float] = field(default_factory=dict)
    duplicate: Mapping[str, float] = field(default_factory=dict)
    unsafe: frozenset[str] = frozenset()
    default_attempt: float = 10.0
    default_duplicate: float = 10.0

    def attempt_cost(self, skill: str, fallback: float | None = None) -> float:
        if skill in self.attempt:
            return float(self.attempt[skill])
        return float(fallback) if fallback is not None else self.default_attempt

    def duplicate_cost(self, skill: str) -> float:
        return float(self.duplicate.get(skill, self.default_duplicate))

    def is_unsafe(self, skill: str) -> bool:
        return skill in self.unsafe

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SkillCosts:
        return cls(
            attempt={str(k): float(v) for k, v in (raw.get("attempt") or {}).items()},
            duplicate={str(k): float(v) for k, v in (raw.get("duplicate") or {}).items()},
            unsafe=frozenset(str(item) for item in raw.get("unsafe") or ()),
            default_attempt=float(raw.get("default_attempt", 10.0)),
            default_duplicate=float(raw.get("default_duplicate", 10.0)),
        )


@dataclass(frozen=True, slots=True)
class RecoverySettings:
    review_sec: float = 2.0  # Δ
    record: CheckSource | None = field(default_factory=record_check)
    effect: CheckSource | None = field(default_factory=effect_check)
    max_new_attempts: int = 2  # retries + backups the policy may start per task
    max_reviews: int = 1000  # safety bound on one resolution
    staged_backup: bool = True
    observe_reported_success: bool = True  # gate dependents on an observation (P4, P5)
    gate_wait_sec: float = 120.0  # longest a staged backup waits for the resource
    source_cooldown_sec: float = 10.0  # a source without an answer is skipped this long


@dataclass(slots=True)
class UnknownAction:
    task: Task
    robot_id: str
    mission: Mission
    accepted_at: float  # controller clock (seconds), when the command was sent
    last_contact_at: float  # controller clock, last message from the robot
    postcondition: dict[str, Any] | None
    robots: Sequence[Robot]


DecisionHook = Callable[[UnknownAction, Choice, Mapping[str, float]], None]


class _Belief:
    """Belief that evolves with time and absorbs evidence (anchor + model propagation)."""

    def __init__(self, model: Any, robot_id: str, skill: str, anchor_elapsed: float) -> None:
        self._params = None
        if model is not None:
            try:
                self._params = model.lookup(robot_id, skill)
            except KeyError:
                self._params = None
        self.anchor_elapsed = max(0.0, anchor_elapsed)
        self.anchor = {RUNNING: 1.0, SUCCEEDED: 0.0, FAILED: 0.0, "stopped": 0.0}

    @property
    def informed(self) -> bool:
        return self._params is not None

    def at(self, elapsed: float) -> dict[str, float]:
        running = self.anchor.get(RUNNING, 0.0)
        result = {state: self.anchor.get(state, 0.0) for state in STATES}
        result[RUNNING] = 0.0
        if self._params is None:
            # No model: split the running mass evenly over the hidden states.
            for state in STATES:
                result[state] += running / len(STATES)
            return normalize(result)
        from robo_claw_maestro.experiment.outcome_model import belief

        future = belief(self._params, max(elapsed, self.anchor_elapsed), self.anchor_elapsed)
        for state in STATES:
            result[state] += running * future.get(state, 0.0)
        return normalize(result)

    def absorb(self, elapsed: float, posterior: Mapping[str, float]) -> None:
        self.anchor_elapsed = max(self.anchor_elapsed, elapsed)
        self.anchor = normalize(posterior)

    def running_success_by(self, elapsed: float, horizon_elapsed: float) -> float:
        """Share of the running mass at ``elapsed`` that succeeds by ``horizon_elapsed``."""
        if self._params is None or horizon_elapsed <= elapsed:
            return 0.0
        params = self._params
        alive = sum(
            params.pi[o] * params.durations[o].survival(elapsed)
            for o in ("succeeded", "failed", "stopped")
        )
        if alive <= 1e-12:
            return 0.0
        dist = params.durations["succeeded"]
        gained = params.pi["succeeded"] * (dist.cdf(horizon_elapsed) - dist.cdf(elapsed))
        return max(0.0, min(1.0, gained / alive))

    def median(self) -> float | None:
        if self._params is None:
            return None
        return math.exp(self._params.durations["succeeded"].mu)


def _loop_time() -> float:
    return asyncio.get_running_loop().time()


class RecoveryController:
    """Runs one recovery policy for unknown actions of a behavior-tree run."""

    def __init__(
        self,
        policy: RecoveryPolicy,
        *,
        model: Any = None,  # experiment.outcome_model.OutcomeModel
        settings: RecoverySettings | None = None,
        skill_costs: SkillCosts | None = None,
        records: ExecutionRecordSource | None = None,
        observer: ConditionObserver | None = None,
        escalation: EscalationHandler | None = None,
        durations: DurationEstimator | None = None,
        timing: TimingSettings | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = _loop_time,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.policy = policy
        self.model = model
        self.settings = settings or RecoverySettings()
        self.costs = skill_costs or SkillCosts()
        self.records = records
        self.observer = observer
        self.escalation = escalation
        self.timing = timing or TimingSettings()
        self._durations = durations or FixedDurations()
        self._monitor = DeadlineMonitor(self._durations, self.timing)
        self.sleep = sleep
        self.clock = clock
        self.wall_clock = wall_clock
        self.hooks: list[DecisionHook] = []
        self._new_attempts: dict[tuple[str, str, int, int], int] = {}

    # ------------------------------------------------------------------ helpers
    @property
    def uses_evidence(self) -> bool:
        """P1 and P2 ignore evidence; the others may observe and query."""
        return self.policy.name not in {PolicyName.P1, PolicyName.P2}

    def attempts_left(self, task: Task) -> int:
        key = (task.mission_id, task.task_id, task.cycle, task.rerun)
        return self.settings.max_new_attempts - self._new_attempts.get(key, 0)

    def count_new_attempt(self, task: Task) -> None:
        key = (task.mission_id, task.task_id, task.cycle, task.rerun)
        self._new_attempts[key] = self._new_attempts.get(key, 0) + 1

    def _skill(self, task: Task) -> str:
        return task.skill_name or task.task_type

    def _backups(self, action: UnknownAction, now: datetime) -> list[BackupOption]:
        task = action.task
        skill = self._skill(task)
        observable = (
            self.observer is not None and action.postcondition is not None and self.uses_evidence
        )
        staged = self.settings.staged_backup and self.costs.is_unsafe(skill) and observable
        deadline = mission_deadline(action.mission)
        options: list[BackupOption] = []
        online = [
            robot
            for robot in action.robots
            if robot.robot_id != action.robot_id
            and robot.connection_state is RobotConnectionState.ONLINE
        ]
        if deadline is not None:
            planned = {
                option.backup_robot_id: option
                for option in self._monitor.options(action.mission, task, online, deadline)
            }
        else:
            planned = {}
        for robot in online:
            steps = recovery_steps(action.mission, task, robot.robot_id)
            chain = _chain_until(steps, task.task_id)
            if not robot.is_eligible({step.skill_name for step in chain}):
                continue
            attempt = sum(self.costs.attempt_cost(step.skill_name) for step in chain)
            if staged:
                duplicate = sum(
                    self.costs.duplicate_cost(step.skill_name)
                    for step in chain
                    if not self.costs.is_unsafe(step.skill_name)
                )
            else:
                duplicate = self.costs.duplicate_cost(skill)
            commit_in = None
            if robot.robot_id in planned:
                commit_in = (planned[robot.robot_id].commit_at - now).total_seconds()
            elif deadline is not None:
                commit_in = None
            options.append(BackupOption(robot.robot_id, attempt, duplicate, staged, commit_in))
        return options

    def _retry_available(self, action: UnknownAction) -> bool:
        if self.attempts_left(action.task) <= 0:
            return False
        robot = next((r for r in action.robots if r.robot_id == action.robot_id), None)
        return robot is not None and robot.connection_state is RobotConnectionState.ONLINE

    def _block(self, unavailable: dict[str, float], name: str) -> None:
        """A source that gave no answer is not asked again for ``source_cooldown_sec``."""
        unavailable[name] = self.clock() + self.settings.source_cooldown_sec

    def _blocked(self, unavailable: dict[str, float], name: str) -> bool:
        return unavailable.get(name, -math.inf) > self.clock()

    def _checks(self, action: UnknownAction, unavailable: dict[str, float]) -> list[CheckSource]:
        if not self.uses_evidence:
            return []
        checks: list[CheckSource] = []
        record = self.settings.record
        if (
            record is not None
            and self.records is not None
            and not self._blocked(unavailable, record.name)
        ):
            checks.append(record)
        effect = self.settings.effect
        if (
            effect is not None
            and self.observer is not None
            and action.postcondition is not None
            and not self._blocked(unavailable, effect.name)
        ):
            checks.append(effect)
        return checks

    def _deadline(
        self,
        action: UnknownAction,
        belief: _Belief,
        elapsed: float,
        now: datetime,
        backups: Sequence[BackupOption],
    ) -> DeadlineState | None:
        deadline = mission_deadline(action.mission)
        if deadline is None:
            return None
        commits = [option.commit_in_sec for option in backups if option.commit_in_sec is not None]
        commit_in = max(commits) if commits else None
        remaining = (deadline - now).total_seconds()
        horizon = elapsed + remaining - self.timing.observe_sec
        return DeadlineState(
            commit_in_sec=commit_in,
            running_success_by_deadline=belief.running_success_by(elapsed, horizon),
            quantile=self.timing.duration_quantile,
        )

    # ------------------------------------------------------------------ resolve
    async def resolve(self, action: UnknownAction, emit: Emit) -> Resolution:
        task = action.task
        skill = self._skill(task)
        key = task.idempotency_key
        belief = _Belief(
            self.model, action.robot_id, skill, action.last_contact_at - action.accepted_at
        )
        median = belief.median()
        history: list[CheckResult] = []
        unavailable: dict[str, float] = {}
        reported_risk = False
        for _ in range(self.settings.max_reviews):
            now_sec = self.clock()
            elapsed = max(0.0, now_sec - action.accepted_at)
            # Free evidence first: a final result that arrived after the transport error.
            if self.records is not None and self.uses_evidence:
                late = self.records.late_result(action.robot_id, key)
                if late is not None and late.answer == RECORD_SUCCEEDED:
                    return Resolution(
                        ResolutionKind.SUCCEEDED, "늦게 도착한 성공 결과", EVIDENCE_LATE
                    )
                if late is not None and late.answer == RECORD_ENDED:
                    belief.absorb(elapsed, {FAILED: 1.0})
                    history.append(CheckResult("late_result", RECORD_ENDED, elapsed))
            if (
                self.policy.name is PolicyName.P2
                and self.records is not None
                and self.records.acknowledged(action.robot_id, key)
            ):
                return Resolution(ResolutionKind.SUCCEEDED, "수락(ack)을 완료로 간주", EVIDENCE_ACK)
            now = self.wall_clock()
            current = belief.at(elapsed)
            backups = self._backups(action, now)
            situation = Situation(
                skill=skill,
                belief=current,
                elapsed_sec=elapsed,
                review_sec=self.settings.review_sec,
                unsafe=self.costs.is_unsafe(skill),
                checks=self._checks(action, unavailable),
                retry_available=self._retry_available(action),
                retry_attempt_cost=self.costs.attempt_cost(skill, median),
                retry_duplicate_cost=self.costs.duplicate_cost(skill),
                backups=backups,
                deadline=self._deadline(action, belief, elapsed, now, backups),
                history=tuple(history),
                escalation_available=True,
            )
            choice = self.policy.decide(situation)
            emit(
                "recovery.decision",
                {
                    "task_id": task.task_id,
                    "robot_id": action.robot_id,
                    "policy": self.policy.name.value,
                    "elapsed_sec": round(elapsed, 3),
                    "belief": {state: round(value, 4) for state, value in current.items()},
                    **choice.to_dict(),
                },
            )
            for hook in self.hooks:
                hook(action, choice, current)
            if choice.deadline_at_risk and not reported_risk:
                reported_risk = True
                emit(
                    "mission.deadline_at_risk",
                    {
                        "task_id": task.task_id,
                        "reason": "latest commit passed with the outcome unknown",
                        "reported_by": "recovery_policy",
                    },
                )
            if choice.decision is Decision.WAIT:
                await self.sleep(self.settings.review_sec)
                continue
            if choice.decision is Decision.CHECK:
                outcome = await self._check(action, choice.target, belief, history, unavailable)
                if outcome is not None:
                    return outcome
                continue
            if choice.decision is Decision.RETRY:
                self.count_new_attempt(task)
                return Resolution(ResolutionKind.RETRY, choice.reason or "retry")
            if choice.decision is Decision.BACKUP:
                option = next((o for o in backups if o.robot_id == choice.target), None)
                self.count_new_attempt(task)
                return Resolution(
                    ResolutionKind.BACKUP,
                    choice.reason or "backup",
                    robot_id=choice.target,
                    staged=bool(option and option.staged),
                )
            return await self._escalate(action, emit, belief, history, choice)
        return Resolution(ResolutionKind.HELD, "결정 횟수 상한 도달")

    async def _check(
        self,
        action: UnknownAction,
        source_name: str,
        belief: _Belief,
        history: list[CheckResult],
        unavailable: dict[str, float],
    ) -> Resolution | None:
        settings = self.settings
        source = next(
            (
                s
                for s in (settings.record, settings.effect)
                if s is not None and s.name == source_name
            ),
            None,
        )
        if source is None:
            self._block(unavailable, source_name)
            return None
        if source.kind == "record" and self.records is not None:
            answer = await self.records.query(
                action.robot_id, action.task.idempotency_key, source.timeout_sec
            )
            result = answer.answer
            elapsed = self.clock() - action.accepted_at
            history.append(CheckResult(source.name, result, elapsed))
            if result == RECORD_SUCCEEDED and self._accepts(source, belief, elapsed, result):
                return Resolution(ResolutionKind.SUCCEEDED, "실행 기록: 성공 보고", EVIDENCE_RECORD)
            if result == RECORD_NONE:
                self._block(unavailable, source.name)
                return None  # no information; the belief is unchanged
            belief.absorb(elapsed, source.update(belief.at(elapsed), result))
            return None
        if source.kind == "effect" and self.observer is not None and action.postcondition:
            await self.sleep(self.timing.observe_sec)
            value = self.observer.observe(action.postcondition)
            elapsed = self.clock() - action.accepted_at
            if value is None:
                self._block(unavailable, source.name)
                history.append(CheckResult(source.name, RECORD_NONE, elapsed))
                return None
            result = EFFECT_TRUE if value else EFFECT_FALSE
            history.append(CheckResult(source.name, result, elapsed))
            if value and self._accepts(source, belief, elapsed, result):
                return Resolution(
                    ResolutionKind.SUCCEEDED, "관찰: 의도한 효과가 성립", EVIDENCE_OBSERVED
                )
            belief.absorb(elapsed, source.update(belief.at(elapsed), result))
            return None
        self._block(unavailable, source_name)
        return None

    def _accepts(self, source: CheckSource, belief: _Belief, elapsed: float, result: str) -> bool:
        """P5 accepts a success only when the posterior reaches the threshold; rules accept."""
        if self.policy.name is not PolicyName.P5:
            return True
        posterior = source.update(belief.at(elapsed), result)
        threshold = getattr(getattr(self.policy, "costs", None), "accept_threshold", 0.95)
        return posterior.get(SUCCEEDED, 0.0) >= threshold

    async def _escalate(
        self,
        action: UnknownAction,
        emit: Emit,
        belief: _Belief,
        history: list[CheckResult],
        choice: Choice,
    ) -> Resolution:
        task = action.task
        emit(
            "recovery.escalated",
            {"task_id": task.task_id, "robot_id": action.robot_id, "reason": choice.reason},
        )
        if self.escalation is None:
            return Resolution(ResolutionKind.HELD, f"사람 확인 대기: {choice.reason}")
        answer = await self.escalation.resolve(action.robot_id, task.task_id, task.idempotency_key)
        emit(
            "recovery.escalation_answered",
            {"task_id": task.task_id, "robot_id": action.robot_id, "answer": answer},
        )
        if answer == "succeeded":
            return Resolution(ResolutionKind.SUCCEEDED, "사람이 성공을 확인", EVIDENCE_HUMAN)
        if answer != "failed":
            return Resolution(ResolutionKind.HELD, "사람이 결과를 정하지 않음")
        # The person settled a failure: recover on the same robot, else on a backup.
        elapsed = self.clock() - action.accepted_at
        belief.absorb(elapsed, {FAILED: 1.0})
        history.append(CheckResult("human", RECORD_ENDED, elapsed))
        if self._retry_available(action):
            self.count_new_attempt(task)
            return Resolution(ResolutionKind.RETRY, "사람이 실패를 확인: 재시도")
        backups = self._backups(action, self.wall_clock())
        if backups and self.attempts_left(task) > 0:
            self.count_new_attempt(task)
            return Resolution(
                ResolutionKind.BACKUP,
                "사람이 실패를 확인: 대체 로봇",
                robot_id=backups[0].robot_id,
                staged=backups[0].staged,
            )
        return Resolution(ResolutionKind.FAILED, "사람이 실패를 확인, 복구 수단 없음")


def _chain_until(steps: Sequence[Any], task_id: str) -> list[Any]:
    """Steps of a recovery plan up to and including ``task_id`` (the dependents follow)."""
    chain = []
    for step in steps:
        chain.append(step)
        if step.task_id == task_id:
            break
    return chain
