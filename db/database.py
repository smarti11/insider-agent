"""Database setup and helpers for insider-agent."""
import sqlite3
from pathlib import Path
from datetime import datetime
from contextlib import contextmanager

DB_PATH = Path(__file__).parent / "insider.db"


@contextmanager
def get_conn():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_schema():
    with get_conn() as conn:
        # Insider trades from SEC Form 4
        conn.execute("""
            CREATE TABLE IF NOT EXISTS insider_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                accession_number TEXT UNIQUE,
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
                fetched_ts TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_insider_ticker ON insider_trades(ticker)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_insider_filing_date ON insider_trades(filing_date)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_insider_transaction_date ON insider_trades(transaction_date)")

        # Congressional trades (placeholder for Phase A.2)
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

        # Detected signals (Phase C will populate)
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

        # Track fetcher progress to avoid re-fetching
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


if __name__ == "__main__":
    init_schema()
    print(f"Schema initialized at {DB_PATH}")
