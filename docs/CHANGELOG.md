# Changelog

Releases are also stamped in `src/investment_agent/version.py`. This file starts at 0.9.16; earlier notes live in the decision docs (`docs/DEC_PAPER_15K_SCALE.md` and the phase specs).

## 0.9.46 — E4 session freeze

- After 16:00 ET, a finalized `e4_trend_shadow` session stays frozen. Evening paper-worker ticks for that `session_date_et` return the stored summary and do not `DELETE` that day's `e4_shadow_trades` or rewrite `paper_fills` / `paper_balances`. A later nightly Top-5 rotation therefore cannot wipe a completed E4 day. `force=True` still recomputes when a manual backfill or test asks for it.
- The first E4 run for a `session_date_et` locks that day's Top-5 in `e4_session_universes`. Later ticks for the same date reuse the locked list even if `rolling_watchlist` or the mutable E4 universe setting changes.

The profit target stays 1.50%, the stop stays 0.75%, the stop-risk cap stays $50, minimum reward-to-risk stays 1.5, max positions stay 2, and the 2% / 5% / 10% drawdown limits, PDT guard, and kill switch are unchanged. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. E4 keeps its own 1.00% / 1.50% geometry and the same $50 stop-risk cap.

## 0.9.45 — Review scoreboard

- The Review tab opens with a three-card scoreboard for Gate Approved (`gate_approved`), All Signals (`all_signals`), and Green Breather (`e4_trend_shadow`). Each card shows the current dollar balance from the $15,000 start, net P&L, fills toward the 50-fill go-live bar, win rate, and worst drawdown. A book with no fills shows `—` for win rate and drawdown. Green Breather with no fills yet still renders at $15,000.
- The Ops tab shows a Skipped falling knife pill when the latest paper session skipped a bar that opened at or below the limit buy. The hover text and the line under the pill say the pullback-from-above guard protected the $50 stop-risk cap by skipping that fill. Honest sim results now carry `skipped_falling_knife` for that display. Fill prices, scenarios, and whether a bar fills are unchanged.

The profit target stays 1.50%, the stop stays 0.75%, the stop-risk cap stays $50, minimum reward-to-risk stays 1.5, max positions stay 2, and the 2% / 5% / 10% drawdown limits, PDT guard, and kill switch are unchanged. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. E4 keeps its own 1.00% / 1.50% geometry and the same $50 stop-risk cap.

## 0.9.44 — MTF screener and E4 shadow

- The overnight rank can now be checked on five timeframes at once: 5-minute (at least 4 of the last 5 sessions), 1-hour (at least 7 of the last 10), 1-day (at least 70% of the last 14), 1-month (at least 65% of the last 21, and the window range is at least 3%), and 3-month (at least 60% of the last 63, and the window range is at least 3%). A session swing is `(high - low) / low * 100`. The Stage 0 upper cap stays 5.0% on the 20-day average daily range, so a 6%–10% name does not outrank the 3%–5% band. The composite score is 45% consistency, 30% Stage 0 liquidity and price quality, and 25% rolling counterfactual edge. A name with no edge history scores a neutral 50 on that piece.
- `SCREENER_MODE` defaults to `mtf_shadow`. The 14-day screener and the morning paper book stay on the existing shortlist. `mtf_primary` is the explicit cutover and is not the default. The shadow split keeps a Deep 10 and a Light 20, and Bob's Special Watch stays pinned.
- The rolling watchlist records `active_top10`, near-misses at ranks 11–35, the candidate pool, pinned Special Watch names, and retired names. A promotion or retirement is a `pending` suggestion after 3 qualifying or failing sessions and a 10–15 session path-order comparison. Approve and Dismiss are the only way the approved Top-10 changes.
- After the close, the counterfactual engine replays the active names and the 25 near-misses on 1-minute bars when those bars exist, and otherwise on 5-minute bars. A fill still has to happen by 12:30 ET, from a bar that opens above the limit. A bar that touches the stop and the target is a stop. Those rows stay in `near_miss_counterfactuals` and do not move the gate or all-signals books.
- `e4_trend_shadow` is a third paper book. Its universe is the top 5 names from the capped screener. From 10:00 to 12:30 ET it buys the next 5-minute open after a stock is green on the day, above a rising session VWAP, has printed one or two red 5-minute pullback bars, and then prints a green bar that closes above the prior red bar's high. The stop is 1.00% and the target is 1.50%. Whole shares are `min(int(notional / entry), int(50 / (entry - stop)))`. It allows 2 trades a day and 2 open positions, starts at $15,000, and flattens at 15:55 ET. Slippage is 1.5 bps per side. The Ops and Review tabs show its fills, win rate, profit factor, drawdown, and principal curve next to the other two books.
- Blind intraday promotion of ranks 3 and 4, and Case C chasing, are not in this release.

