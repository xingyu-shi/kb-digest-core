# Contributing to `kb-digest-core`

Thank you for contributing to `kb-digest-core`! This guide covers development constraints, repository structure, testing, vendored downstream sync, and Homebrew releases.

## Core Principles

- **Zero third-party dependencies**: Everything under `kb_digest_core/` and `skills/kb/scripts/` must stay pure Python `>= 3.11` standard library.
- **Warning-free runs**: Keep the entire suite passing under `python3 -B -W error` (zero warnings, zero leftover `.pyc` files).
- **Cross-platform by default**: Changes must work on macOS, Linux, and Windows (path handling, file locking, CLI launcher shim, scheduler integration, and IPC bridges).
- **No private data in Git**: Never commit real vault contents, internal service names, tokens, or local benchmark captures. Put private evals under `evals/local/` (gitignored).

## Repository Layout

| Path | Purpose |
|---|---|
| `kb_digest_core/` | Core package (`31` pure-stdlib `.py` modules) |
| `skills/` | Bundled agent skills (`kb`, `kb-digest`) and `kb-tools.py` |
| `scripts/` | Downstream vendoring (`sync_vendor.py`) and Homebrew release automation (`release_homebrew.py`) |
| `tests/` | Standard-library `unittest` suite |
| `docs/` | Operational handbook (`HANDBOOK.md`) and architecture diagrams (`architecture.svg`, `architecture.html`) |
| `evals/` | Evaluation documentation (`evals/local/` is gitignored for private vaults) |
| `.github/workflows/` | Automated Homebrew tap release workflow (`release-homebrew.yml`) |

## Running Tests

No `pip install` or virtual environment is required:

```bash
# Full suite (must pass with 0 warnings)
python3 -B -W error -m unittest discover -s tests -v

# Single test method
python3 -B -W error -m unittest tests.test_kb_digest_core.TestDualTriggerPipelineAndCLI.test_search_timeout_fallback_and_phase2_low_budget_guard -v
```

Keep `README.md` / `README.zh-CN.md`, `docs/HANDBOOK.md`, and both English/Chinese architecture diagrams (`docs/architecture.{svg,html}` and `docs/architecture.zh-CN.{svg,html}`) in sync whenever behavior, defaults, or module counts change.

## Local Evaluations

See [evals/README.md](evals/README.md) for the standard 5-scenario evaluation suite (`evals/local/` stays strictly local and gitignored).

## Syncing Vendored Mirrors (Downstream Hosts)

Host repositories (such as team chat gateways) embed `kb_digest_core/` as a verified SHA-256 vendored mirror (31 `.py` modules, excluding `skills/`):

```bash
# Sync from a clean committed checkout
python3 scripts/sync_vendor.py /path/to/downstream/plugins/_shared/kb_digest_core

# Verify zero drift against upstream source
python3 scripts/sync_vendor.py /path/to/downstream/plugins/_shared/kb_digest_core --check

# Verify integrity offline (manifest-only)
python3 scripts/sync_vendor.py /path/to/downstream/plugins/_shared/kb_digest_core --check --manifest-only
```

Do not edit vendored copies directly — always land changes in `kb-digest-core` first, commit, and re-sync via `scripts/sync_vendor.py`.

## Releasing & Homebrew Tap Automation

### Local one-command release

Updates version fields in `pyproject.toml` and `kb_digest_core/__init__.py`, runs unit tests, creates and pushes an annotated `v<version>` tag, updates `Formula/kb-digest.rb` in the local tap clone, runs `ruby -c`, and pushes both repositories:

```bash
# Preview rendered Formula without modifying either repo
python3 scripts/release_homebrew.py 0.2.2 --dry-run

# Run full release (pass --no-push to inspect commits locally first)
python3 scripts/release_homebrew.py 0.2.2
```

Useful flags:

- `--tap-dir <path>` — path to local `homebrew-tap` clone (defaults to `../homebrew-tap`).
- `--tap-only --revision <40-char-sha>` — update, validate, commit, and push only `Formula/kb-digest.rb` without touching `kb-digest-core`.
- `--no-push` — commit and tag locally without pushing.

### GitHub Actions auto-release

[.github/workflows/release-homebrew.yml](.github/workflows/release-homebrew.yml) runs on every `v*` tag push (and supports manual `workflow_dispatch` with an existing `tag`):

1. Checks out the tagged commit and runs `python3 -B -W error -m unittest discover -s tests -v`.
2. Verifies the tag SHA and validates the rendered Formula with `ruby -c`.
3. Runs `scripts/release_homebrew.py --tap-only` to update and push `xingyu-shi/homebrew-tap`.

To enable automatic pushes from CI, add a Fine-grained PAT named `HOMEBREW_TAP_TOKEN` (with **Contents: Read and write** on `xingyu-shi/homebrew-tap`) under **Settings → Environments → `Homebrew-Tap` → Environment secrets**. When the secret is absent, the workflow still validates tests and Formula syntax and emits a warning before skipping the push.
