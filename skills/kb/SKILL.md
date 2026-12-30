---
name: kb
description: "Search and retrieve knowledge from the team Markdown knowledge base (Obsidian-compatible; Cairn for shareable + Personal for private). Use whenever the user asks 'do I have notes on X', 'have we solved this before', 'what was that decision about Y', asks for active TODOs, follow-up actions, task status, ETAs, delegated work, or tasks by service/member, references a service name from the KB Coverage section in CLAUDE.md, mentions a ticket ID (PROJ-*, OPS-*), or says '我之前是不是处理过' / '上次那个方案' / 'check kb for'. Triggers: '/kb' and '/kb [query]'. Supports --scope (cairn|personal|all)."
---

# KB — Knowledge Base Search

Search the knowledge base and bring relevant knowledge into the current conversation.

Two namespaces (paths come from `~/.kb-digest/kb-config.json`):

- **cairn** — Shareable team knowledge: design, gotchas, in-progress, decisions (team git repo)
- **personal** — Personal management: weekly, active tasks, learning, profile, private raw snapshots

Resolve `SKILL_DIR` to the directory containing this skill's actual `SKILL.md` (follow any symlink). Commands below use:
- `KB_TOOLS="$SKILL_DIR/scripts/kb-tools.py"`
- `KB_ENGINE="kb-digest"` (or `python3 -m kb_digest_core.cli`; unified `kb-digest-core` BM25F + Section Max-P + 1-hop `[[wikilink]]` search & table-preserving focused reader)

Resolve absolute namespace paths once if needed:

```bash
python3 "$KB_TOOLS" config --paths
# → {"cairn": "<abs>", "personal": "<abs>"}
```

See [shared kb conventions](references/conventions.md) for namespace structure, kebab-case rules, etc.

## Modes & routing

`--scope` is optional and defaults to `all` (cairn + personal); `cairn` or `personal` narrows the search.

| User invocation | Strategy | Subagent? |
|-----------------|----------|-----------|
| `/kb` (no query, optional `--scope`) | Read the relevant `index.md`(s) and present overview | No |
| `/kb active tasks` / TODO / follow-up / task status | Read `<personal>/tasks/active.md`; optionally read matching `done/YYYY-MM.md` if the user asks for completed history | No |
| `/kb <self-contained query>` (concrete nouns / function names / acronyms you could grep as-is) | Main agent: Tier 0 → Tier 1 → Tier 2 inline | No |
| `/kb <query needing expansion>` (pronouns like `这个` / `上次` / `that one`, references that only resolve from this conversation, or a cross-cutting sweep spanning many topics) | Expand the query (Step 4) and spawn a subagent | Yes |

Escalate to the subagent flow if main-agent search returns 0 hits, rather than reporting empty. A subagent has no conversation context — only spawn one when the query genuinely needs context expansion or cross-cutting reads.

## The Tier model (cairn)

| Tier | Where | What it gives | Already in context? |
|------|-------|---------------|---------------------|
| 0    | `~/.claude/CLAUDE.md` (BEGIN/END markers) | Budget-adaptive topic coverage (per-topic gear: descriptions / tag-union / counts) + boundaries | **Yes — free** |
| 1    | `<cairn>/<topic>/index.md` (per-subdir) | Direct articles in that topic | Read on demand |
| 2    | `<cairn>/<topic>/<article>.md` | Article body | Read on demand |

Tier 0 is rendered by `capability --inject` adaptively within the `tier0_max_words` budget (counted as estimated tokens, CJK-aware). Loose budget → flat topics expand per-article descriptions; tight budget → topics degrade gracefully (descriptions → bare slugs → tag-union → count) and large topics show a per-subdir tag-union coverage map instead of bare counts. It never cliffs straight to count-only except under an extremely small budget.

For `personal`, there's no Tier 0; use `<personal>/index.md` as the entry point.

`<personal>/tasks/` is deliberately excluded from indexes because it is task state, not article content. For task queries, read it directly.

## Mode: Index overview (no args)

