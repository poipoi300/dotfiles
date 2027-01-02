#!/usr/bin/env python3
"""Coordinator-side review-round allocator and launch-metadata generator.

Keeps round identity strictly in coordinator-owned launch metadata (T3
`clientRequestId`, Claude `Agent.name`, Codex `spawn_agent.task_name`, and
Antigravity `invoke_subagent.Role`) so fresh reviewers receive blank-chat
prompts with zero round history or bookkeeping instructions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HOOKS_DIR = Path(os.path.abspath(__file__)).parents[3] / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import model_guard  # noqa: E402

VALID_LANES = ("review", "adversary")
VALID_KINDS = ("council", "review")
VALID_HARNESSES = ("all", "t3", "claude", "codex", "antigravity")
SAFE_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SAFE_TARGET_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$")
ISSUE_TARGET_RE = re.compile(r"^(?:(?:(pr|issue)[\s_-]*)?#?|#)(\d+)$", re.IGNORECASE)
REPO_ISSUE_TARGET_RE = re.compile(r"^([a-z0-9][a-z0-9._-]{0,40})#(\d+)$", re.IGNORECASE)
SEAT_ROUND_TOKEN_RE = re.compile(r"(?:^|-)(?:r\d+[a-z]?|round(?:[_-]?\d+[a-z]?)?)(?=$|-)", re.IGNORECASE)
TARGET_ROUND_TOKEN_RE = re.compile(r"(?:^|[\s_-])(?:r\d+[a-z]?|round\s*#?\s*\d+[a-z]?)(?=$|[\s_-])", re.IGNORECASE)


def _normalize_target(raw: str) -> tuple[str, str]:
    cleaned = raw.strip()
    if not cleaned or any(ch in cleaned for ch in "():/\\"):
        raise ValueError(f"Invalid target {raw!r}.")
    if m_repo := REPO_ISSUE_TARGET_RE.fullmatch(cleaned):
        repo, issue = m_repo.groups()
        return f"{repo.lower()}#{issue}", f"{repo.lower()}--issue-{issue}"
    if cleaned.isdigit():
        raise ValueError(f"Numeric target {raw!r} needs a prefix such as '#{cleaned}', 'issue-{cleaned}', or 'pr-{cleaned}'.")
    if m_issue := ISSUE_TARGET_RE.fullmatch(cleaned):
        prefix = (m_issue.group(1) or "issue").lower()
        return f"#{m_issue.group(2)}", f"{prefix}-{m_issue.group(2)}"
    if "#" in cleaned:
        raise ValueError(f"Invalid issue target {raw!r}; use '#<N>' or '<repo>#<N>'.")
    if TARGET_ROUND_TOKEN_RE.search(cleaned):
        raise ValueError(f"Target {raw!r} contains a round-like token.")
    slug = re.sub(r"\s+", "-", cleaned.lower())
    if not SAFE_TARGET_RE.fullmatch(slug) or len(slug) < 3 or slug in model_guard.GENERIC_LOOP_KEYS:
        raise ValueError(f"Target {raw!r} is too short, generic, or invalid; use '#<N>' or a specific topic.")
    if model_guard.EXPLICIT_WAVE_RE.search(slug.replace("-", " ")):
        raise ValueError(f"Target {raw!r} contains a wave qualifier; pass --wave instead.")
    return slug, slug


def _normalize_wave(raw: str | None) -> tuple[str | None, str | None]:
    if not raw or not raw.strip():
        return None, None
    match = model_guard.EXPLICIT_WAVE_RE.fullmatch(re.sub(r"\s+", " ", raw.strip()))
    if not match:
        raise ValueError(f"Wave {raw!r} is not recognized (use e.g. 'Wave A', 'Wave 1', 'Phase 2').")
    ident = match.group(2)
    title_ident = ident.upper() if len(ident) == 1 and ident.isalpha() else ident.lower()
    slug_ident = ident.lower()
    return f"{match.group(1).capitalize()} {title_ident}", f"{match.group(1).lower()}-{slug_ident}"


def _parse_seat_spec(raw: str, default_lane: str) -> tuple[str, str]:
    text = raw.strip()
    if not text:
        raise ValueError("Seat name must not be empty.")
    parts = text.split(":")
    if len(parts) > 2:
        raise ValueError(f"Seat spec {raw!r} may contain at most one ':lane' suffix.")
    seat_raw, lane = (parts[0].strip(), parts[1].strip().lower()) if len(parts) == 2 else (text, default_lane)
    if lane not in VALID_LANES:
        raise ValueError(f"Invalid lane {lane!r} in seat {raw!r}.")
    if any(ch in seat_raw for ch in "()/:\\") or re.search(r"\s", seat_raw):
        raise ValueError(f"Seat {seat_raw!r} must be kebab-case without whitespace or punctuation.")
    seat = re.sub(r"[^a-z0-9]+", "-", seat_raw.lower()).strip("-")
    if not seat or not SAFE_SLUG_RE.fullmatch(seat):
        raise ValueError(f"Seat {raw!r} does not normalize to an ASCII kebab-case identifier.")
    if SEAT_ROUND_TOKEN_RE.search(seat):
        raise ValueError(f"Seat {raw!r} collides with round syntax (r<N> / round-<N>); use a focus or non-r ID.")
    if model_guard.EXPLICIT_WAVE_RE.search(seat) or model_guard.EXPLICIT_WAVE_RE.search(seat.replace("-", " ")):
        raise ValueError(f"Seat {raw!r} collides with wave/phase syntax; use a non-wave ID (e.g. 'blind-p1').")
    if lane == "review" and model_guard.ADVERSARY_LANE_RE.search(seat):
        raise ValueError(f"Seat {raw!r} contains an adversary keyword in the 'review' lane; use '{seat}:adversary' or rename.")
    return seat, lane


def _lane_tokens(lane: str, kind: str) -> tuple[str, str, str]:
    if lane == "adversary":
        return "adversary", "Adversary", "adversary"
    return ("review", "Review", "reviewer") if kind == "review" else ("council", "Council", "reviewer")


def _build_seat(
    *,
    title_target: str,
    slug_prefix: str,
    title_wave: str | None,
    slug_wave: str | None,
    seat: str,
    lane: str,
    kind: str,
    round_num: int,
    parent: str | None,
    attempt: int = 1,
    harness: str = "all",
) -> dict[str, object]:
    if not 1 <= round_num <= 999 or not 1 <= attempt <= 99:
        raise ValueError(f"Out-of-range round ({round_num}) or attempt ({attempt}).")
    if lane == "review" and model_guard.ADVERSARY_LANE_RE.search(slug_prefix):
        raise ValueError(f"Target {title_target!r} contains an adversary keyword in a review-lane launch.")

    slug_kind, title_prefix, sub_type = _lane_tokens(lane, kind)
    full_prefix = f"{slug_prefix}-{slug_wave}" if slug_wave else slug_prefix
    retry_suffix = f"--try{attempt}" if attempt > 1 else ""
    slug = f"{full_prefix}--{slug_kind}-r{round_num}-{seat}{retry_suffix}"
    if parent:
        parent_tag = hashlib.sha256(parent.encode()).hexdigest()[:12]
        t3_id = f"{slug}--p{parent_tag}"
    else:
        t3_id = slug
    wave_part = f" {title_wave}" if title_wave else ""
    title = f"{title_prefix} {title_target}{wave_part} ({seat})"
    native_label = model_guard.native_review_label(slug)

    tkey, skey = model_guard.review_loop_keys(t3_id, title)
    if (
        not skey
        or model_guard.classify_thread_role(t3_id, title) != lane
        or model_guard.extract_review_round(t3_id, title) != round_num
        or model_guard.extract_review_round(native_label, "") != round_num
        or model_guard.review_loop_keys(native_label, "")[1] != skey
    ):
        raise ValueError(f"Metadata verification failed for slug={slug!r}, title={title!r} (lane={lane}, round={round_num}).")

    entry: dict[str, object] = {
        "seat": seat,
        "lane": lane,
        "round": round_num,
        "attempt": attempt,
        "loop_key": tkey or skey,
    }
    if harness in ("all", "t3"):
        entry["delegate_task"] = {"clientRequestId": t3_id, "title": title, "role": "review"}
    if harness in ("all", "claude"):
        entry["agent"] = {"name": slug, "description": title, "subagent_type": sub_type}
    if harness in ("all", "codex"):
        entry["spawn_agent"] = {"task_name": native_label, "agent_type": sub_type}
    if harness in ("all", "antigravity"):
        entry["invoke_subagent"] = {"Role": native_label, "TypeName": sub_type}
    return entry


def _load_round_file(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {"v": 1, "loops": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not read round file {path}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("v") != 1 or not isinstance(raw.get("loops"), dict):
        raise ValueError(f"Invalid round file schema in {path}.")
    return raw


def _save_round_file(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            stream.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


def _probe_keys(title_target: str, slug_prefix: str, title_wave: str | None, slug_wave: str | None, lane: str, kind: str) -> tuple[str | None, str]:
    slug_kind, title_prefix, _ = _lane_tokens(lane, kind)
    full_prefix = f"{slug_prefix}-{slug_wave}" if slug_wave else slug_prefix
    wave_part = f" {title_wave}" if title_wave else ""
    tkey, skey = model_guard.review_loop_keys(
        f"{full_prefix}--{slug_kind}-r1-probe",
        f"{title_prefix} {title_target}{wave_part} (probe)",
    )
    if not skey:
        raise ValueError(f"Target {title_target!r} (wave={title_wave!r}) did not yield stable loop keys.")
    return tkey, skey


def _emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))


def _parent_thread(args: argparse.Namespace) -> str | None:
    return (args.parent_thread or "").strip() or os.environ.get("T3CODE_THREAD_ID", "").strip() or None


def _require_t3_parent(harness: str, parent: str | None) -> None:
    if harness in ("all", "t3") and not parent:
        raise ValueError("T3 launch metadata needs the caller's thread ID. Pass --parent-thread if T3CODE_THREAD_ID is unset.")


def cmd_open(args: argparse.Namespace) -> int:
    title_target, slug_prefix = _normalize_target(args.target)
    title_wave, slug_wave = _normalize_wave(args.wave)

    parsed_seats: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw_seat in args.seats:
        pair = _parse_seat_spec(raw_seat, args.lane)
        if pair in seen:
            raise ValueError(f"Duplicate seat {pair[0]!r} in lane {pair[1]!r}.")
        seen.add(pair)
        parsed_seats.append(pair)

    home = Path(args.home).expanduser() if args.home else Path.home()
    parent = _parent_thread(args)
    _require_t3_parent(args.harness, parent)
    cap = model_guard.review_round_cap()
    round_file = Path(args.round_file).expanduser() if args.round_file else None
    state = _load_round_file(round_file) if round_file else {"v": 1, "loops": {}}
    loops_state = state["loops"]
    assert isinstance(loops_state, dict)

    lanes_meta: dict[str, dict[str, object]] = {}
    loop_key: str | None = None
    for lane in dict.fromkeys(ln for _, ln in parsed_seats):
        tkey, skey = _probe_keys(title_target, slug_prefix, title_wave, slug_wave, lane, args.kind)
        lane_key = tkey or skey
        loop_key = loop_key or lane_key
        live_num, live_un = model_guard.query_review_rounds(
            home, title_key=tkey, slug_key=skey, lane=lane, parent_thread=parent, transcript_path=args.transcript,
        )
        live_rounds = model_guard.effective_review_rounds(live_num, live_un)
        prev = loops_state.get(f"{lane_key}|{lane}")
        file_round = int(prev["round"]) if isinstance(prev, dict) and type(prev.get("round")) is int else 0
        floor = max(live_rounds, file_round)
        if args.round is not None:
            if args.round < 1 or args.round <= floor:
                raise ValueError(f"Cannot open round {args.round} for {lane_key!r} ({lane} lane): prior floor is {floor}; use 'seat' for the current round.")
            chosen = args.round
        else:
            chosen = floor + 1
        lanes_meta[lane] = {"round": chosen, "prior_rounds": floor, "cap": cap, "exceeds_cap": chosen > cap, "loop_key": lane_key}

    over_cap = any(bool(info["exceeds_cap"]) for info in lanes_meta.values())
    seats_out = [
        _build_seat(
            title_target=title_target, slug_prefix=slug_prefix, title_wave=title_wave, slug_wave=slug_wave,
            seat=seat, lane=lane, kind=args.kind, round_num=int(lanes_meta[lane]["round"]),
            parent=parent, harness=args.harness,
        )
        for seat, lane in parsed_seats
    ]
    output = {
        "target": title_target,
        "wave": title_wave,
        "loop_key": loop_key,
        "cap": cap,
        "exceeds_cap": over_cap,
        "lanes": {ln: {k: info[k] for k in ("round", "prior_rounds", "cap", "exceeds_cap")} for ln, info in lanes_meta.items()},
        "seats": seats_out,
    }
    if over_cap and not args.allow_over_cap:
        _emit(output)
        print(
            f"Review round cap ({cap}) exceeded for {loop_key!r}. Settle each open finding yourself and do "
            "not ask the user for another round. See agent-roles for a round the user asked for.",
            file=sys.stderr,
        )
        return 3

    if round_file is not None:
        for lane, info in lanes_meta.items():
            loops_state[f"{info['loop_key']}|{lane}"] = {
                "target": title_target, "slug_prefix": slug_prefix, "wave": title_wave,
                "slug_wave": slug_wave, "kind": args.kind, "lane": lane, "round": int(info["round"]), "parent": parent,
            }
        _save_round_file(round_file, state)
    _emit(output)
    return 0


def cmd_seat(args: argparse.Namespace) -> int:
    seat, lane = _parse_seat_spec(args.seat, args.lane)
    round_file = Path(args.round_file).expanduser() if args.round_file else None
    kind = args.kind
    parent = _parent_thread(args)

    if args.target:
        title_target, slug_prefix = _normalize_target(args.target)
        title_wave, slug_wave = _normalize_wave(args.wave)
        tkey, skey = _probe_keys(title_target, slug_prefix, title_wave, slug_wave, lane, kind)
        loop_key = tkey or skey
        if args.round is not None:
            round_num = args.round
        elif round_file is not None:
            entry = _load_round_file(round_file)["loops"].get(f"{loop_key}|{lane}")  # type: ignore[union-attr]
            if not isinstance(entry, dict) or type(entry.get("round")) is not int:
                raise ValueError(f"No open round for {loop_key!r} ({lane} lane) in {round_file}; run 'open' first or pass --round.")
            round_num = int(entry["round"])
            parent = entry.get("parent") or parent
            if not args.kind_explicit and entry.get("kind") in VALID_KINDS:
                kind = str(entry["kind"])
        else:
            raise ValueError("Provide --round <N> or --round-file <path>.")
    else:
        if round_file is None:
            raise ValueError("Provide --target with --round <N>, or --round-file <path>.")
        matches = [
            e for e in _load_round_file(round_file)["loops"].values()  # type: ignore[union-attr]
            if isinstance(e, dict) and e.get("lane") == lane and type(e.get("round")) is int
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected 1 open entry for lane {lane!r} in {round_file} (found {len(matches)}); pass --target.")
        entry = matches[0]
        title_target, slug_prefix = str(entry["target"]), str(entry["slug_prefix"])
        title_wave = str(entry["wave"]) if entry.get("wave") else None
        slug_wave = str(entry["slug_wave"]) if entry.get("slug_wave") else None
        round_num = int(entry["round"])
        parent = entry.get("parent") or parent
        if not args.kind_explicit and entry.get("kind") in VALID_KINDS:
            kind = str(entry["kind"])

    _require_t3_parent(args.harness, parent)
    _emit(_build_seat(
        title_target=title_target, slug_prefix=slug_prefix, title_wave=title_wave, slug_wave=slug_wave,
        seat=seat, lane=lane, kind=kind, round_num=round_num, attempt=args.attempt, parent=parent, harness=args.harness,
    ))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Allocate coordinator-side review rounds and launch metadata.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_open = sub.add_parser("open", help="Allocate the next review round and emit seat launch metadata.")
    p_open.add_argument("--target", required=True)
    p_open.add_argument("--seats", nargs="+", required=True)
    p_open.add_argument("--lane", choices=VALID_LANES, default="review")
    p_open.add_argument("--kind", choices=VALID_KINDS, default="council")
    p_open.add_argument("--wave", default=None)
    p_open.add_argument("--round", type=int, default=None)
    p_open.add_argument("--round-file", default=None)
    p_open.add_argument("--parent-thread", default=None)
    p_open.add_argument("--transcript", default=None)
    p_open.add_argument("--home", default=None)
    p_open.add_argument("--harness", choices=VALID_HARNESSES, default="all")
    p_open.add_argument("--allow-over-cap", action="store_true")
    p_open.set_defaults(func=cmd_open)

    p_seat = sub.add_parser("seat", help="Emit metadata for an extra serial seat or retry on an open round.")
    p_seat.add_argument("--seat", required=True)
    p_seat.add_argument("--target", default=None)
    p_seat.add_argument("--wave", default=None)
    p_seat.add_argument("--round", type=int, default=None)
    p_seat.add_argument("--round-file", default=None)
    p_seat.add_argument("--parent-thread", default=None)
    p_seat.add_argument("--lane", choices=VALID_LANES, default="review")
    p_seat.add_argument("--kind", choices=VALID_KINDS, default=None)
    p_seat.add_argument("--attempt", type=int, default=1)
    p_seat.add_argument("--harness", choices=VALID_HARNESSES, default="all")
    p_seat.set_defaults(func=cmd_seat)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "seat":
        args.kind_explicit = args.kind is not None
        if args.kind is None:
            args.kind = "council"
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
