"""Insider-agent configuration."""

import os
from pathlib import Path

ROOT = Path(__file__).parent.parent

# SEC EDGAR
USER_AGENT = os.environ.get(
    "INSIDER_USER_AGENT", "Steve Insider-Agent steve@collaborease.com"
)
SEC_REQUEST_DELAY = 0.15  # ~6.6 req/sec (SEC allows 10/sec)

# House Clerk
HOUSE_REQUEST_DELAY = 0.5

# Main loop
FETCH_INTERVAL_MIN = 60
LOOKBACK_DAYS = 3

# Congressional refresh gates
HOUSE_REFRESH_DAYS = 1
SENATE_REFRESH_DAYS = 1
EFD_CHECK_DAYS = 7

# Dashboard regen watcher
REGEN_POLL_INTERVAL_S = 30
REGEN_PERIODIC_MIN = 30  # fallback rebuild if fetch_log changed

# Paths
DB_PATH = ROOT / "db" / "insider.db"
LAST_HOUSE_REFRESH_FILE = ROOT / ".last_house_refresh"
LAST_SENATE_REFRESH_FILE = ROOT / ".last_senate_refresh"
LAST_EFD_CHECK_FILE = ROOT / ".last_efd_check"
REGEN_FLAG = ROOT / ".regen_now"
