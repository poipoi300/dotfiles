"""Thin Claude/Codex/Grok/Antigravity lifecycle adapter; stdout is reserved for protocol JSON.

Grok sends Claude's snake_case fields beside its own, with its own tool names. Antigravity sends
camelCase `toolCall` payloads and reads `decision`/`injectSteps` replies; it denies a tool call
when a PreToolUse hook prints `{}` or exits non-zero, and runs it normally when the hook prints
nothing, so the Antigravity adapter prints nothing unless it has a decision or context.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

# abspath, not resolve(): arcus links the files into $HOME, and ROOT must be ~/.agents
# (hooks/state and skills/ live there), not the dotfiles repository the links point into.
ROOT = Path(os.path.abspath(__file__)).parent.parent
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT / "usage"))

import behavior
import model_guard
import rust_cache_guard
import tmp_guard
import vcs_guard

# Copies of receipt_guard.RESPONSE_KEYS / ERROR_KEYS and _receipt_cmd runner heads (parity verified by tests)
# so ordinary non-test Bash hooks avoid importing receipt_guard.
_RECEIPT_RESPONSE_KEYS = ("tool_response", "toolResponse", "tool_result", "toolResult", "result", "response", "output")
_RECEIPT_ERROR_KEYS = ("error", "is_error", "isError")
_RECEIPT_RUNNER_TOKENS = frozenset({
    "pytest", "unittest", "cargo", "ruff", "mypy", "pyright", "basedpyright",
    "ty", "bun", "vitest", "jest", "tsc", "vue-tsc", "biome", "go", "zig",
})
_QUOTE_STRIP_TABLE = str.maketrans("", "", "'\"\\")


def _maybe_receipt_command(payload: dict) -> bool:
    tool_input = payload.get("tool_input")
    cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(cmd, str) or not cmd:
        return False
    # Strip quotes/backslashes so quoted or escaped runner names still match without triggering on ordinary quoted commands.
    return any(tok in _RECEIPT_RUNNER_TOKENS for tok in cmd.translate(_QUOTE_STRIP_TABLE).split())


def _pending_key_for_payload(payload: dict) -> str | None:
    """Compute the `.pending/<key>.json` filename hash matching `_receipt_store.pending_key` without importing it."""
    raw_id = payload.get("tool_use_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None
    session_id = (_first_non_empty_str(payload, "session_id", "sessionId") or "").strip()
    try:
        h = hashlib.sha256()
        for part in ("pending-v2", session_id, raw_id.strip()):
            h.update(part.encode("utf-8", errors="strict"))
            h.update(b"\0")
        return h.hexdigest()[:32]
    except UnicodeEncodeError:
        return None


def _has_pending_receipt(payload: dict) -> bool:
    key = _pending_key_for_payload(payload)
    if key is None:
        return False
    return (ROOT / "hooks" / "state" / "test-receipts" / ".pending" / f"{key}.json").is_file()


def _receipt_guard_pre(payload: dict) -> str | None:
    if payload.get("tool_name") != "Bash" or not _maybe_receipt_command(payload):
        return None
    # Lazy import keeps non-test Bash hooks free of receipt_guard startup cost; fail open if unlinked/broken.
    try:
        import receipt_guard
        return receipt_guard.guard(payload, ROOT / "hooks" / "state")
    except Exception:
        return None


def _receipt_guard_post(payload: dict, provider: str) -> None:
    if payload.get("tool_name") != "Bash":
        return
    if not _maybe_receipt_command(payload) and not _has_pending_receipt(payload):
        return
    # Lazy import keeps non-test Bash hooks free of receipt_guard startup cost; fail open if unlinked/broken.
    try:
        import receipt_guard
        receipt_guard.record(payload, ROOT / "hooks" / "state", provider=provider)
    except Exception:
        return

try:
    import app_router
except Exception:
    # A broken app router must never disable model_guard or vcs_guard.
    app_router = None

try:
    import denials
except Exception:
    denials = None  # missing until arcus links it, or broken; the guards must run either way

try:
    import budget  # usage/budget.py ships in the private module; the hooks work without it
except ImportError:
    budget = None


# Native tool names under the Claude names the shared guards and design hook check.
GROK_TOOLS = {
    "run_terminal_command": "Bash",
    "search_replace": "Edit",
    "hashline_edit": "Edit",
    "write": "Write",
    "spawn_subagent": "Task",
    "t3-code__delegate_task": "mcp__t3-code__delegate_task",
    "t3-code__t3_thread_launch": "mcp__t3-code__t3_thread_launch",
    "t3-code__create_threads": "mcp__t3-code__create_threads",
    "t3-code__t3_thread_send": "mcp__t3-code__t3_thread_send",
    "t3-code__t3_thread_configure": "mcp__t3-code__t3_thread_configure",
}
GROK_EVENTS = {
    "pre_tool_use": "PreToolUse",
    "post_tool_use": "PostToolUse",
    "stop": "Stop",
    "session_start": "SessionStart",
    "user_prompt_submit": "UserPromptSubmit",
}
ANTIGRAVITY_TOOLS = {
    "run_command": "Bash",
    "edit_file": "Edit",
    "write_file": "Write",
    "invoke_subagent": "invoke_subagent",
    "send_message": "send_message",
    "mcp_t3-code_delegate_task": "mcp__t3-code__delegate_task",
    "mcp_t3-code_t3_thread_launch": "mcp__t3-code__t3_thread_launch",
    "mcp_t3-code_create_threads": "mcp__t3-code__create_threads",
    "mcp_t3-code_t3_thread_send": "mcp__t3-code__t3_thread_send",
    "mcp_t3-code_t3_thread_configure": "mcp__t3-code__t3_thread_configure",
    **(app_router.ANTIGRAVITY_BROWSER_TOOL_MAP if app_router is not None else {}),
}
GROK_TRUNCATED = ("This shell command is too large for the hook to read whole, so it was not run. "
                  "Write long content to a file with the edit tools first, then run a shorter command.")
SESSION_BUDGET_REFRESH_SECONDS = 20 * 60
SESSION_BUDGET_RETENTION_SECONDS = 7 * 86400
SESSION_BUDGET_LOCK_STALE_SECONDS = 30
ANTIGRAVITY_DESIGN_RETENTION_SECONDS = 7 * 86400
ANTIGRAVITY_DESIGN_MAX_ITEMS = 16
ANTIGRAVITY_DESIGN_MAX_CHARS = 32_768
ANTIGRAVITY_DESIGN_LOCK_TIMEOUT_SECONDS = 2.0
# Mirrors the pinned pkg/impeccable-engine clean-file PostToolUse ack; re-check when bumping the engine pin.
ANTIGRAVITY_DESIGN_CLEAN_ACK = "No deterministic design-quality issues found"
DESIGN_HOOK_UNAVAILABLE = "Impeccable native hook unavailable; use the skill's manual detector fallback."


def _first_non_empty_str(mapping: dict, *keys: str) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def shell_directory(session: object, requested: object) -> object:
    """Where a shell call runs: its own directory argument, else the session's.

    Both CLIs report the session directory in the event and keep a shell call's own directory
    in its arguments; the route guard must judge the repository the command runs in."""
    if not isinstance(requested, str) or not requested.strip():
        return session
    path = requested[len("file://"):] if requested.startswith("file://") else requested
    path = os.path.expanduser(path)
    if not os.path.isabs(path) and isinstance(session, str) and session:
        path = os.path.join(session, path)
    return os.path.normpath(path)


def session_directory(provider: str) -> str | None:
    """The folder the agent's session started in, where T3 Code opens the thread's pull requests.

    Claude's hook ``cwd`` follows the agent's ``cd``; ``CLAUDE_PROJECT_DIR`` stays the folder the
    session started in. The other CLIs report their session folder as ``cwd``. Only Claude sets the
    variable, and a Codex started from a Claude hook would inherit it, so it is read for Claude alone."""
    if provider != "claude":
        return None
    directory = os.environ.get("CLAUDE_PROJECT_DIR", "")
    return directory if os.path.isabs(directory) else None


def canonical(provider: str, payload: dict) -> dict:
    """The payload in the Claude shape the shared guards and design hook read."""
    if provider == "grok":
        event = _first_non_empty_str(payload, "hook_event_name")
        if event is None:
            raw_event = _first_non_empty_str(payload, "hookEventName")
            event = GROK_EVENTS.get(raw_event, raw_event) if raw_event is not None else None
        raw_tool = _first_non_empty_str(payload, "tool_name", "toolName")
        tool = GROK_TOOLS.get(raw_tool, raw_tool) if raw_tool is not None else payload.get("tool_name")
        shaped = {**payload, "tool_name": tool}
        if event:
            shaped["hook_event_name"] = event
        if raw_tool and _first_non_empty_str(shaped, "toolName") is None:
            shaped["toolName"] = raw_tool
        session = _first_non_empty_str(payload, "session_id", "sessionId")
        if session:
            shaped["session_id"] = session
        tool_use_id = _first_non_empty_str(payload, "tool_use_id", "toolUseId")
        if tool_use_id:
            shaped["tool_use_id"] = tool_use_id
        raw_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else (
            payload.get("toolInput") if isinstance(payload.get("toolInput"), dict) else None
        )
        if tool == "Bash" and raw_input is not None:
            shaped["tool_input"] = dict(raw_input)
            shaped["cwd"] = shell_directory(payload.get("cwd"), raw_input.get("cwd"))
        elif tool in ("Edit", "Write") and raw_input is not None:
            copied = dict(raw_input)
            file_path = _first_non_empty_str(copied, "file_path", "filePath", "path")
            if file_path:
                copied["file_path"] = file_path
            shaped["tool_input"] = copied
        elif tool == "apply_patch" and raw_input is not None:
            copied = dict(raw_input)
            patch_text = _first_non_empty_str(copied, "command", "patch", "input")
            if patch_text:
                copied["command"] = patch_text
            shaped["tool_input"] = copied
        elif raw_input is not None and not isinstance(shaped.get("tool_input"), dict):
            shaped["tool_input"] = dict(raw_input)
        if event == "Stop":
            shaped["stop_hook_active"] = (
                payload.get("stop_hook_active") is True or payload.get("stopHookActive") is True
            )
        return shaped
    if provider != "antigravity":
        return payload
    call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
    tool = ANTIGRAVITY_TOOLS.get(call.get("name"), call.get("name"))
    workspace_paths = payload.get("workspacePaths")
    cwd = _first_non_empty_str(payload, "cwd")
    if cwd is None and isinstance(workspace_paths, list):
        cwd = next((item for item in workspace_paths if isinstance(item, str) and item.strip()), None)
    event = payload.get("hookEventName")
    result = {"hook_event_name": event, "cwd": cwd,
              "workspacePaths": workspace_paths,
              "session_id": payload.get("conversationId"), "model_name": payload.get("modelName"),
              "transcript_path": payload.get("transcriptPath"),
              "step_idx": payload.get("stepIdx"),
              "tool_use_id": call.get("id"),
              "last_user_input": payload.get("lastUserInput")}
    if tool == "Bash":
        bash_input: dict[str, object] = {"command": arguments.get("CommandLine")}
        if arguments.get("IsDaemon"):
            bash_input["run_in_background"] = True
        result.update(tool_name=tool, tool_input=bash_input,
                      cwd=shell_directory(cwd, arguments.get("Cwd")))
    elif tool in ("Edit", "Write"):
        copied = dict(arguments)
        file_path = _first_non_empty_str(copied, "Path", "file_path", "path")
        if file_path:
            copied["file_path"] = file_path
        result.update(tool_name=tool, tool_input=copied)
    elif tool is not None:
        result.update(tool_name=tool, tool_input=dict(arguments))
    if event == "Stop":
        result["stop_hook_active"] = payload.get("continuationActive") is True
    for resp_key in (*_RECEIPT_RESPONSE_KEYS, *_RECEIPT_ERROR_KEYS):
        if resp_key in payload:
            result[resp_key] = payload[resp_key]
    return result


def from_grok(payload: dict) -> bool:
    """Grok also runs the Claude registrations in ~/.claude/settings.json (its compatibility scan,
    kept on for project hooks). Grok has its own registration, so those runs do nothing."""
    return bool(os.environ.get("GROK_HOOK_EVENT")) or ("hookEventName" in payload and "hook_event_name" in payload)


GROK_USAGE_RETENTION_SECONDS = 7 * 86400
GROK_USAGE_LOCK_STALE_SECONDS = 30


def _grok_session_usage(payload: dict) -> str | None:
    """Inject the usage snapshot once per main Grok session on its first allowed PreToolUse.

    Grok discards additionalContext on SessionStart and UserPromptSubmit, and drops it on a
    PreToolUse deny; callers must invoke this only after every deny guard has passed.
    """
    if budget is None or os.environ.get("WPO_SESSION") or payload.get("subagentType"):
        return None
    session = payload.get("session_id") or payload.get("sessionId")
    if not isinstance(session, str) or not session:
        return None
    directory = ROOT / "hooks" / "state" / "grok-usage"
    key = hashlib.sha256(f"grok:{session}".encode()).hexdigest()[:24]
    marker = directory / f"{key}.json"
    if marker.exists():
        return None
    lock = directory / f"{key}.lock"
    descriptor = None
    for attempt in range(2):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            try:
                if attempt == 0 and time.time() - lock.stat().st_mtime > GROK_USAGE_LOCK_STALE_SECONDS:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            return None
        except OSError:
            return None
    if descriptor is None:
        return None
    try:
        os.close(descriptor)
        if marker.exists():
            return None
        try:
            context = budget.startup(payload.get("cwd") or str(Path.cwd()))
        except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
            context = ("Usage is UNKNOWN; native snapshot unavailable. Manual refresh: "
                       "python3 -I -B ~/.agents/usage/budget.py --refresh")
        # Write the session marker only after startup() finishes so a hook killed by timeout
        # retries on a later tool call instead of losing the snapshot for the whole session.
        try:
            now = time.time()
            marker_fd = os.open(marker, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(marker_fd, "w", encoding="utf-8") as stream:
                stream.write(json.dumps({"at": now}))
            cutoff = now - GROK_USAGE_RETENTION_SECONDS
            for entry in directory.iterdir():
                if entry not in (marker, lock) and entry.suffix in (".json", ".lock"):
                    try:
                        if entry.stat().st_mtime < cutoff:
                            entry.unlink(missing_ok=True)
                    except OSError:
                        continue
        except OSError:
            pass
        return context
    finally:
        lock.unlink(missing_ok=True)


def _session_budget_marker(provider: str, session: str) -> Path:
    directory = ROOT / "hooks" / "state" / "session-budget"
    key = hashlib.sha256(f"{provider}:{session}".encode()).hexdigest()[:24]
    return directory / f"{key}.json"


def _record_session_budget_seen(provider: str, payload: dict, now: float | None = None) -> None:
    session = payload.get("session_id") or payload.get("sessionId")
    if not isinstance(session, str) or not session:
        return
    stamp = time.time() if now is None else now
    marker = _session_budget_marker(provider, session)
    temporary = None
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=marker.parent, prefix=marker.name, suffix=".tmp")
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(json.dumps({"at": stamp}))
        os.chmod(temporary, 0o600)
        os.replace(temporary, marker)
        temporary = None
        cutoff = stamp - SESSION_BUDGET_RETENTION_SECONDS
        for entry in marker.parent.iterdir():
            if entry != marker and entry.suffix in (".json", ".lock"):
                try:
                    if entry.stat().st_mtime < cutoff:
                        entry.unlink(missing_ok=True)
                except OSError:
                    continue
    except OSError:
        pass
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _session_budget_is_fresh(marker: Path, now: float) -> bool:
    try:
        recorded = json.loads(marker.read_text(encoding="utf-8")).get("at") if marker.is_file() else None
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(recorded, (int, float)) and not isinstance(recorded, bool) and 0 <= now - recorded < SESSION_BUDGET_REFRESH_SECONDS


def _mid_session_budget(provider: str, payload: dict, *, require_delegation: bool = True) -> str | None:
    """Re-inject a refreshed budget/routing snapshot when the session's copy is stale."""
    if budget is None or os.environ.get("WPO_SESSION") or payload.get("subagentType"):
        return None
    if require_delegation and payload.get("tool_name") not in model_guard.DELEGATION_TOOLS:
        return None
    session = payload.get("session_id") or payload.get("sessionId")
    if not isinstance(session, str) or not session:
        return None
    now = time.time()
    marker = _session_budget_marker(provider, session)
    if _session_budget_is_fresh(marker, now):
        return None
    lock = marker.with_suffix(".lock")
    descriptor = None
    for attempt in range(2):
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            try:
                if attempt == 0 and time.time() - lock.stat().st_mtime > SESSION_BUDGET_LOCK_STALE_SECONDS:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            return None
        except OSError:
            return None
    if descriptor is None:
        return None
    try:
        os.close(descriptor)
        if _session_budget_is_fresh(marker, time.time()):
            return None
        try:
            context = budget.startup(payload.get("cwd") or str(Path.cwd()))
        except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
            return None
        _record_session_budget_seen(provider, payload, time.time())
        return context
    finally:
        lock.unlink(missing_ok=True)


