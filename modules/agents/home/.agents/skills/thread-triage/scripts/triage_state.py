#!/usr/bin/env python3
"""Deterministic state for the thread-triage skill.

The script reads live thread snapshots from stdin and keeps verdicts between
runs, so only threads that changed are read again. It never calls T3 and never
touches a thread or a project file.

Exit codes: 0 success, 2 bad input or corrupt state, 3 thread already treated.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import Any

type Json = dict[str, Any]

SCHEMA_VERSION = 1

STATES = ("Handled", "Open items", "Working or Waiting", "Blocked")
DOOM_LOOPS = ("none", "suspected", "confirmed")
CONFIDENCES = ("high", "medium", "low")
FRICTION_TYPES = (
    "none",
    "repeated_failure",
    "missing_tool",
    "rule_conflict",
    "duplicate_work",
    "misrouted",
    "unneeded_output",
    "other",
)

ACTIVE_STATUSES = frozenset({"running", "waiting", "queued", "preparing", "starting"})
ERROR_STATUSES = frozenset({"failed", "interrupted", "cancelled", "rolled_back"})
SETTLEABLE_STATUSES = frozenset({"idle", "completed"})
STATUSES = ACTIVE_STATUSES | ERROR_STATUSES | SETTLEABLE_STATUSES

WATERMARK_FIELDS = ("updated_at", "item_count", "status", "snoozed_until")
LIVE_FIELDS = ("thread_id", "project_id", "title", "link", *WATERMARK_FIELDS)
JSON_THREAD_KEYS = {
    "thread_id": "threadId",
    "project_id": "projectId",
    "status": "status",
    "updated_at": "updatedAt",
    "item_count": "itemCount",
    "snoozed_until": "snoozedUntil",
    "title": "title",
    "link": "link",
    "settled_at": "settledAt",
}
NULL_TOKENS = frozenset({"", "-", "null", "none"})

L1_ENUMS = {
    "state": STATES,
    "doom_loop": DOOM_LOOPS,
    "confidence": CONFIDENCES,
    "friction_type": FRICTION_TYPES,
}
L1_TEXTS = ("thread_id", "one_liner", "closing_quote", "open_decision", "friction_quote")
L1_LISTS = ("unresolved_asks", "referenced_ids", "artifacts")
L1_INTEGERS = {"last_msg_pos": -1, "open_pr_count": 0, "open_issue_count": 0}
L1_FIELDS = (*L1_TEXTS, *L1_ENUMS, *L1_LISTS, *L1_INTEGERS, "needs_deep_dive", "doom_loop_evidence")
TEXT_LIMITS = {"one_liner": 160, "closing_quote": 300}
VERDICT_FIELDS = (*(field for field in L1_FIELDS if field != "thread_id"), "l1_state", "demotion_reason")
RECORD_FIELDS = (
    *LIVE_FIELDS,
    *VERDICT_FIELDS,
    "l1_raw",
    "settled_at",
    "settled_rule",
    "reopened_at",
    "loop_cleared_for",
    "overridden_rules",
    "run_id",
    "read_at",
    "last_seen_at",
)

MISS_SOURCES = ("reopened", "override")

MAX_ARTIFACTS = 3
MIN_LOOP_ATTEMPTS = 2
DOOM_PREVIEW = 5
FRICTION_THREADS = 2
RULE_REVIEW_MISSES = 2
RULES_WARN, RULES_MAX = 20, 25
LINES_WARN, LINES_MAX = 90, 100

RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
BATCH_FILE = re.compile(r"batch-(\d+)\.json")
NAMED_RULE = re.compile(r"^-[ \t]+`([a-z0-9][a-z0-9-]*)`:", re.MULTILINE)
GOALS_SECTION = re.compile(r"^## Goals[ \t]*$.*?(?=^##? |\Z)", re.MULTILINE | re.DOTALL)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


class TriageError(Exception):
    """Input, state, or usage problem that the caller must fix."""


# --- Values ---------------------------------------------------------------


def clean_text(value: str) -> str:
    """Strips whitespace and replaces lone surrogates, which cannot be saved as UTF-8."""
    return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace").strip()


def one_line(value: str) -> str:
    return " ".join(value.split())


def parse_time(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise TriageError(f"{label}: invalid ISO 8601 timestamp {value!r}") from error
    if parsed.tzinfo is None:
        raise TriageError(f"{label}: timestamp {value!r} needs a UTC offset or Z")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as error:
        raise TriageError(f"{label}: timestamp {value!r} is out of range in UTC") from error


def format_time(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def parse_ids(spec: str, label: str) -> list[str]:
    """Reads thread IDs from ``a,b`` or from ``@file`` (JSON array or plain list)."""
    text = spec
    if spec.startswith("@"):
        text = Path(spec[1:]).read_text(encoding="utf-8")
        if text.lstrip().startswith(("[", "{")):
            ids = parse_json(text, f"{label} file")
            if not isinstance(ids, list) or not all(isinstance(i, str) and i.strip() for i in ids):
                raise TriageError(f"{label}: the JSON file must be an array of thread ID strings")
            return unique(i.strip() for i in ids)
    return unique(re.split(r"[,\s]+", text.strip())) if text.strip() else []


# --- Files ----------------------------------------------------------------


def parse_json(text: str, label: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as error:  # JSONDecodeError, or an integer with too many digits
        raise TriageError(f"{label}: invalid JSON ({error})") from error
    except RecursionError as error:
        raise TriageError(f"{label}: JSON is nested too deeply") from error


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise TriageError(f"{path}: not valid UTF-8 ({error})") from error


def dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def write_atomic(path: Path, text: str) -> None:
    """Replaces ``path`` in one step, so readers never see a partial file."""
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise


def empty_environment() -> Json:
    return {
        "last_snapshot_at": None,
        "threads": {},
        "treated_threads": {},
        "excluded_threads": [],
        "self_audit": {"reopened_settles": 0, "user_overrides": 0, "rules": {}},
        "rejected_proposals": {},
        "accepted_proposals": {},
    }


def self_audit_errors(self_audit: Json) -> list[str]:
    """Lists what makes a stored self-audit unusable."""
    errors = [
        f"{field} must be a non-negative integer"
        for field in ("reopened_settles", "user_overrides")
        if type(self_audit.get(field)) is not int or self_audit[field] < 0
    ]
    rules = self_audit.get("rules")
    if not isinstance(rules, dict):
        return [*errors, "rules must be an object"]
    for name, rule in rules.items():
        misses = rule.get("misses") if isinstance(rule, dict) else None
        if not isinstance(misses, list):
            errors.append(f"rule {name!r} must hold a misses array")
        elif not all(
            isinstance(miss, dict)
            and isinstance(miss.get("thread_id"), str)
            and miss.get("source") in MISS_SOURCES
            and isinstance(miss.get("at"), str)
            for miss in misses
        ):
            errors.append(f"rule {name!r} has a malformed miss")
    return errors


def load_state(path: Path) -> Json:
    """Loads state, treating only a missing file as a first run."""
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "environments": {}}
    state = parse_json(read_text(path), str(path))
    if not isinstance(state, dict) or state.get("schema_version") != SCHEMA_VERSION:
        raise TriageError(f"{path}: expected an object with schema_version {SCHEMA_VERSION}")
    environments = state.get("environments")
    if not isinstance(environments, dict):
        raise TriageError(f"{path}: 'environments' must be an object")
    for name, environment in environments.items():
        for key, default in empty_environment().items():
            if not isinstance(environment, dict) or key not in environment:
                raise TriageError(f"{path}: environment {name!r} is missing {key!r}")
            if default is not None and not isinstance(environment[key], type(default)):
                raise TriageError(f"{path}: environment {name!r} has a malformed {key!r}")
        if errors := self_audit_errors(environment["self_audit"]):
            raise TriageError(f"{path}: environment {name!r}, self_audit: {'; '.join(errors)}")
        for thread_id, record in environment["threads"].items():
            label = f"{path}: environment {name!r}, thread {thread_id!r}"
            if not isinstance(record, dict):
                raise TriageError(f"{label}: record must be an object")
            if missing := [field for field in RECORD_FIELDS if field not in record]:
                raise TriageError(f"{label}: record is missing {', '.join(missing)}")
            if errors := l1_raw_errors(record["l1_raw"]):
                raise TriageError(f"{label}: l1_raw: {'; '.join(errors)}")
    return state


class Store:
    """Paths and state of one environment under the triage state directory."""

    def __init__(self, root: Path, environment_id: str) -> None:
        self.root = root
        self.environment_id = environment_id
        self.state_path = root / "state.json"
        self.runs = root / "runs"

    def read(self) -> Json:
        environments = load_state(self.state_path)["environments"]
        return environments.get(self.environment_id, empty_environment())

    @contextmanager
    def update(self) -> Iterator[Json]:
        """Yields the environment under a lock and saves it only if the body succeeds."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.root / ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = load_state(self.state_path)
            yield state["environments"].setdefault(self.environment_id, empty_environment())
            write_atomic(self.state_path, dump_json(state))


