"""Load settings and the wishlist."""
from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Settings:
    archive_root: Path
    retracted_dir: Path
    incoming_dir: Path
    stac_url: str
    stac_collection: str
    stac_page_limit: int
    stac_min_interval: float
    stac_cache_hours: float
    cache_dir: Path
    max_per_host: int
    host_limits: dict
    host_min_interval: dict
    download_retry_waits: list
    download_retries: int
    download_timeout: int
    download_connect_timeout: int
    insecure_ssl_hosts: set
    realm_prefix: dict
    table_names: dict
    experiment_priority: list
    globus: dict
    complete_first: list
    match_historical_members: dict   # {experiments: [...], models: [...]}
    offload_models: list             # downloaded by a separate `update --models` run, not the main one
    catalog_dir: Path
    site_dir: Path


def load_settings(path: Path | None = None) -> Settings:
    path = Path(path or os.environ.get("CMIP7ARCH_SETTINGS", REPO_ROOT / "config" / "settings.yaml"))
    s = yaml.safe_load(path.read_text())
    root = Path(os.environ.get("CMIP7ARCH_ROOT", s["archive_root"]))
    return Settings(
        archive_root=root,
        retracted_dir=root / s.get("retracted_dir", "retracted"),
        incoming_dir=root / s.get("incoming_dir", "incoming"),
        stac_url=s["stac_url"].rstrip("/"),
        stac_collection=s.get("stac_collection", "CMIP7"),
        stac_page_limit=int(s.get("stac_page_limit", 100)),
        stac_min_interval=float(s.get("stac_min_interval", 2.0)),
        stac_cache_hours=float(s.get("stac_cache_hours", 6)),
        cache_dir=REPO_ROOT / ".cache",
        max_per_host=int(s.get("max_per_host", 2)),
        host_limits={k: int(v) for k, v in (s.get("host_limits") or {}).items()},
        host_min_interval={k: float(v) for k, v in (s.get("host_min_interval") or {}).items()},
        download_retry_waits=[int(x) for x in (s.get("download_retry_waits") or [60, 120, 240, 420])],
        download_retries=int(s.get("download_retries", 3)),
        download_timeout=int(s.get("download_timeout", 300)),
        download_connect_timeout=int(s.get("download_connect_timeout", 30)),
        insecure_ssl_hosts=set(s.get("insecure_ssl_hosts") or []),
        realm_prefix=s.get("realm_prefix", {}),
        table_names=s.get("table_names") or {},
        experiment_priority=list(s.get("experiment_priority") or []),
        globus=dict(s.get("globus") or {}),
        complete_first=list(s.get("complete_first") or []),
        offload_models=list(s.get("offload_models") or []),
        match_historical_members={"experiments": list((s.get("match_historical_members") or {}).get("experiments") or []),
                                  "models": list((s.get("match_historical_members") or {}).get("models") or [])},
        catalog_dir=REPO_ROOT / s.get("catalog_dir", "catalog"),
        site_dir=REPO_ROOT / s.get("site_dir", "docs"),
    )


@dataclass
class Request:
    experiments: list[str]
    frequency: str
    variables: list[str]           # branded names, may contain wildcards
    region: str = "glb"
    members: object = "all"        # "all" | int | list[str] | {experiment: spec, default: spec}
    models: list[str] | None = None
    exclude_models: list[str] = field(default_factory=list)
    model_members: dict[str, int] = field(default_factory=dict)  # per-model cap on members
    exclude_experiments: dict[str, list[str]] = field(default_factory=dict)  # source_id -> experiments to skip

    def variable_roots(self) -> set[str]:
        """Root variable_ids to query ESGF with (the part before the first '_')."""
        return {v.split("_", 1)[0] for v in self.variables}

    def matches_branded(self, branded: str) -> bool:
        return any(fnmatch.fnmatchcase(branded, pat) for pat in self.variables)

    def members_for(self, experiment: str):
        """Member selection for one experiment ("all", an int, or a list of variant labels)."""
        m = self.members
        if isinstance(m, dict):
            m = m.get(experiment, m.get("default", "all"))
        return m

    def matches_model(self, source_id: str, experiment: str | None = None) -> bool:
        if self.models and source_id not in self.models:
            return False
        if experiment is not None and experiment in self.exclude_experiments.get(source_id, ()):
            return False
        return source_id not in self.exclude_models


