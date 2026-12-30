"""Channel B: Lossless AST parser & 4-level stable-key reconciler for `personal/tasks/` (task-ledger contract)."""
from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .common import digest, iso_date
from .llm import LLMClient
from .work_items import PERSONAL_TASK_STATES, normalize_work_item_key

CORE_ACTIVE_FIELDS = (
    "created", "updated", "status", "owner", "followup_owner",
    "eta", "deadline", "follow_up", "services", "members",
    "progress", "next", "source",
)
OPTIONAL_ACTIVE_FIELDS = ("tracking", "dependencies", "eta_source")
VALID_ACTIVE_STATUS = frozenset(PERSONAL_TASK_STATES)
PR_URL_RE = re.compile(
    r"https?://[^\s)]+/(?:pull|pullrequest|pull-requests|merge_requests)/\d+",
    re.IGNORECASE,
)
_TASK_KEY_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._#-]{1,59}$")
ITEM_HEADER_RE = re.compile(r"^- \[( |x|X)\] (\S+)(?:\s+(.*))?$")
FIELD_LINE_RE = re.compile(r"^  - ([a-z_]+):\s*(.*)$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class RawNode:
    """Top-level non-task content (preamble, headings, `>` audit blockquotes) preserved verbatim."""

    lines: list[str]


@dataclass
class TaskBlock:
    key: str
    title: str
    checked: bool
    fields: dict[str, str]
    extra_lines: list[str] = field(default_factory=list)
    raw_lines: list[str] = field(default_factory=list)
    touched: bool = False


@dataclass
class TaskFileDiff:
    rel_path: str
    created: bool
    before: str
    after: str
    diff: list[str]
    events_applied: list[str]


def parse_task_nodes(text: str) -> list[RawNode | TaskBlock]:
    """Losslessly parse `active.md` into an AST of standalone `RawNode`s and `TaskBlock`s."""
    nodes: list[RawNode | TaskBlock] = []
    cur_raw: list[str] = []
    cur_task: TaskBlock | None = None
    last_field: str | None = None

    def flush_raw():
        nonlocal cur_raw
        if cur_raw:
            nodes.append(RawNode(lines=cur_raw))
            cur_raw = []

    def flush_task():
        nonlocal cur_task, last_field
        if cur_task is not None:
            nodes.append(cur_task)
            cur_task = None
            last_field = None

    for line in text.splitlines():
        m = ITEM_HEADER_RE.match(line)
        if m:
            flush_raw()
            flush_task()
            cur_task = TaskBlock(
                key=m.group(2).strip(),
                title=(m.group(3) or "").strip(),
                checked=m.group(1).lower() == "x",
                fields={},
                raw_lines=[line],
            )
            continue

        if cur_task is not None:
            if line and not line.startswith((" ", "\t")):
                flush_task()
                cur_raw.append(line)
                continue
            cur_task.raw_lines.append(line)
            fm = FIELD_LINE_RE.match(line)
            if fm:
                last_field = fm.group(1)
                cur_task.fields[last_field] = fm.group(2).strip()
            elif line.startswith("    ") and last_field is not None:
                cur_task.fields[last_field] = (cur_task.fields[last_field] + " " + line.strip()).strip()
            elif line.strip():
                cur_task.extra_lines.append(line)
        else:
            cur_raw.append(line)

    flush_task()
    flush_raw()
    return nodes


def parse_task_file(text: str) -> tuple[list[str], list[TaskBlock]]:
    nodes = parse_task_nodes(text)
    preamble = list(nodes[0].lines) if nodes and isinstance(nodes[0], RawNode) else []
    blocks = [n for n in nodes if isinstance(n, TaskBlock)]
    return preamble, blocks


def _format_scalar(value) -> str:
    if value is None or str(value).strip().lower() in ("", "null", "none", "unknown"):
        return "null"
    return str(value).strip().replace("\n", " ")


def _format_iso_date(value) -> str:
    s = _format_scalar(value)
    return s if ISO_DATE_RE.fullmatch(s) else "null"


def _format_json_list(value, existing: str | None = None) -> str:
    items: list[str] = []
    if existing and existing != "null":
        try:
            old = json.loads(existing)
            if isinstance(old, list):
                items.extend(str(x) for x in old if str(x).strip())
        except ValueError:
            pass
    if isinstance(value, list):
        for x in value:
            s = str(x).strip()
            if s and s not in items:
                items.append(s)
        return json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    if items:
        return json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    return "null"


def render_active_block(b: TaskBlock) -> list[str]:
    if not b.touched and b.raw_lines:
        return list(b.raw_lines)
    head = f"- [{'x' if b.checked else ' '}] {b.key}" + (f" {b.title}" if b.title else "")
    lines = [head]
    for k in CORE_ACTIVE_FIELDS:
        lines.append(f"  - {k}: {b.fields.get(k, 'null')}")
    for k in OPTIONAL_ACTIVE_FIELDS:
        v = b.fields.get(k)
        if v and v != "null":
            lines.append(f"  - {k}: {v}")
    known = set(CORE_ACTIVE_FIELDS) | set(OPTIONAL_ACTIVE_FIELDS)
    for k, v in b.fields.items():
        if k not in known:
            lines.append(f"  - {k}: {v}")
    lines.extend(b.extra_lines)
    lines.append("")
    return lines


def render_done_block(b: TaskBlock, *, completed_date: str, outcome: str, evidence: str) -> list[str]:
    head = f"- [x] {b.key}" + (f" {b.title}" if b.title else "")
    return [
        head,
        f"  - created: {b.fields.get('created', completed_date)}",
        f"  - completed: {completed_date}",
        f"  - owner: {b.fields.get('owner', 'null')}",
        f"  - followup_owner: {b.fields.get('followup_owner', 'null')}",
        f"  - eta: {b.fields.get('eta', 'null')}",
        f"  - deadline: {b.fields.get('deadline', 'null')}",
        f"  - services: {b.fields.get('services', 'null')}",
        f"  - members: {b.fields.get('members', 'null')}",
        f"  - outcome: {_format_scalar(outcome)}",
        f"  - evidence: {_format_scalar(evidence)}",
        "",
    ]


def summarize_active_tasks_for_stage0(active_text: str, limit: int = 80) -> str:
    if not active_text.strip():
        return "(no active tasks yet)"
    _, blocks = parse_task_file(active_text)
    rows = []
    for b in blocks[:limit]:
        rows.append(
            f"- {b.key} | {b.title[:80]} | status={b.fields.get('status', 'todo')} "
            f"| owner={b.fields.get('owner', 'null')} | eta={b.fields.get('eta', 'null')}"
        )
    return "\n".join(rows) if rows else "(no active tasks yet)"


def _norm_key(text: str) -> str:
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff-]+", "-", text.casefold()).strip("-")
    return s[:64].strip("-")


