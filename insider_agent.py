"""Insider-agent main loop.

Runs continuously, fetching new SEC Form 4 filings periodically.
Designed to run as a background process like racing-agent.

Usage:
    python3 insider_agent.py

Logs to logs/insider_agent.log
"""

import logging
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

# Logging
log_path = ROOT / "logs" / "insider_agent.log"
log_path.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(str(log_path)),
        logging.StreamHandler(sys.stdout),
    ]
)
logger = logging.getLogger(__name__)

from core.sec_fetcher import fetch_date
from core.house_fetcher import fetch_year_ptrs
from core.senate_fetcher import fetch_recent_ptrs  # efdsearch fallback
from core.senate_quiver_fetcher import fetch_senate_quiver  # primary
from datetime import date

# How often to check for new SEC filings (minutes)
FETCH_INTERVAL_MIN = 60

# How many recent days of SEC data to refresh per cycle (catches late filings/amendments)
LOOKBACK_DAYS = 3

# How often to refresh House congressional data (full re-fetch of current year + previous year)
HOUSE_REFRESH_DAYS = 1

# Track when we last did a House refresh
LAST_HOUSE_REFRESH_FILE = ROOT / ".last_house_refresh"
LAST_SENATE_REFRESH_FILE = ROOT / ".last_senate_refresh"  # SENATE_WIRED
LAST_EFD_CHECK_FILE = ROOT / ".last_efd_check"  # weekly efdsearch liveness probe


def is_market_day(date_obj):
    """Crude check: weekday and not a federal holiday (basic check, not exhaustive)."""
    return date_obj.weekday() < 5



def maybe_refresh_house():
    """Check if House data needs refreshing (daily) and run if so."""
    today = date.today().isoformat()
    last = ""
    if LAST_HOUSE_REFRESH_FILE.exists():
        last = LAST_HOUSE_REFRESH_FILE.read_text().strip()
    if last == today:
        return 0  # already refreshed today

    logger.info("=== HOUSE REFRESH STARTING ===")
    logger.info(f"Last refresh: {last or 'never'}, today: {today}")

    total_added = 0
    current_year = date.today().year
    for year in [current_year, current_year - 1]:
        try:
            added, skipped, errors = fetch_year_ptrs(year, max_filings=None, verbose=False)
            logger.info(f"  House {year}: +{added} new, {skipped} dup, {errors} err")
            total_added += added
        except Exception as e:
            logger.error(f"  House {year}: FAILED - {e}")

    LAST_HOUSE_REFRESH_FILE.write_text(today)
    logger.info(f"=== HOUSE REFRESH DONE: {total_added} new transactions ===")

    if total_added > 0:
        flag = ROOT / ".regen_now"
        flag.touch()
        logger.info("Regen flag touched after House refresh")

    return total_added


def _efd_due() -> bool:
    """Return True if efdsearch hasn't been probed in the last 7 days."""
    if not LAST_EFD_CHECK_FILE.exists():
        return True
    try:
        last = date.fromisoformat(LAST_EFD_CHECK_FILE.read_text().strip())
        return (date.today() - last).days >= 7
    except ValueError:
        return True


