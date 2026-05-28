"""Senate PTR fetcher using Quiver Quantitative's congressional trading endpoint.

Source: https://api.quiverquant.com/beta/live/congresstrading
  - Returns the ~1,000 most recent congressional trades (House + Senate combined).
  - IMPORTANT: /beta/live/ is an undocumented internal endpoint that backs Quiver's
    own web UI. It is not a formally offered free-tier API and may require auth at
    any time. The clean long-term solution is a paid Hobbyist subscription ($30/mo)
    which grants documented API access. Poll at most once per agent cycle.
  - Terms of use (quiverquant.com/termsofservice) permit personal, non-commercial
    use. Personal securities trading is explicitly carved out of "commercial use."

Auth:
  Token is read from — in priority order:
    1. Env var:    QUIVER_TOKEN
    2. File:       ~/agents/insider-agent/config/.quiver_token  (one line, no quotes)

  Quiver may issue either a Bearer token or HTTP Basic credentials (user:pass).
  The fetcher auto-detects which style to use based on the token format:
    - Contains ":"  → HTTP Basic  (Authorization: Basic base64(user:pass))
    - No ":"        → Bearer      (Authorization: Bearer <token>)
  Set the token once; the fetcher handles the header.

  If no token is configured the fetcher tries an unauthenticated request first
  (the endpoint has been open intermittently). A 401/403 with no token logs a
  clear setup instruction and returns soft-fail so the gate stays open.

Entry point: fetch_senate_quiver(days_back=90)
Returns: (added, skipped, errors)
  errors=0  → API reachable, healthy Senate record set returned; stamp the gate.
  errors=1  → Soft failure (auth error, network error, 503, zero Senate rows,
              format change); do NOT stamp the gate — retry next cycle.
"""

import base64
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

QUIVER_URL = "https://api.quiverquant.com/beta/live/congresstrading"
TIMEOUT_S = 60
TOKEN_FILE = Path(__file__).parent.parent / "config" / ".quiver_token"

# Healthy response has ~500 Senate rows. Fewer than this triggers a soft failure
# so a silent format change (Senate rows disappear from feed) is caught immediately.
MIN_EXPECTED_SENATE_ROWS = 10


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def _load_token() -> str | None:
    """Return token string from env var or config file, or None if not configured."""
    token = os.environ.get("QUIVER_TOKEN", "").strip()
    if token:
        return token
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text().strip()
        if token:
            return token
    return None


def _auth_header(token: str) -> str:
    """Return the Authorization header value for the given token.

    Token format auto-detection:
      "user:pass"  → HTTP Basic  (Authorization: Basic <base64>)
      anything else → Bearer     (Authorization: Bearer <token>)
    """
    if ":" in token:
        encoded = base64.b64encode(token.encode()).decode()
        return f"Basic {encoded}"
    return f"Bearer {token}"


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------

def _to_filing_date(yyyy_mm_dd: str) -> str:
    """Convert Quiver's YYYY-MM-DD to M/D/YYYY — matches House filing_date column.

    House sample: '5/26/2026'   Quiver: '2026-05-22' → '5/22/2026'
    """
    d = datetime.strptime(yyyy_mm_dd.strip(), "%Y-%m-%d")
    return f"{d.month}/{d.day}/{d.year}"


def _to_transaction_date(yyyy_mm_dd: str) -> str:
    """Convert Quiver's YYYY-MM-DD to MM/DD/YYYY — matches House transaction_date column.

    House sample: '05/04/2026'  Quiver: '2026-05-06' → '05/06/2026'
    """
    d = datetime.strptime(yyyy_mm_dd.strip(), "%Y-%m-%d")
    return d.strftime("%m/%d/%Y")


# ---------------------------------------------------------------------------
# Amount parser — Range string is the single source of truth
# ---------------------------------------------------------------------------

def _parse_range(range_str: str):
    """Parse a Quiver Range string into (amount_min_usd, amount_max_usd).

    Handles all three formats:
      "$100,001 - $250,000"   (spaced)       → (100001, 250000)
      "$1,001-$15,000"        (no spaces)    → (1001, 15000)
      "Over $50,000,000"      (open-ended)   → (50000000, None)
    """
    if not range_str:
        return None, None
    s = range_str.strip()

    # Open-ended: "Over $X,XXX,XXX"
    if s.lower().startswith("over"):
        digits = re.sub(r"[^\d]", "", s)
        return (int(digits), None) if digits else (None, None)

    # Strip $ and commas, collapse all whitespace around the hyphen
    s = s.replace("$", "").replace(",", "")
    s = re.sub(r"\s*-\s*", "-", s).strip()

    parts = s.split("-")
    if len(parts) == 2:
        try:
            return int(parts[0].strip()), int(parts[1].strip())
        except ValueError:
            pass

    return None, None


