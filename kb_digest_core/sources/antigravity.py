"""Read-only Antigravity session adapter (~/.gemini/antigravity/brain/<conv-id>/.system_generated/logs/transcript*.jsonl)."""
from __future__ import annotations

import os
import re
from pathlib import Path

from ..common import Deferred, Stamp, identifier, open_read, time_value
from .base import (
    Evidence,
    Header,
    MAX_LINE_BYTES,
    Snapshot,
    Turn,
    iter_jsonl_records,
    parse_json_line,
    valid_when,
)

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>")
_ABS_DIR_RE = re.compile(r"(/(?:Users|home)/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._ -]+){1,4})")
_WIN_ABS_DIR_RE = re.compile(r"([A-Za-z]:[/\\][^\"'\r\n<>|*?\t]+)")


def _strip_user_request_tags(raw: str) -> str:
    m = _USER_REQ_RE.search(raw)
    if m:
        return m.group(1).strip()
    return raw.strip()


def _infer_cwd_from_transcript(path: Path, allowed_cwds: tuple[Path, ...], fallback: Path | None) -> Path | None:
    resolved_allowed = []
    for root in allowed_cwds:
        try:
            resolved_allowed.append(root.expanduser().resolve())
        except OSError:
            pass
    try:
        with open_read(path) as fh:
            for _ in range(30):
                raw = fh.readline(65536)
                if not raw:
                    break
                text = raw.decode("utf-8", "ignore")
                for rx in (_ABS_DIR_RE, _WIN_ABS_DIR_RE):
                    for m in rx.finditer(text):
                        raw_cand = m.group(1).strip().rstrip(".,;:)")
                        if not raw_cand:
                            continue
                        cand = Path(raw_cand)
                        if cand.is_file():
                            cand = cand.parent
                        try:
                            c_res = cand.resolve()
                        except OSError:
                            continue
                        if c_res.is_dir() and any(c_res.is_relative_to(r) for r in resolved_allowed):
                            return c_res
    except (OSError, Deferred):
        pass
    return fallback.expanduser() if fallback else None


def read_antigravity_header(
    path: Path,
    *,
    allowed_cwds: tuple[Path, ...] = (),
    default_cwd: Path | None = None,
) -> Header | None:
    if path.name not in ("transcript.jsonl", "transcript_full.jsonl"):
        return None
    try:
        conv_id = path.parents[2].name
    except IndexError:
        return None
    full_sibling = path.with_name("transcript_full.jsonl")
    if path.name == "transcript.jsonl" and full_sibling.is_file() and not full_sibling.is_symlink():
        path = full_sibling

    with open_read(path) as fh:
        stamp = Stamp.from_stat(os.fstat(fh.fileno()))
        raw = fh.readline(MAX_LINE_BYTES + 1)
    if not raw or not stamp.matches(path):
        raise Deferred("source-changed")
    first = parse_json_line(raw)
    interactive = first.get("source") == "USER_EXPLICIT" and first.get("type") == "USER_INPUT"
    if not interactive:
        return Header(
            path=path,
            stamp=stamp,
            harness="antigravity",
            id=identifier(conv_id),
            cwd=default_cwd.expanduser() if default_cwd else Path("/"),
            interactive=False,
            fork=False,
        )
    inferred = _infer_cwd_from_transcript(path, allowed_cwds, default_cwd)
    if inferred is None:
        raise Deferred("cwd-not-allowed")
    return Header(
        path=path,
        stamp=stamp,
        harness="antigravity",
        id=identifier(conv_id),
        cwd=inferred,
        interactive=True,
        fork=False,
    )


def load_antigravity_snapshot(header: Header) -> Snapshot:
    turns: list[Turn] = []
    cur_turn_id: str | None = None
    cur_ev: list[Evidence] = []
    cur_has_assistant = False
    cur_fin = 0.0
    activity = 0.0
    last_step: str | None = None

    def flush():
        nonlocal cur_turn_id, cur_ev, cur_has_assistant, cur_fin
        if cur_turn_id and cur_ev and cur_has_assistant:
            turns.append(Turn(id=cur_turn_id, evidence=tuple(cur_ev), finished=cur_fin))
        cur_turn_id = None
        cur_ev = []
        cur_has_assistant = False
        cur_fin = 0.0

    for row in iter_jsonl_records(header):
        src = row.get("source")
        rtype = row.get("type")
        step = row.get("step_index")
        ts = time_value(row.get("created_at"))
        if ts:
            activity = max(activity, ts)
        step_id = f"ag-s{step}" if step is not None else f"ag-{len(turns)}"
        last_step = step_id

        if src == "USER_EXPLICIT" and rtype == "USER_INPUT":
            txt = _strip_user_request_tags(str(row.get("content") or ""))
            if not txt:
                continue
            flush()
            cur_turn_id = step_id
            cur_fin = ts
            cur_ev.append(Evidence.make(f"agy:{step_id}:user", "user", txt, valid_when(row.get("created_at"))))
        elif src == "MODEL" and rtype == "PLANNER_RESPONSE" and cur_turn_id:
            status = row.get("status")
            if status is not None and status != "DONE":
                continue
            txt = str(row.get("content") or "").strip()
            if txt:
                cur_has_assistant = True
                cur_ev.append(Evidence.make(f"agy:{step_id}:assistant", "assistant", txt, valid_when(row.get("created_at"))))
            if ts:
                cur_fin = max(cur_fin, ts)

    flush()
    return Snapshot(header=header, turns=tuple(turns), activity=activity or header.stamp.modified, boundary=last_step)
