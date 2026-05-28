"""Fetch sector/industry/market-cap info from yfinance.

Caches results in ticker_sectors table. Each ticker is fetched at most once
per week to limit API calls. Failures are recorded so we don't retry
delisted/invalid tickers repeatedly.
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

# Refresh sector data weekly
SECTOR_REFRESH_DAYS = 7

# Rate limit (yfinance is fragile; go slow)
REQUEST_DELAY_SEC = 0.5


def needs_refresh(conn, ticker):
    """True if we should fetch this ticker now."""
    row = conn.execute(
        "SELECT fetched_ts, fetch_status FROM ticker_sectors WHERE ticker=?",
        (ticker,)
    ).fetchone()
    if not row:
        return True
    fetched_ts, status = row
    if status == 'not_found':
        # Don't retry delisted/invalid more than once a month
        try:
            ts = datetime.fromisoformat(fetched_ts)
            return datetime.now() - ts > timedelta(days=30)
        except Exception:
            return True
    try:
        ts = datetime.fromisoformat(fetched_ts)
        return datetime.now() - ts > timedelta(days=SECTOR_REFRESH_DAYS)
    except Exception:
        return True


def fetch_one_ticker(ticker):
    """Returns dict with company_name, sector, industry, market_cap, status."""
    try:
        t = yf.Ticker(ticker)
        info = t.info
        # yfinance returns {} or {'trailingPegRatio': None} for invalid tickers
        if not info or not info.get('longName'):
            return {
                'company_name': None, 'sector': None,
                'industry': None, 'market_cap': None,
                'status': 'not_found'
            }
        return {
            'company_name': info.get('longName') or info.get('shortName'),
            'sector':       info.get('sector'),
            'industry':     info.get('industry'),
            'market_cap':   info.get('marketCap'),
            'status':       'ok'
        }
    except Exception as e:
        logger.warning(f"  {ticker}: fetch failed - {type(e).__name__}: {e}")
        return {
            'company_name': None, 'sector': None,
            'industry': None, 'market_cap': None,
            'status': 'error'
        }


def enrich_all(tickers=None, verbose=True):
    """Fetch sector info for all tickers in insider_trades + congressional_trades.

    If tickers is None, fetches all unique tickers from the trades tables.
    Returns (added, refreshed, errors).
    """
    conn = sqlite3.connect(str(DB_PATH))

    if tickers is None:
        cur = conn.execute("""
            SELECT DISTINCT ticker FROM (
                SELECT ticker FROM insider_trades WHERE ticker IS NOT NULL
                                                    AND ticker != ''
                UNION
                SELECT ticker FROM congressional_trades WHERE ticker IS NOT NULL
                                                          AND ticker != ''
            )
            ORDER BY ticker
        """)
        tickers = [row[0] for row in cur.fetchall()]

    total = len(tickers)
    if verbose:
        print(f"Enriching {total} tickers ...")

    added = 0
    refreshed = 0
    errors = 0
    skipped = 0

    for i, ticker in enumerate(tickers, 1):
        if not needs_refresh(conn, ticker):
            skipped += 1
            continue

        result = fetch_one_ticker(ticker)

        now = datetime.now().isoformat()
        existing = conn.execute(
            "SELECT 1 FROM ticker_sectors WHERE ticker=?", (ticker,)
        ).fetchone()

        if existing:
            conn.execute("""
                UPDATE ticker_sectors
                SET company_name=?, sector=?, industry=?, market_cap=?,
                    fetched_ts=?, fetch_status=?
                WHERE ticker=?
            """, (result['company_name'], result['sector'],
                  result['industry'], result['market_cap'],
                  now, result['status'], ticker))
            refreshed += 1
        else:
            conn.execute("""
                INSERT INTO ticker_sectors
                  (ticker, company_name, sector, industry, market_cap,
                   fetched_ts, fetch_status)
                VALUES (?,?,?,?,?,?,?)
            """, (ticker, result['company_name'], result['sector'],
                  result['industry'], result['market_cap'],
                  now, result['status']))
            added += 1

        if result['status'] == 'error':
            errors += 1

        if i % 25 == 0:
            conn.commit()
            if verbose:
                print(f"  [{i}/{total}] added={added} refreshed={refreshed} "
                      f"skipped={skipped} errors={errors}")

        time.sleep(REQUEST_DELAY_SEC)

    conn.commit()
    conn.close()

    if verbose:
        print(f"Done: added={added} refreshed={refreshed} "
              f"skipped={skipped} errors={errors}")
    return added, refreshed, errors


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(ROOT))
    enrich_all(verbose=True)