# ---------------------------------------------------------------------------
# Transaction type normaliser
# ---------------------------------------------------------------------------

_TXN_MAP = {
    "purchase": "PURCHASE",
    "sale (full)": "SALE",
    "sale (partial)": "SALE",
    "sale": "SALE",
    "exchange": "EXCHANGE",
}

def _normalize_txn(raw: str) -> str:
    return _TXN_MAP.get((raw or "").lower().strip(), "UNKNOWN")


# ---------------------------------------------------------------------------
# HTTP fetch with auth
# ---------------------------------------------------------------------------

def _fetch_data() -> tuple[list | None, int]:
    """Fetch the Quiver endpoint. Returns (records_list_or_None, http_status).

    Tries with token if configured, falls back to unauthenticated if no token.
    Auth errors (401/403) and rate-limit (429) are returned as (None, status).
    """
    token = _load_token()
    headers = {"User-Agent": "insider-agent/1.0 (personal research)"}
    if token:
        headers["Authorization"] = _auth_header(token)

    req = urllib.request.Request(QUIVER_URL, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return json.loads(resp.read().decode("utf-8")), resp.status
    except urllib.error.HTTPError as e:
        return None, e.code
    except Exception as e:
        logger.error("Quiver network error: %s", e)
        return None, 0


# ---------------------------------------------------------------------------
# DB store
# ---------------------------------------------------------------------------

def _store(conn, disclosure_id, filing_date, transaction_date, ticker,
           asset_description, member_name, transaction_type,
           amount_min, amount_max, source_url, party):
    """Insert one Senate transaction. Returns 'new', 'dup', or 'err'."""
    try:
        if conn.execute(
            "SELECT id FROM congressional_trades WHERE disclosure_id=? LIMIT 1",
            (disclosure_id,)
        ).fetchone():
            return "dup"

        # Secondary guard: same member/ticker/date/type from any source
        if conn.execute(
            """SELECT id FROM congressional_trades
               WHERE member_name=? AND ticker=? AND transaction_date=?
                 AND transaction_type=? AND chamber='SENATE' LIMIT 1""",
            (member_name, ticker, transaction_date, transaction_type)
        ).fetchone():
            return "dup"

        conn.execute(
            """INSERT INTO congressional_trades
               (disclosure_id, filing_date, transaction_date, ticker,
                asset_description, member_name, chamber, state, party,
                transaction_type, amount_min_usd, amount_max_usd,
                source_url, fetched_ts)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
            (disclosure_id, filing_date, transaction_date, ticker,
             asset_description, member_name, "SENATE", "", party,
             transaction_type, amount_min, amount_max, source_url),
        )
        conn.commit()
        return "new"
    except Exception as e:
        logger.debug("store error %s/%s: %s", member_name, ticker, e)
        return "err"


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def fetch_senate_quiver(days_back: int = 90, verbose: bool = True):
    """Fetch Senate PTRs from Quiver Quantitative /live/ endpoint.

    Returns (added, skipped, errors).
    errors=0 → healthy run; caller should stamp the daily refresh gate.
    errors=1 → soft failure; gate stays open, retry next cycle.
    """
    cutoff_iso = (date.today() - timedelta(days=days_back)).isoformat()

    if not _load_token():
        logger.info("Quiver token not configured — skipping")
        return 0, 0, 0

    if verbose:
        logger.info("=== Senate Quiver fetch: last %d days (cutoff %s) ===",
                    days_back, cutoff_iso)

    # --- Fetch ---
    data, status = _fetch_data()

    if data is None:
        if status in (401, 403):
            if _load_token():
                logger.error(
                    "Quiver auth failed (HTTP %d) — token may be wrong or expired. "
                    "Re-drop a fresh token into config/.quiver_token or QUIVER_TOKEN env var.",
                    status,
                )
            else:
                logger.warning(
                    "Quiver returned HTTP %d (no token configured). "
                    "Drop your token into ~/agents/insider-agent/config/.quiver_token "
                    "or set the QUIVER_TOKEN env var. "
                    "Bearer: one line containing the token. "
                    "Basic: one line containing user:password.",
                    status,
                )
        elif status == 429:
            logger.warning("Quiver rate-limited (HTTP 429) — will retry next cycle")
        elif status == 503:
            logger.warning("Quiver returned HTTP 503 (maintenance) — will retry next cycle")
        elif status == 0:
            pass  # network error already logged in _fetch_data
        else:
            logger.error("Quiver returned unexpected HTTP %d", status)
        return 0, 0, 1

    if not isinstance(data, list):
        logger.error("Quiver response was not a JSON array — format may have changed")
        return 0, 0, 1

    # --- Validate Senate row count ---
    senate_rows = [r for r in data if r.get("House") == "Senate"]
    if len(senate_rows) < MIN_EXPECTED_SENATE_ROWS:
        logger.warning(
            "Quiver returned only %d Senate rows (expected >=%d) — "
            "possible format change; treating as soft failure",
            len(senate_rows), MIN_EXPECTED_SENATE_ROWS,
        )
        return 0, 0, 1

    if verbose:
        logger.info("  %d total Senate rows in response", len(senate_rows))

    # --- Filter to window ---
    in_window = []
    for r in senate_rows:
        raw_date = r.get("TransactionDate", "")
        try:
            txn_iso = datetime.strptime(raw_date.strip(), "%Y-%m-%d").date().isoformat()
        except ValueError:
            continue
        if txn_iso >= cutoff_iso:
            in_window.append(r)

    if verbose:
        logger.info("  %d Senate rows in %d-day window", len(in_window), days_back)

    # --- DB import ---
    try:
        sys.path.insert(0, str(Path(__file__).parent.parent))
        from db.database import get_conn
    except Exception as e:
        logger.error("DB import failed: %s", e)
        return 0, 0, 1

    added = skipped = store_errors = 0

    with get_conn() as conn:
        for r in in_window:
            ticker = (r.get("Ticker") or "").strip()
            if not ticker:
                skipped += 1
                continue

            txn_type = _normalize_txn(r.get("Transaction", ""))
            if txn_type == "UNKNOWN":
                skipped += 1
                continue

            # Skip non-stock asset types if TickerType field ever populates
            asset_type = r.get("TickerType", "")
            if asset_type and asset_type.lower() not in ("stock", ""):
                skipped += 1
                continue

            raw_report = r.get("ReportDate", "")
            raw_txn = r.get("TransactionDate", "")
            try:
                filing_date = _to_filing_date(raw_report)
                transaction_date = _to_transaction_date(raw_txn)
            except ValueError:
                skipped += 1
                continue

            amount_min, amount_max = _parse_range(r.get("Range", ""))
            member = (r.get("Representative") or "").strip()
            bio_id = (r.get("BioGuideID") or "").strip()
            party = (r.get("Party") or "").strip()

            # QVR- prefix distinguishes from SEN- (efdsearch) so the two sources
            # never collide on disclosure_id even if the same filing appears in both.
            txn_short = txn_type[:2]  # PU or SA or EX
            amt_floor = int(amount_min) if amount_min is not None else 0
            disclosure_id = f"QVR-{bio_id}-{raw_txn}-{ticker}-{txn_short}-{amt_floor}"

            # No per-filing PTR URL in Quiver feed
            source_url = "https://efdsearch.senate.gov/search/home/"

            result = _store(
                conn, disclosure_id, filing_date, transaction_date,
                ticker, "", member, txn_type,
                amount_min, amount_max, source_url, party,
            )
            if result == "new":
                added += 1
            elif result == "dup":
                skipped += 1
            else:
                store_errors += 1

    if verbose:
        logger.info(
            "  Senate Quiver done: +%d new, %d dup/skip, %d store_err",
            added, skipped, store_errors,
        )

    # fetch_log — store_errors don't block success; they're individual row issues
    try:
        from db.database import get_conn as _gc
        with _gc() as conn:
            conn.execute(
                """INSERT INTO fetch_log
                   (fetch_ts, source, date_fetched, items_added, items_skipped, error)
                   VALUES (datetime('now'),?,?,?,?,?)""",
                ("SENATE_QUIVER", cutoff_iso, added, skipped, ""),
            )
    except Exception as e:
        logger.warning("fetch_log write failed: %s", e)

    # errors=0 signals the gate should be stamped; store_errors are not gate-blockers
    return added, skipped, 0
