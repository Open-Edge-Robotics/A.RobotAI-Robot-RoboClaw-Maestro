"""Production API composition root."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from robo_claw_maestro.adapters.database.migrations import upgrade_database
from robo_claw_maestro.adapters.database.sqlmodel import (
    SqlModelApprovalRepository,
    SqlModelCommandRepository,
    SqlModelEventRepository,
    SqlModelMissionRepository,
    SqlModelRobotRepository,
    SqlModelStore,
    SqlResourceLockManager,
)
from robo_claw_maestro.adapters.grpc.fleet_control_server import (
    FleetControlHub,
    FleetControlServer,
    FleetPreferredGateway,
)
from robo_claw_maestro.adapters.grpc.multi_robot import MultiRobotGateway
from robo_claw_maestro.adapters.llm.factory import build_llm_provider
from robo_claw_maestro.agent.behavior_tree import BehaviorTreeStore
from robo_claw_maestro.agent.fleet_view import (
    fleet_capabilities,
    fleet_catalog,
    profile_capabilities,
)
from robo_claw_maestro.agent.knowledge import KnowledgeBase
from robo_claw_maestro.agent.maestro_agent import MaestroAgent
from robo_claw_maestro.agent.planner import MissionPlanParser
from robo_claw_maestro.api.app import create_app
from robo_claw_maestro.application.approval_service import ApprovalService
from robo_claw_maestro.application.deadline import (
    ChainedDurations,
    DeadlineMonitor,
    DurationEstimator,
    FixedDurations,
    ModelDurations,
    TimingSettings,
)
from robo_claw_maestro.application.mission_orchestrator import MissionOrchestrator
from robo_claw_maestro.application.reconciliation import ReconciliationService
from robo_claw_maestro.application.robot_monitor import RobotMonitor
from robo_claw_maestro.application.robot_registry import RobotRegistry
from robo_claw_maestro.application.scheduler import FleetScheduler
from robo_claw_maestro.application.task_dispatcher import TaskDispatcher
from robo_claw_maestro.config import Settings
from robo_claw_maestro.domain.policies import SchedulingSafetyPolicy
from robo_claw_maestro.domain.robot import Capability, Robot
from robo_claw_maestro.logging import configure_logging
from robo_claw_maestro.telemetry.metrics import MaestroMetrics
from robo_claw_maestro.telemetry.tracing import init_tracing


def build_app():
    """Wire adapters and application services.

    Robots with an ``endpoint`` use one RosGrpc channel each. API startup does
    not contact robots or issue physical commands; synchronization is explicit.
    """
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    logging.getLogger(__name__).info(init_tracing())
    if settings.auto_create_schema:
        upgrade_database(settings.database_url)
    store = SqlModelStore(settings.database_url)
    endpoints = {
        str(item["robot_id"]): str(item["endpoint"])
        for item in settings.robots
        if item.get("robot_id") and item.get("endpoint")
    }
    ros_gateway = MultiRobotGateway.from_endpoints(endpoints) if endpoints else MultiRobotGateway()
    fleet_hub = FleetControlHub() if settings.fleet_control_enabled else None
    gateway = FleetPreferredGateway(fleet_hub, ros_gateway) if fleet_hub else ros_gateway
    if settings.fault_plan_path:
        # Experiments only (Phase B): inject communication faults between Maestro and robots.
        from robo_claw_maestro.experiment.fault_injection import (
            FaultInjectingRobotGateway,
            FaultPlan,
        )

        plan = FaultPlan.load(settings.fault_plan_path)
        gateway = FaultInjectingRobotGateway(gateway, plan)
        logging.getLogger(__name__).warning(
            "FAULT INJECTION ENABLED: plan=%s rules=%d log=%s (do not use in operation)",
            settings.fault_plan_path,
            len(plan.rules),
            plan.log_path,
        )
    robot_repository = SqlModelRobotRepository(store)
    event_repository = SqlModelEventRepository(store)
    registry = RobotRegistry(
        gateway,
        heartbeat_timeout_sec=settings.heartbeat_timeout_sec,
        repository=robot_repository,
        event_repository=event_repository,
    )
    if fleet_hub is not None:
        fleet_hub.attach_registry(registry)

    for item in settings.robots:
        robot_id = str(item.get("robot_id", "")).strip()
        if not robot_id or robot_repository.get(robot_id) is not None:
            continue
        capabilities = {str(name): Capability(str(name)) for name in item.get("capabilities", [])}
        registry.register(
            Robot(
                robot_id=robot_id,
                display_name=str(item.get("display_name") or robot_id),
                robot_type=str(item.get("robot_type") or "unknown"),
                site_id=str(item.get("site_id") or ""),
                map_id=str(item.get("map_id") or ""),
                map_version=str(item.get("map_version") or ""),
                frame_id=str(item.get("frame_id") or "map"),
                capabilities=capabilities,
            )
        )
    metrics = MaestroMetrics()
    dispatcher = TaskDispatcher(
        registry,
        gateway,
        command_repository=SqlModelCommandRepository(store),
        metrics=metrics,
        dispatch_mode=settings.dispatch_mode,
        allowed_skills=settings.allowed_skills,
    )
    orchestrator = MissionOrchestrator(
        FleetScheduler(
            registry,
            SchedulingSafetyPolicy(battery_exempt_robot_ids=settings.battery_exempt_robot_ids),
        ),
        dispatcher,
        mission_repository=SqlModelMissionRepository(store),
        event_repository=event_repository,
        resource_locks=SqlResourceLockManager(store),
    )
    approval_service = ApprovalService(
        registry,
        SqlModelApprovalRepository(store),
        event_repository,
        allowed_skills=set(settings.allowed_skills)
        if settings.allowed_skills is not None
        else None,
    )
    reconciliation = ReconciliationService(registry)

    async def startup_reconcile() -> None:
        await orchestrator.reconcile_all(reconciliation)

    knowledge = KnowledgeBase(settings.knowledge_dir)
    maestro_agent = None
    llm_provider = build_llm_provider(settings)
    if llm_provider is not None:
        static_capabilities = {
            str(capability)
            for robot in settings.robots
            for capability in robot.get("capabilities", [])
        }

        # Robots report capabilities on FleetControl registration, so read the registry live.
        # A robot that registers without capabilities falls back to its robots.md profile, so
        # the prompt, the validator, and the dry-run describe the same fleet.
        def profile_capability_map() -> dict[str, set[str]]:
            return profile_capabilities(knowledge.robot_profiles())

        def current_capabilities() -> set[str]:
            return fleet_capabilities(
                registry.list(), profile_capability_map(), static=static_capabilities
            )

        def fleet_robot_ids() -> set[str]:
            return set(endpoints) | {robot.robot_id for robot in registry.list()}

        def current_catalog() -> list[dict[str, object]]:
            return fleet_catalog(registry.list(), profile_capability_map())

        maestro_agent = MaestroAgent(
            llm_provider,
            MissionPlanParser(
                current_capabilities,
                known_robot_ids=fleet_robot_ids,
                single_skill=settings.plan_single_skill,
                max_tasks=settings.plan_max_tasks,
            ),
            timeout_sec=settings.llm_timeout_sec,
            fleet_catalog=current_catalog,
            knowledge=knowledge,
        )
    fleet_server = None
    if fleet_hub is not None:
        fleet_server = FleetControlServer(
            fleet_hub,
            host=settings.fleet_control_host,
            port=settings.fleet_control_port,
            certificate_path=settings.fleet_tls_certificate,
            private_key_path=settings.fleet_tls_private_key,
            client_ca_path=settings.fleet_tls_client_ca,
        )
    return create_app(
        registry,
        orchestrator,
        readiness_check=store.healthcheck,
        read_token=settings.read_token,
        control_token=settings.control_token,
        admin_token=settings.admin_token,
        maestro_agent=maestro_agent,
        robot_monitor=RobotMonitor(registry, gateway, metrics=metrics),
        startup_hook=startup_reconcile,
        fleet_control_server=fleet_server,
        metrics=metrics,
        control_rate_limit_per_minute=settings.control_rate_limit_per_minute,
        event_retention_days=settings.event_retention_days,
        event_stream_replay_limit=settings.event_stream_replay_limit,
        approval_service=approval_service,
        knowledge=knowledge,
        behavior_trees=BehaviorTreeStore(Path(settings.knowledge_dir) / "behavior_trees"),
        deadline_monitor=build_deadline_monitor(settings),
        recovery=build_recovery(settings, fleet_hub),
    )


def build_recovery(settings: Settings, fleet_hub: FleetControlHub | None):
    """Recovery policy for UNKNOWN results; ``None`` keeps the hold-for-a-person behavior.

    The execution-record check uses FleetControl when it is enabled. No condition
    observer and no escalation handler are wired here yet, so an escalation holds the
    task UNKNOWN for an operator as before.
    """
    if not settings.recovery_policy:
        return None
    from robo_claw_maestro.adapters.grpc.fleet_record_source import FleetControlRecordSource
    from robo_claw_maestro.application.recovery import (
        RecoveryController,
        RecoverySettings,
        SkillCosts,
    )
    from robo_claw_maestro.application.recovery_policy import CostSettings, build_policy

    raw = json.loads(settings.recovery_costs_json) if settings.recovery_costs_json else {}
    costs = CostSettings(
        **{
            key: float(raw[key])
            for key in ("delay_per_sec", "human", "miss", "accept_threshold", "wrong_accept")
            if key in raw
        },
        confirm_delta=settings.deadline_confirm_delta,
    )
    name = settings.recovery_policy
    if name in {"P1", "P2", "P4"}:
        policy = build_policy(name, timeout_sec=settings.recovery_fixed_timeout_sec)
    else:
        policy = build_policy(name, costs=costs)
    monitor = build_deadline_monitor(settings)
    model = None
    if settings.outcome_model_path:
        from robo_claw_maestro.experiment.outcome_model import OutcomeModel

        model = OutcomeModel.from_dict(
            json.loads(Path(settings.outcome_model_path).read_text(encoding="utf-8"))
        )
    controller = RecoveryController(
        policy,
        model=model,
        settings=RecoverySettings(
            review_sec=settings.recovery_review_sec,
            max_new_attempts=settings.recovery_max_new_attempts,
        ),
        skill_costs=SkillCosts.from_dict(raw.get("skills") or {}),
        records=FleetControlRecordSource(fleet_hub) if fleet_hub is not None else None,
        durations=monitor.estimator,  # same durations as the deadline monitor
        timing=monitor.timing,
    )
    logging.getLogger(__name__).warning(
        "RECOVERY POLICY ENABLED: %s (record check: %s)",
        name,
        "FleetControl" if fleet_hub is not None else "none",
    )
    return controller


def build_deadline_monitor(settings: Settings) -> DeadlineMonitor:
    """Decision times for missions with a deadline (advisory events only)."""
    estimators: list[DurationEstimator] = []
    if settings.outcome_model_path:
        estimators.append(ModelDurations.load(settings.outcome_model_path))
    estimators.append(FixedDurations.from_json(settings.skill_durations_json))
    return DeadlineMonitor(
        ChainedDurations(estimators),
        TimingSettings(
            dispatch_latency_sec=settings.deadline_dispatch_latency_sec,
            observe_sec=settings.deadline_observe_sec,
            margin_sec=settings.deadline_margin_sec,
            check_timeout_sec=settings.deadline_check_timeout_sec,
            duration_quantile=settings.deadline_duration_quantile,
            confirm_delta=settings.deadline_confirm_delta,
        ),
    )


app = build_app()
