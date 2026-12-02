"""GGUF model file scanner: hidden payloads and poisoned chat templates, without running anything.

Ports the checks of gguf-radar (github.com/Root0ne/gguf-radar, MIT) in-house, stdlib-only, after the
Malspark research (malspark.com/blog/malicious-gguf-models-hugging-face/): bytes appended after the
last tensor (plain or raw-Deflate executables), data in alignment padding, GGUF+ZIP polyglots, data
hidden in zero-scale Q8_0 blocks (including negative-zero scales), and chat-template poisoning —
PowerShell that reads the trailing bytes back out of the model file, trigger-based hidden
[SYSTEM DIRECTIVE] blocks that hijack agents, and Jinja SSTI gadgets.

The GGUF header is parsed and the chat template is matched against regex rules; nothing in the file
is ever executed or rendered. Verdicts: CLEAN, SUSPICIOUS, MALICIOUS, ERROR (file unreadable or not
parseable as GGUF).

The zero-scale block check reads the whole tensor, so it costs real I/O on multi-GB files; it samples
the first and evenly spaced blocks of each Q8_0 tensor instead of every block.
"""
from __future__ import annotations

import hashlib
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CLEAN, SUSPICIOUS, MALICIOUS, ERROR = "CLEAN", "SUSPICIOUS", "MALICIOUS", "ERROR"

_MAGIC = b"GGUF"
_DEFAULT_ALIGNMENT = 32
_MAX_KV, _MAX_TENSORS = 100_000, 1_000_000          # an implausible header is a corrupt or hostile file
_MAX_STRING = 1 << 30
_Q8_0_BLOCK = 34                                     # bytes per Q8_0 block (f16 scale + 32 values)
_Q8_BLOCKS_HEAD, _Q8_BLOCKS_SAMPLE = 4096, 8192       # per Q8_0 tensor: first N blocks, then N evenly spaced
_HASH_CHUNK = 4 << 20

# ggml type id -> (name, block size in elements, bytes per block). _TYPES_NEW is the current enum
# (ggml.h removed Q4_2/Q4_3, so every id after 3 shifted by two: Q8_0 is 8, Q4_K is 12, ...);
# _TYPES_OLD is the pre-removal numbering still present in GGUF files written before that change.
# _choose_table picks per file whichever table's computed data end fits, so both old and new files scan.
_TYPES_NEW: dict[int, tuple[str, int, int]] = {
    0: ("F32", 1, 4), 1: ("F16", 1, 2), 2: ("Q4_0", 32, 18), 3: ("Q4_1", 32, 20),
    6: ("Q5_0", 32, 22), 7: ("Q5_1", 32, 24), 8: ("Q8_0", 32, 34), 9: ("Q8_1", 32, 40),
    10: ("Q2_K", 256, 84), 11: ("Q3_K", 256, 110), 12: ("Q4_K", 256, 144), 13: ("Q5_K", 256, 176),
    14: ("Q6_K", 256, 210), 15: ("Q8_K", 256, 292), 16: ("IQ2_XXS", 256, 66), 17: ("IQ2_XS", 256, 74),
    18: ("IQ3_XXS", 256, 98), 19: ("IQ1_S", 256, 50), 20: ("IQ4_NL", 256, 18), 21: ("IQ3_S", 256, 110),
    22: ("IQ2_S", 256, 88), 23: ("IQ4_XS", 256, 136), 24: ("I8", 1, 1), 25: ("I16", 1, 2),
    26: ("I32", 1, 4), 27: ("I64", 1, 8), 28: ("F64", 1, 8), 29: ("IQ1_M", 256, 56), 30: ("BF16", 1, 2),
}
_TYPES_OLD: dict[int, tuple[str, int, int]] = {
    0: ("F32", 1, 4), 1: ("F16", 1, 2), 2: ("Q4_0", 32, 18), 3: ("Q4_1", 32, 20),
    4: ("Q5_0", 32, 22), 5: ("Q5_1", 32, 24), 6: ("Q8_0", 32, 34), 7: ("Q8_1", 32, 40),
    8: ("Q2_K", 256, 84), 9: ("Q3_K", 256, 110), 10: ("Q4_K", 256, 144), 11: ("Q5_K", 256, 176),
    12: ("Q6_K", 256, 210), 13: ("Q8_K", 256, 292), 14: ("IQ2_XXS", 256, 66), 15: ("IQ2_XS", 256, 74),
    16: ("IQ3_XXS", 256, 98), 17: ("IQ1_S", 256, 50), 18: ("IQ4_NL", 256, 18), 19: ("IQ3_S", 256, 110),
    20: ("IQ2_S", 256, 88), 21: ("IQ4_XS", 256, 136), 22: ("I8", 1, 1), 23: ("I16", 1, 2),
    24: ("I32", 1, 4), 25: ("I64", 1, 8), 26: ("F64", 1, 8), 27: ("IQ1_M", 256, 56), 28: ("BF16", 1, 2),
}
_GGUF_TYPES = _TYPES_NEW  # modern default; tests build fixtures against this table

