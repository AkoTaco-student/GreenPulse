# GreenPulse

A flow-based dispatch model for the Norwegian day-ahead market (NO1–NO5), built as a student project to learn how zonal prices are formed.

![GreenPulse dashboard](images/dashboard.jpg)

GreenPulse forecasts 15-minute day-ahead prices for the five Norwegian bidding zones from public data. It solves a cost-minimising linear program constrained by the real Nordic flow-based grid domain from JAO, and reads zonal prices from the dual variables of the energy balance.

**Full write-up:** [model report (PDF)](report/GreenPulse_model_report.pdf): formulation, duality, water values, information vintage and backtest.

## What it does

- **Data:** JAO flow-based domain (PTDFs, RAM, CNECs) and ENTSO-E load, wind and price data, with resumable downloads and validation.
- **Optimisation (CVXPY):** Approach A solves each 15-minute MTU separately. Approach B solves the whole day jointly, with interconnector ramping limits and an optional daily hydro budget.
- **Water values:** hydro is priced from recent market prices as a supply ladder (quantiles of the past week's prices), instead of fixed costs.
- **No look-ahead:** every input in FORECAST mode is checked against its publication time before the forecast cutoff on D-1.
- **Dashboard (C++/Qt/QML):** observed vs. modelled prices per zone, flows on the map, scenarios and binding constraints.

## Results

Out-of-sample backtest, 1–10 December 2026, 4,800 zone-MTUs, EUR/MWh:

| Forecast | MAE | RMSE |
|---|---|---|
| Fixed water values | 120.8 | 145.2 |
| Market-implied water values | 30.5 | 55.7 |
| **Market-implied supply ladder** | **27.6** | **53.4** |
| Persistence (yesterday's price) | 34.4 | 71.0 |
| 7-day median | 29.7 | 58.9 |

Market-based water values cut the squared error by over 80 % compared with fixed costs. The model is on par with simple statistical baselines, but not clearly better than them over ten days. It reproduces the price level well, but less of the variation within the day.

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env          # add your ENTSO-E API token
uvicorn services.api.main:app --port 8000
python scripts/backtest.py --start 2026-12-01 --end 2026-12-10 --submit
```

The dashboard is in `core/cpp` and needs Qt 6 and FFmpeg (`cmake -S core/cpp -B core/cpp/build && cmake --build core/cpp/build`).

## Structure

```
models/dispatch   LP formulations (A and B) and constraints
models/grid       JAO flow-based domain download and normalisation
models/hydro      market-implied water values and supply ladder
models/validation forecast vintage checks and observed prices
services/api      FastAPI backend, data collection and forecast jobs
scripts           backtest
core/cpp          Qt/QML dashboard
```

## Limitations

This is an educational prototype, not a trading tool. It uses a stylised generation stack, no bids, and a simple hydro representation. Ten days is a short test period.

Akos Nagy · NTNU / EPFL
