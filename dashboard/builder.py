"""Build static HTML dashboard for insider-agent.

Reads from db/insider.db and writes dashboard.html to dashboard/.
Designed to be regenerated periodically by the agent or on-demand.
"""

import sqlite3
try:  # PHASE_A_HOOK
    from dashboard.phase_a import (
        get_convergence_long_high, get_convergence_long_medium,
        get_short_watch, get_sector_heatmap, get_member_performance,
        get_paper_portfolio, compute_paper_pnl,
        render_convergence_high_html, render_convergence_medium_html,
        render_short_watch_html, render_sector_heatmap_html,
        render_member_leaderboard_html, render_paper_portfolio_html,
    )
    PHASE_A_AVAILABLE = True
except ImportError:
    PHASE_A_AVAILABLE = False
from datetime import datetime, timedelta, date as date_type
from pathlib import Path

ROOT = Path(__file__).parent.parent
DB_PATH = ROOT / "db" / "insider.db"
OUT_PATH = ROOT / "dashboard" / "insider.html"

# Filter constants
MIN_BUY_VALUE = 25_000  # ignore trivial buys
MAX_REASONABLE_VALUE = 100_000_000  # filter parse-artifact mega-buys
EXCLUDED_TICKERS = ("NONE", "N/A", "")
CLUSTER_WINDOW_DAYS = 30
CLUSTER_MIN_INSIDERS = 2


def get_conn():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row  # ROW_FACTORY_FIX
    conn.row_factory = sqlite3.Row
    return conn


def fmt_money(v):
    if v is None:
        return "—"
    if v >= 1_000_000:
        return f"${v/1_000_000:.1f}M"
    if v >= 1_000:
        return f"${v/1_000:.0f}K"
    return f"${v:.0f}"




def fmt_amount_range(min_v, max_v):
    if min_v is None:
        return '—'
    if max_v is None:
        return f'>${int(min_v)/1000:.0f}K'
    if max_v >= 1_000_000:
        return f'${int(min_v)/1_000_000:.1f}M-${int(max_v)/1_000_000:.1f}M'
    return f'${int(min_v)/1000:.0f}K-${int(max_v)/1000:.0f}K'



def fmt_int(n):
    if n is None:
        return "—"
    return f"{int(n):,}"


def get_recent_buys(conn, limit=50):
    """Recent open-market purchases (P code) with reasonable values."""
    cur = conn.execute("""
        SELECT ticker, company_name, insider_name, insider_title,
               transaction_date, shares, price_per_share, total_value_usd,
               is_director, is_officer, is_ten_percent_owner
        FROM insider_trades
        WHERE transaction_code = 'P'
          AND total_value_usd >= ?
          AND total_value_usd <= ?
          AND ticker NOT IN ('NONE', 'N/A', '')
          AND filing_date >= date('now', '-30 days')
        ORDER BY transaction_date DESC, total_value_usd DESC
        LIMIT ?
    """, (MIN_BUY_VALUE, MAX_REASONABLE_VALUE, limit))
    return cur.fetchall()


def get_cluster_signals(conn):
    """Tickers with 2+ unique insiders buying within last 30 days."""
    cur = conn.execute("""
        SELECT ticker, company_name,
               COUNT(*) AS buys,
               COUNT(DISTINCT insider_name) AS unique_insiders,
               SUM(total_value_usd) AS total_value,
               AVG(price_per_share) AS avg_price,
               MIN(transaction_date) AS first_buy,
               MAX(transaction_date) AS last_buy
        FROM insider_trades
        WHERE transaction_code = 'P'
          AND total_value_usd >= ?
          AND total_value_usd <= ?
          AND ticker NOT IN ('NONE', 'N/A', '')
          AND filing_date >= date('now', '-30 days')
        GROUP BY ticker, company_name
        HAVING COUNT(DISTINCT insider_name) >= ?
        ORDER BY unique_insiders DESC, total_value DESC
        LIMIT 30
    """, (MIN_BUY_VALUE, MAX_REASONABLE_VALUE, CLUSTER_MIN_INSIDERS))
    return cur.fetchall()


def get_big_single_buys(conn, min_value=500_000):
    """Single transactions over $500K — heavyweight individual conviction."""
    cur = conn.execute("""
        SELECT ticker, company_name, insider_name, insider_title,
               transaction_date, shares, price_per_share, total_value_usd,
               is_director, is_officer, is_ten_percent_owner
        FROM insider_trades
        WHERE transaction_code = 'P'
          AND total_value_usd >= ?
          AND total_value_usd <= ?
          AND ticker NOT IN ('NONE', 'N/A', '')
          AND filing_date >= date('now', '-30 days')
        ORDER BY total_value_usd DESC
        LIMIT 30
    """, (min_value, MAX_REASONABLE_VALUE))
    return cur.fetchall()


