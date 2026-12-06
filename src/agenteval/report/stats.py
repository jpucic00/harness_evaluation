"""Epoch-aware resolve statistics (stdlib only, apart from ``task_outcomes`` reading
report records and the ``Contrast`` result model).

Outcomes are ``{task id: [resolved per epoch]}``. Every statistic weighs tasks equally
(the mean over tasks of each task's mean over epochs), resamples whole task clusters with
all their epochs (tasks of one cluster move together), and compares two setups only on the
tasks both ran (paired per-task differences).
"""

from __future__ import annotations

import itertools
import math
import random
import statistics
from collections.abc import Iterable, Mapping, Sequence

from pydantic import BaseModel

from agenteval.report.records import SampleRecord

BOOTSTRAP_B = 2000
BOOTSTRAP_SEED = 20261125
EXACT_MAX_CLUSTERS = 15
"""Up to this many clusters the sign-flip p-value enumerates every flip (2^15)."""
SIGN_FLIP_B = 20000
POWER_EFFECT = 0.15
"""The gap (15 points of pass@1) the stated power refers to (plan section 4.6)."""
ALPHA = 0.05

PRIMARY_CONTRASTS: tuple[tuple[str, str], ...] = (
    ("qwen-codes-steps", "claude-solo"),
    ("qwen-explores", "claude-solo"),
    ("qwen-codes-spec", "qwen-codes-steps"),
    ("qwen-codes-steps", "qwen-solo"),
)
"""Pre-registered primary contrasts (mode A vs mode B), Holm-corrected; all other pairs
are exploratory."""

Outcomes = Mapping[str, Sequence[bool]]


def task_outcomes(samples: Iterable[SampleRecord]) -> dict[str, list[bool]]:
    """Resolved per epoch, keyed by task id. Infra-excluded samples are left out."""
    outcomes: dict[str, list[bool]] = {}
    for sample in samples:
        if sample.infra_excluded:
            continue
        outcomes.setdefault(sample.id, []).append(bool(sample.resolved))
    return outcomes


def task_means(outcomes: Outcomes) -> dict[str, float]:
    return {task: sum(v) / len(v) for task, v in outcomes.items() if v}


def pass1(outcomes: Outcomes) -> float | None:
    """Mean over tasks of each task's mean over epochs, so every task weighs the same
    however many epochs it has."""
    means = list(task_means(outcomes).values())
    return math.fsum(means) / len(means) if means else None


def pass_hat_k(n: int, c: int, k: int) -> float | None:
    """pass^k of one task: the chance that ``k`` of its ``n`` epochs drawn without
    replacement all passed, given ``c`` passed (``None`` when ``k > n``)."""
    if k < 1 or k > n:
        return None
    return math.comb(c, k) / math.comb(n, k)


def mean_pass_hat_k(outcomes: Outcomes, k: int) -> float | None:
    """pass^k over the tasks with at least ``k`` epochs."""
    values = [pass_hat_k(len(v), sum(v), k) for v in outcomes.values()]
    known = [v for v in values if v is not None]
    return math.fsum(known) / len(known) if known else None


def _clustered(tasks: Iterable[str], clusters: Mapping[str, str] | None) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for task in sorted(tasks):
        groups.setdefault((clusters or {}).get(task) or task, []).append(task)
    return groups


