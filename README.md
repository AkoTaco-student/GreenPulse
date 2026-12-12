# GreenPulse

GreenPulse is a student project exploring **Nordic electricity-market modelling**. It combines market data, flow-based constraints and linear optimization in a small desktop application.

![GreenPulse dashboard](images/kaldfront.png)


## What it does

- Retrieves day-ahead market data from ENTSO-E.
- Uses JAO flow-based domain data (CNECs, PTDFs and RAM) to represent cross-zonal network constraints.
- Compares two dispatch formulations: **Approach A** (single-period LP) and **Approach B** (multi-period LP).
- Displays model results and market data in a Qt/QML interface, with replay and forecast workflows.

## Tech stack

**Python · CVXPY · Qt/QML · C++ · ENTSO-E API · JAO data**

The project is an educational prototype, not a production trading system. Model outputs depend on input-data quality and simplified assumptions about generation costs, hydro and external markets.


# Greenpulse: Nordic Flow-Based Market Dispatch & Telemetry Engine (`NO1–NO5`)

> **Project Purpose:** An end-to-end Nordic power market analytics and optimization platform that pairs live/replayed physical grid telemetry (ENTSO-E, Statnett, JAO) with a 15-minute multi-period Flow-Based Market Coupling (FBMC) linear program built in CVXPY, rendered via a high-performance C++ video/UI pipeline.

---

## 1. Elevator Pitch (60-Second Opening)

*"Nordic electricity prices often diverge sharply between northern and southern Norway due to grid bottlenecks and hydro availability. I wanted to understand how closely a textbook mathematical dispatch model reproduces real market outcomes.* 

*I built **Greenpulse**, a platform that ingests real ENTSO-E day-ahead prices, Statnett physical flows, and JAO flow-based grid constraints across 15-minute Market Time Units (MTUs), and compares them against my own CVXPY optimization engines (**Approach A** and **Approach B**). To keep 24-hour replay scrubbing and live telemetry smooth without blocking the Python solver, I backed the visualization layer with a C++ rendering engine."*

---

## 2. Core Optimization Architecture (CVXPY / MOSEK / HiGHS)

I implemented two distinct linear programming (LP) formulations over **96 contiguous 15-minute MTUs** (`delta_t_h = 0.25`) covering a full Oslo delivery day (`Europe/Oslo` timezone-aware):

### Approach A: Independent Single-MTU LP (`A_INDEPENDENT_MTU_FLOW_BASED_LP`)
* **How it works:** Solves each 15-minute interval independently.
* **Role in the system:** Acts as a fast, resilient fallback (`A fallback` on the dashboard) when an interval is missing or a day-level horizon is incomplete.
* **Limitation:** Because intervals are decoupled, it cannot enforce inter-temporal ramping or daily reservoir energy limits.

### Approach B: Contiguous Multi-Period Flow-Based LP (`B_MULTI_PERIOD_FLOW_BASED_LP`)
* **How it works:** Solves all 96 MTUs simultaneously as a single coupled LP (`96 MTUs × 5 zones = 480 zonal price records`).
* **Objective Function:** Minimizes total system cost across the horizon:
  $$\min \sum_{t} \Delta t \left( \sum_{g} c_{g,t} P_{g,t} + \text{VoLL} \cdot P^{\text{shed}}_{t} + \sum_{z \in \text{boundary}} \pi^{\text{ext}}_{z,t} \cdot \text{NP}_{z,t} \right)$$
  * `c_{g,t}`: Generator marginal cost (including scenario hydro cost shifts).
  * `VoLL`: Value of Lost Load (`3,000 EUR/MWh` load-shedding penalty).
  * `π^{ext}_{z,t}`: Price-taking external boundary prices for neighboring markets (`NL`, `DE`, `DK1`, `SE1–SE3`, `FI`).

---

## 3. Advanced Nordic Market Mechanics Implemented

Instead of a simplified Net Transfer Capacity (NTC) pipe model, Approach B models modern European market coupling rules:

1. **JAO Flow-Based Market Coupling (PTDFs & RAM):**
   * Enforces $\text{PTDF}_t \cdot \text{NP}_t \le \text{RAM}_t$ across published Critical Network Elements and Contingencies (CNECs), filtering out non-significant, redundant, and monitoring-only rows.
   * Extracts **CNEC shadow prices** ($\mu / \Delta t$) to identify exact physical bottlenecks (e.g., `CT172_Tovåsen` binding at `1,784.23 EUR/MWh`).
2. **Synchronous Area & Virtual HVDC Zone Coupling:**
   * Enforces separate synchronous-area power balances and pairwise virtual-zone constraints for internal Nordic HVDC links (such as `NO2_SK` Skagerrak, `NO2_NK` NordLink, and `NO2_ND` NorNed).
3. **SDAC 15-Minute Interconnector Ramping:**
   * Couples adjacent 15-minute MTUs in Approach B to respect Single Day-Ahead Coupling (SDAC) ramping limits on virtual HVDC zones.
4. **Strict Forecast Vintage & Anti-Leakage Controls:**
   * Separates `FORECAST` mode (enforcing `forecast_origin_usable` checks so future data never leaks into backtests) from `REPLAY` mode (ex-post analysis).
   * Refuses to silently fall back to nameplate wind capacity if ENTSO-E `A69` availability or `A75` realized output is missing.

---

## 4. Deep-Dive Talking Point: Reservoir Hydro, Upper-Bound MWh Budgets & Model Calibration

