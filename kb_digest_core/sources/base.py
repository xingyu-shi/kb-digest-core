"""Normalized cross-agent session snapshot model and bounded JSONL reader."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from ..common import Deferred, Stamp, clip, digest, encode, open_read, redact, time_value

MAX_FILE_BYTES = 96 * 1024 * 1024
MAX_LINE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Header:
    path: Path
    stamp: Stamp
    harness: str
    id: str
    cwd: Path
    interactive: bool
    fork: bool = False

    @property
    def key(self) -> str:
        return f"{self.harness}:{self.id}"


@dataclass(frozen=True)
class Evidence:
    id: str
    kind: str  # "user" | "assistant" | "commentary" | "tool"
    text: str
    source: str
    time: str | float | None
    content_hash: str

    @classmethod
    def make(cls, source: str, kind: str, text: str, at) -> Evidence:
        safe = redact(text).strip()
        limit = {"user": 5_000, "assistant": 6_000, "commentary": 1_200, "tool": 1_200}.get(kind, 2_000)
        return cls(
            id="e-" + digest(source.encode())[:20],
            kind=kind,
            text=clip(safe, limit),
            source=source,
            time=at,
            content_hash=digest(safe.encode()),
        )


@dataclass(frozen=True)
class Turn:
    id: str
    evidence: tuple[Evidence, ...]
    finished: float


@dataclass(frozen=True)
class Snapshot:
    header: Header
    turns: tuple[Turn, ...]
    activity: float
    boundary: str | None = None

    def prefixes(self) -> list[str]:
        """Cryptographic prefix hash chain enabling exact incremental cursor validation & rebase detection."""
        result = [digest(b"")]
        for turn in self.turns:
            result.append(
                digest(encode([result[-1], turn.id, [(e.id, e.kind, e.content_hash) for e in turn.evidence]]))
            )
        return result


def parse_json_line(raw: bytes) -> dict:
    if len(raw) > MAX_LINE_BYTES:
        raise Deferred("source-line-too-large")
    if not raw or not raw.endswith(b"\n"):
        raise Deferred("incomplete-jsonl-line")
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise Deferred("invalid-jsonl-record") from None
    if not isinstance(value, dict):
        raise Deferred("invalid-jsonl-record")
    return value


def iter_jsonl_records(header: Header):
    """Stream JSONL records under a strict atomic stamp invariant (re-checks file unchanged at start & EOF)."""
    if header.stamp.size > MAX_FILE_BYTES:
        raise Deferred("session-file-too-large")
    with open_read(header.path) as fh:
        if Stamp.from_stat(os.fstat(fh.fileno())) != header.stamp:
            raise Deferred("source-changed")
        remaining = header.stamp.size
        while remaining > 0:
            raw = fh.readline(min(MAX_LINE_BYTES + 1, remaining))
            if not raw:
                break
            row = parse_json_line(raw)
            remaining -= len(raw)
            yield row
        if Stamp.from_stat(os.fstat(fh.fileno())) != header.stamp or not header.stamp.matches(header.path):
            raise Deferred("source-changed")


def extract_text_blocks(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        omitted = False
        for blk in value:
            if isinstance(blk, str):
                parts.append(blk)
            elif isinstance(blk, dict):
                btype = blk.get("type")
                if btype in ("text", "input_text", "output_text") and isinstance(blk.get("text"), str):
                    parts.append(blk["text"])
                elif btype in ("image", "input_image", "localImage", "audio", "input_audio", "document"):
                    omitted = True
        out = "\n".join(p for p in parts if p)
        if omitted:
            out = (out + "\n[attachment omitted]").strip()
        return out
    if isinstance(value, dict):
        return extract_text_blocks(value.get("body", value.get("content", "")))
    return ""


def valid_when(value):
    return value if time_value(value) else None


def format_turns_for_extraction(
    turns: tuple[Turn, ...] | list[Turn],
    *,
    start_turn_index: int = 1,
    max_bytes: int = 38_000,
    include_tool: bool = False,
) -> str:
    """Format chronological turns cleanly for Stage 0 extraction (preserving exact 1-based turn indices)."""
    parts = []
    for offset, turn in enumerate(turns):
        idx = start_turn_index + offset
        lines = [f"=== Turn {idx} ==="]
        for ev in turn.evidence:
            if ev.kind == "tool" and not include_tool:
                continue
            txt = ev.text.strip()
            if txt:
                lines.append(f"[{ev.kind}] {txt}")
        if len(lines) > 1:
            parts.append("\n".join(lines))
    joined = "\n\n".join(parts)
    if len(joined.encode("utf-8")) > max_bytes:
        joined = clip(joined, max_bytes)
    return joined