def _percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    pos = q * (len(ordered) - 1)
    low = math.floor(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def bootstrap_mean_ci(
    values: Mapping[str, float],
    clusters: Mapping[str, str] | None = None,
    *,
    b: int = BOOTSTRAP_B,
    seed: int = BOOTSTRAP_SEED,
    level: float = 1 - ALPHA,
) -> tuple[float, float] | None:
    """Percentile CI of the mean of per-task ``values``, resampling whole clusters
    (``clusters``: task -> cluster; unlisted tasks are their own cluster)."""
    if not values:
        return None
    groups = list(_clustered(values, clusters).values())
    rng = random.Random(seed)
    stats: list[float] = []
    for _ in range(b):
        picked = [t for _ in groups for t in rng.choice(groups)]
        stats.append(math.fsum(values[t] for t in picked) / len(picked))
    tail = (1 - level) / 2
    return _percentile(stats, tail), _percentile(stats, 1 - tail)


def cluster_bootstrap_ci(
    outcomes: Outcomes,
    clusters: Mapping[str, str] | None = None,
    *,
    b: int = BOOTSTRAP_B,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float] | None:
    """95% CI of pass@1: task clusters are resampled with all their epochs."""
    return bootstrap_mean_ci(task_means(outcomes), clusters, b=b, seed=seed)


class Contrast(BaseModel):
    """A paired comparison of setup A against setup B on the tasks both ran."""

    shared_tasks: int
    clusters: int
    diff: float | None = None
    """Mean over shared tasks of (A's task mean - B's task mean)."""
    ci_low: float | None = None
    ci_high: float | None = None
    p: float | None = None
    """Two-sided sign-flip p-value (exact up to ``EXACT_MAX_CLUSTERS`` clusters)."""
    exact: bool = False
    power: float | None = None
    """Power to detect a ``POWER_EFFECT`` gap with these clusters (normal approximation)."""


def paired_contrast(
    a: Outcomes,
    b: Outcomes,
    clusters: Mapping[str, str] | None = None,
    *,
    seed: int = BOOTSTRAP_SEED,
) -> Contrast:
    """A vs B on their shared tasks: mean paired difference, cluster-bootstrap CI,
    sign-flip p-value (signs flip per cluster) and power at a 15-point gap."""
    means_a, means_b = task_means(a), task_means(b)
    shared = sorted(set(means_a) & set(means_b))
    diffs = {t: means_a[t] - means_b[t] for t in shared}
    groups = _clustered(shared, clusters)
    contrast = Contrast(shared_tasks=len(shared), clusters=len(groups))
    if not shared:
        return contrast
    contrast.diff = math.fsum(diffs.values()) / len(diffs)
    ci = bootstrap_mean_ci(diffs, clusters, seed=seed)
    if ci is not None:
        contrast.ci_low, contrast.ci_high = ci
    sums = [math.fsum(diffs[t] for t in tasks) for tasks in groups.values()]
    contrast.p, contrast.exact = sign_flip_p(sums, seed=seed)
    contrast.power = power_15([s / len(t) for s, t in zip(sums, groups.values(), strict=True)])
    return contrast


def sign_flip_p(
    cluster_sums: Sequence[float], *, b: int = SIGN_FLIP_B, seed: int = BOOTSTRAP_SEED
) -> tuple[float, bool]:
    """``(p, exact)``: two-sided p-value of the sum of per-cluster differences under random
    sign flips; every flip is enumerated for up to ``EXACT_MAX_CLUSTERS`` clusters, else
    ``b`` random flips (``(hits + 1) / (b + 1)``)."""
    observed = abs(math.fsum(cluster_sums))
    tolerance = 1e-9
    if len(cluster_sums) <= EXACT_MAX_CLUSTERS:
        total = hits = 0
        for signs in itertools.product((1, -1), repeat=len(cluster_sums)):
            total += 1
            stat = abs(sum(s * v for s, v in zip(signs, cluster_sums, strict=True)))
            hits += stat >= observed - tolerance
        return hits / total, True
    rng = random.Random(seed)
    hits = 0
    for _ in range(b):
        stat = abs(sum(v if rng.random() < 0.5 else -v for v in cluster_sums))
        hits += stat >= observed - tolerance
    return (hits + 1) / (b + 1), False


def holm(pvalues: Sequence[float | None]) -> list[float | None]:
    """Holm-Bonferroni adjusted p-values (``None`` entries are skipped and stay ``None``)."""
    indexed = sorted((p, i) for i, p in enumerate(pvalues) if p is not None)
    m = len(indexed)
    adjusted: list[float | None] = [None] * len(pvalues)
    running = 0.0
    for rank, (p, i) in enumerate(indexed):
        running = max(running, min(1.0, (m - rank) * p))
        adjusted[i] = running
    return adjusted


def power_15(
    diffs: Sequence[float], effect: float = POWER_EFFECT, alpha: float = ALPHA
) -> float | None:
    """Power of a two-sided paired test to detect a mean gap of ``effect`` with this many
    independent units and the observed spread of their differences (normal approximation;
    ``paired_contrast`` passes per-cluster mean differences, as the test resamples
    clusters); ``None`` with fewer than two units or no spread."""
    if len(diffs) < 2:
        return None
    sd = statistics.stdev(diffs)
    if sd == 0:
        return None
    normal = statistics.NormalDist()
    shift = effect / (sd / math.sqrt(len(diffs)))
    return normal.cdf(shift - normal.inv_cdf(1 - alpha / 2))
