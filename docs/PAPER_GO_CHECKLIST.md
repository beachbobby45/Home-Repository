# Paper → Live written go checklist

Use this at the **Dec 2026 30/60/90 paper review** (target close **2026-12-31**).  
Nothing auto-deposits. Live RH requires **your written go** after the checks below.

The order path, if it is built later, is [ROBINHOOD_MCP_EXECUTION_DESIGN.md](ROBINHOOD_MCP_EXECUTION_DESIGN.md). That design does not change this checklist, and `EXECUTION_LIVE` stays 0.

---

## A. Daily Mac readiness (before each paper week)

**Before leaving the Mac unattended**, run one script until it prints `READY_UNATTENDED`:

```bash
cd ~/Home-Repository
./scripts/arm_unattended_mac.sh
```

Operator bar (no SMTP required): paper-worker + morning_prep loaded, sleep=0, macOS **banner** notifications, dashboard shows ranked list / #1 / paper trade log.

Manual checklist (same bar):

- [ ] `./scripts/arm_unattended_mac.sh` → `RESULT: READY_UNATTENDED`
- [ ] Repo on branch with Dec $15k paper scale (or `main` after merge)
- [ ] `./scripts/scale_paper_to_15k_mac.sh` applied once (books ~$15k; Oct–Nov history kept)
- [ ] `./scripts/doctor_paper_ready_mac.sh` — no FAIL items
- [ ] Dashboard LaunchAgent loaded → http://127.0.0.1:8080 opens
- [ ] Paper worker LaunchAgent loaded (`com.investment-agent.paper-worker`)
- [ ] Morning health LaunchAgent loaded (`com.investment-agent.health.morning`)
- [ ] Mac on AC with `sleep=0` (calendar jobs miss if the Mac sleeps)
- [ ] `.env` has `NOTIFY_*` + working `SMTP_*` (health + PAPER buy/sell emails)
- [ ] Smoke: forced health email reached inbox
- [ ] **STOP PROCESS** tested once: Stop → no new paper arms → Resume → arms resume

---

## B. Paper pass criteria — all required

Primary book = **gate_approved**. Also review **all_signals** and the zero-capital rank shadow.  
Sizing for Dec = **$15,000** (~**$225** net target / trade at 1.50%).

The dashboard scoreboard uses this bar. `paper_pass` is true only when every row passes. The old “30 fills and expectancy > 0” reading is kept on the payload as `legacy_paper_pass` and is not sufficient.

| # | Criterion | Pass? | Evidence |
|---|-----------|-------|----------|
| 1 | ≥ **50 filled** trades, with the count also shown against **100** | ☐ | Scoreboard `go_live.fills` |
| 2 | **90% lower bound** on expectancy per fill **> 0** (one-sided normal) | ☐ | `expectancy_lower_90` |
| 3 | **90% Wilson lower bound** on win rate **above break-even**, where break-even is `avg loss / (avg win + avg loss)` from the actual fills (~33.3% when winners are twice losers) | ☐ | `win_rate_lower_90` vs `break_even_win_rate` |
| 4 | Profit factor **≥ 1.3** | ☐ | Gross wins / gross losses |
| 5 | Gate book **beats the bootstrap random control at p < 0.10** | ☐ | `scripts/run_random_pick_control.py` |
| 6 | Max drawdown on the equity path **≤ 10%** | ☐ | Peak-to-trough of starting cash plus filled nets |
| 7 | **Positive week-over-week** slope of week-ending principal | ☐ | At least two ISO weeks |
| 8 | Ops clean: known session statuses only, kill switch off. Regulatory gate is settled cash (buying power is not deployable). The 5-trades/week count is an operator policy and defaults off (`OPERATOR_WEEKLY_DAY_TRADE_CAP`) | ☐ | Session log / cash ledger |
| 9 | Calendar date **on or after 2027-01-04** | ☐ | Not before the earliest live date |
| 10 | **Bob's written go** stored in app setting `bob_written_go` | ☐ | Empty until Bob writes it |

**Fail → do not deposit live $15k.** Fix tooling or extend paper. Nothing in this checklist changes Opportunity, Market Activity, confirmation, the 1.50%/0.75% exits, the $50 stop, or the Risk Engine limits.

---

## C. Written go for live seed (RH CASH $15,000)

Earliest sketch: **2027-01-04**. Still requires B = pass.  
Fresh seed — **not** a roll of paper equity. Mode stays **Paper** until this go.

- [ ] Section B all checked **Pass** (Dec 30/60/90 review)
- [ ] Dual-arm review done (gate vs all-signals) — gate remains primary
- [ ] STOP PROCESS re-tested after any code pull
- [ ] RH account type confirmed: **CASH / unlevered** (no borrow)
- [ ] Hard stop rule accepted: **−10% ($1,500)** → pause new arms + written review
- [ ] Same-day **EOD flatten** accepted (alert ~15:45 ET / RH ~15:50)
- [ ] SMTP paper trade emails off when live (`NOTIFY_PAPER_TRADES=0`) — use RH app for fills
- [ ] RH API/MCP creds provided and dry-run sync OK
- [ ] Operator statement (fill in):

> I reviewed the Dec paper evidence on ________ (date). Gate book meets §5.2 at $15k sizing.  
> I authorize live seed of **$15,000 CASH** on/after **2027-01-04** (or ________).  
> Signature / initials: ________

---

## D. Later capital — not automatic

No staged auto-ladder. Any add after the $15k seed needs:

- [ ] Evidence + written go for that amount
- [ ] Live expectancy still positive after costs
- [ ] No unresolved hard-stop breach
- [ ] RH ↔ dashboard reconcile clean

---

## E. Mode reminder

Dashboard mode dropdown: keep **Paper** through December. Flip to **Live** only on/after the written go in section C.
