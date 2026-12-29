"""Emulated robot fleet for Phase C (paper §5.4).

:class:`SimulatedFleet` stands in for the robots behind the real Maestro coordinator. It
implements the robot gateway, the execution-record source, the condition observer and
the escalation handler, and it knows the true state of every attempt:

* each attempt draws its outcome and duration from the hidden-outcome model
  (``pi_o``, ``F_o``) of its skill, with a random stream fixed per
  ``(seed, task, robot, n-th attempt)``, so every policy sees the same outcomes;
* a robot runs its commands one at a time (the RoboClaw agent queue);
* faults follow the Phase B definitions (stream break, delayed result, process restart,
  coupled stop) with a fault time ``uniform(0, window * median)`` per attempt;
* observations are wrong with the configured error rates; a person answers after a fixed
  response time with the true outcome.

Because the true state is known, the errors of paper §3.2 are counted exactly at the
moment the coordinator starts an attempt: duplicate executions, premature dependent
executions, and incorrect recoveries, together with the recovery delay.
"""

from __future__ import annotations

import asyncio
import math
import random
from collections import defaultdict
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from robo_claw_maestro.application.evidence import effect_of
from robo_claw_maestro.application.recovery import UnknownAction
from robo_claw_maestro.application.recovery_policy import Choice, Decision
from robo_claw_maestro.application.robot_registry import RobotRegistry
from robo_claw_maestro.domain.mission import Mission
from robo_claw_maestro.domain.robot import RobotConnectionState
from robo_claw_maestro.ports.evidence import (
    RECORD_ENDED,
    RECORD_NONE,
    RECORD_RUNNING,
    RECORD_SUCCEEDED,
    RecordAnswer,
)
from robo_claw_maestro.ports.robot_gateway import (
    RemoteTaskResult,
    RobotDescriptor,
    RobotGatewayError,
    RobotSnapshot,
    RobotStatusSnapshot,
    RobotUnavailable,
)

from .outcome_model import FAILED, OUTCOMES, STOPPED, SUCCEEDED, OutcomeParams

STREAM_BREAK = "stream_break"
DELAYED_RESULT = "delayed_result"
PROCESS_RESTART = "process_restart"
COUPLED_STOP = "coupled_stop"
FAULT_KINDS = (STREAM_BREAK, DELAYED_RESULT, PROCESS_RESTART, COUPLED_STOP)


@dataclass(frozen=True, slots=True)
class FaultSettings:
    probability: float = 0.0  # per attempt
    kinds: tuple[str, ...] = FAULT_KINDS
    window_factor: float = 1.5
    outage_sec: float = 10.0
    delayed_result_sec: float = 15.0
    record_lost_on_restart: bool = True  # a restarted robot cannot answer for old ids


@dataclass(frozen=True, slots=True)
class FleetSettings:
    query_latency_sec: float = 0.3
    observer_eps_false_negative: float = 0.05
    observer_eps_false_positive: float = 0.05
    observer_available: float = 1.0  # probability that an effect can be observed
    human_response_sec: float = 60.0
    # Observation errors are correlated: one draw per (effect, true value, window).
    observation_correlation_sec: float = 30.0
    precondition_fail_sec: float = 2.0  # an action started without its precondition fails


@dataclass(slots=True)
class Attempt:
    key: str
    robot_id: str
    task_id: str
    base_task: str
    skill: str
    effect: str
    resources: tuple[str, ...]
    submitted_at: float
    timeout_sec: float
    status: str = "queued"  # queued | running | ended
    started_at: float | None = None
    end_at: float | None = None
    outcome: str | None = None
    delivered: bool = True
    fault: str = ""
    late_at: float | None = None
    record_lost: bool = False
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Future | None = None

    @property
    def active(self) -> bool:
        return self.status in {"queued", "running"}


