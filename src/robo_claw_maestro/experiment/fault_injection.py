"""Fault injection between Maestro and the robots (Phase B experiments).

:class:`FaultInjectingRobotGateway` wraps the production :class:`RobotGateway`. For a
command that matches a rule of the :class:`FaultPlan`, it draws a fault kind and a fault
time ``uniform(0, window_factor * median_duration_sec)`` after the command was sent. If
the command is still running at that time, Maestro receives a transport error (and maps
the task to ``UNKNOWN`` as usual) while the real command keeps going in the background:

* ``stream_break``: the robot is unreachable for ``outage_sec``; it keeps executing.
* ``delayed_result``: the robot stays reachable, but the result is withheld from Maestro.
* ``process_restart``: the robot is unreachable and ``commands.process_restart`` runs,
  for example a command that restarts the robot's command-handling process.
* ``coupled_stop``: the robot is unreachable and ``commands.coupled_stop`` runs, for
  example a command that stops the robot software, so communication and action end
  together.

Every decision and the real remote result that arrives after a fault are written as JSON
lines to ``log_path``. That log, the robot logs, and an external camera are the inputs for
ground-truth labeling.

Safety: ``emergency_stop`` is never delayed, blocked, or faulted. The wrapper is only
installed when ``MAESTRO_FAULT_PLAN_PATH`` is set (see ``main.py``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from robo_claw_maestro.ports.robot_gateway import (
    RemoteTaskResult,
    RobotDescriptor,
    RobotGateway,
    RobotGatewayError,
    RobotSnapshot,
    RobotStatusSnapshot,
    RobotUnavailable,
)

LOGGER = logging.getLogger(__name__)


class FaultKind(StrEnum):
    STREAM_BREAK = "stream_break"
    DELAYED_RESULT = "delayed_result"
    PROCESS_RESTART = "process_restart"
    COUPLED_STOP = "coupled_stop"


_CUTS_CONNECTION = frozenset(
    {FaultKind.STREAM_BREAK, FaultKind.PROCESS_RESTART, FaultKind.COUPLED_STOP}
)
_RUNS_COMMAND = frozenset({FaultKind.PROCESS_RESTART, FaultKind.COUPLED_STOP})


@dataclass(frozen=True, slots=True)
class FaultRule:
    """Which commands to fault and how. Empty ``robot_ids``/``skills`` match everything."""

    kinds: tuple[FaultKind, ...]
    median_duration_sec: float
    robot_ids: frozenset[str] = frozenset()
    skills: frozenset[str] = frozenset()
    probability: float = 1.0
    window_factor: float = 1.5
    outage_sec: float = 10.0
    commands: dict[str, tuple[str, ...]] = field(default_factory=dict)
    command_timeout_sec: float = 60.0

    def __post_init__(self) -> None:
        if not self.kinds:
            raise ValueError("a fault rule needs at least one kind")
        if self.median_duration_sec <= 0 or self.window_factor <= 0:
            raise ValueError("median_duration_sec and window_factor must be positive")
        if not 0.0 <= self.probability <= 1.0:
            raise ValueError("probability must be between 0 and 1")
        if self.outage_sec < 0:
            raise ValueError("outage_sec must not be negative")
        for kind in self.kinds:
            if kind in _RUNS_COMMAND and not self.commands.get(kind.value):
                raise ValueError(f"fault kind {kind.value} needs commands.{kind.value}")

    def matches(self, robot_id: str, skill_name: str) -> bool:
        return (not self.robot_ids or robot_id in self.robot_ids) and (
            not self.skills or skill_name in self.skills
        )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FaultRule:
        return cls(
            kinds=tuple(FaultKind(item) for item in raw["kinds"]),
            median_duration_sec=float(raw["median_duration_sec"]),
            robot_ids=frozenset(raw.get("robot_ids", [])),
            skills=frozenset(raw.get("skills", [])),
            probability=float(raw.get("probability", 1.0)),
            window_factor=float(raw.get("window_factor", 1.5)),
            outage_sec=float(raw.get("outage_sec", 10.0)),
            commands={str(k): tuple(str(a) for a in v) for k, v in raw.get("commands", {}).items()},
            command_timeout_sec=float(raw.get("command_timeout_sec", 60.0)),
        )


@dataclass(frozen=True, slots=True)
class FaultPlan:
    rules: tuple[FaultRule, ...]
    log_path: str = "experiments/fault_log.jsonl"
    seed: int | None = None

    def match(self, robot_id: str, skill_name: str) -> FaultRule | None:
        return next((rule for rule in self.rules if rule.matches(robot_id, skill_name)), None)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FaultPlan:
        return cls(
            rules=tuple(FaultRule.from_dict(item) for item in raw.get("rules", [])),
            log_path=str(raw.get("log_path", "experiments/fault_log.jsonl")),
            seed=raw.get("seed"),
        )

    @classmethod
    def load(cls, path: str | Path) -> FaultPlan:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


class FaultLog:
    """Append-only JSON-lines log; every record carries epoch and ISO timestamps."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def path(self) -> Path:
        return self._path

    def write(self, record: dict[str, Any]) -> None:
        now = time.time()
        line = {
            "logged_at": now,
            "logged_at_iso": datetime.fromtimestamp(now, UTC).isoformat(),
            **record,
        }
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")


