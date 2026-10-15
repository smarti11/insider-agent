"""Phase A analytics for insider-agent dashboard.

Standalone module providing cross-stream convergence queries,
sector heatmap, member portfolio performance, and paper portfolio
rendering. Imported by dashboard/builder.py after patching.

All functions take a sqlite3.Row-enabled connection as first argument.
All functions return empty lists / safe defaults on any error.
"""

import logging
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT = Path(__file__).parent.parent
DB_PATH = ROOT / "db" / "insider.db"

# ============================================================
# Helpers
# ============================================================

def fmt_money(val):
    if val is None:
        return "—"
    val = float(val)
    if abs(val) >= 1_000_000:
        return f"${val/1_000_000:.1f}M"
    if abs(val) >= 1_000:
        return f"${val/1_000:.0f}K"
    return f"${val:.0f}"


def parse_congress_date_to_iso(date_str):
    """Convert MM/DD/YYYY to YYYY-MM-DD. Returns None on failure."""
    if not date_str or "/" not in date_str:
        return None
    parts = date_str.split("/")
    if len(parts) != 3:
        return None
    try:
        m, d, y = parts
        return f"{y}-{int(m):02d}-{int(d):02d}"
    except (ValueError, TypeError):
        return None


def _congress_window(conn, days_back):
    """Register congress_iso() on conn and return (sql_clause, params).

    congressional_trades dates are stored as M/D/YYYY text, so they can't be
    compared to date('now', ...) directly. Filters on filing_date (disclosure),
    since transactions are typically disclosed 30-45 days late and a
    transaction-date window would hide nearly everything recent.
    """
    conn.create_function("congress_iso", 1, parse_congress_date_to_iso,
                         deterministic=True)
    return ("AND congress_iso(filing_date) >= date('now', ?, 'localtime')",
            (f"-{days_back} days",))


def bracket_midpoint(amount_min, amount_max):
    """Return midpoint for a disclosure amount bracket."""
    if not amount_min:
        return 0
    if amount_max:
        return (float(amount_min) + float(amount_max)) / 2
    return float(amount_min)


# ============================================================
# LONG CONVERGENCE (HIGH CONVICTION)
# ============================================================

def get_convergence_long_high(conn, days_back=30):
    """Tickers where 2+ insiders AND 1+ Congress member are buying."""
    try:
        cw_sql, cw_params = _congress_window(conn, days_back)
        rows = conn.execute(f"""
            WITH insider_buys AS (
                SELECT
                    ticker,
                    COUNT(DISTINCT insider_name) AS n_insiders,
                    COUNT(*) AS n_trades,
                    SUM(COALESCE(shares * price_per_share, 0)) AS total_dollar,
                    MIN(date(transaction_date)) AS earliest,
                    MAX(date(transaction_date)) AS latest
                FROM insider_trades
                WHERE transaction_code = 'P'
                  AND transaction_date >= date('now', ?, 'localtime')
                  AND ticker IS NOT NULL AND ticker != ''
                  AND LENGTH(ticker) <= 5
                GROUP BY ticker
                HAVING COUNT(DISTINCT insider_name) >= 2
            ),
            congress_buys AS (
                SELECT
                    ticker,
                    COUNT(DISTINCT member_name) AS n_members,
                    COUNT(*) AS n_trades,
                    SUM(COALESCE(
                        (amount_min_usd + amount_max_usd) / 2.0,
                        amount_min_usd, 0)) AS total_dollar
                FROM congressional_trades
                WHERE transaction_type = 'PURCHASE'
                  AND ticker IS NOT NULL AND ticker != ''
                  AND LENGTH(ticker) <= 5
                  {cw_sql}
                GROUP BY ticker
                HAVING COUNT(DISTINCT member_name) >= 1
            )
            SELECT
                ib.ticker,
                ib.n_insiders,
                ib.n_trades  AS insider_trades,
                ib.total_dollar AS insider_dollar,
                cb.n_members AS congress_members,
                cb.n_trades  AS congress_trades,
                cb.total_dollar AS congress_dollar,
                ib.earliest,
                ib.latest,
                COALESCE(ts.sector, '—') AS sector,
                COALESCE(ts.company_name, ib.ticker) AS company_name
            FROM insider_buys ib
            JOIN congress_buys cb ON ib.ticker = cb.ticker
            LEFT JOIN ticker_sectors ts ON ts.ticker = ib.ticker
            ORDER BY (ib.n_insiders + cb.n_members) DESC,
                     ib.total_dollar DESC
            LIMIT 40
        """, (f"-{days_back} days", *cw_params)).fetchall()
        return rows
    except Exception as e:
        logger.warning(f"get_convergence_long_high failed: {e}")
        return []


