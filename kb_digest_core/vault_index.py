"""Zero-hardcoding dynamic Vault Intelligence: Live KB Map, 1-hop [[wikilink]] graph, field-weighted BM25F + Section Max-P search, focused table-preserving reader & RBAC."""
from __future__ import annotations

import difflib
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .config import AccessPolicy
from .guards import article_outline, extract_relevant_body, split_frontmatter, split_sections
from .kb_store import (
    CHANNEL_RESERVED_DIRS,
    INDEX_FILENAMES,
    KBStore,
    LocalMarkdownKBStore,
    RESERVED_DIRS,
    is_reserved_rel,
)

WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")
TERM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,}|[\u4e00-\u9fff]{2,}")
CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")
FM_FIELD_RE = re.compile(r"^(title|description|tags|owners|contacts|team|kind)\s*:\s*(.+)$", re.MULTILINE)

# Compact domain-agnostic bilingual stopword set to keep filler prose from drowning discriminative terms.
STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have", "has",
    "had", "not", "but", "what", "how", "why", "when", "where", "who", "does", "did", "can",
    "could", "would", "should", "will", "been", "being", "into", "onto", "only", "about",
    "after", "before", "using", "used", "use", "need", "needs", "also", "more", "most", "very",
    "some", "any", "all", "each", "other", "than", "then", "there", "here", "just", "like",
    "make", "made", "still", "such", "may", "must", "non", "via", "per",
    "没有", "已经", "可以", "需要", "问题", "这个", "那个", "以及", "或者", "还是", "通过",
    "进行", "一个", "相关", "情况", "方式", "使用", "支持", "包含", "如果", "之后", "之前",
    "怎么", "什么", "为什么", "如何", "是否", "目前", "当前", "现在", "因为", "所以", "但是",
    "不会", "不能", "不是", "只是", "并且", "同时", "其中", "作为", "对于", "关于", "所有",
    "继续", "直接", "完全", "部分", "主要", "具体", "实际", "基于", "对应", "提供", "避免",
})

MAX_SECTION_CHUNK_CHARS = 2400


def _split_camel(tok: str) -> list[str]:
    if not any(c.isupper() for c in tok[1:]) and not (any(c.isalpha() for c in tok) and any(c.isdigit() for c in tok)):
        return []
    parts = [p.casefold() for p in CAMEL_SPLIT_RE.findall(tok) if len(p) >= 2]
    return parts if len(parts) > 1 else []


def tokenize_terms(text: str, *, drop_stopwords: bool = True) -> list[str]:
    """Tokenize bilingual technical text with camelCase, snake_case, kebab-case, dotted-ID, and CJK bigram support."""
    out: list[str] = []
    for m in TERM_RE.finditer(text):
        raw = m.group(0).strip("._-")
        if not raw:
            continue
        low = raw.casefold()
        if "\u4e00" <= low[0] <= "\u9fff":
            if len(low) == 2:
                if not drop_stopwords or low not in STOPWORDS:
                    out.append(low)
            else:
                if not drop_stopwords or low not in STOPWORDS:
                    out.append(low)
                for i in range(len(low) - 1):
                    bg = low[i : i + 2]
                    if not drop_stopwords or bg not in STOPWORDS:
                        out.append(bg)
            continue

        if not drop_stopwords or low not in STOPWORDS:
            out.append(low)
        sub_seen = {low}
        # Split compound identifiers on '-', '_', '.'
        if any(sep in raw for sep in ("-", "_", ".")):
            for seg in re.split(r"[-_.]+", raw):
                seg_l = seg.casefold()
                if len(seg_l) >= 2 and seg_l not in sub_seen and (not drop_stopwords or seg_l not in STOPWORDS):
                    sub_seen.add(seg_l)
                    out.append(seg_l)
                for cp in _split_camel(seg):
                    if cp not in sub_seen and (not drop_stopwords or cp not in STOPWORDS):
                        sub_seen.add(cp)
                        out.append(cp)
        else:
            for cp in _split_camel(raw):
                if cp not in sub_seen and (not drop_stopwords or cp not in STOPWORDS):
                    sub_seen.add(cp)
                    out.append(cp)
    return out


def _extract_primary_concepts(query: str) -> list[tuple[str, str]]:
    """Extract top-level `(raw_concept, lower_concept)` pairs (preserving camelCase for sub-token matching)."""
    concepts: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in TERM_RE.finditer(query):
        raw = m.group(0).strip("._-")
        if not raw:
            continue
        low = raw.casefold()
        if "\u4e00" <= low[0] <= "\u9fff":
            if len(low) <= 4:
                if low not in STOPWORDS and low not in seen:
                    seen.add(low)
                    concepts.append((raw, low))
            else:
                for i in range(len(low) - 1):
                    bg = low[i : i + 2]
                    if bg not in STOPWORDS and bg not in seen:
                        seen.add(bg)
                        concepts.append((bg, bg))
        else:
            if low not in STOPWORDS and low not in seen:
                seen.add(low)
                concepts.append((raw, low))
    return concepts


