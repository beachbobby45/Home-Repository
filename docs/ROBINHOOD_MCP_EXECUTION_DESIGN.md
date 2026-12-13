# Robinhood MCP execution design

Status: design only. Dated December 2026. Exit path updated 2026-12-13 (Bob): one sell OCO after a buy fill. Nothing in this document changes code, strategy thresholds, tests, LaunchAgents, `.env`, or the database.

The Python app on the owner's Mac makes every trading decision: screener, confirmation, sizing, and the Risk Engine. Grok Bot (Stock Bot) holds the Robinhood Trading MCP session and only executes. Stock Bot has zero discretion. It does not pick a ticker, a size, a price, or a side.

The Mac process does not become a second order sender. `EXECUTION_LIVE` stays `0` in Stage A, Stage B, and Stage C. `RobinhoodMcpClient.review_and_place` stays refused by `live_lock_status`. Stage C is a permission on Stock Bot, not a reason to open the in-process client.

Related, unchanged: [PAPER_GO_CHECKLIST.md](PAPER_GO_CHECKLIST.md), [ROBINHOOD_AUTOMATION_PLAN.md](ROBINHOOD_AUTOMATION_PLAN.md).

## Decisions (owner, December 2026)

These replace the earlier open questions. Later sections use them as rules.

- Order results and account snapshots go to the private GitHub repository `beachbobby45/ia-results`, used only for those files, readable only by the owner's GitHub account. They do not go in this app repository. No account number is written there.
- Entry slippage cap is **0.10% of the limit price**. If the live quote is worse than that, skip the entry. Do not raise the limit and do not switch to a market order.
- Exits, approved by Bob on 2026-12-13: immediately after a buy fill, Stock Bot places one sell OCO with `place_advanced_order` for the filled whole shares. `take_profit_limit_price` is the 1.50% target. `stop_loss_stop_price` is the 0.75% stop. `time_in_force` is `gfd`. `market_hours` is `regular_hours`. If Robinhood rejects the OCO, the bot places the plain stop-market and the app manages the target.
- Stage B is **two clean weeks** with Robinhood trade approvals on. A missed flatten, a mismatched fill, or a Risk Engine override resets that clock to zero. Stage C still needs the owner's separate go after the two clean weeks.
- Robinhood Gold and Level 2 are **out of scope**. Live quotes only.
- No sell while an OCO cancel is unacked, or a leg of that OCO has filled. On the stop-market fallback, no sell while that stop cancel is unacked or the stop has filled.
- A partial fill sizes the OCO to the filled shares. On the fallback, the stop-market is sized to the filled shares. The remainder of the entry is cancelled at 12:30 ET. No second entry that day.
- Reject a quote older than **15 seconds**, or a quote with no timestamp.
- Until Robinhood publishes limits, the bot allows at most **one entry order** and **$15,000 notional** per session day. This cap does not change `MAX_TRADES_PER_DAY`, `MAX_STOP_RISK_DOLLARS`, or paper sizing.
- The bot dedupes locally on `idempotency_key` whether or not Robinhood honors `client_order_id`.
- `EXECUTION_LIVE` stays `0` in every stage.
- Stage A compares logged intents with the gate book (`ACCOUNT_GATE`, the name `gate_approved`).
- Dollar-quantity orders are out of scope. Whole shares only (`require_whole_shares`).
- Kill switch and the 15:45 ET flatten: cancel the OCO with `cancel_advanced_order` (every leg), wait for the cancel ack, then market-sell. Do not sell while the cancel is unacked. On the fallback, cancel the resting stop the same way.
- The 15:45 ET flatten is a standing intent emitted in the morning. `paper_sim.FLATTEN_BEFORE` stays 15:55.
- Webhook signature is raw-body HMAC-SHA256. The URL belongs to the Stock Bot routine.
- The Agentic account is cash, trade approvals are on, and the account is unfunded (confirmed 2026-12-13). It opened as limited margin by default. Bob switched it to cash. Proposals placed while approvals are on expire at the end of the day.
- Stage A is split. The read-only half proceeds now: the private results repository `beachbobby45/ia-results`, the account-snapshot routine, and the Account tab mirror. The order-webhook half stays held until Bob approves it. When that half runs, Stage A is review-only: `review_equity_order` and `review_advanced_order` simulate and do not place. Stage A does not send a held `place_equity_order` or `place_advanced_order`.
- Stage B proposes with `place_equity_order` and `place_advanced_order` while trade approvals stay on. The owner approves in the app. Stage C may place only after the owner's separate go. `EXECUTION_LIVE` stays `0`.

---

## 1. What the repo does today

These modules already exist. This design calls them by name and does not retune them.

