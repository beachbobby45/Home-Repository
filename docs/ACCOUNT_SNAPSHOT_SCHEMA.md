# Account snapshot schema

Approved by Bob on 2026-12-13. This is the file Stock Bot writes to the private repository `beachbobby45/ia-results` as `account_snapshot.json`. The app clones that repository with the Mac's existing git credentials (`scripts/pull_ia_results.sh`). It does not add a token. It does not place orders. `EXECUTION_LIVE` stays `0`.

The paper worker's existing 60-second loop pulls with `git pull --ff-only` (or clones if the directory is missing) and then loads the file. A missing repository is a logged warning. A missing or invalid file does not crash the worker or the dashboard. The dashboard stays on `127.0.0.1` and only reads the rows already stored.

Path: `IA_RESULTS_DIR` (default `~/ia-results`) / `account_snapshot.json`.

No personal data. No legal names, SSN, date of birth, address, email, or phone. No full account number. `account_last4` is exactly four digits. Any account-number field longer than four digits is refused and nothing from that file is stored.

## Top level

| Field | Rule |
| --- | --- |
| `schema_version` | Integer `1`. |
| `as_of` | ISO-8601 timestamp with a timezone, stored as UTC. |
| `source` | Exactly `robinhood_mcp`. |
| `accounts` | Array. May be empty. |
| `example` | Optional boolean. Fixtures set `true`. Live files omit it. |
| `label` | Optional string. The example fixture uses `example data`. |

The same `as_of` loaded again does not insert another balance, position batch, or value-history row.

## Account

| Field | Rule |
| --- | --- |
| `account_last4` | Exactly four digits. Shown as `····` plus those digits. |
| `nickname` | Short label such as `Agentic` or `Individual`. Not a person's name. |
| `type` | `cash`, `limited_margin`, or `margin`. |
| `is_agentic` | Boolean. The trading account. Listed first. Stored under the role id `agentic`, never under an account number. |
| `is_default` | Boolean. The individual account. Shown read-only. Stored under the role id `default` when it is not the agentic account. |
| `balances` | Object below. |
| `positions` | Array below. May be empty. |
| `orders` | Recent orders, newest first. The reader also sorts by `created_at` descending. |
| `value_history` | Array of `{ts, portfolio_value}`. `ts` is an ISO timestamp with a timezone. |

Other accounts use the role id `other-` plus the four digits. That id is not an account number.

## Balances

`portfolio_value`, `equity`, `cash`, `settled_cash`, `unsettled_cash`, `buying_power`. All numbers. Buying power is displayed and is not used for sizing.

## Position

`symbol`, `quantity`, `avg_cost`, `last_price`, `market_value`, `day_return_dollars`, `day_return_pct`, `total_return_dollars`, `total_return_pct`.

Return fields may be null. A null renders as a blank, and the app does not estimate it. Percents are percent points: `1.25` means +1.25%.

## Order

`order_id`, `symbol`, `side` (`buy` or `sell`), `type`, `quantity`, `filled_quantity`, `avg_fill_price`, `limit_price`, `stop_price`, `state`, `created_at`, `updated_at`.

Prices may be null. `order_id` may be a long broker id. It is not an account number.

## Stale and empty

The Account tab header is `Robinhood as of <time ET>`.

The snapshot is stale when `as_of` is older than 10 minutes from 9:30 to 16:00 ET on a trading day (weekends and NYSE full-day holidays use the off-hours rule), or older than 2 hours otherwise. The last figures stay on screen with a STALE warning.

When no snapshot has been stored, the panel says `Awaiting first Robinhood snapshot`. It does not show zeros.

## Example

`tests/fixtures/account_snapshot_example.json` is example data, not a live account.
