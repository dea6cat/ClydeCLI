"""Tests for model_gate: ref-to-file matching and block/warn decisions, all on fake stores in tmp."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.security import model_gate
from tests.security.test_scan_cache import _model


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "ollama"))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    (tmp_path / ".clyde").mkdir()
    return tmp_path


def _ollama_model(root: Path, label: str, overlay: bytes = b"") -> Path:
    digest = "sha256:" + "ab" * 32
    blob = _model(root / "blobs" / digest.replace(":", "-"), overlay=overlay)
    manifest = root / "manifests" / "registry.ollama.ai" / label.replace(":", "/")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"layers": [{"digest": digest}]}))
    return blob


def test_ollama_ref_matches_manifest_label(home: Path) -> None:
    _ollama_model(Path(home / "ollama"), "library/qwen3/latest")
    assert len(model_gate.find_files("ollama", "qwen3:latest")) == 1
    assert model_gate.find_files("ollama", "other:latest") == []
    assert model_gate.find_files("openai", "qwen3:latest") == []   # cloud refs never match


def test_malicious_model_is_blocked(home: Path) -> None:
    _ollama_model(Path(home / "ollama"), "library/evil:latest", overlay=b"MZ" + b"\x90" * 64)
    allowed, lines = model_gate.check_ref("ollama", "evil:latest")
    assert allowed is False
    assert any("GM_EOF_OVERLAY" in line for line in lines)


def test_block_disabled_warns_but_allows(home: Path) -> None:
    _ollama_model(Path(home / "ollama"), "library/evil:latest", overlay=b"MZ" + b"\x90" * 64)
    (home / ".clyde" / "config.json").write_text(json.dumps({"security": {"model_scan": {"block": False}}}))
    allowed, lines = model_gate.check_ref("ollama", "evil:latest")
    assert allowed is True and any("GM_EOF_OVERLAY" in line for line in lines)


def test_clean_model_passes_silently(home: Path) -> None:
    _ollama_model(Path(home / "ollama"), "library/qwen3:latest")
    assert model_gate.check_ref("ollama", "qwen3:latest") == (True, [])


def test_name_containment_for_other_local_providers(home: Path) -> None:
    extra = home / "extra"
    _model(extra / "K2-Horizon-7B-Q4_K_M.gguf", overlay=b"MZ" + b"\x00" * 64)
    (home / ".clyde" / "config.json").write_text(
        json.dumps({"security": {"model_scan": {"extra_dirs": [str(extra)]}}}))
    allowed, lines = model_gate.check_ref("omlx", "K2-Horizon-7B-Q4_K_M")
    assert allowed is False and any("GM_EOF_OVERLAY" in line for line in lines)