| Piece | Where | What it does now |
| --- | --- | --- |
| Screener and day's plan | `collect_propose_candidates`, `propose_armed_plan` | Builds an `ArmedPlan`. Docstring: no broker submit. Default mode `best_tradable_top3`. `dual_lot_top2` is not enabled. `fill_deadline_et` is `12:30` from `LIMIT_FILL_DEADLINE`. |
| Confirmation | `confirmation_allows_ticker`, `evaluate_session_confirmations` | Runs before a name is armed. The bot does not re-score this. |
| Sizing | `size_position_at_entry`, `max_shares_for_stop_risk`, `require_whole_shares` | Whole shares. Target `TARGET_PCT` = 1.50%. Stop `STOP_PCT` = 0.75%. Dollar stop-risk cap `MAX_STOP_RISK_DOLLARS` = 50. |
| Risk Engine | `evaluate_proposal` | Final authority. An LLM cannot override it. Checks include kill switch, 10% drawdown, 2% daily loss, 5% weekly loss, max open positions, max trades today, regime, a stop below entry, per-trade risk, minimum reward:risk 1.5, and exposure. |
| Paper worker | `run_paper_tick` | Settles cash (`settle_due_cash`), stops on `is_kill_switch_active`, proposes, simulates with `simulate_round_trip_5m`. |
| Paper flatten clock | `paper_sim.FLATTEN_BEFORE` | 15:55 ET. Unchanged. |
| Monitor flatten alert | `monitor.is_eod_window` | After 15:45 ET on a weekday. Unchanged. |
| Broker stub | `StubBrokerClient`, `fixture_paper_snapshot` | `BrokerClient` only implements `fetch_account_snapshot`. No network. |
| Ledger mirror | `sync_account_snapshot`, `sync_from_client` | Robinhood is the source of truth. Balances append. Orders and fills upsert by external id. Dashboard dry-run is `POST /api/broker/sync/fixture`. |
| Locked MCP adapter | `RobinhoodMcpClient`, `HttpMcpTransport` | Tools are listed. The HTTP transport is not used by the default worker. `place_entry_then_exits` can ask for a linked bracket. This design does not use that in-process path. Stock Bot places the exit OCO with the MCP tool `place_advanced_order`. The Mac process still does not send it. |
| Live lock | `live_lock_status` | Open only when `EXECUTION_LIVE` is exactly `1`, the date is on or after `EARLIEST_LIVE_DATE` (2027-01-04), and `BOB_WRITTEN_GO_FILE` (default `data/BOB_WRITTEN_GO`) is non-empty. |
| Idempotency helper | `client_order_id` | `ia-` plus the first 24 hex chars of SHA-256 of a logical key. |
| Go-live bar | `assess_go_live`, `go_live_checklist` | Exposed at `GET /api/paper/go-live-checklist`. |
| Kill switch | `is_kill_switch_active`, `set_kill_switch`, `auto_engaged_kill_switch` | Setting key `kill_switch`. Blocks new entries in `evaluate_proposal`, `run_paper_tick`, and `POST /api/execution/armed-plan/arm`. Auto-engages at `RISK_MAX_DRAWDOWN_PCT` (10%). It does not yet cancel a broker order, because no live order is sent. |
| Settlement | `deployable_cash`, `settled_buy_allowed`, `settle_due_cash`, `next_trading_day` | Deployable cash is settled cash minus reserved pending buys. Buying power is ignored. Sale proceeds settle on the next NYSE session (T+1), skipping weekends and full-day holidays in `is_trading_day`. |
| Day-trade count | `can_open_day_trade`, `operator_weekly_cap` | The regulatory gate is settled cash. FINRA Notice 26-10 replaced the pattern day trader rule effective 2026-06-04; that rule did not apply to cash accounts. The weekly count is an operator policy and defaults off unless `OPERATOR_WEEKLY_DAY_TRADE_CAP` is a positive integer. |
| Dashboard bind | `scripts/run_dashboard.py` | Default host `127.0.0.1`, port 8080. |

Dashboard routes a later poller or operator will read, all unchanged by this doc:

- `GET /api/paper/go-live-checklist`
- `GET /api/risk/status`, `POST /api/risk/kill-switch`
- `GET /api/broker/status`, `POST /api/broker/sync/fixture`
- `GET /api/execution/armed-plan`, `POST /api/execution/armed-plan/propose`, `POST /api/execution/armed-plan/arm`
- `GET /api/paper/settled-cash`, `GET /api/execution/pdt`
- `POST /api/paper/tick`

`propose_armed_plan` refuses a closed session through `closed_market_message`. `run_paper_tick` returns `market_closed` and writes no pick on a weekend or NYSE holiday.

---

## 2. Robinhood facts (as of December 2026)

Robinhood runs an official Trading MCP for external agents at `https://agent.robinhood.com/mcp/trading` (OAuth). The in-repo constant `MCP_URL` is that URL. The in-repo tool tuple `MCP_TOOLS` is:

`get_portfolio`, `get_equity_positions`, `get_equity_orders`, `get_equity_quotes`, `review_equity_order`, `place_equity_order`, `cancel_equity_order`, `place_advanced_order`.

Account facts below were confirmed by Bob on 2026-12-13. OCO rules are the Trading MCP tool text for `place_advanced_order` and `review_advanced_order`. This document does not place an order and does not record an account number.