The gate and all-signals books are unchanged: profit target 1.50%, stop 0.75%, stop-risk cap $50, minimum reward-to-risk 1.5, max positions 2, and the 2% / 5% / 10% drawdown limits, PDT guard, and kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. E4 uses its own 1.00% / 1.50% geometry and the same $50 stop-risk cap.

## 0.9.43 — Pullback from above

- Honest paper fills (`simulate_round_trip_5m`, the paper worker, and the walk-forward replay) were buying a falling knife. A limit buy filled whenever a 5-minute bar's low reached the limit. After a crash between 09:30 and 10:00 ET, the 10:00 bar opened already below the buy and the stop, so `low <= buy` was automatic. The fill then gap-stopped at that open, about -$190 to -$260 on a size that was supposed to risk at most $50.
- A honest limit buy now fills only when the bar opens strictly above the limit and then reaches it. Touch mode is still `low <= limit`. Trade-through is still `low < limit`. A bar that opens at or below the limit is skipped, in the standard 10:00–12:30 ET window and in Opening Drive (09:35–09:46 ET). If price later trades back above the limit, a bar that opens above it and pulls back through it by 12:30 ET can still fill. 1-minute bars use the same open-above check. A 5-minute bar that itself opens above the limit and then trades through the stop still fills, and that stop is the planned stop.
- `rules="legacy"` does not use this guard, so rescore can still show the old booking. Legacy still has no entry window, no slippage, and the old same-bar target win.

The profit target stays 1.50%, the stop stays 0.75%, the stop-risk cap stays $50, minimum reward-to-risk stays 1.5, max positions stay 2, and the 2% / 5% / 10% drawdown limits, PDT guard, and kill switch are unchanged. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. Slippage stays 1.5 bps per side.

## 0.9.42 — Market activity context

- Paper mode's day gate now defaults to `DAY_GATE_MODE=context_only`. Market Activity is a bounded tape adjustment, `clamp(((score - 50) / 50) * 6, -6, 6)`, added to the confirmation score. One confirmation threshold applies after that adjustment: 72. A name that clears confirmation and tradability is not hard-blocked because the tape is soft.
- The extreme-panic floor still pauses new longs when the score is below 25 or SPY's intraday change is at or below -2.5%. Opening Drive (09:35–09:46 ET) still requires a score of at least 45, and no panic pause. From 10:00–14:30 ET the context-only rule is the one that runs.
- `preserve` (score ≥ 60 and SPY 20-day return above 0), `produce` (score ≥ 50), and `hard_veto` (the same strict veto as preserve) still hard-block. `allow_trade` and `preserve_allow_trade` stay on the evaluation so shadow compare and attribution keep their columns. In context-only, `allow_trade` is the legacy produce pass/block.
- Set the mode with the `DAY_GATE_MODE` environment variable or the stored day-gate setting. The environment value wins. Live mode with nothing set stays on produce. Ops Today keeps the live score, band, and SPY/DIA/QQQ moves, and shows a CONTEXT ONLY or PANIC PAUSE badge next to Legacy Produce. The Review tab splits filled paper trades at MA 50 (count, win rate, net P&L, expectancy).

The profit target stays 1.50%, the stop stays 0.75%, the stop-risk cap stays $50, minimum reward-to-risk stays 1.5, max positions stay 2, and the 2% / 5% / 10% drawdown limits, PDT guard, and kill switch are unchanged. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1.

## 0.9.41 — 5-minute index quotes