# --- Live snapshots -------------------------------------------------------


def build_live_thread(raw: Mapping[str, Any], label: str) -> Json:
    """Validates one snapshot row and normalizes its timestamps to UTC."""

    def text(field: str, *, required: bool) -> str:
        value = raw.get(field)
        if value is None and not required:
            return ""
        if not isinstance(value, str) or (required and not value.strip()):
            raise TriageError(f"{label}: {field} must be a non-empty string")
        return clean_text(value)

    status = text("status", required=True)
    if status not in STATUSES:
        raise TriageError(f"{label}: unknown status {status!r}; expected one of {sorted(STATUSES)}")
    item_count = raw.get("item_count")
    if type(item_count) is not int or item_count < 0:
        raise TriageError(f"{label}: item_count must be a non-negative integer, got {item_count!r}")
    snoozed_until = text("snoozed_until", required=False)
    return {
        "thread_id": text("thread_id", required=True),
        "project_id": text("project_id", required=False),
        "title": one_line(text("title", required=False)),
        "link": text("link", required=False),
        "updated_at": format_time(parse_time(text("updated_at", required=True), f"{label} updated_at")),
        "item_count": item_count,
        "status": status,
        "snoozed_until": (
            None
            if snoozed_until.lower() in NULL_TOKENS
            else format_time(parse_time(snoozed_until, f"{label} snoozed_until"))
        ),
        "settled": bool(raw.get("settled_at")),
    }


def tsv_rows(text: str) -> Iterator[tuple[str, Json]]:
    columns = ("thread_id", "project_id", "status", "updated_at", "item_count", "snoozed_until", "title")
    for number, line in enumerate(text.split("\n"), start=1):
        line = line.removesuffix("\r")
        if not line.strip() or (number == 1 and line.startswith("thread_id\t")):
            continue
        label = f"stdin line {number}"
        cells = line.split("\t", len(columns) - 1)
        if len(cells) < len(columns) - 1:
            raise TriageError(
                f"{label}: expected 6 or 7 tab-separated columns, got {len(cells)}"
                " (write '-' for an empty snoozed_until)"
            )
        row: Json = dict(zip(columns, cells))
        try:
            row["item_count"] = int(row["item_count"])
        except ValueError as error:
            raise TriageError(f"{label}: item_count {row['item_count']!r} is not an integer") from error
        yield label, row


def json_rows(text: str) -> Iterator[tuple[str, Json]]:
    rows = parse_json(text, "stdin")
    if not isinstance(rows, list):
        raise TriageError("stdin: expected a JSON array of thread objects")
    for number, row in enumerate(rows):
        label = f"stdin item {number}"
        if not isinstance(row, dict):
            raise TriageError(f"{label}: expected an object")
        yield label, {field: row.get(key, row.get(field)) for field, key in JSON_THREAD_KEYS.items()}


def parse_snapshot(text: str, input_format: str) -> dict[str, Json]:
    """Parses a live snapshot into threads keyed by ID, in input order."""
    if not text.strip():
        raise TriageError("stdin is empty; pass '[]' with --format json if no thread is unsettled")
    threads: dict[str, Json] = {}
    for label, raw in (json_rows if input_format == "json" else tsv_rows)(text):
        thread = build_live_thread(raw, label)
        if threads.setdefault(thread["thread_id"], thread) != thread:
            raise TriageError(f"{label}: thread {thread['thread_id']} appears twice with different values")
    return threads


