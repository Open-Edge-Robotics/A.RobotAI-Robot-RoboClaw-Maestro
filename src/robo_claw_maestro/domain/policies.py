"""Deterministic fleet scheduling safety policies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .robot import Robot, RobotConnectionState
from .task import Task


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    allowed: bool
    reason: str


class SchedulingSafetyPolicy:
    def __init__(
        self,
        *,
        motion_battery_threshold: float = 20.0,
        pose_max_age_sec: float = 5.0,
        battery_exempt_robot_ids: frozenset[str] | set[str] = frozenset(),
        running_battery_halt_pct: float | None = None,
    ) -> None:
        if not 0 <= motion_battery_threshold <= 100:
            raise ValueError("motion battery threshold must be between 0 and 100")
        if pose_max_age_sec <= 0:
            raise ValueError("pose max age must be positive")
        if running_battery_halt_pct is None:
            # Start at >= threshold, halt only below threshold - 5: a hysteresis band
            # so a robot hovering at the start threshold does not start and stop in turn.
            running_battery_halt_pct = max(0.0, motion_battery_threshold - 5.0)
        if not 0 <= running_battery_halt_pct <= motion_battery_threshold:
            raise ValueError("running battery halt level must be between 0 and the start threshold")
        self._battery_threshold = motion_battery_threshold
        self._running_halt = running_battery_halt_pct
        self._pose_max_age = timedelta(seconds=pose_max_age_sec)
        # Robots whose battery reading is known to be broken (operator setting).
        self._battery_exempt = frozenset(battery_exempt_robot_ids)

    def evaluate(self, robot: Robot, task: Task, *, now: datetime | None = None) -> PolicyDecision:
        if robot.connection_state is not RobotConnectionState.ONLINE:
            return PolicyDecision(False, f"connection_state={robot.connection_state.value}")
        if not robot.has_capabilities(task.required_capabilities):
            missing = sorted(task.required_capabilities - set(robot.capabilities))
            return PolicyDecision(False, f"missing_capabilities={missing}")
        requested_map = str(task.params.get("map_id", ""))
        if requested_map and robot.map_id != requested_map:
            return PolicyDecision(False, f"map_mismatch={robot.map_id or 'unknown'}")
        requested_version = str(task.params.get("map_version", ""))
        if requested_version and robot.map_version != requested_version:
            return PolicyDecision(False, f"map_version_mismatch={robot.map_version or 'unknown'}")
        requested_frame = str(task.params.get("frame_id", ""))
        if requested_frame and robot.frame_id != requested_frame:
            return PolicyDecision(False, f"frame_mismatch={robot.frame_id or 'unknown'}")

        capabilities = [robot.capabilities[name] for name in task.required_capabilities]
        motion = _is_motion(task, capabilities)
        if (
            motion
            and robot.robot_id not in self._battery_exempt
            and (
                robot.battery_percentage is None
                or robot.battery_percentage < self._battery_threshold
            )
        ):
            return PolicyDecision(False, "battery_below_motion_threshold")

        failed_requirements = _failed_requirements(robot, capabilities)
        if failed_requirements:
            return PolicyDecision(False, f"unhealthy_requirements={failed_requirements}")

        location_task = all(key in task.params for key in ("x", "y"))
        if location_task:
            if robot.pose is None or robot.last_seen_at is None:
                return PolicyDecision(False, "pose_unavailable")
            observed = robot.last_seen_at
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=UTC)
            if (now or datetime.now(UTC)) - observed > self._pose_max_age:
                return PolicyDecision(False, "pose_stale")
        return PolicyDecision(True, "safety_policy_allowed")

    def evaluate_running(self, robot: Robot, task: Task) -> PolicyDecision:
        """Decide whether a command already running on ``robot`` may continue.

        Checked on every behavior-tree tick while the command is in flight (book §3.4:
        a safety condition left of a running action is re-evaluated each tick). The
        battery level that stops motion is lower than the level that starts it, so the
        two thresholds form a hysteresis band. A lost link is not a halt reason: the
        transport already reports the command as ``UNKNOWN``.
        """
        if robot.connection_state is RobotConnectionState.ESTOPPED:
            return PolicyDecision(False, "connection_state=ESTOPPED")
        capabilities = [
            robot.capabilities[name]
            for name in task.required_capabilities
            if name in robot.capabilities
        ]
        if (
            _is_motion(task, capabilities)
            and robot.robot_id not in self._battery_exempt
            and robot.battery_percentage is not None
            and robot.battery_percentage < self._running_halt
        ):
            return PolicyDecision(
                False,
                f"battery_below_running_halt_level={robot.battery_percentage:g}"
                f"<{self._running_halt:g}",
            )
        failed_requirements = _failed_requirements(robot, capabilities)
        if failed_requirements:
            return PolicyDecision(False, f"unhealthy_requirements={failed_requirements}")
        return PolicyDecision(True, "running_safety_allowed")


_MOTION_SKILLS = frozenset({"navigate", "navigate_to", "follow_waypoints", "move"})


def _is_motion(task: Task, capabilities) -> bool:
    return (
        bool(task.params.get("motion"))
        or task.skill_name in _MOTION_SKILLS
        or bool(task.required_capabilities & _MOTION_SKILLS)
        or any(capability.risk_level in {"motion", "dangerous"} for capability in capabilities)
    )


def _failed_requirements(robot: Robot, capabilities) -> list[str]:
    required = {item for capability in capabilities for item in capability.requirements}
    return sorted(required & set(robot.health_issues))


def battery_guard(
    battery: float | None, *, min_pct: float, resume_pct: float, tripped: bool
) -> tuple[bool, bool]:
    """Battery condition with hysteresis; returns ``(ok, tripped)``.

    Until the guard trips it needs ``battery >= min_pct``; once tripped it needs
    ``battery >= resume_pct`` to pass again (book §3.4, the chattering remedy).
    An unknown battery fails the guard.
    """
    if battery is None:
        return False, True
    ok = battery >= (resume_pct if tripped else min_pct)
    return ok, not ok
