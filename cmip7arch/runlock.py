"""A run lock that works across Casper/Derecho nodes on GLADE.

fcntl/flock locks are not reliable between nodes on this filesystem, so instead:
  * the lock file is created atomically (O_CREAT | O_EXCL) and records host, pid, start time;
  * the owner touches it every HEARTBEAT seconds while running;
  * a lock whose heartbeat is older than STALE seconds is treated as left over from a
    crashed or killed run and is taken over;
  * the file is removed when the run ends normally.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

HEARTBEAT = 60
STALE = 600


class LockHeld(RuntimeError):
    pass


class RunLock:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _describe(self) -> str:
        try:
            return self.path.read_text().strip() or "unknown owner"
        except OSError:
            return "unknown owner"

    def acquire(self) -> None:
        me = f"host={os.uname().nodename} pid={os.getpid()} started={dt.datetime.now():%Y-%m-%d %H:%M:%S}"
        if os.environ.get("PBS_JOBID"):
            me += f" job={os.environ['PBS_JOBID']}"
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except FileNotFoundError:
                    continue                      # vanished in between; try again
                if age < STALE and not self._owner_gone():
                    raise LockHeld(f"another cmip7arch check/update is running ({self._describe()}; "
                                   f"heartbeat {age:.0f}s ago). Lock file: {self.path}")
                log.warning("taking over lock (%s; last heartbeat %.0f min ago)",
                            self._describe(), age / 60)
                self.path.unlink(missing_ok=True)
                continue
            with os.fdopen(fd, "w") as f:
                f.write(me + "\n")
            self._thread = threading.Thread(target=self._beat, daemon=True)
            self._thread.start()
            return
        raise LockHeld(f"could not acquire {self.path}")

    def _owner_gone(self) -> bool:
        """True if the lock was taken by a PBS job (job=...) that PBS reports as finished,
        or by a process on this host that no longer exists."""
        text = self._describe()
        m = re.search(r"\bjob=(\S+)", text)
        if m:
            try:
                out = subprocess.run(["qstat", "-x", "-f", m.group(1)], capture_output=True,
                                     text=True, timeout=60).stdout
            except (OSError, subprocess.SubprocessError):
                return False
            if re.search(r"job_state = F\b", out):
                log.warning("lock owner %s has finished; taking over its lock", m.group(1))
                return True
            return False
        h = re.search(r"\bhost=(\S+)", text)
        p = re.search(r"\bpid=(\d+)", text)
        if h and p and h.group(1) == os.uname().nodename:
            try:
                os.kill(int(p.group(1)), 0)
            except ProcessLookupError:
                log.warning("lock owner pid %s on this host is gone; taking over its lock", p.group(1))
                return True
            except PermissionError:
                pass
        return False

    def _beat(self) -> None:
        while not self._stop.wait(HEARTBEAT):
            try:
                os.utime(self.path)
            except OSError:
                pass

    def release(self) -> None:
        self._stop.set()
        self.path.unlink(missing_ok=True)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False
