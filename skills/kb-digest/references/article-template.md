# Cairn article template (kb-digest reference)

Use this as the structural skeleton when writing a new cairn-namespace article. Optional sections are marked — include them only when they apply.

```markdown
---
title: "Article Title"
description: "One-line summary of what this article covers and why it matters (max 80 chars)"
tags: [tag1, tag2]
sources: [cairn/raw/<author>/YYYY-MM-DD-slug.md]
freshness: "2026-09 截止有效，平台限额变更需重查"
updated: YYYY-MM-DD
code_refs:                           # Optional. Code anchored references.
  - repo: <id>
    path: <path>
    symbol: <symbol-name>
    last_seen_sha: <sha>
cited_at:                            # Optional. External citations with access dates.
  - url: <url>
    accessed: YYYY-MM-DD
---

# Article Title

One-paragraph overview.

## Key Points
- Point 1
- Point 2

> ⚠️ Unverified: Optional inline marker — use whenever the surrounding claim was inferred (docs, reasoning, model output) rather than directly observed. Can appear inside any section. See conventions.md for full rules.

## Details
Deeper explanation, organized by subsections as needed.

## Considered & rejected
<!-- Optional. Include when this article documents a decision and there were real alternatives. -->
- **Approach X** — rejected because Y.

## Anti-patterns & failed attempts
<!-- Optional. Include when this article documents problem-solving and failures preceded the chosen fix. -->
- **Tried X** — looked correct but Y happened. Root cause: Z.

## Related insights
<!-- Optional. Tangential observations made while researching this topic. -->
- During investigation, observed that ...

## References
<!-- Optional. External canonical sources / deeper reading not tied to one specific claim. -->
- [PROJ-4110](https://jira.example.com/browse/PROJ-4110) — original ticket
- [Elasticsearch 8.x scroll API](https://www.elastic.co/guide/...) — accessed YYYY-MM-DD

## See Also
- [[Related Article]]
```

## Required vs optional frontmatter

Required per `kb-config.json → namespaces.cairn.required_fields`: `title`, `description`, `tags`, `sources`, `updated`.

Optional but useful: `freshness` (time-sensitive content only), `code_refs`, `cited_at`. See [conventions.md → Article frontmatter](../../kb/references/conventions.md) for full schema and the `freshness` field's stale-detection semantics.

## Required vs optional body sections

| Section | When to include |
|---------|-----------------|
| `## Key Points` | Always |
| `## Details` | Always |
| `## Considered & rejected` | Article documents a decision with real alternatives |
| `## Anti-patterns & failed attempts` | Problem-solving article where failures preceded the fix |
| `## Related insights` | Tangential observations from investigation |
| `## References` | External canonical sources not tied to one specific inline claim |
| `## See Also` | Cross-references to related articles (`[[wikilinks]]`) |

The `> ⚠️ Unverified:` marker is **inline**, not a section — drop it inside any section where the surrounding claim is inferred rather than observed. See [conventions.md → Epistemic markers](../../kb/references/conventions.md) for the full rules.
