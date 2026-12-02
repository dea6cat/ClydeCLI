"""Scan-result cache and settings for the local GGUF scanner.

Results live in ~/.clyde/model_scans.json, keyed by resolved path. An entry is reused only while the
file's size and mtime_ns are unchanged, so a replaced, re-downloaded, or touched model is rescanned;
entries for files that no longer exist are pruned. (The scan itself hashes the file and stores the
SHA-256, so a same-size-same-mtime swap is caught on the next forced scan and shows in the report.)

Settings come from ~/.clyde/config.json under "security"."model_scan":
    enabled     run scans at all (default true)
    block       refuse to use a MALICIOUS model (default true)
    warn        print findings for SUSPICIOUS models (default true)
    extra_dirs  extra folders to include in /models scan (default [])
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from src.config import clyde_home, load_config
from src.safe_write import read_json_safely, write_json_safely

from . import model_discovery, model_scan
from .model_discovery import LocalModel
from .model_scan import ModelScanResult

CACHE_FILENAME = "model_scans.json"
MAX_ENTRIES = 500

_DEFAULTS: dict[str, Any] = {"enabled": True, "block": True, "warn": True, "extra_dirs": []}


def settings() -> dict[str, Any]:
    """The model_scan settings, defaults overlaid with whatever config.json has."""
    try:
        conf = load_config()
    except Exception:
        conf = {}
    section = conf.get("security", {}).get("model_scan", {})
    if not isinstance(section, dict):
        section = {}
    out = dict(_DEFAULTS)
    out.update({k: v for k, v in section.items() if k in _DEFAULTS})
    if not isinstance(out["extra_dirs"], list):
        out["extra_dirs"] = []
    return out


def cache_path() -> Path:
    return clyde_home() / CACHE_FILENAME


def _load_cache() -> dict[str, Any]:
    try:
        data = read_json_safely(cache_path())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache: dict[str, Any]) -> None:
    try:
        entries = sorted(cache.items(), key=lambda kv: kv[1].get("scanned_at", 0), reverse=True)[:MAX_ENTRIES]
        write_json_safely(cache_path(), dict(entries), private=True)
    except OSError:
        pass   # a cache that can't be written just means rescanning next time


def cached_result(path: Path) -> ModelScanResult | None:
    """The cached scan for `path` if the file is unchanged since it was scanned, else None."""
    try:
        st = path.stat()
    except OSError:
        return None
    entry = _load_cache().get(str(path.resolve()))
    if not isinstance(entry, dict):
        return None
    if entry.get("size") != st.st_size or entry.get("mtime_ns") != st.st_mtime_ns:
        return None
    result = entry.get("result")
    if not isinstance(result, dict):
        return None
    return ModelScanResult.from_dict(result)


def remember(path: Path, result: ModelScanResult) -> None:
    """Store `result` for `path` in the cache (size+mtime guard), pruning dead entries."""
    try:
        st = path.stat()
    except OSError:
        return
    cache = _load_cache()
    cache = {k: v for k, v in cache.items()
             if isinstance(v, dict) and (Path(k).exists() or k == str(path.resolve()))}
    cache[str(path.resolve())] = {
        "size": st.st_size, "mtime_ns": st.st_mtime_ns,
        "scanned_at": time.time(), "result": result.to_dict(),
    }
    _save_cache(cache)


def scan_path(path: Path, *, force: bool = False) -> ModelScanResult:
    """Scan one file, reusing the cache unless the file changed or force is set."""
    path = Path(path)
    if not force:
        cached = cached_result(path)
        if cached is not None:
            return cached
    result = model_scan.scan_file(path)
    remember(path, result)
    return result


def scan_local_models(*, force: bool = False,
                      progress: Callable[[str], None] | None = None) -> list[tuple[LocalModel, ModelScanResult]]:
    """Scan every discovered local GGUF (plus settings' extra_dirs). Cached results make repeat runs cheap."""
    extra = [Path(d).expanduser() for d in settings()["extra_dirs"] if isinstance(d, str)]
    models = model_discovery.find_local_models(extra_dirs=extra)
    out: list[tuple[LocalModel, ModelScanResult]] = []
    for m in models:
        if progress:
            progress(m.label)
        out.append((m, scan_path(m.path, force=force)))
    return out


def scan_for_use(path: Path) -> ModelScanResult | None:
    """Pre-use check for one file: the (cached) scan, or None when scans are disabled or the file isn't GGUF-sized."""
    s = settings()
    if not s["enabled"]:
        return None
    try:
        if path.stat().st_size < model_discovery.MIN_MODEL_BYTES:
            return None
    except OSError:
        return None
    return scan_path(path)
