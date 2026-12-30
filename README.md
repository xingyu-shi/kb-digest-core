# kb-digest-core

Unified, model-agnostic, stdlib-only (`Python >=3.11`, zero third-party dependencies) autonomous Knowledge Base digest & search core for macOS, Linux, and Windows.

Maintains **one single core** (`31` Python modules under `kb_digest_core/` + `2` bundled KB skills under `skills/`: `kb`, `kb-digest`; legacy `kb-setup` / `kb-sync` / `kb-tidy` are consolidated into the `kb-digest` CLI) powering both:

1. **Local Multi-Agent Personal + Team KB Digest** (`pi`, `codex`, `claude`, `antigravity` → standalone `~/.kb-digest/` home, Obsidian `cairn/` + `personal/`, Kanban `tasks/active.md` & `done/`, `weekly/YYYY-MM.md`, `learning/`, `profile/`, `growth-summary`)
2. **Team Gateway Lifecycle Digest** (vendored mirror with SHA-256 `_VENDOR_MANIFEST.json`, excluding `skills/` → `confirmed` / `open/tasks` 4-state / `open/discussions` / `archive` + folder RBAC + anti bot-echo + monthly WAL SQLite audit)

## Highlights

- **Constrained 2-Phase Agentic Digest (Sole Unified Digest Engine)**: Legacy workflow compilation, `STAGE0_EXTRACT_PROMPT`, `TASK_RECONCILE_PROMPT`, and obsolete stages (`extract`, `edit`, `reconcile`) have been removed. Phase A runs a single-pass bounded tool loop (`ToolRegistry` with 7 KB tools + optional `stage_task_events` / `stage_trajectory_signals` + pluggable `extra_tools`, Read-Before-Edit, 7 immediate edit guards with self-repair, Anti-Over-Creation HOLD, `cairn:` Top-2 unread candidate gate, optional `require_human_new_evidence`). Phase B runs an independent Fail-Closed `cairn:` Critic (`stage="critic"`, including `STAGE4_SANITIZE_PROMPT`) in a clean context. Non-KB ledgers (`tasks`, `weekly`, `learning_profile`, `contacts_owners`) are rendered by deterministic Python compilers (`task_compiler.py` AST, `trajectory_compiler.py` templates) with **0** extra Stage 0 or `reconcile` LLM calls.
- **Pluggable Native `AgentRuntime` (`json-loop` retired) & Cross-Platform `KBStore`**: Every runtime (`auto`, `pi`, `openai`, `claude`, `codex`, plus host adapters such as `PydanticAIAgentRuntime`) implements both native tool sessions (`run_tool_session` / `arun_tool_session`) and single-turn JSON completion (`complete_json` / `acomplete_json`) across `pi-rpc`, `openai-compat`, `claude-cli`, and `codex-cli` (`AF_UNIX` on POSIX, `127.0.0.1` loopback TCP with 192-bit HMAC token on Windows). `OpenAINativeAgentRuntime` adds pure-stdlib `async`, 429/5xx `Retry-After` backoff, and multimodal tool-image observations (`image_url`). Atomic `sha256` / `rev:N` concurrency control via `KBStore`.
- **Unified `CriticPolicy` & `WorkItem` State Machine (Paradigm A)**: Shared fail-closed `critic.py` (`LOCAL_CAIRN_CRITIC_POLICY` divert vs `TEAM_SHARED_CRITIC_POLICY` reject + async `aevaluate_critic_verdicts`) and shared `work_items.py` domain state rules (delegation ≠ completion, explicit completion evidence, bidirectional state mapping) while keeping each host's preferred Markdown projection (`personal/tasks/active.md` vs `open/tasks/<slug>.md`).
- **Unified Agent Tool Session & ReAct Search**: Both write-side `agent_digest.py` and read-side `search_engine.py` (`kb_search` / `akb_search`) share **one** `run_agent_tool_session` / `arun_agent_tool_session` engine (`agent_runtime.py`) and **one** canonical set of KB exploration `ToolSpec`s (`LIST_FOLDER_TOOL_SPEC`, `SEARCH_IN_KB_TOOL_SPEC`, `READ_ARTICLE_TOOL_SPEC`). `--mode fast` (~27ms, 0 LLM, 3-Field BM25F + Section Max-P + 1-hop `[[wikilink]]`); `--mode rerank` / `answer` run Phase 1 unanchored bounded ReAct (paginated `list_folder` 50/page + auto-expand + size hints) followed by Phase 2 same-session BM25F delta fusion (`terminate=False` continuation, dynamic `SEARCH_PHASE2_TOOL_REGISTRY`, `Top-16`, KV cache 62–78%) and post-grounding guards (`citations ⊆ already_read`).
- **Built-in Maintenance & Defaults (`maintenance.py`)**: `kb-digest setup` auto-detects and migrates v1 `kb-config.json` → v2 (with `.v1.bak` backup), prunes managed copies of retired skills (`kb-setup`, `kb-sync`, `kb-tidy`), and defaults `agent_digest` thinking to `medium` (recommending `high` for DeepSeek models). `kb-digest sync` configures the `cairn/` git remote on demand (`--remote`) with LLM 3-way conflict merge; `kb-digest tidy` wraps `lint`, safe `update-index` fixes, and optional `--deep` LLM review.