def get_summary_stats(conn):
    """Top-of-page metric tiles."""
    cur = conn.execute("""
        SELECT 
            COUNT(*) AS total_txns,
            COUNT(DISTINCT ticker) AS unique_tickers,
            COUNT(DISTINCT filing_date) AS days_covered,
            (SELECT COUNT(*) FROM insider_trades 
             WHERE transaction_code = 'P' 
               AND total_value_usd > 0
               AND ticker NOT IN ('NONE','N/A','')) AS open_market_buys,
            (SELECT COUNT(*) FROM insider_trades 
             WHERE transaction_code = 'S' 
               AND total_value_usd > 0
               AND ticker NOT IN ('NONE','N/A','')) AS open_market_sells,
            (SELECT MAX(filing_date) FROM insider_trades) AS last_filing_date
        FROM insider_trades
    """)
    return cur.fetchone()






def _parse_congress_date(s):
    """Parse M/D/YYYY or MM/DD/YYYY → date object. Returns date.min on failure."""
    try:
        return datetime.strptime(s.strip(), "%m/%d/%Y").date()
    except Exception:
        return date_type.min


def get_recent_congressional_trades(conn, limit=120):
    cur = conn.execute("""
        SELECT member_name, ticker, asset_description, transaction_type,
               transaction_date, filing_date, amount_min_usd, amount_max_usd, source_url
        FROM congressional_trades
        WHERE ticker IS NOT NULL AND ticker != ''
          AND amount_min_usd IS NOT NULL
        ORDER BY
          substr(transaction_date, 7, 4) DESC,
          CAST(substr(transaction_date, 1, instr(transaction_date,'/')-1) AS INTEGER) DESC,
          CAST(substr(substr(transaction_date, instr(transaction_date,'/')+1), 1, instr(substr(transaction_date, instr(transaction_date,'/')+1),'/')-1) AS INTEGER) DESC,
          substr(filing_date, instr(filing_date,'/')+instr(substr(filing_date,instr(filing_date,'/')+1),'/')+1) DESC,
          CAST(substr(filing_date, 1, instr(filing_date,'/')-1) AS INTEGER) DESC,
          id DESC
        LIMIT ?
    """, (limit,))
    return cur.fetchall()


def get_congressional_stats(conn):
    cur = conn.execute("""
        SELECT
            COUNT(*) AS total,
            COUNT(DISTINCT ticker) AS unique_tickers,
            COUNT(DISTINCT member_name) AS unique_members,
            SUM(CASE WHEN transaction_type='PURCHASE' THEN 1 ELSE 0 END) AS purchases,
            SUM(CASE WHEN transaction_type='SALE' THEN 1 ELSE 0 END) AS sales
        FROM congressional_trades
        WHERE ticker IS NOT NULL AND ticker != ''
    """)
    return cur.fetchone()



def get_recent_house_ptrs(conn, limit=40):
    cur = conn.execute('''
        SELECT doc_id, filing_date, member_prefix, member_first,
               member_last, member_suffix, state_district, pdf_url
        FROM house_filings
        WHERE filing_type = 'P'
        ORDER BY 
          substr(filing_date, instr(filing_date, '/') + instr(substr(filing_date, instr(filing_date, '/')+1), '/') + 1) DESC,
          CAST(substr(filing_date, 1, instr(filing_date, '/') - 1) AS INTEGER) DESC,
          CAST(substr(substr(filing_date, instr(filing_date, '/') + 1), 1, instr(substr(filing_date, instr(filing_date, '/') + 1), '/') - 1) AS INTEGER) DESC,
          id DESC
        LIMIT ?
    ''', (limit,))
    return cur.fetchall()


def get_house_ptr_stats(conn):
    cur = conn.execute('''
        SELECT
            SUM(CASE WHEN filing_type = 'P' THEN 1 ELSE 0 END) AS total_ptrs,
            SUM(CASE WHEN filing_type = 'P' AND filing_year = '2026' THEN 1 ELSE 0 END) AS ptrs_2026,
            SUM(CASE WHEN filing_type = 'P' AND filing_year = '2025' THEN 1 ELSE 0 END) AS ptrs_2025,
            COUNT(DISTINCT CASE WHEN filing_type = 'P' THEN member_last || '|' || member_first END) AS unique_members,
            MAX(CASE WHEN filing_type = 'P' THEN filing_date END) AS most_recent_ptr
        FROM house_filings
    ''')
    return cur.fetchone()