- The agent can read all of the user's Robinhood accounts. It may trade only in a dedicated Agentic account. That account is opened during MCP auth, on desktop only, and requires a primary account in good standing.
- The Agentic account opened as limited margin by default. Bob switched it to cash on 2026-12-13. Margin is deselected. This plan is cash / unlevered. Buying power is not deployable (`settled_buy_allowed`). The account is unfunded. Trade approvals are on.
- Agentic account settings are only fully available in the Robinhood mobile app: Agent Settings, via the connected agent, then Safety Controls. No tool here turns trade approvals on or off. Only the customer can change that setting, in the Robinhood app.
- With trade approvals on, an order the agent places is a proposal. The owner approves or declines it in the Robinhood app. Proposals expire at the end of the day. An expired proposal is not a fill.
- Equity order types include market (share or dollar), limit, stop market, stop limit, and an OCO (one-cancels-the-other) through `place_advanced_order`. `review_equity_order` and `review_advanced_order` simulate an order and do not place it. `get_advanced_orders` reads advanced orders, with each leg's underlying equity order attached. `cancel_advanced_order` cancels an advanced order and all of its legs. The in-repo tuple `MCP_TOOLS` does not yet name `review_advanced_order`, `get_advanced_orders`, or `cancel_advanced_order`. This document does not add them to code. Stock Bot is the process that calls them. The in-process `place_entry_then_exits` path stays unused.
- Robinhood OCO constraints, verbatim from `place_advanced_order` and `review_advanced_order`:

  > Both legs use the same symbol, side, and quantity. take_profit_limit_price and stop_loss_stop_price are required and must differ. For a sell OCO (protecting a long): take_profit_limit_price must be ABOVE stop_loss_stop_price. For a buy OCO (covering a short): stop_loss_stop_price must be ABOVE take_profit_limit_price. time_in_force can be GFD or GTC. market_hours must be regular_hours (the only session OCO supports) — omit it or pass regular_hours explicitly. take_profit_limit_price and stop_loss_stop_price must each be at least 0.25% away from the current market price, and at least $0.10 apart from each other, or the order will be rejected — don't propose prices tighter than that.

  The stop-loss price parameter, verbatim:

  > The stop-loss leg is always a stop-market order — there is no stop-limit option for it.

  A gap or slippage can therefore fill the stop leg below the stop price. That risk remains. This plan places a sell OCO only. It does not place a buy OCO, and it does not ask for a stop-limit.
- Market data: live multi-symbol equity quotes, live index quotes, historical bars at a 5-minute minimum interval. Historical bars are completed bars only. A third-party measurement put them about five bars behind live. Level 2 needs Robinhood Gold ($5/month or $50/year). Gold and Level 2 are out of scope. The bot uses live quotes only.
- No paper or sandbox account is documented. Robinhood's options Simulated Returns product is not a stock paper account. Forward paper stays on the internal ledger (`run_paper_tick`).
- Order-size limits and rate limits are not documented.

`MCP_TOOLS` names `get_equity_quotes` and does not name a separate index tool. Live index quotes are a Robinhood capability as of December 2026. The tool name that returns them is still open. Regime checks stay in the app. Regime symbols `SPY`, `DIA`, and `QQQ` stay quote-only (`REGIME_ONLY_TICKERS`). The bot must not trade them.

---

## 3. Order intent

The app emits one intent per order. Stock Bot executes that intent or rejects it. The app builds the intent from the armed leg (`ArmedLeg`: `ticker`, `limit_buy`, `limit_sell`, `stop`, `shares`) after `evaluate_proposal` returns `approved`.

Required fields:

| Field | Meaning |
| --- | --- |
| `id` | New UUID for this intent. Not reused on a retry. |
| `created_at` | ISO-8601 timestamp in `America/New_York`. |
| `session_date` | `ArmedPlan.session_date_et` (`YYYY-MM-DD`). |
| `ticker` | Symbol. One name. Not a regime index. |
| `side` | `buy` or `sell`. |
| `shares` | Whole shares. `require_whole_shares` rejects a fraction. Dollar-quantity market orders are out of scope. |
| `order_type` | `market`, `limit`, `stop_market`, `stop_limit`, or `oco`. This design emits `limit` on the entry. The exit after a fill is one `oco`: sell, `take_profit_limit_price` = the 1.50% target, `stop_loss_stop_price` = the 0.75% stop, `time_in_force` `gfd`, `market_hours` `regular_hours`. It emits `stop_market` only when that OCO is rejected, `limit` for the fallback target sell, and `market` for the flatten and the kill-switch sell after the cancel is acked. It does not emit `stop_limit`. |
| `limit_price` | Entry limit from `limit_buy`, or target limit from `limit_sell`. Null on a market sell. |
| `max_slippage` | For an entry, `limit_price * 0.001` (0.10% of price). On a buy, if the live quote is above `limit_price + max_slippage`, skip. Do not raise the limit. A quote at or below the limit is inside the band. |
| `stop_price` | Protective stop from the leg (`stop`). Required on an entry. |
| `target_price` | 1.50% target from the leg (`limit_sell` / `TARGET_PCT`). Required on an entry. On the OCO this is `take_profit_limit_price`. The app watches this price only on the fallback, after Robinhood has rejected the OCO and a stop-market is resting. |
| `cancel_by` | `12:30` America/New_York for an entry, from `LIMIT_FILL_DEADLINE` / `fill_deadline_et`. Unfilled entry quantity is cancelled then. Exits are not cut off at 12:30. |
| `risk_check_hash` | Hex SHA-256 of a canonical JSON payload of the `RiskDecision` that approved the entry: `verdict`, `blockers`, `recommended_shares`, `reward_risk_ratio`, and the `RiskConfig` values applied. |
| `risk_check_version` | Payload shape. First shape is `risk-decision-v1`. |
| `stage` | `A`, `B`, or `C`. |
| `idempotency_key` | `client_order_id` of `"{session_date}:{ticker}:{side}:{intent_kind}:{plan_uuid}"`. Retries reuse the key. A new plan UUID is a new key. |

