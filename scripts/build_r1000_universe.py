#!/usr/bin/env python3
"""Refresh universe/r1000.txt from iShares Russell 1000 ETF (IWB) holdings.

Phase B overnight universe (~1,000 liquid US names + SPY/DIA/QQQ).
Free-tier friendly — static file refresh weekly; Stage 0 ADV$ ≥ $5M still applies.
"""

from __future__ import annotations

import csv
import io
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "universe" / "r1000.txt"

# iShares ajax CSV for IWB (Russell 1000 ETF)
IWB_CSV_URL = (
    "https://www.ishares.com/us/products/239707/ishares-russell-1000-etf/"
    "1467271812596.ajax?fileType=csv&fileName=IWB_holdings&dataType=fund"
)

_TICKER_RE = re.compile(r"^[A-Z]{1,5}(-[A-Z])?$")


def _normalize_ticker(raw: str) -> str | None:
    t = raw.strip().strip('"').upper()
    if not t or t in {"-", "TICKER"}:
        return None
    if t.startswith("THE ") or "BLACKROCK" in t:
        return None
    # "BRK B" / "BRK.B" → BRK-B
    t = re.sub(r"\s+", "-", t.replace(".", "-"))
    if not _TICKER_RE.match(t):
        return None
    return t


def fetch_r1000_symbols(*, url: str = IWB_CSV_URL, timeout: float = 45.0) -> list[str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; investment-agent/1.0)",
            "Accept": "text/csv,text/plain,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    start = 0
    for i, line in enumerate(lines):
        if line.startswith('"Ticker"') or line.startswith("Ticker,"):
            start = i
            break
    reader = csv.DictReader(io.StringIO("\n".join(lines[start:])))
    symbols: list[str] = []
    seen: set[str] = set()
    for row in reader:
        asset = (row.get("Asset Class") or "").strip().strip('"')
        typ = (row.get("Type") or "").strip().strip('"')
        if asset.lower() != "equity":
            continue
        if typ and typ.upper() != "EQUITY":
            continue
        sym = _normalize_ticker(row.get("Ticker") or "")
        if not sym or sym in seen:
            continue
        seen.add(sym)
        symbols.append(sym)

    for etf in ("SPY", "DIA", "QQQ"):
        if etf not in seen:
            symbols.insert(0, etf)
            seen.add(etf)
    return symbols


def write_r1000_file(path: Path | None = None, *, symbols: list[str] | None = None) -> int:
    target = path or OUT
    tickers = symbols if symbols is not None else fetch_r1000_symbols()
    lines = [
        "# Russell 1000–class liquid US (IWB holdings) + regime ETFs (SPY/DIA/QQQ)",
        "# Source: iShares Russell 1000 ETF (IWB) holdings CSV",
        "# Refresh: PYTHONPATH=src python3 scripts/build_r1000_universe.py",
        "# Overnight Stage 0 ADV$ floor for this preset: $5M (stricter than live Step 3 $2M)",
        *tickers,
    ]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(tickers)


def main() -> None:
    count = write_r1000_file()
    print(f"Wrote {count} tickers to {OUT}")
    sys.exit(0)


if __name__ == "__main__":
    main()