- After 0.9.40, today's Market Activity read uses same-day `quotes` for SPY, DIA, and QQQ when they are strictly newer than the morning `plus_15m` snapshot. Those rows were still written only by hourly `trade_refresh` (`scripts/run_refresh_live.py`) after 10:00 ET, so the paper worker and the dashboard could lag the indexes by up to an hour.
- `com.investment-agent.paper-worker` already loops every 60 seconds. During regular NYSE hours (09:30–16:00 ET on a trading day, including the holiday calendar `is_trading_day` uses) that loop now pulls Finnhub quotes for `REGIME_SYMBOLS` (`SPY`, `DIA`, `QQQ`) at most once every 5 minutes, before the tick's Market Activity evaluation. The spacing is `--index-quote-interval` (default 300) or `INDEX_QUOTE_REFRESH_SEC`. The plist does not change. Restart the worker after updating so the running process picks this up: `launchctl kickstart -k "gui/$(id -u)/com.investment-agent.paper-worker"`.
- Each stored row has `price`, `open`, `high`, `low`, `prev_close`, and a UTC `captured_at`, the same shape `refresh_live_quotes` writes and `_resolve_index_quotes` reads. When all three symbols store, the tick also records one `market_activity_evaluations` row. `/api/trading-day/market-activity` and the Trade tab recompute the live score from `quotes` (`persist=False`). The Today panel and `recent_evaluations` read the stored row, so that history stays on the same 5-minute cadence. The flip rule is still two consecutive recorded reads below 45; those reads now arrive with this refresh instead of only the hourly job. A missing `FINNHUB_API_KEY`, a Finnhub timeout, rate limit, or other quote error, or `database is locked` is one log line. The key is not printed. The paper tick still runs.
- Outside 09:30–16:00 ET, on weekends, and on NYSE holidays the refresh does not call Finnhub.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. `QUOTE_MAX_AGE` stays 15 minutes.

## 0.9.40 — Live index quotes

- On 2026-12-17, Market Activity index direction updated from 09:32 ET through the 09:46 ET `plus_15m` snapshot (`SPY +0.765%`, `DIA +0.427%`, `QQQ +1.019%`, score 48). From 10:01 ET through 14:27 ET every evaluation, and the live `/api/trading-day/market-activity` read, returned those same three percents. Hourly `trade_refresh` (`run_refresh_live.py`) was writing newer Finnhub rows into `quotes`, and the indexes had moved higher. The dashboard and `paper_worker` both call `evaluate_market_activity`, so the paper worker kept the frozen 48 through the 12:30 ET deadline.
- `_resolve_index_quotes` returned the first complete `quote_snapshots` slot (`plus_15m` after 09:45 ET) and never read `quotes` again that day. On today's NYSE session it now uses the latest same-day `quotes` rows for SPY, DIA, and QQQ when every symbol is strictly newer than that snapshot. Timestamps are parsed to Eastern Time before the comparison, so a UTC `+00:00` or `Z` string and an Eastern offset string for the same instant compare as the same moment. A string max is not used: `2026-12-17T14:46:00+00:00` (09:46 ET) sorts after `2026-12-17T10:30:00-05:00` (10:30 ET). A quote whose UTC date is today but whose Eastern date is yesterday is not a same-day print. Missing, incomplete, older, or prior-day quotes fall back to `quote_snapshots`. A past session, a weekend, and an NYSE holiday still read `quote_snapshots` first, including the previous quotes-table fallback when that day has no complete snapshot.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. `QUOTE_MAX_AGE` stays 15 minutes.

## 0.9.39 — Completed-day volume

- On 2026-12-17 at 10:06 AM ET, SPY was +0.77%, DIA +0.43%, and QQQ +1.02% (market direction 68.4), but Market Activity volume scored 16.6. Morning ingest at 6:30 AM PT (9:30 AM ET) writes yfinance's current daily bar into `ohlcv_daily` once. Live quote refresh does not update that volume, and the row has no timestamp. The next write is the 4:30 PM PT after-close job. `score_market_volume` divided that partial morning bar by the prior 20 full sessions, and the volume weight pulled the gate from about 48 down to 40.
- Before 16:00 ET on today's NYSE session, a SPY daily bar dated on that session is left out. Volume is the last completed session divided by the 20 completed sessions before it. At or after 16:00 ET, on a weekend or NYSE holiday, and on any session before today's calendar date, the bar for that session is scored as a full day. Elapsed-minute scaling is not used, because the stored volume is one morning snapshot rather than a live intraday total.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. `QUOTE_MAX_AGE` stays 15 minutes.

## 0.9.38 — Quiet snapshot load

- On 2026-12-14 and 2026-12-15, `paper-worker.err.log` recorded `account snapshot load failed (OperationalError)` with no timestamp and no exception text. Those ticks were the same ones that logged `paper-worker: DB busy (ingest?), skipping this tick`, during morning ingest and the 4:30–4:55 PM PT after-close window. `account_snapshot.json` loaded cleanly once ingest finished. The worker still wrote that unchanged snapshot into SQLite every 60 seconds.
- A snapshot load that hits SQLite `database is locked` or `database is busy` is now a quiet retry. It does not write a stderr line. The worker skips that tick with the existing `paper-worker: DB busy (ingest?), skipping this tick` line and tries again on the next loop. Any other snapshot or pull failure is logged with a UTC timestamp and a sanitized message. Tokens and secrets are redacted. A digit run longer than 4 is kept as its last 4 only.
- The loop still fast-forwards the ia-results clone every tick, so a new commit shows up immediately. After a successful load, the same HEAD and the same snapshot bytes are not written into SQLite again. The first load after the process starts still runs. A changed snapshot file loads on that tick even when HEAD has not moved.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. `QUOTE_MAX_AGE` stays 15 minutes.

