"""Optional FastAPI application for the first Maestro vertical slice."""

import asyncio
import hmac
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict
from datetime import datetime
from typing import Any
from uuid import uuid4

from robo_claw_maestro.adapters.grpc.fleet_control_server import FleetControlServer
from robo_claw_maestro.agent.behavior_tree import (
    CONDITIONS,
    BehaviorTreeStore,
    UnknownTree,
    plan_to_tree,
    split_by_robot,
    validate_tree,
    with_paths,
)
from robo_claw_maestro.agent.knowledge import KnowledgeBase, KnowledgeDocument, UnknownDocument
from robo_claw_maestro.agent.maestro_agent import (
    LlmProviderError,
    MaestroAgent,
    ReplanningBudgetExceeded,
)
from robo_claw_maestro.agent.planner import PlanValidationError
from robo_claw_maestro.api.event_stream import EventStreamFeed
from robo_claw_maestro.application.approval_service import ApprovalService
from robo_claw_maestro.application.bt_runner import (
    MissionTreeRunner,
    TreeRunConflict,
    mission_tree,
)
from robo_claw_maestro.application.deadline import (
    DeadlineMonitor,
    mission_deadline,
    set_mission_deadline,
)
from robo_claw_maestro.application.mission_orchestrator import MissionOrchestrator
from robo_claw_maestro.application.recovery import RecoveryController
from robo_claw_maestro.application.robot_monitor import RobotMonitor
from robo_claw_maestro.application.robot_registry import RobotRegistry
from robo_claw_maestro.domain.approval import ApprovalRequest
from robo_claw_maestro.domain.event import DomainEvent
from robo_claw_maestro.domain.mission import Mission
from robo_claw_maestro.domain.task import Task
from robo_claw_maestro.telemetry.metrics import MaestroMetrics
from robo_claw_maestro.telemetry.tracing import (
    process_inputs,
    process_outputs,
    set_current_metadata,
    traceable,
)


@traceable(
    run_type="chain",
    name="maestro_api_request",
    tags=["component:maestro", "boundary:http"],
    process_inputs=process_inputs,
    process_outputs=process_outputs,
)
async def _trace_api_request(method: str, path: str, request, call_next):
    set_current_metadata({"component": "maestro", "http_method": method, "http_path": path})
    return await call_next(request)


def _robot_json(robot: Any) -> dict[str, Any]:
    data = asdict(robot)
    data["connection_state"] = robot.connection_state.value
    data["operational_state"] = robot.operational_state.value
    data["last_seen_at"] = robot.last_seen_at.isoformat() if robot.last_seen_at else None
    data["capabilities"] = sorted(robot.capabilities)
    return data


def _task_json(task: Task) -> dict[str, Any]:
    data = asdict(task)
    data["status"] = task.status.value
    data["required_capabilities"] = sorted(task.required_capabilities)
    data["depends_on"] = sorted(task.depends_on)
    return data


def _approval_json(approval: ApprovalRequest) -> dict[str, Any]:
    data = asdict(approval)
    data["status"] = approval.status.value
    for name in ("created_at", "expires_at", "decided_at"):
        value = getattr(approval, name)
        data[name] = value.isoformat() if value else None
    return data


def _event_json(event: DomainEvent) -> dict[str, Any]:
    return {
        "event_id": event.event_id,
        "event_type": event.event_type,
        "aggregate_type": event.aggregate_type,
        "aggregate_id": event.aggregate_id,
        "occurred_at": event.occurred_at.isoformat(),
        "payload": event.payload,
        "actor": event.actor,
        "correlation_id": event.correlation_id,
    }


def _document_json(document: KnowledgeDocument) -> dict[str, Any]:
    data = asdict(document)
    data["updated_at"] = document.updated_at.isoformat() if document.updated_at else None
    return data


