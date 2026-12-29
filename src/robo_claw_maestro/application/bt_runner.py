"""Execute a mission's behavior tree on the fleet.

Maestro ticks the tree; each ``Action`` leaf is the mission Task with the same name and
is dispatched to its robot through :class:`TaskDispatcher` (``ExecuteSkill`` for skill
tasks). Robots therefore run exactly the planned skills while Maestro keeps the
cross-robot ordering (Sequence stages, Parallel stages, Fallback recovery, repeat loop).

The tree is reactive (book "Behavior Trees in Robotics and AI" §1.3): the root is ticked
every ``poll_sec`` while Actions run in the background and report ``RUNNING``.
Conditions are re-evaluated on every tick, so a Condition left of a running Action that
turns false makes its Sequence fail and the running Action is halted (§3.4). While a
command is in flight the runtime safety monitor also re-checks the robot each tick
(E-stop, failed sensors, battery below the halt level). A halt sends ``cancel_task`` to
the robot; the task's own result still decides its final state. Finished Actions keep
their result for the rest of the cycle, so they are never dispatched twice.

While a tree run is active it is the only writer of its mission: pause, resume and
cancel requests for that mission must go through this runner.
"""

from __future__ import annotations

import asyncio
import math
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from robo_claw_maestro.agent.behavior_tree import plan_to_tree, validate_tree
from robo_claw_maestro.domain.event import DomainEvent
from robo_claw_maestro.domain.mission import Mission, MissionStatus
from robo_claw_maestro.domain.policies import battery_guard
from robo_claw_maestro.domain.robot import RobotConnectionState
from robo_claw_maestro.domain.task import InvalidTaskTransition, Task, TaskStatus
from robo_claw_maestro.ports.evidence import ConditionObserver

from .approval_service import ApprovalService
from .deadline import DeadlineMonitor, DeadlineNotice, recovery_steps
from .mission_orchestrator import MissionOrchestrator
from .recovery import (
    EVIDENCE_HUMAN,
    EVIDENCE_OBSERVED,
    REPORTED_EVIDENCE,
    RecoveryController,
    ResolutionKind,
    UnknownAction,
)
from .robot_registry import RobotRegistry
from .task_dispatcher import skill_arguments

SUCCESS = "SUCCESS"
FAILURE = "FAILURE"
RUNNING = "RUNNING"
WAITING_APPROVAL = "WAITING_APPROVAL"
_STARTABLE = {MissionStatus.DRAFT, MissionStatus.READY, MissionStatus.RUNNING}
# Robot binding problems are resolved at run time (fallback robot or a failed action).
_RUNTIME_ISSUES = ("robot_id가 비어", "알 수 없는 로봇", "capability가 없습니다")


def peer_requests(result: dict[str, Any] | None) -> list[dict[str, Any]]:
    """``peer_requests`` from a robot result, top level or nested under ``result``."""
    result = result or {}
    nested = result.get("result") if isinstance(result.get("result"), dict) else {}
    for container in (result, nested):
        requests = container.get("peer_requests")
        if isinstance(requests, list):
            return [
                item
                for item in requests
                if isinstance(item, dict) and str(item.get("instruction") or "").strip()
            ]
    return []


def _drop_followups(mission: Mission) -> None:
    for task_id in [
        task.task_id for task in mission.tasks.values() if task.params.get("followup_of")
    ]:
        del mission.tasks[task_id]


def _retryable(task: Task) -> bool:
    # UNKNOWN means the robot may have run the command; resending is a reconciliation call.
    return task.status in {TaskStatus.FAILED, TaskStatus.TIMED_OUT} and task.can_retry()


class TreeRunConflict(ValueError):
    """Raised when a tree run cannot start or a request conflicts with a running tree."""


@dataclass(slots=True)
class ActionHandle:
    """One Action leaf running in the background between ticks."""

    path: str
    task_id: str
    future: asyncio.Future[tuple[str, dict[str, Any]]] | None = None
    robot_id: str = ""
    in_flight: bool = False  # a command is on the robot right now
    halted: bool = False
    halt_reason: str = ""

    @property
    def done(self) -> bool:
        return self.future is not None and self.future.done()

    def stop_message(self) -> str:
        return f"중단됨: {self.halt_reason}" if self.halted else "취소됨"


@dataclass(slots=True)
class TreeRun:
    mission_id: str
    mission: Mission
    tree: dict[str, Any]
    status: str = RUNNING  # RUNNING | SUCCEEDED | FAILED | CANCELLED | ERROR
    cycle: int = 1
    last_cycle: bool = True
    message: str = ""
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Reactive execution state (cleared per cycle except the condition hysteresis).
    actions: dict[str, ActionHandle] = field(default_factory=dict)
    memo: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    sleep_left: dict[str, float] = field(default_factory=dict)
    guard_tripped: dict[str, bool] = field(default_factory=dict)
    background: set[asyncio.Future[Any]] = field(default_factory=set)
    # Decision times for a mission with a deadline (empty otherwise); see deadline.py.
    deadline: dict[str, Any] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.status == RUNNING

    def mark_running(self, path: str, **detail: Any) -> None:
        """Mark a node RUNNING on a tick without resetting its start time or approval state."""
        entry = self.nodes.get(path)
        if entry is not None and entry.get("status") in {RUNNING, WAITING_APPROVAL}:
            entry.update({"cycle": self.cycle, **detail})
            return
        self.mark(path, RUNNING, **detail)

    def mark(self, path: str, status: str, **detail: Any) -> None:
        entry = self.nodes.setdefault(path, {})
        entry.update({"status": status, "cycle": self.cycle, **detail})
        stamp = datetime.now(UTC).isoformat()
        if status == RUNNING:
            entry["started_at"] = stamp
            entry.pop("finished_at", None)
        else:
            entry["finished_at"] = stamp

    def snapshot(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "status": self.status,
            "active": self.active,
            "paused": self.mission.status is MissionStatus.PAUSED,
            "cycle": self.cycle,
            "message": self.message,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "nodes": self.nodes,
            "deadline": self.deadline,
        }


