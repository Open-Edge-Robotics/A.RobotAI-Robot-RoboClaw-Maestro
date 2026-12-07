"""Reactive behavior-tree execution (roadmap stage 1).

The tree is ticked every poll period while Actions run in the background. Conditions are
re-evaluated on every tick, a running Action is halted when a condition to its left fails
or the runtime safety monitor rejects its robot, and a halt sends ``cancel_task`` to the
robot. PPA postconditions skip work that is already done and resolve ``UNKNOWN`` results.
"""

import asyncio

import pytest

from robo_claw_maestro.agent.maestro_agent import attach_behavior_tree
from robo_claw_maestro.application.bt_runner import MissionTreeRunner
from robo_claw_maestro.application.mission_orchestrator import MissionOrchestrator
from robo_claw_maestro.application.robot_registry import RobotRegistry
from robo_claw_maestro.application.scheduler import FleetScheduler
from robo_claw_maestro.application.task_dispatcher import TaskDispatcher
from robo_claw_maestro.domain.mission import Mission, MissionStatus
from robo_claw_maestro.domain.robot import Capability, Robot, RobotConnectionState
from robo_claw_maestro.domain.task import Task, TaskStatus
from robo_claw_maestro.ports.robot_gateway import (
    FakeRobotGateway,
    RobotGatewayError,
    RobotStatusSnapshot,
)

pytestmark = pytest.mark.component

SKILLS = ("get_status", "navigate_to", "scan_room")


async def _no_sleep(_seconds: float) -> None:
    await asyncio.sleep(0)


def make_fleet(gateway: FakeRobotGateway | None = None):
    gateway = gateway or FakeRobotGateway(
        [RobotStatusSnapshot(robot_id="cloid01"), RobotStatusSnapshot(robot_id="cloid02")]
    )
    registry = RobotRegistry(gateway)
    for robot_id in ("cloid01", "cloid02"):
        robot = Robot(
            robot_id,
            robot_id,
            connection_state=RobotConnectionState.ONLINE,
            battery_percentage=80.0,
        )
        for skill in SKILLS:
            robot.add_capability(Capability(skill, risk_level="low"))
        registry.register(robot)
    orchestrator = MissionOrchestrator(FleetScheduler(registry), TaskDispatcher(registry, gateway))
    runner = MissionTreeRunner(orchestrator, registry, poll_sec=0.01, sleep=_no_sleep)
    return orchestrator, runner, gateway, registry


def catalog(registry):
    return [
        {
            "robot_id": robot.robot_id,
            "connection_state": "ONLINE",
            "capabilities": sorted(robot.capabilities),
        }
        for robot in registry.list()
    ]


def skill_task(task_id, skill, robot="cloid01", **params):
    params["preferred_robot_id"] = robot
    return Task(
        task_id,
        "m1",
        f"{skill} {task_id}",
        task_type="skill",
        skill_name=skill,
        params=params,
        required_capabilities={skill},
    )


def single_task_mission(registry, task):
    mission = Mission("m1", "one task")
    mission.add_task(task)
    attach_behavior_tree(mission, catalog(registry), None, {})
    return mission


async def until(predicate, limit=2000):
    for _ in range(limit):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


def events_of(orchestrator, event_type):
    return [event for event in orchestrator.events.list() if event.event_type == event_type]


# ------------------------------------------------------------- runtime safety


def test_running_motion_is_halted_and_cancelled_when_battery_drops_below_halt_level():
    orchestrator, runner, gateway, registry = make_fleet()
    gateway.hold_commands_for.add("cloid01")
    orchestrator.create(
        single_task_mission(registry, skill_task("go", "navigate_to", target_name="거실"))
    )

    async def go():
        runner.start("m1")
        await until(lambda: gateway.executed_skills)
        assert runner.snapshot("m1")["nodes"]["root.0"]["status"] == "RUNNING"
        registry.get("cloid01").battery_percentage = 10.0
        await runner.wait("m1")

    asyncio.run(go())
    finished = orchestrator.get("m1")

    assert [item["task_id"] for item in gateway.cancelled_tasks] == ["go"]
    assert finished.tasks["go"].status is TaskStatus.CANCELLED
    assert finished.status is MissionStatus.FAILED
    node = runner.snapshot("m1")["nodes"]["root.0"]
    assert node["status"] == "FAILURE"
    assert "battery" in node["message"]
    halted = events_of(orchestrator, "behavior_tree.action_halted")
    assert halted and halted[0].payload["task_id"] == "go"


