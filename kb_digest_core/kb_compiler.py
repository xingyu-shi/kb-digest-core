"""Shared KB change model, path/rendering helpers, and Phase B fail-closed cairn: Critic."""
from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .common import digest, utf8_head
from .guards import (
    bump_frontmatter_updated,
    split_frontmatter,
    validate_sanitized_markdown,
)
from .critic import LOCAL_CAIRN_CRITIC_POLICY, run_critic_llm
from .llm import LLMClient
from .prompts import (
    STAGE4_CRITIC_PROMPT,
    STAGE4_SANITIZE_PROMPT,
)
from .vault_index import VaultIndex

_SECURITY_HINT_RE = re.compile(
    r"(?i)(?:\b(?:rbac|bypass|cve|exploit|vuln|credential|secret|unpatched|auth(?:z|n)?|penetration|security)\b|漏洞|越权|绕过|鉴权|暴露|密钥|敏感|凭据)"
)


@dataclass
class KBFileChange:
    ref: str  # e.g. "cairn:projects/foo/..." or "personal:private/..."
    created: bool
    before: str
    after: str
    diff: list[str]
    applied_edits: int
    rejected_edits: list[str] = field(default_factory=list)
    source_facts: list[dict] = field(default_factory=list)
    critic_action: str = "keep"


def _slugify(raw: str, fallback: str, max_len: int = 60) -> str:
    """Strict kebab-case slug compliant with KEBAB_RE, breaking cleanly on hyphen boundaries."""
    slug = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")
    if len(slug) > max_len:
        cut = slug[:max_len]
        if "-" in cut and slug[max_len : max_len + 1] not in ("", "-"):
            head = cut.rsplit("-", 1)[0].strip("-")
            if len(head) >= max_len // 2:
                cut = head
        slug = cut.strip("-")
    if not slug:
        fb = re.sub(r"[^a-z0-9-]+", "-", fallback.lower()).strip("-")[:max_len].strip("-")
        slug = fb or f"note-{digest(raw.encode('utf-8'))[:8]}"
    return slug


def _yaml_scalar(raw: str, max_len: int) -> str:
    """Single-line YAML double-quoted scalar guaranteed <= max_len chars without backslash-escape bloat."""
    one_line = " ".join(str(raw or "").split()).replace("\\", "/").replace('"', "'")
    if len(one_line) > max_len:
        one_line = one_line[: max(1, max_len - 1)].rstrip() + "…"
    return one_line


def _validate_target_dir(ns: str, requested_dir: str | None, vault: VaultIndex) -> str | None:
    """Validate canonical target directory via `vault.validate_target_dir` (delegating to `KBStore`)."""
    return vault.validate_target_dir(ns, requested_dir)


def _resolve_create_dir(
    ns: str,
    requested_dir: str | None,
    vault: VaultIndex,
    sibling_refs: list[str] | None = None,
    *,
    security_hint: bool = False,
) -> str | None:
    """Resolve canonical topic directory for a new article (respecting AccessPolicy; returns None if forbidden)."""
    valid = _validate_target_dir(ns, requested_dir, vault)
    if valid:
        return valid
    existing = vault.list_topic_dirs().get(ns, [])
    existing_set = set(existing)
    if ns == "personal" and security_hint and "security" in existing_set:
        return "security"
    for ref in (sibling_refs or ()):
        if ref.startswith(f"{ns}:"):
            parent = Path(ref.partition(":")[2]).parent.as_posix()
            if parent and parent != ".":
                cand = _validate_target_dir(ns, parent, vault)
                if cand:
                    return cand
    if ns == "personal":
        if "private" in existing_set:
            return "private"
        if existing:
            return existing[0]
        return "private" if (vault.access_policy is None or vault.access_policy.allows_write(ns, "private")) else None
    if "research" in existing_set:
        return "research"
    if existing:
        return existing[0]
    return "notes" if (vault.access_policy is None or vault.access_policy.allows_write(ns, "notes")) else None


def _allocate_unique_create_ref(
    ns: str,
    target_dir: str,
    slug: str,
    vault: VaultIndex,
    existing_changes: dict[str, KBFileChange],
) -> str:
    """Never overwrite an existing file on `create` or `divert_to_personal` — disambiguate slug cleanly inside `target_dir`."""
    base_slug = _slugify(slug, "note", max_len=52)
    dir_prefix = target_dir.strip("/")
    for suffix in ("", "-2", "-3", "-4"):
        cand_slug = f"{base_slug}{suffix}"
        ref = f"{ns}:{dir_prefix}/{cand_slug}.md" if dir_prefix else f"{ns}:{cand_slug}.md"
        if ref in vault.texts or ref in existing_changes:
            continue
        if vault.store.exists(ref):
            continue
        return ref
    h = digest(f"{ns}:{dir_prefix}:{slug}:{len(existing_changes)}".encode("utf-8"))[:6]
    fallback_ref = (
        f"{ns}:{dir_prefix}/{base_slug[:45].rstrip('-')}-{h}.md"
        if dir_prefix
        else f"{ns}:{base_slug[:45].rstrip('-')}-{h}.md"
    )
    vault.store.exists(fallback_ref)
    return fallback_ref


