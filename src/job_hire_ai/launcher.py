"""Start the local worker before Streamlit and supervise it for this launch."""

import errno
import logging
import os
import socket
import sys
import threading

from streamlit import config
from streamlit.web import cli

from job_hire_ai.runtime import Runtime
from job_hire_ai.settings import ROOT, Settings

logger = logging.getLogger(__name__)
LOCAL_ADDRESS = "127.0.0.1"


def check_port(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if os.name != "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((LOCAL_ADDRESS, port))
        listener.listen(1)


def streamlit_args(extra_args):
    args = ["streamlit", "run", str(ROOT / "app.py"), "--server.address", LOCAL_ADDRESS]
    # Explicit CLI options retain Streamlit semantics for manual launches.
    if not any(arg == "--server.port" or arg.startswith("--server.port=") for arg in extra_args):
        # Streamlit processes this environment override during CLI parsing.
        raw_port = os.environ.get("STREAMLIT_SERVER_PORT")
        try:
            port = int(raw_port) if raw_port else config.get_option("server.port")
        except ValueError:
            return [*args, *extra_args]  # Let Streamlit report invalid input.
        if port is not None and not 0 <= port <= 65535:
            raise SystemExit("ATS web port must be between 0 and 65535.")
        if port:
            try:
                check_port(port)
            except OSError as exc:
                if (
                    exc.errno not in {errno.EADDRINUSE, errno.EACCES, errno.EPERM}
                    and getattr(exc, "winerror", None) not in {10013, 10048}
                ):
                    raise
                print(f"ATS could not use port {port}. Using another local port.", flush=True)
                # Have the OS select a port at bind time. Streamlit prints the actual URL.
                args.extend(["--server.port", "0"])
    return [*args, *extra_args]


def main():
    args = streamlit_args(sys.argv[1:])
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
    sys.argv = args
    try:
        cli.main()
    finally:
        stop.set()
        supervisor.join()
        worker.stdin.close()


if __name__ == "__main__":
    main()
