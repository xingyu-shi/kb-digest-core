#!/usr/bin/env python3
"""Sync `kb_digest_core/` into a downstream vendored mirror (e.g. `<downstream>/plugins/_shared/kb_digest_core/`)
with a deterministic SHA-256 `_VENDOR_MANIFEST.json`, or verify zero drift with `--check`.

Why vendoring with SHA-256 verification?
- Keeps `kb-digest-core` as the single canonical source of truth in its canonical upstream repository.
- Downstream Enterprise CI / offline Docker builds require ZERO personal SSH keys or external network pulls.
- Downstream pytest suites verify `_VENDOR_MANIFEST.json` integrity so manual edits in the mirror are caught immediately.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

SOURCE_PKG = Path(__file__).resolve().parents[1] / "kb_digest_core"
MANIFEST_NAME = "_VENDOR_MANIFEST.json"


def _git_head(repo_dir: Path, *, allow_dirty: bool = False) -> str:
    try:
        head = subprocess.check_output(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "-C", str(repo_dir), "status", "--porcelain", "--", "kb_digest_core"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        )
        if dirty:
            if not allow_dirty:
                raise RuntimeError(
                    "Refusing to sync vendor mirror from uncommitted kb_digest_core changes; "
                    "commit kb-digest-core first (or pass --allow-dirty for local testing)."
                )
            return f"{head}-dirty"
        return head
    except RuntimeError:
        raise
    except Exception:  # noqa: BLE001
        return "uncommitted"


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _collect_py_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for fp in sorted(root.rglob("*.py")):
        if "__pycache__" in fp.parts or fp.is_symlink():
            continue
        rel = fp.relative_to(root).as_posix()
        files[rel] = fp
    return files


def sync_to_target(target_dir: Path, *, allow_dirty: bool = False) -> dict:
    src_files = _collect_py_files(SOURCE_PKG)
    if not src_files:
        raise RuntimeError(f"No source files found under {SOURCE_PKG}")

    source_commit = _git_head(SOURCE_PKG.parent, allow_dirty=allow_dirty)

    target_dir = target_dir.expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    # Remove stale .py files in target_dir no longer present in SOURCE_PKG
    existing = _collect_py_files(target_dir)
    for rel, fp in existing.items():
        if rel not in src_files:
            fp.unlink()

    hashes: dict[str, str] = {}
    for rel, src_fp in src_files.items():
        dst_fp = target_dir / rel
        dst_fp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_fp, dst_fp)
        hashes[rel] = _file_sha256(dst_fp)

    manifest = {
        "package": "kb_digest_core",
        "source_commit": source_commit,
        "file_count": len(hashes),
        "files": hashes,
    }
    (target_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def check_target(target_dir: Path, *, compare_source: bool = True) -> list[str]:
    errors: list[str] = []
    target_dir = target_dir.expanduser().resolve()
    manifest_path = target_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return [f"missing manifest: {manifest_path}"]
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    recorded = manifest.get("files") or {}
    actual = {rel: _file_sha256(fp) for rel, fp in _collect_py_files(target_dir).items()}

    if recorded != actual:
        for rel in sorted(set(recorded) | set(actual)):
            if rel not in recorded:
                errors.append(f"untracked_vendored_file:{rel}")
            elif rel not in actual:
                errors.append(f"missing_vendored_file:{rel}")
            elif recorded[rel] != actual[rel]:
                errors.append(f"modified_vendored_file:{rel}")

    if compare_source and SOURCE_PKG.is_dir():
        src_hashes = {rel: _file_sha256(fp) for rel, fp in _collect_py_files(SOURCE_PKG).items()}
        if src_hashes != actual:
            for rel in sorted(set(src_hashes) | set(actual)):
                if src_hashes.get(rel) != actual.get(rel):
                    errors.append(f"drift_from_source:{rel}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync or verify vendored `kb_digest_core` mirror")
    parser.add_argument("target", type=Path, help="Destination directory for vendored `kb_digest_core` package")
    parser.add_argument("--check", action="store_true", help="Verify manifest & source parity without modifying files")
    parser.add_argument("--manifest-only", action="store_true", help="With --check, validate only against _VENDOR_MANIFEST.json")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow syncing uncommitted local kb_digest_core changes (marks source_commit as -dirty)")
    args = parser.parse_args(argv)

    if args.check:
        errs = check_target(args.target, compare_source=not args.manifest_only)
        if errs:
            print(json.dumps({"ok": False, "errors": errs}, indent=2), file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "target": str(args.target.expanduser().resolve())}, indent=2))
        return 0

    manifest = sync_to_target(args.target, allow_dirty=args.allow_dirty)
    print(json.dumps({"synced": True, "target": str(args.target.expanduser().resolve()), **manifest}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
