"""Mission deadline and decision times (kitchen example: t_D=120, r2 needs 1+35+2+15=53 s)."""

from datetime import UTC, datetime, timedelta

import pytest

from robo_claw_maestro.application.deadline import (
    ChainedDurations,
    DeadlineMonitor,
    FixedDurations,
    ModelDurations,
    TimingSettings,
    mission_deadline,
    recovery_steps,
    retry_confirmed,
    set_mission_deadline,
)
from robo_claw_maestro.domain.mission import Mission, MissionStatus
from robo_claw_maestro.domain.robot import Capability, Robot, RobotConnectionState
from robo_claw_maestro.domain.task import Task, TaskStatus
from robo_claw_maestro.experiment.outcome_model import LogNormal, OutcomeModel, OutcomeParams

T0 = datetime(2026, 12, 29, 9, 0, 0, tzinfo=UTC)
DURATIONS = FixedDurations(
    {
        "r1|navigate_to": 30,
        "r1|clear_table": 15,
        "r2|navigate_to": 35,
        "*|clear_table": 15,
        "*|report": 3,
    }
)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def robot(robot_id: str, *, online: bool = True, skills=("navigate_to", "clear_table", "report")):
    item = Robot(
        robot_id,
        robot_id,
        connection_state=RobotConnectionState.ONLINE if online else RobotConnectionState.OFFLINE,
    )
    for skill in skills:
        item.add_capability(Capability(skill))
    return item


def task(task_id, skill, robot_id, depends=(), status=TaskStatus.CREATED):
    item = Task(
        task_id,
        "m1",
        f"{skill} {task_id}",
        task_type="skill",
        skill_name=skill,
        required_capabilities={skill},
        depends_on=set(depends),
        assigned_robot_id=robot_id,
    )
    item.status = status
    return item


def kitchen(*, downstream: bool = False) -> Mission:
    """r1 reached the kitchen (nav SUCCEEDED) and is clearing when contact is lost."""
    mission = Mission("m1", "clear the kitchen within 120 s")
    tasks = [
        task("nav", "navigate_to", "r1", status=TaskStatus.SUCCEEDED),
        task("clear", "clear_table", "r1", depends=("nav",), status=TaskStatus.UNKNOWN),
    ]
    if downstream:
        tasks.append(task("report", "report", "r1", depends=("clear",)))
    mission.add_tasks(tasks)
    mission.status = MissionStatus.RUNNING
    set_mission_deadline(mission, within_sec=120, now=T0)
    return mission


def monitor() -> DeadlineMonitor:
    return DeadlineMonitor(DURATIONS, TimingSettings())


def kinds(notices):
    return [notice.kind for notice in notices]


def test_deadline_is_stored_in_constraints_and_can_be_cleared():
    mission = Mission("m1", "goal")
    assert mission_deadline(mission) is None
    assert set_mission_deadline(mission, within_sec=120, now=T0) == at(120)
    assert mission.constraints["deadline_at"] == at(120).isoformat()
    assert mission_deadline(mission) == at(120)
    with pytest.raises(ValueError):
        set_mission_deadline(mission, deadline_at=at(1), within_sec=1)
    with pytest.raises(ValueError):
        set_mission_deadline(mission, within_sec=0)
    set_mission_deadline(mission)
    assert mission_deadline(mission) is None


def test_backup_repeats_the_original_robots_chain():
    mission = kitchen()
    steps = recovery_steps(mission, mission.tasks["clear"], "r2")
    assert [(s.robot_id, s.skill_name) for s in steps] == [
        ("r2", "navigate_to"),
        ("r2", "clear_table"),
    ]


def test_kitchen_example_decision_times():
    mission = kitchen()
    options = monitor().options(
        mission, mission.tasks["clear"], [robot("r1"), robot("r2")], at(120)
    )
    assert [option.backup_robot_id for option in options] == ["r2"]
    best = options[0]
    assert best.lead_time_sec == pytest.approx(53.0)  # 1 + 35 + 2 + 15
    assert best.commit_at == at(62)  # 120 - 53 - 5
    assert best.check_at == at(58)  # 62 - 4


def test_downstream_tasks_extend_the_lead_time():
    mission = kitchen(downstream=True)
    best = monitor().options(mission, mission.tasks["clear"], [robot("r2")], at(120))[0]
    assert [f"{s.robot_id}:{s.skill_name}" for s in best.steps][-1] == "r2:report"
    assert best.lead_time_sec == pytest.approx(56.0)
    assert best.commit_at == at(59)


