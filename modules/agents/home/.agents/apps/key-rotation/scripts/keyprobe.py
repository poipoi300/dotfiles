#!/usr/bin/env python3
"""Find leaked API keys with gitleaks and check whether each still works, never printing a secret.

Usage: keyprobe.py scan PATH... [--probe] [--all]

PATH may be a repository, a folder of repositories, or any folder. Every repository found gets its
history (all refs and the reflog) and its ``.git/config`` scanned, and each PATH its current files.
One JSON line is printed per scope as it finishes, listing each leak by service and fingerprint (an
HMAC under a private local key) with where it was found. ``--probe`` calls the issuing service's
read-only endpoint with each key whose format the service alone issues, and reports live, dead,
disabled or unknown. ``--all`` also lists unclassified findings. Exit status 1 means a scope failed.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
import functools
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from typing import NoReturn
import urllib.request

CONFIG = Path(os.path.abspath(__file__)).parents[1] / "gitleaks.toml"
HTTP_TIMEOUT_SECONDS = 15
GITLEAKS_TIMEOUT_SECONDS = 900
MAX_BODY_BYTES = 65536
MAX_SOURCES = 5
MAX_PARTNERS = 5
KEY_BYTES = 32
REPO_SEARCH_DEPTH = 4
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "target", "__pycache__", "dist", "build", ".cache"})
# History: every ref and the reflog (amended work), merges and stashes diffed against their first
# parent (merge resolutions, stashed edits), and no rename detection, whose limit warnings would read
# as failures. None of the repository's own diff programs run: a planted .git/config could name any.
GIT_LOG_OPTS = "--all --reflog --diff-merges=first-parent --no-renames --no-textconv --no-ext-diff --no-show-signature"
# A partial clone would fetch missing objects through the repository's own transport settings.
GIT_ENV = {"GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}

Http = Callable[[str, Mapping[str, str]], tuple[int, bytes]]
Verdict = tuple[str, str]
Findings = list[dict[str, object]]
Scan = Callable[[str, Path], tuple[Findings, str | None]]


class ProbeError(Exception):
    """Sanitized failure whose message never contains secret material."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so a key header is never replayed to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_get(url: str, headers: Mapping[str, str]) -> tuple[int, bytes]:
    """GET ``url`` without following redirects; return the status and the start of the body."""
    request = urllib.request.Request(url, headers={"User-Agent": "keyprobe/1", **headers})
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.status, response.read(MAX_BODY_BYTES)
    except urllib.error.HTTPError as error:
        if error.fp is None:
            return error.code, b""
        try:
            return error.code, error.read(MAX_BODY_BYTES)
        finally:
            error.close()


@dataclass
class Leak:
    """A distinct secret and everywhere it appears.

    An Alpaca key id carries the secrets beside it: ``partners`` are named as its secret and may be
    sent with it; ``others`` are not, and are never sent.
    """

    service: str | None
    secret: str
    secret_only: bool = False
    partners: set[str] = field(default_factory=set)
    others: set[str] = field(default_factory=set)
    rules: set[str] = field(default_factory=set)
    sources: set[tuple[str, str, str, int]] = field(default_factory=set)
    probeable: bool = False

    @property
    def fingerprint(self) -> str:
        material = f"{self.service}\0{self.secret}".encode()
        return hmac.new(fingerprint_key(), material, hashlib.sha256).hexdigest()[:12]


def _by_status(status: int, *, live: Iterable[int] = (200,), dead: Iterable[int] = (401,)) -> Verdict:
    if status in live:
        return "live", f"HTTP {status}"
    if status in dead:
        return "dead", f"HTTP {status}"
    return "unknown", f"HTTP {status}"


def _bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def _probe_openrouter(leak: Leak, http: Http) -> Verdict:
    return _by_status(http("https://openrouter.ai/api/v1/key", _bearer(leak.secret))[0])


def _probe_anthropic(leak: Leak, http: Http) -> Verdict:
    headers = {"x-api-key": leak.secret, "anthropic-version": "2023-06-01"}
    return _by_status(http("https://api.anthropic.com/v1/models", headers)[0])


def _probe_openai(leak: Leak, http: Http) -> Verdict:
    # 429 (rate limit or no quota) is only returned after the key authenticated.
    return _by_status(http("https://api.openai.com/v1/models", _bearer(leak.secret))[0], live=(200, 429))


def _probe_xai(leak: Leak, http: Http) -> Verdict:
    status, body = http("https://api.x.ai/v1/api-key", _bearer(leak.secret))
    if status != 200:
        return _by_status(status, dead=(400, 401))
    info = json.loads(body)
    if isinstance(info, dict) and (info.get("api_key_disabled") or info.get("api_key_blocked")):
        return "disabled", "disabled or blocked: it can be re-enabled until deleted"
    return "live", "HTTP 200"


