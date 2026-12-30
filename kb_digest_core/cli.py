"""Unified cross-platform CLI entrypoint for `kb-digest-core`.

Commands: setup, init, run, manual, sync, tidy, enable, disable, config, agents, retry,
          status, doctor, audit, growth-summary, search, read, install, uninstall.
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from .agent_runtime import _is_exec_available, detect_available_runtimes
from .agents import (
    BUILTIN_AGENTS,
    CLI_SHIM_MARKER,
    build_default_kb_config,
    detect_local_agents,
    ensure_kb_layout,
    find_bundled_skills_dir,
    inspect_agent_skills,
    install_agent_skills,
    install_cli_shim,
    remove_agent_skills,
    stable_install_root,
    stable_python_executable,
    sync_capability_targets,
    write_kb_config,
)
from .audit import MonthlyAuditStore
from .common import Deferred, Failed, atomic_write_text
from .config import (
    DigestConfig,
    LLMConfig,
    STAGES,
    SourcesConfig,
    VALID_AGENT_RUNTIMES,
    VALID_BACKENDS,
    default_home_dir,
    default_kb_config_path,
    load_config,
    resolve_claude_bin,
    resolve_codex_bin,
    resolve_kb_roots,
    resolve_pi_bin,
    save_config,
    validate_safe_paths,
)
from .llm import ConfiguredLLMClient
from .maintenance import sync_cairn_kb, tidy_kb
from .pipeline import _find_kb_tools, digest_snapshot, inspect_due_queue, run_background_once
from .search_engine import SearchBudgets, kb_search
from .sources import discover_sessions, snapshot_from_manual_dict
from .store import Store, ensure_private, writer_lock
from .trajectory_compiler import synthesize_growth_trajectory
from .ux import (
    apply_config_set,
    describe_write_mode,
    format_agents_text,
    format_audit_text,
    format_config_text,
    format_doctor_text,
    format_status_text,
    parse_since_to_epoch,
    resolve_output_format,
    run_setup_wizard,
    summarize_audit_rows,
)
from .vault_index import VaultIndex

DEFAULT_LAUNCHD_LABEL = "local.kb-auto-digest"
DEFAULT_PLIST_PATH = Path.home() / "Library/LaunchAgents" / f"{DEFAULT_LAUNCHD_LABEL}.plist"
DEFAULT_WINDOWS_TASK_NAME = "KBDigestAutoRun"


def _add_format_flags(parser: argparse.ArgumentParser) -> None:
    grp = parser.add_mutually_exclusive_group()
    grp.add_argument("--json", dest="json_out", action="store_true", help="Force JSON output")
    grp.add_argument("--text", dest="text_out", action="store_true", help="Force human-readable text output")


def _emit(payload: dict, *, args, text_fn) -> None:
    if resolve_output_format(args) == "text":
        print(text_fn(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def _load_or_default(state_dir: Path) -> DigestConfig:
    cfg_path = state_dir / "config.json"
    if cfg_path.is_file():
        return load_config(cfg_path)
    return DigestConfig(kb_config_path=default_kb_config_path(state_dir))


def _resolve_roots(args, cfg: DigestConfig) -> dict[str, Path]:
    if getattr(args, "vault_dir", None):
        vdir = Path(args.vault_dir).expanduser().resolve()
        roots = {}
        for ns in cfg.kb_scope:
            p = vdir / ns
            if p.is_dir():
                roots[ns] = p
        if not roots:
            raise Deferred(f"no-namespace-dirs-under:{vdir}")
        return roots
    return resolve_kb_roots(cfg.kb_config_path, cfg.kb_scope)


def _scheduler_status(plist_path: Path | None = None, task_name: str = DEFAULT_WINDOWS_TASK_NAME) -> dict:
    if sys.platform == "darwin":
        plist = plist_path or DEFAULT_PLIST_PATH
        try:
            plist_exists = plist.is_file()
        except OSError as exc:
            return {"platform": "darwin", "status": "warn", "installed": False, "summary": f"cannot inspect {plist}: {exc}"}
        if not plist_exists:
            return {"platform": "darwin", "status": "warn", "installed": False, "summary": f"plist not installed ({plist})"}
        plist_label = DEFAULT_LAUNCHD_LABEL
        cellar_python: str | None = None
        cellar_pythonpath: str | None = None
        try:
            plist_data = plistlib.loads(plist.read_bytes())
            plist_label = str(plist_data.get("Label") or DEFAULT_LAUNCHD_LABEL)
            prog_args = plist_data.get("ProgramArguments") or []
            if prog_args and isinstance(prog_args[0], str) and "/Cellar/python@" in prog_args[0]:
                cellar_python = prog_args[0]
            env_py_path = str((plist_data.get("EnvironmentVariables") or {}).get("PYTHONPATH") or "")
            if "/Cellar/" in env_py_path:
                cellar_pythonpath = env_py_path
        except Exception:  # noqa: BLE001
            pass
        try:
            proc = subprocess.run(["launchctl", "list", plist_label], capture_output=True, text=True, timeout=5, check=False)
            loaded = proc.returncode == 0
            status = "ok" if (loaded and cellar_python is None and cellar_pythonpath is None) else "warn"
            summary = f"launchd {plist_label} ({'loaded' if loaded else 'not loaded'})"
            if cellar_python is not None:
                summary += "; uses versioned Homebrew Cellar python — rerun kb-digest install"
            if cellar_pythonpath is not None:
                summary += "; uses versioned Homebrew Cellar PYTHONPATH — rerun kb-digest install"
            out = {
                "platform": "darwin",
                "status": status,
                "installed": True,
                "loaded": loaded,
                "label": plist_label,
                "plist": str(plist),
                "summary": summary,
            }
            if cellar_python is not None:
                out["cellar_python"] = cellar_python
            if cellar_pythonpath is not None:
                out["cellar_pythonpath"] = cellar_pythonpath
            return out
        except OSError as exc:
            return {"platform": "darwin", "status": "warn", "installed": True, "loaded": False, "summary": str(exc)}
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                ["schtasks", "/Query", "/TN", task_name],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            found = proc.returncode == 0
            return {
                "platform": "win32",
                "status": "ok" if found else "warn",
                "installed": found,
                "task_name": task_name,
                "summary": f"schtasks {task_name} ({'installed' if found else 'not installed'})",
            }
        except OSError as exc:
            return {"platform": "win32", "status": "warn", "installed": False, "summary": str(exc)}
    return {
        "platform": sys.platform,
        "status": "ok",
        "installed": False,
        "summary": "manual cron/systemd (run `kb-digest install --dry-run` for templates)",
    }


def _build_windows_schtasks_args(
    *,
    task_name: str,
    interval: int,
    python_bin: str,
    state_dir: Path,
    script: Path | None,
    repo_root: Path | None = None,
) -> list[str]:
    mins = max(1, round(int(interval) / 60))
    if script is not None:
        tr = f'"{python_bin}" -B "{script}" --home "{state_dir}" run --once'
    else:
        root = str(stable_install_root(repo_root))
        tr = f'cmd /c set "PYTHONPATH={root}" && "{python_bin}" -B -m kb_digest_core.cli --home "{state_dir}" run --once'
    return [
        "schtasks",
        "/Create",
        "/SC", "MINUTE",
        "/MO", str(mins),
        "/TN", task_name,
        "/TR", tr,
        "/F",
    ]


def cmd_setup(args, state_dir: Path) -> int:
    sched_fn = None
    if sys.platform in ("darwin", "win32"):
        def _install_sched(home_dir: Path) -> dict:
            inst_args = argparse.Namespace(
                label=DEFAULT_LAUNCHD_LABEL,
                task_name=DEFAULT_WINDOWS_TASK_NAME,
                plist=DEFAULT_PLIST_PATH,
                interval=300,
                python=None,
                entrypoint=None,
                dry_run=False,
            )
            cmd_install(inst_args, home_dir)
            return {"installed": True, "platform": sys.platform}

        sched_fn = _install_sched

    res = run_setup_wizard(
        home_dir=state_dir,
        install_mode=args.install_mode,
        install_scheduler_fn=sched_fn,
        install_cli_shim_fn=install_cli_shim,
    )
    if getattr(args, "json_out", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_init(args, state_dir: Path) -> int:
    ensure_private(state_dir, directory=True, create=True)
    cfg_path = state_dir / "config.json"
    if cfg_path.is_file() and not args.force:
        raise Deferred(f"config-already-exists:{cfg_path} (pass --force to overwrite)")

    llm = LLMConfig(
        default_backend=args.backend,
        default_model=args.model,
        openai_base_url=args.openai_base_url,
        openai_api_key_env=args.openai_api_key_env,
        openai_send_reasoning_effort=bool(args.openai_reasoning_effort),
    )
    allowed = tuple(
        Path(p).expanduser()
        for p in (args.allowed_cwd or [str(Path.home() / "code"), str(Path.home() / ".codex/worktrees")])
    )
    exact = tuple(Path(p).expanduser() for p in (args.exact_cwd or [str(Path.home())]))
    ag_cwd = Path(args.antigravity_cwd).expanduser() if args.antigravity_cwd else None
    kb_cfg_path = Path(args.kb_config).expanduser() if args.kb_config else default_kb_config_path(state_dir)
    if args.kb_dir:
        kb_dir = Path(args.kb_dir).expanduser().resolve()
        ensure_kb_layout(kb_dir, home_dir=state_dir)
        if not kb_cfg_path.is_file() or args.force:
            write_kb_config(kb_cfg_path, build_default_kb_config(kb_dir))
    cfg = DigestConfig(
        enabled=True,
        activated_at=time.time() if args.from_now else 0.0,
        idle_seconds=args.idle_seconds,
        max_age_seconds=args.max_age_seconds,
        max_jobs=args.max_jobs,
        allowed_cwds=allowed,
        exact_cwds=exact,
        write_scope=tuple(args.write_scope or ()),
        create_scope=None if args.create_scope is None else tuple(args.create_scope),
        agent_runtime=args.agent_runtime,
        require_human_new_evidence=bool(args.require_human_new_evidence),
        installed_agents=tuple(args.install_agents or ()),
        kb_config_path=kb_cfg_path,
        user_display_name=args.owner_name or "",
        llm=llm,
        sources=SourcesConfig(
            enabled=tuple(args.harnesses or ("pi", "codex", "claude", "antigravity")),
            antigravity_default_cwd=ag_cwd,
        ),
    )
    kb_roots = None
    try:
        kb_roots = resolve_kb_roots(cfg.kb_config_path, cfg.kb_scope)
    except Deferred:
        pass
    validate_safe_paths(state_dir, cfg, kb_roots)
    save_config(cfg_path, cfg)
    with Store(state_dir, write=True):
        pass
    print(json.dumps({"state_dir": str(state_dir), "config": cfg.to_dict(redact_headers=True)}, ensure_ascii=False, indent=2))
    return 0


def cmd_enable(args, state_dir: Path) -> int:
    del args
    cfg_path = state_dir / "config.json"
    cfg = load_config(cfg_path)
    updated = replace(cfg, enabled=True)
    save_config(cfg_path, updated)
    print(json.dumps({"enabled": True, "config_path": str(cfg_path), "mode": describe_write_mode(updated)}, ensure_ascii=False, indent=2))
    return 0


def cmd_disable(args, state_dir: Path) -> int:
    del args
    cfg_path = state_dir / "config.json"
    cfg = load_config(cfg_path)
    updated = replace(cfg, enabled=False)
    save_config(cfg_path, updated)
    print(json.dumps({"enabled": False, "config_path": str(cfg_path), "mode": describe_write_mode(updated)}, ensure_ascii=False, indent=2))
    return 0


def cmd_config(args, state_dir: Path) -> int:
    cfg_path = state_dir / "config.json"
    if args.cfg_cmd == "show":
        cfg = _load_or_default(state_dir)
        if resolve_output_format(args) == "text":
            print(format_config_text(cfg, state_dir))
        else:
            print(json.dumps({"home_dir": str(state_dir), "mode": describe_write_mode(cfg), "config": cfg.to_dict(redact_headers=True)}, ensure_ascii=False, indent=2))
        return 0
    if args.cfg_cmd == "set":
        cfg = load_config(cfg_path)
        updated = apply_config_set(cfg, args.key, args.value, state_dir=state_dir)
        save_config(cfg_path, updated)
        print(json.dumps({"updated": True, "key": args.key, "mode": describe_write_mode(updated), "config_path": str(cfg_path)}, ensure_ascii=False, indent=2))
        return 0
    return 1


def cmd_agents(args, state_dir: Path) -> int:
    cfg_path = state_dir / "config.json"
    skills_src = find_bundled_skills_dir()
    if args.agents_cmd == "list":
        cfg = _load_or_default(state_dir)
        det = detect_local_agents()
        agents_info = {}
        for name in BUILTIN_AGENTS:
            agents_info[name] = {
                "detected": det.get(name, {}),
                "installed": inspect_agent_skills(name, skills_src=skills_src),
            }
        payload = {
            "skills_src": str(skills_src) if skills_src else None,
            "configured": list(cfg.installed_agents),
            "agents": agents_info,
        }
        _emit(payload, args=args, text_fn=format_agents_text)
        return 0

    custom_dir = Path(args.skills_dir).expanduser() if getattr(args, "skills_dir", None) else None
    if args.agents_cmd == "install":
        reports = []
        chosen: list[str] = []
        for ag in args.targets:
            rep = install_agent_skills(
                ag,
                skills_src=skills_src,
                target_skills_dir=custom_dir,
                mode=args.mode,
                force=bool(args.force),
            )
            reports.append(rep)
            if ag in BUILTIN_AGENTS:
                chosen.append(ag)
        extra_inst = (Path(args.instruction_file).expanduser(),) if getattr(args, "instruction_file", None) else ()
        if cfg_path.is_file():
            cfg = load_config(cfg_path)
            merged_agents = tuple(dict.fromkeys([*cfg.installed_agents, *chosen]))
            save_config(cfg_path, replace(cfg, installed_agents=merged_agents))
            sync_capability_targets(cfg.kb_config_path, merged_agents, extra_instruction_files=extra_inst)
        elif extra_inst or chosen:
            sync_capability_targets(default_kb_config_path(state_dir), tuple(chosen), extra_instruction_files=extra_inst)
        print(json.dumps({"installed": reports}, ensure_ascii=False, indent=2))
        return 0

    if args.agents_cmd == "remove":
        reports = []
        removed_names: set[str] = set()
        for ag in args.targets:
            rep = remove_agent_skills(ag, skills_src=skills_src, target_skills_dir=custom_dir)
            reports.append(rep)
            removed_names.add(ag)
        if cfg_path.is_file():
            cfg = load_config(cfg_path)
            remaining = tuple(a for a in cfg.installed_agents if a not in removed_names)
            save_config(cfg_path, replace(cfg, installed_agents=remaining))
            sync_capability_targets(cfg.kb_config_path, remaining)
        print(json.dumps({"removed": reports}, ensure_ascii=False, indent=2))
        return 0
    return 1


def cmd_retry(args, state_dir: Path) -> int:
    if not (state_dir / "state.sqlite3").is_file():
        print(json.dumps({"reset": [], "note": "state DB not initialized yet"}))
        return 0
    if not args.all_paused and not args.session_key:
        raise ValueError("specify a session_key or pass --all-paused")
    with writer_lock(state_dir), Store(state_dir, write=True) as store:
        reset = store.clear_failure(args.session_key, all_paused=bool(args.all_paused))
    print(json.dumps({"reset": reset, "count": len(reset)}, ensure_ascii=False, indent=2))
    return 0


def cmd_run(args, state_dir: Path) -> int:
    cfg = _load_or_default(state_dir)
    if args.write_scope is not None:
        cfg = replace(cfg, write_scope=tuple(args.write_scope))
    if args.agent_runtime is not None:
        cfg = replace(cfg, agent_runtime=args.agent_runtime)
    if not cfg.enabled and not args.dry_run:
        res = run_background_once(state_dir=state_dir, cfg=cfg, kb_roots=None, dry_run=False, limit=args.limit)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    roots = _resolve_roots(args, cfg)
    res = run_background_once(
        state_dir=state_dir,
        cfg=cfg,
        kb_roots=roots,
        llm_factory=lambda: ConfiguredLLMClient(cfg.llm, model_override=args.model, backend_override=args.backend),
        dry_run=args.dry_run,
        limit=args.limit,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_manual(args, state_dir: Path) -> int:
    cfg = _load_or_default(state_dir)
    if args.write_scope is not None:
        cfg = replace(cfg, write_scope=tuple(args.write_scope))
    if args.agent_runtime is not None:
        cfg = replace(cfg, agent_runtime=args.agent_runtime)
    roots = _resolve_roots(args, cfg)
    doc = json.loads(Path(args.input).read_bytes())
    snap = snapshot_from_manual_dict(doc)
    client = ConfiguredLLMClient(cfg.llm, model_override=args.model, backend_override=args.backend)
    audit_store = MonthlyAuditStore(state_dir / "audit")

    if args.dry_run or not cfg.write_scope:
        rep = digest_snapshot(
            snap=snap,
            cfg=cfg,
            kb_roots=roots,
            llm=client,
            origin="manual",
            scope_hint=args.scope,
            dry_run=True,
        )
    else:
        with writer_lock(state_dir), Store(state_dir, write=True) as store:
            rep = digest_snapshot(
                snap=snap,
                cfg=cfg,
                kb_roots=roots,
                llm=client,
                origin="manual",
                scope_hint=args.scope,
                dry_run=False,
                store=store,
                audit_store=audit_store,
            )
    print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_status(args, state_dir: Path) -> int:
    cfg = _load_or_default(state_dir)
    pending_map: dict[str, float] = {}
    recent_sessions: list[dict] = []
    recent_receipts: list[dict] = []
    paused_sessions: list[dict] = []
    errored_sessions: list[dict] = []
    pending = 0
    runs_today = 0
    applied_runs_today = 0
    sessions_by_key: dict[str, dict] = {}
    now = time.time()
    today_start = parse_since_to_epoch("today", now=now)
    week_start = now - 7 * 86400.0
    if (state_dir / "state.sqlite3").is_file():
        with Store(state_dir, write=False) as store:
            all_s = store.all_sessions()
            sessions_by_key = {str(s["key"]): s for s in all_s if s.get("key")}
            recent_sessions = all_s[:15]
            for s in all_s:
                fail = s.get("failure") if isinstance(s.get("failure"), dict) else {}
                if fail.get("paused"):
                    paused_sessions.append({
                        "key": s.get("key"),
                        "attempts": fail.get("attempts", 0),
                        "last_error": fail.get("last_error", ""),
                    })
                elif s.get("last_status") == "error":
                    errored_sessions.append({
                        "key": s.get("key"),
                        "attempts": fail.get("attempts", 0),
                        "last_error": fail.get("last_error", ""),
                    })
            all_recent_receipts = store.recent_receipts(limit=200)
            recent_receipts = all_recent_receipts[:15]
            for r in all_recent_receipts:
                if float(r.get("at") or 0) >= today_start:
                    runs_today += 1
                    if r.get("status") == "applied":
                        applied_runs_today += 1
            pending = len(store.pending_publications())
            pending_map = store.pending_map()
    heads, skipped = discover_sessions(cfg, pending_since_by_key=pending_map if cfg.max_age_seconds > 0 else None)
    queue_stats = inspect_due_queue(cfg, heads, sessions_by_key=sessions_by_key, now=now)
    stage_models = {
        st: {
            "backend": cfg.llm.for_stage(st).backend,
            "model": cfg.llm.for_stage(st).model,
            "thinking": cfg.llm.for_stage(st).thinking,
        }
        for st in STAGES
    }
    shadow_dir = state_dir / "shadow"
    shadow_count = len(list(shadow_dir.glob("*.json"))) if shadow_dir.is_dir() else 0
    audit_store = MonthlyAuditStore(state_dir / "audit")
    today_rows = audit_store.query(since=today_start, limit=1000, include_bodies=False)
    week_rows = audit_store.query(since=week_start, limit=2000, include_bodies=False)
    activity = {
        "today": {
            **summarize_audit_rows(today_rows),
            "runs": runs_today,
            "applied_runs": applied_runs_today,
        },
        "last_7d": summarize_audit_rows(week_rows),
    }
    payload = {
        "state_dir": str(state_dir),
        "kb_config_path": str(cfg.kb_config_path),
        "enabled": cfg.enabled,
        "mode": describe_write_mode(cfg),
        "activated_at": cfg.activated_at,
        "idle_seconds": cfg.idle_seconds,
        "max_age_seconds": cfg.max_age_seconds,
        "write_scope": list(cfg.write_scope),
        "create_scope": list(cfg.effective_create_scope),
        "kb_engine": cfg.kb_engine,
        "agent_runtime": cfg.agent_runtime,
        "require_human_new_evidence": cfg.require_human_new_evidence,
        "installed_agents": list(cfg.installed_agents),
        "available_agent_runtimes": detect_available_runtimes(cfg.llm),
        "max_jobs": cfg.max_jobs,
        "enabled_harnesses": list(cfg.sources.enabled),
        "allowed_cwds": [str(p) for p in cfg.allowed_cwds],
        "exact_cwds": [str(p) for p in cfg.exact_cwds],
        "resolved_stage_llm": stage_models,
        "due": queue_stats["due"],
        "due_discovered": queue_stats["due"],
        "idle_discovered": len(heads),
        "eligible_candidates": queue_stats["eligible_candidates"],
        "up_to_date": queue_stats["up_to_date"],
        "backed_off": queue_stats["backed_off"],
        "unreadable": queue_stats["unreadable"],
        "queue": queue_stats,
        "skipped_discovery": dict(skipped),
        "recent_sessions": len(recent_sessions),
        "recent_receipts": len(recent_receipts),
        "recent_receipts_list": recent_receipts[:10],
        "paused_sessions": paused_sessions,
        "errored_sessions": errored_sessions,
        "pending_publications": pending,
        "shadow_reports": shadow_count,
        "audit_months": audit_store.list_months(),
        "activity": activity,
        "scheduler": _scheduler_status(getattr(args, "plist", None)),
    }
    _emit(payload, args=args, text_fn=format_status_text)
    return 0


def cmd_audit(args, state_dir: Path) -> int:
    audit_dir = args.audit_dir.expanduser().resolve() if args.audit_dir else (state_dir / "audit")
    since_ts = parse_since_to_epoch(args.since) if args.since else None
    store = MonthlyAuditStore(audit_dir)
    rows = store.query(
        month=args.month,
        trigger=args.trigger or "",
        article_id=args.article_id or "",
        search=args.search or "",
        limit=args.limit,
        offset=args.offset,
        include_bodies=bool(args.diff or args.row_id is not None),
        since=since_ts,
        row_id=args.row_id,
    )
    payload = {"audit_dir": str(audit_dir), "months": store.list_months(), "rows": rows}
    _emit(payload, args=args, text_fn=lambda d: format_audit_text(d, show_diff=bool(args.diff or args.row_id is not None)))
    return 0


def cmd_doctor(args, state_dir: Path) -> int:
    """Comprehensive cross-platform health check for config, KB roots, tools, agents, SQLite, audit & scheduler."""
    checks: list[dict] = []
    ok = True

    def record(name: str, status: str, detail: object, next_step: str = "") -> None:
        nonlocal ok
        if status == "fail":
            ok = False
        entry: dict = {"check": name, "status": status, "detail": detail}
        if next_step and status != "ok":
            entry["next_step"] = next_step
        checks.append(entry)

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 11):
        record("python_version", "ok", py_ver)
    else:
        record("python_version", "fail", py_ver, "Install Python >= 3.11 and rerun with that interpreter.")

    cfg_path = state_dir / "config.json"
    cfg: DigestConfig | None = None
    if cfg_path.is_file():
        try:
            cfg = load_config(cfg_path)
            record(
                "config",
                "ok",
                {"path": str(cfg_path), "write_scope": list(cfg.write_scope), "idle_seconds": cfg.idle_seconds, "max_age_seconds": cfg.max_age_seconds},
            )
        except Exception as exc:  # noqa: BLE001
            record("config", "fail", str(exc), "Run `kb-digest setup` to regenerate config.json.")
    else:
        record("config", "fail", f"missing:{cfg_path}", "Run `kb-digest setup` to initialize ~/.kb-digest/.")

    if cfg is not None:
        mode = describe_write_mode(cfg)
        if not cfg.enabled:
            record("enabled_mode", "warn", {"enabled": False, "mode": mode}, "Run `kb-digest enable` to resume scheduled digests.")
        elif mode == "shadow":
            record("enabled_mode", "warn", {"enabled": True, "mode": mode}, "Shadow dry-run mode (no KB writes). Run `kb-digest config set mode update-only` or `full` when ready.")
        else:
            record("enabled_mode", "ok", {"enabled": True, "mode": mode})

        try:
            roots = resolve_kb_roots(cfg.kb_config_path, cfg.kb_scope)
            validate_safe_paths(state_dir, cfg, roots)
            record("kb_roots", "ok", {k: str(v) for k, v in roots.items()})
        except Exception as exc:  # noqa: BLE001
            record("kb_roots", "fail", str(exc), "Verify kb-config.json and vault_path via `kb-digest setup`.")

        kb_tools = _find_kb_tools()
        if kb_tools is not None:
            record("kb_tools", "ok", str(kb_tools))
        else:
            record("kb_tools", "warn", "kb-tools.py not found", "Set KB_TOOLS_PATH or run from the kb-digest-core checkout containing skills/.")

        backend = cfg.llm.default_backend
        if backend == "pi-rpc":
            pi_bin = resolve_pi_bin(cfg.llm.pi_bin)
            if _is_exec_available(pi_bin):
                record("llm_backend", "ok", {"backend": backend, "model": cfg.llm.default_model, "bin": pi_bin})
            else:
                record("llm_backend", "fail", {"backend": backend, "missing_bin": pi_bin}, "Install/login `pi` CLI or switch backend with `kb-digest config set backend openai-compat`.")
        elif backend == "openai-compat":
            has_key = bool(os.environ.get(cfg.llm.openai_api_key_env, "").strip())
            record(
                "llm_backend",
                "ok" if has_key else "warn",
                {"backend": backend, "base_url": cfg.llm.openai_base_url, "api_key_env": cfg.llm.openai_api_key_env, "api_key_env_set": has_key},
                f"Export {cfg.llm.openai_api_key_env} in your environment before running." if not has_key else "",
            )
        elif backend == "claude-cli":
            cbin = resolve_claude_bin(cfg.llm.claude_bin)
            found = _is_exec_available(cbin)
            record("llm_backend", "ok" if found else "fail", {"backend": backend, "bin": cbin}, "Install/login `claude` CLI or switch backend.")
        elif backend == "codex-cli":
            xbin = resolve_codex_bin(cfg.llm.codex_bin)
            found = _is_exec_available(xbin)
            record("llm_backend", "ok" if found else "fail", {"backend": backend, "bin": xbin}, "Install/login `codex` CLI or switch backend.")

        rt_map = detect_available_runtimes(cfg.llm)
        explicit_missing = (
            cfg.agent_runtime != "auto"
            and not bool((rt_map.get(cfg.agent_runtime) or {}).get("available"))
        )
        record(
            "agent_runtimes",
            "fail" if explicit_missing else "ok",
            {"kb_engine": cfg.kb_engine, "configured": cfg.agent_runtime, "detected": rt_map},
            f"Install `{cfg.agent_runtime}` or run `kb-digest config set runtime auto`." if explicit_missing else "",
        )

        src_dirs = {
            "pi": cfg.sources.pi_sessions,
            "codex": cfg.sources.codex_sessions,
            "claude": cfg.sources.claude_sessions,
            "antigravity": cfg.sources.antigravity_brain,
        }
        missing_src = [s for s in cfg.sources.enabled if s in src_dirs and not src_dirs[s].is_dir()]
        if missing_src:
            record("source_dirs", "warn", {"enabled": list(cfg.sources.enabled), "missing": missing_src}, "Start those agents at least once or update `sources.enabled`.")
        else:
            record("source_dirs", "ok", {"enabled": list(cfg.sources.enabled)})

        if cfg.installed_agents:
            skills_src = find_bundled_skills_dir()
            incomplete: list[str] = []
            conflict_agents: list[str] = []
            conflict_names: list[str] = []
            missing_names: list[str] = []
            for ag in cfg.installed_agents:
                if ag not in BUILTIN_AGENTS:
                    continue
                insp = inspect_agent_skills(ag, skills_src=skills_src)
                if insp["installed_count"] < insp["total_skills"]:
                    incomplete.append(f"{ag}({insp['installed_count']}/{insp['total_skills']})")
                    conflicts = sum(1 for r in insp["skills"] if r["status"] == "conflict")
                    missing = sum(1 for r in insp["skills"] if r["status"] in ("missing", "broken_link"))
                    if conflicts > 0:
                        conflict_agents.append(f"{ag}({conflicts})")
                        conflict_names.append(ag)
                    if missing > 0:
                        missing_names.append(ag)
            if incomplete:
                detail: dict[str, object] = {
                    "configured": list(cfg.installed_agents),
                    "incomplete": incomplete,
                }
                if conflict_agents:
                    detail["conflicts"] = conflict_agents
                if missing_names:
                    detail["missing"] = missing_names
                if conflict_names:
                    next_step = (
                        f"Existing unmanaged skills found for {', '.join(conflict_names)}. "
                        f"Run `kb-digest agents install {' '.join(conflict_names)} --force` to replace them with "
                        "kb-digest-core skills (or keep existing skills as-is)."
                    )
                    if missing_names:
                        next_step += f" Missing skills: `kb-digest agents install {' '.join(missing_names)}`."
                else:
                    next_step = "Run `kb-digest agents install <agent>` to repair missing skills."
                record("installed_agents", "warn", detail, next_step)
            else:
                record("installed_agents", "ok", {"configured": list(cfg.installed_agents)})

    db_path = state_dir / "state.sqlite3"
    if db_path.is_file():
        try:
            with Store(state_dir, write=False) as store:
                all_s = store.all_sessions()
                paused = [s["key"] for s in all_s if isinstance(s.get("failure"), dict) and s["failure"].get("paused")]
                errored = [s["key"] for s in all_s if s.get("last_status") == "error"]
                pending = len(store.pending_publications())
                receipts = store.recent_receipts(limit=5)
                last_at = receipts[0].get("at") if receipts else None
                st = "warn" if (paused or errored or pending) else "ok"
                nxt = "Run `kb-digest retry --all-paused` to retry paused/errored sessions." if (paused or errored) else ""
                record(
                    "state_db",
                    st,
                    {
                        "sessions_tracked": len(all_s),
                        "paused_sessions": paused,
                        "errored_sessions": errored,
                        "pending_publications": pending,
                        "last_receipt_at": last_at,
                    },
                    nxt,
                )
        except Exception as exc:  # noqa: BLE001
            record("state_db", "fail", str(exc), "Inspect file permissions or rerun `kb-digest setup`.")
    else:
        record("state_db", "warn", f"not_initialized:{db_path}", "Run `kb-digest setup` or `kb-digest init`.")

    audit_store = MonthlyAuditStore(state_dir / "audit")
    record("audit_trail", "ok", {"months": audit_store.list_months(), "recent_rows": len(audit_store.query(limit=5))})

    stderr_log = state_dir / "launchd.stderr.log"
    if stderr_log.is_file():
        size = stderr_log.stat().st_size
        tail = stderr_log.read_text(encoding="utf-8", errors="replace")[-400:].strip() if size else ""
        record("launchd_stderr", "warn" if size > 0 else "ok", {"bytes": size, "tail": tail})

    sched = _scheduler_status(getattr(args, "plist", None), getattr(args, "task_name", DEFAULT_WINDOWS_TASK_NAME))
    record(
        "scheduler",
        str(sched.get("status") or "ok"),
        sched,
        "Run `kb-digest install` to enable scheduled background runs." if sched.get("status") == "warn" else "",
    )

    payload = {"healthy": ok, "state_dir": str(state_dir), "checks": checks}
    _emit(payload, args=args, text_fn=format_doctor_text)
    return 0 if ok else 1


def cmd_install(args, state_dir: Path) -> int:
    """Install background schedule (macOS LaunchAgent, Windows Task Scheduler, or Linux cron/systemd template)."""
    script = Path(args.entrypoint).expanduser().resolve() if args.entrypoint else None
    python_bin = stable_python_executable(args.python)
    repo_root = stable_install_root()

    if sys.platform == "win32":
        cmd = _build_windows_schtasks_args(
            task_name=args.task_name,
            interval=args.interval,
            python_bin=python_bin,
            state_dir=state_dir,
            script=script,
            repo_root=repo_root,
        )
        if args.dry_run:
            print(json.dumps({"platform": "win32", "command": cmd}, ensure_ascii=False, indent=2))
            return 0
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise Failed(f"schtasks-create-failed:{res.stderr.strip() or res.stdout.strip()}")
        print(json.dumps({"installed": True, "platform": "win32", "task_name": args.task_name, "command": cmd}, indent=2))
        return 0

    if sys.platform != "darwin":
        mins = max(1, round(int(args.interval) / 60))
        if script is not None:
            exec_cmd = f'"{python_bin}" -B "{script}" --home "{state_dir}" run --once'
            cron_line = f'*/{mins} * * * * {exec_cmd} >> "{state_dir}/cron.log" 2>&1'
            systemd_env = None
        else:
            exec_cmd = f'"{python_bin}" -B -m kb_digest_core.cli --home "{state_dir}" run --once'
            cron_line = f'*/{mins} * * * * PYTHONPATH="{repo_root}" {exec_cmd} >> "{state_dir}/cron.log" 2>&1'
            systemd_env = f"PYTHONPATH={repo_root}"
        if args.dry_run:
            out_lin: dict[str, object] = {
                "platform": sys.platform,
                "crontab": cron_line,
                "systemd_exec_start": exec_cmd,
                "note": "Add the crontab line via `crontab -e`, or create a ~/.config/systemd/user/kb-digest.timer unit.",
            }
            if systemd_env is not None:
                out_lin["systemd_environment"] = systemd_env
            print(json.dumps(out_lin, ensure_ascii=False, indent=2))
            return 0
        raise Deferred("install-scheduler-use-cron-or-systemd-see-dry-run")

    plist_path = Path(args.plist).expanduser()
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    if script is not None:
        prog_args = [python_bin, "-B", str(script), "--home", str(state_dir), "run", "--once"]
    else:
        prog_args = [python_bin, "-B", "-m", "kb_digest_core.cli", "--home", str(state_dir), "run", "--once"]

    path_parts = list(dict.fromkeys([
        str(Path(python_bin).parent),
        str(Path.home() / ".local/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]))
    env_vars: dict[str, str] = {
        "HOME": str(Path.home()),
        "PATH": ":".join(path_parts),
        "PYTHONPATH": str(repo_root),
    }

    data = {
        "Label": args.label,
        "ProgramArguments": prog_args,
        "StartInterval": max(60, int(args.interval)),
        "RunAtLoad": True,
        "StandardOutPath": str(state_dir / "launchd.stdout.log"),
        "StandardErrorPath": str(state_dir / "launchd.stderr.log"),
        "EnvironmentVariables": env_vars,
    }
    raw_bytes = plistlib.dumps(data)
    if args.dry_run:
        print(raw_bytes.decode("utf-8"))
        return 0
    if plist_path.exists():
        backup = state_dir / f"{plist_path.name}.bak"
        backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(plist_path, backup)
    atomic_write_text(plist_path, raw_bytes.decode("utf-8"), mode=0o644)
    stderr_log = state_dir / "launchd.stderr.log"
    if stderr_log.is_file() and stderr_log.stat().st_size > 0:
        shutil.copy2(stderr_log, state_dir / "launchd.stderr.log.prev")
        atomic_write_text(stderr_log, "", mode=0o600)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{args.label}"], capture_output=True, check=False)
    res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise Failed(f"launchctl-bootstrap-failed:{res.stderr.strip()}")
    result: dict = {"installed": True, "label": args.label, "plist": str(plist_path), "program": prog_args}
    if plist_path.expanduser().resolve() == DEFAULT_PLIST_PATH.expanduser().resolve():
        shim_path = Path.home() / ".local" / "bin" / "kb-digest"
        try:
            if shim_path.is_file() and not shim_path.is_symlink():
                if CLI_SHIM_MARKER in shim_path.read_text(encoding="utf-8", errors="replace"):
                    result["cli_shim"] = install_cli_shim(python_bin=python_bin)
        except OSError:
            pass
    print(json.dumps(result, indent=2))
    return 0


def cmd_uninstall(args, state_dir: Path) -> int:
    """Unload and remove scheduled background task (preserves vault and state dir unless `--purge-state`)."""
    removed_sched = False
    if sys.platform == "win32":
        res = subprocess.run(["schtasks", "/Delete", "/TN", args.task_name, "/F"], capture_output=True, text=True, check=False)
        removed_sched = res.returncode == 0
    elif sys.platform == "darwin":
        plist_path = Path(args.plist).expanduser()
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{args.label}"], capture_output=True, check=False)
        if plist_path.is_file():
            plist_path.unlink()
            removed_sched = True
    else:
        raise Deferred("uninstall-scheduler-remove-cron-or-systemd-manually")

    purged = False
    if args.purge_state and state_dir.is_dir():
        resolved = state_dir.expanduser().resolve()
        home_res = Path.home().resolve()
        if resolved == Path(resolved.anchor) or resolved == home_res or home_res.is_relative_to(resolved):
            raise Deferred(f"refusing-to-purge-unsafe-state-dir:{resolved}")
        shutil.rmtree(resolved)
        purged = True
    print(json.dumps({"uninstalled": True, "removed_schedule": removed_sched, "purged_state": purged}, indent=2))
    return 0


def cmd_sync(args, state_dir: Path) -> int:
    cfg = _load_or_default(state_dir)
    roots = _resolve_roots(args, cfg)
    cairn_root = roots.get("cairn")
    if cairn_root is None:
        raise Deferred("cairn-namespace-required")
    llm_client = None
    if not args.dry_run:
        try:
            llm_client = ConfiguredLLMClient(cfg.llm, model_override=args.model, backend_override=args.backend)
        except Exception:  # noqa: BLE001
            llm_client = None
    res = sync_cairn_kb(
        cairn_root=cairn_root,
        kb_config_path=cfg.kb_config_path,
        remote_url=args.remote,
        branch=args.branch,
        push=not bool(args.no_push),
        dry_run=bool(args.dry_run),
        llm=llm_client,
        runtime=args.agent_runtime or ("auto" if args.backend else cfg.agent_runtime),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") in ("synced", "dry_run") else 2 if res.get("status") in ("setup_required", "conflict", "dirty_working_tree", "rebase_in_progress", "branch_mismatch", "detached_head") else 1


def cmd_tidy(args, state_dir: Path) -> int:
    cfg = _load_or_default(state_dir)
    roots = _resolve_roots(args, cfg)
    llm_client = None
    if args.deep:
        try:
            llm_client = ConfiguredLLMClient(cfg.llm, model_override=args.model, backend_override=args.backend)
        except Exception:  # noqa: BLE001
            llm_client = None
    res = tidy_kb(
        kb_config_path=cfg.kb_config_path,
        kb_roots=roots,
        scope=args.scope,
        dry_run=bool(args.dry_run),
        deep=bool(args.deep),
        llm=llm_client,
        runtime=args.agent_runtime or ("auto" if args.backend else cfg.agent_runtime),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") == "ok" else 1


def cmd_growth_summary(args, state_dir: Path) -> int:
    cfg = _load_or_default(state_dir)
    roots = _resolve_roots(args, cfg)
    personal_root = roots.get("personal")
    if personal_root is None:
        raise Deferred("personal-namespace-required")
    client = ConfiguredLLMClient(cfg.llm, model_override=args.model, backend_override=args.backend)
    summary = synthesize_growth_trajectory(personal_root=personal_root, llm=client, months=args.months)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_search(args, state_dir: Path) -> int:
    cfg = _load_or_default(state_dir)
    roots = _resolve_roots(args, cfg)
    vidx = VaultIndex(roots, include_weekly=bool(args.include_weekly))
    ns = None if args.scope == "all" else args.scope
    mode = str(args.mode or "fast")
    llm_client = None
    init_error = None
    if mode in ("rerank", "answer"):
        try:
            llm_client = ConfiguredLLMClient(cfg.llm, model_override=args.model, backend_override=args.backend)
        except Exception as exc:  # noqa: BLE001
            init_error = str(exc)
    custom_budgets: SearchBudgets | None = None
    if args.max_steps is not None or args.deadline is not None:
        base_b = SearchBudgets(
            max_read_articles=max(0, min(20, int(args.max_read))),
            read_budget_per_article=max(800, min(40000, int(args.read_budget))),
        )
        kw: dict = {}
        if args.max_steps is not None:
            ms = max(1, min(24, int(args.max_steps)))
            kw["phase1_max_steps"] = ms
        if args.deadline is not None:
            kw["deadline_seconds"] = max(5.0, min(600.0, float(args.deadline)))
        custom_budgets = replace(base_b, **kw)
    res = kb_search(
        vidx,
        args.query,
        mode=mode,
        namespace=ns,
        extra_terms=list(args.terms or []),
        top_k=max(1, min(30, int(args.top_k))),
        include_related=not bool(args.no_related),
        related_limit=max(0, min(15, int(args.related_limit))),
        include_snippet=not bool(args.no_snippet),
        snippet_budget=max(200, min(4000, int(args.snippet_budget))),
        llm=llm_client,
        max_read_articles=max(0, min(20, int(args.max_read))),
        read_budget_per_article=max(800, min(40000, int(args.read_budget))),
        budgets=custom_budgets,
        runtime=args.agent_runtime or ("auto" if args.backend else cfg.agent_runtime),
    )
    if init_error and not res.get("llm_error"):
        res["llm_error"] = init_error
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_read(args, state_dir: Path) -> int:
    cfg = _load_or_default(state_dir)
    roots = _resolve_roots(args, cfg)
    vidx = VaultIndex(roots, include_weekly=True)
    res = vidx.read_focused(
        args.ref,
        focus=args.focus or "",
        budget_bytes=max(400, min(50000, int(args.budget))),
        full=bool(args.full),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    if os.name != "nt":
        os.umask(0o077)
    from . import __version__

    parser = argparse.ArgumentParser(
        prog="kb-digest",
        description="Unified cross-platform autonomous KB + Kanban + Weekly/Trajectory digest engine",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"kb-digest {__version__}",
    )
    parser.add_argument(
        "--home",
        "--state-dir",
        dest="state_dir",
        type=Path,
        default=None,
        help="Standalone KB Digest home directory (default: $KB_DIGEST_HOME or ~/.kb-digest)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_setup = sub.add_parser("setup", help="Interactive 6-step standalone setup wizard")
    p_setup.add_argument("--install-mode", default="auto", choices=("auto", "symlink", "copy"))
    p_setup.add_argument("--json", dest="json_out", action="store_true")

    p_init = sub.add_parser("init", help="Non-interactive init of standalone home and config.json")
    p_init.add_argument("--kb-config", help="Optional custom path to kb-config.json")
    p_init.add_argument("--kb-dir", help="Optional plain Markdown KB directory; creates kb-config.json and cairn/personal layout if missing")
    p_init.add_argument("--backend", default="openai-compat", choices=VALID_BACKENDS)
    p_init.add_argument("--model", default="gpt-4o-mini")
    p_init.add_argument("--openai-base-url", default="https://api.openai.com/v1")
    p_init.add_argument("--openai-api-key-env", default="OPENAI_API_KEY")
    p_init.add_argument("--openai-reasoning-effort", action="store_true")
    p_init.add_argument("--allowed-cwd", action="append")
    p_init.add_argument("--exact-cwd", action="append")
    p_init.add_argument("--antigravity-cwd", help="Optional fallback workspace cwd for Antigravity transcripts")
    p_init.add_argument("--harnesses", nargs="+")
    p_init.add_argument("--install-agents", nargs="*")
    p_init.add_argument("--write-scope", nargs="*")
    p_init.add_argument("--create-scope", nargs="*")
    p_init.add_argument("--agent-runtime", default="auto", choices=VALID_AGENT_RUNTIMES)
    p_init.add_argument("--require-human-new-evidence", action="store_true")
    p_init.add_argument("--idle-seconds", type=int, default=3600)
    p_init.add_argument("--max-age-seconds", type=int, default=18000)
    p_init.add_argument("--max-jobs", type=int, default=2)
    p_init.add_argument("--owner-name", default="")
    p_init.add_argument("--from-now", action="store_true")
    p_init.add_argument("--force", action="store_true")

    sub.add_parser("enable", help="Enable scheduled background digests (sets enabled=true in config.json)")
    sub.add_parser("disable", help="Pause scheduled background digests (sets enabled=false, keeps cursors)")

    p_cfg = sub.add_parser("config", help="Inspect or safely update config.json settings")
    cfg_sub = p_cfg.add_subparsers(dest="cfg_cmd", required=True)
    p_cfg_show = cfg_sub.add_parser("show", help="Show active configuration (redacted)")
    _add_format_flags(p_cfg_show)
    p_cfg_set = cfg_sub.add_parser("set", help="Safely set one configuration key")
    p_cfg_set.add_argument("key")
    p_cfg_set.add_argument("value")

    p_ag = sub.add_parser("agents", help="List, install, or remove bundled KB skills for chosen agents")
    ag_sub = p_ag.add_subparsers(dest="agents_cmd", required=True)
    p_ag_list = ag_sub.add_parser("list", help="Inspect detected agents and installed skill status")
    _add_format_flags(p_ag_list)
    p_ag_inst = ag_sub.add_parser("install", help="Install the bundled KB skills for selected agent(s)")
    p_ag_inst.add_argument("targets", nargs="+", help="Agent names: claude, codex, pi, antigravity (or custom name with --skills-dir)")
    p_ag_inst.add_argument("--mode", default="auto", choices=("auto", "symlink", "copy"))
    p_ag_inst.add_argument("--force", action="store_true")
    p_ag_inst.add_argument("--skills-dir", help="Custom target skills directory")
    p_ag_inst.add_argument("--instruction-file", help="Optional custom instruction file to register in capability_targets")
    p_ag_rm = ag_sub.add_parser("remove", help="Safely remove managed KB skills from selected agent(s)")
    p_ag_rm.add_argument("targets", nargs="+")
    p_ag_rm.add_argument("--skills-dir", help="Custom target skills directory")

    p_ret = sub.add_parser("retry", help="Clear failure backoff/pause flags so sessions retry next tick")
    p_ret.add_argument("session_key", nargs="?")
    p_ret.add_argument("--all-paused", action="store_true")

    p_run = sub.add_parser("run", help="Run background idle/max-age scan across enabled agents")
    p_run.add_argument("--once", action="store_true", default=True)
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--vault-dir", type=Path, help="Optional isolated vault directory containing cairn/ and personal/")
    p_run.add_argument("--model", help="Override LLM model for all stages")
    p_run.add_argument("--backend", choices=VALID_BACKENDS, help="Override LLM backend")
    p_run.add_argument("--write-scope", nargs="*", help="Override write_scope for this run")
    p_run.add_argument("--agent-runtime", choices=VALID_AGENT_RUNTIMES, help="Override agent_runtime for this run")
    p_run.add_argument("--limit", type=int, help="Max sessions to process in this run (defaults to config max_jobs)")

    p_man = sub.add_parser("manual", help="Run manual digest on a session JSON (never advances background cursor)")
    p_man.add_argument("--input", required=True, help="Path to normalized session JSON")
    p_man.add_argument("--scope", help="Optional scoped digest phrase")
    p_man.add_argument("--dry-run", action="store_true")
    p_man.add_argument("--vault-dir", type=Path)
    p_man.add_argument("--model")
    p_man.add_argument("--backend", choices=VALID_BACKENDS)
    p_man.add_argument("--write-scope", nargs="*")
    p_man.add_argument("--agent-runtime", choices=VALID_AGENT_RUNTIMES, help="Override agent_runtime for this run")

    p_st = sub.add_parser("status", help="Show active mode, queues, errors, LLM routing, and recent runs")
    p_st.add_argument("--plist", type=Path, default=DEFAULT_PLIST_PATH)
    _add_format_flags(p_st)

    p_aud = sub.add_parser("audit", help="Query monthly SQLite audit logs for KB mutations")
    p_aud.add_argument("--audit-dir", type=Path, help="Optional custom audit directory (defaults to <home>/audit)")
    p_aud.add_argument("--month", help="Filter by UTC month YYYY-MM")
    p_aud.add_argument("--since", help="Filter newer than keyword/duration/date (e.g. today, yesterday, 7d, 24h, 2026-12-01)")
    p_aud.add_argument("--id", dest="row_id", type=int, help="Show specific audit row ID (includes diff)")
    p_aud.add_argument("--trigger", help="Filter by trigger type")
    p_aud.add_argument("--article-id", help="Filter by exact article_id/ref")
    p_aud.add_argument("--search", help="Substring search across audit metadata")
    p_aud.add_argument("--limit", type=int, default=20)
    p_aud.add_argument("--offset", type=int, default=0)
    p_aud.add_argument("--diff", action="store_true", help="Include unified body diffs")
    _add_format_flags(p_aud)

    p_doc = sub.add_parser("doctor", help="Run end-to-end health checks with actionable next steps")
    p_doc.add_argument("--plist", type=Path, default=DEFAULT_PLIST_PATH)
    p_doc.add_argument("--task-name", default=DEFAULT_WINDOWS_TASK_NAME)
    _add_format_flags(p_doc)

    p_sync = sub.add_parser("sync", help="Sync shareable cairn/ git repo (on-demand --remote setup + LLM conflict merge)")
    p_sync.add_argument("--remote", default=None, help="Configure/update origin git remote URL on demand")
    p_sync.add_argument("--branch", default=None, help="Override target branch (defaults to current branch or main)")
    p_sync.add_argument("--no-push", action="store_true", help="Pull/rebase only without pushing")
    p_sync.add_argument("--dry-run", action="store_true", help="Fetch and report incoming/ahead commits without rebasing or pushing")
    p_sync.add_argument("--vault-dir", type=Path)
    p_sync.add_argument("--model")
    p_sync.add_argument("--backend", choices=VALID_BACKENDS)
    p_sync.add_argument("--agent-runtime", choices=VALID_AGENT_RUNTIMES, default=None)

    p_tidy = sub.add_parser("tidy", help="Run KB lint + safe index auto-fix + optional --deep semantic review")
    p_tidy.add_argument("--scope", default="all", choices=("all", "cairn", "personal"))
    p_tidy.add_argument("--dry-run", action="store_true", help="Report only without auto-fixing indexes")
    p_tidy.add_argument("--deep", action="store_true", help="Run deep lint checks plus LLM semantic review")
    p_tidy.add_argument("--vault-dir", type=Path)
    p_tidy.add_argument("--model")
    p_tidy.add_argument("--backend", choices=VALID_BACKENDS)
    p_tidy.add_argument("--agent-runtime", choices=VALID_AGENT_RUNTIMES, default=None)

    p_grow = sub.add_parser("growth-summary", help="Derive on-demand growth trajectory from personal/weekly/ + tasks/done/")
    p_grow.add_argument("--months", nargs="+")
    p_grow.add_argument("--vault-dir", type=Path)
    p_grow.add_argument("--model")
    p_grow.add_argument("--backend", choices=VALID_BACKENDS)

    p_srch = sub.add_parser("search", help="Unified search (`fast` BM25F, `rerank` progressive ReAct, `answer` grounded synthesis)")
    p_srch.add_argument("query", help="Caller-enriched search query (natural language or identifiers)")
    p_srch.add_argument("--mode", default="fast", choices=("fast", "rerank", "answer"))
    p_srch.add_argument("--terms", nargs="*", help="Optional caller-supplied extra keywords or bilingual aliases")
    p_srch.add_argument("--scope", default="all", choices=("all", "cairn", "personal"))
    p_srch.add_argument("--top-k", type=int, default=8)
    p_srch.add_argument("--no-related", action="store_true")
    p_srch.add_argument("--related-limit", type=int, default=5)
    p_srch.add_argument("--include-weekly", action="store_true")
    p_srch.add_argument("--no-snippet", action="store_true")
    p_srch.add_argument("--snippet-budget", type=int, default=700)
    p_srch.add_argument("--max-read", type=int, default=10, help="Max articles read in `rerank` / `answer` mode")
    p_srch.add_argument("--read-budget", type=int, default=16000, help="Per-article focused-read budget in `answer` mode")
    p_srch.add_argument("--max-steps", type=int, default=None, help="Optional max Phase-1 ReAct steps for `rerank` / `answer` mode")
    p_srch.add_argument("--deadline", type=float, default=None, help="Optional wall-clock deadline (seconds) for `rerank` / `answer` mode")
    p_srch.add_argument("--model", help="Override LLM model for `rerank` / `answer` mode")
    p_srch.add_argument("--backend", choices=VALID_BACKENDS, help="Override LLM backend for `rerank` / `answer` mode")
    p_srch.add_argument("--agent-runtime", choices=VALID_AGENT_RUNTIMES, default=None, help="Override agent_runtime for `rerank` / `answer` mode")
    p_srch.add_argument("--vault-dir", type=Path)

    p_rd = sub.add_parser("read", help="Read an article in full or focused on highest-relevance sections (table-header preserving)")
    p_rd.add_argument("ref", help="Article reference (`cairn:path/to/doc.md` or `personal:path/to/doc.md`)")
    p_rd.add_argument("--focus", default="", help="Optional query to focus-slice long articles")
    p_rd.add_argument("--budget", type=int, default=4000, help="Max character budget for focused read")
    p_rd.add_argument("--full", action="store_true", help="Return full article without slicing")
    p_rd.add_argument("--vault-dir", type=Path)

    p_inst = sub.add_parser("install", help="Install background schedule (macOS LaunchAgent, Windows schtasks, Linux template)")
    p_inst.add_argument("--label", default=DEFAULT_LAUNCHD_LABEL)
    p_inst.add_argument("--task-name", default=DEFAULT_WINDOWS_TASK_NAME)
    p_inst.add_argument("--plist", type=Path, default=DEFAULT_PLIST_PATH)
    p_inst.add_argument("--interval", type=int, default=300)
    p_inst.add_argument("--python", help="Python interpreter path (defaults to current sys.executable)")
    p_inst.add_argument("--entrypoint", help="Optional wrapper script path (otherwise runs python -m kb_digest_core.cli)")
    p_inst.add_argument("--dry-run", action="store_true")

    p_un = sub.add_parser("uninstall", help="Unload and remove background schedule (preserves vault and state unless --purge-state)")
    p_un.add_argument("--label", default=DEFAULT_LAUNCHD_LABEL)
    p_un.add_argument("--task-name", default=DEFAULT_WINDOWS_TASK_NAME)
    p_un.add_argument("--plist", type=Path, default=DEFAULT_PLIST_PATH)
    p_un.add_argument("--purge-state", action="store_true", help="Also delete home dir (vault files are NEVER deleted)")

    args = parser.parse_args(argv)
    state_dir = (args.state_dir if args.state_dir is not None else default_home_dir()).expanduser().resolve()
    try:
        if args.cmd == "setup":
            return cmd_setup(args, state_dir)
        if args.cmd == "init":
            return cmd_init(args, state_dir)
        if args.cmd == "enable":
            return cmd_enable(args, state_dir)
        if args.cmd == "disable":
            return cmd_disable(args, state_dir)
        if args.cmd == "config":
            return cmd_config(args, state_dir)
        if args.cmd == "agents":
            return cmd_agents(args, state_dir)
        if args.cmd == "retry":
            return cmd_retry(args, state_dir)
        if args.cmd == "run":
            return cmd_run(args, state_dir)
        if args.cmd == "manual":
            return cmd_manual(args, state_dir)
        if args.cmd == "status":
            return cmd_status(args, state_dir)
        if args.cmd == "audit":
            return cmd_audit(args, state_dir)
        if args.cmd == "doctor":
            return cmd_doctor(args, state_dir)
        if args.cmd == "sync":
            return cmd_sync(args, state_dir)
        if args.cmd == "tidy":
            return cmd_tidy(args, state_dir)
        if args.cmd == "growth-summary":
            return cmd_growth_summary(args, state_dir)
        if args.cmd == "search":
            return cmd_search(args, state_dir)
        if args.cmd == "read":
            return cmd_read(args, state_dir)
        if args.cmd == "install":
            return cmd_install(args, state_dir)
        if args.cmd == "uninstall":
            return cmd_uninstall(args, state_dir)
        return 1
    except Deferred as exc:
        if args.cmd == "run" and str(exc) == "writer-busy":
            print(json.dumps({"status": "skipped", "reason": "writer-busy"}))
            return 0
        print(json.dumps({"status": "deferred", "reason": str(exc)}), file=sys.stderr)
        return 2
    except (Failed, OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
