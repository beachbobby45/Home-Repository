# Overnight universe funnel (design)

**Status:** ideas only — no production funnel required for the propose-on-open / $50-risk PR.  
**Goal link:** more quality setups ready by pre-open so paper can arm 2–3 trades/week when MA ≥ 50.

---

## Current state (~540)

- Active max-coverage preset is **S&P 500 ∪ datacenter_us** → about **539** names (`sp500_datacenter`).
- Morning prep screens / ranks that active watchlist and writes a rank snapshot.
- Paper propose then soft-scores a short top-N (today: top-3 with complete legs) once the session is live.
- Bottleneck on open MA days has often been **empty propose** (no arm-able candidate), not “too few names overnight.” A larger EOD pull helps only if overnight work produces a **morning-ready shortlist with levels**.

---

## Desired shape

```
larger EOD pull  →  overnight assess  →  morning shortlist  →  pre-open propose/arm
   (broad)            (cheap filters)      (top K w/ plan)      (paper worker)
```

| Stage | Intent | Rough size |
|---|---|---|
| **EOD pull** | Broad liquid US names beyond ~540 if needed (full S&P + thematic + optional mid-cap liquid band) | 500–1,500 |
| **Overnight assess** | Cheap offline filters: dollar-history fit, avg-range vs $ goal, liquidity, regime/MA context, basic stop/target geometry | tens–low hundreds kept |
| **Morning shortlist** | Ranked names with **entry / stop / target / suggested size** ready before ~07:15 ET prep | top 10–25, propose uses top 3 |
| **Pre-open arm** | `propose_armed_plan` / paper tick arms best soft-scored complete leg; MA gate still decides fill | 1 armed plan |

---

## Design ideas (not committed)

1. **Decouple “universe for metrics” from “universe for live propose.”**  
   Overnight can score a large list into a table/snapshot; live propose only needs the shortlist + quotes.

2. **Persist overnight cards with plan fields.**  
   Same shape morning prep already writes on ranks (`entry_price`, `stop_price`, `target_price`, `suggested_size`). Paper propose should be able to build legs from those fields when live tradability is CAUTION/UNKNOWN (related propose fix; map fields if still missing).

3. **Two-phase quotes.**  
   EOD/overnight uses daily bars + last close; morning prep refreshes live quotes only for the shortlist (keeps Yahoo/Finnhub load bounded).

4. **Soft, not hard, overnight cuts.**  
   Align with soft top-3 scorer: overnight ranks and annotates; do not hard-drop CAUTION-style “goal stretch” names from the morning candidate pool.

5. **Health check, not silent miss.**  
   Flag “MA allow + shortlist present + no armed plan by ~09:25” separately from true gate-blocked days (see propose-on-open diagnosis).

6. **Optional trivial hooks later (out of scope here):**  
   - CLI/script to dump overnight shortlist JSON next to rank snapshot  
   - `collect_propose_candidates` preferring overnight shortlist rows when present  
   - Ops line in `today_status_mac.sh`: shortlist count + armed plan present  

---

## What not to do in the first funnel cut

- Do not loosen the MA day gate.
- Do not require confirmation PASS before paper fill.
- Do not block paper propose on a perfect overnight run — live fallback to ranked + pullback legs must still work.
- Do not pull thousands of intraday bars overnight for every ticker.

---

## Success signal

On produce + MA-open days: morning shortlist has complete levels, paper arms a name before the fill deadline, and stop-risk sizing stays ≤ **$50** at **0.75%** stop — supporting the 2–3 quality trades/week target when the gate is open.
