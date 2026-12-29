"""Test helper: plant a synthetic secret, then find any trace of it in what a script emits."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from dataclasses import dataclass
import json
from pathlib import Path
import re
import secrets
import string
import sys

_ALPHANUMERIC = string.ascii_letters + string.digits
_RUN = 12
# Pieces this long are random enough that a match is a leak, not a coincidence.
_RAW_PIECE = 8
_ENCODED_PIECE = 12

_RECORDER = """#!{python} -IB
import json, os, sys
stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
files = {{arg: open(arg, encoding="utf-8", errors="replace").read() for arg in sys.argv[1:] if os.path.isfile(arg)}}
call = json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ), "stdin": stdin, "files": files}})
with open({log!r}, "a", encoding="utf-8") as log:
    log.write(call + "\\n")
if {echo!r}:
    print(call, file=sys.stderr)
sys.exit({status!r})
"""


def canary() -> str:
    """Return a new one-line synthetic secret, with characters that shells, URLs and JSON escape."""
    first, last = ("".join(secrets.choice(_ALPHANUMERIC) for _ in range(_RUN)) for _ in range(2))
    return f"{first} \"/é&'${last}"


def _windows(text: str, size: int) -> set[str]:
    return {text[start:start + size] for start in range(len(text) - size + 1)}


def _traces(secret: str) -> dict[str, set[str]]:
    data = secret.encode()
    # Escaping only touches the characters between alphanumeric runs, so the runs find every escaped form.
    raw = {piece for run in re.findall(r"[A-Za-z0-9]+", secret) for piece in _windows(run, _RAW_PIECE)}
    if not raw:
        raise ValueError("Use canary(): this value is too short or too regular to search for.")
    # Text before the secret shifts base64 by zero to two bytes; the last group also depends on what follows.
    encoded = {piece for shift in range(3)
               for piece in _windows(base64.b64encode(data[shift:]).decode()[:-4], _ENCODED_PIECE)}
    return {"plain": raw, "base64": encoded, "hex": _windows(data.hex(), 2 * _RAW_PIECE)}


def _texts(name: str, source: object) -> Iterator[tuple[str, str]]:
    if isinstance(source, Path):
        if not source.exists():
            raise FileNotFoundError(f"Nothing to search at {source}.")
        for path in sorted(source.rglob("*")) if source.is_dir() else [source]:
            yield f"{name}: {path.name} (name)", path.name
            if path.is_file():
                yield f"{name}: {path.name}", path.read_bytes().decode("utf-8", "replace")
    elif isinstance(source, bytes):
        yield name, source.decode("utf-8", "replace")
    elif isinstance(source, str):
        yield name, source
    else:
        yield name, json.dumps(source, ensure_ascii=False)


def find(secret: str, **sources: object) -> list[str]:
    """Return where ``secret`` shows up, whole or in part, plain, escaped, base64 or hex.

    Each source is text, bytes, a value JSON can hold, or a ``Path`` to a file or folder to search. A path
    given as ``str`` is searched as text, so wrap it in ``Path``. The result names the source and encoding and never holds the secret, so a failing test can print it.
    """
    traces = _traces(secret)
    found = []
    for name, source in sources.items():
        for place, text in _texts(name, source):
            forms = {"plain": text, "base64": text.translate(str.maketrans("-_", "+/")), "hex": text.lower()}
            found += [f"{place} ({form})" for form, pieces in traces.items()
                      if any(piece in forms[form] for piece in pieces)]
    return found


@dataclass(frozen=True)
class Recorder:
    """A stand-in program that logs how it was called."""

    program: Path
    log: Path

    def calls(self) -> list[dict]:
        """Return each call's ``argv`` (without the program), ``env``, ``stdin`` and ``files``, oldest first.

        ``files`` maps each argument that names a file to what the file held during the call.
        """
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []


def recorder(folder: Path, name: str, *, status: int = 0, echo: bool = False) -> Recorder:
    """Write a program called ``name`` to ``folder`` that records its calls and exits with ``status``.

    With ``echo`` it repeats all of that on stderr, as a careless program would. Its log
    holds what it was given, so keep ``folder`` out of the folders passed to ``find``.
    """
    program, log = folder / name, folder / f"{name}.calls.jsonl"
    program.write_text(_RECORDER.format(python=sys.executable, log=str(log), echo=echo, status=status), encoding="utf-8")
    program.chmod(0o700)
    return Recorder(program, log)
