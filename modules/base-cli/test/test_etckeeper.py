"""A hand edit in /etc that a pacman transaction deletes can be read back from etckeeper.

Runs the unit's own commands as a fake root in bubblewrap, on a scratch /etc: the live /etc is
never written. Skipped where etckeeper, hostname or bwrap is not installed.
Run from the repo root: python3 -I -B -m unittest discover -s modules/base-cli/test
"""
import configparser
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ETC = pathlib.Path(__file__).resolve().parent.parent / "system/etc"
UNIT = ETC / "systemd/system/etckeeper.service.d/init.conf"

SCRIPT = """
set -e
cat > /tmp/start.sh
sh -e /tmp/start.sh
/etc/etckeeper/daily
echo 'MODULES=(by hand)' > /etc/mkinitcpio.conf
etckeeper pre-install
rm /etc/mkinitcpio.conf
etckeeper post-install
echo "edit $(git -C /etc show HEAD~1:mkinitcpio.conf)"
stat -c 'mode %a' /etc/.git

# Only the packages changed since the last commit: that is still recorded.
echo stale > /etc/.packages
git -C /etc commit -qam 'an older package list'
etckeeper pre-install
echo "stale $(git -C /etc show HEAD:.packages | grep -c stale)"
etckeeper post-install

# The daily run also works on the existing repository.
echo 'MODULES=(later)' > /etc/mkinitcpio.conf
sh -e /tmp/start.sh
/etc/etckeeper/daily
echo "daily $(git -C /etc show HEAD:mkinitcpio.conf)"
echo "left $(git -C /etc status --porcelain | wc -l)"
"""


@unittest.skipUnless(all(map(shutil.which, ("etckeeper", "hostname", "bwrap"))), "needs etckeeper, hostname and bwrap")
class EtcHistory(unittest.TestCase):
    def test_a_deleted_hand_edit_is_recoverable(self):
        unit = configparser.ConfigParser(strict=False, interpolation=None, delimiters="=")
        unit.read(UNIT)
        self.assertEqual(unit.sections(), ["Service"])
        start = "\n".join(
            line.partition("=")[2] for line in UNIT.read_text().splitlines() if line.startswith("ExecStartPre=")
        )
        with tempfile.TemporaryDirectory() as tmp:
            etc = pathlib.Path(tmp, "etc")
            ours = {path.name for path in (ETC / "etckeeper").rglob("*") if path.is_file()}
            shutil.copytree("/etc/etckeeper", etc / "etckeeper", ignore=shutil.ignore_patterns(*ours))
            shutil.copytree(ETC / "etckeeper", etc / "etckeeper", dirs_exist_ok=True)
            for name in ("passwd", "group", "pacman.conf"):
                shutil.copy(f"/etc/{name}", etc / name)
            shutil.copytree("/etc/pacman.d", etc / "pacman.d", ignore=shutil.ignore_patterns("gnupg"))
            (etc / "mkinitcpio.conf").write_text("MODULES=()\n")
            pathlib.Path(tmp, "cache").mkdir()
            run = subprocess.run(
                ["bwrap", "--unshare-user", "--uid", "0", "--gid", "0", "--ro-bind", "/", "/", "--bind", etc, "/etc",
                 "--bind", f"{tmp}/cache", "/var/cache", "--tmpfs", "/tmp", "--tmpfs", "/root", "--clearenv",
                 "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/root", "--dev", "/dev", "--proc", "/proc",
                 "sh", "-c", SCRIPT],
                input=start, capture_output=True, text=True, timeout=120,
            )
        self.assertEqual(run.returncode, 0, run.stderr)
        for line in ("edit MODULES=(by hand)", "mode 700", "stale 0", "daily MODULES=(later)", "left 0"):
            self.assertIn(line, run.stdout.splitlines())


if __name__ == "__main__":
    unittest.main()