def mission_tree(mission: Mission) -> dict[str, Any]:
    """Return the tree stored at planning time, or derive one from the task graph."""
    stored = mission.constraints.get("behavior_tree")
    if isinstance(stored, dict) and isinstance(stored.get("root"), dict):
        return stored
    stages: dict[str, int] = {}

    def stage(task_id: str) -> int:
        if task_id not in stages:
            deps = mission.tasks[task_id].depends_on
            stages[task_id] = 1 + max((stage(dep) for dep in deps), default=0)
        return stages[task_id]

    planned = mission.constraints.get("planned_robots") or {}
    policies = mission.constraints.get("on_failure") or {}
    tasks = [
        {
            "task_id": task.task_id,
            "stage": stage(task.task_id),
            "depends_on": sorted(task.depends_on),
            "assigned_robot_id": str(
                task.params.get("preferred_robot_id") or planned.get(task.task_id) or ""
            ),
            "skill_name": task.skill_name,
            "params": {k: v for k, v in task.params.items() if k != "preferred_robot_id"},
            "timeout_sec": task.timeout_sec,
            "max_attempts": task.max_attempts,
            "on_failure": policies.get(task.task_id, "abort"),
        }
        for task in sorted(mission.tasks.values(), key=lambda item: item.task_id)
        if not task.params.get("followup_of")
    ]
    repeat = mission.constraints.get("repeat")
    return plan_to_tree(
        name=mission.mission_id[:64].lower(),
        goal=mission.goal,
        tasks=tasks,
        repeat=repeat if isinstance(repeat, dict) else None,
        battery_guard_pct=None,
    )


