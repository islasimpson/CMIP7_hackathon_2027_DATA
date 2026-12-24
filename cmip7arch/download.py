"""Fetch files over HTTPS with checksum verification and install them in the archive."""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import logging
import shutil
import threading
import time
from collections import defaultdict
import queue
from pathlib import Path

import requests

from . import globus_xfer
from .archive import PlanItem, append_info, info_path, read_info
from .config import Settings
from .stac import RemoteFile

log = logging.getLogger(__name__)
CHUNK = 8 * 1024 * 1024
DEADLINE_GRACE = 3600   # seconds an in-flight download may run past the run's deadline


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def _verify(path: Path, rf: RemoteFile) -> tuple[bool, str]:
    if not path.exists():
        return False, ""
    if rf.size is not None and path.stat().st_size != rf.size:
        return False, ""
    digest = sha256_of(path)
    if rf.sha256 and digest != rf.sha256:
        return False, digest
    return True, digest


_host_lock = threading.Lock()
_host_sems: dict[str, threading.BoundedSemaphore] = {}


def _host_slot(host: str, settings: Settings) -> threading.BoundedSemaphore:
    """Limit simultaneous downloads from one data node (settings.max_per_host)."""
    with _host_lock:
        if host not in _host_sems:
            _host_sems[host] = threading.BoundedSemaphore(settings.host_limits.get(host, settings.max_per_host))
        return _host_sems[host]


FREQ_ORDER = {"fx": 0, "mon": 1, "day": 2}


_last_request: dict[str, float] = {}


class _paced:
    def __init__(self, host, settings):
        self.host, self.settings = host, settings

    def __enter__(self):
        _pace(self.host, self.settings)

    def __exit__(self, *exc):
        return False


def _pace(host: str, settings: Settings) -> None:
    """Space out request starts to hosts in settings.host_min_interval (seconds), for data
    nodes that block a client that sends requests too quickly."""
    gap = settings.host_min_interval.get(host)
    if not gap:
        return
    while True:
        with _host_lock:
            now = time.time()
            nxt = _last_request.get(host, 0) + gap
            if now >= nxt:
                _last_request[host] = now
                return
        time.sleep(nxt - now)


def _host(f: RemoteFile) -> str:
    return f.urls[0].split("/")[2].split(":")[0]


class Deferred(Exception):
    """Not attempted because the run's time limit was reached; picked up by the next run."""


