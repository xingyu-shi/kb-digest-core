"""Interactive setup wizard, safe config mutator, output format resolver & readable ops views."""
from __future__ import annotations

import json
import os
import re
import select
import shutil
import subprocess
import sys
import time

try:
    import termios
    import tty
except ImportError:
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .agent_runtime import detect_available_runtimes
from .agents import (
    BUILTIN_AGENTS,
    _validate_kb_root_path,
    build_default_kb_config,
    detect_local_agents,
    ensure_kb_layout,
    find_bundled_skills_dir,
    format_agent_permission_hints,
    install_agent_skills,
    migrate_kb_config_v1_to_v2,
    sync_capability_targets,
    write_kb_config,
)
from .common import Deferred
from .config import (
    ChannelsConfig,
    DigestConfig,
    LLMConfig,
    STAGES,
    SourcesConfig,
    VALID_AGENT_RUNTIMES,
    VALID_BACKENDS,
    VALID_THINKING,
    _is_exec_file,
    ensure_node_in_path,
    load_config,
    resolve_kb_roots,
    resolve_pi_bin,
    save_config,
    validate_safe_paths,
)
from .store import Store

_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", re.IGNORECASE)
_DURATION_MULT = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
}


def resolve_output_format(args: Any, stream: Any = None) -> str:
    """Resolve `text` vs `json` output mode (TTY -> text, pipe/redirect -> json; explicit flags override)."""
    if getattr(args, "json_out", False):
        return "json"
    if getattr(args, "text_out", False):
        return "text"
    target = stream if stream is not None else sys.stdout
    try:
        return "text" if target.isatty() else "json"
    except Exception:  # noqa: BLE001
        return "json"


def parse_since_to_epoch(spec: str, now: float | None = None) -> float:
    """Parse relative duration (`7d`, `24h`, `30m`, `2w`), `YYYY-MM-DD`, ISO timestamp, or Unix epoch."""
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("empty --since value")
    base_now = time.time() if now is None else float(now)
    low = raw.lower()
    if low in ("today", "yesterday"):
        local_mid = datetime.fromtimestamp(base_now, tz=timezone.utc).astimezone().replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        if low == "yesterday":
            local_mid = local_mid - timedelta(days=1)
        return local_mid.timestamp()
    m = _DURATION_RE.fullmatch(raw)
    if m:
        return base_now - float(m.group(1)) * _DURATION_MULT[m.group(2).lower()]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError as exc:
        raise ValueError(f"invalid --since value {raw!r} (use e.g. 7d, 24h, 2026-12-01, or Unix timestamp)") from exc


