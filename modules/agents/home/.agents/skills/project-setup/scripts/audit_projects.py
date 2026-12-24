#!/usr/bin/env python3
"""Audit projects under a workspace root against project-setup optimality standards.

Reports how many Rust, Python, and TypeScript projects have non-optimal build,
cache-reuse, lockfile, or test-binary setup. Zero external dependencies.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib

RUSTC_VER_RE = re.compile(r"rustc\s+(\d+\.\d+)(?:\.\d+)?")
CHANNEL_VER_RE = re.compile(r"^(\d+\.\d+)(?:\.\d+)?$")
PINNED_NIGHTLY_RE = re.compile(r"^nightly-\d{4}-\d{2}-\d{2}$")
GLOBAL_ALLOCATOR_RE = re.compile(r"#\[\s*global_allocator\s*\]")
ATTR_PATH_RE = re.compile(r'#\[\s*path\s*=\s*"([^"]+)"\s*\]')
SPLIT_DEBUG_UNPACKED_RE = re.compile(r"split-debuginfo\s*=\s*unpacked\b")
SKIP_DIRS = frozenset({"target", "node_modules", "venv", "dist", "build", "__pycache__", "vendor"})
KNOWN_LANGS = ("rust", "python", "typescript")
LANG_LABELS = (("rust", "Rust"), ("python", "Python"), ("typescript", "TypeScript"))


@dataclass
class ProjectReport:
    name: str
    path: str
    issues_by_lang: dict[str, list[str]]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("ProjectReport requires a non-empty string name")
        if not isinstance(self.path, str) or not self.path.strip():
            raise ValueError("ProjectReport requires a non-empty string path")
        if not isinstance(self.issues_by_lang, dict) or not self.issues_by_lang:
            raise ValueError("ProjectReport requires at least one audited language in issues_by_lang")
        for lang, lang_issues in self.issues_by_lang.items():
            if lang not in KNOWN_LANGS:
                raise ValueError(f"Unknown language key: {lang!r}")
            if not isinstance(lang_issues, list) or not all(isinstance(item, str) for item in lang_issues):
                raise ValueError(f"issues_by_lang[{lang!r}] must be a list of strings")

    @property
    def languages(self) -> list[str]:
        return [lang for lang in KNOWN_LANGS if lang in self.issues_by_lang]

    @property
    def issues(self) -> list[str]:
        out: list[str] = []
        for lang in self.languages:
            out.extend(self.issues_by_lang[lang])
        return out

    @property
    def optimal(self) -> bool:
        return not self.issues


def detect_host_rust_minor() -> str | None:
    """Detect host `stable` Rust minor independent of caller cwd toolchain pins."""
    env = {k: v for k, v in os.environ.items() if k != "RUSTUP_TOOLCHAIN"}
    neutral_cwd = Path(os.path.sep)
    for cmd in (
        ["rustup", "run", "stable", "rustc", "--version"],
        ["rustc", "+stable", "--version"],
        ["rustc", "--version"],
    ):
        try:
            out = subprocess.check_output(
                cmd,
                cwd=neutral_cwd,
                env=env,
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        m = RUSTC_VER_RE.search(out)
        if m:
            return m.group(1)
    return None


def _is_git_worktree_checkout(project_dir: Path) -> bool:
    """True if `project_dir/.git` is a file pointing into a main repo's worktrees dir."""
    dot_git = project_dir / ".git"
    if not dot_git.is_file():
        return False
    try:
        text = dot_git.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "/worktrees/" in text or "\\worktrees\\" in text


def _safe_resolve_within(path: Path, repo_root: Path) -> Path | None:
    if path.is_symlink():
        return None
    try:
        resolved = path.resolve()
        resolved.relative_to(repo_root)
    except (OSError, ValueError, RuntimeError):
        return None
    return resolved


def _has_global_allocator(
    rs_file: Path,
    repo_root: Path,
    cache: dict[Path, bool],
    depth_cache: dict[tuple[Path, int], bool],
) -> bool:
    found, _, _ = _scan_global_allocator(rs_file, repo_root, cache, depth_cache)
    return found


