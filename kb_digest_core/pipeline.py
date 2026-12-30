"""End-to-end multi-channel orchestrator: incremental planning, dual idle/max-age triggers, Channels A (Agentic KB + Critic), B (Tasks), and C (Weekly/Trajectory), TOCTOU guards, audit & crash recovery."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from .agent_digest import compile_kb_agentic
from .agents import stable_install_root
from .audit import MonthlyAuditStore
from .common import Deferred, Failed, atomic_write_text, digest, encode, iso_date
from .config import (
    AccessPolicy,
    DigestConfig,
    default_home_dir,
    resolve_kb_roots,
    validate_safe_paths,
)
from .kb_store import KBConflictError, KBStore, KBWriteRequest, LocalMarkdownKBStore
from .llm import ConfiguredLLMClient, LLMClient
from .sources import Header, Snapshot, discover_sessions, format_turns_for_extraction, load_snapshot
from .store import Store, writer_lock
from .task_compiler import TaskFileDiff, compile_task_channel, summarize_active_tasks_for_stage0
from .trajectory_compiler import TrajectoryFileDiff, compile_trajectory_channel
from .vault_index import VaultIndex

PIPELINE_BASE_VERSION = "v2.0"
MAX_WINDOW_BYTES = 38_000


def policy_version(cfg: DigestConfig) -> str:
    """Include write_scope, create_scope, and enabled channels so expanding scope replays uncovered namespaces cleanly."""
    sig = encode({
        "base": PIPELINE_BASE_VERSION,
        "write_scope": sorted(cfg.write_scope),
        "create_scope": sorted(cfg.effective_create_scope),
        "channels": {
            "kb": cfg.channels.kb,
            "tasks": cfg.channels.tasks,
            "weekly": cfg.channels.weekly,
            "learning_profile": cfg.channels.learning_profile,
            "contacts_owners": cfg.channels.contacts_owners,
        },
    })
    return f"{PIPELINE_BASE_VERSION}:{digest(sig)[:12]}"


@dataclass(frozen=True)
class IncrementalPlan:
    status: str  # "ready" | "up-to-date" | "empty"
    from_turn: int
    to_turn: int
    total_turns: int
    prefixes: list[str]
    rebased: bool
    floor: int
    since: float | None


@dataclass
class PlannedWrite:
    channel: str  # "kb" | "tasks" | "trajectory"
    namespace: str  # "cairn" | "personal"
    rel_path: str
    created: bool
    before: str
    after: str
    diff: list[str]
    summary: str
    expected_version: str = ""

    @property
    def ref(self) -> str:
        return f"{self.namespace}:{self.rel_path}"

    @property
    def before_sha256(self) -> str:
        return digest(self.before.encode("utf-8")) if self.before else ""


@dataclass
class DigestRunReport:
    session_key: str
    origin: str  # "auto" | "manual"
    status: str  # "applied" | "dry-run" | "no-change" | "up-to-date" | "conflict"
    from_turn: int
    to_turn: int
    total_turns: int
    planned_writes: list[PlannedWrite] = field(default_factory=list)
    written_refs: list[str] = field(default_factory=list)
    skipped_unscoped_refs: list[str] = field(default_factory=list)
    toctou_skipped_refs: list[str] = field(default_factory=list)
    extracted: dict = field(default_factory=dict)
    agent_runtime: str = ""
    agent_steps: int = 0
    agent_stop_reason: str = ""
    critic_verdicts: list[dict] = field(default_factory=list)
    stage_calls: dict[str, int] = field(default_factory=dict)
    stage_usage: dict[str, dict[str, int]] = field(default_factory=dict)
    elapsed: float = 0.0

    def to_dict(self) -> dict:
        return {
            "session": self.session_key,
            "origin": self.origin,
            "status": self.status,
            "turns": {"from": self.from_turn, "to": self.to_turn, "total": self.total_turns},
            "written_refs": self.written_refs,
            "skipped_unscoped_refs": self.skipped_unscoped_refs,
            "toctou_skipped_refs": self.toctou_skipped_refs,
            "planned_writes": [
                {
                    "channel": w.channel,
                    "ref": w.ref,
                    "created": w.created,
                    "summary": w.summary,
                    "diff": w.diff,
                }
                for w in self.planned_writes
            ],
            "extracted_counts": {
                "knowledge_facts": len(self.extracted.get("knowledge_facts") or []),
                "task_events": len(self.extracted.get("task_events") or []),
                "weekly_eligible": bool(((self.extracted.get("trajectory_signals") or {}).get("weekly_item") or {}).get("eligible")),
            },
            "agent_runtime": self.agent_runtime,
            "agent_steps": self.agent_steps,
            "agent_stop_reason": self.agent_stop_reason,
            "critic_verdicts": self.critic_verdicts,
            "stage_calls": self.stage_calls,
            "stage_usage": self.stage_usage,
            "elapsed": self.elapsed,
        }


def plan_incremental_window(
    snap: Snapshot,
    previous: dict,
    *,
    version: str = PIPELINE_BASE_VERSION,
    since: float | None = None,
) -> IncrementalPlan:
    """Compute exact incremental turn window using cryptographic prefix hashes (handles rebases safely)."""
    prefixes = snap.prefixes()
    total = len(snap.turns)
    if total == 0:
        return IncrementalPlan("empty", 0, 0, 0, prefixes, False, 0, since)

    cover = previous.get("coverage") or {}
    since = since if since is not None else cover.get("since")
    floor = 0
    count = int(cover.get("turns", 0))
    valid = bool(
        cover
        and cover.get("version") == version
        and 0 <= count <= total
        and cover.get("prefix") == prefixes[count]
    )
    if since is not None:
        floor = total
        while floor > 0 and snap.turns[floor - 1].finished >= since:
            floor -= 1
        if valid and cover.get("since") == since:
            floor = min(floor, int(cover.get("floor", floor)))

    start = max(count, floor) if valid else floor
    if start >= total:
        return IncrementalPlan("up-to-date", start, total, total, prefixes, False, floor, since)

    used = 0
    end = start
    for i in range(start, total):
        turn_bytes = sum(len(e.text.encode("utf-8")) for e in snap.turns[i].evidence if e.kind != "tool") + 64
        if end > start and used + turn_bytes > MAX_WINDOW_BYTES:
            break
        used += turn_bytes
        end = i + 1

    return IncrementalPlan("ready", start, end, total, prefixes, bool(cover and not valid), floor, since)


def _find_kb_tools() -> Path | None:
    env_p = os.environ.get("KB_TOOLS_PATH", "").strip()
    candidates = []
    if env_p:
        candidates.append(Path(env_p).expanduser())
    candidates.extend([
        stable_install_root() / "skills" / "kb" / "scripts" / "kb-tools.py",
        default_home_dir() / "skills" / "kb" / "scripts" / "kb-tools.py",
        Path.home() / ".agents/skills/kb/scripts/kb-tools.py",
    ])
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _refresh_kb_indexes(cfg: DigestConfig, kb_roots: dict[str, Path], touched_namespaces: set[str]) -> None:
    """Invoke `kb-tools.py update-index` ONLY on real configured vault roots (NEVER isolated `--vault-dir`)."""
    try:
        configured_roots = resolve_kb_roots(cfg.kb_config_path, cfg.kb_scope)
    except Deferred:
        return
    kb_tools = _find_kb_tools()
    if kb_tools is None:
        return
    child_env = {**os.environ, "KB_CONFIG_PATH": str(cfg.kb_config_path)}
    for ns in sorted(touched_namespaces):
        if ns not in kb_roots or ns not in configured_roots:
            continue
        if kb_roots[ns].resolve() != configured_roots[ns].resolve():
            continue
        cmd = [sys.executable, "-B", str(kb_tools), "update-index", "--namespace", ns, "--quiet"]
        if ns == "cairn":
            cmd.append("--recursive")
        try:
            subprocess.run(cmd, env=child_env, capture_output=True, timeout=45, check=False)
        except (subprocess.TimeoutExpired, OSError):
            pass


def _prepend_namespace_log(kb_roots: dict[str, Path], writes: list[PlannedWrite], today: str) -> None:
    """Prepend reverse-chronological entries to `<ns>/log.md` right after `# H1`."""
    by_ns: dict[str, list[PlannedWrite]] = {}
    for w in writes:
        if w.channel == "tasks" or w.rel_path.startswith("tasks/"):
            continue
        by_ns.setdefault(w.namespace, []).append(w)

    for ns, items in by_ns.items():
        base = kb_roots.get(ns)
        if not base:
            continue
        log_path = base / "log.md"
        if not log_path.is_file():
            continue
        try:
            before = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        created = [f"[[{Path(w.rel_path).stem}]]" for w in items if w.created]
        updated = [f"[[{Path(w.rel_path).stem}]]" for w in items if not w.created]
        topic_stems = [Path(w.rel_path).stem for w in items[:3]]
        topic = ", ".join(topic_stems) + (" (+more)" if len(items) > 3 else "")
        entry_lines = [
            f"## [{today}] digest | {topic}",
            "- Raw snippet(s): none.",
        ]
        if created:
            entry_lines.append(f"- Created: {', '.join(created)}.")
        if updated:
            entry_lines.append(f"- Updated: {', '.join(updated)}.")

        lines = before.splitlines()
        insert_at = 0
        for idx, line in enumerate(lines):
            if line.startswith("# "):
                insert_at = idx + 1
                break
        head = lines[:insert_at]
        tail = lines[insert_at:]
        while tail and not tail[0].strip():
            tail.pop(0)
        new_lines = head + ([""] if head else []) + entry_lines + ([""] + tail if tail else [])
        atomic_write_text(log_path, "\n".join(new_lines).rstrip() + "\n")


def _write_allowed(w: PlannedWrite, cfg: DigestConfig, access_policy: AccessPolicy | None = None) -> bool:
    if w.namespace not in cfg.write_scope:
        return False
    if w.created and (w.channel == "kb" or w.namespace == "cairn") and w.namespace not in cfg.effective_create_scope:
        return False
    if access_policy is not None:
        folder = Path(w.rel_path).parent.as_posix()
        folder = "" if folder == "." else folder
        if not access_policy.allows_write(w.namespace, folder):
            return False
    return True


def digest_snapshot(
    *,
    snap: Snapshot,
    cfg: DigestConfig,
    kb_roots: dict[str, Path] | None = None,
    kb_store: KBStore | None = None,
    llm: LLMClient,
    origin: str = "auto",
    from_turn: int = 0,
    to_turn: int | None = None,
    scope_hint: str | None = None,
    prior_manual_receipts: list[dict] | None = None,
    dry_run: bool = False,
    store: Store | None = None,
    plan: IncrementalPlan | None = None,
    access_policy: AccessPolicy | None = None,
    audit_store: MonthlyAuditStore | None = None,
    agent_runtime: str | None = None,
    require_human_new_evidence: bool | None = None,
    human_evidence_ids: set[str] | None = None,
    extra_tools: list | None = None,
) -> DigestRunReport:
    """Compile one session window across Channels A (Agentic KB + Critic), B (Tasks), and C (Weekly/Trajectory)."""
    t0 = time.time()
    eff_runtime = agent_runtime or cfg.agent_runtime
    eff_req_human = cfg.require_human_new_evidence if require_human_new_evidence is None else bool(require_human_new_evidence)
    to_turn = len(snap.turns) if to_turn is None else to_turn
    window_turns = snap.turns[from_turn:to_turn]
    session_date = iso_date(window_turns[-1].finished if (window_turns and window_turns[-1].finished) else snap.activity)

    eff_store: KBStore = kb_store if kb_store is not None else LocalMarkdownKBStore(kb_roots or {})
    eff_roots: dict[str, Path] = kb_roots if kb_roots is not None else dict(getattr(eff_store, "roots", {}))
    vault = VaultIndex(eff_store, access_policy=access_policy)
    personal_root = eff_roots.get("personal")
    cairn_root = eff_roots.get("cairn")

    turns_text = format_turns_for_extraction(window_turns, start_turn_index=from_turn + 1, max_bytes=MAX_WINDOW_BYTES)
    need_non_kb = bool(
        (cfg.channels.tasks and personal_root is not None)
        or cfg.channels.weekly
        or cfg.channels.learning_profile
        or cfg.channels.contacts_owners
    )

    extracted: dict = {}
    task_events: list[dict] = []
    traj_signals: dict = {}
    active_tasks_digest = ""
    if cfg.channels.tasks and personal_root is not None:
        active_tasks_text = ""
        at = personal_root / "tasks" / "active.md"
        if at.is_file():
            active_tasks_text = at.read_text(encoding="utf-8", errors="replace")
        active_tasks_digest = summarize_active_tasks_for_stage0(active_tasks_text)

    planned_by_ref: dict[str, PlannedWrite] = {}
    agent_runtime_used = ""
    agent_steps = 0
    agent_stop_reason = ""
    critic_verdicts: list[dict] = []
    eligible_kb_refs_for_weekly: list[str] = []
    channel_a_overrides: dict[str, str] = {}

    if cfg.channels.kb or need_non_kb:
        ag_res = compile_kb_agentic(
            conversation_text=turns_text,
            project_cwd=str(snap.header.cwd),
            vault=vault,
            llm=llm,
            session_date=session_date,
            scope_hint=scope_hint,
            prior_manual_receipts=prior_manual_receipts,
            owner_name=cfg.user_display_name,
            extra_tools=extra_tools,
            require_human_new_evidence=eff_req_human,
            human_evidence_ids=human_evidence_ids,
            runtime=eff_runtime,
            enable_kb=cfg.channels.kb,
            enable_tasks=bool(cfg.channels.tasks and personal_root is not None),
            enable_weekly=cfg.channels.weekly,
            enable_learning_profile=cfg.channels.learning_profile,
            enable_contacts=cfg.channels.contacts_owners,
            active_tasks_digest=active_tasks_digest,
        )
        agent_runtime_used = ag_res.runtime
        agent_steps = ag_res.steps
        agent_stop_reason = ag_res.stop_reason
        critic_verdicts = ag_res.critic_verdicts
        task_events = list(ag_res.task_events or ())
        traj_signals = dict(ag_res.trajectory_signals or {})
        extracted = {"task_events": task_events, "trajectory_signals": traj_signals}
        if cfg.channels.kb:
            for ref, ch in sorted(ag_res.changes.items()):
                ns, _, rel = ref.partition(":")
                pw = PlannedWrite(
                    channel="kb",
                    namespace=ns,
                    rel_path=rel,
                    created=ch.created,
                    before=ch.before,
                    after=ch.after,
                    diff=ch.diff,
                    summary=f"{'create' if ch.created else 'update'} (edits={ch.applied_edits}, critic={ch.critic_action})",
                    expected_version="" if ch.created else vault.version_of(ref),
                )
                planned_by_ref[ref] = pw
                channel_a_overrides[ref] = ch.after
                if dry_run or not cfg.write_scope or _write_allowed(pw, cfg, access_policy):
                    eligible_kb_refs_for_weekly.append(ref)

    if cfg.channels.tasks and personal_root is not None and task_events:
        task_diffs: list[TaskFileDiff] = compile_task_channel(
            task_events=task_events,
            personal_root=personal_root,
            llm=None,
            session_date=session_date,
        )
        for td in task_diffs:
            pw = PlannedWrite(
                channel="tasks",
                namespace="personal",
                rel_path=td.rel_path,
                created=td.created,
                before=td.before,
                after=td.after,
                diff=td.diff,
                summary=", ".join(td.events_applied),
            )
            planned_by_ref[pw.ref] = pw

    if (cfg.channels.weekly or cfg.channels.learning_profile or cfg.channels.contacts_owners) and traj_signals:
        traj_diffs: list[TrajectoryFileDiff] = compile_trajectory_channel(
            trajectory_signals=traj_signals,
            kb_written_refs=eligible_kb_refs_for_weekly,
            personal_root=personal_root,
            cairn_root=cairn_root,
            session_date=session_date,
            enable_weekly=cfg.channels.weekly,
            enable_learning_profile=cfg.channels.learning_profile,
            enable_contacts=cfg.channels.contacts_owners,
            existing_overrides=channel_a_overrides,
        )
        for tr in traj_diffs:
            ref = f"{tr.namespace}:{tr.rel_path}"
            if ref in planned_by_ref:
                prev_pw = planned_by_ref[ref]
                planned_by_ref[ref] = PlannedWrite(
                    channel=prev_pw.channel,
                    namespace=prev_pw.namespace,
                    rel_path=prev_pw.rel_path,
                    created=prev_pw.created,
                    before=prev_pw.before,
                    after=tr.after,
                    diff=tr.diff,
                    summary=f"{prev_pw.summary} + {tr.reason}",
                    expected_version=prev_pw.expected_version,
                )
            else:
                planned_by_ref[ref] = PlannedWrite(
                    channel="trajectory",
                    namespace=tr.namespace,
                    rel_path=tr.rel_path,
                    created=tr.created,
                    before=tr.before,
                    after=tr.after,
                    diff=tr.diff,
                    summary=tr.reason,
                )

    planned = list(planned_by_ref.values())

    effective_dry_run = dry_run or (not cfg.write_scope)
    written_items: list[PlannedWrite] = []
    written_refs: list[str] = []
    skipped_unscoped: list[str] = []
    toctou_skipped: list[str] = []
    index_namespaces: set[str] = set()
    now = time.time()
    job_id = digest(f"{snap.header.key}:{origin}:{from_turn}:{to_turn}:{now}".encode())[:20]

    if not planned:
        status = "no-change"
    elif effective_dry_run:
        status = "dry-run"
        skipped_unscoped = [w.ref for w in planned if not _write_allowed(w, cfg, access_policy)]
    else:
        eligible_writes = [w for w in planned if _write_allowed(w, cfg, access_policy)]
        skipped_unscoped = [w.ref for w in planned if not _write_allowed(w, cfg, access_policy)]

        precheck_conflicts: list[str] = []
        write_reqs: list[tuple[PlannedWrite, KBWriteRequest]] = []
        for w in eligible_writes:
            exp_ver = w.expected_version or (
                f"sha256:{w.before_sha256}" if (not w.created and w.before_sha256) else ""
            )
            req = KBWriteRequest(ref=w.ref, content=w.after, created=w.created, expected_version=exp_ver)
            conflict_err = eff_store.check_write(req, access_policy=access_policy)
            if conflict_err is not None:
                precheck_conflicts.append(w.ref)
                continue
            write_reqs.append((w, req))

        if precheck_conflicts:
            toctou_skipped.extend(precheck_conflicts)
            status = "conflict"
        else:
            if store is not None and write_reqs:
                store.stage_publication(
                    snap.header.key,
                    {
                        "job": job_id,
                        "origin": origin,
                        "namespaces": sorted({w.namespace for w, _ in write_reqs if w.channel != "tasks"}),
                        "refs": [w.ref for w, _ in write_reqs],
                        "staged_at": now,
                    },
                )

            for w, req in write_reqs:
                try:
                    eff_store.write_document(req, access_policy=access_policy)
                except (KBConflictError, Deferred):
                    toctou_skipped.append(w.ref)
                    continue
                written_items.append(w)
                written_refs.append(w.ref)
                if w.channel != "tasks" and not w.rel_path.startswith("tasks/"):
                    index_namespaces.add(w.namespace)

            if written_items:
                if eff_roots:
                    _prepend_namespace_log(eff_roots, written_items, session_date)
                if audit_store is not None:
                    try:
                        audit_store.record_local_writes(
                            batch_id=job_id,
                            recorded_at=now,
                            trigger="local_manual_digest" if origin == "manual" else "local_auto_digest",
                            session_key=snap.header.key,
                            actor_name=cfg.user_display_name or "kb-digest-core",
                            focus=scope_hint or "",
                            writes=[
                                {
                                    "ref": w.ref,
                                    "channel": w.channel,
                                    "created": w.created,
                                    "before": w.before,
                                    "after": w.after,
                                    "summary": w.summary,
                                }
                                for w in written_items
                            ],
                        )
                    except Exception as exc:  # noqa: BLE001
                        print(f"[kb-digest-core] audit warning: {exc}", file=sys.stderr)
            if cfg.update_kb_index and index_namespaces and eff_roots:
                _refresh_kb_indexes(cfg, eff_roots, index_namespaces)

            if toctou_skipped:
                status = "partial-conflict" if written_refs else "conflict"
                if store is not None:
                    store.clear_publication(snap.header.key)
            elif written_refs:
                status = "applied"
            else:
                status = "no-change"

    if store is not None and not effective_dry_run and status not in ("conflict", "partial-conflict"):
        receipt = {
            "job": job_id,
            "session": snap.header.key,
            "origin": origin,
            "status": status,
            "at": now,
            "from_turn": from_turn,
            "to_turn": to_turn,
            "written_refs": written_refs,
            "scope_hint": scope_hint,
        }
        sess_rec = None
        if origin != "manual" and plan is not None:
            sess_rec = {
                "key": snap.header.key,
                "harness": snap.header.harness,
                "cwd": str(snap.header.cwd),
                "updated": now,
                "last_status": status,
                "coverage": {
                    "version": policy_version(cfg),
                    "turns": to_turn,
                    "prefix": plan.prefixes[to_turn],
                    "floor": plan.floor,
                    "since": plan.since,
                },
                "total_turns": len(snap.turns),
                "source_mtime": snap.header.stamp.modified,
                "source_size": snap.header.stamp.size,
                "last_written": written_refs,
            }
        store.commit_run(
            session_key=snap.header.key,
            updated=now,
            session_record=sess_rec,
            receipt=receipt,
            origin=origin,
        )

    calls = dict(getattr(llm, "stage_calls", {}))
    usage = {k: dict(v) for k, v in getattr(llm, "stage_usage", {}).items()}
    return DigestRunReport(
        session_key=snap.header.key,
        origin=origin,
        status=status,
        from_turn=from_turn,
        to_turn=to_turn,
        total_turns=len(snap.turns),
        planned_writes=planned,
        written_refs=written_refs,
        skipped_unscoped_refs=skipped_unscoped,
        toctou_skipped_refs=toctou_skipped,
        extracted=extracted,
        agent_runtime=agent_runtime_used,
        agent_steps=agent_steps,
        agent_stop_reason=agent_stop_reason,
        critic_verdicts=critic_verdicts,
        stage_calls=calls,
        stage_usage=usage,
        elapsed=round(time.time() - t0, 2),
    )


def inspect_due_queue(
    cfg: DigestConfig,
    heads: list[Header],
    *,
    sessions_by_key: dict[str, dict],
    now: float | None = None,
    max_parse: int = 200,
    time_budget_s: float = 1.5,
) -> dict[str, int]:
    """Classify eligible idle/max-age candidate sessions into `due`, `up_to_date`, `backed_off`, and `unreadable`."""
    ver = policy_version(cfg)
    now_ts = now or time.time()
    deadline = time.monotonic() + time_budget_s
    due = 0
    up_to_date = 0
    backed_off = 0
    unreadable = 0
    parsed = 0

    def _is_backed_off_rec(rec: dict, boundary: str | None) -> bool:
        fail_obj = rec.get("failure")
        if not isinstance(fail_obj, dict):
            return False
        if boundary and fail_obj.get("boundary") and fail_obj.get("boundary") != boundary:
            return False
        if fail_obj.get("paused"):
            return True
        retry_after = float(fail_obj.get("retry_after") or 0.0)
        return now_ts < retry_after

    for hdr in heads:
        prev = sessions_by_key.get(hdr.key) or {}
        fail = prev.get("failure") if isinstance(prev.get("failure"), dict) else None
        cov = prev.get("coverage") if isinstance(prev.get("coverage"), dict) else {}

        # Fast O(1) complete-stamp hit
        if (
            not fail
            and cov.get("version") == ver
            and prev.get("total_turns") is not None
            and int(cov.get("turns", -1)) == int(prev["total_turns"])
            and prev.get("source_mtime") == hdr.stamp.modified
            and prev.get("source_size") == hdr.stamp.size
            and (not cfg.activated_at or cov.get("since") == cfg.activated_at)
        ):
            up_to_date += 1
            continue

        # Fast O(1) failure without boundary
        if fail and not fail.get("boundary") and _is_backed_off_rec(prev, None):
            backed_off += 1
            continue

        # Exact fallback within parse and wall-clock budgets
        if parsed < max_parse and time.monotonic() < deadline:
            parsed += 1
            try:
                snap = load_snapshot(hdr)
            except (Deferred, OSError):
                unreadable += 1
                continue
            if _is_backed_off_rec(prev, snap.boundary):
                backed_off += 1
                continue
            plan = plan_incremental_window(snap, prev, version=ver, since=cfg.activated_at or None)
            if plan.status == "ready":
                due += 1
            else:
                up_to_date += 1
            continue

        # Budget-exhausted fallback
        if fail and _is_backed_off_rec(prev, None):
            backed_off += 1
        elif (
            cov.get("version") == ver
            and prev.get("total_turns") is not None
            and int(cov.get("turns", -1)) == int(prev["total_turns"])
            and hdr.stamp.modified <= float(prev.get("updated") or 0.0)
        ):
            up_to_date += 1
        else:
            due += 1

    return {
        "due": due,
        "up_to_date": up_to_date,
        "backed_off": backed_off,
        "unreadable": unreadable,
        "eligible_candidates": len(heads),
    }


def _recover_pending_publications(store: Store, cfg: DigestConfig, kb_roots: dict[str, Path]) -> int:
    pending = store.pending_publications()
    if not pending:
        return 0
    ns_to_refresh: set[str] = set()
    for key, rec in pending:
        for ns in (rec.get("namespaces") or []):
            if ns in kb_roots:
                ns_to_refresh.add(ns)
        store.clear_publication(key)
    if cfg.update_kb_index and ns_to_refresh:
        _refresh_kb_indexes(cfg, kb_roots, ns_to_refresh)
    return len(pending)


def run_background_once(
    *,
    state_dir: Path,
    cfg: DigestConfig,
    kb_roots: dict[str, Path] | None = None,
    llm_factory=None,
    dry_run: bool = False,
    limit: int | None = None,
    now: float | None = None,
    access_policy: AccessPolicy | None = None,
) -> dict:
    """Discover idle or max-age-due sessions across enabled agents and digest up to `max_jobs` within tick deadline."""
    if not cfg.enabled:
        return {
            "status": "paused",
            "reason": "disabled-in-config",
            "discovered": 0,
            "processed": 0,
            "errors": [],
            "recovered_pending": 0,
            "skipped": {"disabled-in-config": 1},
            "reports": [],
        }
    kb_roots = kb_roots or resolve_kb_roots(cfg.kb_config_path, cfg.kb_scope)
    validate_safe_paths(state_dir, cfg, kb_roots)
    now_ts = now or time.time()
    reports: list[dict] = []
    errors: list[dict] = []

    effective_limit = cfg.max_jobs if limit is None else max(1, limit)
    tick_deadline = time.monotonic() + cfg.tick_deadline_seconds
    ver = policy_version(cfg)
    audit_store = MonthlyAuditStore(state_dir / "audit")

    with writer_lock(state_dir), Store(state_dir, write=True) as store:
        recovered = _recover_pending_publications(store, cfg, kb_roots)
        pending_map = store.pending_map() if cfg.max_age_seconds > 0 else {}
        active_heads = []
        heads, skipped = discover_sessions(
            cfg,
            now=now_ts,
            pending_since_by_key=pending_map if cfg.max_age_seconds > 0 else None,
            active_out=active_heads if cfg.max_age_seconds > 0 else None,
        )
        # Track earliest pending modification time for continuously active sessions (`max_age_seconds` dual trigger)
        for ah in active_heads:
            prev = store.get_session(ah.key)
            prev_upd = float(prev.get("updated") or 0.0)
            if not prev or ah.stamp.modified > prev_upd:
                store.note_pending(ah.key, pending_since=ah.stamp.modified, now=now_ts)

        processed = 0
        for hdr in heads:
            if processed >= effective_limit:
                skipped["max-jobs-reached"] += 1
                break
            if processed > 0 and time.monotonic() >= tick_deadline:
                skipped["tick-deadline-reached"] += 1
                break
            try:
                snap = load_snapshot(hdr)
            except Deferred as exc:
                skipped[str(exc)] += 1
                continue
            backoff_reason = store.is_backed_off(hdr.key, boundary=snap.boundary, now=now_ts)
            if backoff_reason:
                skipped[backoff_reason] += 1
                continue
            prev = store.get_session(hdr.key)
            plan = plan_incremental_window(snap, prev, version=ver, since=cfg.activated_at or None)
            if plan.status != "ready":
                if plan.status == "up-to-date" and prev.get("pending_since"):
                    store.clear_pending(hdr.key)
                skipped[plan.status] += 1
                continue
            manual_recs = store.get_manual_receipts(hdr.key)
            client = llm_factory() if llm_factory else ConfiguredLLMClient(cfg.llm)
            try:
                rep = digest_snapshot(
                    snap=snap,
                    cfg=cfg,
                    kb_roots=kb_roots,
                    llm=client,
                    origin="auto",
                    from_turn=plan.from_turn,
                    to_turn=plan.to_turn,
                    prior_manual_receipts=manual_recs,
                    dry_run=dry_run,
                    store=store,
                    plan=plan,
                    access_policy=access_policy,
                    audit_store=audit_store,
                )
                reports.append(rep.to_dict())
                processed += 1
                if dry_run or not cfg.write_scope:
                    shadow_dir = state_dir / "shadow"
                    shadow_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    safe_name = hdr.key.replace(":", "__").replace("/", "_")
                    atomic_write_text(
                        shadow_dir / f"{safe_name}.json",
                        json.dumps(rep.to_dict(), ensure_ascii=False, indent=2) + "\n",
                        mode=0o600,
                    )
            except Exception as exc:  # noqa: BLE001
                if not isinstance(exc, (Failed, Deferred)):
                    traceback.print_exc(file=sys.stderr)
                err_label = f"{type(exc).__name__}: {exc}"
                fail_info = store.record_failure(
                    session_key=hdr.key,
                    boundary=snap.boundary,
                    error=err_label,
                    now=now_ts,
                )
                errors.append({"session": hdr.key, "error": err_label, "failure": fail_info})
                processed += 1

    return {
        "discovered": len(heads),
        "processed": len(reports),
        "errors": errors,
        "recovered_pending": recovered,
        "skipped": dict(skipped),
        "reports": reports,
    }
