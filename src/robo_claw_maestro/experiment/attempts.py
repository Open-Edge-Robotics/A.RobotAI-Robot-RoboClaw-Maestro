"""Extract execution attempts from task events and estimate the hidden-outcome model.

An *attempt* starts when a task enters ``RUNNING`` and ends at the next terminal or
unknown transition:

=================  ==========================  =========
transition to      outcome                     censored
=================  ==========================  =========
``SUCCEEDED``      ``succeeded``               no
``FAILED``         ``failed``                  no
``CANCELLED``      ``stopped``                 no
``UNKNOWN``        unknown (result lost)       yes
``TIMED_OUT``      unknown                     yes
=================  ==========================  =========

A censored attempt is known to have lasted at least its recorded duration. Attempts
refused before reaching the robot (``SKILL_NOT_DISPATCHABLE``) are not executions and are
skipped.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from robo_claw_maestro.domain.event import DomainEvent

from .outcome_model import (
    FAILED,
    OUTCOMES,
    STOPPED,
    SUCCEEDED,
    OutcomeModel,
    OutcomeParams,
    dirichlet_posterior_mean,
    fit_lognormal,
    group_key,
)

_END_OUTCOME = {"SUCCEEDED": SUCCEEDED, "FAILED": FAILED, "CANCELLED": STOPPED}
_CENSORING = {"UNKNOWN", "TIMED_OUT"}
_NOT_EXECUTED = {"SKILL_NOT_DISPATCHABLE"}


@dataclass(frozen=True, slots=True)
class Attempt:
    mission_id: str
    task_id: str
    robot_id: str
    skill_name: str
    attempt: int
    started_at: float  # epoch seconds
    ended_at: float
    duration_sec: float
    outcome: str  # succeeded | failed | stopped | "" when censored
    censored: bool
    end_status: str
    error_code: str = ""


ATTEMPT_FIELDS = [item.name for item in fields(Attempt)]


def extract_attempts(
    events: Iterable[DomainEvent],
    task_identity: Mapping[str, tuple[str, str]] | None = None,
) -> list[Attempt]:
    """Build attempts from ``task.status_changed`` events.

    ``task_identity`` maps ``task_id`` to ``(robot_id, skill_name)`` and is used only for
    events recorded before the payload carried these fields.
    """
    identity = task_identity or {}
    by_task: dict[str, list[DomainEvent]] = defaultdict(list)
    for event in events:
        if event.event_type == "task.status_changed" and event.aggregate_type == "task":
            by_task[event.aggregate_id].append(event)

    attempts: list[Attempt] = []
    for task_id, task_events in by_task.items():
        task_events.sort(key=lambda item: (item.occurred_at, item.event_id))
        start: DomainEvent | None = None
        for event in task_events:
            to_status = str(event.payload.get("to", ""))
            if to_status == "RUNNING":
                start = event
                continue
            if start is None:
                continue
            if to_status not in _END_OUTCOME and to_status not in _CENSORING:
                continue  # e.g. CANCEL_REQUESTED: the attempt is still in flight
            error_code = str(event.payload.get("error_code", ""))
            if error_code in _NOT_EXECUTED:
                start = None
                continue
            fallback_robot, fallback_skill = identity.get(task_id, ("", ""))
            started = start.occurred_at.timestamp()
            ended = event.occurred_at.timestamp()
            attempts.append(
                Attempt(
                    mission_id=str(event.payload.get("mission_id", "")),
                    task_id=task_id,
                    robot_id=str(start.payload.get("robot_id") or fallback_robot),
                    skill_name=str(start.payload.get("skill_name") or fallback_skill),
                    attempt=int(start.payload.get("attempt") or 0),
                    started_at=started,
                    ended_at=ended,
                    duration_sec=max(ended - started, 0.0),
                    outcome=_END_OUTCOME.get(to_status, ""),
                    censored=to_status in _CENSORING,
                    end_status=to_status,
                    error_code=error_code,
                )
            )
            start = None
    attempts.sort(key=lambda item: item.started_at)
    return attempts


def write_attempts_csv(attempts: Iterable[Attempt], path: str | Path) -> int:
    count = 0
    with Path(path).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=ATTEMPT_FIELDS)
        writer.writeheader()
        for attempt in attempts:
            writer.writerow(asdict(attempt))
            count += 1
    return count


def read_attempts_csv(path: str | Path) -> list[Attempt]:
    with Path(path).open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    return [
        Attempt(
            mission_id=row["mission_id"],
            task_id=row["task_id"],
            robot_id=row["robot_id"],
            skill_name=row["skill_name"],
            attempt=int(row["attempt"] or 0),
            started_at=float(row["started_at"]),
            ended_at=float(row["ended_at"]),
            duration_sec=float(row["duration_sec"]),
            outcome=row["outcome"],
            censored=row["censored"].strip().lower() in {"1", "true", "yes"},
            end_status=row["end_status"],
            error_code=row.get("error_code", ""),
        )
        for row in rows
    ]


@dataclass(frozen=True, slots=True)
class FitReport:
    key: str
    attempts: int
    counts: dict[str, int]
    censored: int
    duration_source: dict[str, str]


def fit_model(
    attempts: Iterable[Attempt],
    *,
    alpha: float = 1.0,
    min_samples: int = 5,
    eps_false_negative: float = 0.05,
    eps_false_positive: float = 0.05,
) -> tuple[OutcomeModel, list[FitReport]]:
    """Estimate ``pi_o`` and log-normal ``F_o`` per (robot, skill).

    * ``pi_o``: Dirichlet posterior mean (prior ``alpha`` per outcome) over resolved
      attempts. Censored attempts carry no outcome and are not counted.
    * ``F_o``: log-normal maximum likelihood on completed durations of outcome ``o``. If
      a group has fewer than ``min_samples`` durations of ``o``, the durations of the same
      skill on all robots are pooled, then those of all skills.
    * Skill-level (``*|skill``) and global (``*|*``) groups are also written, so a robot
      without its own data falls back to pooled parameters.

    Observer error rates are not estimated here; pass the values measured by comparing
    scene analysis with ground truth.
    """
    items = list(attempts)
    groups: dict[str, list[Attempt]] = defaultdict(list)
    for item in items:
        groups[group_key(item.robot_id, item.skill_name)].append(item)
        groups[group_key("*", item.skill_name)].append(item)
        groups[group_key("*", "*")].append(item)

    def durations(members: list[Attempt], outcome: str) -> list[float]:
        return [a.duration_sec for a in members if not a.censored and a.outcome == outcome]

    def pooled(key: str, outcome: str) -> tuple[list[float], str]:
        _, skill = key.split("|", 1)
        candidates = [key, group_key("*", skill), group_key("*", "*")]
        for candidate in candidates:
            values = durations(groups.get(candidate, []), outcome)
            if len(values) >= min_samples:
                return values, candidate
        # Not enough data anywhere: use whatever exists, finally all completed attempts.
        for candidate in candidates:
            values = durations(groups.get(candidate, []), outcome)
            if values:
                return values, candidate
        values = [a.duration_sec for a in items if not a.censored]
        return values, "all-outcomes"

    fitted: dict[str, OutcomeParams] = {}
    reports: list[FitReport] = []
    for key, members in sorted(groups.items()):
        counts = {o: sum(1 for a in members if not a.censored and a.outcome == o) for o in OUTCOMES}
        dists = {}
        sources = {}
        for outcome in OUTCOMES:
            values, source = pooled(key, outcome)
            if not values:
                raise ValueError("no completed attempt to estimate durations from")
            dists[outcome] = fit_lognormal(values)
            sources[outcome] = source
        censored = sum(1 for a in members if a.censored)
        fitted[key] = OutcomeParams(
            pi=dirichlet_posterior_mean(counts, alpha),
            durations=dists,
            eps_false_negative=eps_false_negative,
            eps_false_positive=eps_false_positive,
            meta={
                "attempts": len(members),
                "counts": counts,
                "censored": censored,
                "duration_source": sources,
                "alpha": alpha,
            },
        )
        reports.append(FitReport(key, len(members), counts, censored, sources))
    return OutcomeModel(groups=fitted), reports