@dataclass(slots=True)
class EmulationCounts:
    attempts: int = 0
    duplicates: int = 0
    duplicates_unsafe: int = 0
    premature: int = 0
    incorrect_recoveries: int = 0
    recovery_delays: list[float] = field(default_factory=list)
    unrecovered_failures: int = 0
    faults: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    escalations: int = 0
    observations: int = 0
    record_queries: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "duplicates": self.duplicates,
            "duplicates_unsafe": self.duplicates_unsafe,
            "premature": self.premature,
            "incorrect_recoveries": self.incorrect_recoveries,
            "recovery_delays": list(self.recovery_delays),
            "unrecovered_failures": self.unrecovered_failures,
            "faults": dict(self.faults),
            "escalations": self.escalations,
            "observations": self.observations,
            "record_queries": self.record_queries,
        }


def _base(task_id: str) -> str:
    return task_id.split("-bk", 1)[0]


class SimulatedFleet:
    def __init__(
        self,
        models: Mapping[str, OutcomeParams],
        registry: RobotRegistry,
        *,
        seed: int | str,
        faults: FaultSettings | None = None,
        settings: FleetSettings | None = None,
        unsafe_skills: frozenset[str] = frozenset(),
    ) -> None:
        self._models = dict(models)
        self._registry = registry
        self.seed = seed
        self.faults = faults or FaultSettings()
        self.settings = settings or FleetSettings()
        self.unsafe = unsafe_skills
        self.counts = EmulationCounts()
        self.world: dict[str, bool] = {}
        self._attempts: dict[str, Attempt] = {}
        self._order: list[Attempt] = []
        self._queues: dict[str, asyncio.Queue[Attempt]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._outage_until: dict[str, float] = {}
        self._pending_failure: dict[str, float] = {}
        self._tasks: dict[str, dict[str, Any]] = {}
        self._draws: dict[tuple[str, str], int] = defaultdict(int)
        self._dispatches: dict[tuple[str, str], int] = defaultdict(int)

    # ----------------------------------------------------------------- mission
    def register_mission(self, mission: Mission) -> None:
        for task in mission.tasks.values():
            spec = task.params.get("postcondition")
            self._tasks[task.task_id] = {
                "skill": task.skill_name or task.task_type,
                "deps": set(task.depends_on),
                "effect": effect_of(spec) if isinstance(spec, dict) else "",
                "resources": tuple(str(r) for r in task.params.get("resources") or ()),
            }

    def effect_key(self, base_task: str, robot_id: str) -> str:
        info = self._tasks.get(base_task, {})
        if info.get("effect"):
            return str(info["effect"])
        return f"{info.get('skill', base_task)}:{base_task}@{robot_id}"

    def established(self, effect: str) -> bool:
        return bool(self.world.get(effect))

    # ---------------------------------------------------------------- helpers
    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _rng(self, *parts: object) -> random.Random:
        return random.Random("|".join(str(p) for p in (self.seed, *parts)))

    def reachable(self, robot_id: str) -> bool:
        return self._now() >= self._outage_until.get(robot_id, -math.inf)

    def _outage(self, robot_id: str, seconds: float) -> None:
        loop = asyncio.get_running_loop()
        until = self._now() + seconds
        self._outage_until[robot_id] = max(self._outage_until.get(robot_id, 0.0), until)
        self._set_connection(robot_id, RobotConnectionState.OFFLINE)
        loop.call_at(until, self._restore, robot_id)

    def _restore(self, robot_id: str) -> None:
        if self.reachable(robot_id):
            self._set_connection(robot_id, RobotConnectionState.ONLINE)

    def _set_connection(self, robot_id: str, state: RobotConnectionState) -> None:
        try:
            self._registry.get(robot_id).connection_state = state
        except KeyError:
            pass

    def _draw(self, attempt: Attempt) -> tuple[str, float]:
        n = self._draws[(attempt.base_task, attempt.robot_id)]
        self._draws[(attempt.base_task, attempt.robot_id)] += 1
        params = self._models[attempt.skill]
        rng = self._rng("outcome", attempt.base_task, attempt.robot_id, n)
        pick, total, outcome = rng.random(), 0.0, OUTCOMES[-1]
        for candidate in OUTCOMES:
            total += params.pi[candidate]
            if pick < total:
                outcome = candidate
                break
        dist = params.durations[outcome]
        duration = math.exp(dist.mu + dist.sigma * rng.gauss(0.0, 1.0))
        if duration > attempt.timeout_sec:
            return FAILED, attempt.timeout_sec  # the robot's own skill timeout
        return outcome, duration

    def _fault(self, attempt: Attempt, n: int) -> tuple[str, float] | None:
        settings = self.faults
        if settings.probability <= 0:
            return None
        rng = self._rng("fault", attempt.base_task, attempt.robot_id, n)
        if rng.random() >= settings.probability:
            return None
        kind = rng.choice(settings.kinds)
        median = math.exp(self._models[attempt.skill].durations[SUCCEEDED].mu)
        return kind, rng.uniform(0.0, settings.window_factor * median)

    def _missing_preconditions(self, base_task: str, robot_id: str) -> list[str]:
        info = self._tasks.get(base_task, {})
        missing = []
        for dep in info.get("deps", ()):
            effect = self.effect_key(dep, robot_id)
            if not self.established(effect):
                missing.append(effect)
        return missing

    # -------------------------------------------------------------- dispatching
    def _on_dispatch(self, attempt: Attempt) -> None:
        counts = self.counts
        counts.attempts += 1
        effect = attempt.effect
        others = [a for a in self._order if a.effect == effect and a.active]
        if self.established(effect) or others:
            counts.duplicates += 1
            if attempt.skill in self.unsafe:
                counts.duplicates_unsafe += 1
        if self._missing_preconditions(attempt.base_task, attempt.robot_id):
            counts.premature += 1
        started = self._pending_failure.pop(effect, None)
        if started is not None:
            counts.recovery_delays.append(self._now() - started)

    async def execute_skill(
        self,
        robot_id: str,
        *,
        skill_name: str,
        params: dict[str, Any],
        timeout_sec: float,
        task_id: str = "",
        idempotency_key: str = "",
        mission_id: str = "",
        attempt_id: str = "",
        correlation_id: str = "",
    ) -> RemoteTaskResult:
        del params, mission_id, attempt_id, correlation_id
        if not self.reachable(robot_id):
            raise RobotUnavailable(f"robot unavailable: {robot_id}")
        base = _base(task_id)
        info = self._tasks.get(base, {})
        attempt = Attempt(
            key=idempotency_key or f"{task_id}:{len(self._order)}",
            robot_id=robot_id,
            task_id=task_id,
            base_task=base,
            skill=skill_name,
            effect=self.effect_key(base, robot_id),
            resources=tuple(info.get("resources", ())),
            submitted_at=self._now(),
            timeout_sec=timeout_sec,
        )
        attempt.done = asyncio.get_running_loop().create_future()
        n = self._dispatches[(base, robot_id)]
        self._dispatches[(base, robot_id)] += 1
        self._on_dispatch(attempt)
        self._attempts[attempt.key] = attempt
        self._order.append(attempt)
        self._queue(robot_id).put_nowait(attempt)
        fault = self._fault(attempt, n)
        if fault is None:
            return await attempt.done
        kind, after = fault
        try:
            return await asyncio.wait_for(asyncio.shield(attempt.done), after)
        except TimeoutError:
            pass
        self.counts.faults[kind] += 1
        attempt.delivered = False
        attempt.fault = kind
        if kind == DELAYED_RESULT:
            raise RobotGatewayError("result not received (emulated delayed_result)")
        self._outage(robot_id, self.faults.outage_sec)
        if kind in {PROCESS_RESTART, COUPLED_STOP}:
            lose = kind == PROCESS_RESTART and self.faults.record_lost_on_restart
            for item in self._order:
                if item.robot_id == robot_id and item.active:
                    item.record_lost = item.record_lost or lose
                    self._stop(item)
        raise RobotUnavailable(f"connection lost (emulated {kind}): {robot_id}")

    def _queue(self, robot_id: str) -> asyncio.Queue[Attempt]:
        if robot_id not in self._queues:
            self._queues[robot_id] = asyncio.Queue()
            self._workers[robot_id] = asyncio.ensure_future(self._worker(robot_id))
        return self._queues[robot_id]

    def _stop(self, attempt: Attempt) -> None:
        if attempt.status == "queued":
            self._finish(attempt, STOPPED)
        elif attempt.status == "running":
            attempt.stop.set()

    async def _worker(self, robot_id: str) -> None:
        queue = self._queues[robot_id]
        while True:
            attempt = await queue.get()
            if attempt.status != "queued":
                continue
            attempt.status = "running"
            attempt.started_at = self._now()
            if self._missing_preconditions(attempt.base_task, robot_id):
                outcome, duration = FAILED, self.settings.precondition_fail_sec
                self._draws[(attempt.base_task, robot_id)] += 1  # keep the streams aligned
            else:
                outcome, duration = self._draw(attempt)
            try:
                await asyncio.wait_for(attempt.stop.wait(), duration)
                outcome = STOPPED
            except TimeoutError:
                pass
            self._finish(attempt, outcome)

    def _finish(self, attempt: Attempt, outcome: str) -> None:
        now = self._now()
        attempt.status = "ended"
        attempt.end_at = now
        attempt.outcome = outcome
        if outcome == SUCCEEDED:
            self.world[attempt.effect] = True
            self._pending_failure.pop(attempt.effect, None)
        elif not self.established(attempt.effect) and not any(
            other.effect == attempt.effect and other.active for other in self._order
        ):
            self._pending_failure.setdefault(attempt.effect, now)
        result = RemoteTaskResult(
            outcome == SUCCEEDED,
            outcome,
            {} if outcome == SUCCEEDED else {"code": "CANCELLED" if outcome == STOPPED else ""},
        )
        if attempt.done is not None and not attempt.done.done() and attempt.delivered:
            attempt.done.set_result(result)
        if not attempt.delivered and not attempt.record_lost:
            if attempt.fault == DELAYED_RESULT:
                attempt.late_at = now + self.faults.delayed_result_sec
            else:  # replayed by the robot's journal once the stream is back
                attempt.late_at = max(now, self._outage_until.get(attempt.robot_id, now))

    def finalize(self) -> None:
        """Count failures that no attempt recovered before the mission ended."""
        self.counts.unrecovered_failures = sum(
            1 for effect in self._pending_failure if not self.established(effect)
        )

    # ---------------------------------------------------------- gateway rest
    async def execute_task(self, robot_id: str, **kwargs: Any) -> RemoteTaskResult:
        raise RobotGatewayError("the emulated fleet runs skills only")

    async def ping(self, robot_id: str) -> bool:
        return self.reachable(robot_id)

    async def get_info(self, robot_id: str) -> RobotDescriptor:
        return RobotDescriptor(robot_id=robot_id, display_name=robot_id)

    async def get_status(self, robot_id: str) -> RobotStatusSnapshot:
        if not self.reachable(robot_id):
            raise RobotUnavailable(robot_id)
        return RobotStatusSnapshot(robot_id=robot_id, battery_percentage=90.0)

    async def stream_status(self, robot_id: str) -> AsyncIterator[RobotStatusSnapshot]:
        yield await self.get_status(robot_id)

    async def request_snapshot(self, robot_id: str) -> RobotSnapshot:
        raise RobotGatewayError("no camera in the emulated fleet")

    async def emergency_stop(self, robot_id: str) -> RemoteTaskResult:
        for item in self._order:
            if item.robot_id == robot_id and item.active:
                self._stop(item)
        return RemoteTaskResult(True, "stopped")

    async def cancel_task(
        self, robot_id: str, task_id: str, *, reason: str = ""
    ) -> RemoteTaskResult:
        if not self.reachable(robot_id):
            raise RobotUnavailable(robot_id)
        found = False
        for item in self._order:
            if item.robot_id == robot_id and item.task_id == task_id and item.active:
                self._stop(item)
                found = True
        return RemoteTaskResult(found, "cancelled" if found else "not running")

    # ------------------------------------------------------- execution record
    async def query(self, robot_id: str, idempotency_key: str, timeout_sec: float) -> RecordAnswer:
        self.counts.record_queries += 1
        await asyncio.sleep(min(self.settings.query_latency_sec, timeout_sec))
        if not self.reachable(robot_id):
            return RecordAnswer(RECORD_NONE, "unreachable")
        attempt = self._attempts.get(idempotency_key)
        if attempt is None or attempt.record_lost:
            return RecordAnswer(RECORD_NONE, "not found")
        if attempt.active:
            return RecordAnswer(RECORD_RUNNING, attempt.status)
        answer = RECORD_SUCCEEDED if attempt.outcome == SUCCEEDED else RECORD_ENDED
        return RecordAnswer(answer, attempt.outcome or "")

    def late_result(self, robot_id: str, idempotency_key: str) -> RecordAnswer | None:
        attempt = self._attempts.get(idempotency_key)
        if attempt is None or attempt.late_at is None or attempt.record_lost:
            return None
        if self._now() < attempt.late_at or not self.reachable(robot_id):
            return None
        answer = RECORD_SUCCEEDED if attempt.outcome == SUCCEEDED else RECORD_ENDED
        return RecordAnswer(answer, attempt.outcome or "")

    def acknowledged(self, robot_id: str, idempotency_key: str) -> bool:
        attempt = self._attempts.get(idempotency_key)
        if attempt is None:
            return False
        # P2 takes the acknowledgement as completion; count it when that is false.
        if not self.established(attempt.effect):
            self.counts.incorrect_recoveries += 1
        return True

    # --------------------------------------------------------------- observer
    def observe(self, spec: dict[str, Any]) -> bool | None:
        self.counts.observations += 1
        effect = effect_of(spec)
        truth = self.established(effect)
        window = int(self._now() // max(self.settings.observation_correlation_sec, 1e-9))
        rng = self._rng("observe", effect, truth, window)
        if rng.random() >= self.settings.observer_available:
            return None
        noise = rng.random()
        if truth:
            return noise >= self.settings.observer_eps_false_negative
        return noise < self.settings.observer_eps_false_positive

    def resource_free(self, resource: str) -> bool | None:
        return not any(
            item.status == "running" and resource in item.resources for item in self._order
        )

    # ------------------------------------------------------------- escalation
    async def resolve(self, robot_id: str, task_id: str, idempotency_key: str) -> str:
        self.counts.escalations += 1
        await asyncio.sleep(self.settings.human_response_sec)
        attempt = self._attempts.get(idempotency_key)
        if attempt is None:
            return "failed"
        while attempt.active:
            await asyncio.sleep(1.0)
        return "succeeded" if self.established(attempt.effect) else "failed"

    # ----------------------------------------------------------- policy audit
    def audit(self, action: UnknownAction, choice: Choice, belief: Mapping[str, float]) -> None:
        """Count a retry or backup decided while the original is running or succeeded."""
        if choice.decision not in {Decision.RETRY, Decision.BACKUP}:
            return
        attempt = self._attempts.get(action.task.idempotency_key)
        if attempt is None:
            return
        if attempt.active or attempt.outcome == SUCCEEDED or self.established(attempt.effect):
            self.counts.incorrect_recoveries += 1
