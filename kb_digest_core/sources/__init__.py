"""Unified multi-agent session discovery (with dual idle/max-age trigger), snapshot loading, and manual ingestion."""
from __future__ import annotations

import time
from collections import Counter
from pathlib import Path

from ..common import Deferred, Stamp, digest, identifier, time_value
from ..config import DigestConfig
from .antigravity import load_antigravity_snapshot, read_antigravity_header
from .base import Evidence, Header, Snapshot, Turn, format_turns_for_extraction
from .claude_code import load_claude_snapshot, read_claude_header
from .codex import load_codex_snapshot, read_codex_header
from .pi import load_pi_snapshot, read_pi_header

__all__ = [
    "Evidence",
    "Header",
    "Snapshot",
    "Turn",
    "discover_sessions",
    "format_turns_for_extraction",
    "load_snapshot",
    "snapshot_from_manual_dict",
]


def _safe_rglob(root: Path, pattern: str) -> list[Path]:
    try:
        if not root.is_dir():
            return []
        return sorted(root.rglob(pattern))
    except OSError:
        return []


def _iter_source_files(cfg: DigestConfig) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    enabled = set(cfg.sources.enabled)
    if "pi" in enabled:
        for p in _safe_rglob(cfg.sources.pi_sessions, "*.jsonl"):
            try:
                if p.is_file() and not p.is_symlink():
                    files.append(("pi", p))
            except OSError:
                continue
    if "codex" in enabled:
        for p in _safe_rglob(cfg.sources.codex_sessions, "*.jsonl"):
            try:
                if p.is_file() and not p.is_symlink():
                    files.append(("codex", p))
            except OSError:
                continue
    if "claude" in enabled:
        for p in _safe_rglob(cfg.sources.claude_sessions, "*.jsonl"):
            try:
                if p.is_file() and not p.is_symlink() and "subagents" not in p.parts:
                    files.append(("claude", p))
            except OSError:
                continue
    if "antigravity" in enabled:
        try:
            brain = cfg.sources.antigravity_brain
            if brain.is_dir():
                sub_ids: set[str] = set()
                for sub_dir in brain.glob("*/.system_generated/subagents"):
                    if sub_dir.is_dir():
                        for child in sub_dir.iterdir():
                            sub_ids.add(child.stem)
                for p in sorted(brain.glob("*/.system_generated/logs/transcript.jsonl")):
                    if p.is_file() and not p.is_symlink() and p.parents[2].name not in sub_ids:
                        files.append(("antigravity", p))
        except OSError:
            pass
    return files


def discover_sessions(
    cfg: DigestConfig,
    *,
    now: float | None = None,
    pending_since_by_key: dict[str, float] | None = None,
    active_out: list[Header] | None = None,
) -> tuple[list[Header], Counter]:
    """Discover all eligible interactive sessions across enabled agents (supporting idle_seconds OR max_age_seconds).

    - Sessions idle for `>= cfg.idle_seconds` are immediately eligible.
    - Active sessions (`modified > now - idle_seconds`) are ALSO eligible if `cfg.max_age_seconds > 0`
      and their earliest pending timestamp `pending_since_by_key[hdr.key]` is `<= now - cfg.max_age_seconds`.
    - Remaining valid active sessions are appended to `active_out` (when provided) so the caller can
      persist `pending_since` for future `max_age_seconds` checks.
    """
    now = now or time.time()
    skipped: Counter = Counter()
    by_key: dict[str, Header] = {}
    active_by_key: dict[str, Header] = {}
    idle_cutoff = now - cfg.idle_seconds
    age_cutoff = (now - cfg.max_age_seconds) if cfg.max_age_seconds > 0 else 0.0
    check_max_age = cfg.max_age_seconds > 0 and (pending_since_by_key is not None or active_out is not None)

    for harness, path in _iter_source_files(cfg):
        try:
            st = Stamp.read(path)
            if cfg.activated_at and st.modified < cfg.activated_at:
                skipped["before-activation"] += 1
                continue
            if not check_max_age and st.modified > idle_cutoff:
                skipped["not-idle-yet"] += 1
                continue
            if harness == "pi":
                hdr = read_pi_header(path)
            elif harness == "codex":
                hdr = read_codex_header(path)
            elif harness == "claude":
                hdr = read_claude_header(path)
            elif harness == "antigravity":
                hdr = read_antigravity_header(
                    path,
                    allowed_cwds=cfg.allowed_cwds,
                    default_cwd=cfg.sources.antigravity_default_cwd,
                )
            else:
                hdr = None
            if hdr is None:
                skipped["unrecognized-format"] += 1
                continue
            if cfg.activated_at and hdr.stamp.modified < cfg.activated_at:
                skipped["before-activation"] += 1
                continue
            if not hdr.interactive:
                skipped["non-interactive-or-subagent"] += 1
                continue
            if not cfg.allows_cwd(hdr.cwd):
                skipped["cwd-not-allowed"] += 1
                continue

            is_idle = hdr.stamp.modified <= idle_cutoff
            ps = float((pending_since_by_key or {}).get(hdr.key) or 0.0)
            is_age_due = bool(age_cutoff > 0.0 and 0.0 < ps <= age_cutoff)
            if not is_idle and not is_age_due:
                skipped["not-idle-yet"] += 1
                if active_out is not None:
                    prev_act = active_by_key.get(hdr.key)
                    if prev_act is None or hdr.stamp.modified > prev_act.stamp.modified:
                        active_by_key[hdr.key] = hdr
                continue

            prev = by_key.get(hdr.key)
            if prev is None or hdr.stamp.modified > prev.stamp.modified:
                if prev is not None:
                    skipped["duplicate-session-key"] += 1
                by_key[hdr.key] = hdr
            else:
                skipped["duplicate-session-key"] += 1
        except Deferred as exc:
            skipped[str(exc)] += 1
        except OSError:
            skipped["io-error"] += 1

    if active_out is not None:
        for k, h in sorted(active_by_key.items()):
            if k not in by_key:
                active_out.append(h)

    heads = sorted(by_key.values(), key=lambda h: (h.stamp.modified, h.key))
    return heads, skipped


