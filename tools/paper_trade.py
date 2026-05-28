"""Paper trade CLI — manage paper portfolio positions.

Usage:
    venv/bin/python3 -m tools.paper_trade add STOCK AAPL 100 298.87
    venv/bin/python3 -m tools.paper_trade add CALL AAPL 5 12.50 --strike 310 --exp 2026-06-21
    venv/bin/python3 -m tools.paper_trade add PUT SPY 10 8.25 --strike 520 --exp 2026-07-18 --source convergence_high
    venv/bin/python3 -m tools.paper_trade close 7 305.20
    venv/bin/python3 -m tools.paper_trade list
    venv/bin/python3 -m tools.paper_trade list --open
    venv/bin/python3 -m tools.paper_trade remove 3
"""

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

DB_PATH = ROOT / "db" / "insider.db"


def get_conn():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def fmt_money(val):
    if val is None:
        return "—"
    val = float(val)
    if abs(val) >= 1_000_000:
        return f"${val/1_000_000:.1f}M"
    if abs(val) >= 1_000:
        return f"${val/1_000:.0f}K"
    return f"${val:.0f}"


def latest_price(conn, ticker):
    row = conn.execute("""
        SELECT close_price, price_date FROM ticker_prices
        WHERE ticker=? ORDER BY price_date DESC LIMIT 1
    """, (ticker,)).fetchone()
    return (row["close_price"], row["price_date"]) if row else (None, None)


def compute_pnl(position, current_price=None):
    ptype = position["position_type"]
    qty = position["quantity"]
    entry = position["entry_price"]
    exit_p = position["exit_price"]
    status = position["status"]

    if status == "CLOSED" and exit_p is not None:
        if ptype == "STOCK":
            return qty * (exit_p - entry), exit_p
        else:
            return qty * 100 * (exit_p - entry), exit_p

    if current_price and ptype == "STOCK":
        return qty * (current_price - entry), current_price

    return None, None


def cmd_add(args):
    """Add a new paper trade position."""
    ptype = args.type.upper()
    if ptype not in ("STOCK", "CALL", "PUT"):
        print(f"ERROR: type must be STOCK, CALL, or PUT — got '{ptype}'")
        sys.exit(1)

    if ptype in ("CALL", "PUT"):
        if not args.strike:
            print("ERROR: --strike required for options")
            sys.exit(1)
        if not args.exp:
            print("ERROR: --exp required for options (YYYY-MM-DD)")
            sys.exit(1)

    ticker = args.ticker.upper()
    qty = float(args.quantity)
    entry = float(args.entry_price)
    entry_date = args.date or datetime.now().date().isoformat()

    conn = get_conn()

    # Validate ticker exists in our price data (warn, don't block)
    price, price_date = latest_price(conn, ticker)
    if price is None:
        print(f"WARNING: No price data for {ticker} in ticker_prices. "
              f"P&L won't compute until price fetcher runs.")
    else:
        print(f"Current price for {ticker}: ${price:.2f} ({price_date})")

    conn.execute("""
        INSERT INTO paper_portfolio
          (position_type, ticker, quantity, entry_price, strike, expiration,
           entry_date, entry_signal, notes, status, created_ts)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
    """, (
        ptype, ticker, qty, entry,
        float(args.strike) if args.strike else None,
        args.exp,
        entry_date,
        args.source or None,
        args.notes or None,
        "OPEN",
        datetime.now().isoformat(),
    ))
    conn.commit()

    row_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    if ptype == "STOCK":
        desc = f"{qty:g} shares of {ticker} @ ${entry:.2f}"
        if price:
            pnl = qty * (price - entry)
            color = "+" if pnl >= 0 else ""
            print(f"Current P&L: {color}{fmt_money(pnl)}")
    else:
        desc = f"{qty:g} {ptype} contracts {ticker} ${args.strike} exp {args.exp} @ ${entry:.2f}"

    print(f"\nAdded #{row_id}: {desc}")
    if args.source:
        print(f"Signal: {args.source}")

    # Touch regen flag to rebuild dashboard
    regen_flag = ROOT / ".regen_now"
    regen_flag.touch()

    conn.close()


def cmd_close(args):
    """Close an open position at a given exit price."""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM paper_portfolio WHERE id=?", (args.id,)
    ).fetchone()

    if not row:
        print(f"ERROR: No position with id={args.id}")
        sys.exit(1)

    if row["status"] == "CLOSED":
        print(f"Position #{args.id} is already closed.")
        sys.exit(0)

    exit_price = float(args.exit_price)
    exit_date = args.date or datetime.now().date().isoformat()

    conn.execute("""
        UPDATE paper_portfolio
        SET status='CLOSED', exit_price=?, exit_date=?
        WHERE id=?
    """, (exit_price, exit_date, args.id))
    conn.commit()

    ptype = row["position_type"]
    qty = row["quantity"]
    entry = row["entry_price"]

    if ptype == "STOCK":
        pnl = qty * (exit_price - entry)
        desc = f"{qty:g} shares of {row['ticker']}"
    else:
        pnl = qty * 100 * (exit_price - entry)
        desc = f"{qty:g} {ptype} {row['ticker']} ${row['strike']}"

    color = "+" if pnl >= 0 else ""
    print(f"Closed #{args.id}: {desc}")
    print(f"Entry: ${entry:.2f} → Exit: ${exit_price:.2f}")
    print(f"P&L: {color}{fmt_money(pnl)}")

    regen_flag = ROOT / ".regen_now"
    regen_flag.touch()

    conn.close()


