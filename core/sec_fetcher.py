"""Fetch insider trades from SEC EDGAR Form 4 filings.

SEC EDGAR provides daily index files listing all filings. We:
1. Pull the daily index for each date we want
2. Filter to Form 4 filings only
3. For each Form 4, fetch the XML and parse the transaction details
4. Store transactions in the database

SEC requires User-Agent identifying who's making requests. Rate limit: 10 req/sec.
"""

import logging
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

import requests

from config.settings import USER_AGENT, SEC_REQUEST_DELAY

logger = logging.getLogger(__name__)

HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}

DAILY_INDEX_URL = "https://www.sec.gov/Archives/edgar/daily-index/{year}/QTR{quarter}/form.{date}.idx"
FILING_BASE_URL = "https://www.sec.gov/Archives/edgar/data"

REQUEST_DELAY = SEC_REQUEST_DELAY


def get_quarter(date_obj):
    return (date_obj.month - 1) // 3 + 1


def fetch_with_delay(url, max_retries=3):
    """GET with rate limiting and retry."""
    for attempt in range(max_retries):
        try:
            time.sleep(REQUEST_DELAY)
            resp = requests.get(url, headers=HEADERS, timeout=30)
            if resp.status_code == 200:
                return resp
            elif resp.status_code == 429:
                logger.warning(f"Rate limited on {url}, sleeping 30s")
                time.sleep(30)
            else:
                logger.warning(f"HTTP {resp.status_code} on {url}")
                return None
        except Exception as e:
            logger.warning(f"Request failed (attempt {attempt+1}): {e}")
            time.sleep(2)
    return None


def fetch_daily_form4_index(date_obj):
    """Get list of all Form 4 filings on a specific date.

    Returns list of dicts with: form_type, company, cik, filename
    """
    quarter = get_quarter(date_obj)
    date_str = date_obj.strftime("%Y%m%d")
    url = DAILY_INDEX_URL.format(year=date_obj.year, quarter=quarter, date=date_str)

    resp = fetch_with_delay(url)
    if not resp:
        return []

    # The form.YYYYMMDD.idx file is fixed-width text
    # Skip header lines, then parse rows
    lines = resp.text.split("\n")
    filings = []
    in_data = False

    for line in lines:
        if line.startswith("---"):
            in_data = True
            continue
        if not in_data:
            continue
        if len(line) < 100:
            continue

        # Fixed-width columns in form.idx (verified by inspection):
        # Form Type (chars 0-16, 17 wide), Company Name (17-78, 62 wide),
        # CIK (79-90, 12 wide), Date Filed (91-102, 12 wide), Filename (103+)
        form_type = line[0:17].strip()
        company = line[17:79].strip()
        cik = line[79:91].strip()
        date_filed = line[91:103].strip()
        filename = line[103:].strip()

        # Form 4 and amendments (4/A)
        if form_type in ("4", "4/A"):
            filings.append({
                "form_type": form_type,
                "company": company,
                "cik": cik,
                "date_filed": date_filed,
                "filename": filename,
            })

    return filings


def get_filing_xml_url(filename, cik):
    """Form 4 filings have an associated XML data file. Convert the .txt path
    to the directory listing URL, then we'll find the .xml file."""
    # filename is like: edgar/data/320193/0000320193-26-000056.txt
    # We need to find the actual XML doc inside that filing
    txt_path = filename
    base_path = txt_path.rsplit("/", 1)[0]  # edgar/data/320193
    accession_raw = txt_path.rsplit("/", 1)[1].replace(".txt", "")
    accession_clean = accession_raw.replace("-", "")
    # Index URL for this filing
    index_url = f"https://www.sec.gov/Archives/{base_path}/{accession_clean}/"
    return index_url, accession_raw


def find_form4_xml(index_url):
    """Hit the filing index page and find the primary Form 4 XML file."""
    resp = fetch_with_delay(index_url)
    if not resp:
        return None
    # Look for any .xml file that's the primary form data
    matches = re.findall(r'href="([^"]+\.xml)"', resp.text, re.IGNORECASE)
    for m in matches:
        # Skip XBRL/schema files; primary Form 4 usually has no "xslF345" prefix in name
        # but the actual filename pattern varies. We grab the first .xml that looks like form data.
        if "primary" in m.lower() or m.endswith(".xml"):
            if m.startswith("/"):
                return f"https://www.sec.gov{m}"
            elif m.startswith("http"):
                return m
            else:
                return index_url.rstrip("/") + "/" + m
    return None