## 0.9.37 — Unique ranked tickers

- On 2026-12-15 at 9:36 ET the shadow top-3 stored PPC, JBS, JBS. `ticker_metrics` had one JBS row for each `computed_at`, so this was not two metric rows at the same time. `build_ranked_candidates` appended every period row, and the live-card pass never recorded the ticker it had just added, so a second card — or the same symbol with different case or spaces — became a second ranked row. `resolve_actionable_picks` then gave each of those rows its own `prep_rank`. `candidates_from_selection` only dropped a repeated rank number, so rank 2 and rank 3 could both be JBS.
- Ranked candidates, actionable picks, and the shadow top-3 now keep one row per ticker. The symbol is stripped and uppercased. The higher-ranked copy is the one that stays. A name the period pass already took, including one the rank gate excluded, is not added again from the live cards. When a duplicate ticker is removed from the shadow list, the remaining names are rewritten to ranks 1..N.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. `QUOTE_MAX_AGE` stays 15 minutes.

## 0.9.36 — Close stuck paper rows

- A paper tick only rewrote shadow ranks that were still in that tick's selection, and it only opened the session date it was called with. A rank that a later re-propose dropped (2026-12-14 SPXC and ZBRA, 2026-12-15 JBS) stayed `in_progress` with `filled=0` after the 12:30 ET entry deadline and on later days. `all_signals` proposes without saving an armed plan, so when the re-propose came back empty the worker kept the open row (2026-12-14 DXCM, 2026-12-15 PPC) instead of finishing it. `gate_approved` had already closed those days as `skipped_gate`. None of these rows had filled, and cash was unchanged; they simply never closed.
- After the live tick — and also when the day is closed or the kill switch is on — the worker now closes leftover unfilled `in_progress` and `waiting_signal` rows in `paper_shadow_ranks` and `paper_session_logs`. That includes the tick's own session after 12:30 ET, and every earlier session, the next time the worker runs. When the row still has its entry, target, and stop and 5-minute bars are available, the close-out re-simulates with the honest fill rules and keeps a no-fill result (`no_fill_by_1130`, or `no_fill_opening_drive` for that entry). When the bars or the stored levels are missing, or a re-sim would have booked a new fill, the row is marked `complete` / `no_fill_by_1130` and no trade is booked. New `in_progress` session rows store the limit buy, target, and stop so a later close-out can re-simulate them.
- Rows with `filled` not zero are left as they are, including an open fill that is still `in_progress`. Settled cash, unsettled cash, equity, and `paper_fills` are not moved. The close-out does not place an order.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. `QUOTE_MAX_AGE` stays 15 minutes.

## 0.9.35 — Nightly overnight funnel

- The Russell 1000 overnight funnel wrote `data/overnight_shortlist.json` and the `overnight_shortlist_latest` setting only when someone ran `scripts/run_end_of_day_mac.sh` or `scripts/run_overnight_funnel_mac.sh`. No LaunchAgent called it, so the handoff could sit for days (the last one was Dec 6). The 4:30 PM after-close job (`scripts/run_ingest_scheduled_mac.sh afterclose`) now runs `scripts/run_overnight_funnel.py --universe r1000` after the 14-day screener and before the daily close. It uses the project interpreter (`$PY`) and `PYTHONNOUSERSITE=1`. A funnel failure is written as ERROR to `~/Library/Logs/investment-agent/ingest.log` and does not skip the daily close. The plist is unchanged: `com.investment-agent.ingest.afterclose` already execs that script, so the next 4:30 PM run picks this up after a pull.
- Morning prep rebuilt the handoff only when `load_overnight_handoff()` returned nothing. A handoff older than 36 hours is marked `stale=True` and was still copied into the morning working set. `morning_assessment_tickers` now rebuilds when `refresh_if_missing` is on and the handoff is missing or stale. Special Watch is still always unioned in. If the rebuild raises, morning prep logs a warning and continues with the handoff it already had.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. `QUOTE_MAX_AGE` stays 15 minutes.