def _probe_google(leak: Leak, http: Http) -> Verdict:
    url = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
    status, body = http(url, {"x-goog-api-key": leak.secret})
    if status == 400 and b"API_KEY_INVALID" in body:
        return "dead", "API_KEY_INVALID"
    if status == 403:
        return "live", "key exists; the Gemini API is disabled or restricted for it"
    return _by_status(status)


def _probe_hugging_face(leak: Leak, http: Http) -> Verdict:
    return _by_status(http("https://huggingface.co/api/whoami-v2", _bearer(leak.secret))[0])


def _probe_npm(leak: Leak, http: Http) -> Verdict:
    return _by_status(http("https://registry.npmjs.org/-/whoami", _bearer(leak.secret))[0])


def _probe_alpaca(leak: Leak, http: Http) -> Verdict:
    candidates = sorted(leak.partners)
    unsent = f"; {len(leak.others)} other secret(s) beside it were not sent" if leak.others else ""
    if not candidates:
        return "unknown", "no secret named as its partner beside it" + unsent
    tried = candidates[:MAX_PARTNERS]
    statuses: list[int] = []
    for secret in tried:
        headers = {"APCA-API-KEY-ID": leak.secret, "APCA-API-SECRET-KEY": secret}
        for account, base in (("paper", "https://paper-api.alpaca.markets"), ("live", "https://api.alpaca.markets")):
            status = http(f"{base}/v2/account", headers)[0]
            if status == 200:
                return "live", f"{account} account"
            statuses.append(status)
    detail = f"tried {len(tried)} of {len(candidates)} candidate secret(s), HTTP " + "/".join(map(str, sorted(set(statuses)))) + unsent
    rejected = len(tried) == len(candidates) and not leak.others and all(s in (401, 403) for s in statuses)
    return ("dead" if rejected else "unknown"), detail


@dataclass(frozen=True)
class Service:
    """How to recognise a service's keys and check them.

    ``shape`` matches only keys this service issues; only those are ever probed.
    ``context`` words, found beside a generic finding, classify it without making it probeable.
    """

    shape: re.Pattern[str] | None
    context: tuple[str, ...]
    probe: Callable[[Leak, Http], Verdict] | None = None
    manual: str = "check the service's key page"


SERVICES: dict[str, Service] = {
    "openrouter": Service(re.compile(r"sk-or-v1-[0-9a-f]{64}"), ("openrouter",), _probe_openrouter),
    "anthropic": Service(re.compile(r"sk-ant-api\d\d-[A-Za-z0-9_-]{80,120}"), ("anthropic",), _probe_anthropic,
                         manual="admin, OAuth or unrecognised key: check the Anthropic console"),
    "openai": Service(re.compile(r"sk-(?:proj|svcacct)-[A-Za-z0-9_-]{40,}|sk-[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}"),
                      ("openai",), _probe_openai, manual="admin or unrecognised key: check the OpenAI dashboard"),
    "xai": Service(re.compile(r"xai-[A-Za-z0-9]{40,}"), ("xai_api", "xai-api", "grok_api"), _probe_xai),
    "google-cloud": Service(re.compile(r"AIza[0-9A-Za-z_-]{35}"), ("gemini_api", "google_api_key", "googleapis", "maps_api", "maps_key"), _probe_google),
    "hugging-face": Service(re.compile(r"hf_[A-Za-z0-9]{30,}"), ("hf_token", "huggingface", "hugging_face"), _probe_hugging_face,
                            manual="organization or unrecognised token: check the Hugging Face token page"),
    "npm": Service(re.compile(r"npm_[A-Za-z0-9]{36}"), ("npm_token", "_authtoken"), _probe_npm),
    "docker-hub": Service(re.compile(r"dckr_pat_[A-Za-z0-9_-]{20,}"), ("docker_hub", "dockerhub", "docker_token", "docker_pat"),
                          manual="needs the account name; check the Personal access tokens page"),
    "alpaca": Service(re.compile(r"(?:PK|AK(?!IA))[A-Z0-9]{16,22}"), ("alpaca", "apca"), _probe_alpaca),
    "alpha-vantage": Service(None, ("alpha_vantage", "alphavantage", "alpha-vantage", "alpha vantage"),
                             manual="free keys cannot be revoked; replace it and stop using it"),
    "ollama": Service(None, ("ollama",), manual="check https://ollama.com/settings/keys"),
    "artificial-analysis": Service(None, ("artificial_analysis", "artificialanalysis", "artificial-analysis"),
                                   manual="check the Artificial Analysis key page"),
}
# gitleaks rules that name a service. A finding from any other specific rule belongs to a vendor
# without a playbook here; only the generic rule falls back to key shapes and surrounding words.
RULE_SERVICES: dict[str, str] = {
    "openrouter-api-key": "openrouter",
    "anthropic-api-key": "anthropic",
    "anthropic-admin-api-key": "anthropic",
    "keyprobe-anthropic-key": "anthropic",
    "openai-api-key": "openai",
    "keyprobe-openai-key": "openai",
    "xai-api-key": "xai",
    "gcp-api-key": "google-cloud",
    "keyprobe-google-api-key": "google-cloud",
    "huggingface-access-token": "hugging-face",
    "huggingface-organization-api-token": "hugging-face",
    "keyprobe-huggingface-token": "hugging-face",
    "npm-access-token": "npm",
    "keyprobe-npm-token": "npm",
    "docker-hub-pat": "docker-hub",
    "alpha-vantage-api-key": "alpha-vantage",
    "alpaca-key-id": "alpaca",
    "ollama-api-key": "ollama",
    "artificial-analysis-api-key": "artificial-analysis",
}
GENERIC_RULES = frozenset({"generic-api-key"})
_ALPACA_SECRET = re.compile(r"[A-Za-z0-9/+]{40}")
# A secret beside an Alpaca key id is sent with it when its own line names Alpaca, or when it is the
# only secret there and carries one of these vendor-neutral names (whole name: binance.secret is not).
_PARTNER_NAMES = frozenset({"secret", "secret_key", "secretkey", "api_secret", "apisecret", "api_secret_key", "apisecretkey"})
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_LEAK_COUNT = re.compile(r"(?:\S+\s+)?WRN leaks found: \d+")
_ASSIGNED_NAME = re.compile(r"([a-z0-9_.-]+)[\"']?\s*(?::=|=>|=|:)")


