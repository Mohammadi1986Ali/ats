"""Start the local worker before Streamlit and supervise it for this launch."""

import logging
import os
import sys
import threading

from streamlit.web import cli

from job_hire_ai.runtime import Runtime
from job_hire_ai.settings import ROOT, Settings

logger = logging.getLogger(__name__)


def main():
    settings = Settings()
    pipeline = Runtime(settings).pipeline
    stop = threading.Event()
    worker = pipeline.ensure_worker(supervised=True)

    def supervise():
        nonlocal worker
        for attempt in range(4):
            while worker.poll() is None:
                if stop.wait(1):
                    return
            worker.stdin.close()
            if worker.returncode == 0 or stop.wait(2):
                return
            if attempt == 3:
                logger.error("Pipeline worker stopped after three restarts. Check its local log.")
                return
            logger.warning("Restarting the ATS pipeline worker after it exited unexpectedly.")
            worker = pipeline.ensure_worker(supervised=True)

    supervisor = threading.Thread(target=supervise, daemon=True)
    supervisor.start()
    os.environ["ATS_WORKER_STARTED"] = "1"
    sys.argv = [
        "streamlit", "run", str(ROOT / "app.py"), "--server.address", "127.0.0.1", *sys.argv[1:],
    ]
    try:
        cli.main()
    finally:
        stop.set()
        supervisor.join()
        worker.stdin.close()


if __name__ == "__main__":
    main()