## 0.9.34 — 15-minute quotes

- Quotes on the Mac were refreshed only when the intraday rhythm LaunchAgents ran. Between the hourly `trade_refresh` jobs the Today header said "Quotes are N minutes old" (`QUOTE_MAX_AGE` is still 15 minutes). A new quote-only job, `com.investment-agent.quotes15m`, runs Monday–Friday every 15 minutes from 9:30 through 16:00 ET (6:30–13:00 PT with `--pacific`). It fetches Finnhub quotes for the same small set the hourly refresh already quotes — SPY and the other regime indices, today's stored top picks, open paper and journal positions, and the open queue — and writes them with the existing `insert_quote` path. It does not rescore, and it does not change the intraday plists.
- Outside regular market hours (before 9:30 ET, at or after 16:00 ET, weekends, and NYSE holidays) the job exits immediately. If the database is locked it waits 5 seconds, logs one line, and exits 0. Each run is capped at 24 symbols and spaces Finnhub calls 1.05 seconds apart, under the free-tier limit of 60 calls per minute.
- Install on a Pacific Mac with `./scripts/install_quote_refresh_mac.sh --pacific`. Logs: `~/Library/Logs/investment-agent/quotes15m.out.log` and `quotes15m.err.log`. Ops health lists the agent as informational. Health stays OK when it is not installed.
- The paper worker tick line is flushed on every tick. Under launchd, `paper-worker.out.log` was block-buffered and looked frozen for hours. Restart the worker after updating so it picks up the flush: `launchctl kickstart -k "gui/$(id -u)/com.investment-agent.paper-worker"`.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1. `QUOTE_MAX_AGE` stays 15 minutes.

## 0.9.33 — After-close project Python

- The 4:30 PM LaunchAgent (`scripts/run_ingest_scheduled_mac.sh afterclose`) called bare `python3` for the 14-day screener and the daily close. Under launchd that is macOS `/usr/bin/python3` (3.8.2 on Bob's Mac), which crashed with `ModuleNotFoundError: No module named 'zoneinfo'`. Ingest already used the project interpreter from `scripts/_resolve_python_env.sh`. The screener and daily close now use that same interpreter. Each step's non-zero exit is written to `~/Library/Logs/investment-agent/ingest.log`. A screener failure does not skip the daily close.
- The other LaunchAgent jobs were already on the project interpreter: morning ingest, intraday rhythm, morning health, and the paper-worker, execution-worker, and dashboard plists (`${PYTHON}` from `scripts/resolve_python.sh`). No bare `python3` there.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. `EXECUTION_LIVE` stays 0. The dashboard still binds to 127.0.0.1.

## 0.9.32 — Weekday ingest schedule

- Morning ingest (`com.investment-agent.ingest`, 6:30 AM) and after-close ingest (`com.investment-agent.ingest.afterclose`, 4:30 PM) now run Monday–Friday only. Each `StartCalendarInterval` is an array of five dicts, launchd Weekday 1–5, at the same hour and minute. A Saturday or Sunday no longer starts ingest, so a weekend run does not pause the dashboard.
- Labels, log paths, the `morning` / `afterclose` arguments, and Mac-local 6:30 / 16:30 times are unchanged. The ingest runner still has no market-holiday check.
- Reinstall on the Mac with `./scripts/install_ingest_schedule_mac.sh`.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. The six existing Market Activity weights are unchanged. Breadth and VWAP stay in shadow unless `MARKET_ACTIVITY_FULL_COMPONENTS` is on. The dashboard still binds to 127.0.0.1. `EXECUTION_LIVE` stays 0.

## 0.9.31 — Paper worker quiet DB lock

- The paper worker waits 10 seconds when SQLite is busy (`timeout=` and `PRAGMA busy_timeout`). The shared connection helper still waits 60 seconds for the dashboard and ingest.
- If the database is still locked, the 60-second loop logs one line — `paper-worker: DB busy (ingest?), skipping this tick` — and does not print a traceback. Scheduled ingest pauses the dashboard but not this worker, so those two jobs were colliding. Any other error still ends the process with a traceback, as before.
- A skipped tick rolls back. No partial paper write is kept. The next tick runs the same cycle again. The 12:30 ET fill deadline and the 15:55 ET flatten are decided inside that cycle from the clock and the bars, so a skipped tick does not drop them.
- `EXECUTION_LIVE` stays 0. No strategy, threshold, gate, risk rule, or execution mode change.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. The six existing Market Activity weights are unchanged. Breadth and VWAP stay in shadow unless `MARKET_ACTIVITY_FULL_COMPONENTS` is on. The dashboard still binds to 127.0.0.1.

## 0.9.30 — Robinhood account mirror

- The Account tab shows a read-only Robinhood mirror beside the paper ledger: account picker (agentic account first, default individual account read-only), portfolio value and value-history chart, settled and unsettled cash, buying power (display only), positions, and order history. The header reads "Robinhood as of" an Eastern Time. A STALE warning appears when that time is older than 10 minutes during market hours, or 2 hours otherwise. Until the first file arrives, the panel says "Awaiting first Robinhood snapshot".
- Stock Bot writes `account_snapshot.json` in the private `beachbobby45/ia-results` repo. The paper worker's existing 60-second loop runs `scripts/pull_ia_results.sh` (`git pull --ff-only`, or clone with the Mac's existing git credentials) and loads the file. A missing repo is a warning. No new token, and no order placement. `EXECUTION_LIVE` stays 0.
- The snapshot contract is `docs/ACCOUNT_SNAPSHOT_SCHEMA.md`. Account numbers longer than 4 digits are refused. The example fixture is labeled example data.
- The execution design keeps the sell-OCO exit approved on 2026-12-13: one `place_advanced_order` after a buy fill, and the stop-market plus app-managed target only if that OCO is rejected.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. The six existing Market Activity weights are unchanged. Breadth and VWAP stay in shadow unless `MARKET_ACTIVITY_FULL_COMPONENTS` is on. The dashboard still binds to 127.0.0.1.

