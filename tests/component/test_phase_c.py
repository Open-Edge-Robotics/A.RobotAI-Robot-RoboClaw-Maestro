import asyncio

import pytest

from robo_claw_maestro.experiment.phase_c import (
    Condition,
    bootstrap_ci,
    generate_missions,
    run_mission,
    run_phase_c,
    summarize,
)
from robo_claw_maestro.experiment.virtual_clock import run_virtual

pytestmark = pytest.mark.component


def test_virtual_clock_skips_sleep():
    async def main(clock):
        start = clock.time()
        await asyncio.sleep(3600)
        return clock.time() - start

    assert run_virtual(main) == pytest.approx(3600, abs=1e-6)


def test_no_fault_missions_complete_for_every_policy():
    missions = generate_missions(3, seed=1)
    outcomes = run_phase_c(missions, ("P1", "P5"), (Condition("no_fault", 0.0),))
    assert all(item.completed for item in outcomes)
    assert all(item.duplicates == 0 and item.premature == 0 for item in outcomes)


def test_same_seed_same_outcome():
    (spec,) = generate_missions(1, seed=7)
    condition = Condition("all_faults", 1.0)
    first = run_mission(spec, "P5", condition)
    second = run_mission(spec, "P5", condition)
    assert first == second
    assert sum(first.faults.values()) > 0


def test_p5_avoids_duplicates_that_p1_makes():
    missions = generate_missions(6, seed=0)
    condition = Condition("all_faults", 1.0)
    outcomes = run_phase_c(missions, ("P1@20", "P5"), (condition,))
    by_policy = {}
    for item in outcomes:
        by_policy.setdefault(item.policy, []).append(item)
    p1 = sum(item.duplicates + item.incorrect_recoveries for item in by_policy["P1@20"])
    p5 = sum(item.duplicates + item.incorrect_recoveries for item in by_policy["P5"])
    assert p5 <= p1
    rows = summarize(outcomes, resamples=50)
    assert {row["policy"] for row in rows} == {"P1@20", "P5"}


def test_bootstrap_ci():
    mean, low, high = bootstrap_ci([0, 1, 1, 0, 1], resamples=200, seed=0)
    assert low <= mean <= high
    assert bootstrap_ci([], resamples=10) is None