def test_battery_inside_the_hysteresis_band_does_not_halt_a_running_motion():
    orchestrator, runner, gateway, registry = make_fleet()
    gateway.hold_commands_for.add("cloid01")
    orchestrator.create(
        single_task_mission(registry, skill_task("go", "navigate_to", target_name="거실"))
    )

    async def go():
        runner.start("m1")
        await until(lambda: gateway.executed_skills)
        # Below the 20% start threshold but above the 15% halt threshold.
        registry.get("cloid01").battery_percentage = 18.0
        for _ in range(50):
            await asyncio.sleep(0)
        assert gateway.cancelled_tasks == []
        gateway.release("cloid01")
        await runner.wait("m1")

    asyncio.run(go())

    assert orchestrator.get("m1").tasks["go"].status is TaskStatus.SUCCEEDED
    assert orchestrator.get("m1").status is MissionStatus.SUCCEEDED


def test_condition_left_of_a_running_action_is_rechecked_every_tick():
    orchestrator, runner, gateway, registry = make_fleet()
    gateway.hold_commands_for.add("cloid01")
    # get_status is not a motion skill: only the explicit guard can stop it.
    mission = single_task_mission(registry, skill_task("status", "get_status"))
    root = mission.constraints["behavior_tree"]["root"]
    root["children"].insert(
        0,
        {
            "type": "Condition",
            "name": "cloid01 battery",
            "condition": "CheckBatterySufficient",
            "robot_id": "cloid01",
            "params": {"min_pct": 50},
        },
    )
    orchestrator.create(mission)

    async def go():
        runner.start("m1")
        await until(lambda: gateway.executed_skills)
        registry.get("cloid01").battery_percentage = 40.0
        await runner.wait("m1")

    asyncio.run(go())
    finished = orchestrator.get("m1")

    assert [item["task_id"] for item in gateway.cancelled_tasks] == ["status"]
    assert finished.tasks["status"].status is TaskStatus.CANCELLED
    nodes = runner.snapshot("m1")["nodes"]
    assert nodes["root.0"]["status"] == "FAILURE"
    assert nodes["root"]["status"] == "FAILURE"


# ------------------------------------------------------------- mission cancel


def test_mission_cancel_halts_the_running_action_and_sends_a_remote_cancel():
    orchestrator, runner, gateway, registry = make_fleet()
    gateway.hold_commands_for.add("cloid01")
    orchestrator.create(
        single_task_mission(registry, skill_task("go", "navigate_to", target_name="거실"))
    )

    async def go():
        runner.start("m1")
        await until(lambda: gateway.executed_skills)
        runner.cancel("m1")
        await runner.wait("m1")

    asyncio.run(go())
    finished = orchestrator.get("m1")

    assert [item["task_id"] for item in gateway.cancelled_tasks] == ["go"]
    assert finished.status is MissionStatus.CANCELLED
    assert finished.tasks["go"].status is TaskStatus.CANCELLED
    requested = events_of(orchestrator, "task.cancel_requested")
    assert requested and requested[0].payload["accepted"] is True


def test_unsupported_remote_cancel_is_reported_and_the_action_still_finishes():
    orchestrator, runner, gateway, registry = make_fleet()
    gateway.hold_commands_for.add("cloid01")
    gateway.cancel_supported = False
    orchestrator.create(
        single_task_mission(registry, skill_task("go", "navigate_to", target_name="거실"))
    )

    async def go():
        runner.start("m1")
        await until(lambda: gateway.executed_skills)
        runner.cancel("m1")
        await until(lambda: gateway.cancelled_tasks)
        await until(lambda: events_of(orchestrator, "task.cancel_requested"))
        gateway.release("cloid01")  # the robot finishes on its own
        await runner.wait("m1")

    asyncio.run(go())
    finished = orchestrator.get("m1")

    requested = events_of(orchestrator, "task.cancel_requested")[0].payload
    assert requested["accepted"] is False
    assert "not supported" in requested["message"]
    assert finished.status is MissionStatus.CANCELLED
    assert finished.tasks["go"].is_terminal


# ------------------------------------------------------------- postconditions


def at_pose(x=1.0, y=2.0, radius=0.5):
    return {
        "condition": "RobotAtPose",
        "robot_id": "cloid01",
        "params": {"x": x, "y": y, "radius": radius},
    }


