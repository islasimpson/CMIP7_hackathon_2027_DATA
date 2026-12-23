"""Command line interface.

    cmip7arch check      query ESGF, compare with the archive, update catalog + site (no downloads)
    cmip7arch update     check + download new/updated data + move retracted data aside + site
    cmip7arch site       rebuild docs/index.html from catalog/status.json
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from pathlib import Path
from dataclasses import asdict

from . import archive, catalog, download, site, stac
from .runlock import LockHeld, RunLock
from .config import all_wishlists, load_settings, load_wishlist, wishlist_name, wishlist_path

log = logging.getLogger("cmip7arch")


def _query(settings, reqs, refresh=False):
    """One index query per (experiment, frequency, region), covering all variables."""
    groups: dict[tuple, set] = {}
    for r in reqs:
        for exp in r.experiments:
            groups.setdefault((exp, r.frequency, r.region), set()).update(r.variable_roots())
    remote = []
    for (exp, freq, region), roots in sorted(groups.items()):
        remote.extend(stac.search(settings, exp, freq, sorted(roots), region, refresh=refresh))
    return remote


def _summary(items):
    from collections import Counter
    c = Counter(i.status for i in items)
    return ", ".join(f"{k}: {v}" for k, v in sorted(c.items())) or "nothing matched"


def _gb(n):
    return f"{n / 1024**3:.1f} GB"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="cmip7arch", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "update", "site"])
    ap.add_argument("--dry-run", action="store_true", help="for update: report what would be fetched/moved")
    ap.add_argument("--refresh", action="store_true",
                    help="ignore cached index results and query ESGF again")
    ap.add_argument("--max-hours", type=float, default=None,
                    help="for update: start no new downloads after this many hours, then finish "
                         "normally (catalog, site); the rest is fetched by the next run")
    ap.add_argument("--wishlist", action="append", default=None,
                    help="wishlist file; repeat for several, or 'all' for config/wishlist*.yaml "
                         "(default config/wishlist.yaml, or $CMIP7ARCH_WISHLIST). Several wishlists "
                         "in one run share one download queue per data node (so per-node limits "
                         "are real totals) and are downloaded breadth-first together; each still "
                         "gets its own catalog and run lock.")
    ap.add_argument("--no-site", action="store_true", help="don't rebuild the website")
    ap.add_argument("--models", default=None,
                    help="for update: download only these source_ids (comma-separated), e.g. the "
                         "settings' offload_models from another node. Uses its own run lock and "
                         "writes no catalog or site (the main run does that).")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    os.umask(0o022)  # files 644, dirs 755: readable by tutorial participants

    settings = load_settings()
    if a.command == "site":
        print(site.build(settings))
        return 0

    if not a.wishlist:
        a.wishlists = [wishlist_path()]
    elif a.wishlist == ["all"]:
        a.wishlists = all_wishlists()
    else:
        a.wishlists = [Path(w).resolve() for w in a.wishlist]
    for w in a.wishlists:
        log.info("wishlist: %s", w)

    # One check/update at a time per wishlist, across all nodes (see runlock.py). A run over
    # several wishlists holds all their locks.
    settings.archive_root.mkdir(parents=True, exist_ok=True)
    a.models = [m.strip() for m in a.models.split(",") if m.strip()] if a.models else None
    if a.models and a.command != "update":
        log.error("--models is only for update")
        return 2
    lock_names = []
    for w in a.wishlists:
        name = wishlist_name(w)
        lock_names.append(f".cmip7arch.{name}.runlock" if name else ".cmip7arch.runlock")
    if a.models:   # a models-only run doesn't overlap the main one: its own single lock
        lock_names = [".cmip7arch.models.runlock"]
    locks = []
    for lname in lock_names:
        lock = RunLock(settings.archive_root / lname)
        try:
            lock.acquire()
        except LockHeld as e:
            log.error("%s", e)
            for held in locks:
                held.release()
            return 4
        locks.append(lock)

    def release_all():
        for held in locks:
            held.release()

    # PBS sends SIGTERM at the walltime limit (and qdel): drop the locks before going, so the
    # next job in a chain can start. (Download threads can't be unwound cleanly; partial
    # files are kept and resumed by the next run.)
    def _term(signum, _frame):
        log.error("terminated (signal %d); releasing run lock", signum)
        release_all()
        os._exit(143)
    signal.signal(signal.SIGTERM, _term)
    try:
        return _run(a, settings)
    finally:
        release_all()


def _run(a, settings):
    wls = []                                   # (name, requests) per wishlist
    try:
        for w in a.wishlists:
            wls.append((wishlist_name(w), load_wishlist(w)))
    except ValueError as e:
        log.error("%s", e)
        return 2
    all_reqs = [r for _, reqs in wls for r in reqs]
    try:
        remote = _query(settings, all_reqs, refresh=a.refresh)   # one index pass for everything
    except stac.IndexUnavailable as e:
        # Don't write a partial catalog/site or act on incomplete information.
        log.error("%s\nNothing was changed; try again later.", e)
        return 3
    local = archive.scan_local(settings)
    plans = []
    for name, reqs in wls:
        items = archive.plan(settings, reqs, remote, local)
        log.info("plan%s: %s", f" [{name}]" if name else "", _summary(items))
        plans.append((name, reqs, items))
    # Combined work list (a dataset wanted by two wishlists is fetched once)
    combined, seen = [], set()
    for _, _, items in plans:
        for it in items:
            if it.relpath not in seen:
                seen.add(it.relpath)
                combined.append(it)

    errors = {}
    if a.command == "update":
        deadline = time.time() + a.max_hours * 3600 if a.max_hours else None
        exp_order: dict = {}
        for r in all_reqs:
            for e in r.experiments:
                exp_order.setdefault(e, len(exp_order))
        # Models in settings.offload_models are fetched by a separate `--models` run (e.g. on
        # another node with a better route to their data node); the main run leaves them alone.
        def src(it):
            return it.remote.source if it.remote else None
        if a.models:
            dl = [it for it in combined if src(it) in a.models]
        else:
            dl = [it for it in combined if src(it) not in set(settings.offload_models)]
            if len(dl) < len(combined):
                log.info("leaving %s to the offload run", ", ".join(settings.offload_models))
        stats = download.run(dl, settings, dry_run=a.dry_run, deadline=deadline, exp_order=exp_order)
        log.info("%s %d files (%s) for %d datasets; %d datasets installed",
                 "would fetch" if a.dry_run else "attempted", stats["files"], _gb(stats["bytes"]),
                 stats["datasets"], stats["installed"])
        if stats.get("deferred"):
            log.info("%d files deferred to the next run (time limit)", stats["deferred"])
        if a.models:
            if stats.get("failed"):
                log.error("%d file downloads failed; rerun to retry", len(stats["failed"]))
            return 0
        moved = download.move_retracted(combined, settings, dry_run=a.dry_run)
        if moved:
            log.warning("%s %d retracted datasets", "would move" if a.dry_run else "moved", len(moved))
        if stats.get("failed"):
            log.error("%d file downloads failed; rerun to retry:\n  %s", len(stats["failed"]),
                      "\n  ".join(stats["failed"][:20]))
        if not a.dry_run:
            local = archive.scan_local(settings)
        errors = stats["errors"]

    retracted = archive.scan_retracted(settings)
    for name, reqs, items in plans:
        rows = catalog.build_rows(settings, items, local, retracted, errors, reqs=reqs, name=name)
        out = catalog.write(settings, rows, [{k: v for k, v in asdict(r).items()} for r in reqs], name=name)
        log.info("catalog written: %s", out)
    if not a.no_site:
        log.info("site written: %s", site.build(settings))
    pending = [i for i in combined if i.status in ("new", "update", "incomplete")]
    if a.command == "check" and pending:
        n = sum(len(i.missing) for i in pending)
        b = sum(f.size or 0 for i in pending for f in i.missing)
        log.info("%d datasets (%d files, %s) can be downloaded with `cmip7arch update`", len(pending), n, _gb(b))
    return 0


if __name__ == "__main__":
    sys.exit(main())
