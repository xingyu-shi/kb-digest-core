#!/usr/bin/env python3
"""KB Tools — structured metadata extraction, lint, and index regeneration for
Markdown knowledge bases (Obsidian-compatible).

Subcommands:
  config       Inspect/validate ~/.kb-digest/kb-config.json (or $KB_CONFIG_PATH)
  doctor       Validate full kb runtime (config + vault + indexes)
  meta         Article metadata as JSON array
  lint         Structural checks as JSON object
  update-index Regenerate index.md entries from article frontmatter
  capability   Tier 0 capability summary; --inject into configured files / README
  who          Find articles where a handle appears in owners / contacts
  instructions Seed the `# Knowledge Base` section into configured files
  week-info    Current week info as JSON object

All paths and thresholds come from $KB_CONFIG_PATH, $KB_DIGEST_HOME/kb-config.json,
or ~/.kb-digest/kb-config.json.
The config file is REQUIRED — missing config exits 2 with actionable guidance.

Zero pip dependencies. Python 3.8+.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import sys
from collections import defaultdict, Counter
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def _resolve_config_path() -> str:
    env_cfg = os.environ.get("KB_CONFIG_PATH", "").strip()
    if env_cfg:
        return os.path.expanduser(env_cfg)
    env_home = os.environ.get("KB_DIGEST_HOME", "").strip()
    if env_home:
        return os.path.join(os.path.expanduser(env_home), "kb-config.json")
    return os.path.expanduser("~/.kb-digest/kb-config.json")


CONFIG_PATH = _resolve_config_path()

# User-managed instruction files that receive the generated Tier 0 summary.
# Populated explicitly by `kb-digest setup` / `kb-digest agents` (zero agent lock-in).
DEFAULT_CAPABILITY_TARGETS = []

# Defaults used only by standalone setup/tests; runtime
# always reads the actual config file. Kept here so they have a single home.
DEFAULT_CONFIG = {
    "version": 2,
    "vault_path": "~/kb",
    "capability_targets": DEFAULT_CAPABILITY_TARGETS,
    "namespaces": {
        "cairn": {
            "label": "Cairn",
            "path": "cairn",
            "description": "Shareable team knowledge: design, gotchas, in-progress, decisions",
            "required_fields": ["title", "description", "tags", "sources", "updated"],
            "skip_dirs": [],
            "shareable": True,
            "git_remote": None,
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
    "thresholds": {
        "description_max_len": 80,
        "oversized_words": 800,
        "stale_days_default": 90,
        "stale_days_weekly": 14,
        "stale_days_profile": 180,
        "stale_unverified_days": 90,
        "external_contact_stale_days": 180,
        "dir_max_articles": 10,
        "dir_max_depth": 3,
    },
    "tier0_max_words": 1000,  # Tier 0 budget in estimated tokens (CJK-aware), consumed by _select_levels
    "weekly_subsections": [
        "key decisions", "blockers", "kb output", "done", "next",
        "highlights", "notes", "summary", "issues",
    ],
}


def _exit_missing_config():
    cfg_path = _resolve_config_path()
    msg = (
        f"kb-config.json not found at {cfg_path}.\n"
        f"Run `kb-digest setup` to generate a standalone config, or set KB_CONFIG_PATH."
    )
    print(msg, file=sys.stderr)
    sys.exit(2)


def _exit_invalid_config(reason: str):
    print(f"kb-config.json is invalid: {reason}\nRun `kb-digest setup` to repair.", file=sys.stderr)
    sys.exit(2)


def load_config() -> dict:
    """Load and validate standalone kb-config.json ($KB_CONFIG_PATH or ~/.kb-digest/kb-config.json). Exits 2 on missing/invalid."""
    cfg_path = _resolve_config_path()
    if not os.path.isfile(cfg_path):
        _exit_missing_config()
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        _exit_invalid_config(f"cannot parse: {e}")

    # Minimal schema validation
    if not isinstance(cfg, dict):
        _exit_invalid_config("root must be an object")
    for key in ("version", "vault_path", "namespaces", "thresholds"):
        if key not in cfg:
            _exit_invalid_config(f"missing top-level key: {key}")
    targets = cfg.get("capability_targets")
    if targets is not None:
        if not isinstance(targets, list):
            _exit_invalid_config("capability_targets must be a list")
        for i, target in enumerate(targets):
            if isinstance(target, str):
                if not target.strip():
                    _exit_invalid_config(f"capability_targets[{i}] path must not be empty")
                continue
            if not isinstance(target, dict):
                _exit_invalid_config(
                    f"capability_targets[{i}] must be a path string or object"
                )
            if not isinstance(target.get("path"), str) or not target["path"].strip():
                _exit_invalid_config(f"capability_targets[{i}].path must be a non-empty string")
            if "enabled" in target and not isinstance(target["enabled"], bool):
                _exit_invalid_config(f"capability_targets[{i}].enabled must be boolean")
    if not isinstance(cfg["namespaces"], dict) or not cfg["namespaces"]:
        _exit_invalid_config("namespaces must be a non-empty object")
    for ns_name, ns in cfg["namespaces"].items():
        if not isinstance(ns, dict):
            _exit_invalid_config(f"namespaces.{ns_name} must be an object")
        if "path" not in ns:
            _exit_invalid_config(f"namespaces.{ns_name}.path is required")

    # Resolve vault path
    cfg["_vault_abs"] = os.path.expanduser(cfg["vault_path"])
    for ns_name, ns in cfg["namespaces"].items():
        ns["_abs"] = os.path.join(cfg["_vault_abs"], ns["path"])
    return cfg


def _running_under_codex() -> bool:
    """Return true when this process is running inside a Codex-managed shell."""
    return any(
        os.environ.get(name)
        for name in (
            "CODEX_SANDBOX",
            "CODEX_SHELL",
            "CODEX_THREAD_ID",
            "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
        )
    )


def _transient_write_check(directory: str):
    """Create and remove a small temp file to catch sandbox write denials."""
    probe = os.path.join(directory, f".kb-tools-write-test-{os.getpid()}.tmp")
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok\n")
        os.unlink(probe)
        return True, "transient write ok"
    except OSError as e:
        try:
            if os.path.exists(probe):
                os.unlink(probe)
        except OSError:
            pass
        return False, f"{type(e).__name__}: {e}"


def resolve_dirs(cfg: dict, namespaces: list = None) -> list:
    """Return absolute paths for the requested namespaces (default: all)."""
    if namespaces is None:
        namespaces = list(cfg["namespaces"].keys())
    out = []
    for ns_name in namespaces:
        if ns_name not in cfg["namespaces"]:
            print(f"Warning: unknown namespace '{ns_name}'", file=sys.stderr)
            continue
        out.append(cfg["namespaces"][ns_name]["_abs"])
    return out


def required_fields_for(cfg: dict, ns_name: str) -> set:
    ns = cfg["namespaces"].get(ns_name)
    if not ns:
        return set()
    return set(ns.get("required_fields", []))


def skip_dirs_for(cfg: dict, ns_name: str) -> set:
    ns = cfg["namespaces"].get(ns_name)
    if not ns:
        return set()
    return _effective_skip_dirs(ns_name, ns)


def _effective_skip_dirs(ns_name: str, ns: dict) -> set:
    skip = set(ns.get("skip_dirs", [])) | DEFAULT_SKIP_DIRS
    # The personal task ledger is operational state, not article content.
    # Keep it out of article inventory, indexes, lint, and Tier summaries even
    # if an older config has not yet added `tasks` to personal.skip_dirs.
    if ns_name == "personal":
        skip.add("tasks")
    return skip


# ---------------------------------------------------------------------------
# Static constants (not user-tunable)
# ---------------------------------------------------------------------------

# Files we never treat as articles regardless of namespace.
# - index.md / log.md: auto-managed by kb-tools
# - README.md: meta documentation for the namespace (e.g. cairn/README.md)
# - CAPABILITY.md: auto-generated Tier 0 capability summary in-repo
SKIP_FILES = {"index.md", "log.md", "README.md", "CAPABILITY.md"}

# Default skip-dirs as a safety net if a namespace doesn't declare its own.
DEFAULT_SKIP_DIRS = {"raw"}

WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
KEBAB_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
INDEX_ENTRY_RE = re.compile(r"^-\s+\[\[([^\]|]+?)(?:\|[^\]]+)?\]\]\s*(?:—|--)\s*(.*)$")
INDEX_ENTRY_BARE_RE = re.compile(r"^-\s+\[\[[^\]]+\]\]")
TICKET_RE = re.compile(r"\b[A-Z]{2,}-\d+\b")

QUARTER_LABELS = {1: "Q1 (Jan - Mar)", 2: "Q2 (Apr onwards)", 3: "Q3 (Jul - Sep)", 4: "Q4 (Oct - Dec)"}

# ---------------------------------------------------------------------------
# Frontmatter parser (no PyYAML)
# ---------------------------------------------------------------------------

def parse_frontmatter(text: str) -> dict:
    """Parse YAML frontmatter between --- delimiters. Handles:
    - key: value
    - key: "quoted value"
    - key: [inline, array]
    - key:\\n  - item1\\n  - item2  (multi-line array)
    """
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}

    fm_lines = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        fm_lines.append(line)
    else:
        return {}

    result = {}
    current_key = None
    current_list = None

    for line in fm_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if line[0] not in (" ", "\t") and ":" in stripped:
            if current_key and current_list is not None:
                result[current_key] = current_list

            colon_idx = stripped.index(":")
            key = stripped[:colon_idx].strip()
            val = stripped[colon_idx + 1:].strip()

            current_key = key
            current_list = None

            if not val:
                current_list = []
            elif val.startswith("[") and val.endswith("]"):
                inner = val[1:-1].strip()
                if inner:
                    result[key] = [_unquote(v.strip()) for v in _split_array(inner)]
                else:
                    result[key] = []
                current_key = None
            elif val.startswith('"') and val.endswith('"'):
                result[key] = val[1:-1]
                current_key = None
            elif val.startswith("'") and val.endswith("'"):
                result[key] = val[1:-1]
                current_key = None
            else:
                result[key] = val
                current_key = None
        elif current_list is not None and stripped.startswith("- "):
            current_list.append(_unquote(stripped[2:].strip()))

    if current_key and current_list is not None:
        result[current_key] = current_list

    return result


def _unquote(s: str) -> str:
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def _split_array(s: str) -> list:
    """Split comma-separated values, respecting quotes."""
    parts = []
    current = []
    in_quote = None
    for ch in s:
        if ch in ('"', "'") and in_quote is None:
            in_quote = ch
            current.append(ch)
        elif ch == in_quote:
            in_quote = None
            current.append(ch)
        elif ch == "," and in_quote is None:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current))
    return parts


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def find_articles(dirs: list, skip_dirs_per_dir: dict = None) -> list:
    """Find all .md article files, excluding skip_dirs, index.md, log.md.

    skip_dirs_per_dir: optional {abs_dir: set_of_dirnames}. If a dir isn't in
    the map, falls back to DEFAULT_SKIP_DIRS.
    """
    articles = []
    for d in dirs:
        d = os.path.expanduser(d)
        if not os.path.isdir(d):
            print(f"Warning: {d} is not a directory", file=sys.stderr)
            continue
        skip = (skip_dirs_per_dir or {}).get(d, DEFAULT_SKIP_DIRS)
        for root, dirnames, filenames in os.walk(d):
            dirnames[:] = [dn for dn in dirnames if dn not in skip and not os.path.islink(os.path.join(root, dn))]
            for fn in filenames:
                if fn.endswith(".md") and fn not in SKIP_FILES and not os.path.islink(os.path.join(root, fn)):
                    articles.append(os.path.join(root, fn))
    articles.sort()
    return articles


def build_skip_map(cfg: dict) -> dict:
    """Map abs namespace dir -> skip_dirs set."""
    out = {}
    for ns_name, ns in cfg["namespaces"].items():
        out[ns["_abs"]] = _effective_skip_dirs(ns_name, ns)
    return out


def detect_namespace_from_config(path: str, cfg: dict) -> str:
    """Map an abs/rel article path to its namespace name from config."""
    norm = os.path.abspath(os.path.expanduser(path))
    for ns_name, ns in cfg["namespaces"].items():
        ns_abs = os.path.abspath(ns["_abs"])
        if norm == ns_abs or norm.startswith(ns_abs + os.sep):
            return ns_name
    # Fallback: legacy path-segment match for relative paths
    parts = Path(path).parts
    for ns_name, ns in cfg["namespaces"].items():
        if ns["path"] in parts:
            return ns_name
    return "unknown"


def extract_wikilinks(text: str) -> list:
    """Extract wikilinks, skipping code blocks."""
    stripped = re.sub(r"```[\s\S]*?```", "", text)
    stripped = re.sub(r"`[^`]+`", "", stripped)
    return sorted(set(WIKILINK_RE.findall(stripped)))


def count_words(text: str) -> int:
    """Word count on body (after frontmatter), stripping markdown syntax."""
    lines = text.split("\n")
    body_start = 0
    if lines and lines[0].strip() == "---":
        for i, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                body_start = i + 1
                break

    body = "\n".join(lines[body_start:])
    body = re.sub(r"```[\s\S]*?```", "", body)
    body = re.sub(r"`[^`]+`", "", body)
    body = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", body)
    body = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", lambda m: m.group(2) or m.group(1), body)
    body = re.sub(r"[#*_~>|]", "", body)
    body = re.sub(r"^-\s", "", body, flags=re.MULTILINE)
    return len(body.split())


def read_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        print(f"Warning: cannot read {path}: {e}", file=sys.stderr)
        return ""


def _coerce_handle_list(val) -> list:
    """Accept list-of-strings, single string, or None; return list. Used for
    fields like `owners` / `contacts` where YAML may parse either form."""
    if val is None:
        return []
    if isinstance(val, list):
        return [str(v).strip() for v in val if str(v).strip()]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return []


def scan_article(path: str, base_dir: str) -> dict:
    """Extract metadata from a single article."""
    text = read_file(path)
    if not text:
        return None

    fm = parse_frontmatter(text)
    rel = os.path.relpath(path, os.path.dirname(base_dir.rstrip("/")))

    entry = {"path": rel}

    if fm.get("title"):
        entry["title"] = fm["title"]
    if fm.get("description"):
        entry["description"] = fm["description"]
    if fm.get("tags") and isinstance(fm["tags"], list) and fm["tags"]:
        entry["tags"] = fm["tags"]
    if fm.get("sources") and isinstance(fm["sources"], list) and fm["sources"]:
        entry["sources"] = fm["sources"]
    if fm.get("updated"):
        entry["updated"] = fm["updated"]
    if fm.get("freshness"):
        entry["freshness"] = fm["freshness"]
    # Ownership / contact fields (Increment 1)
    owners = _coerce_handle_list(fm.get("owners"))
    if owners:
        entry["owners"] = owners
    contacts = _coerce_handle_list(fm.get("contacts"))
    if contacts:
        entry["contacts"] = contacts
    if fm.get("kind"):
        entry["kind"] = fm["kind"]
    if fm.get("status"):
        entry["status"] = fm["status"]
    if fm.get("verified"):
        entry["verified"] = fm["verified"]
    if fm.get("team"):
        entry["team"] = fm["team"]

    wikilinks = extract_wikilinks(text)
    if wikilinks:
        entry["wikilinks"] = wikilinks
    entry["words"] = count_words(text)

    return entry


def detect_namespace(path: str) -> str:
    """Legacy: detect namespace from path segments. Prefer
    detect_namespace_from_config() which reads kb-config.json.

    Kept for backward compatibility with callers that don't have a cfg loaded.
    Recognizes the historical "kb" name (now renamed to "cairn") as well as
    the current namespace dir names.
    """
    parts = Path(path).parts
    for p in parts:
        if p in ("cairn", "kb"):
            return "cairn"
        if p == "personal":
            return "personal"
    return "unknown"


def is_kebab_case(name: str) -> bool:
    stem = Path(name).stem if "." in name else name
    return bool(KEBAB_RE.match(stem))


def parse_index(path: str) -> set:
    """Extract all [[article-name]] from an index.md."""
    text = read_file(path)
    return set(WIKILINK_RE.findall(text))


def parse_index_entries(path: str) -> dict:
    """Parse index.md list entries into {stem: summary_text_with_tags}.

    Only the first occurrence of a stem is kept (matches the assumption that
    each article has a single index entry).
    """
    out = {}
    text = read_file(path)
    for line in text.split("\n"):
        m = INDEX_ENTRY_RE.match(line.strip())
        if m and m.group(1) not in out:
            out[m.group(1)] = m.group(2).strip()
    return out


def resolve_wikilink(link: str, all_filenames: dict) -> Optional[str]:
    """Try to resolve a wikilink to an actual file. Returns the matched filename or None.

    Strips Obsidian heading anchor (`#section`) and block anchor (`^block-id`)
    before resolving — `[[article#section]]` should resolve to `article` if it
    exists, regardless of whether the heading exists.
    """
    basename = link.split("/")[-1]
    # Strip Obsidian heading or block anchors
    for sep in ("#", "^"):
        if sep in basename:
            basename = basename.split(sep, 1)[0].strip()
            break
    if not basename:
        return None
    if basename in all_filenames:
        return basename
    without_ext = basename.removesuffix(".md") if basename.endswith(".md") else basename
    if without_ext in all_filenames:
        return without_ext
    return None


def fuzzy_suggest(link: str, all_filenames: set, max_dist: int = 3) -> Optional[str]:
    """Simple substring-based suggestion for dead wikilinks."""
    target = link.lower().split("/")[-1]
    best = None
    best_score = 0
    for fn in all_filenames:
        fn_lower = fn.lower()
        if target in fn_lower or fn_lower in target:
            score = len(set(target) & set(fn_lower))
            if score > best_score:
                best_score = score
                best = fn
    return best


def get_heading_level(line: str) -> tuple:
    m = HEADING_RE.match(line.strip())
    if m:
        return len(m.group(1)), m.group(2).strip()
    return 0, ""


# ---------------------------------------------------------------------------
# Subcommand: meta
# ---------------------------------------------------------------------------

def cmd_meta(cfg: dict, namespaces: list = None) -> list:
    """Return metadata for all articles in the requested namespaces."""
    dirs = resolve_dirs(cfg, namespaces)
    skip_map = build_skip_map(cfg)
    results = []
    for d in dirs:
        d = os.path.expanduser(d)
        articles = find_articles([d], skip_map)
        for path in articles:
            entry = scan_article(path, d)
            if entry:
                results.append(entry)
    results.sort(key=lambda x: x["path"])
    return results


# ---------------------------------------------------------------------------
# Subcommand: who  (find articles where a handle appears in owners / contacts)
# ---------------------------------------------------------------------------

def cmd_who(cfg: dict, handle: str, namespaces: list = None,
            case_sensitive: bool = False) -> dict:
    """Find every article in the requested namespaces whose `owners` or
    `contacts` list contains the given handle. Useful for:

    - "Jordan 负责哪些外部模块" — finds contacts hits
    - "alice 在推什么" — finds owners hits
    - "carol 这阵子做的事" — finds both

    Comparison is case-insensitive by default; pass case_sensitive=True for
    exact match. Handles may be free-form (display name with spaces, e.g.
    "Jordan Lee"), so we use exact-string match after case folding rather
    than tokenizing.
    """
    if not handle.strip():
        return {"handle": handle, "matches": [], "error": "empty handle"}

    needle = handle.strip() if case_sensitive else handle.strip().casefold()
    matches = []

    dirs = resolve_dirs(cfg, namespaces)
    skip_map = build_skip_map(cfg)

    for d in dirs:
        for ap in find_articles([d], skip_map):
            text = read_file(ap)
            if not text:
                continue
            fm = parse_frontmatter(text)
            rel = os.path.relpath(ap, os.path.dirname(d.rstrip("/")))
            ns = detect_namespace_from_config(ap, cfg)

            owners = _coerce_handle_list(fm.get("owners"))
            contacts = _coerce_handle_list(fm.get("contacts"))

            def _match(values):
                # Substring match: needle "Jordan" hits stored "Jordan Lee".
                # Storage convention is full names (per kb-digest Handle convention),
                # so users routinely query by partial first/last name.
                if case_sensitive:
                    return any(needle in v for v in values)
                return any(needle in v.casefold() for v in values)

            hit_fields = []
            if _match(owners):
                hit_fields.append("owners")
            if _match(contacts):
                hit_fields.append("contacts")

            if hit_fields:
                matches.append({
                    "path": rel,
                    "ns": ns,
                    "matched_in": hit_fields,
                    "title": fm.get("title"),
                    "kind": fm.get("kind"),
                    "status": fm.get("status"),
                    "owners": owners or None,
                    "contacts": contacts or None,
                })

    matches.sort(key=lambda m: (m["ns"], m["path"]))
    return {
        "handle": handle,
        "case_sensitive": case_sensitive,
        "match_count": len(matches),
        "matches": matches,
    }


# ---------------------------------------------------------------------------
# Subcommand: lint
# ---------------------------------------------------------------------------

def cmd_lint(cfg: dict, namespaces: list = None, deep: bool = False) -> dict:
    """Structural + semantic lint checks. All thresholds and required fields
    come from cfg. Key behaviors vs legacy:
      - description_index_drift     (frontmatter desc vs index entry summary)
      - stale_articles              freshness-aware (only flags articles with
                                    the `freshness` field, plus weekly/ +
                                    profile/ which use directory thresholds)
      - stale_unverified_articles   articles in shareable (cairn) ns containing
                                    `> ⚠️ Unverified:` markers past threshold
    """
    thresholds = cfg["thresholds"]
    DESCRIPTION_MAX_LEN = thresholds["description_max_len"]
    OVERSIZED_THRESHOLD = thresholds["oversized_words"]
    STALE_DAYS_DEFAULT = thresholds["stale_days_default"]
    STALE_DAYS_WEEKLY = thresholds["stale_days_weekly"]
    STALE_DAYS_PROFILE = thresholds["stale_days_profile"]
    DIR_MAX_ARTICLES = thresholds["dir_max_articles"]
    DIR_MAX_DEPTH = thresholds["dir_max_depth"]

    dirs = resolve_dirs(cfg, namespaces)
    skip_map = build_skip_map(cfg)

    all_articles_meta = []
    all_articles_text = {}  # path -> text, only populated for deep
    namespace_map = {}  # rel_path -> namespace

    for d in dirs:
        articles = find_articles([d], skip_map)
        for path in articles:
            text = read_file(path)
            if not text:
                continue
            fm = parse_frontmatter(text)
            rel = os.path.relpath(path, os.path.dirname(d.rstrip("/")))
            ns = detect_namespace_from_config(path, cfg)

            entry = {
                "path": rel,
                "abs_path": path,
                "fm": fm,
                "wikilinks": extract_wikilinks(text),
                "words": count_words(text),
                "ns": ns,
            }
            all_articles_meta.append(entry)
            namespace_map[rel] = ns
            if deep:
                all_articles_text[rel] = text

    # Build filename -> [rel_paths] map
    filename_to_paths = defaultdict(list)
    for a in all_articles_meta:
        stem = Path(a["path"]).stem
        filename_to_paths[stem].append(a["path"])

    all_filenames = set(filename_to_paths.keys())

    # Build inbound link map
    inbound = defaultdict(set)
    for a in all_articles_meta:
        for link in a["wikilinks"]:
            target = link.split("/")[-1]
            if target in filename_to_paths:
                for target_path in filename_to_paths[target]:
                    inbound[target_path].add(a["path"])

    # --- Checks ---
    issues = {}

    # 1. Missing index entries + drift detection
    missing_idx = []
    drift = []
    for d in dirs:
        idx_path = os.path.join(d, "index.md")
        if not os.path.isfile(idx_path):
            continue
        indexed_set = parse_index(idx_path)
        indexed_entries = parse_index_entries(idx_path)
        ns_articles = [a for a in all_articles_meta if a["abs_path"].startswith(d)]
        rel_idx = os.path.relpath(idx_path, os.path.dirname(d.rstrip("/")))
        for a in ns_articles:
            stem = Path(a["path"]).stem
            if stem not in indexed_set:
                missing_idx.append({"file": a["path"], "index": rel_idx})
                continue
            # Drift: compare frontmatter description with index entry summary
            fm_desc = (a["fm"].get("description") or "").strip()
            idx_summary = (indexed_entries.get(stem, "") or "").strip()
            # Strip trailing #tags from index summary for comparison
            idx_summary_no_tags = re.sub(r"\s+#\S+(\s+#\S+)*\s*$", "", idx_summary).strip()
            if fm_desc and fm_desc != idx_summary_no_tags:
                drift.append({
                    "file": a["path"],
                    "fm_description": fm_desc,
                    "index_summary": idx_summary_no_tags,
                })
    if missing_idx:
        issues["missing_index_entries"] = missing_idx
    if drift:
        issues["description_index_drift"] = drift

    # 2. Dead wikilinks (skip code blocks)
    dead_links = []
    for a in all_articles_meta:
        text = read_file(a["abs_path"])
        in_code = False
        for i, line in enumerate(text.split("\n"), 1):
            if line.strip().startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                continue
            if "`" in line:
                line = re.sub(r"`[^`]+`", "", line)
            for link in WIKILINK_RE.findall(line):
                resolved = resolve_wikilink(link, filename_to_paths)
                if not resolved:
                    entry = {"file": a["path"], "line": i, "link": link}
                    suggestion = fuzzy_suggest(link, all_filenames)
                    if suggestion:
                        entry["suggestion"] = suggestion
                    dead_links.append(entry)
    if dead_links:
        issues["dead_wikilinks"] = dead_links

    # 3. Orphan articles (no inbound links)
    orphans = []
    for a in all_articles_meta:
        if a["path"] not in inbound or not inbound[a["path"]]:
            tags = a["fm"].get("tags", [])
            suggestion = None
            if isinstance(tags, list) and tags:
                for other in all_articles_meta:
                    if other["path"] == a["path"]:
                        continue
                    other_tags = other["fm"].get("tags", [])
                    if isinstance(other_tags, list) and set(tags) & set(other_tags):
                        suggestion = other["path"]
                        break
            entry = {"file": a["path"]}
            if suggestion:
                entry["suggestion"] = f"link from {suggestion}"
            orphans.append(entry)
    if orphans:
        issues["orphan_articles"] = orphans

    # 4. Stale articles — freshness-aware
    # Only flag if:
    #   (a) article has a `freshness` frontmatter field (time-sensitive content), OR
    #   (b) article lives in weekly/ (short cadence is mandatory), OR
    #   (c) article lives in profile/ (long cadence)
    # Articles outside (a/b/c) are treated as evergreen and skipped.
    today = datetime.date.today()
    stale = []
    skipped_evergreen = 0
    for a in all_articles_meta:
        updated = a["fm"].get("updated")
        if not updated:
            continue
        try:
            updated_date = datetime.date.fromisoformat(str(updated))
        except (ValueError, TypeError):
            continue
        days_ago = (today - updated_date).days
        path_lower = a["path"].lower()
        has_freshness = bool(a["fm"].get("freshness"))
        is_weekly = "/weekly/" in path_lower
        is_profile = "/profile/" in path_lower
        if not (has_freshness or is_weekly or is_profile):
            skipped_evergreen += 1
            continue
        if is_weekly:
            threshold = STALE_DAYS_WEEKLY
        elif is_profile:
            threshold = STALE_DAYS_PROFILE
        else:
            threshold = STALE_DAYS_DEFAULT
        if days_ago > threshold:
            stale.append({
                "file": a["path"],
                "updated": str(updated),
                "days": days_ago,
                "threshold": threshold,
                "has_freshness": has_freshness,
            })
    if stale:
        issues["stale_articles"] = stale
    if skipped_evergreen:
        issues["_stale_skipped_evergreen"] = skipped_evergreen

    # 5. Missing/invalid description (per-namespace based on required_fields)
    no_desc = []
    long_desc = []
    for a in all_articles_meta:
        required = required_fields_for(cfg, a["ns"])
        if "description" not in required:
            continue
        desc = a["fm"].get("description")
        if not desc:
            no_desc.append(a["path"])
        elif len(str(desc)) > DESCRIPTION_MAX_LEN:
            long_desc.append({"file": a["path"], "len": len(str(desc))})
    if no_desc:
        issues["missing_description"] = no_desc
    if long_desc:
        issues["description_too_long"] = long_desc

    # 6. Incomplete frontmatter
    incomplete = []
    for a in all_articles_meta:
        required = required_fields_for(cfg, a["ns"])
        if not required:
            continue
        missing = sorted(required - set(a["fm"].keys()))
        if missing:
            incomplete.append({"file": a["path"], "missing": missing, "ns": a["ns"]})
    if incomplete:
        issues["incomplete_frontmatter"] = incomplete

    # 6b. (removed) topic_directory_mismatch — `topic` field is now redundant
    # with the directory structure and is no longer a required field.

    # 7. Naming issues
    naming = []
    seen_dirs = set()
    for a in all_articles_meta:
        p = Path(a["path"])
        if not is_kebab_case(p.stem):
            naming.append({"path": a["path"], "type": "file"})
        for part in p.parts[:-1]:
            if part not in seen_dirs and not is_kebab_case(part):
                naming.append({"path": str(part), "type": "dir"})
                seen_dirs.add(part)
    if naming:
        issues["naming_issues"] = naming

    # 8. Weekly heading structure (skip code blocks)
    weekly_subsections = set(s.lower() for s in cfg.get("weekly_subsections", []))
    weekly_issues = []
    for a in all_articles_meta:
        if "/weekly/" not in a["path"]:
            continue
        text = read_file(a["abs_path"])
        lines = text.split("\n")
        in_week = False
        in_code_block = False
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("```"):
                in_code_block = not in_code_block
                continue
            if in_code_block:
                continue
            level, heading_text = get_heading_level(line)
            if level == 0:
                continue
            if level == 3 and re.match(r"W\d+", heading_text):
                in_week = True
                continue
            if level == 2:
                in_week = False
                continue
            if in_week and level == 3:
                ht_lower = heading_text.lower().rstrip(":")
                for kw in weekly_subsections:
                    if ht_lower.startswith(kw) or kw in ht_lower:
                        weekly_issues.append({
                            "file": a["path"], "line": i,
                            "text": heading_text, "level": level, "expected": 4,
                            "reason": "sub-section of week should be ####",
                        })
                        break
    if weekly_issues:
        issues["weekly_heading_issues"] = weekly_issues

    # 9. Heading hierarchy (deep only, skip code blocks)
    if deep:
        heading_issues = []
        for rel, text in all_articles_text.items():
            prev_level = 0
            in_code_block = False
            for i, line in enumerate(text.split("\n"), 1):
                stripped = line.strip()
                if stripped.startswith("```"):
                    in_code_block = not in_code_block
                    continue
                if in_code_block:
                    continue
                level, _ = get_heading_level(line)
                if level == 0:
                    continue
                if prev_level > 0 and level > prev_level + 1:
                    heading_issues.append({
                        "file": rel, "line": i,
                        "issue": f"skipped: h{prev_level} -> h{level}",
                    })
                prev_level = level
        if heading_issues:
            issues["heading_hierarchy_issues"] = heading_issues

    # 10. Directory issues
    dir_articles = defaultdict(list)
    for a in all_articles_meta:
        parent = str(Path(a["path"]).parent)
        dir_articles[parent].append(a["path"])

    dir_issues = []
    for d, files in dir_articles.items():
        if len(files) > DIR_MAX_ARTICLES:
            dir_issues.append({"dir": d, "count": len(files), "issue": "too_many"})
        if len(files) == 1 and d.count("/") >= 2:
            dir_issues.append({"dir": d, "count": 1, "issue": "single_article"})
        depth = d.count("/")
        if depth > DIR_MAX_DEPTH:
            dir_issues.append({"dir": d, "depth": depth, "issue": "too_deep"})
    if dir_issues:
        issues["directory_issues"] = dir_issues

    # 11. Oversized
    oversized = []
    for a in all_articles_meta:
        if a["words"] > OVERSIZED_THRESHOLD:
            oversized.append({"file": a["path"], "words": a["words"]})
    if oversized:
        issues["oversized_articles"] = oversized

    # 12. Stale unverified claims (shareable namespaces only) — articles carrying
    # `> ⚠️ Unverified:` markers in the body that haven't been touched past
    # the threshold. Only counts markers outside fenced code blocks.
    STALE_UNVERIFIED_DAYS = thresholds.get("stale_unverified_days", 90)
    shareable_ns = {n for n, ns in cfg["namespaces"].items() if ns.get("shareable")}
    stale_unverified = []
    for a in all_articles_meta:
        if a["ns"] not in shareable_ns:
            continue
        text = read_file(a["abs_path"])
        if "Unverified" not in text:
            continue  # cheap early-out
        in_code = False
        marker_count = 0
        for line in text.split("\n"):
            stripped = line.strip()
            if stripped.startswith("```"):
                in_code = not in_code
                continue
            if in_code:
                continue
            # Match `> ⚠️ Unverified:` (allow surrounding whitespace, optional emoji)
            if re.match(r">\s*(?:⚠️\s*)?Unverified\s*:", stripped):
                marker_count += 1
        if marker_count == 0:
            continue
        updated = a["fm"].get("updated")
        if not updated:
            continue
        try:
            updated_date = datetime.date.fromisoformat(str(updated))
        except (ValueError, TypeError):
            continue
        days = (today - updated_date).days
        if days > STALE_UNVERIFIED_DAYS:
            stale_unverified.append({
                "file": a["path"],
                "marker_count": marker_count,
                "days_since_update": days,
                "threshold": STALE_UNVERIFIED_DAYS,
            })
    if stale_unverified:
        issues["stale_unverified_articles"] = stale_unverified

    # 13. Ownership / contact checks (Increment 1) — only on shareable namespaces.
    # Three independent checks, all report-only (`kb-digest tidy` never auto-fixes these).
    EXT_CONTACT_STALE_DAYS = thresholds.get("external_contact_stale_days", 180)
    orphaned_in_progress = []
    external_contact_missing_fields = []
    stale_external_contacts = []
    for a in all_articles_meta:
        if a["ns"] not in shareable_ns:
            continue
        fm = a["fm"]
        status = fm.get("status")
        owners = _coerce_handle_list(fm.get("owners"))
        kind = fm.get("kind")

        # 13a. status=in-progress without owners
        if status == "in-progress" and not owners:
            orphaned_in_progress.append({"file": a["path"], "status": status})

        # 13b. external-contact missing required fields
        if kind == "external-contact":
            missing = []
            contacts = _coerce_handle_list(fm.get("contacts"))
            if not contacts:
                missing.append("contacts")
            if not fm.get("verified"):
                missing.append("verified")
            if missing:
                external_contact_missing_fields.append({
                    "file": a["path"],
                    "missing": missing,
                })

            # 13c. external-contact with stale verified date
            verified = fm.get("verified")
            if verified:
                try:
                    v_date = datetime.date.fromisoformat(str(verified))
                    days = (today - v_date).days
                    if days > EXT_CONTACT_STALE_DAYS:
                        stale_external_contacts.append({
                            "file": a["path"],
                            "verified": str(verified),
                            "days_since_verified": days,
                            "threshold": EXT_CONTACT_STALE_DAYS,
                        })
                except (ValueError, TypeError):
                    # Bad date format — surface as missing_fields signal
                    if "verified" not in (
                        external_contact_missing_fields[-1]["missing"]
                        if external_contact_missing_fields
                        and external_contact_missing_fields[-1]["file"] == a["path"]
                        else []
                    ):
                        external_contact_missing_fields.append({
                            "file": a["path"],
                            "missing": ["verified (invalid date format)"],
                        })

    if orphaned_in_progress:
        issues["orphaned_in_progress"] = orphaned_in_progress
    if external_contact_missing_fields:
        issues["external_contact_missing_fields"] = external_contact_missing_fields
    if stale_external_contacts:
        issues["stale_external_contacts"] = stale_external_contacts

    # Stats
    stats = {"articles": len(all_articles_meta), "wikilinks": sum(len(a["wikilinks"]) for a in all_articles_meta)}
    by_ns = defaultdict(lambda: {"articles": 0, "wikilinks": 0})
    for a in all_articles_meta:
        by_ns[a["ns"]]["articles"] += 1
        by_ns[a["ns"]]["wikilinks"] += len(a["wikilinks"])
    if by_ns:
        stats["by_ns"] = dict(by_ns)
    issues["stats"] = stats

    return issues


# ---------------------------------------------------------------------------
# Subcommand: week-info
# ---------------------------------------------------------------------------

def cmd_week_info(weekly_file: str) -> dict:
    weekly_file = os.path.expanduser(weekly_file)
    today = datetime.date.today()
    iso_year, iso_week, _ = today.isocalendar()

    monday = today - datetime.timedelta(days=today.weekday())
    friday = monday + datetime.timedelta(days=4)

    month = monday.month
    month_key = monday.strftime("%Y-%m")
    month_label = monday.strftime("%B %Y")
    quarter = (month - 1) // 3 + 1
    quarter_label = QUARTER_LABELS.get(quarter, f"Q{quarter}")

    date_range = f"{monday.strftime('%m-%d')} ~ {friday.strftime('%m-%d')}"
    week_label = f"W{iso_week} ({date_range})"

    result = {
        "week": iso_week,
        "month": month,
        "month_key": month_key,
        "month_label": month_label,
        "quarter": f"Q{quarter}",
        "quarter_label": quarter_label,
        "date_range": date_range,
        "week_label": week_label,
    }

    if not os.path.isfile(weekly_file):
        result["section_exists"] = False
        result["month_exists"] = False
        # Kept for callers that consumed the pre-monthly format.
        result["quarter_exists"] = False
        return result

    text = read_file(weekly_file)
    lines = text.split("\n")

    section_exists = False
    section_line = None
    month_exists = False
    month_line = None
    last_week = 0

    month_patterns = [
        re.compile(rf"^##\s+{re.escape(month_label)}\b", re.IGNORECASE),
        # Accept the compact heading used by some older monthly files.
        re.compile(rf"^#\s+{re.escape(month_key)}\b"),
        # Read legacy year files without making them the preferred format.
        re.compile(rf"^##\s+Q{quarter}\b"),
    ]
    w_pattern = re.compile(rf"^###\s+W0?{iso_week}(?:\s|\()")
    any_w_pattern = re.compile(r"^###\s+W0?(\d+)(?:\s|\()")

    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if any(pattern.match(stripped) for pattern in month_patterns):
            month_exists = True
            month_line = i
        if w_pattern.match(stripped):
            section_exists = True
            section_line = i
        m = any_w_pattern.match(stripped)
        if m:
            wn = int(m.group(1))
            if wn > last_week:
                last_week = wn

    result["section_exists"] = section_exists
    if section_line:
        result["section_line"] = section_line
    result["month_exists"] = month_exists
    if month_line:
        result["month_line"] = month_line
    # Backward-compatible aliases for consumers of the quarterly format.
    result["quarter_exists"] = month_exists
    if month_line:
        result["quarter_line"] = month_line
    if last_week:
        result["last_week"] = last_week

    return result


# ---------------------------------------------------------------------------
# Subcommand: config
# ---------------------------------------------------------------------------

def _get_path(obj, dotted: str):
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def cmd_config(args) -> dict:
    """Inspect or validate standalone kb-config.json."""
    cfg_path = _resolve_config_path()
    cfg = load_config()  # exits 2 if missing/invalid
    if args.validate:
        return {"ok": True, "path": cfg_path, "version": cfg.get("version")}
    if args.paths:
        return {ns: cfg["namespaces"][ns]["_abs"] for ns in cfg["namespaces"]}
    if args.get:
        # Special-case `vault_path` to return the resolved absolute path.
        if args.get == "vault_path":
            return {"vault_path": cfg["_vault_abs"]}
        val = _get_path(cfg, args.get)
        return {args.get: val}
    # Default: dump full resolved config (without internal _abs keys for cleanness)
    out = json.loads(json.dumps(cfg))
    out.pop("_vault_abs", None)
    for ns in out.get("namespaces", {}).values():
        ns.pop("_abs", None)
    return out


# ---------------------------------------------------------------------------
# Subcommand: doctor
# ---------------------------------------------------------------------------

def cmd_doctor() -> dict:
    """Validate full kb runtime: config + vault + namespace dirs + indexes."""
    checks = []
    ok = True
    cfg_path = _resolve_config_path()

    # 1. Config
    if not os.path.isfile(cfg_path):
        return {
            "ok": False,
            "checks": [{"name": "kb-config.json", "ok": False, "detail": f"missing at {cfg_path}"}],
            "next_step": "Run `kb-digest setup` to generate kb-config.json",
        }
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg_raw = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        return {
            "ok": False,
            "checks": [{"name": "kb-config.json", "ok": False, "detail": f"invalid: {e}"}],
            "next_step": "Run `kb-digest setup` to repair kb-config.json",
        }
    checks.append({"name": "kb-config.json", "ok": True, "detail": f"v{cfg_raw.get('version')}"})

    # 2. Load (will exit if invalid; keep full validation here)
    cfg = load_config()

    # 3. Vault path
    vault = cfg["_vault_abs"]
    if not os.path.isdir(vault):
        ok = False
        checks.append({"name": "vault_path", "ok": False, "detail": f"not a directory: {vault}"})
        return {
            "ok": False,
            "checks": checks,
            "next_step": f"Create vault directory at {vault} or update vault_path in kb-config.json",
        }
    checks.append({"name": "vault_path", "ok": True, "detail": vault})

    # 4. Namespaces
    codex_write_failed = False
    for ns_name, ns in cfg["namespaces"].items():
        ns_abs = ns["_abs"]
        if not os.path.isdir(ns_abs):
            ok = False
            checks.append({"name": f"namespace.{ns_name}", "ok": False, "detail": f"missing dir: {ns_abs}"})
        else:
            checks.append({"name": f"namespace.{ns_name}", "ok": True, "detail": ns_abs})
        for special in ("index.md", "log.md"):
            sp = os.path.join(ns_abs, special)
            if not os.path.isfile(sp):
                ok = False
                checks.append({"name": f"{ns_name}/{special}", "ok": False, "detail": "missing"})
            else:
                checks.append({"name": f"{ns_name}/{special}", "ok": True, "detail": "found"})

        if _running_under_codex() and os.path.isdir(ns_abs):
            write_ok, detail = _transient_write_check(ns_abs)
            if not write_ok:
                ok = False
                codex_write_failed = True
            checks.append({"name": f"codex.write_access.{ns_name}", "ok": write_ok, "detail": detail})

    if ok:
        next_step = None
    elif codex_write_failed:
        next_step = (
            "Add the resolved vault_path to ~/.codex/config.toml "
            "sandbox_workspace_write.writable_roots, restart Codex, then rerun `kb-digest doctor`."
        )
    else:
        next_step = "Run `kb-digest setup` or `kb-digest doctor` to repair missing artifacts"
    return {"ok": ok, "checks": checks, "next_step": next_step}


# ---------------------------------------------------------------------------
# Subcommand: capability  (Tier 0 summary for instruction-file injection)
# ---------------------------------------------------------------------------

CAPABILITY_BEGIN_MARKER = "<!-- BEGIN: kb capability (auto-generated by kb-tools.py capability --inject; do not edit) -->"
CAPABILITY_END_MARKER = "<!-- END: kb capability -->"

# Boilerplate appended to every capability block. Edit if your team needs different
# "what's NOT here" boundaries.
CAPABILITY_BOUNDARIES = [
    "What's NOT in kb (don't search here for these):",
    "- API specifications, change history → Confluence / Jira",
    "- Code internals → the codebase itself",
    "- Org-wide announcements → email / Teams (use MCP connectors)",
    "",
    "Ownership / contact lookups:",
    "- 「X 找谁」/「<外部模块> 找谁」 → `cairn/contacts/` (external-contact articles)",
    "- 「X 在推什么」/「Y 这事谁负责」 → `kb-tools.py who --handle X`",
    "- 「<项目> 当前推进者」 → `cairn/projects/<slug>.md` 或对应 service article 的 `owners` 字段",
]


# ---------------------------------------------------------------------------
# Tier 0 adaptive rendering helpers (budget-driven verbosity)
#
# Each top-level topic is rendered at one of several "gears" chosen to fit
# `tier0_max_words` (interpreted as an estimated-token budget). Two chains:
#   flat topic : full -> stems -> tags -> count
#   big topic  : tags -> subcount -> count
# Demotion is hook-preserving (3 rounds) and never cliffs to bare count unless
# the budget is pushed extremely low. All deterministic — no LLM, no state.
# ---------------------------------------------------------------------------

TAG_LINE_CHAR_LIMIT = 120   # main gate: max chars of the tag string on one line
TAG_UNION_KMAX = 20         # loose cap on tag count before the char gate
TAG_UBIQUITY_RATE = 0.8     # drop tags appearing in > this fraction (no discrimination)
SLUG_SEG_THRESHOLD = 3      # median '-'-segment count >= this => slug self-explanatory


def _cjk_count(text: str) -> int:
    """Count CJK ideographs + CJK/fullwidth punctuation in text."""
    n = 0
    for ch in text:
        o = ord(ch)
        if (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF
                or 0xF900 <= o <= 0xFAFF or 0x3000 <= o <= 0x303F
                or 0xFF00 <= o <= 0xFFEF):
            n += 1
    return n


def _estimate_size(text: str) -> int:
    """Estimate equivalent tokens: CJK chars/1.5 + other/4. CJK-safe substitute
    for str.split() word counts, which badly undercount spaceless Chinese."""
    cjk = _cjk_count(text)
    other = len(text) - cjk
    return round(cjk / 1.5 + other / 4)


def _truncate_desc(desc: str, max_chars: int) -> str:
    """Truncate to <= max_chars at a Chinese sentence boundary (。；，) when
    possible, else hard-cut; append … when truncated. Empty desc -> ''."""
    desc = (desc or "").strip()
    if len(desc) <= max_chars:
        return desc
    cut = desc[:max_chars]
    best = -1
    for sep in ("。", "；", "，"):
        best = max(best, cut.rfind(sep))
    if best >= max_chars // 2:
        return cut[:best].rstrip("。；，") + "…"
    return cut.rstrip() + "…"


def _tag_union(counter: Counter, total: int,
               char_limit: int = TAG_LINE_CHAR_LIMIT,
               k_max: int = TAG_UNION_KMAX, exclude=None) -> str:
    """Deterministic coverage hook: space-joined high-frequency tags. Drops
    near-ubiquitous (no-discrimination), long-tail (count<2), and excluded tags
    (e.g. the dir's own name, already shown on the line); the per-line char
    limit is the real gate, k_max a loose cap. Reused for both big-topic subdirs
    and flat-topic whole-topic gears. No LLM, no state."""
    if not counter or total <= 0:
        return ""
    exclude = exclude or set()
    items = [(t, c) for t, c in counter.items()
             if c >= 2 and c <= TAG_UBIQUITY_RATE * total and t not in exclude]
    items.sort(key=lambda tc: (-tc[1], tc[0]))
    picked, used = [], 0
    for t, _c in items[:k_max]:
        add = len(t) + (1 if picked else 0)
        if used + add > char_limit:
            break
        picked.append(t)
        used += add
    return " ".join(picked)


def _slug_explicit(stems, threshold: int = SLUG_SEG_THRESHOLD) -> bool:
    """A flat topic is 'self-explanatory' if the median '-'-segment count of its
    slugs >= threshold (llm-structured-output-...=4). Opaque slugs (storage-team=2)
    make per-article descriptions the only matching hook."""
    if not stems:
        return True
    segs = sorted(len(s.split("-")) for s in stems)
    return segs[len(segs) // 2] >= threshold


def _render_topic(topic: dict, level: int) -> list:
    """Render one top-level topic at the given gear (chain index) → md lines."""
    name = topic["name"]
    count = topic["count"]
    mode = topic["chain"][level]
    lines = []
    if mode == "full":
        lines.append(f"- `{name}/` ({count}):")
        for a in topic["articles"]:
            d = a["short_desc"]
            lines.append(f"    - [[{a['stem']}]]" + (f" — {d}" if d else ""))
    elif mode == "stems":
        lines.append(f"- `{name}/` ({count}):")
        for a in topic["articles"]:
            lines.append(f"    - [[{a['stem']}]]")
    elif mode == "tags":
        if topic["flat"]:
            tu = _tag_union(topic["tag_counter"], count, exclude={name})
            lines.append((f"- `{name}/` ({count}): {tu}").rstrip())
        else:
            lines.append(f"- `{name}/` ({count}):")
            for sd in topic["subdirs"]:
                tu = _tag_union(sd["tag_counter"], sd["count"], exclude={sd["name"]})
                lines.append((f"    - {sd['name']}/ ({sd['count']}): {tu}").rstrip())
    elif mode == "subcount":
        lines.append(f"- `{name}/` ({count}):")
        for sd in topic["subdirs"]:
            ss = sd.get("subdirs") or []
            if ss:
                summ = ", ".join(f"{s['name']} ({s['count']})" for s in ss)
                lines.append(f"    - {sd['name']}/ ({sd['count']}): {summ}")
            else:
                lines.append(f"    - {sd['name']}/ ({sd['count']})")
    else:  # count
        lines.append(f"- `{name}/` ({count})")
    return lines


def _topic_size(topic: dict, level: int) -> int:
    return _estimate_size("\n".join(_render_topic(topic, level)))


def _build_demotion_order(topics: list) -> list:
    """Hook-preserving 3-round demotion order → list of topic names (each name
    appears once per demotable step, earliest-demoted first).

      Round 1: flat full→stems  (self-explanatory first, then opaque;
                                  within a group, bigger description payload first)
      Round 2: flat stems→tags  +  big tags→subcount   (savings-first)
      Round 3: flat tags→count  +  big subcount→count  (savings-first)

    Rounds 1+2 keep every topic at a gear that still carries a hook (slug list,
    tag union, or subdir names); only Round 3 cliffs to bare count.
    """
    def savings(t, lvl):
        return _topic_size(t, lvl) - _topic_size(t, lvl + 1)

    # Enumerate every single-step demotion (topic, from_level) and bucket it by
    # the from→to gear semantics, so chains of different lengths are handled
    # uniformly (a small flat topic has no `tags` gear → its stems→count lands
    # directly in round 3). Each topic contributes len(chain)-1 steps total.
    round1, round2, round3 = [], [], []
    for t in topics:
        for lvl in range(len(t["chain"]) - 1):
            frm, to = t["chain"][lvl], t["chain"][lvl + 1]
            if to == "count":
                round3.append((t, lvl))            # any cliff to bare count
            elif frm == "full":
                round1.append((t, lvl))            # full → stems
            else:
                round2.append((t, lvl))            # stems→tags, tags→subcount

    # Round 1: self-explanatory topics first (slugs already match), opaque last;
    # within a group, bigger description payload first.
    round1.sort(key=lambda tl: (not tl[0]["explicit"], -savings(tl[0], tl[1])))
    round2.sort(key=lambda tl: -savings(tl[0], tl[1]))
    round3.sort(key=lambda tl: -savings(tl[0], tl[1]))
    return [t["name"] for t, _l in (round1 + round2 + round3)]


def _select_levels(topics: list, budget: int) -> dict:
    """Start every topic at the most-verbose gear, then demote-only along the
    3-round order until estimated total <= budget. Monotonic, no promotion.

    `budget` is `tier0_max_words` reinterpreted as estimated tokens; it bounds
    the variable topic-list portion (fixed header/boundaries/how-to are kept)."""
    levels = {t["name"]: 0 for t in topics}
    by_name = {t["name"]: t for t in topics}
    maxlevel = {t["name"]: len(t["chain"]) - 1 for t in topics}

    def total():
        return sum(_topic_size(by_name[n], levels[n]) for n in levels)

    if total() <= budget:
        return levels
    for name in _build_demotion_order(topics):
        if total() <= budget:
            break
        if levels[name] < maxlevel[name]:
            levels[name] += 1
    return levels


def _gather_capability_data(cfg: dict, namespace: str) -> dict:
    """Collect data needed to render the Tier 0 capability summary.

    For each top-level subdir of the namespace, also collect its **immediate**
    sub-subdirs (one level deeper) with article counts. This lets the rendered
    summary show e.g. `services/ (108): cas (23), mcp (15), …` instead of
    burying the structure under a single tag list.
    """
    if namespace not in cfg["namespaces"]:
        raise ValueError(f"unknown namespace: {namespace}")
    ns = cfg["namespaces"][namespace]
    ns_abs = ns["_abs"]

    skip_map = build_skip_map(cfg)
    article_paths = find_articles([ns_abs], skip_map)

    # Counts at three depths (top, sub, sub-sub) — enough for the 2-level
    # breakdown the renderer can show. Articles deeper than depth-2 still
    # count toward the higher levels but don't get their own line.
    #
    #   parts = (top, file.md)                  → top only
    #   parts = (top, sub, file.md)             → top + sub
    #   parts = (top, sub, subsub, ..., file)   → top + sub + subsub
    desc_max = cfg.get("thresholds", {}).get("description_max_len", 80)

    by_topic = defaultdict(list)                                       # topic -> [(stem, short_desc)]
    by_topic_tags = defaultdict(Counter)                               # topic -> Counter(tags)  (flat `tags` gear)
    by_topic_sub = defaultdict(lambda: defaultdict(int))
    by_topic_subsub = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    by_topic_sub_tags = defaultdict(lambda: defaultdict(Counter))      # topic -> sub -> Counter(tags)

    for ap in article_paths:
        text = read_file(ap)
        if not text:
            continue
        fm = parse_frontmatter(text)
        rel = os.path.relpath(ap, ns_abs)
        parts = Path(rel).parts
        topic = parts[0] if len(parts) > 1 else "(root)"
        stem = Path(ap).stem
        tags = fm.get("tags") if isinstance(fm.get("tags"), list) else []
        desc = (fm.get("description") or "").strip()
        by_topic[topic].append((stem, _truncate_desc(desc, desc_max)))
        for tg in tags:
            by_topic_tags[topic][tg] += 1

        if len(parts) >= 3:
            sub = parts[1]
            by_topic_sub[topic][sub] += 1
            for tg in tags:
                by_topic_sub_tags[topic][sub][tg] += 1
            if len(parts) >= 4:
                subsub = parts[2]
                by_topic_subsub[topic][sub][subsub] += 1

    # Topic summary per top-level dir, with hierarchical sub-dir breakdown and
    # tag counters (for the deterministic `tags` gear, flat and big alike).
    topics = []
    for topic, articles in sorted(by_topic.items()):
        subs = by_topic_sub.get(topic) or {}
        subsubs = by_topic_subsub.get(topic) or {}
        sub_tags = by_topic_sub_tags.get(topic) or {}
        subdir_list = []
        for sub, count in sorted(subs.items(), key=lambda kv: (-kv[1], kv[0])):
            entry = {"name": sub, "count": count,
                     "tag_counter": sub_tags.get(sub, Counter())}
            ss_dict = subsubs.get(sub) or {}
            if ss_dict:
                entry["subdirs"] = sorted(
                    [{"name": s, "count": c} for s, c in ss_dict.items()],
                    key=lambda x: (-x["count"], x["name"]),
                )
            subdir_list.append(entry)

        art_list = [{"stem": s, "short_desc": d}
                    for s, d in sorted(articles, key=lambda x: x[0])]
        flat = not subdir_list
        tag_counter = by_topic_tags.get(topic, Counter())
        if flat:
            # The whole-topic `tags` gear only earns a slot when its tag union
            # is non-empty (needs enough articles sharing tags). Tiny topics
            # (1-2 articles) have no meaningful union → skip it so demotion goes
            # full → stems → count rather than parking at an empty tag line.
            has_tags = bool(_tag_union(tag_counter, len(articles), exclude={topic}))
            chain = (["full", "stems", "tags", "count"] if has_tags
                     else ["full", "stems", "count"])
        else:
            chain = ["tags", "subcount", "count"]
        topics.append({
            "name": topic,
            "count": len(articles),
            "flat": flat,
            "chain": chain,
            "articles": art_list,                                   # flat `full`/`stems` gears
            "tag_counter": tag_counter,                             # flat `tags` gear
            "subdirs": subdir_list,                                 # big `tags`/`subcount` gears
            "explicit": _slug_explicit([a["stem"] for a in art_list]),
        })

    return {
        "namespace": namespace,
        "label": ns.get("label", namespace),
        "topics": topics,
        "total_articles": sum(t["count"] for t in topics),
    }


def _format_capability_markdown(data: dict, levels: dict) -> str:
    """Render the capability summary as a markdown block (without markers).

    Each top-level topic is rendered at the gear chosen by `_select_levels`
    (see the adaptive-rendering helpers above): flat topics step through
    full → stems → tags → count, big topics through tags → subcount → count.
    `levels` maps topic name → chain index. The fixed header, boundaries, and
    how-to footer are always emitted.
    """
    lines = []
    label = data.get("label", data["namespace"])
    lines.append(f"## KB Coverage ({label})")
    lines.append("")
    lines.append(f"Total articles: {data['total_articles']}. Topics:")
    lines.append("")
    for t in data["topics"]:
        lines.extend(_render_topic(t, levels[t["name"]]))
    lines.append("")
    for b in CAPABILITY_BOUNDARIES:
        lines.append(b)
    lines.append("")
    lines.append("How to use:")
    lines.append("- 模糊问题 → 看上面 coverage 找最像的目录，进 `<topic>/index.md` 看细目")
    lines.append("- 精确查 → `/kb <query>`")
    return "\n".join(lines)


def _inject_into_claude_md(content_block: str, claude_md_path: str) -> dict:
    """Idempotent inject between BEGIN/END markers in CLAUDE.md.
    Creates the section at end-of-file if markers don't exist.
    Returns {action: 'created' | 'updated' | 'unchanged', path}.
    """
    if not os.path.isfile(claude_md_path):
        # Don't auto-create CLAUDE.md — it's a user file. Caller should have ensured it exists.
        raise FileNotFoundError(claude_md_path)

    with open(claude_md_path, "r", encoding="utf-8") as f:
        text = f.read()

    new_section = (
        f"{CAPABILITY_BEGIN_MARKER}\n"
        f"{content_block}\n"
        f"{CAPABILITY_END_MARKER}\n"
    )

    if CAPABILITY_BEGIN_MARKER in text and CAPABILITY_END_MARKER in text:
        # Replace between markers
        begin_idx = text.index(CAPABILITY_BEGIN_MARKER)
        end_idx = text.index(CAPABILITY_END_MARKER) + len(CAPABILITY_END_MARKER)
        # Include trailing newline after end marker if present
        if end_idx < len(text) and text[end_idx] == "\n":
            end_idx += 1
        new_text = text[:begin_idx] + new_section + text[end_idx:]
        action = "updated" if new_text != text else "unchanged"
    else:
        # Append to end of file (ensure clean separator)
        if not text.endswith("\n"):
            text += "\n"
        if not text.endswith("\n\n"):
            text += "\n"
        new_text = text + new_section
        action = "created"

    if action != "unchanged":
        tmp = claude_md_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(new_text)
        os.replace(tmp, claude_md_path)

    return {"action": action, "path": claude_md_path}


def _uninject_from_claude_md(claude_md_path: str) -> dict:
    """Remove the capability section (markers + content) from CLAUDE.md."""
    if not os.path.isfile(claude_md_path):
        raise FileNotFoundError(claude_md_path)

    with open(claude_md_path, "r", encoding="utf-8") as f:
        text = f.read()

    if CAPABILITY_BEGIN_MARKER not in text or CAPABILITY_END_MARKER not in text:
        return {"action": "absent", "path": claude_md_path}

    begin_idx = text.index(CAPABILITY_BEGIN_MARKER)
    end_idx = text.index(CAPABILITY_END_MARKER) + len(CAPABILITY_END_MARKER)
    if end_idx < len(text) and text[end_idx] == "\n":
        end_idx += 1
    # Also strip the blank line we typically left before the section
    pre = text[:begin_idx].rstrip()
    post = text[end_idx:]
    new_text = (pre + "\n\n" + post).rstrip() + "\n"
    if new_text == text:
        return {"action": "unchanged", "path": claude_md_path}
    tmp = claude_md_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new_text)
    os.replace(tmp, claude_md_path)
    return {"action": "removed", "path": claude_md_path}


def _capability_target_paths(cfg: dict, override_path: str = None) -> list:
    """Resolve configured instruction targets, or one explicit CLI override.

    ``capability_targets`` was added after the original single-file behavior.
    Keeping the fallback here makes older v2 configs continue to work while
    allowing users to opt into any set of instruction files.
    """
    if override_path is not None:
        raw_targets = [{"path": override_path, "enabled": True}]
    else:
        raw_targets = cfg.get("capability_targets", DEFAULT_CAPABILITY_TARGETS)

    paths = []
    for target in raw_targets:
        if isinstance(target, str):
            path = target
            enabled = True
        else:
            path = target.get("path")
            enabled = target.get("enabled", True)
        if not enabled:
            continue
        path = os.path.abspath(os.path.expanduser(path))
        if path not in paths:
            paths.append(path)
    return paths


def _aggregate_target_action(results: list, changed_action: str = "updated") -> str:
    """Return a compact backwards-compatible action for multi-target writes."""
    actions = [r.get("action") for r in results]
    if not actions or all(a == "skipped" for a in actions):
        return "skipped"
    if all(a in {"present", "unchanged"} for a in actions):
        return "present" if "present" in actions else "unchanged"
    if all(a == "absent" for a in actions):
        return "absent"
    if all(a == "unchanged" for a in actions):
        return "unchanged"
    if all(a == "created" for a in actions):
        return "created"
    if any(a in {"created", "updated", "removed"} for a in actions):
        return changed_action
    return "partial"


def _inject_into_target(content_block: str, target_path: str) -> dict:
    """Inject into one configured target, treating absent optional files as skipped."""
    if not os.path.isfile(target_path):
        return {
            "action": "skipped",
            "path": target_path,
            "reason": "target file does not exist",
        }
    return _inject_into_claude_md(content_block, target_path)


def _uninject_from_target(target_path: str) -> dict:
    """Remove the generated section from one configured target if present."""
    if not os.path.isfile(target_path):
        return {
            "action": "skipped",
            "path": target_path,
            "reason": "target file does not exist",
        }
    return _uninject_from_claude_md(target_path)

# Template for the `# Knowledge Base` section seeded into instruction files by
# `instructions --inject`. Covers ONLY the reflective / proactive behaviors
# and sensitivity constraints that skill descriptions don't (the 5 kb
# skills' descriptions already cover triggers, namespaces, routing). Users
# are expected to edit this text after seeding — `--inject` is idempotent
# at the section-heading level (it never touches an existing `# Knowledge
# Base` section, so customizations are preserved across re-runs).
KB_INSTRUCTIONS_TEMPLATE = """# Knowledge Base

The 5 kb skills' descriptions (auto-loaded each session) already cover
triggers, namespaces, and default routing. This section adds only the
**reflective / proactive behaviors** and **sensitivity constraints** that
skill descriptions don't:

## Reflection: before answering project questions

Before answering anything project-specific, ask yourself: "Am I using actual
project knowledge or general training knowledge?" If the latter, the
`KB Coverage` section below is already in your context — use it without
re-reading any file. If still unclear, run `/kb <query>`.

## Proactive: offering `/kb-digest`

Default **NO**. Offer at most once per session, only at a natural completion
point, only when work produced something durable + reusable:

- non-obvious bug root cause
- design decision with rationale
- external system / API / contact gotcha
- multi-turn synthesized pattern
- meaningful personal progress worth recording

NEVER offer for: lookups, confirming a detail, single-pattern edits, ongoing
exploration, right after "thanks" / "好的" / "明白了" mid-flow, refactors /
renames / doc tweaks.

Phrase as ONE sentence quoting the takeaway, e.g.
「想 `/kb-digest` 把『<一句话洞见>』存进 kb 吗？」 .
If declined or ignored, don't re-offer.

If user says "save this" / "记一下" — invoke directly, no preamble.

## Team visibility — what NEVER goes to cairn

Anything `/kb-digest` writes to cairn becomes visible to ~30 teammates after
the next `kb-digest sync` push. Route to **personal** instead (and don't promote
snippets to `cairn/raw/`) when content contains:

- customer names / email addresses / PII
- undisclosed security vulnerabilities
- internal HR / personnel evaluations
- sensitive numbers (revenue, salary, confidential metrics)
"""


def cmd_instructions(cfg: dict, inject: bool, claude_md_path: str = None) -> dict:
    """Seed the `# Knowledge Base` template into configured instruction files.

    Idempotent at the section level: if a `# Knowledge Base` heading
    already exists anywhere in the file, this is a no-op — the user's
    edits (offer rule wording, custom sensitivity lists, etc.) are
    preserved across re-runs of `kb-digest setup`.

    Placement: if the capability BEGIN/END markers are already present,
    the template is inserted *right before* them so the kb-related
    sections stay contiguous. Otherwise it's appended at end of file.
    """
    results = []
    template = KB_INSTRUCTIONS_TEMPLATE.rstrip() + "\n"
    for target_path in _capability_target_paths(cfg, claude_md_path):
        if not os.path.isfile(target_path):
            results.append({
                "action": "skipped",
                "reason": "target file does not exist",
                "path": target_path,
            })
            continue

        with open(target_path, "r", encoding="utf-8") as f:
            text = f.read()

        if "# Knowledge Base" in text:
            results.append({"action": "present", "path": target_path,
                            "note": "section already exists; not modified"})
            continue

        if not inject:
            results.append({"action": "absent", "path": target_path,
                            "note": "would seed template; pass --inject to actually write"})
            continue

        if CAPABILITY_BEGIN_MARKER in text:
            # Insert before the capability marker so the kb sections stay contiguous.
            idx = text.index(CAPABILITY_BEGIN_MARKER)
            prefix = text[:idx].rstrip()
            new_text = prefix + "\n\n" + template + "\n" + text[idx:]
        else:
            # No capability marker yet — append at end of file.
            new_text = text.rstrip() + "\n\n" + template

        tmp = target_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(new_text)
        os.replace(tmp, target_path)
        results.append({"action": "created", "path": target_path})

    return {
        "action": _aggregate_target_action(results, changed_action="created"),
        "targets": results,
    }


def cmd_capability(cfg: dict, namespace: str, inject: bool, uninject: bool,
                   claude_md_path: str = None) -> dict:
    """Generate Tier 0 capability summary and update all configured targets.

    The namespace README remains a fixed in-repo target. ``--claude-md`` is a
    backwards-compatible single-target override for scripts that need it.
    """
    target_paths = _capability_target_paths(cfg, claude_md_path)
    if uninject:
        target_results = [_uninject_from_target(path) for path in target_paths]
        out = {
            "action": _aggregate_target_action(target_results, changed_action="removed"),
            "targets": target_results,
        }
        # Also uninject from the in-repo README if present
        ns = cfg["namespaces"].get(namespace) if namespace else None
        if ns:
            repo_readme = os.path.join(ns["_abs"], "README.md")
            if os.path.isfile(repo_readme):
                repo_out = _uninject_from_claude_md(repo_readme)
                out["repo_readme"] = repo_out
            else:
                out["repo_readme"] = {
                    "action": "skipped",
                    "path": repo_readme,
                    "reason": "README.md not present; create it first",
                }
        return out

    data = _gather_capability_data(cfg, namespace)
    levels = _select_levels(data["topics"], cfg.get("tier0_max_words", 1000))
    block = _format_capability_markdown(data, levels)

    if inject:
        target_results = [_inject_into_target(block, path) for path in target_paths]
        result = {
            "action": _aggregate_target_action(target_results),
            "targets": target_results,
        }
        # Also inject into <ns>/README.md so teammates see the summary
        # when browsing the repo on GitHub. Same marker mechanism.
        ns_abs = cfg["namespaces"][namespace]["_abs"]
        repo_readme = os.path.join(ns_abs, "README.md")
        if os.path.isfile(repo_readme):
            repo_result = _inject_into_claude_md(block, repo_readme)
        else:
            repo_result = {"action": "skipped", "path": repo_readme,
                           "reason": "README.md not present; create it first"}
        result["namespace"] = namespace
        result["total_articles"] = data["total_articles"]
        result["topics"] = len(data["topics"])
        result["repo_readme"] = repo_result
        return result

    # Default: return the rendered markdown block (text, not JSON)
    return {
        "namespace": namespace,
        "total_articles": data["total_articles"],
        "topics": len(data["topics"]),
        "markdown": block,
    }


# ---------------------------------------------------------------------------
# Subcommand: update-index
# ---------------------------------------------------------------------------

def _format_index_entry(stem: str, description: str, tags) -> str:
    """`- [[stem]] — description #tag1 #tag2`. Tags are optional."""
    parts = [f"- [[{stem}]]"]
    desc = (description or "").strip()
    if desc:
        parts.append(f"— {desc}")
    if tags and isinstance(tags, list):
        parts.append(" ".join(f"#{t}" for t in tags))
    return " ".join(parts).rstrip()


def _classify_index_line(line: str) -> str:
    """Classify a line of index.md: 'h1' | 'heading' | 'entry' | 'blank' | 'prose'."""
    s = line.strip()
    if not s:
        return "blank"
    if s.startswith("# "):
        return "h1"
    if s.startswith("##"):
        return "heading"
    if INDEX_ENTRY_RE.match(s) or INDEX_ENTRY_BARE_RE.match(s):
        return "entry"
    return "prose"


def _path_to_index_section(rel_path: str, namespace_dir: str) -> tuple:
    """For an article rel_path like 'cairn/projects/dashboard/foo.md', return the
    list of heading texts representing its location: ['projects', 'dashboard'].
    Articles directly under the namespace root return [].
    """
    # rel_path includes the namespace dir prefix; strip it
    parts = list(Path(rel_path).parts)
    if parts and parts[0] == namespace_dir:
        parts = parts[1:]
    # Drop the file itself
    if parts:
        parts = parts[:-1]
    return tuple(parts)


def _count_descendants(direct_counts: dict, abs_dir: str) -> int:
    """Sum direct article counts for abs_dir and every nested descendant."""
    prefix = abs_dir.rstrip("/") + os.sep
    n = direct_counts.get(abs_dir, 0)
    for d, c in direct_counts.items():
        if d.startswith(prefix):
            n += c
    return n


def _update_subdir_indexes(cfg: dict, namespace: str, dry_run: bool = False) -> list:
    """Generate per-subdir `index.md` files.

    Each subdir's index lists:
      - direct articles in that subdir (sorted by stem)
      - then a `## Subtopics` section with sub-directories shown as
        `- <name>/ (N)` (or `- <name>/ (N): <sub-sub> (n), ...` if the
        sub-dir itself has sub-sub-dirs). Mirrors the Tier 0 capability
        rendering so the format is consistent at every depth.
    """
    if namespace not in cfg["namespaces"]:
        raise ValueError(f"unknown namespace: {namespace}")
    ns = cfg["namespaces"][namespace]
    ns_abs = ns["_abs"]
    skip_dirs = _effective_skip_dirs(namespace, ns)

    # First pass: collect direct articles + child dirs per absolute directory.
    direct_articles = defaultdict(list)  # abs_dir -> [(stem, desc, tags)]
    direct_counts = {}                   # abs_dir -> int (len of direct articles)
    child_dirs = defaultdict(list)       # abs_dir -> [child_dirname]
    for root, dirnames, filenames in os.walk(ns_abs):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")
                       and not os.path.islink(os.path.join(root, d))]
        for fn in filenames:
            if not fn.endswith(".md") or fn in SKIP_FILES or os.path.islink(os.path.join(root, fn)):
                continue
            ap = os.path.join(root, fn)
            text = read_file(ap)
            if not text:
                continue
            fm = parse_frontmatter(text)
            stem = Path(ap).stem
            desc = (fm.get("description") or "").strip()
            tags = fm.get("tags") if isinstance(fm.get("tags"), list) else []
            direct_articles[root].append((stem, desc, tags))
        for d in dirnames:
            child_dirs[root].append(d)
        direct_counts[root] = len(direct_articles.get(root, []))

    for k in direct_articles:
        direct_articles[k].sort(key=lambda t: t[0])

    results = []
    candidate_dirs = sorted(set(direct_articles.keys()) | set(child_dirs.keys()))
    for abs_dir in candidate_dirs:
        if os.path.realpath(abs_dir) == os.path.realpath(ns_abs):
            continue  # the namespace-root index is cmd_update_index's job
        articles = direct_articles.get(abs_dir, [])
        # Only list child dirs that actually have content (direct or nested).
        kids = []
        for d in sorted(child_dirs.get(abs_dir, [])):
            child_abs = os.path.join(abs_dir, d)
            child_total = _count_descendants(direct_counts, child_abs)
            if child_total == 0:
                continue
            kids.append((d, child_abs, child_total))
        if not articles and not kids:
            continue

        idx_path = os.path.join(abs_dir, "index.md")
        dir_name = os.path.basename(abs_dir.rstrip("/"))
        out_lines = [f"# {dir_name}", ""]

        if articles:
            for stem, desc, tags in articles:
                out_lines.append(_format_index_entry(stem, desc, tags))

        if kids:
            if articles:
                out_lines.append("")
            out_lines.append("## Subtopics")
            for kname, kabs, ktotal in kids:
                # Show grandchild counts inline if any, otherwise just total.
                grandkids = []
                for gd in sorted(child_dirs.get(kabs, [])):
                    gd_abs = os.path.join(kabs, gd)
                    gd_total = _count_descendants(direct_counts, gd_abs)
                    if gd_total > 0:
                        grandkids.append((gd, gd_total))
                if grandkids:
                    gk_summary = ", ".join(f"{n} ({c})" for n, c in grandkids)
                    out_lines.append(f"- {kname}/ ({ktotal}): {gk_summary}")
                else:
                    out_lines.append(f"- {kname}/ ({ktotal})")

        new_content = "\n".join(out_lines).rstrip() + "\n"

        existing = read_file(idx_path) if os.path.isfile(idx_path) else ""
        if existing == new_content:
            results.append({"path": idx_path, "action": "unchanged",
                            "articles": len(articles), "child_dirs": len(kids)})
            continue
        if dry_run:
            results.append({"path": idx_path, "action": "would_write",
                            "articles": len(articles), "child_dirs": len(kids),
                            "preview": new_content})
            continue
        tmp = idx_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(new_content)
        os.replace(tmp, idx_path)
        results.append({"path": idx_path,
                        "action": "created" if not existing else "updated",
                        "articles": len(articles), "child_dirs": len(kids)})
    return results


def _section_count(section: tuple, articles_by_section: dict) -> int:
    """Total articles in `section` and all its descendant sections."""
    n = 0
    plen = len(section)
    for sec, arts in articles_by_section.items():
        if len(sec) >= plen and sec[:plen] == section:
            n += len(arts)
    return n


def cmd_update_index(cfg: dict, namespace: str, dry_run: bool = False,
                     recursive: bool = False) -> dict:
    """Regenerate <vault>/<ns>/index.md from scratch (preserving only the H1).

    Headings get article-count suffixes, e.g. `## services (117)`. Sibling
    sections under the same parent share the same parent heading (no
    duplicate `## services` blocks). Sections with zero articles (e.g. left
    over from a directory reorg) are not emitted.

    With `recursive=True`, also regenerates each subdir's index.md (see
    `_update_subdir_indexes`).
    """
    if namespace not in cfg["namespaces"]:
        raise ValueError(f"unknown namespace: {namespace}")
    ns = cfg["namespaces"][namespace]
    ns_abs = ns["_abs"]
    idx_path = os.path.join(ns_abs, "index.md")
    namespace_dirname = ns["path"]

    # Gather articles under this namespace
    skip_map = build_skip_map(cfg)
    article_paths = find_articles([ns_abs], skip_map)
    articles_by_section = defaultdict(list)  # section_tuple -> [(stem, desc, tags)]
    for ap in article_paths:
        text = read_file(ap)
        if not text:
            continue
        fm = parse_frontmatter(text)
        rel = os.path.relpath(ap, os.path.dirname(ns_abs.rstrip("/")))
        stem = Path(ap).stem
        desc = fm.get("description", "") or ""
        tags = fm.get("tags") if isinstance(fm.get("tags"), list) else []
        section = _path_to_index_section(rel, namespace_dirname)
        articles_by_section[section].append((stem, desc, tags))

    for k in articles_by_section:
        articles_by_section[k].sort(key=lambda t: t[0])

    # Preserve existing H1 if present; otherwise synthesize.
    existing = read_file(idx_path) if os.path.isfile(idx_path) else ""
    h1 = None
    for line in existing.split("\n"):
        s = line.strip()
        if s.startswith("# ") and not s.startswith("## "):
            h1 = s
            break
    if h1 is None:
        h1 = f"# {ns.get('label', namespace)} Index"

    out_lines = [h1, ""]

    # Root-level (section == ()) articles emit first, directly under H1.
    if () in articles_by_section:
        for stem, desc, tags in articles_by_section[()]:
            out_lines.append(_format_index_entry(stem, desc, tags))

    # Walk non-root sections in sorted order. Track heading stack so siblings
    # share their parent heading instead of re-emitting it each time.
    prev_path: tuple = ()
    for section in sorted(s for s in articles_by_section if s):
        # Determine common prefix with previously-emitted path.
        common = 0
        while (common < len(prev_path) and common < len(section)
               and prev_path[common] == section[common]):
            common += 1
        # Emit headings for the suffix that's new.
        for i in range(common, len(section)):
            level = i + 2  # ## at depth 0, ### at depth 1, ...
            partial = section[: i + 1]
            cnt = _section_count(partial, articles_by_section)
            # Blank line separator before each new top-level heading (and
            # before any heading except the very first emission).
            if out_lines[-1] != "":
                out_lines.append("")
            out_lines.append(f"{'#' * level} {section[i]} ({cnt})")
        # Emit this section's direct articles.
        for stem, desc, tags in articles_by_section[section]:
            out_lines.append(_format_index_entry(stem, desc, tags))
        prev_path = section

    new_content = "\n".join(out_lines).rstrip() + "\n"

    if dry_run:
        result = {
            "namespace": namespace,
            "path": idx_path,
            "dry_run": True,
            "before_lines": existing.count("\n") if existing else 0,
            "after_lines": new_content.count("\n"),
            "articles_total": sum(len(v) for v in articles_by_section.values()),
            "sections_covered": len(articles_by_section),
            "preview": new_content,
        }
        if recursive:
            result["subdir_indexes"] = _update_subdir_indexes(cfg, namespace, dry_run=True)
        return result

    # Atomic write of namespace-root index
    tmp = idx_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new_content)
    os.replace(tmp, idx_path)
    result = {
        "namespace": namespace,
        "path": idx_path,
        "written": True,
        "articles_total": sum(len(v) for v in articles_by_section.values()),
        "sections_covered": len(articles_by_section),
    }
    if recursive:
        result["subdir_indexes"] = _update_subdir_indexes(cfg, namespace, dry_run=False)
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _parse_namespaces_arg(value: str) -> list:
    if not value:
        return None
    return [v.strip() for v in value.split(",") if v.strip()]


def _quiet_summary(command: str, result: dict) -> dict:
    """Collapse verbose command output to a one-line summary for --quiet.

    The full dict drives side effects inside the cmd_* functions; --quiet only
    trims what gets printed (and thus what an agent loads into context). The
    recursive update-index / capability outputs are tens of KB of per-subdir
    state that callers never read — this keeps digest/tidy/sync cheap.
    """
    if not isinstance(result, dict):
        return result
    if command == "update-index":
        subs = result.get("subdir_indexes") or []
        changed = [s for s in subs if s.get("action") not in ("unchanged", None)]
        return {
            "namespace": result.get("namespace"),
            "written": result.get("written"),
            "articles_total": result.get("articles_total"),
            "subdir_changed": len(changed),
        }
    if command == "capability":
        return {
            "action": result.get("action"),
            "namespace": result.get("namespace"),
            "total_articles": result.get("total_articles"),
        }
    return result


def main():
    parser = argparse.ArgumentParser(
        description="KB Tools — metadata extraction, lint, and index regeneration "
        "for Markdown knowledge bases (Obsidian-compatible). Reads $KB_CONFIG_PATH or ~/.kb-digest/kb-config.json.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_config = sub.add_parser("config", help="Inspect or validate kb-config.json")
    p_config.add_argument("--get", help="Dotted path to a config value (e.g. vault_path, namespaces.cairn.path)")
    p_config.add_argument("--paths", action="store_true", help="Output {namespace: abs_path} JSON")
    p_config.add_argument("--validate", action="store_true", help="Exit 0 if valid, 2 otherwise")

    p_doctor = sub.add_parser("doctor", help="Validate full kb runtime")

    p_meta = sub.add_parser("meta", help="Extract article metadata as JSON (utility/inventory; not part of the normal /kb search or /kb-digest flow)")
    p_meta.add_argument("--namespace", help="Comma-separated namespaces (default: all)")
    p_meta.add_argument("dirs", nargs="*", help="(legacy) directories to scan; --namespace is preferred")

    p_lint = sub.add_parser("lint", help="Run structural checks")
    p_lint.add_argument("--namespace", help="Comma-separated namespaces (default: all)")
    p_lint.add_argument("--deep", action="store_true", help="Include content-level checks")
    p_lint.add_argument("dirs", nargs="*", help="(legacy) directories to scan; --namespace is preferred")

    p_idx = sub.add_parser("update-index", help="Regenerate index.md from article frontmatter")
    p_idx.add_argument("--namespace", required=True, help="Namespace to update (e.g. cairn, personal)")
    p_idx.add_argument("--dry-run", action="store_true", help="Show preview without writing")
    p_idx.add_argument("--recursive", action="store_true",
                       help="Also regenerate per-subdirectory index.md files (Tier 1)")
    p_idx.add_argument("--quiet", action="store_true",
                       help="Print a one-line summary instead of full per-subdir JSON")

    p_who = sub.add_parser("who", help="Find articles where a handle appears in owners / contacts")
    p_who.add_argument("--handle", required=True, help="Handle / display name to look up (case-insensitive)")
    p_who.add_argument("--namespace", help="Comma-separated namespaces to search (default: all)")
    p_who.add_argument("--case-sensitive", action="store_true",
                       help="Match handle exactly (default: case-insensitive)")

    p_inst = sub.add_parser(
        "instructions",
        help="Seed the `# Knowledge Base` template into configured instruction files",
    )
    p_inst.add_argument("--inject", action="store_true",
                        help="Append the template if `# Knowledge Base` heading is absent")
    p_inst.add_argument("--claude-md", default=None,
                        help="Override configured targets with one instruction file")

    p_cap = sub.add_parser(
        "capability",
        help="Generate Tier 0 capability summary; optionally inject into configured instruction files",
    )
    p_cap.add_argument("--namespace", default=None,
                       help="Namespace to summarize (default: first shareable namespace)")
    p_cap.add_argument("--inject", action="store_true",
                       help="Write the summary between BEGIN/END markers in configured files")
    p_cap.add_argument("--uninject", action="store_true",
                       help="Remove the summary section from configured files")
    p_cap.add_argument("--claude-md", default=None,
                       help="Override configured targets with one instruction file")
    p_cap.add_argument("--quiet", action="store_true",
                       help="Print a one-line summary instead of full JSON")

    p_week = sub.add_parser("week-info", help="Current week info for a monthly weekly file")
    p_week.add_argument("file", help="Path to weekly file")

    args = parser.parse_args()

    if args.command == "config":
        result = cmd_config(args)
    elif args.command == "doctor":
        result = cmd_doctor()
        # doctor exits non-zero on failure so callers can branch in shell
        json.dump(result, sys.stdout, ensure_ascii=False, separators=(",", ":"))
        sys.stdout.write("\n")
        sys.exit(0 if result.get("ok") else 1)
    elif args.command == "meta":
        cfg = load_config()
        if args.dirs and not args.namespace:
            # legacy path-based (still supported for back-compat)
            print("Warning: positional dirs are deprecated; use --namespace", file=sys.stderr)
            results = []
            for d in args.dirs:
                d = os.path.expanduser(d)
                articles = find_articles([d])
                for path in articles:
                    entry = scan_article(path, d)
                    if entry:
                        results.append(entry)
            results.sort(key=lambda x: x["path"])
            result = results
        else:
            result = cmd_meta(cfg, _parse_namespaces_arg(args.namespace))
    elif args.command == "lint":
        cfg = load_config()
        if args.dirs and not args.namespace:
            print("Warning: positional dirs are deprecated; use --namespace", file=sys.stderr)
            # For legacy callers, map dirs back to a synthetic namespace list by
            # finding which configured namespace each dir matches.
            ns_match = []
            for d in args.dirs:
                d_abs = os.path.abspath(os.path.expanduser(d))
                for ns_name, ns in cfg["namespaces"].items():
                    if os.path.abspath(ns["_abs"]) == d_abs:
                        ns_match.append(ns_name)
                        break
            result = cmd_lint(cfg, ns_match or None, deep=args.deep)
        else:
            result = cmd_lint(cfg, _parse_namespaces_arg(args.namespace), deep=args.deep)
    elif args.command == "update-index":
        cfg = load_config()
        result = cmd_update_index(cfg, args.namespace, dry_run=args.dry_run,
                                  recursive=args.recursive)
    elif args.command == "who":
        cfg = load_config()
        result = cmd_who(cfg, args.handle,
                         namespaces=_parse_namespaces_arg(args.namespace),
                         case_sensitive=args.case_sensitive)
    elif args.command == "instructions":
        cfg = load_config()
        result = cmd_instructions(cfg, inject=args.inject,
                                  claude_md_path=args.claude_md)
    elif args.command == "capability":
        cfg = load_config()
        ns_name = args.namespace
        if not ns_name:
            for n, ns in cfg["namespaces"].items():
                if ns.get("shareable"):
                    ns_name = n
                    break
            if not ns_name:
                print("no shareable namespace found; pass --namespace explicitly", file=sys.stderr)
                sys.exit(2)
        result = cmd_capability(cfg, ns_name,
                                inject=args.inject,
                                uninject=args.uninject,
                                claude_md_path=(os.path.expanduser(args.claude_md)
                                                 if args.claude_md else None))
    elif args.command == "week-info":
        result = cmd_week_info(args.file)
    else:
        parser.print_help()
        sys.exit(1)

    if getattr(args, "quiet", False):
        result = _quiet_summary(args.command, result)
    json.dump(result, sys.stdout, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
