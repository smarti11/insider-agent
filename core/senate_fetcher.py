"""Fetch Senate Periodic Transaction Reports from efdsearch.senate.gov.

Workflow:
1. GET /search/home/ to get CSRF token
2. POST /search/home/ with prohibition_agreement=1 to accept terms
3. GET /search/ to load search page (refreshes CSRF)
4. POST /search/report/data/ to get paginated PTR list
5. For each PTR row, extract the disclosure URL
6. Fetch each disclosure (HTML), parse transactions, store in DB

The data endpoint sometimes returns 503 (maintenance). Caller should handle retries.
"""

import logging
import re
import sys
import time
from datetime import datetime, date, timedelta
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

BASE = "https://efdsearch.senate.gov"
HOME_URL = f"{BASE}/search/home/"
SEARCH_URL = f"{BASE}/search/"
DATA_URL = f"{BASE}/search/report/data/"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

REQUEST_DELAY = 1.5  # Senate is sensitive; be polite
MAX_RETRIES = 3

# Senate amount range definitions
AMOUNT_RANGES = {
    "$1,001 - $15,000": (1001, 15000),
    "$15,001 - $50,000": (15001, 50000),
    "$50,001 - $100,000": (50001, 100000),
    "$100,001 - $250,000": (100001, 250000),
    "$250,001 - $500,000": (250001, 500000),
    "$500,001 - $1,000,000": (500001, 1000000),
    "$1,000,001 - $5,000,000": (1000001, 5000000),
    "$5,000,001 - $25,000,000": (5000001, 25000000),
    "$25,000,001 - $50,000,000": (25000001, 50000000),
    "Over $50,000,000": (50000000, None),
}

TICKER_RE = re.compile(r"\(([A-Z]{1,5})\)")
CATEGORY_RE = re.compile(r"\[([A-Z]{2,3})\]")


def _new_session():
    """Create a fresh requests session with browser-like headers."""
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
        "Connection": "keep-alive",
    })
    return s


def _extract_csrf(html):
    """Pull CSRF middleware token from an HTML page."""
    m = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html)
    return m.group(1) if m else None


def accept_terms(session):
    """Accept the eFD terms of use. Returns True on success."""
    r = session.get(HOME_URL, timeout=30)
    if r.status_code != 200:
        logger.error(f"Home GET failed: HTTP {r.status_code}")
        return False

    csrf = _extract_csrf(r.text)
    if not csrf:
        logger.error("Could not find CSRF token on home page")
        return False

    time.sleep(REQUEST_DELAY)
    r = session.post(
        HOME_URL,
        data={"csrfmiddlewaretoken": csrf, "prohibition_agreement": "1"},
        headers={"Referer": HOME_URL},
        timeout=30,
        allow_redirects=False,
    )

    if r.status_code in (302, 200):
        return True
    logger.error(f"Agreement POST failed: HTTP {r.status_code}")
    return False


def get_search_csrf(session):
    """Load search page and return fresh CSRF for AJAX calls."""
    time.sleep(REQUEST_DELAY)
    r = session.get(SEARCH_URL, timeout=30)
    if r.status_code != 200:
        logger.error(f"Search GET failed: HTTP {r.status_code}")
        return None
    return _extract_csrf(r.text)


def search_ptrs(session, csrf, start_date, end_date, page=0, page_size=100):
    """Search for Senator PTRs in a date range.

    start_date, end_date: MM/DD/YYYY strings
    Returns: {"records": int, "rows": list} or None on failure
    """
    payload = {
        "csrfmiddlewaretoken": csrf,
        "filer_types": "[1,5]",  # 1=Senator, 5=Sen Candidate
        "report_types": "[11]",  # 11 = Periodic Transaction Report
        "submitted_start_date": start_date,
        "submitted_end_date": end_date,
        "candidate_state": "",
        "senator_state": "",
        "office_id": "",
        "first_name": "",
        "last_name": "",
        "draw": str(page + 1),
        "start": str(page * page_size),
        "length": str(page_size),
        "search[value]": "",
        "search[regex]": "false",
        "order[0][column]": "4",
        "order[0][dir]": "desc",
    }
    headers = {
        "Referer": SEARCH_URL,
        "X-Requested-With": "XMLHttpRequest",
        "X-CSRFToken": csrf,
        "Origin": BASE,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }

    for attempt in range(MAX_RETRIES):
        time.sleep(REQUEST_DELAY)
        try:
            r = session.post(DATA_URL, data=payload, headers=headers, timeout=30)
        except Exception as e:
            logger.warning(f"Search request failed (attempt {attempt + 1}): {e}")
            time.sleep(5)
            continue

        if r.status_code == 503:
            logger.warning(f"503 maintenance (attempt {attempt + 1}); sleeping 30s")
            time.sleep(30)
            continue

        if r.status_code != 200:
            logger.error(f"Search returned HTTP {r.status_code}")
            return None

        if "json" not in r.headers.get("Content-Type", "").lower():
            logger.error(f"Non-JSON response: {r.text[:200]}")
            return None

        try:
            data = r.json()
            return {
                "records": data.get("recordsTotal", 0),
                "filtered": data.get("recordsFiltered", 0),
                "rows": data.get("data", []),
            }
        except Exception as e:
            logger.error(f"JSON parse failed: {e}")
            return None

    logger.error("Max retries exceeded on search_ptrs")
    return None