def _deny_reply(provider: str, reason: str) -> dict:
    if provider == "antigravity":
        return {"decision": "deny", "reason": reason}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def _discard_guard(shaped: dict) -> dict | None:
    if shaped.get("tool_name") != "Bash":
        return None
    tool_input = shaped.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    try:
        if not isinstance(command, str) or not vcs_guard.may_discard(command):
            return None
        # Lazy import keeps other shell calls free of its startup cost; fail open if unlinked (arcus
        # links a new file only after the pull that brings it) or broken.
        import discard_guard
        return discard_guard.guard(shaped)
    except Exception:
        return None


def _safe_rbw_guard(shaped: dict) -> str | None:
    if app_router is None:
        return None
    try:
        return app_router.guard_secret_command(shaped)
    except Exception:
        return None


def _safe_route_prompt(provider: str, shaped: dict) -> str:
    if app_router is None:
        return ""
    try:
        return app_router.route_prompt(provider, shaped, ROOT)
    except Exception:
        return ""


def _safe_route_tool(provider: str, shaped: dict):
    if app_router is None:
        return None
    try:
        return app_router.route_tool(provider, shaped, ROOT)
    except Exception:
        return None


def _safe_report_denial(provider: str, payload: dict, output: dict) -> dict:
    """Log a denial and ask for feedback on it; a failure here must never turn it into an allow."""
    try:
        return denials.report(provider, payload, output, ROOT / "hooks" / "state")
    except Exception:
        return output