Also required so the bot can re-validate without opening the Mac database:

- `intent_kind`: `entry`, `oco_exit`, `protective_stop`, `target_sell`, `flatten`, or `kill_flatten`. `oco_exit` is the normal exit. `protective_stop` and `target_sell` are the fallback only, after Robinhood rejects the OCO.
- `plan_uuid`: the `ArmedPlan.plan_uuid` this intent belongs to.
- `kill_switch_active`: result of `is_kill_switch_active` at emit time. An entry with `true` is invalid.
- `pdt_guard_ok`: result of `can_open_day_trade`. The bot rejects an entry when this is false. It does not invent a day-trade cap. The operator weekly cap stays off unless the intent sets `operator_weekly_cap` to a positive integer.
- `execute_at`: for a standing flatten only, `15:45` America/New_York. Absent on other kinds.

The app emits an entry only when the Risk Engine verdict is `approved`, confirmation allowed the ticker, the session is a trading day, the clock is at or before 12:30 ET (`_before_fill_deadline`), the kill switch is off, and `settled_buy_allowed` passes on the cash figure the app is using (the paper book in Stage A). The Agentic account is unfunded (confirmed 2026-12-13), so the bot's live cash check fails and the result line says so. The app still logs the would-be intent. The order-webhook half is held until Bob approves it, so Stage A sends no order until then.

---

## 4. Transport out

The app `POST`s the intent JSON to the Stock Bot routine's webhook. That routine owns the URL. The URL and the HMAC secret live in `.env` on the Mac and in the Grok Bot secret store. Suggested names, not added to the repo: `GROK_BOT_WEBHOOK_URL`, `GROK_BOT_WEBHOOK_SECRET`. Neither is committed. The URL is not written into a doc, a log that gets committed, or the dashboard.

Signature: HMAC-SHA256 of the raw request body, hex, header `X-Intent-Signature: sha256=<hex>`. The secret is the shared key. A missing or bad signature is a reject, not a retry.

Delivery, aligned with the locked client's `max_attempts = 3` and its 20 second HTTP timeout, but this hop only needs an ack of receipt:

- Timeout 10 seconds. The ack means the bot stored the intent. It does not mean the order filled.
- Up to 3 attempts.
- Retry on timeout, HTTP 429, and HTTP 5xx. Backoff 1s, then 2s, then 4s.
- Do not retry other 4xx responses.
- Every attempt uses the same `idempotency_key` and a new `id` only on the first build. Retries keep both.
- When attempts are exhausted, the app alerts and treats the intent as not sent. It does not assume a fill.

The app does not call `https://agent.robinhood.com/mcp/trading`. Stock Bot does.

---

## 5. Executor rules

Stock Bot checks the signature, then re-validates. Any failed check rejects the intent and writes a result line. The bot does not "fix" a field.

Re-validation for an entry:

1. `stage` is one the bot is allowed to act on (section 8).
2. `risk_check_hash` and `risk_check_version` are present. The bot does not re-run `evaluate_proposal`. A missing hash is a reject. Sending an order the Risk Engine did not approve is an override and resets the Stage B clock.
3. Live equity quote from the official quote tool is inside the entry band: not above `limit_price` by more than 0.10%. Historical 5-minute bars are not this check. They are completed bars and were measured about five bars behind live.
4. The quote has a timestamp newer than 15 seconds. Missing or older means reject.
5. The clock in `America/New_York` is a regular session and not after `cancel_by`. The app already refused holidays via `is_trading_day` and `closed_market_message`. If the live quote is missing, the bot fail-closes. It does not guess that the market is open.
6. `kill_switch_active` is false, and the bot has not accepted a later `kill_flatten` for this session that is still in force.
7. Live settled cash from `get_portfolio` (the field `fetch_account_snapshot` already reads: `cash`, else `settled_cash`) is at least `shares * limit_price`. Buying power is ignored, same rule as `deployable_cash`.
8. `pdt_guard_ok` is true. The bot does not apply a pattern-day-trade count.
9. This session does not already have an entry order, and `shares * limit_price` is at most $15,000. OCO exits, fallback stops, fallback target sells, the 15:45 flatten, and kill-switch sells do not count as the entry. A second entry the same `session_date` is a reject. This cap is temporary. It does not edit `MAX_TRADES_PER_DAY` (2) or the paper book's $50 stop-risk cap.

The bot places orders only in the Agentic account created at MCP auth. It may read other accounts. It must not pass a primary-account identifier. No account number is written to the repo, the intent log, or the results file. The mirror label is the word `agentic`, not the Robinhood id. Today's `fetch_account_snapshot` stores `account_id` from the portfolio payload. A future poller must not copy that id into git.

Stage behavior:

- **Stage A — split.** The read-only half proceeds now, before Bob approves any order path. It is the private results repository `beachbobby45/ia-results`, the account-snapshot routine, and the Account tab mirror. No order tool is called. The order-webhook half is held until Bob approves it. When that half runs, Stage A is review-only. The bot may call `review_equity_order` and `review_advanced_order`. Both simulate and do not place. Stage A does not call `place_equity_order` or `place_advanced_order`, including a place that Robinhood would hold for approval. `EXECUTION_LIVE` stays `0`. The app still compares logged intents with gate-book paper fills.
- **Stage B — trade approvals on.** Trade approvals are already on (confirmed 2026-12-13). The bot may call `place_equity_order` and `place_advanced_order` only after the Stage B gates in section 8. Robinhood holds each order as a proposal. The owner approves or declines it in the app. Proposals expire at the end of the day. An expired proposal is not a fill. The bot must not call a tool that fills with no owner tap. `EXECUTION_LIVE` stays `0`.
- **Stage C — autonomous.** The bot may call `place_equity_order` and `place_advanced_order` for an intent whose `stage` is `C`, and only after the owner's Stage C go. `EXECUTION_LIVE` on the Mac stays `0`.

A mismatch on any check rejects and reports. The bot does not widen the band, move the limit, or substitute a market order.

---

## 6. Protection

Approved by Bob on 2026-12-13. The exit is one OCO at Robinhood, placed by Stock Bot immediately after a buy fill. The earlier design (a resting stop-market at Robinhood, with the app watching the 1.50% target, and no OCO) is retired. Robinhood does offer an OCO. This section uses it.

**After a buy fill.** The bot calls `place_advanced_order` at once. The order is a sell. Quantity is the filled whole-share count, including a partial fill. `take_profit_limit_price` is the entry's target (1.50%, `TARGET_PCT`, the leg's `limit_sell`). `stop_loss_stop_price` is the entry's stop (0.75%, `STOP_PCT`). `time_in_force` is `gfd`. `market_hours` is `regular_hours`. That is `intent_kind = oco_exit`. The unfilled remainder of the entry is cancelled at 12:30 ET and is not re-ordered that session.

Robinhood's OCO constraints, verbatim from `place_advanced_order` and `review_advanced_order`:

> Both legs use the same symbol, side, and quantity. take_profit_limit_price and stop_loss_stop_price are required and must differ. For a sell OCO (protecting a long): take_profit_limit_price must be ABOVE stop_loss_stop_price. For a buy OCO (covering a short): stop_loss_stop_price must be ABOVE take_profit_limit_price. time_in_force can be GFD or GTC. market_hours must be regular_hours (the only session OCO supports) — omit it or pass regular_hours explicitly. take_profit_limit_price and stop_loss_stop_price must each be at least 0.25% away from the current market price, and at least $0.10 apart from each other, or the order will be rejected — don't propose prices tighter than that.

The stop-loss parameter, verbatim:

> The stop-loss leg is always a stop-market order — there is no stop-limit option for it.

Because the stop leg is stop-market, a gap or slippage can fill below the stop price. That risk remains. This plan does not ask for a stop-limit. It places a sell OCO only, so the take-profit is above the stop. Prices are the 1.50% target and the 0.75% stop already on the leg. The bot does not tighten them to get a fill. `cancel_advanced_order` cancels the OCO and every leg. The bot reads it with `get_advanced_orders` and takes the order id from that read. It does not cancel one leg and leave the other working.

**If the OCO is rejected.** A fast move can put a leg inside 0.25% of the market, or leave the two prices under $0.10 apart. Robinhood then rejects the order. The bot places the plain stop-market at `stop_price` for the filled whole shares, the same resting stop as the retired design, and the app manages the 1.50% target. The app watches the target the way `monitor.target_stop_prices` already does (`TARGET_PCT` = 1.50%). When the app decides the target is hit, it emits `target_sell`: cancel the resting stop, then sell at `target_price` (limit). The bot cancels first and sells only after the cancel is acked and `get_equity_orders` shows the stop is not filled. If the cancel is unacked, or the stop has filled, the bot does not sell. It reports the race and stops.

**Hard flatten at 15:45 ET (3:45 PM ET).** The morning batch includes a standing `flatten` intent with `execute_at` 15:45 America/New_York for that `session_date` only. At that time the bot cancels the OCO with `cancel_advanced_order`, waits until that cancel is acked, and only then market-sells the remaining shares. It does not sell while the cancel is unacked. If a leg filled before the cancel was acked, the bot does not send another sell. It does not choose symbols. If that standing intent was never acked, the bot does not invent a flatten. On the fallback path the same sequence cancels the resting stop-market instead of the OCO. The paper simulator's `FLATTEN_BEFORE` stays 15:55. Stage A comparisons can show the agentic flatten earlier than the paper sim. That clock difference is intentional for the live account and is not a change to `paper_sim.py`. The monitor alert window (`is_eod_window`, 15:45) is also unchanged.

**Kill switch.** `POST /api/risk/kill-switch` already calls `set_kill_switch` and blocks new entries. The executor path also emits `kill_flatten`: cancel the OCO with `cancel_advanced_order` (all legs). On the fallback, cancel the protective stop (and any other open Agentic order in the set `cancel_all_open_orders` treats as open, queued, pending, or partially filled). Wait until that cancel is acked, then market-sell the remaining shares. Do not sell while the cancel is unacked or a protective leg has filled. Until the webhook ack arrives, the owner flattens in the Robinhood app. The OCO, or the fallback stop, stays in force until a cancel is acked. Today's in-app switch does not itself cancel broker orders. This document does not wire it.