def _run_summary(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    return {key: value for key, value in snapshot.items() if key != "nodes"}


def _mission_json(mission: Mission) -> dict[str, Any]:
    data = asdict(mission)
    data["status"] = mission.status.value
    data["tasks"] = [_task_json(task) for task in mission.tasks.values()]
    return data


def create_app(
    registry: RobotRegistry,
    orchestrator: MissionOrchestrator,
    readiness_check: Callable[[], bool] | None = None,
    *,
    read_token: str = "",
    control_token: str = "",
    admin_token: str = "",
    maestro_agent: MaestroAgent | None = None,
    robot_monitor: RobotMonitor | None = None,
    startup_hook: Callable[[], Awaitable[None]] | None = None,
    fleet_control_server: FleetControlServer | None = None,
    metrics: MaestroMetrics | None = None,
    control_rate_limit_per_minute: int = 120,
    event_retention_days: int = 30,
    event_stream_replay_limit: int = 200,
    approval_service: ApprovalService | None = None,
    knowledge: KnowledgeBase | None = None,
    behavior_trees: BehaviorTreeStore | None = None,
    tree_runner: MissionTreeRunner | None = None,
    deadline_monitor: DeadlineMonitor | None = None,
    recovery: RecoveryController | None = None,
):
    """Create the HTTP app.

    FastAPI is an optional dependency so domain tests do not require a web
    framework. Install ``.[api]`` to run this adapter.
    """
    if control_rate_limit_per_minute < 1:
        raise ValueError("control_rate_limit_per_minute must be positive")
    if event_retention_days < 1:
        raise ValueError("event_retention_days must be positive")
    if event_stream_replay_limit < 0:
        raise ValueError("event_stream_replay_limit must not be negative")
    try:
        from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
        from fastapi.responses import JSONResponse
        from pydantic import BaseModel, Field
    except ImportError as exc:  # pragma: no cover - exercised in deployment
        raise RuntimeError("install robo-claw-maestro[api] to use the HTTP API") from exc

    class TaskInput(BaseModel):
        task_id: str
        instruction: str
        task_type: str = "instruction"
        skill_name: str = ""
        params: dict[str, Any] = Field(default_factory=dict)
        required_capabilities: set[str] = Field(default_factory=set)
        depends_on: set[str] = Field(default_factory=set)
        priority: int = 0
        timeout_sec: float = 300.0
        max_attempts: int = 1

    class DirectTaskInput(BaseModel):
        instruction: str = Field(min_length=1, max_length=4000)
        required_capabilities: set[str] = Field(default_factory=set)
        timeout_sec: float = Field(default=300.0, gt=0, le=3600)
        max_attempts: int = Field(default=1, ge=1, le=5)

    class SkillInput(BaseModel):
        params: dict[str, Any] = Field(default_factory=dict)
        timeout_sec: float = Field(default=30.0, gt=0, le=3600)
        requested_by: str = Field(default="api", min_length=1, max_length=200)

    class ApprovalDecisionInput(BaseModel):
        actor: str = Field(min_length=1, max_length=200)

    class GoalInput(BaseModel):
        goal: str = Field(min_length=1, max_length=8000)
        created_by: str = Field(default="api", min_length=1, max_length=200)
        auto_start: bool = False

    class DryRunInput(BaseModel):
        goal: str = Field(min_length=1, max_length=8000)
        include_profiles: bool = True

    class DocumentInput(BaseModel):
        content: str = Field(max_length=64 * 1024)

    class TreeFromPlanInput(BaseModel):
        name: str = Field(default="plan", max_length=64)
        goal: str = Field(default="", max_length=8000)
        tasks: list[dict[str, Any]] = Field(default_factory=list)
        repeat: dict[str, Any] | None = None
        battery_guard_pct: int | None = Field(default=20, ge=1, le=100)

    class TreeInput(BaseModel):
        document: dict[str, Any]

    class ReplanInput(BaseModel):
        failure_context: dict[str, Any] = Field(default_factory=dict)
        created_by: str = Field(default="api", min_length=1, max_length=200)

    class MissionInput(BaseModel):
        mission_id: str
        goal: str
        priority: int = 0
        created_by: str = "api"
        tasks: list[TaskInput] = Field(default_factory=list)
        # Mission deadline t_D: absolute, or "within N seconds" from acceptance.
        deadline_at: datetime | None = None
        deadline_sec: float | None = Field(default=None, gt=0)

    class DeadlineInput(BaseModel):
        deadline_at: datetime | None = None
        deadline_sec: float | None = Field(default=None, gt=0)

    async def retention_loop() -> None:
        while True:
            registry.cleanup_events(event_retention_days)
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def lifespan(_app):
        stop = asyncio.Event()
        tasks: list[asyncio.Task] = []
        fleet_started = False
        try:
            if fleet_control_server is not None:
                await fleet_control_server.start()
                fleet_started = True
            if startup_hook is not None:
                await startup_hook()
            tasks.append(asyncio.create_task(retention_loop()))
            if robot_monitor is not None:
                tasks.append(asyncio.create_task(robot_monitor.run_fleet(stop)))
            yield
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    await task
            await tree_runner.close()
            if robot_monitor is not None:
                await robot_monitor.close()
            if fleet_started and fleet_control_server is not None:
                await fleet_control_server.stop()

    metrics = metrics or MaestroMetrics()
    tree_runner = tree_runner or MissionTreeRunner(
        orchestrator,
        registry,
        approval_service=approval_service,
        deadline_monitor=deadline_monitor,
        recovery=recovery,
    )

    def mission_view(mission: Mission) -> dict[str, Any]:
        data = _mission_json(tree_runner.mission(mission.mission_id))
        data["behavior_tree_run"] = _run_summary(tree_runner.snapshot(mission.mission_id))
        return data

    control_requests: dict[str, deque[float]] = defaultdict(deque)
    app = FastAPI(title="Robo-Claw Maestro", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def authorize(request, call_next):
        if request.url.path in {"/health", "/ready", "/metrics", "/docs", "/openapi.json"}:
            return await call_next(request)
        header = request.headers.get("authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
        if not read_token and not control_token and not admin_token:
            allowed = True
        else:
            is_admin = bool(admin_token) and hmac.compare_digest(supplied, admin_token)
            is_control = bool(control_token) and hmac.compare_digest(supplied, control_token)
            is_read = bool(read_token) and hmac.compare_digest(supplied, read_token)
            approval_decision = request.method == "POST" and request.url.path.startswith(
                "/api/v1/approvals/"
            )
            allowed = is_admin or (
                not approval_decision and (is_control or (request.method == "GET" and is_read))
            )
        if not allowed:
            return JSONResponse({"detail": "forbidden"}, status_code=403)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            client = request.client.host if request.client else "unknown"
            key = supplied or client
            now = time.monotonic()
            bucket = control_requests[key]
            while bucket and now - bucket[0] >= 60:
                bucket.popleft()
            if len(bucket) >= control_rate_limit_per_minute:
                return JSONResponse(
                    {"detail": "control rate limit exceeded"},
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
            bucket.append(now)
        traced_path = request.url.path.startswith(
            ("/api/v1/goals", "/api/v1/missions", "/api/v1/planning")
        )
        if traced_path and request.method != "GET":
            return await _trace_api_request(request.method, request.url.path, request, call_next)
        return await call_next(request)

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Report process and database health without hiding partial failure."""
        database = "ok" if readiness_check is None or readiness_check() else "unavailable"
        return {"status": "ok", "database": database}

    @app.get("/ready")
    async def ready() -> dict[str, str]:
        """Readiness check that includes the configured persistence backend."""
        if readiness_check is not None and not readiness_check():
            raise HTTPException(status_code=503, detail="database unavailable")
        return {"status": "ready", "database": "ok"}

    @app.get("/metrics")
    async def prometheus_metrics():
        from fastapi import Response

        online = sum(robot.connection_state.value == "ONLINE" for robot in registry.list())
        metrics.connected_robots.set(online)
        if maestro_agent is not None:
            snapshot = maestro_agent.metrics.snapshot()
            metrics.llm_requests.set(snapshot["requests"])
            metrics.llm_validation_errors.set(snapshot["validation_errors"])
        return Response(metrics.render(), media_type="text/plain; version=0.0.4")

    @app.get("/api/v1/robots")
    async def robots() -> list[dict[str, Any]]:
        items = registry.list()
        metrics.connected_robots.set(
            sum(robot.connection_state.value == "ONLINE" for robot in items)
        )
        return [_robot_json(robot) for robot in items]

    @app.get("/api/v1/robots/{robot_id}")
    async def robot(robot_id: str) -> dict[str, Any]:
        try:
            return _robot_json(registry.get(robot_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/robots/synchronize")
    async def synchronize_robots() -> list[dict[str, Any]]:
        return [_robot_json(robot) for robot in await registry.synchronize_all()]

    @app.get("/api/v1/robots/{robot_id}/events")
    async def robot_events(robot_id: str) -> list[dict[str, Any]]:
        try:
            registry.get(robot_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return [_event_json(event) for event in registry.events.list(robot_id)]

    @app.post("/api/v1/robots/{robot_id}/tasks")
    async def execute_robot_task(robot_id: str, payload: DirectTaskInput) -> dict[str, Any]:
        try:
            registry.get(robot_id)
            suffix = uuid4().hex
            mission = Mission(f"direct-{suffix}", payload.instruction, created_by="api")
            mission.add_task(
                Task(
                    task_id=f"task-{suffix}",
                    mission_id=mission.mission_id,
                    instruction=payload.instruction,
                    params={"preferred_robot_id": robot_id},
                    required_capabilities=payload.required_capabilities,
                    timeout_sec=payload.timeout_sec,
                    max_attempts=payload.max_attempts,
                )
            )
            orchestrator.create(mission)
            await orchestrator.run_round(mission.mission_id)
            return _mission_json(mission)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/robots/{robot_id}/skills/{skill_name}")
    async def execute_skill(robot_id: str, skill_name: str, payload: SkillInput) -> dict[str, Any]:
        try:
            if approval_service is None:
                result = await registry.execute_skill(
                    robot_id, skill_name, payload.params, payload.timeout_sec
                )
            else:
                result = await approval_service.request_skill(
                    robot_id,
                    skill_name,
                    payload.params,
                    payload.timeout_sec,
                    payload.requested_by,
                )
            if isinstance(result, ApprovalRequest):
                return JSONResponse(
                    {"approval_required": True, "approval": _approval_json(result)},
                    status_code=202,
                )
            return asdict(result)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/v1/approvals")
    async def approvals(pending_only: bool = True) -> list[dict[str, Any]]:
        if approval_service is None:
            return []
        return [_approval_json(item) for item in approval_service.list(pending_only=pending_only)]

    @app.post("/api/v1/approvals/{approval_id}/approve")
    async def approve_request(approval_id: str, payload: ApprovalDecisionInput) -> dict[str, Any]:
        if approval_service is None:
            raise HTTPException(status_code=503, detail="approval service is not configured")
        try:
            return _approval_json(await approval_service.approve(approval_id, payload.actor))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/approvals/{approval_id}/reject")
    async def reject_request(approval_id: str, payload: ApprovalDecisionInput) -> dict[str, Any]:
        if approval_service is None:
            raise HTTPException(status_code=503, detail="approval service is not configured")
        try:
            return _approval_json(approval_service.reject(approval_id, payload.actor))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/robots/{robot_id}/snapshot")
    async def robot_snapshot(robot_id: str) -> dict[str, Any]:
        try:
            return asdict(await registry.request_snapshot(robot_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/v1/robots/{robot_id}/emergency-stop")
    async def emergency_stop_robot(robot_id: str) -> dict[str, Any]:
        try:
            return asdict(await registry.emergency_stop(robot_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/v1/fleet/emergency-stop")
    async def emergency_stop() -> dict[str, Any]:
        started = time.monotonic()
        result = await registry.emergency_stop_all()
        metrics.emergency_stop_latency.observe(time.monotonic() - started)
        return {
            "requested": result.requested,
            "stopped": list(result.stopped),
            "failed": result.failed,
        }

    @app.post("/api/v1/goals")
    async def create_goal(payload: GoalInput) -> dict[str, Any]:
        if maestro_agent is None:
            raise HTTPException(status_code=503, detail="LLM planner is not configured")
        try:
            mission = await maestro_agent.create_plan(payload.goal, created_by=payload.created_by)
            orchestrator.create(mission)
            if payload.auto_start:
                orchestrator.start(mission.mission_id)
            return _mission_json(mission)
        except PlanValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="LLM provider timeout") from exc
        except LlmProviderError as exc:
            raise HTTPException(status_code=502, detail=f"LLM provider error: {exc}") from exc

    @app.post("/api/v1/planning/dry-run")
    async def planning_dry_run(payload: DryRunInput) -> dict[str, Any]:
        if maestro_agent is None:
            raise HTTPException(status_code=503, detail="LLM planner is not configured")
        try:
            result = await maestro_agent.dry_run(
                payload.goal, include_profiles=payload.include_profiles
            )
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="LLM provider timeout") from exc
        except LlmProviderError as exc:
            raise HTTPException(status_code=502, detail=f"LLM provider error: {exc}") from exc
        return asdict(result)

    def require_knowledge() -> KnowledgeBase:
        if knowledge is None:
            raise HTTPException(status_code=503, detail="knowledge base is not configured")
        return knowledge

    @app.get("/api/v1/knowledge")
    async def knowledge_documents() -> list[dict[str, Any]]:
        return [_document_json(document) for document in require_knowledge().list()]

    @app.get("/api/v1/knowledge/robots/profiles")
    async def knowledge_robot_profiles() -> list[dict[str, Any]]:
        return [asdict(profile) for profile in require_knowledge().robot_profiles()]

    @app.get("/api/v1/knowledge/{name}")
    async def knowledge_document(name: str) -> dict[str, Any]:
        try:
            return _document_json(require_knowledge().get(name))
        except UnknownDocument as exc:
            raise HTTPException(status_code=404, detail=f"unknown document: {name}") from exc

    @app.put("/api/v1/knowledge/{name}")
    async def save_knowledge_document(name: str, payload: DocumentInput) -> dict[str, Any]:
        try:
            return _document_json(require_knowledge().save(name, payload.content))
        except UnknownDocument as exc:
            raise HTTPException(status_code=404, detail=f"unknown document: {name}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc

    @app.post("/api/v1/knowledge/{name}/reset")
    async def reset_knowledge_document(name: str) -> dict[str, Any]:
        try:
            return _document_json(require_knowledge().reset(name))
        except UnknownDocument as exc:
            raise HTTPException(status_code=404, detail=f"unknown document: {name}") from exc

    def robot_skills() -> dict[str, dict[str, Any]]:
        """Live robots plus robots.md profiles; live data wins on the same robot_id."""
        robots: dict[str, dict[str, Any]] = {}
        if knowledge is not None:
            for profile in knowledge.robot_profiles():
                robots[profile.robot_id] = {
                    "source": "profile",
                    "capabilities": set(profile.capabilities),
                }
        for robot in registry.list():
            robots[robot.robot_id] = {"source": "live", "capabilities": set(robot.capabilities)}
        return robots

    def tree_report(document: dict[str, Any]) -> dict[str, Any]:
        skills = {robot_id: item["capabilities"] for robot_id, item in robot_skills().items()}
        issues = validate_tree(document, skills)
        return {
            "document": document,
            "valid": not any(issue.level == "error" for issue in issues),
            "issues": [asdict(issue) for issue in issues],
        }

    def require_trees() -> BehaviorTreeStore:
        if behavior_trees is None:
            raise HTTPException(status_code=503, detail="behavior tree store is not configured")
        return behavior_trees

    @app.get("/api/v1/behavior-trees/catalog")
    async def behavior_tree_catalog() -> dict[str, Any]:
        return {
            "robots": [
                {
                    "robot_id": robot_id,
                    "source": item["source"],
                    "capabilities": sorted(item["capabilities"]),
                }
                for robot_id, item in sorted(robot_skills().items())
            ],
            "conditions": sorted(CONDITIONS),
        }

    @app.post("/api/v1/behavior-trees/from-plan")
    async def behavior_tree_from_plan(payload: TreeFromPlanInput) -> dict[str, Any]:
        if not payload.tasks:
            raise HTTPException(status_code=422, detail="plan has no tasks")
        return tree_report(
            plan_to_tree(
                name=payload.name,
                goal=payload.goal,
                tasks=payload.tasks,
                repeat=payload.repeat,
                battery_guard_pct=payload.battery_guard_pct,
            )
        )

    @app.post("/api/v1/behavior-trees/validate")
    async def behavior_tree_validate(payload: TreeInput) -> dict[str, Any]:
        return tree_report(payload.document)

    @app.get("/api/v1/behavior-trees")
    async def behavior_tree_list() -> list[dict[str, Any]]:
        return require_trees().list()

    @app.get("/api/v1/behavior-trees/{name}")
    async def behavior_tree_get(name: str) -> dict[str, Any]:
        try:
            return tree_report(require_trees().get(name))
        except UnknownTree as exc:
            raise HTTPException(status_code=404, detail=f"unknown behavior tree: {name}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.put("/api/v1/behavior-trees/{name}")
    async def behavior_tree_save(name: str, payload: TreeInput) -> dict[str, Any]:
        try:
            return tree_report(require_trees().save(name, payload.document))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.delete("/api/v1/behavior-trees/{name}")
    async def behavior_tree_delete(name: str) -> dict[str, str]:
        try:
            require_trees().delete(name)
        except UnknownTree as exc:
            raise HTTPException(status_code=404, detail=f"unknown behavior tree: {name}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"deleted": name}

    @app.get("/api/v1/planning/metrics")
    async def planning_metrics() -> dict[str, int | float]:
        if maestro_agent is None:
            raise HTTPException(status_code=503, detail="LLM planner is not configured")
        return maestro_agent.metrics.snapshot()

    @app.get("/api/v1/missions")
    async def missions() -> list[dict[str, Any]]:
        ordered = sorted(orchestrator.list(), key=lambda mission: mission.created_at, reverse=True)
        return [mission_view(mission) for mission in ordered]

    @app.post("/api/v1/missions")
    async def create_mission(payload: MissionInput) -> dict[str, Any]:
        try:
            mission = Mission(
                mission_id=payload.mission_id,
                goal=payload.goal,
                priority=payload.priority,
                created_by=payload.created_by,
            )
            mission.add_tasks(
                Task(
                    task_id=item.task_id,
                    mission_id=payload.mission_id,
                    instruction=item.instruction,
                    task_type=item.task_type,
                    skill_name=item.skill_name,
                    params=item.params,
                    required_capabilities=item.required_capabilities,
                    depends_on=item.depends_on,
                    priority=item.priority,
                    timeout_sec=item.timeout_sec,
                    max_attempts=item.max_attempts,
                )
                for item in payload.tasks
            )
            set_mission_deadline(
                mission, deadline_at=payload.deadline_at, within_sec=payload.deadline_sec
            )
            return _mission_json(orchestrator.create(mission))
        except (ValueError, KeyError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/missions/{mission_id}")
    async def mission(mission_id: str) -> dict[str, Any]:
        try:
            return mission_view(orchestrator.get(mission_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/v1/missions/{mission_id}/behavior-tree")
    async def mission_behavior_tree(mission_id: str) -> dict[str, Any]:
        try:
            current = tree_runner.mission(mission_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        tree = mission_tree(current)
        annotated = {**tree, "root": with_paths(tree["root"])}
        return {
            "mission_id": mission_id,
            "stored": isinstance(current.constraints.get("behavior_tree"), dict),
            "tree": annotated,
            "robots": split_by_robot(annotated),
            "run": tree_runner.snapshot(mission_id),
        }

    class RerunInput(BaseModel):
        failed_only: bool = True

    @app.post("/api/v1/missions/{mission_id}/rerun")
    async def rerun_mission(mission_id: str, payload: RerunInput) -> dict[str, Any]:
        try:
            run = tree_runner.rerun(mission_id, failed_only=payload.failed_only)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TreeRunConflict, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"mission": mission_view(run.mission), "run": run.snapshot()}

    @app.post("/api/v1/missions/{mission_id}/behavior-tree/run")
    async def run_mission_behavior_tree(mission_id: str) -> dict[str, Any]:
        try:
            run = tree_runner.start(mission_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TreeRunConflict, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"mission": mission_view(run.mission), "run": run.snapshot()}

    @app.get("/api/v1/missions/{mission_id}/events")
    async def mission_events(mission_id: str) -> list[dict[str, Any]]:
        try:
            orchestrator.get(mission_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return [_event_json(event) for event in orchestrator.events.list(mission_id)]

    @app.post("/api/v1/missions/{mission_id}/start")
    async def start_mission(mission_id: str) -> dict[str, Any]:
        try:
            return _mission_json(orchestrator.start(mission_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/missions/{mission_id}/pause")
    async def pause_mission(mission_id: str) -> dict[str, Any]:
        try:
            if tree_runner.is_running(mission_id):
                return mission_view(tree_runner.pause(mission_id))
            return mission_view(orchestrator.pause(mission_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/missions/{mission_id}/resume")
    async def resume_mission(mission_id: str) -> dict[str, Any]:
        try:
            if tree_runner.is_running(mission_id):
                return mission_view(tree_runner.resume(mission_id))
            return mission_view(orchestrator.resume(mission_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/missions/{mission_id}/replan")
    async def replan_mission(mission_id: str, payload: ReplanInput) -> dict[str, Any]:
        if maestro_agent is None:
            raise HTTPException(status_code=503, detail="LLM planner is not configured")
        if tree_runner.is_running(mission_id):
            raise HTTPException(status_code=409, detail="behavior tree is running; cancel first")
        try:
            current = orchestrator.get(mission_id)
            replacement = await maestro_agent.replan(
                current,
                payload.failure_context,
                created_by=payload.created_by,
            )
            return _mission_json(orchestrator.replace_plan(replacement))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ReplanningBudgetExceeded as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PlanValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="LLM provider timeout") from exc
        except LlmProviderError as exc:
            raise HTTPException(status_code=502, detail=f"LLM provider error: {exc}") from exc

    @app.post("/api/v1/missions/{mission_id}/deadline")
    async def mission_deadline_update(mission_id: str, payload: DeadlineInput) -> dict[str, Any]:
        """Set t_D (deadline_at, or deadline_sec from now); an empty body clears it."""
        try:
            current = tree_runner.mission(mission_id)
            set_mission_deadline(
                current, deadline_at=payload.deadline_at, within_sec=payload.deadline_sec
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        orchestrator.persist(current)
        deadline = mission_deadline(current)
        return {
            "mission_id": mission_id,
            "deadline_at": deadline.isoformat() if deadline else None,
            "run_deadline": (tree_runner.snapshot(mission_id) or {}).get("deadline", {}),
        }

    @app.post("/api/v1/missions/{mission_id}/cancel")
    async def cancel_mission(mission_id: str) -> dict[str, Any]:
        try:
            if tree_runner.is_running(mission_id):
                return mission_view(tree_runner.cancel(mission_id))
            return mission_view(orchestrator.cancel(mission_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/missions/{mission_id}/run")
    async def run_mission(mission_id: str) -> dict[str, Any]:
        if tree_runner.is_running(mission_id):
            raise HTTPException(
                status_code=409, detail="behavior tree is running; 1회 실행 is disabled"
            )
        try:
            result = await orchestrator.run_round(mission_id)
            return {
                "mission": _mission_json(orchestrator.get(mission_id)),
                "assignments": [asdict(item) for item in result.assignments],
                "blocked_task_ids": list(result.blocked_task_ids),
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.websocket("/api/v1/events/stream")
    async def event_stream(websocket: WebSocket) -> None:
        if read_token or control_token or admin_token:
            supplied = websocket.query_params.get("token", "")
            authorized = (
                (bool(read_token) and hmac.compare_digest(supplied, read_token))
                or (bool(control_token) and hmac.compare_digest(supplied, control_token))
                or (bool(admin_token) and hmac.compare_digest(supplied, admin_token))
            )
            if not authorized:
                await websocket.close(code=4403)
                return
        await websocket.accept()
        metrics.websocket_clients.inc()
        feed = EventStreamFeed(
            (registry.events, orchestrator.events),
            replay_limit=event_stream_replay_limit,
        )
        try:
            for event in feed.replay():
                await websocket.send_json(_event_json(event))
            while True:
                for event in feed.poll():
                    await websocket.send_json(_event_json(event))
                await asyncio.sleep(0.25)
        except WebSocketDisconnect:
            return
        finally:
            metrics.websocket_clients.dec()

    return app
