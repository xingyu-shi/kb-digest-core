<div align="center">

# kb-digest-core

**Turn your AI coding sessions into a human-readable, agent-searchable Markdown knowledge base — automatically, locally, with zero dependencies.**

[![Python >= 3.11](https://img.shields.io/badge/python-%3E%3D3.11-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Dependencies: Zero](https://img.shields.io/badge/dependencies-zero%20(stdlib)-059669)](#why-kb-digest-core)
[![Platforms](https://img.shields.io/badge/platforms-macOS%20%7C%20Linux%20%7C%20Windows-475569)](#quick-start)
[![Homebrew Tap](https://img.shields.io/badge/homebrew-xingyu--shi%2Ftap-FBB040?logo=homebrew&logoColor=white)](#quick-start)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**English** | [简体中文](README.zh-CN.md)

[Quick Start](#quick-start) · [How It Works](#how-it-works) · [Commands](#everyday-commands) · [Benchmarks](#benchmarks) · [Docs](#documentation) · [Contributing](#contributing)

</div>

---

## Why `kb-digest-core`?

Valuable engineering decisions, debugging gotchas, and architecture notes get buried inside hundreds of AI coding chats every week. Copying them out manually does not scale; dumping raw transcripts into notes turns a wiki into noise.

`kb-digest-core` watches your coding sessions in the background, reads existing notes before editing, filters sensitive details into private scope, and compiles concise, cross-linked Markdown into a plain-file knowledge base — built both for humans to read and edit (in Obsidian, VS Code, Logseq, Git, or any Markdown tool) and for AI agents to search and synthesize grounded answers.

- **Zero dependencies, truly cross-platform**: Pure Python `>= 3.11` standard library. No `pip`, no `uv`, no vector database, no Docker required on macOS, Linux, or Windows.
- **Works across your coding agents**: Discovers sessions from Pi, OpenAI Codex, Claude Code, and Antigravity, and installs the `kb` and `kb-digest` skills directly into the agents you pick.
- **Updates instead of duplicating**: Enforces read-before-edit checks and duplicate-creation gates so knowledge stays consolidated in existing articles instead of fragmenting into dozens of near-duplicate stubs.
- **Privacy & safety built in**: Redacts secrets before LLM calls, separates team-shareable knowledge (`cairn/`) from private notes (`personal/`) with an independent fail-closed safety critic, and protects concurrent edits with optimistic version checks.
- **Fast hybrid search with grounded answers**: Millisecond local lexical search (`--mode fast`) plus optional multi-turn agent exploration (`--mode rerank` / `--mode answer`) where every citation is verified against articles actually read.
- **One core, local and team ready**: Runs standalone on a developer laptop or embeds cleanly into a shared team chat gateway with folder-level RBAC and monthly audit logs.

## Supported Ecosystem

| Area | Supported |
|---|---|
| **Coding Agents** | Pi Agent, OpenAI Codex, Claude Code, Antigravity, plus custom session JSON (`manual`) |
| **Agent Runtimes & LLM Backends** | `auto`, `pi` (`pi-rpc`), `openai` (`openai-compat`), `claude` (`claude-cli`), `codex` (`codex-cli`), and host adapters (e.g. PydanticAI) |
| **Bundled Skills** | `kb` (search & index tooling) and `kb-digest` (on-demand session digest) |
| **Knowledge Format** | Plain Markdown + YAML frontmatter + `[[wikilinks]]` — no lock-in (works with Obsidian, VS Code, Logseq, Git, or any editor) |
| **Knowledge Outputs** | Shared team KB (`cairn/`), private notes (`personal/`), task board (`tasks/`), monthly weekly logs (`weekly/`), learning & profile notes |
| **Background Scheduling** | macOS `LaunchAgent`, Windows Task Scheduler (`schtasks`), Linux `cron` / `systemd` templates |

## Quick Start

### Homebrew (macOS / Linux — Recommended)

```bash
brew tap xingyu-shi/tap https://github.com/xingyu-shi/homebrew-tap.git
brew install xingyu-shi/tap/kb-digest
kb-digest setup
```

To upgrade later:

```bash
brew update && brew upgrade xingyu-shi/tap/kb-digest
```

### From Source (macOS / Linux / Windows)

```bash
git clone https://github.com/xingyu-shi/kb-digest-core.git
cd kb-digest-core
python3 -m kb_digest_core.cli setup
```

The interactive **6-step arrow-key setup wizard** auto-migrates legacy v1 `kb-config.json` files (with a `.v1.bak` backup), detects installed agents and LLM runtimes, installs the `kb` and `kb-digest` skills plus a `kb-digest` launcher shim, and optionally registers a 5-minute background schedule.

## Everyday Commands

### Search & Focused Read

```bash
# Instant local search (~27ms, zero LLM calls)
kb-digest search "<query>" --mode fast --scope all

# Multi-turn agentic rerank with optional aliases
kb-digest search "<query>" --mode rerank --terms alias1 alias2 --agent-runtime auto

# Grounded answer synthesis with verified citations
kb-digest search "<query>" --mode answer --scope all --agent-runtime pi

# Read only the relevant sections of a large article
kb-digest read "cairn:path/to/article.md" --focus "<query>" --budget 4000
```

### Maintenance, Sync & Growth

```bash
kb-digest sync --remote <git-url>       # Bind cairn/ git remote on first use & sync with LLM merge
kb-digest sync --dry-run                # Preview incoming/ahead state without modifying git
kb-digest tidy --dry-run --deep         # Check links, index drift, and optional LLM semantic review
kb-digest tidy                          # Safely auto-fix index drift
kb-digest growth-summary --months 2026-11 2026-12
```

### Operations & Audit

```bash
kb-digest status                        # Queue counts, today/7d activity, and model routing
kb-digest doctor                        # 13-point health check across config, agents, DB, and scheduler
kb-digest audit --since 7d --diff       # Monthly audit trail with unified diffs
kb-digest enable                        # Resume background runs (or `disable` to pause & keep cursors)
kb-digest retry --all-paused            # Reset sessions paused after repeated failures
kb-digest install --interval 300        # Install or refresh background schedule
```

## How It Works

![kb-digest-core Architecture](docs/architecture.svg)

1. **Capture & Redact**: Discovers idle or long-running sessions across enabled agents, applies deterministic secret redaction, and slices only uncovered turns via prefix-hash windows.
2. **Read-Before-Edit Digest**: A bounded agentic loop explores existing articles, proposes targeted edits or gated creates, and validates every write against deterministic edit guards (plus optional task and weekly projections with zero extra LLM calls).
3. **Independent Safety Critic**: A clean-context, fail-closed review checks every shared `cairn/` change before writing — diverting sensitive or uncertain items to `personal/` (or skipping them in team-only hosts).
4. **Hybrid Search & Audit**: Serves instant lexical matches or bounded two-phase exploration with verified citations, while recording every mutation in monthly WAL SQLite audit logs.

For the interactive flow explorer, open [`docs/architecture.html`](docs/architecture.html) locally in a browser. For full configuration keys, safety guards, and troubleshooting, see [`docs/HANDBOOK.md`](docs/HANDBOOK.md).

## Benchmarks

Measured on `2026-12-29` using a frontier flash model (`pi`, `low` thinking).

### Write-Side Digest (47 Coding Sessions vs. 5-Stage Workflow)

| Metric | Legacy Workflow | `kb-digest-core` | Change |
|---|---:|---:|---:|
| Sessions with errors or repairs | — | **0 / 47** | — |
| Strict existing-article `UPDATE` accuracy | 63.8% (60/94) | **78.7% (74/94)** | **+14.9 pp** |
| Total writes | 116 | **57** | **-51%** |
| Unnecessary new files | 12 | **2** | **-83%** |
| Uncached tokens | baseline | — | **-73.7%** |
| Average latency per session | 151.0s | **37.3s** | **4.05× faster** |

### Read-Side Search (492-Article Markdown KB)

| Evaluation | Result |
|---|---|
| Cross-lingual concept search (Hit@1) | **100.0%** (15/15, 66.6% cache read) |
| Out-of-KB negative queries (false positives) | **0 / 8** |
| Grounded answer synthesis (citation accuracy) | **100.0%** (12/12, 95.6% context compression) |
| Cross-lingual recall (P50 latency) | **100.0%** (5.45s) |

## Documentation

| Document | Contents |
|---|---|
| [README.zh-CN.md](README.zh-CN.md) | Simplified Chinese README |
| [docs/HANDBOOK.md](docs/HANDBOOK.md) | Architecture deep dive, configuration reference, supported matrix, doctor checks & troubleshooting (Chinese) |
| [docs/architecture.svg](docs/architecture.svg) · [中文版](docs/architecture.zh-CN.svg) | Static 4-layer architecture diagram |
| [docs/architecture.html](docs/architecture.html) · [中文版](docs/architecture.zh-CN.html) | Offline interactive trigger-path explorer (open locally in a browser) |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Development rules, running tests, downstream vendored sync & Homebrew release automation |
| [evals/README.md](evals/README.md) | Evaluation suite layout (`evals/local/` stays gitignored) |

## Contributing

Contributions, bug reports, and docs improvements are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for testing, zero-dependency rules, downstream mirror syncing, and release workflows.

## License

MIT © 2026 xingyu-shi. See [LICENSE](LICENSE) for details.
