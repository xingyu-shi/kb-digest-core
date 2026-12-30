"""Shared primitives: hardened pre-LLM secret redactor, crash-safe atomic IO + dir fsync, hashing, and timestamps."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class Deferred(Exception):
    """Input/state is not ready for processing yet. Message is a stable machine code."""


class Failed(Exception):
    """Inference or validation failed. Never embed raw secrets in error messages."""


CLIP_MARKER = "[… excerpt …]"
REDACTED = "[redacted credential]"
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def identifier(value) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise Deferred("invalid-source-id")
    return value


def time_value(value) -> float:
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                return dt.timestamp()
        except (ValueError, OverflowError):
            pass
    if type(value) in (float, int) and 0 < value < 10**14:
        return float(value / 1000 if value >= 10**11 else value)
    return 0.0


def iso_date(epoch: float | None = None) -> str:
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc).astimezone() if epoch else datetime.now().astimezone()
    return dt.strftime("%Y-%m-%d")


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync so atomic renames/creates survive sudden power loss."""
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def open_read(path: Path):
    """Open regular file without following a leaf symlink or blocking on a FIFO."""
    if path.is_symlink():
        raise Deferred("symlink-input")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Deferred("not-a-regular-file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def atomic_write_bytes(
    path: Path,
    payload: bytes,
    *,
    mode: int | None = None,
    exclusive_create: bool = False,
) -> None:
    """Crash-safe atomic write with dir fsync, orphan-temp cleanup, mode preservation, and optional O_EXCL."""
    if path.is_symlink():
        raise Deferred("symlink-output-target")
    parent = path.parent.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / path.name
    if target.is_symlink():
        raise Deferred("symlink-output-target")

    target_mode = mode
    if target_mode is None:
        try:
            st = target.lstat()
            if exclusive_create:
                raise Deferred(f"target-already-exists:{target.name}")
            target_mode = stat.S_IMODE(st.st_mode)
        except FileNotFoundError:
            target_mode = 0o644

    if exclusive_create:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        try:
            fd = os.open(target, flags, target_mode)
        except FileExistsError:
            raise Deferred(f"target-already-exists:{target.name}") from None
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name != "nt":
                os.chmod(target, target_mode)
            _fsync_dir(parent)
        except BaseException:
            try:
                target.unlink()
            except OSError:
                pass
            raise
        return

    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=parent, prefix=".digest-tmp-", delete=False) as tmp:
            tmp_name = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        if os.name != "nt":
            os.chmod(tmp_name, target_mode)
        os.replace(tmp_name, target)
        tmp_name = None
        _fsync_dir(parent)
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def atomic_write_text(
    path: Path,
    text: str,
    *,
    mode: int | None = None,
    exclusive_create: bool = False,
) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode, exclusive_create=exclusive_create)


@dataclass(frozen=True)
class Stamp:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def from_stat(cls, value: os.stat_result) -> Stamp:
        return cls(value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)

    @classmethod
    def read(cls, path: Path) -> Stamp:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise Deferred("not-a-regular-file")
        return cls.from_stat(info)

    def matches(self, path: Path) -> bool:
        try:
            return self == self.read(path)
        except (OSError, Deferred):
            return False

    @property
    def modified(self) -> float:
        return self.mtime_ns / 1_000_000_000

    @property
    def key(self) -> str:
        return f"{self.device}:{self.inode}:{self.size}:{self.mtime_ns}:{self.ctime_ns}"


# ---------------- Hardened Pre-LLM Secret Redactor ----------------
# Tier 1: High-confidence structured credentials (near-zero false positive rate)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"
)
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:ey[IJAB]|ew[op01kl])[A-Za-z0-9_-]{9,}={0,2}\.[A-Za-z0-9_-]{6,}={0,2}"
    r"(?:\.[A-Za-z0-9_-]*={0,2})?"
)
_VENDOR_TOKEN_RE = re.compile(
    r"\b(?:sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|A(?:K|S)IA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|ya29\.[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{16,})"
)
_BCRYPT_RE = re.compile(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}")
_URL_USERINFO_RE = re.compile(
    r"(\b(?:https?|postgres(?:ql)?|mysql|redis|rediss|mongodb(?:\+srv)?|amqp|mssql|sqlserver)://[^/\s:@]*:)([^/\s]{4,})(@[^/\s:@]+)"
)
_CONN_SECRET_RE = re.compile(
    r"(?i)(\b(?:AccountKey|SharedAccessKey|SharedAccessSignature|ClientSecret|Pwd)\s*=\s*)([^;\s\"']{12,})"
)
_SAS_SIG_RE = re.compile(r"(?i)([?&]sig=)([A-Za-z0-9%+/=_-]{16,})")

