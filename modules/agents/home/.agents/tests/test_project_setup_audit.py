"""Unit tests for skills/project-setup/scripts/audit_projects.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "project-setup" / "scripts" / "audit_projects.py"


def _load():
    spec = importlib.util.spec_from_file_location("audit_projects_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["audit_projects_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


audit = _load()


class _OrderedScandir:
    def __init__(self, entries_it, order: list[str]) -> None:
        self._entries_it = entries_it
        self._order = order

    def __enter__(self):
        by_name = {e.name: e for e in self._entries_it}
        return iter([by_name[n] for n in self._order])

    def __exit__(self, *args) -> bool:
        return False


class ProjectSetupAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="proj-audit-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _make_optimal_rust(self, name: str) -> Path:
        p = self.root / name
        (p / "crates" / "core" / "tests" / "integration").mkdir(parents=True)
        (p / ".config").mkdir(parents=True)
        (p / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["crates/*"]\nresolver = "3"\n'
            '[profile.dev]\ndebug = "line-tables-only"\n'
            '[profile.dev.package."*"]\ndebug = false\nopt-level = 2\n',
            encoding="utf-8",
        )
        (p / "crates" / "core" / "Cargo.toml").write_text('[package]\nname="core"\nversion="0.1.0"\n', encoding="utf-8")
        (p / "crates" / "core" / "tests" / "integration" / "main.rs").write_text("mod a;\n", encoding="utf-8")
        (p / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.100.0"\n', encoding="utf-8")
        (p / ".config" / "nextest.toml").write_text("[profile.default]\n", encoding="utf-8")
        return p

    def test_optimal_rust_isolated_autotests_vendor_worktrees_and_comments(self) -> None:
        p = self._make_optimal_rust("good-rust")
        # Unavoidable separate binaries (global_allocator, harness=false, required-features).
        (p / "crates" / "core" / "Cargo.toml").write_text(
            '[package]\nname="core"\nversion="0.1.0"\n'
            '[[test]]\nname = "no_harness"\nharness = false\n'
            '[[test]]\nname = "feat_only"\nrequired-features = ["extra"]\n',
            encoding="utf-8",
        )
        tdir = p / "crates" / "core" / "tests"
        (tdir / "shared_alloc.rs").write_text("#[global_allocator]\nstatic A: Alloc = Alloc;\n", encoding="utf-8")
        (tdir / "mid_alloc.rs").write_text('#[path = "shared_alloc.rs"]\nmod inner;\n', encoding="utf-8")
        (tdir / "mem_a.rs").write_text('#[path = "mid_alloc.rs"]\nmod alloc;\n', encoding="utf-8")
        (tdir / "mem_b.rs").write_text("#[global_allocator]\nstatic B: Alloc = Alloc;\n", encoding="utf-8")
        (tdir / "no_harness.rs").write_text("fn main() {}\n", encoding="utf-8")
        (tdir / "feat_only.rs").write_text("#[test] fn f() {}\n", encoding="utf-8")

        # Crate with `autotests = false` and one `[[test]]` harness is optimal.
        auto_off = p / "crates" / "single_harness"
        (auto_off / "tests").mkdir(parents=True)
        (auto_off / "Cargo.toml").write_text(
            '[package]\nname="single_harness"\nversion="0.1.0"\nautotests = false\n'
            '[[test]]\nname = "all"\npath = "tests/main.rs"\n',
            encoding="utf-8",
        )
        for fn in ("main.rs", "mod_a.rs", "mod_b.rs"):
            (auto_off / "tests" / fn).write_text("", encoding="utf-8")

        # Comments in `.cargo/config.toml` never trigger repo-local-cargo-override.
        (p / ".cargo").mkdir()
        (p / ".cargo" / "config.toml").write_text(
            '# rustc-wrapper = "sccache"\n# -fuse-ld=mold\n# split-debuginfo = "unpacked"\n[alias]\nt = "test"\n',
            encoding="utf-8",
        )

        # Hidden dot-dirs, vendor/, nested linked worktrees, and symlinked tests/ are skipped.
        for ignored_sub in (p / ".pixi" / "env", p / "vendor" / "dep_crate", p / "wt" / "feat"):
            (ignored_sub / "tests").mkdir(parents=True)
            (ignored_sub / "Cargo.toml").write_text('[package]\nname="x"\n', encoding="utf-8")
            (ignored_sub / "tests" / "a.rs").write_text("", encoding="utf-8")
            (ignored_sub / "tests" / "b.rs").write_text("", encoding="utf-8")
        (p / "wt" / "feat" / ".git").write_text("gitdir: /elsewhere/.git/worktrees/feat\n", encoding="utf-8")

        outside = self.root / "outside_tests"
        outside.mkdir()
        (outside / "x.rs").write_text("#[test] fn x() {}\n", encoding="utf-8")
        (outside / "y.rs").write_text("#[test] fn y() {}\n", encoding="utf-8")
        sym_crate = p / "crates" / "sym"
        sym_crate.mkdir(parents=True)
        (sym_crate / "Cargo.toml").write_text('[package]\nname="sym"\nversion="0.1.0"\n', encoding="utf-8")
        os.symlink(outside, sym_crate / "tests")

        # Hidden dot-dirs directly under root are skipped.
        hidden_root = self.root / ".hidden-proj"
        hidden_root.mkdir()
        (hidden_root / "Cargo.toml").write_text('[package]\nname="h"\n', encoding="utf-8")

        # Pinned nightly toolchain channel and minimal workspace without nextest.toml or dep opt-level are optimal.
        nightly_rs = self._make_optimal_rust("pinned-nightly")
        (nightly_rs / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "nightly-2026-01-01"\n', encoding="utf-8")
        (nightly_rs / ".config" / "nextest.toml").unlink()
        (nightly_rs / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["crates/*"]\nresolver = "3"\n'
            '[profile.dev]\ndebug = "line-tables-only"\n'
            '[profile.dev.package."*"]\ndebug = false\n',
            encoding="utf-8",
        )

        reports = audit.audit_root(self.root, stable_minor="1.100")
        self.assertEqual(len(reports), 2)
        self.assertTrue(all(r.optimal for r in reports), [r.issues for r in reports])
        self.assertIn("All 2/2 projects match", audit.format_warning(reports))

    def test_detects_rust_python_and_ts_defects_and_warns_with_counts(self) -> None:
        # Suboptimal Rust repo with stale toolchain, debug bloat, nonstandard opt, split tests, missing nextest, cargo override.
        bad_rs = self.root / "bad-rust"
        (bad_rs / "crates" / "sim" / "tests").mkdir(parents=True)
        (bad_rs / ".cargo").mkdir()
        (bad_rs / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["crates/*"]\n'
            '[profile.dev.package."*"]\nopt-level = 3\n',
            encoding="utf-8",
        )
        (bad_rs / "crates" / "sim" / "Cargo.toml").write_text('[package]\nname="sim"\nversion="0.1.0"\n', encoding="utf-8")
        for fn in ("a.rs", "b.rs", "c.rs"):
            (bad_rs / "crates" / "sim" / "tests" / fn).write_text("#[test] fn t() {}\n", encoding="utf-8")
        (bad_rs / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.98.1"\n', encoding="utf-8")
        (bad_rs / ".cargo" / "config.toml").write_text('[build]\nrustc-wrapper = "sccache"\n', encoding="utf-8")

        # Floating unpinned Rust toolchain channel is flagged, as is an explicit multi-binary autotests=false crate and [env] Cargo override.
        float_rs = self._make_optimal_rust("float-stable")
        (float_rs / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "stable"\n', encoding="utf-8")
        explicit_split = float_rs / "crates" / "explicit_split"
        (explicit_split / "tests").mkdir(parents=True)
        (explicit_split / "Cargo.toml").write_text(
            '[package]\nname="explicit_split"\nversion="0.1.0"\nautotests = false\n'
            '[[test]]\nname = "one"\npath = "tests/one.rs"\n'
            '[[test]]\nname = "two"\npath = "tests/two.rs"\n',
            encoding="utf-8",
        )
        (explicit_split / "tests" / "one.rs").write_text("#[test] fn a() {}\n", encoding="utf-8")
        (explicit_split / "tests" / "two.rs").write_text("#[test] fn b() {}\n", encoding="utf-8")
        (float_rs / ".cargo").mkdir()
        (float_rs / ".cargo" / "config.toml").write_text('[env]\nCARGO_TARGET_DIR = "/tmp/override"\n', encoding="utf-8")

        # Optimal Rust + optimal Python hybrid repo.
        good_rs = self._make_optimal_rust("good-rust")
        (good_rs / "pyproject.toml").write_text('[project]\nname="good-py"\n', encoding="utf-8")
        (good_rs / "uv.lock").write_text("", encoding="utf-8")

        # Hybrid repo with only a Rust defect (nonstandard dep opt-level) does not inflate Python defect count.
        hybrid = self._make_optimal_rust("hybrid-rust-bad-py-good")
        (hybrid / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["crates/*"]\n[profile.dev]\ndebug = "line-tables-only"\n'
            '[profile.dev.package."*"]\ndebug = false\nopt-level = 1\n',
            encoding="utf-8",
        )
        (hybrid / "pyproject.toml").write_text('[project]\nname="hyb"\n', encoding="utf-8")
        (hybrid / "pixi.lock").write_text("", encoding="utf-8")

        # Missing toolchain Rust + dual-lockfile Python repo.
        dual_py = self.root / "dual-py-no-tc"
        dual_py.mkdir()
        (dual_py / "Cargo.toml").write_text(
            '[package]\nname="x"\nversion="0.1.0"\n'
            '[profile.dev]\ndebug = "line-tables-only"\n'
            '[profile.dev.package."*"]\ndebug = false\nopt-level = 2\n',
            encoding="utf-8",
        )
        (dual_py / "pyproject.toml").write_text('[project]\nname="dual"\n', encoding="utf-8")
        (dual_py / "uv.lock").write_text("", encoding="utf-8")
        (dual_py / "pixi.lock").write_text("", encoding="utf-8")

        # Missing Python lockfile.
        nolock_py = self.root / "nolock-py"
        nolock_py.mkdir()
        (nolock_py / "pyproject.toml").write_text('[project]\nname="nolock"\n', encoding="utf-8")

        # Optimal TS, dependency-free TS, and suboptimal TS repos.
        good_ts = self.root / "good-ts"
        good_ts.mkdir()
        (good_ts / "package.json").write_text('{"name":"ts","dependencies":{"x":"1"}}', encoding="utf-8")
        (good_ts / "bun.lock").write_text("", encoding="utf-8")

        nodeps_ts = self.root / "nodeps-ts"
        nodeps_ts.mkdir()
        (nodeps_ts / "package.json").write_text('{"name":"nodeps"}', encoding="utf-8")

        bad_ts = self.root / "bad-ts"
        bad_ts.mkdir()
        (bad_ts / "package.json").write_text('{"name":"ts","devDependencies":{"vitest":"1"}}', encoding="utf-8")

        # Linked worktree under root is skipped by default and included with skip_worktrees=False.
        wt = self.root / "linked-wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /elsewhere/.git/worktrees/linked-wt\n", encoding="utf-8")
        (wt / "Cargo.toml").write_text('[package]\nname="wt"\n', encoding="utf-8")

        reports = audit.audit_root(self.root, stable_minor="1.100")
        by_name = {r.name: r for r in reports}
        self.assertEqual(
            set(by_name),
            {"bad-rust", "float-stable", "good-rust", "hybrid-rust-bad-py-good", "dual-py-no-tc", "nolock-py", "good-ts", "nodeps-ts", "bad-ts"},
        )
        self.assertTrue(by_name["good-rust"].optimal)
        self.assertTrue(by_name["good-ts"].optimal)
        self.assertTrue(by_name["nodeps-ts"].optimal)
        self.assertEqual(
            by_name["float-stable"].issues,
            [
                "unpinned-toolchain(stable)",
                "split-integration-tests(1 crates, +1 bins)",
                "repo-local-cargo-override",
            ],
        )
        self.assertEqual(by_name["bad-ts"].issues, ["missing-js-lockfile"])
        self.assertEqual(by_name["nolock-py"].issues, ["missing-python-lockfile"])
        self.assertEqual(by_name["dual-py-no-tc"].issues_by_lang["rust"], ["missing-toolchain"])
        self.assertEqual(by_name["dual-py-no-tc"].issues_by_lang["python"], ["dual-python-lockfiles"])
        self.assertEqual(by_name["hybrid-rust-bad-py-good"].issues_by_lang["rust"], ["nonstandard-dep-opt(1!=2)"])
        self.assertEqual(by_name["hybrid-rust-bad-py-good"].issues_by_lang["python"], [])

        rs_issues = by_name["bad-rust"].issues
        self.assertIn("stale-toolchain(1.98.1!=stable-1.100)", rs_issues)
        self.assertIn("dev-debug-bloat", rs_issues)
        self.assertIn("nonstandard-dep-opt(3!=2)", rs_issues)
        self.assertIn("split-integration-tests(1 crates, +2 bins)", rs_issues)
        self.assertNotIn("missing-nextest-config", rs_issues)
        self.assertIn("repo-local-cargo-override", rs_issues)

        self.assertEqual(
            audit.format_warning(reports),
            "Warning: 6/9 projects are not set up optimally (Rust: 4/5, Python: 2/4, TypeScript: 1/3).",
        )

        with_wt = audit.audit_root(self.root, stable_minor="1.100", skip_worktrees=False)
        self.assertIn("linked-wt", {r.name for r in with_wt})

    def test_one_sided_dev_debug_bloat_and_deterministic_sort_and_permissions(self) -> None:
        # Both `[profile.dev].debug` and `[profile.dev.package."*"].debug` are required.
        dev_only = self.root / "dev-only"
        dev_only.mkdir()
        (dev_only / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.100.0"\n', encoding="utf-8")
        (dev_only / "Cargo.toml").write_text(
            '[package]\nname="x"\nversion="0.1.0"\n[profile.dev]\ndebug = "line-tables-only"\n'
            '[profile.dev.package."*"]\nopt-level = 2\n',
            encoding="utf-8",
        )
        self.assertIn("dev-debug-bloat", audit.audit_rust(dev_only, "1.100"))

        dep_only = self.root / "dep-only"
        dep_only.mkdir()
        (dep_only / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.100.0"\n', encoding="utf-8")
        (dep_only / "Cargo.toml").write_text(
            '[package]\nname="x"\nversion="0.1.0"\n'
            '[profile.dev.package."*"]\ndebug = false\nopt-level = 2\n',
            encoding="utf-8",
        )
        self.assertIn("dev-debug-bloat", audit.audit_rust(dep_only, "1.100"))

        # Case-variant sibling directories sort deterministically regardless of scandir order.
        case_root = self.root / "case-root"
        case_root.mkdir()
        for name in ("Alpha", "alpha"):
            d = case_root / name
            d.mkdir()
            (d / "package.json").write_text('{"name":"x"}', encoding="utf-8")
        orig_scandir = os.scandir
        orders = []
        for desired in (["Alpha", "alpha"], ["alpha", "Alpha"]):
            def _fake_scandir(p, _orig=orig_scandir, _order=desired):
                return _OrderedScandir(_orig(p), _order)

            with patch.object(audit.os, "scandir", side_effect=_fake_scandir):
                orders.append([r.name for r in audit.audit_root(case_root)])
        self.assertEqual(orders[0], ["Alpha", "alpha"])
        self.assertEqual(orders[0], orders[1])

        # Unreadable root exits 2 cleanly without traceback.
        locked = self.root / "locked-root"
        locked.mkdir()
        with patch.object(audit.os, "scandir", side_effect=PermissionError("denied")):
            self.assertEqual(audit.audit_root(locked), [])
            ebuf = io.StringIO()
            with contextlib.redirect_stderr(ebuf):
                rc = audit.main(["--root", str(locked), "--summary"])
            self.assertEqual(rc, 2)
            self.assertIn("cannot read", ebuf.getvalue())

    def test_handles_non_utf8_malformed_configs_and_report_invariants(self) -> None:
        # ProjectReport rejects invalid name/path identifiers and invalid language maps.
        for bad_name, bad_path in (("", "/tmp/x"), ("   ", "/tmp/x"), (None, "/tmp/x"), ("x", ""), ("x", "  "), ("x", 123)):
            with self.subTest(bad_name=bad_name, bad_path=bad_path):
                with self.assertRaises(ValueError):
                    audit.ProjectReport(name=bad_name, path=bad_path, issues_by_lang={"rust": []})  # type: ignore[arg-type]
        for bad_map in (
            {},
            {"cobol": []},
            {"rust": "missing-toolchain"},
            {"rust": ""},
            {"rust": None},
            {"rust": [123]},
        ):
            with self.subTest(bad_map=bad_map):
                with self.assertRaises(ValueError):
                    audit.ProjectReport(name="x", path="/tmp/x", issues_by_lang=bad_map)  # type: ignore[arg-type]

        # Non-UTF-8 Cargo.toml, non-table toolchain, and non-dict package.json report errors cleanly.
        bad_utf8 = self.root / "bad-utf8"
        bad_utf8.mkdir()
        (bad_utf8 / "Cargo.toml").write_bytes(b"\xff\xfeinvalid")
        self.assertEqual(audit.audit_rust(bad_utf8, "1.100"), ["unreadable-cargo-toml"])

        bad_tc = self.root / "bad-tc"
        bad_tc.mkdir()
        (bad_tc / "Cargo.toml").write_text(
            '[package]\nname="x"\nversion="0.1.0"\n[profile.dev]\ndebug="line-tables-only"\n'
            '[profile.dev.package."*"]\ndebug=false\nopt-level=2\n',
            encoding="utf-8",
        )
        (bad_tc / "rust-toolchain.toml").write_text('toolchain = "1.100.0"\n', encoding="utf-8")
        self.assertEqual(audit.audit_rust(bad_tc, "1.100"), ["unreadable-toolchain"])

        (bad_tc / "rust-toolchain.toml").write_bytes(b"\xff\xfe")
        self.assertEqual(audit.audit_rust(bad_tc, "1.100"), ["unreadable-toolchain"])

        non_dict_pkg = self.root / "non-dict-pkg"
        non_dict_pkg.mkdir()
        (non_dict_pkg / "package.json").write_text("[]", encoding="utf-8")
        self.assertEqual(audit.audit_typescript(non_dict_pkg), ["unreadable-package-json"])

    def test_cli_main_summary_json_fail_on_warn_and_missing_root(self) -> None:
        self._make_optimal_rust("ok-rust")
        bad_ts = self.root / "bad-ts"
        bad_ts.mkdir()
        (bad_ts / "package.json").write_text('{"name":"b","dependencies":{"x":"1"}}', encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = audit.main(["--root", str(self.root), "--stable-channel", "1.100", "--summary", "--fail-on-warn"])
        self.assertEqual(rc, 1)
        self.assertIn("Warning: 1/2 projects are not set up optimally", buf.getvalue())

        jbuf = io.StringIO()
        with contextlib.redirect_stdout(jbuf):
            rc_json = audit.main(["--root", str(self.root), "--stable-channel", "1.100", "--lang", "rust", "--json", "--fail-on-warn"])
        self.assertEqual(rc_json, 0)
        payload = json.loads(jbuf.getvalue())
        self.assertEqual(payload["total_projects"], 1)
        self.assertEqual(payload["non_optimal_projects"], 0)

        # Non-Rust `--lang` runs never shell out to `rustc --version`.
        with patch.object(audit, "detect_host_rust_minor", side_effect=AssertionError("rustc should not run")):
            pbuf = io.StringIO()
            with contextlib.redirect_stdout(pbuf):
                rc_ts = audit.main(["--root", str(self.root), "--lang", "typescript", "--summary"])
            self.assertEqual(rc_ts, 0)

        ebuf = io.StringIO()
        with contextlib.redirect_stderr(ebuf):
            rc_missing = audit.main(["--root", str(self.root / "does-not-exist"), "--fail-on-warn"])
        self.assertEqual(rc_missing, 2)
        self.assertIn("does not exist", ebuf.getvalue())

        # CLI `--include-worktrees` includes linked worktrees under root.
        wt = self.root / "cli-wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /elsewhere/.git/worktrees/cli-wt\n", encoding="utf-8")
        (wt / "Cargo.toml").write_text('[package]\nname="wt"\nversion="0.1.0"\n', encoding="utf-8")
        j_wt = io.StringIO()
        with contextlib.redirect_stdout(j_wt):
            rc_wt = audit.main(["--root", str(self.root), "--stable-channel", "1.100", "--include-worktrees", "--json"])
        self.assertEqual(rc_wt, 0)
        names_wt = {p["name"] for p in json.loads(j_wt.getvalue())["projects"]}
        self.assertIn("cli-wt", names_wt)

    def test_forbidden_rustflags_host_stable_detection_and_bounded_io(self) -> None:
        # Forbidden rustflags (`-fuse-ld=` and `split-debuginfo=unpacked`) flag repo-local-cargo-override.
        for label, cfg_body in (
            ("fuse-ld", '[target.x86_64-unknown-linux-gnu]\nrustflags = ["-C", "link-arg=-fuse-ld=mold"]\n'),
            ("split-debug", '[build]\nrustflags = "-C split-debuginfo=unpacked"\n'),
        ):
            proj = self._make_optimal_rust(f"flag-{label}")
            (proj / ".cargo").mkdir()
            (proj / ".cargo" / "config.toml").write_text(cfg_body, encoding="utf-8")
            self.assertIn("repo-local-cargo-override", audit.audit_rust(proj, "1.100"), label)

        # Host stable detection ignores caller cwd rust-toolchain.toml and RUSTUP_TOOLCHAIN.
        seen_calls: list[tuple[list[str], Path, bool]] = []

        def fake_check_output(cmd, *, cwd=None, env=None, **_kwargs):
            seen_calls.append((list(cmd), Path(cwd), "RUSTUP_TOOLCHAIN" in (env or {})))
            if cmd[:3] == ["rustup", "run", "stable"]:
                return "rustc 1.100.0 (fake)\n"
            raise AssertionError(f"unexpected fallback cmd: {cmd}")

        with patch.dict(os.environ, {"RUSTUP_TOOLCHAIN": "1.85.0"}), patch.object(
            audit.subprocess, "check_output", side_effect=fake_check_output
        ):
            self.assertEqual(audit.detect_host_rust_minor(), "1.100")
        self.assertEqual(seen_calls[0][0], ["rustup", "run", "stable", "rustc", "--version"])
        self.assertFalse(seen_calls[0][2])

        # Depth-limited shared helper chain is memoized per depth and does not re-read per test file.
        deep = self.root / "deep-helpers"
        common = deep / "tests" / "common"
        common.mkdir(parents=True)
        (deep / "Cargo.toml").write_text('[package]\nname="deep"\nversion="0.1.0"\n', encoding="utf-8")
        for i in range(25):
            (deep / "tests" / f"t_{i:02d}.rs").write_text('#[path = "common/mod.rs"] mod common;\n#[test] fn ok() {}\n', encoding="utf-8")
        (common / "mod.rs").write_text('#[path = "a.rs"] mod a;\n', encoding="utf-8")
        (common / "a.rs").write_text('#[path = "b.rs"] mod b;\n', encoding="utf-8")
        (common / "b.rs").write_text('#[path = "c.rs"] mod c;\n', encoding="utf-8")
        (common / "c.rs").write_text("pub fn deep() {}\n", encoding="utf-8")
        reads = 0
        orig_read_text = Path.read_text

        def counting_read_text(path_obj: Path, *args, **kwargs):
            nonlocal reads
            reads += 1
            return orig_read_text(path_obj, *args, **kwargs)

        with patch.object(Path, "read_text", counting_read_text):
            crates_split, extra_bins = audit._count_split_integration_tests(deep)
        self.assertEqual((crates_split, extra_bins), (1, 24))
        self.assertLessEqual(reads, 32)

        # Subdirectories without a `.git` file trigger zero `.git` stat probes during walk.
        many = self.root / "many-dirs"
        many.mkdir()
        (many / "Cargo.toml").write_text('[package]\nname="many"\nversion="0.1.0"\n', encoding="utf-8")
        for i in range(40):
            d = many / "src" / f"m_{i:02d}"
            d.mkdir(parents=True)
            (d / "lib.rs").write_text("", encoding="utf-8")
        git_stats = 0
        orig_is_file = Path.is_file

        def counting_is_file(path_obj: Path):
            nonlocal git_stats
            if path_obj.name == ".git":
                git_stats += 1
            return orig_is_file(path_obj)

        with patch.object(Path, "is_file", counting_is_file):
            self.assertEqual(audit._count_split_integration_tests(many), (0, 0))
        self.assertEqual(git_stats, 0)


if __name__ == "__main__":
    unittest.main()
