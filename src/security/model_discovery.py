"""Find the GGUF model files already on this machine, so /models scan has something to scan.

Covers the stores ClydeCLI already knows: Ollama blobs (via the manifests, so a file gets its model
name, plus orphan blobs), LM Studio, oMLX model dirs (from ~/.omlx/settings.json), and the Hugging
Face cache. Read-only; anything unreadable is skipped. Stdlib only.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

MIN_MODEL_BYTES = 1 << 20   # anything smaller is not a model worth scanning


@dataclass(frozen=True)
class LocalModel:
    path: Path
    source: str   # "ollama" | "lmstudio" | "omlx" | "huggingface" | "extra"
    label: str    # "library/qwen3:latest" for Ollama; otherwise a path relative to the store root


def ollama_root() -> Path:
    return Path(os.environ.get("OLLAMA_MODELS") or Path.home() / ".ollama" / "models")


def lmstudio_roots() -> list[Path]:
    """All of ~/.lmstudio (models/, but also .internal and the app's own bundled-models) plus the old cache."""
    home = Path.home()
    return [home / ".lmstudio", home / ".cache" / "lm-studio" / "models"]


def omlx_dirs() -> list[Path]:
    """The folders oMLX serves models from: model_dirs in ~/.omlx/settings.json, else ~/.omlx/models,
    plus ~/.omlx/gguf where oMLX puts GGUFs it downloads itself."""
    home = Path.home()
    settings = home / ".omlx" / "settings.json"
    try:
        listed = json.loads(settings.read_text(encoding="utf-8")).get("model", {}).get("model_dirs") or []
    except (OSError, ValueError, AttributeError):
        listed = []
    dirs = [Path(d).expanduser() for d in listed if isinstance(d, str)]
    dirs = dirs or [home / ".omlx" / "models"]
    gguf = home / ".omlx" / "gguf"
    return dirs if gguf in dirs else [*dirs, gguf]


def huggingface_hub() -> Path:
    return Path(os.environ.get("HF_HUB_CACHE") or Path.home() / ".cache" / "huggingface" / "hub")


def _gguf_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    try:
        return [p for p in root.rglob("*.gguf") if p.is_file() and p.stat().st_size >= MIN_MODEL_BYTES]
    except OSError:
        return []


def _rel_label(root: Path, path: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def ollama_models(root: Path | None = None) -> list[LocalModel]:
    """Ollama models by their manifest name, plus any blob no manifest points at any more."""
    root = root or ollama_root()
    blobs, manifests = root / "blobs", root / "manifests"
    found: dict[Path, LocalModel] = {}
    if manifests.is_dir():
        for manifest in sorted(manifests.rglob("*")):
            if not manifest.is_file():
                continue
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                layers = data.get("layers") or []
            except (OSError, ValueError):
                continue
            rel = manifest.relative_to(manifests)
            parts = rel.parts
            label = "/".join(parts[1:]) if len(parts) > 1 and "." in parts[0] else str(rel)   # drop the registry host
            for layer in layers:
                digest = layer.get("digest") if isinstance(layer, dict) else None
                if not isinstance(digest, str) or ":" not in digest:
                    continue
                blob = blobs / digest.replace(":", "-")
                if blob.is_file() and blob.stat().st_size >= MIN_MODEL_BYTES:
                    found[blob.resolve()] = LocalModel(blob, "ollama", label)
    if blobs.is_dir():
        for blob in sorted(blobs.iterdir()):
            if blob.is_file() and blob.stat().st_size >= MIN_MODEL_BYTES:
                found.setdefault(blob.resolve(), LocalModel(blob, "ollama", f"unreferenced blob {blob.name[:19]}"))
    return sorted(found.values(), key=lambda m: m.label)


def _store_models(source: str, roots: list[Path]) -> list[LocalModel]:
    out: list[LocalModel] = []
    seen: set[Path] = set()
    for root in roots:
        for path in _gguf_files(root):
            key = path.resolve()
            if key not in seen:
                seen.add(key)
                out.append(LocalModel(path, source, _rel_label(root, path)))
    return out


def huggingface_models(hub: Path | None = None) -> list[LocalModel]:
    """GGUFs in the HF cache: models--org--name/snapshots/<sha>/file.gguf, labelled org/name/file."""
    hub = hub or huggingface_hub()
    out: list[LocalModel] = []
    if not hub.is_dir():
        return out
    for repo_dir in sorted(hub.glob("models--*")):
        if not repo_dir.is_dir():
            continue
        repo = repo_dir.name[len("models--"):].replace("--", "/")
        for path in _gguf_files(repo_dir):
            out.append(LocalModel(path, "huggingface", f"{repo}/{_rel_label(repo_dir, path)}"))
    return out


def find_local_models(extra_dirs: list[Path] | None = None) -> list[LocalModel]:
    """Every local GGUF we know of, deduped by resolved path, grouped by store."""
    models = ollama_models() + _store_models("lmstudio", lmstudio_roots()) \
        + _store_models("omlx", omlx_dirs()) + huggingface_models() \
        + _store_models("extra", [Path(d).expanduser() for d in (extra_dirs or [])])
    seen: set[Path] = set()
    out: list[LocalModel] = []
    for m in models:
        key = m.path.resolve()
        if key not in seen:
            seen.add(key)
            out.append(m)
    return sorted(out, key=lambda m: (m.source, m.label))