def role_badges(row):
    """Visual badges for insider role."""
    badges = []
    if row["is_ten_percent_owner"]:
        badges.append('<span class="badge badge-owner">10%+</span>')
    if row["is_officer"]:
        badges.append('<span class="badge badge-officer">OFC</span>')
    if row["is_director"]:
        badges.append('<span class="badge badge-director">DIR</span>')
    return " ".join(badges) if badges else '<span class="muted">—</span>'


def build_html():
    conn = get_conn()
    stats = get_summary_stats(conn)
    recent = get_recent_buys(conn, limit=50)
    clusters = get_cluster_signals(conn)
    big_buys = get_big_single_buys(conn)
    house_ptrs = get_recent_house_ptrs(conn, limit=40)
    house_stats = get_house_ptr_stats(conn)
    cong_trades = get_recent_congressional_trades(conn, limit=60)
    cong_stats = get_congressional_stats(conn)
    # PHASE_A_HOOK: analytics data
    phase_a_html = {}
    if PHASE_A_AVAILABLE:
        try:
            _c2 = sqlite3.connect(str(DB_PATH))
            _c2.row_factory = sqlite3.Row
            _high = get_convergence_long_high(_c2)
            _htick = [r[0] for r in _high]
            _med = get_convergence_long_medium(_c2, exclude_tickers=_htick)
            _short = get_short_watch(_c2)
            _heat = get_sector_heatmap(_c2)
            _hp = get_member_performance(_c2, 'HOUSE')
            _sp = get_member_performance(_c2, 'SENATE')
            _paper = get_paper_portfolio(_c2)
            phase_a_html = {
                'cv': render_convergence_high_html(_high),
                'cm': render_convergence_medium_html(_med),
                'sw': render_short_watch_html(_short),
                'sh': render_sector_heatmap_html(_heat),
                'hp': render_member_leaderboard_html(_hp, 'HOUSE'),
                'sp': render_member_leaderboard_html(_sp, 'SENATE'),
                'pp': render_paper_portfolio_html(_paper, _c2),
            }
            _c2.close()
        except Exception as _e:
            import traceback; traceback.print_exc()

    conn.close()

    now = datetime.now().strftime("%b %d %Y %I:%M %p")

    # Build cluster rows
    cluster_rows = []
    for c in clusters:
        cluster_rows.append(f"""
        <tr>
          <td class="ticker">{c['ticker']}</td>
          <td>{c['company_name'] or '—'}</td>
          <td class="num">{c['unique_insiders']}</td>
          <td class="num">{c['buys']}</td>
          <td class="num">{fmt_money(c['total_value'])}</td>
          <td class="num">${c['avg_price']:.2f}</td>
          <td>{c['first_buy']} → {c['last_buy']}</td>
        </tr>
        """)
    cluster_html = "\n".join(cluster_rows) if cluster_rows else \
        '<tr><td colspan="7" class="muted">No cluster signals in current window</td></tr>'

    # Build big-buy rows
    big_rows = []
    for b in big_buys:
        big_rows.append(f"""
        <tr>
          <td class="ticker">{b['ticker']}</td>
          <td>{b['insider_name']}</td>
          <td>{b['insider_title'] or '—'}</td>
          <td>{role_badges(b)}</td>
          <td>{b['transaction_date']}</td>
          <td class="num">{fmt_int(b['shares'])}</td>
          <td class="num">${b['price_per_share']:.2f}</td>
          <td class="num strong">{fmt_money(b['total_value_usd'])}</td>
        </tr>
        """)
    big_html = "\n".join(big_rows) if big_rows else \
        '<tr><td colspan="8" class="muted">No big single buys in window</td></tr>'

    # Build recent buys rows
    recent_rows = []
    for r in recent:
        recent_rows.append(f"""
        <tr>
          <td class="ticker">{r['ticker']}</td>
          <td>{r['insider_name']}</td>
          <td>{r['insider_title'] or '—'}</td>
          <td>{role_badges(r)}</td>
          <td>{r['transaction_date']}</td>
          <td class="num">{fmt_int(r['shares'])}</td>
          <td class="num">${r['price_per_share']:.2f}</td>
          <td class="num">{fmt_money(r['total_value_usd'])}</td>
        </tr>
        """)
    recent_html = "\n".join(recent_rows) if recent_rows else \
        '<tr><td colspan="8" class="muted">No recent buys</td></tr>'



    # Build congressional trade rows — split BUY/SELL, sort most-recent-first
    def _cong_sort_key(c):
        return (
            _parse_congress_date(c['transaction_date'] or ''),
            _parse_congress_date(c['filing_date'] or ''),
        )

    def _build_cong_rows(trades):
        rows = []
        for c in trades:
            rows.append(f"""
        <tr>
          <td>{c['transaction_date']}</td>
          <td>{c['member_name']}</td>
          <td class="ticker">{c['ticker']}</td>
          <td class="num">{fmt_amount_range(c['amount_min_usd'], c['amount_max_usd'])}</td>
          <td>{(c['asset_description'] or '')[:60]}</td>
        </tr>""")
        return '\n'.join(rows) if rows else '<tr><td colspan="5" class="muted">No trades</td></tr>'

    cong_buys  = sorted([c for c in cong_trades if c['transaction_type'] == 'PURCHASE'],
                        key=_cong_sort_key, reverse=True)
    cong_sells = sorted([c for c in cong_trades if c['transaction_type'] == 'SALE'],
                        key=_cong_sort_key, reverse=True)
    cong_buy_rows  = _build_cong_rows(cong_buys)
    cong_sell_rows = _build_cong_rows(cong_sells)

    # Build House PTR rows
    house_rows = []
    for h in house_ptrs:
        full_name = " ".join(p for p in [h["member_prefix"], h["member_first"], h["member_last"], h["member_suffix"]] if p).strip()
        house_rows.append(f"""
        <tr>
          <td>{h['filing_date']}</td>
          <td>{full_name}</td>
          <td><span class="muted">{h['state_district']}</span></td>
          <td><a href="{h['pdf_url']}" target="_blank" style="color:#79c0ff; text-decoration:none;">View PDF</a></td>
        </tr>
        """)
    house_html_rows = "\n".join(house_rows) if house_rows else '<tr><td colspan="4" class="muted">No House PTRs in DB</td></tr>'

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Insider Agent</title>
<style>
  body {{ background:#0d1117; color:#c9d1d9; font-family:-apple-system,BlinkMacSystemFont,sans-serif; margin:0; padding:20px; font-size:14px; }}
  h1 {{ color:#7ee787; font-size:18px; margin:0 0 4px 0; letter-spacing:0.5px; }}
  .subtitle {{ color:#8b949e; font-size:11px; text-transform:uppercase; letter-spacing:0.8px; margin-bottom:20px; }}
  .live {{ display:inline-block; background:#2f8132; color:#fff; padding:2px 6px; font-size:10px; font-weight:bold; border-radius:3px; margin-right:8px; }}
  .updated {{ color:#8b949e; font-size:11px; }}
  .tiles {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(160px, 1fr)); gap:12px; margin:20px 0; }}
  .tile {{ background:#161b22; border:1px solid #30363d; border-radius:6px; padding:12px; }}
  .tile-label {{ color:#8b949e; font-size:10px; text-transform:uppercase; letter-spacing:0.6px; }}
  .tile-value {{ color:#c9d1d9; font-size:22px; font-weight:bold; margin-top:4px; }}
  .tile-detail {{ color:#8b949e; font-size:11px; margin-top:2px; }}
  .section {{ margin-top:30px; }}
  .section-title {{ color:#7ee787; font-size:13px; text-transform:uppercase; letter-spacing:0.6px; margin-bottom:8px; }}
  .section-detail {{ color:#8b949e; font-size:11px; margin-bottom:10px; }}
  table {{ width:100%; border-collapse:collapse; background:#161b22; border:1px solid #30363d; border-radius:6px; overflow:hidden; }}
  th {{ background:#21262d; color:#8b949e; text-align:left; padding:8px 10px; font-size:10px; text-transform:uppercase; letter-spacing:0.6px; border-bottom:1px solid #30363d; }}
  td {{ padding:8px 10px; border-bottom:1px solid #21262d; vertical-align:middle; }}
  tr:last-child td {{ border-bottom:none; }}
  tr:hover {{ background:#1c2128; }}
  .ticker {{ font-weight:bold; color:#79c0ff; }}
  .num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  .strong {{ font-weight:bold; color:#7ee787; }}
  .muted {{ color:#6e7681; }}
  .badge {{ display:inline-block; padding:1px 5px; border-radius:3px; font-size:9px; font-weight:bold; margin-right:2px; }}
  .badge-officer {{ background:#388bfd33; color:#79c0ff; border:1px solid #388bfd66; }}
  .badge-director {{ background:#a5a5a533; color:#c9d1d9; border:1px solid #a5a5a566; }}
  .badge-owner {{ background:#f8514933; color:#ff7b72; border:1px solid #f8514966; }}
</style>
</head>
<body>

<h1>INSIDER AGENT</h1>
<div class="subtitle">SEC FORM 4 · OPEN MARKET PURCHASES · LAST 30 DAYS</div>
<div><span class="live">LIVE</span><span class="updated">Updated: {now}</span></div>

<div class="tiles">
  <div class="tile">
    <div class="tile-label">Total Transactions</div>
    <div class="tile-value">{fmt_int(stats['total_txns'])}</div>
    <div class="tile-detail">{stats['days_covered']} trading days</div>
  </div>
  <div class="tile">
    <div class="tile-label">Unique Tickers</div>
    <div class="tile-value">{fmt_int(stats['unique_tickers'])}</div>
    <div class="tile-detail">with insider activity</div>
  </div>
  <div class="tile">
    <div class="tile-label">Open-Market Buys</div>
    <div class="tile-value">{fmt_int(stats['open_market_buys'])}</div>
    <div class="tile-detail">code = P</div>
  </div>
  <div class="tile">
    <div class="tile-label">Open-Market Sells</div>
    <div class="tile-value">{fmt_int(stats['open_market_sells'])}</div>
    <div class="tile-detail">code = S</div>
  </div>
  <div class="tile">
    <div class="tile-label">Last Filing Date</div>
    <div class="tile-value" style="font-size:16px">{stats['last_filing_date'] or '—'}</div>
    <div class="tile-detail">most recent SEC filing</div>
  </div>
  <div class="tile">
    <div class="tile-label">House PTRs (2026 YTD)</div>
    <div class="tile-value">{fmt_int(house_stats['ptrs_2026'])}</div>
    <div class="tile-detail">{fmt_int(house_stats['unique_members'])} unique members total</div>
  </div>
  <div class="tile">
    <div class="tile-label">Congressional Trades</div>
    <div class="tile-value">{fmt_int(cong_stats['total'])}</div>
    <div class="tile-detail">{fmt_int(cong_stats['unique_tickers'])} tickers / {fmt_int(cong_stats['purchases'])} buys / {fmt_int(cong_stats['sales'])} sells</div>
  </div>
</div>

<div class="section"><details open><summary><span class="section-title">🎯 LONG CONVERGENCE — HIGH CONVICTION</span></summary><p class="section-detail">2+ insiders AND 1+ Congress member buying same ticker (last 30 days)</p><table><thead><tr><th>Ticker</th><th>Company</th><th>Sector</th><th>Insiders</th><th>Insider $</th><th>Members</th><th>Congress $</th><th>Window</th></tr></thead><tbody>{phase_a_html.get("cv","")}</tbody></table></details></div>
<div class="section"><details open><summary><span class="section-title">📈 LONG SIGNALS — MEDIUM CONVICTION</span></summary><p class="section-detail">Strong single-stream: 3+ insider buyers OR 2+ Congress buyers</p><table><thead><tr><th>Ticker</th><th>Company</th><th>Sector</th><th>Stream</th><th>Count</th><th>Total $</th></tr></thead><tbody>{phase_a_html.get("cm","")}</tbody></table></details></div>
<div class="section"><details open><summary><span class="section-title">📉 SHORT WATCH — WEAK SIGNAL ONLY</span></summary><p class="section-detail">WATCH ONLY. Insider sells are noisy (10b5-1, taxes, diversification).</p><table><thead><tr><th>Ticker</th><th>Company</th><th>Sector</th><th>Insider Sellers</th><th>Sell $</th><th>Congress Sellers</th><th>Conflict Buys</th></tr></thead><tbody>{phase_a_html.get("sw","")}</tbody></table></details></div>
<div class="section"><details open><summary><span class="section-title">🔥 SECTOR HEATMAP</span></summary><p class="section-detail">Buy/sell pressure by GICS sector</p><table><thead><tr><th>Sector</th><th>Insider B/S (net)</th><th>Insider Buy $</th><th>Congress B/S (net)</th><th>Bias</th></tr></thead><tbody>{phase_a_html.get("sh","")}</tbody></table></details></div>
<div class="section"><details open><summary><span class="section-title">🏆 TOP HOUSE PORTFOLIOS — 365D EST. RETURN</span></summary><p class="section-detail">Bracket midpoints + close prices. Min 5 trades. Past performance is not indicative of future results.</p><table><thead><tr><th>#</th><th>Member</th><th>Trades</th><th>Est. Return</th><th>Win Rate</th><th>Best Trade</th></tr></thead><tbody>{phase_a_html.get("hp","")}</tbody></table></details></div>
<div class="section"><details open><summary><span class="section-title">🏆 TOP SENATE PORTFOLIOS — 365D EST. RETURN</span></summary><p class="section-detail">Pending Senate eFD scraper first run.</p><table><thead><tr><th>#</th><th>Member</th><th>Trades</th><th>Est. Return</th><th>Win Rate</th><th>Best Trade</th></tr></thead><tbody>{phase_a_html.get("sp","")}</tbody></table></details></div>
<div class="section"><details open><summary><span class="section-title">💼 PAPER PORTFOLIO</span></summary><p class="section-detail">CLI: <code>venv/bin/python3 -m tools.paper_trade add STOCK AAPL 100 298.87</code></p><table><thead><tr><th>#</th><th>Position</th><th>Qty</th><th>Entry</th><th>Date</th><th>Signal</th><th>Status</th><th>P&amp;L</th></tr></thead><tbody>{phase_a_html.get("pp","")}</tbody></table></details></div>
<div class="section"><details><summary><span class="section-title">CLUSTER SIGNALS</span></summary>
  <div class="section-detail">Tickers with 2+ different insiders buying in the last 30 days</div>
  <table>
    <thead>
      <tr><th>Ticker</th><th>Company</th><th>Insiders</th><th>Buys</th><th>Total $</th><th>Avg Price</th><th>Window</th></tr>
    </thead>
    <tbody>
      {cluster_html}
    </tbody>
  </table>
</div>

<div class="section"><details><summary><span class="section-title">BIG SINGLE BUYS</span></summary>
  <div class="section-detail">Largest individual open-market purchases (≥$500K)</div>
  <table>
    <thead>
      <tr><th>Ticker</th><th>Insider</th><th>Title</th><th>Role</th><th>Date</th><th>Shares</th><th>Price</th><th>Value</th></tr>
    </thead>
    <tbody>
      {big_html}
    </tbody>
  </table>
</div>

<div class="section"><details><summary><span class="section-title">RECENT OPEN-MARKET BUYS</span></summary>
  <div class="section-detail">Last 50 P-code transactions ≥ $25K · sorted newest first</div>
  <table>
    <thead>
      <tr><th>Ticker</th><th>Insider</th><th>Title</th><th>Role</th><th>Date</th><th>Shares</th><th>Price</th><th>Value</th></tr>
    </thead>
    <tbody>
      {recent_html}
    </tbody>
  </table>
</div>

<div class="section"><details><summary><span class="section-title">CONGRESSIONAL BUYS</span></summary>
  <div class="section-detail">PURCHASE transactions by U.S. Representatives (parsed from PTR PDFs) · newest first</div>
  <table>
    <thead>
      <tr><th>Date</th><th>Member</th><th>Ticker</th><th>Amount</th><th>Asset</th></tr>
    </thead>
    <tbody>
      {cong_buy_rows}
    </tbody>
  </table>
</div>

<div class="section"><details><summary><span class="section-title">CONGRESSIONAL SELLS</span></summary>
  <div class="section-detail">SALE transactions by U.S. Representatives (parsed from PTR PDFs) · newest first</div>
  <table>
    <thead>
      <tr><th>Date</th><th>Member</th><th>Ticker</th><th>Amount</th><th>Asset</th></tr>
    </thead>
    <tbody>
      {cong_sell_rows}
    </tbody>
  </table>
</div>

<div class="section"><details><summary><span class="section-title">RECENT HOUSE PTRs FILED</span></summary>
  <div class="section-detail">Periodic Transaction Reports - trade details require PDF parsing (next phase). Click link to view PDF.</div>
  <table>
    <thead>
      <tr><th>Filing Date</th><th>Member</th><th>State/Dist</th><th>Source</th></tr>
    </thead>
    <tbody>
      {house_html_rows}
    </tbody>
  </table>
</div>

</body>
</html>
"""

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT_PATH, "w") as f:
        f.write(html)
    print(f"Wrote {OUT_PATH} ({len(html)} chars)")


if __name__ == "__main__":
    build_html()
