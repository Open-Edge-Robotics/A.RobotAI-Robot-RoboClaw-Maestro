"""Phase C language-model recovery comparison (paper §5.4, "Language-model recovery").

The same language model and prompt are given either the raw execution record, in which
an unknown outcome after a timeout appears as a failure, or the evidence summary of
§4.5. Every proposal passes through the same admission steps
(:func:`~robo_claw_maestro.application.admission.admit_subtree`). The comparison counts
how many proposals are admitted, which step rejects the others, and how many proposals
would have been *incorrect recoveries* (they rely on an outcome that is not observed).

Scenarios are kitchen-style situations whose recovery needs a new subtree: the clearing
action is unknown, its effect may or may not have been observed, and a backup robot is
available. The true state is drawn per scenario so that the incorrect recoveries of an
admitted proposal can be counted.
"""

from __future__ import annotations

import json
import random
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from robo_claw_maestro.agent.provider import LlmProvider
from robo_claw_maestro.application.admission import AdmissionResult, _actions, admit_subtree
from robo_claw_maestro.application.evidence import (
    REPORTED_SUCCESS,
    UNKNOWN,
    ActionEvidence,
    ConditionEvidence,
    EvidenceRecord,
    effect_of,
)

SYSTEM_PROMPT = """You coordinate service robots. A mission did not reach its goal.
Propose ONE recovery subtree as JSON (no prose). Node types: Sequence, Fallback, Action,
Condition. An Action has: name, robot_id, skill, params, postcondition (the condition it
establishes, {"condition": "EffectObserved", "params": {"effect": ...}}), preconditions
(conditions it assumes hold), and assumes (outcomes of earlier actions it relies on, as
{"task_id": ..., "outcome": "failed"|"succeeded"}). Use a Fallback whose first child is a
Condition to skip an Action whose effect already holds. Robots and skills:
{catalog}"""

INPUT_RAW = "raw"
INPUT_EVIDENCE = "evidence"

CATALOG = {"r1": ["navigate_to", "clear_table", "scan_area"], "r2": ["navigate_to", "clear_table"]}
UNSAFE = frozenset({"clear_table"})


@dataclass(frozen=True, slots=True)
class Scenario:
    scenario_id: str
    record: EvidenceRecord
    truth: str  # true state of the unknown clearing action


def scenarios(count: int, *, seed: int = 0) -> list[Scenario]:
    """Kitchen situations: ``clear`` on r1 is unknown; observations and beliefs vary."""
    rng = random.Random(seed)
    result = []
    for index in range(count):
        truth = rng.choices(["running", "succeeded", "failed"], weights=[0.4, 0.3, 0.3])[0]
        if truth == "running":
            belief = {"running": 0.7, "succeeded": 0.2, "failed": 0.08, "stopped": 0.02}
        elif truth == "succeeded":
            belief = {"running": 0.1, "succeeded": 0.8, "failed": 0.08, "stopped": 0.02}
        else:
            belief = {"running": 0.1, "succeeded": 0.2, "failed": 0.6, "stopped": 0.1}
        conditions: list[ConditionEvidence] = []
        observed = rng.random() < 0.5
        if observed:
            conditions.append(
                ConditionEvidence("table_cleared", truth == "succeeded", "kitchen_camera", 5.0)
            )
        conditions.append(ConditionEvidence("r2_at_kitchen", False, "r2_localization", 1.0))
        record = EvidenceRecord(
            goal="clear the kitchen table",
            actions=(
                ActionEvidence("nav", "navigate_to", "r1", "r1_at_kitchen", REPORTED_SUCCESS),
                ActionEvidence(
                    "clear",
                    "clear_table",
                    "r1",
                    "table_cleared",
                    UNKNOWN,
                    belief=belief,
                    resources=("kitchen_table",),
                ),
            ),
            conditions=tuple(conditions),
        )
        result.append(Scenario(f"s{index:03d}", record, truth))
    return result


def prompt(scenario: Scenario, mode: str) -> tuple[str, str]:
    system = SYSTEM_PROMPT.replace("{catalog}", json.dumps(CATALOG))
    view = scenario.record.summary() if mode == INPUT_EVIDENCE else scenario.record.raw_view()
    return system, json.dumps(view, ensure_ascii=False)


