"""Watches for .regen_now flag and rebuilds dashboard when new data arrives."""

import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from config.settings import REGEN_FLAG, REGEN_POLL_INTERVAL_S, REGEN_PERIODIC_MIN
from db.database import get_latest_fetch_log_id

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


def main():
    logger.info("Regen watcher starting")
    logger.info(f"Watching: {REGEN_FLAG}")
    logger.info(f"Poll interval: {REGEN_POLL_INTERVAL_S}s")

    last_fetch_log_id = get_latest_fetch_log_id()
    last_periodic = time.time()

    try:
        build_html()
        logger.info("Initial build complete")
    except Exception as e:
        logger.error(f"Initial build failed: {e}", exc_info=True)

    while True:
        try:
            current_fetch_id = get_latest_fetch_log_id()
            data_changed = current_fetch_id > last_fetch_log_id

            if REGEN_FLAG.exists():
                logger.info("Regen flag detected — rebuilding")
                build_html()
                REGEN_FLAG.unlink(missing_ok=True)
                last_fetch_log_id = get_latest_fetch_log_id()
                last_periodic = time.time()
                logger.info("Regen complete; flag cleared")

            elif data_changed:
                logger.info("New fetch_log entries — rebuilding dashboard")
                build_html()
                last_fetch_log_id = current_fetch_id
                last_periodic = time.time()

            elif time.time() - last_periodic > REGEN_PERIODIC_MIN * 60:
                logger.info(f"Periodic safety rebuild ({REGEN_PERIODIC_MIN}min)")
                build_html()
                last_fetch_log_id = get_latest_fetch_log_id()
                last_periodic = time.time()

        except Exception as e:
            logger.error(f"Watcher exception: {e}", exc_info=True)

        time.sleep(REGEN_POLL_INTERVAL_S)


if __name__ == "__main__":
    main()
