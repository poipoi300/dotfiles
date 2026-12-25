"""Keep Codex's trust record in step with the hooks register.py generates.

Codex skips a hook, without saying so, until its hash is trusted in `[hooks.state]` of
`~/.codex/config.toml`. The record is keyed by the absolute path of hooks.json, so a regenerated
hook or a renamed home silently turns every shared guard off. The user trusts what register.py
writes, so this records that trust through Codex's own app-server. Hooks from anywhere else (a
plugin, a repository, another entry in the same file) keep Codex's approval prompt.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
import tomllib

sys.path.insert(0, str(Path(os.path.abspath(__file__)).parent.parent))
from sync import SyncError

TIMEOUT_SECONDS = 8.0
Call = Callable[[str, dict], dict]


class CodexTrustError(OSError):
    """Codex could not be asked, or still does not trust the shared hooks."""


class CodexMissing(CodexTrustError):
    """Codex is not installed here, so there is nothing to trust."""


@contextmanager
def _app_server(home: Path) -> Iterator[Call]:
    """Yield `call(method, params)` for a short-lived `codex app-server` that uses `home`."""
    from launch import provider_executable
    try:
        executable = provider_executable(home, "codex")
    except SyncError as error:
        raise CodexMissing(str(error)) from error
    environment = {**os.environ, "HOME": str(home), "CODEX_HOME": str(home / ".codex")}
    process = subprocess.Popen([str(executable), "app-server"], cwd=home, env=environment,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + TIMEOUT_SECONDS
    pending = b""
    sent = 0

    def send(message: dict) -> None:
        process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        process.stdin.flush()

    def lines() -> Iterator[bytes]:
        nonlocal pending
        while True:
            line, newline, rest = pending.partition(b"\n")
            if newline:
                pending = rest
                yield line
                continue
            ready, _, _ = select.select([process.stdout], [], [], max(0.0, deadline - time.monotonic()))
            chunk = os.read(process.stdout.fileno(), 65536) if ready else b""
            if not chunk:
                raise CodexTrustError("codex app-server " + ("closed early" if ready else "did not answer in time"))
            pending += chunk

    def call(method: str, params: dict) -> dict:
        nonlocal sent
        sent += 1
        send({"id": sent, "method": method, "params": params})
        for line in lines():
            reply = json.loads(line)
            if reply.get("id") != sent:
                continue  # a notification
            if "error" in reply:
                raise CodexTrustError(f"codex app-server refused {method}: {reply['error'].get('message')}")
            return reply["result"]
        raise CodexTrustError("codex app-server closed early")

    try:
        call("initialize", {"clientInfo": {"name": "agents-hook-trust", "version": "1"}})
        send({"method": "initialized"})
        yield call
    except (BrokenPipeError, ValueError, KeyError) as error:
        raise CodexTrustError(f"codex app-server gave an unusable reply ({type(error).__name__})") from error
    finally:
        process.kill()
        process.communicate()


def _untrusted(call: Call, home: Path, command: str) -> dict[str, str]:
    """`{key: current hash}` of the generated hooks Codex would skip."""
    hooks_file = os.path.realpath(home / ".codex/hooks.json")
    return {hook["key"]: hook["currentHash"]
            for entry in call("hooks/list", {"cwds": [str(home)]})["data"] for hook in entry["hooks"]
            if hook.get("command") == command and os.path.realpath(hook["sourcePath"]) == hooks_file
            and hook["trustStatus"] in ("untrusted", "modified")}


def untrusted(home: Path, command: str) -> list[str]:
    """Keys of the generated hooks (those running exactly `command`) that Codex skips."""
    with _app_server(home) as call:
        return sorted(_untrusted(call, home, command))


def trust(home: Path, command: str) -> list[str]:
    """Trust the generated hooks in Codex and return the keys that were not trusted before."""
    with _app_server(home) as call:
        pending = _untrusted(call, home, command)
        if not pending:
            return []
        call("config/batchWrite", {"edits": [{
            "keyPath": "hooks.state", "mergeStrategy": "upsert",
            "value": {key: {"trusted_hash": current} for key, current in pending.items()},
        }]})
        if left := _untrusted(call, home, command):
            raise CodexTrustError(f"Codex still skips {len(left)} shared hooks")
    return sorted(pending)


def lapsed(home: Path) -> bool:
    """True when the config has fewer trust records for this hooks.json than it has hooks.

    Costs two small file reads, so it can run at every session start. It sees a renamed home or
    a lost record; a changed hook is trusted by the sync that changes it.
    """
    hooks_file = home / ".codex/hooks.json"
    try:
        groups = json.loads(hooks_file.read_bytes())["hooks"].values()
        expected = sum(len(group["hooks"]) for event in groups for group in event)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False  # Codex has no shared hooks here
    try:
        records = tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))["hooks"]["state"]
    except (OSError, ValueError, KeyError, TypeError):
        records = {}
    return sum(key.startswith(f"{hooks_file}:") for key in records) < expected
