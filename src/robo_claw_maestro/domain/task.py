"""Task model and deterministic state transitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

from .event import DomainEvent


class TaskStatus(StrEnum):
    CREATED = "CREATED"
    BLOCKED = "BLOCKED"
    READY = "READY"
    ASSIGNED = "ASSIGNED"
    ACCEPTED = "ACCEPTED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"
    UNKNOWN = "UNKNOWN"


_TERMINAL = frozenset({TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED})
_ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.CREATED: frozenset(
        {
            TaskStatus.BLOCKED,
            TaskStatus.READY,
            TaskStatus.CANCEL_REQUESTED,
            TaskStatus.TIMED_OUT,
        }
    ),
    TaskStatus.BLOCKED: frozenset(
        {TaskStatus.READY, TaskStatus.CANCEL_REQUESTED, TaskStatus.TIMED_OUT}
    ),
    TaskStatus.READY: frozenset(
        {
            TaskStatus.ASSIGNED,
            TaskStatus.CANCEL_REQUESTED,
            TaskStatus.TIMED_OUT,
            # A PPA postcondition already holds: the goal is met without dispatching.
            TaskStatus.SUCCEEDED,
        }
    ),
    TaskStatus.ASSIGNED: frozenset(
        {
            TaskStatus.ACCEPTED,
            TaskStatus.QUEUED,
            TaskStatus.UNKNOWN,
            TaskStatus.CANCEL_REQUESTED,
            TaskStatus.TIMED_OUT,
        }
    ),
    TaskStatus.ACCEPTED: frozenset(
        {
            TaskStatus.QUEUED,
            TaskStatus.RUNNING,
            TaskStatus.UNKNOWN,
            TaskStatus.CANCEL_REQUESTED,
            TaskStatus.TIMED_OUT,
        }
    ),
    TaskStatus.QUEUED: frozenset(
        {
            TaskStatus.RUNNING,
            TaskStatus.CANCEL_REQUESTED,
            TaskStatus.UNKNOWN,
            TaskStatus.TIMED_OUT,
        }
    ),
    TaskStatus.RUNNING: frozenset(
        {
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCEL_REQUESTED,
            TaskStatus.TIMED_OUT,
            TaskStatus.UNKNOWN,
        }
    ),
    TaskStatus.CANCEL_REQUESTED: frozenset(
        {TaskStatus.CANCELLED, TaskStatus.UNKNOWN, TaskStatus.FAILED}
    ),
    TaskStatus.TIMED_OUT: frozenset({TaskStatus.UNKNOWN, TaskStatus.READY, TaskStatus.FAILED}),
    TaskStatus.UNKNOWN: frozenset(
        {
            TaskStatus.READY,
            TaskStatus.ASSIGNED,
            TaskStatus.RUNNING,
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCEL_REQUESTED,
        }
    ),
    TaskStatus.SUCCEEDED: frozenset(),
    TaskStatus.FAILED: frozenset({TaskStatus.READY}),
    TaskStatus.CANCELLED: frozenset(),
}


class InvalidTaskTransition(ValueError):
    """Raised when a task state transition is not allowed."""


@dataclass(slots=True)
class Task:
    task_id: str
    mission_id: str
    instruction: str
    task_type: str = "instruction"
    skill_name: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    required_capabilities: set[str] = field(default_factory=set)
    depends_on: set[str] = field(default_factory=set)
    assigned_robot_id: str | None = None
    priority: int = 0
    deadline: datetime | None = None
    timeout_sec: float = 300.0
    max_attempts: int = 1
    attempt_count: int = 0
    attempted_robot_ids: set[str] = field(default_factory=set)
    idempotency_key: str = ""
    status: TaskStatus = TaskStatus.CREATED
    progress: int = 0
    result: dict[str, Any] = field(default_factory=dict)
    error_code: str = ""
    error_message: str = ""
    cycle: int = 1
    rerun: int = 0
    _events: list[DomainEvent] = field(default_factory=list, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.task_id.strip():
            raise ValueError("task_id must not be empty")
        if not self.mission_id.strip():
            raise ValueError("mission_id must not be empty")
        if not self.instruction.strip():
            raise ValueError("instruction must not be empty")
        if self.timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if not 0 <= self.progress <= 100:
            raise ValueError("progress must be between 0 and 100")
        if self.task_id in self.depends_on:
            raise ValueError("task must not depend on itself")

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL

    def transition_to(self, new_status: TaskStatus) -> None:
        if new_status == self.status:
            return
        if new_status not in _ALLOWED_TRANSITIONS[self.status]:
            raise InvalidTaskTransition(
                f"invalid task transition: {self.task_id} {self.status} -> {new_status}"
            )
        previous = self.status
        self.status = new_status
        self._events.append(
            DomainEvent.create(
                event_type="task.status_changed",
                aggregate_type="task",
                aggregate_id=self.task_id,
                payload={
                    "mission_id": self.mission_id,
                    "from": previous.value,
                    "to": new_status.value,
                    # Attempt identity, so execution durations and outcomes can be
                    # extracted per robot and skill (experiment/attempts.py).
                    "robot_id": self.assigned_robot_id or "",
                    "skill_name": self.skill_name,
                    "attempt": self.attempt_count,
                    "error_code": self.error_code,
                },
                correlation_id=self.mission_id,
            )
        )
        if new_status == TaskStatus.SUCCEEDED:
            self.progress = 100
        if new_status in (TaskStatus.FAILED, TaskStatus.CANCELLED):
            self.assigned_robot_id = self.assigned_robot_id

    def pull_events(self) -> list[DomainEvent]:
        events, self._events = self._events, []
        return events

    def mark_satisfied(self, reason: str) -> None:
        """Record that the task's postcondition holds, so its goal is already met.

        Used for PPA trees (book §3.1/§3.5): a waiting, failed or ``UNKNOWN`` task whose
        postcondition is observed true becomes SUCCEEDED without (re)dispatching. A task
        still in flight cannot be marked; its own result decides.
        """
        if self.status is TaskStatus.SUCCEEDED:
            return
        if self.status in {
            TaskStatus.CREATED,
            TaskStatus.BLOCKED,
            TaskStatus.FAILED,
            TaskStatus.TIMED_OUT,
        }:
            self.transition_to(TaskStatus.READY)
        if self.status not in {TaskStatus.READY, TaskStatus.UNKNOWN}:
            raise InvalidTaskTransition(
                f"task {self.task_id} cannot be marked satisfied from {self.status}"
            )
        self.transition_to(TaskStatus.SUCCEEDED)
        self.result = {"satisfied_by_postcondition": True, "reason": reason}
        self.error_code = ""
        self.error_message = ""

    def assign(self, robot_id: str) -> None:
        if not robot_id.strip():
            raise ValueError("robot_id must not be empty")
        self.assigned_robot_id = robot_id
        self.transition_to(TaskStatus.ASSIGNED)

    def start_attempt(self) -> None:
        if not self.assigned_robot_id:
            raise ValueError(f"task {self.task_id} must be assigned before execution")
        if self.attempt_count >= self.max_attempts:
            raise ValueError(f"task {self.task_id} exhausted its retry budget")
        self.attempt_count += 1
        if self.status == TaskStatus.READY:
            self.transition_to(TaskStatus.ASSIGNED)
        if self.status == TaskStatus.ASSIGNED:
            self.transition_to(TaskStatus.ACCEPTED)
        if self.status == TaskStatus.ACCEPTED:
            self.transition_to(TaskStatus.RUNNING)

    def update_progress(self, progress: int) -> None:
        if self.status not in (TaskStatus.ACCEPTED, TaskStatus.QUEUED, TaskStatus.RUNNING):
            raise InvalidTaskTransition(f"cannot update progress while task is {self.status}")
        if not 0 <= progress <= 100:
            raise ValueError("progress must be between 0 and 100")
        self.progress = progress

    def can_retry(self) -> bool:
        return self.attempt_count < self.max_attempts and self.status in {
            TaskStatus.FAILED,
            TaskStatus.TIMED_OUT,
            TaskStatus.UNKNOWN,
        }

    def reset_for_cycle(self, cycle: int) -> None:
        """Return a finished task to CREATED for the next behavior-tree cycle."""
        if cycle <= self.cycle:
            raise ValueError("cycle must increase")
        self.cycle = cycle
        self._reset({"cycle": cycle})

    def reset_for_rerun(self, rerun: int) -> None:
        """Return a finished task to CREATED so an operator can run the mission again."""
        if rerun <= self.rerun:
            raise ValueError("rerun must increase")
        self.rerun = rerun
        self.cycle = 1
        self._reset({"rerun": rerun})

    def _reset(self, detail: dict[str, int]) -> None:
        previous = self.status
        self.status = TaskStatus.CREATED
        self.assigned_robot_id = None
        self.attempt_count = 0
        self.attempted_robot_ids = set()
        self.idempotency_key = ""
        self.progress = 0
        self.result = {}
        self.error_code = ""
        self.error_message = ""
        self._events.append(
            DomainEvent.create(
                event_type="task.status_changed",
                aggregate_type="task",
                aggregate_id=self.task_id,
                payload={
                    "mission_id": self.mission_id,
                    "from": previous.value,
                    "to": TaskStatus.CREATED.value,
                    **detail,
                },
                correlation_id=self.mission_id,
            )
        )

    def prepare_retry(self) -> None:
        if not self.can_retry():
            raise ValueError(f"task {self.task_id} cannot be retried")
        self.transition_to(TaskStatus.READY)
        self.assigned_robot_id = None
        self.error_code = ""
        self.error_message = ""
        self.progress = 0
