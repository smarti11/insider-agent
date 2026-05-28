"""Ingest House filings metadata from XML index only.

Stores all PTRs (and other filings) with member name, filing date, and PDF URL.
Does NOT parse PDFs — just builds the index for the dashboard.
"""

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from core.house_fetcher import fetch_index_xml, parse_index_xml, PDF_URL_TEMPLATE
from db.database import get_conn


def ingest_year(year):
    print(f"\n=== Ingesting {year} House filings ===")
    xml_text = fetch_index_xml(year)
    if not xml_text:
        print(f"Failed to fetch {year} XML")
        return 0, 0

    filings = parse_index_xml(xml_text)
    print(f"Parsed {len(filings)} filings from XML")

    added = 0
    skipped = 0
    now = datetime.now().isoformat()

    with get_conn() as conn:
        for f in filings:
            pdf_url = PDF_URL_TEMPLATE.format(year=year, doc_id=f["doc_id"])
            try:
                conn.execute("""
                    INSERT INTO house_filings
                    (doc_id, filing_year, filing_date, filing_type,
                     member_prefix, member_first, member_last, member_suffix,
                     state_district, pdf_url, fetched_ts)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    f["doc_id"], str(year), f["filing_date"], f["filing_type"],
                    f["prefix"], f["first"], f["last"], f["suffix"],
                    f["state_district"], pdf_url, now,
                ))
                added += 1
            except Exception:
                skipped += 1

    print(f"Year {year}: added={added}, skipped={skipped} (already in DB)")
    return added, skipped


if __name__ == "__main__":
    total_added = 0
    for year in [2025, 2026]:
        a, s = ingest_year(year)
        total_added += a
    print(f"\n=== TOTAL: {total_added} filings added ===")