def parse_doc_metadata(rel: str, text: str) -> tuple[str, str]:
    """Return `(compact_summary, searchable_metadata_text)` from frontmatter & title."""
    fm, body = split_frontmatter(text)
    fields: dict[str, str] = {}
    if fm:
        for m in FM_FIELD_RE.finditer(fm):
            fields[m.group(1)] = m.group(2).strip().strip("\"'")
    title = fields.get("title", "")
    if not title:
        for ln in body.splitlines():
            if ln.startswith("# "):
                title = ln[2:].strip()
                break
    pieces = [p for p in (title, fields.get("description", ""), fields.get("tags", "")) if p]
    summary = " — ".join(pieces)[:2000] if pieces else Path(rel).stem
    extra = " ".join(fields.get(k, "") for k in ("title", "description", "tags", "owners", "contacts", "team", "kind"))
    return summary, extra


def _format_size_hint(char_count: int) -> str:
    n = max(0, int(char_count))
    if n >= 1000:
        return f"[~{n / 1000.0:.1f}K chars]"
    return f"[{n} chars]"


def parse_doc_summary(rel: str, text: str) -> str:
    return parse_doc_metadata(rel, text)[0]


def _chunk_sections(body: str) -> list[tuple[str, str]]:
    """Split full article body into bounded Markdown sections for length-fair Max-P scoring."""
    raw_secs = split_sections(body)
    out: list[tuple[str, str]] = []
    for sec in raw_secs:
        heading = sec["heading"]
        text = sec["text"]
        if len(text) <= MAX_SECTION_CHUNK_CHARS:
            if text:
                out.append((heading, text))
            continue
        # Sub-chunk giant sections along line boundaries so deep details aren't length-diluted
        buf: list[str] = []
        buf_len = 0
        for ln in text.splitlines(keepends=True):
            if buf and buf_len + len(ln) > MAX_SECTION_CHUNK_CHARS:
                out.append((heading, "".join(buf)))
                buf = [heading + "\n", ln] if heading != "(intro)" else [ln]
                buf_len = sum(len(x) for x in buf)
            else:
                buf.append(ln)
                buf_len += len(ln)
        if buf:
            out.append((heading, "".join(buf)))
    return out