# ============================================================
# LONG SIGNALS (MEDIUM CONVICTION)
# ============================================================

def get_convergence_long_medium(conn, days_back=30, exclude_tickers=None):
    """Strong single-stream signals: 3+ insider cluster OR 2+ Congress buyers."""
    try:
        excl = tuple(exclude_tickers or [])
        excl_clause = f"AND ticker NOT IN ({','.join('?'*len(excl))})" if excl else ""

        insider_rows = conn.execute(f"""
            SELECT
                ticker,
                'INSIDER_CLUSTER' AS signal_type,
                COUNT(DISTINCT insider_name) AS n,
                COUNT(*) AS n_trades,
                SUM(COALESCE(shares * price_per_share, 0)) AS total_dollar
            FROM insider_trades
            WHERE transaction_code = 'P'
              AND transaction_date >= date('now', ?, 'localtime')
              AND ticker IS NOT NULL AND ticker != ''
              AND LENGTH(ticker) <= 5
              {excl_clause}
            GROUP BY ticker
            HAVING COUNT(DISTINCT insider_name) >= 3
        """, (f"-{days_back} days", *excl)).fetchall()

        cw_sql, cw_params = _congress_window(conn, days_back)
        congress_rows = conn.execute(f"""
            SELECT
                ticker,
                'CONGRESS_CLUSTER' AS signal_type,
                COUNT(DISTINCT member_name) AS n,
                COUNT(*) AS n_trades,
                SUM(COALESCE(
                    (amount_min_usd + amount_max_usd) / 2.0,
                    amount_min_usd, 0)) AS total_dollar
            FROM congressional_trades
            WHERE transaction_type = 'PURCHASE'
              AND ticker IS NOT NULL AND ticker != ''
              AND LENGTH(ticker) <= 5
              {cw_sql}
              {excl_clause}
            GROUP BY ticker
            HAVING COUNT(DISTINCT member_name) >= 2
        """, (*cw_params, *excl)).fetchall()

        # Merge, enrich with sector
        combined = {}
        for row in list(insider_rows) + list(congress_rows):
            ticker = row[0]
            if ticker not in combined:
                combined[ticker] = row
            else:
                # Ticker has both — prefer the one with more participants
                if row[2] > combined[ticker][2]:
                    combined[ticker] = row

        results = []
        for ticker, row in combined.items():
            sector_row = conn.execute(
                "SELECT sector, company_name FROM ticker_sectors WHERE ticker=?",
                (ticker,)
            ).fetchone()
            sector = sector_row["sector"] if sector_row else "—"
            company = sector_row["company_name"] if sector_row else ticker
            results.append((
                row[0], row[1], row[2], row[3], row[4],
                sector or "—", company or ticker
            ))

        results.sort(key=lambda x: x[2], reverse=True)
        return results[:60]
    except Exception as e:
        logger.warning(f"get_convergence_long_medium failed: {e}")
        return []


# ============================================================
# SHORT WATCH
# ============================================================

