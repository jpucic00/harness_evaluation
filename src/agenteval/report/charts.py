"""Inline-SVG geometry for the quality-vs-cost (Pareto) chart; the template draws it."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, Field

from agenteval.report.resources_view import AxisTick, nice_scale

WIDTH = 640
HEIGHT = 300
LEFT = 52
RIGHT = 150
TOP = 14
BOTTOM = 34


class ParetoPoint(BaseModel):
    """One configuration (at one level): quality (pass@1 with its CI) against $/attempt."""

    label: str
    config: str
    x: float | None
    """Mean cost per attempt in USD (``None``: incomplete cost, not plotted)."""
    y: float | None
    """pass@1."""
    lo: float | None = None
    hi: float | None = None
    tasks: int = 0


class PlacedPoint(BaseModel):
    point: ParetoPoint
    cx: float
    cy: float
    y_lo: float
    y_hi: float
    front: bool


class ParetoChart(BaseModel):
    """One chart variant: a level, a price scenario and a contamination filter."""

    level: str
    scenario: str
    contamination: str
    width: int = WIDTH
    height: int = HEIGHT
    left: int = LEFT
    top: int = TOP
    plot_width: int = WIDTH - LEFT - RIGHT
    plot_height: int = HEIGHT - TOP - BOTTOM
    x_ticks: list[AxisTick] = Field(default_factory=list)
    y_ticks: list[AxisTick] = Field(default_factory=list)
    points: list[PlacedPoint] = Field(default_factory=list)
    front_path: str = ""
    """Polyline through the Pareto front (cheapest first; each point beats the cheaper ones)."""
    unplotted: list[str] = Field(default_factory=list)
    """Labels of configurations without a known cost or a pass@1."""


def pareto_front(points: Sequence[ParetoPoint]) -> list[ParetoPoint]:
    """Points no other point beats on both cost (lower) and quality (higher), cheapest first."""
    placed = sorted(
        (p for p in points if p.x is not None and p.y is not None),
        key=lambda p: (p.x, -(p.y or 0.0)),
    )
    front: list[ParetoPoint] = []
    best = -1.0
    for point in placed:
        y = point.y or 0.0
        if y > best:
            front.append(point)
            best = y
    return front


def pareto_chart(
    points: Sequence[ParetoPoint], *, level: str, scenario: str, contamination: str
) -> ParetoChart:
    chart = ParetoChart(level=level, scenario=scenario, contamination=contamination)
    plotted = [p for p in points if p.x is not None and p.y is not None]
    chart.unplotted = [p.label for p in points if p.x is None or p.y is None]
    step, x_max = nice_scale(max((p.x or 0.0 for p in plotted), default=0.0))
    if x_max <= 0:
        step, x_max = 1.0, 1.0

    def px(x: float) -> float:
        return round(LEFT + chart.plot_width * x / x_max, 1)

    def py(y: float) -> float:
        return round(TOP + chart.plot_height * (1 - y), 1)

    ticks = round(x_max / step)
    chart.x_ticks = [AxisTick(pos=px(i * step), label=_usd(i * step)) for i in range(ticks + 1)]
    chart.y_ticks = [AxisTick(pos=py(v / 100), label=f"{v}%") for v in range(0, 101, 25)]
    front = pareto_front(plotted)
    front_ids = {id(p) for p in front}
    for point in plotted:
        y = point.y or 0.0
        chart.points.append(
            PlacedPoint(
                point=point,
                cx=px(point.x or 0.0),
                cy=py(y),
                y_lo=py(point.lo if point.lo is not None else y),
                y_hi=py(point.hi if point.hi is not None else y),
                front=id(point) in front_ids,
            )
        )
    chart.front_path = " ".join(
        f"{'M' if i == 0 else 'L'}{px(p.x or 0.0)},{py(p.y or 0.0)}" for i, p in enumerate(front)
    )
    return chart


def _usd(value: float) -> str:
    if value == 0:
        return "$0"
    if value < 0.01:
        return f"${value:.4f}".rstrip("0")
    if value < 1:
        return f"${value:.3f}".rstrip("0").rstrip(".")
    return f"${value:,.2f}".rstrip("0").rstrip(".")
