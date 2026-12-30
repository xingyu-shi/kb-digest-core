"""Read-only Codex session adapter (~/.codex/sessions/**/*.jsonl) with dedup & rollback handling."""
from __future__ import annotations

import os
from pathlib import Path

from ..common import Deferred, Stamp, digest, identifier, open_read, time_value
from .base import (
    Evidence,
    Header,
    MAX_LINE_BYTES,
    Snapshot,
    Turn,
    extract_text_blocks,
    iter_jsonl_records,
    parse_json_line,
    valid_when,
)

_SKIP_PREFIXES = (
    "<environment_context>",
    "<user_instructions>",
    "<permissions instructions>",
    "# AGENTS.md",
)


def read_codex_header(path: Path) -> Header | None:
    with open_read(path) as fh:
        stamp = Stamp.from_stat(os.fstat(fh.fileno()))
        raw = fh.readline(MAX_LINE_BYTES + 1)
    if not raw or not stamp.matches(path):
        raise Deferred("source-changed")
    row = parse_json_line(raw)
    if row.get("type") != "session_meta" or not isinstance(row.get("payload"), dict):
        return None
    meta = row["payload"]
    source = meta.get("source")
    interactive = (
        (source is None or source in ("cli", "vscode", "appServer", "app_server"))
        and meta.get("thread_source") in (None, "user")
        and not meta.get("parent_thread_id")
    )
    cwd = meta.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or "\x00" in cwd:
        raise Deferred("invalid-session-cwd")
    return Header(
        path=path,
        stamp=stamp,
        harness="codex",
        id=identifier(meta.get("id") or meta.get("session_id")),
        cwd=Path(cwd),
        interactive=interactive,
        fork=bool(meta.get("forked_from_id")),
    )


def _raw_norm_hash(text: str) -> str:
    return digest(" ".join(text.split()).encode("utf-8"))


def load_codex_snapshot(header: Header) -> Snapshot:
    rows = iter_jsonl_records(header)
    next(rows)
    turns: list[Turn] = []
    cur_turn_id: str | None = None
    cur_ev: list[Evidence] = []
    cur_raw_hashes: set[str] = set()
    cur_user_hash: str | None = None
    cur_has_assistant = False
    cur_fin = 0.0
    activity = 0.0
    seq = 0

    def flush():
        nonlocal cur_turn_id, cur_ev, cur_raw_hashes, cur_user_hash, cur_has_assistant, cur_fin
        if cur_turn_id and cur_ev and cur_has_assistant:
            turns.append(Turn(id=cur_turn_id, evidence=tuple(cur_ev), finished=cur_fin))
        cur_turn_id = None
        cur_ev = []
        cur_raw_hashes = set()
        cur_user_hash = None
        cur_has_assistant = False
        cur_fin = 0.0

    def discard_current():
        nonlocal cur_turn_id, cur_ev, cur_raw_hashes, cur_user_hash, cur_has_assistant, cur_fin
        cur_turn_id = None
        cur_ev = []
        cur_raw_hashes = set()
        cur_user_hash = None
        cur_has_assistant = False
        cur_fin = 0.0

    def on_user(txt: str, tid: str, src: str, ts: float, raw_ts):
        nonlocal cur_turn_id, cur_user_hash, cur_fin
        if any(txt.startswith(p) for p in _SKIP_PREFIXES):
            return
        h = _raw_norm_hash(txt)
        if cur_turn_id and cur_user_hash == h and not cur_has_assistant:
            if ts:
                cur_fin = max(cur_fin, ts)
            return
        flush()
        cur_turn_id = tid
        cur_user_hash = h
        cur_fin = ts
        cur_raw_hashes.add(h)
        cur_ev.append(Evidence.make(src, "user", txt, valid_when(raw_ts)))

    def on_assistant(txt: str, src: str, ts: float, raw_ts):
        nonlocal cur_has_assistant, cur_fin
        if not cur_turn_id:
            return
        h = _raw_norm_hash(txt)
        if h in cur_raw_hashes:
            if ts:
                cur_fin = max(cur_fin, ts)
            return
        cur_raw_hashes.add(h)
        cur_has_assistant = True
        cur_ev.append(Evidence.make(src, "assistant", txt, valid_when(raw_ts)))
        if ts:
            cur_fin = max(cur_fin, ts)

    for row in rows:
        seq += 1
        rtype = row.get("type")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        ts = time_value(row.get("timestamp"))
        if ts:
            activity = max(activity, ts)

        if rtype == "event_msg" and payload.get("type") in ("turn_aborted", "turn_cancelled"):
            discard_current()
            continue
        if rtype == "event_msg" and payload.get("type") in ("thread_rolled_back", "thread_rollback"):
            flush()
            n_back = int(payload.get("num_turns") or payload.get("turns") or 1)
            if n_back > 0 and turns:
                del turns[-n_back:]
            continue

        if rtype == "response_item" and payload.get("type") == "message":
            role = payload.get("role")
            raw_content = payload.get("content")
            if role == "user" and isinstance(raw_content, list):
                kept: list[str] = []
                for blk in raw_content:
                    btxt = extract_text_blocks([blk]).strip()
                    if btxt and not any(btxt.startswith(p) for p in _SKIP_PREFIXES):
                        kept.append(btxt)
                txt = "\n".join(kept).strip()
            else:
                txt = extract_text_blocks(raw_content).strip()
            if not txt:
                continue
            if role == "user":
                on_user(txt, f"codex-t{seq}", f"codex:{seq}:user", ts, row.get("timestamp"))
            elif role == "assistant":
                on_assistant(txt, f"codex:{seq}:assistant", ts, row.get("timestamp"))
        elif rtype == "event_msg" and payload.get("type") in ("user_message", "agent_message"):
            msg = str(payload.get("message") or "").strip()
            if not msg:
                continue
            if payload["type"] == "user_message":
                on_user(msg, f"codex-e{seq}", f"codex:{seq}:user", ts, row.get("timestamp"))
            elif payload["type"] == "agent_message":
                on_assistant(msg, f"codex:{seq}:assistant", ts, row.get("timestamp"))

    flush()
    return Snapshot(
        header=header,
        turns=tuple(turns),
        activity=activity or header.stamp.modified,
        boundary=turns[-1].id if turns else None,
    )