def _clean_tag(raw: str, max_len: int = 32) -> str:
    """Clean kebab-case tag breaking strictly on hyphen word boundaries."""
    t = re.sub(r"[^a-z0-9-]+", "-", str(raw).lower()).strip("-")
    if len(t) > max_len:
        cut = t[:max_len]
        if "-" in cut and t[max_len : max_len + 1] not in ("", "-"):
            head = cut.rsplit("-", 1)[0].strip("-")
            if len(head) >= 4:
                cut = head
        t = cut.strip("-")
    return t


def _render_new_article(
    title: str,
    facts: list[dict],
    *,
    today: str,
    namespace: str = "cairn",
    target_dir: str = "",
    owner_name: str = "",
    see_also_stems: list[str] | None = None,
) -> str:
    """Render lint-compliant Obsidian Markdown (`description <= 80 chars`, `## Key Points`, `## See Also`)."""
    safe_title = _yaml_scalar(title or "Untitled Note", 120)
    raw_desc = (facts[0].get("subject") if facts else "") or title or "Knowledge note"
    safe_desc = _yaml_scalar(raw_desc, 80)
    tags: list[str] = []
    for f in facts:
        for ent in (f.get("subject_entities") or []):
            t = _clean_tag(str(ent), max_len=32)
            if t and t not in tags and len(tags) < 6:
                tags.append(t)
    if not tags:
        dir_parts = [p for p in target_dir.strip("/").split("/") if p and p not in ("projects", "patterns", "private")]
        tags = [_clean_tag(p, max_len=32) for p in dir_parts if p][:3]
        tags = [t for t in tags if t] or ["notes"]

    fm_lines = [
        "---",
        f'title: "{safe_title}"',
        f'description: "{safe_desc}"',
        f"tags: [{', '.join(tags)}]",
        "sources: []",
        f"updated: {today}",
    ]
    if namespace == "cairn" and owner_name and any(
        f.get("doc_role") in ("architecture-flow", "api", "db-schema", "operations-troubleshooting") for f in facts
    ):
        fm_lines.append(f'owners: ["{_yaml_scalar(owner_name, 80)}"]')
    fm_lines.append("---")

    heading_title = " ".join(str(title or "Untitled Note").split())
    body_lines = [f"# {heading_title}", "", "## Key Points", ""]
    detail_lines: list[str] = []
    refs: list[str] = []
    for f in facts:
        subj = str(f.get("subject") or "").strip()
        txt = str(f.get("fact") or "").strip()
        ep = str(f.get("epistemic_status") or f.get("status") or "verified")
        for s in (f.get("sources") or []):
            s_str = str(s).strip()
            if s_str and s_str not in refs:
                refs.append(s_str)
        if subj and len(txt) > 180:
            m_sent = re.search(r"^(.{25,140}?[。.!?；;])(?:\s|$)", txt)
            lead = m_sent.group(1).strip() if m_sent else (txt[:135].rstrip() + "…")
            if ep == "unverified":
                body_lines.append(f"> ⚠️ Unverified: **{subj}** — {lead}")
                detail_lines.append(f"### {subj}\n\n> ⚠️ Unverified: {txt}")
            else:
                body_lines.append(f"- **{subj}**: {lead}")
                detail_lines.append(f"### {subj}\n\n{txt}")
        elif ep == "unverified":
            body_lines.append(f"> ⚠️ Unverified: **{subj}**: {txt}" if subj else f"> ⚠️ Unverified: {txt}")
        else:
            body_lines.append(f"- **{subj}**: {txt}" if subj else f"- {txt}")

    if detail_lines:
        body_lines.extend(["", "## Details", ""])
        body_lines.extend(detail_lines)

    if refs:
        body_lines.extend(["", "## References", ""])
        for r in refs[:12]:
            body_lines.append(f"- {r}")

    related = [s for s in dict.fromkeys(see_also_stems or []) if s][:4]
    if related:
        body_lines.extend(["", "## See Also", ""])
        for stem in related:
            body_lines.append(f"- [[{stem}]]")

    return "\n".join(fm_lines) + "\n\n" + "\n".join(body_lines) + "\n"


def _ref_folder(ref: str) -> tuple[str, str]:
    ns, _, rel = ref.partition(":")
    parent = Path(rel).parent
    return ns, ("" if parent == Path(".") else parent.as_posix())


def _strip_frontmatter_owners(markdown_text: str) -> str:
    """Strip cairn-only `owners:` frontmatter lines when diverting a created article to `personal:`."""
    fm, body = split_frontmatter(markdown_text)
    if not fm:
        return markdown_text
    kept_lines = [ln for ln in fm.splitlines() if not re.match(r"^owners\s*:", ln)]
    return "\n".join(kept_lines) + "\n\n" + body.lstrip()