@dataclass(frozen=True)
class Row:
    """One gitleaks finding with its classification; ``context`` excludes the secret."""

    service: str | None
    basis: str  # "rule", "shape", "context", "foreign" or "none"
    secret: str
    context: str
    rule: str
    target: str
    file: str
    commit: str
    line: int

    @property
    def probeable(self) -> bool:
        service = SERVICES.get(self.service or "")
        return bool(service and service.shape and service.shape.fullmatch(self.secret))

    @property
    def place(self) -> tuple[str, str, str]:
        return self.target, self.commit, self.file


def classify(rule: str, secret: str, context: str) -> tuple[str | None, str]:
    """Return the service a finding belongs to and what decided it."""
    if rule in RULE_SERVICES:
        return RULE_SERVICES[rule], "rule"
    if rule not in GENERIC_RULES:
        return None, "foreign"
    for service_id, service in SERVICES.items():
        if service.shape is not None and service.shape.fullmatch(secret):
            return service_id, "shape"
    for service_id, service in SERVICES.items():
        if any(word in context for word in service.context):
            return service_id, "context"
    return None, "none"


def to_rows(target: str, findings: Iterable[Mapping[str, object]]) -> list[Row]:
    """Classify raw gitleaks JSON findings for one scan target."""
    rows: list[Row] = []
    for finding in findings:
        secret = finding.get("Secret")
        if not isinstance(secret, str) or not secret:
            continue
        rule = str(finding.get("RuleID") or "")
        file = str(finding.get("File") or "")
        context = str(finding.get("Match") or "").replace(secret, " ").casefold()
        service, basis = classify(rule, secret, context)
        line = finding.get("StartLine")
        rows.append(Row(
            service=service, basis=basis, secret=secret, context=context, rule=rule, target=target,
            file=_relative(file, target), commit=str(finding.get("Commit") or "")[:12],
            line=line if isinstance(line, int) else 0,
        ))
    return rows


def _relative(file: str, target: str) -> str:
    try:
        return Path(file).relative_to(target).as_posix()
    except ValueError:
        return file


@functools.cache
def _hmac_key(path: Path) -> bytes:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        fd, staged = tempfile.mkstemp(dir=path.parent)  # 0600
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(secrets.token_bytes(KEY_BYTES))
            try:
                os.link(staged, path)  # complete or absent: a concurrent run keeps whichever landed first
            except FileExistsError:
                pass
        finally:
            os.unlink(staged)
    key = path.read_bytes()
    if len(key) != KEY_BYTES:
        raise ProbeError(f"{path} is not a {KEY_BYTES}-byte key; delete it to make a new one")
    return key


