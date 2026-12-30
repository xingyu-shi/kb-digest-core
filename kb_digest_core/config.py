"""Model-agnostic, multi-agent configuration & pluggable AccessPolicy for `kb_digest_core`."""
from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .common import Deferred, atomic_write_text

STAGES = ("agent_digest", "critic", "growth", "search_route", "search_answer")
VALID_THINKING = ("off", "minimal", "low", "medium", "high", "xhigh")
VALID_BACKENDS = ("pi-rpc", "openai-compat", "claude-cli", "codex-cli")
VALID_KB_ENGINES = ("agent",)
VALID_AGENT_RUNTIMES = ("auto", "pi", "openai", "claude", "codex")

DEFAULT_STAGE_SPECS: dict[str, dict] = {
    "agent_digest": {"model": None, "backend": None, "thinking": "medium", "timeout": 600.0},
    "critic": {"model": None, "backend": None, "thinking": "medium", "timeout": 180.0},
    "growth": {"model": None, "backend": None, "thinking": "medium", "timeout": 200.0},
    "search_route": {"model": None, "backend": None, "thinking": "off", "timeout": 60.0},
    "search_answer": {"model": None, "backend": None, "thinking": "low", "timeout": 90.0},
}


@dataclass(frozen=True)
class AccessPolicy:
    """Optional folder-level RBAC gate enforced across recall, read, route, and writes."""

    can_read_folder: Callable[[str, str], bool] | None = None
    can_write_folder: Callable[[str, str], bool] | None = None

    def allows_read(self, namespace: str, folder: str) -> bool:
        if self.can_read_folder is None:
            return True
        return bool(self.can_read_folder(namespace, folder.strip("/")))

    def allows_write(self, namespace: str, folder: str) -> bool:
        if self.can_write_folder is None:
            return True
        return bool(self.can_write_folder(namespace, folder.strip("/")))


@dataclass(frozen=True)
class StageLLMConfig:
    backend: str
    model: str
    thinking: str
    timeout: float


@dataclass(frozen=True)
class LLMConfig:
    default_backend: str = "openai-compat"
    default_model: str = "gpt-4o-mini"
    pi_bin: str = ""
    claude_bin: str = ""
    codex_bin: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key_env: str = "OPENAI_API_KEY"
    openai_send_reasoning_effort: bool = False  # opt-in so non-reasoning OpenAI-compat endpoints never 400
    extra_headers: dict[str, str] = field(default_factory=dict)
    stages: dict[str, dict] = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULT_STAGE_SPECS.items()})

    def for_stage(self, stage: str, *, model_override: str | None = None, backend_override: str | None = None) -> StageLLMConfig:
        base = DEFAULT_STAGE_SPECS.get(stage, {"model": None, "backend": None, "thinking": "low", "timeout": 180.0})
        raw = self.stages.get(stage) or {}
        backend = backend_override or raw.get("backend") or self.default_backend
        model = model_override or raw.get("model") or self.default_model
        thinking = str(raw.get("thinking") or base["thinking"])
        timeout = float(raw.get("timeout") or base["timeout"])
        if backend not in VALID_BACKENDS:
            raise Deferred(f"unsupported-llm-backend:{backend}")
        if thinking not in VALID_THINKING:
            raise Deferred(f"unsupported-thinking-level:{thinking}")
        if not isinstance(model, str) or not model.strip():
            raise Deferred("empty-llm-model")
        return StageLLMConfig(backend=backend, model=model.strip(), thinking=thinking, timeout=timeout)


@dataclass(frozen=True)
class SourcesConfig:
    enabled: tuple[str, ...] = ("pi", "codex", "claude", "antigravity")
    pi_sessions: Path = Path.home() / ".pi/agent/sessions"
    codex_sessions: Path = Path.home() / ".codex/sessions"
    claude_sessions: Path = Path.home() / ".claude/projects"
    antigravity_brain: Path = Path.home() / ".gemini/antigravity/brain"
    antigravity_default_cwd: Path | None = None  # infer from transcript/metadata; only fallback if explicitly configured