# Tier 2: Context-sensitive Auth headers & key=value redaction (catches prefix_secret / db_password / entra_access_token!)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\b(?:Authorization|Proxy-Authorization)[ \t]*:[ \t]*(?:Bearer|Basic|Token|ApiKey)[ \t]+)([^\s,;\"'<>`\[\]{}]{8,})"
)
_BEARER_RE = re.compile(r"(?i)(\bBearer[ \t]+)([^\s,;\"'<>`\[\]{}()]{8,})")
_COOKIE_SECRET_RE = re.compile(
    r"(?i)(\b(?:Set-Cookie|Cookie)[ \t]*:[ \t]*[A-Za-z0-9_.-]*(?:session|token|auth|sid|jwt)[A-Za-z0-9_.-]*=)([^;\s\"']{12,})"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(\b[A-Z0-9_.-]*(?:API[_-]?KEY|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|CLIENT[_-]?SECRET|SECRET[_-]?KEY"
    r"|AUTH[_-]?TOKEN|PRIVATE[_-]?KEY|PASSWORD|PASSWD|SECRET|_TOKEN)\b[\"']?[ \t]*[:=][ \t]*)"
    r"(?:\"([^\"\r\n]{1,300})\"|'([^'\r\n]{1,300})'|([^\s,;\]\}`]+))"
)

_NON_SECRET_WORDS = frozenset({
    "str", "string", "int", "integer", "float", "bool", "boolean", "bytes", "any", "object",
    "null", "none", "nil", "true", "false", "undefined", "required", "optional", "enabled",
    "disabled", "empty", "missing", "invalid", "expired", "rotated", "unknown", "redacted",
    "secret", "password", "token", "placeholder", "example", "changeme", "change_me",
})
_ENV_VAR_REF_RE = re.compile(r"^(?:\$\{?[A-Za-z_][A-Za-z0-9_:-]*\}?|<[^<>\s]+>|\{\{[^}]+\}\})$")
_CODE_EXPR_PREFIXES = (
    "os.environ", "os.getenv", "process.env", "env.", "settings.", "config.",
    "vault:", "secret://", "http://", "https://", "file://", "./", "../",
    "your_", "example_", "dummy_", "fake_", "test_", "mock_", "[redacted",
    "optional[", "union[", "list[", "dict[", "annotated[", "callable[", "sequence[", "mapping[",
)
_UNIX_PATH_RE = re.compile(r"^/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+$")
_KEBAB_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9]*(?:[-_][a-z0-9]+){1,6}$")


_STRICT_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[_.-])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|secret[_-]?key"
    r"|auth[_-]?token|private[_-]?key|password|passwd|secret)[\"']?[ \t]*[:=][ \t]*$"
)


def _looks_like_real_secret(val: str, *, quoted: bool = False, strict: bool = False, key_prefix: str = "") -> bool:
    s = val.strip()
    min_len = 6 if (strict and _STRICT_SECRET_KEY_RE.search(key_prefix)) else 8
    if len(s) < min_len:
        return False
    low = s.casefold()
    if low in _NON_SECRET_WORDS:
        return False
    if _ENV_VAR_REF_RE.fullmatch(s):
        return False
    if any(low.startswith(p) for p in _CODE_EXPR_PREFIXES):
        return False
    if _UNIX_PATH_RE.fullmatch(s):
        return False
    if not quoted and (
        re.match(r"^[A-Za-z_][A-Za-z0-9_.]*[\[(]", s)
        or (s.endswith("]") and "[" in s)
    ):
        return False
    if len(set(s)) <= 2:
        return False
    if " " in s or "\t" in s:
        return False
    if strict and _STRICT_SECRET_KEY_RE.search(key_prefix):
        # Write-gate strict mode: an explicit password/secret/api_key/token value >=6 chars
        # that isn't a known type/placeholder/env-ref/path is rejected even if lowercase/kebab passphrase.
        return True
    if _KEBAB_IDENTIFIER_RE.fullmatch(s) and len(s) <= 32:
        if not re.fullmatch(r"[0-9a-f]{16,}", s):
            return False
    if re.fullmatch(r"[A-Za-z_]{1,19}", s):
        return False
    classes = sum((
        any(c.islower() for c in s),
        any(c.isupper() for c in s),
        any(c.isdigit() for c in s),
        any(not c.isalnum() for c in s),
    ))
    return len(s) >= 16 or classes >= 2


