"""Collect market-implied water values and NVE reservoir filling for one delivery day.

Both are collected once per delivery day, stored in the input snapshot, and
never block an MTU: a zone without enough price history keeps the
``assets.yaml`` water value, and missing NVE data only removes the context line.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from models.hydro.water_values import (
    AREAS,
    DEFAULT_WINDOW_DAYS,
    WATER_VALUE_METHODS,
    market_implied_water_values,
    reservoir_context,
)
from services.api.http_client import env_float, read_url
from services.api.market_data import _query_area
from services.api.market_inputs import _available_at_timestamp

NVE_BASE_URL = os.getenv(
    "GREENPULSE_NVE_MAGASIN_URL", "https://biapi.nve.no/magasinstatistikk/api/Magasinstatistikk"
)
NVE_TIMEOUT_SECONDS = env_float("GREENPULSE_NVE_TIMEOUT_SECONDS", 30.0)
_NVE_CACHE_TTL_SECONDS = 6 * 3600.0
_NVE_CACHE: dict[str, tuple[float, Any]] = {}
_NVE_LOCK = threading.Lock()
_ROOT = Path(__file__).resolve().parents[2]
# Day-ahead prices of a past delivery day do not change once published, so the
# water-value window is cached on disk: a new run normally needs 5 requests
# (yesterday's prices) instead of 35.
_A44_DISK_CACHE = _ROOT / "data" / "processed" / "a44_cache"
_EXPECTED_MTUS = {92, 96, 100}


def _cached_query_area(area: str, day: date, token: str) -> list[dict[str, Any]]:
    path = _A44_DISK_CACHE / f"{area}_{day.isoformat()}.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    records = _query_area(area, day, token)
    complete = len(records) in _EXPECTED_MTUS and all(r.get("resolution_minutes") == 15 for r in records)
    if complete and day < datetime.now(timezone.utc).date():
        try:
            _A44_DISK_CACHE.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(records), encoding="utf-8")
            os.replace(temporary, path)
        except OSError:
            pass
    return records


def _parameters() -> dict[str, Any]:
    with (_ROOT / "config" / "assets.yaml").open("r", encoding="utf-8") as source:
        return yaml.safe_load(source).get("parameters", {}) or {}


def configured_water_value_method() -> str:
    """Environment variable first, then assets.yaml, then the market-implied default."""
    method = (
        os.getenv("GREENPULSE_WATER_VALUE_METHOD")
        or str(_parameters().get("water_value_method", "market_implied"))
    ).strip().lower()
    if method not in WATER_VALUE_METHODS:
        raise ValueError(f"water_value_method must be one of {WATER_VALUE_METHODS}, got {method!r}.")
    return method


def _nve_json(endpoint: str) -> Any:
    now = time.monotonic()
    with _NVE_LOCK:
        cached = _NVE_CACHE.get(endpoint)
        if cached and cached[0] > now:
            return cached[1]
    request = urllib.request.Request(
        f"{NVE_BASE_URL}/{endpoint}",
        headers={"Accept": "application/json", "User-Agent": "greenpulse/1.3 (NVE magasinstatistikk)"},
    )
    body = read_url(request, timeout_seconds=NVE_TIMEOUT_SECONDS, retries=2, source_label=f"NVE {endpoint}")
    payload = json.loads(body.decode("utf-8"))
    with _NVE_LOCK:
        _NVE_CACHE[endpoint] = (time.monotonic() + _NVE_CACHE_TTL_SECONDS, payload)
    return payload


def _collect_window_prices(
    delivery_day: date, origin: datetime, window_days: int
) -> tuple[dict[date, dict[str, list[float]]], dict[str, Any], dict[str, str]]:
    token = os.environ.get("ENTSOE_API_TOKEN", "").strip()
    days = [delivery_day - timedelta(days=k) for k in range(1, window_days + 1)]
    jobs = {(day, area): None for day in days for area in AREAS}
    errors: dict[str, str] = {}
    # Few workers: ENTSO-E's gateway answers HTTP 599 when bursts get large.
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="greenpulse-water-value") as pool:
        futures = {key: pool.submit(_cached_query_area, key[1], key[0], token) for key in jobs}
        for key, future in futures.items():
            try:
                jobs[key] = future.result()
            except Exception as error:  # one missing day must not block the rest
                errors[f"{key[1]}:{key[0].isoformat()}"] = f"{type(error).__name__}: {error}"[:200]

    prices: dict[date, dict[str, list[float]]] = {}
    availability: dict[str, Any] = {}
    for (day, area), records in jobs.items():
        if not records:
            continue
        flags = [
            _available_at_timestamp(record, origin, delivery_day=day, document_type="A44")
            for record in records
        ]
        available = all(flag is True for flag, _ in flags)
        availability[f"{area}:{day.isoformat()}"] = {
            "available_at_forecast_origin": available,
            "availability_basis": sorted({basis for _, basis in flags}),
        }
        if available:
            prices.setdefault(day, {})[area] = [float(r["price_eur_mwh"]) for r in records]
    return prices, availability, errors


def collect_hydro_inputs(delivery_day: date, origin: datetime) -> dict[str, Any]:
    """Market-implied water values (enter the LP) and reservoir context (display only)."""
    if origin.tzinfo is None:
        raise ValueError("origin must be timezone-aware")
    origin = origin.astimezone(timezone.utc)
    params = _parameters()
    window_days = int(params.get("water_value_window_days", DEFAULT_WINDOW_DAYS))
    q = float(params.get("water_value_quantile", 0.5))
    started = time.perf_counter()

    prices, availability, price_errors = _collect_window_prices(delivery_day, origin, window_days)
    water_values = market_implied_water_values(prices, delivery_day, window_days=window_days, q=q)
    latest_day = max(prices) if prices else None

    try:
        weekly = _nve_json("HentOffentligData")
        medians = _nve_json("HentOffentligDataMinMaxMedian")
        reservoir = reservoir_context(weekly, medians, origin)
        reservoir_error = None
    except Exception as error:
        reservoir = {area: {"status": "UNAVAILABLE"} for area in AREAS}
        reservoir_error = f"{type(error).__name__}: {error}"[:300]

    return {
        "water_values": water_values,
        "window": {
            "days": window_days,
            "quantile": q,
            "latest_day_used": latest_day.isoformat() if latest_day else None,
            "all_window_records_available_at_origin": all(
                item["available_at_forecast_origin"] for item in availability.values()
            ) if availability else False,
        },
        "price_availability": availability,
        "price_errors": price_errors,
        "reservoir": reservoir,
        "reservoir_error": reservoir_error,
        "collected_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "collection_seconds": round(time.perf_counter() - started, 3),
    }


def window_prices(area: str, days: list[str]) -> list[float]:
    """All MTU prices of ``area`` for the given (already vintage-checked) days.

    Served from the on-disk A44 cache written during collection, so applying
    the ladder to an existing snapshot needs no new download in practice.
    """
    token = os.environ.get("ENTSOE_API_TOKEN", "").strip()
    prices: list[float] = []
    for day in days:
        records = _cached_query_area(area, date.fromisoformat(day), token)
        prices.extend(float(r["price_eur_mwh"]) for r in records if r.get("price_eur_mwh") is not None)
    return prices
