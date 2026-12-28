import asyncio
import json
import random
from datetime import UTC, datetime, timedelta

import pytest

from robo_claw_maestro.application.robot_registry import RobotRegistry
from robo_claw_maestro.application.task_dispatcher import TaskDispatcher
from robo_claw_maestro.domain.event import DomainEvent
from robo_claw_maestro.domain.robot import Capability, Robot, RobotConnectionState
from robo_claw_maestro.domain.task import Task, TaskStatus
from robo_claw_maestro.experiment.attempts import (
    extract_attempts,
    fit_model,
    read_attempts_csv,
    write_attempts_csv,
)
from robo_claw_maestro.experiment.belief_evaluation import (
    evaluate,
    read_fault_log,
    read_labels,
    write_label_template,
)
from robo_claw_maestro.experiment.fault_injection import (
    FaultInjectingRobotGateway,
    FaultKind,
    FaultLog,
    FaultPlan,
    FaultRule,
)
from robo_claw_maestro.ports.robot_gateway import (
    FakeRobotGateway,
    RobotStatusSnapshot,
    RobotUnavailable,
)

pytestmark = pytest.mark.component


def _event(task_id: str, to: str, at: datetime, **payload) -> DomainEvent:
    return DomainEvent(
        event_id=f"{task_id}-{to}-{at.timestamp()}",
        event_type="task.status_changed",
        aggregate_type="task",
        aggregate_id=task_id,
        occurred_at=at,
        payload={"mission_id": "m1", "to": to, **payload},
    )


def test_extract_attempts_outcomes_censoring_and_skips(tmp_path):
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    ident = {"robot_id": "r1", "skill_name": "navigate_to", "attempt": 1}
    events = [
        _event("a", "RUNNING", t0, **ident),
        _event("a", "SUCCEEDED", t0 + timedelta(seconds=50), **ident),
        _event("b", "RUNNING", t0, **ident),
        _event("b", "CANCEL_REQUESTED", t0 + timedelta(seconds=5), **ident),
        _event("b", "CANCELLED", t0 + timedelta(seconds=8), **ident),
        _event("c", "RUNNING", t0, **ident),
        _event("c", "UNKNOWN", t0 + timedelta(seconds=30), **ident),
        _event("d", "RUNNING", t0, **ident),
        _event("d", "FAILED", t0, error_code="SKILL_NOT_DISPATCHABLE", **ident),
        # Old event without identity fields: filled from the mission lookup.
        _event("e", "RUNNING", t0, attempt=1),
        _event("e", "FAILED", t0 + timedelta(seconds=12), attempt=1),
    ]
    attempts = extract_attempts(events, {"e": ("r2", "inspect")})
    by_task = {a.task_id: a for a in attempts}
    assert set(by_task) == {"a", "b", "c", "e"}
    assert (by_task["a"].outcome, by_task["a"].duration_sec) == ("succeeded", 50.0)
    assert by_task["b"].outcome == "stopped"
    assert by_task["c"].censored and by_task["c"].outcome == ""
    assert (by_task["e"].robot_id, by_task["e"].skill_name) == ("r2", "inspect")

    path = tmp_path / "attempts.csv"
    write_attempts_csv(attempts, path)
    assert read_attempts_csv(path) == attempts


def test_task_events_carry_attempt_identity():
    task = Task("t1", "m1", "go", skill_name="navigate_to")
    task.transition_to(TaskStatus.READY)
    task.assign("r1")
    task.start_attempt()
    running = [e for e in task.pull_events() if e.payload["to"] == "RUNNING"][0]
    assert running.payload["robot_id"] == "r1"
    assert running.payload["skill_name"] == "navigate_to"
    assert running.payload["attempt"] == 1


def test_fit_model_groups_and_pooling():
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    events = []
    rng = random.Random(1)
    for i in range(30):
        robot = "r1" if i % 2 else "r2"
        ident = {"robot_id": robot, "skill_name": "navigate_to", "attempt": 1}
        start = t0 + timedelta(minutes=i)
        end_state = "FAILED" if i % 10 == 0 else "SUCCEEDED"
        events.append(_event(f"t{i}", "RUNNING", start, **ident))
        events.append(
            _event(f"t{i}", end_state, start + timedelta(seconds=40 + rng.uniform(0, 20)), **ident)
        )
    model, reports = fit_model(extract_attempts(events), min_samples=5)
    keys = {report.key for report in reports}
    assert {"r1|navigate_to", "r2|navigate_to", "*|navigate_to", "*|*"} <= keys
    pooled = model.lookup("*", "navigate_to")
    assert pooled.pi["succeeded"] > pooled.pi["failed"] > pooled.pi["stopped"]
    params = model.lookup("r1", "navigate_to")
    # Only 3 failures overall: failure durations are pooled beyond the robot group.
    assert params.meta["duration_source"]["failed"] != "r1|navigate_to"


def _robot(robot_id: str) -> Robot:
    robot = Robot(robot_id, robot_id, connection_state=RobotConnectionState.ONLINE)
    robot.add_capability(Capability("navigate_to"))
    return robot


def _gateway_setup(tmp_path, kinds, *, commands=None, outage=5.0, median=0.05):
    fake = FakeRobotGateway([RobotStatusSnapshot("r1")])
    plan = FaultPlan(
        rules=(
            FaultRule(
                kinds=kinds,
                median_duration_sec=median,
                window_factor=1.0,
                outage_sec=outage,
                commands=commands or {},
            ),
        )
    )
    ran: list[tuple[str, ...]] = []

    async def runner(argv, timeout):
        ran.append(argv)
        return 0

    log = FaultLog(tmp_path / "fault_log.jsonl")
    gateway = FaultInjectingRobotGateway(
        fake, plan, log=log, rng=random.Random(0), command_runner=runner
    )
    return fake, gateway, log, ran


