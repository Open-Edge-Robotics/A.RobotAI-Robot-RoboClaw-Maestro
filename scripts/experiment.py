#!/usr/bin/env python3
"""Command-line tools for the evidence-grounded execution experiments.

  export-attempts   Maestro DB events -> attempts CSV                     (Phase A)
  fit-model         attempts CSV -> outcome model JSON + Kaplan-Meier CSV (Phase A)
  label-template    fault log -> CSV for ground-truth labeling           (Phase B)
  evaluate          model + fault log + labels -> scores and reliability (Phase B, H1)
  phase-c           policy comparison P1-P5 in the emulated fleet        (Phase C)
  sensitivity       P5 under varied duplicate cost, quantile q, margin m (Phase C)
  llm-compare       raw record vs evidence summary as language-model input (Phase C)

See docs/EXPERIMENT_STAGE1_CHANGES.md and docs/PHASE_C.md for the full procedure.
"""

from __future__ import annotations

import argparse
import asyncio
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


# ---------------------------------------------------------------- Phase C
def _flatten(row: dict, prefix: str = "") -> dict:
    flat: dict = {}
    for key, value in row.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{name}."))
        else:
            flat[name] = value
    return flat


def _write_summary(rows: list[dict], out: Path, stem: str) -> None:
    (out / f"{stem}.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    flat = [_flatten(row) for row in rows]
    if flat:
        fields = list(dict.fromkeys(key for row in flat for key in row))
        with (out / f"{stem}.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(flat)


def _conditions(names: list[str] | None):
    from robo_claw_maestro.experiment.phase_c import DEFAULT_CONDITIONS, Condition

    if not names:
        return list(DEFAULT_CONDITIONS)
    known = {item.name: item for item in DEFAULT_CONDITIONS}
    result = []
    for name in names:
        if name in known:
            result.append(known[name])
        elif name.startswith("faults_"):
            result.append(Condition(name, int(name.split("_", 1)[1]) / 100.0))
        else:
            raise SystemExit(f"unknown condition {name!r} (no_fault or faults_<percent>)")
    return result


def _run_settings(args: argparse.Namespace):
    from robo_claw_maestro.experiment.phase_c import RunSettings

    return RunSettings(fixed_timeout_sec=args.fixed_timeout)


def _model(path: str | None):
    if not path:
        return None
    return OutcomeModel.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def run_phase_c_cmd(args: argparse.Namespace) -> int:
    from robo_claw_maestro.experiment.phase_c import (
        generate_missions,
        outcome_to_json,
        run_phase_c,
        summarize,
    )

    missions = generate_missions(
        args.missions, seed=args.seed, deadline_factor=args.deadline_factor
    )
    outcomes = run_phase_c(
        missions,
        args.policies,
        _conditions(args.conditions),
        settings=_run_settings(args),
        model=_model(args.model),
    )
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "phase_c_outcomes.jsonl").open("w", encoding="utf-8") as handle:
        for item in outcomes:
            handle.write(outcome_to_json(item) + "\n")
    rows = summarize(outcomes, resamples=args.resamples, seed=args.seed)
    _write_summary(rows, out, "phase_c_summary")
    for row in rows:
        parts = [f"{row['condition']:10s} {row['policy']:7s} n={row['missions']:3d}"]
        for measure in (
            "duplicates",
            "premature",
            "incorrect_recoveries",
            "recovery_delay_sec",
            "deadline_missed",
            "escalations",
        ):
            value = row.get(measure)
            parts.append(f"{measure}={'-' if value is None else format(value['mean'], '.3f')}")
        print(" ".join(parts))
    print(f"results written to {out}")
    return 0


def run_sensitivity_cmd(args: argparse.Namespace) -> int:
    from robo_claw_maestro.experiment.phase_c import generate_missions, sensitivity

    missions = generate_missions(
        args.missions, seed=args.seed, deadline_factor=args.deadline_factor
    )
    (condition,) = _conditions([args.condition])
    rows = sensitivity(
        missions,
        condition,
        duplicate_scales=args.duplicate_scales,
        quantiles=args.quantiles,
        margins=args.margins,
        base=_run_settings(args),
    )
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    _write_summary(rows, out, "sensitivity")
    print(f"{len(rows)} settings written to {out}")
    return 0


def run_llm_compare_cmd(args: argparse.Namespace) -> int:
    from robo_claw_maestro.adapters.llm.factory import build_llm_provider
    from robo_claw_maestro.config import Settings
    from robo_claw_maestro.experiment.llm_comparison import (
        ProposalOutcome,
        compare,
        scenarios,
        summarize,
    )

    settings = Settings.from_env()
    provider = build_llm_provider(settings)
    if provider is None:
        raise SystemExit("set MAESTRO_LLM_PROVIDER (and model settings) to run llm-compare")
    model = f"{settings.llm_provider}:{settings.llm_model}"
    print(f"model {model}")
    outcomes = asyncio.run(
        compare(
            provider,
            scenarios(args.scenarios, seed=args.seed),
            timeout_sec=args.timeout,
            model=model,
        )
    )
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    # One file for all models: a new run replaces the earlier proposals of the same model
    # and keeps the others, so the summary has one row per (model, input).
    proposals = out / "llm_proposals.jsonl"
    earlier = []
    if proposals.exists():
        earlier = [
            ProposalOutcome(**json.loads(line))
            for line in proposals.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    pooled = [item for item in earlier if item.model != model] + outcomes
    with proposals.open("w", encoding="utf-8") as handle:
        for item in pooled:
            handle.write(json.dumps(item.to_dict(), ensure_ascii=False) + "\n")
    rows = summarize(pooled)
    _write_summary(rows, out, "llm_summary")
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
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

    p = sub.add_parser("phase-c", help="policy comparison in the emulated fleet")
    p.add_argument("--missions", type=int, default=100)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument(
        "--policies",
        nargs="*",
        default=["P1", "P2", "P3", "P4", "P5"],
        help="P1..P5; P1@<sec> sets the fixed timeout of that run",
    )
    p.add_argument("--conditions", nargs="*", help="no_fault, faults_<percent>")
    p.add_argument("--deadline-factor", type=float, default=2.5)
    p.add_argument("--fixed-timeout", type=float, default=60.0)
    p.add_argument("--model", help="outcome model JSON (default: assumed skill models)")
    p.add_argument("--resamples", type=int, default=1000)
    p.add_argument("--output-dir", default="experiments/phase_c")
    p.set_defaults(handler=run_phase_c_cmd)

    p = sub.add_parser("sensitivity", help="P5 under varied costs, quantile and margin")
    p.add_argument("--missions", type=int, default=30)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--condition", default="faults_20")
    p.add_argument("--deadline-factor", type=float, default=2.5)
    p.add_argument("--fixed-timeout", type=float, default=60.0)
    p.add_argument("--duplicate-scales", type=float, nargs="*", default=[0.1, 1.0, 10.0])
    p.add_argument("--quantiles", type=float, nargs="*", default=[0.9, 0.95, 0.99])
    p.add_argument("--margins", type=float, nargs="*", default=[2.0, 5.0, 10.0])
    p.add_argument("--output-dir", default="experiments/phase_c")
    p.set_defaults(handler=run_sensitivity_cmd)

    p = sub.add_parser("llm-compare", help="raw record vs evidence summary as LLM input")
    p.add_argument("--scenarios", type=int, default=40)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("--output-dir", default="experiments/phase_c")
    p.set_defaults(handler=run_llm_compare_cmd)

    args = parser.parse_args(argv)
    for name in ("output", "km_output"):
        value = getattr(args, name, None)
        if value:
            Path(value).parent.mkdir(parents=True, exist_ok=True)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
