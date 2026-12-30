"""Channel C: Weekly work log (`personal/weekly/YYYY-MM.md` + `YYYY.md`), learning/preferences, contacts, and growth synthesizer."""
from __future__ import annotations

import calendar
import difflib
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from .common import iso_date
from .guards import bump_frontmatter_updated, check_cairn_text_safety, split_frontmatter
from .llm import LLMClient
from .prompts import GROWTH_SUMMARY_PROMPT


@dataclass
class TrajectoryFileDiff:
    namespace: str  # "personal" | "cairn"
    rel_path: str
    created: bool
    before: str
    after: str
    diff: list[str]
    reason: str


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _is_valid_contact_name(raw: str) -> bool:
    s = str(raw or "").strip()
    if not s or "@" in s:
        return False
    if len(_CJK_RE.findall(s)) >= 2:
        return True
    return len([p for p in s.split() if p]) >= 2


def _kebab(raw: str, max_len: int = 50) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")[:max_len].strip("-")


def _yaml_scalar(raw: str, max_len: int) -> str:
    s = " ".join(str(raw or "").split()).replace("\\", "/").replace('"', "'")
    if len(s) > max_len:
        s = s[: max(1, max_len - 1)].rstrip() + "…"
    return s


def week_bucket(d: date) -> tuple[str, int, str, str, date]:
    """Return `(monthly_rel_path, iso_week, week_heading, month_heading, monday_date)`."""
    monday = d - timedelta(days=d.weekday())
    friday = monday + timedelta(days=4)
    _, iso_week, _ = monday.isocalendar()
    ym = f"{monday.year:04d}-{monday.month:02d}"
    month_name = calendar.month_name[monday.month]
    week_heading = f"### W{iso_week:02d} ({monday.strftime('%m-%d')} ~ {friday.strftime('%m-%d')})"
    month_heading = f"## {month_name} {monday.year:04d}"
    return f"weekly/{ym}.md", iso_week, week_heading, month_heading, monday


def _initial_weekly_file(monday: date, month_heading: str) -> str:
    month_name = calendar.month_name[monday.month]
    return (
        "---\n"
        f'title: "{monday.year} {month_name} Weekly Reviews"\n'
        f'description: "{monday.year} 年 {monday.month} 月工作周报"\n'
        f"updated: {monday.strftime('%Y-%m-%d')}\n"
        "---\n\n"
        f"# {monday.year} {month_name} Weekly Reviews\n\n"
        f"{month_heading}\n"
    )


