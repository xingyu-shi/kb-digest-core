"""Multi-agent KB skill installer & standalone `kb-config.json` helpers (macOS, Linux, Windows).

Installs the bundled 2 core KB skills (`kb`, `kb-digest`) into ONLY the agent
directories the user explicitly chooses (`claude`, `codex`, `pi`, `antigravity`,
or a custom path). Safely prunes managed copies/links of retired skills
(`kb-setup`, `kb-sync`, `kb-tidy`) and never modifies agent auth/settings/sandbox files.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .common import Deferred, atomic_write_text
from .config import _is_exec_file, _resolve_cli_bin

KB_SKILL_NAMES: tuple[str, ...] = ("kb", "kb-digest")
RETIRED_KB_SKILL_NAMES: tuple[str, ...] = ("kb-setup", "kb-sync", "kb-tidy")
MANAGED_MARKER = ".kb-digest-managed.json"
DEFAULT_KB_THRESHOLDS: dict[str, int] = {
    "description_max_len": 80,
    "oversized_words": 800,
    "stale_days_default": 90,
    "stale_days_weekly": 14,
    "stale_days_profile": 180,
    "stale_unverified_days": 90,
    "external_contact_stale_days": 180,
    "dir_max_articles": 10,
    "dir_max_depth": 3,
}
DEFAULT_WEEKLY_SUBSECTIONS: list[str] = [
    "key decisions",
    "blockers",
    "kb output",
    "done",
    "next",
    "highlights",
    "notes",
    "summary",
    "issues",
]


@dataclass(frozen=True)
class AgentTargetSpec:
    name: str
    label: str
    source_name: str
    skills_rel: str
    instruction_rel: str | None
    sessions_rel: str
    cli_name: str | None = None

    @property
    def skills_dir(self) -> Path:
        return Path.home() / self.skills_rel

    @property
    def instruction_file(self) -> Path | None:
        return (Path.home() / self.instruction_rel) if self.instruction_rel else None

    @property
    def sessions_dir(self) -> Path:
        return Path.home() / self.sessions_rel


BUILTIN_AGENTS: dict[str, AgentTargetSpec] = {
    "claude": AgentTargetSpec(
        name="claude",
        label="Claude Code",
        source_name="claude",
        skills_rel=".claude/skills",
        instruction_rel=".claude/CLAUDE.md",
        sessions_rel=".claude/projects",
        cli_name="claude",
    ),
    "codex": AgentTargetSpec(
        name="codex",
        label="OpenAI Codex",
        source_name="codex",
        skills_rel=".codex/skills",
        instruction_rel=".codex/AGENTS.md",
        sessions_rel=".codex/sessions",
        cli_name="codex",
    ),
    "pi": AgentTargetSpec(
        name="pi",
        label="Pi Agent",
        source_name="pi",
        skills_rel=".pi/agent/skills",
        instruction_rel=".pi/agent/AGENTS.md",
        sessions_rel=".pi/agent/sessions",
        cli_name="pi",
    ),
    "antigravity": AgentTargetSpec(
        name="antigravity",
        label="Antigravity / Shared (~/.agents/skills)",
        source_name="antigravity",
        skills_rel=".agents/skills",
        instruction_rel=None,
        sessions_rel=".gemini/antigravity/brain",
        cli_name=None,
    ),
}


def stable_install_root(root: Path | None = None) -> Path:
    """Return a symlink-preserving install root, mapping Homebrew Cellar paths to stable `opt/<formula>` links."""
    raw = root if root is not None else Path(__file__).resolve().parents[1]
    p = Path(os.path.abspath(os.path.expanduser(str(raw))))
    if os.name != "nt":
        m = re.match(r"^(.*)/Cellar/([^/]+)/[^/]+(/.*)?$", str(p))
        if m is not None:
            prefix = Path(m.group(1))
            formula = m.group(2)
            tail = (m.group(3) or "").lstrip("/")
            cand = (prefix / "opt" / formula / tail) if tail else (prefix / "opt" / formula)
            try:
                if cand.exists() and cand.resolve() == p.resolve():
                    return cand
            except OSError:
                pass
    return p


def _detect_homebrew_cli_bin(install_root: Path) -> Path | None:
    """Return `<prefix>/bin/kb-digest` when running from a Homebrew `opt/` or `Cellar/` install root."""
    if os.name == "nt":
        return None
    s = str(install_root)
    m = re.match(r"^(.*)/opt/([^/]+)(/.*)?$", s) or re.match(r"^(.*)/Cellar/([^/]+)/[^/]+(/.*)?$", s)
    if m is None:
        return None
    cand = Path(m.group(1)) / "bin" / "kb-digest"
    try:
        if cand.exists() or cand.is_symlink():
            return cand
    except OSError:
        return None
    return None


def find_bundled_skills_dir() -> Path | None:
    """Locate the bundled `skills/` directory shipped alongside `kb_digest_core/`."""
    env_dir = os.environ.get("KB_DIGEST_SKILLS_DIR", "").strip()
    candidates: list[Path] = []
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    candidates.append(stable_install_root() / "skills")
    for cand in candidates:
        try:
            if (cand / "kb" / "SKILL.md").is_file():
                return stable_install_root(cand)
        except OSError:
            continue
    return None


def _count_session_files(sessions_dir: Path, pattern: str = "*.jsonl", *, cap: int = 500) -> int:
    if not sessions_dir.is_dir():
        return 0
    count = 0
    try:
        for fp in sessions_dir.rglob(pattern):
            if fp.is_file() and not fp.is_symlink():
                count += 1
                if count >= cap:
                    break
    except OSError:
        return count
    return count


def detect_local_agents() -> dict[str, dict[str, Any]]:
    """Read-only probe of installed local agents & session dirs (never reads auth/secret files)."""
    out: dict[str, dict[str, Any]] = {}
    for name, spec in BUILTIN_AGENTS.items():
        sdir = spec.skills_dir
        sess = spec.sessions_dir
        cli_path = _resolve_cli_bin(spec.cli_name) if spec.cli_name else ""
        cli_found = bool(spec.cli_name and _is_exec_file(cli_path))
        sess_count = _count_session_files(sess) if sess.is_dir() else 0
        present = bool(sdir.parent.is_dir() or sess.is_dir() or cli_found)
        out[name] = {
            "name": name,
            "label": spec.label,
            "present": present,
            "cli_available": cli_found,
            "cli_path": cli_path if cli_found else "",
            "skills_dir": str(sdir),
            "skills_dir_exists": sdir.is_dir(),
            "instruction_file": str(spec.instruction_file) if spec.instruction_file else None,
            "sessions_dir": str(sess),
            "sessions_dir_exists": sess.is_dir(),
            "session_files": sess_count,
        }
    return out


def _is_junction_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    if os.name == "nt":
        is_j = getattr(path, "is_junction", None)
        if callable(is_j):
            try:
                return bool(is_j())
            except OSError:
                return False
    return False


def _read_managed_marker(path: Path) -> dict[str, Any] | None:
    marker = path / MANAGED_MARKER
    if not marker.is_file() or marker.is_symlink():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("managed_by") == "kb-digest-core":
            return data
    except (OSError, ValueError):
        return None
    return None


def _is_inside_root(target: Path, root: Path) -> bool:
    try:
        return target.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _remove_link_or_dir(dst: Path, *, is_link: bool) -> None:
    if is_link:
        if os.name == "nt" and dst.is_dir() and not dst.is_symlink():
            os.rmdir(dst)
        else:
            dst.unlink()
    else:
        shutil.rmtree(dst)


def _create_dir_link(src: Path, dst: Path) -> str:
    """Create a symlink (or NTFS junction on Windows when symlinks require elevation). Returns method name."""
    try:
        os.symlink(str(src), str(dst), target_is_directory=True)
        return "symlink"
    except OSError:
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0 and dst.exists():
                return "junction"
        raise


def _copy_managed_skill(src: Path, dst: Path, skill: str) -> None:
    def _ignore(_dirpath: str, names: list[str]) -> set[str]:
        return {n for n in names if n in ("__pycache__", ".DS_Store") or n.endswith(".pyc")}

    shutil.copytree(src, dst, ignore=_ignore)
    marker = {
        "managed_by": "kb-digest-core",
        "skill": skill,
        "source": str(src.resolve()),
    }
    atomic_write_text(dst / MANAGED_MARKER, json.dumps(marker, ensure_ascii=False, indent=2) + "\n", mode=0o644)


def _resolve_target_dir(agent_name: str, target_skills_dir: Path | None) -> Path:
    if target_skills_dir is not None:
        return target_skills_dir.expanduser()
    spec = BUILTIN_AGENTS.get(agent_name)
    if spec is None:
        raise Deferred(f"unknown-agent-target:{agent_name}")
    return spec.skills_dir


def inspect_agent_skills(
    agent_name: str,
    *,
    skills_src: Path | None = None,
    target_skills_dir: Path | None = None,
) -> dict[str, Any]:
    src_root = (skills_src or find_bundled_skills_dir())
    dst_root = _resolve_target_dir(agent_name, target_skills_dir)
    rows: list[dict[str, str]] = []
    for skill in KB_SKILL_NAMES:
        dst = dst_root / skill
        if _is_junction_or_symlink(dst):
            if not dst.exists():
                rows.append({"skill": skill, "status": "broken_link", "path": str(dst)})
            elif src_root is not None and _is_inside_root(dst, src_root):
                rows.append({"skill": skill, "status": "installed_symlink", "path": str(dst)})
            else:
                rows.append({"skill": skill, "status": "conflict", "path": str(dst)})
        elif dst.exists():
            if _read_managed_marker(dst) is not None:
                rows.append({"skill": skill, "status": "installed_copy", "path": str(dst)})
            else:
                rows.append({"skill": skill, "status": "conflict", "path": str(dst)})
        else:
            rows.append({"skill": skill, "status": "missing", "path": str(dst)})
    installed = sum(1 for r in rows if r["status"].startswith("installed_"))
    return {
        "agent": agent_name,
        "target_dir": str(dst_root),
        "installed_count": installed,
        "total_skills": len(KB_SKILL_NAMES),
        "skills": rows,
    }


def _prune_retired_skills(dst_root: Path, src_root: Path | None) -> list[dict[str, str]]:
    """Safely remove ONLY managed copies/symlinks of retired skills (`kb-setup`, `kb-sync`, `kb-tidy`)."""
    pruned: list[dict[str, str]] = []
    for skill in RETIRED_KB_SKILL_NAMES:
        dst = dst_root / skill
        is_link = _is_junction_or_symlink(dst)
        if not is_link and not dst.exists():
            continue
        if is_link:
            if not dst.exists() or (src_root is not None and _is_inside_root(dst, src_root)):
                _remove_link_or_dir(dst, is_link=True)
                pruned.append({"skill": skill, "status": "removed", "path": str(dst)})
            else:
                pruned.append({"skill": skill, "status": "skipped_unmanaged", "path": str(dst)})
            continue
        if dst.is_dir() and _read_managed_marker(dst) is not None:
            shutil.rmtree(dst)
            pruned.append({"skill": skill, "status": "removed", "path": str(dst)})
        else:
            pruned.append({"skill": skill, "status": "skipped_unmanaged", "path": str(dst)})
    return pruned


def install_agent_skills(
    agent_name: str,
    *,
    skills_src: Path | None = None,
    target_skills_dir: Path | None = None,
    mode: str = "auto",
    force: bool = False,
) -> dict[str, Any]:
    """Install the bundled core KB skills (`kb`, `kb-digest`) into one agent directory (`auto` | `symlink` | `copy`)."""
    if mode not in ("auto", "symlink", "copy"):
        raise Deferred(f"unsupported-install-mode:{mode}")
    src_root = (skills_src or find_bundled_skills_dir())
    if src_root is None or not src_root.is_dir():
        raise Deferred("missing-bundled-skills-dir")
    src_root = stable_install_root(src_root)
    dst_root = _resolve_target_dir(agent_name, target_skills_dir)
    dst_root.mkdir(parents=True, exist_ok=True)

    results: list[dict[str, str]] = []
    used_method = mode
    for skill in KB_SKILL_NAMES:
        src = src_root / skill
        dst = dst_root / skill
        if not src.is_dir():
            results.append({"skill": skill, "status": "missing_source", "path": str(src), "detail": "source skill missing"})
            continue

        is_link = _is_junction_or_symlink(dst)
        exists = is_link or dst.exists()
        if exists:
            if is_link and dst.exists() and _is_inside_root(dst, src_root) and mode in ("auto", "symlink"):
                results.append({"skill": skill, "status": "up_to_date", "path": str(dst), "detail": "symlink"})
                used_method = "symlink"
                continue
            marker = _read_managed_marker(dst) if (not is_link and dst.is_dir()) else None
            if marker is not None:
                shutil.rmtree(dst)
            elif is_link and _is_inside_root(dst, src_root):
                _remove_link_or_dir(dst, is_link=True)
            elif not force:
                results.append({"skill": skill, "status": "conflict", "path": str(dst), "detail": "existing unmanaged entry (pass --force to replace)"})
                continue
            else:
                _remove_link_or_dir(dst, is_link=is_link)

        if mode == "copy":
            _copy_managed_skill(src, dst, skill)
            used_method = "copy"
            results.append({"skill": skill, "status": "installed", "path": str(dst), "detail": "copy"})
        elif mode == "symlink":
            m = _create_dir_link(src, dst)
            used_method = m
            results.append({"skill": skill, "status": "installed", "path": str(dst), "detail": m})
        else:
            try:
                m = _create_dir_link(src, dst)
                used_method = m
                results.append({"skill": skill, "status": "installed", "path": str(dst), "detail": m})
            except OSError:
                _copy_managed_skill(src, dst, skill)
                used_method = "copy"
                results.append({"skill": skill, "status": "installed", "path": str(dst), "detail": "copy-fallback"})

    pruned = _prune_retired_skills(dst_root, src_root)
    return {
        "agent": agent_name,
        "target_dir": str(dst_root),
        "method": used_method,
        "skills": results,
        "pruned_retired": pruned,
    }


def remove_agent_skills(
    agent_name: str,
    *,
    skills_src: Path | None = None,
    target_skills_dir: Path | None = None,
) -> dict[str, Any]:
    """Remove ONLY kb-digest-core managed symlinks/junctions or managed copies (including retired skills)."""
    src_root = (skills_src or find_bundled_skills_dir())
    dst_root = _resolve_target_dir(agent_name, target_skills_dir)
    results: list[dict[str, str]] = []
    for skill in (*KB_SKILL_NAMES, *RETIRED_KB_SKILL_NAMES):
        dst = dst_root / skill
        is_link = _is_junction_or_symlink(dst)
        if not is_link and not dst.exists():
            if skill in KB_SKILL_NAMES:
                results.append({"skill": skill, "status": "absent", "path": str(dst)})
            continue
        if is_link:
            if src_root is not None and (not dst.exists() or _is_inside_root(dst, src_root)):
                _remove_link_or_dir(dst, is_link=True)
                results.append({"skill": skill, "status": "removed", "path": str(dst)})
            else:
                results.append({"skill": skill, "status": "skipped_unmanaged", "path": str(dst)})
            continue
        if dst.is_dir() and _read_managed_marker(dst) is not None:
            shutil.rmtree(dst)
            results.append({"skill": skill, "status": "removed", "path": str(dst)})
        else:
            results.append({"skill": skill, "status": "skipped_unmanaged", "path": str(dst)})
    return {"agent": agent_name, "target_dir": str(dst_root), "skills": results}


def _normalize_target_path(raw: str) -> str:
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return os.path.normpath(os.path.expanduser(raw))


DEFAULT_STARTER_TOPIC_DIRS: dict[str, tuple[str, ...]] = {
    "cairn": ("projects", "patterns", "tooling"),
    "personal": ("private", "security"),
}
_LAYOUT_RESERVED_DIRS = frozenset({"weekly", "tasks", "raw", "contacts", "profile", "learning", ".work", ".obsidian", ".git", "__pycache__"})
_LAYOUT_INDEX_FILES = frozenset({"index.md", "log.md", "readme.md", "capability.md"})


def _validate_kb_root_path(root: Path, *, home_dir: Path | None = None) -> Path:
    resolved = root.expanduser().resolve()
    home_res = Path.home().resolve()
    if resolved == Path(resolved.anchor) or resolved == home_res:
        raise Deferred(f"unsafe-kb-dir:{resolved}")
    if home_dir is not None:
        hd = home_dir.expanduser().resolve()
        if resolved == hd or resolved.is_relative_to(hd):
            raise Deferred(f"unsafe-kb-dir:{resolved}")
    return resolved


def _namespace_has_topics_or_articles(ns_dir: Path) -> bool:
    """Return True if `ns_dir` already has any user topic folder or non-index Markdown article."""
    try:
        for child in ns_dir.iterdir():
            name = child.name
            if name.startswith("."):
                continue
            if child.is_dir():
                if name.casefold() not in _LAYOUT_RESERVED_DIRS:
                    return True
            elif child.is_file() and name.casefold().endswith(".md"):
                if name.casefold() not in _LAYOUT_INDEX_FILES:
                    return True
    except OSError:
        return True
    return False


def ensure_kb_layout(
    kb_root: Path,
    kb_cfg: dict[str, Any] | None = None,
    *,
    home_dir: Path | None = None,
) -> dict[str, list[str]]:
    """Idempotently create a plain Markdown KB directory plus namespace `index.md` / `log.md` and starter topic dirs."""
    root = _validate_kb_root_path(kb_root, home_dir=home_dir)
    created_dirs: list[str] = []
    created_files: list[str] = []
    if not root.exists():
        root.mkdir(parents=True, exist_ok=True)
        created_dirs.append(str(root))
    elif not root.is_dir():
        raise Deferred(f"kb-dir-not-a-directory:{root}")

    raw_ns = (kb_cfg or {}).get("namespaces") if isinstance(kb_cfg, dict) else None
    namespaces = (
        raw_ns
        if isinstance(raw_ns, dict) and raw_ns
        else {
            "cairn": {"label": "Cairn", "path": "cairn"},
            "personal": {"label": "Personal", "path": "personal"},
        }
    )
    for ns_name, ns_meta in namespaces.items():
        if not isinstance(ns_meta, dict) or not ns_meta.get("path"):
            continue
        ns_dir = (root / str(ns_meta["path"])).resolve()
        if not ns_dir.is_relative_to(root):
            raise Deferred(f"unsafe-namespace-path:{ns_dir}")
        if home_dir is not None:
            hd = home_dir.expanduser().resolve()
            if ns_dir == hd or ns_dir.is_relative_to(hd) or hd.is_relative_to(ns_dir):
                raise Deferred(f"unsafe-namespace-path:{ns_dir}")
        if not ns_dir.exists():
            ns_dir.mkdir(parents=True, exist_ok=True)
            created_dirs.append(str(ns_dir))
        elif not ns_dir.is_dir():
            raise Deferred(f"namespace-path-not-a-directory:{ns_dir}")
        label = str(ns_meta.get("label") or ns_name.title())
        for fname, content in (("index.md", f"# {label} Index\n"), ("log.md", f"# {label} Log\n")):
            fp = ns_dir / fname
            if not fp.exists() and not fp.is_symlink():
                atomic_write_text(fp, content, mode=0o644)
                created_files.append(str(fp))
        starter_dirs = DEFAULT_STARTER_TOPIC_DIRS.get(str(ns_name))
        if starter_dirs and not _namespace_has_topics_or_articles(ns_dir):
            for sub in starter_dirs:
                sub_dir = ns_dir / sub
                if not sub_dir.exists() and not sub_dir.is_symlink():
                    sub_dir.mkdir(parents=True, exist_ok=True)
                    created_dirs.append(str(sub_dir))
    return {"created_dirs": created_dirs, "created_files": created_files}


def build_default_kb_config(
    vault_path: Path,
    *,
    capability_targets: list[dict[str, Any]] | None = None,
    git_remote: str | None = None,
    create_if_missing: bool = False,
) -> dict[str, Any]:
    """Build a standalone v2 `kb-config.json` (optionally creating the plain Markdown KB dir if missing)."""
    resolved = vault_path.expanduser().resolve()
    if create_if_missing and not resolved.exists():
        _validate_kb_root_path(resolved)
        resolved.mkdir(parents=True, exist_ok=True)
    if not resolved.is_dir():
        raise Deferred(f"vault-dir-not-found:{resolved}")
    return {
        "version": 2,
        "vault_path": str(resolved),
        "capability_targets": list(capability_targets or []),
        "namespaces": {
            "cairn": {
                "label": "Cairn",
                "path": "cairn",
                "description": "Shareable team knowledge: design, gotchas, in-progress, decisions",
                "required_fields": ["title", "description", "tags", "sources", "updated"],
                "skip_dirs": [],
                "shareable": True,
                "git_remote": git_remote,
            },
            "personal": {
                "label": "Personal",
                "path": "personal",
                "description": "Personal management: weekly, learning, profile, decisions",
                "required_fields": ["title", "updated"],
                "skip_dirs": ["raw", "tasks"],
                "shareable": False,
            },
        },
        "thresholds": dict(DEFAULT_KB_THRESHOLDS),
        "tier0_max_words": 1000,
        "weekly_subsections": list(DEFAULT_WEEKLY_SUBSECTIONS),
    }


def migrate_kb_config_v1_to_v2(kb_config_path: Path) -> dict[str, Any]:
    """Automatically and idempotently migrate a v1 `kb-config.json` (`common`/`kb`) to v2 (`cairn`)."""
    cfg_path = kb_config_path.expanduser()
    if not cfg_path.is_file():
        return {"migrated": False, "reason": "missing", "changes": []}
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"migrated": False, "blocked": True, "reason": f"invalid-kb-config:{exc}", "changes": []}
    if not isinstance(cfg, dict):
        return {"migrated": False, "blocked": True, "reason": "invalid-kb-config:not-an-object", "changes": []}

    raw_version = cfg.get("version", 1)
    version = int(raw_version) if isinstance(raw_version, int) and not isinstance(raw_version, bool) else 1
    namespaces = cfg.get("namespaces") if isinstance(cfg.get("namespaces"), dict) else {}
    has_common = "common" in namespaces
    has_cairn = "cairn" in namespaces
    if has_common and has_cairn:
        return {
            "migrated": False,
            "blocked": True,
            "reason": "both 'common' and 'cairn' namespaces exist in kb-config.json; consolidate manually before setup",
            "changes": [],
        }

    changes: list[str] = []
    shareable_key = "cairn" if has_cairn else ("common" if has_common else None)
    shareable_ns = dict(namespaces.get(shareable_key) or {}) if shareable_key else {}
    personal_ns = dict(namespaces.get("personal") or {}) if "personal" in namespaces else None
    cur_path = shareable_ns.get("path") if shareable_key else None
    vault_raw = str(cfg.get("vault_path") or cfg.get("vault") or "")
    vault_abs = Path(vault_raw).expanduser() if vault_raw else None

    renamed_dir: str | None = None
    should_rename_dir = False
    if shareable_key and isinstance(cur_path, str) and cur_path and cur_path != "cairn" and vault_abs is not None:
        if cur_path == "kb" or has_common:
            old_dir = vault_abs / cur_path
            new_dir = vault_abs / "cairn"
            if old_dir.is_dir() and new_dir.exists():
                return {
                    "migrated": False,
                    "blocked": True,
                    "reason": f"both '{old_dir}' and '{new_dir}' exist on disk; consolidate manually before setup",
                    "changes": [],
                }
            if old_dir.is_dir():
                should_rename_dir = True

    if has_common and not has_cairn:
        changes.append("rename namespace common -> cairn")
    if shareable_key and cur_path == "kb":
        changes.append("rename shareable path kb -> cairn")
    if shareable_key and "shareable" not in shareable_ns:
        changes.append(f"set namespaces.{shareable_key}.shareable=true")
    if shareable_key and "git_remote" not in shareable_ns:
        changes.append(f"set namespaces.{shareable_key}.git_remote=null")
    if personal_ns is not None:
        if "shareable" not in personal_ns:
            changes.append("set namespaces.personal.shareable=false")
        skip_raw = personal_ns.get("skip_dirs")
        skip_list = list(skip_raw) if isinstance(skip_raw, list) else ([str(skip_raw)] if skip_raw else [])
        for req_skip in ("raw", "tasks"):
            if req_skip not in skip_list:
                changes.append(f"add '{req_skip}' to namespaces.personal.skip_dirs")
    thresholds = dict(cfg.get("thresholds") or {}) if isinstance(cfg.get("thresholds"), dict) else {}
    for tk in DEFAULT_KB_THRESHOLDS:
        if tk not in thresholds:
            changes.append(f"add thresholds.{tk}")
    if "tier0_max_words" not in cfg:
        changes.append("add tier0_max_words=1000")
    if "weekly_subsections" not in cfg:
        changes.append("add weekly_subsections")
    if version < 2:
        changes.append(f"bump version {version} -> 2")

    if not changes and not should_rename_dir:
        return {"migrated": False, "already_current": True, "version": version, "changes": []}

    backup_path = cfg_path.with_name(cfg_path.name + ".v1.bak")
    if not backup_path.exists():
        shutil.copy2(cfg_path, backup_path)

    if should_rename_dir and vault_abs is not None and isinstance(cur_path, str):
        old_dir = vault_abs / cur_path
        new_dir = vault_abs / "cairn"
        os.rename(old_dir, new_dir)
        renamed_dir = f"{old_dir} -> {new_dir}"
        changes.append(f"renamed directory {renamed_dir}")

    new_ns = dict(namespaces)
    if has_common and not has_cairn:
        cairn_ns = dict(new_ns.pop("common") or {})
        new_ns["cairn"] = cairn_ns
    elif has_cairn:
        cairn_ns = dict(new_ns["cairn"] or {})
    else:
        cairn_ns = None

    if cairn_ns is not None:
        if cairn_ns.get("path") == "kb" or has_common:
            cairn_ns["path"] = "cairn"
        if cairn_ns.get("label") in (None, "", "Common Knowledge"):
            cairn_ns["label"] = "Cairn"
        desc = str(cairn_ns.get("description") or "")
        if not desc or desc.startswith("Common knowledge"):
            cairn_ns["description"] = "Shareable team knowledge: design, gotchas, in-progress, decisions"
        cairn_ns.setdefault("required_fields", ["title", "description", "tags", "sources", "updated"])
        cairn_ns.setdefault("skip_dirs", [])
        cairn_ns.setdefault("shareable", True)
        cairn_ns.setdefault("git_remote", None)
        new_ns["cairn"] = cairn_ns

    if personal_ns is not None:
        personal_ns.setdefault("shareable", False)
        skip_raw = personal_ns.get("skip_dirs")
        skip_list = list(skip_raw) if isinstance(skip_raw, list) else ([str(skip_raw)] if skip_raw else [])
        for req_skip in ("raw", "tasks"):
            if req_skip not in skip_list:
                skip_list.append(req_skip)
        personal_ns["skip_dirs"] = skip_list
        new_ns["personal"] = personal_ns

    for tk, tv in DEFAULT_KB_THRESHOLDS.items():
        thresholds.setdefault(tk, tv)

    cfg["namespaces"] = new_ns
    cfg["thresholds"] = thresholds
    cfg.setdefault("tier0_max_words", 1000)
    cfg.setdefault("weekly_subsections", list(DEFAULT_WEEKLY_SUBSECTIONS))
    cfg["version"] = 2
    write_kb_config(cfg_path, cfg)
    return {
        "migrated": True,
        "from_version": version,
        "to_version": 2,
        "backup_path": str(backup_path),
        "renamed_dir": renamed_dir,
        "changes": changes,
    }


def write_kb_config(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)


def sync_capability_targets(
    kb_config_path: Path,
    selected_agents: tuple[str, ...],
    *,
    extra_instruction_files: tuple[Path, ...] = (),
) -> list[dict[str, Any]]:
    """Sync built-in agent instruction files in `kb-config.json -> capability_targets`, preserving custom entries."""
    if not kb_config_path.is_file():
        return []
    raw = json.loads(kb_config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return []

    builtin_map: dict[str, str] = {}
    for name, spec in BUILTIN_AGENTS.items():
        if spec.instruction_file is not None:
            builtin_map[_normalize_target_path(str(spec.instruction_file))] = name

    desired_paths: list[str] = []
    for name in selected_agents:
        spec = BUILTIN_AGENTS.get(name)
        if spec is not None and spec.instruction_file is not None:
            desired_paths.append(str(spec.instruction_file))
    for ep in extra_instruction_files:
        desired_paths.append(str(ep.expanduser()))

    desired_norm = {_normalize_target_path(p) for p in desired_paths}
    custom_entries: list[dict[str, Any]] = []
    existing_norm: set[str] = set()
    for item in (raw.get("capability_targets") or []):
        p_str = item if isinstance(item, str) else (item.get("path") if isinstance(item, dict) else "")
        if not isinstance(p_str, str) or not p_str.strip():
            continue
        norm = _normalize_target_path(p_str)
        if norm in builtin_map:
            continue
        entry = {"path": p_str, "enabled": True} if isinstance(item, str) else dict(item)
        custom_entries.append(entry)
        existing_norm.add(norm)

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p_str in desired_paths:
        norm = _normalize_target_path(p_str)
        if norm in seen or norm in existing_norm:
            continue
        seen.add(norm)
        merged.append({"path": p_str, "enabled": True})
    merged.extend(custom_entries)
    raw["capability_targets"] = merged
    write_kb_config(kb_config_path, raw)
    return merged


def format_agent_permission_hints(
    agent_names: tuple[str, ...],
    vault_path: Path | None,
    kb_tools_path: Path | None,
) -> list[str]:
    """Return read-only sandbox/permission snippets for selected agents (NEVER edits agent settings)."""
    hints: list[str] = []
    vp = str(vault_path) if vault_path else "<vault_path>"
    kt = str(kb_tools_path) if kb_tools_path else "<path/to/skills/kb/scripts/kb-tools.py>"
    if "claude" in agent_names:
        hints.append(
            "Claude Code (optional — edit ~/.claude/settings.json manually to reduce prompts):\n"
            f'  "permissions": {{\n'
            f'    "allow": ["Bash(python3 {kt}:*)"],\n'
            f'    "additionalDirectories": ["{vp}"]\n'
            f"  }}"
        )
    if "codex" in agent_names:
        hints.append(
            "OpenAI Codex (optional — edit ~/.codex/config.toml manually for write access):\n"
            '  sandbox_mode = "workspace-write"\n'
            "  [sandbox_workspace_write]\n"
            f'  writable_roots = ["{vp}"]'
        )
    return hints


CLI_SHIM_MARKER = "managed-by: kb-digest-core"


def stable_python_executable(python_bin: str | None = None) -> str:
    """Return a symlink-preserving Python path, mapping Homebrew Cellar paths to stable prefix/opt links."""
    raw = str(python_bin or sys.executable)
    p = Path(os.path.abspath(os.path.expanduser(raw)))
    if os.name != "nt":
        s = str(p)
        m_cellar = re.match(r"^(.*)/Cellar/(python@\d+\.\d+)/[^/]+/.*$", s)
        m_opt = re.match(r"^(.*)/opt/(python@\d+\.\d+)/bin/python(?:\d+(?:\.\d+)?)?$", s)
        m = m_cellar or m_opt
        if m is not None:
            prefix = Path(m.group(1))
            formula = m.group(2)
            ver = formula.split("@", 1)[1]
            try:
                p_resolved = p.resolve()
            except OSError:
                p_resolved = None

            def _same_resolved(cand: Path) -> bool:
                if p_resolved is None:
                    return False
                try:
                    return cand.exists() and cand.resolve() == p_resolved
                except OSError:
                    return False

            for cand in (
                prefix / "bin" / "python3",
                prefix / "opt" / formula / "bin" / f"python{ver}",
                prefix / "opt" / formula / "bin" / "python3",
            ):
                if _same_resolved(cand):
                    return str(cand)
    return str(p)


def _dir_on_path(bin_dir: Path, *, is_nt: bool) -> bool:
    try:
        target = str(bin_dir.expanduser().resolve())
    except OSError:
        target = str(bin_dir.expanduser())
    if is_nt:
        target = target.lower()
    raw_path = os.environ.get("PATH", "")
    for entry in raw_path.split(os.pathsep):
        if not entry.strip():
            continue
        try:
            cand = str(Path(entry).expanduser().resolve())
        except OSError:
            cand = os.path.normpath(os.path.expanduser(entry))
        if is_nt:
            cand = cand.lower()
        if cand == target:
            return True
    return False


def install_cli_shim(
    *,
    bin_dir: Path | None = None,
    python_bin: str | None = None,
    repo_root: Path | None = None,
    platform_nt: bool | None = None,
) -> dict[str, Any]:
    """Install a zero-dep `kb-digest` launcher shim (`~/.local/bin/kb-digest` or `.cmd` on Windows)."""
    is_nt = (os.name == "nt") if platform_nt is None else bool(platform_nt)
    dst_dir = (bin_dir if bin_dir is not None else (Path.home() / ".local" / "bin")).expanduser()
    py = stable_python_executable(python_bin)
    root_path = stable_install_root(repo_root)
    root = str(root_path)
    target = dst_dir / ("kb-digest.cmd" if is_nt else "kb-digest")
    if bin_dir is None and not is_nt:
        brew_bin = _detect_homebrew_cli_bin(root_path)
        if brew_bin is not None:
            removed_legacy = False
            try:
                if target.is_file() and not target.is_symlink():
                    existing = target.read_text(encoding="utf-8", errors="replace")
                    if CLI_SHIM_MARKER in existing:
                        target.unlink()
                        removed_legacy = True
            except OSError:
                pass
            return {
                "status": "managed_by_homebrew",
                "path": str(brew_bin),
                "bin_dir": str(brew_bin.parent),
                "on_path": _dir_on_path(brew_bin.parent, is_nt=False),
                "python": py,
                "removed_legacy_shim": removed_legacy,
            }
    on_path = _dir_on_path(dst_dir, is_nt=is_nt)

    if target.exists() or target.is_symlink():
        existing = ""
        try:
            if not target.is_symlink() and target.is_file():
                existing = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing = ""
        if CLI_SHIM_MARKER not in existing:
            return {
                "status": "skipped_unmanaged",
                "path": str(target),
                "bin_dir": str(dst_dir),
                "on_path": on_path,
                "python": py,
            }

    dst_dir.mkdir(parents=True, exist_ok=True)
    if is_nt:
        content = (
            "@echo off\r\n"
            f"REM {CLI_SHIM_MARKER}\r\n"
            "setlocal\r\n"
            f'set "PYTHONPATH={root};%PYTHONPATH%"\r\n'
            f'"{py}" -B -m kb_digest_core.cli %*\r\n'
        )
        atomic_write_text(target, content, mode=0o644)
    else:
        py_snippet = f"import sys; sys.path.insert(0, {root!r}); from kb_digest_core.cli import main; raise SystemExit(main())"
        content = (
            "#!/bin/sh\n"
            f"# {CLI_SHIM_MARKER}\n"
            f'exec {shlex.quote(py)} -B -c {shlex.quote(py_snippet)} "$@"\n'
        )
        atomic_write_text(target, content, mode=0o755)
    return {
        "status": "installed",
        "path": str(target),
        "bin_dir": str(dst_dir),
        "on_path": on_path,
        "python": py,
    }