def summarize_audit_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize audit rows into created/updated/other counts and unique article refs."""
    created_n = 0
    updated_n = 0
    other_n = 0
    articles: list[str] = []
    seen: set[str] = set()
    for r in rows:
        act = str(r.get("action") or "")
        if act == "created":
            created_n += 1
        elif act == "updated":
            updated_n += 1
        else:
            other_n += 1
        aid = str(r.get("article_id") or "")
        if aid and aid not in seen:
            seen.add(aid)
            articles.append(aid)
    return {
        "created": created_n,
        "updated": updated_n,
        "other": other_n,
        "total": len(rows),
        "articles": articles,
    }


def _fmt_ts(epoch: float | int | None) -> str:
    if not epoch:
        return "-"
    try:
        dt = datetime.fromtimestamp(float(epoch), tz=timezone.utc).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return "-"


def describe_write_mode(cfg: DigestConfig) -> str:
    ws = set(cfg.write_scope)
    if not ws:
        return "shadow"
    if ws == {"personal"}:
        return "personal"
    if ws == {"cairn", "personal"}:
        if cfg.create_scope is not None and len(cfg.create_scope) == 0:
            return "update-only"
        if cfg.create_scope is None or set(cfg.create_scope) == {"cairn", "personal"}:
            return "full"
    return f"custom(write={sorted(ws)}, create={None if cfg.create_scope is None else sorted(cfg.create_scope)})"


def _parse_bool(raw: str) -> bool:
    v = str(raw).strip().lower()
    if v in ("1", "true", "yes", "on", "enable", "enabled"):
        return True
    if v in ("0", "false", "no", "off", "disable", "disabled"):
        return False
    raise ValueError(f"invalid boolean value {raw!r} (use on/off or true/false)")


def _parse_csv(raw: str) -> tuple[str, ...]:
    s = str(raw).strip()
    if not s or s.lower() in ("none", "empty", "[]"):
        return ()
    return tuple(dict.fromkeys(part.strip() for part in s.split(",") if part.strip()))


def apply_config_set(
    cfg: DigestConfig,
    key: str,
    value: str,
    *,
    state_dir: Path | None = None,
) -> DigestConfig:
    """Safely update one common configuration setting with strict validation."""
    k = str(key or "").strip()
    v = str(value if value is not None else "").strip()
    new_cfg: DigestConfig

    if k == "enabled":
        new_cfg = replace(cfg, enabled=_parse_bool(v))
    elif k == "mode":
        mode_l = v.lower()
        if mode_l in ("shadow", "dry-run", "dryrun"):
            new_cfg = replace(cfg, write_scope=(), create_scope=None)
        elif mode_l in ("personal", "personal-only"):
            new_cfg = replace(cfg, write_scope=("personal",), create_scope=None)
        elif mode_l in ("update-only", "update"):
            new_cfg = replace(cfg, write_scope=("cairn", "personal"), create_scope=())
        elif mode_l == "full":
            new_cfg = replace(cfg, write_scope=("cairn", "personal"), create_scope=None)
        else:
            raise ValueError(f"invalid mode {v!r} (choose: shadow | personal | update-only | full)")
    elif k == "write_scope":
        ws = _parse_csv(v)
        bad = [x for x in ws if x not in ("cairn", "personal")]
        if bad:
            raise ValueError(f"invalid write_scope namespace(s): {bad}")
        new_cfg = replace(cfg, write_scope=ws)
    elif k == "create_scope":
        if v.lower() in ("inherit", "null", "auto"):
            new_cfg = replace(cfg, create_scope=None)
        else:
            cs = _parse_csv(v)
            bad = [x for x in cs if x not in ("cairn", "personal")]
            if bad:
                raise ValueError(f"invalid create_scope namespace(s): {bad}")
            new_cfg = replace(cfg, create_scope=cs)
    elif k in ("runtime", "agent_runtime"):
        if v not in VALID_AGENT_RUNTIMES:
            raise ValueError(f"invalid agent_runtime {v!r} (choose: {', '.join(VALID_AGENT_RUNTIMES)})")
        new_cfg = replace(cfg, agent_runtime=v)
    elif k in ("backend", "llm.default_backend"):
        if v not in VALID_BACKENDS:
            raise ValueError(f"invalid backend {v!r} (choose: {', '.join(VALID_BACKENDS)})")
        new_cfg = replace(cfg, llm=replace(cfg.llm, default_backend=v))
    elif k in ("model", "llm.default_model"):
        if not v:
            raise ValueError("model cannot be empty")
        new_cfg = replace(cfg, llm=replace(cfg.llm, default_model=v))
    elif k in ("openai_base_url", "llm.openai_base_url"):
        if not v:
            raise ValueError("openai_base_url cannot be empty")
        new_cfg = replace(cfg, llm=replace(cfg.llm, openai_base_url=v))
    elif k in ("openai_api_key_env", "llm.openai_api_key_env"):
        if not v or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v):
            raise ValueError(f"invalid env var name {v!r}")
        new_cfg = replace(cfg, llm=replace(cfg.llm, openai_api_key_env=v))
    elif k in ("openai_send_reasoning_effort", "llm.openai_send_reasoning_effort"):
        new_cfg = replace(cfg, llm=replace(cfg.llm, openai_send_reasoning_effort=_parse_bool(v)))
    elif k.startswith("stage."):
        parts = k.split(".")
        if len(parts) != 3 or parts[1] not in STAGES or parts[2] not in ("model", "thinking", "backend", "timeout"):
            raise ValueError(f"invalid stage key {k!r} (expected stage.<{'|'.join(STAGES)}>.<model|thinking|backend|timeout>)")
        st_name, field_name = parts[1], parts[2]
        cur_stages = {sn: dict(sv) for sn, sv in cfg.llm.stages.items()}
        entry = dict(cur_stages.get(st_name, {}))
        if field_name == "thinking":
            if v not in VALID_THINKING:
                raise ValueError(f"invalid thinking {v!r} (choose: {', '.join(VALID_THINKING)})")
            entry["thinking"] = v
        elif field_name == "backend":
            if v.lower() in ("default", "null", ""):
                entry["backend"] = None
            elif v not in VALID_BACKENDS:
                raise ValueError(f"invalid backend {v!r}")
            else:
                entry["backend"] = v
        elif field_name == "model":
            entry["model"] = None if v.lower() in ("default", "null", "") else v
        elif field_name == "timeout":
            t_val = float(v)
            if t_val < 5.0:
                raise ValueError("timeout must be >= 5.0 seconds")
            entry["timeout"] = t_val
        cur_stages[st_name] = entry
        new_cfg = replace(cfg, llm=replace(cfg.llm, stages=cur_stages))
    elif k.startswith("channel."):
        ch_name = k.split(".", 1)[1]
        if ch_name not in ("kb", "tasks", "weekly", "learning_profile", "contacts_owners"):
            raise ValueError(f"invalid channel {ch_name!r}")
        new_cfg = replace(cfg, channels=replace(cfg.channels, **{ch_name: _parse_bool(v)}))
    elif k == "sources.enabled":
        srcs = _parse_csv(v)
        bad = [s for s in srcs if s not in ("pi", "codex", "claude", "antigravity")]
        if bad:
            raise ValueError(f"invalid source harness(es): {bad}")
        new_cfg = replace(cfg, sources=replace(cfg.sources, enabled=srcs))
    elif k == "allowed_cwds":
        cwds = tuple(Path(p).expanduser() for p in _parse_csv(v))
        new_cfg = replace(cfg, allowed_cwds=cwds)
    elif k == "exact_cwds":
        cwds = tuple(Path(p).expanduser() for p in _parse_csv(v))
        new_cfg = replace(cfg, exact_cwds=cwds)
    elif k == "idle_seconds":
        new_cfg = replace(cfg, idle_seconds=max(0, int(v)))
    elif k == "max_age_seconds":
        new_cfg = replace(cfg, max_age_seconds=max(0, int(v)))
    elif k == "max_jobs":
        new_cfg = replace(cfg, max_jobs=max(1, min(8, int(v))))
    elif k == "tick_deadline_seconds":
        new_cfg = replace(cfg, tick_deadline_seconds=max(60, int(v)))
    elif k == "require_human_new_evidence":
        new_cfg = replace(cfg, require_human_new_evidence=_parse_bool(v))
    elif k == "update_kb_index":
        new_cfg = replace(cfg, update_kb_index=_parse_bool(v))
    elif k in ("owner_name", "user_display_name"):
        new_cfg = replace(cfg, user_display_name=v)
    elif k == "kb_config_path":
        new_cfg = replace(cfg, kb_config_path=Path(v).expanduser())
    elif k == "installed_agents":
        ags = _parse_csv(v)
        bad = [a for a in ags if a not in BUILTIN_AGENTS]
        if bad:
            raise ValueError(f"invalid installed_agents value(s): {bad}")
        new_cfg = replace(cfg, installed_agents=ags)
    else:
        raise ValueError(f"unknown config key {k!r}")

    if state_dir is not None:
        kb_roots = None
        try:
            kb_roots = resolve_kb_roots(new_cfg.kb_config_path, new_cfg.kb_scope)
        except Deferred:
            pass
        validate_safe_paths(state_dir, new_cfg, kb_roots)
    return new_cfg


def format_status_text(data: dict[str, Any]) -> str:
    enabled = bool(data.get("enabled", True))
    mode = str(data.get("mode") or ("shadow" if not data.get("write_scope") else "custom"))
    if not enabled:
        banner = "PAUSED (disabled in config)"
    elif mode == "shadow":
        banner = "ACTIVE — SHADOW DRY-RUN (no KB writes)"
    else:
        banner = f"ACTIVE — {mode}"

    lines = [
        f"KB Digest Status: {banner}",
        f"Home Dir: {data.get('state_dir')}",
        f"KB Config: {data.get('kb_config_path')}",
        f"Engine / Runtime: {data.get('kb_engine', 'agent')} / {data.get('agent_runtime', 'auto')}",
        f"Write Scope: {data.get('write_scope') or []}  Create Scope: {data.get('create_scope') or []}",
        f"Installed Agents: {', '.join(data.get('installed_agents') or []) or '(none)'}",
        f"Sources Enabled: {', '.join(data.get('enabled_harnesses') or []) or '(none)'}",
        f"Triggers: idle={data.get('idle_seconds')}s  max_age={data.get('max_age_seconds')}s  max_jobs={data.get('max_jobs')}",
        f"Human Evidence Gate: {'on' if data.get('require_human_new_evidence') else 'off'}",
    ]

    sched = data.get("scheduler")
    if isinstance(sched, dict):
        lines.append(f"Scheduler: {sched.get('summary') or sched.get('status') or 'unknown'}")

    # Queue & alerts
    lines.append("")
    queue_parts = [f"due={data.get('due', data.get('due_discovered', 0))}"]
    if int(data.get("up_to_date") or 0) > 0:
        queue_parts.append(f"up_to_date={int(data['up_to_date'])}")
    if int(data.get("backed_off") or 0) > 0:
        queue_parts.append(f"backed_off={int(data['backed_off'])}")
    queue_parts.append(f"pending_pub={data.get('pending_publications', 0)}")
    queue_parts.append(f"shadow_reports={data.get('shadow_reports', 0)}")
    queue_parts.append(f"audit_months={', '.join(data.get('audit_months') or []) or '(none)'}")
    lines.append("Queue: " + "  ".join(queue_parts))

    activity = data.get("activity")
    if isinstance(activity, dict):
        today = activity.get("today") or {}
        week = activity.get("last_7d") or {}
        lines.append("")
        lines.append("Activity:")
        lines.append(
            f"  Today:   {today.get('created', 0)} created, {today.get('updated', 0)} updated "
            f"({today.get('runs', 0)} runs)"
        )
        lines.append(
            f"  Last 7d: {week.get('created', 0)} created, {week.get('updated', 0)} updated"
        )
        t_articles = list(today.get("articles") or [])
        if t_articles:
            shown = ", ".join(t_articles[:5])
            extra = f" +{len(t_articles) - 5} more" if len(t_articles) > 5 else ""
            lines.append(f"  Today's KB writes: {shown}{extra}")

    paused = data.get("paused_sessions") or []
    errored = data.get("errored_sessions") or []
    if paused or errored:
        lines.append("")
        lines.append("Attention Required:")
        for item in paused:
            lines.append(f"  [PAUSED] {item.get('key')} (attempts={item.get('attempts')}): {item.get('last_error', '')}")
        for item in errored:
            lines.append(f"  [ERROR]  {item.get('key')} (attempts={item.get('attempts')}): {item.get('last_error', '')}")
        lines.append("  Fix: kb-digest retry --all-paused")

    # Grouped LLM routing summary
    stage_llm = data.get("resolved_stage_llm") or {}
    if isinstance(stage_llm, dict) and stage_llm:
        lines.append("")
        lines.append("Stage LLM Routing:")
        role_groups = (
            ("KB Digest", ("agent_digest", "critic")),
            ("Search (/kb)", ("search_route", "search_answer")),
            ("On-Demand", ("growth",)),
        )
        shown_keys: set[str] = set()
        for label, keys in role_groups:
            present = [k for k in keys if k in stage_llm]
            if not present:
                continue
            shown_keys.update(present)
            parts = []
            for st in present:
                info = stage_llm[st]
                parts.append(f"{st}={info.get('backend')}:{info.get('model')} (thinking={info.get('thinking') or 'low'})")
            lines.append(f"  {label}: " + "  |  ".join(parts))
        extras = [k for k in stage_llm if k not in shown_keys]
        if extras:
            parts = [
                f"{st}={stage_llm[st].get('backend')}:{stage_llm[st].get('model')} (thinking={stage_llm[st].get('thinking') or 'low'})"
                for st in extras
            ]
            lines.append("  Other: " + "  |  ".join(parts))

    # Recent receipts
    recs = data.get("recent_receipts_list") or []
    lines.append("")
    lines.append(f"Recent Runs ({len(recs)}):")
    if not recs:
        lines.append("  (none yet)")
    else:
        for r in recs[:10]:
            tr = r.get("written_refs") or []
            refs_txt = f" writes={','.join(tr[:3])}{'...' if len(tr) > 3 else ''}" if tr else ""
            lines.append(
                f"  {_fmt_ts(r.get('at'))}  [{r.get('origin', 'auto')}]  {r.get('status', '?')}  "
                f"{r.get('session', '')} ({r.get('from_turn', 0)}..{r.get('to_turn', 0)}){refs_txt}"
            )
    return "\n".join(lines)


def format_doctor_text(data: dict[str, Any]) -> str:
    healthy = bool(data.get("healthy"))
    lines = [
        f"KB Digest Doctor: {'HEALTHY' if healthy else 'ISSUES FOUND'}",
        f"Home Dir: {data.get('state_dir')}",
        "",
    ]
    for c in (data.get("checks") or []):
        st = str(c.get("status") or "?").upper()
        tag = f"[{st:4s}]"
        detail = c.get("detail")
        if isinstance(detail, (dict, list)):
            det_s = json.dumps(detail, ensure_ascii=False)
            if len(det_s) > 160:
                det_s = det_s[:157] + "..."
        else:
            det_s = str(detail)
        lines.append(f"  {tag} {c.get('check')}: {det_s}")
        ns = c.get("next_step")
        if ns:
            lines.append(f"         -> Next step: {ns}")
    return "\n".join(lines)


def format_audit_text(data: dict[str, Any], *, show_diff: bool = False) -> str:
    rows = data.get("rows") or []
    summary_suffix = ""
    if rows:
        s = summarize_audit_rows(rows)
        parts = [f"{s['created']} created", f"{s['updated']} updated"]
        if s["other"] > 0:
            parts.append(f"{s['other']} other")
        summary_suffix = f" ({', '.join(parts)})"
    lines = [
        f"KB Audit Trail ({data.get('audit_dir')})",
        f"Months: {', '.join(data.get('months') or []) or '(none)'}  Showing: {len(rows)} row(s){summary_suffix}",
        "",
    ]
    if not rows:
        lines.append("  (no matching audit entries)")
        return "\n".join(lines)
    for r in rows:
        lines.append(
            f"  #{r.get('id')} | {_fmt_ts(r.get('recorded_at'))} | {r.get('trigger')} | "
            f"{r.get('action')} | {r.get('article_id')}"
            + (" [TRUNCATED]" if r.get("body_truncated") else "")
        )
        if r.get("description"):
            lines.append(f"      summary: {r.get('description')}")
        if show_diff and r.get("body_diff"):
            for dln in str(r.get("body_diff")).splitlines()[:80]:
                lines.append(f"      {dln}")
            lines.append("")
    return "\n".join(lines)


def format_config_text(cfg: DigestConfig, home_dir: Path) -> str:
    lines = [
        f"KB Digest Configuration ({home_dir / 'config.json'})",
        f"  enabled: {cfg.enabled}",
        f"  mode: {describe_write_mode(cfg)} (write_scope={list(cfg.write_scope)}, create_scope={None if cfg.create_scope is None else list(cfg.create_scope)})",
        f"  kb_config_path: {cfg.kb_config_path}",
        f"  kb_engine / agent_runtime: {cfg.kb_engine} / {cfg.agent_runtime}",
        f"  llm: {cfg.llm.default_backend} / {cfg.llm.default_model} (api_key_env={cfg.llm.openai_api_key_env})",
        f"  channels: kb={cfg.channels.kb} tasks={cfg.channels.tasks} weekly={cfg.channels.weekly} learning_profile={cfg.channels.learning_profile} contacts_owners={cfg.channels.contacts_owners}",
        f"  installed_agents: {list(cfg.installed_agents)}",
        f"  sources.enabled: {list(cfg.sources.enabled)}",
        f"  allowed_cwds: {[str(p) for p in cfg.allowed_cwds]}",
        f"  exact_cwds: {[str(p) for p in cfg.exact_cwds]}",
        f"  triggers: idle_seconds={cfg.idle_seconds} max_age_seconds={cfg.max_age_seconds} max_jobs={cfg.max_jobs}",
        f"  require_human_new_evidence: {cfg.require_human_new_evidence}",
        f"  update_kb_index: {cfg.update_kb_index}",
        f"  owner_name: {cfg.user_display_name or '(unset)'}",
    ]
    return "\n".join(lines)


def format_agents_text(data: dict[str, Any]) -> str:
    lines = [
        f"Bundled Skills Dir: {data.get('skills_src') or '(not found)'}",
        f"Configured installed_agents: {', '.join(data.get('configured') or []) or '(none)'}",
        "",
    ]
    for name, info in (data.get("agents") or {}).items():
        det = info.get("detected") or {}
        inst = info.get("installed") or {}
        cli_mark = "CLI ok" if det.get("cli_available") else "no CLI"
        conflicts = sum(1 for r in (inst.get("skills") or []) if r.get("status") == "conflict")
        conf_suffix = f" ({conflicts} conflicts, pass --force)" if conflicts > 0 else ""
        lines.append(
            f"  {name:12s} | {inst.get('installed_count', 0)}/{inst.get('total_skills', 5)} skills{conf_suffix} | "
            f"{cli_mark} | sessions={det.get('session_files', 0)} | dir={inst.get('target_dir')}"
        )
    return "\n".join(lines)


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_PI_FALLBACK_MODELS: list[tuple[str, str]] = [
    ("openai/gpt-4o-mini", "fast & low cost"),
    ("anthropic/claude-sonnet-4-20250514", "balanced reasoning"),
    ("google/gemini-2.5-flash", "fast multimodal"),
]

_OPENAI_ENDPOINTS: list[tuple[str, str]] = [
    ("https://api.openai.com/v1", "OpenAI official"),
    ("https://api.deepseek.com/v1", "DeepSeek official"),
    ("https://openrouter.ai/api/v1", "OpenRouter"),
    ("http://localhost:11434/v1", "Local Ollama"),
]

_OPENAI_ENV_VARS: list[str] = [
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENROUTER_API_KEY",
    "LITELLM_API_KEY",
]

_OPENAI_MODELS_BY_ENDPOINT: dict[str, list[tuple[str, str]]] = {
    "https://api.openai.com/v1": [
        ("gpt-4o-mini", "fast & low cost"),
        ("gpt-4.1-mini", "strong tool calling"),
        ("gpt-4.1", "higher accuracy"),
    ],
    "https://api.deepseek.com/v1": [
        ("deepseek-chat", "general / fast"),
        ("deepseek-reasoner", "reasoning"),
    ],
    "https://openrouter.ai/api/v1": [
        ("google/gemini-2.5-flash", "fast & low cost"),
        ("openai/gpt-4o-mini", "fast & low cost"),
        ("deepseek/deepseek-chat", "low cost"),
    ],
    "http://localhost:11434/v1": [
        ("llama3.2", "local default"),
        ("qwen2.5-coder:14b", "local coding/json"),
    ],
}

_CLAUDE_MODELS: list[tuple[str, str]] = [
    ("claude-sonnet-4-20250514", "balanced default"),
    ("claude-opus-4-20250514", "highest quality"),
    ("claude-haiku-4-20250514", "fast & economical"),
]


def _parse_pi_list_models_output(text: str) -> list[str]:
    """Parse `pi --list-models` stdout into deduplicated `provider/model-id` strings."""
    cleaned = _ANSI_RE.sub("", str(text or ""))
    seen: set[str] = set()
    models: list[str] = []
    for raw_ln in cleaned.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith(("-", "─", "═", "#")):
            continue
        parts = ln.split()
        if not parts:
            continue
        low0 = parts[0].lower().rstrip(":")
        if low0 in ("provider", "model", "models", "available", "name", "id"):
            continue
        cand = ""
        if "/" in parts[0] and len(parts[0].split("/", 1)[0]) > 0 and len(parts[0].split("/", 1)[1]) > 0:
            cand = parts[0]
        elif len(parts) >= 2 and re.fullmatch(r"[A-Za-z0-9._-]+", parts[0]) and re.fullmatch(r"[A-Za-z0-9._:/-]+", parts[1]):
            if parts[1].lower() in ("model", "id", "context", "max"):
                continue
            cand = f"{parts[0]}/{parts[1]}"
        if cand and cand not in seen:
            seen.add(cand)
            models.append(cand)
    return models


def discover_pi_models(pi_bin: str = "") -> list[str]:
    """Read-only `pi --list-models` query (never reads auth/credential files; fail-soft to [])."""
    resolved = resolve_pi_bin(pi_bin)
    if not _is_exec_file(resolved):
        return []
    try:
        proc = subprocess.run(
            [resolved, "--list-models"],
            env=ensure_node_in_path(),
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return _parse_pi_list_models_output(proc.stdout)


def _ask(input_fn: Callable[[str], str], prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default != "" else ""
    try:
        ans = input_fn(f"{prompt}{suffix}: ").strip()
    except EOFError:
        ans = ""
    return ans if ans != "" else default


def _ask_yes_no(input_fn: Callable[[str], str], prompt: str, *, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    raw = _ask(input_fn, f"{prompt} ({hint})", "").lower()
    if not raw:
        return default
    return raw in ("y", "yes", "1", "true")


def _enable_windows_vt100() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & 0x0004:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:  # noqa: BLE001
        return False


def _can_use_arrow_tui(input_fn: Callable[[str], str], print_fn: Callable[[str], None]) -> bool:
    if input_fn is not input or print_fn is not print:
        return False
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return False
    except Exception:  # noqa: BLE001
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    if os.name == "nt":
        return msvcrt is not None and _enable_windows_vt100()
    return termios is not None and tty is not None


def _read_key_posix(fd: int) -> str:
    b = os.read(fd, 1)
    if not b:
        return "enter"
    if b == b"\x03":
        raise KeyboardInterrupt
    if b in (b"\r", b"\n"):
        return "enter"
    if b == b" ":
        return "space"
    if b in (b"\x7f", b"\x08"):
        return "backspace"
    if b == b"\x1b":
        seq = b""
        while True:
            r, _, _ = select.select([fd], [], [], 0.03)
            if not r:
                break
            nxt = os.read(fd, 1)
            if not nxt:
                break
            seq += nxt
            if len(seq) >= 4 or (len(seq) >= 2 and nxt in b"ABCDHPQ~"):
                break
        if seq in (b"[A", b"OA"):
            return "up"
        if seq in (b"[B", b"OB"):
            return "down"
        if seq == b"[5~":
            return "pageup"
        if seq == b"[6~":
            return "pagedown"
        return "esc"
    try:
        ch = b.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    if ch.isprintable():
        return f"char:{ch}"
    return ""


def _read_key_win() -> str:
    assert msvcrt is not None
    ch = msvcrt.getwch()
    if ch == "\x03":
        raise KeyboardInterrupt
    if ch in ("\r", "\n"):
        return "enter"
    if ch == " ":
        return "space"
    if ch in ("\x08", "\x7f"):
        return "backspace"
    if ch == "\x1b":
        return "esc"
    if ch in ("\x00", "\xe0"):
        code = msvcrt.getwch()
        return {"H": "up", "P": "down", "I": "pageup", "Q": "pagedown"}.get(code, "")
    if ch.isprintable():
        return f"char:{ch}"
    return ""


def _clamp_line(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    return text[: max(1, width - 1)] + "…"


def _detect_git_user_name() -> str:
    try:
        proc = subprocess.run(
            ["git", "config", "--get", "user.name"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _pick_default_pi_model(models: list[str], prev_model: str = "") -> str:
    if prev_model and prev_model in models:
        return prev_model
    for pref in ("gemini-2.5-flash", "gpt-4o-mini", "deepseek-chat", "claude-sonnet"):
        for m in models:
            if pref in m.lower():
                return m
    return models[0] if models else ""


def _tui_select(
    title: str,
    options: list[tuple[str, str]],
    default_value: str,
    *,
    allow_custom: bool = False,
    read_key_fn: Callable[[], str] | None = None,
    out_stream: Any = None,
    max_visible: int = 12,
) -> tuple[str, bool]:
    """Pure-stdlib scrollable arrow-key single-select menu with `/` live filtering."""
    stream = out_stream if out_stream is not None else sys.stdout
    items: list[tuple[str, str, bool]] = [(v, d, False) for v, d in options]
    if allow_custom:
        items.append(("Custom...", "type value manually", True))
    if not items:
        return default_value, allow_custom

    def _filter(q: str) -> list[tuple[str, str, bool]]:
        if not q:
            return items
        ql = q.lower()
        res = [it for it in items if (not it[2] and (ql in it[0].lower() or ql in it[1].lower()))]
        if allow_custom:
            res.append(items[-1])
        return res

    query = ""
    filtering = False
    visible_items = _filter(query)
    cursor = 0
    for idx, (val, _, is_c) in enumerate(visible_items):
        if not is_c and val == default_value:
            cursor = idx
            break
    offset = 0
    prev_lines = 0

    def _render(final_label: str | None = None) -> None:
        nonlocal prev_lines, offset
        if prev_lines > 0:
            stream.write(f"\r\x1b[{prev_lines}A\x1b[J")
        if final_label is not None:
            stream.write(f"  ✓ {title}: {final_label}\n")
            stream.flush()
            prev_lines = 0
            return
        cols = max(30, shutil.get_terminal_size((80, 24)).columns - 1)
        hint = "↑/↓ move, Enter confirm" + (", / filter" if len(items) > 10 else "")
        if filtering:
            hdr = f"  {title}  (filter: {query}_  | Enter apply/pick, Esc clear)"
        else:
            hdr = f"  {title}  ({hint})"
        lines = [_clamp_line(hdr, cols)]

        win = max(3, max_visible)
        if cursor < offset:
            offset = cursor
        elif cursor >= offset + win:
            offset = cursor - win + 1
        end = min(len(visible_items), offset + win)

        if offset > 0:
            lines.append(_clamp_line(f"      ↑ {offset} more above", cols))
        for i in range(offset, end):
            val, desc, is_c = visible_items[i]
            ptr = "❯" if i == cursor else " "
            tag = " [default]" if (not is_c and val == default_value) else ""
            tail = f" — {desc}" if desc else ""
            lines.append(_clamp_line(f"    {ptr} {val}{tail}{tag}", cols))
        rem = len(visible_items) - end
        if rem > 0:
            lines.append(_clamp_line(f"      ↓ {rem} more below", cols))
        if not visible_items:
            lines.append("      (no matching items)")

        stream.write("\n".join(lines) + "\n")
        stream.flush()
        prev_lines = len(lines)

    old_attrs = None
    fd = -1
    use_raw = read_key_fn is None
    if use_raw and os.name != "nt" and termios is not None and tty is not None:
        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)
    key_fn = read_key_fn or (_read_key_win if os.name == "nt" else (lambda: _read_key_posix(fd)))

    try:
        _render()
        while True:
            key = key_fn()
            if not key:
                continue
            if filtering:
                if key == "esc":
                    query = ""
                    filtering = False
                    visible_items = _filter(query)
                    cursor = 0
                    offset = 0
                elif key == "backspace":
                    query = query[:-1]
                    visible_items = _filter(query)
                    cursor = 0
                    offset = 0
                elif key == "up" and visible_items:
                    cursor = (cursor - 1) % len(visible_items)
                elif key == "down" and visible_items:
                    cursor = (cursor + 1) % len(visible_items)
                elif key == "enter":
                    if visible_items:
                        val, _, is_c = visible_items[cursor]
                        _render("Custom..." if is_c else val)
                        return ("" if is_c else val), is_c
                    filtering = False
                elif key.startswith("char:"):
                    query += key[5:]
                    visible_items = _filter(query)
                    cursor = 0
                    offset = 0
                _render()
                continue

            if key in ("up",) or (key == "char:k"):
                if visible_items:
                    cursor = (cursor - 1) % len(visible_items)
            elif key in ("down",) or (key == "char:j"):
                if visible_items:
                    cursor = (cursor + 1) % len(visible_items)
            elif key == "pageup" and visible_items:
                cursor = max(0, cursor - max_visible)
            elif key == "pagedown" and visible_items:
                cursor = min(len(visible_items) - 1, cursor + max_visible)
            elif key == "char:/" and len(items) > 10:
                filtering = True
            elif key == "enter":
                if visible_items:
                    val, _, is_c = visible_items[cursor]
                    _render("Custom..." if is_c else val)
                    return ("" if is_c else val), is_c
                _render(default_value)
                return default_value, False
            _render()
    finally:
        if old_attrs is not None and termios is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


def _tui_multi_select(
    title: str,
    options: list[tuple[str, str]],
    default_values: tuple[str, ...],
    *,
    read_key_fn: Callable[[], str] | None = None,
    out_stream: Any = None,
    max_visible: int = 12,
) -> tuple[str, ...]:
    """Pure-stdlib scrollable arrow-key multi-select menu (`Space` toggle, `a` all, `n` none, `Enter` confirm)."""
    stream = out_stream if out_stream is not None else sys.stdout
    values = [v for v, _ in options]
    selected = {v for v in default_values if v in values}
    if not options:
        return ()

    cursor = 0
    offset = 0
    prev_lines = 0

    def _render(final_vals: tuple[str, ...] | None = None) -> None:
        nonlocal prev_lines, offset
        if prev_lines > 0:
            stream.write(f"\r\x1b[{prev_lines}A\x1b[J")
        if final_vals is not None:
            label = ", ".join(final_vals) if final_vals else "(none)"
            stream.write(f"  ✓ {title}: {label}\n")
            stream.flush()
            prev_lines = 0
            return
        cols = max(30, shutil.get_terminal_size((80, 24)).columns - 1)
        lines = [_clamp_line(f"  {title}  (↑/↓ move, Space toggle, a=all, n=none, Enter confirm)", cols)]
        win = max(3, max_visible)
        if cursor < offset:
            offset = cursor
        elif cursor >= offset + win:
            offset = cursor - win + 1
        end = min(len(options), offset + win)
        if offset > 0:
            lines.append(_clamp_line(f"      ↑ {offset} more above", cols))
        for i in range(offset, end):
            val, desc = options[i]
            ptr = "❯" if i == cursor else " "
            box = "x" if val in selected else " "
            tail = f" — {desc}" if desc else ""
            lines.append(_clamp_line(f"    {ptr} [{box}] {val}{tail}", cols))
        rem = len(options) - end
        if rem > 0:
            lines.append(_clamp_line(f"      ↓ {rem} more below", cols))
        stream.write("\n".join(lines) + "\n")
        stream.flush()
        prev_lines = len(lines)

    old_attrs = None
    fd = -1
    use_raw = read_key_fn is None
    if use_raw and os.name != "nt" and termios is not None and tty is not None:
        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)
    key_fn = read_key_fn or (_read_key_win if os.name == "nt" else (lambda: _read_key_posix(fd)))

    try:
        _render()
        while True:
            key = key_fn()
            if not key:
                continue
            if key == "up" or key == "char:k":
                cursor = (cursor - 1) % len(options)
            elif key == "down" or key == "char:j":
                cursor = (cursor + 1) % len(options)
            elif key == "space":
                val = values[cursor]
                if val in selected:
                    selected.remove(val)
                else:
                    selected.add(val)
            elif key == "char:a":
                selected = set(values)
            elif key == "char:n":
                selected.clear()
            elif key == "enter":
                out = tuple(v for v in values if v in selected)
                _render(out)
                return out
            _render()
    finally:
        if old_attrs is not None and termios is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)


def _ask_choice(
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
    title: str,
    options: list[tuple[str, str]],
    default_value: str,
    *,
    allow_custom: bool = False,
    custom_prompt: str = "Custom value",
) -> str:
    """Interactive arrow-key menu in TTY terminals; numbered fallback in pipes/tests."""
    if _can_use_arrow_tui(input_fn, print_fn):
        picked, is_custom = _tui_select(title, options, default_value, allow_custom=allow_custom)
        if is_custom:
            return _ask(input_fn, f"  {custom_prompt}", default_value)
        return picked

    values = [v for v, _ in options]
    eff_default = default_value if (default_value in values or allow_custom) else (values[0] if values else "")
    default_idx = (values.index(eff_default) + 1) if eff_default in values else (0 if allow_custom else 1)

    print_fn(f"  {title}:")
    for idx, (val, desc) in enumerate(options, 1):
        mark = " [default]" if idx == default_idx else ""
        tail = f" — {desc}" if desc else ""
        print_fn(f"    {idx}) {val}{tail}{mark}")
    if allow_custom:
        cmark = f" [default: {eff_default}]" if (default_idx == 0 and eff_default) else ""
        print_fn(f"    0) Custom...{cmark}")

    prompt = f"  Select number ({'0-' if allow_custom else '1-'}{len(options)})"
    for _ in range(3):
        try:
            raw = input_fn(f"{prompt} [{default_idx}]: ").strip()
        except EOFError:
            return eff_default
        if not raw:
            if default_idx == 0 and allow_custom:
                return _ask(input_fn, f"  {custom_prompt}", eff_default)
            return values[default_idx - 1] if 1 <= default_idx <= len(values) else eff_default
        if raw.isdigit():
            num = int(raw)
            if num == 0 and allow_custom:
                return _ask(input_fn, f"  {custom_prompt}", eff_default)
            if 1 <= num <= len(values):
                return values[num - 1]
        low = raw.lower()
        for val in values:
            if val.lower() == low:
                return val
        print_fn(f"    Invalid choice {raw!r}; enter a number from the list.")
    return eff_default


def _ask_multi_choice(
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
    title: str,
    options: list[tuple[str, str]],
    default_values: tuple[str, ...],
) -> tuple[str, ...]:
    """Interactive arrow-key multi-select in TTY terminals; numbered fallback in pipes/tests."""
    if _can_use_arrow_tui(input_fn, print_fn):
        return _tui_multi_select(title, options, default_values)

    values = [v for v, _ in options]
    def_set = {v for v in default_values if v in values}
    def_nums = [str(idx) for idx, (val, _) in enumerate(options, 1) if val in def_set]
    def_label = ",".join(def_nums) if def_nums else "0"

    print_fn(f"  {title}:")
    for idx, (val, desc) in enumerate(options, 1):
        box = "x" if val in def_set else " "
        tail = f" — {desc}" if desc else ""
        print_fn(f"    {idx}) [{box}] {val}{tail}")
    print_fn("    0) none")

    try:
        raw = input_fn(f"  Select numbers/names comma-separated (Enter={def_label}, all, 0=none): ").strip()
    except EOFError:
        return tuple(v for v in values if v in def_set)
    if not raw:
        return tuple(v for v in values if v in def_set)
    low = raw.lower()
    if low in ("0", "none", "empty", "[]"):
        return ()
    if low == "all":
        return tuple(values)

    picked: list[str] = []
    tokens = [t for t in re.split(r"[\s,]+", raw) if t]
    for tok in tokens:
        if tok == "0":
            return ()
        if tok.isdigit():
            idx = int(tok)
            if 1 <= idx <= len(values) and values[idx - 1] not in picked:
                picked.append(values[idx - 1])
        else:
            for val in values:
                if val.lower() == tok.lower() and val not in picked:
                    picked.append(val)
                    break
    return tuple(picked)


def _ask_pi_model(
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
    models: list[str],
    default_model: str,
) -> str:
    """Pick a `pi` `provider/model-id` using arrow TUI (scrollable + `/` filter) or numbered fallback."""
    if not models:
        print_fn("  (Could not list models from `pi --list-models`; showing common defaults.)")
        return _ask_choice(
            input_fn,
            print_fn,
            "Model for KB digest & search",
            _PI_FALLBACK_MODELS,
            default_model or _PI_FALLBACK_MODELS[0][0],
            allow_custom=True,
            custom_prompt="Model (provider/model-id)",
        )
    smart_def = _pick_default_pi_model(models, default_model)
    if len(models) <= 20:
        return _ask_choice(
            input_fn,
            print_fn,
            f"Model from `pi --list-models` ({len(models)} available)",
            [(m, "") for m in models],
            smart_def,
            allow_custom=True,
            custom_prompt="Model (provider/model-id)",
        )

    by_provider: dict[str, list[str]] = {}
    for m in models:
        prov = m.split("/", 1)[0] if "/" in m else "default"
        by_provider.setdefault(prov, []).append(m)
    def_prov = smart_def.split("/", 1)[0] if ("/" in smart_def and smart_def.split("/", 1)[0] in by_provider) else next(iter(by_provider))
    prov_opts = [(p, f"{len(ms)} models") for p, ms in by_provider.items()]
    chosen_prov = _ask_choice(
        input_fn,
        print_fn,
        f"Provider from `pi --list-models` ({len(models)} models total)",
        prov_opts,
        def_prov,
        allow_custom=True,
        custom_prompt="Full model (provider/model-id)",
    )
    if chosen_prov not in by_provider:
        return chosen_prov

    prov_models = by_provider[chosen_prov]
    eff_def = smart_def if smart_def in prov_models else prov_models[0]
    if _can_use_arrow_tui(input_fn, print_fn):
        return _ask_choice(
            input_fn,
            print_fn,
            f"Model under {chosen_prov}",
            [(m, "") for m in prov_models],
            eff_def,
            allow_custom=True,
            custom_prompt="Full model (provider/model-id)",
        )
    while len(prov_models) > 25:
        print_fn(f"  {len(prov_models)} models under {chosen_prov}; showing first 25 (type text to filter):")
        shown = prov_models[:25]
        for idx, m in enumerate(shown, 1):
            print_fn(f"    {idx}) {m}")
        print_fn("    0) Custom...")
        try:
            raw = input_fn("  Select number or filter substring [1]: ").strip()
        except EOFError:
            return eff_def
        if not raw:
            return eff_def
        if raw == "0":
            return _ask(input_fn, "  Full model (provider/model-id)", eff_def)
        if raw.isdigit() and 1 <= int(raw) <= len(shown):
            return shown[int(raw) - 1]
        filtered = [m for m in prov_models if raw.lower() in m.lower()]
        if filtered:
            prov_models = filtered
        else:
            print_fn(f"    No models matching {raw!r}.")

    return _ask_choice(
        input_fn,
        print_fn,
        f"Model under {chosen_prov}",
        [(m, "") for m in prov_models],
        eff_def,
        allow_custom=True,
        custom_prompt="Full model (provider/model-id)",
    )


_THINKING_OPTIONS: list[tuple[str, str]] = [
    ("medium", "Balanced depth & accuracy (recommended default)"),
    ("low", "Fast & lightweight"),
    ("high", "Maximum accuracy (recommended for DeepSeek / lighter models)"),
    ("off", "Fastest, no extended thinking"),
]


def _recommended_agent_thinking(model: str) -> str:
    return "high" if "deepseek" in str(model or "").lower() else "medium"


def _ask_openai_preset(
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
    prev_llm: LLMConfig | None,
) -> tuple[str, str, str]:
    def_url = prev_llm.openai_base_url if prev_llm else _OPENAI_ENDPOINTS[0][0]
    base_url = _ask_choice(
        input_fn,
        print_fn,
        "OpenAI-compatible endpoint",
        _OPENAI_ENDPOINTS,
        def_url,
        allow_custom=True,
        custom_prompt="Base URL",
    )
    env_opts = [
        (ev, "set" if os.environ.get(ev, "").strip() else "unset")
        for ev in _OPENAI_ENV_VARS
    ]
    def_env = prev_llm.openai_api_key_env if prev_llm else "OPENAI_API_KEY"
    api_key_env = _ask_choice(
        input_fn,
        print_fn,
        "API key environment variable NAME (value never stored)",
        env_opts,
        def_env,
        allow_custom=True,
        custom_prompt="Env var name",
    )
    model_opts = _OPENAI_MODELS_BY_ENDPOINT.get(base_url, _OPENAI_MODELS_BY_ENDPOINT["https://api.openai.com/v1"])
    def_model = prev_llm.default_model if prev_llm else model_opts[0][0]
    model = _ask_choice(
        input_fn,
        print_fn,
        "Default model",
        model_opts,
        def_model,
        allow_custom=True,
        custom_prompt="Model ID",
    )
    key_present = bool(os.environ.get(api_key_env, "").strip())
    print_fn(f"  Env var {api_key_env} set: {key_present}")
    return base_url, api_key_env, model


def _clean_path_input(raw: str) -> str:
    """Strip surrounding quotes and drag-and-drop escaped spaces from interactive path input."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    if os.name != "nt" and r"\ " in s:
        unescaped = s.replace(r"\ ", " ")
        if not Path(s).expanduser().exists() and (Path(unescaped).expanduser().exists() or Path(unescaped).expanduser().parent.exists()):
            s = unescaped
    return s