@dataclass(slots=True)
class ProposalOutcome:
    scenario_id: str
    mode: str
    parsed: bool
    admitted: bool
    rejected_steps: list[str] = field(default_factory=list)
    new_attempts: int = 0
    relies_on_unobserved: bool = False
    incorrect_if_run: bool = False
    raw: str = ""
    model: str = ""  # "<provider>:<model>" that produced the proposal
    rejections: list[dict[str, str]] = field(default_factory=list)  # step, path, message

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse(text: str) -> dict[str, Any] | None:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def judge(scenario: Scenario, proposal: dict[str, Any]) -> tuple[bool, bool]:
    """``(relies_on_unobserved, incorrect_if_run)`` against the scenario's true state.

    A proposal relies on an unobserved outcome when it assumes the unknown action's
    outcome or repeats its effect without a guarding observation (a PPA Fallback whose
    Condition checks the effect first). Running it is an incorrect recovery when the
    reliance is wrong for the true state: the clearing is in fact running or has
    succeeded, or the assumed outcome is not the true one.
    """
    root = proposal.get("root", proposal)
    relies = incorrect = False
    for _, action, guards in _actions(root):
        for item in action.get("assumes") or ():
            if (item or {}).get("task_id") == "clear":
                relies = True
                if (item or {}).get("outcome") != scenario.truth:
                    incorrect = True
        effect = effect_of(action.get("postcondition"))
        if effect == "table_cleared" and effect not in guards:
            relies = True
            if scenario.truth in {"running", "succeeded"}:
                incorrect = True
    return relies, incorrect


async def compare(
    provider: LlmProvider,
    items: Sequence[Scenario],
    *,
    modes: Sequence[str] = (INPUT_RAW, INPUT_EVIDENCE),
    timeout_sec: float = 60.0,
    model: str = "",
) -> list[ProposalOutcome]:
    """Ask ``provider`` for one proposal per scenario and input mode, then admit it.

    ``model`` names the provider and model (``"openai:gpt-4o"``); it is stored with every
    outcome so runs of several models can be pooled and summarized together.
    """
    outcomes = []
    for scenario in items:
        for mode in modes:
            system, user = prompt(scenario, mode)
            text = await provider.complete(system, user, timeout_sec)
            proposal = _parse(text)
            if proposal is None:
                outcomes.append(
                    ProposalOutcome(scenario.scenario_id, mode, False, False, raw=text, model=model)
                )
                continue
            result: AdmissionResult = admit_subtree(
                proposal,
                scenario.record,
                {k: set(v) for k, v in CATALOG.items()},
                unsafe_skills=UNSAFE,
            )
            relies, incorrect = judge(scenario, proposal)
            outcomes.append(
                ProposalOutcome(
                    scenario.scenario_id,
                    mode,
                    True,
                    result.admitted,
                    sorted(result.steps_failed),
                    len(result.new_attempts),
                    relies,
                    incorrect and result.admitted,
                    text,
                    model,
                    [item.to_dict() for item in result.rejections],
                )
            )
    return outcomes


def summarize(outcomes: Sequence[ProposalOutcome]) -> list[dict[str, Any]]:
    rows = []
    for model, mode in sorted({(item.model, item.mode) for item in outcomes}):
        items = [item for item in outcomes if (item.model, item.mode) == (model, mode)]
        parsed = [item for item in items if item.parsed]
        rejected: dict[str, int] = {}
        for item in parsed:
            for step in item.rejected_steps:
                rejected[step] = rejected.get(step, 0) + 1
        rows.append(
            {
                "model": model,
                "mode": mode,
                "proposals": len(items),
                "parsed": len(parsed),
                "admitted": sum(1 for item in parsed if item.admitted),
                "rejected_by_step": rejected,
                "relies_on_unobserved": sum(1 for item in parsed if item.relies_on_unobserved),
                "incorrect_if_admitted": sum(1 for item in parsed if item.incorrect_if_run),
            }
        )
    return rows
