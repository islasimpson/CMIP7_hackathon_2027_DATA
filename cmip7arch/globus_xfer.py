"""Bulk transfers with Globus for data nodes that publish Globus collections (e.g. NCI).

Globus moves files server to server (GridFTP, many parallel streams), which is orders of
magnitude faster than HTTPS from distant nodes. It is used as a pre-fetch stage: files are
transferred in batches straight to their staging paths in incoming/, then go through the
normal verification (size + sha256 from the ESGF index) and installation. Anything Globus
fails to deliver is fetched over HTTPS instead.

Needs a Globus CLI login with consent for the destination collection (see README).
"""
from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

log = logging.getLogger(__name__)


class GlobusError(RuntimeError):
    pass


def source_of(globus_link: str) -> tuple[str, str] | None:
    """(collection id, directory path) from an app.globus.org file-manager link."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(globus_link).query)
    if "origin_id" not in q or "origin_path" not in q:
        return None
    path = q["origin_path"][0]
    return q["origin_id"][0], path if path.endswith("/") else path + "/"


def _cli(cfg: dict, *args: str, timeout: int = 300) -> dict:
    p = subprocess.run([cfg["cli"], *args, "-F", "json"], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise GlobusError((p.stderr or p.stdout).strip()[:500])
    return json.loads(p.stdout)


def transfer(cfg: dict, src_collection: str, pairs: list[tuple[str, Path]], label: str,
             deadline: float | None) -> None:
    """Transfer (source path, local destination) pairs and wait for the task to finish.
    Files are named individually: Globus skips symlinks when copying a directory, and ESGF
    version directories (e.g. at NCI) are symlinks into files/."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        for src, dest in pairs:
            f.write(f'"{src}" "{dest}"\n')
        batch = f.name
    try:
        task = _cli(cfg, "transfer", src_collection, cfg["destination_collection"], "--batch", batch,
                    "--label", label[:128], "--verify-checksum", "--notify", "off")["task_id"]
    finally:
        Path(batch).unlink(missing_ok=True)
    log.info("globus: task %s started (%d files)", task, len(pairs))
    t0 = time.time()
    while True:
        time.sleep(cfg.get("poll_seconds", 30))
        try:
            st = _cli(cfg, "task", "show", task, timeout=120)
        except (GlobusError, subprocess.TimeoutExpired, ValueError) as e:
            log.warning("globus: could not check task %s: %s", task, e)
            continue
        status = st["status"]
        if status == "SUCCEEDED":
            gb = st["bytes_transferred"] / 2**30
            log.info("globus: task %s done: %d files, %.1f GB in %.0f s (%.0f MB/s)", task,
                     st["files_transferred"], gb, time.time() - t0,
                     (st.get("effective_bytes_per_second") or 0) / 2**20)
            return
        if status == "FAILED":
            raise GlobusError(f"task {task} failed: {st.get('nice_status')}")
        stalled = status == "INACTIVE" or (st.get("nice_status") or "") in (
            "AUTH", "PERMISSION_DENIED", "NO_CREDENTIALS")
        if stalled or (deadline and time.time() > deadline):
            try:
                _cli(cfg, "task", "cancel", task, timeout=120)
            except (GlobusError, subprocess.TimeoutExpired, ValueError):
                pass
            if stalled:
                raise GlobusError(f"task {task} stalled ({status}/{st.get('nice_status')}): the Globus "
                                  "login or collection consent has probably expired; run "
                                  "`globus login` / `globus session consent` again")
            raise GlobusError(f"task {task} cancelled at the run's time limit")