## 0.9.29 — Breadth and VWAP in shadow

- Market breadth is scored from the Russell 1000 universe already on disk: the share of names up versus the previous close, the share above the 20-day and 50-day averages, and new 20-day highs versus lows. It needs a fresh quote for at least 60% of the universe, from the same pre-market / open / 9:45 snapshot slot the index read uses. Otherwise it is left out.
- VWAP for SPY and QQQ uses today's 5-minute bars from the same free yfinance fetch the paper fills already use. The score is price versus that VWAP and whether the VWAP itself is rising or falling. It is left out before the open, on a closed day, or when the bars are missing.
- Both numbers are stored next to the original six-part score. The gate that allows or blocks a day still uses the six-part score unless `MARKET_ACTIVITY_FULL_COMPONENTS` is turned on. That flag defaults off. Ops Today shows the six-part score and the eight-part shadow score side by side, plus the breadth and VWAP detail. On a closed day the Market Activity number is labeled as the last close read.
- `scripts/market_activity_shadow_compare.py` prints, for stored sessions, the six-part score, the eight-part score, and whether the day-gate verdict would have differed. yfinance only keeps about 60 days of 5-minute bars, so older sessions have no VWAP unless a full score was already stored.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch. The six existing Market Activity weights are unchanged. The dashboard still binds to 127.0.0.1.

## 0.9.28 — Tier-lot position size

- A paper account under $15,000 sits in the $10K tier ($150). The buy is sized on that $10,000 lot, not on every dollar of cash. The sell stays 1.50% above the entry and the stop stays 0.75% below it, so reward-to-risk stays 2.0. The dollar result is shares times price times 1.50%. Whole shares stay, and the $50 stop-risk cap still cuts the share count.
- When a proposal fails, the session log stores the reason (the Risk Engine rule, the reward-to-risk figure, or the gate). Ops Today shows that reason in the why column.
- The paper worker writes no pick and no session row on a weekend or an NYSE holiday. A pick belongs to the next trading day.

Strategy thresholds are unchanged: Opportunity floor 65, Market Activity produce 50 / preserve 60 and SPY 20-day return above 0 / flip 45, confirmation 70/75, 1.50% / 0.75% exits, the $50 stop-risk cap, min reward-to-risk 1.5, max positions, 2%/5%/10% drawdown, the settled-cash guard, and the kill switch.

## 0.9.27 — Today view on the dashboard

