# KB Conventions — Shared

Single source of truth for cross-skill conventions used by `/kb` and `/kb-digest` (setup, sync, and tidy live in the `kb-digest` CLI). Skill-specific rules stay in their own SKILL.md.

## Two namespaces

Defined in `~/.kb-digest/kb-config.json` under `namespaces`. Resolve at runtime via:

```bash
python3 $SKILL_DIR/../kb/scripts/kb-tools.py config --paths
# → {"cairn": "<abs>", "personal": "<abs>"}
```

| Namespace | Default path | `shareable` | Content |
|-----------|--------------|-------------|---------|
| `cairn`   | `cairn/`     | `true`      | Team-shared knowledge: architecture, gotchas, decisions, in-progress, contacts. Lives in a git repo (`namespaces.cairn.git_remote`, configured on demand via `kb-digest sync --remote <url>`). |
| `personal`| `personal/`  | `false`     | Local-only: weekly, learning, profile, sensitive raw snapshots. Never enters git. |

The labels and paths can be customized in `kb-config.json`. Never hardcode paths in any skill. Pre-v2 configs (`common`/`kb`) are automatically detected and migrated by `kb-digest setup`.

## Generated instruction targets

`kb-tools.py capability --inject` and `instructions --inject` update the files
listed in the top-level `capability_targets` setting. Use objects when a target
needs to be disabled without deleting it:

```json
{
  "capability_targets": [
    {"path": "~/.claude/CLAUDE.md", "enabled": true},
    {"path": "~/.codex/AGENTS.md", "enabled": true}
  ]
}
```

The default targets are Claude's `CLAUDE.md` and Codex's `AGENTS.md`. Missing
targets are skipped, so one machine can use only one agent. `CODEX.md` is not a
Codex discovery filename unless it is added to Codex's
`project_doc_fallback_filenames`; the standard global Codex file is
`~/.codex/AGENTS.md`.

Pass `--claude-md <path>` when a one-off command must update only one file; this
overrides the configured list for that invocation.

## File and directory naming

- All article filenames are **kebab-case**: `lower-case-with-hyphens.md`.
- All topic / sub-topic directory names are **kebab-case**.
- Maximum directory depth: 3 (`namespace/topic/subtopic/article.md` — `dir_max_depth: 3` in config).
- Maximum articles per directory: 10 (`dir_max_articles` in config). Above that, split into sub-topics.

## Topic = directory

The article's parent directory IS the topic. There is no separate `topic` frontmatter field — it would just duplicate the path. Older articles may still carry a `topic:` field; that's harmless metadata, ignored by lint and `update-index`.

If you need finer-grained categorization beyond directory, use `tags`.

## Wikilinks

- Internal cross-references use `[[wikilink]]` (Obsidian-style), not standard markdown links.
- Reference is by **filename stem** (no directory, no `.md`): `[[scoring-engine]]` resolves to `cairn/services/search-service/scoring-engine.md`.
- Cross-namespace links also work via plain `[[stem]]` (resolved by filename stem across the KB and in wikilink-aware editors such as Obsidian).
- For ambiguous filenames (same stem in multiple dirs), use a relative path: `[[../personal/profile/about]]`.
- Standard markdown links `[text](path)` are reserved for `raw/` snapshots and external URLs.

## External citations

Applies to all namespaces (cairn articles, `personal/learning/`, decisions, etc.). The frontmatter `sources` field tracks **internal provenance** (raw conversation snapshots — typically in `<personal>/raw/`, promoted to `<cairn>/raw/<author>/` only when a cairn article literally quotes a snippet with no stable external URL); external sources — official docs, GitHub issues/PRs, JIRA/Confluence tickets, blog posts, papers, internal SOPs — go in the article body using one of two patterns below.

> ⚠️ A cairn article's `sources` field must NOT reference `personal/raw/` — teammates pulling the repo can't see your personal files. Use `cairn/raw/<author>/` or external URLs only.

### Two placement rules

| Pattern | When to use |
|---------|-------------|
| **Inline** `[label](url)` next to the specific claim it supports | The URL is the immediate evidence for one specific point. Pin it to that point. |
| **`## References`** section near the end of the article | Topic-level canonical sources or deeper-reading material that supports the article as a whole, not any single claim. |

Don't duplicate: if a URL is inline, it does not need to also appear in `## References`.

### Format

- `[short label](url)` — label should be the page title or a 3–8 word description, not the bare URL. Bare URLs rot silently and are unreadable in print.
- For **time-sensitive** content (rate limits, API quotas, version-specific behavior), append `— accessed YYYY-MM-DD` so a reader can fall back to Wayback Machine if the page moves.
- For internal tickets, prefer the linkified form: `[PROJ-1234](https://jira.example.com/browse/PROJ-1234)` rather than bare `PROJ-1234`. The label preserves context if the link breaks.
- For canonical content that must survive link rot (a key sentence in a doc, a quote from an issue), inline it as a short blockquote (< 15 words) alongside the link.