def _safe_heal_codex_trust() -> str | None:
    """A Claude session start restores Codex's trust in these hooks: Codex can't, it skips them."""
    try:
        import register
        return register.heal_codex_trust(ROOT.parent)
    except Exception:
        return None


def _append_additional_context(result: dict, event: str, *chunks: str | None) -> None:
    items = [chunk for chunk in chunks if chunk]
    if not items:
        return
    specific = result.setdefault("hookSpecificOutput", {"hookEventName": event})
    existing = specific.get("additionalContext")
    specific["additionalContext"] = "\n".join(filter(None, [existing, *items]))


def _run_design_hook(provider: str, shaped: dict) -> dict:
    """Record a local marker and run the Impeccable design hook with standard error handling."""
    # Recording failure must not suppress design feedback or startup context.
    try:
        behavior.record_marker(provider, shaped, ROOT / "hooks" / "state")
    except OSError:
        pass
    try:
        return behavior.design_hook(provider, shaped, ROOT)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"systemMessage": DESIGN_HOOK_UNAVAILABLE}


def _extract_design_context(output: dict, *, allow_stop_block: bool = False) -> str | None:
    specific = output.get("hookSpecificOutput")
    if isinstance(specific, dict):
        context = specific.get("additionalContext")
        if isinstance(context, str) and context.strip():
            return context
    if allow_stop_block and output.get("decision") == "block":
        reason = output.get("reason")
        if isinstance(reason, str) and reason.strip():
            return reason
    return None