def get_short_watch(conn, days_back=30):
    """Tickers where 3+ insiders AND 1+ Congress member are selling."""
    try:
        cw_sql, cw_params = _congress_window(conn, days_back)
        rows = conn.execute(f"""
            WITH insider_sells AS (
                SELECT
                    ticker,
                    COUNT(DISTINCT insider_name) AS n_insiders,
                    COUNT(*) AS n_trades,
                    SUM(COALESCE(shares * price_per_share, 0)) AS total_dollar
                FROM insider_trades
                WHERE transaction_code = 'S'
                  AND transaction_date >= date('now', ?, 'localtime')
                  AND ticker IS NOT NULL AND ticker != ''
                  AND LENGTH(ticker) <= 5
                GROUP BY ticker
                HAVING COUNT(DISTINCT insider_name) >= 3
            ),
            conflicting_buys AS (
                SELECT ticker,
                       COUNT(DISTINCT insider_name) AS n_buyers
                FROM insider_trades
                WHERE transaction_code = 'P'
                  AND transaction_date >= date('now', ?, 'localtime')
                  AND ticker IS NOT NULL AND ticker != ''
                GROUP BY ticker
            ),
            congress_sells AS (
                SELECT
                    ticker,
                    COUNT(DISTINCT member_name) AS n_members,
                    COUNT(*) AS n_trades
                FROM congressional_trades
                WHERE transaction_type = 'SALE'
                  AND ticker IS NOT NULL AND ticker != ''
                  AND LENGTH(ticker) <= 5
                  {cw_sql}
                GROUP BY ticker
                HAVING COUNT(DISTINCT member_name) >= 1
            )
            SELECT
                isell.ticker,
                isell.n_insiders,
                isell.n_trades AS insider_trades,
                isell.total_dollar AS insider_dollar,
                cs.n_members AS congress_members,
                cs.n_trades AS congress_trades,
                COALESCE(cb.n_buyers, 0) AS conflicting_buyers,
                COALESCE(ts.sector, '—') AS sector,
                COALESCE(ts.company_name, isell.ticker) AS company_name
            FROM insider_sells isell
            JOIN congress_sells cs ON isell.ticker = cs.ticker
            LEFT JOIN conflicting_buys cb ON cb.ticker = isell.ticker
            LEFT JOIN ticker_sectors ts ON ts.ticker = isell.ticker
            WHERE COALESCE(cb.n_buyers, 0) < 2
            ORDER BY (isell.n_insiders + cs.n_members) DESC
            LIMIT 30
        """, (f"-{days_back} days", f"-{days_back} days", *cw_params)).fetchall()
        return rows
    except Exception as e:
        logger.warning(f"get_short_watch failed: {e}")
        return []


# ============================================================
# SECTOR HEATMAP
# ============================================================

def get_sector_heatmap(conn, days_back=30):
    """Buy/sell pressure by GICS sector across both streams."""
    try:
        # Two separate queries then merge in Python — avoids UNION ORDER BY
        # limitation in SQLite where column aliases aren't visible to ORDER BY
        insider_rows = conn.execute("""
            SELECT
                COALESCE(NULLIF(ts.sector,''), 'Unknown') AS sector,
                SUM(CASE WHEN it.transaction_code='P' THEN 1 ELSE 0 END) AS i_buys,
                SUM(CASE WHEN it.transaction_code='S' THEN 1 ELSE 0 END) AS i_sells,
                SUM(CASE WHEN it.transaction_code='P'
                    THEN COALESCE(it.shares*it.price_per_share,0) ELSE 0 END) AS i_buy_usd
            FROM insider_trades it
            LEFT JOIN ticker_sectors ts ON ts.ticker = it.ticker
            WHERE it.transaction_date >= date('now', ?, 'localtime')
              AND it.ticker IS NOT NULL AND it.ticker != ''
              AND LENGTH(it.ticker) <= 5
            GROUP BY COALESCE(NULLIF(ts.sector,''), 'Unknown')
        """, (f"-{days_back} days",)).fetchall()

        cw_sql, cw_params = _congress_window(conn, days_back)
        congress_rows = conn.execute(f"""
            SELECT
                COALESCE(NULLIF(ts.sector,''), 'Unknown') AS sector,
                SUM(CASE WHEN ct.transaction_type='PURCHASE' THEN 1 ELSE 0 END) AS c_buys,
                SUM(CASE WHEN ct.transaction_type='SALE' THEN 1 ELSE 0 END) AS c_sells
            FROM congressional_trades ct
            LEFT JOIN ticker_sectors ts ON ts.ticker = ct.ticker
            WHERE ct.ticker IS NOT NULL AND ct.ticker != ''
              AND LENGTH(ct.ticker) <= 5
              {cw_sql.replace("filing_date", "ct.filing_date")}
            GROUP BY COALESCE(NULLIF(ts.sector,''), 'Unknown')
        """, cw_params).fetchall()

        # Merge in Python
        insider_map = {r["sector"]: r for r in insider_rows}
        congress_map = {r["sector"]: r for r in congress_rows}
        all_sectors = set(insider_map) | set(congress_map)

        results = []
        for sector in all_sectors:
            ir = insider_map.get(sector)
            cr = congress_map.get(sector)
            i_buys  = ir["i_buys"]  if ir else 0
            i_sells = ir["i_sells"] if ir else 0
            i_usd   = ir["i_buy_usd"] if ir else 0
            c_buys  = cr["c_buys"]  if cr else 0
            c_sells = cr["c_sells"] if cr else 0
            results.append((sector, i_buys, i_sells, i_usd, c_buys, c_sells))

        results.sort(key=lambda x: (x[1] + x[4]), reverse=True)
        return results[:20]
    except Exception as e:
        logger.warning(f"get_sector_heatmap failed: {e}")
        return []


