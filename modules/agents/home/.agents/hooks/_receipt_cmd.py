"""Strict positive-allowlist shell command parser and canonicalizer for receipt_guard."""

from __future__ import annotations

import hashlib
import math
import os
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

MAX_SEGMENTS = 4
MAX_INPUT_CHARS = 8192
MAX_CANONICAL_CMD_CHARS = 240
MAX_MODULE_DEPTH = 32

FORCE_RERUN_VAR = "AGENTS_FORCE_RERUN"
TTL_ENV_VAR = "AGENTS_TEST_RECEIPT_TTL"
TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})

INT_STR_RE = re.compile(r"^-?\d+$")
TIMEOUT_DUR_RE = re.compile(r"^(?:\d+(?:\.\d+)?|\.\d+)[smhd]?$")
ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
PYTHON_NAME_RE = re.compile(r"^python(?:3(?:\.\d+)?)?$")
ENV_HASH_RE = re.compile(r"^(?:default|[0-9a-f]{16})$")

# Disallowed anywhere in raw command text or stored single-line strings:
# C0/DEL/C1 controls, Unicode line/paragraph separators, bidi marks/overrides/isolates, and lone UTF-16 surrogates.
SHELL_DISALLOWED_SUBSTRINGS = ("\n", "\r", "\0", "`", "$(", "${", ";", "|", ">", "<")
DISALLOWED_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069\ud800-\udfff]"
)
# Disallowed outside quotes (unspaced `&`, comments `#`, brace/subshell/var/tilde expansion, shell path globs).
UNQUOTED_DISALLOWED_CHARS = frozenset({"&", "#", "{", "}", "(", ")", "$", "*", "?", "[", "]", "~"})
GLOB_CHARS = frozenset({"*", "?", "[", "]"})

ENV_HASH_PREFIXES = (
    "RUST", "CARGO_", "NEXTEST_", "PYTEST_", "PYTHON", "UV_", "NODE_", "BUN_",
    "GO", "CGO_", "CC", "CXX", "CFLAGS", "CXXFLAGS", "LDFLAGS", "TEST_",
)
ENV_HASH_EXACT = frozenset({"CI", "TZ", "LC_ALL", "LANG", "NDEBUG"})
DANGEROUS_ENV_VARS = frozenset({
    "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
    "PATH", "BASH_ENV", "ENV", "PYTHONSTARTUP", "NODE_OPTIONS",
    "RUSTC_WRAPPER", "RUSTC", "CARGO", "GIT_DIR", "GIT_WORK_TREE",
})

# Only synchronous --scope systemd-run with resource-cap properties (inherits caller cwd).
SYSTEMD_BOOL_FLAGS = frozenset({"--user", "--scope", "-q", "--quiet", "--collect"})
SYSTEMD_VALUE_FLAGS = frozenset({"-p", "--property", "--unit", "--description"})
SYSTEMD_SAFE_PROP_PREFIXES = ("MemoryMax=", "MemorySwapMax=", "CPUQuota=", "TasksMax=", "IOWeight=", "Nice=")
AGENT_JOB_MEM_RE = re.compile(r"^(\d+(?:\.\d+)?)([MG])i?B?$", re.IGNORECASE)
AGENT_JOB_WAIT_RE = re.compile(r"^(?:\d+(?:\.\d+)?)[smh]?$")
UV_RUN_BOOL_FLAGS = frozenset({"--frozen", "--offline", "--no-sync", "--locked", "-q", "--quiet"})

CARGO_COMMON_BOOL = frozenset({
    "--workspace", "--all", "--locked", "--offline", "--frozen", "--release",
    "--all-features", "--no-default-features", "--quiet", "-q", "--verbose", "-v",
    "--no-fail-fast", "--all-targets", "--lib", "--bins", "--tests", "--benches",
    "--examples", "--doc", "--no-run",
})
CARGO_COMMON_VAL = frozenset({
    "-p", "--package", "-F", "--features", "--bin", "--test", "--bench", "--example",
    "--profile", "--target", "-j", "--jobs", "--color",
})
CARGO_NEXTEST_EXTRA_VAL = frozenset({
    "-E", "--filter-expr", "--status-level", "--final-status-level",
    "--retries", "--test-threads", "--no-tests",
})
CARGO_TEST_POST_BOOL = frozenset({"--exact", "--nocapture", "--show-output", "--quiet", "-q", "--ignored", "--include-ignored"})
CARGO_TEST_POST_VAL = frozenset({"--test-threads", "--skip"})
CARGO_RUNNER_PREFIXES = {
    "cargo-test": ("cargo", "test"),
    "cargo-nextest": ("cargo", "nextest", "run"),
    "cargo-check": ("cargo", "check"),
    "cargo-clippy": ("cargo", "clippy"),
    "cargo-fmt": ("cargo", "fmt"),
}
CARGO_TARGET_DIRS = {
    "--test": "tests",
    "--bench": "benches",
    "--example": "examples",
    "--bin": "src/bin",
}