`auto_engaged_kill_switch` can turn the switch on at a 10% drawdown. That path must emit the same `kill_flatten` intent once the emitter exists. This document does not wire it.

---

## 7. Transport back and reconciliation

Stock Bot appends order-result JSON lines to the private GitHub repository `beachbobby45/ia-results`. That repository holds fills and account snapshots only. Only the owner's GitHub account can read it. This app repository does not contain those files. The app polls the results file every 60 seconds. This document does not create the repository. No account number is written in either repository.

Each line carries: `id`, `idempotency_key`, `intent_kind`, `state` (`accepted`, `rejected`, `partially_filled`, `filled`, `cancelled`, `expired`, `unknown`), filled whole shares, average price, reason, the quote used and its timestamp, and an ET timestamp. It does not carry an account number, a token, or the HMAC secret.

Two files, both in that private repository:

- `orders.jsonl` — one order-result line per event. The app polls it every 60 seconds.
- `account_snapshot.json` — the latest full account mirror. Stock Bot rewrites it on the schedule in the Account mirror section. The same 60-second poll reads it.

The poller, when built, calls `sync_account_snapshot` with the account file. It does not call `HttpMcpTransport`. `external_account_id` is the role label (`agentic` or `other-N`), not a Robinhood account number. `is_paper` is false only for a real snapshot. Stage A logs are not written as live fills.

No order line, or `state = unknown`, means not filled. The app alerts once when an entry has no terminal state by `cancel_by`, and once when an exit has no terminal state 60 seconds after the bot should have written one. It does not mark a fill from silence. It does not retry with a new idempotency key.

After the close, the app compares the latest snapshot with internal quantities the way `_position_mismatches` does. A mismatch sets the same halt idea as `RobinhoodMcpClient.reconcile` (`halt: true`), blocks new entry intents until the owner clears it, and resets the Stage B clock. The app does not auto-clear.

`latest_broker_balance` remains the mirror read that `resolve_equity_for_pdt` already prefers when a row exists. Stage A does not replace the paper book. `run_paper_tick` keeps owning the paper ledger. Go-live math stays on `assess_go_live` and the gate book.

---

## Account mirror

The Account tab (`view-account` in `dashboard.html`) today shows the paper ledger: equity, settled cash, unsettled cash, the go-live checklist, and the settled-cash readout. The target is a Robinhood account screen beside that paper strip. The paper strip, the checklist, and `run_paper_tick` stay. Stage A does not treat Robinhood equity as the paper book.

The MCP can read every Robinhood account on the login. Stock Bot pulls `get_portfolio`, `get_equity_positions`, and `get_equity_orders` for each of them. It trades only the Agentic account. The pull is every 5 minutes from 9:30 to 16:00 ET on weekdays, and hourly otherwise. Each pull rewrites `account_snapshot.json` in `beachbobby45/ia-results`. The app's 60-second poll reads that file and calls `sync_account_snapshot` once per role label.

The panel shows, per account:

- Portfolio value (`equity` on `broker_balances`)
- Buying power, as a display of the Robinhood figure. `settled_buy_allowed` and `deployable_cash` still ignore it.
- Settled cash and unsettled cash
- Positions: quantity, average cost, market value, day return, total return
- Open orders
- Recent fills and history
- An "as of" time from `broker_balances.captured_at`
- A stale warning when that time is older than 10 minutes between 9:30 and 16:00 ET on a weekday, or older than 2 hours otherwise. The last figures stay on screen.

`sync_account_snapshot` already stores equity, cash, buying power, position quantity, average cost, market value, orders, and fills. It has no columns for day return, total return, or a settled/unsettled split (`broker_balances.cash` is one number). The snapshot JSON carries `settled_cash`, `unsettled_cash`, `day_return`, and `total_return`. The poller maps `settled_cash` into `cash` and stores the other three inside `raw_json`. A later pull request can add columns. This document does not.

Labels in the file are `agentic` for the account the trading tools target, and `other-1`, `other-2`, and so on for the rest. No account number is written. If the bot cannot tell which account the trading tools target, it writes no snapshot and alerts.

If `account_snapshot.json` is missing, the panel says the mirror is empty. It does not show zeros.

Shape of one account inside the file, with no account number:

```json
{
  "captured_at": "2026-12-15T10:05:00-05:00",
  "label": "agentic",
  "equity": 0,
  "buying_power": 0,
  "settled_cash": 0,
  "unsettled_cash": 0,
  "positions": [
    {
      "ticker": "AAPL",
      "qty": 10,
      "avg_cost": 100.0,
      "market_value": 1010.0,
      "day_return": 10.0,
      "total_return": 10.0
    }
  ],
  "open_orders": [],
  "recent_fills": []
}
```

A missing day return or total return renders as blank. The app does not estimate it.

---

## 8. Stages and gates

**Stage A — late December 2026, split.** The Agentic account is unfunded (confirmed 2026-12-13). It is cash. Trade approvals are on.