# ============================================================
# MEMBER PORTFOLIO PERFORMANCE
# ============================================================

def get_member_performance(conn, chamber="HOUSE", min_trades=5, top_n=5):
    """Estimate member portfolio performance using price data."""
    try:
        trades = conn.execute("""
            SELECT member_name, ticker, transaction_type,
                   transaction_date, amount_min_usd, amount_max_usd
            FROM congressional_trades
            WHERE chamber = ?
              AND ticker IS NOT NULL AND ticker != ''
              AND LENGTH(ticker) <= 5
              AND transaction_type IN ('PURCHASE','SALE')
              AND transaction_date IS NOT NULL
        """, (chamber,)).fetchall()

        member_data = defaultdict(lambda: {
            "n_trades": 0, "n_wins": 0,
            "total_invested": 0.0, "total_return": 0.0,
            "best_trade": None, "worst_trade": None,
        })

        for row in trades:
            member = row["member_name"]
            ticker = row["ticker"]
            ttype = row["transaction_type"]
            date_str = row["transaction_date"]
            amin = row["amount_min_usd"]
            amax = row["amount_max_usd"]

            iso_date = parse_congress_date_to_iso(date_str)
            if not iso_date:
                continue

            entry_row = conn.execute("""
                SELECT close_price FROM ticker_prices
                WHERE ticker=?
                  AND price_date >= ?
                  AND price_date <= date(?, '+5 days')
                ORDER BY price_date ASC LIMIT 1
            """, (ticker, iso_date, iso_date)).fetchone()
            if not entry_row:
                continue
            entry_price = entry_row["close_price"]
            if not entry_price or entry_price <= 0:
                continue

            current_row = conn.execute("""
                SELECT close_price FROM ticker_prices
                WHERE ticker=? ORDER BY price_date DESC LIMIT 1
            """, (ticker,)).fetchone()
            if not current_row:
                continue
            current_price = current_row["close_price"]
            if not current_price or current_price <= 0:
                continue

            pos_size = bracket_midpoint(amin, amax)
            if pos_size == 0:
                continue

            if ttype == "PURCHASE":
                dollar_return = pos_size * (current_price / entry_price - 1)
            else:
                dollar_return = pos_size * (1 - current_price / entry_price)

            d = member_data[member]
            d["n_trades"] += 1
            if dollar_return > 0:
                d["n_wins"] += 1
            d["total_invested"] += pos_size
            d["total_return"] += dollar_return

            trade_info = (ticker, ttype, date_str, dollar_return)
            if d["best_trade"] is None or dollar_return > d["best_trade"][3]:
                d["best_trade"] = trade_info
            if d["worst_trade"] is None or dollar_return < d["worst_trade"][3]:
                d["worst_trade"] = trade_info

        results = []
        for member, d in member_data.items():
            if d["n_trades"] < min_trades:
                continue
            pct = (d["total_return"] / d["total_invested"] * 100
                   if d["total_invested"] > 0 else 0)
            win_rate = d["n_wins"] / d["n_trades"] * 100
            results.append({
                "member": member,
                "n_trades": d["n_trades"],
                "pct_return": pct,
                "win_rate": win_rate,
                "total_invested": d["total_invested"],
                "total_return": d["total_return"],
                "best_trade": d["best_trade"],
                "worst_trade": d["worst_trade"],
            })

        results.sort(key=lambda x: x["pct_return"], reverse=True)
        return results[:top_n]
    except Exception as e:
        logger.warning(f"get_member_performance failed: {e}")
        return []


# ============================================================
# PAPER PORTFOLIO
# ============================================================

