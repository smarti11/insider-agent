"""Fetch and parse House of Representatives Periodic Transaction Reports.

Workflow:
1. Download annual ZIP file from disclosures-clerk.house.gov
2. Parse the XML index to find all "P" (PTR) filings
3. For each PTR, fetch the PDF using the DocID
4. Parse the PDF to extract individual transactions
5. Store in congressional_trades table

Dollar amounts are reported as ranges per House rules:
  $1,001 - $15,000
  $15,001 - $50,000
  $50,001 - $100,000
  $100,001 - $250,000
  $250,001 - $500,000
  $500,001 - $1,000,000
  $1,000,001 - $5,000,000
  $5,000,001 - $25,000,000
  $25,000,001 - $50,000,000
  Over $50,000,000
"""

import io
import logging
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path

import fitz
import requests

from config.settings import USER_AGENT, HOUSE_REQUEST_DELAY

logger = logging.getLogger(__name__)

HEADERS = {"User-Agent": USER_AGENT}

ZIP_URL_TEMPLATE = "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
PDF_URL_TEMPLATE = "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf"

REQUEST_DELAY = HOUSE_REQUEST_DELAY

# Amount range parser: maps PTR amount labels to (min, max) tuples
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
    "$50,000,000 +": (50000000, 100000000),
    "Over $50,000,000": (50000000, 100000000),
}


def fetch_with_delay(url, max_retries=3):
    """GET with rate limiting."""
    for attempt in range(max_retries):
        try:
            time.sleep(REQUEST_DELAY)
            resp = requests.get(url, headers=HEADERS, timeout=60)
            if resp.status_code == 200:
                return resp
            elif resp.status_code == 404:
                return None
            else:
                logger.warning(f"HTTP {resp.status_code} on {url}")
        except Exception as e:
            logger.warning(f"Request failed (attempt {attempt+1}): {e}")
            time.sleep(2)
    return None


def fetch_index_xml(year):
    """Download annual ZIP and extract the XML index."""
    url = ZIP_URL_TEMPLATE.format(year=year)
    logger.info(f"Fetching House index: {url}")
    resp = fetch_with_delay(url)
    if not resp:
        logger.error(f"Failed to fetch {url}")
        return None
    
    try:
        z = zipfile.ZipFile(io.BytesIO(resp.content))
        xml_name = f"{year}FD.xml"
        if xml_name not in z.namelist():
            logger.error(f"{xml_name} not in ZIP")
            return None
        return z.read(xml_name).decode("utf-8")
    except Exception as e:
        logger.error(f"ZIP parse failed: {e}")
        return None


