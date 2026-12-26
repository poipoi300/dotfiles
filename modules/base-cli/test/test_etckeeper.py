"""A hand edit in /etc that a pacman transaction deletes can be read back from etckeeper.

Runs the unit's own commands as a fake root in bubblewrap, on a scratch /etc: the live /etc is
never written. Skipped where etckeeper, hostname or bwrap is not installed.
Run from the repo root: python3 -I -B -m unittest discover -s modules/base-cli/test
"""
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
git -C /etc show HEAD~1:mkinitcpio.conf
stat -c 'mode %a' /etc/.git
echo "packages $(git -C /etc show HEAD:.packages | wc -l)"
"""


@unittest.skipUnless(all(map(shutil.which, ("etckeeper", "hostname", "bwrap"))), "needs etckeeper, hostname and bwrap")
class EtcHistory(unittest.TestCase):
    def test_a_deleted_hand_edit_is_recoverable(self):
        start = "\n".join(
            line.partition("=")[2] for line in UNIT.read_text().splitlines() if line.startswith("ExecStartPre=")
        )
        with tempfile.TemporaryDirectory() as tmp:
            etc = pathlib.Path(tmp, "etc")
            shutil.copytree("/etc/etckeeper", etc / "etckeeper")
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
        self.assertIn("MODULES=(by hand)", run.stdout)
        self.assertIn("mode 700", run.stdout)
        self.assertGreater(int(run.stdout.rsplit("packages ", 1)[1]), 10)


if __name__ == "__main__":
    unittest.main()
