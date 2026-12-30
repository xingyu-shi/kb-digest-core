"""Deterministic unified-replace patcher, 7 structural/privacy guards, and table-header-preserving Markdown slicer."""
from __future__ import annotations

import re

from .common import REDACTED, has_secret

# Guard 6: Local OS home directories (case-sensitive for Unix `/Users/<name>` & `/home/<name>` so REST API
# paths like `/users/history/list` never false-positive; Windows drive paths and `file://` URIs stay case-insensitive;
# still excludes REST placeholders like `/Users/me` or `/users/{id}`).
_HOME_CAND_RE = re.compile(
    r"(?:^|[\s`\"'(=:])(?:"
    r"(file:///(?:[Uu]sers|[Hh]ome)/([A-Za-z0-9._-]+)(?:/|\b))"
    r"|(/Users/([A-Za-z0-9._-]+)(?:/|\b))"
    r"|(/home/([A-Za-z0-9._-]+)(?:/|\b))"
    r"|([A-Za-z]:[/\\][Uu]sers[/\\]([A-Za-z0-9._-]+)(?:[/\\]|\b))"
    r")"
)
_REST_USER_EXCLUSIONS = frozenset({"me", "self", "current", "id", "{id}", "<id>", "{user_id}", "<user>"})

# Guard 7a: Email addresses
MAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# Guard 7b: Raw RFC1918 host/pod private IPs (blocks http://10.20.30.40/api AND 10.20.30.40/32,
# while exempting subnet CIDR doc examples like 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 and v10.1.2.3)
PRIVATE_IP_RE = re.compile(
    r"(?<![\d.vV])((?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}))(?:/(\d{1,2}))?(?![\d]|\.\d)"
)
_DOC_EXAMPLE_IPS = frozenset({"10.0.0.0", "172.16.0.0", "192.168.0.0", "192.168.1.1", "10.0.0.1"})

# Guard 4: Obsidian wikilinks, Markdown links, and bare URLs
REFERENCE_RE = re.compile(r"\[\[[^\]]+\]\]|\[[^\]]+\]\([^)]+\)|https?://[^\s)>]+")

_HEADING_RE = re.compile(r"(?m)^(#{1,3}\s+.+)$")
_SEARCH_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,}|[\u4e00-\u9fff]{2,}")


def _norm_ref(raw: str) -> str:
    if raw.startswith(("http://", "https://")):
        return raw.rstrip(".,;:!?。；，")
    return raw


def _extract_local_home_paths(text: str) -> set[str]:
    paths: set[str] = set()
    for m in _HOME_CAND_RE.finditer(text):
        raw_path = m.group(1) or m.group(3) or m.group(5) or m.group(7) or ""
        user = (m.group(2) or m.group(4) or m.group(6) or m.group(8) or "").casefold()
        if not raw_path or user in _REST_USER_EXCLUSIONS:
            continue
        if raw_path.startswith("/Users/") and re.search(r"(?i)\b(?:GET|POST|PUT|PATCH|DELETE)\s+$", text[: m.start(3)]):
            continue
        paths.add(raw_path.rstrip("/\\").casefold())
    return paths


def has_local_home_path(text: str) -> bool:
    return bool(_extract_local_home_paths(text))


def _extract_private_ips(text: str) -> set[str]:
    ips: set[str] = set()
    for m in PRIVATE_IP_RE.finditer(text):
        ip = m.group(1)
        cidr = m.group(2)
        if ip in _DOC_EXAMPLE_IPS:
            continue
        if cidr and int(cidr) in (8, 12, 16, 20, 24) and ip.endswith(".0"):
            continue
        ips.add(ip)
    return ips


def split_frontmatter(text: str) -> tuple[str, str]:
    lines = text.splitlines(keepends=True)
    if lines and lines[0].rstrip("\r\n") == "---":
        for i in range(1, len(lines)):
            if lines[i].rstrip("\r\n") == "---":
                end = sum(len(ln) for ln in lines[: i + 1])
                return text[:end], text[end:]
    return "", text


