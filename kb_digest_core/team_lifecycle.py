"""Unified Team KB Lifecycle Engine (`confirmed` / `open/tasks` / `open/discussions` / `archive`).

Stdlib-only (Python >=3.11) core shared by team chat gateways and standalone team KB hosts:
- Canonical folder, open_kind, 4-state `followup_state`, and lifecycle tag normalization.
- Surgical `edits` patching (via `guards.apply_unified_replaces`, up to 96KB, zero 12K write cliff)
  plus anti-shrink guard for full-body updates.
- Non-destructive frontmatter preservation (`owners`, `freshness`, `code_refs`, `kind`, `contacts`).
- Source deduplication & bounded compaction (never wedges at >1000 sources).
- Tier-1/Tier-2 secret & privacy detection (fixing `_CREDENTIAL` `_` boundary bypasses) + bot-echo filtering.
- Folder-level `AccessPolicy` RBAC enforcement across read/write/move/stage.
- Fail-closed deterministic + optional LLM Critic over staged Team KB batches.
"""
from __future__ import annotations

import datetime
import json
import re
from collections.abc import Callable
from typing import Any, Literal, get_args

from .common import REDACTED, has_secret, redact
from .config import AccessPolicy
from .critic import TEAM_SHARED_CRITIC_POLICY, aevaluate_critic_verdicts, evaluate_critic_verdicts
from .guards import (
    apply_unified_replaces,
    check_cairn_text_safety,
    has_content_shrink_regression,
)
from .llm import LLMClient
from .prompts import TEAM_LIFECYCLE_CRITIC_PROMPT
from .work_items import TEAM_FOLLOWUP_STATES

_ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_TAG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
RESERVED_SLUGS = frozenset({"index", "log"})
MAX_FOLDER_DEPTH = 3
MAX_TEAM_BODY_CHARS = 88_000
MAX_TEAM_DOCUMENT_CHARS = 100_000
MAX_SOURCES = 1000
VALID_STATUSES = frozenset({"confirmed", "open", "archived"})
VALID_OPEN_KINDS = frozenset({"task", "discussion"})
FollowupState = Literal["needs_followup", "unknown", "in_progress", "winding_down"]
FOLLOWUP_STATES = TEAM_FOLLOWUP_STATES
FOLLOWUP_ORDER = {state: idx for idx, state in enumerate(FOLLOWUP_STATES)}
OPEN_KIND_BUCKETS = {"task": "tasks", "discussion": "discussions"}
BUCKET_TO_OPEN_KIND = {"tasks": "task", "discussions": "discussion"}
LIFECYCLE_TAGS = frozenset({"in-progress", "archived", "open-question"})
KNOWN_CORE_FM_KEYS = frozenset({
    "title",
    "description",
    "tags",
    "updated",
    "status",
    "followup_state",
    "revision",
    "sources",
})


class TeamKBError(ValueError):
    """Domain validation error raised by Team KB lifecycle operations."""


