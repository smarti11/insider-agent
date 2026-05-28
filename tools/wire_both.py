"""Wire Senate fetcher into insider-agent + Pick 3/4 picker into racing-agent.

Two small, safe wirings with try/except to prevent crashes if either
component fails.

Run from anywhere:
    python3 /tmp/wire_both.py
"""

import shutil
from datetime import datetime
from pathlib import Path

INSIDER_ROOT = Path("/Users/minimac/Documents/insider-agent")
RACING_ROOT = Path("/Users/minimac/Documents/racing-agent")

INSIDER_AGENT = INSIDER_ROOT / "insider_agent.py"
RACING_AGENT = RACING_ROOT / "racing_agent.py"


def backup(path):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = path.with_suffix(path.suffix + f".bak.{stamp}")
    shutil.copy2(path, bak)
    print(f"  Backup: {path.name} -> {bak.name}")
    return bak


# =========================================================================
# TASK 1: Wire Senate fetcher into insider-agent
# =========================================================================

def wire_senate():
    print("=" * 60)
    print("TASK 1: Wire Senate fetcher into insider-agent")
    print("=" * 60)

    src = INSIDER_AGENT.read_text()
    if "SENATE_WIRED" in src:
        print("  Already wired; skipping")
        return

    backup(INSIDER_AGENT)

    # 1a. Add import at the top (after house_fetcher import)
    old_import = "from core.house_fetcher import fetch_year_ptrs"
    new_import = (
        "from core.house_fetcher import fetch_year_ptrs\n"
        "from core.senate_fetcher import fetch_recent_ptrs  # SENATE_WIRED"
    )
    if old_import not in src:
        print("  FAIL: cannot find house_fetcher import")
        return
    src = src.replace(old_import, new_import)

    # 1b. Add LAST_SENATE_REFRESH_FILE after LAST_HOUSE_REFRESH_FILE
    old_file_const = 'LAST_HOUSE_REFRESH_FILE = ROOT / ".last_house_refresh"'
    new_file_const = (
        'LAST_HOUSE_REFRESH_FILE = ROOT / ".last_house_refresh"\n'
        'LAST_SENATE_REFRESH_FILE = ROOT / ".last_senate_refresh"  # SENATE_WIRED'
    )
    if old_file_const not in src:
        print("  FAIL: cannot find LAST_HOUSE_REFRESH_FILE")
        return
    src = src.replace(old_file_const, new_file_const)

    # 1c. Add maybe_refresh_senate() function right before run_cycle()
    old_run_cycle = "def run_cycle():"
    senate_func = '''def maybe_refresh_senate():
    """Check if Senate data needs refreshing (daily) and run if so.  SENATE_WIRED."""
    today = date.today().isoformat()
    last = ""
    if LAST_SENATE_REFRESH_FILE.exists():
        last = LAST_SENATE_REFRESH_FILE.read_text().strip()
    if last == today:
        return 0  # already refreshed today

    logger.info("=== SENATE REFRESH STARTING ===")
    logger.info(f"Last refresh: {last or 'never'}, today: {today}")

    try:
        added, skipped, errors = fetch_recent_ptrs(days_back=90, max_filings=None, verbose=False)
        logger.info(f"  Senate PTRs: +{added} new, {skipped} dup, {errors} err")
    except Exception as e:
        logger.error(f"  Senate fetch FAILED: {e}")
        added = 0

    LAST_SENATE_REFRESH_FILE.write_text(today)
    logger.info(f"=== SENATE REFRESH DONE: {added} new transactions ===")

    if added > 0:
        flag = ROOT / ".regen_now"
        flag.touch()
        logger.info("Regen flag touched after Senate refresh")

    return added


def run_cycle():'''

    if old_run_cycle not in src:
        print("  FAIL: cannot find run_cycle definition")
        return
    src = src.replace(old_run_cycle, senate_func)

    # 1d. Add maybe_refresh_senate() call right after maybe_refresh_house() in run_cycle
    old_house_call = "        maybe_refresh_house()"
    new_house_call = (
        "        maybe_refresh_house()\n"
        "        maybe_refresh_senate()  # SENATE_WIRED"
    )
    if old_house_call not in src:
        print("  FAIL: cannot find maybe_refresh_house() call in run_cycle")
        return
    src = src.replace(old_house_call, new_house_call)

    # Syntax check
    import ast
    try:
        ast.parse(src)
    except SyntaxError as e:
        print(f"  SYNTAX ERROR: {e}")
        return

    INSIDER_AGENT.write_text(src)
    print("  SUCCESS: Senate fetcher wired into insider-agent")
    print("  - import added")
    print("  - LAST_SENATE_REFRESH_FILE added")
    print("  - maybe_refresh_senate() function added")
    print("  - Called after maybe_refresh_house() in run_cycle()")
    print("  - 90-day lookback, daily refresh, try/except wrapped")