def load_snapshot(header: Header) -> Snapshot:
    if header.harness == "pi":
        return load_pi_snapshot(header)
    if header.harness == "codex":
        return load_codex_snapshot(header)
    if header.harness == "claude":
        return load_claude_snapshot(header)
    if header.harness == "antigravity":
        return load_antigravity_snapshot(header)
    raise Deferred(f"unsupported-harness:{header.harness}")


def snapshot_from_manual_dict(doc: dict, *, fallback_cwd: Path | None = None) -> Snapshot:
    """Build a Snapshot from a frozen history input JSON or manual CLI/skill conversation payload."""
    session_key = str(doc.get("session") or f"manual:{digest(str(time.time()).encode())[:12]}")
    if ":" in session_key:
        harness, sid = session_key.split(":", 1)
    else:
        harness, sid = "manual", session_key
    cwd = Path(str(doc.get("cwd") or fallback_cwd or Path.cwd())).expanduser()
    now = time.time()
    turns: list[Turn] = []
    activity = 0.0
    for idx, t in enumerate(doc.get("turns") or [], 1):
        evs: list[Evidence] = []
        if isinstance(t, dict) and isinstance(t.get("evidence"), list):
            for eidx, ev in enumerate(t["evidence"], 1):
                if isinstance(ev, dict) and isinstance(ev.get("text"), str):
                    kind = str(ev.get("kind") or "user")
                    if kind not in ("user", "assistant", "commentary", "tool"):
                        kind = "user"
                    evs.append(Evidence.make(f"man:{idx}:{eidx}:{kind}", kind, ev["text"], ev.get("time")))
            fin = time_value(t.get("finished")) or now
            tid = str(t.get("id") or f"t{idx}")
        elif isinstance(t, dict) and ("user" in t or "assistant" in t):
            if t.get("user"):
                evs.append(Evidence.make(f"man:{idx}:user", "user", str(t["user"]), t.get("time")))
            if t.get("assistant"):
                evs.append(Evidence.make(f"man:{idx}:assistant", "assistant", str(t["assistant"]), t.get("time")))
            fin = time_value(t.get("time")) or now
            tid = str(t.get("id") or f"t{idx}")
        else:
            continue
        if evs:
            activity = max(activity, fin)
            turns.append(Turn(id=tid, evidence=tuple(evs), finished=fin))

    dummy_stamp = Stamp(0, 0, 0, int((activity or now) * 1e9), int((activity or now) * 1e9))
    header = Header(
        path=Path(str(doc.get("source") or "/dev/null")),
        stamp=dummy_stamp,
        harness=harness,
        id=identifier(sid),
        cwd=cwd,
        interactive=True,
    )
    return Snapshot(header=header, turns=tuple(turns), activity=activity or now, boundary=doc.get("boundary"))