The read-only half proceeds now. Stock Bot may read live Robinhood quotes and write the account snapshot into `beachbobby45/ia-results`. The Account tab mirror reads that file. The app logs the intents it would have sent and compares them with paper fills from `run_paper_tick` on the gate book only (`ACCOUNT_GATE`, stored as `gate_approved`). That is the book `assess_go_live` reads. `all_signals` is not the comparison book. No order is sent. `EXECUTION_LIVE` stays `0`.

The order-webhook half is held until Bob approves it. When it runs, Stage A calls `review_equity_order` and `review_advanced_order` only. Those tools simulate and do not place. Stage A does not call `place_equity_order` or `place_advanced_order`, and it does not use a held place order as the Stage A check.

**Stage B — only after the go-live bar.** Every check in `assess_go_live` is true (`paper_pass`). The checklist surface is `go_live_checklist` / `GET /api/paper/go-live-checklist`. The checks are:

- At least 50 filled trades, with the count also shown toward 100 (`MIN_FILLS`, `FILL_PROGRESS_TARGET`).
- 90% one-sided lower bound on expectancy above 0 (`expectancy_lower_bound`).
- 90% Wilson lower bound on win rate above the break-even rate from the actual average win and average loss (`wilson_lower`, `break_even_win_rate`).
- Profit factor at least 1.3 (`MIN_PROFIT_FACTOR`).
- Gate book beats the rebuilt random control at p < 0.10 and `beats_random` is true (`MAX_CONTROL_P_VALUE`).
- Max drawdown on the equity path at most 10% (`MAX_DRAWDOWN_PCT`, `path_drawdown_pct`).
- Week-ending principal has a positive slope (`weekly_growth_slope`).
- Ops statuses stay on `OPS_STATUSES` and the kill switch is off.
- Calendar date on or after 2027-01-04 (`EARLIEST_LIVE_DATE`).
- Owner's written go in app setting `bob_written_go`.

Stage B also requires the Agentic account to be cash and Robinhood trade approvals on. Both are already true as of 2026-12-13: Bob switched the account from the default limited margin to cash, and trade approvals are on. The bot proposes with `place_equity_order` and `place_advanced_order`. The owner approves in the app. Proposals expire at the end of the day. `EXECUTION_LIVE` stays `0`.

Stage B must then run **two clean weeks** (14 calendar days) with trade approvals still on. The clock resets to zero, and those 14 days start over, if any of these happen:

- **Missed flatten.** A position was open at 15:45 ET and the standing flatten did not end with those shares sold.
- **Mismatched fill.** The result line and the account snapshot disagree on ticker, side, or filled shares for an `idempotency_key`, or the daily reconcile would set `halt`.
- **Risk Engine override.** An Agentic order or fill was not on an intent `evaluate_proposal` approved, or the size, side, or price was changed after that approval.

**Stage C — after those two clean weeks, plus the owner's go.** `paper_pass` does not start Stage C. Autonomous `place_equity_order` and `place_advanced_order` are allowed only inside Stock Bot, and only after the owner says so. `EXECUTION_LIVE` stays `0` in Stage C as well, so `live_lock_status` stays closed and the Mac process still cannot place.

The written-go file `data/BOB_WRITTEN_GO` is the in-process lock. The app setting `bob_written_go` is the go-live check. Both stay empty until the owner writes them. This document writes neither.

---

## 9. Failure modes

| Failure | What the app and the bot do |
| --- | --- |
| Stock Bot unavailable | No new order. Missing result means not filled. Alert. An OCO already at Robinhood stays. On the fallback, the resting stop stays. If a buy filled and the OCO was never acked, alert immediately: shares may be unprotected. The owner places the stop in the app. The bot does not invent the stop price later from memory. |
| Mac asleep | No new intent is emitted. The bot does not trade from an old plan. A standing 15:45 flatten runs only if that morning's intent was acked. Otherwise the OCO (or the fallback stop) is the protection until the owner flattens in the app. The paper checklist already requires the Mac not to sleep (`sleep=0` in [PAPER_GO_CHECKLIST.md](PAPER_GO_CHECKLIST.md)). |
| Webhook down | Same as "not sent" after 3 attempts. Alert. Do not assume a fill. The results file can still move if the bot is up; the app keeps the 60 second poll. |
| Partial fill | OCO quantity equals filled whole shares. On the fallback, the stop-market quantity equals filled whole shares. Cancel the leftover entry at 12:30 ET. Do not send a second entry for the remainder. |
| Quote stale or missing | Reject when the quote timestamp is missing or older than 15 seconds. Do not use a 5-minute historical bar as the live price. Stage A logs the reject. Stage B and Stage C send nothing. |
| Robinhood outage | Send nothing. Alert. Paper `run_paper_tick` continues. If a POST timed out, the bot looks up `idempotency_key` with `get_equity_orders` and, for an OCO, `get_advanced_orders` before any other place. If that lookup is also down, state is `unknown`. The app treats `unknown` as not filled and does not issue a new key. |
| Duplicate intent | Same `idempotency_key` returns the first result. The bot dedupes locally before it calls Robinhood. That holds whether or not `place_equity_order` or `place_advanced_order` honors `client_order_id` / `ref_id`. |
| OCO rejected, stop rejected, or cancel/sell race | If the OCO is rejected (a leg inside 0.25% of the market, or the two prices less than $0.10 apart), place one stop-market for the filled shares and let the app manage the target. If that stop is also confirmed down and the shares are still open, the app emits one market flatten for the filled shares. If the OCO or stop state is unknown, or a cancel is unacked, do not sell. Alert, and the owner flattens in the app. `cancel_advanced_order` cancels every OCO leg together. Do not leave one leg working. On the fallback, never stack a target sell on a live stop. |

