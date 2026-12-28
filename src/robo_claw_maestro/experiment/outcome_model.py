"""Hidden-outcome model for actions whose result is unknown.

When the result of a dispatched action is lost, the coordinator no longer knows whether
the action is still running, has succeeded, has failed, or has stopped. This module
predicts that hidden state from

* the elapsed time ``e`` since acceptance,
* the elapsed time ``e_last`` at the last contact with the robot,
* the outcome probabilities ``pi_o`` and duration distributions ``F_o`` estimated from
  earlier executions of the same skill on the same robot.

With ``Z = sum_o pi_o * (1 - F_o(e_last))`` (probability that the action had not ended
at the last contact)::

    b(running) = sum_o pi_o * (1 - F_o(e)) / Z
    b(o)       = pi_o * (F_o(e) - F_o(e_last)) / Z      for o in {succeeded, failed, stopped}

A robot restart (new session) is a state transition, not evidence: whatever was still
running is moved to ``stopped`` (:func:`apply_restart`). An observation of the effect is
evidence and is applied with Bayes' rule (:func:`observe_effect`).

Only the standard library is used, so the module can run on robots and CI without SciPy.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
STOPPED = "stopped"
OUTCOMES: tuple[str, ...] = (SUCCEEDED, FAILED, STOPPED)
STATES: tuple[str, ...] = (RUNNING, *OUTCOMES)

_EPS = 1e-12


def _normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


@dataclass(frozen=True, slots=True)
class LogNormal:
    """Duration distribution ``ln T ~ N(mu, sigma^2)`` (seconds)."""

    mu: float
    sigma: float

    def __post_init__(self) -> None:
        if not self.sigma > 0:
            raise ValueError("sigma must be positive")

    def cdf(self, t: float) -> float:
        if t <= 0:
            return 0.0
        return _normal_cdf((math.log(t) - self.mu) / self.sigma)

    def survival(self, t: float) -> float:
        return 1.0 - self.cdf(t)

    def median(self) -> float:
        return math.exp(self.mu)

    def to_dict(self) -> dict[str, float]:
        return {"mu": self.mu, "sigma": self.sigma}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LogNormal:
        return cls(float(raw["mu"]), float(raw["sigma"]))


@dataclass(frozen=True, slots=True)
class OutcomeParams:
    """``pi_o`` and ``F_o`` for one (robot, skill) group."""

    pi: Mapping[str, float]
    durations: Mapping[str, LogNormal]
    eps_false_negative: float = 0.05
    eps_false_positive: float = 0.05
    meta: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        missing = [o for o in OUTCOMES if o not in self.pi or o not in self.durations]
        if missing:
            raise ValueError(f"missing outcome parameters: {missing}")
        total = sum(self.pi[o] for o in OUTCOMES)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"outcome probabilities must sum to 1, got {total}")


def belief(params: OutcomeParams, elapsed: float, elapsed_last_contact: float) -> dict[str, float]:
    """Belief over the hidden state ``elapsed`` seconds after acceptance."""
    if elapsed < elapsed_last_contact:
        raise ValueError("elapsed must not be smaller than elapsed_last_contact")
    z = sum(params.pi[o] * params.durations[o].survival(elapsed_last_contact) for o in OUTCOMES)
    if z <= _EPS:
        # Every outcome model says the action must have ended before the last contact,
        # yet the robot reported nothing. Fall back to the prior over outcomes.
        return {RUNNING: 0.0, **{o: float(params.pi[o]) for o in OUTCOMES}}
    result = {
        RUNNING: sum(params.pi[o] * params.durations[o].survival(elapsed) for o in OUTCOMES) / z
    }
    for o in OUTCOMES:
        dist = params.durations[o]
        result[o] = params.pi[o] * (dist.cdf(elapsed) - dist.cdf(elapsed_last_contact)) / z
    return _normalize(result)


def apply_restart(state: Mapping[str, float]) -> dict[str, float]:
    """A new robot session ends any running skill: move ``running`` mass to ``stopped``.

    Valid only on platforms where a restart is verified to terminate running skills.
    """
    result = {s: float(state.get(s, 0.0)) for s in STATES}
    result[STOPPED] += result[RUNNING]
    result[RUNNING] = 0.0
    return _normalize(result)


def belief_with_restart(
    params: OutcomeParams,
    elapsed: float,
    elapsed_last_contact: float,
    elapsed_restart: float | None,
) -> dict[str, float]:
    """Belief that freezes at the restart time, after which nothing is running."""
    if elapsed_restart is None or elapsed < elapsed_restart:
        return belief(params, elapsed, elapsed_last_contact)
    return apply_restart(
        belief(params, max(elapsed_restart, elapsed_last_contact), elapsed_last_contact)
    )


def observe_effect(
    params: OutcomeParams, state: Mapping[str, float], effect_observed: bool
) -> dict[str, float]:
    """Bayes update ``b'(z) ∝ P(y | z) b(z)`` for a fresh observation of the effect.

    Only ``succeeded`` establishes the effect; the observer misses a present effect with
    probability ``eps_false_negative`` and reports an absent one with ``eps_false_positive``.
    """
    p_true = {s: params.eps_false_positive for s in STATES}
    p_true[SUCCEEDED] = 1.0 - params.eps_false_negative
    likelihood = {s: (p_true[s] if effect_observed else 1.0 - p_true[s]) for s in STATES}
    return _normalize({s: likelihood[s] * float(state.get(s, 0.0)) for s in STATES})


def _normalize(state: Mapping[str, float]) -> dict[str, float]:
    clipped = {s: max(0.0, float(state.get(s, 0.0))) for s in STATES}
    total = sum(clipped.values())
    if total <= _EPS:
        return {s: 1.0 / len(STATES) for s in STATES}
    return {s: value / total for s, value in clipped.items()}


# --------------------------------------------------------------------------- scoring


def brier_score(state: Mapping[str, float], truth: str) -> float:
    """Multi-class Brier score (0 is perfect, 2 is worst)."""
    _check_state(truth)
    return sum((float(state.get(s, 0.0)) - (1.0 if s == truth else 0.0)) ** 2 for s in STATES)


def log_score(state: Mapping[str, float], truth: str) -> float:
    """Negative log probability of the true state (lower is better)."""
    _check_state(truth)
    return -math.log(max(float(state.get(truth, 0.0)), _EPS))


def _check_state(value: str) -> None:
    if value not in STATES:
        raise ValueError(f"unknown state {value!r}; expected one of {STATES}")


# ------------------------------------------------------------------------ estimation


def dirichlet_posterior_mean(
    counts: Mapping[str, int], alpha: Mapping[str, float] | float = 1.0
) -> dict[str, float]:
    """Posterior mean of outcome probabilities under a Dirichlet prior."""
    prior = {o: float(alpha if isinstance(alpha, int | float) else alpha[o]) for o in OUTCOMES}
    total = sum(int(counts.get(o, 0)) + prior[o] for o in OUTCOMES)
    return {o: (int(counts.get(o, 0)) + prior[o]) / total for o in OUTCOMES}


def fit_lognormal(
    durations: Sequence[float], censored: Sequence[float] = (), *, min_sigma: float = 0.05
) -> LogNormal:
    """Maximum-likelihood log-normal fit with right-censored observations.

    ``durations`` are completed durations; ``censored`` are times at which an attempt was
    known to be still running (its end was not observed). Without censoring the estimate
    is the closed-form mean and standard deviation of ``ln t``.
    """
    exact = [float(t) for t in durations if t > 0]
    right = [float(t) for t in censored if t > 0]
    if not exact:
        raise ValueError("at least one completed duration is required")
    logs = [math.log(t) for t in exact]
    mu0 = sum(logs) / len(logs)
    sigma0 = max(math.sqrt(sum((x - mu0) ** 2 for x in logs) / len(logs)), min_sigma)
    if not right:
        return LogNormal(mu0, sigma0)

    def negative_log_likelihood(point: Sequence[float]) -> float:
        mu, log_sigma = point
        sigma = max(math.exp(log_sigma), min_sigma)
        value = 0.0
        for x in logs:
            value += math.log(sigma) + 0.5 * ((x - mu) / sigma) ** 2
        for t in right:
            value -= math.log(max(1.0 - _normal_cdf((math.log(t) - mu) / sigma), _EPS))
        return value

    mu, log_sigma = _nelder_mead(negative_log_likelihood, (mu0, math.log(sigma0)))
    return LogNormal(mu, max(math.exp(log_sigma), min_sigma))


def kaplan_meier(
    durations: Iterable[float], censored: Iterable[float] = ()
) -> list[tuple[float, float]]:
    """Kaplan-Meier survival curve as ``(time, S(time))`` steps at each event time."""
    events = sorted([(float(t), 1) for t in durations] + [(float(t), 0) for t in censored])
    at_risk = len(events)
    survival = 1.0
    curve: list[tuple[float, float]] = []
    index = 0
    while index < len(events):
        time_point = events[index][0]
        deaths = removed = 0
        while index < len(events) and events[index][0] == time_point:
            deaths += events[index][1]
            removed += 1
            index += 1
        if deaths and at_risk:
            survival *= 1.0 - deaths / at_risk
            curve.append((time_point, survival))
        at_risk -= removed
    return curve


def _nelder_mead(
    function, start: Sequence[float], *, step: float = 0.5, iterations: int = 400
) -> tuple[float, float]:
    """Minimal 2-D Nelder-Mead minimizer (enough for a two-parameter likelihood)."""
    simplex = [list(start), [start[0] + step, start[1]], [start[0], start[1] + step]]
    values = [function(p) for p in simplex]
    for _ in range(iterations):
        order = sorted(range(3), key=values.__getitem__)
        simplex = [simplex[i] for i in order]
        values = [values[i] for i in order]
        if abs(values[2] - values[0]) < 1e-10:
            break
        centroid = [(simplex[0][k] + simplex[1][k]) / 2 for k in range(2)]
        reflected = [centroid[k] + (centroid[k] - simplex[2][k]) for k in range(2)]
        reflected_value = function(reflected)
        if reflected_value < values[0]:
            expanded = [centroid[k] + 2 * (centroid[k] - simplex[2][k]) for k in range(2)]
            expanded_value = function(expanded)
            if expanded_value < reflected_value:
                simplex[2], values[2] = expanded, expanded_value
            else:
                simplex[2], values[2] = reflected, reflected_value
        elif reflected_value < values[1]:
            simplex[2], values[2] = reflected, reflected_value
        else:
            contracted = [centroid[k] + 0.5 * (simplex[2][k] - centroid[k]) for k in range(2)]
            contracted_value = function(contracted)
            if contracted_value < values[2]:
                simplex[2], values[2] = contracted, contracted_value
            else:
                for i in (1, 2):
                    simplex[i] = [
                        simplex[0][k] + 0.5 * (simplex[i][k] - simplex[0][k]) for k in range(2)
                    ]
                    values[i] = function(simplex[i])
    best = min(range(3), key=values.__getitem__)
    return simplex[best][0], simplex[best][1]


# ------------------------------------------------------------------- serialization


def params_to_dict(params: OutcomeParams) -> dict[str, Any]:
    return {
        "pi": {o: params.pi[o] for o in OUTCOMES},
        "durations": {o: params.durations[o].to_dict() for o in OUTCOMES},
        "eps_false_negative": params.eps_false_negative,
        "eps_false_positive": params.eps_false_positive,
        "meta": dict(params.meta),
    }


def params_from_dict(raw: Mapping[str, Any]) -> OutcomeParams:
    return OutcomeParams(
        pi={o: float(raw["pi"][o]) for o in OUTCOMES},
        durations={o: LogNormal.from_dict(raw["durations"][o]) for o in OUTCOMES},
        eps_false_negative=float(raw.get("eps_false_negative", 0.05)),
        eps_false_positive=float(raw.get("eps_false_positive", 0.05)),
        meta=dict(raw.get("meta", {})),
    )


def group_key(robot_id: str, skill_name: str) -> str:
    return f"{robot_id}|{skill_name}"


@dataclass(frozen=True, slots=True)
class OutcomeModel:
    """Parameters per (robot, skill), with skill-level and global fallbacks."""

    groups: Mapping[str, OutcomeParams]
    version: int = 1

    def lookup(self, robot_id: str, skill_name: str) -> OutcomeParams:
        for key in (
            group_key(robot_id, skill_name),
            group_key("*", skill_name),
            group_key("*", "*"),
        ):
            if key in self.groups:
                return self.groups[key]
        raise KeyError(f"no outcome model for robot={robot_id} skill={skill_name}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "groups": {key: params_to_dict(value) for key, value in self.groups.items()},
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> OutcomeModel:
        return cls(
            groups={key: params_from_dict(value) for key, value in raw["groups"].items()},
            version=int(raw.get("version", 1)),
        )