1. Echo the Tier 0 section already in CLAUDE.md (no extra reads needed — it's free context; its verbosity adapts to `tier0_max_words`).
2. List the top-level topic dirs under `<cairn>/` and remind the user they can `cat <cairn>/<topic>/index.md` for any one.
3. Also Read `<personal>/index.md` and show a `## Personal` section.

## Mode: Personal task lookup

When the user asks for open TODOs, follow-ups, blockers, progress, ETAs, delegated work, service/member task filters, or "what should I do next", read the [task-ledger contract](references/task-ledger.md) and `<personal>/tasks/active.md` directly. Preserve executor and follow-up roles, committed ETA, external deadline, follow-up date, services, members, status/progress/next and evidence. Missing legacy fields are “待确认”; do not infer dates, completion or live Jira status from silence.

For follow-up summaries, prioritize the user's `followup_owner`/`next`/`follow_up` fields, distinguish overdue commitments from external deadlines, and retain undated items as a separate group. Filter affected services and involved/executing members without confusing their roles. Use a compact summary unless the user asks for all fields.

When the user asks what was completed in a month, read `<personal>/tasks/done/YYYY-MM.md`. If no month is specified, use the current month and say which file you checked. Do not load completed archives merely to answer active follow-up questions.

## Search flow (Caller-Intent Modes: `fast` / `rerank` / `answer`)

**Caller owns query enrichment**: before calling `search`, resolve conversation pronouns and add any domain terms, ticket IDs, or bilingual synonyms you already know (via `"<query>"` and optional `--terms ...`). The search helper's small LLM **never expands or rewrites your query** — it only does progressive directory index loading, relevance judging, and grounded answer synthesis.

### Step 1: Pick the mode based on what you actually need

| Your need | Command | What it returns |
|---|---|---|
| **Exact identifiers / SQL / code / file location** (you want raw speed & will inspect source files yourself) | `kb-digest search "<query>" --mode fast --scope <all\|cairn\|personal> --top-k 8` | Pure local 3-Field BM25F + Section Max-P (~27ms, 0 LLM), `hits[]`, `matched_sections`, `outline`, 1-hop `related[]`, calibrated `confidence` |
| **Cross-lingual / conceptual / large-vault thematic search** (where keywords may not match titles directly, and you still want to pick which files to read) | `kb-digest search "<query>" --mode rerank --terms <optional aliases> --scope <all\|cairn\|personal>` | Bounded multi-turn ReAct (Phase 1 unanchored hierarchical directory tree + `list_folder` / `search_in_kb` / optional `read_article` → Phase 2 same-session orthogonal BM25F delta fusion, zero re-reads) with per-hit `reason` and `has_relevant_match` (optional `--max-steps` / `--deadline`; fail-soft to `fast`) |
| **Grounded background answer without loading multiple articles into main context** | `kb-digest search "<query>" --mode answer --terms <optional aliases> --scope <all\|cairn\|personal>` | Same bounded ReAct + same-session BM25F delta loop; keeps all `hits[]` / `related[]` pointers **plus** extra fields `answer`, `answer_sufficient`, `citations[]`, `read_refs[]`, and `telemetry` synthesized strictly from read excerpts (grounding-guarded, canonical `.md` refs; fail-soft to `fast`) |

Add `--include-weekly` only when searching weekly logs (e.g. "我上周做了什么").

#### Step 1b: Tier 0 / Grep complement (only when `confidence` is `low`/`none` or exact regex match is needed)

- Check the free Tier 0 KB Coverage section in your instruction file to inspect topic directories, or use the **Grep tool** (not Bash `grep`) for exact literal/regex strings (e.g., an error line or exact code snippet):
  - `Grep pattern=<literal>, path=<cairn>, glob=**/*.md`
- Only read `<topic>/index.md` (Tier 1) when browsing a whole topic folder.

### Step 2: Decide how to read based on your task (not file byte count alone)

- If you used `--mode answer` and `answer_sufficient` is `true` **and** you only need the summary/background, answer directly and cite the returned `citations[]` / `path`.
- Whenever you need verbatim SQL/code/tables, full context, or `answer_sufficient` is `false`, drill into the specific `hits[].ref` / `related[].ref`:
  - **Targeted section slice** (preserves Markdown table headers and lists `omitted_sections`):
    ```bash
    kb-digest read "<ref>" --focus "<query or section>" --budget 4000
    ```
  - **Full article**: pass `--full` or use the `Read` tool directly on `path`.

Return strategy depends on result volume:

- Small (1–2 articles): Return full relevant content as-is, with file path + namespace
- Medium (3–5 articles): Return full content for the most relevant; key sections + summary for the rest
- Large (many articles or very long): Summarize key findings per article in your own words; offer to drill in

For every returned article, always include:
- Article title and full file path
- Which namespace (cairn or personal)
- Content (full / sections / summary)

### Step 4 (subagent only): Query expansion before launching

When spawning a subagent (per the Modes & routing table above), expand the user's query into a self-contained, specific description first:

- **Specificity** — replace pronouns and vague references with concrete technical terms ("this bug" → "Elasticsearch scroll context timeout when querying large indices")
- **Multiple keywords** — include synonyms and related terms to maximize grep hits
- **Domain context** — include the problem domain (email parsing / search / grouping / security)

Examples:

| User says | Expanded query |
|-----------|----------------|
| "这个问题之前解决过吗" | "email MIME boundary 解析失败导致附件丢失" |
| "上次那个方案" | "simhash 对 email subject 做相似度分组 campaign grouping" |
| "我上周做了什么" | "weekly review checkin done 2026-04 W16 W17" |
| "DDIA 读到哪了" | "DDIA reading progress 进度 chapter" |

If the query is already specific (`/kb simhash`), still enrich it with related terms before passing to the subagent.

### Subagent prompt template (when escalating)

The full prompt to pass to the subagent (with `{expanded_query}` and `{scope}` substituted) lives at [references/subagent-prompt.md](references/subagent-prompt.md).

## Ownership / contact lookups (Increment 1)

When the user asks "who does X" / "who is working on Y" / "who do I ask about Z", use these patterns instead of generic full-text search:

| User asks | Resolution path |
|-----------|-----------------|
| 「billing platform 找谁」/「X 那块找谁问」 | Look in `<cairn>/contacts/`. Each `kind: external-contact` article has a `contacts:` list. Match by area name (slug / title / description). |
| 「alice 在推什么」/「Y 这事谁负责」 | Run `kb-tools.py who --handle <name>` — returns every article where the handle appears in `owners` or `contacts`. |
| 「我 (current user) 当前推什么」 | `kb-tools.py who --handle <userEmail prefix>` |
| 「<project> 现在谁推进」 | Find the project article (likely under `<cairn>/projects/` or a `services/<id>/` subdir) and read its `owners` field. |
| 「<某外部 team> 那边对接人」 | grep `<cairn>/contacts/` for `team: <team>` frontmatter |

Concrete commands:

```bash
# Find articles where someone is listed as owner or contact
python3 "$KB_TOOLS" who --handle "Jordan Lee"
python3 "$KB_TOOLS" who --handle alice

# List all external contacts at a glance — use the Glob tool (pattern=`*.md`,
# path=`<cairn>/contacts`), covered by additionalDirectories. Bash `ls` would prompt.
```

`who` is case-insensitive substring match. Display names with spaces work (`--handle "Jordan Lee"`); pass `--case-sensitive` for exact match.

**Handle convention**: stored values in `owners` / `contacts` are always **full names** (company-directory format, e.g. `"Alex Morgan"`, `"Jordan Lee"`), never email prefixes / nicknames / handles. Users can query with any substring (`who --handle Jordan` finds `"Jordan Lee"`) but `/kb-digest` always writes the full name. See [kb-digest's name resolution rules](../kb-digest/SKILL.md#resolving-names).

The Tier 0 capability section in the configured instruction targets mentions
these patterns explicitly — so when a user asks an ownership question, you
already know to reach for `who` instead of grepping article bodies.

## Conventions specific to kb (search)

- Articles use Obsidian-style `[[wikilinks]]` for internal cross-references.
- The `raw/` directory contains conversation snapshots (personal/raw/ is full sessions; cairn/raw/<author>/ is curated snippets). `kb-tools.find_articles` already excludes them.
- Cross-namespace links use plain `[[wikilinks]]` (Obsidian resolves by filename).
- The Tier 0 section in the configured instruction targets is auto-generated by
  `kb-tools.py capability --inject`. Never hand-edit between the markers.

## Related

- `/kb-digest` — Compile conversation knowledge into the knowledge base (also refreshes Tier 0)
- `kb-digest sync` — Sync local cairn working copy with the team git remote (on-demand `--remote`)
- `kb-digest tidy` — Health check, index repair, and optional `--deep` semantic review
- `kb-digest setup` / `kb-digest doctor` — Interactive setup (with auto v1→v2 migration) and diagnostics
