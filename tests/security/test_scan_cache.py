"""Tests for scan_cache: cache behavior and settings, with HOME and the cache redirected to tmp."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.security import model_scan, scan_cache
from src.security.model_scan import MALICIOUS, CLEAN


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    (tmp_path / ".clyde").mkdir()
    return tmp_path


def _model(path: Path, overlay: bytes = b"") -> Path:
    """A valid GGUF v3 with one ~1 MB all-zero Q8_0 tensor (scans CLEAN), plus an optional EOF overlay."""
    import struct
    q8_0 = next(t for t, (name, _, _) in model_scan._TYPES_NEW.items() if name == "Q8_0")
    n = 512 * 2048
    tensor_bytes = (n // 32) * 34
    out = bytearray(b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 1) + struct.pack("<Q", 1))
    key = b"general.alignment"
    out += struct.pack("<Q", len(key)) + key + struct.pack("<I", 4) + struct.pack("<I", 32)
    name = b"w"
    out += (struct.pack("<Q", len(name)) + name + struct.pack("<I", 1) + struct.pack("<Q", n)
            + struct.pack("<I", q8_0) + struct.pack("<Q", 0))
    data_start = (len(out) + 31) // 32 * 32
    out += b"\x00" * (data_start - len(out))
    out += b"\x00" * tensor_bytes + overlay
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))
    return path


def test_settings_defaults_and_override(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert scan_cache.settings() == {"enabled": True, "block": True, "warn": True, "extra_dirs": []}
    conf = home / ".clyde" / "config.json"
    conf.write_text(json.dumps({"security": {"model_scan": {"block": False, "extra_dirs": ["/x"], "junk": 1}}}))
    s = scan_cache.settings()
    assert s["block"] is False and s["extra_dirs"] == ["/x"] and "junk" not in s and s["enabled"] is True


def test_cache_roundtrip_and_invalidation(home: Path) -> None:
    p = _model(home / "m.gguf")
    r1 = scan_cache.scan_path(p)
    assert r1.verdict == CLEAN
    # second call is served from cache even if the file were unreadable: prove it by mtime match
    r2 = scan_cache.scan_path(p)
    assert r2.verdict == CLEAN and r2.sha256 == r1.sha256
    entry = scan_cache._load_cache()[str(p.resolve())]
    assert entry["result"]["verdict"] == "CLEAN"
    # touch the file -> cache miss -> rescan
    import os
    os.utime(p, (0, 0))
    assert scan_cache.cached_result(p) is None
    assert scan_cache.scan_path(p).verdict == CLEAN


def test_force_bypasses_cache(home: Path) -> None:
    p = _model(home / "m.gguf", overlay=b"MZ" + b"\x90" * 64)
    r = scan_cache.scan_path(p)
    assert r.verdict == MALICIOUS
    assert scan_cache.scan_path(p, force=True).verdict == MALICIOUS
    assert scan_cache.cached_result(p) is not None


def test_scan_for_use_disabled(home: Path) -> None:
    (home / ".clyde" / "config.json").write_text(json.dumps({"security": {"model_scan": {"enabled": False}}}))
    p = _model(home / "m.gguf", overlay=b"MZ" + b"\x00" * 64)
    assert scan_cache.scan_for_use(p) is None


def test_scan_local_models_uses_extra_dirs(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_MODELS", str(home / "no-ollama"))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    extra = home / "extra"
    _model(extra / "one.gguf")
    (home / ".clyde" / "config.json").write_text(
        json.dumps({"security": {"model_scan": {"extra_dirs": [str(extra)]}}}))
    seen: list[str] = []
    out = scan_cache.scan_local_models(progress=seen.append)
    assert [m.label for m, _ in out] == ["one.gguf"]
    assert seen == ["one.gguf"]
    assert out[0][1].verdict == CLEAN
    assert model_scan.ModelScanResult.from_dict(out[0][1].to_dict()).verdict == CLEAN
