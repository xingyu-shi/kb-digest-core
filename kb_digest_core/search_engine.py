"""Unified Bounded Multi-Turn ReAct Search Engine & Shared Agentic Exploration Helpers.

Shared by:
  - Read-side `/kb` search (`kb_search(..., mode="fast" | "rerank" | "answer")`)
  - Write-side `agent_digest` (`ListFolderState`, `_format_list_folder_result`, `_format_search_in_kb_result`, `_resolve_canonical_ref`)

Architecture:
  - Phase 1 (Unanchored Progressive Exploration): starts with ONLY caller query and a
    hierarchical directory tree index (zero BM25F seeds upfront to avoid anchoring bias).
    Supports `list_folder` (full untruncated descriptions), `search_in_kb`, `read_article`,
    and `finish` inside a unified native `AgentRuntime` session (`run_agent_tool_session` / `arun_agent_tool_session`).
  - Phase 2 (Same-Session Orthogonal BM25F Delta Fusion): injects ONLY new BM25F hits not
    already read or selected in Phase 1 (with `[matched sections]`) into the SAME continuing
    chat session so already-read excerpts stay in memory and are never re-read.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agent_runtime import AgentRuntime, arun_agent_tool_session, run_agent_tool_session
from .llm import LLMClient, USAGE_KEYS
from .prompts import build_search_system_prompt
from .tool_protocol import (
    SEARCH_PHASE2_TOOL_REGISTRY,
    SEARCH_TOOL_REGISTRY,
    ToolCall,
    ToolExecutionResult,
    ToolLoopBudgets,
)
from .vault_index import VaultIndex

SINGLE_PASS_MAX_DOCS = 150
SINGLE_PASS_MAX_CHARS = 24_000
DEFAULT_MAX_READ_ARTICLES = 10
DEFAULT_READ_BUDGET_PER_ARTICLE = 16_000
MAX_TOTAL_READ_CHARS = 120_000
MAX_ANSWER_CHARS = 4_000
_BRACKET_REF_RE = re.compile(r"\[([a-z]+:[^\]\s]+)\]")


@dataclass(frozen=True)
class SearchBudgets:
    """Configurable anomaly circuit-breaker budgets for exploratory ReAct search and folder listing."""

    phase1_max_steps: int = 12
    phase2_max_steps: int = 6
    per_turn_timeout: float = 60.0
    deadline_seconds: float = 300.0
    max_folders_per_call: int = 8
    max_total_folders: int = 30
    max_list_docs_per_turn: int = 120
    # Pagination/listing limits (anomaly circuit-breakers)
    list_page_size: int = 50
    max_list_chars_per_turn: int = 24_000
    max_total_list_docs: int = 600
    max_actions_per_turn: int = 6
    max_search_in_kb_calls: int = 8
    max_read_articles: int = DEFAULT_MAX_READ_ARTICLES
    read_budget_per_article: int = DEFAULT_READ_BUDGET_PER_ARTICLE
    max_total_read_chars: int = MAX_TOTAL_READ_CHARS
    bm25_delta_limit: int = 16
    max_noop_streak: int = 3


def _add_usage(acc: dict[str, int], usage: dict[str, int] | None) -> None:
    if not isinstance(usage, dict):
        return
    for k in USAGE_KEYS:
        try:
            acc[k] += int(usage.get(k, 0) or 0)
        except (TypeError, ValueError):
            pass


def _collect_1hop_neighbors(
    vault: VaultIndex,
    seed_refs: list[str],
    *,
    exclude: set[str],
    namespace: str | None,
    limit: int,
) -> list[str]:
    prefix = f"{namespace}:" if namespace else ""
    counts: Counter = Counter()
    for s_ref in seed_refs:
        for nbr in vault.graph.get(s_ref, ()):
            if nbr in exclude or nbr not in vault.texts:
                continue
            if prefix and not nbr.startswith(prefix):
                continue
            counts[nbr] += 1
    return [r for r, _ in counts.most_common(limit)]


def _build_related_list(
    vault: VaultIndex,
    top_hits: list[dict[str, Any]],
    *,
    hit_refs: set[str],
    namespace: str | None,
    score_by_ref: dict[str, float],
    limit: int,
) -> list[dict[str, Any]]:
    if limit <= 0 or not top_hits:
        return []
    prefix = f"{namespace}:" if namespace else ""
    nbr_via: dict[str, list[str]] = defaultdict(list)
    nbr_rank: dict[str, float] = {}
    for idx, seed in enumerate(top_hits[:3]):
        s_ref = str(seed["ref"])
        s_sc = float(seed.get("score") or max(1.0, 10.0 - idx * 2.0))
        for nbr in vault.graph.get(s_ref, ()):
            if nbr in hit_refs or nbr not in vault.texts:
                continue
            if prefix and not nbr.startswith(prefix):
                continue
            nbr_via[nbr].append(s_ref)
            combined = 0.45 * s_sc + score_by_ref.get(nbr, 0.0)
            if combined > nbr_rank.get(nbr, -1.0):
                nbr_rank[nbr] = combined
    out: list[dict[str, Any]] = []
    for nbr, rsc in sorted(nbr_rank.items(), key=lambda x: (-x[1], x[0]))[:limit]:
        ns, _, _ = nbr.partition(":")
        out.append({
            "ref": nbr,
            "path": vault.location_of(nbr),
            "namespace": ns,
            "via": nbr_via[nbr],
            "score": round(rsc, 3),
            "summary": vault.summaries.get(nbr, ""),
            "bytes": len(vault.texts[nbr].encode("utf-8")),
        })
    return out


def _resolve_canonical_ref(
    raw_ref: str,
    vault: VaultIndex,
    allowed_refs: set[str],
    *,
    prefix: str = "",
) -> str | None:
    """Resolve exact ref, `.md`-omitted ref, or unique bare stem strictly within `allowed_refs` and `vault.texts`."""
    cand = str(raw_ref or "").strip().strip("[]`")
    if not cand:
        return None
    if cand in allowed_refs and cand in vault.texts and (not prefix or cand.startswith(prefix)):
        return cand
    if not cand.endswith(".md"):
        cand_md = f"{cand}.md"
        if cand_md in allowed_refs and cand_md in vault.texts and (not prefix or cand_md.startswith(prefix)):
            return cand_md
    if ":" not in cand:
        stem = cand.removesuffix(".md")
        matches = [
            r for r in allowed_refs
            if r in vault.texts and (not prefix or r.startswith(prefix)) and Path(r.split(":", 1)[1]).stem == stem
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _validate_grounded_answer(
    raw_data: dict[str, Any],
    read_refs: list[str],
    already_read: dict[str, dict[str, Any]],
    vault: VaultIndex | None = None,
) -> tuple[str, bool, list[str]]:
    """Strict grounding guard: accept answers ONLY when citing at least one actually-read excerpt."""
    raw_answer = str(raw_data.get("answer") or "").strip()
    if not raw_answer or not read_refs:
        return "", False, []
    read_set = set(already_read.keys())
    raw_cits = raw_data.get("citations") if isinstance(raw_data.get("citations"), list) else []
    stem_to_read: dict[str, list[str]] = defaultdict(list)
    for r_ref in read_set:
        stem_to_read[Path(r_ref.split(":", 1)[1]).stem].append(r_ref)

    def _resolve_read(val: str) -> str | None:
        if vault is not None:
            return _resolve_canonical_ref(val, vault, read_set)
        cs = str(val or "").strip().strip("[]`")
        if cs in read_set:
            return cs
        if not cs.endswith(".md") and f"{cs}.md" in read_set:
            return f"{cs}.md"
        if ":" not in cs and len(stem_to_read.get(cs.removesuffix(".md"), ())) == 1:
            return stem_to_read[cs.removesuffix(".md")][0]
        return None

    valid_cits: list[str] = []
    for c in raw_cits:
        resolved = _resolve_read(str(c))
        if resolved and resolved not in valid_cits:
            valid_cits.append(resolved)
    for m in _BRACKET_REF_RE.finditer(raw_answer):
        resolved = _resolve_read(m.group(1))
        if resolved and resolved not in valid_cits:
            valid_cits.append(resolved)
    for r_ref in read_refs:
        no_ext = r_ref.removesuffix(".md")
        if (r_ref in raw_answer or no_ext in raw_answer) and r_ref not in valid_cits:
            valid_cits.append(r_ref)
    if not valid_cits:
        return "", False, []
    return raw_answer[:MAX_ANSWER_CHARS], bool(raw_data.get("answer_sufficient", False)), valid_cits


def _normalize_matches(
    raw_matches: Any,
    vault: VaultIndex,
    allowed_refs: set[str],
    fast_by_ref: dict[str, dict[str, Any]],
    *,
    top_k: int,
    include_snippet: bool,
    snippet_budget: int,
    effective_query: str,
) -> tuple[list[dict[str, Any]], set[str]]:
    hits: list[dict[str, Any]] = []
    seen_hits: set[str] = set()
    if not isinstance(raw_matches, list):
        return hits, seen_hits
    for row in raw_matches:
        if not isinstance(row, dict):
            continue
        ref = _resolve_canonical_ref(str(row.get("ref") or ""), vault, allowed_refs)
        if not ref or ref in seen_hits:
            continue
        seen_hits.add(ref)
        reason = " ".join(str(row.get("reason") or "").split())[:160]
        base_hit = fast_by_ref.get(ref)
        ns, _, _ = ref.partition(":")
        item: dict[str, Any] = {
            "ref": ref,
            "path": vault.location_of(ref),
            "namespace": ns,
            "score": base_hit["score"] if base_hit else 0.0,
            "coverage": base_hit["coverage"] if base_hit else 0.0,
            "reason": reason,
            "summary": vault.summaries.get(ref, ""),
            "matched_sections": base_hit["matched_sections"] if base_hit else [],
            "outline": vault.article_outline(ref),
            "bytes": len(vault.texts[ref].encode("utf-8")),
        }
        if include_snippet:
            item["snippet"] = (
                base_hit["snippet"]
                if (base_hit and "snippet" in base_hit)
                else vault.top_sections_view(ref, effective_query, budget_bytes=snippet_budget)
            )
        hits.append(item)
        if len(hits) >= top_k:
            break
    return hits, seen_hits


@dataclass
class ListFolderState:
    """Per-session pagination cursor and listing counters for `list_folder`."""

    cursors: dict[str, int] = field(default_factory=dict)
    listed_order: list[str] = field(default_factory=list)
    total_docs_emitted: int = 0


@dataclass
class _DocBlock:
    fk: str
    offset: int
    total: int
    is_mixed_direct: bool
    refs: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    after_lines: list[str] = field(default_factory=list)


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _parse_list_folder_requests(
    requested_folders: Any,
    top_level_offset: Any,
    max_per_call: int,
) -> tuple[list[tuple[str, int]], int]:
    """Parse string or `{"key": ..., "offset": N}` folder requests (backward compatible)."""
    if isinstance(requested_folders, str):
        raw_items: list[Any] = [requested_folders] if requested_folders.strip() else []
    elif isinstance(requested_folders, list):
        raw_items = requested_folders
    else:
        return [], 0

    parsed: list[tuple[str, int]] = []
    for item in raw_items:
        if isinstance(item, str):
            key = item.strip()
            if not key:
                continue
            off = 0
            if isinstance(top_level_offset, dict):
                if key in top_level_offset:
                    off = _safe_nonneg_int(top_level_offset[key])
                elif key.rstrip("/") in top_level_offset:
                    off = _safe_nonneg_int(top_level_offset[key.rstrip("/")])
            elif top_level_offset is not None:
                off = _safe_nonneg_int(top_level_offset)
            parsed.append((key, off))
        elif isinstance(item, dict):
            key = str(item.get("key") or item.get("folder") or "").strip()
            if not key:
                continue
            off = _safe_nonneg_int(item.get("offset", 0))
            parsed.append((key, off))

    cap = max(1, int(max_per_call))
    extra = max(0, len(parsed) - cap)
    return parsed[:cap], extra


def _format_immediate_subfolders(
    vault: VaultIndex,
    base_key: str,
    child_leaves: list[str],
    groups: dict[str, list[str]],
) -> list[str]:
    """Summarize immediate child folders under `base_key`, collapsing single-child chains."""
    child_prefix = base_key if base_key.endswith(":") else base_key + "/"
    grouped: dict[str, list[str]] = defaultdict(list)
    for leaf in child_leaves:
        if not leaf.startswith(child_prefix):
            continue
        seg = leaf[len(child_prefix):].split("/", 1)[0]
        if seg:
            grouped[f"{child_prefix}{seg}"].append(leaf)

    lines: list[str] = []
    for child_group_key in sorted(grouped):
        sub_leaves = sorted(grouped[child_group_key])
        if len(sub_leaves) == 1:
            only_leaf = sub_leaves[0]
            lines.append(vault.format_folder_summary(only_leaf, groups[only_leaf]))
        else:
            sub_refs: list[str] = []
            for lf in sub_leaves:
                sub_refs.extend(groups[lf])
            if child_group_key in sub_leaves:
                direct_n = len(groups[child_group_key])
                cnt_lbl = f"{len(sub_refs)} docs: {direct_n} direct + {len(sub_leaves) - 1} subfolders"
                disp = child_group_key
            else:
                cnt_lbl = f"{len(sub_refs)} docs in {len(sub_leaves)} subfolders"
                disp = f"{child_group_key}/"
            lines.append(
                vault.format_folder_summary(
                    child_group_key,
                    sub_refs,
                    count_label=cnt_lbl,
                    display_key=disp,
                )
            )
    return lines


def _format_list_folder_result(
    vault: VaultIndex,
    requested_folders: Any,
    groups: dict[str, list[str]],
    state: ListFolderState,
    seen_refs: set[str],
    budgets: SearchBudgets,
    *,
    top_level_offset: Any = None,
) -> tuple[str, int, str]:
    """Paginated, fair-share `list_folder` supporting nested prefixes, mixed folders, size hints, and RBAC-safe suggestions.

    Returns `(obs, progress_delta, detail)`.
    """
    requests, extra_ignored = _parse_list_folder_requests(
        requested_folders,
        top_level_offset,
        budgets.max_folders_per_call,
    )
    if not requests:
        return (
            'TOOL OBSERVATION (list_folder): No folders provided. Supply exact folder keys, parent prefixes, or {"key": "...", "offset": N}.',
            0,
            "empty",
        )

    if state.total_docs_emitted >= budgets.max_total_list_docs:
        obs = (
            "TOOL OBSERVATION (list_folder)\n"
            f"Session listing budget reached ({state.total_docs_emitted} docs listed). No further list_folder expansion.\n"
            'Use search_in_kb (scope with "folder") or finish.'
        )
        return obs, 0, "session_doc_cap"

    # Build ordered output slots: either a static list of lines or a `_DocBlock` index.
    slots: list[tuple[str, Any]] = []
    doc_blocks: list[_DocBlock] = []
    static_chars = 0
    nav_progress = 0
    unknown_count = 0
    seen_targets: set[tuple[str, str, int]] = set()

    def _add_static(lines_list: list[str]) -> None:
        nonlocal static_chars
        slots.append(("static", lines_list))
        for ln in lines_list:
            static_chars += len(ln) + 1

    def _add_doc_block(blk: _DocBlock) -> None:
        nonlocal static_chars
        idx = len(doc_blocks)
        doc_blocks.append(blk)
        slots.append(("doc", idx))
        for ln in blk.after_lines:
            static_chars += len(ln) + 1

    for raw_key, offset in requests:
        matched = vault.resolve_folder_keys(raw_key, groups)
        if not matched:
            unknown_count += 1
            closest = vault.suggest_closest_folders(raw_key, groups, limit=3)
            msg = f'Unknown folder key "{raw_key}".'
            if closest:
                msg += f" Closest: {', '.join(closest)}."
            _add_static([msg])
            continue

        req_norm = raw_key if raw_key.endswith(":") else raw_key.rstrip("/")
        targets: list[tuple[str, bool, list[str]]] = []
        if ":" in req_norm:
            has_direct = req_norm in groups
            child_leaves = [k for k in matched if k != req_norm]
            targets.append((req_norm, has_direct, child_leaves))
        else:
            by_ns: dict[str, list[str]] = defaultdict(list)
            for k in matched:
                by_ns[k.partition(":")[0]].append(k)
            for ns in sorted(by_ns):
                ns_base = f"{ns}:{req_norm}" if req_norm else f"{ns}:"
                ns_matched = by_ns[ns]
                has_direct = ns_base in ns_matched
                child_leaves = [k for k in ns_matched if k != ns_base]
                targets.append((ns_base, has_direct, child_leaves))

        for base_key, has_direct, child_leaves in targets:
            if has_direct and not child_leaves:
                kind = "leaf"
            elif not has_direct and child_leaves:
                kind = "parent"
            else:
                kind = "mixed"
            dedup_sig = (kind, base_key, offset)
            if dedup_sig in seen_targets:
                continue
            seen_targets.add(dedup_sig)

            if kind == "leaf":
                total = len(groups[base_key])
                if offset >= total:
                    _add_static([f"[{base_key}] offset {offset} ≥ total {total} · nothing more. Folder fully listed."])
                else:
                    _add_doc_block(_DocBlock(fk=base_key, offset=offset, total=total, is_mixed_direct=False))
            elif kind == "parent":
                total_desc = sum(len(groups[k]) for k in child_leaves)
                if total_desc <= budgets.list_page_size and offset == 0:
                    for lf in child_leaves:
                        lf_sig = ("leaf", lf, 0)
                        if lf_sig in seen_targets:
                            continue
                        seen_targets.add(lf_sig)
                        _add_doc_block(_DocBlock(fk=lf, offset=0, total=len(groups[lf]), is_mixed_direct=False))
                else:
                    sub_lines = _format_immediate_subfolders(vault, base_key, child_leaves, groups)
                    disp_parent = base_key if base_key.endswith(":") else f"{base_key}/"
                    block_lines = [
                        f"[{disp_parent}] {total_desc} docs in {len(sub_lines)} subfolders (too many to expand; request a subfolder key)"
                    ]
                    if offset > 0:
                        block_lines.append("(Parent folder cannot be paginated directly; request a subfolder key.)")
                    block_lines.extend(sub_lines)
                    _add_static(block_lines)
                    nav_progress += 1
            else:
                total = len(groups[base_key])
                after: list[str] = []
                if offset == 0:
                    sub_lines = _format_immediate_subfolders(vault, base_key, child_leaves, groups)
                    after = [f"Subfolders of {base_key}:", *sub_lines]
                    nav_progress += 1
                if offset >= total:
                    out_st = [f"[{base_key}] direct docs offset {offset} ≥ total {total} · nothing more. Folder direct docs fully listed."]
                    if after:
                        out_st.extend(after)
                    _add_static(out_st)
                else:
                    _add_doc_block(
                        _DocBlock(
                            fk=base_key,
                            offset=offset,
                            total=total,
                            is_mixed_direct=True,
                            after_lines=after,
                        )
                    )

    # Pre-format paginated entries for every DocBlock
    for blk in doc_blocks:
        refs_slice, total = vault.list_articles(blk.fk, offset=blk.offset, limit=budgets.list_page_size, groups=groups)
        blk.total = total
        blk.refs = refs_slice
        blk.lines = [
            "- "
            + vault.format_catalog_entry(
                ref,
                max_desc=320,
                include_outline_if_short=True,
                include_size_hint=True,
                mark_truncation=True,
            )
            for ref in refs_slice
        ]

    # Fair-share round-robin allocation across all DocBlocks
    alloc = [0] * len(doc_blocks)
    remaining_session_docs = max(0, budgets.max_total_list_docs - state.total_docs_emitted)
    turn_doc_budget = min(budgets.max_list_docs_per_turn, remaining_session_docs)
    avail_doc_chars = max(0, budgets.max_list_chars_per_turn - static_chars)
    used_docs = 0
    used_chars = 0
    while doc_blocks and used_docs < turn_doc_budget:
        progressed = False
        for i, blk in enumerate(doc_blocks):
            if used_docs >= turn_doc_budget:
                break
            cur = alloc[i]
            if cur >= len(blk.lines):
                continue
            line_cost = len(blk.lines[cur]) + 1 + (80 if cur == 0 else 0)
            if (used_docs > 0 or static_chars > 0) and used_chars + line_cost > avail_doc_chars:
                if not (used_docs == 0 and avail_doc_chars > 0):
                    continue
            alloc[i] = cur + 1
            used_docs += 1
            used_chars += line_cost
            progressed = True
        if not progressed:
            break

    # Render slots in original order and update state ONLY for folders that emitted docs
    out_lines: list[str] = []
    emitted_folders: list[str] = []
    total_emitted_this_turn = 0
    unshown_count = 0
    for slot_kind, payload in slots:
        if slot_kind == "static":
            out_lines.extend(payload)
            continue
        i = int(payload)
        blk = doc_blocks[i]
        k = alloc[i]
        if k == 0:
            unshown_count += 1
            out_lines.append(f"[{blk.fk}] not shown this turn (turn budget exhausted). Cursor unchanged; re-request it.")
        else:
            start_1 = blk.offset + 1
            end_1 = blk.offset + k
            is_end = end_1 >= blk.total
            prefix_lbl = "direct docs" if blk.is_mixed_direct else "docs"
            end_lbl = "end of direct docs" if blk.is_mixed_direct else "end of folder"
            tail = end_lbl if is_end else f"next_offset={end_1}"
            out_lines.append(f"[{blk.fk}] {prefix_lbl} {start_1}–{end_1} of {blk.total} · {tail}")
            out_lines.extend(blk.lines[:k])

            state.total_docs_emitted += k
            state.cursors[blk.fk] = max(state.cursors.get(blk.fk, 0), end_1)
            if blk.fk not in state.listed_order:
                state.listed_order.append(blk.fk)
            seen_refs.update(blk.refs[:k])
            emitted_folders.append(blk.fk)
            total_emitted_this_turn += k

            if len(doc_blocks) == 1 and not is_end:
                out_lines.append(
                    f'Hint: more docs remain. Request {{"key":"{blk.fk}","offset":{end_1}}} for the next page, or use search_in_kb.'
                )
        if blk.after_lines:
            out_lines.extend(blk.after_lines)

    if len(doc_blocks) > 1 and any(alloc[i] < len(blk.lines) for i, blk in enumerate(doc_blocks)):
        out_lines.append(f"Per-turn budget shared across {len(doc_blocks)} folders; use offset to continue any of them.")
    if extra_ignored > 0:
        out_lines.append(f"(Ignored {extra_ignored} extra folder request(s); max {budgets.max_folders_per_call} per call.)")

    obs = "TOOL OBSERVATION (list_folder)\n" + "\n".join(out_lines)
    delta = total_emitted_this_turn + nav_progress
    detail_parts = []
    if emitted_folders:
        detail_parts.append(f"folders={emitted_folders}")
    if total_emitted_this_turn:
        detail_parts.append(f"docs={total_emitted_this_turn}")
    if nav_progress:
        detail_parts.append(f"subfolders={nav_progress}")
    if unshown_count:
        detail_parts.append(f"deferred={unshown_count}")
    if unknown_count:
        detail_parts.append(f"unknown={unknown_count}")
    detail = " ".join(detail_parts) if detail_parts else "no_progress"
    return obs, delta, detail


def _format_search_in_kb_result(
    vault: VaultIndex,
    query: str,
    folder_prefix: str,
    namespace: str | None,
    seen_queries: set[tuple[str, str]],
    seen_refs: set[str],
    *,
    top_k: int = 8,
) -> tuple[str, int, str]:
    q_clean = " ".join(str(query or "").split())[:200]
    f_clean = str(folder_prefix or "").strip()
    if not q_clean:
        return "TOOL OBSERVATION (search_in_kb): Empty query provided.", 0, "empty"
    sig = (q_clean.casefold(), f_clean.casefold())
    if sig in seen_queries:
        return f"TOOL OBSERVATION (search_in_kb): Duplicate search ({q_clean!r}, folder={f_clean!r}) already returned above.", 0, "dup"
    seen_queries.add(sig)
    hits = vault.search_in_folder(q_clean, folder_prefix=f_clean, namespace=namespace, top_k=top_k, snippet_budget=320)
    if not hits:
        return f"TOOL OBSERVATION (search_in_kb): 0 lexical hits for {q_clean!r}" + (f" inside {f_clean!r}." if f_clean else "."), 1, f"q={q_clean[:40]} hits=0"
    lines = [f"TOOL OBSERVATION (search_in_kb for {q_clean!r}" + (f" in {f_clean}" if f_clean else "") + f": {len(hits)} hits):"]
    for h in hits:
        ref = h["ref"]
        seen_refs.add(ref)
        msec = f" [matched sections: {'; '.join(h['matched_sections'][:2])}]" if h.get("matched_sections") else ""
        snip = " ".join(str(h.get("snippet") or "").split())[:200]
        lines.append(f"- {ref} (score={h['score']}, cov={h['coverage']}) | {h['summary'][:240]}{msec}" + (f"\n  snippet: {snip}" if snip else ""))
    return "\n".join(lines), len(hits), f"q={q_clean[:40]} hits={len(hits)}"


def _format_read_article_result(
    vault: VaultIndex,
    requested_refs: Any,
    focus: str,
    effective_query: str,
    namespace: str | None,
    already_read: dict[str, dict[str, Any]],
    read_order: list[str],
    seen_refs: set[str],
    budgets: SearchBudgets,
    counters: dict[str, int],
) -> tuple[str, int, str]:
    """Read focused excerpts with strict `already_read` deduplication (never re-reads any article)."""
    prefix = f"{namespace}:" if namespace else ""
    if not isinstance(requested_refs, list) or not requested_refs:
        return "TOOL OBSERVATION (read_article): No refs provided.", 0, "empty"

    blocks: list[str] = []
    newly_read = 0
    dups = 0
    all_vault_refs = set(vault.texts.keys())
    for raw_r in requested_refs[: max(1, budgets.max_read_articles)]:
        raw_clean = str(raw_r or "").strip().strip("[]`")
        if not raw_clean:
            continue
        resolved = _resolve_canonical_ref(raw_clean, vault, all_vault_refs, prefix=prefix)
        ref = resolved or raw_clean
        if ref in already_read:
            dups += 1
            counters["duplicate_read_blocks"] += 1
            blocks.append(f"ALREADY READ [{ref}] earlier in this conversation — reuse that excerpt above; do NOT re-read.")
            continue
        if resolved is None:
            blocks.append(f"NOT FOUND [{ref}] — copy an exact ref returned by the engine.")
            continue
        if len(already_read) >= budgets.max_read_articles:
            blocks.append(f"SKIPPED [{ref}] — max_read_articles ({budgets.max_read_articles}) reached; finish using read excerpts.")
            continue
        rem_chars = budgets.max_total_read_chars - counters["read_chars"]
        if rem_chars <= 400:
            blocks.append(f"SKIPPED [{ref}] — read character budget exhausted; finish using read excerpts.")
            continue
        per_budget = min(budgets.read_budget_per_article, rem_chars)
        try:
            rd = vault.read_focused(ref, focus=(focus or effective_query), budget_bytes=per_budget)
        except ValueError:
            blocks.append(f"NOT FOUND [{ref}].")
            continue
        body_text = rd["body"].strip()
        if not body_text:
            blocks.append(f"EMPTY [{ref}].")
            continue
        already_read[ref] = rd
        read_order.append(ref)
        seen_refs.add(ref)
        newly_read += 1
        counters["read_chars"] += len(body_text)
        counters["read_bytes"] += len(body_text.encode("utf-8"))
        counters["full_source_bytes"] += int(rd["bytes"])
        hdr = f"--- EXCERPT [{ref}] (total_bytes={rd['bytes']}, truncated={rd['truncated']}) ---"
        blocks.append(f"{hdr}\n{body_text}")

    obs = "TOOL OBSERVATION (read_article):\n" + "\n\n".join(blocks)
    return obs, newly_read, f"new={newly_read} dup={dups}"


def kb_search(
    vault: VaultIndex,
    query: str,
    *,
    mode: str = "fast",
    namespace: str | None = None,
    extra_terms: list[str] | None = None,
    top_k: int = 8,
    include_related: bool = True,
    related_limit: int = 5,
    include_snippet: bool = True,
    snippet_budget: int = 700,
    llm: LLMClient | None = None,
    max_read_articles: int = DEFAULT_MAX_READ_ARTICLES,
    read_budget_per_article: int = DEFAULT_READ_BUDGET_PER_ARTICLE,
    budgets: SearchBudgets | None = None,
    runtime: str | AgentRuntime = "auto",
) -> dict[str, Any]:
    """Unified KB search supporting `fast` (BM25F), `rerank` (bounded ReAct + BM25F delta), and `answer` (grounded synthesis)."""
    clean_mode = mode if mode in ("fast", "rerank", "answer") else "fast"
    clean_terms = [t.strip() for t in (extra_terms or []) if isinstance(t, str) and t.strip()]
    effective_query = (query.strip() + " " + " ".join(clean_terms)).strip() if clean_terms else query.strip()

    fast_res = vault.search(
        effective_query,
        namespace=namespace,
        top_k=max(top_k, 12),
        include_related=include_related,
        related_limit=related_limit,
        include_snippet=include_snippet,
        snippet_budget=snippet_budget,
    )

    if clean_mode == "fast" or llm is None:
        out: dict[str, Any] = {
            **fast_res,
            "query": query,
            "hits": fast_res["hits"][:top_k],
            "mode": "fast",
            "llm_used": False,
            "catalog_stage": "lexical_only",
            "progressive_folders_loaded": [],
        }
        if clean_mode != "fast" and llm is None:
            out["llm_fallback"] = True
            out["llm_error"] = "llm_unavailable"
        return out

class _SearchSessionCtx:
    """Shared state and Phase 1 -> Phase 2 delta transition logic for `kb_search` and `akb_search`."""

    def __init__(
        self,
        vault: VaultIndex,
        query: str,
        *,
        clean_mode: str,
        effective_query: str,
        fast_res: dict[str, Any],
        namespace: str | None,
        top_k: int,
        include_related: bool,
        related_limit: int,
        include_snippet: bool,
        snippet_budget: int,
        eff_budgets: SearchBudgets,
    ):
        self.vault = vault
        self.query = query
        self.clean_mode = clean_mode
        self.effective_query = effective_query
        self.fast_res = fast_res
        self.namespace = namespace
        self.top_k = top_k
        self.include_related = include_related
        self.related_limit = related_limit
        self.include_snippet = include_snippet
        self.snippet_budget = snippet_budget
        self.eff_budgets = eff_budgets
        self.t_start = time.monotonic()
        self.deadline = self.t_start + max(5.0, float(eff_budgets.deadline_seconds))
        self.usage_acc: dict[str, int] = {k: 0 for k in USAGE_KEYS}
        self.calls_made: list[str] = []
        self.actions_log: list[dict[str, Any]] = []
        self.stage_name = "search_answer" if clean_mode == "answer" else "search_route"

        prefix = f"{namespace}:" if namespace else ""
        doc_count, total_chars = vault.compact_catalog_stats(namespace)
        is_small_kb = doc_count <= SINGLE_PASS_MAX_DOCS and total_chars <= SINGLE_PASS_MAX_CHARS
        self.catalog_stage = "single_pass" if is_small_kb else "react_progressive"
        self.folder_map_text, self.groups = vault.build_folder_directory_index(namespace)
        self.list_state = ListFolderState()
        self.seen_queries: set[tuple[str, str]] = set()
        self.seen_refs: set[str] = set()
        self.already_read: dict[str, dict[str, Any]] = {}
        self.read_order: list[str] = []
        self.read_counters = {"read_chars": 0, "read_bytes": 0, "full_source_bytes": 0, "duplicate_read_blocks": 0}
        self.search_calls = 0

        if is_small_kb:
            scoped_all = [r for r in sorted(vault.texts) if not prefix or r.startswith(prefix)]
            self.seen_refs.update(scoped_all)
            cat_lines = [vault.format_catalog_entry(r, max_desc=300, include_outline_if_short=True) for r in scoped_all]
            self.initial_msg = (
                f"mode: {clean_mode}\nrequested_top_k: {top_k}\nmax_read_articles: {eff_budgets.max_read_articles}\n\n"
                f"=== CALLER QUERY ===\n{effective_query}\n=== END QUERY ===\n\n"
                f"=== KB CATALOG ({len(scoped_all)} articles) ===\n" + "\n".join(cat_lines) + "\n=== END CATALOG ===\n\n"
                "Call `read_article` or `finish`."
            )
        else:
            # Phase 1 is 100% UNANCHORED: zero BM25F seeds upfront!
            self.initial_msg = (
                f"mode: {clean_mode}\nrequested_top_k: {top_k}\nmax_read_articles: {eff_budgets.max_read_articles}\n\n"
                f"=== CALLER QUERY ===\n{effective_query}\n=== END QUERY ===\n\n"
                f"=== HIERARCHICAL FOLDER DIRECTORY INDEX ({len(self.groups)} folders, {doc_count} docs) ===\n{self.folder_map_text}\n=== END FOLDERS ===\n\n"
                "Explore independently to find the best article(s). Call `list_folder`, `search_in_kb`, `read_article`, or `finish`."
            )

        self.phase1_steps = 0
        self.phase2_steps = 0
        self.phase1_finished = False
        self.phase1_data: dict[str, Any] = {}
        self.phase1_match_refs: list[str] = []
        self.final_data: dict[str, Any] = {}
        self.stop_reason = "completed"
        self.llm_error: str | None = None
        self.sess_runtime = ""
        self.sess_native = True
        self.bm25_delta_refs: set[str] = set()
        self.bm25_delta_lines: list[str] = []
        self.schema_repairs = 0
        self.cur_phase = 1
        self.phase2_entered = False
        self.p1_native_calls = 0
        self.p2_native_calls = 0
        self.fast_by_ref = {h["ref"]: h for h in fast_res["hits"]}
        self.score_by_ref = {h["ref"]: float(h.get("score") or 0.0) for h in fast_res["hits"]}

    def active_registry(self):
        return SEARCH_TOOL_REGISTRY if self.cur_phase == 1 else SEARCH_PHASE2_TOOL_REGISTRY

    def prepare_phase2(self, p1_ok: bool, p1_payload: dict[str, Any]) -> tuple[bool, str]:
        if p1_ok:
            self.phase1_finished = True
            self.phase1_data = dict(p1_payload)
        p1_has_match = bool(self.phase1_data.get("has_relevant_match", False))
        p1_hits, p1_hit_refs = _normalize_matches(
            self.phase1_data.get("matches") if p1_has_match else [],
            self.vault,
            self.seen_refs,
            self.fast_by_ref,
            top_k=self.top_k,
            include_snippet=False,
            snippet_budget=self.snippet_budget,
            effective_query=self.effective_query,
        )
        self.phase1_match_refs = [h["ref"] for h in p1_hits]

        self.bm25_delta_refs.clear()
        self.bm25_delta_lines.clear()
        for h in self.fast_res["hits"][: self.eff_budgets.bm25_delta_limit]:
            if self.fast_res["confidence"] == "none" and not (
                float(h.get("score") or 0.0) >= 16.0 and float(h.get("coverage") or 0.0) >= 0.25
            ):
                continue
            ref = str(h["ref"])
            if ref in self.already_read or ref in p1_hit_refs:
                continue
            self.bm25_delta_refs.add(ref)
            self.seen_refs.add(ref)
            entry = self.vault.format_catalog_entry(ref, max_desc=300, include_outline_if_short=True)
            msecs = h.get("matched_sections") or []
            msec_part = f" [matched sections: {'; '.join(msecs[:2])}]" if msecs else ""
            self.bm25_delta_lines.append(f"- {entry}{msec_part} (bm25={h.get('score')}, cov={h.get('coverage')})")

        p1_ans_text, _, p1_cits = _validate_grounded_answer(self.phase1_data, self.read_order, self.already_read, vault=self.vault)
        can_fast_exit = False
        if self.phase1_finished and not self.bm25_delta_lines:
            if self.clean_mode == "rerank":
                can_fast_exit = True
                self.stop_reason = "fast_exit_no_match" if not p1_hits else "fast_exit_no_delta"
            elif not p1_hits:
                can_fast_exit = True
                self.stop_reason = "fast_exit_no_match"
            elif p1_ans_text and p1_cits:
                can_fast_exit = True
                self.stop_reason = "fast_exit_grounded"

        self.final_data = dict(self.phase1_data)
        if can_fast_exit:
            return True, ""
        min_p2_remaining = min(10.0, float(self.eff_budgets.deadline_seconds) * 0.2)
        if (self.deadline - time.monotonic()) <= min_p2_remaining:
            self.stop_reason = "phase2_skipped_low_budget" if self.phase1_finished else "deadline"
            return True, ""

        rem_read_slots = max(0, self.eff_budgets.max_read_articles - len(self.already_read))
        rem_read_chars = max(0, self.eff_budgets.max_total_read_chars - self.read_counters["read_chars"])
        unread_p1 = [h["ref"] for h in p1_hits if h["ref"] not in self.already_read]
        p2_parts = [
            "=== PHASE 2: ORTHOGONAL LEXICAL BM25F DELTA ===",
            "Below are NEW lexical candidates NOT already read or selected in Phase 1 (may surface deep-body matches):",
            "\n".join(self.bm25_delta_lines) if self.bm25_delta_lines else "(none)",
            f"\nALREADY READ ARTICLES (already in context above — DO NOT re-read): {self.read_order if self.read_order else '[]'}",
            f"REMAINING READ BUDGET: {rem_read_slots} articles, {rem_read_chars} chars",
        ]
        if self.clean_mode == "answer":
            if unread_p1:
                p2_parts.append(f"UNREAD PHASE-1 CANDIDATES (you may read if needed to answer): {unread_p1}")
            p2_parts.append(
                "\nYou may call `read_article` ONLY on unread relevant ref(s) above (never re-read!), "
                "OR return `finish` with fused `has_relevant_match`, `matches`, and strictly grounded `answer`/`answer_sufficient`/`citations`. "
                "Your finish JSON MUST include the complete grounded answer, answer_sufficient, and citations (even if unchanged from Phase 1)."
            )
        else:
            p2_parts.append(
                "\nYou may call `read_article` ONLY on an unread delta ref if its description is insufficient, "
                "OR return `finish` fusing your Phase 1 findings with any genuinely better delta matches."
            )
        return False, "\n".join(p2_parts)

    def handle_tool(self, call: ToolCall, _step: int) -> ToolExecutionResult:
        if call.action == "finish":
            if self.cur_phase == 1:
                should_exit, p2_msg = self.prepare_phase2(True, call.raw)
                if should_exit:
                    return ToolExecutionResult(
                        observation="Finished.",
                        progress_delta=1,
                        detail=f"match={bool(call.args.get('has_relevant_match'))}",
                        is_finish=True,
                        finish_payload=call.raw,
                    )
                self.cur_phase = 2
                self.phase2_entered = True
                return ToolExecutionResult(
                    observation=p2_msg,
                    progress_delta=1,
                    detail=f"phase2_delta:{len(self.bm25_delta_lines)}",
                    is_finish=False,
                )
            self.final_data = dict(call.raw)
            self.stop_reason = "phase2_finish"
            return ToolExecutionResult(
                observation="Finished.",
                progress_delta=1,
                detail=f"match={bool(call.args.get('has_relevant_match'))}",
                is_finish=True,
                finish_payload=call.raw,
            )
        if call.action == "list_folder":
            obs, delta, detail = _format_list_folder_result(
                self.vault,
                call.args.get("folders"),
                self.groups,
                self.list_state,
                self.seen_refs,
                self.eff_budgets,
                top_level_offset=call.args.get("offset"),
            )
            return ToolExecutionResult(observation=obs, progress_delta=delta, detail=detail)
        if call.action == "search_in_kb":
            if self.search_calls >= self.eff_budgets.max_search_in_kb_calls:
                return ToolExecutionResult(
                    observation=(
                        "TOOL OBSERVATION (search_in_kb): search_in_kb budget reached. "
                        "Use list_folder to browse the directory tree, read_article, or finish."
                    ),
                    progress_delta=0,
                    detail="budget_cap",
                )
            self.search_calls += 1
            obs, delta, detail = _format_search_in_kb_result(
                self.vault,
                str(call.args.get("query") or ""),
                str(call.args.get("folder") or ""),
                self.namespace,
                self.seen_queries,
                self.seen_refs,
            )
            return ToolExecutionResult(
                observation=obs,
                progress_delta=0 if detail == "dup" else delta,
                detail=detail,
            )
        obs, delta, detail = _format_read_article_result(
            self.vault,
            call.args.get("refs"),
            str(call.args.get("focus") or ""),
            self.effective_query,
            self.namespace,
            self.already_read,
            self.read_order,
            self.seen_refs,
            self.eff_budgets,
            self.read_counters,
        )
        return ToolExecutionResult(observation=obs, progress_delta=delta, detail=detail)

    def on_native_tool_complete(self, _call_seq: int, noop_streak: int) -> tuple[str | None, bool, str | None]:
        if self.cur_phase == 1:
            self.p1_native_calls += 1
            if self.p1_native_calls >= self.eff_budgets.phase1_max_steps or noop_streak >= max(3, self.eff_budgets.max_noop_streak):
                reason = "phase1_step_cap" if self.p1_native_calls >= self.eff_budgets.phase1_max_steps else "noop_streak"
                should_exit, p2_msg = self.prepare_phase2(False, {})
                if should_exit:
                    return None, True, (self.stop_reason if self.stop_reason == "deadline" else reason)
                self.cur_phase = 2
                self.phase2_entered = True
                return p2_msg, False, None
            return None, False, None
        if self.actions_log and self.actions_log[-1].get("phase") == 1:
            self.p1_native_calls += 1
            return None, False, None
        self.p2_native_calls += 1
        if self.p2_native_calls >= self.eff_budgets.phase2_max_steps:
            return None, True, "phase2_step_cap"
        return None, False, None

    def record_session_result(self, sess_res: Any) -> None:
        self.sess_runtime = sess_res.runtime
        self.sess_native = sess_res.native_tools
        self.schema_repairs += sess_res.schema_repairs
        if not self.phase2_entered:
            self.phase1_steps = sess_res.steps
            self.phase2_steps = 0
        else:
            p2_act = sum(1 for a in self.actions_log if a.get("phase") == 2)
            if sess_res.steps >= 2:
                self.phase2_steps = min(max(1, p2_act), max(1, sess_res.steps - 1))
                self.phase1_steps = max(1, sess_res.steps - self.phase2_steps)
            else:
                self.phase2_steps = p2_act
                self.phase1_steps = max(1, sess_res.steps - self.phase2_steps)

        if sess_res.finished:
            if self.phase2_entered:
                self.final_data = dict(sess_res.finish_payload)
                self.stop_reason = "phase2_finish"
        elif sess_res.stop_reason == "step_cap":
            self.stop_reason = "phase2_step_cap" if self.phase2_entered else "phase1_step_cap"
        elif sess_res.stop_reason in ("phase1_step_cap", "phase2_step_cap", "noop_streak", "deadline"):
            self.stop_reason = sess_res.stop_reason

    def build_error_fallback(self, exc: Exception) -> dict[str, Any] | None:
        self.llm_error = str(exc)
        if not self.calls_made and not self.actions_log:
            return {
                **self.fast_res,
                "query": self.query,
                "hits": self.fast_res["hits"][: self.top_k],
                "mode": self.clean_mode,
                "llm_used": False,
                "phase1_finished": False,
                "llm_fallback": True,
                "llm_error": self.llm_error,
                "catalog_stage": "lexical_only",
                "progressive_folders_loaded": [],
                "llm_calls": 0,
                "llm_usage": self.usage_acc,
                "telemetry": {
                    "phase1_steps": 0,
                    "phase2_steps": 0,
                    "total_steps": 0,
                    "elapsed_seconds": round(time.monotonic() - self.t_start, 2),
                    "stop_reason": "error_fallback",
                    "folders_listed": [],
                    "list_docs_emitted": 0,
                    "schema_repairs": self.schema_repairs,
                    "search_in_kb_calls": 0,
                    "articles_read": [],
                    "duplicate_read_blocks": 0,
                    "bm25_delta_count": 0,
                    "bm25_delta_promoted": [],
                    "phase1_matches": [],
                    "session_reused": False,
                    "runtime": self.sess_runtime,
                    "native_tools": self.sess_native,
                    "actions": self.actions_log,
                },
            }
        self.stop_reason = "error_mid_session"
        if not self.final_data:
            self.final_data = dict(self.phase1_data)
        return None

    def finalize(self) -> dict[str, Any]:
        def _make_telemetry(bm25_delta_promoted: list[str]) -> dict[str, Any]:
            return {
                "phase1_steps": self.phase1_steps,
                "phase2_steps": self.phase2_steps,
                "total_steps": self.phase1_steps + self.phase2_steps,
                "elapsed_seconds": round(time.monotonic() - self.t_start, 2),
                "stop_reason": self.stop_reason,
                "folders_listed": self.list_state.listed_order,
                "list_docs_emitted": self.list_state.total_docs_emitted,
                "schema_repairs": self.schema_repairs,
                "search_in_kb_calls": self.search_calls,
                "articles_read": list(self.read_order),
                "duplicate_read_blocks": self.read_counters["duplicate_read_blocks"],
                "bm25_delta_count": len(self.bm25_delta_refs),
                "bm25_delta_promoted": bm25_delta_promoted,
                "phase1_matches": self.phase1_match_refs,
                "session_reused": False,
                "runtime": self.sess_runtime,
                "native_tools": self.sess_native,
                "actions": self.actions_log,
            }

        unfinished_abort = (
            not self.phase1_finished
            and not self.final_data
            and self.stop_reason in ("deadline", "phase1_step_cap", "phase2_step_cap", "noop_streak", "error_mid_session")
        )
        if unfinished_abort:
            fb_result: dict[str, Any] = {
                **self.fast_res,
                "query": self.query,
                "scope": self.namespace if self.namespace else "all",
                "hits": self.fast_res["hits"][: self.top_k],
                "mode": self.clean_mode,
                "llm_used": False,
                "phase1_finished": False,
                "llm_fallback": True,
                "llm_error": self.llm_error or f"unfinished_session:{self.stop_reason}",
                "catalog_stage": "lexical_only",
                "catalog_size": len(self.seen_refs),
                "progressive_folders_loaded": self.list_state.listed_order,
                "llm_calls": len(self.calls_made),
                "llm_usage": self.usage_acc,
                "telemetry": _make_telemetry([]),
            }
            if self.clean_mode == "answer":
                fb_result.update({
                    "answer": "",
                    "answer_sufficient": False,
                    "citations": [],
                    "read_refs": list(self.read_order),
                    "read_bytes": self.read_counters["read_bytes"],
                    "full_source_bytes": self.read_counters["full_source_bytes"],
                })
            return fb_result

        has_match = bool(self.final_data.get("has_relevant_match", False))
        hits, seen_hits = _normalize_matches(
            self.final_data.get("matches") if has_match else [],
            self.vault,
            self.seen_refs,
            self.fast_by_ref,
            top_k=self.top_k,
            include_snippet=self.include_snippet,
            snippet_budget=self.snippet_budget,
            effective_query=self.effective_query,
        )
        if self.stop_reason == "error_mid_session" and not hits and self.phase1_data:
            has_match = bool(self.phase1_data.get("has_relevant_match", False))
            hits, seen_hits = _normalize_matches(
                self.phase1_data.get("matches") if has_match else [],
                self.vault,
                self.seen_refs,
                self.fast_by_ref,
                top_k=self.top_k,
                include_snippet=self.include_snippet,
                snippet_budget=self.snippet_budget,
                effective_query=self.effective_query,
            )

        if not has_match or not hits:
            confidence = "none"
        elif self.fast_res["confidence"] in ("high", "medium") or self.catalog_stage in ("react_progressive", "single_pass"):
            confidence = "high"
        else:
            confidence = "medium"

        related = (
            _build_related_list(
                self.vault,
                hits,
                hit_refs=seen_hits,
                namespace=self.namespace,
                score_by_ref=self.score_by_ref,
                limit=self.related_limit,
            )
            if (self.include_related and hits and confidence != "none")
            else []
        )

        bm25_delta_promoted = [r for r in (h["ref"] for h in hits) if r in self.bm25_delta_refs]
        telemetry = _make_telemetry(bm25_delta_promoted)

        result: dict[str, Any] = {
            "query": self.query,
            "scope": self.namespace if self.namespace else "all",
            "mode": self.clean_mode,
            "confidence": confidence,
            "top_coverage": self.fast_res["top_coverage"],
            "has_relevant_match": bool(has_match and hits),
            "hits": hits,
            "related": related,
            "llm_used": True,
            # True when Phase 1 completed with a valid finish payload, so a later
            # Phase-2 step cap/deadline still leaves a usable Phase-1 result.
            "phase1_finished": bool(self.phase1_finished),
            "catalog_stage": self.catalog_stage,
            "catalog_size": len(self.seen_refs),
            "progressive_folders_loaded": self.list_state.listed_order,
            "llm_calls": len(self.calls_made),
            "llm_usage": self.usage_acc,
            "telemetry": telemetry,
        }
        if self.llm_error:
            result["llm_fallback"] = True
            result["llm_error"] = self.llm_error

        if self.clean_mode == "answer":
            answer, answer_sufficient, citations = _validate_grounded_answer(
                self.final_data, self.read_order, self.already_read, vault=self.vault
            )
            if not answer and self.phase1_data:
                p1_ans, p1_suff, p1_cits = _validate_grounded_answer(
                    self.phase1_data, self.read_order, self.already_read, vault=self.vault
                )
                if p1_ans and p1_cits:
                    answer, answer_sufficient, citations = p1_ans, p1_suff, p1_cits
            result.update({
                "answer": answer,
                "answer_sufficient": answer_sufficient,
                "citations": citations,
                "read_refs": list(self.read_order),
                "read_bytes": self.read_counters["read_bytes"],
                "full_source_bytes": self.read_counters["full_source_bytes"],
            })
        return result


def kb_search(
    vault: VaultIndex,
    query: str,
    *,
    mode: str = "fast",
    namespace: str | None = None,
    extra_terms: list[str] | None = None,
    top_k: int = 8,
    include_related: bool = True,
    related_limit: int = 5,
    include_snippet: bool = True,
    snippet_budget: int = 700,
    llm: LLMClient | None = None,
    max_read_articles: int = DEFAULT_MAX_READ_ARTICLES,
    read_budget_per_article: int = DEFAULT_READ_BUDGET_PER_ARTICLE,
    budgets: SearchBudgets | None = None,
    runtime: str | AgentRuntime = "auto",
) -> dict[str, Any]:
    """Unified KB search supporting `fast` (BM25F), `rerank` (bounded ReAct + BM25F delta), and `answer` (grounded synthesis)."""
    clean_mode = mode if mode in ("fast", "rerank", "answer") else "fast"
    clean_terms = [t.strip() for t in (extra_terms or []) if isinstance(t, str) and t.strip()]
    effective_query = (query.strip() + " " + " ".join(clean_terms)).strip() if clean_terms else query.strip()
    fast_res = vault.search(
        effective_query,
        namespace=namespace,
        top_k=max(top_k, 12),
        include_related=include_related,
        related_limit=related_limit,
        include_snippet=include_snippet,
        snippet_budget=snippet_budget,
    )
    if clean_mode == "fast" or llm is None:
        out: dict[str, Any] = {
            **fast_res,
            "query": query,
            "hits": fast_res["hits"][:top_k],
            "mode": "fast",
            "llm_used": False,
            "catalog_stage": "lexical_only",
            "progressive_folders_loaded": [],
        }
        if clean_mode != "fast" and llm is None:
            out["llm_fallback"] = True
            out["llm_error"] = "llm_unavailable"
        return out

    eff_budgets = (
        budgets
        if budgets is not None
        else SearchBudgets(
            max_read_articles=max(0, int(max_read_articles)),
            read_budget_per_article=max(400, int(read_budget_per_article)),
        )
    )
    ctx = _SearchSessionCtx(
        vault,
        query,
        clean_mode=clean_mode,
        effective_query=effective_query,
        fast_res=fast_res,
        namespace=namespace,
        top_k=top_k,
        include_related=include_related,
        related_limit=related_limit,
        include_snippet=include_snippet,
        snippet_budget=snippet_budget,
        eff_budgets=eff_budgets,
    )
    try:
        sess_res = run_agent_tool_session(
            llm=llm,
            stage=ctx.stage_name,
            runtime=runtime,
            registry=ctx.active_registry,
            system_prompt=build_search_system_prompt(),
            initial_message=ctx.initial_msg,
            handler=ctx.handle_tool,
            budgets=ToolLoopBudgets(
                max_steps=eff_budgets.phase1_max_steps + eff_budgets.phase2_max_steps,
                per_turn_timeout=eff_budgets.per_turn_timeout,
                deadline_seconds=eff_budgets.deadline_seconds,
                max_actions_per_turn=eff_budgets.max_actions_per_turn,
                max_noop_streak=eff_budgets.max_noop_streak,
            ),
            deadline=ctx.deadline,
            phase=1,
            phase_getter=lambda: ctx.cur_phase,
            usage_acc=ctx.usage_acc,
            calls_made=ctx.calls_made,
            actions_log=ctx.actions_log,
            invalid_detail_override=lambda: None if ctx.cur_phase == 1 else "p2_invalid",
            on_native_tool_complete=ctx.on_native_tool_complete,
        )
        ctx.record_session_result(sess_res)
    except Exception as exc:  # noqa: BLE001
        fb = ctx.build_error_fallback(exc)
        if fb is not None:
            return fb
    return ctx.finalize()


async def akb_search(
    vault: VaultIndex,
    query: str,
    *,
    mode: str = "fast",
    namespace: str | None = None,
    extra_terms: list[str] | None = None,
    top_k: int = 8,
    include_related: bool = True,
    related_limit: int = 5,
    include_snippet: bool = True,
    snippet_budget: int = 700,
    llm: LLMClient | None = None,
    max_read_articles: int = DEFAULT_MAX_READ_ARTICLES,
    read_budget_per_article: int = DEFAULT_READ_BUDGET_PER_ARTICLE,
    budgets: SearchBudgets | None = None,
    runtime: str | AgentRuntime = "auto",
) -> dict[str, Any]:
    """Async counterpart of `kb_search` running natively on async `AgentRuntime`s (e.g. OpenAI / PydanticAI)."""
    clean_mode = mode if mode in ("fast", "rerank", "answer") else "fast"
    clean_terms = [t.strip() for t in (extra_terms or []) if isinstance(t, str) and t.strip()]
    effective_query = (query.strip() + " " + " ".join(clean_terms)).strip() if clean_terms else query.strip()
    fast_res = vault.search(
        effective_query,
        namespace=namespace,
        top_k=max(top_k, 12),
        include_related=include_related,
        related_limit=related_limit,
        include_snippet=include_snippet,
        snippet_budget=snippet_budget,
    )
    if clean_mode == "fast" or llm is None:
        out: dict[str, Any] = {
            **fast_res,
            "query": query,
            "hits": fast_res["hits"][:top_k],
            "mode": "fast",
            "llm_used": False,
            "catalog_stage": "lexical_only",
            "progressive_folders_loaded": [],
        }
        if clean_mode != "fast" and llm is None:
            out["llm_fallback"] = True
            out["llm_error"] = "llm_unavailable"
        return out

    eff_budgets = (
        budgets
        if budgets is not None
        else SearchBudgets(
            max_read_articles=max(0, int(max_read_articles)),
            read_budget_per_article=max(400, int(read_budget_per_article)),
        )
    )
    ctx = _SearchSessionCtx(
        vault,
        query,
        clean_mode=clean_mode,
        effective_query=effective_query,
        fast_res=fast_res,
        namespace=namespace,
        top_k=top_k,
        include_related=include_related,
        related_limit=related_limit,
        include_snippet=include_snippet,
        snippet_budget=snippet_budget,
        eff_budgets=eff_budgets,
    )
    try:
        sess_res = await arun_agent_tool_session(
            llm=llm,
            stage=ctx.stage_name,
            runtime=runtime,
            registry=ctx.active_registry,
            system_prompt=build_search_system_prompt(),
            initial_message=ctx.initial_msg,
            handler=ctx.handle_tool,
            budgets=ToolLoopBudgets(
                max_steps=eff_budgets.phase1_max_steps + eff_budgets.phase2_max_steps,
                per_turn_timeout=eff_budgets.per_turn_timeout,
                deadline_seconds=eff_budgets.deadline_seconds,
                max_actions_per_turn=eff_budgets.max_actions_per_turn,
                max_noop_streak=eff_budgets.max_noop_streak,
            ),
            deadline=ctx.deadline,
            phase=1,
            phase_getter=lambda: ctx.cur_phase,
            usage_acc=ctx.usage_acc,
            calls_made=ctx.calls_made,
            actions_log=ctx.actions_log,
            invalid_detail_override=lambda: None if ctx.cur_phase == 1 else "p2_invalid",
            on_native_tool_complete=ctx.on_native_tool_complete,
        )
        ctx.record_session_result(sess_res)
    except Exception as exc:  # noqa: BLE001
        fb = ctx.build_error_fallback(exc)
        if fb is not None:
            return fb
    return ctx.finalize()

