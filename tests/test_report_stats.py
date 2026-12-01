"""Epoch-aware resolve statistics (report.stats)."""

from __future__ import annotations

import pytest

from agenteval.report.records import SampleRecord
from agenteval.report.stats import (
    bootstrap_mean_ci,
    cluster_bootstrap_ci,
    holm,
    mean_pass_hat_k,
    paired_contrast,
    pass1,
    pass_hat_k,
    power_15,
    sign_flip_p,
    task_means,
    task_outcomes,
)


def record(task: str, epoch: int, resolved: bool, *, excluded: bool = False) -> SampleRecord:
    return SampleRecord(
        uid=f"{task}-{epoch}",
        task="t",
        log_file="l.eval",
        suite="repo",
        config="c",
        id=task,
        epoch=epoch,
        status="ok",
        resolved=resolved,
        infra_excluded=excluded,
    )


def test_pass1_is_mean_of_task_means_with_mixed_epochs() -> None:
    samples = [record("a", e, e <= 1) for e in range(1, 4)]  # 1/3 over 3 epochs
    samples += [record("b", e, True) for e in range(1, 6)]  # 5/5 over 5 epochs
    outcomes = task_outcomes(samples)
    assert outcomes == {"a": [True, False, False], "b": [True] * 5}
    assert pass1(outcomes) == pytest.approx((1 / 3 + 1) / 2)  # not 6/8 pooled


def test_task_outcomes_leave_out_infra_excluded() -> None:
    samples = [record("a", 1, False, excluded=True), record("a", 2, True)]
    assert task_outcomes(samples) == {"a": [True]}
    assert task_outcomes([record("b", 1, False, excluded=True)]) == {}
    assert pass1({}) is None


def test_pass_hat_k() -> None:
    assert pass_hat_k(5, 4, 3) == pytest.approx(0.4)  # C(4,3) / C(5,3)
    assert pass_hat_k(5, 5, 5) == 1.0 and pass_hat_k(5, 2, 3) == 0.0
    assert pass_hat_k(2, 2, 3) is None
    outcomes = {"a": [True, True, False], "b": [True] * 5, "c": [True]}
    # c has fewer than 2 epochs and is left out
    assert mean_pass_hat_k(outcomes, 2) == pytest.approx((1 / 3 + 1) / 2)


def test_bootstrap_is_deterministic_and_resamples_clusters() -> None:
    outcomes = {f"t{i}": [i % 3 == 0, i % 2 == 0] for i in range(12)}
    assert cluster_bootstrap_ci(outcomes) == cluster_bootstrap_ci(outcomes)
    low, high = cluster_bootstrap_ci(outcomes) or (0.0, 0.0)
    assert low <= (pass1(outcomes) or 0.0) <= high
    # two tasks in one cluster always come together: pass@1 of a draw is 0 or 1
    together = {"a": [True], "b": [True], "c": [False], "d": [False]}
    ci = bootstrap_mean_ci(task_means(together), {"a": "x", "b": "x", "c": "y", "d": "y"}, b=200)
    assert ci is not None and ci[0] == 0.0 and ci[1] == 1.0
    clusters = {"a": "x", "b": "x", "c": "y", "d": "y"}
    draws: set[float] = set()
    for seed in range(50):  # one draw each: 2 clusters of 2 tasks give 0, 0.5 or 1
        single = bootstrap_mean_ci(task_means(together), clusters, b=1, seed=seed)
        assert single is not None
        draws.add(single[0])
    assert draws <= {0.0, 0.5, 1.0} and len(draws) > 1


def test_all_pass_ci_is_one() -> None:
    assert cluster_bootstrap_ci({"a": [True] * 3, "b": [True] * 5}) == (1.0, 1.0)
    assert cluster_bootstrap_ci({}) is None


def test_paired_contrast_uses_shared_tasks_only() -> None:
    a = {"t1": [True, True], "t2": [False, True], "only_a": [True]}
    b = {"t1": [False, False], "t2": [False, False], "only_b": [False]}
    contrast = paired_contrast(a, b)
    assert contrast.shared_tasks == 2 and contrast.clusters == 2
    assert contrast.diff == pytest.approx((1.0 + 0.5) / 2)
    assert contrast.exact is True
    # sign flips of (1.0, 0.5): |±1.0 ± 0.5| >= 1.5 only with equal signs
    assert contrast.p == pytest.approx(0.5)
    assert paired_contrast({"x": [True]}, {"y": [True]}).diff is None


def test_holm_known_values() -> None:
    assert holm([0.01, 0.04, 0.03, 0.005]) == pytest.approx([0.03, 0.06, 0.06, 0.02])
    assert holm([0.5, None, 0.9]) == [pytest.approx(1.0), None, pytest.approx(1.0)]
    assert holm([]) == []


def test_sign_flip_exact_and_monte_carlo() -> None:
    p, exact = sign_flip_p([1.0, 1.0, 1.0])
    assert exact and p == pytest.approx(2 / 8)  # all + or all -
    p, exact = sign_flip_p([0.0, 0.0])
    assert exact and p == 1.0
    p, exact = sign_flip_p([1.0] * 16, b=2000)
    assert not exact and 0 < p < 0.01  # exact value 2 / 2**16


def test_power_15() -> None:
    assert power_15([0.2, 0.2, 0.2]) is None  # no spread
    assert power_15([0.1]) is None
    low = power_15([0.0, 0.5, -0.5, 0.2])
    high = power_15([0.0, 0.5, -0.5, 0.2] * 10)
    assert low is not None and high is not None and 0 < low < high < 1


def test_contrast_power_counts_clusters_not_tasks() -> None:
    diffs = [0.0, 0.5, -0.5, 0.2] * 10
    a = {f"t{i}": [d > 0] for i, d in enumerate(diffs)}
    b = {f"t{i}": [d < 0] for i, d in enumerate(diffs)}
    per_task = paired_contrast(a, b).power
    clusters = {f"t{i}": f"c{i % 10}" for i in range(len(diffs))}  # 10 clusters of 4
    clustered = paired_contrast(a, b, clusters)
    assert clustered.clusters == 10
    assert per_task is not None and clustered.power is not None
    assert clustered.power < per_task
