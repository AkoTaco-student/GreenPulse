#!/usr/bin/env python3
"""Out-of-sample backtest of GreenPulse FORECAST runs against ENTSO-E day-ahead prices.

Usage (from the repository root, with the API running on port 8000):

    # 1. Produce FORECAST results for a range of past delivery days, both water-value methods
    python scripts/backtest.py --start 2026-12-01 --end 2026-12-10 --submit

    # 2. Evaluate the stored results (no API needed) and write a LaTeX table for the report
    python scripts/backtest.py --start 2026-12-01 --end 2026-12-10 --latex docs/model_report/backtest_table.tex

FORECAST for a past day is a genuine out-of-sample forecast: the run uses only
data published before 11:15 Oslo time on the day before delivery (the vintage
rules in models/validation/forecast_vintage.py). Observed prices are fetched
with the project's own ENTSO-E A44 client and cached in data/processed/observed/.

Every model is compared with three naive references on exactly the same MTUs:
  * persistence     - yesterday's observed price, same MTU (known at the origin);
  * 7-day median    - median of the zone's own prices D-7..D-1 (this is the
                      market-implied water value itself, so the LP must beat it
                      to add value);
  * 7-day same-MTU  - mean of the same MTU over D-7..D-1.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
AREAS = ("NO1", "NO2", "NO3", "NO4", "NO5")
METHODS = ("fixed", "market_implied", "market_ladder")
FORECAST_DIR = ROOT / "data" / "processed" / "forecasts"
OBSERVED_DIR = ROOT / "data" / "processed" / "observed"


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def day_range(start: date, end: date) -> list[date]:
    return [start + timedelta(days=k) for k in range((end - start).days + 1)]


# --------------------------------------------------------------------------- observed prices
def observed_prices(day: date) -> dict[tuple[str, str], float]:
    """{(area, utc_timestamp): price} for one Oslo delivery day; cached on disk."""
    OBSERVED_DIR.mkdir(parents=True, exist_ok=True)
    cache = OBSERVED_DIR / f"{day.isoformat()}.json"
    if cache.exists():
        rows = json.loads(cache.read_text(encoding="utf-8"))
    else:
        from services.api.market_data import get_day_ahead_prices

        payload = get_day_ahead_prices(day)
        if payload.get("data_status") == "STALE_CACHE" or payload.get("completeness") != "COMPLETE":
            return {}  # not published yet, or incomplete: never cache a fallback
        rows = [
            {"area": r["area"], "timestamp": r["timestamp"], "price": r["price_eur_mwh"]}
            for r in payload.get("records", [])
            if r.get("area") in AREAS
        ]
        cache.write_text(json.dumps(rows), encoding="utf-8")
    return {(r["area"], r["timestamp"]): float(r["price"]) for r in rows}


# --------------------------------------------------------------------------- model results
def find_result(day: date, scenario: str, method: str) -> Path | None:
    pattern = f"{day.isoformat()}_origin_*_{scenario}_forecast_wv-{method}_results.json"
    matches = sorted(FORECAST_DIR.glob(pattern), key=lambda path: path.stat().st_mtime)
    return matches[-1] if matches else None


def model_prices(path: Path) -> dict[tuple[str, str], float]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = payload.get("model_price_records", {})
    prices: dict[tuple[str, str], float] = {}
    for model in ("A", "B"):  # B overwrites A where both exist
        for row in records.get(model, []):
            value = row.get("price_eur_mwh")
            if value is not None and math.isfinite(float(value)):
                prices[(row["area"], row["timestamp"])] = float(value)
    return prices


# --------------------------------------------------------------------------- submit jobs
def submit(api: str, day: date, scenario: str, method: str, timeout_s: int, retries: int = 2) -> str:
    """Run one FORECAST job; retry when JAO failed (downloaded pages are resumed from disk)."""
    status = ""
    for attempt in range(retries + 1):
        status = _submit_once(api, day, scenario, method, timeout_s)
        if "JAO" not in status or attempt == retries:
            return status
        print(f"\n    JAO download failed; retrying (pages already on disk are reused) ... ", end="", flush=True)
    return status


def _submit_once(api: str, day: date, scenario: str, method: str, timeout_s: int) -> str:
    body = json.dumps({
        "mode": "FORECAST", "delivery_day": day.isoformat(),
        "scenario_id": scenario, "water_value_method": method,
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{api}/api/optimization/day-ahead-forecast", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        job = json.loads(response.read().decode("utf-8"))
    if "job_id" not in job:
        return str(job.get("status") or job)
    started = time.monotonic()
    last_stage = None
    while time.monotonic() - started < timeout_s:
        time.sleep(5)
        with urllib.request.urlopen(f"{api}/api/optimization/day-ahead-forecast/jobs/{job['job_id']}", timeout=60) as response:
            state = json.loads(response.read().decode("utf-8"))
        stage = state.get("stage")
        if stage != last_stage:
            print(f"[{int(time.monotonic() - started)}s {stage}] ", end="", flush=True)
            last_stage = stage
        if state.get("status") not in {"QUEUED", "RUNNING"}:
            result = state.get("result") or {}
            reasons = sorted({reason.split(":")[0] + ": " + reason.split(":", 2)[-1][:90]
                              for values in (result.get("errors_by_mtu") or {}).values() for reason in values})
            detail = state.get("error") or ("; ".join(reasons[:2]) if result.get("status") == "INPUTS_INCOMPLETE" else "")
            return f"{state.get('status')} {detail}".strip()
    return "CLIENT_TIMEOUT (the job keeps running in the API; rerun later and the stored result is evaluated)"


# --------------------------------------------------------------------------- metrics
def metrics(pairs: list[tuple[float, float]]) -> dict[str, float] | None:
    if not pairs:
        return None
    errors = [forecast - actual for forecast, actual in pairs]
    n = len(errors)
    mse = sum(e * e for e in errors) / n
    return {"n": n, "mae": sum(abs(e) for e in errors) / n, "rmse": math.sqrt(mse), "mse": mse,
            "bias": sum(errors) / n}


def shift_ts(timestamp: str, days: int) -> str:
    value = datetime.fromisoformat(timestamp.replace("Z", "+00:00")) + timedelta(days=days)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def evaluate(days: list[date], scenario: str) -> dict[str, dict]:
    observed: dict[date, dict] = {}

    def obs(day: date) -> dict:
        if day not in observed:
            observed[day] = observed_prices(day)
        return observed[day]

    pairs: dict[str, list] = defaultdict(list)
    per_zone: dict[tuple[str, str], list] = defaultdict(list)
    per_day: dict[tuple[str, str], list] = defaultdict(list)
    used_days: dict[str, set] = defaultdict(set)
    for day in days:
        actual = obs(day)
        if not actual:
            print(f"  {day}: observed prices not available, skipped")
            continue
        runs = {method: find_result(day, scenario, method) for method in METHODS}
        runs = {method: model_prices(path) for method, path in runs.items() if path}
        if not runs:
            print(f"  {day}: no FORECAST result files, skipped")
            continue
        history = {k: obs(day - timedelta(days=k)) for k in range(1, 8)}
        medians = {
            area: statistics.median([p for (a, _), p in sum((list(h.items()) for h in history.values()), []) if a == area])
            for area in AREAS
            if any(a == area for h in history.values() for (a, _) in h)
        }
        # Compare everything on the MTUs that every available model covers.
        common = set(actual)
        for prices in runs.values():
            common &= set(prices)
        for key in sorted(common):
            area, timestamp = key
            truth = actual[key]
            candidates = {f"model:{method}": prices[key] for method, prices in runs.items()}
            yesterday = history[1].get((area, shift_ts(timestamp, -1)))
            if yesterday is not None:
                candidates["baseline:persistence"] = yesterday
            if area in medians:
                candidates["baseline:7d_median"] = medians[area]
            same_mtu = [history[k].get((area, shift_ts(timestamp, -k))) for k in range(1, 8)]
            same_mtu = [value for value in same_mtu if value is not None]
            if same_mtu:
                candidates["baseline:7d_same_mtu"] = sum(same_mtu) / len(same_mtu)
            if len(candidates) < len(runs) + 3:
                continue  # keep the comparison on identical MTUs
            for name, forecast in candidates.items():
                pairs[name].append((forecast, truth))
                per_zone[(name, area)].append((forecast, truth))
                per_day[(name, day.isoformat())].append((forecast, truth))
                used_days[name].add(day.isoformat())
    return {"overall": pairs, "zone": per_zone, "day": per_day, "days": used_days}


def fmt(m: dict | None) -> str:
    if not m:
        return "–"
    return f"n={m['n']:5d}  MAE={m['mae']:6.1f}  RMSE={m['rmse']:6.1f}  MSE={m['mse']:8.0f}  bias={m['bias']:+6.1f}"


def write_latex(result: dict, path: Path, scenario: str) -> None:
    names = sorted(result["overall"])
    lines = [
        "% Generated by scripts/backtest.py -- do not edit by hand.",
        "\\begin{tabular}{@{}lrrrrr@{}}", "\\toprule",
        "Forecast & $n$ & MAE & RMSE & MSE & Bias\\\\", "\\midrule",
    ]
    for name in names:
        m = metrics(result["overall"][name])
        label = name.replace("model:", "GreenPulse ").replace("baseline:", "").replace("_", "\\_")
        lines.append(f"{label} & {m['n']} & {m['mae']:.1f} & {m['rmse']:.1f} & {m['mse']:.0f} & {m['bias']:+.1f}\\\\")
    lines += ["\\bottomrule", "\\end{tabular}", ""]
    days = sorted(set().union(*result["days"].values())) if result["days"] else []
    lines.append(f"% scenario={scenario}; delivery days: {', '.join(days)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--scenario", default="normal_base")
    parser.add_argument("--submit", action="store_true", help="run FORECAST jobs through the local API first")
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--job-timeout", type=int, default=3600,
                        help="seconds per job; a past day's first JAO download can take 15-30 minutes")
    parser.add_argument("--resubmit", action="store_true", help="recompute days that already have a result")
    parser.add_argument("--latex", type=Path, help="write a LaTeX table with the overall metrics")
    args = parser.parse_args()
    load_env(ROOT / ".env")
    days = day_range(args.start, args.end)

    if args.submit:
        print("Tip: do not click scenarios in the dashboard meanwhile - its jobs share the API's single worker.")
        for day in days:
            for method in METHODS:
                existing = find_result(day, args.scenario, method)
                if existing and model_prices(existing) and not args.resubmit:
                    print(f"skip {day} {method}: priced result exists (use --resubmit to recompute)")
                    continue
                print(f"submit {day} {method}: ", end="", flush=True)
                try:
                    print(submit(args.api, day, args.scenario, method, args.job_timeout))
                except Exception as error:
                    print(f"ERROR {type(error).__name__}: {error}")

    print(f"\nEvaluating {args.scenario}, {days[0]} .. {days[-1]} (15-minute MTUs, EUR/MWh)")
    result = evaluate(days, args.scenario)
    if not result["overall"]:
        print("Nothing to evaluate.")
        return
    print("\nOVERALL (identical MTUs for every forecast)")
    for name in sorted(result["overall"]):
        print(f"  {name:24s} {fmt(metrics(result['overall'][name]))}")
    print("\nPER ZONE")
    for area in AREAS:
        for name in sorted(result["overall"]):
            print(f"  {area} {name:24s} {fmt(metrics(result['zone'].get((name, area), [])))}")
    print("\nPER DAY (MAE)")
    day_keys = sorted({day for (_, day) in result["day"]})
    for day in day_keys:
        cells = [f"{name.split(':')[1]}={metrics(result['day'][(name, day)])['mae']:.1f}"
                 for name in sorted(result["overall"]) if (name, day) in result["day"]]
        print(f"  {day}  " + "  ".join(cells))
    if args.latex:
        write_latex(result, args.latex, args.scenario)
        print(f"\nLaTeX table written to {args.latex}")


if __name__ == "__main__":
    main()
