# Ownership / contact inference (kb-digest reference)

Detailed rules for filling the `owners` / `contacts` frontmatter fields when a digest produces a cairn article. Read this when `kb-digest` Step 1.5 sends you here — i.e. when you're about to add or modify an owner/contact entry.

For the runtime trigger conditions and the "should this article have owners at all?" decision, see `SKILL.md` → Step 1.5. This file covers the **how** (resolution rules, handle format, signal interpretation), not the **whether** (which the SKILL keeps).

## Author ≠ Owner — the foundational rule

- **Author** = whoever edited the article file (recoverable from `git blame`; never written to frontmatter).
- **Owner** = whoever is *currently* doing the work the article describes — driving, deciding, debugging, building.

Writing or editing an article does **not** automatically make the author an owner. Conversely, owners do **not** need to explicitly say "I am the owner" — the LLM **infers** ownership from driver behavior in the conversation.

## Handle convention: ALWAYS use full names

Every entry in `owners` / `contacts` lists must be a **full name as it appears in the company directory** (team chat / company directory display name), e.g. `"Alex Morgan"`, `"Jordan Lee"`. **Never** use:

- Email prefixes (`alex_morgan`, `alex`)
- Nicknames or chat handles (`alice`, `@bob`)
- Initials or partial names (`A.M.`, `Jordan` alone)

Reason: at 30-person team scale, "alice" / "alex" collide or are ambiguous; full names match the company directory unambiguously. The `kb-tools.py who --handle <substring>` query is case-insensitive substring match, so users still query with `who --handle Jordan` and hit `"Jordan Lee"` — but the **stored** value must be canonical.

Conversation rarely says full names. **Resolve before writing**:

| Conversation says | Resolve to (write this in frontmatter) |
|-------------------|-----------------------------------------|
| 「我」/「I」 | The current user's full name. Lookup order: `git config user.name` in cwd, then CLAUDE.md `userEmail` (derive full name from email prefix only if directory lookup is impossible). For example: `"Alex Morgan"`. |
| 「alice 改了…」/「@bob」 | Find the full name via conversation context, MCP Teams/Outlook directory lookup, or recent git author. Write the full name. |
| 「Jordan (Platform) 那块对接人」 | `"Jordan Lee"` — full name only; the role/team belongs in the `team:` field, not in the handle. |

If full name cannot be resolved confidently, **pause and ask the user** ("what's `<nickname>`'s full name?"). A wrong-but-plausible nickname in the kb is harder to fix later than a brief pause now.

## Implicit owner signals (infer without explicit declaration)

When the conversation shows someone is actually doing the work, add their full name (per Handle convention above) to the article's `owners` list:

| Signal in conversation | Action |
|------------------------|--------|
| 「我提了 PR / I pushed a commit / 我在调 X bug」 | Resolve 「我」 → current user's full name → add |
| 「alice 的 PR / bob 改了 dedup / carol 在 debug」 | Resolve nickname → full name → add |
| 「X 决定走 Y 方案 / X 选了 simhash」 | Resolve X → full name → add |
| 「assigned to X / X 接了 PROJ-1234 / X 拿了这个 ticket」 | Resolve X → full name → add |
| 「review by X / X merged」 | Resolve X → full name → add (reviewer is also a driver) |

Multiple drivers in one conversation → all of them get added (co-owner is natural).

## Explicit owner-change signals (less common but unambiguous)

| Signal | Action |
|--------|--------|
| 「X 不再做这个 / X 转去别的 team / X 不在了」 | Remove X from `owners` |
| 「以后这块归 Y」 | Add Y. **Don't** auto-remove existing owners unless conversation also says so. |
| 「Y 接 X 的班」 | Add Y. Remove X only if conversation makes that explicit. |

## Contact signals (external-contact articles)

For knowledge that originates from another team:

| Signal | Action |
|--------|--------|
| 「不是我们的事，问 X / X 那 team 负责 Y / 找 X 问」 | Create or update `cairn/contacts/<slug>.md` with `kind: external-contact`, `contacts: [<X>]`, `verified: <today>` |
| 「Jordan 是 billing 那块对接人」 | Create `cairn/contacts/billing-platform.md` (slug derived from the area name) |
| 「Jordan 不在了，现在是 W」 | In existing contacts/<slug>.md, replace Jordan with W in `contacts` list, update `verified: <today>` |
| Conversation confirms an existing contact is still good | Update only `verified: <today>` |

External-contact frontmatter template:

```yaml
---
title: <area or module name>
description: 80-char one-liner about what this team / module does
tags: [contact, <other-tags>]
sources: [<raw snapshot path if any>]
kind: external-contact
contacts: [<handle>]
team: <external team name>          # optional
verified: YYYY-MM-DD                # required
updated: YYYY-MM-DD
---
```

## Update rules (flat list, no past)

- New owner/contact in the list → **append** (deduplicate, case-preserving)
- Owner/contact leaves (explicit signal only) → **remove** from list
- Co-owner: just multiple entries in the same list
- **No** `past_owners` / `past_contacts` field — historical context is recoverable from `git blame` (each owner add/remove is its own commit)
