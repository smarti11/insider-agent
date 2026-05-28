"""Phase A dashboard migration.

Minimal, targeted patches:
1. Creates paper_portfolio table
2. Verifies dashboard/phase_a.py is in place
3. Adds a small import hook to dashboard/builder.py
4. Injects new dashboard sections into the HTML template
5. Converts existing raw-data sections to collapsible <details>
6. Adds CSS for collapsible sections
7. Restarts regen_watcher

Run from insider-agent root:
    venv/bin/python3 tools/migrate_phase_a_dashboard.py

Prerequisites (files to copy first):
    cp ~/Downloads/phase_a.py ~/Documents/insider-agent/dashboard/phase_a.py
    cp ~/Downloads/paper_trade.py ~/Documents/insider-agent/tools/paper_trade.py
"""

import ast
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

DB_PATH = ROOT / "db" / "insider.db"
BUILDER = ROOT / "dashboard" / "builder.py"
PHASE_A = ROOT / "dashboard" / "phase_a.py"

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("phase_a_dash")


def backup(path, suffix=""):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = path.with_suffix(path.suffix + f".bak.{stamp}{suffix}")
    shutil.copy2(path, bak)
    logger.info(f"  Backup: {path.name} -> {bak.name}")
    return bak


def stage_1_paper_table():
    logger.info("Stage 1: Create paper_portfolio table")
    with sqlite3.connect(DB_PATH) as conn:
        if conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='paper_portfolio'"
        ).fetchone():
            logger.info("  Already exists; skipping")
            return
        conn.executescript("""
            CREATE TABLE paper_portfolio (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                position_type   TEXT NOT NULL,
                ticker          TEXT NOT NULL,
                quantity        REAL NOT NULL,
                entry_price     REAL NOT NULL,
                strike          REAL,
                expiration      TEXT,
                entry_date      TEXT NOT NULL,
                entry_signal    TEXT,
                notes           TEXT,
                exit_date       TEXT,
                exit_price      REAL,
                status          TEXT NOT NULL DEFAULT 'OPEN',
                created_ts      TEXT NOT NULL
            );
            CREATE INDEX idx_pp_status ON paper_portfolio(status);
            CREATE INDEX idx_pp_ticker ON paper_portfolio(ticker);
        """)
        conn.commit()
    logger.info("  Table created")


def stage_2_verify_phase_a():
    logger.info("Stage 2: Verify dashboard/phase_a.py")
    if not PHASE_A.exists():
        logger.error(
            "  MISSING: ~/Documents/insider-agent/dashboard/phase_a.py\n"
            "  Copy it first:\n"
            "  cp ~/Downloads/phase_a.py ~/Documents/insider-agent/dashboard/phase_a.py"
        )
        raise SystemExit(1)
    try:
        ast.parse(PHASE_A.read_text())
        logger.info(f"  OK ({PHASE_A.stat().st_size} bytes)")
    except SyntaxError as e:
        logger.error(f"  Syntax error: {e}")
        raise SystemExit(1)