def fingerprint_key() -> bytes:
    """Per-user HMAC key, so fingerprints are stable here and useless for guessing weak secrets."""
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return _hmac_key(state / "keyprobe" / "fingerprint.key")


def _is_alpaca_secret(row: Row) -> bool:
    return (
        row.rule in GENERIC_RULES and row.basis != "foreign" and row.service in (None, "alpaca") and not row.probeable
        and "secret" in row.context and bool(_ALPACA_SECRET.fullmatch(row.secret))
    )


def _partners(secret_rows: Iterable[Row]) -> set[str]:
    """Secrets that may be sent with the Alpaca key id they sit beside."""
    rows = list(secret_rows)
    named = {r.secret for r in rows if r.service == "alpaca"}
    if named or len({r.secret for r in rows}) != 1:
        return named
    name = _ASSIGNED_NAME.search(rows[0].context)
    return {rows[0].secret} if name and name.group(1).replace("-", "_") in _PARTNER_NAMES else set()


def group(rows: Iterable[Row], *, include_unclassified: bool = False) -> list[Leak]:
    """Merge rows into distinct leaks; an Alpaca key id gets every secret beside it in its file."""
    rows = list(rows)
    # A secret another vendor's rule claims is that vendor's, whatever words surround it elsewhere.
    foreign = {r.secret for r in rows if r.basis == "foreign"}
    rows = [replace(r, service=None, basis="foreign") if r.basis == "context" and r.secret in foreign else r for r in rows]
    beside: dict[tuple[str, str, str], list[Row]] = {}
    for row in rows:
        if _is_alpaca_secret(row):
            beside.setdefault(row.place, []).append(row)
    candidates = {row for group_ in beside.values() for row in group_}
    paired: set[str] = set()
    leaks: dict[tuple[str | None, str, bool], Leak] = {}

    def add(row: Row, *, secret_only: bool = False) -> Leak:
        leak = leaks.setdefault((row.service, row.secret, secret_only), Leak(row.service, row.secret, secret_only))
        leak.rules.add(row.rule)
        leak.sources.add((row.target, row.file, row.commit, row.line))
        leak.probeable = leak.probeable or (row.probeable and not secret_only)
        return leak

    for row in rows:
        if row in candidates or (row.service is None and not include_unclassified):
            continue
        leak = add(row)
        if row.service == "alpaca" and row.probeable:
            secret_rows = beside.get(row.place, [])
            partners = _partners(secret_rows)
            leak.partners |= partners
            leak.others |= {r.secret for r in secret_rows} - partners
            paired |= partners
    for place in sorted(beside):
        for row in beside[place]:
            if row.secret in paired:
                continue
            if row.service == "alpaca":
                add(row, secret_only=True)
            elif include_unclassified:
                add(row)
    for leak in leaks.values():
        leak.others -= leak.partners
    return sorted(leaks.values(), key=lambda leak: (leak.service or "~", leak.fingerprint))


def probe(leak: Leak, http: Http) -> Verdict:
    """Check a leak against its service's read-only endpoint, only when its format is the service's own."""
    service = SERVICES.get(leak.service or "")
    if service is None:
        return "unknown", "unclassified"
    if leak.secret_only:
        return "unknown", "Alpaca secret key without its key id: regenerate the pair"
    if service.probe is None or not leak.probeable:
        return "unknown", service.manual
    try:
        return service.probe(leak, http)
    except Exception as error:  # noqa: BLE001 - any failure must stay sanitized: report its type only
        return "unknown", f"probe failed ({type(error).__name__})"


def report(leak: Leak, verdict: Verdict | None) -> dict[str, object]:
    """Render a leak without secret material."""
    sources = sorted(leak.sources)
    record: dict[str, object] = {
        "service": leak.service or "unclassified",
        "fingerprint": leak.fingerprint,
        "sources": [{"target": t, "file": f, "commit": c, "line": n} for t, f, c, n in sources[:MAX_SOURCES]],
    }
    if len(sources) > MAX_SOURCES:
        record["more_sources"] = len(sources) - MAX_SOURCES
    if leak.secret_only:
        record["secret_only"] = True
    if leak.service is None:
        record["rules"] = sorted(leak.rules)
    if verdict is not None:
        record["status"], record["detail"] = verdict
    return record


def find_repos(root: Path) -> list[Path]:
    """Git repositories at or under ``root`` (bounded depth, heavy folders skipped, no symlinks)."""
    repos: list[Path] = []
    for dirpath, dirnames, _ in root.walk():
        if (dirpath / ".git").exists():
            repos.append(dirpath)
        depth = len(dirpath.relative_to(root).parts)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS) if depth < REPO_SEARCH_DEPTH else []
    return repos