def get_paper_portfolio(conn):
    """Return all paper portfolio positions."""
    try:
        return conn.execute("""
            SELECT id, position_type, ticker, quantity, entry_price,
                   strike, expiration, entry_date, entry_signal,
                   notes, exit_date, exit_price, status
            FROM paper_portfolio
            ORDER BY status ASC, entry_date DESC
        """).fetchall()
    except Exception as e:
        logger.warning(f"get_paper_portfolio failed: {e}")
        return []


def compute_paper_pnl(conn, position):
    """Compute current P&L for a paper position. Returns None if unknown."""
    try:
        ptype = position["position_type"]
        ticker = position["ticker"]
        qty = position["quantity"]
        entry_price = position["entry_price"]
        exit_price = position["exit_price"]
        status = position["status"]

        if status == "CLOSED" and exit_price is not None:
            if ptype == "STOCK":
                return qty * (exit_price - entry_price)
            else:
                return qty * 100 * (exit_price - entry_price)

        if ptype == "STOCK":
            row = conn.execute("""
                SELECT close_price FROM ticker_prices
                WHERE ticker=? ORDER BY price_date DESC LIMIT 1
            """, (ticker,)).fetchone()
            if row and row["close_price"]:
                return qty * (row["close_price"] - entry_price)
        return None
    except Exception as e:
        logger.warning(f"compute_paper_pnl failed: {e}")
        return None


# ============================================================
# HTML RENDERERS
# ============================================================

def render_convergence_high_html(rows):
    if not rows:
        return ('<tr><td colspan="8" class="muted">'
                'No high-conviction signals in last 30 days — '
                'cross-stream signals are rare by design.</td></tr>')
    out = []
    for r in rows:
        out.append(f"""
        <tr>
          <td class="ticker">{r[0]}</td>
          <td>{r[10] or "—"}</td>
          <td class="muted">{r[9]}</td>
          <td class="num">{r[1]}</td>
          <td class="num">{fmt_money(r[3])}</td>
          <td class="num">{r[4]}</td>
          <td class="num">{fmt_money(r[6])}</td>
          <td class="muted">{r[7]} → {r[8]}</td>
        </tr>""")
    return "\n".join(out)


def render_convergence_medium_html(rows):
    if not rows:
        return '<tr><td colspan="6" class="muted">No medium-conviction signals.</td></tr>'
    out = []
    for r in rows:
        ticker, sig_type, n, n_trades, total_dollar, sector, company = r
        label = "INSIDER" if sig_type == "INSIDER_CLUSTER" else "CONGRESS"
        badge_color = "#1a3a5c" if label == "INSIDER" else "#2d4a1e"
        out.append(f"""
        <tr>
          <td class="ticker">{ticker}</td>
          <td>{company or "—"}</td>
          <td class="muted">{sector}</td>
          <td><span class="badge" style="background:{badge_color}">{label}</span></td>
          <td class="num">{n}</td>
          <td class="num">{fmt_money(total_dollar)}</td>
        </tr>""")
    return "\n".join(out)


def render_short_watch_html(rows):
    if not rows:
        return '<tr><td colspan="7" class="muted">No short-watch signals.</td></tr>'
    out = []
    for r in rows:
        conflict_color = "#80ff80" if r[6] > 0 else "#ff8080"
        out.append(f"""
        <tr>
          <td class="ticker">{r[0]}</td>
          <td>{r[8] or "—"}</td>
          <td class="muted">{r[7]}</td>
          <td class="num">{r[1]}</td>
          <td class="num">{fmt_money(r[3])}</td>
          <td class="num">{r[4]}</td>
          <td class="num" style="color:{conflict_color}">{r[6]}</td>
        </tr>""")
    return "\n".join(out)


def render_sector_heatmap_html(rows):
    if not rows:
        return '<tr><td colspan="5" class="muted">No sector data yet — enrichment may still be running.</td></tr>'
    out = []
    for r in rows:
        sector, i_buys, i_sells, i_buy_usd, c_buys, c_sells = r
        net_i = int(i_buys) - int(i_sells)
        net_c = int(c_buys) - int(c_sells)
        if net_i > 5 and net_c > 2:
            bias = '<span class="badge badge-officer">BULLISH</span>'
        elif net_i < -10:
            bias = '<span class="badge" style="background:#5a1d1d;color:#ff8080">BEARISH</span>'
        else:
            bias = '<span class="muted">neutral</span>'
        out.append(f"""
        <tr>
          <td>{sector}</td>
          <td class="num">{i_buys}/{i_sells} (net {net_i:+d})</td>
          <td class="num">{fmt_money(i_buy_usd)}</td>
          <td class="num">{c_buys}/{c_sells} (net {net_c:+d})</td>
          <td>{bias}</td>
        </tr>""")
    return "\n".join(out)


