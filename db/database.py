"""Database setup and helpers for insider-agent."""
import sqlite3
from pathlib import Path
from contextlib import contextmanager

from config.settings import DB_PATH


@contextmanager
def get_conn():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_schema():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS insider_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                accession_number TEXT,
                filing_date TEXT,
                transaction_date TEXT,
                ticker TEXT,
                company_name TEXT,
                company_cik TEXT,
                insider_name TEXT,
                insider_cik TEXT,
                insider_title TEXT,
                is_director INTEGER,
                is_officer INTEGER,
                is_ten_percent_owner INTEGER,
                transaction_code TEXT,
                transaction_type TEXT,
                shares REAL,
                price_per_share REAL,
                total_value_usd REAL,
                shares_owned_after REAL,
                ownership_form TEXT,
                is_derivative INTEGER,
                source_url TEXT,
                fetched_ts TEXT,
                UNIQUE(accession_number, insider_cik, transaction_date,
                       transaction_code, shares, price_per_share)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_insider_ticker ON insider_trades(ticker)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_insider_filing_date ON insider_trades(filing_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_insider_transaction_date ON insider_trades(transaction_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_insider_accession ON insider_trades(accession_number)")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS congressional_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                disclosure_id TEXT UNIQUE,
                filing_date TEXT,
                transaction_date TEXT,
                ticker TEXT,
                asset_description TEXT,
                member_name TEXT,
                chamber TEXT,
                state TEXT,
                party TEXT,
                transaction_type TEXT,
                amount_min_usd REAL,
                amount_max_usd REAL,
                source_url TEXT,
                fetched_ts TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_congress_ticker ON congressional_trades(ticker)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_congress_filing_date ON congressional_trades(filing_date)")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                detected_ts TEXT,
                ticker TEXT,
                signal_type TEXT,
                signal_strength REAL,
                contributing_trade_ids TEXT,
                notes TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS fetch_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fetch_ts TEXT,
                source TEXT,
                date_fetched TEXT,
                items_added INTEGER,
                items_skipped INTEGER,
                error TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_sec_filings (
                accession_number TEXT PRIMARY KEY,
                filing_date TEXT,
                processed_ts TEXT
            )
        """)
        conn.execute("""
            INSERT OR IGNORE INTO processed_sec_filings (accession_number, filing_date, processed_ts)
            SELECT DISTINCT accession_number, filing_date, fetched_ts
            FROM insider_trades
            WHERE accession_number IS NOT NULL
        """)


def get_known_sec_accessions() -> set:
    """Return accession numbers already fetched (skip re-downloading XML)."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT accession_number FROM processed_sec_filings
            UNION
            SELECT DISTINCT accession_number FROM insider_trades
            WHERE accession_number IS NOT NULL
        """).fetchall()
    return {r[0] for r in rows}


def mark_sec_filing_processed(accession_number: str, filing_date: str, processed_ts: str):
    with get_conn() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO processed_sec_filings (accession_number, filing_date, processed_ts)
            VALUES (?, ?, ?)
        """, (accession_number, filing_date, processed_ts))


def is_house_doc_processed(doc_id: str) -> bool:
    """True if we already have trades stored for this House DocID."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM congressional_trades WHERE disclosure_id LIKE ? LIMIT 1",
            (f"{doc_id}-%",),
        ).fetchone()
        return row is not None


def get_latest_fetch_log_id() -> int:
    with get_conn() as conn:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) AS n FROM fetch_log").fetchone()
        return row["n"]


if __name__ == "__main__":
    init_schema()
    print(f"Schema initialized at {DB_PATH}")