def bump_frontmatter_updated(text: str, today: str) -> str:
    """Monotonically bump YAML frontmatter `updated:` date (never regress an existing newer date backward!)."""
    fm, body = split_frontmatter(text)
    if not fm:
        return text
    m = re.search(r"(?m)^updated\s*:\s*['\"]?(\d{4}-\d{2}-\d{2})['\"]?", fm)
    if m:
        existing = m.group(1)
        effective = existing if (re.match(r"^\d{4}-\d{2}-\d{2}$", today) and existing > today) else today
        if effective == existing:
            return text
        new_fm = re.sub(r"(?m)^updated\s*:.*$", f"updated: {effective}", fm, count=1)
        return new_fm + body
    if re.search(r"(?m)^updated\s*:", fm):
        new_fm = re.sub(r"(?m)^updated\s*:.*$", f"updated: {today}", fm, count=1)
        return new_fm + body
    idx = fm.rfind("---")
    if idx > 0:
        return fm[:idx] + f"updated: {today}\n" + fm[idx:] + body
    return text


def split_sections(markdown_text: str) -> list[dict]:
    _, body = split_frontmatter(markdown_text)
    lines = body.splitlines()
    sections = []
    cur_heading = "(intro)"
    cur_level = 0
    cur_lines: list[str] = []
    in_fence = False
    for line in lines:
        if re.match(r"^ {0,3}(`{3,}|~{3,})", line):
            in_fence = not in_fence
        m = re.match(r"^(#{1,6})\s+(.+)$", line) if not in_fence else None
        if m:
            if cur_lines or cur_heading != "(intro)":
                sections.append({"heading": cur_heading, "level": cur_level, "text": "\n".join(cur_lines).strip()})
            cur_heading = line.strip()
            cur_level = len(m.group(1))
            cur_lines = [line]
        else:
            cur_lines.append(line)
    if cur_lines or cur_heading != "(intro)":
        sections.append({"heading": cur_heading, "level": cur_level, "text": "\n".join(cur_lines).strip()})
    return sections


def article_outline(markdown_text: str, limit: int = 24) -> str:
    headings = [s["heading"] for s in split_sections(markdown_text) if s["heading"] != "(intro)"]
    return " | ".join(headings[:limit])


# ---------------- Table-Header-Preserving Markdown Section Slicer ----------------
def _split_camel_parts(tok: str) -> list[str]:
    """Split camelCase/PascalCase identifiers into lowercase sub-tokens (e.g. `v1easSetupStatus` -> `v1eas`, `setup`, `status`)."""
    parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+", tok)
    return [p.casefold() for p in parts if len(p) >= 2]


def _tokenize_focus(query_text: str) -> tuple[list[str], list[str]]:
    primary: list[str] = []
    seen: set[str] = set()
    raw_matches = [m.group(0).strip("._-") for m in _SEARCH_TOKEN_RE.finditer(query_text)]
    for raw_tok in raw_matches:
        tok = raw_tok.casefold()
        if tok and tok not in seen:
            seen.add(tok)
            primary.append(tok)
        if "\u4e00" <= tok[:1] <= "\u9fff" and len(tok) > 2:
            for i in range(len(tok) - 1):
                bg = tok[i : i + 2]
                if bg not in seen:
                    seen.add(bg)
                    primary.append(bg)
    sub_tokens: list[str] = []
    seen_sub: set[str] = set()
    for raw_tok in raw_matches:
        tok = raw_tok.casefold()
        if any(sep in tok for sep in ("_", "-", ".")):
            for part in re.split(r"[_.-]+", tok):
                if len(part) >= 2 and part not in seen and part not in seen_sub:
                    seen_sub.add(part)
                    sub_tokens.append(part)
        if any(c.isupper() for c in raw_tok[1:]):
            for part in _split_camel_parts(raw_tok):
                if len(part) >= 2 and part not in seen and part not in seen_sub:
                    seen_sub.add(part)
                    sub_tokens.append(part)
    return primary, sub_tokens