CommandRunner = Callable[[tuple[str, ...], float], Awaitable[int]]


async def _run_command(argv: tuple[str, ...], timeout_sec: float) -> int:
    """Run an operator-configured command without a shell; return its exit code."""
    process = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        return await asyncio.wait_for(process.wait(), timeout=timeout_sec)
    except TimeoutError:
        process.kill()
        await process.wait()
        return -9


class FaultInjectingRobotGateway:
    """:class:`RobotGateway` decorator that injects the faults of a :class:`FaultPlan`."""

    def __init__(
        self,
        inner: RobotGateway,
        plan: FaultPlan,
        *,
        log: FaultLog | None = None,
        rng: random.Random | None = None,
        command_runner: CommandRunner = _run_command,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner
        self._plan = plan
        self._log = log or FaultLog(plan.log_path)
        self._rng = rng or random.Random(plan.seed)
        self._run = command_runner
        self._clock = clock
        self._outage_until: dict[str, float] = {}
        self._background: set[asyncio.Task[Any]] = set()

    # ---------------------------------------------------------------- reachability

    def _unreachable(self, robot_id: str) -> bool:
        until = self._outage_until.get(robot_id)
        if until is None:
            return False
        if self._clock() >= until:
            del self._outage_until[robot_id]
            self._log.write({"event": "outage_ended", "robot_id": robot_id})
            return False
        return True

    def _guard(self, robot_id: str) -> None:
        if self._unreachable(robot_id):
            raise RobotUnavailable(f"robot unavailable (injected outage): {robot_id}")

    async def ping(self, robot_id: str) -> bool:
        return not self._unreachable(robot_id) and await self._inner.ping(robot_id)

    async def get_info(self, robot_id: str) -> RobotDescriptor:
        self._guard(robot_id)
        return await self._inner.get_info(robot_id)

    async def get_status(self, robot_id: str) -> RobotStatusSnapshot:
        self._guard(robot_id)
        return await self._inner.get_status(robot_id)

    async def stream_status(self, robot_id: str) -> AsyncIterator[RobotStatusSnapshot]:
        self._guard(robot_id)
        async for snapshot in self._inner.stream_status(robot_id):
            self._guard(robot_id)
            yield snapshot

    async def request_snapshot(self, robot_id: str) -> RobotSnapshot:
        self._guard(robot_id)
        return await self._inner.request_snapshot(robot_id)

    async def emergency_stop(self, robot_id: str) -> RemoteTaskResult:
        # Never faulted: an E-stop must reach the robot whenever the transport allows it.
        return await self._inner.emergency_stop(robot_id)

    async def cancel_task(
        self, robot_id: str, task_id: str, *, reason: str = ""
    ) -> RemoteTaskResult:
        self._guard(robot_id)
        return await self._inner.cancel_task(robot_id, task_id, reason=reason)

    # -------------------------------------------------------------------- commands

    async def execute_task(self, robot_id: str, **kwargs: Any) -> RemoteTaskResult:
        return await self._execute(
            robot_id, "", kwargs, lambda: self._inner.execute_task(robot_id, **kwargs)
        )

    async def execute_skill(self, robot_id: str, **kwargs: Any) -> RemoteTaskResult:
        return await self._execute(
            robot_id,
            str(kwargs.get("skill_name", "")),
            kwargs,
            lambda: self._inner.execute_skill(robot_id, **kwargs),
        )

    async def _execute(
        self,
        robot_id: str,
        skill_name: str,
        kwargs: dict[str, Any],
        call: Callable[[], Awaitable[RemoteTaskResult]],
    ) -> RemoteTaskResult:
        self._guard(robot_id)
        rule = self._plan.match(robot_id, skill_name)
        if rule is None:
            return await call()
        identity = {
            "robot_id": robot_id,
            "skill_name": skill_name,
            "task_id": kwargs.get("task_id", ""),
            "mission_id": kwargs.get("mission_id", ""),
            "attempt_id": kwargs.get("attempt_id", ""),
            "idempotency_key": kwargs.get("idempotency_key", ""),
        }
        if self._rng.random() >= rule.probability:
            self._log.write({"event": "fault_skipped", **identity})
            return await call()

        fault_id = uuid4().hex
        kind = self._rng.choice(rule.kinds)
        fault_after = self._rng.uniform(0.0, rule.window_factor * rule.median_duration_sec)
        sent_at = time.time()
        record = {
            "fault_id": fault_id,
            "kind": kind.value,
            **identity,
            "sent_at": sent_at,
            "planned_fault_after_sec": fault_after,
        }

        remote = asyncio.ensure_future(call())
        try:
            done, _ = await asyncio.wait({remote}, timeout=fault_after)
        except asyncio.CancelledError:
            remote.cancel()  # the caller gave up before the fault: behave like no wrapper
            raise
        if remote in done:
            # The command ended before the fault time: no fault, the result is returned.
            self._log.write(
                {
                    "event": "fault_not_applied",
                    **record,
                    **_outcome_fields(remote, time.time() - sent_at),
                }
            )
            return remote.result()

        fault_at = time.time()
        if kind in _CUTS_CONNECTION:
            self._outage_until[robot_id] = self._clock() + rule.outage_sec
        self._log.write(
            {
                "event": "fault_applied",
                **record,
                "fault_at": fault_at,
                "elapsed_at_fault_sec": fault_at - sent_at,
                "outage_sec": rule.outage_sec if kind in _CUTS_CONNECTION else 0.0,
            }
        )
        self._track(self._watch_remote(remote, record, sent_at))
        if kind in _RUNS_COMMAND:
            self._track(self._run_fault_command(rule, kind, robot_id, record))
        if kind is FaultKind.DELAYED_RESULT:
            raise RobotGatewayError(f"result not received (injected {kind.value})")
        raise RobotUnavailable(f"connection lost (injected {kind.value}): {robot_id}")

    def _track(self, coroutine: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _watch_remote(
        self, remote: asyncio.Future[RemoteTaskResult], record: dict[str, Any], sent_at: float
    ) -> None:
        try:
            await asyncio.wait({remote})
        finally:
            self._log.write(
                {
                    "event": "remote_outcome_after_fault",
                    **record,
                    **_outcome_fields(remote, time.time() - sent_at),
                }
            )

    async def _run_fault_command(
        self, rule: FaultRule, kind: FaultKind, robot_id: str, record: dict[str, Any]
    ) -> None:
        argv = tuple(arg.replace("{robot_id}", robot_id) for arg in rule.commands[kind.value])
        started = time.time()
        try:
            code = await self._run(argv, rule.command_timeout_sec)
        except Exception as exc:  # noqa: BLE001 - logged, the experiment continues
            LOGGER.warning("fault command failed: %s", exc)
            code = -1
        self._log.write(
            {
                "event": "fault_command_finished",
                **record,
                "argv": list(argv),
                "exit_code": code,
                "command_started_at": started,
            }
        )

    async def drain(self) -> None:
        """Wait for background watchers (tests and orderly shutdown)."""
        while self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)


def _outcome_fields(remote: asyncio.Future[RemoteTaskResult], elapsed: float) -> dict[str, Any]:
    if remote.cancelled():
        return {"remote_status": "cancelled", "remote_elapsed_sec": elapsed}
    error = remote.exception()
    if error is not None:
        return {
            "remote_status": "error",
            "remote_error": f"{type(error).__name__}: {error}",
            "remote_elapsed_sec": elapsed,
        }
    result = remote.result()
    return {
        "remote_status": "succeeded" if result.success else "failed",
        "remote_message": result.message,
        "remote_result": result.result,
        "remote_elapsed_sec": elapsed,
    }
