---
name: kb-digest
description: "Compile the current conversation into the team Markdown knowledge base (Obsidian-compatible) and personal work logs. Use when the user says 'save this', 'remember this', 'digest', 'summarize to kb', '记一下', '存进 kb'; at the end of significant working sessions; or when the conversation produced reusable knowledge, weekly-report material, follow-up actions, TODOs, blockers, task progress/status updates, or completed work. Default routes shareable knowledge to cairn/; private weekly/task/profile/raw content to personal/."
---

# KB Digest — Conversation Knowledge Compiler

Extract knowledge from the current conversation and compile it into two persistent, human-readable markdown knowledge bases. Both are plain Markdown directories with YAML frontmatter and `[[wikilinks]]` — clean, interlinked Markdown readable in VS Code, Git, Obsidian, or any editor.

Core principle: **You write and maintain the kb; the human reads and browses the Markdown files in their preferred editor (VS Code, Git, Obsidian, etc.).**

Resolve `SKILL_DIR` to the directory containing this skill's actual `SKILL.md` (follow a slash-command symlink). Commands below use `KB_TOOLS="$SKILL_DIR/../kb/scripts/kb-tools.py"`. Both helpers ship with this skill family and resolve the same KB regardless of the active harness.

Paths and namespace definitions come from `~/.kb-digest/kb-config.json`. Resolve them at runtime via `kb-tools.py config --paths` — never hardcode. See [shared kb conventions](../kb/references/conventions.md) for namespace structure, kebab-case rules, etc.

## Two Namespaces

| Namespace | Config name | Content type |
|-----------|-------------|--------------|
| **Cairn** | `cairn` | Shareable team knowledge: design, gotchas, in-progress, decisions, common patterns — anything another teammate could benefit from |
| **Personal** | `personal` | Private: weekly cadence, profile, learning progress, sensitive raw snapshots — only meaningful to "me as a person" or unfit for sharing |

**Routing rule**: ask "would another team member benefit from this?" → **yes = cairn (default)**, no = personal. In-progress / undecided / 讨论中 content still goes to cairn — undecided is not the same as private.

## Step 0: Precheck

```bash
python3 "$KB_TOOLS" doctor
```

If exit ≠ 0, surface the doctor's `next_step` and stop. Tell the user to run `kb-digest setup` / `kb-digest doctor` first.