def cmd_list(args):
    """List paper portfolio positions."""
    conn = get_conn()

    where = ""
    if args.open:
        where = "WHERE status='OPEN'"
    elif args.closed:
        where = "WHERE status='CLOSED'"

    rows = conn.execute(f"""
        SELECT * FROM paper_portfolio
        {where}
        ORDER BY status ASC, entry_date DESC
    """).fetchall()

    if not rows:
        print("No positions found.")
        conn.close()
        return

    total_open_pnl = 0.0
    total_closed_pnl = 0.0

    print(f"\n{'#':>4}  {'Type':<6}  {'Ticker':<10}  {'Qty':>6}  "
          f"{'Entry':>8}  {'Current':>8}  {'P&L':>10}  "
          f"{'Status':<8}  {'Signal':<20}  {'Date'}")
    print("-" * 110)

    for p in rows:
        ptype = p["position_type"]
        ticker = p["ticker"]
        qty = p["quantity"]
        entry = p["entry_price"]
        status = p["status"]

        current_price, price_date = latest_price(conn, ticker)
        pnl, used_price = compute_pnl(p, current_price)

        if ptype == "STOCK":
            ticker_str = ticker
        else:
            ticker_str = f"{ticker} {ptype[:1]}{p['strike']}"

        current_str = f"${used_price:.2f}" if used_price else "—"
        if pnl is not None:
            pnl_str = f"{'+' if pnl >= 0 else ''}{fmt_money(pnl)}"
            if status == "OPEN":
                total_open_pnl += pnl
            else:
                total_closed_pnl += pnl
        else:
            pnl_str = "—"

        signal = (p["entry_signal"] or "")[:18]
        print(f"{p['id']:>4}  {ptype:<6}  {ticker_str:<10}  {qty:>6.0f}  "
              f"${entry:>7.2f}  {current_str:>8}  {pnl_str:>10}  "
              f"{status:<8}  {signal:<20}  {p['entry_date']}")

    print("-" * 110)
    if total_open_pnl != 0 or total_closed_pnl != 0:
        print(f"{'Open P&L:':>60} {'+' if total_open_pnl >= 0 else ''}{fmt_money(total_open_pnl)}")
        print(f"{'Closed P&L:':>60} {'+' if total_closed_pnl >= 0 else ''}{fmt_money(total_closed_pnl)}")
        total = total_open_pnl + total_closed_pnl
        print(f"{'Total P&L:':>60} {'+' if total >= 0 else ''}{fmt_money(total)}")

    conn.close()


def cmd_remove(args):
    """Remove a position by id (use with caution)."""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM paper_portfolio WHERE id=?", (args.id,)
    ).fetchone()
    if not row:
        print(f"ERROR: No position with id={args.id}")
        sys.exit(1)

    confirm = input(
        f"Remove #{args.id}: {row['position_type']} {row['ticker']} "
        f"{row['quantity']}x @ ${row['entry_price']}? [y/N] "
    )
    if confirm.lower() != "y":
        print("Cancelled.")
        conn.close()
        return

    conn.execute("DELETE FROM paper_portfolio WHERE id=?", (args.id,))
    conn.commit()
    print(f"Removed #{args.id}")
    conn.close()


def main():
    parser = argparse.ArgumentParser(
        prog="paper_trade",
        description="Manage insider-agent paper portfolio positions"
    )
    sub = parser.add_subparsers(dest="command")

    # add
    add_p = sub.add_parser("add", help="Add a new paper position")
    add_p.add_argument("type", choices=["STOCK","CALL","PUT","stock","call","put"],
                       help="Position type")
    add_p.add_argument("ticker", help="Ticker symbol")
    add_p.add_argument("quantity", type=float, help="Shares or contracts")
    add_p.add_argument("entry_price", type=float, help="Entry price per share/contract")
    add_p.add_argument("--strike", type=float, help="Strike price (options only)")
    add_p.add_argument("--exp", help="Expiration date YYYY-MM-DD (options only)")
    add_p.add_argument("--source", help="Signal source (e.g. convergence_long_high)")
    add_p.add_argument("--notes", help="Optional notes")
    add_p.add_argument("--date", help="Entry date YYYY-MM-DD (default: today)")

    # close
    close_p = sub.add_parser("close", help="Close a position")
    close_p.add_argument("id", type=int, help="Position ID")
    close_p.add_argument("exit_price", type=float, help="Exit price")
    close_p.add_argument("--date", help="Exit date YYYY-MM-DD (default: today)")

    # list
    list_p = sub.add_parser("list", help="List positions")
    list_p.add_argument("--open", action="store_true", help="Open only")
    list_p.add_argument("--closed", action="store_true", help="Closed only")

    # remove
    rem_p = sub.add_parser("remove", help="Remove a position by ID")
    rem_p.add_argument("id", type=int, help="Position ID to remove")

    args = parser.parse_args()

    if args.command == "add":
        cmd_add(args)
    elif args.command == "close":
        cmd_close(args)
    elif args.command == "list":
        cmd_list(args)
    elif args.command == "remove":
        cmd_remove(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