def _scan_global_allocator(
    rs_file: Path,
    repo_root: Path,
    cache: dict[Path, bool],
    depth_cache: dict[tuple[Path, int], bool],
    *,
    _depth: int = 0,
    _visiting: set[Path] | None = None,
) -> tuple[bool, bool, bool]:
    """Return `(found, is_definite, hit_cycle)` memoizing definite and depth-bounded paths."""
    if _depth > 2:
        return False, False, False
    resolved = _safe_resolve_within(rs_file, repo_root)
    if resolved is None:
        return False, True, False
    if resolved in cache:
        return cache[resolved], True, False
    if (resolved, _depth) in depth_cache:
        return False, False, False
    visiting = set() if _visiting is None else _visiting
    if resolved in visiting:
        return False, False, True
    visiting.add(resolved)
    try:
        if not resolved.is_file():
            cache[resolved] = False
            return False, True, False
        try:
            text = resolved.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            cache[resolved] = False
            return False, True, False
        if GLOBAL_ALLOCATOR_RE.search(text):
            cache[resolved] = True
            return True, True, False
        definite = True
        hit_cycle = False
        for rel in ATTR_PATH_RE.findall(text):
            child_found, child_def, child_cycle = _scan_global_allocator(
                resolved.parent / rel,
                repo_root,
                cache,
                depth_cache,
                _depth=_depth + 1,
                _visiting=visiting,
            )
            if child_found:
                cache[resolved] = True
                return True, True, False
            if not child_def:
                definite = False
            if child_cycle:
                hit_cycle = True
        if definite:
            cache[resolved] = False
        elif not hit_cycle:
            depth_cache[(resolved, _depth)] = False
        return False, definite, hit_cycle
    finally:
        visiting.discard(resolved)


def _is_isolated_test_entry(entry: dict) -> bool:
    return entry.get("harness") is False or bool(entry.get("required-features"))


def _crate_extra_integration_bins(
    crate_dir: Path,
    repo_root: Path,
    alloc_cache: dict[Path, bool],
    depth_cache: dict[tuple[Path, int], bool],
    parsed_cargo: dict | None = None,
) -> int:
    """Return count of extra consolidatable integration test binaries in one crate (0 if optimal)."""
    cargo_toml = crate_dir / "Cargo.toml"
    if parsed_cargo is not None:
        data = parsed_cargo
    else:
        if cargo_toml.is_symlink():
            return 0
        try:
            data = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}

    pkg = data.get("package")
    autotests = not (isinstance(pkg, dict) and pkg.get("autotests") is False)
    tests_cfg = data.get("test") if isinstance(data.get("test"), list) else []

    candidates: list[Path] = []
    if not autotests:
        for entry in tests_cfg:
            if not isinstance(entry, dict) or _is_isolated_test_entry(entry):
                continue
            raw_path = entry.get("path")
            if isinstance(raw_path, str):
                target = crate_dir / raw_path
            elif isinstance(entry.get("name"), str) and entry["name"]:
                target = crate_dir / "tests" / f"{entry['name']}.rs"
            else:
                continue
            resolved = _safe_resolve_within(target, repo_root)
            if resolved is not None and resolved.is_file():
                candidates.append(target)
    else:
        tests_dir = crate_dir / "tests"
        if _safe_resolve_within(tests_dir, repo_root) is None or not tests_dir.is_dir():
            return 0
        try:
            with os.scandir(tests_dir) as entries:
                top_rs = [e.name for e in entries if e.is_file(follow_symlinks=False) and e.name.endswith(".rs")]
        except OSError:
            return 0
        if len(top_rs) < 2:
            return 0

        isolated: set[str] = set()
        for entry in tests_cfg:
            if not isinstance(entry, dict) or not _is_isolated_test_entry(entry):
                continue
            raw_path = entry.get("path")
            if isinstance(raw_path, str):
                p = Path(raw_path)
                if p.parent.as_posix() == "tests" and p.name.endswith(".rs"):
                    isolated.add(p.name)
            name = entry.get("name")
            if isinstance(name, str) and name:
                isolated.add(f"{name}.rs")
        candidates = [tests_dir / name for name in top_rs if name not in isolated]

    mergeable = sum(1 for target in candidates if not _has_global_allocator(target, repo_root, alloc_cache, depth_cache))
    return mergeable - 1 if mergeable >= 2 else 0


def _count_split_integration_tests(repo: Path, root_cargo_data: dict | None = None) -> tuple[int, int]:
    """Return `(crates_with_split_tests, total_extra_consolidatable_binaries)` across Cargo crates."""
    try:
        repo_root = repo.resolve()
    except (OSError, RuntimeError):
        return 0, 0
    alloc_cache: dict[Path, bool] = {}
    depth_cache: dict[tuple[Path, int], bool] = {}
    crates_split = 0
    extra_bins = 0
    for root_str, dirs, files in os.walk(repo):
        cur_dir = Path(root_str)
        if cur_dir != repo and ".git" in files and _is_git_worktree_checkout(cur_dir):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS]
        if "Cargo.toml" not in files:
            continue
        parsed = root_cargo_data if cur_dir == repo else None
        extra = _crate_extra_integration_bins(cur_dir, repo_root, alloc_cache, depth_cache, parsed_cargo=parsed)
        if extra > 0:
            crates_split += 1
            extra_bins += extra
    return crates_split, extra_bins