def _antigravity_design_paths(session_id: str) -> tuple[Path, Path]:
    directory = ROOT / "hooks" / "state" / "antigravity-design"
    key = hashlib.sha256(f"antigravity:{session_id}".encode()).hexdigest()[:24]
    return directory, directory / f"{key}.json"


def _open_antigravity_design_dir(*, create: bool) -> int:
    """Open ROOT/hooks/state/antigravity-design without following symlinks on its managed segments."""
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    uid = os.getuid()
    if create:
        (ROOT / "hooks").mkdir(parents=True, exist_ok=True)
    parent_fd = os.open(ROOT / "hooks", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for index, part in enumerate(("state", "antigravity-design")):
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
            child_fd = os.open(part, dir_flags, dir_fd=parent_fd)
            try:
                info = os.fstat(child_fd)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
                    raise OSError("Refusing untrusted Antigravity design queue directory")
                if index == 1:
                    os.fchmod(child_fd, 0o700)
            except BaseException:
                os.close(child_fd)
                raise
            os.close(parent_fd)
            parent_fd = child_fd
        return parent_fd
    except BaseException:
        os.close(parent_fd)
        raise


@contextmanager
def _antigravity_design_lock(*, create: bool):
    """Open the private queue directory and hold flock on its persistent, never-unlinked lock file."""
    dir_fd = _open_antigravity_design_dir(create=create)
    lock_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    lock_fd = None
    try:
        lock_fd = os.open("queue.lock", lock_flags, 0o600, dir_fd=dir_fd)
        info = os.fstat(lock_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("Refusing untrusted Antigravity design queue lock")
        os.fchmod(lock_fd, 0o600)
        deadline = time.monotonic() + ANTIGRAVITY_DESIGN_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out acquiring Antigravity design queue lock") from None
                time.sleep(0.02)
        try:
            yield dir_fd
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(dir_fd)


def _read_antigravity_design_items(dir_fd: int, filename: str) -> list[dict[str, str]]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return []
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return []
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            data = json.loads(stream.read())
    except (OSError, ValueError):
        return []
    finally:
        if fd >= 0:
            os.close(fd)
    raw_items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        return []
    valid: list[dict[str, str]] = []
    for item in raw_items:
        if (isinstance(item, dict)
                and item.get("kind") in ("finding", "ack", "hint")
                and isinstance(item.get("text"), str)
                and item["text"].strip()):
            valid.append({"kind": item["kind"], "text": item["text"]})
    return valid


def _enqueue_antigravity_design(session_id: object, text: str, *, kind: str | None = None) -> None:
    """Persist per-edit design feedback, or a playbook hint, for delivery on the next Antigravity PreInvocation."""
    if not isinstance(session_id, str) or not session_id.strip() or not text.strip():
        return
    _, queue_path = _antigravity_design_paths(session_id)
    filename = queue_path.name
    kind = kind or ("ack" if ANTIGRAVITY_DESIGN_CLEAN_ACK in text else "finding")
    with _antigravity_design_lock(create=True) as dir_fd:
        try:
            existing = os.lstat(filename, dir_fd=dir_fd)
            if not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
                return
        except FileNotFoundError:
            pass
        items = _read_antigravity_design_items(dir_fd, filename)
        entry = {"kind": kind, "text": text}
        if entry not in items:
            items.append(entry)
        while len(items) > ANTIGRAVITY_DESIGN_MAX_ITEMS or (
                len(items) > 1 and sum(len(item["text"]) for item in items) > ANTIGRAVITY_DESIGN_MAX_CHARS):
            # The oldest feedback goes first: a hint is short and is never sent again.
            items.pop(next((index for index, item in enumerate(items) if item["kind"] != "hint"), 0))
        temp_name = f".{filename}.{uuid.uuid4().hex[:8]}.tmp"
        temp_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        temp_created = False
        try:
            fd = os.open(temp_name, temp_flags, 0o600, dir_fd=dir_fd)
            temp_created = True
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps({"version": 1, "items": items}))
            os.replace(temp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            temp_created = False
            cutoff = time.time() - ANTIGRAVITY_DESIGN_RETENTION_SECONDS
            for entry_name in os.listdir(dir_fd):
                if entry_name == filename or not entry_name.endswith(".json"):
                    continue
                try:
                    st = os.lstat(entry_name, dir_fd=dir_fd)
                    if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                        os.unlink(entry_name, dir_fd=dir_fd)
                except OSError:
                    continue
        finally:
            if temp_created:
                try:
                    os.unlink(temp_name, dir_fd=dir_fd)
                except OSError:
                    pass


def _drain_antigravity_design(session_id: object) -> list[dict[str, str]]:
    """Atomically read and clear queued Antigravity design feedback for this conversation."""
    if not isinstance(session_id, str) or not session_id.strip():
        return []
    _, queue_path = _antigravity_design_paths(session_id)
    if not queue_path.exists() and not queue_path.is_symlink():
        return []
    filename = queue_path.name
    try:
        with _antigravity_design_lock(create=False) as dir_fd:
            try:
                existing = os.lstat(filename, dir_fd=dir_fd)
            except FileNotFoundError:
                return []
            if not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
                return []
            items = _read_antigravity_design_items(dir_fd, filename)
            try:
                os.unlink(filename, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            return items
    except FileNotFoundError:
        return []


def dispatch_grok(payload: dict) -> dict:
    """Route and model guards, RTK for the shell, one-shot usage context, post-PR reminder, and Impeccable design feedback."""
    shaped = canonical("grok", payload)
    event = shaped.get("hook_event_name")
    if event == "PreToolUse":
        # Model names are short and Grok never cuts a string under 4 KiB, so this guard sees them.
        denied = model_guard.guard(shaped)
        if denied:
            return denied
        if shaped.get("tool_name") == "Bash" and payload.get("toolInputTruncated") is True:
            # Grok cuts the long strings of a large input but runs the whole command, so the
            # route guard cannot see the end of it.
            return _deny_reply("grok", GROK_TRUNCATED)
        try:
            denied = vcs_guard.guard(shaped)
        except Exception:
            denied = None
        denied = denied or _discard_guard(shaped)
        if denied:
            return denied
        rbw_denied = _safe_rbw_guard(shaped)
        if rbw_denied:
            return _deny_reply("grok", rbw_denied)
        receipt_denied = _receipt_guard_pre(shaped)
        if receipt_denied:
            return _deny_reply("grok", receipt_denied)
        # Rewrite only an input Grok reports as whole.
        result = behavior.rewrite_shell(shaped) if payload.get("toolInputTruncated") is False else {}
        context = _grok_session_usage(payload)
        if context:
            _record_session_budget_seen("grok", payload)
        else:
            context = _mid_session_budget("grok", shaped)
        _append_additional_context(result, "PreToolUse", context)
        return result
    if event == "PostToolUse":
        if shaped.get("tool_name") == "Bash":
            _receipt_guard_post(shaped, "grok")
            return vcs_guard.remind(shaped) or {}
        if shaped.get("tool_name") in ("Edit", "Write", "apply_patch"):
            if any(payload.get(k) for k in _RECEIPT_ERROR_KEYS):
                return {}
            return _run_design_hook("grok", shaped)
        return {}
    if event == "Stop":
        if payload.get("subagentType") or payload.get("subagent_type"):
            return {}
        reason = payload.get("reason")
        if isinstance(reason, str) and reason and reason != "end_turn":
            return {}
        output = _run_design_hook("grok", shaped)
        if shaped.get("stop_hook_active"):
            return {}
        return output
    return {}


def dispatch_antigravity(payload: dict) -> dict:
    """Route and model guards, app routing, usage context, and Impeccable design feedback in Antigravity's reply format."""
    shaped = canonical("antigravity", payload)
    event = shaped.get("hook_event_name")
    if event == "PreToolUse":
        denied = model_guard.guard(shaped)
        if not denied:
            try:
                denied = vcs_guard.guard(shaped)
            except Exception:
                denied = None
        denied = denied or _discard_guard(shaped)
        if denied:
            reason = denied["hookSpecificOutput"].get("permissionDecisionReason", "Denied by ~/.agents hooks.")
            return _deny_reply("antigravity", reason)
        rbw_denied = _safe_rbw_guard(shaped)
        if rbw_denied:
            return _deny_reply("antigravity", rbw_denied)
        receipt_denied = _receipt_guard_pre(shaped)
        if receipt_denied:
            return _deny_reply("antigravity", receipt_denied)
        routed = _safe_route_tool("antigravity", shaped)
        if routed is not None and routed.should_deny and routed.context:
            return _deny_reply("antigravity", routed.context)
        if routed is not None and routed.context:
            # This event can only refuse a call, so the hint waits for the agent's next step.
            try:
                _enqueue_antigravity_design(shaped.get("session_id"), routed.context, kind="hint")
            except (OSError, TimeoutError, ValueError):
                pass
        return {}
    if event == "PostToolUse":
        if shaped.get("tool_name") == "Bash":
            _receipt_guard_post(shaped, "antigravity")
            return {}
        if shaped.get("tool_name") in ("Edit", "Write") and not payload.get("error"):
            output = _run_design_hook("antigravity", shaped)
            context = _extract_design_context(output)
            if context:
                try:
                    _enqueue_antigravity_design(shaped.get("session_id"), context)
                except (OSError, TimeoutError, ValueError):
                    pass
        # Antigravity PostToolUse only supports overwriteResult (which replaces tool output);
        # print nothing so the edit result stays intact and PreInvocation delivers queued findings.
        return {}
    if event == "SessionStart" and budget is not None and not os.environ.get("WPO_SESSION"):
        try:
            context = budget.startup(shaped.get("cwd") or str(Path.cwd()))
            _record_session_budget_seen("antigravity", shaped)
        except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
            context = ("Usage is UNKNOWN; native snapshot unavailable. Manual refresh: "
                       "python3 -I -B ~/.agents/usage/budget.py --refresh")
        if context:
            return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
    if event == "PreInvocation":
        messages: list[str] = []
        try:
            budget_ctx = _mid_session_budget("antigravity", shaped, require_delegation=False)
        except Exception:
            budget_ctx = None
        if budget_ctx:
            messages.append(budget_ctx)
        router_ctx = _safe_route_prompt("antigravity", shaped)
        if router_ctx:
            messages.append(router_ctx)
        try:
            drained = _drain_antigravity_design(shaped.get("session_id"))
        except (OSError, TimeoutError, ValueError):
            drained = []
        if drained:
            messages.append("\n\n".join(item["text"] for item in drained))
        if messages:
            return {"injectSteps": [{"systemMessage": {"systemMessage": msg}} for msg in messages]}
    if event == "Stop":
        # Always drain and clear queued per-edit items so aborted turns never leak into later prompts.
        try:
            drained = _drain_antigravity_design(shaped.get("session_id"))
        except (OSError, TimeoutError, ValueError):
            drained = []
        if payload.get("error"):
            return {}
        termination = payload.get("terminationReason")
        if isinstance(termination, str) and termination and termination != "NO_TOOL_CALL":
            return {}
        output = _run_design_hook("antigravity", shaped)
        if shaped.get("stop_hook_active"):
            return {}
        findings = [item["text"] for item in drained if item["kind"] == "finding"]
        stop_finding = _extract_design_context(output, allow_stop_block=True)
        if stop_finding and ANTIGRAVITY_DESIGN_CLEAN_ACK not in stop_finding and stop_finding not in findings:
            findings.append(stop_finding)
        if findings:
            return {"decision": "continue", "reason": "\n\n".join(findings)}
        return {}
    return {}


def dispatch(provider: str, payload: dict) -> dict:
    if (payload.get("hook_event_name") or payload.get("hookEventName")) == "PreToolUse":
        # Before the shell call runs: a full /tmp or home disk breaks every harness.
        tmp_guard.check(ROOT / "hooks" / "state")
        rust_cache_guard.check(ROOT / "hooks" / "state")
    if provider == "grok":
        return dispatch_grok(payload)
    if provider == "antigravity":
        return dispatch_antigravity(payload)
    if from_grok(payload):
        return {}
    event = payload.get("hook_event_name")
    if event == "UserPromptSubmit":
        router_ctx = _safe_route_prompt(provider, payload)
        if not router_ctx:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": router_ctx}}
    if event == "PreToolUse":
        denied = model_guard.guard(payload)
        if denied:
            return denied
        # The git guards run for both providers. A deny wins; Codex still rewrites what it allows.
        try:
            denied = vcs_guard.guard(payload, session_dir=session_directory(provider))
        except Exception:
            denied = None
        denied = denied or _discard_guard(payload)
        if denied:
            return denied
        rbw_denied = _safe_rbw_guard(payload)
        if rbw_denied:
            return _deny_reply(provider, rbw_denied)
        receipt_denied = _receipt_guard_pre(payload)
        if receipt_denied:
            return _deny_reply(provider, receipt_denied)
        result = behavior.rewrite_shell(payload) if provider == "codex" else {}
        routed = _safe_route_tool(provider, payload)
        if routed is not None and routed.should_deny and routed.context:
            # Never carry RTK updatedInput on a denied tool call.
            return _deny_reply(provider, routed.context)
        non_blocking_router = routed.context if (routed is not None and routed.context and not routed.should_deny) else None
        context = _mid_session_budget(provider, payload)
        _append_additional_context(result, "PreToolUse", non_blocking_router, context)
        return result
    if event not in ("SessionStart", "PostToolUse", "PostToolUseFailure", "Stop"):
        return {}
    if event == "PostToolUseFailure":
        if payload.get("tool_name") == "Bash":
            _receipt_guard_post(payload, provider)
        return {}
    if event == "SessionStart" and payload.get("source") in ("compact", "clear") and app_router is not None:
        try:
            app_router.reset_session(provider, payload, ROOT)
        except Exception:
            pass
    # Bash is registered only for receipt recording and route reminders; design feedback is for file edits.
    if event == "PostToolUse" and payload.get("tool_name") == "Bash":
        _receipt_guard_post(payload, provider)
        return vcs_guard.remind(payload) or {}
    output = _run_design_hook(provider, payload)
    if event == "SessionStart" and provider == "claude":
        _append_additional_context(output, event, _safe_heal_codex_trust())
    if event == "SessionStart" and budget is not None and not os.environ.get("WPO_SESSION"):
        try:
            context = budget.startup(payload.get("cwd") or str(Path.cwd()))
            _record_session_budget_seen(provider, payload)
        except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
            context = ("Usage is UNKNOWN; native snapshot unavailable. Manual refresh: "
                       "python3 -I -B ~/.agents/usage/budget.py --refresh")
        specific = output.setdefault("hookSpecificOutput", {"hookEventName": event})
        specific["additionalContext"] = "\n".join(filter(None, [specific.get("additionalContext"), context]))
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("claude", "codex", "grok", "antigravity"))
    arguments = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            raise TypeError("Hook payload must be an object")
        output = dispatch(arguments.provider, payload)
        output = _safe_report_denial(arguments.provider, payload, output)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.TimeoutExpired):
        # Never echo payloads, provider logs, exception strings, or credentials.
        output = {"systemMessage": "Shared native hook unavailable; usage is unknown and automatic design feedback may be missing."}
        if arguments.provider == "antigravity":
            output = {}  # a reply without a decision would deny the tool call
    if arguments.provider == "antigravity" and not output:
        return  # no reply: Antigravity's own permission flow decides
    print(json.dumps(output, ensure_ascii=True))


if __name__ == "__main__":
    main()
