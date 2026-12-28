"""Offline evaluation of hidden-outcome predictions against labeled ground truth (H1).

In Phase B the coordinator does not act on its belief, so the belief at any time after a
fault is a deterministic function of logged times and the estimated model. It is therefore
computed here from the fault log instead of being recorded online, which keeps the
production execution path unchanged.

Inputs:

* the fault log written by :mod:`.fault_injection` (``fault_applied`` records, plus
  ``fault_command_finished`` for restarts),
* a labels CSV with columns ``fault_id, offset_sec, true_state`` where ``offset_sec`` is
  the time since the fault and ``true_state`` one of running/succeeded/failed/stopped,
* a fitted :class:`~.outcome_model.OutcomeModel`.

Two reference predictors are scored the same way: ``majority`` (always the most frequent
labeled state) and ``prior_only`` (outcome probabilities ``pi_o`` without elapsed time).
"""

from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .outcome_model import (
    OUTCOMES,
    RUNNING,
    STATES,
    OutcomeModel,
    belief_with_restart,
    brier_score,
    log_score,
)

PREDICTORS = ("model", "majority", "prior_only")


@dataclass(frozen=True, slots=True)
class AppliedFault:
    fault_id: str
    kind: str
    robot_id: str
    skill_name: str
    task_id: str
    sent_at: float
    fault_at: float
    restart_at: float | None = None  # when the new session was observable

    @property
    def elapsed_at_fault(self) -> float:
        return self.fault_at - self.sent_at


def read_fault_log(path: str | Path) -> list[AppliedFault]:
    applied: dict[str, dict[str, Any]] = {}
    restart: dict[str, float] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("event") == "fault_applied":
            applied[record["fault_id"]] = record
        elif (
            record.get("event") == "fault_command_finished"
            and record.get("kind") == "process_restart"
            and record.get("exit_code") == 0
        ):
            restart[record["fault_id"]] = float(record["logged_at"])
    return [
        AppliedFault(
            fault_id=fault_id,
            kind=str(record["kind"]),
            robot_id=str(record.get("robot_id", "")),
            skill_name=str(record.get("skill_name", "")),
            task_id=str(record.get("task_id", "")),
            sent_at=float(record["sent_at"]),
            fault_at=float(record["fault_at"]),
            restart_at=restart.get(fault_id),
        )
        for fault_id, record in applied.items()
    ]


def write_label_template(
    faults: Iterable[AppliedFault], path: str | Path, *, step_sec: float, horizon_sec: float
) -> int:
    """Rows to be filled in by the labeler: one per fault and time offset."""
    count = 0
    with Path(path).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["fault_id", "kind", "robot_id", "skill_name", "task_id", "offset_sec", "true_state"]
        )
        for fault in faults:
            offset = 0.0
            while offset <= horizon_sec + 1e-9:
                writer.writerow(
                    [
                        fault.fault_id,
                        fault.kind,
                        fault.robot_id,
                        fault.skill_name,
                        fault.task_id,
                        f"{offset:g}",
                        "",
                    ]
                )
                offset += step_sec
                count += 1
    return count


def read_labels(path: str | Path) -> list[tuple[str, float, str]]:
    labels = []
    with Path(path).open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            state = row.get("true_state", "").strip().lower()
            if not state:
                continue  # not labeled (yet)
            if state not in STATES:
                raise ValueError(f"invalid true_state {state!r} for fault {row['fault_id']}")
            labels.append((row["fault_id"], float(row["offset_sec"]), state))
    return labels


def model_belief(model: OutcomeModel, fault: AppliedFault, offset_sec: float) -> dict[str, float]:
    params = model.lookup(fault.robot_id, fault.skill_name)
    elapsed_last = fault.elapsed_at_fault
    restart = None if fault.restart_at is None else fault.restart_at - fault.sent_at
    return belief_with_restart(params, elapsed_last + offset_sec, elapsed_last, restart)


def evaluate(
    model: OutcomeModel,
    faults: Iterable[AppliedFault],
    labels: Iterable[tuple[str, float, str]],
    *,
    interval_edges: tuple[float, ...] = (0.0, 10.0, 30.0, 60.0, 120.0),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return per-label rows and a summary per predictor, fault kind, and interval."""
    by_id = {fault.fault_id: fault for fault in faults}
    label_list = [item for item in labels if item[0] in by_id]
    missing = {item[0] for item in labels} - set(by_id)
    if missing:
        raise ValueError(f"labels refer to unknown faults: {sorted(missing)[:5]}")
    majority_state = Counter(state for _, _, state in label_list).most_common(1)
    majority = majority_state[0][0] if majority_state else RUNNING

    rows: list[dict[str, Any]] = []
    for fault_id, offset, truth in label_list:
        fault = by_id[fault_id]
        params = model.lookup(fault.robot_id, fault.skill_name)
        predictions: Mapping[str, Mapping[str, float]] = {
            "model": model_belief(model, fault, offset),
            "majority": {s: 1.0 if s == majority else 0.0 for s in STATES},
            "prior_only": {RUNNING: 0.0, **{o: params.pi[o] for o in OUTCOMES}},
        }
        for predictor, state in predictions.items():
            rows.append(
                {
                    "fault_id": fault_id,
                    "kind": fault.kind,
                    "robot_id": fault.robot_id,
                    "skill_name": fault.skill_name,
                    "offset_sec": offset,
                    "interval": _interval(offset, interval_edges),
                    "true_state": truth,
                    "predictor": predictor,
                    **{f"p_{s}": round(state.get(s, 0.0), 6) for s in STATES},
                    "brier": brier_score(state, truth),
                    "log_score": log_score(state, truth),
                }
            )

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        for kind in (row["kind"], "all"):
            for interval in (row["interval"], "all"):
                groups[(row["predictor"], kind, interval)].append(row)
    summary = [
        {
            "predictor": predictor,
            "kind": kind,
            "interval": interval,
            "n": len(items),
            "brier": sum(r["brier"] for r in items) / len(items),
            "log_score": sum(r["log_score"] for r in items) / len(items),
        }
        for (predictor, kind, interval), items in sorted(groups.items())
    ]
    return rows, summary


def reliability_bins(
    rows: Iterable[dict[str, Any]], *, predictor: str = "model", bins: int = 10
) -> list[dict[str, Any]]:
    """Reliability diagram data: predicted vs. observed frequency for every state."""
    counts: dict[tuple[str, int], list[float]] = defaultdict(lambda: [0.0, 0.0, 0])
    for row in rows:
        if row["predictor"] != predictor:
            continue
        for state in STATES:
            p = float(row[f"p_{state}"])
            index = min(int(p * bins), bins - 1)
            cell = counts[(state, index)]
            cell[0] += p
            cell[1] += 1.0 if row["true_state"] == state else 0.0
            cell[2] += 1
    return [
        {
            "state": state,
            "bin": index,
            "n": int(n),
            "mean_predicted": total_p / n,
            "observed_frequency": hits / n,
        }
        for (state, index), (total_p, hits, n) in sorted(counts.items())
    ]


def _interval(offset: float, edges: tuple[float, ...]) -> str:
    for low, high in zip(edges, edges[1:], strict=False):
        if low <= offset < high:
            return f"{low:g}-{high:g}s"
    return f">={edges[-1]:g}s"


def write_rows(rows: list[dict[str, Any]], path: str | Path) -> None:
    if not rows:
        Path(path).write_text("", encoding="utf-8")
        return
    with Path(path).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
