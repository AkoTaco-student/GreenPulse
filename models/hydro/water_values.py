"""Market-implied hydro water values and reservoir context.

Pure functions only: no network, no clock. The collector in
``services/api/hydro_inputs.py`` fetches the data and decides which records
were available at the forecast origin; this module turns them into numbers.

Method
------
Real water values (the opportunity cost of stored water) are private: they come
from each producer's own medium/long-term scheduling models. A transparent,
public proxy is the *market-implied* water value: the level of a zone's own
day-ahead price over the days just before the forecast is issued. GreenPulse
uses the median of all MTU prices of the zone over the delivery days
D-7 .. D-1 (only days whose prices were published before the forecast origin).

The assumed hydro offer ladder in ``config/assets.yaml`` keeps its *shape*;
it is shifted so that its capacity-weighted mean cost equals the
market-implied water value:

    c_g' = c_g + (w_a - cbar_a)   for every reservoir-hydro unit g in zone a.

Reservoir filling (NVE weekly statistics) is reported for context only. It does
not enter the LP, because turning a filling percentage into EUR/MWh needs a
calibration on many years of history.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

AREAS = ("NO1", "NO2", "NO3", "NO4", "NO5")
OSLO = ZoneInfo("Europe/Oslo")

WATER_VALUE_METHODS = ("fixed", "market_implied", "market_ladder")
MARKET_LADDER_LABEL = "MARKET_LADDER_OWN_ZONE_A44_QUANTILES_D-7..D-1"
DEFAULT_LADDER_QUANTILE_RANGE = (0.1, 0.9)
MARKET_IMPLIED_LABEL = "MARKET_IMPLIED_MEDIAN_OWN_ZONE_A44_D-7..D-1"
DEFAULT_WINDOW_DAYS = 7
MIN_DAYS_REQUIRED = 3

# NVE publishes the week ending on Sunday (dato_Id) on the following
# Wednesday at 13:00 Oslo time.
NVE_PUBLICATION_LAG = timedelta(days=3)
NVE_PUBLICATION_TIME = time(13, 0)


def quantile(values: Iterable[float], q: float) -> float:
    """Linear-interpolation quantile (same convention as numpy's default)."""
    data = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not data:
        raise ValueError("quantile of an empty sample")
    if not 0.0 <= q <= 1.0:
        raise ValueError("q must be in [0, 1]")
    position = (len(data) - 1) * q
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return data[low]
    return data[low] + (data[high] - data[low]) * (position - low)


def reservoir_reference_costs(generators: list[Mapping[str, Any]]) -> dict[str, float]:
    """Capacity-weighted mean marginal cost of reservoir-hydro units per zone."""
    totals: dict[str, list[float]] = {}
    for generator in generators:
        fuel = str(generator.get("fuel_type", "")).lower()
        if "hydro" not in fuel or "run_of_river" in fuel:
            continue
        area = str(generator["node"])
        capacity = float(generator["capacity_mw"])
        cost = float(generator["marginal_cost_eur"])
        weight_cost, weight = totals.setdefault(area, [0.0, 0.0])
        totals[area] = [weight_cost + capacity * cost, weight + capacity]
    return {
        area: weighted / weight
        for area, (weighted, weight) in totals.items()
        if weight > 0
    }


def market_implied_water_values(
    prices_by_day: Mapping[date, Mapping[str, list[float]]],
    delivery_day: date,
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    min_days: int = MIN_DAYS_REQUIRED,
    q: float = 0.5,
) -> dict[str, dict[str, Any]]:
    """Median (or quantile ``q``) of each zone's own prices over D-window..D-1.

    ``prices_by_day`` must already be filtered to records that were available
    at the forecast origin. Days on or after ``delivery_day`` are ignored.
    """
    window = [delivery_day - timedelta(days=k) for k in range(1, window_days + 1)]
    output: dict[str, dict[str, Any]] = {}
    for area in AREAS:
        days_used = [
            day for day in window
            if day < delivery_day and prices_by_day.get(day, {}).get(area)
        ]
        sample = [
            float(price)
            for day in days_used
            for price in prices_by_day[day][area]
            if price is not None and math.isfinite(float(price))
        ]
        entry: dict[str, Any] = {
            "method": MARKET_IMPLIED_LABEL,
            "quantile": q,
            "window_days": window_days,
            "days_used": sorted(day.isoformat() for day in days_used),
            "sample_count": len(sample),
        }
        if len(days_used) < min_days or not sample:
            entry.update(status="INSUFFICIENT_HISTORY", water_value_eur_mwh=None)
        else:
            entry.update(
                status="OK",
                water_value_eur_mwh=round(quantile(sample, q), 4),
                window_mean_eur_mwh=round(sum(sample) / len(sample), 4),
                window_p10_eur_mwh=round(quantile(sample, 0.1), 4),
                window_p90_eur_mwh=round(quantile(sample, 0.9), 4),
            )
        output[area] = entry
    return output


def reservoir_min_costs(generators: list[Mapping[str, Any]]) -> dict[str, float]:
    """Cheapest reservoir-hydro block per zone (used to keep shifted costs >= 0)."""
    output: dict[str, float] = {}
    for generator in generators:
        fuel = str(generator.get("fuel_type", "")).lower()
        if "hydro" not in fuel or "run_of_river" in fuel:
            continue
        area = str(generator["node"])
        cost = float(generator["marginal_cost_eur"])
        output[area] = min(cost, output.get(area, cost))
    return output


def water_value_cost_shifts(
    water_values: Mapping[str, Mapping[str, Any]],
    reference_costs: Mapping[str, float],
    min_costs: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """EUR/MWh shift per zone that moves the hydro ladder onto the water value.

    Zones without a usable water value get no entry, i.e. they keep the
    assumptions of ``assets.yaml``. With ``min_costs`` the shift is floored so
    that no reservoir block gets a negative cost (relevant for the NO4 ladder
    when its water value is low).
    """
    shifts: dict[str, float] = {}
    for area, entry in water_values.items():
        value = entry.get("water_value_eur_mwh")
        if entry.get("status") != "OK" or value is None or area not in reference_costs:
            continue
        shift = float(value) - float(reference_costs[area])
        if min_costs and area in min_costs:
            shift = max(shift, -float(min_costs[area]))
        shifts[area] = round(shift, 4)
    return shifts


def nve_publication_utc(week_end: date) -> datetime:
    """Assumed publication instant of the NVE week ending on ``week_end``."""
    local = datetime.combine(week_end + NVE_PUBLICATION_LAG, NVE_PUBLICATION_TIME, tzinfo=OSLO)
    return local.astimezone(timezone.utc)


def reservoir_context(
    weekly_rows: list[Mapping[str, Any]],
    median_rows: list[Mapping[str, Any]],
    origin_utc: datetime,
) -> dict[str, dict[str, Any]]:
    """Latest NVE filling per NO zone published by ``origin_utc``, vs the 20-year median."""
    if origin_utc.tzinfo is None:
        raise ValueError("origin_utc must be timezone-aware")
    medians = {
        (int(row["omrnr"]), int(row["iso_uke"])): row
        for row in median_rows
        if str(row.get("omrType")) == "EL"
    }
    output: dict[str, dict[str, Any]] = {}
    for number, area in enumerate(AREAS, start=1):
        candidates = []
        for row in weekly_rows:
            if str(row.get("omrType")) != "EL" or int(row.get("omrnr", -1)) != number:
                continue
            try:
                week_end = date.fromisoformat(str(row["dato_Id"])[:10])
            except (KeyError, ValueError):
                continue
            published = nve_publication_utc(week_end)
            if published <= origin_utc:
                candidates.append((week_end, published, row))
        if not candidates:
            output[area] = {"status": "NO_PUBLISHED_WEEK_AT_ORIGIN"}
            continue
        week_end, published, row = max(candidates, key=lambda item: item[0])
        filling = float(row["fyllingsgrad"]) * 100.0
        median_row = medians.get((number, int(row["iso_uke"])))
        median = (
            float(median_row["medianFyllingsGrad"]) * 100.0
            if median_row and median_row.get("medianFyllingsGrad") is not None
            else None
        )
        output[area] = {
            "status": "OK",
            "source": "NVE magasinstatistikk (weekly, elspot area)",
            "iso_year": int(row["iso_aar"]),
            "iso_week": int(row["iso_uke"]),
            "week_ending": week_end.isoformat(),
            "assumed_published_utc": published.isoformat().replace("+00:00", "Z"),
            "filling_pct": round(filling, 2),
            "median_20y_pct": round(median, 2) if median is not None else None,
            "deviation_pp": round(filling - median, 2) if median is not None else None,
            "capacity_twh": row.get("kapasitet_TWh"),
            "enters_lp": False,
        }
    return output


def market_ladder_costs(
    blocks: list[Mapping[str, Any]],
    prices: list[float],
    *,
    quantile_range: tuple[float, float] = DEFAULT_LADDER_QUANTILE_RANGE,
) -> dict[str, float]:
    """Price each reservoir block of one zone from a quantile of recent prices.

    Blocks are ordered by their assets.yaml cost (then id) and mapped to the
    capacity midpoint m_j of the zone's cumulative capacity; block j costs
    Q(q_lo + m_j (q_hi - q_lo)). The middle of the curve sits at the median,
    so the level matches ``market_implied``, but the curve now has a slope:
    when load is high or wind is low, a more expensive block becomes marginal.
    """
    if not blocks or not prices:
        return {}
    q_lo, q_hi = quantile_range
    if not 0.0 <= q_lo < q_hi <= 1.0:
        raise ValueError("quantile_range must satisfy 0 <= low < high <= 1")
    ordered = sorted(blocks, key=lambda g: (float(g["marginal_cost_eur"]), str(g["id"])))
    total = sum(float(g["capacity_mw"]) for g in ordered)
    if total <= 0:
        return {}
    costs: dict[str, float] = {}
    cumulative = 0.0
    for generator in ordered:
        capacity = float(generator["capacity_mw"])
        midpoint = (cumulative + capacity / 2.0) / total
        cumulative += capacity
        costs[str(generator["id"])] = round(quantile(prices, q_lo + midpoint * (q_hi - q_lo)), 4)
    return costs