---

## 10. Security

- The webhook secret and the webhook URL live only in `.env` on the Mac and in the Grok Bot secret store. They are not committed. `redact` already strips keys named like `api_key`, `authorization`, `token`, `access_token`, and `secret` from MCP audit rows. Account numbers are a separate ban: they do not belong in the repo, the intent log, the results file, or dashboard output.
- The dashboard stays on `127.0.0.1` (`scripts/run_dashboard.py` default). Do not bind a public host so a webhook or a results poller can be reached.
- Stock Bot is the only process that holds the Robinhood OAuth session.
- Fills and account snapshots live in the private GitHub repository `beachbobby45/ia-results`, readable only by the owner's account. They are not pasted into this repo's docs and they are not committed here. No account number is written in either repository.
- The local SQLite file stays local. `sync_account_snapshot` stores a role label (`agentic` or `other-N`), not a Robinhood account number.

---

## 11. Proposed pull requests

Stage A is split (2026-12-13). Increments that only read or mirror (`beachbobby45/ia-results`, the account-snapshot routine, the Account tab) may proceed. Increments that post an order webhook or call a review or place tool stay held until Bob approves that half. Each increment is off by default. None of them set `EXECUTION_LIVE`, edit LaunchAgents, edit `.env`, or change a threshold. One increment per pull request.

1. **Local intent log.** Build the JSON object from `propose_armed_plan` / the armed leg and append it to a local file. Flag default off. `stage` forced to `A`. No network.
2. **Webhook poster.** Sign and POST only when a flag is on. Default off. Dry-run writes the body locally and does not POST. Secret read from the environment, never from the repo.
3. **Results poller.** Read-only half; may proceed now. Read `orders.jsonl` and `account_snapshot.json` from `beachbobby45/ia-results` (a local fixture of those files is enough for the first cut) every 60 seconds and call `sync_account_snapshot` with a role label. Flag default off. No order tool. No account number in the rows.
4. **Stage A compare.** Read-only report of logged intents against gate-book paper fills (`ACCOUNT_GATE`). No orders. The order path, when Bob releases it, is review-only: `review_equity_order` and `review_advanced_order` (simulate, do not place). Not a held `place_equity_order` or `place_advanced_order`.
5. **Reject-rule fixtures.** Tests of the executor checks (0.10% band, 15-second quote age, clock, `cancel_by`, kill switch, settled cash, one-entry / $15,000 cap, duplicate key) against a fake transport. No live MCP call.
6. **Protection intents.** After a logged fill, record an `oco_exit` (sell, filled whole shares, 1.50% take-profit, 0.75% stop, `gfd`, `regular_hours`), plus the stop-market and `target_sell` used only when that OCO is rejected. Also record the standing `flatten` at 15:45 and `kill_flatten`: cancel the OCO, wait for the ack, then market-sell. Still not posted unless the webhook flag from increment 2 is on, and that flag stays off until Bob approves the order-webhook half.
7. **Stage B gate.** Refuse to mark an intent `stage=B` unless `assess_go_live` returns `paper_pass`, the environment stage flag is `B`, and trade approvals are recorded on. Default remains `A`. Does not set `EXECUTION_LIVE`.
8. **Stage C gate.** A separate flag, default off. Requires 14 calendar days of Stage B with no missed flatten, mismatched fill, or Risk Engine override, plus a second written go. A reset event zeros the day count. Stock Bot is still the only sender. Does not set `EXECUTION_LIVE`.
9. **Account tab mirror.** Part of the read-only half that may proceed now. Render the latest snapshot beside the paper ledger: portfolio value, buying power (display only), settled and unsettled cash, positions, open orders, fills, "as of", and the stale warning. Flag default off. Reads rows `sync_account_snapshot` already writes. Does not add columns in that increment. No account number on screen.

---

## 12. Open questions

Resolved on 2026-12-13:

1. The private results repository is `beachbobby45/ia-results`. It is private. Only the owner's account can read it. It holds `orders.jsonl` and `account_snapshot.json` only. This pull request does not create it.
2. Stage A, when the order-webhook half is released, is review-only. `review_equity_order` and `review_advanced_order` simulate and do not place. Stage A does not use a held place order. The order-webhook half itself stays held until Bob approves it. The read-only half (that repository, the account-snapshot routine, and the Account tab mirror) proceeds now.
3. The Agentic account is cash. It opened as limited margin by default, and Bob switched it to cash. Margin deselected is done. Trade approvals are on. The account is unfunded. Proposals placed while approvals are on expire at the end of the day. Agentic account settings are only fully available in the Robinhood mobile app: Agent Settings, via the connected agent, then Safety Controls.

Still open:

4. `MCP_TOOLS` has no separate index-quote tool. Name it if the bot is ever asked to fetch index quotes. Regime checks stay in the app. Gold and Level 2 stay out of scope.
5. Non-agentic accounts are labeled `other-1`, `other-2`, and so on until the owner sets friendly names in the bot secret store. Those names must not be account numbers.
