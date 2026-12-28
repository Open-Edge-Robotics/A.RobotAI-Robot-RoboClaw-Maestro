import math
import random

import pytest

from robo_claw_maestro.experiment.outcome_model import (
    FAILED,
    RUNNING,
    STOPPED,
    SUCCEEDED,
    LogNormal,
    OutcomeModel,
    OutcomeParams,
    apply_restart,
    belief,
    belief_with_restart,
    brier_score,
    dirichlet_posterior_mean,
    fit_lognormal,
    kaplan_meier,
    log_score,
    observe_effect,
)

pytestmark = pytest.mark.unit


def make_params() -> OutcomeParams:
    return OutcomeParams(
        pi={SUCCEEDED: 0.8, FAILED: 0.15, STOPPED: 0.05},
        durations={
            SUCCEEDED: LogNormal(math.log(60), 0.2),
            FAILED: LogNormal(math.log(30), 0.5),
            STOPPED: LogNormal(math.log(20), 0.5),
        },
    )


def test_belief_right_after_contact_is_running():
    state = belief(make_params(), 10.0, 10.0)
    assert state[RUNNING] == pytest.approx(1.0)
    assert sum(state.values()) == pytest.approx(1.0)


def test_belief_shifts_to_outcomes_as_time_exceeds_usual_duration():
    params = make_params()
    early = belief(params, 30.0, 10.0)
    late = belief(params, 200.0, 10.0)
    assert early[RUNNING] > 0.5
    assert late[RUNNING] < 0.01
    assert late[SUCCEEDED] > late[FAILED] > 0


def test_belief_matches_closed_form():
    params = make_params()
    e, e_l = 70.0, 40.0
    z = sum(params.pi[o] * params.durations[o].survival(e_l) for o in params.pi)
    expected = (
        params.pi[SUCCEEDED]
        * (params.durations[SUCCEEDED].cdf(e) - params.durations[SUCCEEDED].cdf(e_l))
        / z
    )
    assert belief(params, e, e_l)[SUCCEEDED] == pytest.approx(expected)


def test_restart_moves_running_to_stopped_and_freezes():
    params = make_params()
    state = apply_restart({RUNNING: 0.6, SUCCEEDED: 0.3, FAILED: 0.1, STOPPED: 0.0})
    assert state == pytest.approx({RUNNING: 0.0, SUCCEEDED: 0.3, FAILED: 0.1, STOPPED: 0.6})
    frozen_a = belief_with_restart(params, 100.0, 10.0, 20.0)
    frozen_b = belief_with_restart(params, 500.0, 10.0, 20.0)
    assert frozen_a == pytest.approx(frozen_b)
    assert frozen_a[RUNNING] == 0.0


def test_observation_updates_with_bayes_rule():
    params = make_params()
    prior = {RUNNING: 0.25, SUCCEEDED: 0.25, FAILED: 0.25, STOPPED: 0.25}
    seen = observe_effect(params, prior, True)
    not_seen = observe_effect(params, prior, False)
    assert seen[SUCCEEDED] == pytest.approx(0.95 / (0.95 + 3 * 0.05))
    assert not_seen[SUCCEEDED] < 0.05


def test_scores():
    perfect = {RUNNING: 0.0, SUCCEEDED: 1.0, FAILED: 0.0, STOPPED: 0.0}
    assert brier_score(perfect, SUCCEEDED) == 0.0
    assert brier_score(perfect, FAILED) == pytest.approx(2.0)
    assert log_score(perfect, SUCCEEDED) == pytest.approx(0.0)
    with pytest.raises(ValueError):
        brier_score(perfect, "done")


def test_dirichlet_posterior_mean():
    pi = dirichlet_posterior_mean({SUCCEEDED: 8, FAILED: 1, STOPPED: 0}, 1.0)
    assert pi == pytest.approx({SUCCEEDED: 9 / 12, FAILED: 2 / 12, STOPPED: 1 / 12})


def test_fit_lognormal_recovers_parameters_and_handles_censoring():
    rng = random.Random(3)
    samples = [math.exp(rng.gauss(math.log(50), 0.3)) for _ in range(400)]
    fitted = fit_lognormal(samples)
    assert fitted.median() == pytest.approx(50, rel=0.05)
    assert fitted.sigma == pytest.approx(0.3, rel=0.15)
    # Right-censor everything above 60 s: the naive fit is biased low, the censored fit is not.
    exact = [s for s in samples if s <= 60]
    censored = [60.0 for s in samples if s > 60]
    naive = fit_lognormal(exact)
    corrected = fit_lognormal(exact, censored)
    assert naive.median() < 48
    assert corrected.median() == pytest.approx(50, rel=0.06)


def test_kaplan_meier():
    curve = kaplan_meier([1, 2, 3], [2.5])
    assert [t for t, _ in curve] == [1, 2, 3]
    assert [s for _, s in curve] == pytest.approx([0.75, 0.5, 0.0])


def test_model_lookup_falls_back_to_pooled_groups():
    params = make_params()
    model = OutcomeModel(groups={"*|navigate_to": params, "*|*": params})
    assert model.lookup("r9", "navigate_to") is params
    assert model.lookup("r9", "inspect") is params
    restored = OutcomeModel.from_dict(model.to_dict())
    assert restored.lookup("r1", "navigate_to").pi == pytest.approx(params.pi)
    with pytest.raises(KeyError):
        OutcomeModel(groups={}).lookup("r", "s")