def _flags_have_forbidden(flags: object) -> bool:
    if isinstance(flags, str):
        joined = flags
    elif isinstance(flags, list):
        joined = " ".join(t for t in flags if isinstance(t, str))
    else:
        return False
    return "-fuse-ld=" in joined or bool(SPLIT_DEBUG_UNPACKED_RE.search(joined))


def _has_repo_cargo_override(cfg: dict) -> bool:
    build = cfg.get("build")
    if isinstance(build, dict):
        if build.get("rustc-wrapper") or build.get("build-dir") or build.get("target-dir"):
            return True
        if _flags_have_forbidden(build.get("rustflags")):
            return True
    env = cfg.get("env")
    if isinstance(env, dict):
        if any(k in env for k in ("RUSTC_WRAPPER", "CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR")):
            return True
    target = cfg.get("target")
    if isinstance(target, dict):
        for entry in target.values():
            if isinstance(entry, dict):
                if _flags_have_forbidden(entry.get("rustflags")):
                    return True
                linker = entry.get("linker")
                if isinstance(linker, str) and "-fuse-ld=" in linker:
                    return True
    profile = cfg.get("profile")
    if isinstance(profile, dict):
        for entry in profile.values():
            if isinstance(entry, dict) and entry.get("split-debuginfo") == "unpacked":
                return True
    return False


def audit_rust(project: Path, stable_minor: str | None) -> list[str]:
    issues: list[str] = []
    cargo_toml = project / "Cargo.toml"
    try:
        data = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["unreadable-cargo-toml"]

    tc_path = project / "rust-toolchain.toml"
    if not tc_path.is_file():
        issues.append("missing-toolchain")
    else:
        try:
            tc = tomllib.loads(tc_path.read_text(encoding="utf-8"))
            tc_tbl = tc.get("toolchain")
            if not isinstance(tc_tbl, dict):
                issues.append("unreadable-toolchain")
            else:
                chan = str(tc_tbl.get("channel", "")).strip()
                m = CHANNEL_VER_RE.match(chan)
                if m:
                    if stable_minor and m.group(1) != stable_minor:
                        issues.append(f"stale-toolchain({chan}!=stable-{stable_minor})")
                elif not PINNED_NIGHTLY_RE.match(chan):
                    issues.append(f"unpinned-toolchain({chan or 'empty'})")
        except (OSError, ValueError):
            issues.append("unreadable-toolchain")

    prof_dev = data.get("profile", {}).get("dev", {}) if isinstance(data.get("profile"), dict) else {}
    dev_debug = prof_dev.get("debug") if isinstance(prof_dev, dict) else None
    dep_prof = (
        prof_dev.get("package", {}).get("*", {})
        if isinstance(prof_dev, dict) and isinstance(prof_dev.get("package"), dict)
        else {}
    )
    dep_debug = dep_prof.get("debug") if isinstance(dep_prof, dict) else None
    dep_opt = dep_prof.get("opt-level") if isinstance(dep_prof, dict) else None

    if dev_debug not in ("line-tables-only", 0, False, "none") or dep_debug not in (0, False, "none"):
        issues.append("dev-debug-bloat")
    if dep_opt is not None and dep_opt != 2:
        issues.append(f"nonstandard-dep-opt({dep_opt}!=2)")

    crates_split, extra_bins = _count_split_integration_tests(project, root_cargo_data=data)
    if crates_split > 0:
        issues.append(f"split-integration-tests({crates_split} crates, +{extra_bins} bins)")

    repo_cfg = project / ".cargo" / "config.toml"
    if repo_cfg.is_file():
        try:
            cfg_data = tomllib.loads(repo_cfg.read_text(encoding="utf-8"))
            if isinstance(cfg_data, dict) and _has_repo_cargo_override(cfg_data):
                issues.append("repo-local-cargo-override")
        except (OSError, ValueError):
            issues.append("unreadable-cargo-config")

    return issues


def audit_python(project: Path) -> list[str]:
    issues: list[str] = []
    has_uv = (project / "uv.lock").is_file()
    has_pixi = (project / "pixi.lock").is_file()
    if has_uv and has_pixi:
        issues.append("dual-python-lockfiles")
    elif not has_uv and not has_pixi:
        issues.append("missing-python-lockfile")
    return issues


