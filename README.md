<div align="center">

# kb-digest-core

**A local, zero-dependency knowledge engine that turns AI coding sessions into a living Markdown knowledge base — readable by humans, searchable by any agent.**

[![Python >= 3.11](https://img.shields.io/badge/python-%3E%3D3.11-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib)-059669)](#key-features)
[![Platforms](https://img.shields.io/badge/platforms-macOS%20%7C%20Linux%20%7C%20Windows-475569)](#quick-start)
[![Homebrew Tap](https://img.shields.io/badge/homebrew-xingyu--shi%2Ftap-FBB040?logo=homebrew&logoColor=white)](#quick-start)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**English** | [简体中文](README.zh-CN.md)

[Scenarios](#real-world-scenarios) · [Key Features](#key-features) · [Quick Example](#quick-example) · [Quick Start](#quick-start) · [Everyday Commands](#everyday-commands) · [How It Works](#how-it-works) · [Benchmarks](#benchmarks) · [Docs](#documentation)

</div>

---

## What It Does

Useful design decisions, debugging findings, and project conventions naturally show up during AI coding sessions — then stay scattered across separate chat histories.

`kb-digest-core` runs quietly in the background to distill those conversations into concise, linked Markdown files, updating existing articles when topics evolve so both you and your agents share one reliable knowledge base.

1. **Work as usual** across Pi, Codex, Claude Code, or Antigravity.
2. **Compile in the background** — reads existing notes first, patches the right page instead of duplicating it, and keeps secrets out of shared docs.
3. **Search from anywhere** — fast local lookups or citation-verified answers in your terminal or inside any agent.

## Real-World Scenarios

- **Solve a bug in Codex, reuse the fix in Claude Code** — Debugging findings, obscure SDK quirks, and root-cause fixes uncovered in one agent become immediately searchable via `/kb` from any other agent instead of re-investigating from scratch.
- **New laptop, zero amnesia** — Switching machines, reinstalling your OS, or changing AI tools normally wipes local chat context. Because the KB is plain Markdown synced via Git (`kb-digest sync`), cloning your repo on a new machine restores your full engineering memory for every agent.
- **Turn solo troubleshooting into shared team knowledge — safely** — Architecture decisions, runbooks, and service gotchas go into shared `cairn/` (syncable via Git for teammates and onboarding), while local paths, drafts, and private TODOs stay in `personal/`, enforced by secret redaction and an independent fail-closed safety critic.
- **Docs that evolve with the code instead of going stale** — When a retry policy, port, or API contract changes in a later session, read-before-edit patches the existing page in place rather than piling up conflicting `v2-final.md` notes.
- **Effortless weekly standups and review prep** — Optional deterministic channels maintain `tasks/` and `weekly/YYYY-MM.md` during digest with zero extra LLM calls, and `kb-digest growth-summary` compiles multi-month progress when review season arrives.
- **Jump back into a dormant repo in seconds** — Months later, ask in English or Chinese (`--mode answer`) why a workaround or design trade-off exists and get a concise answer grounded strictly in verified citations from files actually read.

## Key Features

- **Dual-readable Markdown, zero lock-in** — Plain `.md` files with YAML frontmatter and `[[wikilinks]]`. Browse and edit them in Obsidian, VS Code, Logseq, or Git PRs, with no cloud memory service or vector DB to manage.
- **Updates instead of append-only noise** — Read-before-edit checks and anti-duplication gates fold new findings into existing docs (**-83%** unnecessary new files, **-51%** redundant writes) rather than accumulating raw transcripts.
- **Built-in privacy & safety** — Redacts secrets before LLM calls, separates private notes (`personal/`) from shared docs (`cairn/`) via an independent fail-closed safety critic, and logs every change as a diffable monthly SQLite audit trail.
- **Zero dependencies, multi-agent ready** — Pure Python `>= 3.11` standard library (`0` third-party packages). Runs standalone on macOS, Linux, and Windows, or embeds cleanly into a team chat gateway with folder-level RBAC.

## Quick Example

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

## Quick Start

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

The interactive **6-step arrow-key setup wizard** auto-scaffolds any plain Markdown folder if needed (no Obsidian required), auto-migrates legacy v1 configs (with a `.v1.bak` backup), detects installed agents and LLM runtimes, installs the `kb` and `kb-digest` skills plus a `kb-digest` CLI shim, and optionally enables a 5-minute background schedule.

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

## Benchmarks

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