@dataclass(frozen=True)
class ChannelsConfig:
    kb: bool = True
    tasks: bool = True
    weekly: bool = True
    learning_profile: bool = True
    contacts_owners: bool = True


def default_home_dir() -> Path:
    """Return canonical standalone KB Digest home (`$KB_DIGEST_HOME` or `~/.kb-digest`)."""
    env_home = os.environ.get("KB_DIGEST_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".kb-digest"


def default_kb_config_path(home: Path | None = None) -> Path:
    """Return standalone `kb-config.json` path (`$KB_CONFIG_PATH` or `<home>/kb-config.json`)."""
    env_cfg = os.environ.get("KB_CONFIG_PATH", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser()
    return (home if home is not None else default_home_dir()) / "kb-config.json"


@dataclass(frozen=True)
class DigestConfig:
    version: int = 2
    enabled: bool = True
    activated_at: float = 0.0
    idle_seconds: int = 3600       # 1h quiet trigger
    max_age_seconds: int = 18000   # 5h hard age cap even for continuously active sessions/chats (0 = disabled)
    max_jobs: int = 2
    tick_deadline_seconds: int = 250
    allowed_cwds: tuple[Path, ...] = (Path.home() / "code", Path.home() / ".codex/worktrees")
    exact_cwds: tuple[Path, ...] = (Path.home(),)
    kb_scope: tuple[str, ...] = ("cairn", "personal")
    write_scope: tuple[str, ...] = ()  # empty = dry-run/shadow until explicitly enabled
    create_scope: tuple[str, ...] | None = None  # None = inherits write_scope; [] = update-only
    update_kb_index: bool = True
    kb_engine: str = "agent"
    agent_runtime: str = "auto"
    require_human_new_evidence: bool = False
    installed_agents: tuple[str, ...] = ()
    kb_config_path: Path = field(default_factory=default_kb_config_path)
    user_display_name: str = ""
    llm: LLMConfig = field(default_factory=LLMConfig)
    sources: SourcesConfig = field(default_factory=SourcesConfig)
    channels: ChannelsConfig = field(default_factory=ChannelsConfig)

    @property
    def effective_create_scope(self) -> tuple[str, ...]:
        return self.write_scope if self.create_scope is None else self.create_scope

    def allows_cwd(self, cwd: Path) -> bool:
        try:
            resolved = cwd.expanduser().resolve()
        except OSError:
            return False
        if not resolved.is_dir():
            return False
        if any(resolved == ex.expanduser().resolve() for ex in self.exact_cwds):
            return True
        return any(resolved.is_relative_to(root.expanduser().resolve()) for root in self.allowed_cwds)

    def to_dict(self, *, redact_headers: bool = False) -> dict:
        hdrs = {k: "[redacted]" for k in self.llm.extra_headers} if redact_headers else dict(self.llm.extra_headers)
        return {
            "version": self.version,
            "enabled": self.enabled,
            "activated_at": self.activated_at,
            "idle_seconds": self.idle_seconds,
            "max_age_seconds": self.max_age_seconds,
            "max_jobs": self.max_jobs,
            "tick_deadline_seconds": self.tick_deadline_seconds,
            "allowed_cwds": [str(p) for p in self.allowed_cwds],
            "exact_cwds": [str(p) for p in self.exact_cwds],
            "kb_scope": list(self.kb_scope),
            "write_scope": list(self.write_scope),
            "create_scope": None if self.create_scope is None else list(self.create_scope),
            "update_kb_index": self.update_kb_index,
            "kb_engine": self.kb_engine,
            "agent_runtime": self.agent_runtime,
            "require_human_new_evidence": self.require_human_new_evidence,
            "installed_agents": list(self.installed_agents),
            "kb_config_path": str(self.kb_config_path),
            "user_display_name": self.user_display_name,
            "llm": {
                "default_backend": self.llm.default_backend,
                "default_model": self.llm.default_model,
                "pi_bin": self.llm.pi_bin,
                "claude_bin": self.llm.claude_bin,
                "codex_bin": self.llm.codex_bin,
                "openai_base_url": self.llm.openai_base_url,
                "openai_api_key_env": self.llm.openai_api_key_env,
                "openai_send_reasoning_effort": self.llm.openai_send_reasoning_effort,
                "extra_headers": hdrs,
                "stages": self.llm.stages,
            },
            "sources": {
                "enabled": list(self.sources.enabled),
                "pi_sessions": str(self.sources.pi_sessions),
                "codex_sessions": str(self.sources.codex_sessions),
                "claude_sessions": str(self.sources.claude_sessions),
                "antigravity_brain": str(self.sources.antigravity_brain),
                "antigravity_default_cwd": str(self.sources.antigravity_default_cwd) if self.sources.antigravity_default_cwd else None,
            },
            "channels": {
                "kb": self.channels.kb,
                "tasks": self.channels.tasks,
                "weekly": self.channels.weekly,
                "learning_profile": self.channels.learning_profile,
                "contacts_owners": self.channels.contacts_owners,
            },
        }


def _is_exec_file(cand: str | Path | None) -> bool:
    if not cand:
        return False
    if os.name == "nt":
        return os.path.isfile(cand)
    return os.path.isfile(cand) and os.access(cand, os.X_OK)


def _resolve_cli_bin(name: str, configured: str = "") -> str:
    if configured:
        cand_cfg = Path(configured).expanduser()
        if _is_exec_file(cand_cfg):
            return str(cand_cfg)
    candidates: list[str | None] = [shutil.which(name)]
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            npm_dir = Path(appdata) / "npm"
            candidates.extend([str(npm_dir / f"{name}.cmd"), str(npm_dir / f"{name}.exe")])
        local_bin = Path.home() / ".local" / "bin"
        candidates.extend([str(local_bin / f"{name}.exe"), str(local_bin / f"{name}.cmd")])
    else:
        candidates.extend([
            str(Path.home() / ".local/bin" / name),
            f"/opt/homebrew/bin/{name}",
            f"/usr/local/bin/{name}",
        ])
        nvm_dir = Path.home() / ".nvm/versions/node"
        if nvm_dir.is_dir():
            versions = sorted(nvm_dir.iterdir(), key=lambda p: _semver_key(p.name), reverse=True)
            for v in versions:
                candidates.append(str(v / "bin" / name))
    for cand in candidates:
        if _is_exec_file(cand):
            return str(cand)
    return configured or name


def resolve_pi_bin(configured: str = "") -> str:
    return _resolve_cli_bin("pi", configured)


def resolve_claude_bin(configured: str = "") -> str:
    return _resolve_cli_bin("claude", configured)


def resolve_codex_bin(configured: str = "") -> str:
    return _resolve_cli_bin("codex", configured)


def _semver_key(name: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", name)]
    return tuple(nums) if nums else (0,)


def ensure_node_in_path() -> dict[str, str]:
    """Return process env with `node` & CLI bins ensured without overriding an already-working `node` on PATH."""
    env = dict(os.environ)
    cur = env.get("PATH", "")
    cur_parts = cur.split(os.pathsep) if cur else []
    extra: list[str] = []
    if os.name == "nt":
        appdata = env.get("APPDATA", "")
        localapp = env.get("LOCALAPPDATA", "")
        if appdata:
            extra.append(str(Path(appdata) / "npm"))
        extra.append(r"C:\Program Files\nodejs")
        if localapp:
            extra.append(str(Path(localapp) / "Programs" / "nodejs"))
        extra.append(str(Path.home() / ".local" / "bin"))
    else:
        extra = [str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
        if not shutil.which("node", path=cur):
            nvm_dir = Path.home() / ".nvm/versions/node"
            if nvm_dir.is_dir():
                versions = sorted(nvm_dir.iterdir(), key=lambda p: _semver_key(p.name), reverse=True)
                for v in versions:
                    b = v / "bin"
                    if (b / "node").is_file():
                        extra.insert(0, str(b))
                        break

    append_parts = [p for p in extra if p not in cur_parts]
    if append_parts:
        env["PATH"] = os.pathsep.join([*cur_parts, *append_parts]) if cur_parts else os.pathsep.join(append_parts)
    return env


def _is_fs_root(path: Path) -> bool:
    return path == Path(path.anchor) or path.parent == path


def validate_safe_paths(state_dir: Path, cfg: DigestConfig, kb_roots: dict[str, Path] | None = None) -> None:
    """Prevent dangerous configs like `/` or `C:\\` in allowed_cwds or state_dir overlapping vault/projects/sessions."""
    s_res = state_dir.expanduser().resolve()
    home_res = Path.home().resolve()
    for root in cfg.allowed_cwds:
        r_res = root.expanduser().resolve()
        if _is_fs_root(r_res) or r_res == home_res:
            raise Deferred("allowed-cwd-too-broad")
        if s_res.is_relative_to(r_res) or r_res.is_relative_to(s_res):
            raise Deferred("state-dir-overlaps-allowed-cwd")
    for ex in cfg.exact_cwds:
        if _is_fs_root(ex.expanduser().resolve()):
            raise Deferred("exact-cwd-too-broad")
    for p in (cfg.sources.pi_sessions, cfg.sources.codex_sessions, cfg.sources.claude_sessions, cfg.sources.antigravity_brain):
        p_res = p.expanduser().resolve()
        if s_res.is_relative_to(p_res) or p_res.is_relative_to(s_res):
            raise Deferred("state-dir-overlaps-sessions")
    for p in (kb_roots or {}).values():
        p_res = p.expanduser().resolve()
        if s_res.is_relative_to(p_res) or p_res.is_relative_to(s_res):
            raise Deferred("state-dir-overlaps-kb")


def load_config(path: Path) -> DigestConfig:
    if not path.is_file():
        raise Deferred(f"missing-config:{path}")
    raw = json.loads(path.read_bytes())
    if not isinstance(raw, dict):
        raise Deferred("invalid-config-json")

    llm_raw = raw.get("llm") or {}
    default_model = llm_raw.get("default_model") or raw.get("model") or "gpt-4o-mini"
    default_backend = llm_raw.get("default_backend") or "openai-compat"
    stages = {k: dict(v) for k, v in DEFAULT_STAGE_SPECS.items()}
    for st, ov in (llm_raw.get("stages") or {}).items():
        if st in stages and isinstance(ov, dict):
            merged = dict(stages[st])
            merged.update(ov)
            stages[st] = merged
    llm = LLMConfig(
        default_backend=default_backend,
        default_model=default_model,
        pi_bin=str(llm_raw.get("pi_bin") or raw.get("pi_bin") or ""),
        claude_bin=str(llm_raw.get("claude_bin") or ""),
        codex_bin=str(llm_raw.get("codex_bin") or ""),
        openai_base_url=str(llm_raw.get("openai_base_url") or "https://api.openai.com/v1"),
        openai_api_key_env=str(llm_raw.get("openai_api_key_env") or "OPENAI_API_KEY"),
        openai_send_reasoning_effort=bool(llm_raw.get("openai_send_reasoning_effort", False)),
        extra_headers=dict(llm_raw.get("extra_headers") or {}),
        stages=stages,
    )

    src_raw = raw.get("sources") or {}
    ag_cwd = src_raw.get("antigravity_default_cwd")
    sources = SourcesConfig(
        enabled=tuple(src_raw.get("enabled") or ("pi", "codex", "claude", "antigravity")),
        pi_sessions=Path(src_raw.get("pi_sessions") or raw.get("pi_sessions") or (Path.home() / ".pi/agent/sessions")).expanduser(),
        codex_sessions=Path(src_raw.get("codex_sessions") or raw.get("codex_sessions") or (Path.home() / ".codex/sessions")).expanduser(),
        claude_sessions=Path(src_raw.get("claude_sessions") or (Path.home() / ".claude/projects")).expanduser(),
        antigravity_brain=Path(src_raw.get("antigravity_brain") or (Path.home() / ".gemini/antigravity/brain")).expanduser(),
        antigravity_default_cwd=Path(ag_cwd).expanduser() if ag_cwd else None,
    )

    ch_raw = raw.get("channels") or {}
    channels = ChannelsConfig(
        kb=bool(ch_raw.get("kb", True)),
        tasks=bool(ch_raw.get("tasks", True)),
        weekly=bool(ch_raw.get("weekly", True)),
        learning_profile=bool(ch_raw.get("learning_profile", True)),
        contacts_owners=bool(ch_raw.get("contacts_owners", True)),
    )

    raw_cs = raw.get("create_scope")
    idle_s = int(raw.get("idle_seconds", 3600))
    raw_max_age = raw.get("max_age_seconds", 18000)
    max_age_s = int(raw_max_age) if raw_max_age is not None else 0
    raw_kb_engine = str(raw.get("kb_engine") or "").strip()
    if not raw_kb_engine or raw_kb_engine == "workflow":
        kb_engine = "agent"
    elif raw_kb_engine in VALID_KB_ENGINES:
        kb_engine = raw_kb_engine
    else:
        raise Deferred(f"unsupported-kb-engine:{raw_kb_engine}")
    agent_runtime = str(raw.get("agent_runtime") or "auto").strip()
    if agent_runtime == "json-loop":
        agent_runtime = "auto"
    if agent_runtime not in VALID_AGENT_RUNTIMES:
        raise Deferred(f"unsupported-agent-runtime:{agent_runtime}")
    return DigestConfig(
        version=int(raw.get("version", 2)),
        enabled=bool(raw.get("enabled", True)),
        activated_at=float(raw.get("activated_at", 0.0)),
        idle_seconds=idle_s,
        max_age_seconds=max_age_s,
        max_jobs=max(1, min(8, int(raw.get("max_jobs", 2)))),
        tick_deadline_seconds=max(60, int(raw.get("tick_deadline_seconds", 250))),
        allowed_cwds=tuple(Path(p).expanduser() for p in (raw.get("allowed_cwds") or [])),
        exact_cwds=tuple(Path(p).expanduser() for p in (raw.get("exact_cwds") or [])),
        kb_scope=tuple(raw.get("kb_scope") or ("cairn", "personal")),
        write_scope=tuple(raw.get("write_scope") or ()),
        create_scope=None if raw_cs is None else tuple(raw_cs),
        update_kb_index=bool(raw.get("update_kb_index", True)),
        kb_engine=kb_engine,
        agent_runtime=agent_runtime,
        require_human_new_evidence=bool(raw.get("require_human_new_evidence", False)),
        installed_agents=tuple(str(x) for x in (raw.get("installed_agents") or ()) if str(x).strip()),
        kb_config_path=Path(raw.get("kb_config_path") or default_kb_config_path(path.parent)).expanduser(),
        user_display_name=str(raw.get("user_display_name") or ""),
        llm=llm,
        sources=sources,
        channels=channels,
    )


def save_config(path: Path, cfg: DigestConfig) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2) + "\n", mode=0o600)


def resolve_kb_roots(kb_config_path: Path, scope: tuple[str, ...]) -> dict[str, Path]:
    """Resolve `cairn` / `personal` absolute paths from standalone `kb-config.json` without hardcoding."""
    if not kb_config_path.is_file():
        raise Deferred(f"missing-kb-config:{kb_config_path}")
    cfg = json.loads(kb_config_path.read_bytes())
    raw_vault = cfg.get("vault_path") or cfg.get("vault")
    if not isinstance(raw_vault, str) or not raw_vault.strip():
        raise Deferred("invalid-kb-config-missing-vault-path")
    vault = Path(raw_vault).expanduser().resolve()
    namespaces = cfg.get("namespaces") or {}
    roots: dict[str, Path] = {}
    for ns in scope:
        entry = namespaces.get(ns)
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        p = (vault / entry["path"]).resolve()
        if p.is_dir():
            roots[ns] = p
    if not roots:
        raise Deferred("no-authorized-kb-roots")
    return roots