def audit_typescript(project: Path) -> list[str]:
    pkg_json = project / "package.json"
    try:
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["unreadable-package-json"]
    if not isinstance(data, dict):
        return ["unreadable-package-json"]
    has_deps = bool(data.get("dependencies") or data.get("devDependencies") or data.get("workspaces"))
    if not has_deps:
        return []
    lockfiles = ("bun.lock", "bun.lockb", "pnpm-lock.yaml", "package-lock.json", "yarn.lock")
    if not any((project / lf).is_file() for lf in lockfiles):
        return ["missing-js-lockfile"]
    return []


def audit_root(
    root: Path,
    *,
    lang_filter: str | None = None,
    stable_minor: str | None = None,
    skip_worktrees: bool = True,
) -> list[ProjectReport]:
    reports: list[ProjectReport] = []
    if not root.is_dir():
        return reports

    try:
        with os.scandir(root) as entries:
            sorted_entries = sorted(entries, key=lambda e: (e.name.lower(), e.name))
    except OSError:
        return reports

    for entry in sorted_entries:
        if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
            continue
        proj = Path(entry.path)
        if skip_worktrees and _is_git_worktree_checkout(proj):
            continue

        issues_by_lang: dict[str, list[str]] = {}
        if (proj / "Cargo.toml").is_file() and lang_filter in (None, "rust"):
            issues_by_lang["rust"] = audit_rust(proj, stable_minor)
        if (proj / "pyproject.toml").is_file() and lang_filter in (None, "python"):
            issues_by_lang["python"] = audit_python(proj)
        if (proj / "package.json").is_file() and lang_filter in (None, "typescript"):
            issues_by_lang["typescript"] = audit_typescript(proj)

        if issues_by_lang:
            reports.append(ProjectReport(name=entry.name, path=str(proj), issues_by_lang=issues_by_lang))

    return reports


def format_warning(reports: list[ProjectReport]) -> str:
    total = len(reports)
    non_opt = sum(1 for r in reports if not r.optimal)
    if total == 0:
        return "No projects found."
    if non_opt == 0:
        return f"All {total}/{total} projects match project-setup optimality checks."
    per_lang: list[str] = []
    for lang, label in LANG_LABELS:
        subset = [r for r in reports if lang in r.issues_by_lang]
        if subset:
            bad = sum(1 for r in subset if r.issues_by_lang.get(lang))
            per_lang.append(f"{label}: {bad}/{len(subset)}")
    breakdown = f" ({', '.join(per_lang)})" if per_lang else ""
    return f"Warning: {non_opt}/{total} projects are not set up optimally{breakdown}."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Audit Rust, Python, and TypeScript projects against project-setup optimality checks "
            "(toolchain pin, dev profile alignment, consolidated integration tests, "
            "no repo-local Cargo cache overrides, and lockfiles)."
        )
    )
    parser.add_argument("--root", type=Path, default=Path.home() / "src", help="Workspace parent directory (default: ~/src)")
    parser.add_argument("--lang", choices=KNOWN_LANGS, default=None)
    parser.add_argument("--stable-channel", default=None, help="Override host Rust stable minor (e.g. 1.100)")
    parser.add_argument("--include-worktrees", action="store_true", help="Include linked git worktrees under root")
    parser.add_argument("--summary", action="store_true", help="Print only the summary warning line")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--fail-on-warn", action="store_true", help="Exit 1 if any project is non-optimal")
    args = parser.parse_args(argv)

    if not args.root.is_dir():
        print(f"Error: root directory does not exist: {args.root}", file=sys.stderr)
        return 2
    try:
        with os.scandir(args.root):
            pass
    except OSError as exc:
        print(f"Error: cannot read root directory {args.root}: {exc}", file=sys.stderr)
        return 2

    if args.stable_channel is not None:
        stable_minor = args.stable_channel
    elif args.lang in (None, "rust"):
        stable_minor = detect_host_rust_minor()
    else:
        stable_minor = None
    reports = audit_root(
        args.root,
        lang_filter=args.lang,
        stable_minor=stable_minor,
        skip_worktrees=not args.include_worktrees,
    )
    warning = format_warning(reports)
    non_opt_reports = [r for r in reports if not r.optimal]

    if args.json:
        print(
            json.dumps(
                {
                    "root": str(args.root),
                    "stable_rust_minor": stable_minor,
                    "total_projects": len(reports),
                    "non_optimal_projects": len(non_opt_reports),
                    "warning": warning,
                    "projects": [
                        {"name": r.name, "path": r.path, "languages": r.languages, "optimal": r.optimal, "issues": r.issues}
                        for r in reports
                    ],
                },
                indent=2,
            )
        )
    else:
        print(warning)
        if not args.summary:
            for r in non_opt_reports:
                print(f"  - {r.name} [{','.join(r.languages)}]: {', '.join(r.issues)}")

    return 1 if (args.fail_on_warn and non_opt_reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
