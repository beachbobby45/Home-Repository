---
name: market-activity
description: Phase 1B Market Activity Engine — 0–100 day score, TRADE/NO TRADE/EXCEPTIONAL bands, bull gate. Planned Inc 12. Do not implement until PHASE1B spec approved.
---

# Market Activity Engine (Phase 1B — Planned)

## Status

**Implemented (Inc 12).** Baseline scoring v0 with bull gate and flip detection.

Paper `DAY_GATE_MODE=context_only` (v0.9.42) keeps the score and bands, and uses them as a ±6 point confirmation adjustment instead of a hard veto. `preserve`, `produce`, and `hard_veto` still hard-block. Extreme panic (score < 25 or SPY intraday ≤ -2.5%) still pauses new longs. Opening Drive still requires MA ≥ 45.

## When to use

- Implementing day-level authorization (is today worth trading?)
- Pre-open, 9:30, 9:45 ET score passes
- Red **DO NOT TRADE TODAY** banner input
- Intraday degradation / flip detection

## Will own (future)

- `src/investment_agent/market_activity.py` (new)
- Snapshot readers from quote_snapshots table
- Tests: `tests/test_market_activity.py`

## Do not touch without coordination

- `regime.py` — may wrap or extend, not duplicate blindly
- Opportunity score — different layer (**opportunity-engine**)

## Business rules (approved direction)

| Band | Score | New entries |
|------|-------|-------------|
| Exceptional | 80+ | Yes; #1–#3 if confirm |
| Above average | 70–79 | Yes; #1 primary (confirm ≥75) |
| Average | 60–69 | **TRADE** — Session CAUTION; #1 only (confirm ≥70) |
| Below average | 40–59 | **NO TRADE** |
| Negative | <40 | **NO TRADE** |
| Not bull | SPY 20d ≤ 0 | **NO TRADE** |

**Flip exit:** two consecutive reads below **55**.

## Weight table v0 (renormalize when n/a)

| Component | Weight | Free tier |
|-----------|-------:|-----------|
| Market direction | 20% | SPY/QQQ/DIA |
| Market volume | 15% | snapshot proxy |
| Market breadth | 15% | R1000 quotes + daily bars; out of the gate unless `MARKET_ACTIVITY_FULL_COMPONENTS` is on |
| Volatility | 10% | VIX |
| Momentum | 15% | daily bars |
| Sector participation | 10% | sector ETF RS |
| VWAP/trend | 10% | SPY/QQQ 5-minute bars; out of the gate unless `MARKET_ACTIVITY_FULL_COMPONENTS` is on |
| News/catalysts | 5% | macro flag |

The flag defaults off. With it off, the gate score is the original six components. Breadth and VWAP are still computed, stored, and shown. Thresholds are unchanged.

## Evaluation schedule (ET)

1. Pre-open — preliminary
2. 9:30 — open match/improve
3. 9:45 — authoritative day type
4. Each refresh — detect flip → exit alert if holding

## Tests (when implemented)

```bash
python3 -m pytest tests/test_market_activity.py -q
```

## Related docs (to be added Inc 9)

- `docs/PHASE1B_MARKET_ACTIVITY.md` (draft pending)

## Dependencies

- Inc 11 quote snapshots (**eod-ingest-screener** / **intraday-trading-day**)
- Inc 14 dashboard banner (**dashboard-ux**)