def _make_new_slug(raw: str, fallback_idx: int) -> str:
    ascii_slug = re.sub(r"[^a-z0-9-]+", "-", raw.casefold()).strip("-")[:60].strip("-")
    if ascii_slug:
        return ascii_slug
    cjk_slug = _norm_key(raw)
    if cjk_slug:
        return cjk_slug[:48]
    return f"task-{digest(f'{raw}:{fallback_idx}'.encode('utf-8'))[:8]}"


def _normalize_new_task_key(raw_key: str, title: str, fallback_idx: int) -> str:
    return normalize_work_item_key(raw_key, title, fallback_idx)


def _find_exact_match(ev: dict, blocks: list[TaskBlock]) -> TaskBlock | None:
    raw_key = str(ev.get("match_key") or "").strip()
    title = str(ev.get("title") or "").strip()
    key_title = f"{raw_key} {title}"

    if raw_key:
        same_key = [b for b in blocks if b.key.casefold() == raw_key.casefold()]
        if len(same_key) == 1:
            return same_key[0]
        if len(same_key) > 1 and title:
            for b in same_key:
                if b.title.casefold() == title.casefold() or title.casefold() in b.title.casefold():
                    return b

    ev_prs = set(PR_URL_RE.findall(key_title))
    if ev_prs:
        for b in blocks:
            b_prs = set(PR_URL_RE.findall(f"{b.key} {b.title} {b.fields.get('source', '')}"))
            if ev_prs & b_prs:
                return b
        return None

    nk = _norm_key(raw_key)
    nt = _norm_key(title)
    for b in blocks:
        bk = _norm_key(b.key)
        bt = _norm_key(b.title)
        if nk and nk != "task" and bk == nk and len([x for x in blocks if _norm_key(x.key) == bk]) == 1:
            return b
        if nt and len(nt) >= 4 and bt and bt == nt:
            return b
    return None