def test_satisfied_postcondition_skips_the_action_and_counts_as_success():
    orchestrator, runner, gateway, registry = make_fleet()
    registry.get("cloid01").pose = {"x": 1.1, "y": 2.0}
    mission = single_task_mission(
        registry, skill_task("go", "navigate_to", target_name="거실", postcondition=at_pose())
    )
    tree_root = mission.constraints["behavior_tree"]["root"]
    assert tree_root["children"][0]["type"] == "Fallback"
    orchestrator.create(mission)

    async def go():
        runner.start("m1")
        await runner.wait("m1")

    asyncio.run(go())
    finished = orchestrator.get("m1")

    assert gateway.executed_skills == []
    assert finished.tasks["go"].status is TaskStatus.SUCCEEDED
    assert finished.tasks["go"].result.get("satisfied_by_postcondition") is True
    assert finished.status is MissionStatus.SUCCEEDED


class _LosesReplyAfterArrival(FakeRobotGateway):
    """The robot reaches the goal, then the reply is lost (an ambiguous result)."""

    def __init__(self, registry_ref, arrive: bool) -> None:
        super().__init__(
            [RobotStatusSnapshot(robot_id="cloid01"), RobotStatusSnapshot(robot_id="cloid02")]
        )
        self.registry_ref = registry_ref
        self.arrive = arrive

    async def execute_skill(self, robot_id, **kwargs):
        self.executed_skills.append({"robot_id": robot_id, **kwargs})
        if self.arrive:
            self.registry_ref[0].get(robot_id).pose = {"x": 1.0, "y": 2.0}
        raise RobotGatewayError("stream broke before the result")


def _unknown_fleet(arrive: bool):
    holder = []
    gateway = _LosesReplyAfterArrival(holder, arrive)
    orchestrator, runner, gateway, registry = make_fleet(gateway)
    holder.append(registry)
    registry.get("cloid01").pose = {"x": 9.0, "y": 9.0}
    orchestrator.create(
        single_task_mission(
            registry, skill_task("go", "navigate_to", target_name="거실", postcondition=at_pose())
        )
    )

    async def go():
        runner.start("m1")
        await runner.wait("m1")

    asyncio.run(go())
    return orchestrator, runner, gateway


def test_unknown_result_is_resolved_when_the_postcondition_holds():
    orchestrator, runner, gateway = _unknown_fleet(arrive=True)
    finished = orchestrator.get("m1")

    assert len(gateway.executed_skills) == 1
    assert "postcondition" not in gateway.executed_skills[0]["params"]
    assert finished.tasks["go"].status is TaskStatus.SUCCEEDED
    assert finished.status is MissionStatus.SUCCEEDED
    assert events_of(orchestrator, "task.unknown_resolved")


def test_unknown_result_stays_unknown_and_is_not_resent_when_postcondition_fails():
    orchestrator, runner, gateway = _unknown_fleet(arrive=False)
    finished = orchestrator.get("m1")

    assert len(gateway.executed_skills) == 1
    assert finished.tasks["go"].status is TaskStatus.UNKNOWN
    assert finished.status is MissionStatus.FAILED


def test_robot_online_condition_follows_the_connection_state():
    orchestrator, runner, gateway, registry = make_fleet()
    registry.get("cloid02").connection_state = RobotConnectionState.OFFLINE
    mission = single_task_mission(registry, skill_task("status", "get_status"))
    mission.constraints["behavior_tree"]["root"]["children"].insert(
        0,
        {
            "type": "Condition",
            "name": "peer online",
            "condition": "RobotOnline",
            "robot_id": "cloid02",
        },
    )
    orchestrator.create(mission)

    async def go():
        runner.start("m1")
        await runner.wait("m1")

    asyncio.run(go())

    assert gateway.executed_skills == []
    assert orchestrator.get("m1").status is MissionStatus.FAILED
    assert "OFFLINE" in runner.snapshot("m1")["nodes"]["root.0"]["message"]


def test_fleet_control_cancelled_error_code_maps_a_cancel_requested_task_to_cancelled():
    from robo_claw_maestro.ports.robot_gateway import RemoteTaskResult

    class _RobotCancelled(FakeRobotGateway):
        async def execute_skill(self, robot_id, **kwargs):
            task = holder[0]
            task.transition_to(TaskStatus.CANCEL_REQUESTED)  # a halt arrived meanwhile
            # Robo-Claw reports a cancelled command through FleetControl like this.
            return RemoteTaskResult(False, "cancelled", {"error_code": "CANCELLED"})

    holder = []
    gateway = _RobotCancelled([RobotStatusSnapshot(robot_id="cloid01")])
    _, _, _, registry = make_fleet(gateway)
    task = skill_task("go", "navigate_to", target_name="거실")
    holder.append(task)
    task.transition_to(TaskStatus.READY)

    asyncio.run(TaskDispatcher(registry, gateway).dispatch(task, "cloid01"))

    assert task.status is TaskStatus.CANCELLED
