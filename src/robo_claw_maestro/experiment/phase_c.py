"""Phase C: policy comparison in an emulated fleet (paper §5.4).

The real coordinator (behavior-tree runner, dispatcher, scheduler, recovery controller)
runs against :class:`~.emulated_fleet.SimulatedFleet` on a virtual clock. Every policy is
run on the same missions with the same outcome and fault streams, so differences between
policies are not caused by different samples.

Missions are drawn from three families built around the kitchen example:

* ``kitchen``     - ``navigate_to`` then ``clear_table`` (unsafe to repeat, observed effect);
* ``observe_act`` - ``scan_area`` (observation) then a dependent ``clear_table``;
* ``passage``     - ``navigate_to``, ``pass_corridor`` (shared passage), ``navigate_to``.

Half of the missions carry a deadline of ``deadline_factor`` times their nominal duration
and have one backup robot of a different type; the other half have no backup.

Skill models default to assumed values (documented in :data:`ASSUMED_SKILLS`). Pass a
fitted model (``experiment fit-model``) to drive the fleet with measured distributions.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from typing import Any

from robo_claw_maestro.adapters.database.in_memory import InMemoryEventRepository
from robo_claw_maestro.agent.maestro_agent import attach_behavior_tree
from robo_claw_maestro.application.bt_runner import MissionTreeRunner
from robo_claw_maestro.application.deadline import (
    ModelDurations,
    TimingSettings,
    set_mission_deadline,
)
from robo_claw_maestro.application.mission_orchestrator import MissionOrchestrator
from robo_claw_maestro.application.recovery import RecoveryController, RecoverySettings, SkillCosts
from robo_claw_maestro.application.recovery_policy import CostSettings, build_policy
from robo_claw_maestro.application.robot_registry import RobotRegistry
from robo_claw_maestro.application.scheduler import FleetScheduler
from robo_claw_maestro.application.task_dispatcher import TaskDispatcher
from robo_claw_maestro.domain.event import DomainEvent
from robo_claw_maestro.domain.mission import Mission, MissionStatus
from robo_claw_maestro.domain.robot import Capability, Robot, RobotConnectionState
from robo_claw_maestro.domain.task import Task

from .emulated_fleet import FaultSettings, FleetSettings, SimulatedFleet
from .outcome_model import LogNormal, OutcomeModel, OutcomeParams, group_key
from .virtual_clock import VirtualClock, run_virtual


def _params(median: float, sigma: float, pi_success: float = 0.9) -> OutcomeParams:
    rest = 1.0 - pi_success
    return OutcomeParams(
        pi={"succeeded": pi_success, "failed": rest * 0.8, "stopped": rest * 0.2},
        durations={
            "succeeded": LogNormal(math.log(median), sigma),
            "failed": LogNormal(math.log(median * 0.6), sigma * 1.5),
            "stopped": LogNormal(math.log(median * 0.5), 0.6),
        },
        meta={"source": "assumed"},
    )


# Assumed skill models (paper §5.1: manipulation durations are set by assumption).
ASSUMED_SKILLS: dict[str, OutcomeParams] = {
    "navigate_to": _params(30.0, 0.25),
    "clear_table": _params(15.0, 0.30),
    "scan_area": _params(8.0, 0.30, 0.95),
    "pass_corridor": _params(20.0, 0.30),
}
ASSUMED_COSTS = SkillCosts(
    attempt={skill: math.exp(p.durations["succeeded"].mu) for skill, p in ASSUMED_SKILLS.items()},
    duplicate={"navigate_to": 10.0, "scan_area": 5.0, "pass_corridor": 120.0, "clear_table": 500.0},
    unsafe=frozenset({"clear_table"}),
)
ROBOTS = {"r1": "mobile_manipulator", "r2": "wheeled_humanoid"}
POLICIES = ("P1", "P2", "P3", "P4", "P5")


@dataclass(frozen=True, slots=True)
class Condition:
    name: str
    fault_probability: float
    kinds: tuple[str, ...] = ("stream_break", "delayed_result", "process_restart", "coupled_stop")


DEFAULT_CONDITIONS = (
    Condition("no_fault", 0.0),
    Condition("faults_20", 0.2),
    Condition("faults_50", 0.5),
)


@dataclass(frozen=True, slots=True)
class MissionSpec:
    mission_id: str
    family: str
    tasks: tuple[dict[str, Any], ...]
    nominal_sec: float
    deadline_sec: float | None
    backup: bool
    seed: int


def _task(task_id, skill, deps=(), effect=None, resources=()) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "skill": skill,
        "deps": tuple(deps),
        "effect": effect,
        "resources": tuple(resources),
    }


_FAMILIES = {
    "kitchen": (
        _task("nav", "navigate_to"),
        _task("clear", "clear_table", ["nav"], "table_cleared", ["kitchen_table"]),
    ),
    "observe_act": (
        _task("scan", "scan_area", effect="area_scanned"),
        _task("clear", "clear_table", ["scan"], "table_cleared", ["kitchen_table"]),
    ),
    "passage": (
        _task("nav1", "navigate_to"),
        _task("corridor", "pass_corridor", ["nav1"], "through_corridor", ["corridor"]),
        _task("nav2", "navigate_to", ["corridor"]),
    ),
}


def generate_missions(
    count: int,
    *,
    seed: int = 0,
    deadline_factor: float = 2.5,
    latency_sec: float = 1.0,
    skills: Mapping[str, OutcomeParams] = ASSUMED_SKILLS,
) -> list[MissionSpec]:
    families = list(_FAMILIES)
    rng = random.Random(seed)
    missions = []
    for index in range(count):
        family = families[index % len(families)]
        tasks = _FAMILIES[family]
        nominal = sum(
            latency_sec + math.exp(skills[item["skill"]].durations["succeeded"].mu)
            for item in tasks
        )
        with_deadline = index % 2 == 0
        missions.append(
            MissionSpec(
                mission_id=f"m{index:04d}",
                family=family,
                tasks=tasks,
                nominal_sec=nominal,
                deadline_sec=deadline_factor * nominal if with_deadline else None,
                # A backup re-runs the chain up to the unknown task; for the passage the
                # remaining steps stay on the original robot, so it has no backup.
                backup=with_deadline and family != "passage",
                seed=rng.randrange(2**31),
            )
        )
    return missions


def _robots(spec: MissionSpec, skills: Iterable[str]) -> list[Robot]:
    robots = []
    for robot_id, robot_type in ROBOTS.items():
        if robot_id == "r2" and not spec.backup:
            continue
        robot = Robot(
            robot_id,
            robot_id,
            robot_type=robot_type,
            connection_state=RobotConnectionState.ONLINE,
            battery_percentage=90.0,
        )
        for skill in skills:
            robot.add_capability(Capability(skill, risk_level="low"))
        robots.append(robot)
    return robots


def build_mission(
    spec: MissionSpec, robots: Sequence[Robot], timeout_factor: float, max_attempts: int = 2
) -> Mission:
    mission = Mission(spec.mission_id, f"{spec.family} mission")
    tasks = []
    for item in spec.tasks:
        params: dict[str, Any] = {"preferred_robot_id": "r1"}
        if item["effect"]:
            params["postcondition"] = {
                "condition": "EffectObserved",
                "params": {"effect": item["effect"]},
            }
        if item["resources"]:
            params["resources"] = list(item["resources"])
        median = math.exp(ASSUMED_SKILLS[item["skill"]].durations["succeeded"].mu)
        tasks.append(
            Task(
                item["task_id"],
                spec.mission_id,
                f"{item['skill']} {item['task_id']}",
                task_type="skill",
                skill_name=item["skill"],
                params=params,
                required_capabilities={item["skill"]},
                depends_on=set(item["deps"]),
                timeout_sec=timeout_factor * median,
                max_attempts=max_attempts,  # ordinary retry of a reported failure
            )
        )
    mission.add_tasks(tasks)
    catalog = [
        {
            "robot_id": robot.robot_id,
            "connection_state": "ONLINE",
            "capabilities": sorted(robot.capabilities),
        }
        for robot in robots
    ]
    attach_behavior_tree(mission, catalog, None, {})
    return mission


class _TimedEvents(InMemoryEventRepository):
    def __init__(self, clock: VirtualClock) -> None:
        super().__init__()
        self._clock = clock
        self.timeline: list[tuple[float, str, dict[str, Any]]] = []

    def append(self, event: DomainEvent) -> None:
        self.timeline.append((self._clock.now, event.event_type, dict(event.payload)))
        super().append(event)


@dataclass(frozen=True, slots=True)
class RunSettings:
    """Coordinator, policy and fleet settings shared by all missions of one run."""

    costs: CostSettings = CostSettings()
    skill_costs: SkillCosts = ASSUMED_COSTS
    timing: TimingSettings = TimingSettings()
    recovery: RecoverySettings = RecoverySettings()
    fleet: FleetSettings = FleetSettings()
    fixed_timeout_sec: float = 60.0  # P1, P2, P4
    timeout_factor: float = 3.0  # robot skill timeout = factor * median
    poll_sec: float = 1.0
    max_mission_sec: float = 1800.0
    outage_sec: float = 10.0
    robot_wait_sec: float = 60.0  # an Action waits this long for its robot to return


@dataclass(slots=True)
class MissionOutcome:
    mission_id: str
    family: str
    policy: str
    condition: str
    status: str
    completion_sec: float
    has_deadline: bool
    deadline_met: bool | None
    warning_lead_sec: float | None
    duplicates: int
    duplicates_unsafe: int
    premature: int
    incorrect_recoveries: int
    recovery_delays: list[float]
    unrecovered_failures: int
    escalations: int
    reports_relied_on: int
    attempts: int
    faults: dict[str, int] = field(default_factory=dict)
    decisions: dict[str, int] = field(default_factory=dict)

    @property
    def completed(self) -> bool:
        return self.status == MissionStatus.SUCCEEDED.value


def _policy(label: str, settings: RunSettings):
    name, _, timeout = label.partition("@")
    fixed = float(timeout) if timeout else settings.fixed_timeout_sec
    if name in {"P1", "P2"}:
        return build_policy(name, timeout_sec=fixed)
    if name == "P4":
        return build_policy(name, timeout_sec=fixed)
    return build_policy(name, costs=settings.costs)


def run_mission(
    spec: MissionSpec,
    policy_label: str,
    condition: Condition,
    *,
    settings: RunSettings | None = None,
    skills: Mapping[str, OutcomeParams] = ASSUMED_SKILLS,
    model: OutcomeModel | None = None,
) -> MissionOutcome:
    """Run one mission under one policy and one fault condition on a virtual clock."""
    settings = settings or RunSettings()
    belief_model = model or OutcomeModel(
        {group_key("*", skill): params for skill, params in skills.items()}
    )

    async def main(clock: VirtualClock) -> MissionOutcome:
        robots = _robots(spec, skills)
        registry = RobotRegistry(None)  # type: ignore[arg-type]
        for robot in robots:
            registry.register(robot)
        fleet = SimulatedFleet(
            skills,
            registry,
            seed=f"{spec.seed}:{condition.name}",
            faults=FaultSettings(
                probability=condition.fault_probability,
                kinds=condition.kinds,
                outage_sec=settings.outage_sec,
            ),
            settings=settings.fleet,
            unsafe_skills=settings.skill_costs.unsafe,
        )
        events = _TimedEvents(clock)
        orchestrator = MissionOrchestrator(
            FleetScheduler(registry), TaskDispatcher(registry, fleet), event_repository=events
        )
        controller = RecoveryController(
            _policy(policy_label, settings),
            model=belief_model,
            settings=settings.recovery,
            skill_costs=settings.skill_costs,
            records=fleet,
            observer=fleet,
            escalation=fleet,
            durations=ModelDurations(belief_model),
            timing=settings.timing,
            wall_clock=clock.wall,
        )
        controller.hooks.append(fleet.audit)
        runner = MissionTreeRunner(
            orchestrator,
            registry,
            poll_sec=settings.poll_sec,
            recovery=controller,
            observer=fleet,
            wall_clock=clock.wall,
            robot_wait_sec=settings.robot_wait_sec,
        )
        mission = build_mission(spec, robots, settings.timeout_factor)
        if spec.deadline_sec is not None:
            set_mission_deadline(
                mission, deadline_at=clock.wall() + timedelta(seconds=spec.deadline_sec)
            )
        fleet.register_mission(mission)
        orchestrator.create(mission)
        started = clock.now
        runner.start(mission.mission_id)
        try:
            await asyncio.wait_for(runner.wait(mission.mission_id), settings.max_mission_sec)
        except TimeoutError:
            runner.cancel(mission.mission_id)
            await runner.wait(mission.mission_id)
        finished = clock.now - started
        fleet.finalize()
        final = orchestrator.get(mission.mission_id)
        timeline = events.timeline
        warning = next((at for at, kind, _ in timeline if kind == "mission.deadline_at_risk"), None)
        decisions: dict[str, int] = {}
        for _, kind, payload in timeline:
            if kind == "recovery.decision":
                key = str(payload.get("decision"))
                decisions[key] = decisions.get(key, 0) + 1
        met = None
        lead = None
        if spec.deadline_sec is not None:
            met = final.status is MissionStatus.SUCCEEDED and finished <= spec.deadline_sec
            if warning is not None:
                lead = spec.deadline_sec - (warning - started)
        counts = fleet.counts
        return MissionOutcome(
            mission_id=spec.mission_id,
            family=spec.family,
            policy=policy_label,
            condition=condition.name,
            status=final.status.value,
            completion_sec=finished,
            has_deadline=spec.deadline_sec is not None,
            deadline_met=met,
            warning_lead_sec=lead,
            duplicates=counts.duplicates,
            duplicates_unsafe=counts.duplicates_unsafe,
            premature=counts.premature,
            incorrect_recoveries=counts.incorrect_recoveries,
            recovery_delays=list(counts.recovery_delays),
            unrecovered_failures=counts.unrecovered_failures,
            escalations=counts.escalations,
            reports_relied_on=sum(1 for _, kind, _ in timeline if kind == "task.report_relied_on"),
            attempts=counts.attempts,
            faults=dict(counts.faults),
            decisions=decisions,
        )

    return run_virtual(main)


def run_phase_c(
    missions: Sequence[MissionSpec],
    policies: Sequence[str] = POLICIES,
    conditions: Sequence[Condition] = DEFAULT_CONDITIONS,
    *,
    settings: RunSettings | None = None,
    skills: Mapping[str, OutcomeParams] = ASSUMED_SKILLS,
    model: OutcomeModel | None = None,
) -> list[MissionOutcome]:
    outcomes = []
    for condition in conditions:
        for policy in policies:
            for spec in missions:
                outcomes.append(
                    run_mission(
                        spec, policy, condition, settings=settings, skills=skills, model=model
                    )
                )
    return outcomes


# ------------------------------------------------------------------- analysis
MEASURES = (
    "duplicates",
    "duplicates_unsafe",
    "premature",
    "incorrect_recoveries",
    "recovery_delay_sec",
    "completion_sec",
    "not_completed",
    "deadline_missed",
    "warning_lead_sec",
    "escalations",
    "reports_relied_on",
)


def _values(outcomes: Sequence[MissionOutcome], measure: str) -> list[float]:
    if measure == "recovery_delay_sec":
        return [delay for item in outcomes for delay in item.recovery_delays]
    if measure == "completion_sec":
        return [item.completion_sec for item in outcomes if item.completed]
    if measure == "not_completed":
        return [0.0 if item.completed else 1.0 for item in outcomes]
    if measure == "deadline_missed":
        return [0.0 if item.deadline_met else 1.0 for item in outcomes if item.has_deadline]
    if measure == "warning_lead_sec":
        return [
            item.warning_lead_sec
            for item in outcomes
            if item.has_deadline and not item.deadline_met and item.warning_lead_sec is not None
        ]
    return [float(getattr(item, measure)) for item in outcomes]


def bootstrap_ci(
    values: Sequence[float], *, resamples: int = 1000, level: float = 0.95, seed: int = 0
) -> tuple[float, float, float] | None:
    """Mean and percentile bootstrap interval; ``None`` without values."""
    if not values:
        return None
    mean = statistics.fmean(values)
    if len(values) == 1 or resamples <= 0:
        return mean, mean, mean
    rng = random.Random(seed)
    n = len(values)
    means = sorted(statistics.fmean(rng.choices(values, k=n)) for _ in range(resamples))
    low = means[int((1.0 - level) / 2 * (resamples - 1))]
    high = means[int((1.0 + level) / 2 * (resamples - 1))]
    return mean, low, high


def summarize(
    outcomes: Sequence[MissionOutcome], *, resamples: int = 1000, seed: int = 0
) -> list[dict[str, Any]]:
    """One row per (condition, policy): mean and 95% bootstrap CI of every measure."""
    groups: dict[tuple[str, str], list[MissionOutcome]] = {}
    for item in outcomes:
        groups.setdefault((item.condition, item.policy), []).append(item)
    rows = []
    for (condition, policy), items in sorted(groups.items()):
        row: dict[str, Any] = {"condition": condition, "policy": policy, "missions": len(items)}
        for measure in MEASURES:
            ci = bootstrap_ci(_values(items, measure), resamples=resamples, seed=seed)
            row[measure] = (
                None
                if ci is None
                else {"mean": round(ci[0], 4), "low": round(ci[1], 4), "high": round(ci[2], 4)}
            )
        rows.append(row)
    return rows


def outcome_to_json(outcome: MissionOutcome) -> str:
    return json.dumps(asdict(outcome), ensure_ascii=False)


def sensitivity(
    missions: Sequence[MissionSpec],
    condition: Condition,
    *,
    duplicate_scales: Sequence[float] = (0.1, 1.0, 10.0),
    quantiles: Sequence[float] = (0.9, 0.95, 0.99),
    margins: Sequence[float] = (2.0, 5.0, 10.0),
    base: RunSettings | None = None,
) -> list[dict[str, Any]]:
    """P5 under varied duplicate/delay cost ratio, quantile ``q`` and margin ``m``."""
    base = base or RunSettings()
    rows = []
    for scale in duplicate_scales:
        costs = SkillCosts(
            attempt=base.skill_costs.attempt,
            duplicate={k: v * scale for k, v in base.skill_costs.duplicate.items()},
            unsafe=base.skill_costs.unsafe,
        )
        for quantile in quantiles:
            for margin in margins:
                timing = TimingSettings(
                    dispatch_latency_sec=base.timing.dispatch_latency_sec,
                    observe_sec=base.timing.observe_sec,
                    margin_sec=margin,
                    check_timeout_sec=base.timing.check_timeout_sec,
                    duration_quantile=quantile,
                    confirm_delta=base.timing.confirm_delta,
                )
                settings = replace(base, skill_costs=costs, timing=timing)
                outcomes = [run_mission(m, "P5", condition, settings=settings) for m in missions]
                summary = summarize(outcomes, resamples=200)[0]
                rows.append(
                    {
                        "duplicate_scale": scale,
                        "quantile": quantile,
                        "margin_sec": margin,
                        **summary,
                    }
                )
    return rows
