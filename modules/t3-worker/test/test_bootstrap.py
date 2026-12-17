"""Exercise the worker bootstrap with stub tools and offline release archives."""

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path


BOOTSTRAP = Path(__file__).resolve().parents[1] / "home/.local/bin/t3-worker-bootstrap"
RELEASE = "https://github.com/openai/codex/releases/download/rust-v0.172.0"
TARGET = "x86_64-unknown-linux-musl"
CLI = b"#!/bin/sh\necho 'codex-cli 0.172.0'\n"
HOST = b"#!/bin/sh\necho 'code mode host fixture'\n"


class BootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = scratch / "home"
        self.bin_dir = home / ".local/bin"
        self.bin_dir.mkdir(parents=True)
        self.cli = self.bin_dir / "codex"
        self.host = self.bin_dir / "codex-code-mode-host"
        self.downloads = scratch / "downloads"
        self.downloads.touch()
        self.host_archive = scratch / "host.tar.gz"
        cli_archive = scratch / "cli.tar.gz"
        self.archive(cli_archive, f"codex-{TARGET}", CLI)
        self.archive(self.host_archive, f"codex-code-mode-host-{TARGET}", HOST)

        # Replace only the pinned digests so the real checksum command checks the fixtures.
        bootstrap = BOOTSTRAP.read_text()
        for archive, digest in (
            (cli_archive, "a2342a8f7f68f088be30620ccfe9cb84162c93a6b56177855961cda3ed6be392"),
            (self.host_archive, "20b0a4bcf332415a5997914c943d04af6c3627af0c379fdbf65400550e352bb4"),
        ):
            bootstrap = bootstrap.replace(digest, hashlib.sha256(archive.read_bytes()).hexdigest())
        bootstrap = bootstrap.replace(
            "ad83b94c093f0cdd8176a6bc8005a461bdf23a759863e157d40f562b8a9d664d",
            hashlib.sha256(CLI).hexdigest(),
        )
        self.bootstrap = scratch / "bootstrap"
        self.bootstrap.write_text(bootstrap)

        for name in (
            "t3", "uv", "pyright", "pnpm", "bun", "cargo-nextest", "cargo-llvm-cov",
            "cargo-deny", "gitleaks", "actionlint", "bw", "rtk", "impeccable", "opencode",
            "agy", "grok", "claude",
        ):
            self.executable(self.bin_dir / name)
        self.executable(home / ".local/node/bin/node", b"#!/bin/sh\necho v26.13.1\n")
        self.executable(home / ".local/go/bin/go", b"#!/bin/sh\necho go1.27.4\n")
        self.executable(home / ".cargo/bin/rustup")
        self.executable(self.bin_dir / "systemctl", b"#!/bin/sh\nexit 1\n")
        self.executable(self.bin_dir / "curl", f"""#!/bin/sh
set -eu
case "$2" in
    '{RELEASE}/codex-{TARGET}.tar.gz') asset=cli ;;
    '{RELEASE}/codex-code-mode-host-{TARGET}.tar.gz') asset=host ;;
    *) echo "Unexpected download: $2" >&2; exit 1 ;;
esac
printf '%s\\n' "$asset" >> "$FIXTURES/downloads"
if [ "$asset" = host ] && [ -f "$FIXTURES/replacement-codex" ]; then
    mv "$FIXTURES/replacement-codex" "$HOME/.local/bin/codex"
fi
cp "$FIXTURES/$asset.tar.gz" "$4"
""".encode())
        tools = scratch / "tools"
        tools.mkdir()
        self.executable(tools / "uname", b"#!/bin/sh\necho x86_64\n")
        for name in (
            "bash", "chmod", "cp", "grep", "gzip", "install", "ln", "mkdir", "mktemp",
            "mv", "rm", "sha256sum", "tar",
        ):
            (tools / name).symlink_to(shutil.which(name, path="/usr/bin:/bin"))
        self.env = {"HOME": str(home), "PATH": str(tools), "FIXTURES": str(scratch), "LC_ALL": "C"}

    @staticmethod
    def executable(path: Path, data: bytes = b"#!/bin/sh\nexit 0\n") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o755)

    @staticmethod
    def archive(path: Path, member: str, data: bytes) -> None:
        with tarfile.open(path, "w:gz") as archive:
            entry = tarfile.TarInfo(member)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))

    def run_bootstrap(self, success: bool = True) -> None:
        result = subprocess.run(
            ["bash", self.bootstrap], env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        if not success:
            self.assertIn("checksum did NOT match", result.stderr)

    def assert_host_installed(self) -> None:
        self.assertTrue(os.access(self.host, os.X_OK), "Codex companion missing or non-executable")
        self.assertEqual(self.host.read_bytes(), HOST)

    def test_clean_install_and_repeat(self) -> None:
        self.run_bootstrap()
        self.assertEqual(self.cli.read_bytes(), CLI)
        self.assertTrue(os.access(self.cli, os.X_OK))
        self.assert_host_installed()
        before = self.cli.stat(), self.host.stat()
        downloads = self.downloads.read_text()
        self.assertCountEqual(downloads.splitlines(), ["cli", "host"])

        self.run_bootstrap()
        self.assertEqual(self.downloads.read_text(), downloads)
        self.assertEqual((self.cli.stat(), self.host.stat()), before)

    def test_repair_matching_cli_in_place(self) -> None:
        self.executable(self.cli, CLI)
        before = self.cli.stat().st_mtime_ns

        self.run_bootstrap()

        self.assert_host_installed()
        self.assertEqual(self.downloads.read_text().splitlines(), ["host"])
        self.assertEqual(self.cli.stat().st_mtime_ns, before)

    def test_restore_missing_cli_when_host_exists(self) -> None:
        existing_host = HOST + b"# Existing host\n"
        self.executable(self.host, existing_host)

        self.run_bootstrap()

        self.assertEqual(self.cli.read_bytes(), CLI)
        self.assertEqual(self.host.read_bytes(), existing_host)
        self.assertEqual(self.downloads.read_text().splitlines(), ["cli"])

    def test_skip_repair_if_cli_is_replaced_during_download(self) -> None:
        self.executable(self.cli, CLI)
        replacement = b"#!/bin/sh\necho 'codex-cli 0.172.1'\n"
        self.executable(self.bootstrap.parent / "replacement-codex", replacement)

        self.run_bootstrap()

        self.assertEqual(self.cli.read_bytes(), replacement)
        self.assertFalse(self.host.exists())

    def test_preserve_codex_elsewhere_on_path(self) -> None:
        other = Path(self.env["PATH"]) / "codex"
        self.executable(other, CLI)

        self.run_bootstrap()

        self.assertFalse(self.cli.exists())
        self.assertFalse(self.host.exists())
        self.assertEqual(other.read_bytes(), CLI)
        self.assertEqual(self.downloads.read_text(), "")

    def test_preserve_unrelated_cli(self) -> None:
        for version in ("0.172.1", "0.172.0"):
            with self.subTest(version=version):
                other = f"#!/bin/sh\necho 'codex-cli {version}'\n# Custom wrapper\n".encode()
                self.executable(self.cli, other)

                self.run_bootstrap()

                self.assertEqual(self.cli.read_bytes(), other)
                self.assertFalse(self.host.exists())
                self.assertEqual(self.downloads.read_text(), "")

    def test_bad_host_checksum_on_clean_install(self) -> None:
        self.host_archive.write_bytes(b"corrupt archive")

        self.run_bootstrap(success=False)

        self.assertFalse(self.cli.exists())
        self.assertFalse(self.host.exists())

    def test_bad_host_checksum_preserves_existing_cli(self) -> None:
        self.executable(self.cli, CLI)
        before = self.cli.stat()
        self.host_archive.write_bytes(b"corrupt archive")

        self.run_bootstrap(success=False)

        self.assertEqual(self.cli.stat(), before)
        self.assertFalse(self.host.exists())
