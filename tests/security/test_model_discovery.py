"""Tests for model_discovery: fake store layouts in tmp dirs, never the real home."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from src.security import model_discovery as md


def _blob(path: Path, size: int = 2 << 20) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + b"\x00" * (size - 4))
    return path


def test_ollama_manifest_names_blob(tmp_path: Path) -> None:
    root = tmp_path / "ollama"
    digest = "sha256:" + "ab" * 32
    _blob(root / "blobs" / digest.replace(":", "-"))
    manifest = root / "manifests" / "registry.ollama.ai" / "library" / "qwen3" / "latest"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"layers": [{"digest": digest, "mediaType": "application/vnd.ollama.image.model"}]}))
    models = md.ollama_models(root)
    assert len(models) == 1
    assert models[0].source == "ollama"
    assert models[0].label == "library/qwen3/latest"
    assert models[0].path.name == digest.replace(":", "-")


def test_ollama_orphan_blob_is_listed(tmp_path: Path) -> None:
    root = tmp_path / "ollama"
    _blob(root / "blobs" / ("sha256-" + "cd" * 32))
    models = md.ollama_models(root)
    assert len(models) == 1 and "unreferenced" in models[0].label


def test_ollama_tiny_and_broken_are_skipped(tmp_path: Path) -> None:
    root = tmp_path / "ollama"
    _blob(root / "blobs" / ("sha256-" + "ef" * 32), size=100)          # too small
    (root / "manifests").mkdir(parents=True)
    (root / "manifests" / "x").write_text("not json")                    # unreadable manifest
    assert md.ollama_models(root) == []


def test_store_and_hf(tmp_path: Path) -> None:
    lm = tmp_path / "lmstudio"
    _blob(lm / "publisher" / "model" / "m-Q4_K_M.gguf")
    (lm / "small.gguf").write_bytes(b"GGUF" + b"\x00" * 10)              # below the size floor
    hub = tmp_path / "hub"
    _blob(hub / "models--mlx-community--Qwen3-8B-4bit" / "snapshots" / "abc123" / "qwen3-8b-4bit.gguf")
    models = md._store_models("lmstudio", [lm]) + md.huggingface_models(hub)
    assert [m.label for m in models] == [
        "publisher/model/m-Q4_K_M.gguf",
        "mlx-community/Qwen3-8B-4bit/snapshots/abc123/qwen3-8b-4bit.gguf",
    ]
    assert models[0].source == "lmstudio" and models[1].source == "huggingface"


def test_omlx_dirs_from_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / ".omlx").mkdir()
    (tmp_path / ".omlx" / "settings.json").write_text(json.dumps({"model": {"model_dirs": ["/custom/models"]}}))
    assert md.omlx_dirs() == [Path("/custom/models"), tmp_path / ".omlx" / "gguf"]
    (tmp_path / ".omlx" / "settings.json").write_text("broken")
    assert md.omlx_dirs() == [tmp_path / ".omlx" / "models", tmp_path / ".omlx" / "gguf"]


def test_find_local_models_dedupes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "ollama"))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    digest = "sha256:" + "ab" * 32
    _blob(Path(os.environ["OLLAMA_MODELS"]) / "blobs" / digest.replace(":", "-"))
    manifest = Path(os.environ["OLLAMA_MODELS"]) / "manifests" / "registry.ollama.ai" / "library" / "m" / "latest"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"layers": [{"digest": digest}]}))
    extra = tmp_path / "extra"
    _blob(extra / "one.gguf")
    models = md.find_local_models(extra_dirs=[extra])
    paths = [m.path for m in models]
    assert len(paths) == len({p.resolve() for p in paths}) == 2
    assert {m.source for m in models} == {"ollama", "extra"}
