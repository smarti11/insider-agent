"""Backfill SEC EDGAR Form 4 filings for the past N days.

Usage:
    python3 tools/backfill.py --days 30
    python3 tools/backfill.py --days 7

Skips weekends (markets closed = no filings).
Logs progress to logs/backfill.log.
"""

import argparse
import logging
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

# Set up paths
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# Set up logging
log_path = ROOT / "logs" / "backfill.log"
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


def is_weekend(date_obj):
    return date_obj.weekday() >= 5  # 5=Sat, 6=Sun


def backfill(days):
    """Fetch the last N days, skipping weekends."""
    start = datetime.now()
    today = datetime.now()
    
    dates_to_fetch = []
    for i in range(1, days + 1):
        d = today - timedelta(days=i)
        if not is_weekend(d):
            dates_to_fetch.append(d)
    
    logger.info(f"Backfill plan: {len(dates_to_fetch)} weekday(s), going back {days} day(s) from today")
    
    total_added = 0
    total_skipped = 0
    total_errors = 0
    
    for i, date_obj in enumerate(dates_to_fetch, 1):
        date_str = date_obj.strftime("%Y-%m-%d")
        logger.info(f"\n[{i}/{len(dates_to_fetch)}] === {date_str} ===")
        try:
            added, skipped, errors = fetch_date(date_obj, max_filings=None, verbose=False)
            total_added += added
            total_skipped += skipped
            total_errors += errors
            
            elapsed = (datetime.now() - start).total_seconds()
            rate = i / (elapsed / 60.0) if elapsed > 0 else 0
            remaining = (len(dates_to_fetch) - i) / rate if rate > 0 else 0
            logger.info(f"  Added={added} skipped={skipped} errors={errors} | "
                        f"total_added={total_added} | "
                        f"elapsed={elapsed/60:.1f}min eta={remaining:.1f}min")
        except Exception as e:
            logger.error(f"Failed for {date_str}: {e}")
            total_errors += 1
    
    elapsed = (datetime.now() - start).total_seconds()
    logger.info(f"\n=== BACKFILL COMPLETE ===")
    logger.info(f"Days processed: {len(dates_to_fetch)}")
    logger.info(f"Transactions added: {total_added}")
    logger.info(f"Skipped (duplicates): {total_skipped}")
    logger.info(f"Errors: {total_errors}")
    logger.info(f"Total time: {elapsed/60:.1f} minutes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=7, help="Number of days back to fetch")
    args = parser.parse_args()
    backfill(args.days)
