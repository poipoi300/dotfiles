"""Unit tests for modules/rust-cache/home/.local/bin/rust-cache-gc."""

from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "home" / ".local" / "bin" / "rust-cache-gc"


def _load_gc():
    loader = importlib.machinery.SourceFileLoader("rust_cache_gc", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("rust_cache_gc", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["rust_cache_gc"] = mod
    loader.exec_module(mod)
    return mod


gc = _load_gc()


def _write_sized(path: Path, size_bytes: int, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.write(b"x" * size_bytes)
    os.utime(path, (mtime, mtime))


def _touch_tree(path: Path, mtime: float) -> None:
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            os.utime(Path(root, f), (mtime, mtime))
        os.utime(root, (mtime, mtime))


def _make_cargo_root(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "CACHEDIR.TAG").write_bytes(gc.CACHEDIR_SIG + b"\n")


class RustCacheGcTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rust-cache-gc-test-")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.cargo_home = self.home / ".cargo"
        self.empty_proc = self.home / "fake-proc"
        self.empty_proc.mkdir()
        self.now = time.time()

    def _make_v2_unit(self, profile: Path, pkg: str, unit_hash: str, filename: str, size: int, age_sec: float) -> Path:
        unit = profile / "build" / pkg / unit_hash
        mtime = self.now - age_sec
        _write_sized(unit / "out" / filename, size, mtime)
        _write_sized(unit / "fingerprint" / "invoked.timestamp", 8, mtime)
        _touch_tree(unit, mtime)
        return unit

    def _make_incr(self, profile: Path, name: str, size: int, age_sec: float) -> Path:
        d = profile / "incremental" / name
        mtime = self.now - age_sec
        _write_sized(d / "s-abc" / "dep-graph.bin", size, mtime)
        _touch_tree(d, mtime)
        return d

    def test_prunes_stale_v2_hashes_and_incremental_keeping_newest(self) -> None:
        root = self.cargo_home / "build" / "ab" / "0123456789abcd"
        _make_cargo_root(root)
        prof = root / "debug"
        prof.mkdir(parents=True, exist_ok=True)
        (prof / ".cargo-build-lock").touch()

        # 4 hashed rlibs of same stem: oldest 2 (>grace) should go, newest 2 stay.
        u1 = self._make_v2_unit(prof, "core", "1111111111111111", "libcore-1111111111111111.rlib", 4096, 7200)
        u2 = self._make_v2_unit(prof, "core", "2222222222222222", "libcore-2222222222222222.rlib", 4096, 5400)
        u3 = self._make_v2_unit(prof, "core", "3333333333333333", "libcore-3333333333333333.rlib", 4096, 3600)
        u4 = self._make_v2_unit(prof, "core", "4444444444444444", "libcore-4444444444444444.rlib", 4096, 1800)
        # Different stem (bin) is tracked independently and kept.
        u_bin = self._make_v2_unit(prof, "core", "5555555555555555", "core-5555555555555555", 4096, 7200)
        # Recent unit inside grace window is kept even if > keep_per_stem.
        u_fresh = self._make_v2_unit(prof, "core", "6666666666666666", "libcore-6666666666666666.rlib", 4096, 60)

        # 4 incremental dirs for same crate: oldest 2 go, newest 2 stay.
        i1 = self._make_incr(prof, "core-aaaaaaaa1111", 8192, 7200)
        i2 = self._make_incr(prof, "core-bbbbbbbb2222", 8192, 5400)
        i3 = self._make_incr(prof, "core-cccccccc3333", 8192, 3600)
        i4 = self._make_incr(prof, "core-dddddddd4444", 8192, 1800)

        stats = gc.run_gc(
            home=self.home,
            cargo_home=self.cargo_home,
            high_gib=100.0,
            low_gib=80.0,
            grace_min=15.0,
            keep_per_stem=2,
            keep_incr_per_crate=2,
            check_sccache=False,
            now=self.now,
            proc_root=self.empty_proc,
        )
        # u_fresh (60s) and u4 (1800s) are the newest 2; u3 (3600s), u2 (5400s), u1 (7200s) are older than grace!
        self.assertFalse(u1.exists())
        self.assertFalse(u2.exists())
        self.assertFalse(u3.exists())
        self.assertTrue(u4.exists())
        self.assertTrue(u_fresh.exists())
        self.assertTrue(u_bin.exists())

        self.assertFalse(i1.exists())
        self.assertFalse(i2.exists())
        self.assertTrue(i3.exists())
        self.assertTrue(i4.exists())
        self.assertEqual(stats.stale_units_removed, 3)
        self.assertEqual(stats.stale_incr_removed, 2)
        self.assertGreater(stats.bytes_freed, 0)

    def test_skips_profile_when_cargo_lock_is_held(self) -> None:
        root = self.cargo_home / "build" / "cd" / "fedcba98765432"
        _make_cargo_root(root)
        prof = root / "debug"
        lock_file = prof / ".cargo-build-lock"
        prof.mkdir(parents=True, exist_ok=True)
        lock_file.touch()

        u1 = self._make_v2_unit(prof, "pkg", "1111111111111111", "libpkg-1111111111111111.rlib", 4096, 7200)
        u2 = self._make_v2_unit(prof, "pkg", "2222222222222222", "libpkg-2222222222222222.rlib", 4096, 5400)
        u3 = self._make_v2_unit(prof, "pkg", "3333333333333333", "libpkg-3333333333333333.rlib", 4096, 3600)

        with lock_file.open("rb") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stats = gc.run_gc(
                home=self.home,
                cargo_home=self.cargo_home,
                high_gib=0.0,
                low_gib=0.0,
                grace_min=1.0,
                check_sccache=False,
                now=self.now,
                proc_root=self.empty_proc,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)

        self.assertEqual(stats.profiles_skipped_busy, 1)
        self.assertEqual(stats.stale_units_removed, 0)
        self.assertEqual(stats.profiles_evicted, 0)
        self.assertTrue(u1.exists() and u2.exists() and u3.exists())

    def test_legacy_target_eviction_preserves_top_level_binaries(self) -> None:
        legacy_target = self.home / "src" / "my-app" / "target"
        _make_cargo_root(legacy_target)
        rel = legacy_target / "release"
        rel.mkdir(parents=True, exist_ok=True)
        (rel / ".cargo-lock").touch()
        app_bin = rel / "my-app"
        _write_sized(app_bin, 16384, self.now - 30 * 86400)
        self._make_v2_unit(rel, "my-app", "aaaaaaaaaaaaaaaa", "libmy_app-aaaaaaaaaaaaaaaa.rlib", 65536, 30 * 86400)
        _touch_tree(rel / "build", self.now - 30 * 86400)

        stats = gc.run_gc(
            home=self.home,
            cargo_home=self.cargo_home,
            high_gib=100.0,
            low_gib=80.0,
            grace_min=1.0,
            legacy_src_max_age_days=14.0,
            check_sccache=False,
            now=self.now,
            proc_root=self.empty_proc,
        )
        self.assertEqual(stats.profiles_evicted, 1)
        self.assertTrue(app_bin.exists(), "top-level launcher binary in legacy target/release must survive")
        self.assertFalse((rel / "build").exists(), "intermediate build/ dir should be evicted")

    def test_lru_cap_trims_from_high_down_to_low_hysteresis(self) -> None:
        # Three central build dirs, each ~64 KiB, ages 3h, 2h, 1h.
        # Set high_gib=100KiB, low_gib=70KiB: must evict oldest TWO (down to ~64KiB <= 70KiB), not stop at 128KiB!
        roots = []
        for idx, age in enumerate((10800, 7200, 3600)):
            r = self.cargo_home / "build" / f"0{idx}" / f"0000000000000{idx}"
            _make_cargo_root(r)
            p = r / "debug"
            self._make_v2_unit(p, "crate", f"000000000000000{idx}", f"libcrate-000000000000000{idx}.rlib", 65536, age)
            _touch_tree(p, self.now - age)
            roots.append(r)

        stats = gc.run_gc(
            home=self.home,
            cargo_home=self.cargo_home,
            high_gib=(100 * 1024) / gc.GIB,
            low_gib=(70 * 1024) / gc.GIB,
            grace_min=10.0,
            check_sccache=False,
            now=self.now,
            proc_root=self.empty_proc,
        )
        self.assertEqual(stats.profiles_evicted, 2)
        self.assertFalse(roots[0].exists())
        self.assertFalse(roots[1].exists())
        self.assertTrue(roots[2].exists())

    def test_dry_run_deletes_nothing_and_matches_accounting(self) -> None:
        root = self.cargo_home / "build" / "ef" / "1234567890abcd"
        _make_cargo_root(root)
        prof = root / "debug"
        u1 = self._make_v2_unit(prof, "a", "1111111111111111", "liba-1111111111111111.rlib", 32768, 7200)
        u2 = self._make_v2_unit(prof, "a", "2222222222222222", "liba-2222222222222222.rlib", 32768, 5400)
        u3 = self._make_v2_unit(prof, "a", "3333333333333333", "liba-3333333333333333.rlib", 32768, 3600)

        dry = gc.run_gc(
            home=self.home,
            cargo_home=self.cargo_home,
            high_gib=0.0,
            low_gib=0.0,
            grace_min=10.0,
            dry_run=True,
            check_sccache=False,
            now=self.now,
            proc_root=self.empty_proc,
        )
        self.assertTrue(u1.exists() and u2.exists() and u3.exists())
        self.assertEqual(dry.stale_units_removed, 1)
        self.assertEqual(dry.profiles_evicted, 1)
        # Freed bytes must not double-count u1 across Phase 1 and Phase 2.
        self.assertLessEqual(dry.bytes_freed, dry.bytes_before)
        self.assertEqual(dry.bytes_after, 0)

    def test_deep_worktree_captures_target_discovered(self) -> None:
        wt_target = self.home / ".t3" / "worktrees" / "proj" / "wt1" / "captures" / "new" / "target"
        _make_cargo_root(wt_target)
        prof = wt_target / "release"
        self._make_v2_unit(prof, "sim", "aaaaaaaaaaaaaaaa", "libsim-aaaaaaaaaaaaaaaa.rlib", 32768, 10 * 86400)
        _touch_tree(prof, self.now - 10 * 86400)

        stats = gc.run_gc(
            home=self.home,
            cargo_home=self.cargo_home,
            high_gib=100.0,
            low_gib=80.0,
            grace_min=1.0,
            max_age_days=7.0,
            check_sccache=False,
            now=self.now,
            proc_root=self.empty_proc,
        )
        self.assertEqual(stats.roots_scanned, 1)
        self.assertEqual(stats.profiles_evicted, 1)
        self.assertFalse((prof / "build").exists())

    def test_root_in_use_checks_exe_cmdline_and_cwd(self) -> None:
        central = self.cargo_home / "build" / "aa" / "0123456789abcd"
        legacy = self.home / "src" / "app" / "target"

        # exe inside central root
        procs_exe = gc.LiveProcs(exes=[f"{central}/debug/build/app/1234/out/test_bin"], cmdlines=[], rust_cwds=[])
        self.assertTrue(gc.root_in_use(central, True, procs_exe))
        self.assertFalse(gc.root_in_use(legacy, False, procs_exe))

        # cmdline referencing root
        procs_cmd = gc.LiveProcs(exes=[], cmdlines=[f"rustc\x00--out-dir\x00{central}/debug".encode()], rust_cwds=[])
        self.assertTrue(gc.root_in_use(central, True, procs_cmd))

        # rust cwd inside legacy checkout (repo root or subdir)
        procs_cwd = gc.LiveProcs(exes=[], cmdlines=[], rust_cwds=[str(legacy.parent / "crates" / "core")])
        self.assertTrue(gc.root_in_use(legacy, False, procs_cwd))
        self.assertFalse(gc.root_in_use(central, True, procs_cwd))

    def test_nextest_running_extends_grace_window_to_60_min(self) -> None:
        root = self.cargo_home / "build" / "bb" / "11111111111111"
        _make_cargo_root(root)
        prof = root / "debug"
        # 30 min old: normally evicted (> 15 min grace), but protected when nextest is active (< 60 min).
        u1 = self._make_v2_unit(prof, "core", "1111111111111111", "libcore-1111111111111111.rlib", 4096, 1800)
        u2 = self._make_v2_unit(prof, "core", "2222222222222222", "libcore-2222222222222222.rlib", 4096, 1700)
        u3 = self._make_v2_unit(prof, "core", "3333333333333333", "libcore-3333333333333333.rlib", 4096, 1600)
        _touch_tree(prof, self.now - 1800)

        fake_nextest = gc.LiveProcs(exes=[], cmdlines=[b"cargo-nextest\x00run"], rust_cwds=[])
        orig_scan = gc.scan_live_procs
        gc.scan_live_procs = lambda _p=None: fake_nextest
        try:
            stats = gc.run_gc(
                home=self.home,
                cargo_home=self.cargo_home,
                high_gib=0.0,
                low_gib=0.0,
                grace_min=15.0,
                check_sccache=False,
                now=self.now,
                proc_root=self.empty_proc,
            )
        finally:
            gc.scan_live_procs = orig_scan

        self.assertEqual(stats.stale_units_removed, 0)
        self.assertEqual(stats.profiles_evicted, 0)
        self.assertTrue(u1.exists() and u2.exists() and u3.exists())

    def test_instance_lock_prevents_concurrent_runs(self) -> None:
        state_dir = self.home / "state"
        fd1 = gc._acquire_instance_lock(state_dir)
        self.assertIsNotNone(fd1)
        try:
            fd2 = gc._acquire_instance_lock(state_dir)
            self.assertIsNone(fd2)
        finally:
            assert fd1 is not None
            gc.release_locks([fd1])
        fd3 = gc._acquire_instance_lock(state_dir)
        self.assertIsNotNone(fd3)
        assert fd3 is not None
        gc.release_locks([fd3])

    def test_effective_budget_tightens_under_low_and_critical_disk(self) -> None:
        from collections import namedtuple
        from unittest.mock import patch

        Usage = namedtuple("Usage", ["total", "used", "free"])
        with patch.object(gc.shutil, "disk_usage", return_value=Usage(500 * gc.GIB, 200 * gc.GIB, 300 * gc.GIB)):
            _, hi, lo = gc.compute_effective_budget(self.home, 35.0, 25.0)
            self.assertEqual((hi, lo), (gc.ROOMY_DISK_HIGH_GIB, gc.ROOMY_DISK_LOW_GIB))
        with patch.object(gc.shutil, "disk_usage", return_value=Usage(500 * gc.GIB, 380 * gc.GIB, 120 * gc.GIB)):
            _, hi, lo = gc.compute_effective_budget(self.home, 35.0, 25.0)
            self.assertEqual((hi, lo), (35.0, 25.0))
        with patch.object(gc.shutil, "disk_usage", return_value=Usage(500 * gc.GIB, 440 * gc.GIB, 60 * gc.GIB)):
            _, hi, lo = gc.compute_effective_budget(self.home, 35.0, 25.0)
            self.assertEqual((hi, lo), (gc.LOW_DISK_HIGH_GIB, gc.LOW_DISK_LOW_GIB))
        with patch.object(gc.shutil, "disk_usage", return_value=Usage(500 * gc.GIB, 480 * gc.GIB, 20 * gc.GIB)):
            _, hi, lo = gc.compute_effective_budget(self.home, 35.0, 25.0)
            self.assertEqual((hi, lo), (gc.CRIT_DISK_HIGH_GIB, gc.CRIT_DISK_LOW_GIB))

    def test_legacy_dash_hash_build_layout_and_symlink_safety(self) -> None:
        root = self.home / "src" / "old-tc" / "target"
        _make_cargo_root(root)
        prof = root / "debug"
        # Three legacy `<pkg>-<16hex>` build script dirs: oldest evicted, newest 2 kept.
        dirs = []
        for idx, age in enumerate((7200, 5400, 3600)):
            d = prof / "build" / f"serde-{idx:016x}"
            _write_sized(d / "out" / "gen.rs", 4096, self.now - age)
            _touch_tree(d, self.now - age)
            dirs.append(d)

        # External target pointed to by a symlink inside a root must never be deleted through the link.
        external = self.home / "precious"
        _write_sized(external / "keep.txt", 128, self.now - 7200)
        link_path = prof / "build" / "symlink-dir"
        link_path.symlink_to(external)

        stats = gc.run_gc(
            home=self.home,
            cargo_home=self.cargo_home,
            high_gib=100.0,
            low_gib=80.0,
            grace_min=15.0,
            keep_per_stem=2,
            check_sccache=False,
            now=self.now,
            proc_root=self.empty_proc,
        )
        self.assertFalse(dirs[0].exists())
        self.assertTrue(dirs[1].exists() and dirs[2].exists())
        self.assertTrue((external / "keep.txt").exists(), "symlink targets must never be deleted")
        self.assertEqual(stats.stale_units_removed, 1)

    def test_sccache_jobserver_recovery_guards(self) -> None:
        """Verify jobserver recovery skips >1 self-pipes or active children, and refills a single empty pipe."""
        proc = self.home / "mock-proc"
        (proc / "uptime").parent.mkdir(parents=True, exist_ok=True)
        (proc / "uptime").write_text("10000.0 0.0\n", encoding="utf-8")
        clk = os.sysconf("SC_CLK_TCK")

        def write_proc(pid: int, ppid: int, start_sec: float, cmdline: bytes) -> Path:
            p = proc / str(pid)
            (p / "fd").mkdir(parents=True, exist_ok=True)
            fields = ["S", str(ppid)] + ["0"] * 17 + [str(int(start_sec * clk))] + ["0"] * 5
            (p / "stat").write_text(f"{pid} (sccache) {' '.join(fields)}\n", encoding="utf-8")
            (p / "cmdline").write_bytes(cmdline)
            return p

        server_p = write_proc(100, 1, 100.0, b"/usr/bin/sccache\x00")
        write_proc(200, 50, 9800.0, b"/usr/bin/sccache\x00rustc\x00lib.rs\x00")  # waited 200s > 90s

        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        real_readlink = os.readlink
        real_open = os.open

        fd_links = {
            "/fd/3": ("pipe:[111]", r1),
            "/fd/4": ("pipe:[111]", w1),
            "/fd/5": ("pipe:[222]", r2),
            "/fd/6": ("pipe:[222]", w2),
        }

        def fake_readlink(path):
            s = str(path)
            for suffix, (target, _) in fd_links.items():
                if s.endswith(suffix):
                    return target
            return real_readlink(path)

        def fake_open(path, flags, *a, **kw):
            s = str(path)
            for suffix, (_, real_fd) in fd_links.items():
                if s.endswith(suffix):
                    return os.dup(real_fd)
            return real_open(path, flags, *a, **kw)

        try:
            for name in ("3", "4", "5", "6"):
                (server_p / "fd" / name).touch()

            with patch.object(gc.os, "readlink", side_effect=fake_readlink), patch.object(gc.os, "open", side_effect=fake_open):
                # 1. Two real empty self-paired pipes -> guard must refuse to write to either.
                self.assertEqual(gc.recover_sccache_jobserver(dry_run=False, proc_root=proc), 0)

                # 2. Single real empty self-pipe with an active compiler child -> guard must skip.
                (server_p / "fd" / "5").unlink()
                (server_p / "fd" / "6").unlink()
                child_p = write_proc(101, 100, 9990.0, b"/usr/bin/rustc\x00lib.rs\x00")
                self.assertEqual(gc.recover_sccache_jobserver(dry_run=False, proc_root=proc), 0)

                # 3. Single real empty self-pipe with no compiler child -> refills cpu_count tokens.
                shutil.rmtree(child_p)
                self.assertEqual(gc.recover_sccache_jobserver(dry_run=False, proc_root=proc), 1)

            data = os.read(r1, 256)
            self.assertEqual(data, b"+" * max(1, os.cpu_count() or 1))
        finally:
            for fd in (r1, w1, r2, w2):
                os.close(fd)


if __name__ == "__main__":
    unittest.main()