Also resolve namespace paths once (you'll need them throughout):

```bash
python3 "$KB_TOOLS" config --paths
# → {"cairn": "<abs>", "personal": "<abs>"}
```

## Step 1: Extract from conversation

Use the user's requested scope. “记一下 X” selects the evidence for X. An unqualified `/kb-digest` considers every substantive topic in the conversation, including unrelated tangents. Decide weekly and task eligibility separately for the selected work. A later request or an idle scan can still pick up any remaining topics. Read the current conversation in place. Never resume, append to, or mark the source transcript as consumed for a manual digest.

Use the already-loaded KB Coverage section as a map of broad topics. Actual merge targets come from Step 3.

**Capture greedily, both sides.** Positive (chosen approaches, final fixes) AND negative (failed attempts, rejected alternatives, gotchas, tangents). The negative side is the high-value half because it cannot be re-derived from the chosen solution; six months later "why didn't we use X" is the question that reopens settled decisions. The "skip trivial" filter at the end is narrow on purpose.

### Cairn content (→ `cairn`, default route)

- **Decisions** — chosen approach AND alternatives + rejection reasoning. → `## Key Points` and `## Considered & rejected`.
- **Problems & solutions** — final fix with root cause AND failed attempts. → `## Details` and `## Anti-patterns & failed attempts`. Skip trivially-explained mistakes ("forgot to install a dep"); capture failures that violated a hidden assumption.
- **Concepts & insights** — including tangential "ah-ha" moments from off-thread discussions (e.g., learning something about ES while debugging a backend bug). Tangents are sparse and irreplaceable.
- **In-progress / undecided** — first-class citizens. Don't wait for resolution to write things down.
- **Tools & libraries** — reverse-of-docs / edge-case behavior; skip purely doc-equivalent mentions.
- **Gotchas & anti-patterns** — with the breaking condition spelled out.
- **Useful commands & configs** — project-specific only; skip generic CLI tricks.
- **Time-sensitive content** — flag with `freshness` frontmatter field describing what's time-bound and what to recheck (e.g., `freshness: "2026-03 cluster quota, recheck on machine-type changes"`).

### Personal content (→ `personal`)

- Work done / planned → weekly; concrete follow-up actions → tasks; learning progress → learning; profile insights / preferences → profile; 1-on-1 / review feedback → decisions.
- **Anything sensitive** (customer names, PII, undisclosed vulnerabilities, HR matters, personal evaluations) → personal, **never** cairn.

### External sources / evidence pointers

Whenever captured content came from a pointable source (docs URL, JIRA/Confluence, PR, blog, paper, model output), preserve the pointer in the article body — `[label](url)` inline next to the claim, or under `## References` for topic-level canonical sources. For sources without URL (`@alice in #search-team Slack 2026-04-12`, `commit abc123`), write the source explicitly rather than dropping the attribution.

Full placement rules, label format, and time-sensitive `— accessed YYYY-MM-DD` convention: [conventions.md → External citations](../kb/references/conventions.md).

### Skip these (trivial / ephemeral)

Skip only content-free exchanges: greetings ("ok", "thanks"), typo fixes that don't change behavior, file reads that yielded no insight, tool calls that returned exactly the expected result, trivially-explained mistakes.

Anything that produced a **judgment, observation, conclusion, command, or question worth investigating later** is NOT trivial — including unverified hypotheses, failed attempts, and tangents. Within the requested scope, err on the side of capturing. If the selected material is genuinely trivial, say so and stop.

### Mark unverified claims inline

When writing a cairn article, distinguish **observed** (saw logs / ran code / reproduced bug) from **inferred** (read docs / reasoned by analogy / asked a model / "I think"). Mark inferred claims with `> ⚠️ Unverified:` and attach an evidence pointer if any. Full rules — when the marker applies, signals that should trigger it, what NOT to mark, marker lifecycle — see [conventions.md → Epistemic markers](../kb/references/conventions.md).

## Step 1.5: Infer ownership / contact signals

After extracting content but before compiling articles, scan the conversation for **driver behavior** (who's doing the work) and **contact information** (who to ask about an area). These feed cairn `owners` / `contacts` frontmatter fields.

> ⚠️ **`owners` ≠ `contacts` — two independent products.** Adding a person to an article's `owners` field (or naming them in the body) does **not** mean the contact signal is handled. `owners` marks *who drives the work this article describes*; a **contacts article** (`cairn/contacts/<slug>.md`) is a *separate deliverable* that powers "who do I ask about \<external module / area\>" lookups. Run **both** checks below — finishing `owners` is not finishing Step 1.5. A digest that routes you to another team for an area but produces no `contacts/` article has missed half of this step.

### Does this article need an `owners` field?

Skip `owners` when the article is about knowledge, not about work:

| Article type | `owners`? |
|--------------|-----------|
| Project, feature, ongoing work, bug being chased, decision (ADR), service overview | **Yes** — add drivers |
| Algorithm explainer, design pattern, concept, gotcha, library docs, learning notes | **No** |

When in doubt: does the article describe "this thing that's happening / has happened"? If yes → `owners`. If it's "how X works in general" with no work-target → skip.

### Contact signals — does this digest need a `contacts/` article?

Create or update `cairn/contacts/<slug>.md` whenever the conversation routes you to **another team** for an area (knowledge that originates outside your own code). This is a separate scan from `owners` above — a batch/scan-style digest (e.g. a week of cross-team Teams/email) is dense with these "找谁" signals:

| Signal in conversation | Action |
|------------------------|--------|
| 「不是我们的事，问 X」/「X 那 team 负责 Y」/「找 X 问」 | Create/update `contacts/<slug>.md` with `kind: external-contact`, add X to `contacts`, set `verified: <today>` |
| 「Jordan 是 billing 那块对接人」 | Create `contacts/<area>.md` (slug from the area name) |
| 「Jordan 不在了，现在是 W」 | Replace Jordan → W in the existing article, bump `verified` |
| Existing contact confirmed still good | Update `verified: <today>` only |

Full signal interpretation, frontmatter template, and update rules: [references/ownership-inference.md](references/ownership-inference.md).

### Resolving names

Every entry in `owners` / `contacts` is a **full name as it appears in the company directory** (e.g. `"Alex Morgan"`, `"Jordan Lee"`) — never email prefixes, nicknames, or initials. Resolve before writing; pause and ask if you can't resolve confidently.

For owner signal interpretation (implicit vs. explicit ownership signals, update rules) and the full contact-article rules, see [references/ownership-inference.md](references/ownership-inference.md). Read it before writing any new `owners` / `contacts` entry.

### Weekly Report Check (conditional)

Add an entry to the current week's `personal/weekly/<year>-<month>.md` if at least one of:

- Conversation references a ticket id matching `[A-Z]{2,}-\d+` (PROJ-4110, OPS-12345, etc.), regardless of outcome
- Conversation produced movement on a named piece of work — either completion ("完成", "shipped", "merged", "done", "finished") OR substantive progress (a design decision made, a chunk implemented, a problem narrowed to its root cause, a concrete next step identified). Shipping is not required; if the session can articulate "what moved forward on X and where it stands now", log it.
- Conversation reports a blocker ("blocker", "卡在", "blocked by", "stuck on")
- User explicitly asks to log work ("记到 weekly", "log this", "add to my week")

Otherwise skip. Pure Q&A, single-file lookups, and exploration without a named work target produce cairn articles only — adding them to weekly is noise.

### Personal task ledger check (conditional)

Maintain follow-up actions in `<personal>/tasks/`, not in weekly notes. Run this check when the conversation creates, updates, blocks, reviews, or completes a concrete action. Skip knowledge-only digests with no next action.

Task files:

- `tasks/active.md` — unfinished work only.
- `tasks/done/YYYY-MM.md` — completed work, grouped by completion month.

Create directories/files on demand. Do not add article frontmatter; `personal/tasks/` is excluded from indexes and lint via `skip_dirs`.

Before a task write, read the [canonical task-ledger contract](../kb/references/task-ledger.md). It is the single definition of field names, active/done templates, unknown values, date provenance and legacy compatibility; do not maintain another abbreviated schema here.

For every new or substantively updated task, capture executor `owner`, `followup_owner`, committed `eta`, external `deadline`, next `follow_up` date, `services` and `members`, alongside the existing status/progress/next/source fields. Dates are ISO or literal `null`; list values are inline JSON arrays or `null`. Unknown fields remain unknown rather than being guessed to complete the template.

Keep delegated work active while the user must follow up. A user/owner ETA correction overrides an older empty page snapshot with dated attribution, not an implied remote update. Do not substitute an external deadline for a delivery ETA or silently reschedule an overdue commitment.

Reconcile before appending: read `active.md`, match the stable key and obvious title equivalence, update in place, and archive only explicitly/evidentially completed work while retaining known ownership/date/service/member metadata. Upgrade touched legacy entries; leave unrelated historical tasks intact. The ledger remains the sole operational source—no independent Kanban or weekly TODO copy unless explicitly requested.

## Step 2: Cite quoted content (inline vs. raw snippet)

Plan citations here. Write a snippet only after Step 3 confirms that the selected article needs the citation. Reuse an existing equivalent source.

If Step 3's article needs to **literally quote** a piece of conversation content — an exchange, a fragment of someone's design rationale, a chunk of terminal output, a specific configuration value — pick a citation pattern by source type and length. If the article synthesizes across the conversation without quoting anything literally (most digests do), skip to Step 3.

Three patterns:

| Quoted content is... | Cite it by... |
|----------------------|---------------|
| Backed by a stable URL (Confluence / Jira / PR / Slack permalink / public blog / GitHub file link) | Inline `[label](url)` next to the claim, or list under `## References`. **Don't copy into raw/.** |
| Not URL-backed, short (≈ one sentence — see the `< 15 words` threshold in [conventions.md → External citations](../kb/references/conventions.md)) | Inline `>` blockquote in article body, source labeled in prose. Example:<br>`> @alice in Teams 2026-05-21: "schema 嵌套别超过 3 层"` **Don't create a raw file.** |
| Not URL-backed, longer (multi-sentence excerpt / full log dump / long design transcript) | Write a snippet file in raw/ and link via the article's `sources:` field. Inlining would harm article readability. |

If none of the rows above describes content you're about to cite, there's no Step 2 work to do — proceed to Step 3.

When the length is borderline, prefer inline — raw files have low recall in practice.

### Writing the raw snippet (only for the third row of the table above)

Path choice:

| Path | When |
|------|------|
| `<cairn>/raw/<author>/YYYY-MM-DD-<slug>.md` | Team-facing: the citing article lives in cairn, and the snippet passes the sensitivity check |
| `<personal>/raw/YYYY-MM-DD-<slug>.md` | Personal use, the citing article lives in personal, or the snippet contains sensitive content that must not enter cairn |

The article's `sources:` field may point to `<cairn>/raw/<author>/...` or to external URLs only — **never** to `<personal>/raw/`, since teammates cannot see your personal namespace.

For `<cairn>/raw/<author>/`: `<author>` is the **file-attribution identifier** — derive from `$USER`, `git config user.email` prefix, or any stable per-machine handle (e.g. `alex`). It namespaces concurrent multi-writer raw/ directories.

This is **not** the same as the article's `owners:` field, which per Step 1.5 requires full company-directory names (e.g. `"Alex Morgan"`). Path-level author = who wrote this file; frontmatter owner = who drives the underlying work.

**Sensitivity check before writing into cairn/raw/.** If the snippet contains any of:

- Customer names / PII / email addresses
- Undisclosed security vulnerabilities
- Internal HR / personnel evaluations
- Sensitive numbers (revenue, salary, etc.)

then either (a) paraphrase in the article instead of quoting, or (b) keep the snippet only in `<personal>/raw/` and cite it from a personal article — do **not** promote to cairn.

### Snippet file structure

```markdown
---
date: YYYY-MM-DD
topic: <primary-topic>
source_context: One sentence saying where this snippet came from — e.g. "@alice in Teams 关于 schema 决策的原话" / "调试 X bug 时的完整 traceback"
tags: [tag1, tag2]
---

# <descriptive title>

<2-3 sentences of surrounding context — what was being discussed and why this snippet matters>

<the quoted content verbatim — preserve URLs and ticket IDs as-is, do not paraphrase>
```

The `source_context` field exists because the snippet no longer lives inside a full session transcript that would have provided that context implicitly. Without it, a teammate reading `<cairn>/raw/<author>/foo.md` six months from now has no way to know what conversation it came from.

## Step 3: Compile into namespaces (Tier 0 → 1 → 2)

### Find the canonical article for each selected topic

Use Tier 0 capability summaries, topic `index.md` files, and `kb-tools.py` search (or `kb-digest manual` when invoking the unified compiler) to locate the canonical article for each selected claim.

Query the entity, decision or question, distinctive identifiers, and relevant old and new terminology. Check candidate index descriptions and excerpts, and read the full winning article before editing. If the shortlist is empty or ambiguous, inspect nearby index **descriptions**, search alternative terminology including article bodies, and read the plausible alternatives. Choose the article that owns this claim even when its filename or source harness differs. Manual work never advances the background session cursor.

### Reconcile existing unverified claims (before merging)

When you're about to merge into an **existing** article, scan it for `> ⚠️ Unverified:` blocks. For each marker, check whether the new conversation provides evidence:

| New evidence | Action |
|--------------|--------|
| **Confirms** the claim (you actually observed / reproduced what was speculated) | Strip the marker. Optionally append `(verified 2026-04-25)`. |
| **Refutes** the claim (actual behavior contradicts what was speculated) | Move the claim to `## Anti-patterns & failed attempts` with the new evidence as rationale. Remove from original location. |
| **No new info** about this claim | Leave the marker as-is. |

False positives (treating unrelated discussion as confirming evidence) are worse than false negatives. When in doubt, leave it.

### Which article to merge into / create

- **Same claim already current** — leave the article and its metadata untouched. Check the other selected claims independently.
- **Same topic, new information** — update the existing article in place. Add any new shareable evidence to the appropriate claim or to `sources`.
- **New concept with enough substance** — create a new article in the most relevant topic directory (`<cairn>/<topic>/<new-article>.md`). "Enough substance" means ≥3 distinct points or ≥150 words of body. Below that, prefer merging into a related article.
- **Spans multiple topics** — place in the most relevant; add `## See Also` to the others.
- **Tangential "ah-ha" insight** — try to append under existing article's `## Related insights`. Only create a dedicated article if BOTH (1) no existing article covers the tangent's topic AND (2) the insight is substantive (≥3 sentences). Otherwise leave in raw.

### Which section within an article

| Content type | Section |
|--------------|---------|
| Final solution / chosen approach / verified fact | `## Key Points` + `## Details` |
| Failed attempts / "tried X but it didn't work because Y" | `## Anti-patterns & failed attempts` |
| Considered alternatives that were rejected | `## Considered & rejected` |
| Tangential observation that doesn't fit main flow | `## Related insights` |
| In-progress / undecided | `## Key Points` with explicit "(in progress)" or "(open)" prefix |
| Cross-references to related articles | `## See Also` |

When the user explicitly replaces A with B for the same scope, put B in the article's current conclusion and revise conflicting summaries. Keep A as dated history or a rejected alternative when its rationale is useful. If the evidence leaves the choice open, describe the uncertainty and attribute each claim. Repeating an earlier decision or describing a historical state does not reverse a newer confirmed decision. Preserve unrelated sections and links.

### Personal content routing

| Content type | Target |
|--------------|--------|
| Work done this week | `<personal>/weekly/<year>-<month>.md` — append to current week section |
| Open follow-up action | `<personal>/tasks/active.md` — update existing task or append new one |
| Completed tracked task | `<personal>/tasks/done/YYYY-MM.md` — move out of active, archive by completion month |
| Learning progress | `<personal>/learning/<topic>.md` |
| Profile insight | `<personal>/profile/about.md`, `strengths.md`, or `preferences.md` |
| Personal decision | Create or update in appropriate directory |

**Weekly file format** — Before appending, resolve the current ISO week's Monday and use the month file for that week-start date, then get current week info:

```bash
python3 "$KB_TOOLS" week-info <personal>/weekly/<year>-<month>.md
```

Weekly notes live in `weekly/<year>-<month>.md` files, with the month heading at `##` level and weeks at `###` level. The year file (`weekly/<year>.md`) is an index linking to the monthly files, not an append target. Completed items go directly under the week heading. Optional subsections: `#### Key Decisions`, `#### Progress` (named work moved forward but not shipped — what advanced, current state, next step), `#### Blockers`, `#### KB Output` (listing any cairn articles created/updated during this digest).

Read the week's existing entries before writing. Update the same work item in place if it has moved forward, and skip an identical progress or KB Output entry. Create a missing month file or week section and update the link if the optional year index exists. Order weeks by their Monday dates, including weeks that cross a month or year boundary.

## Step 4: Cross-link

- Add `[[wikilinks]]` between related articles within the same namespace.
- For cross-namespace references, use plain `[[wikilinks]]` (Obsidian resolves by filename).
- Update See Also sections where relevant.
- Every new article should link to at least one other article.

## Step 5: Regenerate indexes (Tier 1 + namespace root)

`kb-digest` regenerates indexes automatically for its writes. For direct article or weekly edits during an interactive `/kb-digest`, run the applicable index command once after editing (skip index and `log.md` work for a no-op or a task-only change):

```bash
python3 "$KB_TOOLS" update-index --namespace cairn --recursive --quiet
python3 "$KB_TOOLS" update-index --namespace personal --quiet
```

The `description` in each article's frontmatter is the canonical one-line summary; the index is regenerated from it.

Append one summary of this invocation's substantive article/weekly changes to each affected namespace's `log.md`. A replay of already-recorded material adds no entry.

```markdown
## [YYYY-MM-DD] digest | <primary topic>
- Raw snippet(s): <list of new raw files, or "none">
- Created: <new article title> (if any)
- Updated: <updated article title> (if any)
```

## Step 6: Refresh Tier 0 in configured instruction files

If any cairn article was created/updated/removed in this digest, refresh the Tier 0 capability summary:

```bash
python3 "$KB_TOOLS" capability --namespace cairn --inject --quiet
```

This rewrites only the section between the BEGIN/END markers in each enabled
`capability_targets` file from `~/.kb-digest/kb-config.json`. The rest of each
instruction file is untouched. Idempotent — safe to run every time. Codex's
standard global target is `~/.codex/AGENTS.md`; `CODEX.md` requires Codex's
`project_doc_fallback_filenames` setting before Codex will read it.

If only personal-namespace content changed, skip this step (personal has no Tier 0).

## Step 7: Commit cairn changes (local-only, no push)

If cairn articles were created or updated in this digest, stage only this invocation's verified cairn files (articles, raw snippets, updated `index.md`, and `log.md`) and commit locally in the cairn working copy. **Do not push** — use `kb-digest sync` to exchange with teammates.

`<cairn>` below is the absolute cairn path already resolved in Step 0 (`config --paths`):

```bash
git -C "<cairn>" add -- <changed-paths...>
git -C "<cairn>" diff --cached --quiet || git -C "<cairn>" commit -m "digest: <one-line primary topic>"
```

Skip the commit if the digest was personal-only or made no changes. Report any unrelated pre-existing dirty files left unstaged. The user shares local commits via `kb-digest sync`.

## Article format (cairn namespace)

See [references/article-template.md](references/article-template.md) for the full markdown skeleton: required frontmatter fields, optional fields (`freshness`, `code_refs`, `cited_at`), and the canonical body sections (`## Key Points`, `## Details`, optional `## Considered & rejected`, `## Anti-patterns & failed attempts`, `## Related insights`, `## References`, `## See Also`). Read it before creating a new article.

## Conventions specific to kb-digest

- **Never hand-edit `index.md`** — always go through `update-index`. The frontmatter `description` is the canonical summary.
- **Default to greedy capture, narrow to selective on structure** — extracting both positive and negative knowledge is the goal (Step 1); avoiding stub-article sprawl is achieved by the merge-vs-create rule (Step 3).
- **Raw snippets are opt-in references, not session archives.** Only write a raw file when an article literally quotes content that (a) has no stable URL AND (b) is too long to inline cleanly. For short no-URL quotes, use an inline `> ` quote block in the article body with the source labeled in prose. For URL-backed sources, cite the URL in the article — never copy.
- **Default to cairn** — only fall to personal if the content is private by judgment criteria (PII / weekly / profile / sensitive) or the user explicitly tags it private.
- Chinese content is fine — write in whatever language the conversation was in.
- Keep articles concise. If an article grows beyond `oversized_words` (config: 800), `kb-digest tidy` will surface it; split into sub-topics when that happens.
- Refresh Tier 0 in Step 6 when a Cairn article changed.

## Advanced: Manual session archival

If the user explicitly asks to archive the full session verbatim (e.g. "this conversation is worth keeping end-to-end"), `dump-session.py` is available as an on-demand tool:

```bash
python3 "$SKILL_DIR/scripts/dump-session.py" \
  --output <personal>/raw/ \
  --slug <kebab-case-topic>
```

Writes only to `<personal>/raw/` — full session dumps must never enter cairn. The default kb-digest workflow does **not** invoke this script; Step 2 covers normal citation cases.

## Unified Digest Engine (`kb-digest`) — Cross-Agent Manual, Background & Growth Summary

`kb-digest` provides the unified three-channel compiler shared across **Pi, Codex, Claude Code, and Antigravity** (Channel A: `cairn`/`personal` KB via constrained agentic digest + fail-closed `cairn:` Critic; Channel B: `personal/tasks/` Kanban ledger; Channel C: `personal/weekly/`, `learning/`, `profile/preferences.md`, and `cairn/contacts/`). State and manual/auto receipts live in `~/.kb-digest/`.

- **Manual digest via unified engine** (records a `manual` receipt so the background daemon deduplicates without advancing the live session cursor):
  ```bash
  python3 "$SKILL_DIR/kb-digest" manual \
    --input /path/to/payload.json \
    --scope "<optional topic focus>"
  ```
- **On-demand work & growth trajectory summary** (derived directly from `personal/weekly/*.md` and `personal/tasks/done/*.md` — no separate `growth-log.md`):
  ```bash
  python3 "$SKILL_DIR/kb-digest" growth-summary --months 2026-11 2026-12
  ```
- **Inspect background daemon, health & monthly audit trail**:
  ```bash
  python3 "$SKILL_DIR/kb-digest" doctor
  python3 "$SKILL_DIR/kb-digest" status
  python3 "$SKILL_DIR/kb-digest" audit --limit 20 --diff
  ```
- **Configure & toggle**: Run `kb-digest setup` for interactive onboarding, `kb-digest enable` / `kb-digest disable` to pause/resume, `kb-digest config show` / `kb-digest config set <key> <value>` (e.g. `mode update-only`, `runtime pi`, `channel.tasks off`), and `kb-digest agents list|install|remove`.
- Background runs intentionally skip Tier 0 `capability --inject` and `cairn/` git commits so manual `/kb-digest`, `kb-digest sync`, and `kb-digest tidy` retain full control.

## Related

- Unified 4-agent CLI: `kb-digest` (backed by `kb-digest-core`, standalone home `~/.kb-digest/`)
- `/kb` — Search and query the knowledge base
- `kb-digest sync` — Sync local cairn working copy with the team git remote (on-demand `--remote`)
- `kb-digest tidy` — Health check, safe index repair, and optional `--deep` semantic review
- `kb-digest setup` / `kb-digest doctor` — Interactive setup (with auto v1→v2 migration) and diagnostics
