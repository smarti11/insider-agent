"""Senate PTR fetcher using GitHub mirror as primary source.

The Senate eFD search API (/search/report/data/) returns 503 
for extended periods. This fetcher uses the community-maintained 
GitHub mirror: github.com/timothycarambat/senate-stock-watcher-data

Entry point: fetch_senate_github(days_back=90)
Returns: (added, skipped, errors) tuple
"""

import json
import logging
import urllib.request
from datetime import date, timedelta

logger = logging.getLogger(__name__)

GITHUB_ALL_TRANSACTIONS = (
    "https://raw.githubusercontent.com/"
    "timothycarambat/senate-stock-watcher-data/"
    "master/aggregate/all_transactions.json"
)


def _fetch_json(url, timeout=60):
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "insider-agent/1.0 (personal research)"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        logger.warning(f"  fetch_json failed: {e}")
        return None


def _mmddyyyy_to_iso(date_str):
    """Convert MM/DD/YYYY to YYYY-MM-DD. Returns None on failure."""
    if not date_str or "/" not in date_str:
        return None
    parts = date_str.strip().split("/")
    if len(parts) != 3:
        return None
    try:
        m, d, y = parts
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    except (ValueError, IndexError):
        return None


def _normalize_type(raw_type):
    """Normalize transaction type to PURCHASE or SALE."""
    t = (raw_type or "").lower().strip()
    if any(w in t for w in ("purchase", "buy")):
        return "PURCHASE"
    if any(w in t for w in ("sale", "sell", "exchange")):
        return "SALE"
    return raw_type.upper() if raw_type else "UNKNOWN"


def _parse_amount(amount_str):
    """Parse '$1,001 - $15,000' to (min, max) ints."""
    if not amount_str or amount_str in ("Unknown", "--", "N/A"):
        return None, None
    s = amount_str.replace("$", "").replace(",", "").strip()
    if " - " in s:
        parts = s.split(" - ")
        try:
            return int(parts[0].strip()), int(parts[1].strip())
        except ValueError:
            pass
    try:
        v = int(s)
        return v, v
    except ValueError:
        return None, None


def _store(conn, member, ticker, asset, txn_type, txn_date,
           amt_min, amt_max, ptr_link, owner):
    """Insert one transaction. Returns 'new', 'dup', or 'err'."""
    try:
        existing = conn.execute("""
            SELECT id FROM congressional_trades
            WHERE member_name=? AND ticker=? AND transaction_date=?
              AND transaction_type=?
            LIMIT 1
        """, (member, ticker, txn_date, txn_type)).fetchone()
        if existing:
            return "dup"
        conn.execute("""
            INSERT INTO congressional_trades
            (member_name, chamber, ticker, asset_name, transaction_type,
             transaction_date, amount_min_usd, amount_max_usd,
             source_url, owner, fetched_ts)
            VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))
        """, (member, "SENATE", ticker, asset or "", txn_type,
              txn_date, amt_min, amt_max, ptr_link or "", owner or "self"))
        conn.commit()
        return "new"
    except Exception as e:
        logger.debug(f"  store error {member}/{ticker}: {e}")
        return "err"


def fetch_senate_github(days_back=90, verbose=True):
    """Fetch Senate PTR data from GitHub mirror.
    Returns (added, skipped, errors).
    """
    cutoff = (date.today() - timedelta(days=days_back)).isoformat()

    if verbose:
        logger.info(f"=== Senate GitHub fetch: last {days_back} days (cutoff {cutoff}) ===")

    data = _fetch_json(GITHUB_ALL_TRANSACTIONS, timeout=90)
    if not data:
        logger.error("  Could not fetch GitHub aggregate JSON")
        return 0, 0, 1

    if verbose:
        logger.info(f"  Loaded {len(data):,} total Senate transactions from GitHub")

    try:
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).parent.parent))
        from db.database import get_conn
    except Exception as e:
        logger.error(f"  DB import failed: {e}")
        return 0, 0, 1

    added = skipped = errors = 0
    in_window = 0

    with get_conn() as conn:
        for txn in data:
            # Convert date and filter
            raw_date = txn.get("transaction_date", "")
            iso_date = _mmddyyyy_to_iso(raw_date)
            if not iso_date or iso_date < cutoff:
                continue

            in_window += 1

            ticker = txn.get("ticker", "")
            # Skip invalid tickers
            if not ticker or ticker in ("N/A", "--") or len(ticker) > 5:
                skipped += 1
                continue

            # Skip non-stock asset types
            asset_type = txn.get("asset_type", "")
            if "PDF" in asset_type or "N/A" in asset_type:
                skipped += 1
                continue

            member = txn.get("senator", "")
            asset = txn.get("asset_description", "")
            txn_type = _normalize_type(txn.get("type", ""))
            amt_min, amt_max = _parse_amount(txn.get("amount", ""))
            ptr_link = txn.get("ptr_link", "")
            owner = txn.get("owner", "self")

            if txn_type == "UNKNOWN":
                skipped += 1
                continue

            result = _store(conn, member, ticker, asset, txn_type,
                            iso_date, amt_min, amt_max, ptr_link, owner)
            if result == "new":
                added += 1
            elif result == "dup":
                skipped += 1
            else:
                errors += 1

    if verbose:
        logger.info(f"  {in_window} transactions in window, "
                    f"+{added} new, {skipped} dup/skip, {errors} err")

    return added, skipped, errors


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    added, skipped, errors = fetch_senate_github(days_back=90, verbose=True)
    print(f"\nResult: +{added} new, {skipped} dup/skip, {errors} err")
