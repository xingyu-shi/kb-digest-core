"""Read-only Claude Code session adapter (~/.claude/projects/**/*.jsonl) following active parentUuid branch."""
from __future__ import annotations

import os
from pathlib import Path

from ..common import Deferred, Stamp, identifier, open_read, time_value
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


def _is_pure_tool_result_content(content) -> bool:
    if not isinstance(content, list):
        return False
    if not content:
        return True
    return all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)


def read_claude_header(path: Path) -> Header | None:
    """Inspect initial records to extract Claude Code sessionId, cwd, sidechain, and scheduled-task flags."""
    with open_read(path) as fh:
        stamp = Stamp.from_stat(os.fstat(fh.fileno()))
        sid = None
        cwd = None
        is_sidechain = False
        is_automated = False
        seen_first_user = False
        for _ in range(50):
            raw = fh.readline(MAX_LINE_BYTES + 1)
            if not raw:
                break
            row = parse_json_line(raw)
            if not sid and isinstance(row.get("sessionId"), str):
                sid = row["sessionId"]
            if not cwd and isinstance(row.get("cwd"), str):
                cwd = row["cwd"]
            if row.get("isSidechain") is True:
                is_sidechain = True
            if row.get("type") == "user" and not row.get("isMeta") and not seen_first_user:
                seen_first_user = True
                origin = row.get("origin") if isinstance(row.get("origin"), dict) else {}
                msg = row.get("message") if isinstance(row.get("message"), dict) else {}
                msg_txt = extract_text_blocks(msg.get("content")).lstrip()
                if (
                    row.get("turnOrigin") == "scheduled"
                    or row.get("promptSource") == "system"
                    or origin.get("kind") == "task-notification"
                    or origin.get("subkind") == "scheduled-trigger"
                    or msg_txt.startswith("<scheduled-task")
                ):
                    is_automated = True
            if sid and cwd and seen_first_user:
                break
    if not stamp.matches(path):
        raise Deferred("source-changed")
    if not sid or not cwd:
        return None
    if not Path(cwd).is_absolute() or "\x00" in cwd:
        raise Deferred("invalid-session-cwd")
    interactive = (not is_sidechain) and (not is_automated) and ("subagents" not in path.parts)
    return Header(
        path=path,
        stamp=stamp,
        harness="claude",
        id=identifier(sid),
        cwd=Path(cwd),
        interactive=interactive,
        fork=False,
    )


def load_claude_snapshot(header: Header) -> Snapshot:
    records: list[dict] = []
    by_uuid: dict[str, dict] = {}
    leaf_uuid: str | None = None

    for idx, row in enumerate(iter_jsonl_records(header), 1):
        if row.get("isSidechain") is True:
            continue
        uid = row.get("uuid")
        if isinstance(uid, str) and uid:
            by_uuid[uid] = row
            if row.get("type") in ("user", "assistant"):
                leaf_uuid = uid
        records.append(row)

    if leaf_uuid and any(isinstance(r.get("parentUuid"), str) for r in by_uuid.values()):
        active: list[dict] = []
        cur: str | None = leaf_uuid
        seen: set[str] = set()
        while cur and cur in by_uuid and cur not in seen:
            seen.add(cur)
            r = by_uuid[cur]
            active.append(r)
            p = r.get("parentUuid")
            cur = p if isinstance(p, str) else None
        active.reverse()
    else:
        active = records

    turns: list[Turn] = []
    cur_turn_id: str | None = None
    cur_ev: list[Evidence] = []
    cur_has_assistant = False
    cur_fin = 0.0
    activity = 0.0
    last_uuid: str | None = None

    def flush():
        nonlocal cur_turn_id, cur_ev, cur_has_assistant, cur_fin
        if cur_turn_id and cur_ev and cur_has_assistant:
            turns.append(Turn(id=cur_turn_id, evidence=tuple(cur_ev), finished=cur_fin))
        cur_turn_id = None
        cur_ev = []
        cur_has_assistant = False
        cur_fin = 0.0

    for idx, row in enumerate(active, 1):
        if row.get("isMeta") is True:
            continue
        rtype = row.get("type")
        if rtype not in ("user", "assistant"):
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        ts = time_value(row.get("timestamp"))
        if ts:
            activity = max(activity, ts)
        uid = str(row.get("uuid") or f"cc-{idx}")
        last_uuid = uid
        content = msg.get("content")

        if rtype == "user":
            if _is_pure_tool_result_content(content):
                continue
            txt = extract_text_blocks(content).strip()
            if not txt:
                continue
            flush()
            cur_turn_id = uid
            cur_fin = ts
            cur_ev.append(Evidence.make(f"claude:{uid}:user", "user", txt, valid_when(row.get("timestamp"))))
        elif rtype == "assistant" and cur_turn_id:
            txt = extract_text_blocks(content).strip()
            if txt:
                cur_has_assistant = True
                cur_ev.append(Evidence.make(f"claude:{uid}:assistant", "assistant", txt, valid_when(row.get("timestamp"))))
            if ts:
                cur_fin = max(cur_fin, ts)

    flush()
    return Snapshot(header=header, turns=tuple(turns), activity=activity or header.stamp.modified, boundary=last_uuid)