class VaultIndex:
    """In-memory, zero-hardcoding representation of mounted Markdown KB namespaces with BM25F + Section Max-P & AccessPolicy RBAC."""

    def __init__(
        self,
        source: dict[str, Path] | KBStore,
        *,
        access_policy: AccessPolicy | None = None,
        include_weekly: bool = False,
    ):
        if isinstance(source, dict):
            self.store: KBStore = LocalMarkdownKBStore(source)
        else:
            self.store = source
        self.roots: dict[str, Path] = dict(getattr(self.store, "roots", {}))
        self.access_policy = access_policy
        self.include_weekly = include_weekly
        self.paths: dict[str, Path] = {}
        self.texts: dict[str, str] = {}
        self.versions: dict[str, str] = {}
        self.locations: dict[str, str] = {}
        self.metadata: dict[str, dict[str, Any]] = {}
        self.summaries: dict[str, str] = {}
        self._body_chars: dict[str, int] = {}
        self.graph: dict[str, set[str]] = defaultdict(set)
        self._meta_tf: dict[str, Counter] = {}
        self._meta_len: dict[str, int] = {}
        self._head_tf: dict[str, Counter] = {}
        self._head_len: dict[str, int] = {}
        self._doc_tf: dict[str, Counter] = {}
        self._doc_len: dict[str, int] = {}
        self._sections: dict[str, list[tuple[str, Counter, int]]] = {}
        self._postings: dict[str, set[str]] = defaultdict(set)
        self._idf: dict[str, float] = {}
        self._avg_meta_len: float = 1.0
        self._avg_head_len: float = 1.0
        self._avg_sec_len: float = 1.0
        self._avg_len: float = 1.0
        self._max_idf: float = 1.0
        self.refresh()

    @property
    def namespaces(self) -> tuple[str, ...]:
        return self.store.namespaces()

    def version_of(self, ref: str) -> str:
        return self.versions.get(ref, "")

    def location_of(self, ref: str) -> str:
        return self.locations.get(ref) or (str(self.paths[ref]) if ref in self.paths else ref)

    def refresh(self) -> None:
        self.paths.clear()
        self.texts.clear()
        self.versions.clear()
        self.locations.clear()
        self.metadata.clear()
        self.summaries.clear()
        self._body_chars.clear()
        self.graph = defaultdict(set)
        self._meta_tf.clear()
        self._meta_len.clear()
        self._head_tf.clear()
        self._head_len.clear()
        self._doc_tf.clear()
        self._doc_len.clear()
        self._sections.clear()
        self._postings = defaultdict(set)

        df: Counter = Counter()
        stem_to_refs: dict[str, list[str]] = defaultdict(list)
        all_sec_lens: list[int] = []

        for doc in self.store.iter_documents(
            access_policy=self.access_policy,
            include_weekly=self.include_weekly,
        ):
            ref = doc.ref
            rel = Path(doc.rel_path)
            txt = doc.content
            loc = doc.location or doc.rel_path
            self.paths[ref] = Path(loc)
            self.locations[ref] = loc
            self.versions[ref] = doc.version_token
            self.metadata[ref] = dict(doc.metadata)
            self.texts[ref] = txt
            summary, fm_meta = parse_doc_metadata(doc.rel_path, txt)
            self.summaries[ref] = summary
            stem_to_refs[rel.stem.casefold()].append(ref)

            _, body = split_frontmatter(txt)
            self._body_chars[ref] = len(body)
            sec_chunks = _chunk_sections(body)
            meta_text = f"{doc.rel_path} {rel.stem} {fm_meta}"
            meta_tf = Counter(tokenize_terms(meta_text))
            self._meta_tf[ref] = meta_tf
            self._meta_len[ref] = max(1, sum(meta_tf.values()))

            headings_text = " ".join(h for h, _ in sec_chunks if h != "(intro)")
            head_tf = Counter(tokenize_terms(headings_text))
            self._head_tf[ref] = head_tf
            self._head_len[ref] = max(1, sum(head_tf.values()))

            doc_tf = Counter(meta_tf)
            doc_tf.update(head_tf)
            sec_entries: list[tuple[str, Counter, int]] = []
            for heading, chunk in sec_chunks:
                s_tf = Counter(tokenize_terms(chunk))
                if not s_tf:
                    continue
                s_len = max(1, sum(s_tf.values()))
                sec_entries.append((heading, s_tf, s_len))
                all_sec_lens.append(s_len)
                doc_tf.update(s_tf)

            self._sections[ref] = sec_entries
            self._doc_tf[ref] = doc_tf
            self._doc_len[ref] = max(1, sum(doc_tf.values()))
            for t in doc_tf:
                df[t] += 1
                self._postings[t].add(ref)

        n_docs = max(1, len(self.texts))
        self._avg_len = sum(self._doc_len.values()) / n_docs if self._doc_len else 1.0
        self._avg_meta_len = sum(self._meta_len.values()) / n_docs if self._meta_len else 1.0
        self._avg_head_len = sum(self._head_len.values()) / n_docs if self._head_len else 1.0
        self._avg_sec_len = (sum(all_sec_lens) / len(all_sec_lens)) if all_sec_lens else 1.0
        self._idf = {t: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5)) for t, freq in df.items()}
        self._max_idf = math.log(1.0 + (n_docs + 0.5) / 0.5)

        for ref, body in self.texts.items():
            for m in WIKILINK_RE.finditer(body):
                target_stem = Path(m.group(1).strip()).stem.casefold()
                for nbr in stem_to_refs.get(target_stem, ()):
                    if nbr != ref:
                        self.graph[ref].add(nbr)
                        self.graph[nbr].add(ref)

    def resolve_disk_path(self, ref: str) -> Path:
        resolver = getattr(self.store, "resolve_disk_path", None)
        if resolver is None:
            raise ValueError(f"non-filesystem-store:{ref}")
        return resolver(ref)

    def read_article(self, ref: str) -> str:
        return self.texts.get(ref, "")

    @staticmethod
    def _bm25_tf(tf: Counter, dl: int, avg_dl: float, idf_map: dict[str, float], q_terms: set[str], *, k1: float = 1.5, b: float = 0.55) -> float:
        score = 0.0
        norm = k1 * (1.0 - b + b * dl / max(1.0, avg_dl))
        for t in q_terms:
            f = tf.get(t, 0)
            if f <= 0:
                continue
            idf = idf_map.get(t, 0.0)
            if idf > 0.0:
                score += idf * (f * (k1 + 1.0)) / (f + norm)
        return score

    def _score_doc_detailed(
        self,
        ref: str,
        q_set: set[str],
        q_concepts: list[tuple[str, str]],
        exact_ids: set[str],
        total_vocab_idf: float,
        total_concept_idf: float,
    ) -> tuple[float, float, list[str]]:
        """Score a document via 3-Field BM25F (title/path/tags, headings, section Max-P) + Concept Coverage."""
        doc_tf = self._doc_tf.get(ref)
        if not doc_tf or not q_set:
            return 0.0, 0.0, []
        matched_terms = q_set & doc_tf.keys()
        if not matched_terms:
            return 0.0, 0.0, []

        meta_tf = self._meta_tf[ref]
        meta_sc = self._bm25_tf(meta_tf, self._meta_len[ref], self._avg_meta_len, self._idf, matched_terms, k1=1.4, b=0.45)

        head_tf = self._head_tf[ref]
        head_sc = self._bm25_tf(head_tf, self._head_len[ref], self._avg_head_len, self._idf, matched_terms, k1=1.4, b=0.45)

        sec_hits: list[tuple[float, str]] = []
        for heading, s_tf, s_len in self._sections.get(ref, ()):
            s_matched = matched_terms & s_tf.keys()
            if not s_matched:
                continue
            sc = self._bm25_tf(s_tf, s_len, self._avg_sec_len, self._idf, s_matched, k1=1.5, b=0.45)
            if sc > 0.0:
                sec_hits.append((sc, heading))

        sec_hits.sort(key=lambda x: -x[0])
        maxp = 0.0
        if sec_hits:
            maxp = sec_hits[0][0]
            if len(sec_hits) > 1:
                maxp += 0.35 * sec_hits[1][0]
            if len(sec_hits) > 2:
                maxp += 0.15 * sec_hits[2][0]

        # Exact compound/technical identifier bonus (e.g., PROJ-5091, app_policy_version, contentUpdateAt)
        exact_bonus = 0.0
        for eid in exact_ids:
            if eid in doc_tf:
                idf = self._idf.get(eid, 0.0)
                exact_bonus += idf * (1.2 if (eid in meta_tf or eid in head_tf) else 0.7)

        # Concept coverage (fraction of query concepts matched, including OOV concepts in denominator)
        matched_concept_idf = 0.0
        for raw_c, low_c in q_concepts:
            if low_c in doc_tf:
                matched_concept_idf += self._idf.get(low_c, self._max_idf)
            else:
                parts = [p for p in tokenize_terms(raw_c) if p != low_c]
                if parts:
                    part_hit = sum(1 for p in parts if p in doc_tf)
                    if part_hit:
                        matched_concept_idf += (part_hit / len(parts)) * self._idf.get(low_c, self._max_idf) * 0.85

        concept_cov = (matched_concept_idf / total_concept_idf) if total_concept_idf > 0 else 0.0
        vocab_cov = (sum(self._idf.get(t, 0.0) for t in matched_terms) / total_vocab_idf) if total_vocab_idf > 0 else 0.0

        raw_score = 2.4 * meta_sc + 1.1 * head_sc + 1.0 * maxp + exact_bonus
        final_score = raw_score * (0.55 + 0.45 * vocab_cov)

        matched_headings: list[str] = []
        seen_h: set[str] = set()
        for _, h in sec_hits[:6]:
            if h != "(intro)" and h not in seen_h:
                seen_h.add(h)
                matched_headings.append(h)
                if len(matched_headings) >= 3:
                    break
        return final_score, concept_cov, matched_headings

    def _candidate_refs(self, q_set: set[str], namespace: str | None) -> set[str]:
        cands: set[str] = set()
        for t in q_set:
            refs = self._postings.get(t)
            if refs:
                cands.update(refs)
        if namespace:
            prefix = f"{namespace}:"
            return {r for r in cands if r.startswith(prefix)}
        return cands

    def bm25_score(self, ref: str, query_terms: list[str]) -> float:
        q_set = set(query_terms)
        if not q_set:
            return 0.0
        total_vocab_idf = sum(self._idf.get(t, 0.0) for t in q_set if t in self._idf)
        exact_ids = {t for t in q_set if ("_" in t or "-" in t or "." in t or any(c.isdigit() for c in t)) and len(t) >= 4}
        q_concepts = [(t, t) for t in q_set]
        sc, _, _ = self._score_doc_detailed(ref, q_set, q_concepts, exact_ids, total_vocab_idf, max(1.0, total_vocab_idf))
        return sc

    def rank_bm25(
        self,
        query: str,
        *,
        subject_entities: list[str] | None = None,
        namespace: str | None = None,
        top_k: int = 80,
    ) -> list[str]:
        boosted = (" ".join(subject_entities or []) + " ") * 2 + query
        q_terms = tokenize_terms(boosted)
        if not q_terms:
            return []
        q_set = set(q_terms)
        q_concepts = _extract_primary_concepts(boosted)
        total_vocab_idf = sum(self._idf.get(t, 0.0) for t in q_set if t in self._idf)
        total_concept_idf = sum(self._idf.get(low_c, self._max_idf) for _, low_c in q_concepts) or 1.0
        exact_ids = {t for t in q_set if ("_" in t or "-" in t or "." in t or any(c.isdigit() for c in t)) and len(t) >= 4}

        scored = []
        for ref in self._candidate_refs(q_set, namespace):
            sc, _, _ = self._score_doc_detailed(ref, q_set, q_concepts, exact_ids, total_vocab_idf, total_concept_idf)
            if sc > 0:
                scored.append((sc, ref))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [ref for _, ref in scored[:top_k]]

    def search(
        self,
        query: str,
        *,
        namespace: str | None = None,
        top_k: int = 8,
        include_related: bool = True,
        related_limit: int = 5,
        include_snippet: bool = True,
        snippet_budget: int = 700,
    ) -> dict[str, Any]:
        """Structured hybrid lexical (3-Field BM25F + Section Max-P) + 1-hop [[wikilink]] search with confidence calibration."""
        scope = namespace if namespace else "all"
        q_terms = tokenize_terms(query)
        q_concepts = _extract_primary_concepts(query)
        if not q_terms:
            return {
                "query": query,
                "scope": scope,
                "confidence": "none",
                "top_coverage": 0.0,
                "hits": [],
                "related": [],
            }

        q_set = set(q_terms)
        total_vocab_idf = sum(self._idf.get(t, 0.0) for t in q_set if t in self._idf)
        total_concept_idf = sum(self._idf.get(low_c, self._max_idf) for _, low_c in q_concepts) or 1.0
        exact_ids = {t for t in q_set if ("_" in t or "-" in t or "." in t or any(c.isdigit() for c in t)) and len(t) >= 4}

        scored: list[tuple[float, float, list[str], str]] = []
        for ref in self._candidate_refs(q_set, namespace):
            sc, cov, headings = self._score_doc_detailed(ref, q_set, q_concepts, exact_ids, total_vocab_idf, total_concept_idf)
            if sc > 0.0:
                scored.append((sc, cov, headings, ref))
        scored.sort(key=lambda x: (-x[0], x[3]))

        if not scored:
            return {
                "query": query,
                "scope": scope,
                "confidence": "none",
                "top_coverage": 0.0,
                "hits": [],
                "related": [],
            }

        top_sc, top_cov, _, top_ref = scored[0]
        top_tf = self._doc_tf[top_ref]
        top_concepts_hit = sum(
            1 for raw_c, low_c in q_concepts
            if low_c in top_tf or any(p in top_tf for p in tokenize_terms(raw_c))
        )
        n_concepts = max(1, len(q_concepts))

        # Calibrated confidence distinguishing genuine KB hits from out-of-KB incidental single-word noise
        if (top_cov < 0.24 and top_sc < 14.0) or (n_concepts >= 3 and top_concepts_hit <= 1 and top_cov < 0.35):
            confidence = "none"
        elif top_cov < 0.36 or (top_sc < 8.0 and top_cov < 0.55):
            confidence = "low"
        elif top_cov < 0.52 or top_sc < 12.0:
            confidence = "medium"
        else:
            confidence = "high"

        hits: list[dict[str, Any]] = []
        hit_refs: set[str] = set()
        for sc, cov, headings, ref in scored[:top_k]:
            hit_refs.add(ref)
            ns, _, _ = ref.partition(":")
            item: dict[str, Any] = {
                "ref": ref,
                "path": self.location_of(ref),
                "namespace": ns,
                "score": round(sc, 3),
                "coverage": round(cov, 3),
                "summary": self.summaries.get(ref, ""),
                "matched_sections": headings,
                "outline": self.article_outline(ref),
                "bytes": len(self.texts[ref].encode("utf-8")),
            }
            if include_snippet:
                item["snippet"] = self.top_sections_view(ref, query, budget_bytes=snippet_budget)
            hits.append(item)

        related: list[dict[str, Any]] = []
        if include_related and hits and confidence != "none":
            score_by_ref = {ref: sc for sc, _, _, ref in scored}
            nbr_via: dict[str, list[str]] = defaultdict(list)
            nbr_rank: dict[str, float] = {}
            for seed in hits[:3]:
                s_ref = seed["ref"]
                s_sc = float(seed["score"])
                for nbr in self.graph.get(s_ref, ()):
                    if nbr in hit_refs:
                        continue
                    if namespace and not nbr.startswith(f"{namespace}:"):
                        continue
                    if nbr not in self.texts:
                        continue
                    nbr_via[nbr].append(s_ref)
                    combined = 0.45 * s_sc + score_by_ref.get(nbr, 0.0)
                    if combined > nbr_rank.get(nbr, -1.0):
                        nbr_rank[nbr] = combined
            for nbr, rsc in sorted(nbr_rank.items(), key=lambda x: (-x[1], x[0]))[:related_limit]:
                ns, _, _ = nbr.partition(":")
                related.append({
                    "ref": nbr,
                    "path": self.location_of(nbr),
                    "namespace": ns,
                    "via": nbr_via[nbr],
                    "score": round(rsc, 3),
                    "summary": self.summaries.get(nbr, ""),
                    "bytes": len(self.texts[nbr].encode("utf-8")),
                })

        return {
            "query": query,
            "scope": scope,
            "confidence": confidence,
            "top_coverage": round(top_cov, 3),
            "hits": hits,
            "related": related,
        }

    def read_focused(
        self,
        ref: str,
        *,
        focus: str = "",
        budget_bytes: int = 4000,
        full: bool = False,
    ) -> dict[str, Any]:
        """Read an article either in full or sliced to the highest-relevance sections with Markdown table headers preserved."""
        if ref not in self.texts:
            raise ValueError(f"article-not-found:{ref}")
        raw = self.texts[ref]
        fm, body = split_frontmatter(raw)
        total_bytes = len(raw.encode("utf-8"))
        ns, _, _ = ref.partition(":")
        if full or not focus.strip() or len(body) <= budget_bytes:
            content = raw if full else body
            truncated = False
            omitted: list[str] = []
        else:
            content, truncated, omitted = extract_relevant_body(body, focus, cap=budget_bytes)
        related = sorted(nbr for nbr in self.graph.get(ref, ()) if nbr in self.texts)[:10]
        return {
            "ref": ref,
            "path": self.location_of(ref),
            "namespace": ns,
            "summary": self.summaries.get(ref, ""),
            "bytes": total_bytes,
            "returned_bytes": len(content.encode("utf-8")),
            "truncated": truncated,
            "frontmatter": fm,
            "body": content,
            "omitted_sections": omitted,
            "related_links": related,
        }

    def score_text_overlap(self, text: str, query_terms: list[str]) -> float:
        if not text or not query_terms:
            return 0.0
        toks = set(tokenize_terms(text))
        return sum(self._idf.get(t, 1.0) for t in set(query_terms) if t in toks)

    def build_live_kb_map(self) -> str:
        by_dir: dict[str, list[str]] = defaultdict(list)
        pers_lines: list[str] = []
        for ref in sorted(self.texts):
            ns, rel = ref.split(":", 1)
            if ns == "personal":
                pers_lines.append(f"  - {ref} | {self.summaries.get(ref, '')[:80]}")
            else:
                fld = str(Path(rel).parent)
                by_dir[fld].append(Path(rel).stem)
        cairn_lines = [
            f"  - cairn:{fld}/ ({len(stems)} docs): " + ", ".join(stems[:12]) + ("..." if len(stems) > 12 else "")
            for fld, stems in sorted(by_dir.items())
        ]
        return (
            "=== LIVE KB MAP (Auto-generated from current vault) ===\n"
            "TEAM KB (`cairn:`) — shared engineering knowledge (product projects, patterns, tooling, ops, db-schema, api, architecture):\n"
            + ("\n".join(cairn_lines) if cairn_lines else "  (empty)")
            + "\n\nPERSONAL KB (`personal:`) — private projects, handoffs, security assessments, learning, profile:\n"
            + ("\n".join(pers_lines) if pers_lines else "  (empty)")
            + "\n=== END LIVE KB MAP ==="
        )

    def list_topic_dirs(self) -> dict[str, list[str]]:
        """Dynamically enumerate existing non-reserved KB topic directories per namespace (delegating to `KBStore`)."""
        return self.store.list_topic_dirs(access_policy=self.access_policy)

    def validate_target_dir(self, namespace: str, requested_dir: str | None) -> str | None:
        """Validate canonical target directory via `KBStore` (respecting AccessPolicy)."""
        return self.store.validate_target_dir(namespace, requested_dir, access_policy=self.access_policy)

    def format_directory_catalog(self) -> dict[str, list[str]]:
        return self.list_topic_dirs()

    def build_personal_index(self) -> str:
        return "\n".join(
            f"- {ref} | {self.summaries.get(ref, '')[:95]}"
            for ref in sorted(self.texts)
            if ref.startswith("personal:")
        )

    def format_catalog_entry(
        self,
        ref: str,
        max_desc: int = 120,
        *,
        include_outline_if_short: bool = False,
        include_size_hint: bool = False,
        mark_truncation: bool = False,
    ) -> str:
        summary = self.summaries.get(ref, "")
        if mark_truncation and len(summary) > max_desc:
            desc_part = f"{summary[:max_desc]}…(+{len(summary) - max_desc} chars)"
        else:
            desc_part = summary[:max_desc]
        entry = f"{ref} | {desc_part}"
        if include_outline_if_short and len(summary) < 45:
            ol = " ".join(self.article_outline(ref).split())[:100]
            if ol:
                entry += f" [outline: {ol}]"
        if include_size_hint:
            body_len = self._body_chars.get(ref, len(self.texts.get(ref, "")))
            entry += f" {_format_size_hint(body_len)}"
        return entry

    def _folder_index_description(self, folder_key: str) -> str:
        """Return optional folder summary description via `KBStore`."""
        return self.store.folder_description(folder_key)

    @staticmethod
    def _sample_stems_evenly(stems: list[str], limit: int = 6) -> list[str]:
        if len(stems) <= limit:
            return stems
        if limit <= 1:
            return [stems[0]]
        idxs = sorted({round(i * (len(stems) - 1) / (limit - 1)) for i in range(limit)})
        return [stems[i] for i in idxs]

    def resolve_folder_keys(self, requested: str, groups: dict[str, list[str]]) -> list[str]:
        """Resolve an exact leaf folder key, trailing-slash key, mixed/parent prefix, or namespace-omitted prefix."""
        req = str(requested or "").strip()
        if not req:
            return []
        if req.endswith(":"):
            return sorted(k for k in groups if k.startswith(req))
        req = req.rstrip("/")
        if ":" in req:
            prefix = req + "/"
            return sorted(k for k in groups if k == req or k.startswith(prefix))
        # Namespace omitted: match folder part exactly or as prefix
        matched: list[str] = []
        prefix = req + "/"
        for k in groups:
            _, _, fld = k.partition(":")
            if fld == req or fld.startswith(prefix):
                matched.append(k)
        return sorted(matched)

    def list_articles(
        self,
        folder_key: str,
        *,
        offset: int = 0,
        limit: int = 30,
        groups: dict[str, list[str]] | None = None,
    ) -> tuple[list[str], int]:
        """Return a paginated slice `(refs_slice, total_count)` for an exact leaf folder key."""
        eff_groups = groups if groups is not None else self.folder_groups(None)
        refs = eff_groups.get(folder_key, ())
        total = len(refs)
        start = max(0, int(offset))
        lim = max(0, int(limit))
        return list(refs[start : start + lim]), total

    def format_folder_summary(
        self,
        folder_key: str,
        refs: list[str],
        *,
        indent: str = "",
        count_label: str | None = None,
        display_key: str | None = None,
    ) -> str:
        """Format a compact summary line (count, top tags, optional index desc, evenly sampled stems) for a folder."""
        tag_counts: Counter = Counter()
        stems: list[str] = []
        for ref in refs:
            _, _, rel = ref.partition(":")
            stems.append(Path(rel).stem)
            fm, _ = split_frontmatter(self.texts.get(ref, ""))
            if fm:
                m = re.search(r"^tags\s*:\s*\[([^\]]*)\]", fm, re.MULTILINE)
                if m:
                    for raw_t in m.group(1).split(","):
                        t = raw_t.strip().strip("\"'")
                        if t and len(t) <= 32:
                            tag_counts[t] += 1
                else:
                    in_tags = False
                    for ln in fm.splitlines():
                        if re.match(r"^tags\s*:\s*$", ln):
                            in_tags = True
                            continue
                        if in_tags:
                            m_item = re.match(r"^\s*-\s+(.+?)\s*$", ln)
                            if m_item:
                                t = m_item.group(1).strip().strip("\"'")
                                if t and len(t) <= 32:
                                    tag_counts[t] += 1
                            elif ln.strip():
                                break
        top_tags = ", ".join(t for t, _ in tag_counts.most_common(6))
        tag_part = f" [tags: {top_tags}]" if top_tags else ""
        sampled = self._sample_stems_evenly(stems, limit=6)
        sample_part = ", ".join(sampled) + (" ..." if len(stems) > len(sampled) else "")
        desc = self._folder_index_description(folder_key)
        desc_part = f"{desc}; " if desc else ""
        key_out = display_key if display_key is not None else folder_key
        cnt = count_label if count_label is not None else f"{len(refs)} docs"
        return f"{indent}- {key_out} ({cnt}){tag_part} — {desc_part}samples: {sample_part}"

    def suggest_closest_folders(
        self,
        requested: str,
        groups: dict[str, list[str]],
        *,
        limit: int = 3,
    ) -> list[str]:
        """Suggest up to `limit` closest visible folder keys/parent prefixes strictly from `groups` (RBAC-safe)."""
        req = str(requested or "").strip()
        if not req or not groups or limit <= 0:
            return []
        cand_set: set[str] = set(groups.keys())
        for fk in groups:
            ns, _, rel = fk.partition(":")
            if not rel:
                continue
            parts = [p for p in rel.split("/") if p]
            for i in range(1, len(parts)):
                cand_set.add(f"{ns}:{'/'.join(parts[:i])}/")
        candidates = sorted(cand_set)
        # Case-insensitive fuzzy lookup mapping lowercase back to canonical key(s)
        low_to_orig: dict[str, list[str]] = defaultdict(list)
        for c in candidates:
            low_to_orig[c.casefold()].append(c)
        picked: list[str] = []
        seen: set[str] = set()
        for m_low in difflib.get_close_matches(req.casefold(), sorted(low_to_orig), n=limit * 2, cutoff=0.45):
            for orig in low_to_orig[m_low]:
                if orig not in seen:
                    seen.add(orig)
                    picked.append(orig)
                    if len(picked) >= limit:
                        return picked

        # Segment/substring overlap fallback for partial or typoed multi-segment paths
        _, has_colon, req_rel = req.partition(":")
        rel_part = req_rel if has_colon else req
        req_segs = {s.casefold() for s in re.split(r"[/_\s-]+", rel_part) if len(s) >= 2}
        if req_segs:
            scored: list[tuple[int, float, str]] = []
            req_low = req.casefold()
            for c in candidates:
                if c in seen:
                    continue
                c_low = c.casefold()
                c_rel = c_low.partition(":")[2]
                c_segs = {s for s in re.split(r"[/_\s-]+", c_rel) if len(s) >= 2}
                overlap = len(req_segs & c_segs)
                sub_hit = sum(1 for s in req_segs if s in c_rel)
                score = overlap * 2 + sub_hit
                if score > 0:
                    ratio = difflib.SequenceMatcher(None, req_low, c_low).ratio()
                    scored.append((score, ratio, c))
            scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
            for _, _, c in scored:
                seen.add(c)
                picked.append(c)
                if len(picked) >= limit:
                    break
        return picked

    def search_in_folder(
        self,
        query: str,
        *,
        folder_prefix: str = "",
        namespace: str | None = None,
        top_k: int = 8,
        snippet_budget: int = 320,
    ) -> list[dict[str, Any]]:
        """Fast local BM25F + section Max-P search optionally scoped to a folder prefix (`ns:dir` or `dir`)."""
        q_terms = tokenize_terms(query)
        q_concepts = _extract_primary_concepts(query)
        if not q_terms:
            return []
        q_set = set(q_terms)
        total_vocab_idf = sum(self._idf.get(t, 0.0) for t in q_set if t in self._idf)
        total_concept_idf = sum(self._idf.get(low_c, self._max_idf) for _, low_c in q_concepts) or 1.0
        exact_ids = {t for t in q_set if ("_" in t or "-" in t or "." in t or any(c.isdigit() for c in t)) and len(t) >= 4}

        cands = self._candidate_refs(q_set, namespace)
        if folder_prefix and folder_prefix.strip():
            groups = self.folder_groups(namespace)
            matched_keys = self.resolve_folder_keys(folder_prefix, groups)
            if not matched_keys:
                return []
            allowed: set[str] = set()
            for fk in matched_keys:
                allowed.update(groups.get(fk, ()))
            cands &= allowed

        scored: list[tuple[float, float, list[str], str]] = []
        for ref in cands:
            sc, cov, headings = self._score_doc_detailed(ref, q_set, q_concepts, exact_ids, total_vocab_idf, total_concept_idf)
            if sc > 0.0:
                scored.append((sc, cov, headings, ref))
        scored.sort(key=lambda x: (-x[0], x[3]))

        out: list[dict[str, Any]] = []
        for sc, cov, headings, ref in scored[: max(1, top_k)]:
            out.append({
                "ref": ref,
                "score": round(sc, 3),
                "coverage": round(cov, 3),
                "summary": self.summaries.get(ref, ""),
                "matched_sections": headings,
                "snippet": self.top_sections_view(ref, query, budget_bytes=snippet_budget),
            })
        return out

    def folder_groups(self, namespace: str | None = None) -> dict[str, list[str]]:
        """Group indexed refs by `ns:folder` (respecting `namespace` and RBAC applied at refresh time)."""
        groups: dict[str, list[str]] = defaultdict(list)
        prefix = f"{namespace}:" if namespace else ""
        for ref in sorted(self.texts):
            if prefix and not ref.startswith(prefix):
                continue
            ns, _, rel = ref.partition(":")
            parent = Path(rel).parent
            folder = "" if parent == Path(".") else parent.as_posix()
            key = f"{ns}:{folder}" if folder else f"{ns}:"
            groups[key].append(ref)
        return dict(sorted(groups.items()))

    def compact_catalog_stats(self, namespace: str | None = None) -> tuple[int, int]:
        """Return `(doc_count, total_compact_chars)` for all scoped indexed docs."""
        prefix = f"{namespace}:" if namespace else ""
        count = 0
        total_chars = 0
        for ref in self.texts:
            if prefix and not ref.startswith(prefix):
                continue
            count += 1
            total_chars += len(self.format_catalog_entry(ref)) + 1
        return count, total_chars

    def build_folder_directory_index(self, namespace: str | None = None) -> tuple[str, dict[str, list[str]]]:
        """Format a compact hierarchical directory tree with evenly-spaced stems, top tags, and optional folder index descriptions."""
        groups = self.folder_groups(namespace)

        # Group hierarchically by namespace -> 2-segment parent prefix (when 2+ sibling subfolders share it)
        by_ns: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
        for fk, refs in groups.items():
            ns, _, _ = fk.partition(":")
            by_ns[ns].append((fk, refs))

        lines: list[str] = []
        for ns, items in sorted(by_ns.items()):
            ns_docs = sum(len(refs) for _, refs in items)
            if len(by_ns) > 1:
                lines.append(f"[{ns}:] ({ns_docs} docs across {len(items)} folders)")
            by_parent: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
            for fk, refs in items:
                _, _, rel = fk.partition(":")
                parts = [p for p in rel.split("/") if p]
                parent_key = f"{ns}:{'/'.join(parts[:2])}" if len(parts) >= 3 else ""
                by_parent[parent_key].append((fk, refs))

            emitted_parents: set[str] = set()
            for fk, refs in items:
                _, _, rel = fk.partition(":")
                parts = [p for p in rel.split("/") if p]
                parent_key = f"{ns}:{'/'.join(parts[:2])}" if len(parts) >= 3 else ""
                if parent_key and len(by_parent[parent_key]) >= 2:
                    if parent_key in emitted_parents:
                        continue
                    emitted_parents.add(parent_key)
                    children = by_parent[parent_key]
                    p_docs = sum(len(r) for _, r in children)
                    lines.append(f"- {parent_key}/ ({p_docs} docs, {len(children)} subfolders — pass prefix to expand all):")
                    for c_fk, c_refs in children:
                        lines.append(self.format_folder_summary(c_fk, c_refs, indent="  "))
                else:
                    lines.append(self.format_folder_summary(fk, refs, indent=""))
        return "\n".join(lines), groups

    def top_sections_view(self, ref: str, query: str, *, budget_bytes: int = 2400) -> str:
        """Select highest-scoring sections using table-header-preserving Markdown slicing."""
        full = self.read_article(ref)
        if not full:
            return ""
        _, body = split_frontmatter(full)
        extracted, _, _ = extract_relevant_body(body, query, cap=budget_bytes)
        return extracted

    def article_outline(self, ref: str) -> str:
        return article_outline(self.read_article(ref))