def render_member_leaderboard_html(members, chamber):
    if not members:
        if chamber == "SENATE":
            return ('<tr><td colspan="6" class="muted">'
                    'Senate data source unavailable (efdsearch in maintenance; '
                    'Quiver API requires paid subscription).</td></tr>')
        return ('<tr><td colspan="6" class="muted">'
                'No performance data yet — need price data and ≥5 trades per member.</td></tr>')
    out = []
    for i, m in enumerate(members, 1):
        color = "#80ff80" if m["pct_return"] > 0 else "#ff8080"
        best = m["best_trade"]
        best_str = f"{best[0]} {fmt_money(best[3])}" if best else "—"
        out.append(f"""
        <tr>
          <td class="num">#{i}</td>
          <td><strong>{m["member"]}</strong></td>
          <td class="num">{m["n_trades"]}</td>
          <td class="num" style="color:{color}">{m["pct_return"]:+.1f}%</td>
          <td class="num">{m["win_rate"]:.0f}%</td>
          <td class="muted">{best_str}</td>
        </tr>""")
    return "\n".join(out)


def render_paper_portfolio_html(positions, conn):
    if not positions:
        return ('<tr><td colspan="8" class="muted">'
                'No paper trades yet.<br>'
                'Add one: <code>venv/bin/python3 -m tools.paper_trade add STOCK AAPL 100 298.87</code>'
                '</td></tr>')
    out = []
    for p in positions:
        ptype = p["position_type"]
        ticker = p["ticker"]
        qty = p["quantity"]
        entry = p["entry_price"]
        strike = p["strike"]
        expiry = p["expiration"]
        entry_date = p["entry_date"]
        signal = p["entry_signal"] or "—"
        status = p["status"]
        pid = p["id"]

        if ptype == "STOCK":
            detail = ticker
        else:
            detail = f"{ticker} {ptype} ${strike} exp {expiry}"

        pnl = compute_paper_pnl(conn, p)
        if pnl is None:
            pnl_str = '<span class="muted">—</span>'
        else:
            color = "#80ff80" if pnl >= 0 else "#ff8080"
            pnl_str = f'<span style="color:{color}">{fmt_money(pnl)}</span>'

        status_color = "#80ff80" if status == "OPEN" else "#aaaaaa"
        out.append(f"""
        <tr>
          <td class="num">{pid}</td>
          <td>{detail}</td>
          <td class="num">{qty:g}</td>
          <td class="num">${entry:.2f}</td>
          <td class="muted">{entry_date}</td>
          <td><span class="badge">{signal}</span></td>
          <td style="color:{status_color}">{status}</td>
          <td class="num">{pnl_str}</td>
        </tr>""")
    return "\n".join(out)


# ============================================================
# Main entry point for standalone testing
# ============================================================

if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(ROOT))

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    print("=== LONG CONVERGENCE (HIGH) ===")
    rows = get_convergence_long_high(conn)
    print(f"  {len(rows)} signals")
    for r in rows[:3]:
        print(f"  {r[0]}: {r[1]} insiders + {r[4]} members, sector={r[9]}")

    print("\n=== LONG SIGNALS (MEDIUM) ===")
    rows = get_convergence_long_medium(conn)
    print(f"  {len(rows)} signals")

    print("\n=== SHORT WATCH ===")
    rows = get_short_watch(conn)
    print(f"  {len(rows)} signals")

    print("\n=== SECTOR HEATMAP ===")
    rows = get_sector_heatmap(conn)
    for r in rows[:5]:
        print(f"  {r[0]}: insider {r[1]}/{r[2]}, congress {r[4]}/{r[5]}")

    print("\n=== HOUSE PERFORMANCE ===")
    members = get_member_performance(conn, chamber="HOUSE")
    if members:
        for m in members:
            print(f"  {m['member']}: {m['pct_return']:+.1f}% ({m['n_trades']} trades)")
    else:
        print("  No members with >=5 trades + price data yet")

    conn.close()