def stage_3_patch_builder():
    logger.info("Stage 3: Patch builder.py")
    src = BUILDER.read_text()

    if "PHASE_A_HOOK" in src:
        logger.info("  Already patched; skipping")
        return False

    backup(BUILDER, suffix="_phaseA")

    # 3a: Import hook at top
    old_import = "import sqlite3"
    new_import = (
        "import sqlite3\n"
        "try:  # PHASE_A_HOOK\n"
        "    from dashboard.phase_a import (\n"
        "        get_convergence_long_high, get_convergence_long_medium,\n"
        "        get_short_watch, get_sector_heatmap, get_member_performance,\n"
        "        get_paper_portfolio, compute_paper_pnl,\n"
        "        render_convergence_high_html, render_convergence_medium_html,\n"
        "        render_short_watch_html, render_sector_heatmap_html,\n"
        "        render_member_leaderboard_html, render_paper_portfolio_html,\n"
        "    )\n"
        "    PHASE_A_AVAILABLE = True\n"
        "except ImportError:\n"
        "    PHASE_A_AVAILABLE = False\n"
    )
    if old_import not in src:
        logger.error("  FAIL: cannot find 'import sqlite3'")
        raise SystemExit(1)
    src = src.replace(old_import, new_import, 1)

    # 3b: Phase A data fetch block — inject before conn.close()
    old_close = "    conn.close()"
    new_close = (
        "    # PHASE_A_HOOK: analytics data\n"
        "    phase_a_html = {}\n"
        "    if PHASE_A_AVAILABLE:\n"
        "        try:\n"
        "            _c2 = sqlite3.connect(str(DB_PATH))\n"
        "            _c2.row_factory = sqlite3.Row\n"
        "            _high = get_convergence_long_high(_c2)\n"
        "            _htick = [r[0] for r in _high]\n"
        "            _med = get_convergence_long_medium(_c2, exclude_tickers=_htick)\n"
        "            _short = get_short_watch(_c2)\n"
        "            _heat = get_sector_heatmap(_c2)\n"
        "            _hp = get_member_performance(_c2, 'HOUSE')\n"
        "            _sp = get_member_performance(_c2, 'SENATE')\n"
        "            _paper = get_paper_portfolio(_c2)\n"
        "            phase_a_html = {\n"
        "                'cv': render_convergence_high_html(_high),\n"
        "                'cm': render_convergence_medium_html(_med),\n"
        "                'sw': render_short_watch_html(_short),\n"
        "                'sh': render_sector_heatmap_html(_heat),\n"
        "                'hp': render_member_leaderboard_html(_hp, 'HOUSE'),\n"
        "                'sp': render_member_leaderboard_html(_sp, 'SENATE'),\n"
        "                'pp': render_paper_portfolio_html(_paper, _c2),\n"
        "            }\n"
        "            _c2.close()\n"
        "        except Exception as _e:\n"
        "            import traceback; traceback.print_exc()\n"
        "\n"
        "    conn.close()\n"
    )
    src = src.replace(old_close, new_close, 1)

    # 3c: Details CSS
    details_css = (
        "\n  details > summary { cursor:pointer; list-style:none; }\n"
        "  details > summary::-webkit-details-marker { display:none; }\n"
        "  details > summary .section-title { display:inline-block; }\n"
        "  details > summary::after { content:' ▾'; color:#888; font-size:11px; }\n"
        "  details[open] > summary::after { content:' ▴'; }\n"
        "  details > summary { padding:12px 16px; background:#1a1a2e; "
        "border-radius:4px; margin-bottom:8px; }\n"
        "</style>"
    )
    src = src.replace("</style>", details_css, 1)

    # 3d: Inject Phase A sections before CLUSTER SIGNALS
    anchor = '<div class="section">\n  <div class="section-title">CLUSTER SIGNALS</div>'
    if anchor not in src:
        logger.error("  FAIL: cannot find CLUSTER SIGNALS anchor")
        raise SystemExit(1)

    phase_a_block = (
        '<div class="section">\n'
        '  <details open>\n'
        '    <summary><span class="section-title">🎯 LONG CONVERGENCE — HIGH CONVICTION</span></summary>\n'
        '    <p class="section-detail">2+ insiders AND 1+ Congress member buying same ticker (last 30 days)</p>\n'
        '    <table><thead><tr>'
        '<th>Ticker</th><th>Company</th><th>Sector</th>'
        '<th>Insiders</th><th>Insider $</th>'
        '<th>Members</th><th>Congress $</th><th>Window</th>'
        '</tr></thead><tbody>{phase_a_html.get("cv","")}</tbody></table>\n'
        '  </details>\n</div>\n\n'

        '<div class="section">\n'
        '  <details open>\n'
        '    <summary><span class="section-title">📈 LONG SIGNALS — MEDIUM CONVICTION</span></summary>\n'
        '    <p class="section-detail">Strong single-stream: 3+ insider buyers OR 2+ Congress buyers</p>\n'
        '    <table><thead><tr>'
        '<th>Ticker</th><th>Company</th><th>Sector</th>'
        '<th>Stream</th><th>Count</th><th>Total $</th>'
        '</tr></thead><tbody>{phase_a_html.get("cm","")}</tbody></table>\n'
        '  </details>\n</div>\n\n'

        '<div class="section">\n'
        '  <details open>\n'
        '    <summary><span class="section-title">📉 SHORT WATCH — ⚠ WEAK SIGNAL ONLY</span></summary>\n'
        '    <p class="section-detail" style="color:#ff8080">'
        'WATCH ONLY. Insider sells are noisy (10b5-1, taxes, diversification).</p>\n'
        '    <table><thead><tr>'
        '<th>Ticker</th><th>Company</th><th>Sector</th>'
        '<th>Insider Sellers</th><th>Sell $</th>'
        '<th>Congress Sellers</th><th>Conflict Buys</th>'
        '</tr></thead><tbody>{phase_a_html.get("sw","")}</tbody></table>\n'
        '  </details>\n</div>\n\n'

        '<div class="section">\n'
        '  <details open>\n'
        '    <summary><span class="section-title">🔥 SECTOR HEATMAP</span></summary>\n'
        '    <p class="section-detail">Buy/sell pressure by GICS sector — both streams</p>\n'
        '    <table><thead><tr>'
        '<th>Sector</th><th>Insider B/S (net)</th><th>Insider Buy $</th>'
        '<th>Congress B/S (net)</th><th>Bias</th>'
        '</tr></thead><tbody>{phase_a_html.get("sh","")}</tbody></table>\n'
        '  </details>\n</div>\n\n'

        '<div class="section">\n'
        '  <details open>\n'
        '    <summary><span class="section-title">🏆 TOP HOUSE PORTFOLIOS — 365D EST. RETURN</span></summary>\n'
        '    <p class="section-detail">'
        'Bracket midpoints + trading-day close prices. Min 5 trades. '
        'Past performance is not indicative of future results.</p>\n'
        '    <table><thead><tr>'
        '<th>#</th><th>Member</th><th>Trades</th>'
        '<th>Est. Return</th><th>Win Rate</th><th>Best Trade</th>'
        '</tr></thead><tbody>{phase_a_html.get("hp","")}</tbody></table>\n'
        '  </details>\n</div>\n\n'

        '<div class="section">\n'
        '  <details open>\n'
        '    <summary><span class="section-title">🏆 TOP SENATE PORTFOLIOS — 365D EST. RETURN</span></summary>\n'
        '    <p class="section-detail">Pending Senate eFD scraper first run.</p>\n'
        '    <table><thead><tr>'
        '<th>#</th><th>Member</th><th>Trades</th>'
        '<th>Est. Return</th><th>Win Rate</th><th>Best Trade</th>'
        '</tr></thead><tbody>{phase_a_html.get("sp","")}</tbody></table>\n'
        '  </details>\n</div>\n\n'

        '<div class="section">\n'
        '  <details open>\n'
        '    <summary><span class="section-title">💼 PAPER PORTFOLIO</span></summary>\n'
        '    <p class="section-detail">'
        'Manual paper trades. CLI: '
        '<code>venv/bin/python3 -m tools.paper_trade add STOCK AAPL 100 298.87</code></p>\n'
        '    <table><thead><tr>'
        '<th>#</th><th>Position</th><th>Qty</th><th>Entry</th>'
        '<th>Date</th><th>Signal</th><th>Status</th><th>P&amp;L</th>'
        '</tr></thead><tbody>{phase_a_html.get("pp","")}</tbody></table>\n'
        '  </details>\n</div>\n\n'
    )

    src = src.replace(anchor, phase_a_block + anchor, 1)

    # 3e: Collapse existing 5 sections
    for title in [
        "CLUSTER SIGNALS",
        "BIG SINGLE BUYS",
        "RECENT OPEN-MARKET BUYS",
        "CONGRESSIONAL TRADES",
        "RECENT HOUSE PTRs FILED",
    ]:
        old = (
            f'<div class="section">\n'
            f'  <div class="section-title">{title}</div>'
        )
        new = (
            f'<div class="section">\n'
            f'  <details>\n'
            f'    <summary><span class="section-title">{title}</span></summary>'
        )
        if old in src:
            src = src.replace(old, new, 1)
        else:
            logger.warning(f"  Could not collapse: {title}")

    # Close <details> for each collapsed section
    # Pattern: </table>\n</div> that doesn't already have </details> before it
    src = re.sub(r'    </table>\n</div>', '    </table>\n  </details>\n</div>', src)

    # Syntax check
    try:
        ast.parse(src)
    except SyntaxError as e:
        logger.error(f"  SYNTAX ERROR line {e.lineno}: {e}")
        lines = src.split("\n")
        for i in range(max(0, e.lineno - 3), min(len(lines), e.lineno + 3)):
            m = " >> " if i == e.lineno - 1 else "    "
            logger.error(f"  {m}{i+1}: {lines[i]}")
        raise SystemExit(1)

    BUILDER.write_text(src)
    logger.info("  Patched (syntax OK)")
    return True