- Ops opens with a Today panel: GO or NO TRADE in plain words (Market Activity against the current mode's floor, SPY 20-day return, VIX, and the kill switch), the stored top 3 with entry, target, stop, shares, and the why / no-fill reason, settled cash and the next T+1 release, today's and this week's gate-book P&L, fills against the 50-fill bar, and the honest-versus-stored line.
- The header shows the newest quote, newest metrics, last screener run, and the running version next to the version in the code on disk. It turns red when quotes are stale for the session, metrics are older than one trading day, the server does not match the code (run `./scripts/hard_restart_dashboard_mac.sh`), or the 6:30 AM and 4:30 PM ingest schedule is not installed. A normal weekend or NYSE holiday is not flagged for quotes that still cover the last close.
- Legacy panels stay where they are. Plan math and the trading rules are unchanged.

Strategy thresholds are unchanged: Opportunity floor, Market Activity bands, confirmation, 1.50% / 0.75% exits, the $50 stop-risk cap, and the Risk Engine limits.

## 0.9.26 — Pick reasons on the dashboard

- Pick cards, trade math, Capital Builder, the trade-target card, the tier ladder, funding notes, and the plan table show the stop-risk ceiling: about $100 at a 1.50% target and a 0.75% stop under the $50 cap. A model target above that ceiling is marked unreachable. The cap itself is unchanged.
- Ops lists why ranks #1–#3 are there: opportunity score and components when stored, each gate, the best-tradable score, and which name automation selected. A day-blocked book (Market Activity too low) stays on the table with FAIL gates and no selected pick.
- Each paper session row shows a why-no-fill label from the stored scenario. Weekend and holiday rows say "market closed". If the log says propose_failed / no top pick while a rank snapshot lists names, the note says so. The runner and the log are not rewritten.
- Review shows a stored walk-forward report, or "not run yet" plus the command. `scripts/run_walkforward.py` saves the summary it already prints.
- Dashboard copy says Robinhood or paper instead of E*TRADE, Ops instead of Trade tab, and "Daily attendance". Setup's latest release and the stylesheet cache key come from the running version.

Strategy thresholds are unchanged: Opportunity floor, Market Activity bands, confirmation, 1.50% / 0.75% exits, the $50 stop-risk cap, and the Risk Engine limits.

## 0.9.25 — Honest accounting on the dashboard

- Ops and Account show stored paper P&L next to the honest rescore (fills, wins, net, voided same-bar wins). The card reads a saved rescore or bars already stored on the session log. It does not fetch bars. Until a rescore exists it says "not yet rescored". Stored paper P&L still includes untrusted same-bar wins. The go-live fill count and the scoreboard show the stored count and the honest count side by side.
- The scoreboard `criteria` payload and the funding-plan review line describe the current go-live bar (50 fills toward 100, and the rest of that list). `legacy_paper_pass` still uses the older 30-fill reading. Go-live math is unchanged.
- `scripts/rescore_paper_fills.py` saves that compact result so the card can show it.
- Account lists each go-live criterion with its live value and PASS or FAIL.
- Account shows settled vs unsettled cash, T+1 release dates, how many trades settled cash can fund, and whether the book is on one or two positions.
- Ops shows the stored strategy vs random-control comparison. With no saved summary it says "not run yet". The shadow rank strip says "no shadow data yet" when `paper_shadow_ranks` is empty.
- Plan shows the 2026 paper end on both the stored and honest basis. 2027 Begin stays $15,000.

Strategy thresholds are unchanged: Opportunity floor, Market Activity bands, confirmation, 1.50% / 0.75% exits, the $50 stop-risk cap, and the Risk Engine limits.

## 0.9.24 — Overnight funnel on the paper branch

- Merges the overnight research funnel from main: R1000 universe, a 20–50 name shortlist, and Tony's Special Watch (US AI Data Centers) forced into morning prep and Prepare today's trades.
- The six dashboard tabs stay (Ops, Screen, Review, Account, Plan, Setup). Screen can load the R1000 preset. Prepare morning still syncs Special Watch into the consideration pool and also returns the overnight handoff.
- Paper day gate is unchanged: produce ≥ 50, flip/exit floor 45, preserve ≥ 60 and SPY 20-day return > 0.
- Confirmation (≥75, or ≥70 when Market Activity is 60–69), the $50 stop-risk cap, R:R ≥ 1.5, the 10% drawdown limit, the settled-cash guard, the kill switch, and the live lock (`EXECUTION_LIVE` exactly `1`, date on or after 2027-01-04, and `data/BOB_WRITTEN_GO`) are unchanged. Mode stays paper. The dashboard still binds to 127.0.0.1.

## 0.9.23 — Robinhood adapter skeleton

- `RobinhoodMcpClient` speaks the Robinhood trading MCP tools through an injected transport. It reviews an order before placing it, reuses one client order id per logical order, backs off on HTTP 429, and writes a redacted audit log.
- Entries are limit orders. After a fill it prefers a linked target-and-stop, otherwise a limit target plus a software stop. Partial fills size the exit to the filled quantity, and a double fill does not send another order.
- Morning and pre-order reconciliation halts on a position or order mismatch. STOP PROCESS cancels open orders.
- No order is sent unless `EXECUTION_LIVE` is exactly `1`, the date is on or after 2027-01-04, and Bob's written-go file is present. The execution worker still uses the stub.

## 0.9.22 — Walk-forward replay

- `scripts/run_walkforward.py` replays point-in-time ranks through the honest fill rules and reports expectancy, win rate, profit factor, drawdown, and the same numbers by rank, Market Activity band, and entry hour, versus a random set of nets.
- Intraday bars come from Polygon/Massive when `MASSIVE_API_KEY` or `POLYGON_API_KEY` is set, otherwise from yfinance. The report does not change any threshold.

## 0.9.21 — Scaling policy

- Under $25,000 settled, the book takes one position sized from the whole settled pool.
- At $25,000 or more it may take two, split 60/40 by rank. Each leg still has the $50 stop-risk cap and the Risk Engine limits.
- The second buy cannot use the first trade's same-day proceeds.
- The book drops back to one position only after settled cash falls below $22,500.

## 0.9.20 — Settled-cash gate

- Deployable cash is settled cash minus cash reserved for a pending buy. Broker buying power is ignored. Sale proceeds still settle on the next NYSE session, now skipping weekends and the 2026–2027 full-day holidays.
- The regulatory entry gate is that settled-cash check. The old 5-fills-a-week cap is an operator policy and is off unless `OPERATOR_WEEKLY_DAY_TRADE_CAP` is set (set it to `5` for the previous cap). FINRA Notice 26-10 replaced the pattern day trader rule on 2026-06-04, and that rule did not apply to cash accounts.
- An open paper position is force-flattened before 15:55 ET, with an alert. The Risk Engine daily 2% and weekly 5% loss limits hard-stop new entries. Whole shares only.

## 0.9.19 — Stricter go-live bar

- The scoreboard passes only when the gate book has at least 50 fills (progress is also shown toward 100), the 90% lower bound on expectancy is above zero, the 90% lower bound on win rate is above the break-even rate from the actual average win and loss, profit factor is at least 1.3, the bootstrap control p-value is under 0.10, path drawdown is at most 10%, week-ending principal is trending up, ops are clean, the date is on or after 2027-01-04, and `bob_written_go` is set.
- `legacy_paper_pass` keeps the older 30-fill reading. Strategy thresholds are unchanged.

## 0.9.18 — Top-3 shadow ledger

- `paper_shadow_ranks` records a simulated outcome for prep ranks #1, #2, and #3 each session. It does not move settled cash. The cash books still trade one name per day.
- Fills use the honest paper rules and the gate book's $50 share cap. `GET /api/paper/shadow` and the paper strip show expectancy by rank.

## 0.9.17 — Random control bootstrap

- The control uses the gate book's sizing: $15,000 deploy, the $50 stop-risk cap, and whole shares.
- It runs 1,000 bootstrap draws (configurable) from ranks #2–#20 and from the liquid universe, and compares filled-trade expectancy with the `gate_approved` book.
- No-fills are counted on their own. They are not entered as $0 in expectancy.
- The summary includes a one-sided p-value (plus-one smoothed) for each pool.

## 0.9.16 — Paper fill honesty

- A 5-minute bar that both trades through the limit and touches the target is no longer booked as a win. If 1-minute bars cover that bar, they decide the order. Otherwise a stop touch is stop-first, and a target-only touch waits for a later bar or the session close.
- Standard entries fill only inside `ENTRY_WINDOW_ET` (10:00–14:30) and still cancel at the 12:30 ET limit deadline. Opening Drive (9:35–9:46) is a separate `entry_type`.
- Stops that gap through fill at the bar's open. Each side pays 1.5 bps adverse slippage, rounded to the worse cent.
- Sells pay configurable Robinhood regulatory fees: SEC $20.60 per $1M (not charged at or below $500), FINRA TAF $0.000195/share capped at $9.79 (waived at or below 50 shares, from 2027-01-01), and CAT $0.000003/share. Buys stay commission-free.
- `scripts/rescore_paper_fills.py` reprints stored fills under the old and new rules. The Mac paper database is not in this checkout (`data/` is gitignored).

Strategy thresholds are unchanged: Opportunity floor, Market Activity bands, confirmation, 1.50% / 0.75% exits, the $50 stop-risk cap, and the Risk Engine limits.
