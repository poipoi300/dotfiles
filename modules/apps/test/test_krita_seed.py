#!/usr/bin/env python3
"""Krita's kritarc is a seed copied once, not a file arcus links into $HOME.

Krita rewrites kritarc through a symlink with window layout, presets used,
colors and filter history, which then shows up as changes in the dotfiles
checkout. These tests run the real seed and installer in an isolated home and
an isolated Git repository; they never read or write the real home.

Run: python3 -I -B -m unittest discover -s modules/apps/test
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

APPS = Path(__file__).resolve().parents[1]
MODULES = APPS.parent
SEED_DIR = APPS / "krita-seed"
SEED = SEED_DIR / "kritarc"
INSTALLER = SEED_DIR / "install-kritarc"

# Options the user chose on purpose (commit d7f0039 and the original port).
CURATED = {
    ("python", "enable_ai_diffusion"): "true",
    ("python", "enable_shortcut_composer"): "true",
    ("", "LineSmoothingDistanceKeepAspectRatio"): "true",
    ("", "LineSmoothingDistanceMax"): "50",
    ("", "LineSmoothingDistanceMin"): "50",
    ("", "gridisoverticalcolor"): "150,150,150",
    ("", "presetStripVisible"): "true",
    ("", "toolbarslider_5"): "flow",
    ("ShortcutComposer", "FPS limit"): "50",
    ("ShortcutComposer: Pick misc tools", "Values"): (
        r"SMART_PATCH\tTRANSFORM\tTEXT\tCROP\tCONTIGUOUS_SELECTION\tBEZIER_SELECTION"
        r"\tFREEHAND_SELECTION\tRECTANGULAR_SELECTION\tFREEHAND_BRUSH"
    ),
    ("SvgTextTool", "useCurrentTextProperties"): "true",
    ("OverviewDocker", "pinControls"): "true",
    ("advancedColorSelector", "lastUsedColorsPerDocument"): "false",
    ("theme", "Theme"): "Krita dark",
}

# Keys and groups that record what happened in a session rather than a choice.
HISTORY_KEYS = re.compile(
    r"^(LastPreset(_-?\d+)?|presethistory|LastBackGroundColor|LastForeGroundColor"
    r"|FilterSelector/LastUsedFilter|lastBookmarkedFilterConfiguration/.*"
    r"|moveToolChangedValue[XY]|ArtColorSel\.(Light|SelColor[HSX])|LastReturnType"
    r"|Last Used|State|Geometry|File\d+|Name\d+|.*[Rr]ecent.*)$"
)
HISTORY_GROUPS = re.compile(
    r"^(RecentFiles|Recent Files|MainWindow|KisMainWindow|DockWidget .*"
    r"|TemplateChooserDialog|krita/shortcuts|Window .*)$"
)


def parse(text: str) -> dict[tuple[str, str], str]:
    """KConfig INI: top-level keys belong to group ""; later keys win."""
    entries: dict[tuple[str, str], str] = {}
    group = ""
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            group = line[1:-1]
            continue
        key, sep, value = line.partition("=")
        if sep:
            entries[(group, key)] = value
    return entries


def groups(text: str) -> list[str]:
    return [
        line[1:-1]
        for line in text.splitlines()
        if line.startswith("[") and line.endswith("]")
    ]


class IsolatedHome(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="krita-seed-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.target = self.home / ".config" / "kritarc"
        self.installer = INSTALLER
        self.env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C",
        }

    def install(
        self, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.installer), *args],
            env=env or self.env,
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


class SeedContent(unittest.TestCase):
    def test_no_module_links_kritarc_into_home(self) -> None:
        linked = sorted(
            str(p.relative_to(MODULES)) for p in MODULES.glob("*/home/.config/kritarc")
        )
        self.assertEqual(
            linked, [], "kritarc must not be deployed as a link Krita writes through"
        )

    def test_seed_keeps_curated_options(self) -> None:
        entries = parse(SEED.read_text(encoding="utf-8"))
        for key, value in CURATED.items():
            with self.subTest(key=key):
                self.assertEqual(entries.get(key), value)
        hud = entries.get(("", "brushHudSettings"), "")
        self.assertIn('<item_0 type="value" value="flow"/>', hud)
        self.assertIn(("noise_filter_bookmarks", "Little noisy"), entries)  # named

    def test_seed_holds_no_session_history(self) -> None:
        text = SEED.read_text(encoding="utf-8")
        leaked = [f"{g}/{k}" for g, k in parse(text) if HISTORY_KEYS.match(k)]
        leaked += [f"[{g}]" for g in groups(text) if HISTORY_GROUPS.match(g)]
        self.assertEqual(leaked, [])

    def test_seed_holds_no_machine_paths(self) -> None:
        text = SEED.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"/home/|/Users/|[A-Za-z]:[\\/]|file://")


class FreshSetup(IsolatedHome):
    def test_fresh_home_gets_the_curated_seed(self) -> None:
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.target.is_symlink())
        self.assertEqual(self.target.read_bytes(), SEED.read_bytes())
        umask = os.umask(0)
        os.umask(umask)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o666 & ~umask)
        self.assertEqual(
            sorted(p.name for p in self.target.parent.iterdir()), ["kritarc"]
        )

    def test_honours_absolute_xdg_config_home_only(self) -> None:
        config = self.tmp / "xdg"
        result = self.install(env={**self.env, "XDG_CONFIG_HOME": str(config)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((config / "kritarc").read_bytes(), SEED.read_bytes())
        self.assertFalse(self.target.exists())

        (config / "kritarc").unlink()
        result = self.install(env={**self.env, "XDG_CONFIG_HOME": "xdg"})  # relative
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.target.is_file())
        self.assertFalse((config / "kritarc").exists())

    def test_never_overwrites_what_krita_wrote(self) -> None:
        self.assertEqual(self.install().returncode, 0)
        mine = "[python]\nenable_ai_diffusion=false\n"
        self.target.write_text(mine, encoding="utf-8")
        for args in [(), (str(SEED),)]:
            result = self.install(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("kept", result.stderr)
            self.assertEqual(self.target.read_text(encoding="utf-8"), mine)

    def test_refuses_bad_arguments_and_targets(self) -> None:
        self.assertNotEqual(self.install(str(self.tmp / "absent")).returncode, 0)
        self.assertNotEqual(self.install("").returncode, 0)
        self.assertNotEqual(self.install(str(SEED), str(SEED)).returncode, 0)
        self.assertFalse(self.target.exists())
        self.target.mkdir(parents=True)
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(list(self.target.iterdir()), [])


def readme_migration_block() -> str:
    """The shell block the README gives for moving an existing machine to the seed."""
    readme = (APPS / "README.md").read_text(encoding="utf-8")
    section = readme[readme.index("A machine where arcus still links") :]
    match = re.search(r"```sh\n(.*?)```", section, re.DOTALL)
    assert match, "README lost its migration block"
    return match.group(1)


class Migration(IsolatedHome):
    """A machine where arcus still links ~/.config/kritarc into its checkout.

    The checkout is a clone of a local origin that receives this change. A stub arcus
    does what arcus apply does here: it removes its own link once its target is gone.
    """

    def setUp(self) -> None:
        super().setUp()
        origin = self.tmp / "origin.git"
        self.origin = origin
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(origin))
        upstream = self.tmp / "upstream"
        self.git(self.tmp, "clone", "-q", str(origin), str(upstream))
        tracked = Path("modules/apps/home/.config/kritarc")
        (upstream / tracked).parent.mkdir(parents=True)
        (upstream / tracked).write_text(
            "[python]\nenable_ai_diffusion=true\n", encoding="utf-8"
        )
        self.git(upstream, "add", "-A")
        self.git(upstream, "commit", "-qm", "old layout")
        self.git(upstream, "push", "-q", "origin", "HEAD:main")

        self.checkout = self.home / ".dotfiles"
        self.git(self.tmp, "clone", "-q", str(origin), str(self.checkout))
        config = self.home / ".config"
        config.mkdir()
        (config / "arcus").symlink_to(self.checkout)
        self.target.symlink_to(self.checkout / tracked)
        self.local = (
            "[python]\nenable_ai_diffusion=false\n\n[MainWindow]\nState=AAAA\n"
            "\n[RecentFiles]\nFile1=/tmp/local.kra\n"
        )
        self.target.write_text(self.local, encoding="utf-8")  # Krita saves via the link

        # This change, published upstream.
        self.git(upstream, "rm", "-q", str(tracked))
        shutil.copytree(SEED_DIR, upstream / "modules/apps/krita-seed")
        self.git(upstream, "add", "-A")
        self.git(upstream, "commit", "-qm", "seed kritarc")
        self.git(upstream, "push", "-q", "origin", "HEAD:main")

        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        self.arcus_fails = self.tmp / "arcus-fails"
        arcus = bin_dir / "arcus"
        arcus.write_text(
            "#!/bin/sh\n"
            f"[ -e '{self.arcus_fails}' ] && exit 1\n"
            'link="$HOME/.config/kritarc"\n'
            'if [ -L "$link" ] && [ ! -e "$link" ]; then rm -- "$link"; fi\n',
            encoding="utf-8",
        )
        arcus.chmod(0o755)
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"
        self.keep = self.home / ".local" / "state" / "kritarc.keep"

    def git(self, cwd: Path, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        return subprocess.run(
            ["git", *identity, *args],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def migrate(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", "-c", readme_migration_block()],
            cwd=self.home,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_refuses_while_arcus_still_links_it(self) -> None:
        result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("arcus apply", result.stderr)
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(self.target.read_text(encoding="utf-8"), self.local)

    def test_readme_steps_keep_local_settings_across_failures_and_reruns(self) -> None:
        # The pull fails (offline): nothing after it runs, the saved copy is intact.
        self.origin.rename(self.origin.with_name("offline.git"))
        self.assertNotEqual(self.migrate().returncode, 0)
        self.assertEqual(self.keep.read_text(encoding="utf-8"), self.local)
        self.assertTrue(self.target.is_symlink())
        self.origin.with_name("offline.git").rename(self.origin)

        # Running it all again after the tracked copy was reset; then arcus fails.
        self.arcus_fails.touch()
        self.assertNotEqual(self.migrate().returncode, 0)
        self.assertEqual(self.keep.read_text(encoding="utf-8"), self.local)
        self.arcus_fails.unlink()

        for attempt in range(2):  # finishes, and is harmless once done
            result = self.migrate()
            self.assertEqual(result.returncode, 0, f"{attempt}: {result.stderr}")
            self.assertFalse(self.target.is_symlink())
            self.assertEqual(self.target.read_text(encoding="utf-8"), self.local)

        # Krita saves the way KConfig does: a new file renamed over the old one.
        new = self.target.with_name("kritarc.new")
        new.write_text(self.local + "\n[Window 1]\nGeometry=BBBB\n", encoding="utf-8")
        new.replace(self.target)
        status = self.git(
            self.checkout, "status", "--porcelain", "--untracked-files=all"
        )
        self.assertEqual(status, "")


if __name__ == "__main__":
    unittest.main()