def run_gitleaks(mode: str, target: Path) -> tuple[Findings, str | None]:
    """Run ``gitleaks git`` or ``gitleaks dir`` on ``target``; return its findings and any failure."""
    binary = shutil.which("gitleaks")
    if binary is None:
        return [], "gitleaks is not installed"
    with tempfile.TemporaryDirectory(prefix="keyprobe-") as empty:
        command = [
            binary, mode, str(target), "--config", str(CONFIG), "--report-format", "json", "--report-path", "-",
            "--no-banner", "--log-level", "warn", "--exit-code", "0", "--ignore-gitleaks-allow",
            "--gitleaks-ignore-path", empty, "--timeout", str(GITLEAKS_TIMEOUT_SECONDS),
        ]
        if mode == "git":
            command.insert(3, f"--log-opts={GIT_LOG_OPTS}")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")} | GIT_ENV
        try:
            result = subprocess.run(command, capture_output=True, text=True, env=env, cwd=empty,
                                    timeout=GITLEAKS_TIMEOUT_SECONDS + 60)
        except subprocess.TimeoutExpired:
            return [], f"gitleaks {mode} timed out"
    if result.returncode != 0:
        return [], f"gitleaks {mode} failed (exit {result.returncode})"
    try:
        findings = json.loads(result.stdout or "[]")
    except ValueError:
        return [], f"gitleaks {mode} returned unreadable output"
    findings = [f for f in findings if isinstance(f, dict)] if isinstance(findings, list) else []
    # gitleaks exits 0 with partial or no results when git fails or a file or folder can't be read;
    # it only logs that, as an error or a warning. Its one routine warning is the leak count.
    logged = (_ANSI.sub("", line).strip() for line in result.stderr.splitlines())
    if any(line and not _LEAK_COUNT.fullmatch(line) for line in logged):
        return findings, f"gitleaks {mode} logged problems: results may be incomplete"
    return findings, None


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse messages echo argument values; one could be a key pasted by mistake.
        self.print_usage(sys.stderr)
        print("keyprobe: invalid arguments", file=sys.stderr)
        raise SystemExit(2)


def _scopes(target: Path) -> list[tuple[str, str, Path]]:
    """(scope, gitleaks mode, path) for every repository history, repository config and folder under ``target``."""
    scopes: list[tuple[str, str, Path]] = []
    for repo in find_repos(target):
        scopes.append(("history", "git", repo))
        if (repo / ".git" / "config").is_file():
            scopes.append(("git config", "dir", repo / ".git" / "config"))
    return [*scopes, ("files", "dir", target)]


def main(argv: list[str], *, http: Http = http_get, scan: Scan = run_gitleaks) -> int:
    """Run the CLI, printing one JSON line per scope; return the exit code."""
    parser = _Parser(prog="keyprobe.py", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    scan_parser = commands.add_parser("scan", help="find leaked keys in repositories (all history) and folders")
    scan_parser.add_argument("paths", nargs="+", type=Path)
    scan_parser.add_argument("--probe", action="store_true", help="check each key against its service")
    scan_parser.add_argument("--all", action="store_true", help="also list findings of unknown services")
    args = parser.parse_args(argv)

    def emit(line: dict[str, object]) -> None:
        print(json.dumps(line), flush=True)

    try:
        fingerprint_key()
    except ProbeError as error:
        emit({"error": str(error)})
        return 1
    except OSError as error:
        emit({"error": f"cannot create the fingerprint key ({type(error).__name__})"})
        return 1
    verdicts: dict[tuple[object, ...], Verdict] = {}

    def verdict(leak: Leak) -> Verdict:
        key = (leak.service, leak.secret, leak.secret_only, frozenset(leak.partners), frozenset(leak.others))
        if key not in verdicts:
            verdicts[key] = probe(leak, http)
        return verdicts[key]

    failed = False
    for path in args.paths:
        target = path.expanduser().resolve()
        if not target.is_dir():
            emit({"target": str(target), "error": "not a folder"})
            failed = True
            continue
        for scope, mode, where in _scopes(target):
            findings, problem = scan(mode, where)
            leaks = group(to_rows(str(where), findings), include_unclassified=args.all)
            line: dict[str, object] = {
                "target": str(where), "scope": scope,
                "findings": [report(leak, verdict(leak) if args.probe and leak.service else None) for leak in leaks],
            }
            if mode == "git" or scope == "files":
                ignore = where / ".gitleaksignore"
                if ignore.is_file():
                    line["warnings"] = [f"{ignore}: gitleaks hides the findings it lists; read it"]
            if problem:
                line["error"] = problem
                failed = True
            emit(line)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
