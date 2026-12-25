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
    deadline = time.monotonic() + TIMEOUT_SECONDS
    pending = b""
    sent = 0

    def send(message: dict) -> None:
        process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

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
        process = subprocess.Popen([str(executable), "app-server"], cwd=home, env=environment, start_new_session=True,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        try:
            call("initialize", {"clientInfo": {"name": "agents-hook-trust", "version": "1"}})
            send({"method": "initialized"})
            yield call
        finally:
            # The group too: a child of Codex holding stdout open must neither linger nor block this.
            os.killpg(process.pid, signal.SIGKILL)  # not reaped yet, so the group still exists
            process.stdin.close()
            process.stdout.close()
            process.wait(timeout=5)
    except CodexTrustError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
        # One kind of error, because callers must treat all of them as "not trusted" and carry on.
        raise CodexTrustError(f"codex app-server failed ({type(error).__name__}: {error})") from error


def _generated_keys(home: Path, generated: Handlers) -> tuple[set[str], int]:
    """The keys Codex gives the generated hooks in hooks.json, and how many of them the file lacks.

    A hook counts only if its whole entry is as generated, and once: an entry with any field edited or
    added, or an extra copy, is somebody else's.
    """
    def entries(hooks: Handlers) -> Iterator[tuple[tuple, str]]:
        for event, groups in hooks.items():
            for position, group in enumerate(groups):
                rest = {name: value for name, value in group.items() if name != "hooks"}
                for index, handler in enumerate(group["hooks"]):
                    # Codex keys a hook by the file in its resolved folder, the snake-case event, and its position.
                    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
                    yield (event, rest, handler), f"{path}:{snake}:{position}:{index}"

    path = Path(os.path.realpath(home / ".codex")) / "hooks.json"
    missing = [entry for entry, _ in entries(generated)]
    keys = set()
    try:
        for entry, key in entries(json.loads(path.read_bytes())["hooks"]):
            if entry in missing:
                missing.remove(entry)
                keys.add(key)
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise CodexTrustError(f"{path} is not usable ({type(error).__name__})") from error
    return keys, len(missing)


def _untrusted(call: Call, home: Path, generated: Handlers) -> dict[str, str]:
    """`{key: current hash}` of the generated hooks Codex would skip."""
    keys, missing = _generated_keys(home, generated)
    if missing:
        raise CodexTrustError(f"{missing} generated hooks are edited in or missing from hooks.json")
    loaded = {}
    for entry in call("hooks/list", {"cwds": [str(home)]})["data"]:
        if entry.get("errors"):
            raise CodexTrustError(f"Codex could not load its hooks: {entry['errors'][0].get('message')}")
        loaded |= {hook["key"]: hook for hook in entry["hooks"] if hook["key"] in keys}
    if len(loaded) < len(keys):
        raise CodexTrustError(f"Codex did not load {len(keys) - len(loaded)} of {len(keys)} shared hooks (are hooks "
                              "turned off in its config?)")
    return {key: hook["currentHash"] for key, hook in loaded.items() if hook["trustStatus"] in ("untrusted", "modified")}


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


def lapsed(home: Path, generated: Handlers) -> bool:
    """True when a generated hook in hooks.json has no trust record.

    Costs two small file reads, so it can run at every session start. It sees a renamed home or
    a lost record; a changed hook is trusted by the sync that changes it.
    """
    try:
        keys, _ = _generated_keys(home, generated)
    except OSError:
        return False  # Codex has no shared hooks here, or `register.py check` has to report them
    try:
        records = tomllib.loads((home / ".codex/config.toml").read_text(encoding="utf-8"))["hooks"]["state"]
        return not all(records.get(key, {}).get("trusted_hash") for key in keys)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return bool(keys)
