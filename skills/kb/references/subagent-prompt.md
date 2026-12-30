# Subagent prompt template (kb reference)

Used by `/kb` Step 4 when escalating to a subagent for queries that benefit from query expansion or cross-cutting reads. The SKILL.md keeps the expansion rules and examples; this file holds the actual prompt to pass to the subagent.

## Template

```
Search the knowledge base for articles related to: {expanded_query}

Scope: {scope}

Follow the unified caller-intent search flow (do NOT rely on small-LLM query expansion — pass your enriched query via the query string and optional `--terms`):
1. Run `python3 "kb-digest" search "{expanded_query}" --mode rerank --scope {scope} --top-k 8` (use `--mode answer` when you want a grounded synthesis alongside `hits[]`, or `--mode fast` for pure exact-identifier lookup; add `--include-weekly` only for weekly logs).
2. Inspect `confidence`, `has_relevant_match`, `hits[]` (with `reason`, `matched_sections` & `outline`), and `related[]` (1-hop `[[wikilink]]` companions). If `confidence` is `low` or `none`, retry with your own bilingual synonyms or fall back to Tier 0 + Grep before concluding empty.
3. Read according to the task need (not just byte count):
   - If `--mode answer` returned `answer_sufficient: true` and no verbatim code/SQL/table is required, return the grounded `answer` with its `citations[]` and paths.
   - Otherwise read the exact needed section with `python3 "kb-digest" read "<ref>" --focus "{expanded_query}" --budget 4000` (table-header preserving) or read the full file (`--full` / `Read`) when complete context is needed.

Return strategy by volume (small / medium / large — same as main-agent flow).

For each article, include: title, full path, namespace, content/summary.
```

## Substitution

- `{expanded_query}` — the query after applying the Step 4 expansion rules (specificity, multiple keywords, domain context)
- `{scope}` — `cairn`, `personal`, or `all` (from `--scope` flag, default `all`)

## Volume-based return strategy (same as main-agent flow)

- **Small** (1–2 articles): full content as-is, with file path + namespace
- **Medium** (3–5 articles): full content for the most relevant; key sections + summary for the rest
- **Large** (many articles or very long): summarize key findings per article; offer to drill in
