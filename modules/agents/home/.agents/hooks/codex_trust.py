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
import re
import select
import signal
import subprocess
import sys
import time
import tomllib

sys.path.insert(0, str(Path(os.path.abspath(__file__)).parent.parent))
from sync import SyncError

TIMEOUT_SECONDS = 8.0
Call = Callable[[str, dict], dict]
Handlers = dict[str, list[dict]]  # hooks.json's `hooks` object: event -> groups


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
    if not (home / ".codex/hooks.json").is_file():
        raise CodexMissing("Codex has no hooks here")
    environment = {**os.environ, "HOME": str(home), "CODEX_HOME": str(home / ".codex")}
    process = subprocess.Popen([str(executable), "app-server"], cwd=home, env=environment, start_new_session=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + TIMEOUT_SECONDS
    pending = b""
    sent = 0

    def send(message: dict) -> None:
        process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        process.stdin.flush()

    def next_line() -> bytes:
        nonlocal pending
        while b"\n" not in pending:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                raise CodexTrustError("codex app-server did not answer in time")
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                raise CodexTrustError("codex app-server closed early")
            pending += chunk
        line, _, pending = pending.partition(b"\n")
        return line

    def call(method: str, params: dict) -> dict:
        nonlocal sent
        sent += 1
        send({"id": sent, "method": method, "params": params})
        while True:
            reply = json.loads(next_line())
            if time.monotonic() > deadline:
                raise CodexTrustError("codex app-server did not answer in time")
            if reply.get("id") != sent:
                continue  # a notification
            if "error" in reply:
                raise CodexTrustError(f"codex app-server refused {method}: {reply['error'].get('message')}")
            return reply["result"]

    try:
        call("initialize", {"clientInfo": {"name": "agents-hook-trust", "version": "1"}})
        send({"method": "initialized"})
        yield call
    except (BrokenPipeError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise CodexTrustError(f"codex app-server gave an unusable reply ({type(error).__name__})") from error
    finally:
        # The group too: a child of Codex holding stdout open must neither linger nor block this.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.stdout.close()
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        process.wait(timeout=5)


def _identity(event: str, matcher: str | None, handler: dict) -> tuple:
    return (event[0].lower() + event[1:], matcher, handler["command"], handler["timeout"], handler.get("async", False))


def _untrusted(call: Call, home: Path, generated: Handlers) -> dict[str, str]:
    """`{key: current hash}` of the generated hooks Codex would skip.

    An entry counts only if everything that decides what it does is as generated: one with the same
    command but another matcher, or made asynchronous, is somebody's edit.
    """
    hooks_file = os.path.realpath(home / ".codex/hooks.json")
    expected = {_identity(event, group.get("matcher"), handler)
                for event, groups in generated.items() for group in groups for handler in group["hooks"]}
    loaded, skipped = set(), {}
    for entry in call("hooks/list", {"cwds": [str(home)]})["data"]:
        if entry.get("errors"):
            raise CodexTrustError(f"Codex could not load its hooks: {entry['errors'][0].get('message')}")
        for hook in entry["hooks"]:
            if (hook["source"], hook.get("pluginId"), hook["handlerType"]) != ("user", None, "command"):
                continue
            identity = (hook["eventName"], hook.get("matcher"), hook["command"], hook["timeoutSec"], hook.get("async", False))
            if os.path.realpath(hook["sourcePath"]) != hooks_file or identity not in expected:
                continue
            loaded.add(identity)
            if hook["trustStatus"] in ("untrusted", "modified"):
                skipped[hook["key"]] = hook["currentHash"]
    if missing := expected - loaded:
        raise CodexTrustError(f"Codex did not load {len(missing)} of {len(expected)} shared hooks (hooks turned off in "
                              "its config, or hooks.json edited)")
    return skipped


def untrusted(home: Path, generated: Handlers) -> list[str]:
    """Keys of the generated hooks that Codex skips."""
    with _app_server(home) as call:
        return sorted(_untrusted(call, home, generated))


def trust(home: Path, generated: Handlers) -> list[str]:
    """Trust the generated hooks in Codex and return the keys that were not trusted before."""
    with _app_server(home) as call:
        pending = _untrusted(call, home, generated)
        if not pending:
            return []
        call("config/batchWrite", {"edits": [{
            "keyPath": "hooks.state", "mergeStrategy": "upsert",
            "value": {key: {"trusted_hash": current} for key, current in pending.items()},
        }]})
        if left := _untrusted(call, home, generated):
            raise CodexTrustError(f"Codex still skips {len(left)} shared hooks")
    return sorted(pending)


def lapsed(home: Path, command: str) -> bool:
    """True when a hook in hooks.json that runs exactly `command` has no trust record.

    Costs two small file reads, so it can run at every session start. It sees a renamed home or
    a lost record; a changed hook is trusted by the sync that changes it.
    """
    # Codex keys the record by the resolved folder, the snake-case event, and the hook's position.
    folder = Path(os.path.realpath(home / ".codex"))
    try:
        keys = {f"{folder / 'hooks.json'}:{re.sub(r'(?<!^)(?=[A-Z])', '_', event).lower()}:{position}:{index}"
                for event, groups in json.loads((folder / "hooks.json").read_bytes())["hooks"].items()
                for position, group in enumerate(groups) for index, handler in enumerate(group["hooks"])
                if handler.get("command") == command}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False  # Codex has no shared hooks here
    try:
        records = tomllib.loads((folder / "config.toml").read_text(encoding="utf-8"))["hooks"]["state"]
    except (OSError, ValueError, KeyError, TypeError):
        records = {}
    return not keys <= set(records)