def run_stage4_cairn_critic(
    *,
    changes: dict[str, KBFileChange],
    vault: VaultIndex,
    llm: LLMClient,
    project_cwd: str,
    today: str,
) -> list[dict]:
    """Fail-closed KB-map-aware Stage 4 Critic over staged `cairn:` changes (mutates `changes`)."""
    critic_verdicts: list[dict] = []
    cairn_paths = [p for p in sorted(changes) if p.startswith("cairn:")]
    if not cairn_paths:
        return critic_verdicts

    critic_payload = []
    for p in cairn_paths:
        ch = changes[p]
        row_p: dict = {"path": p, "created": ch.created, "diff": "\n".join(ch.diff)}
        if not ch.created:
            row_p["existing_article_preview"] = utf8_head(ch.before, 16_000)
        critic_payload.append(row_p)
    critic_input = {
        "project_cwd": project_cwd,
        "personal_kb_index": vault.build_personal_index(),
        "personal_directories": vault.list_topic_dirs().get("personal", []),
        "cairn_changes": critic_payload,
    }
    cp = run_critic_llm(
        llm,
        LOCAL_CAIRN_CRITIC_POLICY.system_prompt(),
        critic_input,
        stage="critic",
    )
    raw_verdicts = cp.get("verdicts") if isinstance(cp.get("verdicts"), list) else []
    verdict_by_path: dict[str, dict] = {
        str(v.get("path")): v for v in raw_verdicts if isinstance(v, dict) and v.get("path")
    }
    for p in cairn_paths:
        v = verdict_by_path.get(p) or {
            "path": p,
            "action": "divert_to_personal",
            "divert_target": None,
            "reason": "critic-omitted-path-fail-closed",
        }
        critic_verdicts.append(v)
        va = v.get("action")
        dtgt = v.get("divert_target")
        if p not in changes:
            continue
        if va == "drop_redundant":
            del changes[p]
        elif va == "sanitize_in_place":
            ch = changes[p]
            s_msg = json.dumps({
                "path": p,
                "sanitize_instructions": v.get("sanitize_instructions") or v.get("reason") or "",
                "markdown": ch.after,
            }, ensure_ascii=False)
            sp = llm.complete_json("critic", STAGE4_SANITIZE_PROMPT, s_msg, retries=0).data
            sanitized = sp.get("sanitized_markdown")
            if isinstance(sanitized, str) and not validate_sanitized_markdown(ch.before, ch.after, sanitized, created=ch.created):
                if not ch.created and split_frontmatter(sanitized)[1] == split_frontmatter(ch.before)[1]:
                    del changes[p]
                else:
                    if not ch.created:
                        sanitized = bump_frontmatter_updated(sanitized, today)
                    if sanitized == ch.before:
                        del changes[p]
                    else:
                        ch.after = sanitized
                        ch.diff = list(difflib.unified_diff(ch.before.splitlines(), sanitized.splitlines(), n=2, lineterm=""))
                        ch.critic_action = "sanitize_in_place"
            else:
                va = "divert_to_personal"
        elif va != "keep":
            va = "divert_to_personal"

        if va == "divert_to_personal" and p in changes:
            ch = changes.pop(p)
            if "personal" not in vault.namespaces:
                continue
            slug = f"{Path(p.partition(':')[2]).stem}-private"
            divert_blob = f"{v.get('reason') or ''} {ch.after[:1200]}"
            divert_dir = _resolve_create_dir(
                "personal",
                v.get("divert_dir"),
                vault,
                None,
                security_hint=bool(_SECURITY_HINT_RE.search(divert_blob)),
            )
            if divert_dir is None:
                continue
            pers_ref = _allocate_unique_create_ref("personal", divert_dir, slug, vault, changes)
            if ch.created:
                if ch.source_facts:
                    h1_title = next((ln[2:].strip() for ln in ch.after.splitlines() if ln.startswith("# ")), Path(p.partition(":")[2]).stem)
                    md_text = _render_new_article(
                        h1_title,
                        ch.source_facts,
                        today=today,
                        namespace="personal",
                        target_dir=divert_dir,
                        owner_name="",
                    )
                else:
                    md_text = _strip_frontmatter_owners(ch.after)
                changes[pers_ref] = KBFileChange(
                    ref=pers_ref,
                    created=True,
                    before="",
                    after=md_text,
                    diff=list(difflib.unified_diff([], md_text.splitlines(), n=2, lineterm="")),
                    applied_edits=ch.applied_edits,
                    source_facts=ch.source_facts,
                    critic_action="divert_to_personal",
                )
            else:
                src_facts = ch.source_facts or [
                    {
                        "subject": Path(p.partition(":")[2]).stem,
                        "fact": "\n".join(ln[1:] for ln in ch.diff if ln.startswith("+") and not ln.startswith("+++")).strip() or ch.after[:2000],
                    }
                ]
                md_text = _render_new_article(
                    f"{Path(p.partition(':')[2]).stem} (private notes)",
                    src_facts,
                    today=today,
                    namespace="personal",
                    target_dir=divert_dir,
                )
                changes[pers_ref] = KBFileChange(
                    ref=pers_ref,
                    created=True,
                    before="",
                    after=md_text,
                    diff=list(difflib.unified_diff([], md_text.splitlines(), n=2, lineterm="")),
                    applied_edits=len(src_facts),
                    source_facts=ch.source_facts,
                    critic_action="divert_to_personal",
                )
    return critic_verdicts

