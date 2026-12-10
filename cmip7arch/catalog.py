"""Write catalog files (status.json + CSV) describing ESGF availability vs local holdings."""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
from pathlib import Path

from .archive import LocalDataset, PlanItem
from .config import Settings

FIELDS = ["experiment", "table", "variable", "source_id", "member", "grid", "status",
          "esgf_version", "local_version", "nfiles", "size_bytes", "institution", "activity",
          "long_name", "units", "path", "error", "globus"]


def _row(settings: Settings, rel: Path, status: str, remote=None, local: LocalDataset | None = None) -> dict:
    exp, table, var, src, mem, grid = rel.parts
    return {
        "experiment": exp, "table": table, "variable": var, "source_id": src, "member": mem, "grid": grid,
        "status": status,
        "esgf_version": remote.version if remote else "",
        "local_version": (local.version or "") if local else "",
        "nfiles": len(remote.files) if remote else (len(local.files) if local else 0),
        "size_bytes": (remote.size or sum(f.size or 0 for f in remote.files)) if remote else "",
        "institution": remote.institution if remote else "",
        "activity": remote.activity if remote else "",
        "long_name": remote.long_name if remote else "",
        "units": remote.units if remote else "",
        "error": "",
        "globus": (remote.globus[0] if remote and remote.globus else ""),
        "path": str((settings.retracted_dir if status == "retracted" else settings.archive_root) / rel),
    }


def catalog_files(settings: Settings, name: str = "") -> tuple[Path, Path]:
    """status JSON + CSV for one wishlist ("" = the main wishlist)."""
    sfx = f"_{name}" if name else ""
    return settings.catalog_dir / f"status{sfx}.json", settings.catalog_dir / f"datasets{sfx}.csv"


def all_status_files(settings: Settings) -> list[Path]:
    return sorted(settings.catalog_dir.glob("status*.json"))


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp{os.getpid()}")
    tmp.write_text(text)
    tmp.replace(path)


def _covered(rel: Path, reqs) -> bool:
    """Is this local dataset one that the given wishlist asks for?"""
    exp, table, var = rel.parts[:3]
    base, _, region = table.partition("-")          # e.g. SImon-nh -> SImon, nh
    return any(exp in r.experiments and r.matches_branded(var) and base.endswith(r.frequency)
               and (region or "glb") == r.region for r in reqs)


def _previous_errors(settings: Settings, name: str = "") -> dict:
    """Errors recorded by the last update run (kept so `check` doesn't erase them)."""
    p = catalog_files(settings, name)[0]
    if not p.exists():
        return {}
    try:
        old = json.loads(p.read_text())["datasets"]
    except (ValueError, KeyError):
        return {}
    return {(r["experiment"], r["table"], r["variable"], r["source_id"], r["member"], r["grid"]): r.get("error", "")
            for r in old if r.get("error")}


def build_rows(settings: Settings, items: list[PlanItem], local: dict, retracted: dict,
               errors: dict | None = None, reqs=None, name: str = "") -> list[dict]:
    """errors: relpath -> messages from this update run; None/{} keeps the previous run's errors.
    reqs: this wishlist's requests; local-only/retracted rows are limited to what it covers, so
    several wishlists can each keep their own catalog."""
    prev = _previous_errors(settings, name) if not errors else {}
    rows, seen = [], set()
    for it in items:
        if it.status == "retracted":
            continue
        # After a download run, re-derive the status from the fresh local scan
        loc = local.get(it.relpath)
        status = it.status
        if it.remote is not None:
            if loc is None:
                status = "available"
            elif loc.version != it.remote.version or any(
                    loc.files.get(f.name) is None for f in it.remote.files):
                status = "outdated" if loc.version and loc.version < it.remote.version else "incomplete"
            else:
                status = "downloaded"
        row = _row(settings, it.relpath, status, it.remote, loc)
        if status != "downloaded":
            if errors and it.relpath in errors:
                row["error"] = "; ".join(errors[it.relpath])[:500]
            else:
                row["error"] = prev.get(tuple(it.relpath.parts), "")
        rows.append(row)
        seen.add(it.relpath)
    for rel, loc in sorted(local.items()):
        if rel not in seen and (reqs is None or _covered(rel, reqs)):
            rows.append(_row(settings, rel, "local-only", None, loc))
    for rel, loc in sorted(retracted.items()):
        if reqs is None or _covered(rel, reqs):
            rows.append(_row(settings, rel, "retracted", None, loc))
    return rows


def write(settings: Settings, rows: list[dict], requests_summary: list[dict], name: str = "") -> Path:
    settings.catalog_dir.mkdir(parents=True, exist_ok=True)
    status = {
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "archive_root": str(settings.archive_root),
        "stac_url": settings.stac_url,
        "wishlist": requests_summary,
        "datasets": rows,
    }
    status["name"] = name or "main"
    out, csv_path = catalog_files(settings, name)
    _atomic_write(out, json.dumps(status, indent=1))
    _atomic_write(csv_path, rows_to_csv(rows))
    return out


def rows_to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()
