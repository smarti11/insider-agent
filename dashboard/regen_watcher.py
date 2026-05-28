"""Watches for .regen_now flag and rebuilds dashboard when it appears.

Same pattern as racing-agent. The fetcher touches .regen_now after adding
new data; this watcher polls for that flag and re-renders the HTML.

Run as a background process alongside insider_agent.py and the http server.
"""

import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# Logging
log_path = ROOT / "logs" / "regen_watcher.log"
log_path.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(str(log_path)),
        logging.StreamHandler(sys.stdout),
    ]
)
logger = logging.getLogger(__name__)

from dashboard.builder import build_html

REGEN_FLAG = ROOT / ".regen_now"
POLL_INTERVAL_S = 30
PERIODIC_REBUILD_MIN = 30  # also rebuild every 30 min regardless


def main():
    logger.info("Regen watcher starting")
    logger.info(f"Watching: {REGEN_FLAG}")
    logger.info(f"Poll interval: {POLL_INTERVAL_S}s")
    logger.info(f"Periodic rebuild: every {PERIODIC_REBUILD_MIN} min")

    # Build once at startup
    try:
        build_html()
        logger.info("Initial build complete")
    except Exception as e:
        logger.error(f"Initial build failed: {e}", exc_info=True)

    last_periodic = time.time()

    while True:
        try:
            # Check for regen flag
            if REGEN_FLAG.exists():
                logger.info("Regen flag detected — rebuilding")
                build_html()
                REGEN_FLAG.unlink()
                logger.info("Regen complete; flag cleared")
                last_periodic = time.time()

            # Periodic rebuild safety net
            elif time.time() - last_periodic > PERIODIC_REBUILD_MIN * 60:
                logger.info(f"Periodic rebuild ({PERIODIC_REBUILD_MIN}min)")
                build_html()
                last_periodic = time.time()

        except Exception as e:
            logger.error(f"Watcher exception: {e}", exc_info=True)

        time.sleep(POLL_INTERVAL_S)


if __name__ == "__main__":
    main()
