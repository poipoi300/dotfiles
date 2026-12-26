"""The headless worker and desktop use one Cargo cache policy."""

from pathlib import Path
import tomllib
import unittest

MODULES = Path(__file__).resolve().parents[2]


def manifest(name):
    return tomllib.loads((MODULES / name / "module.toml").read_text())


class RustCacheTests(unittest.TestCase):
    def test_worker_and_desktop_share_cache_without_desktop_packages(self):
        for name in ("dev", "t3-worker"):
            self.assertIn("rust-cache", manifest(name).get("requires", []))
        cache = manifest("rust-cache")
        self.assertNotIn("dev", cache.get("requires", []))
        self.assertTrue(cache["units"]["now"])
        self.assertCountEqual(cache["units"]["user"], ["sccache.service", "rust-cache-gc.timer"])
        home = MODULES / "rust-cache" / "home"
        for unit in [*cache["units"]["user"], "rust-cache-gc.service"]:
            self.assertTrue((home / ".config/systemd/user" / unit).is_file(), unit)
        self.assertTrue((home / ".local/bin/rust-cache-gc").is_file())
        for path in (".cargo/config.toml", ".config/sccache/config"):
            self.assertTrue((home / path).is_file())
            for name in ("dev", "t3-worker"):
                self.assertFalse((MODULES / name / "home" / path).exists())
