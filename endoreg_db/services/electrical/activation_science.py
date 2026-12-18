"""Descriptive analysis of complete activation summaries without clock extrapolation."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import accumulate
from zoneinfo import ZoneInfo

from lx_dtypes.models.contracts.electrosurgical_activations import (
    ElectrosurgicalActivation,
    ElectrosurgicalActivationLog,
    activations_by_mode,
)

D = Decimal


@dataclass(frozen=True)
class ModeSummary:
    mode: str
    events: int
    dates: int
    duration_s: Decimal
    energy_j: Decimal
    q1_j: Decimal
    median_j: Decimal
    q3_j: Decimal
    event_pct: Decimal
    energy_pct: Decimal
    equal_date_pct: Decimal
    omit_date_min_pct: Decimal | None
    omit_date_max_pct: Decimal | None


@dataclass(frozen=True)
class ActivationStudy:
    events: int
    dates: int
    largest_date_events: int
    duration_s: Decimal
    energy_j: Decimal
    reconstructed_j: Decimal
    zero_duration: int
    zero_duration_positive_energy: int
    zero_energy: int
    positive_residuals: int
    median_abs_residual_j: Decimal
    modes: tuple[ModeSummary, ...]
    # One value per event rank, descending by energy. No temporal ordering.
    cumulative_energy_pct: tuple[Decimal, ...]
    # Count incompatible with each shifted 100 ms display interval.
    incompatible_by_shift_ms: dict[int, int]


def _quartile(ordered: Sequence[Decimal], quarter: int) -> Decimal:
    index, remainder = divmod((len(ordered) - 1) * quarter, 4)
    if not remainder:
        return ordered[index]
    return ordered[index] + (ordered[index + 1] - ordered[index]) * remainder / 4


def _compatible(row: ElectrosurgicalActivation, shift: Decimal) -> bool:
    # Closed intervals are conservative at unknown rounding ties.
    power, duration = row.average_power_w, row.duration_s + shift
    half = D("0.05")
    lower = max(D(0), power - half) * max(D(0), duration - half)
    upper = (power + half) * (duration + half)
    return lower <= row.energy_j + D("0.5") and upper >= row.energy_j - D("0.5")


def analyze_activations(log: ElectrosurgicalActivationLog) -> ActivationStudy:
    """Summarize one log under a 0.1 s, 0.1 W, 1 J display sensitivity model."""
    rows = log.activations
    zone = ZoneInfo(log.source_timezone)
    groups = activations_by_mode(log)
    if len(groups) > 14:
        raise ValueError("This figure profile supports at most 14 modes")

    def by_date(group: Sequence[ElectrosurgicalActivation]) -> dict[date, Decimal]:
        totals: dict[date, Decimal] = {}
        for row in group:
            day = row.started_at.astimezone(zone).date()
            totals[day] = totals.get(day, D(0)) + row.energy_j
        return totals

    counts = Counter(row.started_at.astimezone(zone).date() for row in rows)
    daily = by_date(rows)
    total = sum(daily.values(), D(0))
    if not total:
        raise ValueError("Energy shares require positive total energy")
    if any(
        r.energy_j % 1 or r.duration_s % D(".1") or r.average_power_w % D(".1")
        for r in rows
    ):
        raise ValueError("Display model requires increments of 1 J, 0.1 s and 0.1 W")
    summaries: list[ModeSummary] = []
    positive_days = [day for day, energy in daily.items() if energy]
    for mode, group in groups.items():
        ordered = sorted(row.energy_j for row in group)
        days = by_date(group)
        energy = sum(ordered, D(0))
        deletion = [
            100 * (energy - days.get(day, D(0))) / (total - value)
            for day, value in daily.items()
            if total > value
        ]
        summaries.append(
            ModeSummary(
                mode,
                len(group),
                len(days),
                sum((r.duration_s for r in group), D(0)),
                energy,
                _quartile(ordered, 1),
                _quartile(ordered, 2),
                _quartile(ordered, 3),
                D(100) * len(group) / len(rows),
                100 * energy / total,
                sum(
                    (100 * days.get(day, D(0)) / daily[day] for day in positive_days),
                    D(0),
                )
                / len(positive_days),
                min(deletion, default=None),
                max(deletion, default=None),
            )
        )
    residuals = [r.energy_j - r.duration_s * r.average_power_w for r in rows]
    ranked = sorted((r.energy_j for r in rows), reverse=True)
    return ActivationStudy(
        len(rows),
        len(daily),
        max(counts.values()),
        sum((r.duration_s for r in rows), D(0)),
        total,
        total - sum(residuals, D(0)),
        sum(r.duration_s == 0 for r in rows),
        sum(r.duration_s == 0 and r.energy_j > 0 for r in rows),
        sum(r.energy_j == 0 for r in rows),
        sum(x > 0 for x in residuals),
        _quartile(sorted(map(abs, residuals)), 2),
        tuple(sorted(summaries, key=lambda m: (-m.energy_j, m.mode))),
        tuple(100 * x / total for x in accumulate(ranked)),
        {
            ms: sum(not _compatible(row, D(ms) / 1000) for row in rows)
            for ms in range(-50, 51, 5)
        },
    )