def parse_index_xml(xml_text):
    """Parse the index XML, return list of all filings (we'll filter PTRs later)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        logger.error(f"XML parse error: {e}")
        return []
    
    filings = []
    for member in root.findall("Member"):
        filing = {
            "prefix": (member.findtext("Prefix") or "").strip(),
            "last": (member.findtext("Last") or "").strip(),
            "first": (member.findtext("First") or "").strip(),
            "suffix": (member.findtext("Suffix") or "").strip(),
            "filing_type": (member.findtext("FilingType") or "").strip(),
            "state_district": (member.findtext("StateDst") or "").strip(),
            "year": (member.findtext("Year") or "").strip(),
            "filing_date": (member.findtext("FilingDate") or "").strip(),
            "doc_id": (member.findtext("DocID") or "").strip(),
        }
        filings.append(filing)
    
    return filings


def fetch_ptr_pdf(doc_id, year):
    """Download a PTR PDF given its doc_id."""
    url = PDF_URL_TEMPLATE.format(year=year, doc_id=doc_id)
    resp = fetch_with_delay(url)
    if not resp:
        return None
    return resp.content


def parse_amount(amount_text):
    """Parse PTR amount range text into (min, max) tuple."""
    if not amount_text:
        return (None, None)
    cleaned = re.sub(r'\s+', ' ', amount_text.strip())
    if cleaned in AMOUNT_RANGES:
        return AMOUNT_RANGES[cleaned]
    # Try fuzzier match
    for k, v in AMOUNT_RANGES.items():
        if k in cleaned or cleaned in k:
            return v
    return (None, None)


def parse_ptr_pdf(pdf_bytes):
    """Extract transactions from PTR PDF using text-based parsing."""
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        text = ""
        for page in doc:
            text += page.get_text() + "\n"
        doc.close()
    except Exception as e:
        logger.warning(f"PDF read error: {e}")
        return []
    
    return parse_ptr_text(text)


DATE_PAIR_RE = re.compile(r"(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}/\d{1,2}/\d{4})")
AMOUNT_FULL_RE = re.compile(r"\$[\d,]+\s*-\s*\$[\d,]+")
AMOUNT_START_RE = re.compile(r"^\$[\d,]+\s*-\s*$")
AMOUNT_END_RE = re.compile(r"^\$[\d,]+$")
AMOUNT_OVER_RE = re.compile(r"\$[\d,]+\s*\+|Over\s+\$[\d,]+", re.IGNORECASE)
AMOUNT_ANY_RE = re.compile(r"\$[\d,]")

TICKER_RE = re.compile(r"\(([A-Z]{1,5})\)")
CATEGORY_RE = re.compile(r"\[([A-Z]{2,3})\]")
TYPE_AT_END_RE = re.compile(r"\s+([PSE])(?:\s+\(partial\))?\s*$")
TYPE_PARTIAL_RE = re.compile(r"\bS\s+\(partial\)\b")

OWNER_CODES = {"JT", "SP", "DC", "JT*", "SP*", "DC*", "DC1", "DC2"}
SMALL_CAPS_RE = re.compile(r"[\u0280-\u029F\u02B0-\u02FF]")

SKIP_PREFIXES = (
    "* For the complete", "Filing ID", "Digitally Signed",
    "Clerk of the House", "Name:", "Status:", "State/District:",
    "I CERTIFY", "my knowledge", "ID",
    "Owner", "Asset", "Transaction", "Type", "Date",
    "Notification", "Amount", "Cap.", "Gains", "$200",
    "Investment Vehicle", "Initial Public",
    "Filing Status", "Subholding Of", "Description:",
    "Hon.", "Member", "Candidate",
)


def is_skip_line(s):
    if not s.strip():
        return True
    if SMALL_CAPS_RE.search(s):
        return True
    s = s.strip()
    if s in ("Yes", "No"):
        return True
    for p in SKIP_PREFIXES:
        if s == p or s.startswith(p):
            return True
    return False


def parse_amount_text(text):
    if not text:
        return None, None
    cleaned = text.replace(",", "").replace(" ", "")
    m = re.match(r"\$?(\d+)-\$?(\d+)", cleaned)
    if m:
        return int(m.group(1)), int(m.group(2))
    if "+" in cleaned or "over" in cleaned.lower():
        m = re.search(r"(\d+)", cleaned)
        if m:
            return int(m.group(1)), None
    return None, None


def find_amount_after(lines, idx):
    """Look for amount in lines[idx+1 .. idx+3]."""
    for k in range(idx + 1, min(idx + 4, len(lines))):
        ln = lines[k].strip()
        full = AMOUNT_FULL_RE.search(ln)
        if full:
            return full.group(0), k
        if AMOUNT_START_RE.match(ln) and k + 1 < len(lines):
            end = AMOUNT_END_RE.match(lines[k + 1].strip())
            if end:
                return ln + " " + lines[k + 1].strip(), k + 1
        over = AMOUNT_OVER_RE.search(ln)
        if over:
            return over.group(0), k
    return "", -1


def chunk_into_transactions(lines):
    """Find each transaction block. A block is anchored by a date-pair line.
    Returns list of (anchor_idx, block_start, block_end) tuples."""
    n = len(lines)
    chunks = []
    
    # First find all date-pair anchor lines
    anchors = []
    for i, line in enumerate(lines):
        if DATE_PAIR_RE.search(line):
            anchors.append(i)
    
    for ai, anchor_idx in enumerate(anchors):
        # block_start: walk back until we hit prev anchor, owner code, or boilerplate
        prev_anchor = anchors[ai - 1] if ai > 0 else -1
        
        # Find start by walking back from anchor
        start = anchor_idx
        for k in range(anchor_idx - 1, max(prev_anchor, -1), -1):
            ln = lines[k].strip()
            # Stop at owner code (and INCLUDE it in this block)
            if ln in OWNER_CODES:
                start = k
                break
            # Stop at known boilerplate
            if is_skip_line(ln):
                continue
            start = k
        
        # Find end: extend forward to capture amount lines, but stop before next anchor
        next_anchor = anchors[ai + 1] if ai + 1 < len(anchors) else n
        end = min(anchor_idx + 4, next_anchor)  # at most 3 lines of amount/notes
        # Don't cross next anchor
        if end > next_anchor:
            end = next_anchor
        
        chunks.append((anchor_idx, start, end))
    
    return chunks


def parse_one_transaction(lines, anchor_idx, start, end, skip_set=None):
    if skip_set is None:
        skip_set = set()
    """Parse a single transaction from a block. Returns dict or None."""
    block = lines[start:end]
    anchor_in_block = anchor_idx - start
    anchor_line = block[anchor_in_block]
    
    date_match = DATE_PAIR_RE.search(anchor_line)
    if not date_match:
        return None
    
    txn_date = date_match.group(1)
    try:
        if datetime.strptime(txn_date, "%m/%d/%Y").date() > datetime.now().date():
            return None
    except ValueError:
        pass
    before = anchor_line[:date_match.start()].strip()
    after = anchor_line[date_match.end():].strip()
    
    type_letter = ""
    asset_text = ""
    owner = ""
    amount_text = ""
    
    # Look for owner code at start of block
    for ln in block:
        s = ln.strip()
        if s in OWNER_CODES:
            owner = s
            break
    
    # Detect amount
    if after:
        full = AMOUNT_FULL_RE.search(after)
        over = AMOUNT_OVER_RE.search(after)
        if full:
            amount_text = full.group(0)
        elif over:
            amount_text = over.group(0)
    
    if not amount_text:
        # Look at lines after anchor, within block
        amt, _ = find_amount_after(lines, anchor_idx)
        amount_text = amt
    
    # Build full text (everything in block except known noise) for asset/ticker/category extraction
    pre_anchor_lines = block[:anchor_in_block]
    
    # Filter out owner codes and skip lines from pre-anchor
    asset_parts = []
    for offset, ln in enumerate(pre_anchor_lines):
        absolute_idx = start + offset
        s = ln.strip()
        if not s:
            continue
        if s in OWNER_CODES:
            continue
        if is_skip_line(s):
            continue
        if absolute_idx in skip_set:
            continue
        asset_parts.append(s)
    
    # Add 'before' text from anchor line
    if before:
        asset_parts.append(before)
    
    # Combine for analysis
    full_pre = " ".join(asset_parts)
    
    # Extract type from end of asset text (Pattern C: "asset [CAT] S")
    if TYPE_PARTIAL_RE.search(full_pre):
        type_letter = "S"
        full_pre = TYPE_PARTIAL_RE.sub("", full_pre)
    else:
        tm = TYPE_AT_END_RE.search(full_pre)
        if tm:
            type_letter = tm.group(1)
            full_pre = full_pre[:tm.start()].strip()
    
    # Extract type from a lone-letter line in pre-anchor (Pattern A vertical)
    if not type_letter:
        for ln in pre_anchor_lines:
            s = ln.strip()
            if s in ("P", "S", "E"):
                type_letter = s
                break
    
    # Extract ticker and category
    ticker_m = TICKER_RE.search(full_pre)
    category_m = CATEGORY_RE.search(full_pre)
    ticker = ticker_m.group(1) if ticker_m else ""
    category = category_m.group(1) if category_m else ""
    
    clean = TICKER_RE.sub("", full_pre)
    clean = CATEGORY_RE.sub("", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    
    # Strip leading amount range bleed (e.g. "$1,001 - $15,000 Chubb Limited..." -> "Chubb Limited...")
    clean = re.sub(r"^\$[\d,]+\s*-\s*\$[\d,]+\s*", "", clean)
    # Strip trailing amount range bleed
    clean = re.sub(r"\s*\$[\d,]+\s*-\s*\$[\d,]+\s*$", "", clean)
    # Strip member name at start (e.g. "Cleo Fields Taiwan..." -> "Taiwan...")
    clean = re.sub(r"^([A-Z][a-z]+\s+){1,3}(?=[A-Z][a-z]+\s+(Common|Ordinary|Class|Stock|Shares|plc|Inc|Corporation|Limited|Treasury|TREASU|TSM|Manufacturing))", "", clean)
    # Trim at first date pattern (sign of next transaction bleeding in)
    date_in_desc = re.search(r"\s+[PSE]\s+\d{1,2}/\d{1,2}/\d{4}", clean)
    if date_in_desc:
        clean = clean[:date_in_desc.start()].strip()
    # Trim at "sold @ $" or "bought @ $" (Description field pollution)
    sold_match = re.search(r"\s+(sold|bought|purchased)\s+@\s+\$", clean, re.IGNORECASE)
    if sold_match:
        clean = clean[:sold_match.start()].strip()
    # Trim at any embedded amount range
    amt_in_desc = re.search(r"\s+\$[\d,]+\s*-\s*\$[\d,]+", clean)
    if amt_in_desc:
        clean = clean[:amt_in_desc.start()].strip()
    clean = clean.strip()

    if not clean or len(clean) < 3:
        return None
    if clean in OWNER_CODES:
        return None
    
    type_map = {"P": "PURCHASE", "S": "SALE", "E": "EXCHANGE"}
    txn_type = type_map.get(type_letter, "UNKNOWN")
    
    amt_min, amt_max = parse_amount_text(amount_text)
    
    return {
        "owner": owner,
        "ticker": ticker,
        "category": category,
        "asset_description": clean[:150],
        "transaction_type": txn_type,
        "transaction_date": txn_date,
        "amount_text": amount_text,
        "amount_min_usd": amt_min,
        "amount_max_usd": amt_max,
    }


def mark_skip_lines(lines):
    """Pre-process lines: mark indices of lines that should be skipped, including
    small-caps heading continuation lines (like multi-line Description: comments)."""
    skip = set()
    for i, line in enumerate(lines):
        s = line.strip()
        if SMALL_CAPS_RE.search(s):
            skip.add(i)
            # Also mark continuation lines: walk forward until a recognizable
            # transaction marker appears (date pair, owner code, asset name pattern,
            # or another small-caps heading)
            for j in range(i + 1, min(i + 8, len(lines))):
                nxt = lines[j].strip()
                if not nxt:
                    continue
                # New section markers — stop continuation
                if SMALL_CAPS_RE.search(nxt):
                    break
                if DATE_PAIR_RE.search(nxt):
                    break
                if nxt in OWNER_CODES:
                    break
                if AMOUNT_FULL_RE.search(nxt) or AMOUNT_START_RE.match(nxt):
                    break
                # Looks like an asset description line (starts with capitalized word)
                # but only if it does NOT look like a comment continuation
                # Continuation typically has lowercase words / numbers / "shares" / "@"
                if (nxt[0].isupper() and 
                    not re.search(r"\b(shares?|sold|bought|purchased|@|\$\d)", nxt, re.IGNORECASE)):
                    break
                # Otherwise, treat as continuation of the previous noise line
                skip.add(j)
    return skip


def parse_ptr_text(text):
    lines = text.split("\n")
    skip_set = mark_skip_lines(lines)
    chunks = chunk_into_transactions(lines)
    transactions = []
    for anchor_idx, start, end in chunks:
        txn = parse_one_transaction(lines, anchor_idx, start, end, skip_set)
        if txn:
            transactions.append(txn)
    return transactions






def store_congressional_trades(filing, transactions, source_url):
    """Insert parsed congressional trades into the database."""
    sys.path.insert(0, str(Path(__file__).parent.parent))
    from db.database import get_conn
    
    member_name = " ".join(p for p in [filing["prefix"], filing["first"], filing["last"], filing["suffix"]] if p).strip()
    state = filing["state_district"][:2] if len(filing["state_district"]) >= 2 else ""
    
    added = 0
    skipped = 0
    now = datetime.now().isoformat()
    
    with get_conn() as conn:
        for txn in transactions:
            # Use composite uniqueness for de-dup
            disclosure_id = f"{filing['doc_id']}-{txn['ticker']}-{txn['transaction_date']}-{txn['transaction_type']}-{txn['amount_min_usd']}"
            try:
                conn.execute("""
                    INSERT INTO congressional_trades
                    (disclosure_id, filing_date, transaction_date, ticker,
                     asset_description, member_name, chamber, state, party,
                     transaction_type, amount_min_usd, amount_max_usd,
                     source_url, fetched_ts)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    disclosure_id, filing["filing_date"], txn["transaction_date"],
                    txn["ticker"], txn["asset_description"], member_name,
                    "HOUSE", state, "",  # party left blank for now
                    txn["transaction_type"], txn["amount_min_usd"], txn["amount_max_usd"],
                    source_url, now,
                ))
                added += 1
            except sqlite3.IntegrityError:
                skipped += 1
            except Exception as e:
                logger.warning(f"House insert failed for {disclosure_id}: {e}")
                skipped += 1
    return added, skipped