def trim_large_section(section: str, tokens: list[str], budget: int) -> str:
    """Trim an oversized section while preserving its heading, Markdown table header (`| col |` + `|---|`), and ±2 context lines."""
    if len(section) <= budget:
        return section
    lines = section.splitlines()
    if not lines:
        return section[:budget]
    selected_idx: set[int] = {0}
    # Preserve Markdown table header block near the top of the section (or immediately preceding matched table rows)
    table_headers: dict[int, tuple[int, int]] = {}
    i = 1
    while i < len(lines):
        if lines[i].lstrip().startswith("|"):
            start = i
            hdr_end = i + 1 if (i + 1 < len(lines) and lines[i + 1].lstrip().startswith("|") and "-" in lines[i + 1]) else i
            j = hdr_end + 1
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                table_headers[j] = (start, hdr_end)
                j += 1
            if start < 8:
                selected_idx.add(start)
                selected_idx.add(hdr_end)
            i = j
        else:
            i += 1

    low_tokens = [t.casefold() for t in tokens if t]
    hit_indices = [idx for idx, line in enumerate(lines) if any(t in line.casefold() for t in low_tokens)]
    for idx in hit_indices:
        if idx in table_headers:
            h_start, h_end = table_headers[idx]
            selected_idx.add(h_start)
            selected_idx.add(h_end)
        for ctx in range(max(0, idx - 2), min(len(lines), idx + 3)):
            selected_idx.add(ctx)
    if len(selected_idx) <= 3:
        return section[:budget]
    ordered = sorted(selected_idx)
    out_lines: list[str] = []
    prev = -1
    used = 0
    for idx in ordered:
        gap = "...\n" if prev >= 0 and idx > prev + 1 else ""
        candidate = gap + lines[idx] + "\n"
        if used + len(candidate) > budget:
            break
        if gap:
            out_lines.append("...")
        out_lines.append(lines[idx])
        used += len(candidate)
        prev = idx
    return "\n".join(out_lines)[:budget]


