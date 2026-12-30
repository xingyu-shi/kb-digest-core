"""Shared WorkItem domain state machine (Paradigm A) for local task ledgers and Team KB lifecycles.

Both hosts share ONE canonical vocabulary and transition contract while keeping their
preferred storage projections:
  - Local personal ledger: `personal/tasks/active.md` + `personal/tasks/done/YYYY-MM.md`
  - Team KB lifecycle: `open/tasks/<slug>.md`, `open/discussions/<slug>.md`, `confirmed/`, `archive/`
"""
from __future__ import annotations

import re

from .common import digest

WORK_ITEM_STATUSES = ("open", "confirmed", "archived")
PERSONAL_TASK_STATES = ("todo", "in_progress", "blocked", "waiting_review")
TEAM_FOLLOWUP_STATES = ("needs_followup", "unknown", "in_progress", "winding_down")

_WORK_ITEM_KEY_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._#-]{1,59}$")
_NULLISH = frozenset({"", "null", "none", "unknown", "n/a"})

_TASK_TO_FOLLOWUP: dict[str, str] = {
    "todo": "needs_followup",
    "blocked": "needs_followup",
    "in_progress": "in_progress",
    "waiting_review": "winding_down",
}
_FOLLOWUP_TO_TASK: dict[str, str] = {
    "needs_followup": "todo",
    "unknown": "todo",
    "in_progress": "in_progress",
    "winding_down": "waiting_review",
}


def is_delegated_active(
    owner: str | None,
    followup_owner: str | None,
    tracking: str | None = None,
) -> bool:
    """Return True when work is delegated to someone else (delegation is NEVER completion)."""
    if str(tracking or "").strip().lower() == "delegated":
        return True
    o = str(owner or "").strip()
    fo = str(followup_owner or "").strip()
    return bool(
        o.lower() not in _NULLISH
        and fo.lower() not in _NULLISH
        and o.casefold() != fo.casefold()
    )


def has_completion_evidence(outcome: str | None, evidence: str | None) -> bool:
    """Require explicit outcome or verification evidence before closing a work item."""
    out_s = str(outcome or "").strip()
    ev_s = str(evidence or "").strip()
    return out_s.lower() not in _NULLISH or ev_s.lower() not in _NULLISH


def map_task_state_to_followup(task_state: str | None) -> str:
    """Project a local Kanban task state onto a Team KB 4-state `followup_state`."""
    return _TASK_TO_FOLLOWUP.get(str(task_state or "").strip().lower(), "unknown")


def map_followup_to_task_state(followup_state: str | None) -> str:
    """Project a Team KB 4-state `followup_state` onto a local Kanban task state."""
    return _FOLLOWUP_TO_TASK.get(str(followup_state or "").strip().lower(), "todo")


def normalize_work_item_key(raw_key: str, title: str, fallback_idx: int = 0) -> str:
    """Normalize a tracker ID or title into a stable work-item key without regex guessing."""
    cleaned = str(raw_key or "").strip()
    if cleaned and _WORK_ITEM_KEY_TOKEN_RE.fullmatch(cleaned):
        return cleaned
    seed = cleaned or str(title or f"task-{fallback_idx}")
    ascii_slug = re.sub(r"[^a-z0-9-]+", "-", seed.casefold()).strip("-")[:60].strip("-")
    if ascii_slug:
        return ascii_slug
    cjk_slug = re.sub(r"[^a-z0-9\u4e00-\u9fff-]+", "-", seed.casefold()).strip("-")[:48].strip("-")
    if cjk_slug:
        return cjk_slug
    return f"task-{digest(f'{seed}:{fallback_idx}'.encode('utf-8'))[:8]}"
