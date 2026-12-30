"""Unified `KBStore` protocol and concrete local/in-memory backends.

Decouples `VaultIndex`, `search_engine`, `kb_compiler`, and `pipeline` from direct
filesystem paths so both SHA-256 local Markdown vaults and integer-revision stores
(e.g. Team Gateway `MarkdownKB`) share one optimistic-concurrency storage contract.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from .common import Deferred, atomic_write_text, digest
from .config import AccessPolicy
from .guards import split_frontmatter

RESERVED_DIRS = frozenset({"weekly", "tasks", "raw", ".work", ".obsidian", ".git", "__pycache__"})
CHANNEL_RESERVED_DIRS = frozenset({"weekly", "tasks", "raw", "contacts", "profile", "learning"})
INDEX_FILENAMES = frozenset({"index.md", "log.md", "readme.md", "capability.md"})
_KEBAB_SEG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def is_reserved_rel(rel: Path, *, include_weekly: bool = False) -> bool:
    if rel.name.casefold() in INDEX_FILENAMES:
        return True
    reserved = RESERVED_DIRS - {"weekly"} if include_weekly else RESERVED_DIRS
    return any(p.startswith(".") or p.casefold() in reserved for p in rel.parts)


def _is_symlink_free_dir(base: Path, parts: tuple[str, ...]) -> bool:
    """Return True iff `base / parts` is an existing directory with ZERO symlink ancestors and stays inside `base`."""
    cur = base
    for seg in parts:
        cur = cur / seg
        try:
            if cur.is_symlink() or not cur.is_dir():
                return False
        except OSError:
            return False
    try:
        return cur.resolve().is_relative_to(base.resolve())
    except OSError:
        return False


def _folder_of_rel(rel_path: str) -> str:
    parent = Path(rel_path).parent
    return "" if parent == Path(".") else parent.as_posix()


def _parse_dir_segments(namespace: str, requested_dir: str | None) -> tuple[str, ...] | None:
    if not requested_dir or not isinstance(requested_dir, str):
        return None
    raw = requested_dir.strip()
    if raw.startswith(f"{namespace}:"):
        raw = raw[len(namespace) + 1 :]
    raw = raw.strip("/")
    if not raw or raw == "." or "\\" in raw:
        return None
    parts = tuple(p for p in raw.split("/") if p)
    if not parts or any(
        p in (".", "..")
        or p.startswith(".")
        or p.casefold() in CHANNEL_RESERVED_DIRS
        or p.casefold() in RESERVED_DIRS
        or not _KEBAB_SEG_RE.match(p)
        for p in parts
    ):
        return None
    return parts


class KBConflictError(Exception):
    """Raised when a `KBStore` write fails optimistic concurrency, path, or RBAC validation."""

    def __init__(self, ref: str, code: str):
        self.ref = ref
        self.code = code
        super().__init__(f"{code}:{ref}")


@dataclass(frozen=True)
class KBDocument:
    ref: str
    namespace: str
    rel_path: str
    content: str
    version_token: str
    location: str = ""
    article_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.article_id:
            object.__setattr__(self, "article_id", Path(self.rel_path).stem)


@dataclass(frozen=True)
class KBWriteRequest:
    ref: str
    content: str
    created: bool = False
    expected_version: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class KBWriteResult:
    ref: str
    version_token: str
    created: bool
    location: str = ""


@runtime_checkable
class KBStore(Protocol):
    def namespaces(self) -> tuple[str, ...]: ...

    def iter_documents(
        self,
        *,
        access_policy: AccessPolicy | None = None,
        include_weekly: bool = False,
    ) -> Iterable[KBDocument]: ...

    def read_document(self, ref: str) -> KBDocument | None: ...

    def exists(self, ref: str) -> bool: ...

    def list_topic_dirs(self, *, access_policy: AccessPolicy | None = None) -> dict[str, list[str]]: ...

    def validate_target_dir(
        self,
        namespace: str,
        requested_dir: str | None,
        *,
        access_policy: AccessPolicy | None = None,
    ) -> str | None: ...

    def folder_description(self, folder_key: str) -> str: ...

    def check_write(self, req: KBWriteRequest, *, access_policy: AccessPolicy | None = None) -> str | None: ...

    def write_document(self, req: KBWriteRequest, *, access_policy: AccessPolicy | None = None) -> KBWriteResult: ...


class LocalMarkdownKBStore:
    """Filesystem Markdown KB backend using `sha256:<hex>` optimistic concurrency and atomic writes."""

    def __init__(self, roots: dict[str, Path]):
        self.roots: dict[str, Path] = {ns: p.resolve() for ns, p in roots.items()}

    def namespaces(self) -> tuple[str, ...]:
        return tuple(sorted(self.roots.keys()))

    @staticmethod
    def version_token_for_bytes(data: bytes) -> str:
        return f"sha256:{digest(data)}"

    def resolve_disk_path(self, ref: str) -> Path:
        ns, sep, rel = ref.partition(":")
        if not sep or ns not in self.roots or not rel or rel.startswith("/") or ".." in Path(rel).parts:
            raise ValueError(f"invalid-kb-ref:{ref}")
        target = (self.roots[ns] / rel).resolve()
        if not target.is_relative_to(self.roots[ns]):
            raise ValueError(f"path-escape:{ref}")
        return target

    def iter_documents(
        self,
        *,
        access_policy: AccessPolicy | None = None,
        include_weekly: bool = False,
    ) -> Iterable[KBDocument]:
        for ns, base in sorted(self.roots.items()):
            if not base.is_dir():
                continue
            for fp in sorted(base.rglob("*.md")):
                if fp.is_symlink() or not fp.is_file():
                    continue
                rel = fp.relative_to(base)
                if is_reserved_rel(rel, include_weekly=include_weekly):
                    continue
                folder = rel.parent.as_posix() if rel.parent != Path(".") else ""
                if access_policy is not None and not access_policy.allows_read(ns, folder):
                    continue
                try:
                    raw_bytes = fp.read_bytes()
                except OSError:
                    continue
                rel_posix = rel.as_posix()
                yield KBDocument(
                    ref=f"{ns}:{rel_posix}",
                    namespace=ns,
                    rel_path=rel_posix,
                    content=raw_bytes.decode("utf-8", errors="replace"),
                    version_token=self.version_token_for_bytes(raw_bytes),
                    location=str(fp),
                )

    def _has_symlink_component(self, ns: str, rel: str) -> bool:
        base = self.roots.get(ns)
        if base is None:
            return False
        cur = base
        for seg in Path(rel).parts:
            if not seg or seg in (".", ".."):
                return False
            cur = cur / seg
            try:
                if cur.is_symlink():
                    return True
            except OSError:
                return False
        return False

    def read_document(self, ref: str) -> KBDocument | None:
        ns, sep, rel = ref.partition(":")
        if sep and ns in self.roots and rel and self._has_symlink_component(ns, rel):
            return None
        disk_path = self.resolve_disk_path(ref)
        if disk_path.is_symlink() or not disk_path.is_file():
            return None
        try:
            raw_bytes = disk_path.read_bytes()
        except OSError:
            return None
        return KBDocument(
            ref=ref,
            namespace=ns,
            rel_path=rel,
            content=raw_bytes.decode("utf-8", errors="replace"),
            version_token=self.version_token_for_bytes(raw_bytes),
            location=str(disk_path),
        )

    def exists(self, ref: str) -> bool:
        return self.resolve_disk_path(ref).exists()

    def list_topic_dirs(self, *, access_policy: AccessPolicy | None = None) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for ns, base in sorted(self.roots.items()):
            dirs: set[str] = set()
            if base.is_dir():
                for fp in sorted(base.rglob("*.md")):
                    if fp.is_symlink() or not fp.is_file():
                        continue
                    rel = fp.relative_to(base)
                    if is_reserved_rel(rel, include_weekly=False):
                        continue
                    parent = rel.parent
                    if parent == Path("."):
                        continue
                    parts = parent.parts
                    if any(
                        p.startswith(".") or p.casefold() in CHANNEL_RESERVED_DIRS or p.casefold() in RESERVED_DIRS
                        for p in parts
                    ):
                        continue
                    d_str = parent.as_posix()
                    if access_policy is not None and not access_policy.allows_read(ns, d_str):
                        continue
                    if access_policy is not None and not access_policy.allows_write(ns, d_str):
                        continue
                    dirs.add(d_str)
                for child in sorted(base.iterdir()):
                    if child.is_dir() and not child.is_symlink():
                        name = child.name
                        if (
                            not name.startswith(".")
                            and name.casefold() not in CHANNEL_RESERVED_DIRS
                            and name.casefold() not in RESERVED_DIRS
                        ):
                            if access_policy is not None and not access_policy.allows_write(ns, name):
                                continue
                            has_sub = any(d.startswith(f"{name}/") for d in dirs)
                            if not has_sub:
                                dirs.add(name)
            out[ns] = sorted(dirs)
        return out

    def validate_target_dir(
        self,
        namespace: str,
        requested_dir: str | None,
        *,
        access_policy: AccessPolicy | None = None,
    ) -> str | None:
        parts = _parse_dir_segments(namespace, requested_dir)
        if not parts:
            return None
        norm = "/".join(parts)
        if access_policy is not None and not access_policy.allows_write(namespace, norm):
            return None
        base = self.roots.get(namespace)
        if base is None:
            return None
        existing_dirs = set(self.list_topic_dirs(access_policy=access_policy).get(namespace, []))
        if norm in existing_dirs and _is_symlink_free_dir(base, parts):
            return norm
        if 2 <= len(parts) <= 3 and _is_symlink_free_dir(base, parts[:-1]):
            cand = base / norm
            if not cand.exists() and not cand.is_symlink():
                return norm
        if not existing_dirs and 1 <= len(parts) <= 3:
            cur = base
            for seg in parts:
                cur = cur / seg
                try:
                    if cur.is_symlink():
                        return None
                    if cur.exists() and not cur.is_dir():
                        return None
                except OSError:
                    return None
            try:
                if cur.resolve().is_relative_to(base.resolve()):
                    return norm
            except OSError:
                return None
        return None

    def folder_description(self, folder_key: str) -> str:
        """Read optional frontmatter `description` from a folder's `index.md`/`README.md` (symlink-safe)."""
        ns, _, rel_dir = folder_key.partition(":")
        base = self.roots.get(ns)
        if base is None:
            return ""
        cur = base
        if rel_dir:
            for seg in rel_dir.split("/"):
                if not seg or seg in (".", ".."):
                    return ""
                cur = cur / seg
                try:
                    if cur.is_symlink() or not cur.is_dir():
                        return ""
                except OSError:
                    return ""
        try:
            if not cur.resolve().is_relative_to(base.resolve()):
                return ""
        except OSError:
            return ""
        for fname in ("index.md", "README.md", "readme.md"):
            fp = cur / fname
            try:
                if fp.is_symlink() or not fp.is_file():
                    continue
                head = fp.read_text(encoding="utf-8", errors="replace")[:1500]
            except OSError:
                continue
            fm, _ = split_frontmatter(head)
            if fm:
                m = re.search(r"^description\s*:\s*(.+)$", fm, re.MULTILINE)
                if m:
                    desc = " ".join(m.group(1).strip().strip("\"'").split())[:110]
                    if desc:
                        return desc
        return ""

    def check_write(self, req: KBWriteRequest, *, access_policy: AccessPolicy | None = None) -> str | None:
        ns, sep, rel = req.ref.partition(":")
        if not sep or ns not in self.roots or not rel or rel.startswith("/") or ".." in Path(rel).parts:
            return "invalid-ref"
        if self._has_symlink_component(ns, rel):
            return "symlink-target"
        try:
            disk_path = self.resolve_disk_path(req.ref)
        except ValueError as exc:
            return "path-escape" if "path-escape" in str(exc) else "invalid-ref"
        if disk_path.is_symlink():
            return "symlink-target"
        folder = _folder_of_rel(rel)
        if access_policy is not None and not access_policy.allows_write(ns, folder):
            return "permission-denied"
        if req.created:
            if disk_path.exists():
                return "target-already-exists"
            return None
        if not disk_path.is_file():
            return "target-missing"
        if req.expected_version:
            try:
                live_ver = self.version_token_for_bytes(disk_path.read_bytes())
            except OSError:
                return "read-error"
            if live_ver != req.expected_version:
                return "version-mismatch"
        return None

    def write_document(self, req: KBWriteRequest, *, access_policy: AccessPolicy | None = None) -> KBWriteResult:
        err = self.check_write(req, access_policy=access_policy)
        if err is not None:
            raise KBConflictError(req.ref, err)
        disk_path = self.resolve_disk_path(req.ref)
        try:
            atomic_write_text(disk_path, req.content, exclusive_create=req.created)
        except Deferred as exc:
            raise KBConflictError(req.ref, str(exc)) from None
        return KBWriteResult(
            ref=req.ref,
            version_token=self.version_token_for_bytes(req.content.encode("utf-8")),
            created=req.created,
            location=str(disk_path),
        )