def parse_form4_xml(xml_text, source_url):
    """Parse Form 4 XML into transaction records.

    Returns a list of transaction dicts (one filing can have multiple transactions).
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        logger.warning(f"XML parse error: {e}")
        return []

    # Form 4 schema fields we care about
    issuer = root.find(".//issuer")
    if issuer is None:
        return []

    ticker = (issuer.findtext("issuerTradingSymbol") or "").strip().upper()
    company_name = (issuer.findtext("issuerName") or "").strip()
    company_cik = (issuer.findtext("issuerCik") or "").strip().lstrip("0")

    reporting_owner = root.find(".//reportingOwner")
    if reporting_owner is None:
        return []

    insider_name = (reporting_owner.findtext("reportingOwnerId/rptOwnerName") or "").strip()
    insider_cik = (reporting_owner.findtext("reportingOwnerId/rptOwnerCik") or "").strip().lstrip("0")

    rel = reporting_owner.find("reportingOwnerRelationship")
    is_director = 0
    is_officer = 0
    is_ten_percent_owner = 0
    insider_title = ""
    if rel is not None:
        is_director = 1 if (rel.findtext("isDirector") or "").strip() in ("1", "true") else 0
        is_officer = 1 if (rel.findtext("isOfficer") or "").strip() in ("1", "true") else 0
        is_ten_percent_owner = 1 if (rel.findtext("isTenPercentOwner") or "").strip() in ("1", "true") else 0
        insider_title = (rel.findtext("officerTitle") or "").strip()

    transactions = []

    # Non-derivative transactions (actual stock trades)
    for txn in root.findall(".//nonDerivativeTransaction"):
        coding = txn.find("transactionCoding")
        amounts = txn.find("transactionAmounts")
        post_amounts = txn.find("postTransactionAmounts")
        ownership_nature = txn.find("ownershipNature")

        if coding is None or amounts is None:
            continue

        transaction_code = (coding.findtext("transactionCode") or "").strip()
        transaction_date = (txn.findtext("transactionDate/value") or "").strip()
        shares_str = (amounts.findtext("transactionShares/value") or "0").strip()
        price_str = (amounts.findtext("transactionPricePerShare/value") or "0").strip()
        ad_code = (amounts.findtext("transactionAcquiredDisposedCode/value") or "").strip()
        shares_owned_after_str = "0"
        if post_amounts is not None:
            shares_owned_after_str = (post_amounts.findtext("sharesOwnedFollowingTransaction/value") or "0").strip()
        ownership_form = ""
        if ownership_nature is not None:
            ownership_form = (ownership_nature.findtext("directOrIndirectOwnership/value") or "").strip()

        try:
            shares = float(shares_str)
        except ValueError:
            shares = 0.0
        try:
            price = float(price_str)
        except ValueError:
            price = 0.0
        try:
            shares_owned_after = float(shares_owned_after_str)
        except ValueError:
            shares_owned_after = 0.0

        total_value = shares * price

        transactions.append({
            "ticker": ticker,
            "company_name": company_name,
            "company_cik": company_cik,
            "insider_name": insider_name,
            "insider_cik": insider_cik,
            "insider_title": insider_title,
            "is_director": is_director,
            "is_officer": is_officer,
            "is_ten_percent_owner": is_ten_percent_owner,
            "transaction_code": transaction_code,
            "transaction_type": "ACQUIRE" if ad_code == "A" else "DISPOSE" if ad_code == "D" else "",
            "transaction_date": transaction_date,
            "shares": shares,
            "price_per_share": price,
            "total_value_usd": total_value,
            "shares_owned_after": shares_owned_after,
            "ownership_form": ownership_form,
            "is_derivative": 0,
            "source_url": source_url,
        })

    return transactions


def store_transactions(transactions, accession_number, filing_date):
    """Insert parsed transactions into the database. Skips duplicates."""
    from db.database import get_conn

    added = 0
    skipped = 0
    now = datetime.now().isoformat()
    with get_conn() as conn:
        for txn in transactions:
            try:
                conn.execute("""
                    INSERT INTO insider_trades
                    (accession_number, filing_date, transaction_date, ticker, company_name,
                     company_cik, insider_name, insider_cik, insider_title,
                     is_director, is_officer, is_ten_percent_owner,
                     transaction_code, transaction_type, shares, price_per_share,
                     total_value_usd, shares_owned_after, ownership_form, is_derivative,
                     source_url, fetched_ts)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    accession_number, filing_date, txn["transaction_date"],
                    txn["ticker"], txn["company_name"], txn["company_cik"],
                    txn["insider_name"], txn["insider_cik"], txn["insider_title"],
                    txn["is_director"], txn["is_officer"], txn["is_ten_percent_owner"],
                    txn["transaction_code"], txn["transaction_type"],
                    txn["shares"], txn["price_per_share"], txn["total_value_usd"],
                    txn["shares_owned_after"], txn["ownership_form"], txn["is_derivative"],
                    txn["source_url"], now,
                ))
                added += 1
            except sqlite3.IntegrityError:
                skipped += 1
            except Exception as e:
                logger.warning(f"Insert failed for {accession_number}: {e}")
    return added, skipped


