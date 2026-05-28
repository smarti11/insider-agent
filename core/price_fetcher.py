"""Fetch historical close prices needed for portfolio performance calc.

For each (ticker, transaction_date) pair in trades, fetch the closing price
on that date. Also fetch the most recent close to compute current return.

Uses yfinance batch downloads where possible to minimize API calls.
"""

import logging
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import yfinance as yf

ROOT = Path(__file__).parent.parent
DB_PATH = ROOT / "db" / "insider.db"

logger = logging.getLogger(__name__)

REQUEST_DELAY_SEC = 0.3


def parse_date_to_iso(date_str):
    """Convert various date formats to YYYY-MM-DD."""
    if not date_str:
        return None
    # Already ISO?
    if len(date_str) == 10 and date_str[4] == '-':
        return date_str
    # MM/DD/YYYY?
    if '/' in date_str:
        parts = date_str.split('/')
        if len(parts) == 3:
            m, d, y = parts
            return f"{y}-{int(m):02d}-{int(d):02d}"
    return None


def get_needed_pairs(conn, lookback_days=365):
    """Return set of (ticker, iso_date) we need prices for."""
    cutoff = (datetime.now() - timedelta(days=lookback_days)).date().isoformat()
    needed = set()

    # Congressional trades - dates are M/D/YYYY
    for row in conn.execute("""
        SELECT DISTINCT ticker, transaction_date
        FROM congressional_trades
        WHERE ticker IS NOT NULL AND ticker != ''
          AND transaction_date IS NOT NULL
    """):
        ticker, date_str = row
        iso = parse_date_to_iso(date_str)
        if iso and iso >= cutoff:
            needed.add((ticker, iso))

    # Insider trades - check the column name
    cur = conn.execute("PRAGMA table_info(insider_trades)")
    cols = [c[1] for c in cur.fetchall()]
    date_col = None
    for candidate in ('transaction_date', 'trade_date', 'filing_date'):
        if candidate in cols:
            date_col = candidate
            break

    if date_col:
        for row in conn.execute(f"""
            SELECT DISTINCT ticker, {date_col}
            FROM insider_trades
            WHERE ticker IS NOT NULL AND ticker != ''
              AND {date_col} IS NOT NULL
        """):
            ticker, date_str = row
            iso = parse_date_to_iso(date_str)
            if iso and iso >= cutoff:
                needed.add((ticker, iso))

    return needed


def already_have(conn, ticker, iso_date):
    row = conn.execute(
        "SELECT 1 FROM ticker_prices WHERE ticker=? AND price_date=?",
        (ticker, iso_date)
    ).fetchone()
    return row is not None


def fetch_ticker_history(ticker, start_date, end_date):
    """Fetch daily close prices for a ticker over a date range.

    Returns dict {iso_date: close_price} or empty dict on failure.
    """
    try:
        t = yf.Ticker(ticker)
        hist = t.history(start=start_date, end=end_date, auto_adjust=False)
        if hist is None or len(hist) == 0:
            return {}
        return {
            d.strftime('%Y-%m-%d'): float(row['Close'])
            for d, row in hist.iterrows()
            if row.get('Close') is not None
        }
    except Exception as e:
        logger.warning(f"  {ticker}: history fetch failed - {type(e).__name__}: {e}")
        return {}


def fetch_all_prices(verbose=True):
    """Fetch close prices for every (ticker, date) pair we need.

    Strategy: For each ticker, fetch one big history range that covers all
    its needed dates plus extra for "current price." More efficient than
    one-at-a-time.
    """
    conn = sqlite3.connect(str(DB_PATH))

    needed = get_needed_pairs(conn, lookback_days=400)
    if verbose:
        print(f"Need prices for {len(needed)} (ticker, date) pairs")

    # Group by ticker
    by_ticker = {}
    for ticker, iso_date in needed:
        by_ticker.setdefault(ticker, []).append(iso_date)

    # Also need "today" prices for return calculation
    # We'll fetch each ticker from earliest_needed_date through today
    today_iso = datetime.now().date().isoformat()

    total_tickers = len(by_ticker)
    fetched_prices = 0
    skipped_tickers = 0
    errored = 0

    for i, (ticker, dates) in enumerate(sorted(by_ticker.items()), 1):
        # Check what we still need (idempotency)
        still_needed = [d for d in dates if not already_have(conn, ticker, d)]
        if not still_needed and already_have(conn, ticker, today_iso):
            skipped_tickers += 1
            continue

        # Fetch from earliest needed date to today
        earliest = min(still_needed) if still_needed else today_iso
        # Pad start date by a few days (markets closed weekends/holidays)
        start = (datetime.fromisoformat(earliest) - timedelta(days=5)).date().isoformat()
        end = (datetime.now().date() + timedelta(days=1)).isoformat()

        history = fetch_ticker_history(ticker, start, end)

        if not history:
            errored += 1
            time.sleep(REQUEST_DELAY_SEC)
            continue

        # Insert every fetched close into ticker_prices
        now = datetime.now().isoformat()
        for date_iso, close in history.items():
            conn.execute("""
                INSERT OR IGNORE INTO ticker_prices
                  (ticker, price_date, close_price, fetched_ts)
                VALUES (?,?,?,?)
            """, (ticker, date_iso, close, now))
            fetched_prices += 1

        if i % 25 == 0:
            conn.commit()
            if verbose:
                print(f"  [{i}/{total_tickers}] prices={fetched_prices} "
                      f"skipped_tickers={skipped_tickers} errored={errored}")

        time.sleep(REQUEST_DELAY_SEC)

    conn.commit()
    conn.close()

    if verbose:
        print(f"Done: prices_inserted={fetched_prices} "
              f"skipped_tickers={skipped_tickers} errored={errored}")
    return fetched_prices, skipped_tickers, errored


def nearest_price_on_or_after(conn, ticker, iso_date, max_lookforward=5):
    """Find close price for ticker on iso_date, or up to N trading days after.

    Markets are closed weekends/holidays, so we need to look forward a few days.
    """
    row = conn.execute("""
        SELECT close_price FROM ticker_prices
        WHERE ticker=? AND price_date >= ? AND price_date <= ?
        ORDER BY price_date ASC LIMIT 1
    """, (ticker, iso_date,
          (datetime.fromisoformat(iso_date) +
           timedelta(days=max_lookforward)).date().isoformat()
    )).fetchone()
    return row[0] if row else None


def latest_price(conn, ticker):
    """Most recent close price for ticker."""
    row = conn.execute("""
        SELECT close_price FROM ticker_prices
        WHERE ticker=?
        ORDER BY price_date DESC LIMIT 1
    """, (ticker,)).fetchone()
    return row[0] if row else None


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(ROOT))
    fetch_all_prices(verbose=True)