When comparing `ENTSO-E Observed` prices against `Modelled Marginal Cost (CVXPY)`, two key behaviors emerge:

### A. Why `daily_hydro_energy_budget_mwh` is an Upper Bound (and Only Pushes Prices Up)
In Approach B, inter-temporal reservoir coupling is implemented as an optional daily energy cap per reservoir zone (`NO1–NO5`):
$$\Delta t \sum_{t=1}^{96} \sum_{g \in \text{Hydro}_z} P_{g,t} \le E^{\text{budget}}_z \quad (\text{MWh})$$

* **Economic Intuition (Opportunity Cost of Water):** Because hydro has near-zero physical fuel cost, its true bid price is its **water value** (the opportunity cost of saving water for future hours/weeks).
* **Dual Variable Interpretation:** In the LP, the dual variable on this `<=` constraint (`constraint_dual_eur_per_mwh`) is mathematically the **marginal water value** for that delivery day.
* **Directional Effect:** Because it is an upper bound (`<=`), it restricts how much cheap hydro can be dispatched:
  * If `daily_hydro_energy_budget_mwh` is `None` (unreported) or slack, the dual is `0`, and hydro bids at its static configured `marginal_cost_eur` from `assets.yaml`.
  * If the budget is tight (e.g., simulating a dry winter / `TØRRÅR`), the dual becomes strictly positive and **pushes nodal prices upward** to ration water across peak hours. An upper-bound MWh cap never lowers prices below the configured marginal cost floor.

### B. Explaining the `OBS - MODEL` Gap (`NO3` and `NO4`)
* **What happens in the run:** In `NO4`, the modelled price sits cleanly at `95.00 EUR/MWh` (the configured static hydro cost floor in `assets.yaml`). Meanwhile, `NO1`, `NO2`, `NO3`, and `NO5` clear around `239–243 EUR/MWh`.
* **Why `NO3` prices high in the model (`243.3 €` vs. `135.8 €` observed):** Without real-time NVE/Volue reservoir filling curves or localized water-value bids, the LP sees available PTDF/transmission headroom to export `NO3` power toward higher-priced southern/continental boundary zones (`~240 €`), pulling `NO3`'s marginal price up to match the south.
* **Next Step (The Internship Pitch):** Connecting historical/live reservoir filling data and dynamic water-value curves (or short-term hydro scheduling models like Volue's *SHOP*) would allow `NO3` and `NO4` to price dynamically without manual cost shifts.

---

## 5. Power System Physics & Grid Balancing Context

The dashboard bridges **market clearing** (day-ahead/15-min financial dispatch) with **physical grid operation**:

* **Nodal Flow Logic:** Power flows from low-price surplus hydro zones (`NO4` at `48.3 €`, `NO3` at `135.8 €`) toward high-price deficit zones (`NO1`, `NO2`, `NO5` at `220–232 €`). Large price spreads between adjacent zones directly visualize transmission congestion.
* **Frequency & Reserve Markets (`50.025 Hz`):**
  * Day-ahead schedules clear energy in 15-minute blocks, but physical frequency must be balanced second-by-second around `50.00 Hz`.
  * **Primary Control (FCR / Droop):** Automatic governor droop response ($\Delta P = -\frac{1}{R} \Delta f$) arrests frequency deviations within seconds when large HVDC interconnectors (`NO2_NK` at `-1,444 MW`) ramp or trip.
  * **Secondary & Tertiary Control (aFRR / mFRR):** Restore frequency back to `50.00 Hz` and relieve congested tie-lines. Reserve procurement directly competes with day-ahead energy for generator headroom (`headroom_mw` tracked per unit in the solver output).

---

## 6. Software Engineering & C++ Rendering Pipeline

* **Why C++ in the Background:** Market replay across 96 intervals with high-frequency grid telemetry, dynamic map overlays, and multi-series price curves can stutter in pure Python/browser loops. Offloading frame composition and video rendering to C++ ensures deterministic frame timing, low memory overhead, and smooth 60fps playback independent of Python/MOSEK solver execution.
* **Numerical & Solver Hygiene:**
  * Graceful solver fallback chain (`Requested -> MOSEK -> HiGHS`).
  * Post-solve verification checks power-balance residuals, JAO net-position residuals, CNEC violations, and ramping violations against strict tolerances (`0.01 MW`).
  * Explicitly flags dual non-uniqueness under LP degeneracy when reporting binding CNEC shadow prices.

---

## 7. Quick Interview Cheat Sheet (Questions to Expect)

1. **"How do you compute nodal prices in your LP?"**
   * *Answer:* They are the shadow prices (dual variables) on the zonal power-balance equality constraints (`demand - shed - local_gen + net_position == 0`), divided by `delta_t_h = 0.25` to convert from `EUR/MW per 15-min interval` to `EUR/MWh`.
2. **"Why did you build both Approach A and Approach B?"**
   * *Answer:* Approach B captures true inter-temporal physics—SDAC 15-minute ramping and daily hydro energy budgets—but requires a complete, contiguous, vintage-verified day. Approach A provides fault-tolerant interval-by-interval fallback if upstream ENTSO-E or JAO data has gaps.
3. **"What would you build next if you joined Volue?"**
   * *Answer:* Replace static `marginal_cost_eur` hydro assumptions with piecewise-linear water-value curves derived from reservoir state, and co-optimize FCR/aFRR reserve capacity alongside day-ahead energy dispatch.