def parse_search_row(row):
    """Parse a DataTables row into a filing metadata dict.

    Each row is a list of cells with embedded HTML.
    Typical: [first_name, last_name, office, report_type_link, filing_date]
    """
    if not row or len(row) < 5:
        return None

    first_name = re.sub(r"<[^>]+>", "", str(row[0])).strip()
    last_name = re.sub(r"<[^>]+>", "", str(row[1])).strip()
    office = re.sub(r"<[^>]+>", "", str(row[2])).strip()

    report_cell = str(row[3])
    url_match = re.search(r'href="([^"]+)"', report_cell)
    report_url = url_match.group(1) if url_match else ""
    if report_url and report_url.startswith("/"):
        report_url = BASE + report_url
    report_type = re.sub(r"<[^>]+>", "", report_cell).strip()

    filing_date = re.sub(r"<[^>]+>", "", str(row[4])).strip()

    return {
        "first_name": first_name,
        "last_name": last_name,
        "office": office,
        "report_type": report_type,
        "report_url": report_url,
        "filing_date": filing_date,
    }


def fetch_ptr_html(session, url):
    """Fetch the PTR detail page (HTML format)."""
    time.sleep(REQUEST_DELAY)
    try:
        r = session.get(url, timeout=30)
        if r.status_code == 200:
            return r.text
    except Exception as e:
        logger.warning(f"PTR fetch failed: {e}")
    return None


def parse_amount(text):
    """Parse amount range string into (min, max) tuple."""
    if not text:
        return None, None
    cleaned = re.sub(r"\s+", " ", text).strip()
    if cleaned in AMOUNT_RANGES:
        return AMOUNT_RANGES[cleaned]
    nums = re.findall(r"\$?([\d,]+)", cleaned)
    if len(nums) >= 2:
        try:
            return int(nums[0].replace(",", "")), int(nums[1].replace(",", ""))
        except ValueError:
            pass
    if "over" in cleaned.lower() and nums:
        try:
            return int(nums[0].replace(",", "")), None
        except ValueError:
            pass
    return None, None


def parse_ptr_html(html):
    """Parse a Senate PTR HTML page into transaction records.

    Senate PTR pages contain HTML tables with transaction data.
    """
    if not html:
        return []

    transactions = []

    # Find all tables with transaction data
    tables = re.findall(r"<table[^>]*>(.*?)</table>", html, re.DOTALL | re.IGNORECASE)

    for table_html in tables:
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", table_html, re.DOTALL | re.IGNORECASE)

        for row in rows:
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL | re.IGNORECASE)
            if len(cells) < 5:
                continue

            # Strip HTML tags from each cell
            clean = [re.sub(r"<[^>]+>", " ", c) for c in cells]
            clean = [re.sub(r"\s+", " ", c).strip() for c in clean]

            owner = ""
            asset_text = ""
            txn_type = ""
            txn_date = ""
            amount_text = ""

            # Find the date cell (most reliable anchor)
            date_idx = None
            for idx, c in enumerate(clean):
                if re.match(r"\d{1,2}/\d{1,2}/\d{4}", c):
                    date_idx = idx
                    break

            if date_idx is None:
                continue

            txn_date = clean[date_idx]

            # Transaction type is typically just before date
            if date_idx >= 1:
                tc = clean[date_idx - 1].upper()
                if tc in ("PURCHASE", "SALE", "SALE (PARTIAL)", "SALE (FULL)", "EXCHANGE"):
                    txn_type = "PURCHASE" if "PURCHASE" in tc else "SALE" if "SALE" in tc else tc

            # Asset is typically before type
            if date_idx >= 2:
                asset_text = clean[date_idx - 2]

            # Owner is first cell if it looks like an owner code
            if len(clean) > 0:
                first = clean[0].upper().strip()
                if first in ("SP", "JT", "DC", "SELF", "--"):
                    owner = first

            # Amount is typically after date
            if date_idx + 1 < len(clean):
                amount_text = clean[date_idx + 1]

            if not asset_text:
                continue

            # Extract ticker
            ticker_m = TICKER_RE.search(asset_text)
            ticker = ticker_m.group(1) if ticker_m else ""

            # Clean asset description
            asset_clean = TICKER_RE.sub("", asset_text)
            asset_clean = CATEGORY_RE.sub("", asset_clean)
            asset_clean = re.sub(r"\s+", " ", asset_clean).strip()

            amt_min, amt_max = parse_amount(amount_text)

            transactions.append({
                "owner": owner,
                "ticker": ticker,
                "asset_description": asset_clean[:200],
                "transaction_type": txn_type or "UNKNOWN",
                "transaction_date": txn_date,
                "amount_text": amount_text,
                "amount_min_usd": amt_min,
                "amount_max_usd": amt_max,
            })

    return transactions


