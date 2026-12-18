"""NYSE full-day holidays for the cash-account settlement calendar.

Weekends are always skipped. The sets below are the regular full-day closures
for 2026 and 2027 (observed days when the holiday falls on a weekend). Early
closes are not treated as holidays. A date that is not listed is a trading day
if it is a weekday.
"""

from __future__ import annotations

from datetime import date, timedelta

# NYSE full-day closures. Independence Day, Juneteenth, and Christmas use the
# observed weekday when the holiday itself is a Saturday or Sunday.
NYSE_HOLIDAYS_2026 = frozenset(
    {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
    }
)
NYSE_HOLIDAYS_2027 = frozenset(
    {
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),
        date(2027, 5, 31),
        date(2027, 6, 18),
        date(2027, 7, 5),
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),
    }
)
NYSE_HOLIDAYS = NYSE_HOLIDAYS_2026 | NYSE_HOLIDAYS_2027


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in NYSE_HOLIDAYS


def next_trading_day(session_date: date | str) -> date:
    """Next NYSE session after ``session_date`` (T+1, skipping weekends and holidays)."""
    if isinstance(session_date, str):
        day = date.fromisoformat(session_date[:10])
    else:
        day = session_date
    nxt = day + timedelta(days=1)
    while not is_trading_day(nxt):
        nxt += timedelta(days=1)
    return nxt