def _norm_project_key(name: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", name.casefold())


def _upsert_weekly_section(
    text: str,
    *,
    iso_week: int,
    week_heading: str,
    month_heading: str,
    today: str,
    weekly_item: dict | None,
    kb_links: list[str],
) -> str:
    updated_text = bump_frontmatter_updated(text, today)
    lines = updated_text.splitlines()

    week_re = re.compile(rf"^###\s+W0?{iso_week}(?:\s|\(|\+|$)")
    sec_start = None
    sec_end = len(lines)
    for i, ln in enumerate(lines):
        if week_re.match(ln):
            sec_start = i
            for j in range(i + 1, len(lines)):
                if lines[j].startswith("### W") or lines[j].startswith("## "):
                    sec_end = j
                    break
            break

    if sec_start is None:
        insert_at = len(lines)
        for i, ln in enumerate(lines):
            if ln.strip() == month_heading or ln.startswith("## "):
                insert_at = i + 1
                break
        new_block = ["", week_heading, ""]
        lines = lines[:insert_at] + new_block + lines[insert_at:]
        sec_start = insert_at + 1
        sec_end = sec_start + 2

    sec_lines = lines[sec_start:sec_end]

    first_sub_idx = next((i for i in range(1, len(sec_lines)) if sec_lines[i].startswith("#### ")), None)
    prog_sub_idx = next((i for i in range(1, len(sec_lines)) if sec_lines[i].strip().lower() == "#### progress"), None)
    if prog_sub_idx is not None:
        prog_start = prog_sub_idx + 1
        prog_end = next((i for i in range(prog_start, len(sec_lines)) if sec_lines[i].startswith("#### ")), len(sec_lines))
    else:
        prog_start = 1
        prog_end = first_sub_idx if first_sub_idx is not None else len(sec_lines)

    if weekly_item and weekly_item.get("eligible"):
        proj = str(weekly_item.get("project") or "Work Update").strip()
        summary = str(weekly_item.get("summary") or "").strip()
        decision = str(weekly_item.get("key_decision") or "").strip()
        if summary:
            full_text = summary
            if decision and decision.lower() != "null" and decision not in summary:
                full_text = f"{summary}（权衡/教训：{decision}）"
            proj_label = proj if today in proj else f"{proj}（{today}）"
            bullet = f"- **{proj_label}**：{full_text}"
            proj_key = _norm_project_key(proj)

            merged_idx = None
            for idx in range(prog_start, prog_end):
                m = re.match(r"^- \*\*([^*]+)\*\*[:：]\s*(.+)$", sec_lines[idx])
                if m:
                    existing_proj = re.sub(r"（\d{4}-\d{2}-\d{2}[^）]*）", "", m.group(1)).strip()
                    if existing_proj and _norm_project_key(existing_proj) == proj_key:
                        merged_idx = idx
                        break
            if merged_idx is not None:
                if full_text not in sec_lines[merged_idx]:
                    sec_lines[merged_idx] = f"{sec_lines[merged_idx]} [{today}] {full_text}"
            else:
                ins = prog_end
                while ins > prog_start and not sec_lines[ins - 1].strip():
                    ins -= 1
                sec_lines.insert(ins, bullet)

    if kb_links:
        existing_links = {
            re.split(r"[|#]", raw, 1)[0].strip()
            for raw in re.findall(r"\[\[([^\]]+)\]\]", "\n".join(sec_lines))
        }
        fresh_links = [lk for lk in dict.fromkeys(kb_links) if lk not in existing_links]
        if fresh_links:
            formatted = "、".join(f"[[{lk}]]" for lk in fresh_links)
            kb_line = f"- **{today}**：更新/新增 {formatted}"
            kb_out_idx = next((i for i in range(1, len(sec_lines)) if sec_lines[i].strip() == "#### KB Output"), None)
            if kb_out_idx is None:
                if sec_lines and sec_lines[-1].strip():
                    sec_lines.append("")
                sec_lines.extend(["#### KB Output", kb_line, ""])
            else:
                kb_end = next((i for i in range(kb_out_idx + 1, len(sec_lines)) if sec_lines[i].startswith("#### ")), len(sec_lines))
                today_prefix = f"- **{today}**"
                merged_kb = False
                for idx in range(kb_out_idx + 1, kb_end):
                    if sec_lines[idx].startswith(today_prefix):
                        prev = sec_lines[idx].rstrip()
                        if prev.endswith(("。", ".", "；", ";")):
                            sec_lines[idx] = f"{prev.rstrip('。.;；')}；更新/新增 {formatted}"
                        else:
                            sec_lines[idx] = f"{prev}、{formatted}"
                        merged_kb = True
                        break
                if not merged_kb:
                    ins = kb_end
                    while ins > kb_out_idx + 1 and not sec_lines[ins - 1].strip():
                        ins -= 1
                    for idx in range(kb_out_idx + 1, ins):
                        dm = re.match(r"^- \*\*(\d{4}-\d{2}-\d{2})\*\*", sec_lines[idx])
                        if dm and dm.group(1) > today:
                            ins = idx
                            break
                    sec_lines.insert(ins, kb_line)

    merged_all = lines[:sec_start] + sec_lines + lines[sec_end:]
    return "\n".join(merged_all).rstrip() + "\n"


def _update_year_weekly_index(personal_root: Path, monday: date, today: str) -> TrajectoryFileDiff | None:
    year_rel = f"weekly/{monday.year:04d}.md"
    month_stem = f"{monday.year:04d}-{monday.month:02d}"
    fp = personal_root / year_rel
    before = fp.read_text(encoding="utf-8", errors="replace") if fp.is_file() else ""
    if f"[[{month_stem}]]" in before:
        return None
    month_label = f"- [[{month_stem}]] — {calendar.month_name[monday.month]}"
    if before.strip():
        bumped = bump_frontmatter_updated(before, today)
        lines = bumped.splitlines()
        mr_idx = next((i for i, l in enumerate(lines) if l.strip().lower() == "## monthly reviews"), None)
        if mr_idx is not None:
            ins = mr_idx + 1
            while ins < len(lines) and not lines[ins].startswith("## "):
                ins += 1
            while ins > mr_idx + 1 and not lines[ins - 1].strip():
                ins -= 1
            lines.insert(ins, month_label)
            after = "\n".join(lines).rstrip() + "\n"
        else:
            after = bumped.rstrip() + f"\n{month_label}\n"
    else:
        after = (
            "---\n"
            f'title: "{monday.year} Weekly Reviews"\n'
            f'description: "{monday.year} 年按月整理的工作周报索引"\n'
            f"updated: {today}\n"
            "---\n\n"
            f"# {monday.year} Weekly Reviews\n\n"
            "## Monthly Reviews\n\n"
            f"{month_label}\n"
        )
    return TrajectoryFileDiff(
        namespace="personal",
        rel_path=year_rel,
        created=not fp.is_file(),
        before=before,
        after=after,
        diff=list(difflib.unified_diff(before.splitlines(), after.splitlines(), n=2, lineterm="")),
        reason=f"weekly-year-index:{month_stem}",
    )


def _merge_contact_frontmatter(text: str, new_names: list[str], today: str) -> str:
    fm, body = split_frontmatter(text)
    if not fm:
        return text
    m = re.search(r"(?m)^contacts\s*:\s*\[(.*?)\]\s*$", fm)
    if m:
        existing = [x.strip().strip("\"'") for x in m.group(1).split(",") if x.strip()]
        merged = list(existing)
        for n in new_names:
            if n not in merged:
                merged.append(n)
        quoted = ", ".join(f'"{_yaml_scalar(n, 80)}"' for n in merged)
        fm = fm[: m.start()] + f"contacts: [{quoted}]" + fm[m.end() :]
    if re.search(r"(?m)^verified\s*:", fm):
        fm = re.sub(r"(?m)^verified\s*:.*$", f"verified: {today}", fm, count=1)
    return bump_frontmatter_updated(fm + body, today)


def compile_trajectory_channel(
    *,
    trajectory_signals: dict,
    kb_written_refs: list[str],
    personal_root: Path | None,
    cairn_root: Path | None,
    session_date: str | None = None,
    enable_weekly: bool = True,
    enable_learning_profile: bool = True,
    enable_contacts: bool = True,
    existing_overrides: dict[str, str] | None = None,
) -> list[TrajectoryFileDiff]:
    diffs: list[TrajectoryFileDiff] = []
    overrides = dict(existing_overrides or {})
    today = session_date or iso_date()
    d = date.fromisoformat(today)

    def read_cur(ns: str, base: Path, rel: str) -> tuple[str, bool]:
        ref = f"{ns}:{rel}"
        if ref in overrides:
            return overrides[ref], True
        fp = base / rel
        if fp.is_file():
            return fp.read_text(encoding="utf-8", errors="replace"), True
        return "", False

    weekly_item = trajectory_signals.get("weekly_item") if isinstance(trajectory_signals.get("weekly_item"), dict) else None
    kb_stems = [Path(r.partition(":")[2]).stem for r in kb_written_refs if ":" in r]

    if enable_weekly and personal_root is not None and bool(weekly_item and weekly_item.get("eligible")):
        rel_path, iso_week, week_heading, month_heading, monday = week_bucket(d)
        before, existed = read_cur("personal", personal_root, rel_path)
        base_text = before if before.strip() else _initial_weekly_file(monday, month_heading)
        after = _upsert_weekly_section(
            base_text,
            iso_week=iso_week,
            week_heading=week_heading,
            month_heading=month_heading,
            today=today,
            weekly_item=weekly_item,
            kb_links=kb_stems,
        )
        if after != before:
            diffs.append(
                TrajectoryFileDiff(
                    namespace="personal",
                    rel_path=rel_path,
                    created=not existed,
                    before=before,
                    after=after,
                    diff=list(difflib.unified_diff(before.splitlines(), after.splitlines(), n=2, lineterm="")),
                    reason=f"weekly-upsert:{week_heading}",
                )
            )
            if not existed:
                yr_diff = _update_year_weekly_index(personal_root, monday, today)
                if yr_diff:
                    diffs.append(yr_diff)

    if enable_learning_profile and personal_root is not None:
        learning_state: dict[str, tuple[str, str, bool]] = {}
        for ln in (trajectory_signals.get("learning_notes") or []):
            if not isinstance(ln, dict) or not ln.get("insight"):
                continue
            slug = _kebab(str(ln.get("topic_slug") or ln.get("title") or "note"), max_len=50)
            if not slug:
                continue
            rel = f"learning/{slug}.md"
            if rel not in learning_state:
                b, ex = read_cur("personal", personal_root, rel)
                learning_state[rel] = (b, b, ex)
            orig_b, cur_t, ex = learning_state[rel]
            insight = str(ln["insight"]).strip()
            if insight in cur_t:
                continue
            if cur_t.strip():
                nxt = bump_frontmatter_updated(cur_t, today).rstrip() + f"\n\n- **[{today}]** {insight}\n"
            else:
                title = _yaml_scalar(str(ln.get("title") or slug), 100)
                desc = _yaml_scalar(str(ln.get("title") or slug), 80)
                nxt = (
                    f'---\ntitle: "{title}"\ndescription: "{desc}"\ntags: [learning]\nupdated: {today}\n---\n\n'
                    f"# {title}\n\n- **[{today}]** {insight}\n"
                )
            learning_state[rel] = (orig_b, nxt, ex)

        for rel, (orig_b, final_t, ex) in sorted(learning_state.items()):
            if final_t != orig_b:
                diffs.append(
                    TrajectoryFileDiff(
                        namespace="personal",
                        rel_path=rel,
                        created=not ex,
                        before=orig_b,
                        after=final_t,
                        diff=list(difflib.unified_diff(orig_b.splitlines(), final_t.splitlines(), n=2, lineterm="")),
                        reason=f"learning-note:{Path(rel).stem}",
                    )
                )

        prefs = [p for p in (trajectory_signals.get("profile_preferences") or []) if isinstance(p, dict) and p.get("rule")]
        if prefs:
            rel = "profile/preferences.md"
            before, existed = read_cur("personal", personal_root, rel)
            base_pref = before if before.strip() else f'---\ntitle: "Preferences"\nupdated: {today}\n---\n\n# Preferences\n'
            additions = []
            for p in prefs:
                rule = str(p["rule"]).strip()
                if rule and rule not in base_pref:
                    sec = str(p.get("section") or "General").strip()
                    additions.append(f"\n## {sec} ({today})\n\n- {rule}\n")
            if additions:
                after = bump_frontmatter_updated(base_pref, today).rstrip() + "\n" + "".join(additions)
                diffs.append(
                    TrajectoryFileDiff(
                        namespace="personal",
                        rel_path=rel,
                        created=not existed,
                        before=before,
                        after=after,
                        diff=list(difflib.unified_diff(before.splitlines(), after.splitlines(), n=2, lineterm="")),
                        reason="profile-preferences",
                    )
                )

    if enable_contacts and cairn_root is not None:
        contact_state: dict[str, tuple[str, str, bool]] = {}
        for sig in (trajectory_signals.get("contact_signals") or []):
            if not isinstance(sig, dict):
                continue
            names = [str(n).strip() for n in (sig.get("contacts") or []) if _is_valid_contact_name(str(n))]
            if not names:
                continue
            slug = _kebab(str(sig.get("area_slug") or sig.get("area_title") or ""), max_len=50)
            if not slug:
                continue
            rel = f"contacts/{slug}.md"
            if rel not in contact_state:
                b, ex = read_cur("cairn", cairn_root, rel)
                contact_state[rel] = (b, b, ex)
            orig_b, cur_t, ex = contact_state[rel]
            scope = str(sig.get("scope") or "").strip()
            raw_title = str(sig.get("area_title") or slug)
            title = _yaml_scalar(raw_title, 100)
            desc = _yaml_scalar(scope or f"External contacts for {raw_title}", 80)

            if cur_t.strip():
                if all(n in cur_t for n in names) and (not scope or scope in cur_t):
                    continue
                nxt = _merge_contact_frontmatter(cur_t, names, today).rstrip()
                nxt += f"\n\n- **[{today}]** Contacts: {', '.join(names)}" + (f" — {scope}" if scope else "") + "\n"
            else:
                quoted = ", ".join(f'"{_yaml_scalar(n, 80)}"' for n in names)
                nxt = (
                    "---\n"
                    f'title: "{title}"\n'
                    f'description: "{desc}"\n'
                    "tags: [contact, external]\n"
                    "sources: []\n"
                    "kind: external-contact\n"
                    f"contacts: [{quoted}]\n"
                    f"verified: {today}\n"
                    f"updated: {today}\n"
                    "---\n\n"
                    f"# {raw_title}\n\n"
                    f"- **Contacts**: {', '.join(names)}\n"
                    f"- **Scope**: {scope}\n"
                )
            if check_cairn_text_safety(nxt, orig_b):
                continue
            contact_state[rel] = (orig_b, nxt, ex)

        for rel, (orig_b, final_t, ex) in sorted(contact_state.items()):
            if final_t != orig_b:
                diffs.append(
                    TrajectoryFileDiff(
                        namespace="cairn",
                        rel_path=rel,
                        created=not ex,
                        before=orig_b,
                        after=final_t,
                        diff=list(difflib.unified_diff(orig_b.splitlines(), final_t.splitlines(), n=2, lineterm="")),
                        reason=f"external-contact:{Path(rel).stem}",
                    )
                )

    return diffs


def synthesize_growth_trajectory(
    *,
    personal_root: Path,
    llm: LLMClient,
    months: list[str] | None = None,
) -> dict:
    weekly_dir = personal_root / "weekly"
    done_dir = personal_root / "tasks" / "done"
    monthly_re = re.compile(r"^\d{4}-\d{2}\.md$")

    weekly_docs: dict[str, str] = {}
    if weekly_dir.is_dir():
        for fp in sorted(weekly_dir.glob("*.md")):
            if not monthly_re.match(fp.name):
                continue
            ym = fp.stem
            if months and ym not in months:
                continue
            weekly_docs[ym] = fp.read_text(encoding="utf-8", errors="replace")[:18_000]

    done_docs: dict[str, str] = {}
    if done_dir.is_dir():
        for fp in sorted(done_dir.glob("*.md")):
            ym = fp.stem[:7]
            if months and ym not in months:
                continue
            done_docs[fp.name] = fp.read_text(encoding="utf-8", errors="replace")[:10_000]

    if not weekly_docs and not done_docs:
        return {
            "period": "",
            "headline_themes": [],
            "key_milestones": [],
            "methodology_and_patterns": [],
            "profile_update_suggestions": {},
        }

    payload = {"weekly_notes": weekly_docs, "completed_tasks": done_docs}
    return llm.complete_json("growth", GROWTH_SUMMARY_PROMPT, json.dumps(payload, ensure_ascii=False)).data