### Example: inline pattern

```markdown
ES scroll context lifetime is configured per request via the `scroll` parameter
([Elasticsearch 8.x scroll API](https://www.elastic.co/guide/en/elasticsearch/reference/current/paginate-search-results.html#scroll-search-results)).
The default is 1m; long jobs should pass `scroll=5m` or larger.
```

### Example: References section

```markdown
## References
- [Elasticsearch 8.x scroll API](https://www.elastic.co/guide/...) — accessed 2026-04-27
- [PROJ-4110](https://jira.example.com/browse/PROJ-4110) — original ticket
- *Designing Data-Intensive Applications*, Ch. 3 (storage engines)
```

## Index files (auto-generated)

`<namespace>/index.md` is **regenerated** by `kb-tools.py update-index --namespace <ns>`. Never hand-edit entry lines.

The regenerator:
- **Preserves**: `# H1` title, all `##`+ headings (in original order), blank lines, prose paragraphs between headings.
- **Replaces**: every `- [[stem]] — desc #tags` line under each heading, sourced from each article's frontmatter `description` and `tags`.

Articles whose section path doesn't yet have a heading are appended at the end under newly created headings derived from their directory.

The frontmatter `description` is the **single source of truth** for the one-line summary. Editing `index.md` by hand will be overwritten on the next `update-index`.

## Article frontmatter

**Cairn namespace** (`required_fields: ["title", "description", "tags", "sources", "updated"]`):

```yaml
---
title: "Article Title"
description: "One-line summary, max 80 chars (description_max_len)"
tags: [tag1, tag2]
sources: [personal/raw/YYYY-MM-DD-slug.md]
updated: YYYY-MM-DD
freshness: "optional, only for time-sensitive content"
---
```

**Personal namespace** (`required_fields: ["title", "updated"]`):

```yaml
---
title: "..."
updated: YYYY-MM-DD
---
```

`required_fields` per namespace lives in `kb-config.json`.

## `freshness` field

Optional; opt-in stale detection.

- Time-sensitive content (rate limits, API quotas, env-specific config) **must** include `freshness: "<scope and what to verify before relying>"`.
- Evergreen content (algorithms, architecture patterns, design rationale) leaves it out.
- `kb-digest tidy` only flags as stale: articles WITH `freshness` past threshold, or articles in `weekly/` / `profile/` past their respective thresholds. Everything else is treated as evergreen and skipped — see `_stale_skipped_evergreen` count in lint output for visibility.

## Epistemic markers (`> ⚠️ Unverified:`)

`freshness` handles **time-dependent** content (does the world still match?). The inline `> ⚠️ Unverified:` marker handles **evidence-dependent** content (did we ever actually verify the claim, regardless of time?). They're orthogonal — an article can carry both.

### Syntax

```markdown
> ⚠️ Unverified: <the claim that was inferred rather than directly observed>
> <optional: evidence pointer — see below>
```

Multi-line is fine. Renders as a yellow callout in Obsidian; renders as a plain warning blockquote in any other markdown viewer. No date stamp on the marker — `kb-digest tidy` uses the article's `updated` field as the staleness proxy.

**Always attach an evidence pointer when there is one.** A pointer can be:
- A markdown link: `[ES scroll docs](https://...)`
- A ticket / commit / PR ref: `PROJ-4110`, `commit abc123`, `PR #42`
- A person + channel: `@alice in #search-team Slack 2026-04-12`
- An explicit "no pointer": `inferred from prior project (no public doc)` — say so, don't omit silently

If there is no pointer at all (pure reasoning from definitions), the marker can stand alone — but most "I think it works because..." claims do have *something* pointable, and writing it down dramatically lowers the cost of revisiting later.

### When to use

Mark a claim with `> ⚠️ Unverified:` when ALL THREE hold:

1. The claim is **derived from inference** (reading docs, reasoning from related behavior, asking a model) rather than from direct observation or test
2. **Verification has non-trivial cost** (otherwise just verify it now and write it as plain text)
3. **Being wrong would affect future decisions** (low-stakes guesses don't deserve the marker)

Conversation signals that should trigger marking when written into an article:
- "I think / 我觉得 / 应该是 / probably / should be"
- "based on docs / 看文档说" (read but didn't run)
- "I haven't actually tested but"
- "Claude/GPT said" / "同事说" — model or hearsay output, no first-hand observation
- Claims about *why* something works (mechanism level), as opposed to *that* it works (behavior level)
- Claims about external system behavior you didn't reproduce locally

Do NOT mark:
- Observations from logs / tool output you actually saw
- Behavior you reproduced in dev (mark only if **production behavior** is the unverified part — and say that)
- Math / algorithm properties that follow from definitions
- Anything where being wrong has trivial consequences

### Lifecycle

Markers are not write-and-forget. `kb-digest`'s merge logic, when updating an existing article, scans the article body for `> ⚠️ Unverified:` blocks and reconciles each against new conversation evidence:

- **Confirming evidence** → strip the marker; the claim becomes plain text. Optionally add a brief "verified <YYYY-MM-DD>" parenthetical.
- **Refuting evidence** → move the claim to `## Anti-patterns & failed attempts` with the refutation rationale; remove from its original location.
- **No new evidence** → leave the marker.

`kb-digest tidy` reports articles whose `updated` is older than `stale_unverified_days` (config, default 90) AND that contain at least one marker, so long-forgotten hypotheses don't sit in the kb forever.

### Scope

Cairn namespace only. Personal namespace (weekly / learning / profile) is inherently subjective — markers there would be noise.

## Special files (never treated as articles)

- `index.md` — auto-generated table of contents
- `log.md` — operation history (digests, tidies)
- `personal/raw/` — conversation snapshots, immutable after creation; excluded from `find_articles` via `skip_dirs`
- `personal/tasks/` — active follow-up actions and completed-task archives; excluded from `find_articles` via `skip_dirs`

## Word count and oversize threshold

- Article body word count is computed after stripping frontmatter, code blocks, and markdown syntax.
- `oversized_words` (config, default 800). Above that, `kb-digest tidy` reports `oversized_articles` and suggests splitting.

## Weekly file structure (personal/weekly/)

- Monthly file naming: `weekly/<year>-<month>.md`, e.g. `weekly/2026-04.md`.
- The optional year file `weekly/<year>.md` is an index linking to monthly files; it is not an append target.
- Month heading: `## <Month> <year>`, e.g. `## April 2026`.
- Week heading: `### W<isoweek> (mm-dd ~ mm-dd)`.
- Weeks that cross a month boundary are filed by their week-start date.
- Sub-sections under a week heading must be `####` (Key Decisions / Blockers / KB Output / etc.). `kb-tools.py lint` reports violations as `weekly_heading_issues`.

## Personal task ledger (personal/tasks/)

Task files are operational state, not knowledge articles. Do not add article frontmatter, index entries, or log entries for task-only updates.

The [task-ledger contract](task-ledger.md) is the sole schema authority for `tasks/active.md` and monthly `tasks/done/YYYY-MM.md` archives. Read it before task writes or task-based queries/reports. It standardizes execution/follow-up ownership, ETA/deadline/follow-up dates, affected services/members, evidence and active/done templates.

New and substantively updated items follow the full contract. Unchanged legacy items remain readable with unknown metadata; do not bulk-invent owners or dates. Delegation is not completion, external deadlines are not delivery ETAs, and any future view must use the ledger rather than maintain another independent state.

## Stale thresholds (configurable)

In `kb-config.json` `thresholds`:

| Key | Default | Applies to |
|-----|---------|------------|
| `stale_days_default` | 90 | articles with `freshness` field |
| `stale_days_weekly`  | 14 | files under any `weekly/` directory |
| `stale_days_profile` | 180 | files under any `profile/` directory |

## Permission-friendly command patterns

The KB directory lives outside the project cwd, so kb skills touch files and run scripts the harness gates. Two settings (printed by `kb-digest setup`) remove most prompts:

- `additionalDirectories: [<vault>]` — lets the **built-in Read / Write / Edit / Grep / Glob tools** access the vault without prompting.
- `Bash(python3 $SKILL_DIR/../kb/scripts/kb-tools.py:*)` — lets **bare** kb-tools.py calls run without prompting.

To stay inside those grants — and avoid the repeated approve-clicks that otherwise plague `/kb` and `/kb-digest` — the skills follow two rules. Don't reintroduce the patterns they replace:

1. **Call kb-tools.py bare, never wrapped.** `python3 …/kb-tools.py config --paths` matches the allow rule. `CAIRN=$(python3 …/kb-tools.py … | python3 -c …)` does **not** — the permission matcher keys off the command's leading token (`CAIRN=$(`), so the wrapped form prompts every run. Read the path from the command's output instead of capturing it in a shell var, and use `git -C "<abs>"` rather than `cd "$VAR"`.

2. **Scan the vault with the Grep / Glob tools, not Bash `grep` / `ls` / `cat`.** `additionalDirectories` covers the built-in tools but **not** arbitrary Bash commands — a `grep`/`ls` over the vault is gated by Bash rules (which you don't have, correctly: `Bash(grep:*)` would be far too broad) and prompts. The Grep/Glob tools read the same files for free.

Git writes in cairn (`commit`, `push`) are deliberately left to prompt — they're worth one confirmation and must not be silently auto-run.