def slugify_article_id(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 100 or not _ID_RE.fullmatch(value) or value in RESERVED_SLUGS:
        raise TeamKBError("invalid_article_id")
    return value


def normalize_status(value: Any) -> str:
    if value is None:
        return "confirmed"
    if not isinstance(value, str) or value not in VALID_STATUSES:
        raise TeamKBError("invalid_status")
    return value


def normalize_open_kind(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise TeamKBError("invalid_open_kind")
    cleaned = value.strip().casefold()
    if not cleaned:
        return None
    if cleaned not in VALID_OPEN_KINDS:
        raise TeamKBError("invalid_open_kind")
    return cleaned


def normalize_followup_state(value: Any, *, status: str, open_kind: str | None) -> FollowupState | None:
    is_open_task = status == "open" and open_kind == "task"
    if value is None:
        return "unknown" if is_open_task else None
    if not isinstance(value, str) or value not in FOLLOWUP_STATES:
        raise TeamKBError("invalid_followup_state")
    if not is_open_task:
        raise TeamKBError("followup_state_requires_open_task")
    return value  # type: ignore[return-value]


def followup_sort_key(article: dict[str, Any]) -> int:
    return FOLLOWUP_ORDER.get(article.get("followup_state"), -1)


def is_open_folder(folder: str) -> bool:
    return folder == "open" or folder.startswith("open/")


def is_archive_folder(folder: str) -> bool:
    return folder == "archive" or folder.startswith("archive/")


def folder_open_kind(folder: str) -> str | None:
    if not isinstance(folder, str) or not folder:
        return None
    parts = folder.strip().strip("/").split("/")
    if len(parts) >= 2 and parts[0] in {"open", "archive"}:
        return BUCKET_TO_OPEN_KIND.get(parts[1])
    if parts and parts[0] in BUCKET_TO_OPEN_KIND:
        return BUCKET_TO_OPEN_KIND[parts[0]]
    return None


def folder_sort_key(folder: str) -> tuple[int, str]:
    if is_archive_folder(folder):
        return (4, folder)
    if folder == "open/tasks" or folder.startswith("open/tasks/"):
        return (1, folder)
    if folder == "open/discussions" or folder.startswith("open/discussions/"):
        return (2, folder)
    if is_open_folder(folder):
        return (3, folder)
    return (0, folder)


def normalize_folder(folder: Any, *, status: str = "confirmed", open_kind: Any = None) -> str:
    """Validate and normalize a relative topic folder (max depth 3, kebab-case segments)."""
    kind = normalize_open_kind(open_kind)
    if folder is None or folder == "":
        if status == "open":
            return f"open/{OPEN_KIND_BUCKETS[kind]}" if kind else "open"
        if status == "archived":
            return f"archive/{OPEN_KIND_BUCKETS[kind]}" if kind else "archive"
        return "articles"
    if not isinstance(folder, str):
        raise TeamKBError("invalid_folder")
    cleaned = folder.strip().strip("/")
    if not cleaned:
        if status == "open":
            return f"open/{OPEN_KIND_BUCKETS[kind]}" if kind else "open"
        if status == "archived":
            return f"archive/{OPEN_KIND_BUCKETS[kind]}" if kind else "archive"
        return "articles"
    parts = cleaned.split("/")
    for part in parts:
        if not part or len(part) > 60 or not _ID_RE.fullmatch(part) or part in RESERVED_SLUGS:
            raise TeamKBError("invalid_folder")
    if status == "open":
        rest = parts[1:] if parts[0] in {"open", "archive"} else parts
        if kind:
            if rest and rest[0] in BUCKET_TO_OPEN_KIND:
                rest = rest[1:]
            parts = ["open", OPEN_KIND_BUCKETS[kind], *rest][:MAX_FOLDER_DEPTH]
        else:
            parts = ["open", *rest][:MAX_FOLDER_DEPTH]
    elif status == "archived":
        rest = parts[1:] if parts[0] in {"archive", "open"} else parts
        if kind:
            if rest and rest[0] in BUCKET_TO_OPEN_KIND:
                rest = rest[1:]
            parts = ["archive", OPEN_KIND_BUCKETS[kind], *rest][:MAX_FOLDER_DEPTH]
        else:
            parts = (["archive", *rest] if rest else ["archive"])[:MAX_FOLDER_DEPTH]
    else:
        if parts[0] in {"open", "archive"}:
            parts = parts[1:]
            if parts and parts[0] in BUCKET_TO_OPEN_KIND:
                parts = parts[1:]
            parts = parts or ["articles"]
        if len(parts) > MAX_FOLDER_DEPTH:
            raise TeamKBError("invalid_folder")
    return "/".join(parts)


def resolve_effective_folder(
    raw_folder: Any,
    *,
    status: str,
    open_kind: Any = None,
    old_article: dict[str, Any] | None = None,
) -> str:
    """Resolve the exact canonical destination folder matching MarkdownKB.commit's rules."""
    st = normalize_status(status)
    explicit_kind = normalize_open_kind(open_kind)
    old_kind = (
        (old_article.get("open_kind") or folder_open_kind(str(old_article.get("folder") or "")))
        if isinstance(old_article, dict)
        else None
    )
    effective_kind = explicit_kind or old_kind
    if raw_folder is None or raw_folder == "":
        if isinstance(old_article, dict) and old_article.get("folder"):
            if old_article.get("status") == st and (explicit_kind is None or old_kind == explicit_kind):
                return str(old_article["folder"])
            return normalize_folder(
                str(old_article["folder"]),
                status=st,
                open_kind=effective_kind if st in {"open", "archived"} else None,
            )
        return normalize_folder(
            "",
            status=st,
            open_kind=effective_kind if st in {"open", "archived"} else None,
        )
    # Also infer kind from explicit folder if caller omitted open_kind
    inferred_kind = effective_kind or (folder_open_kind(raw_folder) if isinstance(raw_folder, str) else None)
    return normalize_folder(
        raw_folder,
        status=st,
        open_kind=inferred_kind if st in {"open", "archived"} else None,
    )


def normalize_tags(
    tags: Any,
    *,
    status: str = "confirmed",
    open_kind: Any = None,
    folder: str = "",
    followup_state: FollowupState | None = None,
) -> list[str]:
    """Normalize tags to lowercase kebab-case tags with automatic lifecycle & open-kind tags."""
    kind = normalize_open_kind(open_kind) or folder_open_kind(folder)
    if tags is None:
        raw: list[Any] = []
    elif isinstance(tags, list):
        raw = tags
    else:
        raise TeamKBError("invalid_tags")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise TeamKBError("invalid_tags")
        tag = re.sub(r"[^a-z0-9-]+", "-", item.strip().lstrip("#").casefold()).strip("-")
        if not tag or len(tag) > 40 or not _TAG_RE.fullmatch(tag):
            continue
        if tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
        if len(cleaned) >= 12:
            break

    def _ensure(name: str) -> None:
        if name not in cleaned:
            cleaned.append(name)

    if status == "open":
        if kind == "task":
            cleaned = [t for t in cleaned if t not in {"archived", "open-question"}]
            _ensure("task")
            if followup_state == "in_progress":
                _ensure("in-progress")
            else:
                cleaned = [t for t in cleaned if t != "in-progress"]
        elif kind == "discussion":
            cleaned = [t for t in cleaned if t not in {"archived", "task", "in-progress"}]
            _ensure("open-question")
        else:
            cleaned = [t for t in cleaned if t != "archived"]
            _ensure("in-progress")
    elif status == "archived":
        cleaned = [t for t in cleaned if t != "in-progress"]
        if kind == "task":
            cleaned = [t for t in cleaned if t != "open-question"]
            _ensure("task")
        elif kind == "discussion":
            cleaned = [t for t in cleaned if t != "task"]
            _ensure("open-question")
        _ensure("archived")
    else:
        cleaned = [t for t in cleaned if t not in LIFECYCLE_TAGS]
    return cleaned


def normalize_description(description: Any, body: str) -> str:
    if isinstance(description, str) and description.strip():
        text = " ".join(description.split())
        if len(text) > 240:
            text = text[:237] + "..."
        return text
    plain = re.sub(r"^#+\s*", "", body.strip(), flags=re.M)
    plain = " ".join(plain.split())
    return (plain[:117] + "...") if len(plain) > 120 else plain


def updated_at_from_sources(sources: list[Any]) -> float | None:
    timestamps = [
        float(s["created_at"])
        for s in sources
        if isinstance(s, dict)
        and isinstance(s.get("created_at"), (int, float))
        and not isinstance(s.get("created_at"), bool)
    ]
    return max(timestamps) if timestamps else None


def updated_date(updated: Any, updated_ts: float | None) -> str:
    if isinstance(updated, datetime.date):
        return updated.isoformat()
    if isinstance(updated, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", updated.strip()):
        return updated.strip()
    if updated_ts is not None and updated_ts > 0:
        try:
            return datetime.datetime.fromtimestamp(updated_ts, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            pass
    return datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y-%m-%d")


def redact_team_text(text: str, *, placeholder: str = "[credential removed]") -> str:
    """Deterministic Tier-1/Tier-2 credential redaction replacing `[redacted]` with host placeholder."""
    redacted = redact(text, strict=True)
    if placeholder != REDACTED:
        redacted = redacted.replace(REDACTED, placeholder)
    return redacted


def has_team_credential(text: str) -> bool:
    """Return True if Tier-1/Tier-2 secret detector spots any credential/JWT/Bearer/SAS/conn-string/key."""
    return has_secret(text, strict=True)


def extract_extra_frontmatter(meta: dict[str, Any]) -> dict[str, Any]:
    """Preserve non-core Cairn frontmatter keys (e.g. `owners`, `freshness`, `code_refs`, `kind`, `contacts`)."""
    return {k: v for k, v in meta.items() if isinstance(k, str) and k not in KNOWN_CORE_FM_KEYS}


def merge_and_compact_sources(
    old_sources: list[Any],
    new_sources: list[Any],
    *,
    max_sources: int = MAX_SOURCES,
) -> list[Any]:
    """Deduplicate sources by `(chat_id, id)` and compact gracefully if exceeding `max_sources` (never wedges!)."""
    combined = list(old_sources or []) + list(new_sources or [])
    unique: dict[tuple[Any, Any], Any] = {}
    for idx, s in enumerate(combined):
        if isinstance(s, dict):
            k = (s.get("chat_id"), s.get("id"))
            if not k[0] or not k[1]:
                raise TeamKBError("invalid_sources")
            unique[k] = s
        else:
            unique[("raw", f"{idx}:{s}")] = s
    items = list(unique.values())
    if len(items) <= max_sources:
        return items
    # Preserve earliest provenance (first 10) + most recent entries so long-lived articles keep full lineage without wedging
    head_keep = min(10, max_sources // 10)
    tail_keep = max(1, max_sources - head_keep)
    return items[:head_keep] + items[-tail_keep:]


def resolve_team_article_body(
    *,
    article_id: str,
    existing_body: str | None,
    body: str | None = None,
    edits: list[dict[str, Any]] | None = None,
    status: str = "confirmed",
    allow_shrink: bool = False,
) -> str:
    """Resolve final article body from EITHER surgical `edits` OR full `body` (supporting up to 96KB cleanly)."""
    if edits:
        if existing_body is None:
            raise TeamKBError("edits_require_existing_article")
        patched, applied, rejected = apply_unified_replaces(
            f"team:{article_id}",
            existing_body,
            edits,
            team_privacy_check=True,
        )
        if not applied or rejected:
            raise TeamKBError(f"surgical_edit_failed:{'; '.join(rejected) or 'no-edits-applied'}")
        final_body = patched.strip()
    else:
        if not isinstance(body, str) or not body.strip():
            raise TeamKBError("invalid_body")
        final_body = body.strip()
        if (
            existing_body is not None
            and status != "archived"
            and not allow_shrink
            and len(existing_body.strip()) >= 800
            and has_content_shrink_regression(existing_body, final_body, min_ratio=0.5)
        ):
            raise TeamKBError("body_shrink_regression")

    if not final_body or len(final_body) > MAX_TEAM_BODY_CHARS:
        raise TeamKBError("invalid_body")
    return final_body


def validate_and_build_stage_item(
    *,
    article_id: str,
    title: str,
    expected_revision: int,
    source_ids: list[str],
    sources_map: dict[str, dict[str, Any]],
    new_ids: set[str],
    existing_updates: list[dict[str, Any]],
    read_revisions: dict[str, int],
    searched: bool,
    body: str = "",
    edits: list[dict[str, Any]] | None = None,
    status: str = "confirmed",
    open_kind: str = "",
    folder: str = "",
    description: str = "",
    tags: list[str] | None = None,
    followup_state: FollowupState | None = None,
    existing_article: dict[str, Any] | None = None,
    access_policy: AccessPolicy | None = None,
    require_open_kind: bool = True,
    max_updates: int = 5,
    allow_shrink: bool = False,
    bot_message_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Single canonical stage validator shared by `digest_agent.py` and `tools.py:handle_stage`."""
    aid = slugify_article_id(article_id)
    if not isinstance(title, str) or not title.strip() or len(title) > 160 or "\n" in title:
        raise TeamKBError("invalid_title")
    st = normalize_status(status)
    resolved_kind = normalize_open_kind(open_kind)
    if resolved_kind is None and st in {"open", "archived"} and folder:
        resolved_kind = folder_open_kind(folder)
    if resolved_kind is None and existing_article is not None and st in {"open", "archived"}:
        resolved_kind = existing_article.get("open_kind") or folder_open_kind(str(existing_article.get("folder") or ""))
    if require_open_kind and st == "open" and resolved_kind is None:
        raise TeamKBError("open_kind_required")
    if followup_state is not None:
        normalize_followup_state(followup_state, status=st, open_kind=resolved_kind)

    if folder or (expected_revision == 0 and st in {"open", "archived"} and resolved_kind):
        norm_folder = normalize_folder(
            folder,
            status=st,
            open_kind=resolved_kind if st in {"open", "archived"} else None,
        )
    else:
        norm_folder = ""

    effective_target_folder = resolve_effective_folder(
        norm_folder or folder,
        status=st,
        open_kind=resolved_kind,
        old_article=existing_article,
    )
    if access_policy is not None:
        if not access_policy.allows_write("team", effective_target_folder):
            raise TeamKBError("folder_permission_denied")
        if existing_article is not None and existing_article.get("folder"):
            if not access_policy.allows_write("team", str(existing_article["folder"])):
                raise TeamKBError("folder_permission_denied")

    norm_tags = (
        normalize_tags(
            tags,
            status=st,
            open_kind=resolved_kind if st in {"open", "archived"} else None,
            folder=effective_target_folder,
            followup_state=followup_state,
        )
        if tags is not None
        else None
    )

    if (
        not isinstance(source_ids, list)
        or not source_ids
        or any(not isinstance(x, str) for x in source_ids)
        or len(source_ids) != len(set(source_ids))
    ):
        raise TeamKBError("invalid_sources")
    if not set(source_ids) <= set(sources_map) or not (set(source_ids) & new_ids):
        raise TeamKBError("unverified_or_stale_source")
    if bot_message_ids:
        human_new_sources = (set(source_ids) & new_ids) - bot_message_ids
        if not human_new_sources:
            raise TeamKBError("bot_echo_only_source")
    if len(existing_updates) >= max_updates:
        raise TeamKBError("too_many_updates")
    if any(u.get("article_id") == aid for u in existing_updates):
        raise TeamKBError("duplicate_article")
    if type(expected_revision) is not int or expected_revision < 0:
        raise TeamKBError("invalid_revision")
    if not searched:
        raise TeamKBError("kb_search_required")
    if expected_revision and read_revisions.get(aid) != expected_revision:
        raise TeamKBError("article_not_read_before_update")

    existing_body = str(existing_article.get("body") or "") if isinstance(existing_article, dict) else None
    resolved_body = resolve_team_article_body(
        article_id=aid,
        existing_body=existing_body,
        body=body,
        edits=edits,
        status=st,
        allow_shrink=allow_shrink,
    )

    clean_desc = " ".join(description.split())[:240] if isinstance(description, str) and description.strip() else ""
    if has_team_credential(f"{title}\n{clean_desc}\n{resolved_body}"):
        raise TeamKBError("credential_detected")

    item: dict[str, Any] = {
        "article_id": aid,
        "title": title.strip(),
        "body": resolved_body,
        "expected_revision": expected_revision,
        "status": st,
        "sources": [sources_map[sid] for sid in source_ids],
    }
    if resolved_kind and st in {"open", "archived"}:
        item["open_kind"] = resolved_kind
    if followup_state is not None:
        item["followup_state"] = followup_state
    if norm_folder:
        item["folder"] = norm_folder
    if clean_desc:
        item["description"] = clean_desc
    if norm_tags is not None:
        item["tags"] = norm_tags
    if allow_shrink:
        item["allow_shrink"] = True
    return item


def critic_validate_team_updates(
    updates: list[dict[str, Any]],
    *,
    existing_by_id: dict[str, dict[str, Any]] | None = None,
    access_policy: AccessPolicy | None = None,
    critic_llm: LLMClient | None = None,
    critic_runtime: Any = None,
    source_messages_preview: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fail-closed deterministic + optional LLM/AgentRuntime Critic over staged Team KB updates."""
    return evaluate_critic_verdicts(
        updates,
        policy=TEAM_SHARED_CRITIC_POLICY,
        existing_by_id=existing_by_id,
        access_policy=access_policy,
        critic_target=critic_runtime if critic_runtime is not None else critic_llm,
        source_messages_preview=source_messages_preview,
        secret_checker=has_team_credential,
        resolve_folder=resolve_effective_folder,
        max_body_chars=MAX_TEAM_BODY_CHARS,
    )


async def acritic_validate_team_updates(
    updates: list[dict[str, Any]],
    *,
    existing_by_id: dict[str, dict[str, Any]] | None = None,
    access_policy: AccessPolicy | None = None,
    critic_llm: LLMClient | None = None,
    critic_runtime: Any = None,
    source_messages_preview: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Async counterpart of `critic_validate_team_updates` using `acomplete_json` natively."""
    return await aevaluate_critic_verdicts(
        updates,
        policy=TEAM_SHARED_CRITIC_POLICY,
        existing_by_id=existing_by_id,
        access_policy=access_policy,
        critic_target=critic_runtime if critic_runtime is not None else critic_llm,
        source_messages_preview=source_messages_preview,
        secret_checker=has_team_credential,
        resolve_folder=resolve_effective_folder,
        max_body_chars=MAX_TEAM_BODY_CHARS,
    )