def is_clean_single_line(val: object, *, max_chars: int | None = None, allow_empty: bool = False) -> bool:
    if not isinstance(val, str):
        return False
    if not allow_empty and not val:
        return False
    if val != val.strip():
        return False
    if DISALLOWED_CONTROL_RE.search(val):
        return False
    if max_chars is not None and len(val) > max_chars:
        return False
    return True


def as_finite_non_negative(val: object, *, max_val: float | None = None) -> float | None:
    """Return finite non-negative float (<= max_val if set), rejecting bools and overflow."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        num = float(val)
    except OverflowError:
        return None
    if not math.isfinite(num) or num < 0.0:
        return None
    if max_val is not None and num > max_val:
        return None
    return num


@dataclass(frozen=True)
class _RunnerSpec:
    runner: str
    bool_flags: frozenset[str] = frozenset()
    val_flags: frozenset[str] = frozenset()
    rel_path_val_flags: frozenset[str] = frozenset()
    no_equals_val_flags: frozenset[str] = frozenset()
    no_path_sep_val_flags: frozenset[str] = frozenset()
    module_val_flags: frozenset[str] = frozenset()
    required_bool: str | None = None
    allow_positionals: bool = True
    positionals_are_paths: bool = True
    positionals_are_python_modules: bool = False
    reject_flag_after_positional: bool = False
    reject_positional_after_post_flag: bool = False
    aliases: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not is_clean_single_line(self.runner, max_chars=64):
            raise ValueError("_RunnerSpec.runner must be a non-empty single-line stripped string")
        for attr in (
            "bool_flags", "val_flags", "rel_path_val_flags",
            "no_equals_val_flags", "no_path_sep_val_flags", "module_val_flags",
        ):
            val = getattr(self, attr)
            if not isinstance(val, frozenset) or any(not isinstance(f, str) or not f.startswith("-") for f in val):
                raise ValueError(f"_RunnerSpec.{attr} must be a frozenset of flag strings")
        if self.bool_flags & self.val_flags:
            raise ValueError("_RunnerSpec bool_flags and val_flags must be disjoint")
        for sub_attr in ("rel_path_val_flags", "no_equals_val_flags", "no_path_sep_val_flags", "module_val_flags"):
            if not getattr(self, sub_attr).issubset(self.val_flags):
                raise ValueError(f"_RunnerSpec {sub_attr} must be a subset of val_flags")
        if not isinstance(self.aliases, tuple):
            raise ValueError("_RunnerSpec.aliases must be a tuple of (src, dst) pairs")
        seen_src: set[str] = set()
        dsts: set[str] = set()
        for pair in self.aliases:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("_RunnerSpec.aliases entries must be 2-tuples")
            src, dst = pair
            if not isinstance(src, str) or not isinstance(dst, str) or src == dst or src in seen_src:
                raise ValueError("_RunnerSpec.aliases must map distinct flag names without duplicates")
            in_bool = src in self.bool_flags and dst in self.bool_flags
            in_val = src in self.val_flags and dst in self.val_flags
            if not (in_bool or in_val):
                raise ValueError(f"_RunnerSpec alias ({src!r}, {dst!r}) must share bool_flags or val_flags")
            seen_src.add(src)
            dsts.add(dst)
        if seen_src & dsts:
            raise ValueError("_RunnerSpec.aliases must not chain")
        if self.required_bool is not None:
            if self.required_bool not in self.bool_flags or self.required_bool in seen_src:
                raise ValueError("_RunnerSpec required_bool must be a canonical member of bool_flags")


PYTEST_SPEC = _RunnerSpec(
    "pytest",
    bool_flags=frozenset({"-q", "--quiet", "-v", "--verbose", "-vv", "-x", "--exitfirst", "-s", "--no-header", "--strict-markers"}),
    val_flags=frozenset({"-k", "-m", "--tb", "--maxfail", "-n", "--durations"}),
    aliases=(("-q", "--quiet"), ("-v", "--verbose"), ("-x", "--exitfirst")),
)
UNITTEST_SPEC = _RunnerSpec(
    "unittest",
    bool_flags=frozenset({"-v", "--verbose", "-q", "--quiet", "-f", "--failfast", "-b", "--buffer"}),
    positionals_are_python_modules=True,
    aliases=(("-v", "--verbose"), ("-q", "--quiet"), ("-f", "--failfast"), ("-b", "--buffer")),
)
UNITTEST_DISCOVER_SPEC = _RunnerSpec(
    "unittest",
    bool_flags=UNITTEST_SPEC.bool_flags,
    val_flags=frozenset({"-s", "--start-directory", "-p", "--pattern", "-t", "--top-level-directory"}),
    rel_path_val_flags=frozenset({"-s", "--start-directory", "-t", "--top-level-directory"}),
    allow_positionals=False,
    aliases=(*UNITTEST_SPEC.aliases, ("-s", "--start-directory"), ("-p", "--pattern"), ("-t", "--top-level-directory")),
)
_PYRIGHT_SPEC = _RunnerSpec(
    "pyright",
    bool_flags=frozenset({"--outputjson", "--stats", "--warnings"}),
    val_flags=frozenset({"-p", "--project"}),
    rel_path_val_flags=frozenset({"-p", "--project"}),
    aliases=(("-p", "--project"),),
)
_TSC_SPEC = _RunnerSpec(
    "tsc",
    bool_flags=frozenset({"--noEmit", "--pretty", "--skipLibCheck", "--strict"}),
    val_flags=frozenset({"-p", "--project"}),
    rel_path_val_flags=frozenset({"-p", "--project"}),
    required_bool="--noEmit",
    allow_positionals=False,
    aliases=(("-p", "--project"),),
)
CARGO_FMT_SPEC = _RunnerSpec(
    "cargo-fmt",
    bool_flags=frozenset({"--check", "--all", "--quiet", "-q", "--verbose", "-v"}),
    val_flags=frozenset({"-p", "--package"}),
    no_path_sep_val_flags=frozenset({"-p", "--package"}),
    required_bool="--check",
    allow_positionals=False,
    aliases=(("-q", "--quiet"), ("-v", "--verbose"), ("-p", "--package")),
)
_CARGO_BASE_ALIASES = (
    ("--all", "--workspace"), ("-q", "--quiet"), ("-v", "--verbose"),
    ("-p", "--package"), ("-F", "--features"), ("-j", "--jobs"),
)
CARGO_SPECS: dict[str, _RunnerSpec] = {
    runner: _RunnerSpec(
        runner,
        bool_flags=CARGO_COMMON_BOOL,
        val_flags=CARGO_COMMON_VAL | (CARGO_NEXTEST_EXTRA_VAL if runner == "cargo-nextest" else frozenset()),
        rel_path_val_flags=frozenset({"--target"}),
        no_path_sep_val_flags=frozenset({"-p", "--package", "--bin", "--test", "--bench", "--example"}),
        allow_positionals=runner in ("cargo-test", "cargo-nextest"),
        positionals_are_paths=False,
        aliases=_CARGO_BASE_ALIASES + ((("-E", "--filter-expr"),) if runner == "cargo-nextest" else ()),
    )
    for runner in ("cargo-test", "cargo-nextest", "cargo-check", "cargo-clippy")
}

SIMPLE_RUNNERS: dict[tuple[str, ...], _RunnerSpec] = {
    ("pytest",): PYTEST_SPEC,
    ("ruff", "check"): _RunnerSpec(
        "ruff-check",
        bool_flags=frozenset({"-q", "--quiet", "--no-cache"}),
        val_flags=frozenset({"--select", "--ignore", "--extend-select", "--output-format", "--config"}),
        rel_path_val_flags=frozenset({"--config"}),
        no_equals_val_flags=frozenset({"--config"}),
        aliases=(("-q", "--quiet"),),
    ),
    ("ruff", "format"): _RunnerSpec(
        "ruff-format",
        bool_flags=frozenset({"--check", "--diff", "-q", "--quiet"}),
        val_flags=frozenset({"--config"}),
        rel_path_val_flags=frozenset({"--config"}),
        no_equals_val_flags=frozenset({"--config"}),
        required_bool="--check",
        aliases=(("-q", "--quiet"),),
    ),
    ("mypy",): _RunnerSpec(
        "mypy",
        bool_flags=frozenset({"--strict", "--no-error-summary", "--show-error-codes", "--pretty"}),
        val_flags=frozenset({"--config-file", "--package", "--module"}),
        rel_path_val_flags=frozenset({"--config-file"}),
        module_val_flags=frozenset({"--package", "--module"}),
    ),
    ("pyright",): _PYRIGHT_SPEC,
    ("basedpyright",): replace(_PYRIGHT_SPEC, runner="basedpyright"),
    ("ty", "check"): _RunnerSpec(
        "ty-check",
        bool_flags=frozenset({"-q", "--quiet", "-v", "--verbose"}),
        aliases=(("-q", "--quiet"), ("-v", "--verbose")),
    ),
    ("bun", "test"): _RunnerSpec(
        "bun-test",
        bool_flags=frozenset({"--bail", "--only", "--todo", "--dots"}),
        val_flags=frozenset({"--timeout", "--rerun-each"}),
    ),
    ("vitest", "run"): _RunnerSpec(
        "vitest",
        bool_flags=frozenset({"--silent"}),
        val_flags=frozenset({"--bail", "--reporter", "-t", "--testNamePattern", "--project"}),
        rel_path_val_flags=frozenset({"--reporter"}),
        aliases=(("-t", "--testNamePattern"),),
    ),
    ("jest",): _RunnerSpec(
        "jest",
        bool_flags=frozenset({"--ci", "--runInBand", "-i", "--bail", "--silent"}),
        val_flags=frozenset({"-t", "--testNamePattern", "--testPathPattern"}),
        rel_path_val_flags=frozenset({"--testPathPattern"}),
        aliases=(("-i", "--runInBand"), ("-t", "--testNamePattern")),
    ),
    ("tsc",): _TSC_SPEC,
    ("vue-tsc",): replace(_TSC_SPEC, runner="vue-tsc"),
    ("biome", "check"): _RunnerSpec("biome-check", val_flags=frozenset({"--diagnostic-level", "--reporter"})),
    ("biome", "lint"): _RunnerSpec("biome-lint", val_flags=frozenset({"--diagnostic-level", "--reporter"})),
    ("go", "test"): _RunnerSpec(
        "go-test",
        bool_flags=frozenset({"-v", "-race", "-short", "-failfast"}),
        val_flags=frozenset({"-count", "-run", "-skip", "-timeout", "-p", "-tags"}),
        reject_positional_after_post_flag=True,
    ),
    ("go", "vet"): _RunnerSpec(
        "go-vet",
        val_flags=frozenset({"-tags"}),
        reject_flag_after_positional=True,
    ),
    ("zig", "build", "test"): _RunnerSpec(
        "zig-test",
        val_flags=frozenset({"--summary", "-Doptimize"}),
        allow_positionals=False,
    ),
}
JS_EXEC_TOOLS = frozenset({"vitest", "jest", "tsc", "vue-tsc", "biome"})
KNOWN_RUNNERS = frozenset({
    *CARGO_RUNNER_PREFIXES.keys(),
    "unittest",
    *(spec.runner for spec in SIMPLE_RUNNERS.values()),
})


def is_safe_rel_path(token: str) -> bool:
    return (
        is_clean_single_line(token)
        and token[0] not in "-/~@"
        and ".." not in Path(token).parts
    )


@dataclass(frozen=True)
class CanonicalCommand:
    runner: str
    canonical_cmd: str
    path_args: tuple[str, ...]

    def __post_init__(self) -> None:
        if not is_clean_single_line(self.runner, max_chars=64) or self.runner not in KNOWN_RUNNERS:
            raise ValueError(f"Unknown runner: {self.runner!r}")
        if not is_clean_single_line(self.canonical_cmd, max_chars=MAX_CANONICAL_CMD_CHARS):
            raise ValueError("CanonicalCommand.canonical_cmd must be a bounded clean single-line string")
        if not isinstance(self.path_args, tuple) or any(
            not is_clean_single_line(p) or not is_safe_rel_path(p) for p in self.path_args
        ):
            raise ValueError("CanonicalCommand.path_args must be a tuple of clean safe relative path strings")


def _expand_python_module_paths(spec: str, *, strict_module: bool = False) -> list[str] | None:
    """Expand a Python dotted module/target spec into safe candidate relative paths for gitignore checks."""
    if not is_safe_rel_path(spec):
        return None
    if strict_module and ("/" in spec or "\\" in spec or spec.endswith(".py")):
        return None
    if "/" in spec or "\\" in spec or spec.endswith(".py"):
        return [spec]
    parts = spec.split(".")
    if len(parts) > MAX_MODULE_DEPTH or any(not p or p in (".", "..") for p in parts):
        return None
    out: list[str] = [spec]
    for k in range(1, len(parts) + 1):
        rel = "/".join(parts[:k])
        for cand in (rel, f"{rel}.py", f"{rel}/__init__.py"):
            if not is_safe_rel_path(cand):
                return None
            out.append(cand)
    return out


def parse_ttl_str(raw: str) -> float | None:
    s = raw.strip()
    if not s:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    return max(0.0, val) if math.isfinite(val) else None


def reparse_canonical_cmd(cmd: str) -> CanonicalCommand | None:
    """Re-parse a canonical command string through the runner allowlist and verify length bounds."""
    if not is_clean_single_line(cmd, max_chars=MAX_CANONICAL_CMD_CHARS):
        return None
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return None
    return _canonicalize_runner(argv)


@dataclass(frozen=True)
class ParsedSegment:
    runner: str
    canonical_cmd: str
    cwd: Path
    env_hash: str
    force_rerun: bool = False
    ttl_override: float | None = None
    path_args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.cwd, Path) or not self.cwd.is_absolute() or ".." in self.cwd.parts:
            raise ValueError("ParsedSegment.cwd must be a normalized absolute Path")
        if not isinstance(self.force_rerun, bool):
            raise ValueError("ParsedSegment.force_rerun must be a bool")
        if self.ttl_override is not None and as_finite_non_negative(self.ttl_override) is None:
            raise ValueError("ParsedSegment.ttl_override must be None or a finite non-negative number")
        if not is_clean_single_line(self.runner, max_chars=64) or self.runner not in KNOWN_RUNNERS:
            raise ValueError(f"Unknown runner: {self.runner!r}")
        if not is_clean_single_line(self.canonical_cmd, max_chars=MAX_CANONICAL_CMD_CHARS):
            raise ValueError("ParsedSegment.canonical_cmd must be a bounded clean single-line string")
        if not isinstance(self.env_hash, str) or not ENV_HASH_RE.fullmatch(self.env_hash):
            raise ValueError("ParsedSegment.env_hash must be 'default' or 16 lowercase hex chars")
        if not isinstance(self.path_args, tuple) or any(
            not is_clean_single_line(p) or not is_safe_rel_path(p) for p in self.path_args
        ):
            raise ValueError("ParsedSegment.path_args must be a tuple of clean safe relative path strings")
        rechecked = reparse_canonical_cmd(self.canonical_cmd)
        if rechecked is None or rechecked.runner != self.runner or rechecked.canonical_cmd != self.canonical_cmd:
            raise ValueError("ParsedSegment.canonical_cmd does not match runner allowlist and canonical form")
        if self.path_args != rechecked.path_args:
            raise ValueError("ParsedSegment.path_args must match canonicalized path arguments")


def _compute_env_hash(explicit_env: Mapping[str, str], proc_env: Mapping[str, str]) -> str:
    skip = (FORCE_RERUN_VAR, TTL_ENV_VAR)
    merged = {
        k: v for k, v in proc_env.items()
        if k not in skip and (k in ENV_HASH_EXACT or k.startswith(ENV_HASH_PREFIXES))
    }
    for k, v in explicit_env.items():
        if k not in skip:
            merged[k] = v
    if not merged:
        return "default"
    h = hashlib.sha256()
    for k in sorted(merged):
        h.update(f"{k}={merged[k]}\0".encode("utf-8", errors="surrogateescape"))
    return h.hexdigest()[:16]


def _tokenize_shell(command: str) -> list[tuple[str, bool]] | None:
    """Single-pass POSIX word tokenizer joining adjacent quoted/unquoted parts and rejecting metachars.

    Splits only on ASCII space/tab (rejecting Unicode whitespace outside quotes so bash/zsh and the
    parser never disagree on word boundaries). Returns `(token_text, is_separator)` tuples where
    `is_separator` is True only for whitespace-delimited `&&`.
    """
    tokens: list[tuple[str, bool]] = []
    buf: list[str] = []
    in_tok = False
    in_sq = False
    in_dq = False
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_dq:
            if ch == "$":
                return None
            if ch == '"':
                in_dq = False
                i += 1
            elif ch == "\\":
                if i + 1 >= n:
                    return None
                nxt = command[i + 1]
                buf.append(nxt if nxt in ('"', "\\", "$", "`") else "\\" + nxt)
                i += 2
            else:
                buf.append(ch)
                i += 1
            continue
        # Outside quotes: only ASCII space and tab delimit words in POSIX sh/bash/zsh.
        if ch in (" ", "\t"):
            if in_tok:
                tokens.append(("".join(buf), False))
                buf = []
                in_tok = False
            i += 1
            continue
        if ch.isspace():
            return None
        if ch == "'":
            in_sq = True
            in_tok = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            in_tok = True
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                return None
            buf.append(command[i + 1])
            in_tok = True
            i += 2
            continue
        if ch == "&":
            # Only standalone ASCII-blank-delimited `&&` is accepted as a command separator.
            if not in_tok and i + 1 < n and command[i + 1] == "&" and (i + 2 == n or command[i + 2] in (" ", "\t")):
                tokens.append(("&&", True))
                i += 2
                continue
            return None
        if ch in UNQUOTED_DISALLOWED_CHARS:
            return None
        buf.append(ch)
        in_tok = True
        i += 1
    if in_sq or in_dq:
        return None
    if in_tok:
        tokens.append(("".join(buf), False))
    return tokens


def _split_segments(command: str) -> list[list[str]] | None:
    """Lex a shell command into `&&`-separated argv lists, rejecting metacharacters and comments."""
    if not command or not command.strip() or len(command) > MAX_INPUT_CHARS:
        return None
    if any(bad in command for bad in SHELL_DISALLOWED_SUBSTRINGS) or DISALLOWED_CONTROL_RE.search(command):
        return None
    toks = _tokenize_shell(command)
    if not toks:
        return None

    segments: list[list[str]] = []
    cur: list[str] = []
    for val, is_sep in toks:
        if is_sep:
            if not cur or len(segments) >= MAX_SEGMENTS - 1:
                return None
            segments.append(cur)
            cur = []
            continue
        cur.append(val)
    if not cur:
        return None
    segments.append(cur)
    return segments


def _consume_opt_value(tokens: list[str], idx: int) -> tuple[str, int] | None:
    tok = tokens[idx]
    if "=" in tok:
        return tok.split("=", 1)[1], idx + 1
    if idx + 1 >= len(tokens):
        return None
    nxt = tokens[idx + 1]
    # Reject `-`-prefixed values (flag smuggling) and `@`-prefixed values (response-file expansion).
    if nxt.startswith(("-", "@")):
        return None
    return nxt, idx + 2


def _strip_systemd_run(tokens: list[str], idx: int) -> int | None:
    has_scope = False
    n = len(tokens)
    while idx < n and tokens[idx].startswith("-"):
        if tokens[idx] == "--":
            idx += 1
            break
        flag = tokens[idx].split("=", 1)[0]
        if flag in SYSTEMD_BOOL_FLAGS and "=" not in tokens[idx]:
            has_scope = has_scope or flag == "--scope"
            idx += 1
        elif flag in SYSTEMD_VALUE_FLAGS:
            consumed = _consume_opt_value(tokens, idx)
            if consumed is None:
                return None
            val, idx = consumed
            if flag in ("-p", "--property") and not val.startswith(SYSTEMD_SAFE_PROP_PREFIXES):
                return None
        else:
            return None
    return idx if has_scope else None


def _strip_agent_job(tokens: list[str], start: int) -> int | None:
    """Strip allowlisted `agent-job [--mem SIZE] [--wait TIME] [--]` prefix, rejecting `--status` and unknown flags."""
    idx, n = start, len(tokens)
    while idx < n and tokens[idx].startswith("-"):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        flag = tok.split("=", 1)[0]
        if flag not in ("--mem", "--wait"):
            return None
        consumed = _consume_opt_value(tokens, idx)
        if consumed is None:
            return None
        val, idx = consumed
        if flag == "--mem":
            m = AGENT_JOB_MEM_RE.fullmatch(val)
            if m is None:
                return None
            size_gib = float(m.group(1)) / (1024.0 if m.group(2).upper() == "M" else 1.0)
            if size_gib < 1.0 / 1024.0:
                return None
        elif not AGENT_JOB_WAIT_RE.fullmatch(val):
            return None
    return idx if idx < n else None


def _strip_wrappers(tokens: list[str]) -> tuple[list[str], dict[str, str], bool, float | None] | None:
    """Strip explicitly allowed transparent wrappers and inline VAR=VAL assignments."""
    explicit_env: dict[str, str] = {}
    force_rerun = False
    ttl_override: float | None = None
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if (m := ENV_ASSIGN_RE.match(tok)) is not None:
            key, val = m.group(1), m.group(2)
            if key in DANGEROUS_ENV_VARS:
                return None
            if key == FORCE_RERUN_VAR:
                force_rerun = force_rerun or val.strip().lower() in TRUTHY_VALUES
            elif key == TTL_ENV_VAR:
                parsed_ttl = parse_ttl_str(val)
                if parsed_ttl is not None:
                    ttl_override = parsed_ttl
            else:
                explicit_env[key] = val
            i += 1
        elif tok == "rtk":
            i += 1
        elif tok == "nice":
            i += 1
            if i < n and tokens[i] == "-n":
                if i + 1 >= n or not INT_STR_RE.fullmatch(tokens[i + 1]):
                    return None
                i += 2
            elif i < n and tokens[i].startswith("-n") and INT_STR_RE.fullmatch(tokens[i][2:]):
                i += 1
        elif tok == "timeout":
            i += 1
            while i < n and tokens[i].startswith("-"):
                if tokens[i].split("=", 1)[0] not in ("-k", "--kill-after", "-s", "--signal"):
                    return None
                consumed = _consume_opt_value(tokens, i)
                if consumed is None:
                    return None
                i = consumed[1]
            if i >= n or not TIMEOUT_DUR_RE.fullmatch(tokens[i]):
                return None
            i += 1
        elif tok == "env":
            i += 1
            if i < n and tokens[i].startswith("-"):
                return None
        elif tok == "systemd-run":
            next_i = _strip_systemd_run(tokens, i + 1)
            if next_i is None:
                return None
            i = next_i
        elif tok == "agent-job":
            next_i = _strip_agent_job(tokens, i + 1)
            if next_i is None:
                return None
            i = next_i
        elif tok == "uv" and i + 1 < n and tokens[i + 1] == "run":
            i += 2
            while i < n and tokens[i].startswith("-"):
                if tokens[i] == "--":
                    i += 1
                    break
                if tokens[i] not in UV_RUN_BOOL_FLAGS:
                    return None
                i += 1
        elif tok == "pixi" and i + 1 < n and tokens[i + 1] == "run":
            i += 2
            if i < n and tokens[i].startswith("-"):
                return None
        else:
            break
    return (tokens[i:], explicit_env, force_rerun, ttl_override) if i < n else None


def _parse_allowlisted_flags(
    args: list[str],
    spec: _RunnerSpec,
) -> tuple[list[str], list[tuple[str, str, tuple[str, ...]]], list[str], list[str]] | None:
    aliases = dict(spec.aliases)
    bools: list[str] = []
    vals: list[tuple[str, str, tuple[str, ...]]] = []
    positionals: list[str] = []
    pos_paths: list[str] = []
    seen_post_pos_flag = False
    i = 0
    while i < len(args):
        tok = args[i]
        if tok.startswith("-"):
            if positionals:
                if spec.reject_flag_after_positional:
                    return None
                seen_post_pos_flag = True
            flag = tok.split("=", 1)[0]
            if flag in spec.bool_flags and "=" not in tok:
                bools.append(aliases.get(flag, flag))
                i += 1
            elif flag in spec.val_flags:
                consumed = _consume_opt_value(args, i)
                if consumed is None:
                    return None
                val, i = consumed
                flag_paths: list[str] = []
                if flag in spec.rel_path_val_flags:
                    if not is_safe_rel_path(val):
                        return None
                    flag_paths.append(val)
                if flag in spec.no_path_sep_val_flags:
                    if not is_safe_rel_path(val) or "/" in val or "\\" in val or ".." in val:
                        return None
                if flag in spec.module_val_flags:
                    expanded = _expand_python_module_paths(val, strict_module=True)
                    if expanded is None:
                        return None
                    flag_paths.extend(expanded)
                if flag in spec.no_equals_val_flags and "=" in val:
                    return None
                vals.append((aliases.get(flag, flag), val, tuple(flag_paths)))
            else:
                return None
        else:
            if seen_post_pos_flag and spec.reject_positional_after_post_flag:
                return None
            if not spec.allow_positionals or not is_safe_rel_path(tok):
                return None
            positionals.append(tok)
            if spec.positionals_are_python_modules:
                expanded = _expand_python_module_paths(tok, strict_module=False)
                if expanded is None:
                    return None
                pos_paths.extend(expanded)
            elif spec.positionals_are_paths:
                pos_paths.append(tok)
            i += 1
    if spec.required_bool is not None and spec.required_bool not in bools:
        return None
    return bools, vals, positionals, pos_paths


def _canonicalize_with_spec(
    prefix: list[str],
    args: list[str],
    spec: _RunnerSpec,
) -> CanonicalCommand | None:
    parsed = _parse_allowlisted_flags(args, spec)
    if parsed is None:
        return None
    bools, vals_with_paths, positionals, pos_paths = parsed
    # Stable sort preserves repeated-flag order and keeps path_args identical under canonical re-parse.
    ordered = sorted(vals_with_paths, key=lambda item: item[0])
    ordered_vals = [(k, v) for k, v, _ in ordered]
    path_args = [p for _, _, ps in ordered for p in ps]
    path_args.extend(pos_paths)
    if spec is UNITTEST_DISCOVER_SPEC:
        # Include literal `-p <filename>` joined with `-s <start-dir>` so gitignored discover targets fail open.
        start_dir = next((v for k, v in reversed(ordered_vals) if k == "--start-directory"), ".")
        pattern = next((v for k, v in reversed(ordered_vals) if k == "--pattern"), None)
        if pattern and not any(ch in GLOB_CHARS for ch in pattern):
            joined = pattern if start_dir in ("", ".") else f"{start_dir.rstrip('/')}/{pattern}"
            if is_safe_rel_path(joined):
                path_args.append(joined)
    parts = [*prefix, *sorted(set(bools)), *(f"{k}={v}" for k, v in ordered_vals), *positionals]
    canonical = shlex.join(parts)
    if len(canonical) > MAX_CANONICAL_CMD_CHARS:
        return None
    return CanonicalCommand(spec.runner, canonical, tuple(dict.fromkeys(path_args)))


def _parse_cargo_post(runner: str, post: list[str]) -> list[str] | None:
    post_canon: list[str] = []
    j = 0
    if runner == "cargo-clippy":
        while j < len(post):
            if post[j] not in ("-D", "-W", "-A", "-F") or j + 1 >= len(post) or post[j + 1].startswith(("-", "@")):
                return None
            post_canon.extend((post[j], post[j + 1]))
            j += 2
        return post_canon
    if runner != "cargo-test":
        return None
    while j < len(post):
        tok = post[j]
        if tok.startswith("-"):
            flag = tok.split("=", 1)[0]
            if flag in CARGO_TEST_POST_BOOL and "=" not in tok:
                post_canon.append("--quiet" if flag == "-q" else flag)
                j += 1
            elif flag in CARGO_TEST_POST_VAL:
                consumed = _consume_opt_value(post, j)
                if consumed is None:
                    return None
                post_canon.append(f"{flag}={consumed[0]}")
                j = consumed[1]
            else:
                return None
        else:
            if tok.startswith("@"):
                return None
            post_canon.append(tok)
            j += 1
    return post_canon


def _cargo_target_path_candidates(val_list: list[tuple[str, str]]) -> list[str]:
    """Expand Cargo `--test/--bench/--example/--bin NAME` selectors into candidate source paths for ignore checks."""
    pkgs = [v.split("@", 1)[0] for k, v in val_list if k == "--package"]
    prefixes = [""] + [f"{p}/" for p in pkgs] + [f"crates/{p}/" for p in pkgs]
    out: list[str] = []
    for flag, name in val_list:
        tdir = CARGO_TARGET_DIRS.get(flag)
        if not tdir:
            continue
        for pref in prefixes:
            for cand in (f"{pref}{tdir}/{name}.rs", f"{pref}{tdir}/{name}/main.rs"):
                if is_safe_rel_path(cand):
                    out.append(cand)
    return out


def _canonicalize_cargo(argv: list[str]) -> CanonicalCommand | None:
    if len(argv) < 2:
        return None
    sub = argv[1]
    if sub == "fmt":
        return _canonicalize_with_spec(["cargo", "fmt"], argv[2:], CARGO_FMT_SPEC)
    if sub == "nextest":
        if len(argv) < 3 or argv[2] != "run":
            return None
        prefix, runner, rest = ["cargo", "nextest", "run"], "cargo-nextest", argv[3:]
    elif sub in ("test", "check", "clippy"):
        prefix, runner, rest = ["cargo", sub], f"cargo-{sub}", argv[2:]
    else:
        return None

    pre, post = (rest[: rest.index("--")], rest[rest.index("--") + 1 :]) if "--" in rest else (rest, [])
    parsed = _parse_allowlisted_flags(pre, CARGO_SPECS[runner])
    if parsed is None:
        return None
    bool_set = sorted(set(parsed[0]))
    ordered = sorted(parsed[1], key=lambda item: item[0])
    val_list = [(k, v) for k, v, _ in ordered]
    positionals = parsed[2]
    flag_paths = [p for _, _, ps in ordered for p in ps]
    path_args = tuple(dict.fromkeys([*flag_paths, *parsed[3], *_cargo_target_path_candidates(val_list)]))
    post_canon: list[str] = []
    if post:
        post_parsed = _parse_cargo_post(runner, post)
        if post_parsed is None:
            return None
        post_canon = post_parsed

    canon_parts = [*prefix, *bool_set, *(f"{k}={v}" for k, v in val_list), *positionals]
    if post_canon:
        canon_parts.extend(["--", *post_canon])
    canonical = shlex.join(canon_parts)
    if len(canonical) > MAX_CANONICAL_CMD_CHARS:
        return None
    return CanonicalCommand(runner, canonical, path_args)


def _canonicalize_runner(argv: list[str]) -> CanonicalCommand | None:
    if not argv:
        return None
    prog = argv[0]
    if "/" in prog:
        return None
    if PYTHON_NAME_RE.match(prog):
        i, py_flags = 1, []
        while i < len(argv) and argv[i] in ("-I", "-B", "-s", "-S", "-u"):
            py_flags.append(argv[i])
            i += 1
        if i + 1 >= len(argv) or argv[i] != "-m":
            return None
        mod, rest = argv[i + 1], argv[i + 2 :]
        py_prefix = [prog, *sorted(set(py_flags)), "-m", mod]
        if mod == "pytest":
            return _canonicalize_with_spec(py_prefix, rest, PYTEST_SPEC)
        if mod == "unittest":
            if rest and rest[0] == "discover":
                return _canonicalize_with_spec([*py_prefix, "discover"], rest[1:], UNITTEST_DISCOVER_SPEC)
            return _canonicalize_with_spec(py_prefix, rest, UNITTEST_SPEC)
        return None

    if prog == "cargo":
        return _canonicalize_cargo(argv)

    eff = argv
    if prog in ("bunx", "npx", "yarn") and len(argv) >= 2 and argv[1] in JS_EXEC_TOOLS:
        eff = argv[1:]
    elif prog in ("pnpm", "npm") and len(argv) >= 3 and argv[1] == "exec" and argv[2] in JS_EXEC_TOOLS:
        eff = argv[2:]

    # Longest-prefix match against SIMPLE_RUNNERS.
    for plen in (3, 2, 1):
        if len(eff) >= plen and (spec := SIMPLE_RUNNERS.get(tuple(eff[:plen]))) is not None:
            return _canonicalize_with_spec(eff[:plen], eff[plen:], spec)
    return None


def parse_test_command(
    command: str, cwd: Path, proc_env: Mapping[str, str] | None = None
) -> list[ParsedSegment] | None:
    """Parse a shell command into pure read-only test/check segments, or None."""
    segments = _split_segments(command)
    if not segments:
        return None
    env: Mapping[str, str] = os.environ if proc_env is None else proc_env
    cur_cwd = cwd.resolve()
    chain_force_rerun = False
    chain_ttl_override: float | None = None
    parsed: list[ParsedSegment] = []
    for seg in segments:
        # Allow hook control vars (`AGENTS_FORCE_RERUN`, `AGENTS_TEST_RECEIPT_TTL`) prefixed onto `cd`.
        cd_idx = 0
        cd_force = False
        cd_ttl: float | None = None
        while cd_idx < len(seg) and (m := ENV_ASSIGN_RE.match(seg[cd_idx])) is not None:
            key, val = m.group(1), m.group(2)
            if key == FORCE_RERUN_VAR:
                cd_force = cd_force or val.strip().lower() in TRUTHY_VALUES
            elif key == TTL_ENV_VAR:
                parsed_ttl = parse_ttl_str(val)
                if parsed_ttl is not None:
                    cd_ttl = parsed_ttl
            else:
                break
            cd_idx += 1
        if cd_idx < len(seg) and seg[cd_idx] == "cd":
            cd_rest = seg[cd_idx:]
            if len(cd_rest) != 2 or not cd_rest[1] or cd_rest[1][0] in "-~" or ".." in Path(cd_rest[1]).parts:
                return None
            target = Path(cd_rest[1])
            cur_cwd = (target if target.is_absolute() else cur_cwd / target).resolve()
            chain_force_rerun = chain_force_rerun or cd_force
            if cd_ttl is not None:
                chain_ttl_override = cd_ttl
            continue
        stripped = _strip_wrappers(seg)
        if stripped is None:
            return None
        inner_argv, explicit_env, force_rerun, ttl_override = stripped
        canon = _canonicalize_runner(inner_argv)
        if canon is None:
            return None
        parsed.append(
            ParsedSegment(
                runner=canon.runner,
                canonical_cmd=canon.canonical_cmd,
                cwd=cur_cwd,
                env_hash=_compute_env_hash(explicit_env, env),
                force_rerun=force_rerun or chain_force_rerun,
                ttl_override=ttl_override if ttl_override is not None else chain_ttl_override,
                path_args=canon.path_args,
            )
        )
    return parsed if parsed else None