def same_watermark(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    return all(first[field] == second[field] for field in WATERMARK_FIELDS)


# --- plan -----------------------------------------------------------------


def recheck_reasons(live: Json, prior: Json | None, now: datetime, stale_after: timedelta) -> list[str]:
    """Lists why a thread needs a new L1 read, most specific first; empty means skip."""
    snooze = live["snoozed_until"]
    overdue = snooze is not None and parse_time(snooze, "snoozed_until") <= now
    snoozed = snooze is not None and not overdue
    failed = live["status"] in ERROR_STATUSES
    if prior is None:
        checks = {"new_thread": True, "overdue_wakeup": overdue, "error_status": failed}
        return [reason for reason, applies in checks.items() if applies]

    unchanged = same_watermark(live, prior)
    active = live["status"] in ACTIVE_STATUSES
    stale = active and not snoozed and now - parse_time(live["updated_at"], "updated_at") >= stale_after
    checks = {
        "reopened_settle": bool(prior["reopened_at"]),
        "overdue_wakeup": overdue,
        "stale_running": unchanged and stale,
        "recheck_blocked": prior["state"] == "Blocked",
        "recheck_doom_loop": prior["doom_loop"] != "none",
        "recheck_links": prior["open_pr_count"] > 0 or prior["open_issue_count"] > 0,
        "error_status": failed,
        "watermark_changed": not unchanged,
        # Nothing visible would wake an idle, unsnoozed thread, so its wait may be over.
        "recheck_waiting": unchanged
        and prior["state"] == "Working or Waiting"
        and not (snoozed or active or overdue or failed),
    }
    return [reason for reason, applies in checks.items() if applies]


def after_position(live: Json, prior: Json | None) -> int | None:
    """Returns where a delta read may start, or None when the tail must be read."""
    if prior is None or prior["last_msg_pos"] < 0 or live["item_count"] < prior["item_count"]:
        return None
    return prior["last_msg_pos"]


def make_batches(targets: Iterable[Json], size: int) -> list[list[Json]]:
    """Packs threads into batches of at most ``size``, splitting a project only when it must."""
    projects: dict[str, list[Json]] = {}
    for target in targets:
        projects.setdefault(target["project_id"], []).append(target)
    chunks = [list(chunk) for threads in projects.values() for chunk in batched(threads, size)]
    packed: list[list[Json]] = []
    for chunk in sorted(chunks, key=len, reverse=True):
        home = next((batch for batch in packed if len(batch) + len(chunk) <= size), None)
        if home is None:
            packed.append(chunk)
        else:
            home.extend(chunk)
    return packed


def inspect_preferences(path: Path) -> Json:
    """Counts top-level ``- `rule-name`: ...`` lines outside HTML comments and ``## Goals``."""
    exists = path.exists()
    text = read_text(path) if exists else ""
    names = NAMED_RULE.findall(GOALS_SECTION.sub("", HTML_COMMENT.sub("", text)))
    rules = len(names)
    lines = len(text.splitlines())
    return {
        "path": str(path),
        "exists": exists,
        "rule_count": rules,
        "rule_names": names,
        "line_count": lines,
        "budget_warning": rules > RULES_WARN or lines > LINES_WARN,
        "over_budget": rules > RULES_MAX or lines > LINES_MAX,
    }


def rule_status(name: str, rule: Json) -> Json:
    """Counts distinct-thread misses; a reopen needs an override to count as a confirmed miss."""
    confirmed_threads = {miss["thread_id"] for miss in rule["misses"] if miss["source"] == "override"}
    confirmed = len(confirmed_threads)
    reopened = len({miss["thread_id"] for miss in rule["misses"] if miss["source"] == "reopened"} - confirmed_threads)
    return {
        "rule": name,
        "misses": confirmed,
        "confirmed_misses": confirmed,
        "unconfirmed_reopens": reopened,
        "rule_review_required": confirmed >= RULE_REVIEW_MISSES,
    }


def summarize_self_audit(self_audit: Json, run_reopened: list[Json]) -> Json:
    """Reports lifetime counts, and whether this run has anything to show for them."""
    rules = [rule_status(name, rule) for name, rule in sorted(self_audit["rules"].items())]
    to_review = [rule["rule"] for rule in rules if rule["rule_review_required"]]
    return {
        "reopened_settles": self_audit["reopened_settles"],
        "user_overrides": self_audit["user_overrides"],
        "run_reopened_settles": len(run_reopened),
        "rules": rules,
        "rules_requiring_review": to_review,
        "show_self_audit": bool(run_reopened or to_review),
    }


def add_rule_miss(self_audit: Json, name: str, thread_id: str, source: str, now: str) -> Json:
    """Records a miss; overriding a reopened or already-overridden thread does not add a duplicate."""
    rule = self_audit["rules"].setdefault(name, {"misses": []})
    if source == "override":
        if any(miss["thread_id"] == thread_id and miss["source"] == "override" for miss in rule["misses"]):
            return rule
        reopened = next(
            (miss for miss in rule["misses"] if miss["thread_id"] == thread_id and miss["source"] == "reopened"),
            None,
        )
        if reopened:
            reopened["source"] = source
            return rule
    rule["misses"].append({"thread_id": thread_id, "source": source, "at": now})
    return rule


def reopen_settled(environment: Json, record: Json, now: str) -> Json:
    """Turns a settled record that is live again into a counted reopen."""
    reopened = {
        "thread_id": record["thread_id"],
        "title": record["title"],
        "settled_at": record["settled_at"],
        "rule": record["settled_rule"],
    }
    environment["self_audit"]["reopened_settles"] += 1
    if record["settled_rule"]:
        add_rule_miss(environment["self_audit"], record["settled_rule"], record["thread_id"], "reopened", now)
    record.update(settled_at=None, settled_rule=None, reopened_at=now)
    return reopened


def prior_summary(prior: Json) -> Json:
    fields = ("state", "doom_loop", "one_liner", "closing_quote", "unresolved_asks", "open_decision")
    return {field: prior[field] for field in fields}


def command_plan(store: Store, args: argparse.Namespace) -> Json:
    now = format_time(args.now)
    run_id = args.run_id or f"{args.now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
    if not RUN_ID.fullmatch(run_id):
        raise TriageError(f"--run-id {run_id!r} may only hold letters, digits, '.', '_' and '-'")
    snapshot = parse_snapshot(sys.stdin.read(), args.format)
    preferences = inspect_preferences(store.root / "preferences.md")
    run_dir = store.runs / run_id

    with store.update() as environment:
        if run_dir.exists():
            raise TriageError(f"{run_dir} already exists; pick another --run-id")
        records = environment["threads"]
        environment["last_snapshot_at"] = now
        targets, carried, excluded, reopened = [], [], [], []
        for thread_id, thread in snapshot.items():
            live = {field: thread[field] for field in LIVE_FIELDS}
            exclusions = {
                "self_thread": thread_id == args.self_thread,
                "exclude_flag": thread_id in args.exclude,
                "recorded_exclusion": thread_id in environment["excluded_threads"],
                "already_settled": thread["settled"],
            }
            prior = records.get(thread_id)
            if prior and not thread["settled"]:
                prior["last_seen_at"] = now
            if reason := next((name for name, applies in exclusions.items() if applies), None):
                excluded.append({"thread_id": thread_id, "reason": reason})
                continue
            if prior and prior["settled_at"]:
                reopened.append(reopen_settled(environment, prior, now))
            treated = environment["treated_threads"].get(thread_id)
            reasons = recheck_reasons(live, prior, args.now, timedelta(hours=args.stale_hours))
            if prior and not reasons:
                verdict = {field: prior[field] for field in VERDICT_FIELDS}
                carried.append({**live, "verdict": verdict, "treated": treated})
                continue
            targets.append(
                {
                    **live,
                    "reason": reasons[0],
                    "reasons": reasons,
                    "after_position": after_position(live, prior),
                    "prior": prior_summary(prior) if prior else None,
                    "treated": treated,
                }
            )

        batches = [
            {
                "batch_id": f"{number:02d}",
                "output_file": str(run_dir / f"batch-{number:02d}.json"),
                "project_ids": unique(thread["project_id"] for thread in batch),
                "threads": batch,
            }
            for number, batch in enumerate(make_batches(targets, args.batch_size), start=1)
        ]
        plan = {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "environment_id": store.environment_id,
            "generated_at": now,
            "counts": {
                "live": len(snapshot),
                "to_read": len(targets),
                "carried_forward": len(carried),
                "excluded": len(excluded),
            },
            "batches": batches,
            "carried_forward": carried,
            "reopened_threads": reopened,
            "excluded": excluded,
            "self_audit_summary": summarize_self_audit(environment["self_audit"], reopened),
            "preferences_status": preferences,
        }
        run_dir.mkdir(mode=0o700, parents=True)
        write_atomic(run_dir / "plan.json", dump_json(plan))
    return plan


# --- merge: L1 validation -------------------------------------------------


def record_errors(raw: Json) -> list[str]:
    """Lists schema violations that make an L1 record unusable."""
    if missing := [field for field in L1_FIELDS if field not in raw]:
        return [f"missing fields: {', '.join(missing)}"]
    errors = [
        f"{field} must be one of {list(allowed)}, got {raw[field]!r}"
        for field, allowed in L1_ENUMS.items()
        if raw[field] not in allowed
    ]
    errors += [f"{field} must be a string" for field in L1_TEXTS if not isinstance(raw[field], str)]
    errors += [
        f"{field} must be an array of strings"
        for field in L1_LISTS
        if not isinstance(raw[field], list) or not all(isinstance(item, str) for item in raw[field])
    ]
    errors += [
        f"{field} must be an integer >= {minimum}, got {raw[field]!r}"
        for field, minimum in L1_INTEGERS.items()
        if type(raw[field]) is not int or raw[field] < minimum
    ]
    if not isinstance(raw["needs_deep_dive"], bool):
        errors.append("needs_deep_dive must be a boolean")
    evidence = raw["doom_loop_evidence"]
    if not (
        isinstance(evidence, dict)
        and isinstance(evidence.get("goal_quote"), str)
        and isinstance(evidence.get("attempt_quotes"), list)
        and all(isinstance(quote, str) for quote in evidence["attempt_quotes"])
    ):
        errors.append("doom_loop_evidence must hold a goal_quote string and an attempt_quotes string array")
    if isinstance(raw["one_liner"], str) and not raw["one_liner"].strip():
        errors.append("one_liner must not be empty")
    return errors


def l1_raw_errors(l1_raw: Any) -> list[str]:
    """Lists what makes a stored L1 assessment, as ``normalize_record`` returns it, unusable."""
    if not isinstance(l1_raw, dict):
        return ["must be an object"]
    errors = record_errors(l1_raw)
    if not isinstance(l1_raw.get("loop_claimed"), bool):
        errors.append("loop_claimed must be a boolean")
    return errors


def normalize_record(raw: Json) -> tuple[Json, list[str]]:
    """Cleans a schema-valid record and returns it with the corrections made.

    ``loop_claimed`` keeps an unproven loop claim, which must still stop a settle.
    """
    warnings = []
    if unknown := sorted(set(raw) - set(L1_FIELDS)):
        warnings.append(f"ignored unknown fields: {', '.join(unknown)}")
    record = {field: raw[field] for field in L1_FIELDS}
    record |= {field: clean_text(raw[field]) for field in L1_TEXTS}
    record |= {
        field: unique(text for item in raw[field] if (text := clean_text(item))) for field in L1_LISTS
    }
    record["one_liner"] = one_line(record["one_liner"])
    for field, limit in TEXT_LIMITS.items():
        if len(record[field]) > limit:
            record[field] = record[field][: limit - 1] + "…"
            warnings.append(f"{field} truncated to {limit} characters")
    if len(record["artifacts"]) > MAX_ARTIFACTS:
        record["artifacts"] = record["artifacts"][:MAX_ARTIFACTS]
        warnings.append(f"artifacts truncated to {MAX_ARTIFACTS} entries")
    if record["friction_type"] != "none" and not record["friction_quote"]:
        warnings.append(f"friction_type {record['friction_type']!r} dropped: friction_quote is empty")
        record["friction_type"] = "none"

    evidence = raw["doom_loop_evidence"]
    record["doom_loop_evidence"] = {
        "goal_quote": clean_text(evidence["goal_quote"]),
        "attempt_quotes": unique(text for quote in evidence["attempt_quotes"] if (text := clean_text(quote))),
    }
    record["loop_claimed"] = record["doom_loop"] != "none"
    if record["doom_loop"] == "confirmed":
        warnings.append("doom_loop 'confirmed' lowered to 'suspected': only L2 can confirm")
        record["doom_loop"] = "suspected"
    proven = (
        record["doom_loop_evidence"]["goal_quote"]
        and len(record["doom_loop_evidence"]["attempt_quotes"]) >= MIN_LOOP_ATTEMPTS
    )
    if record["loop_claimed"] and not proven:
        warnings.append(
            f"doom_loop 'suspected' lowered to 'none': needs a goal_quote and"
            f" {MIN_LOOP_ATTEMPTS} distinct attempt_quotes"
        )
        record["doom_loop"] = "none"
        record["needs_deep_dive"] = True
    return record, warnings


def load_l1_records(run_dir: Path, planned: Iterable[str]) -> tuple[dict[str, Json], list[Json]]:
    """Reads every batch file; bad files and records become issues, never silent gaps."""
    known = set(planned)
    records: dict[str, Json] = {}
    issues: list[Json] = []

    def report(path: Path, thread_id: str | None, severity: str, message: str) -> None:
        issues.append(
            {"file": path.name, "thread_id": thread_id, "severity": severity, "message": message}
        )

    numbered: list[tuple[int, str, Path]] = []
    for path in sorted(run_dir.glob("batch-*.json")):
        if match := BATCH_FILE.fullmatch(path.name):
            numbered.append((int(match.group(1)), path.name, path))
        else:
            report(path, None, "invalid", "expected batch-<digits>.json")

    for _, _, path in sorted(numbered):
        try:
            batch = parse_json(read_text(path), path.name)
        except TriageError as error:
            report(path, None, "invalid", str(error))
            continue
        if not isinstance(batch, list):
            report(path, None, "invalid", "expected a JSON array of records")
            continue
        for number, raw in enumerate(batch):
            thread_id = raw.get("thread_id") if isinstance(raw, dict) else None
            if not isinstance(thread_id, str) or not thread_id.strip():
                report(path, None, "invalid", f"item {number}: expected an object with a thread_id")
                continue
            thread_id = clean_text(thread_id)
            if thread_id not in known:
                report(path, thread_id, "invalid", "thread is not in the plan")
                continue
            if errors := record_errors(raw):
                report(path, thread_id, "invalid", "; ".join(errors))
                continue
            record, warnings = normalize_record(raw)
            if thread_id in records:
                warnings.append("duplicate record: this one replaces an earlier one")
            for warning in warnings:
                report(path, thread_id, "warning", warning)
            records[thread_id] = record
    return records, issues


def derive_verdict(l1_raw: Json, prior: Json | None, live: Json) -> Json:
    """Turns an L1 assessment into a verdict, keeping L2 loop rulings and demoting unsafe 'Handled'.

    ``live`` holds the watermark that ``l1_raw`` was read at. Deriving again without a new
    ruling changes nothing, so stored threads can go through here on every run.
    """
    verdict = {field: l1_raw[field] for field in L1_FIELDS if field != "thread_id"}
    verdict |= {"l1_state": l1_raw["state"], "demotion_reason": None}
    loop_claimed = l1_raw["loop_claimed"]
    if prior and prior["doom_loop"] == "confirmed":
        verdict["doom_loop"] = "confirmed"
        if l1_raw["doom_loop"] == "none":  # not claimed, or claimed without proof
            verdict["doom_loop_evidence"] = prior["doom_loop_evidence"]
    elif prior and prior["loop_cleared_for"] and same_watermark(prior["loop_cleared_for"], live):
        verdict["doom_loop"] = "none"
        verdict["doom_loop_evidence"] = {"goal_quote": "", "attempt_quotes": []}
        # L2 has looked at this content; only a blocker that is not about a loop needs more.
        verdict["needs_deep_dive"] = (
            l1_raw["needs_deep_dive"] and l1_raw["state"] == "Blocked" and not loop_claimed
        )
        loop_claimed = False

    if verdict["state"] != "Handled":
        return verdict
    causes = [
        f"{len(verdict['unresolved_asks'])} unresolved asks" if verdict["unresolved_asks"] else "",
        f"{verdict['open_pr_count']} open PRs" if verdict["open_pr_count"] else "",
        f"{verdict['open_issue_count']} open issues" if verdict["open_issue_count"] else "",
        f"doom_loop {verdict['doom_loop']}" if verdict["doom_loop"] != "none" else "",
        "unproven doom_loop claim" if loop_claimed and verdict["doom_loop"] == "none" else "",
    ]
    if reason := ", ".join(cause for cause in causes if cause):
        verdict["state"] = "Blocked" if prior and prior["state"] == "Blocked" else "Open items"
        verdict["demotion_reason"] = f"L1 said Handled, but: {reason}"
    return verdict


# --- merge: digest --------------------------------------------------------


def friction_digest(entries: Iterable[Json], environment: Json) -> Json:
    """Groups friction by type; a type qualifies on two threads or on one doom loop."""
    groups: dict[str, list[Json]] = {}
    for entry in entries:
        if entry["friction_type"] != "none":
            groups.setdefault(entry["friction_type"], []).append(entry)

    proposals, suppressed = [], []
    for key in (friction for friction in FRICTION_TYPES if friction in groups):
        group = groups[key]
        thread_ids = [entry["thread_id"] for entry in group]
        loops = [entry["thread_id"] for entry in group if entry["doom_loop"] != "none"]
        if len(group) < FRICTION_THREADS and not loops:
            continue
        decisions = {
            decision: environment[f"{decision}_proposals"][key]
            for decision in ("rejected", "accepted")
            if key in environment[f"{decision}_proposals"]
        }
        judged = {thread_id for decision in decisions.values() for thread_id in decision["threads"]}
        new_ids = [thread_id for thread_id in thread_ids if thread_id not in judged]
        if decisions and not new_ids:
            suppressed.append({"key": key, "thread_ids": thread_ids, "decision": " and ".join(decisions)})
            continue
        proposals.append(
            {
                "key": key,
                "thread_count": len(group),
                "thread_ids": thread_ids,
                "doom_loop_thread_ids": loops,
                "new_thread_ids": new_ids,
                "quotes": [
                    {"thread_id": entry["thread_id"], "quote": entry["friction_quote"]} for entry in group
                ],
            }
        )
    return {
        "counts": {key: len(group) for key, group in sorted(groups.items())},
        "proposals": proposals,
        "suppressed": suppressed,
    }


def thread_links(entries: Iterable[Json]) -> Json:
    """Links threads by shared project and by explicitly referenced IDs only."""
    entries = list(entries)
    active = {entry["thread_id"] for entry in entries}
    projects: dict[str, list[str]] = {}
    for entry in entries:
        if entry["project_id"]:
            projects.setdefault(entry["project_id"], []).append(entry["thread_id"])
    return {
        "projects": {project: ids for project, ids in projects.items() if len(ids) > 1},
        "references": [
            {"from": entry["thread_id"], "to": target, "target_active": target in active}
            for entry in entries
            for target in entry["referenced_ids"]
            if target != entry["thread_id"]
        ],
    }


def build_digest(
    plan: Json, entries: list[Json], unassessed: list[Json], settled: list[str], issues: list[Json], environment: Json
) -> Json:
    """Places every active thread in one section, in CEO reading order.

    A thread that was not read but keeps an urgent verdict is listed there and in ``unassessed``.
    """
    loop_rank = {"confirmed": 0, "suspected": 1, "none": 2}
    urgent = sorted(
        (entry for entry in entries if entry["state"] == "Blocked" or entry["doom_loop"] != "none"),
        key=lambda entry: (loop_rank[entry["doom_loop"]], entry["updated_at"], entry["thread_id"]),
    )
    urgent_ids = {entry["thread_id"] for entry in urgent}
    calm = {
        state: [
            entry for entry in entries if entry["state"] == state and entry["thread_id"] not in urgent_ids
        ]
        for state in STATES
    }
    reopened = plan["reopened_threads"]
    return {
        "run_id": plan["run_id"],
        "environment_id": plan["environment_id"],
        "generated_at": plan["generated_at"],
        "counts": {
            "active": len(entries) + sum(not entry["kept_prior_verdict"] for entry in unassessed),
            "blocked_and_doom_loops": len(urgent),
            "handled_candidates": len(calm["Handled"]),
            "open_items": len(calm["Open items"]),
            "working_or_waiting": len(calm["Working or Waiting"]),
            "unassessed": len(unassessed),
        },
        "self_audit": {
            **summarize_self_audit(environment["self_audit"], reopened),
            "reopened_this_run": reopened,
        },
        "blocked_and_doom_loops": {
            "total": len(urgent),
            "preview": urgent[:DOOM_PREVIEW],
            "remaining": urgent[DOOM_PREVIEW:],
        },
        "handled_candidates": calm["Handled"],
        "open_items": calm["Open items"],
        "workflow_friction": friction_digest(entries, environment),
        "working_or_waiting_news": calm["Working or Waiting"],
        "unassessed": unassessed,
        "settled_since_plan": settled,
        "cross_thread_links": thread_links(entries),
        "validation_issues": issues,
    }


def render_thread(entry: Json) -> list[str]:
    title = entry["title"] or entry["thread_id"]
    name = entry["link"] or f"**{title}** (`{entry['thread_id']}`)"
    lines = [f"- {name}: {entry['one_liner']}"]
    if entry["doom_loop"] != "none":
        evidence = entry["doom_loop_evidence"]
        lines.append(f"  - Doom loop ({entry['doom_loop']}). Goal: \"{one_line(evidence['goal_quote'])}\"")
        lines += [f"  - Attempt: \"{one_line(quote)}\"" for quote in evidence["attempt_quotes"]]
    if entry["open_decision"]:
        lines.append(f"  - Decision: {one_line(entry['open_decision'])}")
    lines += [f"  - Unresolved: {one_line(ask)}" for ask in entry["unresolved_asks"]]
    if entry["demotion_reason"]:
        lines.append(f"  - {entry['demotion_reason']}")
    if entry["unassessed_reason"]:
        lines.append(f"  - Not re-read this run, verdict is from an earlier one: {entry['unassessed_reason']}")
    if entry["treated"]:
        lines.append(f"  - Already treated: {one_line(entry['treated']['treatment'])}")
    if entry["artifacts"]:
        lines.append(f"  - Artifacts: {', '.join(one_line(artifact) for artifact in entry['artifacts'])}")
    return lines


def render_digest(digest: Json) -> str:
    """Renders the digest as Markdown, leaving out empty sections."""
    counts = digest["counts"]
    summary = f"{counts['active']} active threads"
    if counts["unassessed"]:
        summary += f", {counts['unassessed']} not assessed this run"
    lines = [f"# Thread triage {digest['run_id']}", "", f"{summary}."]

    def section(title: str, body: Iterable[str]) -> None:
        if body := list(body):
            lines.extend(["", f"## {title}", "", *body])

    def threads(entries: Iterable[Json]) -> list[str]:
        return [line for entry in entries for line in render_thread(entry)]

    audit = digest["self_audit"]
    if audit["show_self_audit"]:
        body = [
            f"- Settled threads reopened: {audit['run_reopened_settles']} this run, {audit['reopened_settles']} in total",
            f"- Verdicts overridden: {audit['user_overrides']} in total",
        ]
        for rule in audit["rules"]:
            review = " (review this rule)" if rule["rule_review_required"] else ""
            body.append(
                f"- Rule `{rule['rule']}`: {rule['confirmed_misses']} confirmed misses,"
                f" {rule['unconfirmed_reopens']} unconfirmed reopens{review}"
            )
        section("Self-audit", body)
    urgent = digest["blocked_and_doom_loops"]
    body = threads(urgent["preview"])
    if urgent["remaining"]:
        body.append(f"- {len(urgent['remaining'])} more not shown")
    section(f"Blocked and doom loops ({urgent['total']})", body)
    section(f"Handled candidates ({counts['handled_candidates']})", threads(digest["handled_candidates"]))
    section(f"Open items ({counts['open_items']})", threads(digest["open_items"]))
    section(
        "Workflow friction",
        (
            f"- `{proposal['key']}` in {proposal['thread_count']} threads: "
            + "; ".join(f'"{one_line(quote["quote"])}"' for quote in proposal["quotes"])
            for proposal in digest["workflow_friction"]["proposals"]
        ),
    )
    section(f"NEWS: working or waiting ({counts['working_or_waiting']})", threads(digest["working_or_waiting_news"]))
    section(
        f"Not assessed ({counts['unassessed']})",
        (
            f"- **{entry['title'] or entry['thread_id']}** (`{entry['thread_id']}`): {entry['unassessed_reason']}"
            + (" (earlier verdict kept above)" if entry["kept_prior_verdict"] else "")
            for entry in digest["unassessed"]
        ),
    )
    return "\n".join(lines) + "\n"


def load_plan(path: Path, environment_id: str) -> Json:
    if not path.exists():
        raise TriageError(f"{path}: plan not found; run 'plan' first or pass --plan")
    plan = parse_json(read_text(path), str(path))
    required = ("run_id", "environment_id", "generated_at", "batches", "carried_forward", "reopened_threads")
    if not isinstance(plan, dict) or any(key not in plan for key in required):
        raise TriageError(f"{path}: not a triage plan (needs {', '.join(required)})")
    if plan["environment_id"] != environment_id:
        raise TriageError(f"{path}: plan is for environment {plan['environment_id']!r}, not {environment_id!r}")
    return plan


def command_merge(store: Store, args: argparse.Namespace) -> Json:
    now = format_time(args.now)
    run_dir: Path = args.run_dir
    if not run_dir.is_dir():
        raise TriageError(f"--run-dir {run_dir} is not a directory")
    plan = load_plan(args.plan or run_dir / "plan.json", store.environment_id)
    targets = {thread["thread_id"]: thread for batch in plan["batches"] for thread in batch["threads"]}
    carried = {thread["thread_id"]: thread for thread in plan["carried_forward"]}
    l1_records, issues = load_l1_records(run_dir, [*targets, *carried])
    invalid = {
        issue["thread_id"]: issue["message"] for issue in issues if issue["severity"] == "invalid"
    }

    with store.update() as environment:
        records = environment["threads"]
        entries, unassessed, settled = [], [], []
        for thread_id, planned in (targets | carried).items():
            live = {field: planned[field] for field in LIVE_FIELDS}
            prior = records.get(thread_id)
            treated = environment["treated_threads"].get(thread_id)
            if thread_id in l1_records:
                defaults = {
                    "settled_at": None,
                    "settled_rule": None,
                    "loop_cleared_for": None,
                    "overridden_rules": [],
                }
                prior = records[thread_id] = {
                    **defaults,
                    **(prior or {}),
                    **live,
                    **derive_verdict(l1_records[thread_id], prior, live),
                    "l1_raw": l1_records[thread_id],
                    "run_id": plan["run_id"],
                    "read_at": now,
                    "last_seen_at": plan["generated_at"],
                    "reopened_at": None,
                }
            elif prior:
                prior.update(derive_verdict(prior["l1_raw"], prior, prior))
            if prior and prior["settled_at"]:
                settled.append(thread_id)
                continue

            failure = None
            if thread_id in targets and thread_id not in l1_records:
                failure = invalid.get(thread_id, "no L1 record was written")
                # A failed read must not hide a known loop or blocker, nor vouch for any other verdict.
                kept = prior is not None and (prior["state"] == "Blocked" or prior["doom_loop"] != "none")
                unassessed.append(
                    {
                        **live,
                        "prior_state": prior["state"] if prior else None,
                        "kept_prior_verdict": kept,
                        "unassessed_reason": failure,
                    }
                )
                if not kept:
                    continue
            verdict = prior or planned["verdict"]
            entries.append(
                {
                    **live,
                    **{field: verdict[field] for field in VERDICT_FIELDS},
                    "source": "read" if thread_id in l1_records else "carried_forward",
                    "unassessed_reason": failure,
                    "treated": treated,
                    "overridden_rules": verdict.get("overridden_rules", []),
                }
            )
        digest = build_digest(plan, entries, unassessed, settled, issues, environment)

    if args.out_md:
        write_atomic(run_dir / "digest.md" if args.out_md is True else args.out_md, render_digest(digest))
    return digest


# --- check-settle ---------------------------------------------------------


def settle_rejections(live: Json | None, stored: Json | None, now: datetime, *, blocked: bool) -> list[str]:
    """Lists every reason a candidate may not be settled; empty means approved."""
    if live is None or live["settled"] or (stored and stored["settled_at"]):
        return ["already_settled_or_missing"]
    snooze = live["snoozed_until"]
    checks = {
        "stale_snapshot": stored is None or stored["reopened_at"] or not same_watermark(live, stored),
        "active_or_error_status": live["status"] not in SETTLEABLE_STATUSES,
        "snoozed": snooze is not None and parse_time(snooze, "snoozed_until") > now,
        "live_blocker": blocked,
    }
    if stored:
        checks |= {
            "not_handled": stored["state"] != "Handled",
            "doom_loop_flag": stored["doom_loop"] != "none",
            "unresolved_asks": stored["unresolved_asks"],
            "open_links": stored["open_pr_count"] > 0 or stored["open_issue_count"] > 0,
        }
    return [reason for reason, applies in checks.items() if applies]


def command_check_settle(store: Store, args: argparse.Namespace) -> Json:
    candidates = parse_ids(args.candidates, "--candidates")
    if not candidates and not args.candidates.startswith("@"):
        raise TriageError("--candidates holds no thread ID")
    blocked = set(parse_ids(args.blocked_ids, "--blocked-ids"))
    snapshot = parse_snapshot(sys.stdin.read(), args.format)
    records = store.read()["threads"]
    reasons = {
        thread_id: settle_rejections(
            snapshot.get(thread_id), records.get(thread_id), args.now, blocked=thread_id in blocked
        )
        for thread_id in candidates
    }
    return {
        "approved": [thread_id for thread_id, found in reasons.items() if not found],
        "rejected": [{"thread_id": thread_id, "reasons": found} for thread_id, found in reasons.items() if found],
    }


# --- record ---------------------------------------------------------------


class AlreadyTreated(Exception):
    """The thread already used its one treatment."""

    def __init__(self, thread_id: str, earlier: Json) -> None:
        super().__init__(f"thread {thread_id} was already treated at {earlier['treated_at']}; escalate to the user")
        self.result = {"status": "already_treated", "thread_id": thread_id, "earlier_treatment": earlier}


def check_record_usage(args: argparse.Namespace) -> None:
    """Rejects flag combinations that would otherwise be ignored."""
    decision = args.reject_proposal or args.accept_proposal
    actions = (
        args.settled, args.treated, args.confirm_doom_loop, args.clear_doom_loop,
        args.override, args.reset_rule, decision, args.exclude, args.include,
    )  # fmt: skip
    problems = {
        "nothing to record; pass at least one action flag": not any(actions),
        "--treated and --treatment go together": bool(args.treated) != bool(args.treatment and args.treatment.strip()),
        "--override needs --rule": args.override and not args.rule,
        "--rule needs --settled or --override": args.rule is not None and not (args.settled or args.override),
        "--rule must not be blank": args.rule is not None and not args.rule.strip(),
        "--reset-rule must not be blank": any(not name.strip() for name in args.reset_rule),
        "a rule cannot be overridden and reset at once": args.override and args.rule in args.reset_rule,
        "--reject-proposal needs --threads": args.reject_proposal and not args.threads,
        "--threads needs --reject-proposal or --accept-proposal": args.threads and not decision,
        "a thread cannot be confirmed and cleared at once": set(args.confirm_doom_loop) & set(args.clear_doom_loop),
        "a thread cannot be excluded and included at once": set(args.exclude) & set(args.include),
    }
    if problem := next((message for message, applies in problems.items() if applies), None):
        raise TriageError(problem)


def decide_proposal(environment: Json, key: str, decision: str, threads: Iterable[str], now: str) -> Json:
    """Stores a proposal decision with all evidence judged so far, dropping the opposite decision."""
    opposite = {"rejected": "accepted", "accepted": "rejected"}[decision]
    earlier = [
        environment[f"{kind}_proposals"].pop(key, {"threads": []})["threads"] for kind in (decision, opposite)
    ]
    judged = unique([*earlier[0], *earlier[1], *threads])
    environment[f"{decision}_proposals"][key] = {"threads": judged, "decided_at": now}
    return {"key": key, "decision": decision, "threads": judged}


def command_record(store: Store, args: argparse.Namespace) -> Json:
    check_record_usage(args)
    now = format_time(args.now)
    result: Json = {"status": "ok"}
    with store.update() as environment:
        records = environment["threads"]
        # A pruned thread has no record but keeps its treatment, so this check comes first.
        if args.treated and (earlier := environment["treated_threads"].get(args.treated)):
            raise AlreadyTreated(args.treated, earlier)
        treated_ids = [args.treated] if args.treated else []
        touched = unique([*args.settled, *treated_ids, *args.confirm_doom_loop, *args.clear_doom_loop])
        if unknown := [thread_id for thread_id in touched if thread_id not in records]:
            raise TriageError(f"unknown threads (not in a merged run): {', '.join(unknown)}")

        if args.treated:
            environment["treated_threads"][args.treated] = {
                "treatment": args.treatment.strip(),
                "treated_at": now,
            }
            result["treated"] = args.treated
        for thread_id in args.settled:
            records[thread_id].update(settled_at=now, settled_rule=args.rule)
        for thread_id in args.confirm_doom_loop:
            record = records[thread_id]
            record.update(doom_loop="confirmed", loop_cleared_for=None)
            record.update(derive_verdict(record["l1_raw"], record, record))
        for thread_id in args.clear_doom_loop:
            record = records[thread_id]
            cleared_for = {field: record[field] for field in WATERMARK_FIELDS}
            record.update(doom_loop="none", loop_cleared_for=cleared_for)
            record.update(derive_verdict(record["l1_raw"], record, record))
        for thread_id in args.override:
            environment["self_audit"]["user_overrides"] += 1
            rule = add_rule_miss(environment["self_audit"], args.rule, thread_id, "override", now)
            result |= rule_status(args.rule, rule)
            if record := records.get(thread_id):
                record["overridden_rules"] = unique([*record["overridden_rules"], args.rule])
        for name in args.reset_rule:
            environment["self_audit"]["rules"].pop(name, None)
        if args.reset_rule:
            result["reset_rules"] = unique(args.reset_rule)

        if args.reject_proposal:
            threads = parse_ids(args.threads, "--threads")
            result["proposal"] = decide_proposal(environment, args.reject_proposal, "rejected", threads, now)
        elif args.accept_proposal:
            seen = [i for i, record in records.items() if record["friction_type"] == args.accept_proposal]
            threads = [*seen, *parse_ids(args.threads or "", "--threads")]
            result["proposal"] = decide_proposal(environment, args.accept_proposal, "accepted", threads, now)
        kept = [i for i in environment["excluded_threads"] if i not in args.include]
        environment["excluded_threads"] = unique([*kept, *args.exclude])

    lists = ("settled", "confirm_doom_loop", "clear_doom_loop", "override", "exclude", "include")
    return result | {name: getattr(args, name) for name in lists if getattr(args, name)}


# --- prune ----------------------------------------------------------------


def command_prune(store: Store, args: argparse.Namespace) -> Json:
    try:
        cutoff = args.now - timedelta(days=args.days)
    except OverflowError as exc:
        raise TriageError("--days is out of range") from exc
    with store.update() as environment:

        def expired(record: Json) -> bool:
            if record["settled_at"]:
                return parse_time(record["settled_at"], "settled_at") < cutoff
            absent = record["last_seen_at"] != environment["last_snapshot_at"]
            return absent and parse_time(record["last_seen_at"], "last_seen_at") < cutoff

        removed = [thread_id for thread_id, record in environment["threads"].items() if expired(record)]
        for thread_id in removed:
            del environment["threads"][thread_id]  # 'treated_threads' stays: one treatment per thread, ever

        # Only directories that 'plan' created are ours to delete.
        plans = sorted(
            store.runs.glob("*/plan.json"),
            key=lambda path: (path.stat().st_mtime_ns, path.parent.name),
            reverse=True,
        )
        old_runs = [path.parent for path in plans[args.keep_runs :] if not path.parent.is_symlink()]
        for run_dir in old_runs:
            shutil.rmtree(run_dir)
    return {
        "removed_threads": removed,
        "kept_threads": len(environment["threads"]),
        "removed_runs": sorted(run_dir.name for run_dir in old_runs),
    }


# --- CLI ------------------------------------------------------------------


def integer_from(minimum: int):
    def parse(text: str) -> int:
        value = int(text)
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be at least {minimum}")
        return value

    return parse


def cli_time(text: str) -> datetime:
    try:
        return parse_time(text, "--now")
    except TriageError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def positive_hours(text: str) -> float:
    value = float(text)
    if not 0 < value < 1e6:
        raise argparse.ArgumentTypeError("must be a positive number of hours")
    return value


def default_state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "t3-triage"


def build_parser() -> argparse.ArgumentParser:
    def global_flags(*, suppress: bool) -> argparse.ArgumentParser:
        """Global flags work before and after the subcommand; only the first set has defaults."""

        def default(value: Any) -> Any:
            return argparse.SUPPRESS if suppress else value

        flags = argparse.ArgumentParser(add_help=False)
        flags.add_argument(
            "--state-dir", type=Path, default=default(default_state_dir()),
            help="state directory (default: $XDG_STATE_HOME/t3-triage)",
        )  # fmt: skip
        flags.add_argument("--env", default=default("local"), help="environment ID (default: local)")
        flags.add_argument(
            "--now", type=cli_time, default=default(datetime.now(UTC)), help="ISO 8601 time, for tests"
        )
        return flags

    parser = argparse.ArgumentParser(
        description="Plan, merge, and record T3 thread triage runs.", parents=[global_flags(suppress=False)]
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, handler: Any, summary: str) -> argparse.ArgumentParser:
        subparser = commands.add_parser(
            name, help=summary, description=summary, parents=[global_flags(suppress=True)]
        )
        subparser.set_defaults(handler=handler)
        return subparser

    plan = command("plan", command_plan, "Choose which live threads need an L1 read (snapshot on stdin).")
    plan.add_argument("--format", choices=("tsv", "json"), default="tsv")
    plan.add_argument("--self-thread", help="ID of the thread that runs the triage")
    plan.add_argument("--exclude", action="append", default=[], metavar="ID")
    plan.add_argument("--batch-size", type=integer_from(1), default=6)
    plan.add_argument("--stale-hours", type=positive_hours, default=2.0)
    plan.add_argument("--run-id")

    merge = command("merge", command_merge, "Validate L1 batches, update state, and print the digest.")
    merge.add_argument("--run-dir", type=Path, required=True)
    merge.add_argument("--plan", type=Path, help="default: <run-dir>/plan.json")
    merge.add_argument(
        "--out-md", type=Path, nargs="?", const=True, metavar="PATH",
        help="also write Markdown (default path: <run-dir>/digest.md)",
    )  # fmt: skip

    settle = command("check-settle", command_check_settle, "Gate settle candidates against a fresh snapshot on stdin.")
    settle.add_argument("--format", choices=("tsv", "json"), default="tsv")
    settle.add_argument("--candidates", required=True, help="id1,id2 or @file")
    settle.add_argument("--blocked-ids", default="", help="IDs with a live blocker: id1,id2 or @file")

    record = command("record", command_record, "Record outcomes; all flags in one call apply together or not at all.")
    for flag in ("--settled", "--confirm-doom-loop", "--clear-doom-loop", "--override", "--exclude", "--include"):
        record.add_argument(flag, action="append", default=[], metavar="ID")
    record.add_argument("--rule", help="preference rule behind --settled or --override")
    record.add_argument(
        "--reset-rule", action="append", default=[], metavar="NAME",
        help="clear the recorded misses of a rule that was fixed or retired",
    )  # fmt: skip
    record.add_argument("--treated", metavar="ID", help="thread that gets its one treatment")
    record.add_argument("--treatment", metavar="TEXT")
    decision = record.add_mutually_exclusive_group()
    friction_keys = [key for key in FRICTION_TYPES if key != "none"]
    decision.add_argument("--reject-proposal", choices=friction_keys, metavar="KEY")
    decision.add_argument("--accept-proposal", choices=friction_keys, metavar="KEY")
    record.add_argument("--threads", help="evidence threads of the proposal: id1,id2 or @file")

    prune = command("prune", command_prune, "Drop old settled or absent threads and old run directories.")
    prune.add_argument("--days", type=integer_from(0), default=14)
    prune.add_argument("--keep-runs", type=integer_from(0), default=5)
    return parser


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    args = build_parser().parse_args()
    try:
        result = args.handler(Store(args.state_dir.expanduser().absolute(), args.env), args)
    except AlreadyTreated as error:
        sys.stdout.write(dump_json(error.result))
        print(f"error: {error}", file=sys.stderr)
        return 3
    except (TriageError, OSError, UnicodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(dump_json(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
