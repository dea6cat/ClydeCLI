"""Pre-use gate: before a local model ref (ollama:, omlx:, lmstudio:, ...) is used, scan its file and
block or warn. Cloud refs have no local file and pass through. All output is returned as lines for the
caller to print; nothing here prints or raises.
"""
from __future__ import annotations

from pathlib import Path

from . import model_discovery, scan_cache
from .model_scan import ERROR, MALICIOUS, SUSPICIOUS

LOCAL_PROVIDERS = {"ollama", "omlx", "lmstudio"}


def find_files(provider_name: str, model_name: str) -> list[Path]:
    """The local files behind a model ref: Ollama by manifest label, anything else by name containment."""
    if provider_name not in LOCAL_PROVIDERS or not model_name:
        return []
    extra = [Path(d).expanduser() for d in scan_cache.settings()["extra_dirs"] if isinstance(d, str)]
    models = model_discovery.find_local_models(extra_dirs=extra)
    name = model_name.strip().lower()
    hits: list[Path] = []
    for m in models:
        label = m.label.lower()
        if provider_name == "ollama":
            alt = name.replace(":", "/")   # manifest labels use / where refs use : (library/qwen3/latest vs qwen3:latest)
            if label == name or label.endswith("/" + name) or label.endswith("/" + alt):
                hits.append(m.path)
        elif name in label:
            hits.append(m.path)
    return hits


def check_ref(provider_name: str, model_name: str) -> tuple[bool, list[str]]:
    """(allowed, lines) for using `provider_name:model_name`. Scans are cached, so this is cheap after
    the first run. MALICIOUS is blocked unless security.model_scan.block is false; anything flagged is
    reported when security.model_scan.warn is on."""
    s = scan_cache.settings()
    if not s["enabled"]:
        return True, []
    paths = find_files(provider_name, model_name)
    if not paths:
        return True, []
    lines: list[str] = []
    worst = None
    for path in paths:
        r = scan_cache.scan_for_use(path)
        if r is None:
            continue
        if r.verdict not in (MALICIOUS, SUSPICIOUS, ERROR):
            continue
        worst = r.verdict if worst is None or (r.verdict == MALICIOUS) else worst
        lines.append(f"{r.verdict} · {path}" + (f" · sha256 {r.sha256[:16]}…" if r.sha256 else ""))
        for f in r.findings:
            lines.append(f"    [{f.severity}] {f.rule_id}: {f.message}")
        if r.error:
            lines.append(f"    scan error: {r.error}")
    if not lines:
        return True, []
    if worst == MALICIOUS and s["block"]:
        return False, ["[red]Blocked: this model file failed the malware scan (security.model_scan.block is on).[/red]"] + lines
    if s["warn"]:
        return True, ["[yellow]Warning: model file flagged by the scan (see /models scan):[/yellow]"] + lines
    return True, []
