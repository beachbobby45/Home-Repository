# Paper fill honesty

Paper results are only useful if a win could have happened in that order. The default simulator (`rules="honest"`) follows the policy in `HONEST_FILL_POLICY` inside `execution/paper_sim.py`.

## Same-bar target

`exit_target_same_bar_as_fill` meant one 5-minute bar traded through the limit and also printed the target. The order of those prints is not in the bar. Honest rules:

1. If 1-minute bars were passed in (the paper worker asks Yahoo for them unless `--no-1m`), walk those minutes. A target on a later minute than the fill counts. A target on the same minute as the fill does not.
2. With no 1-minute bars, a stop on that bar (alone or together with the target) is stop-first.
3. A target with no stop on the fill bar is not a win. The exit is the next bar that hits the stop or the target, or the session close.

`rules="legacy"` still reproduces the old same-bar win so `scripts/rescore_paper_fills.py` can show old versus new.

## Entry window

`ENTRY_WINDOW_ET` is `10:00–14:30`. Standard entries fill only inside that window, and the pullback limit still cancels at 12:30 ET. Opening Drive is not folded into that window. Pass `entry_type="opening_drive"` (or set `opening_drive_eligible` on the paper signal) to allow a fill from 9:35 until 9:46 ET only.

## Pullback from above

A limit buy is a pullback. The fill bar has to open strictly above the limit and then reach it (`low <= limit` in touch mode, `low < limit` in trade-through). A bar that opens at or below the limit is skipped. That includes the 10:00 ET bar when the stock has already fallen through the buy and the stop between 09:30 and 10:00. Skipping it is what keeps a paper fill from buying a falling knife and gap-stopping past the $50 stop-risk cap. If a later bar opens back above the limit and pulls back through it by 12:30 ET, that bar can still fill. Opening Drive uses the same open-above-limit check inside 09:35–09:46 ET. `rules="legacy"` does not use this guard, so old fills can be resimulated the way they were booked. It still has no entry window, no slippage, and the old same-bar target win.

## Costs

Stops that open through the stop price fill at that open. Every fill then pays 1.5 bps of adverse slippage (the midpoint of 1–2 bps), rounded to the worse cent. Sell fees are the Robinhood regulatory schedule in `finance.py` (SEC, FINRA TAF from 2027-01-01, CAT). Nothing here changes the 1.50% target, the 0.75% stop, or the $50 stop-risk cap.
