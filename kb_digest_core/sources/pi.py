"""Read-only Pi session adapter (~/.pi/agent/sessions/**/*.jsonl)."""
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


def read_pi_header(path: Path) -> Header | None:
    with open_read(path) as fh:
        stamp = Stamp.from_stat(os.fstat(fh.fileno()))
        raw = fh.readline(MAX_LINE_BYTES + 1)
    if not raw or not stamp.matches(path):
        raise Deferred("source-changed")
    row = parse_json_line(raw)
    if row.get("type") != "session" or row.get("version") not in (2, 3):
        return None
    cwd = row.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or "\x00" in cwd:
        raise Deferred("invalid-session-cwd")
    is_subagent = path.name == "session.jsonl" or any(p.startswith("run-") for p in path.parts)
    return Header(
        path=path,
        stamp=stamp,
        harness="pi",
        id=identifier(row.get("id")),
        cwd=Path(cwd),
        interactive=not is_subagent,
        fork=bool(row.get("parentSession")),
    )


def load_pi_snapshot(header: Header) -> Snapshot:
    rows = iter_jsonl_records(header)
    next(rows)
    nodes: dict[str, dict] = {}
    leaf: str | None = None
    for row in rows:
        key = identifier(row.get("id"))
        parent = row.get("parentId")
        if "parentId" not in row or key in nodes or (parent is not None and (not isinstance(parent, str) or parent not in nodes)):
            raise Deferred("invalid-pi-tree")
        node = {"id": key, "parentId": parent, "type": row.get("type"), "timestamp": row.get("timestamp")}
        if row.get("type") == "message" and isinstance(row.get("message"), dict):
            msg = row["message"]
            node["role"] = msg.get("role")
            node["content"] = msg.get("content")
            node["msg_ts"] = msg.get("timestamp")
            node["stopReason"] = msg.get("stopReason")
        elif row.get("type") == "context_edit":
            node["target"] = row.get("targetId")
            node["replacement"] = row.get("replacement")
        nodes[key] = node
        leaf = key

    branch: list[dict] = []
    cur = leaf
    seen: set[str] = set()
    while cur is not None:
        if cur in seen:
            raise Deferred("cyclic-pi-tree")
        seen.add(cur)
        n = nodes[cur]
        branch.append(n)
        cur = n["parentId"]
    branch.reverse()

    overrides: dict[str, object] = {}
    for n in branch:
        if n["type"] == "context_edit" and isinstance(n.get("target"), str):
            overrides[n["target"]] = n.get("replacement")

    turns: list[Turn] = []
    cur_turn_id: str | None = None
    cur_ev: list[Evidence] = []
    cur_fin = 0.0
    cur_settled = False
    activity = 0.0

    def flush():
        nonlocal cur_turn_id, cur_ev, cur_fin, cur_settled
        if cur_turn_id and cur_ev and cur_settled:
            turns.append(Turn(id=cur_turn_id, evidence=tuple(cur_ev), finished=cur_fin))
        cur_turn_id = None
        cur_ev = []
        cur_fin = 0.0
        cur_settled = False

    for n in branch:
        if n["type"] != "message":
            continue
        role = n.get("role")
        content = overrides.get(n["id"], n.get("content"))
        ts = time_value(n.get("msg_ts")) or time_value(n.get("timestamp"))
        if ts:
            activity = max(activity, ts)
        if role == "user":
            txt = extract_text_blocks(content).strip()
            if not txt:
                continue
            flush()
            cur_turn_id = n["id"]
            cur_fin = ts
            cur_ev.append(Evidence.make(f"pi:{n['id']}:user", "user", txt, valid_when(n.get("timestamp"))))
        elif role == "assistant" and cur_turn_id:
            stop = n.get("stopReason")
            if stop in ("aborted", "error"):
                continue
            txt = extract_text_blocks(content).strip()
            if txt:
                kind = "commentary" if stop == "toolUse" else "assistant"
                cur_ev.append(Evidence.make(f"pi:{n['id']}:{kind}", kind, txt, valid_when(n.get("timestamp"))))
            if stop in (None, "stop", "length", "end_turn"):
                cur_settled = True
            if ts:
                cur_fin = max(cur_fin, ts)

    flush()
    return Snapshot(header=header, turns=tuple(turns), activity=activity or header.stamp.modified, boundary=leaf)