def stage_4_smoke_test():
    logger.info("Stage 4: Smoke test")
    for k in [k for k in sys.modules if "dashboard" in k]:
        del sys.modules[k]
    try:
        from dashboard.builder import build_html
        build_html()
        logger.info("  build_html() OK")
    except Exception as e:
        logger.error(f"  FAILED: {e}")
        import traceback; traceback.print_exc()
        raise SystemExit(1)

    html = (ROOT / "dashboard" / "insider.html").read_text()
    for needle in [
        "LONG CONVERGENCE", "LONG SIGNALS", "SHORT WATCH",
        "SECTOR HEATMAP", "HOUSE PORTFOLIOS", "PAPER PORTFOLIO"
    ]:
        ok = needle in html
        logger.info(f"  {'✓' if ok else '✗'} {needle}")


def stage_5_restart_watcher():
    logger.info("Stage 5: Restart regen_watcher")
    out = subprocess.run(["pgrep", "-f", "regen_watcher.py"],
                         capture_output=True, text=True)
    for pid in out.stdout.split():
        try:
            os.kill(int(pid.strip()), signal.SIGTERM)
            logger.info(f"  Killed PID {pid.strip()}")
        except ProcessLookupError:
            pass
    time.sleep(3)

    log = open(ROOT / "logs" / "regen_watcher_stdout.log", "a")
    p = subprocess.Popen(
        [str(ROOT / "venv" / "bin" / "python3"),
         str(ROOT / "dashboard" / "regen_watcher.py")],
        stdout=log, stderr=subprocess.STDOUT, cwd=str(ROOT)
    )
    time.sleep(3)
    logger.info(f"  Started PID {p.pid}")


def main():
    logger.info("=" * 60)
    logger.info("PHASE A DASHBOARD MIGRATION")
    logger.info("=" * 60)
    stage_1_paper_table()
    stage_2_verify_phase_a()
    stage_3_patch_builder()
    stage_4_smoke_test()
    stage_5_restart_watcher()
    logger.info("")
    logger.info("DONE. Refresh http://100.68.82.83:8083/insider.html")
    logger.info("")
    logger.info("Paper trade CLI:")
    logger.info("  venv/bin/python3 -m tools.paper_trade list")
    logger.info("  venv/bin/python3 -m tools.paper_trade add STOCK AAPL 100 298.87 --source convergence_high")


if __name__ == "__main__":
    main()