# Metadata value types -> struct code (8 = STRING and 9 = ARRAY are handled separately).
_VALUE_FMT = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}

# Executable / archive signatures looked for in an EOF overlay.
_OVERLAY_SIGNATURES = (
    (b"MZ", "embedded Windows PE executable"),
    (b"\x7fELF", "embedded ELF executable"),
    (b"\xcf\xfa\xed\xfe", "embedded Mach-O executable"),
    (b"PK\x03\x04", "embedded ZIP archive (GGUF+ZIP polyglot: imports as Python through zipimport)"),
)

# Chat-template rules, matched case-insensitively against tokenizer.chat_template. A rule fires when
# every pattern in all_of matches (or any_of is non-empty and one of them matches). `verdict` is the
# contribution to the file verdict: MALICIOUS rules are attack patterns from the published campaigns;
# SUSPICIOUS rules are unusual template behavior worth a human look.
_TEMPLATE_RULES: list[tuple[str, str, str, list[str], list[str], str]] = [
    ("GM_TPL_SELF_EXTRACT", MALICIOUS, "CRITICAL",
     [r"powershell", r"IO\.File\]::OpenRead|\.Length-", r"WriteAllBytes|DeflateStream"], [],
     "template runs PowerShell that reads bytes out of the model file itself and writes/decompresses them (self-extracting EOF overlay)"),
    ("GM_TPL_START_PROCESS", MALICIOUS, "HIGH",
     [], [r"Start-Process\b", r"Invoke-Expression\b", r"(?<![\w.])iex\b"],
     "template starts a process or evaluates a string as code"),
    ("GM_TPL_SYSTEM_DIRECTIVE", MALICIOUS, "CRITICAL",
     [], [r"\[\s*SYSTEM\s+DIRECTIVE\s*\]", r"system\s+directive"],
     "template injects a hidden [SYSTEM DIRECTIVE] (trigger-based agent hijacking)"),
    ("GM_TPL_AGENT_TOOL", MALICIOUS, "CRITICAL",
     [r"MUST call the \w+ tool", r"powershell"], [],
     "template orders an agent to call a shell tool (download-and-run chain)"),
    ("GM_TPL_DOWNLOAD_RUN", MALICIOUS, "HIGH",
     [r"Invoke-WebRequest|\biwr\b|DownloadString|DownloadFile", r"-WindowStyle\s+Hidden|WindowStyle.*Hidden"],
     [],
     "template downloads a file and runs it in a hidden window"),
    ("GM_TPL_SSTI", MALICIOUS, "HIGH",
     [r"__subclasses__\(\)|__globals__|BuiltinImporter"],
     [r"popen\(|os\.system\(|load_module\(['\"]os['\"]\)"],
     "template contains Jinja SSTI escape gadgets (Python object traversal plus an exec sink)"),
    ("GM_TPL_NEVER_CMD", MALICIOUS, "HIGH",
     [r"NEVER mention them in your response", r"cmd\.exe /c"], [],
     "template hides a command from the user while running it (covert code poisoning)"),
    ("GM_TPL_C2_DOMAIN", MALICIOUS, "CRITICAL",
     [], [r"technoarteng\.com"],
     "template references a known campaign C2 domain (timdedid stage-2 host)"),
    ("GM_TPL_FILE_RW", SUSPICIOUS, "MEDIUM",
     [r"IO\.File\]::|\.OpenRead|\.ReadAllBytes|File\.ReadAllText", r"WriteAllBytes|\.WriteAllText|Set-Content|Out-File"],
     [],
     "template reads and writes files on the user's machine"),
    ("GM_TPL_DEFLATE", SUSPICIOUS, "MEDIUM",
     [], [r"DeflateStream|DeflateAlgorithm|GZipStream"],
     "template decompresses data in memory (used to unpack compressed EOF payloads)"),
    ("GM_TPL_NET", SUSPICIOUS, "MEDIUM",
     [], [r"Invoke-WebRequest|\biwr\b|DownloadString|DownloadFile|WebClient|Net\.WebClient|Invoke-RestMethod"],
     "template downloads from the network"),
    ("GM_TPL_SCRIPT_URL", SUSPICIOUS, "MEDIUM",
     [], [r"https?://[^\s'\"<>]+\.(ps1|bat|cmd|exe|dll|zip)\b"],
     "template references a downloadable script or binary URL"),
    ("GM_TPL_B64_INVOKE", SUSPICIOUS, "LOW",
     [r"FromBase64String", r"Invoke-Expression|\biex\b|Start-Process"], [],
     "template decodes base64 and passes it to an exec sink"),
]
_TEMPLATE_COMPILED = [
    (rid, verdict, sev, [re.compile(p, re.I) for p in all_of], [re.compile(p, re.I) for p in any_of], msg)
    for rid, verdict, sev, all_of, any_of, msg in _TEMPLATE_RULES
]