def extract_relevant_body(body: str, focus_query: str, cap: int) -> tuple[str, bool, list[str]]:
    """Return full body if within `cap`, else extract highest-scoring sections with table-header preservation.

    Returns `(extracted_text, was_truncated, omitted_headings)`.
    """
    if len(body) <= cap:
        return body, False, []
    # Split outside fenced code blocks by `#{1,4}` headings
    lines = body.splitlines(keepends=True)
    in_fence = False
    split_offsets: list[tuple[int, str]] = []
    offset = 0
    for ln in lines:
        if re.match(r"^ {0,3}(`{3,}|~{3,})", ln):
            in_fence = not in_fence
        elif not in_fence and re.match(r"^#{1,4}\s+.+", ln):
            split_offsets.append((offset, ln.strip()))
        offset += len(ln)
    if not split_offsets:
        return body[:cap], True, []

    preamble = body[: split_offsets[0][0]].strip()
    sections: list[tuple[str, str]] = []
    for idx, (start, heading) in enumerate(split_offsets):
        end = split_offsets[idx + 1][0] if idx + 1 < len(split_offsets) else len(body)
        sections.append((heading, body[start:end].strip()))

    clean_focus = focus_query.strip()
    primary, sub_tokens = _tokenize_focus(clean_focus)
    all_tokens = primary + sub_tokens
    if not all_tokens:
        return body[:cap], True, [h[:80] for h, _ in sections[:40]]

    sec_lower = [(h.casefold(), text.casefold()) for h, text in sections]
    df = {tok: sum(1 for _, txt in sec_lower if tok in txt) for tok in all_tokens}

    phrase = clean_focus.casefold() if len(clean_focus) >= 3 else ""
    scored: list[tuple[float, int]] = []
    for idx, (h_l, txt_l) in enumerate(sec_lower):
        score = 0.0
        if phrase:
            if phrase in h_l:
                score += 20.0
            elif phrase in txt_l:
                score += 10.0
        for tok in primary:
            ch = h_l.count(tok)
            cb = min(txt_l.count(tok), 10)
            if ch or cb:
                score += (1.0 / max(1, df.get(tok, 1))) * (4.0 * ch + 1.0 * cb)
        for tok in sub_tokens:
            ch = h_l.count(tok)
            cb = min(txt_l.count(tok), 6)
            if ch or cb:
                score += (0.5 / max(1, df.get(tok, 1))) * (2.0 * ch + 0.5 * cb)
        if score > 0:
            scored.append((score, idx))

    if not scored:
        return body[:cap], True, [h[:80] for h, _ in sections[:40]]

    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen: dict[int, str] = {}
    used = 0
    preamble_chunk = ""
    if preamble:
        preamble_chunk = preamble[: min(len(preamble), 1200, cap // 4)]
        used += len(preamble_chunk) + 2

    rare_tokens = sorted(primary, key=lambda t: df.get(t, 1))[:8] or all_tokens[:8]
    top_sec_score = scored[0][0]
    for sec_score, idx in scored:
        sec_text = sections[idx][1]
        sep = 2 if (chosen or preamble_chunk) else 0
        remaining = cap - used - sep
        if remaining <= 240:
            break
        if len(sec_text) <= remaining:
            chosen[idx] = sec_text
            used += len(sec_text) + sep
        elif not chosen or (remaining >= 600 and sec_score >= 0.35 * top_sec_score):
            trimmed = trim_large_section(sec_text, rare_tokens, remaining)
            if trimmed:
                chosen[idx] = trimmed
                used += len(trimmed) + sep

    if not chosen:
        return body[:cap], True, [h[:80] for h, _ in sections[:40]]

    parts: list[str] = []
    if preamble_chunk:
        parts.append(preamble_chunk)
    for idx in sorted(chosen):
        parts.append(chosen[idx])
    omitted = [sections[i][0][:80] for i in range(len(sections)) if i not in chosen][:40]
    return "\n\n".join(parts)[:cap], True, omitted


# ---------------- Privacy & Anti-Destruction Guards ----------------
def find_new_private_ips(text: str, existing_ips: set[str]) -> set[str]:
    return _extract_private_ips(text) - existing_ips


def check_cairn_text_safety(text: str, existing_text: str = "") -> list[str]:
    """Check closed-domain team-KB deterministic privacy & secret guards."""
    issues: list[str] = []
    if _extract_local_home_paths(text) - _extract_local_home_paths(existing_text):
        issues.append("personal-path-in-team-article")
    if REDACTED in text and not (existing_text and REDACTED in existing_text):
        issues.append("credential-marker-in-team-article")
    if has_secret(text) and not (existing_text and has_secret(existing_text)):
        issues.append("secret-detected-in-team-article")
    existing_emails = set(MAIL_RE.findall(existing_text))
    if set(MAIL_RE.findall(text)) - existing_emails:
        issues.append("new-email-in-team-article")
    existing_ips = _extract_private_ips(existing_text)
    if find_new_private_ips(text, existing_ips):
        issues.append("private-ip-in-team-article(replace with <pod-ip>)")
    return issues


def has_content_shrink_regression(before_body: str, after_body: str, *, min_ratio: float = 0.65) -> bool:
    """Detect accidental wholesale deletion when updating an existing article."""
    b_len = len(before_body.strip())
    a_len = len(after_body.strip())
    return b_len >= 400 and a_len < int(b_len * min_ratio)


def validate_sanitized_markdown(before: str, proposed_after: str, sanitized: str, *, created: bool) -> list[str]:
    """Validate Stage 4 `sanitize_in_place` output against frontmatter, link, and anti-truncation guards."""
    issues = check_cairn_text_safety(sanitized, before)
    if not sanitized.strip():
        issues.append("empty-sanitized-output")
        return issues
    orig_fm, orig_body = split_frontmatter(before)
    san_fm, san_body = split_frontmatter(sanitized)
    if orig_fm and not san_fm:
        issues.append("dropped-frontmatter")
    if not created:
        orig_refs = {_norm_ref(r) for r in REFERENCE_RE.findall(orig_body)}
        san_refs = {_norm_ref(r) for r in REFERENCE_RE.findall(san_body)}
        if not orig_refs <= san_refs:
            issues.append("sanitize-dropped-original-reference")
        if len(orig_body) >= 200 and len(san_body) < 0.75 * len(orig_body):
            issues.append("sanitize-truncated-existing-article")
    else:
        if len(proposed_after) >= 200 and len(sanitized) < 0.5 * len(proposed_after):
            issues.append("sanitize-truncated-new-article")
    return issues


def apply_unified_replaces(
    target_id: str,
    original_text: str,
    edits: list[dict],
    *,
    team_privacy_check: bool | None = None,
) -> tuple[str, list[dict], list[str]]:
    """Apply unified single-op `replace(old_text, new_text)` patches with 7 deterministic guards."""
    frontmatter, body = split_frontmatter(original_text)
    existing_emails = set(MAIL_RE.findall(original_text))
    existing_priv_ips = _extract_private_ips(original_text)
    enforce_team = target_id.startswith("cairn:") if team_privacy_check is None else team_privacy_check
    applied: list[dict] = []
    rejected: list[str] = []

    for idx, ed in enumerate(edits):
        if not isinstance(ed, dict):
            rejected.append(f"edit#{idx + 1}: invalid-edit-object")
            continue
        old_text = ed.get("old_text")
        new_text = ed.get("new_text")
        if not isinstance(old_text, str) or not isinstance(new_text, str):
            rejected.append(f"edit#{idx + 1}: invalid-patch-schema")
            continue
        old_clean = old_text.strip("\r\n")
        new_clean = new_text.strip("\r\n")
        if not old_clean or not new_clean or old_clean == new_clean:
            rejected.append(f"edit#{idx + 1}: empty-or-noop")
            continue

        # Guards 6 & 7: Team privacy / IP / path / email / secret redaction
        if enforce_team:
            if _extract_local_home_paths(new_clean) - _extract_local_home_paths(old_clean):
                rejected.append(f"edit#{idx + 1}: personal-path-in-team-article")
                continue
            if REDACTED in new_clean or has_secret(new_clean):
                rejected.append(f"edit#{idx + 1}: credential-or-secret-in-team-article")
                continue
            if set(MAIL_RE.findall(new_clean)) - existing_emails:
                rejected.append(f"edit#{idx + 1}: new-email-in-team-article")
                continue
            if find_new_private_ips(new_clean, existing_priv_ips):
                rejected.append(f"edit#{idx + 1}: private-ip-in-team-article(replace with <pod-ip>)")
                continue

        # Guard 1: Unique verbatim match in article body (frontmatter protected)
        cnt = body.count(old_clean)
        if cnt == 0:
            rejected.append(f"edit#{idx + 1}: old_text-not-found")
            continue
        if cnt > 1:
            rejected.append(f"edit#{idx + 1}: old_text-ambiguous(matches={cnt})")
            continue

        # Guard 2: Self-duplication guard
        if len(old_clean) >= 20 and new_clean.count(old_clean) >= 2:
            rejected.append(f"edit#{idx + 1}: duplicated-old_text-in-new_text")
            continue

        # Guard 3: Markdown table integrity
        pos = body.find(old_clean)
        before_slice = body[:pos]
        after_slice = body[pos + len(old_clean) :]
        prev_lines = before_slice.rstrip("\r\n").splitlines()
        prev_line = prev_lines[-1] if prev_lines else ""
        has_blank_before = before_slice.endswith(("\n\n", "\r\n\r\n"))
        after_stripped = after_slice.lstrip("\r\n")
        next_line = after_stripped.splitlines()[0] if after_stripped else ""
        has_blank_after = after_slice.startswith(("\n\n", "\r\n\r\n"))

        old_lines = old_clean.splitlines()
        new_lines = new_clean.splitlines()
        old_ends_in_table = old_lines[-1].lstrip().startswith("|")
        old_starts_in_table = old_lines[0].lstrip().startswith("|")
        next_is_table_row = next_line.lstrip().startswith("|") and not has_blank_after
        prev_is_table_row = prev_line.lstrip().startswith("|") and not has_blank_before

        if old_ends_in_table and next_is_table_row and any(not ln.lstrip().startswith("|") for ln in new_lines):
            rejected.append(
                f"edit#{idx + 1}: breaks-markdown-table(anchor after the LAST row of the table, or keep all lines as table rows)"
            )
            continue
        if old_starts_in_table and prev_is_table_row and not new_lines[0].lstrip().startswith("|"):
            rejected.append(
                f"edit#{idx + 1}: breaks-markdown-table(cannot insert non-table line inside active table)"
            )
            continue

        # Guard 4: Reference / link preservation
        old_refs = {_norm_ref(r) for r in REFERENCE_RE.findall(old_clean)}
        new_refs = {_norm_ref(r) for r in REFERENCE_RE.findall(new_clean)}
        if not old_refs <= new_refs:
            rejected.append(f"edit#{idx + 1}: replacement-drops-reference")
            continue

        # Guard 5: Anti-truncation / excessive deletion
        if len(old_clean) >= 300 and len(new_clean) < 0.4 * len(old_clean):
            rejected.append(f"edit#{idx + 1}: excessive-deletion")
            continue

        body = body.replace(old_clean, new_clean, 1)
        applied.append({"section": str(ed.get("section") or ""), "op": "replace", "reason": str(ed.get("reason") or "")})

    return frontmatter + body, applied, rejected