class InMemoryKBStore:
    """Filesystem-free `KBStore` supporting both `sha256` and integer `revision` (`rev:N`) version tokens."""

    def __init__(
        self,
        namespaces: Iterable[str] = ("cairn", "personal"),
        *,
        version_mode: Literal["sha256", "revision"] = "sha256",
        folder_descriptions: dict[str, str] | None = None,
        extra_dirs: dict[str, Iterable[str]] | None = None,
    ):
        if version_mode not in ("sha256", "revision"):
            raise ValueError(f"unsupported-version-mode:{version_mode}")
        self._namespaces = tuple(sorted(set(namespaces)))
        self._version_mode = version_mode
        self._docs: dict[str, KBDocument] = {}
        self._revs: dict[str, int] = {}
        self._folder_descriptions: dict[str, str] = dict(folder_descriptions or {})
        self._extra_dirs: dict[str, set[str]] = {
            ns: {d.strip("/") for d in dirs if d and d.strip("/")}
            for ns, dirs in (extra_dirs or {}).items()
        }

    def namespaces(self) -> tuple[str, ...]:
        return self._namespaces

    def _split_and_validate_ref(self, ref: str) -> tuple[str, str]:
        ns, sep, rel = str(ref or "").partition(":")
        if not sep or ns not in self._namespaces or not rel or rel.startswith("/") or "\\" in rel or ".." in Path(rel).parts:
            raise ValueError(f"invalid-kb-ref:{ref}")
        return ns, rel

    def put(
        self,
        ref: str,
        content: str,
        *,
        metadata: dict[str, Any] | None = None,
        location: str = "",
        revision: int | None = None,
    ) -> KBDocument:
        ns, rel = self._split_and_validate_ref(ref)
        if self._version_mode == "revision":
            rev = revision if revision is not None else (self._revs.get(ref, 0) + 1)
            self._revs[ref] = rev
            token = f"rev:{rev}"
        else:
            token = f"sha256:{digest(content.encode('utf-8'))}"
        doc = KBDocument(
            ref=ref,
            namespace=ns,
            rel_path=rel,
            content=content,
            version_token=token,
            location=location or ref,
            metadata=dict(metadata or {}),
        )
        self._docs[ref] = doc
        return doc

    def iter_documents(
        self,
        *,
        access_policy: AccessPolicy | None = None,
        include_weekly: bool = False,
    ) -> Iterable[KBDocument]:
        for ref in sorted(self._docs):
            doc = self._docs[ref]
            rel = Path(doc.rel_path)
            if is_reserved_rel(rel, include_weekly=include_weekly):
                continue
            folder = _folder_of_rel(doc.rel_path)
            if access_policy is not None and not access_policy.allows_read(doc.namespace, folder):
                continue
            yield doc

    def read_document(self, ref: str) -> KBDocument | None:
        self._split_and_validate_ref(ref)
        return self._docs.get(ref)

    def exists(self, ref: str) -> bool:
        self._split_and_validate_ref(ref)
        return ref in self._docs

    def list_topic_dirs(self, *, access_policy: AccessPolicy | None = None) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for ns in self._namespaces:
            dirs: set[str] = set()
            for doc in self._docs.values():
                if doc.namespace != ns:
                    continue
                rel = Path(doc.rel_path)
                if is_reserved_rel(rel, include_weekly=False):
                    continue
                parent = rel.parent
                if parent == Path("."):
                    continue
                parts = parent.parts
                if any(
                    p.startswith(".") or p.casefold() in CHANNEL_RESERVED_DIRS or p.casefold() in RESERVED_DIRS
                    for p in parts
                ):
                    continue
                d_str = parent.as_posix()
                if access_policy is not None and not access_policy.allows_read(ns, d_str):
                    continue
                if access_policy is not None and not access_policy.allows_write(ns, d_str):
                    continue
                dirs.add(d_str)
            for d_str in self._extra_dirs.get(ns, ()):
                parts = Path(d_str).parts
                if any(
                    p.startswith(".") or p.casefold() in CHANNEL_RESERVED_DIRS or p.casefold() in RESERVED_DIRS
                    for p in parts
                ):
                    continue
                if access_policy is not None and not access_policy.allows_write(ns, d_str):
                    continue
                dirs.add(d_str)
            out[ns] = sorted(dirs)
        return out

    def validate_target_dir(
        self,
        namespace: str,
        requested_dir: str | None,
        *,
        access_policy: AccessPolicy | None = None,
    ) -> str | None:
        if namespace not in self._namespaces:
            return None
        parts = _parse_dir_segments(namespace, requested_dir)
        if not parts:
            return None
        norm = "/".join(parts)
        if access_policy is not None and not access_policy.allows_write(namespace, norm):
            return None
        existing_dirs = set(self.list_topic_dirs(access_policy=access_policy).get(namespace, []))
        if norm in existing_dirs:
            return norm
        if 2 <= len(parts) <= 3:
            parent_dir = "/".join(parts[:-1])
            if parent_dir in existing_dirs or any(d.startswith(f"{parent_dir}/") for d in existing_dirs):
                return norm
        if not existing_dirs and 1 <= len(parts) <= 3:
            return norm
        return None

    def folder_description(self, folder_key: str) -> str:
        return self._folder_descriptions.get(folder_key, "")

    def check_write(self, req: KBWriteRequest, *, access_policy: AccessPolicy | None = None) -> str | None:
        try:
            ns, rel = self._split_and_validate_ref(req.ref)
        except ValueError:
            return "invalid-ref"
        folder = _folder_of_rel(rel)
        if access_policy is not None and not access_policy.allows_write(ns, folder):
            return "permission-denied"
        existing = self._docs.get(req.ref)
        if req.created:
            return "target-already-exists" if existing is not None else None
        if existing is None:
            return "target-missing"
        if req.expected_version and existing.version_token != req.expected_version:
            return "version-mismatch"
        return None

    def write_document(self, req: KBWriteRequest, *, access_policy: AccessPolicy | None = None) -> KBWriteResult:
        err = self.check_write(req, access_policy=access_policy)
        if err is not None:
            raise KBConflictError(req.ref, err)
        doc = self.put(req.ref, req.content, metadata=req.metadata or None)
        return KBWriteResult(
            ref=doc.ref,
            version_token=doc.version_token,
            created=req.created,
            location=doc.location,
        )