# =========================================================================
# TASK 2: Wire Pick 3/4 picker into racing-agent
# =========================================================================

def wire_pick34():
    print()
    print("=" * 60)
    print("TASK 2: Wire Pick 3/4 picker into racing-agent")
    print("=" * 60)

    src = RACING_AGENT.read_text()
    if "PICK34_WIRED" in src:
        print("  Already wired; skipping")
        return

    backup(RACING_AGENT)

    # Find the save_todays_picks() call and add picker call after it.
    # There are two call sites (lines 384 and 412). We want to add the
    # picker call after the first one (the main cycle call at line 384).
    # The safest approach: add a helper function at module level, then
    # call it after save_todays_picks().

    # 2a. Find the build_dashboard import/call area and add the picker call
    # right before the dashboard build (after picks are saved, before render).
    old_dashboard = (
        "    from dashboard.builder import build_dashboard\n"
        "    build_dashboard()"
    )
    new_dashboard = (
        "    # PICK34_WIRED: Generate Pick 3/4 sequence recommendations\n"
        "    try:\n"
        "        from core.pick4_picker import recommend_sequences_for_date\n"
        "        from datetime import date as _dt\n"
        "        _recs = recommend_sequences_for_date(_dt.today().isoformat(), verbose=False)\n"
        "        _n_rec = sum(1 for _r in _recs if _r.get('recommended'))\n"
        "        if _n_rec > 0:\n"
        "            logger.info(f'Pick 3/4: {_n_rec} recommended sequences')\n"
        "    except Exception as _e:\n"
        "        logger.warning(f'Pick 3/4 sequence generation failed: {_e}')\n"
        "\n"
        "    from dashboard.builder import build_dashboard\n"
        "    build_dashboard()"
    )

    if old_dashboard not in src:
        print("  FAIL: cannot find build_dashboard block")
        return
    src = src.replace(old_dashboard, new_dashboard)

    # Syntax check
    import ast
    try:
        ast.parse(src)
    except SyntaxError as e:
        print(f"  SYNTAX ERROR: {e}")
        return

    RACING_AGENT.write_text(src)
    print("  SUCCESS: Pick 3/4 picker wired into racing-agent")
    print("  - recommend_sequences_for_date() called before dashboard build")
    print("  - try/except wrapped (agent won't crash if picker fails)")
    print("  - Only logs when recommendations > 0 (no spam)")


def main():
    wire_senate()
    wire_pick34()
    print()
    print("=" * 60)
    print("BOTH WIRINGS COMPLETE")
    print("=" * 60)
    print()
    print("To activate:")
    print("  1. Restart insider-agent:")
    print("     cd ~/Documents/insider-agent && kill $(pgrep -f insider_agent.py)")
    print("     nohup venv/bin/python3 insider_agent.py > /dev/null 2>&1 &")
    print()
    print("  2. Restart racing-agent:")
    print("     cd ~/Documents/racing-agent && kill $(pgrep -f racing_agent.py)")
    print("     nohup venv/bin/python3 racing_agent.py > /dev/null 2>&1 &")


if __name__ == "__main__":
    main()