def _merge_event_into_block(target: TaskBlock, ev: dict, today: str, *, new_status: str | None = None) -> None:
    target.touched = True
    target.fields.setdefault("created", today)
    target.fields["updated"] = today
    if new_status is not None:
        target.fields["status"] = new_status
    for person_f in ("owner", "followup_owner"):
        val = _format_scalar(ev.get(person_f))
        if val != "null":
            target.fields[person_f] = val
        else:
            target.fields.setdefault(person_f, "null")
    for date_f in ("eta", "deadline", "follow_up"):
        val = _format_iso_date(ev.get(date_f))
        if val != "null":
            target.fields[date_f] = val
        else:
            target.fields.setdefault(date_f, "null")
    target.fields["services"] = _format_json_list(ev.get("services"), target.fields.get("services"))
    target.fields["members"] = _format_json_list(ev.get("members"), target.fields.get("members"))

    new_prog = _format_scalar(ev.get("progress"))
    if new_prog != "null":
        old_prog = target.fields.get("progress", "null")
        if old_prog != "null" and new_prog not in old_prog:
            target.fields["progress"] = f"{old_prog} [{today}] {new_prog}"
        else:
            target.fields["progress"] = new_prog
    new_next = _format_scalar(ev.get("next"))
    if new_next != "null":
        target.fields["next"] = new_next
    new_src = _format_scalar(ev.get("evidence"))
    if new_src != "null":
        old_src = target.fields.get("source", "null")
        if old_src != "null" and new_src not in old_src:
            target.fields["source"] = f"{old_src}; {new_src}"
        else:
            target.fields["source"] = new_src
    if ev.get("tracking") in ("self", "delegated"):
        target.fields["tracking"] = str(ev["tracking"])
    if ev.get("dependencies"):
        target.fields["dependencies"] = _format_scalar(ev["dependencies"])