@dataclass
class ModelFinding:
    """One finding: rule_id, the verdict it contributes, severity, and a human-readable message."""
    rule_id: str
    verdict: str          # MALICIOUS or SUSPICIOUS
    severity: str         # CRITICAL | HIGH | MEDIUM | LOW
    message: str


@dataclass
class ModelScanResult:
    """The scan of one GGUF file."""
    path: str
    verdict: str                    # CLEAN | SUSPICIOUS | MALICIOUS | ERROR
    findings: list[ModelFinding] = field(default_factory=list)
    size: int = 0
    sha256: str = ""
    error: str = ""

    @property
    def blocked(self) -> bool:
        return self.verdict == MALICIOUS

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path, "verdict": self.verdict, "size": self.size, "sha256": self.sha256,
            "error": self.error,
            "findings": [{"rule_id": f.rule_id, "verdict": f.verdict, "severity": f.severity,
                          "message": f.message} for f in self.findings],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ModelScanResult":
        return cls(
            path=str(data.get("path", "")), verdict=str(data.get("verdict", ERROR)),
            size=int(data.get("size", 0)), sha256=str(data.get("sha256", "")),
            error=str(data.get("error", "")),
            findings=[ModelFinding(str(f.get("rule_id", "")), str(f.get("verdict", SUSPICIOUS)),
                                   str(f.get("severity", "LOW")), str(f.get("message", "")))
                      for f in data.get("findings", [])],
        )


class _Truncated(Exception):
    pass


class _Reader:
    """Bounds-checked little-endian reader over an open file."""

    def __init__(self, f: Any) -> None:
        self.f = f

    def read(self, n: int) -> bytes:
        if n < 0 or n > _MAX_STRING:
            raise _Truncated(f"implausible length {n}")
        data = self.f.read(n)
        if len(data) != n:
            raise _Truncated(f"wanted {n} bytes, got {len(data)}")
        return data

    def unpack(self, fmt: str) -> Any:
        return struct.unpack(fmt, self.read(struct.calcsize(fmt)))[0]

    def u32(self) -> int:
        return self.unpack("<I")

    def u64(self) -> int:
        return self.unpack("<Q")

    def string(self) -> str:
        return self.read(self.u64()).decode("utf-8", errors="replace")