def _validate(n: int, r: dict) -> None:
    """Catch common wishlist mistakes with a readable message instead of a traceback."""
    where = f"wishlist request #{n}"
    for key in ("experiments", "frequency", "variables"):
        if key not in r:
            raise ValueError(f"{where}: missing '{key}'")
    exps = r["experiments"] if isinstance(r["experiments"], list) else [r["experiments"]]
    for name, vals in (("experiments", exps), ("variables", r["variables"])):
        if not isinstance(vals, list) or not all(isinstance(v, str) for v in vals):
            raise ValueError(f"{where}: '{name}' must be a flat list of names, e.g. "
                             f"[a, b] or one '- name' per line (got {vals!r})")
    for v in r["variables"]:
        if "_" not in v:
            raise ValueError(f"{where}: '{v}' is not a branded name (<variable>_<branding>)")
    m = r.get("members", "all")
    specs = m.values() if isinstance(m, dict) else [m]
    for spec in specs:
        if not (spec == "all" or (isinstance(spec, int) and spec > 0)
                or (isinstance(spec, list) and all(isinstance(x, str) for x in spec))):
            raise ValueError(f"{where}: bad 'members' value {spec!r} (use all, N, or a list)")
    mm = r.get("model_members") or {}
    if not isinstance(mm, dict) or not all(isinstance(v, int) and v > 0 for v in mm.values()):
        raise ValueError(f"{where}: 'model_members' must map source_id -> N, e.g. {{CanESM6-0-MR: 10}}")
    ee = r.get("exclude_experiments") or {}
    if not isinstance(ee, dict) or not all(isinstance(v, list) and all(isinstance(x, str) for x in v)
                                           for v in ee.values()):
        raise ValueError(f"{where}: 'exclude_experiments' must map source_id -> [experiments], "
                         f"e.g. {{CanESM5-1: [piControl]}}")


def all_wishlists() -> list[Path]:
    """config/wishlist.yaml first, then the other config/wishlist_*.yaml files."""
    d = REPO_ROOT / "config"
    return [d / "wishlist.yaml"] + sorted(d.glob("wishlist_*.yaml"))


def wishlist_path(path: Path | str | None = None) -> Path:
    return Path(path or os.environ.get("CMIP7ARCH_WISHLIST", REPO_ROOT / "config" / "wishlist.yaml"))


def wishlist_name(path: Path | str | None = None) -> str:
    """Short name used for this wishlist's run lock and catalog files.
    config/wishlist.yaml -> "" (the main wishlist, original file names);
    config/wishlist_ocean.yaml -> "ocean"."""
    stem = wishlist_path(path).stem
    if stem == "wishlist":
        return ""
    return stem[len("wishlist_"):] if stem.startswith("wishlist_") else stem


def load_wishlist(path: Path | None = None) -> list[Request]:
    path = wishlist_path(path)
    w = yaml.safe_load(path.read_text()) or {}
    defaults = w.get("defaults") or {}
    out = []
    for n, r in enumerate(w.get("requests") or [], 1):
        merged = {**defaults, **r}
        # per-experiment member dicts in a request extend the defaults' dict
        if isinstance(defaults.get("members"), dict) and isinstance(r.get("members"), dict):
            merged["members"] = {**defaults["members"], **r["members"]}
        _validate(n, merged)
        exps = merged["experiments"]
        out.append(Request(
            experiments=[exps] if isinstance(exps, str) else list(exps),
            frequency=merged["frequency"],
            variables=list(merged["variables"]),
            region=merged.get("region", "glb"),
            members=merged.get("members", "all"),
            models=merged.get("models"),
            exclude_models=merged.get("exclude_models") or [],
            model_members=dict(merged.get("model_members") or {}),
            exclude_experiments={k: list(v) for k, v in (merged.get("exclude_experiments") or {}).items()},
        ))
    return out
