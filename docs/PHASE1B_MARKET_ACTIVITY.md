# Phase 1B — Market Activity & Confirmation (Spec v0)

> **Status:** Market Activity v0 (Inc 12) + Confirmation v0 (Inc 13) implemented  
> **Assumptions:** [PHASE1B_ASSUMPTIONS_AND_DEFINITIONS.md](./PHASE1B_ASSUMPTIONS_AND_DEFINITIONS.md)

---

## 1. Three layers

```text
Opportunity Engine (EOD)     → ranked #1, #2, #3
Market Activity Engine (AM)    → TRADE / NO TRADE today
Confirmation Engine (AM)       → which names confirm
Risk Engine                    → approve / reject size
Human                          → execute E*TRADE + journal
```

---

## 2. Market Activity Score (0–100)

### Weights (hypothesis — validate via learning)

| Component | Weight | Free-tier v0 |
|-----------|-------:|--------------|
| Market direction | 20% | SPY, QQQ, DIA vs open |
| Market volume | 15% | Snapshot proxy vs 20d avg |
| Market breadth | 15% | **n/a** — renormalize |
| Volatility | 10% | VIX level/change |
| Momentum | 15% | Index 5–20d from daily bars |
| Sector participation | 10% | Sector ETF RS vs SPY |
| VWAP/trend confirmation | 10% | **n/a** — open+time proxy |
| News/catalysts | 5% | Macro headline flag |

### Shadow components (v0.9.29)

Breadth and VWAP are computed and stored. They are not part of the gate score unless `MARKET_ACTIVITY_FULL_COMPONENTS` is on. That flag defaults off. Nominal weights and the bands below are unchanged.

### Bands → authorization

| Score | Label | Action |
|------:|-------|--------|
| ≥80 | Exceptional | Trade; multiple names if confirm |
| 70–79 | Above average | Trade; #1 primary (confirm ≥75) |
| 60–69 | Average | **TRADE** — Session CAUTION; #1 only (confirm ≥70) |
| 40–59 | Below average | **NO TRADE** |
| <40 | Negative | **NO TRADE**; exit if holding |

**Bull gate:** SPY 20-day return > 0 required for any TRADE band **in Preserve mode** (default).

**Produce mode (paper calibration):** setting `day_gate_mode=produce` allows entries when score **≥55**; bull gate is **not** required. Confirmation on #1 is still required by the trading-day panel. Switch on Account tab → Day gate.

**Intraday flip:** Two consecutive reads **below 55** → NO TRADE + exit alert if holding.

---

## 3. Candidate Confirmation Score (0–100)

Per ranked ticker at same timestamps as market activity.

| Component | Weight |
|-----------|-------:|
| Relative volume | 20% |
| Volume acceleration | 15% |
| Price momentum | 15% |
| Relative strength | 15% |
| VWAP | 10% |
| Breakout/technical | 10% |
| Sector confirmation | 5% |
| News/catalyst | 10% |

**Rule:** Confirmation never overrides NO TRADE day.

**Pass threshold:** ≥75 when day score ≥70; **≥70** when day score 60–69 (Average / CAUTION).

---

## 4. Intraday flip

Two consecutive refreshes **below 55** **or** single refresh in Negative → **NO TRADE** + **EXIT MARKET** if position open.

---

## 5. Modules (planned)

- `market_activity.py` (Inc 12)
- `confirmation.py` (Inc 13)