def compile_task_channel(
    *,
    task_events: list[dict],
    personal_root: Path,
    llm: LLMClient | None = None,
    session_date: str | None = None,
) -> list[TaskFileDiff]:
    if not task_events:
        return []

    today = session_date or iso_date()
    ym = today[:7]
    active_path = personal_root / "tasks" / "active.md"
    done_path = personal_root / "tasks" / "done" / f"{ym}.md"

    active_before = active_path.read_text(encoding="utf-8", errors="replace") if active_path.is_file() else ""
    done_before = done_path.read_text(encoding="utf-8", errors="replace") if done_path.is_file() else ""

    nodes = parse_task_nodes(active_before)
    if not nodes or not isinstance(nodes[0], RawNode):
        nodes.insert(0, RawNode(lines=["# Active tasks", ""]))

    _, existing_done_blocks = parse_task_file(done_before)
    done_keys_seen: set[str] = set()
    for b in existing_done_blocks:
        done_keys_seen.add(b.key.casefold())
        done_keys_seen.add(f"{b.key.casefold()}|{b.title.casefold()}")

    archived_lines: list[str] = []
    applied_active_log: list[str] = []
    applied_done_log: list[str] = []
    del llm  # matching is purely deterministic 3-level AST reconciliation

    for idx, ev in enumerate(task_events):
        op = str(ev.get("op") or "update").lower()
        live_blocks = [n for n in nodes if isinstance(n, TaskBlock)]
        target = _find_exact_match(ev, live_blocks)

        if op == "complete":
            if target is not None:
                _merge_event_into_block(target, ev, today)
                nodes.remove(target)
                done_blk = target
                applied_active_log.append(f"archive:{done_blk.key}")
            else:
                raw_k = str(ev.get("match_key") or "").strip()
                k = _normalize_new_task_key(raw_k, str(ev.get("title") or ""), idx)
                done_blk = TaskBlock(
                    key=k,
                    title=str(ev.get("title") or "").strip(),
                    checked=True,
                    fields={
                        "created": today,
                        "owner": _format_scalar(ev.get("owner")),
                        "followup_owner": _format_scalar(ev.get("followup_owner")),
                        "eta": _format_iso_date(ev.get("eta")),
                        "deadline": _format_iso_date(ev.get("deadline")),
                        "services": _format_json_list(ev.get("services")),
                        "members": _format_json_list(ev.get("members")),
                    },
                )
            done_key_low = done_blk.key.casefold()
            done_sig = f"{done_key_low}|{done_blk.title.casefold()}"
            if done_key_low not in done_keys_seen and done_sig not in done_keys_seen:
                done_keys_seen.add(done_key_low)
                done_keys_seen.add(done_sig)
                outcome = str(ev.get("progress") or ev.get("next") or "Completed")
                evidence = str(ev.get("evidence") or f"{today} session")
                archived_lines.extend(render_done_block(done_blk, completed_date=today, outcome=outcome, evidence=evidence))
                applied_done_log.append(f"complete:{done_blk.key}")
            continue

        new_status = str(ev.get("status") or ("blocked" if op == "block" else "in_progress")).lower()
        if new_status not in VALID_ACTIVE_STATUS:
            new_status = "blocked" if op == "block" else "in_progress"

        if target is None:
            raw_k = str(ev.get("match_key") or "").strip()
            key = _normalize_new_task_key(raw_k, str(ev.get("title") or ""), idx)
            fields = {
                "created": today,
                "updated": today,
                "status": new_status,
                "owner": _format_scalar(ev.get("owner")),
                "followup_owner": _format_scalar(ev.get("followup_owner")),
                "eta": _format_iso_date(ev.get("eta")),
                "deadline": _format_iso_date(ev.get("deadline")),
                "follow_up": _format_iso_date(ev.get("follow_up")),
                "services": _format_json_list(ev.get("services")),
                "members": _format_json_list(ev.get("members")),
                "progress": _format_scalar(ev.get("progress")),
                "next": _format_scalar(ev.get("next")),
                "source": _format_scalar(ev.get("evidence") or f"{today} session"),
            }
            if ev.get("tracking") in ("self", "delegated"):
                fields["tracking"] = str(ev["tracking"])
            if ev.get("dependencies"):
                fields["dependencies"] = _format_scalar(ev["dependencies"])
            blk = TaskBlock(key=key, title=str(ev.get("title") or "").strip(), checked=False, fields=fields, touched=True)
            insert_at = 1 if nodes and isinstance(nodes[0], RawNode) else 0
            nodes.insert(insert_at, blk)
            applied_active_log.append(f"create:{key}")
        else:
            _merge_event_into_block(target, ev, today, new_status=new_status)
            applied_active_log.append(f"update:{target.key}")

    diffs: list[TaskFileDiff] = []

    out_lines: list[str] = []
    for n in nodes:
        if isinstance(n, RawNode):
            if out_lines and out_lines[-1] != "" and n.lines and n.lines[0] != "":
                out_lines.append("")
            out_lines.extend(n.lines)
        else:
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            out_lines.extend(render_active_block(n))
    active_after = "\n".join(out_lines).rstrip() + "\n"
    if active_after != active_before and applied_active_log:
        diffs.append(
            TaskFileDiff(
                rel_path="tasks/active.md",
                created=not active_path.is_file(),
                before=active_before,
                after=active_after,
                diff=list(difflib.unified_diff(active_before.splitlines(), active_after.splitlines(), n=2, lineterm="")),
                events_applied=applied_active_log,
            )
        )

    if archived_lines:
        if done_before.strip():
            done_after = done_before.rstrip() + "\n\n" + "\n".join(archived_lines).rstrip() + "\n"
        else:
            done_after = f"# Done {ym}\n\n" + "\n".join(archived_lines).rstrip() + "\n"
        diffs.append(
            TaskFileDiff(
                rel_path=f"tasks/done/{ym}.md",
                created=not done_path.is_file(),
                before=done_before,
                after=done_after,
                diff=list(difflib.unified_diff(done_before.splitlines(), done_after.splitlines(), n=2, lineterm="")),
                events_applied=applied_done_log,
            )
        )

    return diffs
