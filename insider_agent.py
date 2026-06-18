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
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from config.settings import (
    FETCH_INTERVAL_MIN,
    LOOKBACK_DAYS,
    EFD_CHECK_DAYS,
    LAST_HOUSE_REFRESH_FILE,
    LAST_SENATE_REFRESH_FILE,
    LAST_EFD_CHECK_FILE,
    REGEN_FLAG,
)
from core.sec_fetcher import fetch_date
from core.house_fetcher import fetch_year_ptrs
from core.senate_fetcher import fetch_recent_ptrs
from core.senate_quiver_fetcher import fetch_senate_quiver
from db.database import init_schema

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


def maybe_refresh_house() -> int:
    """Daily House PTR refresh — no-op if already done today."""
    today = date.today().isoformat()
    last = LAST_HOUSE_REFRESH_FILE.read_text().strip() if LAST_HOUSE_REFRESH_FILE.exists() else ""
    if last == today:
        return 0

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
        REGEN_FLAG.touch()
        logger.info("Regen flag touched after House refresh")

    return total_added


def _efd_due() -> bool:
    if not LAST_EFD_CHECK_FILE.exists():
        return True
    try:
        last = date.fromisoformat(LAST_EFD_CHECK_FILE.read_text().strip())
        return (date.today() - last).days >= EFD_CHECK_DAYS
    except ValueError:
        return True


def maybe_refresh_senate() -> int:
    """Daily Senate refresh — stamps gate only on genuine success."""
    today = date.today().isoformat()
    last = LAST_SENATE_REFRESH_FILE.read_text().strip() if LAST_SENATE_REFRESH_FILE.exists() else ""
    if last == today:
        return 0

    logger.info("=== SENATE REFRESH STARTING ===")
    logger.info(f"Last refresh: {last or 'never'}, today: {today}")

    added = 0
    errors = 1

    try:
        added, skipped, errors = fetch_senate_quiver(days_back=90, verbose=True)
        logger.info(f"  Senate Quiver: +{added} new, {skipped} dup/skip, {errors} err")
    except Exception as e:
        logger.warning(f"  Senate Quiver exception: {e}")
        errors = 1

    if errors != 0 and _efd_due():
        logger.info("  Probing efdsearch (weekly check)")
        LAST_EFD_CHECK_FILE.write_text(today)
        try:
            added, skipped, ef_errors = fetch_recent_ptrs(
                days_back=90, max_filings=None, verbose=False
            )
            logger.info(f"  Senate efdsearch: +{added} new, {skipped} dup, {ef_errors} err")
            errors = ef_errors
        except Exception as e:
            logger.warning(f"  Senate efdsearch exception: {e}")
            errors = 1
    elif errors != 0:
        logger.info(f"  efdsearch skipped (checked within last {EFD_CHECK_DAYS} days)")

    if errors == 0:
        LAST_SENATE_REFRESH_FILE.write_text(today)
        logger.info(f"=== SENATE REFRESH DONE: {added} new transactions ===")
        if added > 0:
            REGEN_FLAG.touch()
            logger.info("Regen flag touched after Senate refresh")
    else:
        logger.info("=== SENATE REFRESH: no source available — will retry next cycle ===")

    return added


def run_congress_refresh() -> int:
    """House + Senate refresh, separated from SEC cycle."""
    total = 0
    try:
        total += maybe_refresh_house()
        total += maybe_refresh_senate()
    except Exception as e:
        logger.error(f"Congress refresh failed: {e}", exc_info=True)
    return total


def run_sec_cycle() -> int:
    """SEC Form 4 fetch only — checks all calendar lookback days (filings arrive weekends too)."""
    start = time.time()
    today = datetime.now()

    dates_to_fetch = [today - timedelta(days=i) for i in range(LOOKBACK_DAYS)]
    logger.info(f"SEC cycle: checking {len(dates_to_fetch)} day(s)")

    total_added = 0
    for d in dates_to_fetch:
        date_str = d.strftime("%Y-%m-%d")
        try:
            added, skipped, errors = fetch_date(d, max_filings=None, verbose=False)
            total_added += added
            logger.info(f"  {date_str}: +{added} new, {skipped} skip, {errors} err")
        except Exception as e:
            logger.error(f"  {date_str}: FAILED - {e}")

    elapsed = time.time() - start
    logger.info(f"SEC cycle done: {total_added} new transactions in {elapsed:.0f}s")

    if total_added > 0:
        REGEN_FLAG.touch()
        logger.info(f"Regen flag touched: {REGEN_FLAG}")

    return total_added


def main():
    init_schema()

    logger.info("=" * 60)
    logger.info("INSIDER-AGENT STARTING")
    logger.info(f"SEC interval: {FETCH_INTERVAL_MIN} min")
    logger.info(f"Lookback: {LOOKBACK_DAYS} calendar day(s)")
    logger.info("=" * 60)

    last_congress_day = None

    while True:
        try:
            today = date.today()
            if last_congress_day != today:
                run_congress_refresh()
                last_congress_day = today

            run_sec_cycle()
        except Exception as e:
            logger.error(f"Cycle exception: {e}", exc_info=True)

        logger.info(f"Sleeping {FETCH_INTERVAL_MIN} min until next cycle")
        time.sleep(FETCH_INTERVAL_MIN * 60)


if __name__ == "__main__":
    main()