def store_senate_trades(filing, transactions, source_url):
    """Insert parsed Senate transactions into congressional_trades table."""
    sys.path.insert(0, str(Path(__file__).parent.parent))
    from db.database import get_conn

    member_name = f"Sen. {filing['first_name']} {filing['last_name']}".strip()

    added = 0
    skipped = 0
    now = datetime.now().isoformat()

    with get_conn() as conn:
        for txn in transactions:
            url_id = filing.get("report_url", "").rstrip("/").split("/")[-1]
            disclosure_id = (
                f"SEN-{url_id}-{txn['ticker']}-{txn['transaction_date']}"
                f"-{txn['transaction_type']}-{txn['amount_min_usd']}"
            )
            try:
                conn.execute(
                    """
                    INSERT INTO congressional_trades
                    (disclosure_id, filing_date, transaction_date, ticker,
                     asset_description, member_name, chamber, state, party,
                     transaction_type, amount_min_usd, amount_max_usd,
                     source_url, fetched_ts)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        disclosure_id,
                        filing["filing_date"],
                        txn["transaction_date"],
                        txn["ticker"],
                        txn["asset_description"],
                        member_name,
                        "SENATE",
                        "",
                        "",
                        txn["transaction_type"],
                        txn["amount_min_usd"],
                        txn["amount_max_usd"],
                        source_url,
                        now,
                    ),
                )
                added += 1
            except Exception:
                skipped += 1

    return added, skipped


def fetch_recent_ptrs(days_back=90, max_filings=None, verbose=True):
    """Main entry point: fetch all Senate PTRs from the last N days.

    Returns (added, skipped, errors).
    """
    today = date.today()
    start = (today - timedelta(days=days_back)).strftime("%m/%d/%Y")
    end = today.strftime("%m/%d/%Y")

    if verbose:
        print(f"\n=== Senate PTR fetch: {start} to {end} ===")

    session = _new_session()

    if not accept_terms(session):
        logger.error("Could not accept terms")
        return 0, 0, 1

    csrf = get_search_csrf(session)
    if not csrf:
        logger.error("Could not get search CSRF")
        return 0, 0, 1

    # Paginate through results
    all_filings = []
    page = 0
    while True:
        result = search_ptrs(session, csrf, start, end, page=page, page_size=100)
        if not result:
            break
        rows = result["rows"]
        if verbose and page == 0:
            print(f"Total records: {result.get('records', '?')}")
        if not rows:
            break
        for row in rows:
            f = parse_search_row(row)
            if f and f["report_url"]:
                all_filings.append(f)
        if len(rows) < 100:
            break
        page += 1
        if page > 50:
            break

    if verbose:
        print(f"Found {len(all_filings)} Senate PTR filings")

    if max_filings:
        all_filings = all_filings[:max_filings]

    total_added = 0
    total_skipped = 0
    parse_errors = 0

    for i, filing in enumerate(all_filings, 1):
        try:
            html = fetch_ptr_html(session, filing["report_url"])
            if not html:
                parse_errors += 1
                continue
            txns = parse_ptr_html(html)
            if not txns:
                continue
            added, skipped = store_senate_trades(filing, txns, filing["report_url"])
            total_added += added
            total_skipped += skipped

            if verbose and i % 5 == 0:
                print(
                    f"  [{i}/{len(all_filings)}] added={total_added} "
                    f"skipped={total_skipped} errors={parse_errors}"
                )
        except Exception as e:
            logger.warning(f"Failed PTR {filing.get('report_url')}: {e}")
            parse_errors += 1

    if verbose:
        print(f"Done: added={total_added} skipped={total_skipped} errors={parse_errors}")

    sys.path.insert(0, str(Path(__file__).parent.parent))
    from db.database import get_conn

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO fetch_log
            (fetch_ts, source, date_fetched, items_added, items_skipped, error)
            VALUES (?,?,?,?,?,?)
            """,
            (
                datetime.now().isoformat(),
                "SENATE_EFD_PTR",
                f"{start}_{end}",
                total_added,
                total_skipped,
                "",
            ),
        )

    return total_added, total_skipped, parse_errors


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent.parent))
    fetch_recent_ptrs(days_back=30, max_filings=3, verbose=True)