def _records(log: FaultLog) -> list[dict]:
    return [json.loads(line) for line in log.path.read_text().splitlines()]


@pytest.mark.asyncio
async def test_stream_break_maps_to_unknown_while_robot_keeps_running(tmp_path):
    fake, gateway, log, _ = _gateway_setup(tmp_path, (FaultKind.STREAM_BREAK,))
    fake.hold_commands_for.add("r1")
    registry = RobotRegistry(gateway)
    registry.register(_robot("r1"))
    dispatcher = TaskDispatcher(registry, gateway)
    task = Task("t1", "m1", "go", skill_name="navigate_to", params={"target": "kitchen"})
    task.transition_to(TaskStatus.READY)

    result = await dispatcher.dispatch(task, "r1")

    assert result.ambiguous and task.status is TaskStatus.UNKNOWN
    assert not await gateway.ping("r1")  # outage in effect
    with pytest.raises(RobotUnavailable):
        await gateway.get_status("r1")
    fake.release("r1")  # the robot finishes the command it never stopped
    await gateway.drain()
    events = [r["event"] for r in _records(log)]
    assert events == ["fault_applied", "remote_outcome_after_fault"]
    assert _records(log)[1]["remote_status"] == "succeeded"
    assert len(fake.executed_skills) == 1  # nothing was re-sent


@pytest.mark.asyncio
async def test_delayed_result_keeps_robot_reachable(tmp_path):
    fake, gateway, log, _ = _gateway_setup(tmp_path, (FaultKind.DELAYED_RESULT,))
    fake.hold_commands_for.add("r1")
    with pytest.raises(Exception, match="result not received"):
        await gateway.execute_skill(
            "r1", skill_name="navigate_to", params={}, timeout_sec=5, task_id="t1"
        )
    assert await gateway.ping("r1")
    fake.release("r1")
    await gateway.drain()


@pytest.mark.asyncio
async def test_restart_runs_configured_command_and_estop_is_never_blocked(tmp_path):
    fake, gateway, log, ran = _gateway_setup(
        tmp_path,
        (FaultKind.PROCESS_RESTART,),
        commands={"process_restart": ("restart", "{robot_id}")},
    )
    fake.hold_commands_for.add("r1")
    with pytest.raises(RobotUnavailable):
        await gateway.execute_skill(
            "r1", skill_name="navigate_to", params={}, timeout_sec=5, task_id="t1"
        )
    stop = await gateway.emergency_stop("r1")
    assert stop.success and fake.emergency_stops == ["r1"]
    fake.release("r1")
    await gateway.drain()
    assert ran == [("restart", "r1")]
    assert "fault_command_finished" in [r["event"] for r in _records(log)]


@pytest.mark.asyncio
async def test_fast_command_is_not_faulted(tmp_path):
    fake, gateway, log, _ = _gateway_setup(tmp_path, (FaultKind.STREAM_BREAK,), median=5.0)
    result = await gateway.execute_skill(
        "r1", skill_name="navigate_to", params={}, timeout_sec=5, task_id="t1"
    )
    assert result.success
    assert [r["event"] for r in _records(log)] == ["fault_not_applied"]


@pytest.mark.asyncio
async def test_outage_ends_after_outage_sec(tmp_path):
    fake, gateway, _, _ = _gateway_setup(tmp_path, (FaultKind.STREAM_BREAK,), outage=0.05)
    fake.hold_commands_for.add("r1")
    with pytest.raises(RobotUnavailable):
        await gateway.execute_skill(
            "r1", skill_name="navigate_to", params={}, timeout_sec=5, task_id="t1"
        )
    await asyncio.sleep(0.08)
    assert await gateway.ping("r1")
    fake.release("r1")
    await gateway.drain()


def test_rule_requires_command_for_restart_kinds():
    with pytest.raises(ValueError, match="commands.process_restart"):
        FaultRule(kinds=(FaultKind.PROCESS_RESTART,), median_duration_sec=10)


def test_example_plan_parses():
    from pathlib import Path

    plan = FaultPlan.load(Path(__file__).parents[2] / "docs/examples/fault_plan.example.json")
    assert plan.match("former0047", "navigate_to") is not None
    assert plan.match("other", "navigate_to") is None


def test_label_template_and_evaluation(tmp_path):
    from robo_claw_maestro.experiment.outcome_model import (
        LogNormal,
        OutcomeModel,
        OutcomeParams,
    )

    log_path = tmp_path / "fault_log.jsonl"
    log_path.write_text(
        json.dumps(
            {
                "event": "fault_applied",
                "fault_id": "f1",
                "kind": "stream_break",
                "robot_id": "r1",
                "skill_name": "navigate_to",
                "task_id": "t1",
                "sent_at": 1000.0,
                "fault_at": 1010.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    faults = read_fault_log(log_path)
    labels_path = tmp_path / "labels.csv"
    assert write_label_template(faults, labels_path, step_sec=50, horizon_sec=100) == 3
    rows = labels_path.read_text().splitlines()
    filled = [rows[0], rows[1] + "running", rows[2] + "succeeded", rows[3] + "succeeded"]
    labels_path.write_text("\n".join(filled) + "\n")

    params = OutcomeParams(
        pi={"succeeded": 0.9, "failed": 0.05, "stopped": 0.05},
        durations={o: LogNormal(4.0, 0.2) for o in ("succeeded", "failed", "stopped")},
    )
    rows, summary = evaluate(OutcomeModel(groups={"*|*": params}), faults, read_labels(labels_path))
    overall = {s["predictor"]: s for s in summary if s["kind"] == "all" and s["interval"] == "all"}
    assert overall["model"]["n"] == 3
    assert overall["model"]["brier"] < overall["prior_only"]["brier"]
