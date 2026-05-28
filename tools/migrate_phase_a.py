"""Phase A migration: cross-stream convergence + portfolio leaderboard.

This is a comprehensive enhancement that adds:

1. Two new tables: ticker_sectors and ticker_prices
2. Two new enricher modules: sector_enricher.py and price_fetcher.py
3. New dashboard sections with convergence analytics:
   - LONG CONVERGENCE (high conviction)  -- insiders + Congress both buying
   - LONG SIGNALS (medium conviction)    -- one stream very strong
   - SHORT WATCH                          -- both streams selling (with caveat)
   - SECTOR HEATMAP                       -- GICS sector roll-up
   - TOP HOUSE PORTFOLIOS (365d est.)    -- member performance leaderboard
   - TOP SENATE PORTFOLIOS (365d est.)   -- (empty until Senate data arrives)
4. Existing sections collapsed by default using native <details> HTML

Migration is broken into independent stages. If any stage fails, run again
to resume from where it stopped. All operations are idempotent.

Run from insider-agent root:
    venv/bin/python3 tools/migrate_phase_a.py
"""

import logging
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

DB_PATH = ROOT / "db" / "insider.db"
BUILDER_FILE = ROOT / "dashboard" / "builder.py"
CORE_DIR = ROOT / "core"

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("phase_a")


def backup(path: Path, suffix: str = "") -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = path.with_suffix(path.suffix + f".bak.{stamp}{suffix}")
    shutil.copy2(path, bak)
    logger.info(f"  Backup: {path.name} -> {bak.name}")
    return bak


# =========================================================================
# STAGE 1: Schema
# =========================================================================

def stage_1_schema():
    logger.info("=" * 60)
    logger.info("STAGE 1: Create ticker_sectors and ticker_prices tables")
    logger.info("=" * 60)

    with sqlite3.connect(DB_PATH) as conn:
        # Check if already done
        existing = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}

        if 'ticker_sectors' in existing and 'ticker_prices' in existing:
            logger.info("  Tables already exist; skipping")
            return

        conn.executescript("""
            CREATE TABLE IF NOT EXISTS ticker_sectors (
                ticker        TEXT PRIMARY KEY,
                company_name  TEXT,
                sector        TEXT,
                industry      TEXT,
                market_cap    REAL,
                fetched_ts    TEXT,
                fetch_status  TEXT
            );

            CREATE TABLE IF NOT EXISTS ticker_prices (
                ticker        TEXT NOT NULL,
                price_date    TEXT NOT NULL,
                close_price   REAL,
                fetched_ts    TEXT,
                PRIMARY KEY (ticker, price_date)
            );

            CREATE INDEX IF NOT EXISTS idx_ticker_prices_ticker
              ON ticker_prices(ticker);
            CREATE INDEX IF NOT EXISTS idx_ticker_sectors_sector
              ON ticker_sectors(sector);
        """)
        conn.commit()

    logger.info("  Tables created")


# =========================================================================
# STAGE 2: Sector enricher module
# =========================================================================

SECTOR_ENRICHER_SRC = '''"""Fetch sector/industry/market-cap info from yfinance.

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
'''


def stage_2_sector_module():
    logger.info("=" * 60)
    logger.info("STAGE 2: Create sector_enricher module")
    logger.info("=" * 60)

    path = CORE_DIR / "sector_enricher.py"
    if path.exists():
        existing = path.read_text()
        if 'def enrich_all' in existing:
            logger.info("  Module already exists; skipping")
            return

    path.write_text(SECTOR_ENRICHER_SRC)

    # Syntax check
    import ast
    ast.parse(path.read_text())
    logger.info(f"  Wrote {path.name} ({len(SECTOR_ENRICHER_SRC)} bytes)")


# =========================================================================
# STAGE 3: Price fetcher module
# =========================================================================

PRICE_FETCHER_SRC = '''"""Fetch historical close prices needed for portfolio performance calc.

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
'''


def stage_3_price_module():
    logger.info("=" * 60)
    logger.info("STAGE 3: Create price_fetcher module")
    logger.info("=" * 60)

    path = CORE_DIR / "price_fetcher.py"
    if path.exists():
        existing = path.read_text()
        if 'def fetch_all_prices' in existing:
            logger.info("  Module already exists; skipping")
            return

    path.write_text(PRICE_FETCHER_SRC)

    import ast
    ast.parse(path.read_text())
    logger.info(f"  Wrote {path.name} ({len(PRICE_FETCHER_SRC)} bytes)")


# =========================================================================
# Main
# =========================================================================

def main():
    logger.info("PHASE A MIGRATION - STAGES 1-3 (schema + modules)")
    logger.info("")

    backup(DB_PATH, suffix="_phaseA")

    stage_1_schema()
    stage_2_sector_module()
    stage_3_price_module()

    logger.info("")
    logger.info("=" * 60)
    logger.info("STAGES 1-3 COMPLETE")
    logger.info("=" * 60)
    logger.info("")
    logger.info("Next: run the enrichment scripts manually (long-running):")
    logger.info("")
    logger.info("  # Step A: Fetch sectors (~25 min for 2,612 tickers)")
    logger.info("  cd ~/Documents/insider-agent && venv/bin/python3 -m core.sector_enricher")
    logger.info("")
    logger.info("  # Step B: Fetch prices (~30 min)")
    logger.info("  cd ~/Documents/insider-agent && venv/bin/python3 -m core.price_fetcher")
    logger.info("")
    logger.info("Then run STAGES 4-5 (analytics queries + dashboard) in a")
    logger.info("separate migration script (migrate_phase_a_dashboard.py).")
    logger.info("This split is intentional so we don't risk the dashboard")
    logger.info("breaking if a long-running enrichment fails partway.")


if __name__ == "__main__":
    main()
