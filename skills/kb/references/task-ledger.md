# Personal task ledger contract

This is the canonical task format for `/kb-digest` (writer), `/kb` (reader), and task-based weekly/check-in output. Keep operational state in `personal/tasks/`; do not maintain an independent board, weekly TODO list, or knowledge article as a second task database.

## Files and identity

- `tasks/active.md`: unfinished work, one unchecked item per case/action.
- `tasks/done/YYYY-MM.md`: checked items completed in that month.
- No article frontmatter, generated index entries, or task-only namespace log entries.
- Stable key priority: ticket ID → PR URL → repo + branch → descriptive slug. Reconcile by key and obvious title equivalence before appending. Reassignment and ETA changes update the same item, not a duplicate.
- Active status is one of `todo`, `in_progress`, `blocked`, `waiting_review`. Delegation is not completion or a new status. Archive only on explicit completion or evidence; an elapsed date is not completion.

## Active fields

New items and existing items substantively updated by a digest use all fields below, in this order. Read unchanged legacy items without forcing a bulk rewrite; missing tracking metadata is unknown, not an implied owner/date.

| Field | Format | Meaning |
|---|---|---|
| `created` | `YYYY-MM-DD` | First captured date; preserve on updates. |
| `updated` | `YYYY-MM-DD` | Date of the latest substantive update. |
| `status` | Active enum above | Actual work state, independent of who executes. |
| `owner` | Full company display name or `null` | Current executor/accountable driver. Do not assign the personal-ledger owner automatically. |
| `followup_owner` | Full company display name or `null` | Person responsible for following up. May differ from the executor after delegation. |
| `eta` | `YYYY-MM-DD` or `null` | Latest explicitly committed/confirmed completion estimate. Not the platform deadline or a guessed target. |
| `deadline` | `YYYY-MM-DD` or `null` | External hard deadline, such as retirement, release, or customer commitment. Explain its scope in `progress` or `source`. |
| `follow_up` | `YYYY-MM-DD` or `null` | Agreed or explicitly chosen next check-in date. Do not copy ETA here without evidence. |
| `services` | Inline JSON array of service/repo identifiers, or `null` | Affected services supported by the source. Keep exact identifiers. |
| `members` | Inline JSON array of full company display names, or `null` | Known participants. Execution/follow-up roles come from the two owner fields; other roles can be explained in `progress`. |
| `progress` | Factual prose | Current state, scope, dependencies and verification boundary; no assumed completion. |
| `next` | Concrete action | Next action to perform or follow up, rather than an unqualified “follow up.” |
| `source` | Markdown links / dated attribution | Ticket, PR, commit, note or explicit user/owner confirmation supporting the state and dates. |

Unknown scalar/list values are the literal `null`; show “待确认” in human-facing summaries. Use `[]` only when an empty list is known, not as a substitute for missing information. Do not append prose to date values. Preserve explanations in `progress`, `source`, or the optional fields below.

Optional fields, after the core fields:

| Field | Format | Meaning |
|---|---|---|
| `tracking` | `self` / `delegated` / `null` | Convenience label; does not replace either owner or status. |
| `dependencies` | Prose or `null` | External support, prerequisite or blocker and its known contact. |
| `eta_source` | Dated attribution/link | Explicit provenance for ETA when the item has multiple sources. |

```markdown
# Active tasks

- [ ] CASE-123 Example delegated migration
  - created: 2026-01-12
  - updated: 2026-01-13
  - status: in_progress
  - owner: Alex Morgan
  - followup_owner: Jordan Lee
  - eta: 2026-01-20
  - deadline: 2026-01-27
  - follow_up: null
  - services: ["example-service"]
  - members: ["Alex Morgan", "Jordan Lee"]
  - progress: Alex is evaluating replacements. The external service retires January 27; this is not the January 20 delivery ETA.
  - next: Jordan will ask Alex to confirm the first results check-in date.
  - source: User handoff and ETA confirmation, 2026-01-13; external retirement notice.
  - tracking: delegated
```

Example names and dates are illustrative, never defaults for real tasks.

## Update and evidence rules

1. Read the active ledger before writing. Preserve the stable key, `created`, confirmed dates, participant roles, source links and task history unless new evidence changes them.
2. A direct user/owner correction can update an earlier page snapshot. Attribute the correction and its date; do not let an older empty tracker field erase a newly confirmed ETA. Do not imply the external tracker was updated unless it actually was.
3. Store only dates supported by the conversation/source. Resolve abbreviated dates from clear year context; ask if the year or date meaning is genuinely ambiguous. Do not invent an ETA, follow-up date, service or person merely to fill the schema.
4. Do not move an overdue ETA forward, clear it, or substitute `deadline` for it. Preserve the commitment and flag it as overdue when answering. Update it only on a new explicit commitment and retain the change context.
5. Delegated work remains active while the user has follow-up responsibility. Describe the user's next action as follow-up/review, not as doing the executor's implementation.
6. When upgrading a legacy item, preserve its existing narrative and evidence. Add unsupported metadata as `null`, without treating old `updated` values as proof of current Jira/PR status. Leave unrelated historical items untouched.

## Done archive

Move the completed item out of active only when completion is explicit or evidenced. Preserve known executor, follow-up owner, committed ETA, deadline, services and members for later review; do not turn a completed planning decision into a claim that deferred implementation shipped.

```markdown
# Done 2026-01

- [x] CASE-123 Example delegated migration
  - created: 2026-01-12
  - completed: 2026-01-19
  - owner: Alex Morgan
  - followup_owner: Jordan Lee
  - eta: 2026-01-20
  - deadline: 2026-01-27
  - services: ["example-service"]
  - members: ["Alex Morgan", "Jordan Lee"]
  - outcome: Migration shipped and the follow-up was closed.
  - evidence: Explicit completion confirmation / deployment evidence.
```

If a concrete follow-up remains, keep it active or split it into a separately keyed action. Do not archive it just because one implementation sub-step finished.

## Query and report behavior

- Read `active.md` directly for tasks, follow-ups, ETA, executor or service/member filters. Read done archives only for requested completion history.
- Preserve and distinguish execution owner, follow-up owner, ETA, external deadline and follow-up date. Missing legacy fields are “待确认,” not derived from a different date/person.
- For “what should I follow up,” use `followup_owner`, `next` and `follow_up`; explicitly flag passed ETA/deadline dates, and separate undated work instead of silently excluding it. Use the user's date/timezone when known.
- Filter services by identifiers and people by full-name/substring match. Keep “executed by X” distinct from “involving X.” State which file/date was checked; do not describe local stale records as live Jira verification.
- In weekly/check-in output, use the ledger for current follow-up state, keep historical progress dated, and do not present another person's delegated implementation as the user's own completed work.

## Acceptance scenarios

| Scenario | Required result |
|---|---|
| Work delegated to one person, user keeps follow-up | Distinct owners, active status, no duplicate item. |
| Committed ETA differs from platform retirement date | Separate ISO `eta` and `deadline`; `follow_up` stays unknown unless agreed. |
| User confirms ETA after an older tracker snapshot had no date | Apply the confirmed ETA with dated user attribution; do not claim a remote update. |
| Legacy item lacks owner/dates/service/member metadata | Preserve its content, show unknowns, and upgrade only when substantively touched. |
| ETA passes without completion evidence | Remain active and flag overdue; do not reschedule or complete automatically. |
| User chooses the existing ledger instead of building a board | Record the decision and completed schema work; never claim a Kanban was delivered. |