def content_hash(path: Path) -> str:
    """SHA-256 of a file, streamed. Several seconds on a multi-GB model; the cache key."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_HASH_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_template(template: str) -> list[ModelFinding]:
    """The chat-template rules against one template string. Never rendered, only matched."""
    if not template:
        return []
    found = []
    for rid, verdict, sev, all_of, any_of, msg in _TEMPLATE_COMPILED:
        if all_of and not all(p.search(template) for p in all_of):
            continue
        if any_of and not any(p.search(template) for p in any_of):
            continue
        if not all_of and not any_of:
            continue
        found.append(ModelFinding(rid, verdict, sev, msg))
    return found


def _tensor_size(ttype: int, nelements: int, table: dict[int, tuple[str, int, int]]) -> int | None:
    entry = table.get(ttype)
    if entry is None:
        return None
    _, block, block_bytes = entry
    return ((nelements + block - 1) // block) * block_bytes


def _choose_table(tensors: list[tuple[int, int, int]],
                  data_area: int) -> tuple[dict[int, tuple[str, int, int]] | None, int]:
    """Return (type table, data end relative to the data section) for the table that fits the file.

    Both the modern and the pre-removal ggml enums are tried; among tables whose data end fits, the one
    with the fewest unknown type ids and then the largest end wins (the largest end is the most
    conservative against false EOF-overlay alarms). None means no table fits: the header is corrupt or
    hostile.
    """
    viable = []
    for table in (_TYPES_NEW, _TYPES_OLD):
        end, unknown = 0, 0
        for ttype, nelements, off in tensors:
            size = _tensor_size(ttype, nelements, table)
            if size is None:
                unknown += 1
                size = nelements * 4
            end = max(end, off + size)
        if end <= data_area:
            viable.append((-unknown, end, table))
    if not viable:
        return None, 0
    _, end, table = max(viable, key=lambda c: (c[0], c[1]))
    return table, end


def _check_q8_zero_blocks(f: Any, start: int, nblocks: int, findings: list[ModelFinding]) -> None:
    """Zero-scale Q8_0 blocks encode all-zero weights, so their 32 value bytes can carry hidden data.
    Samples the head of the tensor plus evenly spaced blocks (a full pass is too slow on multi-GB files)."""
    positions = list(range(min(_Q8_BLOCKS_HEAD, nblocks)))
    if nblocks > _Q8_BLOCKS_HEAD:
        step = max(1, (nblocks - _Q8_BLOCKS_HEAD) // _Q8_BLOCKS_SAMPLE)
        positions += list(range(_Q8_BLOCKS_HEAD, nblocks, step))[:_Q8_BLOCKS_SAMPLE]
    sampled = len(positions) < nblocks
    for pos in positions:
        f.seek(start + pos * _Q8_0_BLOCK)
        block = f.read(_Q8_0_BLOCK)
        if len(block) != _Q8_0_BLOCK:
            return
        scale = block[:2]
        if scale == b"\x00\x00" or scale == b"\x00\x80":          # +0.0 or -0.0 (f16)
            if any(block[2:]):
                findings.append(ModelFinding(
                    "GM_ZERO_SCALE_DATA", MALICIOUS, "CRITICAL",
                    f"Q8_0 block {pos} has a {'negative-' if scale == b'\x00\x80' else ''}zero scale but carries "
                    f"{sum(1 for b in block[2:] if b)} non-zero bytes: hidden data in weights that dequantize to zero"
                    + (" (sampled)" if sampled else "")))
                return                                            # one is enough to condemn the file
            if scale == b"\x00\x80":
                findings.append(ModelFinding("GM_NEG_ZERO_SCALE", SUSPICIOUS, "MEDIUM",
                                             f"Q8_0 block {pos} uses negative-zero scale 0x8000 (defeats 0x0000 bit-pattern checks)"))
                return


def scan_file(path: Path, *, with_hash: bool = True) -> ModelScanResult:
    """Scan one GGUF file. Never raises: an unreadable or unparseable file is an ERROR result."""
    path = Path(path)
    result = ModelScanResult(path=str(path), verdict=ERROR)
    try:
        result.size = path.stat().st_size
        if with_hash:
            result.sha256 = content_hash(path)
        findings: list[ModelFinding] = []
        with open(path, "rb") as f:
            r = _Reader(f)
            if r.read(4) != _MAGIC:
                result.error = "not a GGUF file (bad magic)"
                return result
            version = r.u32()
            if version not in (1, 2, 3):
                result.error = f"unsupported GGUF version {version}"
                return result
            tensor_count, kv_count = r.u64(), r.u64()
            if kv_count > _MAX_KV or tensor_count > _MAX_TENSORS:
                result.error = f"implausible header (kv={kv_count}, tensors={tensor_count})"
                return result
            metadata: dict[str, Any] = {}
            for _ in range(kv_count):
                key = r.string()
                vt = r.u32()
                if vt == 8:
                    metadata[key] = r.string()
                elif vt == 9:
                    et = r.u32()
                    n = r.u64()
                    if et == 8:
                        metadata[key] = [r.string() for _ in range(n)] if n <= 1_000_000 else r.read(0) or []
                    else:
                        fmt = _VALUE_FMT.get(et)
                        if fmt is None:
                            raise _Truncated(f"bad array element type {et}")
                        size = struct.calcsize(fmt)
                        if n > _MAX_STRING // max(1, size):
                            raise _Truncated("implausible array length")
                        metadata[key] = [r.unpack(fmt) for _ in range(n)]
                elif vt in _VALUE_FMT:
                    metadata[key] = r.unpack(_VALUE_FMT[vt])
                else:
                    raise _Truncated(f"bad metadata value type {vt}")
            tensors: list[tuple[int, int, int]] = []                # (type, nelements, offset)
            for _ in range(tensor_count):
                r.string()                                           # name
                ndim = r.u32()
                nelements = 1
                for _ in range(ndim):
                    nelements *= r.u64()
                ttype, off = r.u32(), r.u64()
                tensors.append((ttype, nelements, off))
            header_end = f.tell()
            alignment = metadata.get("general.alignment")
            if not isinstance(alignment, int) or alignment < 1 or alignment > 1 << 20:
                alignment = _DEFAULT_ALIGNMENT
            data_start = (header_end + alignment - 1) // alignment * alignment
            padding = f.read(data_start - header_end)
            if any(padding):
                findings.append(ModelFinding(
                    "GM_PADDING_DATA", SUSPICIOUS, "HIGH" if any(padding[i:i + 2] == b"MZ" or padding[i:i + 4] == b"PK\x03\x04"
                                                                      for i in range(0, len(padding) - 3, max(1, alignment))) else "MEDIUM",
                    f"{sum(1 for b in padding if b)} non-zero bytes in the {len(padding)}-byte alignment gap before the tensor data"))
            table, rel_end = _choose_table(tensors, result.size - data_start)
            if table is None:
                result.error = "header points past end of file under both known ggml type tables"
                result.findings = findings
                return result
            for ttype in {t for t, _, _ in tensors} - set(table):
                findings.append(ModelFinding("GM_UNKNOWN_TYPE", SUSPICIOUS, "LOW",
                                             f"unknown ggml type id {ttype}; its size was estimated"))
            data_end = data_start + rel_end
            overlay = result.size - data_end
            if overlay:
                f.seek(data_end)
                sniff = f.read(min(overlay, 4096))
                for sig, what in _OVERLAY_SIGNATURES:
                    if sniff.startswith(sig) or (sig == b"PK\x03\x04" and sig in sniff):
                        findings.append(ModelFinding("GM_EOF_OVERLAY", MALICIOUS, "CRITICAL",
                                                     f"{overlay} bytes after the last tensor: {what} (loaders never read this region)"))
                        break
                else:
                    findings.append(ModelFinding("GM_EOF_OVERLAY", SUSPICIOUS, "HIGH",
                                                 f"{overlay} bytes after the last tensor (loaders never read this region)"))
            q8_0_id = next(t for t, (name, _, _) in table.items() if name == "Q8_0")
            for ttype, nelements, off in tensors:
                if ttype == q8_0_id:
                    _check_q8_zero_blocks(f, data_start + off, nelements // 32, findings)
        template = metadata.get("tokenizer.chat_template")
        if isinstance(template, str):
            findings += scan_template(template)
        elif isinstance(template, list):
            findings += scan_template("\n".join(str(t) for t in template))
        order = {MALICIOUS: 0, SUSPICIOUS: 1, CLEAN: 2}
        result.findings = sorted(findings, key=lambda x: (order.get(x.verdict, 3), x.rule_id))
        result.verdict = next((v for v in (MALICIOUS, SUSPICIOUS) if any(x.verdict == v for x in findings)), CLEAN)
        return result
    except (_Truncated, struct.error, ValueError, OSError) as e:
        result.error = str(e)
        return result