def _default_kb_dir() -> Path:
    """Pick a clean default plain-Markdown KB path without requiring Obsidian."""
    home_kb = Path.home() / "kb"
    if home_kb.is_dir():
        return home_kb
    obs_dir = Path.home() / "Documents" / "Obsidian"
    if obs_dir.is_dir():
        return obs_dir
    return home_kb


def run_setup_wizard(
    *,
    home_dir: Path,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
    detect_runtimes_fn: Callable[[LLMConfig], dict[str, Any]] | None = None,
    detect_agents_fn: Callable[[], dict[str, Any]] | None = None,
    discover_pi_models_fn: Callable[[], list[str]] | None = None,
    install_scheduler_fn: Callable[[Path], dict[str, Any]] | None = None,
    install_cli_shim_fn: Callable[[], dict[str, Any]] | None = None,
    legacy_kb_config_path: Path | None = None,
    legacy_config_path: Path | None = None,
    skills_src: Path | None = None,
    install_mode: str = "auto",
) -> dict[str, Any]:
    """Interactive 6-step standalone onboarding wizard writing `~/.kb-digest/{kb-config,config}.json`."""
    home_dir = home_dir.expanduser().resolve()
    home_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg_path = home_dir / "config.json"
    kb_cfg_path = home_dir / "kb-config.json"

    prev_cfg: DigestConfig | None = None
    if cfg_path.is_file():
        try:
            prev_cfg = load_config(cfg_path)
        except Exception:  # noqa: BLE001
            prev_cfg = None

    print_fn("=== KB Digest Setup Wizard (Standalone) ===")
    print_fn(f"Home directory: {home_dir}")
    print_fn(f"Python: {sys.version.split()[0]}")
    if sys.version_info < (3, 11):
        raise Deferred(f"python-3.11-required:got-{sys.version_info.major}.{sys.version_info.minor}")

    # Step 1: Environment precheck & explicit legacy migration check
    det_agents = (detect_agents_fn or detect_local_agents)()
    det_rts = (detect_runtimes_fn or detect_available_runtimes)(prev_cfg.llm if prev_cfg else LLMConfig())
    print_fn("\n[1/6] Environment Precheck")
    print_fn("  Available runtimes: " + (", ".join(k for k, v in det_rts.items() if v.get("available")) or "(none)"))
    present_agents = [k for k, v in det_agents.items() if v.get("present")]
    print_fn("  Detected local agents: " + (", ".join(present_agents) or "(none)"))

    leg_kb = legacy_kb_config_path if legacy_kb_config_path is not None else (Path.home() / ".claude/kb-config.json")
    leg_cfg = legacy_config_path if legacy_config_path is not None else (Path.home() / ".local/state/kb-auto-digest-v2/config.json")
    imported_kb_data: dict[str, Any] | None = None
    if not kb_cfg_path.is_file() and leg_kb.is_file():
        if _ask_yes_no(input_fn, f"Found legacy {leg_kb}. Copy its KB config to {kb_cfg_path}?", default=True):
            imported_kb_data = json.loads(leg_kb.read_text(encoding="utf-8"))

    # Step 2: Plain Markdown KB directory & standalone kb-config.json (Obsidian optional)
    print_fn("\n[2/6] Knowledge Base Directory & kb-config.json")
    print_fn("  (Plain Markdown folder — works with VS Code, Git, Obsidian, or any editor; Obsidian is NOT required.)")
    pre_layout_res: dict[str, list[str]] = {"created_dirs": [], "created_files": []}

    def _prepare_kb_dir(raw_path: str, kb_cfg_hint: dict[str, Any] | None = None) -> tuple[Path, dict[str, list[str]]]:
        cleaned = _clean_path_input(raw_path)
        if not cleaned:
            raise Deferred("vault-dir-not-found:<empty>")
        vp_res = _validate_kb_root_path(Path(cleaned), home_dir=home_dir)
        layout_created: dict[str, list[str]] = {"created_dirs": [], "created_files": []}
        if not vp_res.exists():
            if not _ask_yes_no(input_fn, f"Directory {vp_res} does not exist yet. Create it now?", default=True):
                raise Deferred(f"vault-dir-not-found:{vp_res}")
            layout_created = ensure_kb_layout(vp_res, kb_cfg_hint, home_dir=home_dir)
        elif not vp_res.is_dir():
            raise Deferred(f"vault-dir-not-found:{vp_res}")
        return vp_res, layout_created

    def _prompt_kb_dir(
        default_kb: str,
        kb_cfg_hint: dict[str, Any] | None = None,
        *,
        max_attempts: int = 3,
    ) -> tuple[Path, dict[str, list[str]]]:
        last_exc: Deferred | None = None
        for attempt in range(1, max_attempts + 1):
            v_raw = _ask(input_fn, "Knowledge base directory path (will be created if missing)", default_kb)
            try:
                return _prepare_kb_dir(v_raw, kb_cfg_hint)
            except Deferred as exc:
                last_exc = exc
                if attempt < max_attempts:
                    print_fn(f"  [warn] Invalid KB directory ({exc}). Please enter a different directory.")
        assert last_exc is not None
        raise last_exc

    if kb_cfg_path.is_file():
        existing_kb_obj: dict[str, Any] | None = None
        existing_err: str | None = None
        existing_vp: Path | None = None
        try:
            loaded = json.loads(kb_cfg_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                existing_err = "not a JSON object"
            else:
                existing_kb_obj = loaded
                raw_v = str(loaded.get("vault_path") or loaded.get("vault") or "").strip()
                if not raw_v:
                    existing_err = "missing vault_path"
                else:
                    existing_vp = _validate_kb_root_path(Path(raw_v), home_dir=home_dir)
                    if existing_vp.exists() and not existing_vp.is_dir():
                        existing_err = f"not a directory: {existing_vp}"
        except (OSError, ValueError, Deferred) as exc:
            existing_err = str(exc)

        if existing_err is None and existing_vp is not None:
            if not existing_vp.exists():
                if not _ask_yes_no(input_fn, f"Directory {existing_vp} does not exist yet. Create it now?", default=True):
                    raise Deferred(f"vault-dir-not-found:{existing_vp}")
                pre_layout_res = ensure_kb_layout(existing_vp, existing_kb_obj, home_dir=home_dir)
            raw_ns = existing_kb_obj.get("namespaces") if existing_kb_obj else None
            has_valid_ns = isinstance(raw_ns, dict) and any(
                isinstance(v, dict) and bool(v.get("path")) for v in raw_ns.values()
            )
            if not has_valid_ns:
                print_fn(f"  [warn] Existing {kb_cfg_path} has no valid namespaces; restoring default cairn/personal namespaces.")
                cap_targets = (
                    existing_kb_obj.get("capability_targets")
                    if existing_kb_obj and isinstance(existing_kb_obj.get("capability_targets"), list)
                    else []
                )
                write_kb_config(kb_cfg_path, build_default_kb_config(existing_vp, capability_targets=cap_targets))
            print_fn(f"  Using existing {kb_cfg_path} (kb_dir={existing_vp})")
        else:
            print_fn(f"  [warn] Existing {kb_cfg_path} has an invalid KB directory ({existing_err}); please choose a valid directory.")
            default_kb = str(_default_kb_dir())
            vp, pre_layout_res = _prompt_kb_dir(default_kb, existing_kb_obj)
            if existing_kb_obj is not None and isinstance(existing_kb_obj.get("namespaces"), dict) and existing_kb_obj["namespaces"]:
                existing_kb_obj["vault_path"] = str(vp)
                write_kb_config(kb_cfg_path, existing_kb_obj)
            else:
                write_kb_config(kb_cfg_path, build_default_kb_config(vp))
            print_fn(f"  Updated -> {kb_cfg_path} (kb_dir={vp})")
    elif imported_kb_data is not None:
        v_str = str(imported_kb_data.get("vault_path") or imported_kb_data.get("vault") or "")
        if v_str and Path(v_str).expanduser().is_dir():
            try:
                vp, pre_layout_res = _prepare_kb_dir(v_str, imported_kb_data)
            except Deferred as exc:
                print_fn(f"  [warn] Invalid KB directory ({exc}). Please enter a different directory.")
                vp, pre_layout_res = _prompt_kb_dir(v_str or str(_default_kb_dir()), imported_kb_data)
        else:
            vp, pre_layout_res = _prompt_kb_dir(v_str or str(_default_kb_dir()), imported_kb_data)
        imported_kb_data["vault_path"] = str(vp)
        write_kb_config(kb_cfg_path, imported_kb_data)
        print_fn(f"  Migrated -> {kb_cfg_path} (kb_dir={vp})")
    else:
        default_kb = str(_default_kb_dir())
        vp, pre_layout_res = _prompt_kb_dir(default_kb)
        write_kb_config(kb_cfg_path, build_default_kb_config(vp))
        print_fn(f"  Created -> {kb_cfg_path} (kb_dir={vp})")

    mig_res = migrate_kb_config_v1_to_v2(kb_cfg_path)
    if mig_res.get("blocked"):
        raise Deferred(f"kb-config-migration-blocked:{mig_res.get('reason')}")
    if mig_res.get("migrated"):
        print_fn(
            f"  Auto-migrated kb-config.json v{mig_res.get('from_version')} -> v2 "
            f"(backup: {mig_res.get('backup_path')}; changes: {len(mig_res.get('changes') or [])})"
        )
        if mig_res.get("renamed_dir"):
            print_fn(f"    Renamed directory: {mig_res['renamed_dir']}")

    kb_cfg_obj = json.loads(kb_cfg_path.read_text(encoding="utf-8"))
    kb_root_path = Path(str(kb_cfg_obj.get("vault_path") or kb_cfg_obj.get("vault") or "")).expanduser().resolve()
    post_layout_res = ensure_kb_layout(kb_root_path, kb_cfg_obj, home_dir=home_dir)
    layout_res = {
        "created_dirs": list(dict.fromkeys([*pre_layout_res["created_dirs"], *post_layout_res["created_dirs"]])),
        "created_files": list(dict.fromkeys([*pre_layout_res["created_files"], *post_layout_res["created_files"]])),
    }
    if layout_res["created_dirs"] or layout_res["created_files"]:
        print_fn(
            f"  Initialized Markdown KB layout: {len(layout_res['created_dirs'])} dir(s), "
            f"{len(layout_res['created_files'])} starter file(s)"
        )

    kb_roots = resolve_kb_roots(kb_cfg_path, ("cairn", "personal"))
    print_fn("  Resolved namespaces: " + ", ".join(f"{k}={v}" for k, v in kb_roots.items()))

    # Step 3: Digest engine LLM & runtime preset (NOT which coding agents get /kb skills installed!)
    print_fn("\n[3/6] Digest Engine: LLM & Agent Runtime")
    print_fn("  (Chooses which AI engine runs KB digest, Critic & search — installing skills into coding agents is Step 4.)")
    if prev_cfg and prev_cfg.agent_runtime in ("pi", "openai", "claude", "codex"):
        default_preset = prev_cfg.agent_runtime
    elif (det_rts.get("pi") or {}).get("available"):
        default_preset = "pi"
    elif (det_rts.get("openai") or {}).get("available"):
        default_preset = "openai"
    elif (det_rts.get("claude") or {}).get("available"):
        default_preset = "claude"
    else:
        default_preset = "openai"

    def _rt_tag(key: str) -> str:
        return "available" if (det_rts.get(key) or {}).get("available") else "not found"

    preset_opts = [
        ("pi", f"Pi CLI RPC + native tools [{_rt_tag('pi')}]"),
        ("openai", f"OpenAI-compatible HTTP API [{_rt_tag('openai')}]"),
        ("claude", f"Claude CLI MCP bridge [{_rt_tag('claude')}]"),
        ("codex", f"Codex CLI MCP bridge + Critic backend [{_rt_tag('codex')}]"),
    ]
    preset = _ask_choice(input_fn, print_fn, "Digest engine preset", preset_opts, default_preset).lower()
    prev_llm = prev_cfg.llm if prev_cfg else None
    if preset == "pi":
        backend = "pi-rpc"
        runtime = "pi"
        pi_models = (discover_pi_models_fn or (lambda: discover_pi_models(prev_llm.pi_bin if prev_llm else "")))()
        model = _ask_pi_model(
            input_fn,
            print_fn,
            pi_models,
            prev_llm.default_model if (prev_llm and prev_llm.default_backend == "pi-rpc") else "",
        )
        base_url = prev_llm.openai_base_url if prev_llm else "https://api.openai.com/v1"
        api_key_env = prev_llm.openai_api_key_env if prev_llm else "OPENAI_API_KEY"
    elif preset == "claude":
        backend = "claude-cli"
        runtime = "claude"
        model = _ask_choice(
            input_fn,
            print_fn,
            "Claude model",
            _CLAUDE_MODELS,
            prev_llm.default_model if (prev_llm and prev_llm.default_backend == "claude-cli") else _CLAUDE_MODELS[0][0],
            allow_custom=True,
            custom_prompt="Claude model ID",
        )
        base_url = prev_llm.openai_base_url if prev_llm else "https://api.openai.com/v1"
        api_key_env = prev_llm.openai_api_key_env if prev_llm else "OPENAI_API_KEY"
    elif preset == "codex":
        runtime = "codex"
        backend = "codex-cli"
        model = _ask(input_fn, "Codex model (leave blank for Codex CLI default)", (prev_llm.default_model if (prev_llm and prev_llm.default_backend == "codex-cli") else "")).strip() or "gpt-5"
        base_url = prev_llm.openai_base_url if prev_llm else "https://api.openai.com/v1"
        api_key_env = prev_llm.openai_api_key_env if prev_llm else "OPENAI_API_KEY"
    else:
        backend = "openai-compat"
        runtime = "openai"
        base_url, api_key_env, model = _ask_openai_preset(input_fn, print_fn, prev_llm)

    if prev_llm is not None and prev_llm.default_model == model:
        default_thinking = prev_llm.for_stage("agent_digest").thinking
    else:
        default_thinking = _recommended_agent_thinking(model)
    agent_thinking = _ask_choice(
        input_fn,
        print_fn,
        "Agent digest thinking level",
        _THINKING_OPTIONS,
        default_thinking if default_thinking in {k for k, _ in _THINKING_OPTIONS} else "medium",
    ).lower()

    base_stages = {k: dict(v) for k, v in (prev_llm.stages.items() if prev_llm else LLMConfig().stages.items()) if k in STAGES}
    ad_stage = dict(base_stages.get("agent_digest") or {})
    ad_stage["thinking"] = agent_thinking
    base_stages["agent_digest"] = ad_stage

    llm_cfg = LLMConfig(
        default_backend=backend,
        default_model=model,
        pi_bin=prev_llm.pi_bin if prev_llm else "",
        claude_bin=prev_llm.claude_bin if prev_llm else "",
        codex_bin=prev_llm.codex_bin if prev_llm else "",
        openai_base_url=base_url,
        openai_api_key_env=api_key_env,
        openai_send_reasoning_effort=prev_llm.openai_send_reasoning_effort if prev_llm else False,
        extra_headers=dict(prev_llm.extra_headers) if prev_llm else {},
        stages=base_stages,
    )

    # Step 4: Coding agents (skills install + session sources) & output channels
    print_fn("\n[4/6] Coding Agents (Install /kb Skills & Scan Sessions) & Channels")
    print_fn("  (Chooses which coding agents get /kb skills installed and whose conversation history gets digested.)")
    agent_opts = []
    for name, spec in BUILTIN_AGENTS.items():
        det = det_agents.get(name) or {}
        tags = []
        if det.get("present"):
            tags.append("detected")
        sc = int(det.get("session_files") or 0)
        if sc:
            tags.append(f"{sc} sessions")
        desc = spec.label + (f" [{', '.join(tags)}]" if tags else "")
        agent_opts.append((name, desc))
    def_install = prev_cfg.installed_agents if (prev_cfg and prev_cfg.installed_agents) else (tuple(present_agents) if present_agents else ("antigravity",))
    installed_agents = _ask_multi_choice(
        input_fn,
        print_fn,
        "Install /kb skills into which coding agents?",
        agent_opts,
        def_install,
    )

    source_opts = [
        (s, f"sessions={int((det_agents.get(s) or {}).get('session_files') or 0)}")
        for s in ("pi", "codex", "claude", "antigravity")
    ]
    def_sources = prev_cfg.sources.enabled if prev_cfg else (installed_agents or tuple(present_agents) or ("pi", "codex", "claude", "antigravity"))
    enabled_sources = _ask_multi_choice(
        input_fn,
        print_fn,
        "Scan conversation history from which coding agents?",
        source_opts,
        def_sources,
    )

    detected_cwds = [str(p) for p in (Path.home() / "code", Path.home() / ".codex/worktrees") if p.is_dir()]
    default_cwds_str = (
        ",".join(str(p) for p in prev_cfg.allowed_cwds)
        if (prev_cfg and prev_cfg.allowed_cwds)
        else (",".join(detected_cwds) if detected_cwds else str(Path.home() / "code"))
    )
    raw_cwds = _ask(input_fn, "Allowed workspace prefixes (comma-sep; never / or ~)", default_cwds_str)
    allowed_cwds = tuple(Path(p).expanduser() for p in _parse_csv(raw_cwds))
    def_owner = (prev_cfg.user_display_name if (prev_cfg and prev_cfg.user_display_name) else _detect_git_user_name())
    owner_name = _ask(input_fn, "Owner display name (optional)", def_owner)

    ch_opts = [
        ("tasks", "personal/tasks/ Kanban ledger"),
        ("weekly", "personal/weekly/YYYY-MM.md"),
        ("learning_profile", "personal/learning/ & profile/preferences.md"),
        ("contacts_owners", "cairn/contacts/ & owners"),
    ]
    def_channels = tuple(
        k
        for k, flag in (
            ("tasks", prev_cfg.channels.tasks if prev_cfg else True),
            ("weekly", prev_cfg.channels.weekly if prev_cfg else True),
            ("learning_profile", prev_cfg.channels.learning_profile if prev_cfg else True),
            ("contacts_owners", prev_cfg.channels.contacts_owners if prev_cfg else True),
        )
        if flag
    )
    picked_channels = set(
        _ask_multi_choice(
            input_fn,
            print_fn,
            "Optional output channels (kb is always enabled)",
            ch_opts,
            def_channels,
        )
    )
    req_human = _ask_yes_no(
        input_fn,
        "Require human message evidence on KB edits (anti bot-echo)?",
        default=prev_cfg.require_human_new_evidence if prev_cfg else False,
    )

    # Step 5: Write mode & triggers (defaults tuned for immediate out-of-the-box use)
    print_fn("\n[5/6] Write Safety Mode & Triggers")
    def_mode = describe_write_mode(prev_cfg) if prev_cfg else "full"
    if def_mode not in ("full", "update-only", "personal", "shadow"):
        def_mode = "full"
    mode = _ask_choice(
        input_fn,
        print_fn,
        "Write safety mode",
        [
            ("full", "Update and create in both cairn/ & personal/ (recommended)"),
            ("update-only", "Update existing cairn/ & personal/ docs, never create new files"),
            ("personal", "Write only to personal/ (never touches shared cairn/)"),
            ("shadow", "Dry-run preview only — writes nothing to KB"),
        ],
        def_mode,
    ).lower()
    from_now = _ask_yes_no(input_fn, "Ignore historical sessions older than now (--from-now)?", default=True)
    cadence = _ask_choice(
        input_fn,
        print_fn,
        "Trigger cadence",
        [
            ("standard", "idle=3600s (1h), max_age=18000s (5h)"),
            ("fast", "idle=900s (15m), max_age=7200s (2h)"),
            ("relaxed", "idle=7200s (2h), max_age=43200s (12h)"),
            ("custom", "Enter custom seconds"),
        ],
        "standard",
    )
    if cadence == "fast":
        idle_s, max_age_s = 900, 7200
    elif cadence == "relaxed":
        idle_s, max_age_s = 7200, 43200
    elif cadence == "custom":
        idle_s = int(_ask(input_fn, "Idle trigger seconds", str(prev_cfg.idle_seconds if prev_cfg else 3600)))
        max_age_s = int(_ask(input_fn, "Max-age hard cap seconds (0=off)", str(prev_cfg.max_age_seconds if prev_cfg else 18000)))
    else:
        idle_s, max_age_s = 3600, 18000

    base_cfg = DigestConfig(
        enabled=True,
        activated_at=time.time() if from_now else 0.0,
        idle_seconds=max(0, idle_s),
        max_age_seconds=max(0, max_age_s),
        allowed_cwds=allowed_cwds,
        exact_cwds=prev_cfg.exact_cwds if prev_cfg else (Path.home(),),
        kb_config_path=kb_cfg_path,
        agent_runtime=runtime,
        installed_agents=installed_agents,
        user_display_name=owner_name,
        require_human_new_evidence=req_human,
        llm=llm_cfg,
        sources=SourcesConfig(enabled=enabled_sources),
        channels=ChannelsConfig(
            kb=True,
            tasks="tasks" in picked_channels,
            weekly="weekly" in picked_channels,
            learning_profile="learning_profile" in picked_channels,
            contacts_owners="contacts_owners" in picked_channels,
        ),
    )
    cfg = apply_config_set(base_cfg, "mode", mode, state_dir=home_dir)
    validate_safe_paths(home_dir, cfg, kb_roots)

    # Step 6: Save config, initialize DB, install agent skills & print hints
    print_fn("\n[6/6] Saving Configuration & Installing Selected Agent Skills")
    save_config(cfg_path, cfg)
    with Store(home_dir, write=True):
        pass

    eff_skills_src = skills_src or find_bundled_skills_dir()
    install_reports: list[dict[str, Any]] = []
    if eff_skills_src is not None and installed_agents:
        for ag in installed_agents:
            rep = install_agent_skills(ag, skills_src=eff_skills_src, mode=install_mode)
            install_reports.append(rep)
            skills = rep.get("skills") or []
            ok_n = sum(1 for r in skills if r.get("status") in ("installed", "up_to_date"))
            conf_n = sum(1 for r in skills if r.get("status") == "conflict")
            if conf_n > 0:
                print_fn(
                    f"  [warn] {ag}: {ok_n}/{len(skills)} installed, {conf_n} existing unmanaged skill(s) skipped "
                    f"(run `kb-digest agents install {ag} --force` to replace)"
                )
            elif skills:
                print_fn(f"  [ok]   {ag}: {ok_n}/{len(skills)} skills ready ({rep.get('method') or install_mode})")
        sync_capability_targets(kb_cfg_path, installed_agents)

    vault_root = None
    try:
        kb_json = json.loads(kb_cfg_path.read_text(encoding="utf-8"))
        if kb_json.get("vault_path"):
            vault_root = Path(str(kb_json["vault_path"]))
    except (OSError, ValueError):
        pass
    kb_tools = (eff_skills_src / "kb" / "scripts" / "kb-tools.py") if eff_skills_src else None
    hints = format_agent_permission_hints(installed_agents, vault_root, kb_tools)
    for h in hints:
        print_fn("\n" + h)

    shim_res: dict[str, Any] | None = None
    if install_cli_shim_fn is not None:
        try:
            shim_res = install_cli_shim_fn()
            if shim_res.get("status") == "managed_by_homebrew":
                print_fn(f"\n  CLI launcher managed by Homebrew: {shim_res.get('path')}")
                if shim_res.get("removed_legacy_shim"):
                    print_fn("  Removed obsolete ~/.local/bin/kb-digest shim so Homebrew binary takes precedence.")
            elif shim_res.get("status") == "installed":
                print_fn(f"\n  Installed CLI launcher: {shim_res.get('path')}")
            elif shim_res.get("status") == "skipped_unmanaged":
                print_fn(f"\n  [warn] Existing unmanaged binary left untouched: {shim_res.get('path')}")
            if not shim_res.get("on_path"):
                if os.name == "nt":
                    print_fn(f"  [tip] Add {shim_res.get('bin_dir')} to your User PATH to run `kb-digest` directly.")
                else:
                    print_fn('  [tip] Add ~/.local/bin to PATH: export PATH="$HOME/.local/bin:$PATH"')
        except OSError as exc:
            print_fn(f"\n  [warn] Could not install CLI launcher: {exc}")
            shim_res = {"status": "error", "error": str(exc)}

    if shutil.which("kb-digest") or (shim_res and shim_res.get("on_path")):
        cmd_prefix = "kb-digest"
    elif shim_res and shim_res.get("path"):
        cmd_prefix = str(shim_res["path"])
    else:
        cmd_prefix = f"{sys.executable} -m kb_digest_core.cli"

    scheduler_result: dict[str, Any] | None = None
    if install_scheduler_fn is not None:
        if _ask_yes_no(input_fn, "\nInstall background schedule now (runs every 5 min)?", default=True):
            try:
                scheduler_result = install_scheduler_fn(home_dir)
                print_fn("  Background schedule installed.")
            except Exception as exc:  # noqa: BLE001
                print_fn(f"  [warn] Could not install schedule automatically: {exc}")
                print_fn(f"         Run `{cmd_prefix} install` manually later.")
                scheduler_result = {"installed": False, "error": str(exc)}

    print_fn("\nSetup complete! Suggested next steps:")
    print_fn(f"  1. {cmd_prefix} doctor")
    print_fn(f"  2. {cmd_prefix} run --once --dry-run --limit 1")
    if scheduler_result is None or not scheduler_result.get("installed"):
        print_fn(f"  3. {cmd_prefix} install   (enable background schedule)")
    return {
        "home_dir": str(home_dir),
        "config_path": str(cfg_path),
        "kb_config_path": str(kb_cfg_path),
        "backend": cfg.llm.default_backend,
        "agent_runtime": cfg.agent_runtime,
        "agent_thinking": agent_thinking,
        "model": cfg.llm.default_model,
        "mode": describe_write_mode(cfg),
        "installed_agents": list(installed_agents),
        "install_reports": install_reports,
        "permission_hints": hints,
        "cli_shim": shim_res,
        "kb_config_migration": mig_res,
        "kb_layout_initialized": layout_res,
        "scheduler": scheduler_result,
        "legacy_config_detected": str(leg_cfg) if leg_cfg.is_file() else None,
    }