class MissionTreeRunner:
    def __init__(
        self,
        orchestrator: MissionOrchestrator,
        registry: RobotRegistry,
        *,
        poll_sec: float = 1.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        approval_service: ApprovalService | None = None,
        deadline_monitor: DeadlineMonitor | None = None,
        recovery: RecoveryController | None = None,
        observer: ConditionObserver | None = None,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        robot_wait_sec: float = 0.0,
    ) -> None:
        self._approvals = approval_service
        self._deadlines = deadline_monitor
        # Recovery policy for UNKNOWN results (paper §4.4); None keeps the hold behavior.
        self._recovery = recovery
        # Fresh observations for EffectObserved conditions (paper §4.3).
        self._observer = observer if observer is not None else getattr(recovery, "observer", None)
        self._wall_clock = wall_clock
        # How long an Action waits for its robot to become usable again (0: fail at once).
        self._robot_wait_sec = robot_wait_sec
        self._orchestrator = orchestrator
        self._registry = registry
        self._poll = poll_sec
        self._sleep = sleep
        self._runs: dict[str, TreeRun] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._robot_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    # ----------------------------------------------------------------- control
    def is_running(self, mission_id: str) -> bool:
        run = self._runs.get(mission_id)
        return run is not None and run.active

    def snapshot(self, mission_id: str) -> dict[str, Any] | None:
        run = self._runs.get(mission_id)
        return run.snapshot() if run is not None else None

    def mission(self, mission_id: str) -> Mission:
        """The live mission object of an active run, else the stored mission."""
        run = self._runs.get(mission_id)
        if run is not None and run.active:
            return run.mission
        return self._orchestrator.get(mission_id)

    def start(self, mission_id: str) -> TreeRun:
        if self.is_running(mission_id):
            raise TreeRunConflict("behavior tree is already running for this mission")
        mission = self._orchestrator.get(mission_id)
        if mission.status not in _STARTABLE:
            raise TreeRunConflict(f"mission must be DRAFT, READY or RUNNING, got {mission.status}")
        tree = mission_tree(mission)
        skills = {robot.robot_id: set(robot.capabilities) for robot in self._registry.list()}
        errors = [
            issue
            for issue in validate_tree(tree, skills)
            if issue.level == "error" and not any(key in issue.message for key in _RUNTIME_ISSUES)
        ]
        if errors:
            raise TreeRunConflict(
                "invalid behavior tree: "
                + "; ".join(f"{issue.path}: {issue.message}" for issue in errors)
            )
        if mission.status is MissionStatus.DRAFT:
            mission.transition_to(MissionStatus.READY)
        mission.constraints["behavior_tree"] = tree
        run = TreeRun(mission_id=mission_id, mission=mission, tree=tree)
        self._runs[mission_id] = run
        self._event(run, "behavior_tree.started", {})
        self._orchestrator.persist(mission)
        self._tasks[mission_id] = asyncio.create_task(self._run(run))
        return run

    def rerun(self, mission_id: str, *, failed_only: bool = True) -> TreeRun:
        """Reopen a finished mission and run its tree again.

        With ``failed_only`` the SUCCEEDED actions are skipped, so the tree resumes at the
        failed step. Reset tasks get a new idempotency key (``:r<n>``).
        """
        if self.is_running(mission_id):
            raise TreeRunConflict("behavior tree is already running for this mission")
        mission = self._orchestrator.get(mission_id)
        if not failed_only:
            _drop_followups(mission)  # sources rerun and report their peer work again
        try:
            mission.reopen(failed_only=failed_only)
        except ValueError as exc:
            raise TreeRunConflict(str(exc)) from exc
        # Rebuild the generated tree from the stored plan so tree-structure fixes apply.
        mission.constraints.pop("behavior_tree", None)
        self._orchestrator.persist(mission)
        return self.start(mission_id)

    def pause(self, mission_id: str) -> Mission:
        run = self._active(mission_id)
        run.mission.transition_to(MissionStatus.PAUSED)
        self._orchestrator.persist(run.mission)
        return run.mission

    def resume(self, mission_id: str) -> Mission:
        run = self._active(mission_id)
        run.mission.transition_to(MissionStatus.RUNNING)
        self._orchestrator.persist(run.mission)
        return run.mission

    def cancel(self, mission_id: str) -> Mission:
        run = self._active(mission_id)
        MissionOrchestrator.apply_cancel(run.mission)
        run.message = "취소 요청됨: 실행 중인 Action을 halt하고 로봇에 취소를 보냅니다."
        self._orchestrator.persist(run.mission)
        return run.mission

    async def wait(self, mission_id: str) -> None:
        task = self._tasks.get(mission_id)
        if task is not None:
            await asyncio.shield(task)

    async def close(self) -> None:
        for task in list(self._tasks.values()):
            task.cancel()
        for task in list(self._tasks.values()):
            try:
                await task
            except asyncio.CancelledError:
                pass

    def _active(self, mission_id: str) -> TreeRun:
        run = self._runs.get(mission_id)
        if run is None or not run.active:
            raise TreeRunConflict("no behavior tree is running for this mission")
        return run

    # --------------------------------------------------------------- execution
    async def _run(self, run: TreeRun) -> None:
        root = run.tree["root"]
        loop = run.tree.get("loop") or {}
        repeating = bool(loop.get("enabled"))
        max_cycles = int(loop.get("max_cycles") or 0)
        run.cycle = max((task.cycle for task in run.mission.tasks.values()), default=1)
        result = FAILURE
        try:
            while True:
                run.last_cycle = not repeating or (max_cycles > 0 and run.cycle >= max_cycles)
                result = await self._run_cycle(root, run)
                if result != SUCCESS or run.last_cycle or self._stopping(run):
                    break
                run.cycle += 1
                run.memo.clear()
                run.sleep_left.clear()
                _drop_followups(run.mission)
                for task in run.mission.tasks.values():
                    task.reset_for_cycle(run.cycle)
                self._event(run, "behavior_tree.cycle_started", {"cycle": run.cycle})
                self._orchestrator.persist(run.mission)
            self._finish(run, result)
        except asyncio.CancelledError:
            for handle in run.actions.values():
                if handle.future is not None:
                    handle.future.cancel()
            run.status, run.message = "CANCELLED", "Maestro 종료로 실행이 중단되었습니다."
            run.finished_at = datetime.now(UTC)
            self._orchestrator.persist(run.mission)
            raise
        except Exception as exc:  # keep the run inspectable instead of losing the error
            run.status, run.message = "ERROR", f"{type(exc).__name__}: {exc}"
            run.finished_at = datetime.now(UTC)
            self._event(run, "behavior_tree.finished", {"status": run.status})
            self._orchestrator.persist(run.mission)
        finally:
            self._tasks.pop(run.mission_id, None)

    async def _run_cycle(self, root: dict[str, Any], run: TreeRun) -> str:
        """Tick the root every poll period until it returns SUCCESS or FAILURE."""
        while True:
            while run.mission.status is MissionStatus.PAUSED:
                await self._sleep(self._poll)  # running Actions continue; nothing new starts
            if self._stopping(run):
                self._halt_under(run, "root", "미션 취소 요청")
                await self._drain(run)
                run.mark("root", FAILURE, message="취소됨")
                return FAILURE
            result = self._tick(root, "root", run)
            self._review_deadline(run)
            if result != RUNNING:
                # A finished root leaves nothing running; halt defensively, then wait for
                # halted commands so task states are final before the mission is closed.
                self._halt_under(run, "root", "트리 종료")
                await self._drain(run)
                return result
            await self._sleep(self._poll)

    async def _drain(self, run: TreeRun) -> None:
        while run.actions:
            path, handle = next(iter(run.actions.items()))
            assert handle.future is not None
            result, detail = await handle.future
            run.actions.pop(path, None)
            if handle.halted:
                result, detail = FAILURE, {**detail, "message": handle.stop_message()}
            run.memo[path] = (result, detail)
            run.mark(path, result, **detail)
        if run.background:
            await asyncio.gather(*list(run.background), return_exceptions=True)

    def _stopping(self, run: TreeRun) -> bool:
        return run.mission.status in {
            MissionStatus.CANCEL_REQUESTED,
            MissionStatus.CANCELLED,
            MissionStatus.FAILED,
        }

    async def _checkpoint(self, run: TreeRun, handle: ActionHandle | None = None) -> bool:
        """Wait while paused; return False when the run or this Action must stop."""
        while run.mission.status is MissionStatus.PAUSED:
            await self._sleep(self._poll)
        if handle is not None and handle.halted:
            return False
        return not self._stopping(run)

    # ------------------------------------------------------------------ ticking
    def _tick(self, node: dict[str, Any], path: str, run: TreeRun) -> str:
        kind = node.get("type")
        children = node.get("children") or []
        detail: dict[str, Any] = {}
        if kind == "Sequence":
            result = SUCCESS
            for index, child in enumerate(children):
                status = self._tick(child, f"{path}.{index}", run)
                if status != SUCCESS:
                    result = status
                    self._halt_after(run, path, children, index, status)
                    break
        elif kind == "Fallback":
            result = FAILURE
            for index, child in enumerate(children):
                status = self._tick(child, f"{path}.{index}", run)
                if status != FAILURE:
                    result = status
                    self._halt_after(run, path, children, index, status)
                    break
        elif kind == "Parallel":
            # Every child is ticked; independent chains are never cancelled by a sibling,
            # so the Parallel decides only once no child is RUNNING (documented deviation
            # from the book's threshold Parallel, which halts the rest early).
            outcomes = [
                self._tick(child, f"{path}.{index}", run) for index, child in enumerate(children)
            ]
            if RUNNING in outcomes:
                result = RUNNING
            else:
                succeeded = sum(1 for item in outcomes if item == SUCCESS)
                needed = int(node.get("success_count") or len(children))
                result = SUCCESS if succeeded >= needed else FAILURE
                detail["message"] = f"{succeeded}/{len(children)} 성공 (필요 {needed})"
        elif kind == "Action":
            result, detail = self._tick_action(node, path, run)
        elif kind == "Condition":
            result, detail = self._tick_condition(node, path, run)
        elif kind == "AlwaysSuccess":
            result = SUCCESS
        elif kind == "SleepBetweenCycles":
            result, detail = self._tick_sleep(node, path, run)
        else:
            result, detail = FAILURE, {"message": f"알 수 없는 노드 타입: {kind}"}
        if result == RUNNING:
            run.mark_running(path, **detail)
        else:
            run.mark(path, result, **detail)
        return result

    def _halt_after(
        self,
        run: TreeRun,
        path: str,
        children: list[dict[str, Any]],
        index: int,
        status: str,
    ) -> None:
        """A Sequence/Fallback stopped at ``index``: halt anything running to its right."""
        reason = f"{path}.{index}가 {status}를 반환"
        for later in range(index + 1, len(children)):
            self._halt_under(run, f"{path}.{later}", reason)

    def _halt_under(self, run: TreeRun, prefix: str, reason: str) -> None:
        for path, handle in list(run.actions.items()):
            if path == prefix or path.startswith(prefix + "."):
                self._halt(run, handle, reason)
        for path in [
            key for key in run.sleep_left if key == prefix or key.startswith(prefix + ".")
        ]:
            del run.sleep_left[path]

    def _halt(self, run: TreeRun, handle: ActionHandle, reason: str) -> None:
        """Stop a running Action: no new dispatch, and a cancel for a command in flight."""
        if handle.halted or handle.done:
            return
        handle.halted = True
        handle.halt_reason = reason
        task = run.mission.tasks.get(handle.task_id)
        self._event(
            run,
            "behavior_tree.action_halted",
            {
                "path": handle.path,
                "task_id": handle.task_id,
                "robot_id": handle.robot_id,
                "in_flight": handle.in_flight,
                "reason": reason,
            },
        )
        if handle.in_flight and task is not None and handle.robot_id:
            if task.status is TaskStatus.RUNNING:
                task.transition_to(TaskStatus.CANCEL_REQUESTED)
            job = asyncio.ensure_future(self._send_cancel(run, task, handle.robot_id, reason))
            run.background.add(job)
            job.add_done_callback(run.background.discard)
        self._orchestrator.persist(run.mission)

    async def _send_cancel(self, run: TreeRun, task: Task, robot_id: str, reason: str) -> None:
        result = await self._orchestrator.dispatcher.cancel(task, robot_id, reason=reason)
        self._event(
            run,
            "task.cancel_requested",
            {
                "task_id": task.task_id,
                "robot_id": robot_id,
                "reason": reason,
                "accepted": result.success,
                "message": result.message,
                "error_code": str(
                    result.result.get("error_code") or result.result.get("code") or ""
                ),
            },
            aggregate=("task", task.task_id),
        )

    def _tick_action(self, node: dict[str, Any], path: str, run: TreeRun):
        if path in run.memo:
            return run.memo[path]
        handle = run.actions.get(path)
        if handle is None:
            handle = ActionHandle(path=path, task_id=str(node.get("name") or ""))
            handle.future = asyncio.ensure_future(self._action(node, path, run, handle))
            run.actions[path] = handle
            return RUNNING, {}
        if handle.done:
            assert handle.future is not None
            run.actions.pop(path, None)
            result, detail = handle.future.result()
            if handle.halted:
                result, detail = FAILURE, {**detail, "message": handle.stop_message()}
            run.memo[path] = (result, detail)
            return result, detail
        if handle.halted:
            return FAILURE, {"robot_id": handle.robot_id, "message": handle.stop_message()}
        violation = self._runtime_violation(run, handle)
        if violation:
            self._halt(run, handle, violation)
            return FAILURE, {"robot_id": handle.robot_id, "message": handle.stop_message()}
        return RUNNING, {}

    def _runtime_violation(self, run: TreeRun, handle: ActionHandle) -> str:
        """Re-check a robot while its command runs (the implicit safety Sequence)."""
        if not handle.in_flight or not handle.robot_id:
            return ""
        task = run.mission.tasks.get(handle.task_id)
        try:
            robot = self._registry.get(handle.robot_id)
        except KeyError:
            return ""
        if task is None:
            return ""
        decision = self._orchestrator.scheduler.evaluate_running(robot, task)
        return "" if decision.allowed else f"실행 중 안전 조건 위반({decision.reason})"

    def _tick_sleep(self, node: dict[str, Any], path: str, run: TreeRun):
        if run.last_cycle:
            return SUCCESS, {"message": "마지막 사이클이라 대기하지 않음"}
        left = run.sleep_left.get(path)
        left = float(node.get("interval_sec") or 0) if left is None else left - self._poll
        if left <= 0:
            run.sleep_left.pop(path, None)
            return SUCCESS, {}
        run.sleep_left[path] = left
        return RUNNING, {"message": f"다음 사이클까지 {left:.0f}초"}

    # --------------------------------------------------------------- conditions
    def _check_condition(
        self, spec: dict[str, Any], path: str | None, run: TreeRun
    ) -> tuple[bool, dict[str, Any]]:
        """Evaluate a condition spec against the latest robot state."""
        kind = spec.get("condition")
        params = spec.get("params") or {}
        robot_id = str(spec.get("robot_id") or "")
        if kind == "EffectObserved":
            # Only a fresh observation counts; a robot report is never an observation.
            if self._observer is None:
                return False, {"message": "관찰자 없음 (EffectObserved)"}
            value = self._observer.observe(spec)
            effect = params.get("effect", "")
            if value is None:
                return False, {"message": f"{effect} 관찰 불가"}
            return bool(value), {"message": f"{effect} 관찰={'참' if value else '거짓'}"}
        if kind not in {"CheckBatterySufficient", "RobotOnline", "RobotAtPose"}:
            return False, {"message": f"알 수 없는 조건: {kind}"}
        try:
            robot = self._registry.get(robot_id)
        except KeyError:
            return False, {"robot_id": robot_id, "message": "등록되지 않은 로봇"}
        detail: dict[str, Any] = {"robot_id": robot_id}
        if kind == "CheckBatterySufficient":
            minimum = float(params.get("min_pct", 20))
            resume = float(params.get("resume_pct", minimum))
            tripped = run.guard_tripped.get(path, False) if path else False
            ok, tripped = battery_guard(
                robot.battery_percentage, min_pct=minimum, resume_pct=resume, tripped=tripped
            )
            if path:
                run.guard_tripped[path] = tripped
            need = resume if run.guard_tripped.get(path or "", False) and not ok else minimum
            detail["message"] = f"battery={robot.battery_percentage} (기준 {need:g}%)"
            return ok, detail
        online = robot.connection_state is RobotConnectionState.ONLINE
        if kind == "RobotOnline":
            detail["message"] = f"connection_state={robot.connection_state.value}"
            return online, detail
        # RobotAtPose: only a live robot's pose counts as evidence.
        pose = robot.pose or {}
        if not online or "x" not in pose or "y" not in pose:
            detail["message"] = f"pose 확인 불가 (connection_state={robot.connection_state.value})"
            return False, detail
        wanted_map = str(params.get("map_id") or "")
        if wanted_map and str(pose.get("map_id") or robot.map_id) != wanted_map:
            detail["message"] = f"map 불일치 ({pose.get('map_id') or robot.map_id})"
            return False, detail
        distance = math.hypot(
            float(pose["x"]) - float(params["x"]), float(pose["y"]) - float(params["y"])
        )
        radius = float(params.get("radius", 0.5))
        detail["message"] = f"목표까지 {distance:.2f}m (허용 {radius:g}m)"
        return distance <= radius, detail

    def _tick_condition(self, node: dict[str, Any], path: str, run: TreeRun):
        ok, detail = self._check_condition(node, path, run)
        linked = str(node.get("satisfies") or "")
        if not ok or not linked:
            return (SUCCESS if ok else FAILURE), detail
        # A PPA postcondition: the goal already holds, so the linked task is done.
        if any(handle.task_id == linked and not handle.done for handle in run.actions.values()):
            # Never cut a physical action short because its goal is nearly reached;
            # its own result decides (and resolves UNKNOWN through the postcondition).
            return FAILURE, {**detail, "message": f"{detail['message']} · 실행 중이라 판정 보류"}
        task = run.mission.tasks.get(linked)
        if task is not None and task.status is not TaskStatus.SUCCEEDED:
            try:
                task.mark_satisfied(f"사후조건 충족: {detail['message']}")
            except InvalidTaskTransition as exc:
                return FAILURE, {**detail, "message": str(exc)}
            self._event(
                run,
                "task.satisfied_by_postcondition",
                {"task_id": linked, "condition": node.get("condition"), **detail},
                aggregate=("task", linked),
            )
            self._orchestrator.persist(run.mission)
        return SUCCESS, {**detail, "message": f"{detail['message']} · 사후조건 충족, 실행 생략"}

    # ------------------------------------------------------------------ actions
    async def _await_approval(
        self, task: Task, robot_id: str, path: str, run: TreeRun, handle: ActionHandle
    ) -> tuple[str | None, str]:
        """Request a human approval for a dangerous skill and wait for the decision.

        Returns ``(approval_id, "")`` once approved, or ``(None, reason)``.
        """
        if self._approvals is None:
            return None, f"{task.task_id}는 사람 승인이 필요하지만 승인 서비스가 없습니다."
        request = task.params.get("peer_request")
        if isinstance(request, dict):
            reason = (
                f"{request.get('source_robot') or '동료'}의 {task.params.get('followup_of')} 중 "
                f"동료 작업 요청: {request.get('kind')} · 대상 {request.get('target') or '-'} · "
                f"장소 {request.get('place') or '-'}"
            )
        else:
            reason = f"BT {task.task_id}: {task.skill_name}는 risk_level=dangerous 스킬입니다."
        approval = self._approvals.request_mission_task(
            robot_id=robot_id,
            mission_id=run.mission_id,
            task_id=task.task_id,
            skill_name=task.skill_name or "peer_request",
            params=skill_arguments(task.params) if task.skill_name else {},
            reason=reason,
        )
        self._orchestrator.persist(run.mission)
        while True:
            if not await self._checkpoint(run, handle):
                self._approvals.withdraw(approval.approval_id, "maestro:cancelled")
                return None, handle.stop_message()
            status = self._approvals.current(approval.approval_id).status.value
            if status == "APPROVED":
                return approval.approval_id, ""
            if status != "PENDING":
                return None, f"승인 {status}: {robot_id}에 보내지 않았습니다."
            run.mark(
                path,
                WAITING_APPROVAL,
                robot_id=robot_id,
                approval_id=approval.approval_id,
                message="승인 대기 중: 콘솔의 승인 대기에서 승인하면 실행합니다.",
            )
            await self._sleep(self._poll)

    async def _action(
        self, node: dict[str, Any], path: str, run: TreeRun, handle: ActionHandle
    ) -> tuple[str, dict[str, Any]]:
        mission = run.mission
        task = mission.tasks.get(str(node.get("name") or ""))
        if task is None:
            return FAILURE, {"message": f"Mission에 Task {node.get('name')}가 없습니다."}
        if task.status is TaskStatus.SUCCEEDED:
            result, detail = (
                SUCCESS,
                {
                    "robot_id": task.assigned_robot_id,
                    "message": "이미 성공한 Task",
                },
            )
        else:
            postcondition = node.get("postcondition")
            result, detail = await self._run_task(
                task,
                str(node.get("robot_id") or ""),
                path,
                run,
                handle,
                postcondition if isinstance(postcondition, dict) else None,
            )
        if result == SUCCESS and not handle.halted:
            followups = await self._run_followups(task, path, run, handle)
            if followups:
                detail["followups"] = followups
        return result, detail

    async def _run_followups(
        self, source: Task, path: str, run: TreeRun, handle: ActionHandle
    ) -> list[dict[str, Any]]:
        """Run the peer work a robot reported instead of calling the peer itself.

        Robo-Claw robots under Maestro return ``peer_requests`` (see robo-claw
        ``skills/fleet_handoff.py``). Each becomes a follow-up Task bound to the suggested
        peer, approved by a human, and dispatched through Maestro like any other Action.
        Follow-up failures do not fail the source Action; the mission ends partially.
        """
        mission = run.mission
        followups = [
            task
            for task in mission.tasks.values()
            if task.params.get("followup_of") == source.task_id
        ]
        if not followups:
            followups = self._create_followups(source, run)
        summary = []
        for index, task in enumerate(sorted(followups, key=lambda item: item.task_id), start=1):
            child = f"{path}.peer{index}"
            if task.status is TaskStatus.SUCCEEDED:
                result, detail = (
                    SUCCESS,
                    {"robot_id": task.assigned_robot_id, "message": "이미 성공"},
                )
            else:
                run.mark(child, RUNNING, task_id=task.task_id)
                handle.task_id = task.task_id  # a halt now targets the follow-up
                result, detail = await self._run_task(task, "", child, run, handle, None)
                handle.task_id = source.task_id
            run.mark(child, result, task_id=task.task_id, **detail)
            summary.append({"task_id": task.task_id, "status": result, **detail})
        return summary

    def _create_followups(self, source: Task, run: TreeRun) -> list[Task]:
        mission = run.mission
        created = []
        for index, request in enumerate(peer_requests(source.result), start=1):
            suffix = f"-c{run.cycle}" if run.cycle > 1 else ""
            task_id = f"{source.task_id}-peer-{index}{suffix}"
            if task_id in mission.tasks:
                continue
            peer = str(request.get("suggested_peer") or "")
            if not peer or peer == source.assigned_robot_id:
                # Without a named peer any robot could be picked; report instead of guessing.
                self._event(
                    run,
                    "behavior_tree.followup_skipped",
                    {"source_task_id": source.task_id, "reason": "no suggested peer"},
                )
                continue
            task = Task(
                task_id=task_id,
                mission_id=mission.mission_id,
                instruction=str(request["instruction"]),
                task_type="peer_request",
                params={
                    "followup_of": source.task_id,
                    # Bound to the peer the robot picked; never silently substituted.
                    "preferred_robot_id": peer,
                    "requires_approval": True,
                    "motion": True,  # the peer moves to the place: battery policy applies
                    "peer_request": {**request, "source_robot": source.assigned_robot_id},
                },
                depends_on={source.task_id},
                timeout_sec=300.0,
            )
            mission.add_task(task)
            created.append(task)
        if created:
            self._event(
                run,
                "behavior_tree.followups_created",
                {"source_task_id": source.task_id, "task_ids": [task.task_id for task in created]},
            )
            self._orchestrator.persist(mission)
        return created

    async def _run_task(
        self,
        task: Task,
        planned: str,
        path: str,
        run: TreeRun,
        handle: ActionHandle,
        postcondition: dict[str, Any] | None,
    ):
        mission = run.mission
        approved_for: dict[str, str] = {}  # robot_id -> approval_id, reused by retries
        while True:
            if not await self._checkpoint(run, handle):
                return FAILURE, {"message": handle.stop_message()}
            if task.status in {TaskStatus.CREATED, TaskStatus.BLOCKED}:
                task.transition_to(TaskStatus.READY)
            elif _retryable(task):
                task.prepare_retry()
            if task.status is not TaskStatus.READY:
                return FAILURE, {
                    "robot_id": task.assigned_robot_id,
                    "message": f"Task 상태 {task.status.value}: {task.error_message}".rstrip(": "),
                }
            robot_id, note = self._choose_robot(task, planned)
            waited = 0.0
            while robot_id is None and waited < self._robot_wait_sec:
                await self._sleep(self._poll)
                waited += self._poll
                if not await self._checkpoint(run, handle):
                    return FAILURE, {"message": handle.stop_message()}
                robot_id, note = self._choose_robot(task, planned)
            if robot_id is None:
                return FAILURE, {"robot_id": planned, "message": note}
            dispatcher = self._orchestrator.dispatcher
            approval_id = approved_for.get(robot_id)
            if approval_id is None and dispatcher.requires_approval(
                task, self._registry.get(robot_id)
            ):
                approval_id, reason = await self._await_approval(task, robot_id, path, run, handle)
                if approval_id is None:
                    return FAILURE, {"robot_id": robot_id, "message": reason}
                approved_for[robot_id] = approval_id
                run.mark(path, RUNNING, robot_id=robot_id, message="승인됨")
                robot_id, note = self._choose_robot(task, robot_id)  # recheck after the wait
                if robot_id not in approved_for:
                    return FAILURE, {
                        "robot_id": robot_id,
                        "message": note or "승인 후 로봇 상태 변경",
                    }
            async with self._robot_locks[robot_id]:
                if not await self._checkpoint(run, handle):
                    return FAILURE, {"message": handle.stop_message()}
                if mission.status is MissionStatus.READY:
                    mission.transition_to(MissionStatus.RUNNING)
                self._orchestrator.persist(mission)
                mode = "skill" if dispatcher.uses_skill(task) else "instruction"
                handle.robot_id = robot_id
                handle.in_flight = True
                run.mark(path, RUNNING, robot_id=robot_id, message=note or "로봇에서 실행 중")
                sent_at = self._recovery.clock() if self._recovery is not None else 0.0
                try:
                    result = await dispatcher.dispatch(
                        task, robot_id, approved=approved_for.get(robot_id) is not None
                    )
                finally:
                    handle.in_flight = False
            if approved_for.get(robot_id) is not None and self._approvals is not None:
                self._approvals.complete(
                    approved_for.pop(robot_id),
                    task.status is TaskStatus.SUCCEEDED,
                    {"task_id": task.task_id, "message": task.error_message or "성공"},
                )
            self._event(
                run,
                "task.dispatched",
                {
                    "robot_id": robot_id,
                    "task_id": task.task_id,
                    "mode": mode,
                    "ambiguous": result.ambiguous,
                    "success": result.remote_result.success if result.remote_result else None,
                    "cycle": run.cycle,
                },
                aggregate=("task", task.task_id),
            )
            recovery = self._recovery
            if (
                task.status is TaskStatus.UNKNOWN
                and postcondition is not None
                and (recovery is None or recovery.uses_evidence)
            ):
                resolved = self._resolve_unknown(task, postcondition, run)
                if resolved is not None:
                    self._orchestrator.persist(mission)
                    return SUCCESS, {"robot_id": robot_id, "message": resolved}
            if task.status is TaskStatus.UNKNOWN and recovery is not None:
                outcome = await self._recover(
                    task, robot_id, path, run, handle, postcondition, sent_at
                )
                self._orchestrator.persist(mission)
                if outcome is not None:
                    return outcome
                planned = robot_id
                continue
            self._orchestrator.persist(mission)
            if task.status is TaskStatus.SUCCEEDED:
                gate = self._confirm_report(task, postcondition, run)
                if gate is not None:
                    return FAILURE, {"robot_id": robot_id, "message": gate}
                return SUCCESS, {"robot_id": robot_id, "message": note or "성공"}
            if handle.halted:
                return FAILURE, {"robot_id": robot_id, "message": handle.stop_message()}
            if _retryable(task) and not self._stopping(run):
                continue
            return FAILURE, {
                "robot_id": robot_id,
                "message": f"{task.status.value}: {task.error_message}".rstrip(": "),
            }

    # ---------------------------------------------------------------- recovery
    async def _recover(
        self,
        task: Task,
        robot_id: str,
        path: str,
        run: TreeRun,
        handle: ActionHandle,
        postcondition: dict[str, Any] | None,
        sent_at: float,
    ) -> tuple[str, dict[str, Any]] | None:
        """Let the recovery policy settle an UNKNOWN result; ``None`` means retry now."""
        recovery = self._recovery
        assert recovery is not None
        action = UnknownAction(
            task=task,
            robot_id=robot_id,
            mission=run.mission,
            accepted_at=sent_at,
            last_contact_at=recovery.clock(),
            postcondition=postcondition,
            robots=self._registry.list(),
        )
        run.mark(path, RUNNING, robot_id=robot_id, message="결과 불명: 복구 정책 검토 중")
        resolution = await recovery.resolve(
            action,
            lambda kind, payload: self._event(run, kind, payload, aggregate=("task", task.task_id)),
        )
        self._event(
            run,
            "recovery.resolved",
            {
                "task_id": task.task_id,
                "robot_id": robot_id,
                "kind": resolution.kind.value,
                "evidence": resolution.evidence,
                "backup_robot_id": resolution.robot_id,
                "message": resolution.message,
            },
            aggregate=("task", task.task_id),
        )
        if handle.halted:
            return FAILURE, {"robot_id": robot_id, "message": handle.stop_message()}
        if resolution.kind is ResolutionKind.SUCCEEDED:
            if resolution.evidence in {EVIDENCE_OBSERVED, EVIDENCE_HUMAN}:
                task.mark_satisfied(resolution.message)
            else:
                task.transition_to(TaskStatus.SUCCEEDED)
                task.result = {"recovered_by": resolution.evidence, "reason": resolution.message}
                task.error_code = ""
                task.error_message = ""
            if resolution.evidence in REPORTED_EVIDENCE and resolution.evidence != "acknowledged":
                gate = self._confirm_report(task, postcondition, run)
                if gate is not None:
                    return FAILURE, {"robot_id": robot_id, "message": gate}
            return SUCCESS, {"robot_id": robot_id, "message": resolution.message}
        if resolution.kind is ResolutionKind.RETRY:
            # A policy-approved new attempt: extend the budget by exactly one attempt.
            task.max_attempts = max(task.max_attempts, task.attempt_count + 1)
            task.prepare_retry()
            return None
        if resolution.kind is ResolutionKind.BACKUP:
            return await self._run_backup(
                task,
                robot_id,
                resolution.robot_id,
                resolution.staged,
                path,
                run,
                handle,
                postcondition,
            )
        if resolution.kind is ResolutionKind.FAILED:
            task.error_code = "RECOVERY_FAILED"
            task.error_message = resolution.message
            task.transition_to(TaskStatus.FAILED)
        return FAILURE, {"robot_id": robot_id, "message": f"UNKNOWN: {resolution.message}"}

    def _confirm_report(
        self, task: Task, postcondition: dict[str, Any] | None, run: TreeRun
    ) -> str | None:
        """A reported success gates dependents only after an observation (paper §4.3).

        Returns a failure message when a fresh observation contradicts the report. Without
        an observer the report is used, and that reliance is recorded as an event.
        """
        recovery = self._recovery
        if recovery is None or not recovery.uses_evidence or postcondition is None:
            return None
        if not recovery.settings.observe_reported_success:
            return None
        value = self._observer.observe(postcondition) if self._observer is not None else None
        if value is None:
            self._event(
                run,
                "task.report_relied_on",
                {"task_id": task.task_id, "reason": "no observer for the effect"},
                aggregate=("task", task.task_id),
            )
            return None
        if value:
            return None
        self._event(
            run,
            "task.report_contradicted",
            {"task_id": task.task_id, "condition": postcondition.get("condition")},
            aggregate=("task", task.task_id),
        )
        return "보고된 성공이 관찰로 확인되지 않아 의존 작업을 시작하지 않습니다."

    async def _run_backup(
        self,
        task: Task,
        original_robot: str,
        backup_robot: str,
        staged: bool,
        path: str,
        run: TreeRun,
        handle: ActionHandle,
        postcondition: dict[str, Any] | None,
    ) -> tuple[str, dict[str, Any]]:
        """Run the recovery plan of ``task`` on ``backup_robot`` (paper §3.5, §4.4).

        The backup repeats the chain the original robot ran up to ``task`` (for example
        ``navigate_to`` then ``clear_table``). With ``staged`` the last, unsafe step starts
        only after the backup's own observation shows the effect is still absent and the
        task's resources are free; an observed effect settles the original task instead.
        """
        mission = run.mission
        recovery = self._recovery
        assert recovery is not None
        steps = recovery_steps(mission, task, backup_robot)
        chain = []
        for step in steps:
            chain.append(step)
            if step.task_id == task.task_id:
                break
        number = sum(1 for item in mission.tasks.values() if item.params.get("backup_of")) + 1
        self._event(
            run,
            "recovery.backup_started",
            {
                "task_id": task.task_id,
                "original_robot_id": original_robot,
                "backup_robot_id": backup_robot,
                "staged": staged,
                "steps": [f"{step.robot_id}:{step.skill_name}" for step in chain],
            },
            aggregate=("task", task.task_id),
        )
        for index, step in enumerate(chain):
            source = mission.tasks[step.task_id]
            last = step.task_id == task.task_id
            if last and staged:
                gate = await self._staged_gate(task, postcondition, run, handle)
                if gate == "satisfied":
                    return SUCCESS, {
                        "robot_id": backup_robot,
                        "message": "대체 로봇 관찰: 이미 성립",
                    }
                if gate:
                    return FAILURE, {"robot_id": backup_robot, "message": gate}
            params = {
                key: value
                for key, value in source.params.items()
                if key not in {"preferred_robot_id", "followup_of", "peer_request"}
            }
            params.update({"preferred_robot_id": backup_robot, "backup_of": task.task_id})
            copy = Task(
                task_id=f"{source.task_id}-bk{number}-{index + 1}",
                mission_id=mission.mission_id,
                instruction=source.instruction,
                task_type=source.task_type,
                skill_name=source.skill_name,
                params=params,
                required_capabilities=set(source.required_capabilities),
                timeout_sec=source.timeout_sec,
                cycle=source.cycle,
            )
            mission.add_task(copy)
            child = f"{path}.backup{number}.{index}"
            run.mark(child, RUNNING, task_id=copy.task_id, robot_id=backup_robot)
            result, detail = await self._run_task(
                copy, backup_robot, child, run, handle, postcondition if last else None
            )
            run.mark(child, result, task_id=copy.task_id, **detail)
            if result != SUCCESS:
                return FAILURE, {"robot_id": backup_robot, "message": detail.get("message", "")}
        task.mark_satisfied(f"대체 로봇 {backup_robot}이 효과를 달성")
        self._move_dependents(task, original_robot, backup_robot, run)
        # The effect now belongs to the backup robot (its location, its held objects).
        task.assigned_robot_id = backup_robot
        task.attempted_robot_ids.add(backup_robot)
        return SUCCESS, {"robot_id": backup_robot, "message": f"{backup_robot}로 복구"}

    def _move_dependents(
        self, task: Task, original_robot: str, backup_robot: str, run: TreeRun
    ) -> None:
        """Dependents planned on the original robot now run on the backup (recovery plan).

        Their preconditions may be specific to the robot that ran the chain (for example
        its location), so they follow the backup, as in ``deadline.recovery_steps``.
        """
        mission = run.mission
        planned = mission.constraints.setdefault("planned_robots", {})
        moved = []
        for step in recovery_steps(mission, task, backup_robot):
            item = mission.tasks.get(step.task_id)
            if item is None or item.is_terminal or item.task_id == task.task_id:
                continue
            current = str(item.params.get("preferred_robot_id") or planned.get(item.task_id) or "")
            if current not in {"", original_robot} or step.robot_id != backup_robot:
                continue
            item.params["preferred_robot_id"] = backup_robot
            planned[item.task_id] = backup_robot
            moved.append(item.task_id)
        if moved:
            self._event(
                run,
                "recovery.dependents_moved",
                {"task_id": task.task_id, "robot_id": backup_robot, "task_ids": moved},
                aggregate=("task", task.task_id),
            )

    async def _staged_gate(
        self,
        task: Task,
        postcondition: dict[str, Any] | None,
        run: TreeRun,
        handle: ActionHandle,
    ) -> str:
        """``"satisfied"``, ``""`` (go ahead), or a reason not to run the unsafe step."""
        recovery = self._recovery
        assert recovery is not None
        observer = self._observer
        if observer is None or postcondition is None:
            return "단계적 복구: 관찰 수단 없음"
        resources = [str(item) for item in task.params.get("resources") or []]
        waited = 0.0
        while True:
            value = observer.observe(postcondition)
            if value:
                task.mark_satisfied("대체 로봇의 관찰로 효과 확인")
                return "satisfied"
            if value is None:
                return "단계적 복구: 효과를 관찰할 수 없음"
            held = [r for r in resources if observer.resource_free(r) is False]
            if not held:
                return ""
            if waited >= recovery.settings.gate_wait_sec or handle.halted:
                return f"단계적 복구: 자원 사용 중 {held}"
            await recovery.sleep(recovery.settings.review_sec)
            waited += recovery.settings.review_sec

    def _resolve_unknown(
        self, task: Task, postcondition: dict[str, Any], run: TreeRun
    ) -> str | None:
        """An ambiguous result whose postcondition is observed true is a success."""
        ok, detail = self._check_condition(postcondition, None, run)
        if not ok:
            self._event(
                run,
                "task.unknown_unresolved",
                {"task_id": task.task_id, **detail},
                aggregate=("task", task.task_id),
            )
            return None
        message = f"UNKNOWN 해소: 사후조건 충족 ({detail['message']})"
        task.mark_satisfied(message)
        self._event(
            run,
            "task.unknown_resolved",
            {"task_id": task.task_id, "condition": postcondition.get("condition"), **detail},
            aggregate=("task", task.task_id),
        )
        return message

    def _choose_robot(self, task: Task, planned: str) -> tuple[str | None, str]:
        """Use the planned robot when it passes the safety policy, else a safe substitute."""
        scheduler = self._orchestrator.scheduler
        preferred = str(task.params.get("preferred_robot_id") or "")
        target = preferred or planned
        reason = ""
        if target:
            try:
                decision = scheduler.evaluate(self._registry.get(target), task)
            except KeyError:
                decision = None
                reason = f"{target} 미등록"
            if decision is not None and decision.allowed:
                return target, ""
            if decision is not None:
                reason = f"{target} 사용 불가({decision.reason})"
            if preferred:
                return None, reason
        try:
            assignment = scheduler.assign(task)
        except ValueError:
            return None, (reason + "; " if reason else "") + "실행 가능한 로봇이 없습니다."
        if reason:
            return assignment.robot_id, f"{reason} → {assignment.robot_id}로 대체"
        return assignment.robot_id, ""

    def _finish(self, run: TreeRun, result: str) -> None:
        mission = run.mission
        cancelled = mission.status in {MissionStatus.CANCEL_REQUESTED, MissionStatus.CANCELLED}
        for task in mission.tasks.values():
            if task.status is TaskStatus.CANCEL_REQUESTED:
                task.transition_to(TaskStatus.CANCELLED)
            elif task.status in {TaskStatus.CREATED, TaskStatus.BLOCKED, TaskStatus.READY}:
                # Not reached by the tree (an earlier step aborted the sequence).
                task.transition_to(TaskStatus.CANCEL_REQUESTED)
                task.transition_to(TaskStatus.CANCELLED)
        if cancelled:
            mission.transition_to(MissionStatus.CANCELLED)
            run.status = "CANCELLED"
        else:
            if mission.status in {MissionStatus.READY, MissionStatus.PAUSED}:
                mission.transition_to(MissionStatus.RUNNING)
            if result == SUCCESS:
                # Backup attempts are means, not goals: the task they replaced decides.
                every = all(
                    task.status is TaskStatus.SUCCEEDED
                    for task in mission.tasks.values()
                    if not task.params.get("backup_of")
                )
                mission.transition_to(
                    MissionStatus.SUCCEEDED if every else MissionStatus.PARTIALLY_SUCCEEDED
                )
                run.status = "SUCCEEDED"
            else:
                # Independent chains keep running when one fails, so some work may be done.
                some = any(task.status is TaskStatus.SUCCEEDED for task in mission.tasks.values())
                mission.transition_to(
                    MissionStatus.PARTIALLY_SUCCEEDED if some else MissionStatus.FAILED
                )
                run.status = "FAILED"
        run.finished_at = datetime.now(UTC)
        if not run.message or run.status != "CANCELLED":
            run.message = {
                "SUCCEEDED": "Behavior Tree 완료",
                "FAILED": "Behavior Tree 실패: 실패한 노드를 확인하세요.",
                "CANCELLED": "취소됨",
            }[run.status]
        self._event(run, "behavior_tree.finished", {"status": run.status, "cycle": run.cycle})
        if self._deadlines is not None:
            notice = self._deadlines.finished(mission)
            if notice is not None:
                self._publish_deadline(run, notice)
        self._orchestrator.persist(mission)

    # ---------------------------------------------------------------- deadlines
    def _review_deadline(self, run: TreeRun) -> None:
        """Report decision times of a mission with a deadline; never changes execution."""
        if self._deadlines is None:
            return
        notices, snapshot = self._deadlines.review(
            run.mission,
            self._registry.list(),
            now=self._wall_clock(),
            review_interval_sec=self._poll,
        )
        run.deadline = snapshot
        for notice in notices:
            self._publish_deadline(run, notice)

    def _publish_deadline(self, run: TreeRun, notice: DeadlineNotice) -> None:
        aggregate = ("task", notice.task_id) if notice.task_id else None
        payload = {**notice.payload}
        if notice.task_id:
            payload["task_id"] = notice.task_id
        self._event(run, notice.kind, payload, aggregate=aggregate)

    def _event(
        self,
        run: TreeRun,
        event_type: str,
        payload: dict[str, Any],
        *,
        aggregate: tuple[str, str] | None = None,
    ) -> None:
        aggregate_type, aggregate_id = aggregate or ("mission", run.mission_id)
        self._orchestrator.events.append(
            DomainEvent.create(
                event_type=event_type,
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                payload={"mission_id": run.mission_id, **payload},
                correlation_id=run.mission_id,
            )
        )
