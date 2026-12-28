"""Experiment tooling for evidence-grounded execution and recovery.

Nothing in this package is used by Maestro unless explicitly enabled:

* :mod:`.fault_injection` — gateway decorator, active only with ``MAESTRO_FAULT_PLAN_PATH``.
* :mod:`.attempts` — extract execution attempts from task events and fit the model.
* :mod:`.outcome_model` — hidden-outcome belief, Bayes update, estimation, scoring.
* :mod:`.belief_evaluation` — offline scoring of beliefs against labeled ground truth.

See ``docs/EXPERIMENT_STAGE1_CHANGES.md``.
"""
