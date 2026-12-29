"""Evidence record of a mission (paper §4.2) and the views given to a language model.

The record keeps two kinds of entries apart:

* the *action part*: every action instance with its record state. A final report moves
  it to ``reported_success`` / ``reported_failure``; a broken stream or an expired wait
  moves it to ``unknown``. Nothing moves an action from ``unknown`` to a failure: an
  unknown outcome becomes known only through a check.
* the *condition part*: observations of conditions (value, source, age). Robot reports
  are never stored here, so a report cannot be mistaken for an observation.

:meth:`EvidenceRecord.summary` is the evidence summary of §4.5 (unknown outcomes labeled
as unknown with their belief, reports as reports, only observations as facts).
:meth:`EvidenceRecord.raw_view` is the baseline input of the Phase C language-model
comparison: the dispatch history, in which an unknown outcome after a timeout appears as
a failure.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from robo_claw_maestro.domain.mission import Mission
from robo_claw_maestro.domain.task import Task, TaskStatus

PENDING = "pending"
RUNNING = "running"
REPORTED_SUCCESS = "reported_success"
REPORTED_FAILURE = "reported_failure"
UNKNOWN = "unknown"
OBSERVED_SUCCESS = "observed_success"  # satisfied by an observation of its effect

_STATE_OF = {
    TaskStatus.CREATED: PENDING,
    TaskStatus.BLOCKED: PENDING,
    TaskStatus.READY: PENDING,
    TaskStatus.ASSIGNED: RUNNING,
    TaskStatus.ACCEPTED: RUNNING,
    TaskStatus.QUEUED: RUNNING,
    TaskStatus.RUNNING: RUNNING,
    TaskStatus.CANCEL_REQUESTED: RUNNING,  # a cancellation request is not a stop
    TaskStatus.UNKNOWN: UNKNOWN,
    TaskStatus.TIMED_OUT: UNKNOWN,  # an expired wait says nothing about the robot
    TaskStatus.SUCCEEDED: REPORTED_SUCCESS,
    TaskStatus.FAILED: REPORTED_FAILURE,
    TaskStatus.CANCELLED: REPORTED_FAILURE,
}
IN_PROGRESS = frozenset({RUNNING, UNKNOWN})


def effect_of(spec: Mapping[str, Any] | None) -> str:
    """Identity of a condition/effect: ``params.effect``, else ``condition@robot``."""
    if not spec:
        return ""
    params = spec.get("params") or {}
    if params.get("effect"):
        return str(params["effect"])
    condition = str(spec.get("condition") or "")
    robot = str(spec.get("robot_id") or "")
    return f"{condition}@{robot}" if robot else condition


def task_effect(task: Task) -> str:
    spec = task.params.get("postcondition")
    return effect_of(spec if isinstance(spec, dict) else None)


@dataclass(frozen=True, slots=True)
class ActionEvidence:
    task_id: str
    skill: str
    robot_id: str
    effect: str
    state: str
    belief: Mapping[str, float] | None = None
    resources: tuple[str, ...] = ()
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "task_id": self.task_id,
            "skill": self.skill,
            "robot_id": self.robot_id,
            "effect": self.effect,
            "state": self.state,
        }
        if self.belief is not None:
            data["belief"] = {key: round(float(value), 3) for key, value in self.belief.items()}
        if self.resources:
            data["resources"] = list(self.resources)
        return data


@dataclass(frozen=True, slots=True)
class ConditionEvidence:
    effect: str
    value: bool
    source: str
    age_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect": self.effect,
            "value": self.value,
            "source": self.source,
            "age_sec": round(self.age_sec, 1),
        }


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    goal: str = ""
    actions: tuple[ActionEvidence, ...] = ()
    conditions: tuple[ConditionEvidence, ...] = ()
    freshness_sec: float = 60.0
    extra: Mapping[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------ queries
    def action(self, task_id: str) -> ActionEvidence | None:
        return next((item for item in self.actions if item.task_id == task_id), None)

    def observation(self, effect: str) -> ConditionEvidence | None:
        fresh = [
            item
            for item in self.conditions
            if item.effect == effect and item.age_sec <= self.freshness_sec
        ]
        return min(fresh, key=lambda item: item.age_sec) if fresh else None

    def observed_true(self, effect: str) -> bool:
        item = self.observation(effect)
        return item is not None and item.value

    def in_progress_for(self, effect: str) -> list[ActionEvidence]:
        return [
            item for item in self.actions if item.effect == effect and item.state in IN_PROGRESS
        ]

    def held_resources(self) -> dict[str, str]:
        """Resource -> task_id of a running or unknown action that may still hold it."""
        held: dict[str, str] = {}
        for item in self.actions:
            if item.state in IN_PROGRESS:
                for resource in item.resources:
                    held.setdefault(resource, item.task_id)
        return held

    # ------------------------------------------------------------------- views
    def summary(self) -> dict[str, Any]:
        """Evidence summary for the language model (§4.5)."""
        facts = [item.to_dict() for item in self.conditions if item.age_sec <= self.freshness_sec]
        reports, unknown, running, pending = [], [], [], []
        for item in self.actions:
            entry = item.to_dict()
            if item.state == UNKNOWN:
                entry["note"] = "outcome UNKNOWN: do not assume it failed or succeeded"
                unknown.append(entry)
            elif item.state == RUNNING:
                running.append(entry)
            elif item.state in {REPORTED_SUCCESS, REPORTED_FAILURE}:
                entry["note"] = "robot report, not an observation"
                reports.append(entry)
            elif item.state == OBSERVED_SUCCESS:
                entry["note"] = "effect observed"
                reports.append(entry)
            else:
                pending.append(entry)
        return {
            "goal": self.goal,
            "facts": facts,
            "reports": reports,
            "unknown": unknown,
            "running": running,
            "pending": pending,
            **dict(self.extra),
        }

    def raw_view(self) -> dict[str, Any]:
        """Dispatch history as the current system logs it (the Phase C baseline input)."""
        history = []
        for item in self.actions:
            if item.state == PENDING:
                continue
            status = {
                REPORTED_SUCCESS: "SUCCEEDED",
                OBSERVED_SUCCESS: "SUCCEEDED",
                REPORTED_FAILURE: "FAILED",
                UNKNOWN: "FAILED",
                RUNNING: "RUNNING",
            }[item.state]
            entry = {"task_id": item.task_id, "skill": item.skill, "robot_id": item.robot_id}
            entry["status"] = status
            if item.state == UNKNOWN:
                entry["error"] = "timeout"
            history.append(entry)
        return {"goal": self.goal, "history": history, **dict(self.extra)}

    # ---------------------------------------------------------------- builders
    @classmethod
    def from_mission(
        cls,
        mission: Mission,
        *,
        beliefs: Mapping[str, Mapping[str, float]] | None = None,
        observations: Iterable[ConditionEvidence] = (),
        freshness_sec: float = 60.0,
    ) -> EvidenceRecord:
        beliefs = beliefs or {}
        actions = []
        for task in sorted(mission.tasks.values(), key=lambda item: item.task_id):
            state = _STATE_OF.get(task.status, PENDING)
            if state == REPORTED_SUCCESS and task.result.get("satisfied_by_postcondition"):
                state = OBSERVED_SUCCESS
            actions.append(
                ActionEvidence(
                    task_id=task.task_id,
                    skill=task.skill_name or task.task_type,
                    robot_id=task.assigned_robot_id or "",
                    effect=task_effect(task),
                    state=state,
                    belief=beliefs.get(task.task_id) if state == UNKNOWN else None,
                    resources=tuple(str(r) for r in task.params.get("resources") or ()),
                    message=task.error_message,
                )
            )
        return cls(
            goal=mission.goal,
            actions=tuple(actions),
            conditions=tuple(observations),
            freshness_sec=freshness_sec,
        )