def fetch_date(date_obj, max_filings=None, verbose=True):
    """Fetch all Form 4 filings for one date and store in DB."""
    from db.database import get_conn, get_known_sec_accessions, mark_sec_filing_processed

    date_str = date_obj.strftime("%Y-%m-%d")
    if verbose:
        print(f"\n=== Fetching Form 4 index for {date_str} ===")

    filings = fetch_daily_form4_index(date_obj)
    if verbose:
        print(f"Found {len(filings)} Form 4 filings")

    if max_filings:
        filings = filings[:max_filings]

    known_accessions = get_known_sec_accessions()
    total_added = 0
    total_skipped = 0
    filings_skipped = 0
    parse_errors = 0
    now = datetime.now().isoformat()

    for i, filing in enumerate(filings, 1):
        index_url, accession = get_filing_xml_url(filing["filename"], filing["cik"])

        if accession in known_accessions:
            filings_skipped += 1
            continue

        xml_url = find_form4_xml(index_url)
        if not xml_url:
            parse_errors += 1
            continue

        resp = fetch_with_delay(xml_url)
        if not resp:
            parse_errors += 1
            continue

        transactions = parse_form4_xml(resp.text, xml_url)
        if transactions:
            added, skipped = store_transactions(transactions, accession, date_str)
            total_added += added
            total_skipped += skipped

        mark_sec_filing_processed(accession, date_str, now)
        known_accessions.add(accession)

        if verbose and i % 25 == 0:
            print(
                f"  [{i}/{len(filings)}] added={total_added} skipped={total_skipped} "
                f"filing_skip={filings_skipped} errors={parse_errors}"
            )

    if verbose:
        print(
            f"Done {date_str}: added={total_added} txn_skip={total_skipped} "
            f"filing_skip={filings_skipped} errors={parse_errors}"
        )
    elif filings_skipped:
        logger.info(
            f"  {date_str}: skipped {filings_skipped} already-processed filings "
            f"(fetched {len(filings) - filings_skipped} new)"
        )

    with get_conn() as conn:
        conn.execute("""
            INSERT INTO fetch_log (fetch_ts, source, date_fetched, items_added, items_skipped, error)
            VALUES (?,?,?,?,?,?)
        """, (
            datetime.now().isoformat(), "SEC_EDGAR_FORM_4", date_str,
            total_added, total_skipped + filings_skipped, "",
        ))

    return total_added, total_skipped + filings_skipped, parse_errors


if __name__ == "__main__":
    # Quick smoke test: fetch yesterday's Form 4 filings (limited to 3)
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent))
    yesterday = datetime.now() - timedelta(days=1)
    fetch_date(yesterday, max_filings=3, verbose=True)