def fetch_file(rf: RemoteFile, dest: Path, settings: Settings, deadline: float | None = None) -> str:
    """Download rf to dest (via dest.part), verify, return sha256. Reuses a verified dest.

    An interrupted download leaves dest.part behind; the next attempt (in this run or a
    later one) asks the server for the rest with an HTTP Range request instead of starting
    again. Content is always verified against the published size and sha256 at the end,
    and a .part that turns out wrong is discarded."""
    ok, digest = _verify(dest, rf)
    if ok:
        return digest
    if deadline and time.time() > deadline:
        raise Deferred()
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    last_err = None
    bad_urls: set[str] = set()   # mirrors serving the wrong content: retrying won't help
    for attempt in range(settings.download_retries):
        for url in rf.urls:
            if url in bad_urls:
                continue
            host = url.split("/")[2].split(":")[0]
            # Hosts listed in insecure_ssl_hosts (e.g. expired certificates) are fetched without
            # certificate verification, but only when a published sha256 exists to verify against.
            verify = not (host in settings.insecure_ssl_hosts and rf.sha256)
            try:
                if not verify:
                    log.info("  %s: fetching from %s without SSL certificate verification "
                             "(insecure_ssl_hosts); integrity checked by sha256", rf.name, host)
                have = part.stat().st_size if part.exists() else 0
                if rf.size is not None and have >= rf.size:
                    part.unlink()                 # complete-but-unverified or oversized: start over
                    have = 0
                headers = {"User-Agent": "cmip7arch"}
                if have:
                    headers["Range"] = f"bytes={have}-"
                with _host_slot(host, settings), \
                        _paced(host, settings), \
                        requests.get(url, stream=True, verify=verify,
                                     timeout=(settings.download_connect_timeout,
                                              settings.download_timeout),
                                     headers=headers) as r:
                    r.raise_for_status()
                    h = hashlib.sha256()
                    if have and r.status_code == 206 and \
                            r.headers.get("Content-Range", "").startswith(f"bytes {have}-"):
                        log.info("  %s: resuming at %.0f MB", rf.name, have / 2**20)
                        with part.open("rb") as f:          # hash what we already have
                            for b in iter(lambda: f.read(CHUNK), b""):
                                h.update(b)
                        mode = "ab"
                    else:
                        mode = "wb"                         # server ignored Range: start over
                    with part.open(mode) as f:
                        for b in r.iter_content(CHUNK):
                            f.write(b)
                            h.update(b)
                            # A slow multi-GB file can run hours past the deadline and push the
                            # job into its walltime (no catalog/site that day). Stop it after
                            # a grace period; the .part is kept and resumed by the next run.
                            if deadline and time.time() > deadline + DEADLINE_GRACE:
                                log.info("  %s: stopping at %.0f MB (time limit); resumes next run",
                                         rf.name, part.stat().st_size / 2**20)
                                raise Deferred()
                digest = h.hexdigest()
                if rf.size is not None and part.stat().st_size != rf.size:
                    size = part.stat().st_size
                    part.unlink(missing_ok=True)
                    bad_urls.add(url)
                    raise IOError(f"size mismatch {size} != {rf.size}")
                if rf.sha256 and digest != rf.sha256:
                    part.unlink(missing_ok=True)
                    bad_urls.add(url)
                    raise IOError("checksum mismatch")
                if not verify and digest != rf.sha256:  # belt and braces: never accept unverified
                    part.unlink(missing_ok=True)
                    raise IOError("unverified download without checksum")
                part.replace(dest)
                return digest
            except Deferred:
                raise
            except Exception as e:  # noqa: BLE001 - try next mirror / retry; keep .part to resume
                last_err = e
                log.warning("  %s from %s failed: %s", rf.name, url.split("/")[2], e)
        if len(bad_urls) == len(rf.urls):
            break                     # every source serves wrong content
        if deadline and time.time() > deadline:
            raise Deferred()
        if attempt < settings.download_retries - 1:
            waits = settings.download_retry_waits
            time.sleep(waits[min(attempt, len(waits) - 1)])
    raise IOError(f"all attempts failed ({last_err})")


def _install(item: PlanItem, settings: Settings, staged: dict[str, tuple[Path, str]]) -> None:
    """Move verified staged files into the archive, drop superseded files, write .info rows."""
    ds = item.remote
    dest_dir = settings.archive_root / item.relpath
    dest_dir.mkdir(parents=True, exist_ok=True)
    new_names = {f.name for f in ds.files}

    # Remove files from an older version that are not part of the new version
    for old in dest_dir.glob("*.nc"):
        if old.name not in new_names:
            log.info("  removing superseded %s", old.name)
            with (dest_dir / ".history").open("a") as h:
                rows = read_info(old)
                v = rows[-1].version if rows else "unknown"
                h.write(f"{dt.datetime.now():%Y%m%d%H%M%S} removed {old.name} (v{v}) superseded by v{ds.version}\n")
            old.unlink()
            info_path(old).unlink(missing_ok=True)

    for f in ds.files:
        target = dest_dir / f.name
        rows = read_info(target) if target.exists() else []
        cur = rows[-1] if rows else None
        if f.name in staged:
            src, digest = staged[f.name]
            shutil.move(str(src), target)
            os.chmod(target, 0o644)        # readable by everyone (Globus creates 0640 files)
        else:
            digest = cur.sha256 if cur else sha256_of(target)
        if cur is None or cur.version != ds.version or cur.sha256 != digest:
            append_info(target, f.created, ds.version, digest, f.tracking_id, f.esgf_path)