def redact(text: str, *, replacement: str = REDACTED, strict: bool = False) -> str:
    """Defense-in-depth pre-LLM / write-gate secret redactor preserving key names while avoiding code/placeholder FPs."""
    clean = text.encode("utf-8", errors="replace").decode("utf-8").replace("\x00", "")
    clean = _PEM_RE.sub(replacement, clean)
    clean = _JWT_RE.sub(replacement, clean)
    clean = _VENDOR_TOKEN_RE.sub(replacement, clean)
    clean = _BCRYPT_RE.sub(replacement, clean)
    clean = _URL_USERINFO_RE.sub(
        lambda m: f"{m.group(1)}{replacement}{m.group(3)}" if not _ENV_VAR_REF_RE.fullmatch(m.group(2)) else m.group(0),
        clean,
    )
    clean = _SAS_SIG_RE.sub(lambda m: f"{m.group(1)}{replacement}", clean)
    clean = _CONN_SECRET_RE.sub(
        lambda m: f"{m.group(1)}{replacement}" if _looks_like_real_secret(m.group(2), quoted=True, strict=strict, key_prefix=m.group(1)) else m.group(0),
        clean,
    )
    clean = _AUTH_HEADER_RE.sub(
        lambda m: f"{m.group(1)}{replacement}" if _looks_like_real_secret(m.group(2), quoted=True, strict=strict) else m.group(0),
        clean,
    )
    clean = _BEARER_RE.sub(
        lambda m: f"{m.group(1)}{replacement}" if _looks_like_real_secret(m.group(2), quoted=True, strict=strict) else m.group(0),
        clean,
    )
    clean = _COOKIE_SECRET_RE.sub(
        lambda m: f"{m.group(1)}{replacement}" if _looks_like_real_secret(m.group(2), quoted=True, strict=strict) else m.group(0),
        clean,
    )

    def _kv_sub(m: re.Match) -> str:
        prefix = m.group(1)
        if m.group(2) is not None:
            return f'{prefix}"{replacement}"' if _looks_like_real_secret(m.group(2), quoted=True, strict=strict, key_prefix=prefix) else m.group(0)
        if m.group(3) is not None:
            return f"{prefix}'{replacement}'" if _looks_like_real_secret(m.group(3), quoted=True, strict=strict, key_prefix=prefix) else m.group(0)
        raw_val = m.group(4) or ""
        return f"{prefix}{replacement}" if _looks_like_real_secret(raw_val, quoted=False, strict=strict, key_prefix=prefix) else m.group(0)

    clean = _KV_SECRET_RE.sub(_kv_sub, clean)
    return clean


def has_secret(text: str, *, strict: bool = False) -> bool:
    """Return True iff `text` contains a secret detectable by the unified Tier-1 + Tier-2 redactor."""
    if not text:
        return False
    norm = text.encode("utf-8", errors="replace").decode("utf-8").replace("\x00", "")
    return redact(norm, strict=strict) != norm


def clip(text: str, size: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= size:
        return text
    half = max(0, (size - 24) // 2)
    return data[:half].decode("utf-8", "ignore") + f"\n{CLIP_MARKER}\n" + data[len(data) - half :].decode("utf-8", "ignore")


def utf8_head(text: str, max_bytes: int, suffix: str = "") -> str:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", "ignore") + suffix