## Docs & Diagrams

![kb-digest-core Architecture](docs/architecture.svg)

- [docs/HANDBOOK.md](docs/HANDBOOK.md) — Architecture, Supported Matrix, Setup/Sync/Uninstall Guide, Doctor Checks & Troubleshooting
- [docs/architecture.svg](docs/architecture.svg) — Static architecture & trigger panorama SVG
- [docs/architecture.html](docs/architecture.html) — Offline interactive trigger-path explorer (zero CDN — open locally in a browser, e.g. `open docs/architecture.html`; GitHub file views show raw HTML source)
- [evals/README.md](evals/README.md) — Evaluation suite layout

## Quick Start

```bash
# 1. Run unit tests (stdlib only, Python >=3.11, zero pip/uv installs needed)
python3 -B -W error -m unittest discover -s tests -v

# 2. Interactive 6-step setup wizard (arrow-key TUI, installs skills & CLI shim, default mode=full)
python3 -m kb_digest_core.cli setup

# 3. Daily ops (once CLI shim ~/.local/bin/kb-digest is on PATH)
kb-digest doctor
kb-digest status
kb-digest enable            # or `kb-digest disable` to pause while keeping cursors
kb-digest config show       # or `kb-digest config set <key> <value>`
kb-digest agents list       # or `kb-digest agents install|remove <agent>`
kb-digest retry --all-paused
kb-digest sync [--remote <url>] [--dry-run] [--no-push]
kb-digest tidy [--dry-run] [--deep]
kb-digest audit --since 7d --diff
kb-digest audit --id 42 --diff

# 4. Search & focused read
kb-digest search "<query>" --mode fast --scope all
kb-digest search "<query>" --mode rerank --terms alias1 alias2 --agent-runtime auto
kb-digest search "<query>" --mode answer --scope all --agent-runtime pi
kb-digest read "cairn:path/to/article.md" --focus "<query>" --budget 4000

# 5. Optional background schedule (macOS LaunchAgent / Windows schtasks / Linux cron template)
kb-digest install --interval 300 --dry-run
kb-digest install --interval 300

# 6. Sync verified vendored mirror into a downstream repository (31 .py files, excludes skills/)
python3 scripts/sync_vendor.py /path/to/downstream/plugins/_shared/kb_digest_core
python3 scripts/sync_vendor.py /path/to/downstream/plugins/_shared/kb_digest_core --check

# 7. Homebrew Tap (macOS / Linux)
brew tap xingyu-shi/tap https://github.com/xingyu-shi/homebrew-tap.git
brew install xingyu-shi/tap/kb-digest
brew update && brew upgrade xingyu-shi/tap/kb-digest
# Release a new version locally (tags kb-digest-core, updates Formula, pushes both):
python3 scripts/release_homebrew.py <version>
# Or push a `v*` tag to trigger `.github/workflows/release-homebrew.yml` (requires `HOMEBREW_TAP_TOKEN` secret in the `Homebrew-Tap` environment with Contents: Read and write on `xingyu-shi/homebrew-tap`).
```

## Benchmarks (2026-12-29)

- **Write-side** (47 sessions: `holdout21` + untouched `blind26`, frontier flash model, `pi`, `low`, vs removed 5-stage workflow): `47/47` 0 errors / 0 repairs; strict `UPDATE` `60/94 (63.8%)` → **`74/94 (78.7%, +14.9 pp)`** (`85/94 = 90.4%` practical); writes `116` → `57 (-51%)`; unnecessary creates `12` → `2 (-83%)`; uncached tokens `-73.7%`; avg latency `151.0s` → **`37.3s (4.05× faster)`**.
- **Read-side** (492-doc real KB, v3b): `S1` cross-lingual Hit@1 `100.0% (15/15, cache 66.6%)`; `S2` negative FP `0/8`; `S3` Answer Grounding `100.0% (12/12, 95.6% compression)`; `S4b` `100.0% (P50 5.45s)`.
