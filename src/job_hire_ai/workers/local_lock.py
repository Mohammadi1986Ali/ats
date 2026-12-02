from contextlib import contextmanager
from pathlib import Path

from job_hire_ai.errors import ATSError


class WorkerBusyError(ATSError):
    """The process holding this lock is still active."""


@contextmanager
def worker_lock(path: Path):
    """One local CPU worker across Streamlit sessions/processes; OS releases on exit."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if __import__("os").name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise WorkerBusyError(
                "CV analysis is already processing on this workstation. Wait and refresh."
            ) from None
        try:
            yield
        finally:
            handle.seek(0)
            if __import__("os").name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