def fetch_year_ptrs(year, max_filings=None, verbose=True):
    """Fetch and parse all PTRs for a given year."""
    from db.database import is_house_doc_processed

    if verbose:
        print(f"\n=== Fetching House PTRs for {year} ===")

    xml_text = fetch_index_xml(year)
    if not xml_text:
        return 0, 0, 0

    all_filings = parse_index_xml(xml_text)
    ptrs = [f for f in all_filings if f["filing_type"] == "P"]

    if verbose:
        print(f"Total filings: {len(all_filings)}, PTRs: {len(ptrs)}")

    if max_filings:
        ptrs = ptrs[:max_filings]

    total_added = 0
    total_skipped = 0
    parse_errors = 0
    docs_skipped = 0

    for i, filing in enumerate(ptrs, 1):
        doc_id = filing["doc_id"]
        if is_house_doc_processed(doc_id):
            docs_skipped += 1
            continue

        pdf_url = PDF_URL_TEMPLATE.format(year=year, doc_id=doc_id)
        pdf_bytes = fetch_ptr_pdf(doc_id, year)

        if not pdf_bytes:
            parse_errors += 1
            continue

        transactions = parse_ptr_pdf(pdf_bytes)
        if not transactions:
            continue

        added, skipped = store_congressional_trades(filing, transactions, pdf_url)
        total_added += added
        total_skipped += skipped

        if verbose and i % 10 == 0:
            print(
                f"  [{i}/{len(ptrs)}] added={total_added} skipped={total_skipped} "
                f"doc_skip={docs_skipped} errors={parse_errors}"
            )

    if verbose:
        print(
            f"Done {year}: added={total_added} skipped={total_skipped} "
            f"doc_skip={docs_skipped} errors={parse_errors}"
        )
    elif docs_skipped:
        logger.info(f"  House {year}: skipped {docs_skipped} already-processed PTR PDFs")
    
    sys.path.insert(0, str(Path(__file__).parent.parent))
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO fetch_log (fetch_ts, source, date_fetched, items_added, items_skipped, error)
            VALUES (?,?,?,?,?,?)
        """, (datetime.now().isoformat(), "HOUSE_CLERK_PTR", str(year), total_added, total_skipped, ""))
    
    return total_added, total_skipped, parse_errors


if __name__ == "__main__":
    # Smoke test: fetch 3 most recent PTRs from 2025
    sys.path.insert(0, str(Path(__file__).parent.parent))
    fetch_year_ptrs(2025, max_filings=3, verbose=True)
