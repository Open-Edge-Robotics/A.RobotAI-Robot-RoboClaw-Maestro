"""Mission deadlines and the decision times derived from them.

Terms (see docs/MISSION_DEADLINE_CHANGES.md):

* deadline  - a point in time. ``t_D``: the mission goal must be observed true by then.
* timeout   - a duration measured from an event (dispatch latency, check timeout, ...).
* threshold - a bound on a probability (duration quantile ``q``, confirmation ``delta``).

For a task whose outcome is not final, a *recovery plan* re-runs it on a backup robot.
Its lead time is ``L = latency + sum of step durations at quantile q + observation``;
the plan must be committed by ``t_commit = t_D - L - margin`` and a check that should
inform that decision must start by ``t_check = t_commit - check_timeout``.

This module only computes and reports these times. It never dispatches, cancels, or
changes a task: the decision itself (wait / check / backup / escalate) is left to the
operator or to a later recovery policy.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import NormalDist
from typing import Any, Protocol

from robo_claw_maestro.domain.mission import Mission, MissionStatus
from robo_claw_maestro.domain.robot import Robot
from robo_claw_maestro.domain.task import Task, TaskStatus

DEADLINE_KEY = "deadline_at"

# Dispatched to a robot and not final: the coordinator is waiting on the outcome.
REVIEWED_STATUSES = frozenset(
    {
        TaskStatus.ASSIGNED,
        TaskStatus.ACCEPTED,
        TaskStatus.QUEUED,
        TaskStatus.RUNNING,
        TaskStatus.UNKNOWN,
        TaskStatus.TIMED_OUT,
    }
)
_FINISHED_MISSION = frozenset(
    {
        MissionStatus.SUCCEEDED,
        MissionStatus.PARTIALLY_SUCCEEDED,
        MissionStatus.FAILED,
        MissionStatus.CANCELLED,
    }
)


# --------------------------------------------------------------------- deadline
def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def mission_deadline(mission: Mission) -> datetime | None:
    """``t_D`` stored in ``mission.constraints['deadline_at']`` (ISO 8601), if any."""
    raw = mission.constraints.get(DEADLINE_KEY)
    if not raw:
        return None
    if isinstance(raw, datetime):
        return _aware(raw)
    return _aware(datetime.fromisoformat(str(raw)))


def set_mission_deadline(
    mission: Mission,
    *,
    deadline_at: datetime | None = None,
    within_sec: float | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """Set ``t_D`` as an absolute time, or as ``now + within_sec``; neither clears it."""
    if deadline_at is not None and within_sec is not None:
        raise ValueError("give either deadline_at or within_sec, not both")
    if within_sec is not None:
        if not within_sec > 0:
            raise ValueError("within_sec must be positive")
        deadline_at = (now or datetime.now(UTC)) + timedelta(seconds=within_sec)
    if deadline_at is None:
        mission.constraints.pop(DEADLINE_KEY, None)
        return None
    deadline_at = _aware(deadline_at)
    mission.constraints[DEADLINE_KEY] = deadline_at.isoformat()
    return deadline_at


# ----------------------------------------------------------------------- timing
@dataclass(frozen=True, slots=True)
class TimingSettings:
    """Timeouts and thresholds used to derive decision times (all seconds)."""

    dispatch_latency_sec: float = 1.0  # l: upper bound, command sent -> accepted
    observe_sec: float = 2.0  # observation that confirms the goal after the plan
    margin_sec: float = 5.0  # m: reserve beyond L, at least the review interval
    check_timeout_sec: float = 4.0  # tau_chk: longest a check may take
    duration_quantile: float = 0.95  # q
    confirm_delta: float = 0.05  # delta: unsafe retry needs P(failed or stopped) >= 1 - delta

    def __post_init__(self) -> None:
        for name in ("dispatch_latency_sec", "observe_sec", "margin_sec", "check_timeout_sec"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must not be negative")
        if not 0 < self.duration_quantile < 1:
            raise ValueError("duration_quantile must be in (0, 1)")
        if not 0 < self.confirm_delta < 1:
            raise ValueError("confirm_delta must be in (0, 1)")


def retry_confirmed(belief: Mapping[str, float], delta: float) -> bool:
    """A new attempt of an unsafe-to-repeat skill is allowed only past this threshold."""
    ended = float(belief.get("failed", 0.0)) + float(belief.get("stopped", 0.0))
    return ended >= 1.0 - delta


# -------------------------------------------------------------------- durations
class DurationEstimator(Protocol):
    def duration(self, robot_id: str, skill_name: str, quantile: float) -> float | None:
        """Duration bound in seconds at ``quantile``, or ``None`` when unknown."""


@dataclass(frozen=True, slots=True)
class FixedDurations:
    """Configured durations keyed ``robot|skill`` with a ``*|skill`` fallback.

    Values are taken as already conservative; the quantile is ignored.
    """

    values: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for key, value in self.values.items():
            if "|" not in key:
                raise ValueError(f"duration key must be 'robot|skill' or '*|skill': {key}")
            if not float(value) >= 0:
                raise ValueError(f"duration must not be negative: {key}")

    def duration(self, robot_id: str, skill_name: str, quantile: float) -> float | None:
        for key in (f"{robot_id}|{skill_name}", f"*|{skill_name}"):
            if key in self.values:
                return float(self.values[key])
        return None

    @classmethod
    def from_json(cls, raw: str) -> FixedDurations:
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise ValueError("skill durations must be a JSON object")
        return cls({str(key): float(value) for key, value in data.items()})


@dataclass(frozen=True, slots=True)
class ModelDurations:
    """Success-duration quantiles from a fitted outcome model (experiment fit-model)."""

    model: Any  # robo_claw_maestro.experiment.outcome_model.OutcomeModel

    def duration(self, robot_id: str, skill_name: str, quantile: float) -> float | None:
        try:
            params = self.model.lookup(robot_id, skill_name)
        except KeyError:
            return None
        dist = params.durations["succeeded"]
        return math.exp(dist.mu + dist.sigma * NormalDist().inv_cdf(quantile))

    @classmethod
    def load(cls, path: str | Path) -> ModelDurations:
        from robo_claw_maestro.experiment.outcome_model import OutcomeModel

        return cls(OutcomeModel.from_dict(json.loads(Path(path).read_text(encoding="utf-8"))))


@dataclass(frozen=True, slots=True)
class ChainedDurations:
    """First estimator that knows the duration wins (e.g. measured model, then config)."""

    estimators: Sequence[DurationEstimator]

    def duration(self, robot_id: str, skill_name: str, quantile: float) -> float | None:
        for estimator in self.estimators:
            value = estimator.duration(robot_id, skill_name, quantile)
            if value is not None:
                return value
        return None


# ------------------------------------------------------------- decision times
@dataclass(frozen=True, slots=True)
class PlanStep:
    task_id: str
    robot_id: str
    skill_name: str


def lead_time(
    steps: Sequence[PlanStep], estimator: DurationEstimator, timing: TimingSettings
) -> float | None:
    """``L = latency + sum of step durations at q + observation``; ``None`` if any is unknown.

    Summing per-step quantiles bounds the quantile of the sum from above, so ``L`` is
    conservative when steps are not perfectly correlated.
    """
    total = timing.dispatch_latency_sec + timing.observe_sec
    for step in steps:
        value = estimator.duration(step.robot_id, step.skill_name, timing.duration_quantile)
        if value is None:
            return None
        total += value
    return total


def decision_times(
    deadline: datetime, lead_sec: float, timing: TimingSettings
) -> tuple[datetime, datetime]:
    """``(t_commit, t_check)`` for a plan with lead time ``lead_sec``."""
    commit = deadline - timedelta(seconds=lead_sec + timing.margin_sec)
    return commit, commit - timedelta(seconds=timing.check_timeout_sec)


def _robot_of(task: Task, planned: Mapping[str, Any]) -> str:
    return str(task.assigned_robot_id or planned.get(task.task_id) or "")


def _skill_of(task: Task) -> str:
    return task.skill_name or task.task_type


def recovery_steps(mission: Mission, task: Task, backup_robot_id: str) -> list[PlanStep]:
    """Steps a backup robot needs to establish the mission goal in place of ``task``.

    The backup repeats the run of tasks that the original robot executed up to and
    including ``task`` (for example ``navigate_to`` then ``clear_table``), because their
    effects are specific to that robot. It then also runs every unfinished task that
    depends on ``task``; those assigned to the original robot move to the backup.
    """
    planned = mission.constraints.get("planned_robots") or {}
    original = _robot_of(task, planned)
    chain = [task]
    current = task
    while len(current.depends_on) == 1:
        parent = mission.tasks.get(next(iter(current.depends_on)))
        if parent is None or _robot_of(parent, planned) != original:
            break
        chain.insert(0, parent)
        current = parent
    steps = [PlanStep(item.task_id, backup_robot_id, _skill_of(item)) for item in chain]
    seen = {item.task_id for item in chain}
    frontier = [task.task_id]
    while frontier:
        source = frontier.pop(0)
        for item in sorted(mission.tasks.values(), key=lambda t: t.task_id):
            if item.task_id in seen or source not in item.depends_on or item.is_terminal:
                continue
            seen.add(item.task_id)
            robot = _robot_of(item, planned)
            steps.append(
                PlanStep(
                    item.task_id,
                    backup_robot_id if robot in {"", original} else robot,
                    _skill_of(item),
                )
            )
            frontier.append(item.task_id)
    return steps


@dataclass(frozen=True, slots=True)
class RecoveryOption:
    backup_robot_id: str
    lead_time_sec: float
    commit_at: datetime
    check_at: datetime
    steps: tuple[PlanStep, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_robot_id": self.backup_robot_id,
            "lead_time_sec": round(self.lead_time_sec, 3),
            "commit_at": self.commit_at.isoformat(),
            "check_at": self.check_at.isoformat(),
            "steps": [f"{s.robot_id}:{s.skill_name}" for s in self.steps],
        }


@dataclass(frozen=True, slots=True)
class DeadlineNotice:
    """One event to publish; ``kind`` is the event type."""

    kind: str
    task_id: str | None
    payload: dict[str, Any]


class DeadlineMonitor:
    """Derives decision times for missions with a deadline and reports when they pass.

    Notices (each published once per task attempt, or once per mission):

    * ``task.deadline_check_due``   - the latest check time is reached at the next review.
    * ``task.deadline_commit_due``  - the latest commit time is reached at the next review.
    * ``mission.deadline_at_risk``  - a task is not final and no backup plan can still be
      committed in time (or none is known); report now instead of at ``t_D``.
    * ``mission.deadline_missed``   - ``t_D`` passed and the mission is not finished.
    """

    def __init__(
        self,
        estimator: DurationEstimator,
        timing: TimingSettings | None = None,
    ) -> None:
        self._estimator = estimator
        self.timing = timing or TimingSettings()
        self._sent: dict[str, set[tuple[str, str, int]]] = {}

    @property
    def estimator(self) -> DurationEstimator:
        return self._estimator

    def forget(self, mission_id: str) -> None:
        self._sent.pop(mission_id, None)

    def options(
        self, mission: Mission, task: Task, robots: Iterable[Robot], deadline: datetime
    ) -> list[RecoveryOption]:
        """Feasible-in-principle backup plans, latest commit time first."""
        planned = mission.constraints.get("planned_robots") or {}
        original = _robot_of(task, planned)
        result = []
        for robot in robots:
            if robot.robot_id == original:
                continue
            steps = recovery_steps(mission, task, robot.robot_id)
            needed = {s.skill_name for s in steps if s.robot_id == robot.robot_id}
            if not robot.is_eligible(needed):
                continue
            lead = lead_time(steps, self._estimator, self.timing)
            if lead is None:
                continue
            commit, check = decision_times(deadline, lead, self.timing)
            result.append(RecoveryOption(robot.robot_id, lead, commit, check, tuple(steps)))
        return sorted(result, key=lambda option: option.commit_at, reverse=True)

    def review(
        self,
        mission: Mission,
        robots: Iterable[Robot],
        *,
        now: datetime | None = None,
        review_interval_sec: float = 0.0,
    ) -> tuple[list[DeadlineNotice], dict[str, Any]]:
        """Return new notices and a snapshot of the decision times for ``mission``."""
        deadline = mission_deadline(mission)
        if deadline is None:
            return [], {}
        now = _aware(now or datetime.now(UTC))
        horizon = now + timedelta(seconds=review_interval_sec)
        sent = self._sent.setdefault(mission.mission_id, set())
        robots = list(robots)
        notices: list[DeadlineNotice] = []
        base = {"deadline_at": deadline.isoformat()}

        def once(kind: str, task: Task | None, payload: dict[str, Any]) -> None:
            key = (kind, task.task_id if task else "", task.attempt_count if task else 0)
            if key in sent:
                return
            sent.add(key)
            notices.append(
                DeadlineNotice(kind, task.task_id if task else None, {**base, **payload})
            )

        snapshot: dict[str, Any] = {
            **base,
            "remaining_sec": round((deadline - now).total_seconds(), 3),
            "timing": {
                "dispatch_latency_sec": self.timing.dispatch_latency_sec,
                "observe_sec": self.timing.observe_sec,
                "margin_sec": self.timing.margin_sec,
                "check_timeout_sec": self.timing.check_timeout_sec,
                "duration_quantile": self.timing.duration_quantile,
                "confirm_delta": self.timing.confirm_delta,
            },
            "tasks": {},
        }
        if mission.status in _FINISHED_MISSION:
            return notices, snapshot
        if now >= deadline:
            once("mission.deadline_missed", None, {"status": mission.status.value})
        for task in sorted(mission.tasks.values(), key=lambda t: t.task_id):
            if task.status not in REVIEWED_STATUSES:
                continue
            options = self.options(mission, task, robots, deadline)
            detail = {
                "status": task.status.value,
                "robot_id": task.assigned_robot_id or "",
                "attempt": task.attempt_count,
                "response_timeout_sec": task.timeout_sec,
                "options": [option.to_dict() for option in options],
            }
            snapshot["tasks"][task.task_id] = detail
            best = options[0] if options else None
            info = {"task_status": task.status.value, "robot_id": task.assigned_robot_id or ""}
            if best is None:
                once(
                    "mission.deadline_at_risk",
                    task,
                    {**info, "reason": "no backup plan with known durations"},
                )
                continue
            info["recovery"] = best.to_dict()
            if best.commit_at < now:
                once("mission.deadline_at_risk", task, {**info, "reason": "latest commit passed"})
            elif best.commit_at <= horizon:
                once("task.deadline_commit_due", task, info)
            if best.check_at <= horizon:
                once("task.deadline_check_due", task, info)
        return notices, snapshot

    def finished(self, mission: Mission, *, now: datetime | None = None) -> DeadlineNotice | None:
        """``mission.deadline_met`` or ``mission.deadline_missed`` when the run ends."""
        deadline = mission_deadline(mission)
        if deadline is None:
            return None
        end = _aware(mission.finished_at or now or datetime.now(UTC))
        met = end <= deadline and mission.status is MissionStatus.SUCCEEDED
        self.forget(mission.mission_id)
        return DeadlineNotice(
            "mission.deadline_met" if met else "mission.deadline_missed",
            None,
            {
                "deadline_at": deadline.isoformat(),
                "finished_at": end.isoformat(),
                "status": mission.status.value,
                "slack_sec": round((deadline - end).total_seconds(), 3),
            },
        )