def maybe_refresh_senate():
    """Check if Senate data needs refreshing (daily) and run if so.

    Primary source: Quiver Quantitative /live/ endpoint (requires paid token).
      - If no token configured: no-op, returns 0, gate left open for next cycle.
      - If token present: attempt fetch; errors=0 stamps gate, errors=1 retries.

    Fallback: efdsearch.senate.gov direct scraper.
      - Probed at most once per week (currently in maintenance).
      - If efdsearch returns data it stamps the gate; otherwise gate stays open.

    Gate rule: LAST_SENATE_REFRESH_FILE stamped ONLY on genuine success (errors=0).
    """
    today = date.today().isoformat()
    last = ""
    if LAST_SENATE_REFRESH_FILE.exists():
        last = LAST_SENATE_REFRESH_FILE.read_text().strip()
    if last == today:
        return 0  # already refreshed today

    logger.info("=== SENATE REFRESH STARTING ===")
    logger.info(f"Last refresh: {last or 'never'}, today: {today}")

    added = 0
    errors = 1  # default: no source attempted

    # --- Primary: Quiver (no-ops cleanly when token absent) ---
    try:
        added, skipped, errors = fetch_senate_quiver(days_back=90, verbose=True)
        logger.info(f"  Senate Quiver: +{added} new, {skipped} dup/skip, {errors} err")
    except Exception as e:
        logger.warning(f"  Senate Quiver exception: {e}")
        errors = 1

    # --- Fallback: efdsearch — weekly liveness probe ---
    if errors != 0 and _efd_due():
        logger.info("  Probing efdsearch (weekly check — currently in maintenance)")
        LAST_EFD_CHECK_FILE.write_text(today)
        try:
            added, skipped, ef_errors = fetch_recent_ptrs(
                days_back=90, max_filings=None, verbose=False
            )
            logger.info(
                f"  Senate efdsearch: +{added} new, {skipped} dup, {ef_errors} err"
            )
            errors = ef_errors
        except Exception as e:
            logger.warning(f"  Senate efdsearch exception: {e}")
            errors = 1
    elif errors != 0:
        logger.info("  efdsearch skipped (checked within last 7 days)")

    # --- Gate: stamp only on genuine success ---
    if errors == 0:
        LAST_SENATE_REFRESH_FILE.write_text(today)
        logger.info(f"=== SENATE REFRESH DONE: {added} new transactions ===")
        if added > 0:
            flag = ROOT / ".regen_now"
            flag.touch()
            logger.info("Regen flag touched after Senate refresh")
    else:
        logger.info(
            "=== SENATE REFRESH: no source available — will retry next cycle ==="
        )

    return added


def run_cycle():
    """One fetch cycle — pulls last few days of filings."""
    today = datetime.now()
    start = time.time()
    
    dates_to_fetch = []
    for i in range(LOOKBACK_DAYS):
        d = today - timedelta(days=i)
        if is_market_day(d):
            dates_to_fetch.append(d)
    
    logger.info(f"Cycle start: checking {len(dates_to_fetch)} day(s)")
    
    # Daily House refresh (no-op if already done today)
    try:
        maybe_refresh_house()
        maybe_refresh_senate()  # SENATE_WIRED
    except Exception as e:
        logger.error(f"House refresh failed: {e}", exc_info=True)
    
    total_added = 0
    for d in dates_to_fetch:
        date_str = d.strftime("%Y-%m-%d")
        try:
            added, skipped, errors = fetch_date(d, max_filings=None, verbose=False)
            total_added += added
            logger.info(f"  {date_str}: +{added} new, {skipped} dup, {errors} err")
        except Exception as e:
            logger.error(f"  {date_str}: FAILED - {e}")
    
    elapsed = time.time() - start
    logger.info(f"Cycle done: {total_added} new transactions in {elapsed:.0f}s")

    # Touch regen flag so dashboard rebuilds
    if total_added > 0:
        flag = ROOT / ".regen_now"
        flag.touch()
        logger.info(f"Regen flag touched: {flag}")

    return total_added


def main():
    logger.info("=" * 60)
    logger.info("INSIDER-AGENT STARTING")
    logger.info(f"Fetch interval: {FETCH_INTERVAL_MIN} min")
    logger.info(f"Lookback: {LOOKBACK_DAYS} day(s)")
    logger.info("=" * 60)
    
    while True:
        try:
            run_cycle()
        except Exception as e:
            logger.error(f"Cycle exception: {e}", exc_info=True)
        
        sleep_s = FETCH_INTERVAL_MIN * 60
        logger.info(f"Sleeping {FETCH_INTERVAL_MIN} min until next cycle")
        time.sleep(sleep_s)


if __name__ == "__main__":
    main()
