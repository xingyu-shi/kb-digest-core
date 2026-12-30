<div align="center">

# kb-digest-core

**Compounding long-term memory for your AI coding agents — stored as clean Markdown that humans love to read and agents search in milliseconds.**

[![Python >= 3.11](https://img.shields.io/badge/python-%3E%3D3.11-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib)-059669)](#why-developers-switch-to-kb-digest-core)
[![Platforms](https://img.shields.io/badge/platforms-macOS%20%7C%20Linux%20%7C%20Windows-475569)](#get-running-in-30-seconds)
[![Homebrew Tap](https://img.shields.io/badge/homebrew-xingyu--shi%2Ftap-FBB040?logo=homebrew&logoColor=white)](#get-running-in-30-seconds)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**English** | [简体中文](README.zh-CN.md)

[See It in Action](#see-it-in-action) · [Quick Start](#get-running-in-30-seconds) · [Commands](#everyday-commands) · [How It Works](#how-it-works) · [Numbers](#proven-numbers) · [Docs](#documentation)

</div>

---

## Stop Re-Explaining Your Own Codebase

You spend 40 minutes tracking down a subtle bug with Claude Code. Tomorrow you open Codex — or a fresh tab — and it has total amnesia. Meanwhile, your sharpest architectural decisions and debugging gotchas stay buried inside dead chat logs spread across four different agents.

**Code normally. `kb-digest-core` turns those sessions into living documentation automatically — so every agent remembers tomorrow what you solved today.**

1. **Code normally** across Pi, Codex, Claude Code, or Antigravity.
2. **Distills automatically** in the background — reading existing articles first, patching the right page instead of duplicating it, and keeping secrets out of shared docs.
3. **Every agent remembers** via instant local search or citation-verified answers, while you read and edit the exact same plain Markdown files.

## Why Developers Switch to `kb-digest-core`

- **Dual-readable Markdown, zero lock-in** — Plain `.md` files with YAML frontmatter and `[[wikilinks]]`. Browse and edit them in Obsidian, VS Code, Logseq, or Git PRs. No opaque cloud memory, no vector DB to babysit.
- **Compounding knowledge, not append-only noise** — Read-before-edit checks and anti-duplication gates fold new findings into existing docs (**-83%** unnecessary new files, **-51%** redundant writes) instead of dumping raw chat transcripts into a graveyard folder.
- **Safe enough for shared team KBs** — Redacts secrets before LLM calls, splits private notes (`personal/`) from shared docs (`cairn/`) with an independent fail-closed safety critic, and records every edit as a diffable monthly SQLite audit trail.
- **Zero dependencies, works with every agent** — Pure Python `>= 3.11` standard library (`0` third-party packages). Runs locally on macOS, Linux, and Windows, or embeds directly into a shared team chat gateway with folder-level RBAC.

## See It in Action

```bash
# 1. Background ticks quietly keep your KB up to date
$ kb-digest status
KB Digest Status: ACTIVE — full
Queue: due=0  up_to_date=12  pending_pub=0  audit_months=2026-12
Activity:
  Today:   1 created, 3 updated (4 runs)
  Last 7d: 4 created, 11 updated

# 2. Instant ~27ms local lookup — zero LLM calls
$ kb-digest search "retry backoff limit" --mode fast --scope all

# 3. Synthesize a grounded answer (every citation is verified against articles actually read)
$ kb-digest search "why did queue retries pause?" --mode answer --scope all --agent-runtime pi

# 4. Pull only the relevant sections from a long reference doc
$ kb-digest read "cairn:projects/payments/retries.md" --focus "backoff" --budget 4000
```

## Get Running in 30 Seconds

### Homebrew (macOS / Linux — Recommended)

```bash
brew tap xingyu-shi/tap https://github.com/xingyu-shi/homebrew-tap.git
brew install xingyu-shi/tap/kb-digest
kb-digest setup
```

Upgrade anytime:

```bash
brew update && brew upgrade xingyu-shi/tap/kb-digest
```

### From Source (macOS / Linux / Windows)

```bash
git clone https://github.com/xingyu-shi/kb-digest-core.git
cd kb-digest-core
python3 -m kb_digest_core.cli setup
```

The interactive **6-step arrow-key setup wizard** auto-migrates legacy v1 configs (with a `.v1.bak` backup), detects installed agents and LLM runtimes, installs the `kb` and `kb-digest` skills plus a `kb-digest` CLI shim, and optionally enables a 5-minute background schedule.

## Supported Ecosystem

| Area | Supported |
|---|---|
| **Coding Agents** | Pi Agent, OpenAI Codex, Claude Code, Antigravity, plus custom session JSON (`manual`) |
| **Runtimes & Backends** | `auto`, `pi` (`pi-rpc`), `openai` (`openai-compat`), `claude` (`claude-cli`), `codex` (`codex-cli`), and host adapters (e.g. PydanticAI) |
| **Bundled Skills** | `kb` (search & index tooling) and `kb-digest` (on-demand session digest) |
| **Knowledge Format** | Plain Markdown + YAML frontmatter + `[[wikilinks]]` — works with Obsidian, VS Code, Logseq, Git, or any editor |
| **Outputs** | Shared team KB (`cairn/`), private notes (`personal/`), task board (`tasks/`), monthly logs (`weekly/`), learning & profile notes |
| **Scheduling** | macOS `LaunchAgent`, Windows Task Scheduler (`schtasks`), Linux `cron` / `systemd` templates |

## Everyday Commands

```bash
# Search & read
kb-digest search "<query>" --mode fast --scope all
kb-digest search "<query>" --mode rerank --terms alias1 alias2 --agent-runtime auto
kb-digest search "<query>" --mode answer --scope all --agent-runtime pi
kb-digest read "cairn:path/to/article.md" --focus "<query>" --budget 4000

# Sync, tidy & summaries
kb-digest sync --remote <git-url>       # Configure cairn/ git remote on demand & merge conflicts
kb-digest tidy --dry-run --deep         # Check links, index drift & optional LLM review
kb-digest tidy                          # Safely auto-fix index drift
kb-digest growth-summary --months 2026-11 2026-12

# Operations & audit
kb-digest status                        # Exact due/up_to_date queue, activity & model routing
kb-digest doctor                        # 13-point health check
kb-digest audit --since 7d --diff       # Monthly audit trail with unified diffs
kb-digest enable                        # Resume background runs (or `disable` while keeping cursors)
kb-digest retry --all-paused            # Retry sessions paused after repeated failures
kb-digest install --interval 300        # Install or refresh background schedule
```

## How It Works

![kb-digest-core Architecture](docs/architecture.svg)

1. **Capture & Redact** — Discovers idle or long-running sessions across enabled agents, redacts secrets deterministically, and slices only uncovered turns via prefix-hash windows.
2. **Read-Before-Edit Digest** — A bounded agent explores existing articles, proposes targeted edits or gated creates, and validates every change against deterministic edit guards (plus optional zero-LLM task and weekly updates).
3. **Independent Safety Critic** — A clean-context, fail-closed review guards every shared `cairn/` write, diverting sensitive or uncertain items to `personal/` (or skipping them in team-only hosts).
4. **Hybrid Search & Audit** — Serves instant lexical hits or bounded two-phase exploration with verified citations, logging every write in monthly WAL SQLite audit databases.

Open [`docs/architecture.html`](docs/architecture.html) locally in a browser for an interactive flow explorer, or see [`docs/HANDBOOK.md`](docs/HANDBOOK.md) for full configuration and troubleshooting.

## Proven Numbers

Measured on `2026-12-29` (frontier flash model, `pi`, `low` thinking):

| Metric | Result | Context |
|---|---|---|
| **Local search latency** | **~27 ms** | `--mode fast`, zero LLM calls |
| **Cross-lingual search Hit@1** | **100.0% (15/15)** | 492-article Markdown KB, 66.6% prompt cache read |
| **Grounded citation accuracy** | **100.0% (12/12)** | 95.6% context compression, **0 / 8** out-of-KB false positives |
| **Cross-lingual recall (P50)** | **100.0% (5.45s)** | 492-article Markdown KB |
| **Existing-article `UPDATE` accuracy** | **78.7% (74/94)** | **+14.9 pp** vs. 5-stage workflow across 47 sessions (`90.4%` practical) |
| **Less noise & lower cost** | **-83%** new files · **-51%** writes | **-73.7%** uncached tokens · **4.05×** faster (`37.3s` avg, `0/47` errors) |

## Documentation

| Document | Contents |
|---|---|
| [README.zh-CN.md](README.zh-CN.md) | Simplified Chinese README |
| [docs/HANDBOOK.md](docs/HANDBOOK.md) | Architecture deep dive, configuration reference, doctor checks & troubleshooting (Chinese) |
| [docs/architecture.svg](docs/architecture.svg) · [中文版](docs/architecture.zh-CN.svg) | Static 4-layer architecture diagram |
| [docs/architecture.html](docs/architecture.html) · [中文版](docs/architecture.zh-CN.html) | Offline interactive trigger-path explorer (open locally in a browser) |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development rules, tests, downstream vendored sync & Homebrew release automation |
| [evals/README.md](evals/README.md) | Evaluation suite layout (`evals/local/` stays gitignored) |

## Contributing

Contributions, issues, and doc improvements are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) to get started.

## License

MIT © 2026 xingyu-shi. See [LICENSE](LICENSE) for details.
