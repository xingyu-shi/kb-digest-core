"""Unified, configurable fail-closed Critic framework shared across local (`cairn:`/`personal:`) and Team KB hosts."""
from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from .common import has_secret
from .config import AccessPolicy
from .guards import check_cairn_text_safety, has_content_shrink_regression
from .prompts import build_critic_prompt


@dataclass(frozen=True)
class CriticPolicy:
    """Policy governing privacy checks, provenance verification, and fail-closed action semantics."""

    mode: Literal["local_cairn", "team_shared"] = "team_shared"
    on_unsafe: Literal["divert_to_personal", "reject_unsafe"] = "reject_unsafe"
    strict_secret_check: bool = True
    verify_source_grounding: bool = True
    allow_divert_to_personal: bool = False
    inline_sanitized_body: bool = True
    id_field: str = "article_id"

    def system_prompt(self) -> str:
        return build_critic_prompt(
            allow_divert_to_personal=self.allow_divert_to_personal,
            verify_source_grounding=self.verify_source_grounding,
            inline_sanitized_body=self.inline_sanitized_body,
        )


LOCAL_CAIRN_CRITIC_POLICY = CriticPolicy(
    mode="local_cairn",
    on_unsafe="divert_to_personal",
    strict_secret_check=False,
    verify_source_grounding=False,
    allow_divert_to_personal=True,
    inline_sanitized_body=False,
    id_field="path",
)

TEAM_SHARED_CRITIC_POLICY = CriticPolicy(
    mode="team_shared",
    on_unsafe="reject_unsafe",
    strict_secret_check=True,
    verify_source_grounding=True,
    allow_divert_to_personal=False,
    inline_sanitized_body=True,
    id_field="article_id",
)


def run_critic_llm(
    critic_target: Any,
    system_prompt: str,
    payload: dict[str, Any],
    *,
    stage: str = "critic",
    retries: int = 1,
) -> dict[str, Any]:
    """Invoke a sync `LLMClient` or `AgentRuntime` implementing `complete_json`."""
    msg = json.dumps(payload, ensure_ascii=False)
    res = critic_target.complete_json(stage, system_prompt, msg, retries=retries)
    return res.data if hasattr(res, "data") else (res if isinstance(res, dict) else {})


async def arun_critic_llm(
    critic_target: Any,
    system_prompt: str,
    payload: dict[str, Any],
    *,
    stage: str = "critic",
    retries: int = 1,
) -> dict[str, Any]:
    """Invoke an async-capable `AgentRuntime` (`acomplete_json`) or wrap a sync `LLMClient` in a worker thread."""
    msg = json.dumps(payload, ensure_ascii=False)
    afn = getattr(critic_target, "acomplete_json", None)
    if callable(afn):
        res = afn(stage, system_prompt, msg, retries=retries)
        out = await res if inspect.isawaitable(res) else res
        return out.data if hasattr(out, "data") else (out if isinstance(out, dict) else {})
    res = await asyncio.to_thread(critic_target.complete_json, stage, system_prompt, msg, retries=retries)
    return res.data if hasattr(res, "data") else (res if isinstance(res, dict) else {})