def run(items: list[PlanItem], settings: Settings, dry_run: bool = False,
        deadline: float | None = None, exp_order: dict | None = None) -> dict:
    """Download everything pending. Each dataset is installed as soon as all its files have
    verified, so an interrupted run keeps what it finished. After `deadline` (epoch seconds)
    no new downloads are started; those files are left for the next run."""
    todo = [i for i in items if i.status in ("new", "update", "incomplete")]
    stats = {"datasets": len(todo), "files": 0, "bytes": 0, "failed": [], "installed": 0,
             "deferred": 0, "errors": {}}

    # Files already present locally with the right checksum don't need fetching (common
    # when a new version only changes some files).
    jobs: list[tuple[PlanItem, RemoteFile]] = []
    for it in todo:
        for f in it.missing:
            local_row = it.local.files.get(f.name) if it.local else None
            if local_row and f.sha256 and local_row.sha256 == f.sha256:
                continue
            jobs.append((it, f))
    # Experiments in settings.complete_first (e.g. historical) come before all others.
    # Then breadth first: every model's first member of every requested variable before anyone's
    # second member, and so on. Within a round: experiments by settings.experiment_priority
    # (then wishlist order), and within an experiment fixed fields, monthly, daily, the rest.
    # (Each data node works through its own part of this list in order.)
    order = {it.relpath: n for n, it in enumerate(todo)}
    prio = {e: n for n, e in enumerate(settings.experiment_priority)}
    exp_order = exp_order or {}

    def exp_key(e):
        return (prio.get(e, len(prio)), exp_order.get(e, 99))
    first = set(settings.complete_first)
    jobs.sort(key=lambda j: (j[0].remote.experiment not in first, j[0].rank, exp_key(j[0].remote.experiment),
                             FREQ_ORDER.get(j[0].remote.frequency, 9), order[j[0].relpath]))
    stats["files"] = len(jobs)
    stats["bytes"] = sum(f.size or 0 for _, f in jobs)
    if dry_run:
        return stats

    staged: dict[Path, dict[str, tuple[Path, str]]] = {it.relpath: {} for it in todo}
    remaining: dict[Path, int] = defaultdict(int)
    for it, _ in jobs:
        remaining[it.relpath] += 1
    failed: set[Path] = set()      # had a download failure
    deferred: set[Path] = set()    # not finished before the deadline

    def install(it: PlanItem) -> None:
        try:
            _install(it, settings, staged[it.relpath])
        except Exception as e:  # noqa: BLE001
            log.error("installing %s failed: %s", it.relpath, e)
            stats["errors"].setdefault(it.relpath, []).append(f"install: {e}")
            return
        stats["installed"] += 1
        stage_dir = settings.incoming_dir / it.relpath
        shutil.rmtree(stage_dir, ignore_errors=True)
        _prune_empty(stage_dir.parent, settings.incoming_dir)

    # datasets with nothing to fetch (all files already local) can be installed straight away
    for it in todo:
        if remaining[it.relpath] == 0:
            install(it)

    # One queue per data node, each worked by as many threads as that node's limit, so a
    # slow node never ties up workers that could be fetching from another.
    queues: dict[str, list] = defaultdict(list)
    for it, f in jobs:
        dest = settings.incoming_dir / it.relpath / f"v{it.remote.version}" / f.name
        queues[_host(f)].append((it, f, dest))
    results: queue.Queue = queue.Queue()

    def worker(q: list) -> None:
        while True:
            try:
                it, f, dest = q.pop(0)
            except IndexError:
                return
            try:
                results.put((it, f, dest, fetch_file(f, dest, settings, deadline), None))
            except BaseException as e:  # noqa: BLE001
                results.put((it, f, dest, None, e))

    # Data nodes set up for Globus: one thread sends their files in batches with Globus,
    # then hands each batch to verification (fetch_file reuses a verified file, and falls
    # back to HTTPS for anything Globus didn't deliver).
    gcfg = settings.globus or {}
    gjobs: list = []
    for host in list(queues):
        if host in (gcfg.get("hosts") or []):
            gjobs += [j for j in queues[host] if j[0].remote.globus]
            queues[host] = [j for j in queues[host] if not j[0].remote.globus]
            if not queues[host]:
                del queues[host]

    def verify_and_report(job) -> None:
        it, f, dest = job
        try:
            results.put((it, f, dest, fetch_file(f, dest, settings, deadline), None))
        except BaseException as e:  # noqa: BLE001
            results.put((it, f, dest, None, e))

    def globus_worker(jobs_: list) -> None:
        from concurrent.futures import ThreadPoolExecutor
        size = int(gcfg.get("batch_files", 400))
        with ThreadPoolExecutor(int(gcfg.get("verify_threads", 4))) as vpool:
            failed_globus = False
            fail_streak = 0               # consecutive batches that failed all their tries
            for i in range(0, len(jobs_), size):
                batch = jobs_[i:i + size]
                if not failed_globus and not (deadline and time.time() > deadline):
                    # skip files already staged at full size (they are checksummed below anyway)
                    todo_b = [j for j in batch
                              if not (j[2].exists() and j[1].size is not None and j[2].stat().st_size == j[1].size)]
                    by_src: dict = defaultdict(list)
                    for it, f, dest in todo_b:
                        src = globus_xfer.source_of(it.remote.globus[0])
                        if src:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            by_src[src[0]].append((src[1] + f.name, dest))
                    for coll, pairs in by_src.items():
                        # Endpoint errors are often transient (e.g. Campaign Storage briefly
                        # refusing logins, Dec 2026): retry a batch before giving up on Globus.
                        tries = int(gcfg.get("batch_tries", 3))
                        ok = False
                        for attempt in range(1, tries + 1):
                            try:
                                globus_xfer.transfer(gcfg, coll, pairs, f"cmip7arch {len(pairs)} files",
                                                     deadline)
                                ok = True
                                break
                            except Exception as e:  # noqa: BLE001
                                log.warning("globus: batch attempt %d/%d failed: %s", attempt, tries, e)
                                if attempt == tries or (deadline and time.time() > deadline):
                                    break
                                time.sleep(int(gcfg.get("retry_wait", 600)))
                        fail_streak = 0 if ok else fail_streak + 1
                        if fail_streak >= 3:
                            failed_globus = True
                            log.error("globus: %d batches in a row failed -- falling back to HTTPS "
                                      "for the remaining files", fail_streak)
                list(vpool.map(verify_and_report, batch))

    if gjobs:
        log.info("globus: %d files will be transferred with Globus", len(gjobs))
        threading.Thread(target=globus_worker, args=(gjobs,), daemon=True, name="globus").start()

    log.info("downloading from %d data nodes: %s", len(queues),
             ", ".join(f"{h} ({len(q)} files)" for h, q in sorted(queues.items(), key=lambda x: -len(x[1]))))
    threads = []
    for host, q in queues.items():
        for _ in range(settings.host_limits.get(host, settings.max_per_host)):
            t = threading.Thread(target=worker, args=(q,), daemon=True, name=f"dl-{host}")
            t.start()
            threads.append(t)

    for n in range(1, len(jobs) + 1):
        it, f, dest, digest, err = results.get()
        remaining[it.relpath] -= 1
        if err is None:
            staged[it.relpath][f.name] = (dest, digest)
            log.info("[%d/%d] ok  %s", n, len(jobs), f.name)
        elif isinstance(err, Deferred):
            deferred.add(it.relpath)
            stats["deferred"] += 1
        else:
            failed.add(it.relpath)
            stats["errors"].setdefault(it.relpath, []).append(f"{f.name}: {err}")
            stats["failed"].append(f"{f.name}: {err}")
            log.error("[%d/%d] FAILED %s: %s", n, len(jobs), f.name, err)
        if remaining[it.relpath] == 0:
            if it.relpath in failed:
                log.error("not installing %s (download failures; will retry next run)", it.relpath)
            elif it.relpath not in deferred:
                install(it)
    if stats["deferred"]:
        log.warning("time limit reached: %d files in %d datasets left for the next run",
                    stats["deferred"], len(deferred - failed))
    return stats


def _prune_empty(d: Path, stop: Path) -> None:
    while d != stop and d.is_dir() and not any(d.iterdir()):
        d.rmdir()
        d = d.parent


def move_retracted(items: list[PlanItem], settings: Settings, dry_run: bool = False) -> list[Path]:
    moved = []
    for it in items:
        if it.status != "retracted":
            continue
        src = settings.archive_root / it.relpath
        dst = settings.retracted_dir / it.relpath
        log.warning("dataset retracted on ESGF: %s (v%s) -> %s", it.relpath, it.local.version, dst)
        if not dry_run:
            if dst.exists():
                shutil.rmtree(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), dst)
            _prune_empty(src.parent, settings.archive_root)
            (dst / "RETRACTED").write_text(
                f"Version v{it.local.version} was retracted on ESGF; moved here {dt.datetime.now():%Y-%m-%d %H:%M}\n")
        moved.append(it.relpath)
    return moved
