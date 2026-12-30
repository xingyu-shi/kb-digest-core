#!/usr/bin/env python3
"""Dump the current Claude Code session as a human-readable markdown raw snapshot.

Designed for kb-digest Step 2: avoid making the LLM re-narrate the entire
conversation. Instead, parse the on-disk session jsonl and emit a clean
markdown view of user text, assistant text, tool calls, and (truncated)
tool results.

Resolution order for the session file:
  1. --session-id <uuid>          -> exact match in any projects dir
  2. --session-file <path>        -> use that file verbatim
  3. (default) cwd -> encoded path under ~/.claude/projects/ -> newest *.jsonl
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

PROJECTS_DIR = Path.home() / ".claude" / "projects"
TOOL_RESULT_LINE_LIMIT = 20
TOOL_RESULT_CHAR_LIMIT = 2000  # hard ceiling even within the line budget
INPUT_VALUE_CHAR_LIMIT = 400   # per-field cap for tool_use input rendering


def encode_cwd(cwd: Path) -> str:
    """Mirror Claude Code's projects/<encoded-cwd> scheme: '/' -> '-'."""
    return "-" + str(cwd.resolve()).strip("/").replace("/", "-")


def find_session_file(args: argparse.Namespace) -> Path:
    if args.session_file:
        p = Path(args.session_file).expanduser().resolve()
        if not p.is_file():
            sys.exit(f"session file not found: {p}")
        return p

    if args.session_id:
        for jsonl in PROJECTS_DIR.rglob(f"{args.session_id}.jsonl"):
            return jsonl
        sys.exit(f"no session jsonl named {args.session_id}.jsonl under {PROJECTS_DIR}")

    cwd = Path(args.cwd or os.getcwd())
    encoded = encode_cwd(cwd)
    project_dir = PROJECTS_DIR / encoded
    if not project_dir.is_dir():
        sys.exit(
            f"no Claude project dir for cwd {cwd}.\n"
            f"  expected: {project_dir}\n"
            f"  hint: pass --session-file or --session-id explicitly."
        )

    candidates = sorted(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        sys.exit(f"no *.jsonl files under {project_dir}")
    return candidates[0]


def short(s: str, limit: int) -> str:
    if len(s) <= limit:
        return s
    return s[:limit] + f"... [+{len(s) - limit} chars]"


def render_tool_input(name: str, input_obj: Any) -> str:
    """Render tool_use input as a compact, readable inline string."""
    if not isinstance(input_obj, dict):
        return short(json.dumps(input_obj, ensure_ascii=False), INPUT_VALUE_CHAR_LIMIT)
    parts = []
    for k, v in input_obj.items():
        if isinstance(v, str):
            v_disp = short(v.replace("\n", "⏎"), INPUT_VALUE_CHAR_LIMIT)
            parts.append(f"{k}={v_disp!r}")
        else:
            parts.append(f"{k}={short(json.dumps(v, ensure_ascii=False), INPUT_VALUE_CHAR_LIMIT)}")
    return ", ".join(parts)


def render_tool_result(content: Any) -> tuple[str, str | None]:
    """Return (rendered_text, note). content may be a string or a list of blocks."""
    text_parts: list[str] = []
    has_image = False
    if isinstance(content, str):
        text_parts.append(content)
    elif isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                continue
            bt = blk.get("type")
            if bt == "text":
                text_parts.append(blk.get("text", ""))
            elif bt == "image":
                has_image = True
            # other block types (tool_use_id reference, etc.) are skipped
    else:
        text_parts.append(json.dumps(content, ensure_ascii=False))

    raw = "\n".join(text_parts).rstrip()
    note: str | None = None
    if has_image:
        note = "[binary/image block omitted]"

    lines = raw.splitlines()
    if len(lines) > TOOL_RESULT_LINE_LIMIT:
        kept = "\n".join(lines[:TOOL_RESULT_LINE_LIMIT])
        omitted = len(lines) - TOOL_RESULT_LINE_LIMIT
        kept += f"\n... [truncated, {omitted} more lines]"
        raw = kept
    if len(raw) > TOOL_RESULT_CHAR_LIMIT:
        raw = raw[:TOOL_RESULT_CHAR_LIMIT] + f"\n... [truncated at {TOOL_RESULT_CHAR_LIMIT} chars]"
    return raw, note


def iter_records(path: Path):
    with path.open() as f:
        for i, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as e:
                print(f"warning: line {i} unparsable: {e}", file=sys.stderr)


def format_text_block(text: str) -> str:
    # Strip Claude-internal system-reminder noise — keep raw clean.
    cleaned = re.sub(
        r"<system-reminder>.*?</system-reminder>\s*",
        "",
        text,
        flags=re.DOTALL,
    ).strip()
    return cleaned


def collect_turns(records) -> list[dict]:
    """Group records into render-able turns.

    Each turn is one of:
      {"kind": "user", "text": "..."}
      {"kind": "assistant", "blocks": [{"kind": "text|tool_use|tool_result", ...}]}
    """
    turns: list[dict] = []
    pending_tool_results: dict[str, dict] = {}  # tool_use_id -> rendered block

    for rec in records:
        t = rec.get("type")
        msg = rec.get("message")
        if t == "user" and isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str):
                text = format_text_block(content)
                if text:
                    turns.append({"kind": "user", "text": text})
                continue
            if isinstance(content, list):
                # Could be tool_result blocks (from a previous assistant tool_use)
                # OR text blocks (real user message).
                user_texts = []
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = blk.get("type")
                    if bt == "tool_result":
                        rendered, note = render_tool_result(blk.get("content"))
                        pending_tool_results[blk.get("tool_use_id", "")] = {
                            "rendered": rendered,
                            "note": note,
                            "is_error": blk.get("is_error", False),
                        }
                    elif bt == "text":
                        user_texts.append(blk.get("text", ""))
                joined = format_text_block("\n".join(user_texts))
                if joined:
                    turns.append({"kind": "user", "text": joined})
                continue

        if t == "assistant" and isinstance(msg, dict):
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            blocks = []
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                bt = blk.get("type")
                if bt == "text":
                    text = format_text_block(blk.get("text", ""))
                    if text:
                        blocks.append({"kind": "text", "text": text})
                elif bt == "tool_use":
                    blocks.append({
                        "kind": "tool_use",
                        "id": blk.get("id"),
                        "name": blk.get("name"),
                        "input": blk.get("input"),
                    })
                # thinking blocks intentionally dropped
            if blocks:
                turns.append({"kind": "assistant", "blocks": blocks})

    # Attach tool results to their corresponding tool_use blocks.
    for turn in turns:
        if turn["kind"] != "assistant":
            continue
        for blk in turn["blocks"]:
            if blk["kind"] != "tool_use":
                continue
            tr = pending_tool_results.pop(blk.get("id", ""), None)
            if tr is not None:
                blk["result"] = tr

    return turns


