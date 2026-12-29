"""Sources of evidence about actions whose outcome is unknown (paper §4.2, §4.4).

The recovery policy settles an unknown outcome only through evidence:

* :class:`ExecutionRecordSource` - the robot's own execution record for the original
  command identifier (a *report*, not an observation of the world);
* :class:`ConditionObserver` - a fresh observation of a condition such as the intended
  effect of the action (a *fact* with a known error rate);
* :class:`EscalationHandler` - a person who settles the outcome.

All three are optional. Without them the policy can only wait, retry, back up, or hold.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

# Answers of an execution-record query, as the recovery policy sees them.
RECORD_RUNNING = "running"  # accepted, queued or running on the robot
RECORD_SUCCEEDED = "succeeded"  # the robot reports success (a report, not a fact)
RECORD_ENDED = "ended"  # the robot reports failure, cancellation or a stop
RECORD_NONE = "none"  # no usable answer: unreachable, timeout, or record lost


@dataclass(frozen=True, slots=True)
class RecordAnswer:
    """The robot's record of one command, mapped to the policy's answer classes."""

    answer: str
    message: str = ""
    error_code: str = ""
    result: dict[str, Any] = field(default_factory=dict)


class ExecutionRecordSource(Protocol):
    async def query(self, robot_id: str, idempotency_key: str, timeout_sec: float) -> RecordAnswer:
        """Ask the robot for its record of ``idempotency_key``; never raises."""

    def late_result(self, robot_id: str, idempotency_key: str) -> RecordAnswer | None:
        """A final result that arrived after the transport error, if any."""

    def acknowledged(self, robot_id: str, idempotency_key: str) -> bool:
        """True when the robot acknowledged (accepted) the command."""


class ConditionObserver(Protocol):
    def observe(self, spec: dict[str, Any]) -> bool | None:
        """Fresh observation of a condition spec; ``None`` when no observer can see it."""

    def resource_free(self, resource: str) -> bool | None:
        """Whether no robot holds ``resource`` now; ``None`` when unknown."""


class EscalationHandler(Protocol):
    async def resolve(self, robot_id: str, task_id: str, idempotency_key: str) -> str:
        """A person settles the outcome: ``succeeded``, ``failed``, or ``""`` (no answer)."""


def map_record_status(status: str) -> str:
    """Map a FleetControl TaskUpdate status to an answer class."""
    value = status.upper()
    if value in {"ACCEPTED", "QUEUED", "RUNNING"}:
        return RECORD_RUNNING
    if value == "SUCCEEDED":
        return RECORD_SUCCEEDED
    if value in {"FAILED", "CANCELLED", "TIMED_OUT"}:
        return RECORD_ENDED
    return RECORD_NONE