def test_notices_follow_the_timeline_once_each():
    mission, watch = kitchen(), monitor()
    robots = [robot("r1", online=False), robot("r2")]

    def review(t):
        return kinds(watch.review(mission, robots, now=at(t), review_interval_sec=1.0)[0])

    assert review(40) == []
    assert review(57) == ["task.deadline_check_due"]  # next review would pass 58 s
    assert review(57.5) == []
    assert review(61) == ["task.deadline_commit_due"]
    assert review(63) == ["mission.deadline_at_risk"]
    assert review(90) == []
    assert review(120) == ["mission.deadline_missed"]
    assert review(121) == []


def test_snapshot_lists_options_and_timing():
    mission = kitchen()
    _, snapshot = monitor().review(mission, [robot("r2")], now=at(50))
    assert snapshot["deadline_at"] == at(120).isoformat()
    assert snapshot["remaining_sec"] == pytest.approx(70.0)
    detail = snapshot["tasks"]["clear"]
    assert detail["status"] == "UNKNOWN"
    assert detail["options"][0]["commit_at"] == at(62).isoformat()
    assert snapshot["timing"]["check_timeout_sec"] == 4.0
    assert "nav" not in snapshot["tasks"]  # finished tasks are not reviewed


def test_no_backup_robot_is_reported_at_once():
    mission = kitchen()
    notices, _ = monitor().review(mission, [robot("r1"), robot("r3", skills=())], now=at(36))
    assert kinds(notices) == ["mission.deadline_at_risk"]
    assert notices[0].payload["reason"] == "no backup plan with known durations"


def test_unknown_durations_give_no_option():
    mission = kitchen()
    watch = DeadlineMonitor(FixedDurations({}), TimingSettings())
    assert watch.options(mission, mission.tasks["clear"], [robot("r2")], at(120)) == []


def test_mission_without_deadline_is_ignored():
    mission = kitchen()
    set_mission_deadline(mission)
    assert monitor().review(mission, [robot("r2")], now=at(200)) == ([], {})


def test_new_attempt_is_reviewed_again():
    mission, watch = kitchen(), monitor()
    robots = [robot("r2")]
    assert kinds(watch.review(mission, robots, now=at(59))[0]) == ["task.deadline_check_due"]
    mission.tasks["clear"].attempt_count += 1
    assert kinds(watch.review(mission, robots, now=at(59))[0]) == ["task.deadline_check_due"]


def test_finished_reports_met_or_missed():
    mission, watch = kitchen(), monitor()
    mission.status, mission.finished_at = MissionStatus.SUCCEEDED, at(115)
    met = watch.finished(mission)
    assert met.kind == "mission.deadline_met"
    assert met.payload["slack_sec"] == pytest.approx(5.0)
    mission.finished_at = at(125)
    assert watch.finished(mission).kind == "mission.deadline_missed"
    mission.status, mission.finished_at = MissionStatus.FAILED, at(100)
    assert watch.finished(mission).kind == "mission.deadline_missed"


def test_model_durations_use_the_success_quantile_and_fall_back():
    log = LogNormal(mu=__import__("math").log(35.0), sigma=0.2)
    params = OutcomeParams(
        pi={"succeeded": 0.9, "failed": 0.05, "stopped": 0.05},
        durations={"succeeded": log, "failed": log, "stopped": log},
    )
    model = ModelDurations(OutcomeModel({"r2|navigate_to": params}))
    assert model.duration("r2", "navigate_to", 0.5) == pytest.approx(35.0)
    assert model.duration("r2", "navigate_to", 0.95) > 35.0
    assert model.duration("r2", "clear_table", 0.95) is None
    chained = ChainedDurations([model, DURATIONS])
    assert chained.duration("r2", "clear_table", 0.95) == 15.0


def test_settings_and_thresholds_are_validated():
    with pytest.raises(ValueError):
        TimingSettings(duration_quantile=1.0)
    with pytest.raises(ValueError):
        TimingSettings(margin_sec=-1)
    with pytest.raises(ValueError):
        FixedDurations({"navigate_to": 3})
    assert retry_confirmed({"failed": 0.9, "stopped": 0.06}, 0.05)
    assert not retry_confirmed({"failed": 0.9, "running": 0.1}, 0.05)
