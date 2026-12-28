#!/usr/bin/env python3
"""Command-line tools for the evidence-grounded execution experiments.

  export-attempts   Maestro DB events -> attempts CSV                     (Phase A)
  fit-model         attempts CSV -> outcome model JSON + Kaplan-Meier CSV (Phase A)
  label-template    fault log -> CSV for ground-truth labeling           (Phase B)
  evaluate          model + fault log + labels -> scores and reliability (Phase B, H1)

See docs/EXPERIMENT_STAGE1_CHANGES.md for the full procedure.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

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
    reliability_bins,
    write_label_template,
    write_rows,
)
from robo_claw_maestro.experiment.outcome_model import OUTCOMES, OutcomeModel, kaplan_meier


def export_attempts(args: argparse.Namespace) -> int:
    from robo_claw_maestro.adapters.database.sqlmodel import SqlModelStore
    from robo_claw_maestro.domain.mission import Mission

    store = SqlModelStore(args.database_url)
    identity = {
        task.task_id: (task.assigned_robot_id or "", task.skill_name)
        for mission in store.list(Mission)
        for task in mission.tasks.values()
    }
    attempts = extract_attempts(store.events(), identity)
    if args.since:
        attempts = [a for a in attempts if a.started_at >= args.since]
    count = write_attempts_csv(attempts, args.output)
    censored = sum(1 for a in attempts if a.censored)
    print(f"wrote {count} attempts ({censored} censored) to {args.output}")
    return 0


def fit(args: argparse.Namespace) -> int:
    attempts = read_attempts_csv(args.attempts)
    if args.skills:
        attempts = [a for a in attempts if a.skill_name in set(args.skills)]
    model, reports = fit_model(
        attempts,
        alpha=args.alpha,
        min_samples=args.min_samples,
        eps_false_negative=args.eps_fn,
        eps_false_positive=args.eps_fp,
    )
    Path(args.output).write_text(json.dumps(model.to_dict(), indent=2), encoding="utf-8")
    for report in reports:
        print(
            f"{report.key:40s} n={report.attempts:4d} counts={report.counts} "
            f"censored={report.censored}"
        )
    if args.km_output:
        with Path(args.km_output).open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["robot_id", "skill_name", "outcome", "time_sec", "survival"])
            groups = sorted({(a.robot_id, a.skill_name) for a in attempts})
            for robot_id, skill in groups:
                members = [a for a in attempts if (a.robot_id, a.skill_name) == (robot_id, skill)]
                censored = [a.duration_sec for a in members if a.censored]
                for outcome in (*OUTCOMES, "any"):
                    ended = [
                        a.duration_sec
                        for a in members
                        if not a.censored and (outcome == "any" or a.outcome == outcome)
                    ]
                    # For one outcome, attempts that ended otherwise are competing events;
                    # only the "any" curve treats censoring exactly.
                    for time_sec, survival in kaplan_meier(
                        ended, censored if outcome == "any" else ()
                    ):
                        writer.writerow(
                            [robot_id, skill, outcome, f"{time_sec:.3f}", f"{survival:.6f}"]
                        )
    print(f"model written to {args.output}")
    return 0


def label_template(args: argparse.Namespace) -> int:
    faults = read_fault_log(args.fault_log)
    count = write_label_template(faults, args.output, step_sec=args.step, horizon_sec=args.horizon)
    print(f"{len(faults)} applied faults, {count} rows to label in {args.output}")
    return 0


def run_evaluate(args: argparse.Namespace) -> int:
    model = OutcomeModel.from_dict(json.loads(Path(args.model).read_text(encoding="utf-8")))
    rows, summary = evaluate(model, read_fault_log(args.fault_log), read_labels(args.labels))
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_rows(rows, out / "belief_rows.csv")
    write_rows(summary, out / "scores_summary.csv")
    write_rows(reliability_bins(rows), out / "reliability_model.csv")
    for item in summary:
        if item["interval"] == "all":
            print(
                f"{item['predictor']:10s} {item['kind']:16s} n={item['n']:4d} "
                f"brier={item['brier']:.4f} log={item['log_score']:.4f}"
            )
    print(f"results written to {out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("export-attempts", help="DB events -> attempts CSV")
    p.add_argument("--database-url", default="sqlite:///maestro.db")
    p.add_argument("--output", default="experiments/attempts.csv")
    p.add_argument("--since", type=float, default=0.0, help="epoch seconds")
    p.set_defaults(handler=export_attempts)

    p = sub.add_parser("fit-model", help="attempts CSV -> outcome model JSON")
    p.add_argument("--attempts", default="experiments/attempts.csv")
    p.add_argument("--output", default="experiments/outcome_model.json")
    p.add_argument("--km-output", default="experiments/kaplan_meier.csv")
    p.add_argument("--skills", nargs="*", help="only these skills")
    p.add_argument("--alpha", type=float, default=1.0, help="Dirichlet prior per outcome")
    p.add_argument("--min-samples", type=int, default=5)
    p.add_argument("--eps-fn", type=float, default=0.05, help="observer false-negative rate")
    p.add_argument("--eps-fp", type=float, default=0.05, help="observer false-positive rate")
    p.set_defaults(handler=fit)

    p = sub.add_parser("label-template", help="fault log -> labeling CSV")
    p.add_argument("--fault-log", default="experiments/fault_log.jsonl")
    p.add_argument("--output", default="experiments/labels.csv")
    p.add_argument("--step", type=float, default=5.0, help="seconds between labeled times")
    p.add_argument("--horizon", type=float, default=120.0, help="seconds after the fault")
    p.set_defaults(handler=label_template)

    p = sub.add_parser("evaluate", help="score beliefs against labels")
    p.add_argument("--model", default="experiments/outcome_model.json")
    p.add_argument("--fault-log", default="experiments/fault_log.jsonl")
    p.add_argument("--labels", default="experiments/labels.csv")
    p.add_argument("--output-dir", default="experiments/results")
    p.set_defaults(handler=run_evaluate)

    args = parser.parse_args(argv)
    for name in ("output", "km_output"):
        value = getattr(args, name, None)
        if value:
            Path(value).parent.mkdir(parents=True, exist_ok=True)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
