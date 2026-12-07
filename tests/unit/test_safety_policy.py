from datetime import UTC, datetime, timedelta

import pytest

from robo_claw_maestro.domain.policies import SchedulingSafetyPolicy
from robo_claw_maestro.domain.robot import Capability, Robot, RobotConnectionState
from robo_claw_maestro.domain.task import Task

pytestmark = pytest.mark.unit


def robot(**kwargs):
    item = Robot(
        "r1",
        "Robot One",
        connection_state=RobotConnectionState.ONLINE,
        battery_percentage=80,
        **kwargs,
    )
    item.add_capability(Capability("navigate_to", risk_level="motion", requirements=("lidar",)))
    return item


def motion_task(**kwargs):
    return Task(
        "t1",
        "m1",
        "navigate",
        required_capabilities={"navigate_to"},
        params={"map_id": "floor-1", "x": 1.0, "y": 2.0},
        **kwargs,
    )


def test_motion_requires_battery_matching_map_and_fresh_pose():
    now = datetime.now(UTC)
    policy = SchedulingSafetyPolicy(motion_battery_threshold=20, pose_max_age_sec=5)
    item = robot(map_id="floor-1")
    item.pose = {"x": 0.0, "y": 0.0}
    item.last_seen_at = now

    assert policy.evaluate(item, motion_task(), now=now).allowed

    item.battery_percentage = 10
    assert policy.evaluate(item, motion_task(), now=now).reason == "battery_below_motion_threshold"
    item.battery_percentage = 80
    item.last_seen_at = now - timedelta(seconds=6)
    assert policy.evaluate(item, motion_task(), now=now).reason == "pose_stale"


def test_unhealthy_required_sensor_and_map_mismatch_are_rejected():
    now = datetime.now(UTC)
    policy = SchedulingSafetyPolicy()
    item = robot(map_id="wrong-map")
    item.pose = {"x": 0.0, "y": 0.0}
    item.last_seen_at = now

    assert policy.evaluate(item, motion_task(), now=now).reason.startswith("map_mismatch")
    item.map_id = "floor-1"
    item.health_issues = ["lidar"]
    assert policy.evaluate(item, motion_task(), now=now).reason.startswith("unhealthy_requirements")


def test_running_check_halts_motion_only_below_the_lower_halt_threshold():
    policy = SchedulingSafetyPolicy(motion_battery_threshold=20, running_battery_halt_pct=15)
    item = robot(map_id="floor-1")

    item.battery_percentage = 18
    assert policy.evaluate_running(item, motion_task()).allowed
    item.battery_percentage = 10
    decision = policy.evaluate_running(item, motion_task())
    assert not decision.allowed
    assert "battery" in decision.reason


def test_running_check_respects_exemptions_and_ignores_non_motion_work():
    policy = SchedulingSafetyPolicy(battery_exempt_robot_ids={"r1"})
    item = robot()
    item.battery_percentage = 1
    assert policy.evaluate_running(item, motion_task()).allowed

    strict = SchedulingSafetyPolicy()
    item.add_capability(Capability("get_status", risk_level="low"))
    status_task = Task("t2", "m1", "status", required_capabilities={"get_status"})
    assert strict.evaluate_running(item, status_task).allowed


def test_running_check_stops_on_estop_and_failed_sensor_but_not_on_link_loss():
    policy = SchedulingSafetyPolicy()
    item = robot()

    item.connection_state = RobotConnectionState.ESTOPPED
    assert not policy.evaluate_running(item, motion_task()).allowed
    # A lost link is the transport's job (the result becomes UNKNOWN), not a halt.
    item.connection_state = RobotConnectionState.OFFLINE
    assert policy.evaluate_running(item, motion_task()).allowed
    item.connection_state = RobotConnectionState.ONLINE
    item.health_issues = ["lidar"]
    decision = policy.evaluate_running(item, motion_task())
    assert not decision.allowed
    assert "lidar" in decision.reason


def test_running_halt_threshold_must_not_exceed_the_start_threshold():
    with pytest.raises(ValueError):
        SchedulingSafetyPolicy(motion_battery_threshold=20, running_battery_halt_pct=25)


def test_battery_guard_uses_the_resume_threshold_after_tripping():
    from robo_claw_maestro.domain.policies import battery_guard

    assert battery_guard(25, min_pct=20, resume_pct=30, tripped=False) == (True, False)
    assert battery_guard(19, min_pct=20, resume_pct=30, tripped=False) == (False, True)
    # Recovered above min but below resume: still tripped, no chattering.
    assert battery_guard(25, min_pct=20, resume_pct=30, tripped=True) == (False, True)
    assert battery_guard(31, min_pct=20, resume_pct=30, tripped=True) == (True, False)
    assert battery_guard(None, min_pct=20, resume_pct=30, tripped=False) == (False, True)