def _deterministic_team_screen(
    updates: list[dict[str, Any]],
    *,
    existing_by_id: dict[str, dict[str, Any]],
    policy: CriticPolicy,
    access_policy: AccessPolicy | None,
    secret_checker: Callable[[str], bool],
    resolve_folder: Callable[..., str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    verdicts: list[dict[str, Any]] = []
    det_kept: list[dict[str, Any]] = []
    id_key = policy.id_field

    for item in updates:
        item_id = str(item.get(id_key) or "")
        old = existing_by_id.get(item_id)
        old_body = str(old.get("body") or "") if isinstance(old, dict) else ""
        new_body = str(item.get("body") or "")
        title = str(item.get("title") or "")
        desc = str(item.get("description") or "")
        blob = f"{title}\n{desc}\n{new_body}"

        if secret_checker(blob):
            verdicts.append({id_key: item_id, "action": policy.on_unsafe, "reason": "credential_detected"})
            continue

        safety_issues = check_cairn_text_safety(blob, old_body)
        hard_issues = [i for i in safety_issues if i.startswith(("personal-path", "credential-", "secret-detected"))]
        if hard_issues:
            verdicts.append({id_key: item_id, "action": policy.on_unsafe, "reason": ",".join(hard_issues)})
            continue

        if access_policy is not None:
            if isinstance(old, dict) and old.get("folder"):
                if not access_policy.allows_write("team", str(old["folder"])):
                    verdicts.append({id_key: item_id, "action": policy.on_unsafe, "reason": "folder_permission_denied"})
                    continue
            if resolve_folder is not None:
                dest_folder = resolve_folder(
                    item.get("folder"),
                    status=str(item.get("status") or "confirmed"),
                    open_kind=item.get("open_kind"),
                    old_article=old,
                )
            else:
                dest_folder = str(item.get("folder") or "")
            if not access_policy.allows_write("team", dest_folder):
                verdicts.append({id_key: item_id, "action": policy.on_unsafe, "reason": "folder_permission_denied"})
                continue

        det_kept.append(item)

    return det_kept, verdicts


def _build_team_critic_payload(
    det_kept: list[dict[str, Any]],
    existing_by_id: dict[str, dict[str, Any]],
    source_messages_preview: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    return {
        "source_messages": (source_messages_preview or [])[:60],
        "staged_updates": [
            {
                "article_id": u["article_id"],
                "title": u["title"],
                "status": u.get("status", "confirmed"),
                "folder": u.get("folder", ""),
                "expected_revision": u.get("expected_revision", 0),
                "existing_body_preview": str((existing_by_id.get(u["article_id"]) or {}).get("body") or "")[:8000],
                "proposed_body": str(u.get("body") or "")[:12000],
            }
            for u in det_kept
        ],
    }


def _apply_team_llm_verdicts(
    det_kept: list[dict[str, Any]],
    rep: dict[str, Any],
    *,
    existing_by_id: dict[str, dict[str, Any]],
    policy: CriticPolicy,
    secret_checker: Callable[[str], bool],
    max_body_chars: int,
    verdicts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    id_key = policy.id_field
    raw_v = rep.get("verdicts") if isinstance(rep.get("verdicts"), list) else []
    by_id = {str(v.get(id_key)): v for v in raw_v if isinstance(v, dict) and v.get(id_key)}
    final_kept: list[dict[str, Any]] = []
    for u in det_kept:
        item_id = u[id_key]
        v = by_id.get(item_id) or {id_key: item_id, "action": policy.on_unsafe, "reason": "critic_omitted_fail_closed"}
        act = v.get("action")
        if act == "keep":
            verdicts.append(v)
            final_kept.append(u)
        elif act == "sanitize_in_place":
            san = v.get("sanitized_body")
            old_body = str((existing_by_id.get(item_id) or {}).get("body") or "")
            san_hard_issues = (
                [i for i in check_cairn_text_safety(san, old_body) if i.startswith(("personal-path", "credential-", "secret-detected"))]
                if isinstance(san, str)
                else ["invalid_sanitized_body"]
            )
            if (
                isinstance(san, str)
                and san.strip()
                and len(san) <= max_body_chars
                and not secret_checker(san)
                and not san_hard_issues
                and not (old_body and has_content_shrink_regression(old_body, san, min_ratio=0.6))
            ):
                verdicts.append(v)
                final_kept.append({**u, "body": san.strip()})
            else:
                verdicts.append({id_key: item_id, "action": policy.on_unsafe, "reason": "invalid_sanitized_body"})
        else:
            verdicts.append(v)
    return final_kept, verdicts


def evaluate_critic_verdicts(
    updates: list[dict[str, Any]],
    *,
    policy: CriticPolicy = TEAM_SHARED_CRITIC_POLICY,
    existing_by_id: dict[str, dict[str, Any]] | None = None,
    access_policy: AccessPolicy | None = None,
    critic_target: Any = None,
    source_messages_preview: list[dict[str, Any]] | None = None,
    secret_checker: Callable[[str], bool] | None = None,
    resolve_folder: Callable[..., str] | None = None,
    max_body_chars: int = 88_000,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Synchronously run deterministic screening plus optional fail-closed LLM Critic."""
    existing_map = existing_by_id or {}
    sec_fn = secret_checker if secret_checker is not None else (lambda s: has_secret(s, strict=policy.strict_secret_check))
    det_kept, verdicts = _deterministic_team_screen(
        updates,
        existing_by_id=existing_map,
        policy=policy,
        access_policy=access_policy,
        secret_checker=sec_fn,
        resolve_folder=resolve_folder,
    )
    if not det_kept or critic_target is None:
        for item in det_kept:
            verdicts.append({policy.id_field: item[policy.id_field], "action": "keep", "reason": "deterministic_pass"})
        return det_kept, verdicts

    payload = _build_team_critic_payload(det_kept, existing_map, source_messages_preview)
    try:
        rep = run_critic_llm(critic_target, policy.system_prompt(), payload, stage="critic")
    except Exception as exc:  # noqa: BLE001
        for u in det_kept:
            verdicts.append({
                policy.id_field: u[policy.id_field],
                "action": policy.on_unsafe,
                "reason": f"critic_failed:{type(exc).__name__}",
            })
        return [], verdicts

    return _apply_team_llm_verdicts(
        det_kept,
        rep,
        existing_by_id=existing_map,
        policy=policy,
        secret_checker=sec_fn,
        max_body_chars=max_body_chars,
        verdicts=verdicts,
    )


async def aevaluate_critic_verdicts(
    updates: list[dict[str, Any]],
    *,
    policy: CriticPolicy = TEAM_SHARED_CRITIC_POLICY,
    existing_by_id: dict[str, dict[str, Any]] | None = None,
    access_policy: AccessPolicy | None = None,
    critic_target: Any = None,
    source_messages_preview: list[dict[str, Any]] | None = None,
    secret_checker: Callable[[str], bool] | None = None,
    resolve_folder: Callable[..., str] | None = None,
    max_body_chars: int = 88_000,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Async counterpart of `evaluate_critic_verdicts` using `acomplete_json` when supported."""
    existing_map = existing_by_id or {}
    sec_fn = secret_checker if secret_checker is not None else (lambda s: has_secret(s, strict=policy.strict_secret_check))
    det_kept, verdicts = _deterministic_team_screen(
        updates,
        existing_by_id=existing_map,
        policy=policy,
        access_policy=access_policy,
        secret_checker=sec_fn,
        resolve_folder=resolve_folder,
    )
    if not det_kept or critic_target is None:
        for item in det_kept:
            verdicts.append({policy.id_field: item[policy.id_field], "action": "keep", "reason": "deterministic_pass"})
        return det_kept, verdicts

    payload = _build_team_critic_payload(det_kept, existing_map, source_messages_preview)
    try:
        rep = await arun_critic_llm(critic_target, policy.system_prompt(), payload, stage="critic")
    except Exception as exc:  # noqa: BLE001
        for u in det_kept:
            verdicts.append({
                policy.id_field: u[policy.id_field],
                "action": policy.on_unsafe,
                "reason": f"critic_failed:{type(exc).__name__}",
            })
        return [], verdicts

    return _apply_team_llm_verdicts(
        det_kept,
        rep,
        existing_by_id=existing_map,
        policy=policy,
        secret_checker=sec_fn,
        max_body_chars=max_body_chars,
        verdicts=verdicts,
    )