def render_markdown(turns: list[dict], session_path: Path) -> str:
    today = dt.date.today().isoformat()
    lines: list[str] = [
        "---",
        f"date: {today}",
        f"session_file: {session_path}",
        "tags: []",
        "contains: []",
        "---",
        "",
        "<!-- TODO: replace tags/contains and add a Context paragraph below before merging into kb. -->",
        "",
        "# Conversation Raw Snapshot",
        "",
    ]

    turn_num = 0
    for turn in turns:
        if turn["kind"] == "user":
            turn_num += 1
            lines.append(f"## Turn {turn_num} — user")
            lines.append("")
            lines.append(turn["text"])
            lines.append("")
            continue

        # assistant turn
        turn_num += 1
        lines.append(f"## Turn {turn_num} — assistant")
        lines.append("")
        for blk in turn["blocks"]:
            if blk["kind"] == "text":
                lines.append(blk["text"])
                lines.append("")
            elif blk["kind"] == "tool_use":
                name = blk.get("name") or "?"
                inp = render_tool_input(name, blk.get("input"))
                lines.append(f"**🔧 {name}** — {inp}")
                tr = blk.get("result")
                if tr:
                    flag = " ⚠️" if tr.get("is_error") else ""
                    note = f" ({tr['note']})" if tr.get("note") else ""
                    rendered = tr["rendered"]
                    if not rendered.strip():
                        rendered = "(empty)"
                    lines.append("")
                    lines.append(f"<details><summary>result{flag}{note}</summary>")
                    lines.append("")
                    lines.append("```")
                    lines.append(rendered)
                    lines.append("```")
                    lines.append("")
                    lines.append("</details>")
                    lines.append("")
                else:
                    lines.append("")
                    lines.append("_(no tool result captured)_")
                    lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--session-id", help="exact session UUID (without .jsonl)")
    p.add_argument("--session-file", help="explicit path to a session jsonl")
    p.add_argument("--cwd", help="override cwd used to locate the project dir")
    p.add_argument(
        "--output",
        "-o",
        help="output markdown path; if omitted, prints to stdout",
    )
    p.add_argument(
        "--slug",
        help="if --output is a directory, use this slug for the filename (default: 'session')",
        default="session",
    )
    args = p.parse_args()

    session = find_session_file(args)
    records = list(iter_records(session))
    turns = collect_turns(records)

    if not turns:
        print(f"warning: no user/assistant turns found in {session}", file=sys.stderr)

    md = render_markdown(turns, session)

    if not args.output:
        sys.stdout.write(md)
        print(f"\n# resolved session: {session}", file=sys.stderr)
        return 0

    out = Path(args.output).expanduser()
    if out.is_dir() or args.output.endswith("/"):
        today = dt.date.today().isoformat()
        out = out / f"{today}-{args.slug}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md)
    print(str(out))
    print(f"# resolved session: {session}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())