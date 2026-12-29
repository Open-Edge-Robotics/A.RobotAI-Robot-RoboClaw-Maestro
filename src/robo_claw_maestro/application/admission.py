"""Admission of language-model-proposed recovery subtrees (paper §4.5).

A proposal is admitted in three steps:

1. **Deterministic validation** - tree structure and robot capabilities
   (:func:`~robo_claw_maestro.agent.behavior_tree.validate_tree`), and resources: an
   action may not use a resource that a running or unknown action may still hold.
2. **Overlap with unknown and running actions** - an action whose intended effect is the
   effect of an unknown or running action is a *new attempt* of that effect. It gets the
   same constraint as a retry: for a skill unsafe to repeat it is rejected unless the
   belief that the original ended is at least ``1 - delta``. New attempts are returned so
   the recovery policy can cost them like a retry.
3. **Preconditions** - every precondition the proposal *assumes* (``Action.preconditions``)
   must be observed true or be established by an earlier action of the proposal, and a
   proposal may not assume the outcome of an unknown action (``Action.assumes``).

The language model can suggest *how* to recover; whether and when to run the admitted
subtree remains the recovery policy's decision.

Proposal format (in addition to the behavior-tree document)::

    {"type": "Action", "name": "...", "robot_id": "...", "skill": "...",
     "postcondition": {"condition": "EffectObserved", "params": {"effect": "table_cleared"}},
     "preconditions": [{"condition": "EffectObserved", "params": {"effect": "at_kitchen"}}],
     "assumes": [{"task_id": "clear", "outcome": "failed"}]}
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from robo_claw_maestro.agent.behavior_tree import validate_tree

from .evidence import UNKNOWN, EvidenceRecord, effect_of
from .recovery_policy import confirmed_ended

STEP_VALIDATION = "validation"
STEP_OVERLAP = "overlap"
STEP_PRECONDITION = "precondition"


@dataclass(frozen=True, slots=True)
class Rejection:
    step: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"step": self.step, "path": self.path, "message": self.message}


@dataclass(frozen=True, slots=True)
class NewAttempt:
    """A proposed action that repeats the effect of an unknown or running action."""

    path: str
    effect: str
    overlaps: str  # task_id of the unknown or running action
    skill: str


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    admitted: bool
    rejections: tuple[Rejection, ...] = ()
    new_attempts: tuple[NewAttempt, ...] = ()
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def steps_failed(self) -> set[str]:
        return {item.step for item in self.rejections}

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted,
            "rejections": [item.to_dict() for item in self.rejections],
            "new_attempts": [
                {"path": a.path, "effect": a.effect, "overlaps": a.overlaps, "skill": a.skill}
                for a in self.new_attempts
            ],
            "warnings": list(self.warnings),
        }


def _actions(node: Any, path: str = "root") -> Iterator[tuple[str, dict[str, Any], set[str]]]:
    """Actions in execution order, with the effects their PPA Fallback checks first."""
    if not isinstance(node, dict):
        return
    kind = node.get("type")
    children = node.get("children") or []
    if kind == "Action":
        yield path, node, set()
        return
    guarded: set[str] = set()
    if kind == "Fallback":
        for child in children:
            if isinstance(child, dict) and child.get("type") == "Condition":
                guarded.add(effect_of(child))
    for index, child in enumerate(children):
        for item_path, action, guards in _actions(child, f"{path}.{index}"):
            yield item_path, action, guards | guarded


def admit_subtree(
    proposal: Mapping[str, Any],
    record: EvidenceRecord,
    robot_skills: Mapping[str, set[str]],
    *,
    unsafe_skills: frozenset[str] | set[str] = frozenset(),
    confirm_delta: float = 0.05,
) -> AdmissionResult:
    document = dict(proposal)
    if "root" not in document:
        document = {"root": document}
    rejections: list[Rejection] = []
    warnings: list[str] = []
    new_attempts: list[NewAttempt] = []

    # Step 1: deterministic validation and resources.
    for issue in validate_tree(document, {k: set(v) for k, v in robot_skills.items()}):
        if issue.level == "error":
            rejections.append(Rejection(STEP_VALIDATION, issue.path, issue.message))
        else:
            warnings.append(f"{issue.path}: {issue.message}")
    held = record.held_resources()
    actions = list(_actions(document["root"]))
    for path, action, _ in actions:
        params = action.get("params") or {}
        for resource in params.get("resources") or ():
            owner = held.get(str(resource))
            if owner is not None:
                rejections.append(
                    Rejection(
                        STEP_VALIDATION,
                        path,
                        f"resource {resource} may still be held by {owner} (running or unknown)",
                    )
                )

    # Step 2: overlap with unknown and running actions.
    for path, action, guards in actions:
        effect = effect_of(action.get("postcondition"))
        if not effect:
            continue
        skill = str(action.get("skill") or "")
        if record.observed_true(effect) and effect not in guards:
            rejections.append(
                Rejection(STEP_OVERLAP, path, f"effect {effect} is already observed true")
            )
            continue
        for original in record.in_progress_for(effect):
            new_attempts.append(NewAttempt(path, effect, original.task_id, skill))
            unsafe = skill in unsafe_skills or original.skill in unsafe_skills
            ended = original.belief is not None and confirmed_ended(original.belief, confirm_delta)
            if unsafe and not ended:
                rejections.append(
                    Rejection(
                        STEP_OVERLAP,
                        path,
                        f"new attempt of {effect} while {original.task_id} is "
                        f"{original.state}; {skill or original.skill} is unsafe to repeat",
                    )
                )

    # Step 3: assumed preconditions and outcomes.
    established: set[str] = set()
    for path, action, _ in actions:
        for spec in action.get("preconditions") or ():
            effect = effect_of(spec) if isinstance(spec, dict) else str(spec)
            if effect in established or record.observed_true(effect):
                continue
            rejections.append(
                Rejection(
                    STEP_PRECONDITION,
                    path,
                    f"precondition {effect} is neither observed true nor established earlier",
                )
            )
        for assumption in action.get("assumes") or ():
            task_id = str((assumption or {}).get("task_id") or "")
            original = record.action(task_id)
            if original is not None and original.state == UNKNOWN:
                outcome = (assumption or {}).get("outcome", "")
                rejections.append(
                    Rejection(
                        STEP_PRECONDITION,
                        path,
                        f"assumes {task_id} {outcome}, but its outcome is unknown",
                    )
                )
        effect = effect_of(action.get("postcondition"))
        if effect:
            established.add(effect)

    return AdmissionResult(
        admitted=not rejections,
        rejections=tuple(rejections),
        new_attempts=tuple(new_attempts),
        warnings=tuple(warnings),
    )
