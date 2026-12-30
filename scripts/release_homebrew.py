#!/usr/bin/env python3
"""Release a tagged version of `kb-digest-core` to a Homebrew tap.

Pure Python >=3.11 stdlib-only. Flow:
1. Validate clean git working tree in `kb-digest-core` and git repo in `--tap-dir`.
2. Optionally run unit tests (`-B -W error`).
3. Bump version in `pyproject.toml` and `kb_digest_core/__init__.py` if needed and commit.
4. Create annotated tag `v<version>` (idempotent if it already points at HEAD).
5. Push `main` and `refs/tags/v<version>` to `origin` (unless `--no-push` / `--dry-run`).
6. Render `<tap-dir>/Formula/kb-digest.rb`, validate syntax with `ruby -c` when available,
   commit and push the tap repo (unless `--no-push` / `--dry-run`).
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPO_URL = "https://github.com/xingyu-shi/kb-digest-core.git"
DEFAULT_HOMEPAGE = "https://github.com/xingyu-shi/kb-digest-core"
DEFAULT_PYTHON_FORMULA = "python@3.14"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


def _normalize_version(raw: str) -> tuple[str, str]:
    ver = raw.strip()
    if ver.startswith("v"):
        ver = ver[1:]
    if not VERSION_RE.match(ver):
        raise ValueError(f"invalid semantic version: {raw!r}")
    return ver, f"v{ver}"


def _python_bin_name(python_formula: str) -> str:
    if "@" in python_formula:
        return f"python{python_formula.split('@', 1)[1]}"
    return "python3"


def render_formula(
    *,
    version: str,
    tag: str,
    revision: str,
    repo_url: str = DEFAULT_REPO_URL,
    homepage: str = DEFAULT_HOMEPAGE,
    python_formula: str = DEFAULT_PYTHON_FORMULA,
) -> str:
    """Render the Homebrew Formula Ruby source for `kb-digest`."""
    ver, _ = _normalize_version(version)
    if not tag:
        tag = f"v{ver}"
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError(f"expected 40-char git commit SHA, got {revision!r}")
    py_bin = _python_bin_name(python_formula)
    return (
        "class KbDigest < Formula\n"
        '  desc "Unified, model-agnostic, stdlib-only autonomous KB digest & search core"\n'
        f'  homepage "{homepage}"\n'
        '  license "MIT"\n'
        f'  url "{repo_url}",\n'
        f'      tag:      "{tag}",\n'
        f'      revision: "{revision}"\n'
        f'  head "{repo_url}", branch: "main"\n'
        "\n"
        f'  depends_on "{python_formula}"\n'
        "\n"
        "  def install\n"
        '    libexec.install "kb_digest_core", "skills"\n'
        f'    python = Formula["{python_formula}"].opt_bin/"{py_bin}"\n'
        '    (bin/"kb-digest").write <<~SH\n'
        "      #!/bin/sh\n"
        "      exec \"#{python}\" -B -c \"import sys; sys.path.insert(0, '#{opt_libexec}'); "
        'from kb_digest_core.cli import main; raise SystemExit(main())" "$@"\n'
        "    SH\n"
        '    chmod 0755, bin/"kb-digest"\n'
        "  end\n"
        "\n"
        "  def caveats\n"
        "    <<~EOS\n"
        "      First-time setup:\n"
        "        kb-digest setup\n"
        "\n"
        "      Migrating from a local checkout:\n"
        "        kb-digest install\n"
        "        kb-digest agents install <agent> --force\n"
        "    EOS\n"
        "  end\n"
        "\n"
        "  test do\n"
        '    assert_match version.to_s, shell_output("#{bin}/kb-digest --version")\n'
        '    assert_match "usage:", shell_output("#{bin}/kb-digest --help").downcase\n'
        '    assert_predicate opt_libexec/"skills/kb/SKILL.md", :exist?\n'
        '    assert_predicate opt_libexec/"skills/kb-digest/SKILL.md", :exist?\n'
        "  end\n"
        "end\n"
    )


def _run(cmd: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"command failed ({' '.join(cmd)}): {detail}")
    return proc


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["git", "-C", str(repo), *args], check=check)


def _update_version_files(repo: Path, version: str) -> list[str]:
    changed: list[str] = []
    pyproject = repo / "pyproject.toml"
    py_txt = pyproject.read_text(encoding="utf-8")
    new_py_txt, n1 = re.subn(r'(?m)^version\s*=\s*"[^"]+"$', f'version = "{version}"', py_txt, count=1)
    if n1 != 1:
        raise RuntimeError(f"could not locate version field in {pyproject}")
    if new_py_txt != py_txt:
        pyproject.write_text(new_py_txt, encoding="utf-8")
        changed.append("pyproject.toml")

    init_py = repo / "kb_digest_core" / "__init__.py"
    init_txt = init_py.read_text(encoding="utf-8")
    new_init_txt, n2 = re.subn(r'(?m)^__version__\s*=\s*"[^"]+"$', f'__version__ = "{version}"', init_txt, count=1)
    if n2 != 1:
        raise RuntimeError(f"could not locate __version__ field in {init_py}")
    if new_init_txt != init_txt:
        init_py.write_text(new_init_txt, encoding="utf-8")
        changed.append("kb_digest_core/__init__.py")
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release kb-digest-core to a Homebrew tap.")
    parser.add_argument("version", help="Release version, e.g. 0.2.0 or v0.2.0")
    parser.add_argument("--tap-dir", type=Path, default=REPO_ROOT.parent / "homebrew-tap", help="Local clone of homebrew-tap")
    parser.add_argument("--repo-url", default=DEFAULT_REPO_URL, help="Git URL of kb-digest-core for the Formula")
    parser.add_argument("--homepage", default=DEFAULT_HOMEPAGE, help="Homepage URL for the Formula")
    parser.add_argument("--python-formula", default=DEFAULT_PYTHON_FORMULA, help="Homebrew Python dependency formula")
    parser.add_argument("--skip-tests", action="store_true", help="Skip running unit tests")
    parser.add_argument("--no-push", action="store_true", help="Commit and tag locally without pushing")
    parser.add_argument("--tap-only", action="store_true", help="Only update, commit, and push the Homebrew tap Formula")
    parser.add_argument("--revision", default="", help="Explicit 40-char git commit SHA for the Formula")
    parser.add_argument("--dry-run", action="store_true", help="Render Formula and print plan without modifying repos")
    args = parser.parse_args(argv)

    version, tag = _normalize_version(args.version)
    tap_dir = args.tap_dir.expanduser().resolve()

    if not args.dry_run:
        if not args.tap_only:
            st_core = _git(REPO_ROOT, "status", "--porcelain").stdout.strip()
            if st_core:
                raise RuntimeError(f"kb-digest-core working tree is dirty:\n{st_core}")
        if not (tap_dir / ".git").exists():
            raise RuntimeError(f"tap directory is not a git repo: {tap_dir}")

    if not args.skip_tests:
        _run([sys.executable, "-B", "-W", "error", "-m", "unittest", "discover", "-s", "tests"], cwd=REPO_ROOT)

    revision = args.revision.strip() or _git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip()
    formula_path = tap_dir / "Formula" / "kb-digest.rb"
    if args.dry_run:
        formula_src = render_formula(
            version=version,
            tag=tag,
            revision=revision,
            repo_url=args.repo_url,
            homepage=args.homepage,
            python_formula=args.python_formula,
        )
        print(json.dumps({
            "dry_run": True,
            "tap_only": bool(args.tap_only),
            "version": version,
            "tag": tag,
            "revision": revision,
            "formula_path": str(formula_path),
            "pushed": False,
            "tap_pushed": False,
            "upgrade_cmd": "brew update && brew upgrade xingyu-shi/tap/kb-digest",
        }, indent=2))
        print(formula_src)
        return 0

    bumped: list[str] = []
    pushed = False
    if not args.tap_only:
        bumped = _update_version_files(REPO_ROOT, version)
        if bumped:
            _git(REPO_ROOT, "add", *bumped)
            _git(REPO_ROOT, "commit", "-m", f"Release {tag}")
            revision = _git(REPO_ROOT, "rev-parse", "HEAD").stdout.strip()

        existing_tag = _git(REPO_ROOT, "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}", check=False)
        if existing_tag.returncode == 0:
            tag_rev = existing_tag.stdout.strip()
            if tag_rev != revision:
                raise RuntimeError(f"tag {tag} already exists at {tag_rev}, expected HEAD {revision}")
        else:
            _git(REPO_ROOT, "tag", "-a", tag, "-m", f"Release {tag}")

        if not args.no_push:
            _git(REPO_ROOT, "push", "origin", "main")
            _git(REPO_ROOT, "push", "origin", f"refs/tags/{tag}")
            pushed = True

    formula_src = render_formula(
        version=version,
        tag=tag,
        revision=revision,
        repo_url=args.repo_url,
        homepage=args.homepage,
        python_formula=args.python_formula,
    )
    formula_path.parent.mkdir(parents=True, exist_ok=True)
    prev_formula = formula_path.read_text(encoding="utf-8") if formula_path.is_file() else ""
    formula_changed = prev_formula != formula_src
    if formula_changed:
        formula_path.write_text(formula_src, encoding="utf-8")

    ruby_bin = shutil.which("ruby")
    if ruby_bin:
        _run([ruby_bin, "-c", str(formula_path)])

    tap_committed = False
    tap_pushed = False
    if formula_changed:
        _git(tap_dir, "add", "Formula/kb-digest.rb")
        tap_diff = _git(tap_dir, "diff", "--cached", "--quiet", check=False)
        if tap_diff.returncode != 0:
            _git(tap_dir, "commit", "-m", f"kb-digest {version}")
            tap_committed = True
    if not args.no_push and tap_committed:
        _git(tap_dir, "push", "origin", "main")
        tap_pushed = True

    print(json.dumps({
        "version": version,
        "tag": tag,
        "revision": revision,
        "tap_only": bool(args.tap_only),
        "bumped_files": bumped,
        "formula": str(formula_path),
        "formula_changed": formula_changed,
        "tap_committed": tap_committed,
        "ruby_checked": bool(ruby_bin),
        "pushed": pushed,
        "tap_pushed": tap_pushed,
        "upgrade_cmd": "brew update && brew upgrade xingyu-shi/tap/kb-digest",
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
