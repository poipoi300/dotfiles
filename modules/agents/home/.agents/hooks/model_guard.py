"""Factor-derived efficiency guards for subagent, delegate, and thread launches.

Enforces model-agnostic checks without hardcoding model version slugs:
1. Default-deny delegated child/subagent sessions from spawning nested subagents unless explicitly authorized.
2. Block review/council delegation prompts that leak a numeric target score / pass threshold.
3. Block `t3_thread_send` for reviews/re-reviews or recycling delegated threads onto new tasks.
4. Block Claude `effort="max"` / `"ultrathink"` unless explicitly opted in with `[max-effort: <reason>]`.
5. Enforce active worktree/builder concurrency caps and host RAM/disk/`/dev/shm` headroom before launching builders.
6. Block Claude native transcript forks when the parent context exceeds 150k tokens.
7. Block Antigravity subagents from inheriting a non-Gemini third-party (`3p`) pool model.
8. Require an explicit `[ultra: <reason>]` opt-in when delegating to an ultra-tier model
   (blended token rate >= 3x the provider's standard tier in live local rate metadata).
9. Enforce review-round caps (default 5 per loop/lane) and delegated builder follow-up turn caps
   (default 6 completed runs, automatic wake-ups excluded) unless explicitly opted in with
   `[extend-review: <reason>]` / `[extend-builder: <reason>]`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.path.abspath(__file__)).parent.parent
if str(ROOT / "usage") not in sys.path:
    sys.path.insert(0, str(ROOT / "usage"))

try:
    import routing  # ships in the private usage module; standalone fallback reads T3 rates directly
except ImportError:
    routing = None

FORK_CONTEXT_LIMIT = 150_000
ULTRA_COST_RATIO = 3.0
DEFAULT_COMPILED_MAX_BUILDERS = 4
DEFAULT_MAX_BUILDERS = 6
DEFAULT_MAX_REVIEW_ROUNDS = 5
DEFAULT_MAX_BUILDER_FOLLOWUP_RUNS = 6
MIN_BUILDER_MEM_GIB = 8.0
MIN_ANY_MEM_GIB = 3.0
MIN_ROOT_DISK_GIB = 6.0
MIN_SHM_GIB = 4.0
MIN_SHM_TOTAL_GIB = 8.0
ACTIVE_RUN_MAX_IDLE_SECONDS = 12 * 3600
REVIEW_LOOKBACK_SECONDS = 72 * 3600
COMPILED_MARKERS = ("Cargo.toml", "CMakeLists.txt", "meson.build", "go.mod", "build.zig")
TRANSCRIPT_TAIL_BYTES = 131_072
TRANSCRIPT_HEAD_MAX_BYTES = 1024 * 1024
TRANSCRIPT_MAX_TAIL_BYTES = 4 * 1024 * 1024
NATIVE_HISTORY_RETENTION_SECONDS = 7 * 86400
NATIVE_HISTORY_VERSION = 4
DELEGATE_ROLE_RETENTION_SECONDS = 14 * 86400
DELEGATE_ROLE_MAX_ENTRIES = 500
ULTRA_OPT_IN = re.compile(r"\[ultra:\s*\S[^\]]*\]", re.IGNORECASE)
MAX_EFFORT_OPT_IN = re.compile(r"\[max-effort:\s*\S[^\]]*\]", re.IGNORECASE)
LEADING_DIRECTIVE_RE = re.compile(r"\[([a-z][a-z0-9-]*):\s*([^\]]+)\]", re.IGNORECASE)
PLACEHOLDER_REASON_RE = re.compile(
    r"^(?:"
    r"<[^>]*>|\{[^}]*\}|\.{2,}|"
    r"(?:short\s+)?reason|placeholder|tbd|todo|none|n/?a|xxx+|foo|bar|test|example"
    r")$",
    re.IGNORECASE,
)
CLAUDE_MODEL_RE = re.compile(r"\b(?:claude|opus|sonnet|haiku|fable)\b", re.IGNORECASE)
CLAUDE_PROVIDER_RE = re.compile(r"claude|anthropic", re.IGNORECASE)
CLAUDE_FORBIDDEN_EFFORTS = {"max", "ultrathink"}
CLAUDE_MODEL_EFFORT_SUFFIX_RE = re.compile(r"-(max|ultrathink)$", re.IGNORECASE)
SAFE_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
T3_CHILD_PREFIX = re.compile(
    r'\[T3 Code:\s*the agent in T3 thread "[^"]+" sent this message,\s*not the user\.\]',
    re.IGNORECASE,
)
CHILD_EXPLICIT_NO_DELEGATE_RE = re.compile(
    r"\b(?:(?:do\s+not|don't|must\s+not|mustn't|never|cannot|can't|not\s+allowed\s+to)\s+"
    r"(?:delegate|spawn\s+subagents|start\s+subagents|launch\s+subagents|use\s+subagents)|"
    r"start\s+no\s+subagents|no\s+subagents)\b",
    re.IGNORECASE,
)
CHILD_ALLOW_DELEGATE_RE = re.compile(
    r"(?<!not\s)(?<!never\s)(?<!n't\s)\b(?:"
    r"(?:you\s+may|authorized\s+to|explicitly\s+allowed\s+to|permitted\s+to)\s+"
    r"(?:delegate|spawn\s+subagents|start\s+subagents|launch\s+subagents)\b|"
    r"use\s+`?(?:mcp__t3-code__)?delegate_task\b)",
    re.IGNORECASE,
)
REVIEW_DELEGATION_RE = re.compile(
    r"\b(?:council|reviewer|adversary|rubric|independent\s+review|panel\s+council|code\s+council|"
    r"review\s+sub-?agent|adversarial\s+audit|read-only\s+audit)\b",
    re.IGNORECASE,
)
REVIEW_TITLE_RE = re.compile(
    r"^\s*(?:(?:code\s*(?:&|and)\s*ui\s+)?(?:re-?)?review\b|independent\s+(?:delta\s+)?review\b|"
    r"adversar\w*\b|audit\b|council\b)",
    re.IGNORECASE,
)
COLON_REVIEW_DECL_RE = re.compile(
    r"^\s*(?:(?:code\s*(?:&|and)\s*ui\s+)?(?:independent\s+)?(?:delta\s+|final\s+)?"
    r"(?:(?:re-?)?review|adversar\w*|audit|council)\b|"
    r"(?:delta\s+|final\s+)?round\s*#?\s*\d+\s+(?:(?:re-?)?review|adversar\w*|audit|council)\b)",
    re.IGNORECASE,
)
TRAILING_REVIEW_TITLE_RE = re.compile(
    r"(?::\s*(?:(?:code\s*(?:&|and)\s*ui\s+)?(?:independent\s+)?(?:delta\s+|final\s+)?"
    r"(?:(?:re-?)?review|adversar\w*|audit|council))\b|"
    r"(?:^|[\s:/_-])(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)"
    r"(?:\s+(?:r|round\s*#?)\s*\d+[a-z]?)?(?:\s*\([^)]*\))*\s*$)",
    re.IGNORECASE,
)
RESEARCH_TITLE_RE = re.compile(
    r"(?:^\s*(?:research|explore|investigat\w*)\b|:\s*(?:research|explore)\b)",
    re.IGNORECASE,
)
FIX_BUILDER_TITLE_RE = re.compile(
    r"(?:^\s*(?:fix|implement|build|reconcile|address|apply|port|refactor)\b|"
    r":\s*(?:finish\s+)?fix\b|"
    r"\bfix(?:ing)?\s+(?:review|adversar\w*)\s+(?:findings?|comments?|feedback|issues?|items?|nits?|blockers?|defects?)\b)",
    re.IGNORECASE,
)
REVIEW_OR_ADVERSARY_SLUG_RE = re.compile(
    r"(?:^|[:/_-])(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)(?=$|[:/_-]|r?\d)",
    re.IGNORECASE,
)
LEADING_REVIEW_SLUG_RE = re.compile(
    r"^(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)(?=$|[:/_-]|r?\d)",
    re.IGNORECASE,
)
TRAILING_REVIEW_SLUG_RE = re.compile(
    r"(?:^|[:/_-])(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)"
    r"(?:[:/_-](?:r|round[_-]?)?\d+[a-z]?(?:[:/_-][a-z0-9]+){0,2})?$",
    re.IGNORECASE,
)
REVIEW_FINDINGS_SLUG_RE = re.compile(
    r"(?:^|[:/_-])(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)[_/-]+"
    r"(?:findings?|fixes?|comments?|feedback|issues?|items?|repros?)\b",
    re.IGNORECASE,
)
RESEARCH_SLUG_RE = re.compile(
    r"(?:^|[:/_-])(?:research|explore)(?=$|[:/_-]|r?\d)",
    re.IGNORECASE,
)
LEADING_BUILDER_SLUG_RE = re.compile(
    r"^(?:fix|implement|build|builder|worker|reconcile)(?=$|[:/_-]|r?\d)",
    re.IGNORECASE,
)
FIX_BUILDER_SLUG_RE = re.compile(
    r"(?:^|[:/_-])(?:fix|implement|build|builder|worker|reconcile)(?=$|[:/_-]|r?\d)",
    re.IGNORECASE,
)
REVIEW_SUBAGENT_TYPES = frozenset({
    "reviewer",
    "adversary",
    "ml-reviewer",
    "impeccable-finish-reviewer",
    "impeccable-motion-reviewer",
})
NON_REVIEW_SUBAGENT_TYPES = frozenset({
    "explore",
    "explorer",
    "verifier",
    "data-profiler",
    "research",
    "image-generator",
})
ADVERSARY_LANE_RE = re.compile(r"(?:^|[\s:/_(-])adversar\w*(?=$|[\s:/_)-])", re.IGNORECASE)
ADVERSARY_PAREN_RE = re.compile(r"\(\s*adversar\w*\s*\)", re.IGNORECASE)
ADVERSARY_BODY_LANE_RE = re.compile(
    r"\b(?:(?:you\s+are|act\s+as)\s+(?:the\s+|an?\s+)?(?:independent\s+)?adversar\w*|roles/adversary\.md)\b",
    re.IGNORECASE,
)
SLUG_ROUND_RE = re.compile(r"(?:^|[_:/-])(?:r|round[_-]?)(\d+)[a-z]?(?=$|[_:/-])", re.IGNORECASE)
SLUG_HISTORICAL_TOKEN_RE = re.compile(
    r"(?:^|[_:/-])(?:from|after|since|prior|prev|previous|vs|fix|fixes|verify)$",
    re.IGNORECASE,
)
HISTORICAL_ROUND_PREFIX_RE = re.compile(
    r"(?:^|[\s(,;/-])(?:"
    r"from|after|since|previous|prior(?:\s+to)?|earlier|past|last|"
    r"follow[- ]?up(?:\s+(?:from|to|on))?|"
    r"whether|if|that|did|does|was|were|had|has|"
    r"verify(?:ing)?|re-?verify(?:ing)?|re-?check(?:ing)?|check(?:ing)?|"
    r"fix(?:es|ing)?|address(?:ing|ed)?|resolv(?:e|ing|ed)|"
    r"of|for|vs\.?|against|in|per|regarding|about|pr|issue|#"
    r")\s*$",
    re.IGNORECASE,
)
ROUND_NOUN_FOLLOW_RE = re.compile(
    r"^\s*(?:findings?|fixes?|items?|repros?|breaks?|issues?|clusters?|gaps?|code|"
    r"regressions?|ledger|review\s+found|brief|comments?|feedback|notes?)\b",
    re.IGNORECASE,
)
DECLARED_ROUND_RE = re.compile(r"\b(?:round\s*#?\s*(\d+)|r(\d+)[a-z]?)\b", re.IGNORECASE)
# What joins the labels of one list or range (`R1 to R8`, `R6, R7 and R8`).
LABEL_JOIN_RE = re.compile(r"\s*(?:,\s*(?:and|or|&)?|to|through|and|or|[&/–—-])\s*", re.IGNORECASE)
BODY_ROUND_DECLARATION_RE = re.compile(
    r"^(?:"
    r"(?:(?:delta|final)\s+)?round\s*#?\s*(\d+)\s*(?:[:—–-]|$|\(|(?:delta\s+|final\s+)?(?:re-?)?(?:review|adversar\w*|audit|council)\b)|"
    r"(?:(?:independent|code|delta|final|re-?)\s+)*(?:(?:re-?)?review|adversar\w*|audit|council)\b[^.\n]{0,80}?(?:[,(—–:-]\s*|\s+)round\s*#?\s*(\d+)\b|"
    r"(?:this\s+is|you\s+are|act\s+as)\b[^.\n]{0,120}?(?:[,(—–:-]\s*|\s+(?:for|of)\s+|\s+)round\s*#?\s*(\d+)\b"
    r")",
    re.IGNORECASE,
)
REPO_OR_ISSUE_RE = re.compile(
    r"(?:^|[\s(/_-])(?:([a-z0-9][a-z0-9._-]{0,40})#(\d+)|(?:pr|pull\s+request|issue)\s*#?\s*(\d+)|#(\d+))\b",
    re.IGNORECASE,
)
EXPLICIT_WAVE_RE = re.compile(
    r"\b(wave|phase|part|slice|stage|milestone)"
    r"(?:(?:\s*[:#/_-]\s*|\s+)|(?=\d))"
    r"((?:\d+[a-z]?(?:[.-][a-z0-9]+)?|alpha|beta|gamma|delta|viii|vii|iii|vi|iv|ii|ix|i|v|x|[a-z]))\b",
    re.IGNORECASE,
)
BODY_TARGET_ISSUE_RE = re.compile(
    r"\b(?:for|of|on)\s+(?:(?:github\s+)?(?:issue|pr|pull\s+request)\s+)?(#\d+)\b",
    re.IGNORECASE,
)
GENERIC_LOOP_KEYS = frozenset({
    "pr", "issue", "code", "ui", "diff", "branch", "commit", "changes", "patch",
    "fix", "fixes", "review", "adversary", "audit", "council", "recheck", "final",
})
UUID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)
OPAQUE_SUBAGENT_RE = re.compile(r"^thread:subagent:", re.IGNORECASE)
NON_BUILDER_SLUG_RE = re.compile(
    r"(?:^|[:/_-])(?:(?:re-?)?review(?:er)?|research|explore|audit|council|adversar\w*)(?=$|[:/_-]|r?\d)",
    re.IGNORECASE,
)
NON_BUILDER_TITLE_RE = re.compile(
    r"(?:^\s*(?:(?:re-?)?review(?:er)?\b|(?:code|pr)\s+review(?:er)?\b|independent\s+(?:delta\s+)?review\b|"
    r"adversar\w*\b|audit\b|council\b|research\b|explore\b)|"
    r"\b(?:re-?)?review(?:er)?\s*$)",
    re.IGNORECASE,
)
REVIEW_SEND_MSG_RE = re.compile(
    r"(?:^\s*(?:please\s+)?(?:"
    r"re-?review\b|"
    r"review\s+(?:only\b|round\s*[1-9]\b|delta\b|pr\s*#?\d+\b|#\d+\b|this\b|commit\b|branch\b|diff\b)|"
    r"(?:quick\s+)?independent\s+(?:delta\s+)?review\b|"
    r"round\s*[1-9]\s+(?:delta\s+|final\s+)?(?:re-?)?review\s+(?:of|for|:|\()|"
    r"round\s*[2-9]\s+delta\s+verification\b|"
    r"act\s+as\s+(?:the\s+)?review\s+sub-?agent\b)|"
    r"\breview\s+only\.\s*do\s+not\s+edit\b)",
    re.IGNORECASE,
)
# "Review round 1 came back CHANGES. Fix the findings" hands a builder its results. It needs both the
# result near the start and the request to fix: review requests often quote one or the other.
REVIEW_RESULT_RE = re.compile(r"\b(?:(?:is|are|came)\s+back|(?:is|are)\s+resolved)\b", re.IGNORECASE)
REVIEW_RESULT_HEAD_CHARS = 300
FIX_REQUEST_RE = re.compile(
    r"(?<!not )(?<!never )(?<!n['’]t )\bfix\s+(?:the|these|those|them|all|both|each|every|findings|R\d+)\b",
    re.IGNORECASE,
)
ISSUE_NUM_RE = re.compile(r"#(\d+)\b")
NEW_ISSUE_ASSIGN_RE = re.compile(
    r"^\s*(?:(?:please|now|next|ok(?:ay)?|great)[,\s]+)*"
    r"(?:implement|build|work\s+on|fix|tackle|take\s+on)\s+(?:github\s+)?(?:issue\s+)?#(\d+)\b",
    re.IGNORECASE,
)
_SCORE_VAL = r"(?:[0-9](?:\.[0-9]+)?|10(?:\.0+)?)"
TARGET_SCORE_LEAK_RE = re.compile(
    rf"(?:"
    # Explicit score/rating/bar/threshold/target paired with a score value (with or without /10).
    rf"\b(?:(?:target|pass(?:ing)?|acceptance|consensus|minimum)\s+(?:score|rating|grade|bar|threshold)|"
    rf"acceptance\s+target|consensus\s+target|score\s+to\s+(?:beat|reach|hit))\b"
    rf"[^\n]{{0,30}}?(?:(?:>=|≥|at\s+least|of|is|=|:)\s*)?{_SCORE_VAL}(?:\s*/\s*10)?\b"
    rf"|"
    # Action phrasing ("until it reaches 9.0", "must score 9.5", "aim for 9.5/10").
    rf"\b(?:must\s+(?:score|reach|hit|exceed)|aim(?:ing)?\s+for|until\s+(?:it\s+)?reaches?)\b"
    rf"[^\n]{{0,30}}?(?:(?:>=|≥|at\s+least)\s*)?(?:{_SCORE_VAL}\s*/\s*10\b|[0-9]\.[0-9]+\b|10(?:\.0+)?\s*(?:/\s*10|points?|out\s+of\s+10)\b)"
    rf"|"
    # Explicit X/10 paired with target/consensus/threshold/pass bar on either side.
    rf"\b(?:target|consensus|threshold|pass(?:ing)?\s+(?:bar|score|target))\b[^\n]{{0,30}}?{_SCORE_VAL}\s*/\s*10\b"
    rf"|"
    rf"\b{_SCORE_VAL}\s*/\s*10\s+(?:target|consensus|threshold|pass(?:ing)?\s+(?:bar|score))\b"
    rf")",
    re.IGNORECASE,
)
EFFORT_SUFFIX = re.compile(r"-(?:low|medium|high|xhigh|max|ultra)$", re.IGNORECASE)
DATE_SUFFIX = re.compile(r"(?:-20\d{2}(?:-?\d{2}){0,2}|-(?:0\d|1[0-2])\d{2})(?=$|[-@])")
NON_CANONICAL_PREFIX = re.compile(
    r"^(?:us|eu|apac|au|jp|us-gov|global|anthropic|openai|google|azure|bedrock|vertex_ai|"
    r"databricks|system\.ai|ft:|aihubmix|openrouter|vercel_ai_gateway|zerogpu)[./:-]",
    re.IGNORECASE,
)
FIRST_PARTY_PREFIX = re.compile(r"^(?:anthropic|openai|gemini|vertex_ai|xai)/", re.IGNORECASE)
SPECIALTY_SUFFIX = re.compile(
    r"(?:^|-)(?:tts|audio|image|embedding|live|transcribe|translate|robotics|decision|"
    r"cyber|experimental|exp|nano-banana|omni|search)(?=$|-)",
    re.IGNORECASE,
)

# Claude Agent/Task/SendMessage, Codex spawn_agent/followup_task/send_input,
# Antigravity invoke_subagent/send_message, and T3 delegation/thread tools.
MATCHER = (
    r"^(Agent|Task|SendMessage|spawn_agent|followup_task|send_input|invoke_subagent|send_message|"
    r"mcp__t3[-_]code(?:[-_]direct)?__(?:delegate_task|t3_thread_launch|create_threads|"
    r"t3_thread_send|t3_thread_configure|t3_thread_transfer))$"
)
_T3_TOOL_ALIAS_RE = re.compile(
    r"^(?:mcp__t3[-_]code(?:[-_]direct)?__|mcp_t3[-_]code(?:[-_]direct)?_|t3[-_]code(?:[-_]direct)?__)"
    r"(delegate_task|t3_thread_launch|create_threads|t3_thread_send|t3_thread_configure|t3_thread_transfer)$"
)
REVIEW_EXTENSION_TEXT_KEYS = ("task", "prompt", "brief", "message", "content", "input")
REVIEW_EXTENSION_METADATA = {
    "mcp__t3-code__delegate_task": ("title",),
    "Agent": ("description",),
    "Task": ("description",),
}


def canonical_tool_name(tool: object) -> str:
    """Normalize standard and direct T3 MCP tool aliases onto `mcp__t3-code__<tool>`."""
    if not isinstance(tool, str):
        return ""
    match = _T3_TOOL_ALIAS_RE.match(tool)
    return f"mcp__t3-code__{match.group(1)}" if match else tool
DELEGATION_TOOLS = {
    "Agent",
    "Task",
    "spawn_agent",
    "invoke_subagent",
    "mcp__t3-code__delegate_task",
    "mcp__t3_code__delegate_task",
    "mcp__t3-code__t3_thread_launch",
    "mcp__t3_code__t3_thread_launch",
    "mcp__t3-code__create_threads",
    "mcp__t3_code__create_threads",
}
NATIVE_CONTINUATION_TOOLS = {
    "SendMessage",
    "followup_task",
    "send_input",
    "send_message",
}
THREAD_SEND_TOOLS = {
    "mcp__t3-code__t3_thread_send",
    "mcp__t3_code__t3_thread_send",
}
THREAD_CONFIGURE_TOOLS = {
    "mcp__t3-code__t3_thread_configure",
    "mcp__t3_code__t3_thread_configure",
}
THREAD_TRANSFER_TOOLS = {
    "mcp__t3-code__t3_thread_transfer",
    "mcp__t3_code__t3_thread_transfer",
}
T3_LAUNCH_TOOLS = {
    "mcp__t3-code__delegate_task",
    "mcp__t3_code__delegate_task",
    "mcp__t3-code__t3_thread_launch",
    "mcp__t3_code__t3_thread_launch",
    "mcp__t3-code__create_threads",
    "mcp__t3_code__create_threads",
}
TOOLS = DELEGATION_TOOLS | NATIVE_CONTINUATION_TOOLS | THREAD_SEND_TOOLS | THREAD_CONFIGURE_TOOLS


def _deny(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}


def _extract_models(value: object) -> list[str]:
    models: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() == "model" and isinstance(item, str) and item.strip():
                models.append(item.strip())
            else:
                models.extend(_extract_models(item))
    elif isinstance(value, list):
        for item in value:
            models.extend(_extract_models(item))
    return models


def _has_ultra_opt_in(value: object) -> bool:
    if isinstance(value, str):
        return bool(ULTRA_OPT_IN.search(value))
    if isinstance(value, dict):
        return any(_has_ultra_opt_in(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_ultra_opt_in(item) for item in value)
    return False


def _latest_claude_context_tokens(transcript_path: object) -> int | None:
    """Scan backwards from the tail of a Claude JSONL transcript for the latest assistant input context."""
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return None
    path = Path(transcript_path)
    try:
        size = path.stat().st_size
        if size <= 0:
            return None
        floor = max(0, size - TRANSCRIPT_MAX_TAIL_BYTES)
        pos = size
        step = TRANSCRIPT_TAIL_BYTES
        carry = b""
        with path.open("rb") as stream:
            while pos > floor:
                start = max(floor, pos - step)
                stream.seek(start)
                buf = stream.read(pos - start) + carry
                pos = start
                step = min(step * 2, TRANSCRIPT_MAX_TAIL_BYTES)
                lines = buf.splitlines()
                if pos > 0 and lines:
                    carry = lines.pop(0)  # incomplete head line; prepend to previous chunk
                else:
                    carry = b""
                for raw_line in reversed(lines):
                    if b'"usage"' not in raw_line:
                        continue
                    try:
                        entry = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if not isinstance(entry, dict) or entry.get("type") != "assistant":
                        continue
                    message = entry.get("message")
                    usage = message.get("usage") if isinstance(message, dict) else None
                    if not isinstance(usage, dict):
                        continue
                    total = 0
                    for field in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                        val = usage.get(field)
                        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                            total += val
                    if total > 0:
                        return total
    except OSError:
        return None
    return None


def _standalone_tier_info(model_name: str, home: Path) -> dict | None:
    """Fallback rate-ratio check when the private routing module is absent."""
    rates_path = home / ".t3/userdata/usage-model-rates.json"
    try:
        raw = json.loads(rates_path.read_text(encoding="utf-8")).get("document")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(raw, dict):
        return None

    def blended(entry: dict) -> float | None:
        inp = entry.get("input_cost_per_token")
        out = entry.get("output_cost_per_token")
        if isinstance(inp, bool) or isinstance(out, bool) or not isinstance(inp, (int, float)) or not isinstance(out, (int, float)):
            return None
        cr = entry.get("cache_read_input_token_cost")
        cw = entry.get("cache_creation_input_token_cost")
        cr_f = float(cr) if isinstance(cr, (int, float)) and not isinstance(cr, bool) else float(inp) * 0.1
        cw_f = float(cw) if isinstance(cw, (int, float)) and not isinstance(cw, bool) else float(inp) * 1.25
        return (0.65 * cr_f + 0.10 * cw_f + 0.05 * float(inp) + 0.20 * float(out)) * 1e6

    rates: dict[str, tuple[float, int]] = {}
    priority: dict[str, int] = {}
    for key, entry in raw.items():
        if key == "sample_spec" or not isinstance(entry, dict):
            continue
        val = blended(entry)
        if val is None or val <= 0:
            continue
        short = key.split("/")[-1]
        short_low = short.lower()
        ctx_raw = entry.get("max_input_tokens")
        ctx = int(ctx_raw) if isinstance(ctx_raw, (int, float)) and not isinstance(ctx_raw, bool) and ctx_raw > 0 else 200_000
        if key == short and not NON_CANONICAL_PREFIX.search(key):
            rank = 3
        elif FIRST_PARTY_PREFIX.search(key) and not NON_CANONICAL_PREFIX.search(short):
            rank = 2
        elif not NON_CANONICAL_PREFIX.search(short):
            rank = 1
        else:
            rank = 0
        if rank > priority.get(short_low, -1):
            rates[short_low] = (val, ctx)
            priority[short_low] = rank

    cleaned = model_name.strip().split("/")[-1].lower()
    base = EFFORT_SUFFIX.sub("", cleaned)
    matched = rates.get(cleaned) or rates.get(base)
    if matched is None:
        cands = []
        for k, v in rates.items():
            if k.startswith(base + "-") or k.startswith(base + ".") or f"-{base}-" in k or k.endswith(f"-{base}"):
                is_canon = 0 if NON_CANONICAL_PREFIX.search(k) or "@" in k else 1
                is_general = 0 if SPECIALTY_SUFFIX.search(k) else 1
                ver = tuple(int(n) for n in re.findall(r"\d+", DATE_SUFFIX.sub("", k))) or (0,)
                cands.append((is_canon, is_general, ver, -len(k), k, v))
        if cands:
            cands.sort(reverse=True)
            matched = cands[0][5]
    if matched is None:
        return None
    rate_val, ctx_window = matched
    ratio = rate_val / 2.42  # standard fresh_rev blended anchor (~$2/$10 tier)
    return {
        "model": model_name.strip(),
        "cost_ratio": round(ratio, 2),
        "ctx_window": ctx_window,
        "is_ultra": ratio >= ULTRA_COST_RATIO,
        "recommended": None,
    }


def _model_tier_info(model_name: str, home: Path | None = None) -> dict | None:
    root_home = Path.home() if home is None else home
    if routing is not None:
        try:
            return routing.model_tier_info(model_name, home=root_home)
        except Exception:
            pass
    return _standalone_tier_info(model_name, root_home)


def _check_claude_fork(payload: dict) -> dict | None:
    if payload.get("tool_name") not in ("Agent", "Task"):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    if isinstance(tool_input.get("resume"), str) and tool_input["resume"].strip():
        return None
    # Without a type, Claude Code starts a fresh general-purpose agent, not a fork.
    subagent_type = tool_input.get("subagent_type")
    if not isinstance(subagent_type, str) or subagent_type.strip().lower() != "fork":
        return None
    ctx = _latest_claude_context_tokens(payload.get("transcript_path"))
    if ctx is not None and ctx > FORK_CONTEXT_LIMIT:
        return _deny(
            f"Parent context is {ctx // 1000}k tokens (>{FORK_CONTEXT_LIMIT // 1000}k); "
            "forking clones the full transcript into the subagent. Pass an explicit non-fork "
            "subagent_type (e.g. general-purpose, Explore, reviewer, verifier) with a self-contained brief instead."
        )
    return None


def _check_antigravity_3p_inherit(payload: dict) -> dict | None:
    if payload.get("tool_name") != "invoke_subagent":
        return None
    parent_model = payload.get("model_name")
    if not isinstance(parent_model, str) or not parent_model.strip():
        return None
    if parent_model.strip().lower().startswith("gemini"):
        return None
    tool_input = payload.get("tool_input")
    requested = None
    if isinstance(tool_input, dict):
        for key, val in tool_input.items():
            if key.lower() == "model" and isinstance(val, str):
                requested = val.strip().lower()
                break
    if not requested or requested == "inherit":
        return _deny(
            f"Parent runs on Antigravity's scarce 3p pool ({parent_model.strip()}); do not inherit it "
            "into a subagent. Pass an explicit Model (e.g. flash or a Gemini model) or delegate to the native provider."
        )
    return None


def _check_ultra_tier(payload: dict, home: Path | None = None) -> dict | None:
    tool_input = payload.get("tool_input")
    models = _extract_models(tool_input)
    if not models or _has_ultra_opt_in(tool_input):
        return None
    for model in models:
        if model.lower() in ("inherit", "default"):
            continue
        info = _model_tier_info(model, home=home)
        if not info or not info.get("is_ultra"):
            continue
        ratio = info.get("cost_ratio", ULTRA_COST_RATIO)
        ctx = info.get("ctx_window")
        ctx_note = f" with a {ctx // 1000}k context window" if isinstance(ctx, int) and 0 < ctx < 350_000 else ""
        rec = info.get("recommended") if isinstance(info.get("recommended"), dict) else None
        rec_bits = []
        if rec:
            if rec.get("impl"):
                rec_bits.append(f"impl={','.join(rec['impl'])}")
            if rec.get("review"):
                rec_bits.append(f"review={','.join(rec['review'])}")
        rec_note = f" (live picks: {'; '.join(rec_bits)})" if rec_bits else ""
        return _deny(
            f"{model} is ~{ratio:.1f}x standard token cost{ctx_note}{rec_note}. "
            "Use a standard/flagship pick for routine work, or re-invoke with "
            "[ultra: <short reason>] in the task/prompt if this genuinely needs ultra-tier judgment."
        )
    return None


def _extract_prompt_texts(value: object) -> list[str]:
    texts: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            kl = key.lower()
            if kl in (
                "task", "prompt", "brief", "message", "content", "input",
                "title", "description", "summary", "task_name", "role",
                "subagent_type", "agent_type", "typename",
            ) and isinstance(item, str) and item.strip():
                texts.append(item)
            elif isinstance(item, (dict, list)):
                texts.extend(_extract_prompt_texts(item))
    elif isinstance(value, list):
        for item in value:
            texts.extend(_extract_prompt_texts(item))
    return texts


def _strip_t3_boilerplate(text: str) -> str:
    return re.sub(r"<t3_code_instructions>.*?</t3_code_instructions>", "", text, flags=re.S | re.I)


def _child_task_body(payload: dict, home: Path | None = None) -> tuple[str | None, str]:
    """Return `(kind, task_text)`: kind is "native" for a native subagent, "t3" for a session whose
    first message another T3 agent sent, and None for a session the user started."""
    # Claude Code marks a subagent's calls with agent_id but passes the main session's transcript,
    # whose brief (and any delegation grant in it) belongs to the parent, not to the subagent.
    if payload.get("agent_id"):
        return "native", ""
    is_native_sub = bool(payload.get("subagentType"))  # Grok
    tpath_raw = payload.get("transcript_path")
    tpath = Path(tpath_raw) if isinstance(tpath_raw, str) and tpath_raw.strip() else None
    if tpath is not None and "/subagents/" in tpath.as_posix():
        is_native_sub = True

    # Antigravity passes lastUserInput directly in PreToolUse payloads.
    last_in = payload.get("last_user_input")
    if isinstance(last_in, str) and last_in.strip():
        cleaned = _strip_t3_boilerplate(last_in)
        match = T3_CHILD_PREFIX.search(cleaned)
        if match:
            return "native" if is_native_sub else "t3", cleaned[match.end():]
        if is_native_sub:
            return "native", cleaned

    # Inspect head of transcript file (preferring sibling transcript_full.jsonl for Antigravity).
    candidates: list[Path] = []
    if tpath is not None:
        if tpath.name == "transcript.jsonl":
            full = tpath.with_name("transcript_full.jsonl")
            if full.is_file():
                candidates.append(full)
        if tpath.is_file():
            candidates.append(tpath)
    else:
        # Grok delegated sessions store their first user prompt in ~/.grok/sessions/*/<session_id>/chat_history.jsonl.
        sid = payload.get("session_id") or payload.get("sessionId")
        if isinstance(sid, str) and SAFE_SESSION_ID.fullmatch(sid):
            grok_sessions = (Path.home() if home is None else home) / ".grok" / "sessions"
            if grok_sessions.is_dir():
                for chat_path in grok_sessions.glob(f"*/{sid}/chat_history.jsonl"):
                    if chat_path.is_file():
                        candidates.append(chat_path)
                        break

    for path in candidates:
        user_chunks: list[str] = []
        bytes_read = 0
        try:
            with path.open("rb") as stream:
                for raw_line in stream:
                    bytes_read += len(raw_line)
                    try:
                        entry = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        if bytes_read >= TRANSCRIPT_HEAD_MAX_BYTES:
                            break
                        continue
                    if not isinstance(entry, dict):
                        continue
                    etype = entry.get("type")
                    found_chunks: list[str] = []
                    if etype == "user" or entry.get("role") == "user":
                        msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
                        content = msg.get("content")
                        if isinstance(content, str):
                            found_chunks.append(content)
                        elif isinstance(content, list):
                            found_chunks.extend(
                                str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("text")
                            )
                    elif etype == "USER_INPUT":
                        content = entry.get("content")
                        if isinstance(content, str):
                            found_chunks.append(content)
                    elif etype == "response_item":
                        pl = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
                        if pl.get("role") == "user":
                            content = pl.get("content")
                            if isinstance(content, str):
                                found_chunks.append(content)
                            elif isinstance(content, list):
                                found_chunks.extend(
                                    str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("text")
                                )
                    elif etype == "session_meta":
                        pl = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
                        if isinstance(pl.get("source"), dict) and "subagent" in pl["source"]:
                            is_native_sub = True
                    for chunk in found_chunks:
                        cleaned = _strip_t3_boilerplate(chunk)
                        match = T3_CHILD_PREFIX.search(cleaned)
                        if match:
                            return "native" if is_native_sub else "t3", cleaned[match.end():]
                        user_chunks.append(cleaned)
                    if (is_native_sub and user_chunks) or bytes_read >= TRANSCRIPT_HEAD_MAX_BYTES:
                        break
        except OSError:
            continue
        if is_native_sub and user_chunks:
            return "native", "\n".join(user_chunks)

    return "native" if is_native_sub else None, ""


def _unwrap_input(payload: dict) -> dict:
    """Return the innermost tool_input dict (unwrapping Grok's deferred-MCP wrapper)."""
    raw = payload.get("tool_input")
    if not isinstance(raw, dict):
        return {}
    nested = raw.get("tool_input")
    if isinstance(nested, dict) and isinstance(raw.get("tool_name"), str):
        return nested
    return raw


def _has_max_effort_opt_in(value: object) -> bool:
    if isinstance(value, str):
        return bool(MAX_EFFORT_OPT_IN.search(value))
    if isinstance(value, dict):
        return any(_has_max_effort_opt_in(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_max_effort_opt_in(item) for item in value)
    return False


def _extract_effort_values(options: object) -> list[str]:
    efforts: list[str] = []
    if isinstance(options, dict):
        for key, val in options.items():
            if key.lower() in ("effort", "reasoningeffort", "reasoning_effort") and isinstance(val, str) and val.strip():
                efforts.append(val.strip().lower())
    elif isinstance(options, list):
        for entry in options:
            if not isinstance(entry, dict):
                continue
            eid = entry.get("id")
            val = entry.get("value")
            if isinstance(eid, str) and eid.lower() in ("effort", "reasoningeffort", "reasoning_effort") and isinstance(val, str) and val.strip():
                efforts.append(val.strip().lower())
    return efforts


def _target_specs(
    value: object,
    inherited_providers: tuple[str, ...] = (),
    inherited_model: str = "",
) -> list[tuple[tuple[str, ...], str, list[str]]]:
    """Extract `(providers, model, efforts)` tuples while propagating outer/sibling target context."""
    specs: list[tuple[tuple[str, ...], str, list[str]]] = []
    if isinstance(value, dict):
        own_model = value.get("model").strip() if isinstance(value.get("model"), str) and value.get("model").strip() else ""
        own_providers = tuple(
            pval.strip()
            for pkey in ("providerInstanceId", "provider", "instanceId", "driverKind")
            if isinstance((pval := value.get(pkey)), str) and pval.strip()
        )
        # Sibling `target` or `modelSelection` supplies provider/model for sibling `options`/`effort`.
        sib_model = own_model
        sib_providers = list(own_providers)
        for container_key in ("target", "modelSelection"):
            sub = value.get(container_key)
            if isinstance(sub, dict):
                if not sib_model and isinstance(sub.get("model"), str) and sub["model"].strip():
                    sib_model = sub["model"].strip()
                for pkey in ("providerInstanceId", "provider", "instanceId", "driverKind"):
                    pval = sub.get(pkey)
                    if isinstance(pval, str) and pval.strip() and pval.strip() not in sib_providers:
                        sib_providers.append(pval.strip())

        providers = tuple(sib_providers) if sib_providers else inherited_providers
        if sib_model:
            model = sib_model
        elif sib_providers and tuple(sib_providers) != inherited_providers:
            model = ""
        else:
            model = inherited_model
        efforts = _extract_effort_values(value.get("options"))
        efforts.extend(_extract_effort_values(value))
        if model or providers or efforts:
            specs.append((providers, model, efforts))
        for key, item in value.items():
            if key in ("options",):
                continue
            if isinstance(item, (dict, list)):
                specs.extend(_target_specs(item, providers, model))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                specs.extend(_target_specs(item, inherited_providers, inherited_model))
    return specs


def _is_claude_target(providers: tuple[str, ...], model: str, *, default_claude: bool = False) -> bool:
    if any(CLAUDE_PROVIDER_RE.search(p) for p in providers):
        return True
    if model:
        return bool(CLAUDE_MODEL_RE.search(model))
    if providers:
        return False
    return default_claude


def _sqlite_ro_uri(db_path: Path) -> str:
    return f"{db_path.resolve().as_uri()}?mode=ro"


def _statev2_thread_record(
    thread_id: str, home: Path
) -> tuple[str | None, bool, tuple[str, ...], str, str | None, str | None, str | None, bool]:
    """Return `(title, is_delegated_child, providers, model, parent_id, payload_role, worktree_path, found)` from statev2."""
    is_child = thread_id.startswith("thread:delegated-task:")
    db_path = home / ".t3/userdata/statev2.sqlite"
    if not db_path.is_file():
        return None, is_child, (), "", None, None, None, False
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            row = conn.execute(
                "SELECT t.title, "
                "json_extract(t.payload_json, '$.lineage.relationshipToParent'), "
                "json_extract(t.payload_json, '$.lineage.parentThreadId'), "
                "json_extract(t.payload_json, '$.providerInstanceId'), "
                "json_extract(t.payload_json, '$.modelSelection.provider'), "
                "json_extract(t.payload_json, '$.modelSelection.model'), "
                "COALESCE("
                "  json_extract(t.payload_json, '$.role'),"
                "  json_extract(t.payload_json, '$.delegation.role'),"
                "  json_extract(t.payload_json, '$.lineage.role')"
                "), "
                "json_extract(t.payload_json, '$.worktreePath'), "
                "json_extract(p.payload_json, '$.worktreePath') "
                "FROM orchestration_v2_projection_threads t "
                "LEFT JOIN orchestration_v2_projection_threads p "
                "  ON p.thread_id = json_extract(t.payload_json, '$.lineage.parentThreadId') "
                "WHERE t.thread_id = ? LIMIT 1",
                (thread_id,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None, is_child, (), "", None, None, None, False
    if not row:
        return None, is_child, (), "", None, None, None, False
    title = row[0] if isinstance(row[0], str) else None
    rel = row[1] if isinstance(row[1], str) else ""
    parent_id = row[2].strip() if isinstance(row[2], str) and row[2].strip() else None
    providers = tuple(v.strip() for v in (row[3], row[4]) if isinstance(v, str) and v.strip())
    model = row[5].strip() if isinstance(row[5], str) and row[5].strip() else ""
    payload_role = row[6].strip().lower() if isinstance(row[6], str) and row[6].strip() else None
    raw_wt = row[7].strip() if isinstance(row[7], str) and row[7].strip() else None
    parent_wt = row[8].strip() if isinstance(row[8], str) and row[8].strip() else None
    wt_path = raw_wt if (raw_wt and raw_wt != parent_wt) else None
    return title, is_child or rel == "subagent" or bool(parent_id), providers, model, parent_id, payload_role, wt_path, True


def _statev2_thread_info(thread_id: str, home: Path) -> tuple[str | None, bool, tuple[str, ...], str]:
    """Return `(title, is_delegated_child, providers, model)` from T3's read-only statev2 projection."""
    title, is_child, providers, model, *_ = _statev2_thread_record(thread_id, home)
    return title, is_child, providers, model


def _check_claude_max_effort_unit(
    unit: object,
    *,
    tool_name: object,
    inherited_providers: tuple[str, ...] = (),
    inherited_model: str = "",
    allow_opt_in: bool = True,
) -> dict | None:
    if allow_opt_in and _has_max_effort_opt_in(unit):
        return None
    default_claude = tool_name in ("Agent", "Task")
    for providers, model, efforts in _target_specs(unit, inherited_providers, inherited_model):
        if not _is_claude_target(providers, model, default_claude=default_claude):
            continue
        bad = [eff for eff in efforts if eff in CLAUDE_FORBIDDEN_EFFORTS]
        suffix_match = CLAUDE_MODEL_EFFORT_SUFFIX_RE.search(model)
        if suffix_match:
            bad.append(suffix_match.group(1).lower())
        if bad:
            chosen = bad[0]
            label = model or (providers[0] if providers else "Claude")
            opt_note = (
                " Only re-invoke with [max-effort: <short reason>] in the prompt if the user explicitly asked for max."
                if allow_opt_in
                else ""
            )
            return _deny(
                f"{label} effort='{chosen}' is blocked because 'max'/'ultrathink' often degrades quality/latency "
                f"vs 'xhigh' while burning excessive tokens. Use effort='xhigh' for hard tasks or effort='high' "
                f"for routine work.{opt_note}"
            )
    return None


def _check_claude_max_effort(payload: dict, home: Path | None = None) -> dict | None:
    tool_name = payload.get("tool_name")
    tool_input = _unwrap_input(payload)
    if not tool_input:
        return None

    inherited_providers: tuple[str, ...] = ()
    inherited_model = ""
    if tool_name in (THREAD_CONFIGURE_TOOLS | THREAD_SEND_TOOLS):
        tid = tool_input.get("threadId")
        if isinstance(tid, str) and tid.strip():
            root_home = Path.home() if home is None else home
            _, _, inherited_providers, inherited_model = _statev2_thread_info(tid.strip(), root_home)

    # In create_threads, scope [max-effort: ...] opt-in per thread item while propagating shared outer defaults.
    if tool_name in ("mcp__t3-code__create_threads", "mcp__t3_code__create_threads") and isinstance(tool_input.get("threads"), list):
        outer = {k: v for k, v in tool_input.items() if k != "threads"}
        outer_specs = _target_specs(outer, inherited_providers, inherited_model)
        outer_providers = outer_specs[0][0] if outer_specs else inherited_providers
        outer_model = outer_specs[0][1] if outer_specs else inherited_model
        for item in tool_input["threads"]:
            if not isinstance(item, dict):
                continue
            denied = _check_claude_max_effort_unit(
                item,
                tool_name=tool_name,
                inherited_providers=outer_providers,
                inherited_model=outer_model,
                allow_opt_in=True,
            )
            if denied:
                return denied
        return _check_claude_max_effort_unit(
            outer,
            tool_name=tool_name,
            inherited_providers=inherited_providers,
            inherited_model=inherited_model,
            allow_opt_in=False,
        )

    return _check_claude_max_effort_unit(
        tool_input,
        tool_name=tool_name,
        inherited_providers=inherited_providers,
        inherited_model=inherited_model,
        allow_opt_in=tool_name not in THREAD_CONFIGURE_TOOLS,
    )


def _configured_positive_int(env_var: str, default: int) -> int:
    raw = os.environ.get(env_var, "").strip()
    return int(raw) if raw.isascii() and raw.isdigit() and int(raw) > 0 else default


def _leading_directives(text: str) -> list[tuple[str, str]]:
    """Parse consecutive `[tag: value]` directives only at the leading start of a prompt/message."""
    directives: list[tuple[str, str]] = []
    pos = 0
    length = len(text)
    while pos < length:
        while pos < length and text[pos].isspace():
            pos += 1
        if pos >= length or text[pos] != "[":
            break
        match = LEADING_DIRECTIVE_RE.match(text, pos)
        if not match:
            break
        directives.append((match.group(1).lower(), match.group(2).strip()))
        pos = match.end()
    return directives


def _strip_leading_directives(text: str) -> str:
    pos = 0
    length = len(text)
    while pos < length:
        while pos < length and text[pos].isspace():
            pos += 1
        if pos >= length or text[pos] != "[":
            break
        match = LEADING_DIRECTIVE_RE.match(text, pos)
        if not match:
            break
        pos = match.end()
    return text[pos:].lstrip()


def _valid_extension_reason(reason: str) -> bool:
    if any(ch in reason for ch in "<>{}"):
        return False
    cleaned = re.sub(r"\s+", " ", reason).strip(" '\"`.,;:-")
    if len(cleaned) < 2 or PLACEHOLDER_REASON_RE.fullmatch(cleaned):
        return False
    return bool(re.search(r"[a-z0-9]{2,}", cleaned, re.IGNORECASE))


def _has_leading_extension_opt_in(
    unit: dict,
    tag: str,
    text_keys: tuple[str, ...] = ("task", "prompt", "brief", "message", "content", "input"),
) -> bool:
    """Require the exact extension directive at the start of a primary text field with a non-placeholder reason."""
    target_tag = tag.lower()
    allowed_keys = {k.lower() for k in text_keys}
    for key, val in unit.items():
        if key.lower() not in allowed_keys or not isinstance(val, str) or not val.strip():
            continue
        for name, reason in _leading_directives(val):
            if name == target_tag and _valid_extension_reason(reason):
                return True
    return False


def _review_extension_approved(tool: str, unit: dict) -> bool:
    keys = REVIEW_EXTENSION_TEXT_KEYS + REVIEW_EXTENSION_METADATA.get(canonical_tool_name(tool), ())
    return _has_leading_extension_opt_in(unit, "extend-review", keys)


# True for a run `r` that no agent asked for: the provider or T3 woke the thread because a background
# command or delegated task finished, or the server restarted.
WAKEUP_RUN_SQL = (
    "EXISTS (SELECT 1 FROM orchestration_v2_projection_messages m "
    "WHERE m.message_id = json_extract(r.payload_json, '$.userMessageId') "
    "AND json_extract(m.payload_json, '$.creationSource') IN ('provider', 'server'))"
)


def _statev2_completed_run_count(thread_id: str, home: Path) -> int:
    """Count the completed runs another agent asked of one thread in T3's read-only statev2 projection."""
    db_path = home / ".t3/userdata/statev2.sqlite"
    if not db_path.is_file():
        return 0
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM orchestration_v2_projection_runs r "
                f"WHERE r.thread_id = ? AND r.status = 'completed' AND NOT {WAKEUP_RUN_SQL}",
                (thread_id,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row and isinstance(row[0], int) else 0


_NATIVE_REVIEW_LABEL_RE = re.compile(r"seat_([a-z2-7]+)")
_GENERATED_REVIEW_SLUG_RE = re.compile(
    r"(?P<target>[a-z0-9]+(?:[._-][a-z0-9]+)*|[a-z0-9][a-z0-9._-]*--issue-[0-9]+(?:-[a-z0-9.-]+)?)"
    r"--(?P<kind>council|review|adversary)-r(?P<round>[1-9][0-9]{0,2})-(?P<seat>[a-z0-9]+(?:-[a-z0-9]+)*)"
    r"(?:--try(?P<retry>[1-9][0-9]?))?(?P<parent>--p[0-9a-f]{12})?"
)


# Codex displays task_name as the subagent title. Keep the focus and topic
# readable in its lowercase/underscore alphabet, including on /root/ paths.
_READABLE_SEAT_RE = re.compile(
    r"(?P<seat>[a-z0-9]+(?:_[a-z0-9]+)*)_(?P<kind>review|council|adversary)"
    r"(?:_(?P<version>[a-z]{1,3}))?(?:_try(?P<retry>[1-9][0-9]?))?__(?P<target>[a-z0-9_]+)"
)
# Retain different keys for e.g. core.review#82, core-review#82 and core_review#82.
_TARGET_ESCAPES = {"--issue-": "__issue_", ".": "__dot_", "_": "__under_", "-": "__dash_"}
_TARGET_UNESCAPES = {v: k for k, v in _TARGET_ESCAPES.items()}


def native_review_label(slug: str) -> str:
    """Use a plain first name and lettered variants for later passes."""
    parts = _GENERATED_REVIEW_SLUG_RE.fullmatch(slug)
    if not parts or parts["parent"]:
        raise ValueError(f"Invalid review identity: {slug}")
    target = re.sub(r"--issue-|[._]|-(?=-)", lambda m: _TARGET_ESCAPES[m[0]], parts["target"])
    version = ""
    number = int(parts["round"])
    if number > 1:
        while number:
            number, digit = divmod(number - 1, 26)
            version = chr(ord("a") + digit) + version
        version = "_" + version
    retry = "_try" + parts["retry"] if parts["retry"] else ""
    return f'{parts["seat"].replace("-", "_")}_{parts["kind"]}{version}{retry}__{target.replace("-", "_")}'


def _native_review_slug(label: str) -> str | None:
    if parts := _READABLE_SEAT_RE.fullmatch(label):
        number = 0
        for letter in parts["version"] or "a":
            number = number * 26 + ord(letter) - ord("a") + 1
        target = re.sub(r"__(?:issue|dot|under|dash)_|_", lambda m: _TARGET_UNESCAPES.get(m[0], "-"), parts["target"])
        retry = "--try" + parts["retry"] if parts["retry"] else ""
        slug = f'{target}--{parts["kind"]}-r{number}-{parts["seat"].replace("_", "-")}{retry}'
        return slug if _GENERATED_REVIEW_SLUG_RE.fullmatch(slug) and native_review_label(slug) == label else None

    # Old transcripts still count toward the same review limits.
    match = _NATIVE_REVIEW_LABEL_RE.fullmatch(label)
    if not match:
        return None
    encoded = match.group(1).upper()
    try:
        slug = base64.b32decode(encoded + "=" * (-len(encoded) % 8)).decode("ascii")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return slug if _GENERATED_REVIEW_SLUG_RE.fullmatch(slug) else None


def _extract_slug(identifier: str) -> str:
    raw = identifier.strip()
    if "delegate-task%3A" in raw:
        raw = raw.split("delegate-task%3A", 1)[1].strip()
    elif "delegate-task:" in raw:
        raw = raw.split("delegate-task:", 1)[1].strip()
    if raw.startswith("/root/"):
        raw = raw[len("/root/"):].strip()
    return _native_review_slug(raw) or raw


def _review_lane(slug: str, title: str, body: str = "") -> str:
    raw_slug = _extract_slug(slug)
    if generated := _GENERATED_REVIEW_SLUG_RE.fullmatch(raw_slug):
        return "adversary" if generated["kind"] == "adversary" else "review"
    clean_slug = REVIEW_FINDINGS_SLUG_RE.sub("", raw_slug)
    clean_title = _strip_leading_directives(title).strip()
    head = clean_title.split(":", 1)[0]
    tail = clean_title.split(":", 1)[1] if ":" in clean_title else ""
    if ADVERSARY_LANE_RE.search(clean_slug) or ADVERSARY_LANE_RE.search(head):
        return "adversary"
    if ADVERSARY_PAREN_RE.search(clean_title):
        return "adversary"
    if tail and re.match(r"^\s*(?:(?:independent|delta|final)\s+)*adversar\w*\b", tail, re.IGNORECASE):
        return "adversary"
    if body and ADVERSARY_BODY_LANE_RE.search(body[:500]):
        return "adversary"
    return "review"


def classify_thread_role(slug: str, title: str, *, body: str = "") -> str:
    """Classify a delegate thread into `'review'`, `'adversary'`, `'research'`, or `'builder'`.

    Shared by both `model_guard.py` and `resource_watch.py` so send guards, concurrency caps,
    and loop/builder watchdog alerts always agree. Explicit title and builder/research role
    declarations take precedence over incidental keywords (e.g. `Fix #42 adversary findings`).
    """
    title_s = _strip_leading_directives(title).strip()
    clean_slug = _extract_slug(slug)
    if generated := _GENERATED_REVIEW_SLUG_RE.fullmatch(clean_slug):
        return "adversary" if generated["kind"] == "adversary" else "review"

    if title_s:
        if REVIEW_TITLE_RE.search(title_s):
            return _review_lane(clean_slug, title_s, body)
        if RESEARCH_TITLE_RE.search(title_s):
            return "research"
        if FIX_BUILDER_TITLE_RE.search(title_s):
            return "builder"
        if TRAILING_REVIEW_TITLE_RE.search(title_s):
            return _review_lane(clean_slug, title_s, body)

    if clean_slug and not UUID_RE.fullmatch(clean_slug) and not OPAQUE_SUBAGENT_RE.match(clean_slug):
        slug_no_findings = REVIEW_FINDINGS_SLUG_RE.sub("", clean_slug)
        if LEADING_REVIEW_SLUG_RE.search(slug_no_findings):
            return _review_lane(clean_slug, title_s, body)
        if RESEARCH_SLUG_RE.search(clean_slug) and not TRAILING_REVIEW_SLUG_RE.search(slug_no_findings):
            return "research"
        # Leading builder/fix slug wins over incidental keywords unless it ends with an explicit review round suffix.
        if LEADING_BUILDER_SLUG_RE.search(clean_slug):
            if re.search(
                r"[:/_-](?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)[:/_-](?:r|round[_-]?)\d+[a-z]?(?:[:/_-][a-z0-9]+)?$",
                slug_no_findings,
                re.IGNORECASE,
            ):
                return _review_lane(clean_slug, title_s, body)
            return "builder"
        if TRAILING_REVIEW_SLUG_RE.search(slug_no_findings):
            return _review_lane(clean_slug, title_s, body)
        if FIX_BUILDER_SLUG_RE.search(clean_slug):
            return "builder"
        if REVIEW_OR_ADVERSARY_SLUG_RE.search(slug_no_findings):
            return _review_lane(clean_slug, title_s, body)

    if title_s.startswith("/root/"):
        root_name = title_s[len("/root/"):].strip()
        if RESEARCH_SLUG_RE.search(root_name):
            return "research"
        if REVIEW_OR_ADVERSARY_SLUG_RE.search(REVIEW_FINDINGS_SLUG_RE.sub("", root_name)):
            return _review_lane(root_name, title_s, body)

    return "builder"


def _atomic_write_json(path: Path, data: dict) -> None:
    temporary: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=True, separators=(",", ":"))
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
    except OSError:
        pass
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def _digest_str(value: str) -> str:
    """Hash a raw string unconditionally at the persistence boundary so no plaintext text is cached."""
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:24]


def _encode_loop_key(raw_key: str | None) -> dict[str, str] | None:
    """Represent a persisted loop key as a typed digest object (never an overloaded string)."""
    if not raw_key:
        return None
    # Named topic slugs and legacy titles use different separators.
    # Keep punctuation in repository-qualified issue keys significant.
    key = re.sub(r"\s+", "-", raw_key) if "#" not in raw_key else raw_key
    return {"d": _digest_str(key)}


def _is_encoded_key(val: object) -> bool:
    return isinstance(val, dict) and isinstance(val.get("d"), str) and bool(val["d"])


def _coerce_encoded_key(val: object) -> dict[str, str] | None:
    if val is None:
        return None
    if _is_encoded_key(val):
        return val  # type: ignore[return-value]
    if isinstance(val, str) and val:
        return _encode_loop_key(val)
    return None


def _role_scope_key(parent_thread: str | None, value: str) -> str:
    parent_s = parent_thread.strip() if isinstance(parent_thread, str) and parent_thread.strip() else ""
    raw = f"{parent_s}\x00{value.strip().lower()}"
    return _digest_str(raw)


def _delegate_roles_path(home: Path) -> Path:
    return home / ".agents" / "hooks" / "state" / "delegate-roles.json"


def _load_delegate_roles(home: Path, *, now_ts: float | None = None) -> dict[str, dict[str, dict[str, object]]]:
    empty: dict[str, dict[str, dict[str, object]]] = {"by_thread": {}, "by_slug": {}, "by_title": {}}
    path = _delegate_roles_path(home)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict) or raw.get("v") != 3:
        return empty
    now = time.time() if now_ts is None else now_ts
    cutoff = now - DELEGATE_ROLE_RETENTION_SECONDS
    result: dict[str, dict[str, dict[str, object]]] = {"by_thread": {}, "by_slug": {}, "by_title": {}}
    for bucket_name in ("by_thread", "by_slug", "by_title"):
        bucket = raw.get(bucket_name)
        if not isinstance(bucket, dict):
            continue
        result[bucket_name] = {
            k: v for k, v in bucket.items()
            if isinstance(k, str)
            and isinstance(v, dict)
            and isinstance(v.get("role"), str)
            and isinstance(v.get("ts"), (int, float))
            and not isinstance(v.get("ts"), bool)
            and float(v["ts"]) >= cutoff
        }
    return result


def _statev2_matching_thread_ids(
    home: Path,
    parent_thread: str,
    title_low: str,
) -> list[tuple[str, bool]]:
    """Return `(thread_id, has_worktree)` for existing delegated threads matching `(parent_thread, title_low)`."""
    db_path = home / ".t3/userdata/statev2.sqlite"
    if not db_path.is_file():
        return []
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            rows = conn.execute(
                "SELECT t.thread_id, json_extract(t.payload_json, '$.worktreePath'), "
                "json_extract(p.payload_json, '$.worktreePath') "
                "FROM orchestration_v2_projection_threads t "
                "LEFT JOIN orchestration_v2_projection_threads p "
                "  ON p.thread_id = json_extract(t.payload_json, '$.lineage.parentThreadId') "
                "WHERE t.archived_at IS NULL AND t.deleted_at IS NULL "
                "AND lower(trim(t.title)) = ? "
                "AND json_extract(t.payload_json, '$.lineage.parentThreadId') = ? "
                "AND (t.thread_id LIKE 'thread:delegated-task:%' "
                "     OR json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent')",
                (title_low, parent_thread),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    found: list[tuple[str, bool]] = []
    for tid, wt, parent_wt in rows:
        if isinstance(tid, str) and tid.strip():
            raw_wt = wt.strip() if isinstance(wt, str) and wt.strip() else None
            p_wt = parent_wt.strip() if isinstance(parent_wt, str) and parent_wt.strip() else None
            found.append((tid.strip(), bool(raw_wt and raw_wt != p_wt)))
    return found


def _normalize_declared_role(raw_role: object, slug: str, title: str, body: str = "") -> str | None:
    val = str(raw_role or "").strip().lower()
    if val == "research":
        return "research"
    if val == "design":
        return "design"
    if val == "adversary":
        return "adversary"
    if val == "review":
        return _review_lane(slug, title, body)
    if val in ("implementation", "builder"):
        return "builder"
    return None


def _record_declared_launch_roles(payload: dict, home: Path | None = None) -> None:
    """Persist T3 launch roles (hashed, identity-bound, expiring) so sends/watchdogs classify accurately."""
    tool_name = str(payload.get("tool_name") or "")
    if tool_name not in T3_LAUNCH_TOOLS:
        return
    tool_input = _unwrap_input(payload)
    if not tool_input:
        return
    units = (
        [item for item in tool_input["threads"] if isinstance(item, dict)]
        if tool_name in ("mcp__t3-code__create_threads", "mcp__t3_code__create_threads")
        and isinstance(tool_input.get("threads"), list)
        else [tool_input]
    )
    root_home = Path.home() if home is None else home
    parent_thread = _current_parent_thread(payload)
    now = time.time()
    store: dict[str, dict[str, dict[str, object]]] | None = None
    dirty = False

    for unit in units:
        slug, title, body = _unit_slug_title_body(unit)
        raw_role = unit.get("role")
        explicit_role = (
            _normalize_declared_role(raw_role, slug, title, body)
            if isinstance(raw_role, str) and raw_role.strip()
            else None
        )
        ws = unit.get("workspaceStrategy")
        has_wt = unit.get("isolation") == "worktree" or (isinstance(ws, dict) and ws.get("type") == "worktree")
        has_stable_slug = bool(slug and not UUID_RE.fullmatch(slug) and not OPAQUE_SUBAGENT_RE.match(slug))
        title_low = title.strip().lower()

        if explicit_role is None:
            # Implicit launches only need to update/promote when colliding with an existing cached entry.
            if not (has_stable_slug or (parent_thread and title_low)):
                continue
            if store is None:
                store = _load_delegate_roles(root_home, now_ts=now)
            if has_stable_slug:
                skey = _role_scope_key(parent_thread, slug)
                if skey not in store["by_slug"]:
                    continue
                role_val = classify_launch_role(tool_name, unit, slug, title, body)
                store["by_slug"][skey] = {"role": role_val, "ts": now, "wt": has_wt}
                dirty = True
                continue
            tkey = _role_scope_key(parent_thread, title_low)
            if tkey not in store["by_title"]:
                continue
            role_val = classify_launch_role(tool_name, unit, slug, title, body)
        else:
            role_val = explicit_role
            if store is None:
                store = _load_delegate_roles(root_home, now_ts=now)

        if has_stable_slug:
            store["by_slug"][_role_scope_key(parent_thread, slug)] = {
                "role": role_val,
                "ts": now,
                "wt": has_wt,
            }
            dirty = True
        elif parent_thread and title_low:
            tkey = _role_scope_key(parent_thread, title_low)
            existing = _statev2_matching_thread_ids(root_home, parent_thread, title_low)
            prev = store["by_title"].get(tkey)
            if isinstance(prev, dict) and isinstance(prev.get("role"), str):
                prev_ex = {str(h) for h in prev.get("exclude", []) if isinstance(h, str)} if isinstance(prev.get("exclude"), list) else set()
                prev_wt = prev.get("wt")
                prev_ts = prev.get("ts")
                if isinstance(prev_ts, (int, float)) and not isinstance(prev_ts, bool):
                    for tid, tid_wt in existing:
                        tid_h = _digest_str(tid)
                        if tid_h not in prev_ex and (not isinstance(prev_wt, bool) or tid_wt == prev_wt):
                            store["by_thread"][tid_h] = {"role": str(prev["role"]), "ts": float(prev_ts)}
            exclude_hashes = sorted({_digest_str(tid) for tid, _ in existing})[-64:]
            store["by_title"][tkey] = {
                "role": role_val,
                "ts": now,
                "wt": has_wt,
                "exclude": exclude_hashes,
            }
            dirty = True

    if not dirty or store is None:
        return
    for bucket_name in ("by_thread", "by_slug", "by_title"):
        bucket = store[bucket_name]
        if len(bucket) > DELEGATE_ROLE_MAX_ENTRIES:
            ordered = sorted(bucket.items(), key=lambda kv: float(kv[1].get("ts", 0.0)), reverse=True)
            store[bucket_name] = dict(ordered[:DELEGATE_ROLE_MAX_ENTRIES])
    _atomic_write_json(_delegate_roles_path(root_home), {"v": 3, **store})


def resolve_thread_role(
    identifier: str,
    title: str,
    *,
    home: Path | None = None,
    parent_thread: str | None = None,
    payload_role: object = None,
    worktree_path: str | None = None,
    role_store: dict[str, dict[str, dict[str, object]]] | None = None,
    body: str = "",
    now_ts: float | None = None,
) -> str:
    """Resolve a thread's role from explicit statev2/launch metadata first, then slug/title classification."""
    slug = _extract_slug(identifier)
    explicit = _normalize_declared_role(payload_role, slug, title, body)
    if explicit is not None:
        return explicit
    now = time.time() if now_ts is None else now_ts
    cutoff = now - DELEGATE_ROLE_RETENTION_SECONDS
    store = role_store
    if store is None and home is not None:
        store = _load_delegate_roles(home, now_ts=now)
    if store is not None:
        by_thread = store.get("by_thread", {})
        by_slug = store.get("by_slug", {})
        by_title = store.get("by_title", {})
        entry: dict[str, object] | None = None
        bound_by_identity = False
        tid_clean = identifier.strip()
        tid_hash = _digest_str(tid_clean) if tid_clean else ""
        if tid_hash:
            cand = by_thread.get(tid_hash)
            if isinstance(cand, dict) and isinstance(cand.get("ts"), (int, float)) and float(cand["ts"]) >= cutoff:
                entry = cand
                bound_by_identity = True
        has_stable_slug = bool(slug and not UUID_RE.fullmatch(slug) and not OPAQUE_SUBAGENT_RE.match(slug))
        if entry is None and has_stable_slug:
            cand = by_slug.get(_role_scope_key(parent_thread, slug))
            if isinstance(cand, dict) and isinstance(cand.get("ts"), (int, float)) and float(cand["ts"]) >= cutoff:
                entry = cand
                bound_by_identity = True
        elif entry is None and parent_thread:
            title_low = title.strip().lower()
            if title_low:
                cand = by_title.get(_role_scope_key(parent_thread, title_low))
                if isinstance(cand, dict) and isinstance(cand.get("ts"), (int, float)) and float(cand["ts"]) >= cutoff:
                    ex = cand.get("exclude")
                    excluded = isinstance(ex, list) and tid_hash in ex
                    cand_wt = cand.get("wt")
                    wt_matches = (not isinstance(cand_wt, bool)) or (bool(worktree_path) == cand_wt)
                    if not excluded and wt_matches:
                        entry = cand
        if entry is not None:
            resolved = _normalize_declared_role(entry.get("role"), slug, title, body)
            if resolved is not None and (bound_by_identity or resolved != "builder" or not worktree_path):
                return resolved
    return classify_thread_role(slug, title, body=body)


def _is_review_or_adversary_thread(slug: str, title: str) -> bool:
    return classify_thread_role(slug, title) in ("review", "adversary")


def _extract_declared_round_from_segment(segment: str) -> int | None:
    label_end: int | None = None  # End of the last bare `R<N>` label that followed a reference word.
    for match in DECLARED_ROUND_RE.finditer(segment):
        prefix = segment[: match.start()]
        suffix = segment[match.end() :]
        is_label = match.group(2) is not None
        # A reference word covers the whole list or range it introduces: `for R1 to R8` declares no round 8.
        continues_labels = (
            is_label and label_end is not None and LABEL_JOIN_RE.fullmatch(segment, label_end, match.start())
        )
        if continues_labels or HISTORICAL_ROUND_PREFIX_RE.search(prefix):
            label_end = match.end() if is_label else None
            continue
        if ROUND_NOUN_FOLLOW_RE.search(suffix):
            continue
        raw = match.group(1) or match.group(2)
        val = int(raw)
        if 1 <= val <= 999:
            return val
    return None


def _extract_declared_round_from_body_line(line: str) -> int | None:
    match = BODY_ROUND_DECLARATION_RE.match(line)
    if not match:
        return None
    grp_idx = next((idx for idx in (1, 2, 3) if match.group(idx) is not None), None)
    if grp_idx is None:
        return None
    start = match.start(grp_idx)
    end = match.end(grp_idx)
    # Inspect text immediately before the `round` keyword, not just digits.
    round_pos = line.lower().rfind("round", 0, start)
    prefix = line[: round_pos] if round_pos >= 0 else line[:start]
    suffix = line[end:]
    if HISTORICAL_ROUND_PREFIX_RE.search(prefix):
        return None
    if ROUND_NOUN_FOLLOW_RE.search(suffix):
        return None
    val = int(match.group(grp_idx))
    return val if 1 <= val <= 999 else None


def effective_review_rounds(numbered: set[int], unnumbered: int) -> int:
    """Compute effective review rounds consistently across `model_guard.py` and `resource_watch.py`."""
    distinct_rounds = len(numbered) + unnumbered
    return max(distinct_rounds, max(numbered) if numbered else 0)


def _slug_names_issue(clean_slug: str, issue_digits: str) -> bool:
    """True only when `clean_slug` carries an actual issue token matching `issue_digits` (not a round suffix)."""
    without_rounds = SLUG_ROUND_RE.sub("", clean_slug)
    return bool(
        re.search(
            rf"(?:^|[_:/-])(?:(?:pr|issue)[_-]?|#)?{re.escape(issue_digits)}(?=$|[_:/-])",
            without_rounds,
            re.IGNORECASE,
        )
    )


def _split_top_level_colon(text: str) -> tuple[str, str] | None:
    """Split on the first `:` outside parentheses that is not part of a recognized wave qualifier."""
    wave_spans = [(m.start(), m.end()) for m in EXPLICIT_WAVE_RE.finditer(text)]
    depth = 0
    length = len(text)
    for idx, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == ":" and depth == 0:
            if idx + 1 == length or text[idx + 1].isspace():
                if any(start < idx < end for start, end in wave_spans):
                    continue
                return text[:idx], text[idx + 1 :].lstrip()
    return None


def _extract_review_round(slug: str, title: str, body: str = "") -> int | None:
    """Extract a round number only from the launch's own round declaration (ignoring historical references)."""
    clean_slug = _extract_slug(slug)
    if generated := _GENERATED_REVIEW_SLUG_RE.fullmatch(clean_slug):
        return int(generated["round"])
    slug_round: int | None = None
    slug_no_findings = REVIEW_FINDINGS_SLUG_RE.sub("", clean_slug)
    if clean_slug and REVIEW_OR_ADVERSARY_SLUG_RE.search(slug_no_findings):
        role_matches = list(REVIEW_OR_ADVERSARY_SLUG_RE.finditer(slug_no_findings))
        first_role_pos = role_matches[0].start() if role_matches else 0
        for match in reversed(list(SLUG_ROUND_RE.finditer(clean_slug))):
            if SLUG_HISTORICAL_TOKEN_RE.search(clean_slug[: match.start()]):
                continue
            token = match.group(0).lstrip("_:/-").lower()
            # Bare `r<N>` before the review/adversary token (e.g. `foo-r18-review`) is often a finding ID, not a round.
            if not token.startswith("round") and match.start() < first_role_pos:
                continue
            val = int(match.group(1))
            if 1 <= val <= 999:
                slug_round = val
                break

    title_s = _strip_leading_directives(title).strip()
    title_round: int | None = None
    if title_s:
        colon_parts = _split_top_level_colon(title_s)
        if colon_parts is not None:
            head, tail = colon_parts
            title_round = _extract_declared_round_from_segment(head)
            if title_round is None and COLON_REVIEW_DECL_RE.search(tail):
                decl_tail = re.split(r"[:—–]", tail, maxsplit=1)[0]
                title_round = _extract_declared_round_from_segment(decl_tail)
        else:
            title_round = _extract_declared_round_from_segment(title_s)

    if slug_round is not None:
        if title_round is not None and title_round != slug_round:
            title_issue, _ = _extract_issue_and_wave(title_s)
            if title_issue:
                issue_digits = title_issue.rsplit("#", 1)[-1]
                if not _slug_names_issue(clean_slug, issue_digits):
                    return title_round
            return max(slug_round, title_round)
        return slug_round
    if title_round is not None:
        return title_round

    if body:
        stripped = _strip_leading_directives(body)
        non_empty = [line.strip() for line in stripped.splitlines() if line.strip()][:2]
        for idx, line in enumerate(non_empty):
            if idx == 1 and not re.search(r"roles/[a-z_-]+\.md\b", non_empty[0], re.IGNORECASE):
                break
            found = _extract_declared_round_from_body_line(line[:300])
            if found is not None:
                return found
    return None


def _extract_issue_and_wave(text: str) -> tuple[str | None, str | None]:
    """Extract canonical `(issue_ref, explicit_wave)` when present, ignoring descriptive suffixes."""
    issue_ref: str | None = None
    m_issue = REPO_OR_ISSUE_RE.search(text)
    if m_issue:
        if m_issue.group(1) and m_issue.group(2):
            issue_ref = f"{m_issue.group(1).lower()}#{m_issue.group(2)}"
        else:
            num = m_issue.group(3) or m_issue.group(4)
            if num:
                issue_ref = f"#{num}"
    wave_ref: str | None = None
    m_wave = EXPLICIT_WAVE_RE.search(text)
    if m_wave:
        wave_ref = f"{m_wave.group(1).lower()} {m_wave.group(2).lower()}"
    return issue_ref, wave_ref


def _normalize_loop_target(raw: str) -> str | None:
    # Extract explicit wave/phase/part qualifiers BEFORE stripping parentheticals so
    # `Review #42 (Wave A)` and `Review #42 Wave A` normalize identically.
    _, raw_wave = _extract_issue_and_wave(raw)
    cleaned = re.sub(r"\([^)]*\)", "", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -:_/").lower()
    cleaned = re.sub(r"^(?:(?:of|for|on|the|this)\s+)+", "", cleaned)
    cleaned = re.sub(r"\b(?:r|round\s*#?)\s*\d+[a-z]?\b.*$", "", cleaned)
    cleaned = re.sub(
        r"(?:\b(?:final|recheck|delta|check|verify|refresh|retry|pass|(?:re-?)?review(?:er)?|adversar\w*|audit|council)\b\s*)+$",
        "",
        cleaned,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -:_/").lower()
    if not cleaned:
        return None
    # When an explicit repo/issue/PR target exists, collapse free-form descriptive suffixes
    # (e.g. "Review #42 resource guard") to `#42` while preserving explicit wave/phase/part disambiguators.
    issue_ref, wave_ref = _extract_issue_and_wave(cleaned)
    wave = wave_ref or raw_wave
    if issue_ref is not None:
        return f"{issue_ref} {wave}" if wave else issue_ref
    if len(cleaned) < 2 or cleaned in GENERIC_LOOP_KEYS:
        return None
    if wave and wave not in cleaned:
        return f"{cleaned} {wave}"
    return cleaned


def _extract_title_loop_key(title: str) -> str | None:
    title_s = _strip_leading_directives(title).strip()
    if not title_s:
        return None
    if title_s.startswith("/root/"):
        root_name = title_s[len("/root/"):].strip()
        return _extract_slug_loop_key(root_name)
    colon_parts = _split_top_level_colon(title_s)
    if colon_parts is not None:
        left, right = colon_parts
        if COLON_REVIEW_DECL_RE.search(right):
            return _normalize_loop_target(left)
        if REVIEW_TITLE_RE.search(left):
            stripped = re.sub(
                r"^\s*(?:(?:code\s*(?:&|and)\s*ui\s+)?(?:independent\s+)?(?:delta\s+|final\s+)?"
                r"(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)\b[:\s-]*)+",
                "",
                left,
                flags=re.IGNORECASE,
            )
            norm = _normalize_loop_target(stripped)
            if norm is not None:
                return norm
            if not stripped.strip():
                return _normalize_loop_target(right)
            return None
        return None
    if REVIEW_TITLE_RE.search(title_s):
        stripped = re.sub(
            r"^\s*(?:(?:code\s*(?:&|and)\s*ui\s+)?(?:independent\s+)?(?:delta\s+|final\s+)?"
            r"(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)\b[:\s-]*)+",
            "",
            title_s,
            flags=re.IGNORECASE,
        )
        return _normalize_loop_target(stripped)
    if TRAILING_REVIEW_TITLE_RE.search(title_s):
        stripped = re.sub(
            r"(?:^|[\s:/_-])(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)\s*$",
            "",
            title_s,
            flags=re.IGNORECASE,
        )
        return _normalize_loop_target(stripped)
    return None


def _extract_slug_loop_key(slug: str) -> str | None:
    clean_slug = _extract_slug(slug)
    if not clean_slug or UUID_RE.fullmatch(clean_slug) or OPAQUE_SUBAGENT_RE.match(clean_slug):
        return None
    if generated := _GENERATED_REVIEW_SLUG_RE.fullmatch(clean_slug):
        repo, _, target = generated["target"].rpartition("--")
        key = _slug_target_key(target)
        return repo + key if key else None
    slug_no_findings = REVIEW_FINDINGS_SLUG_RE.sub("", clean_slug)
    if not REVIEW_OR_ADVERSARY_SLUG_RE.search(slug_no_findings):
        return None
    stem = re.sub(
        r"[_:/-]+(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)(?:[_:/-].*)?$",
        "",
        clean_slug,
        flags=re.IGNORECASE,
    )
    if not stem or stem == clean_slug:
        stem = re.sub(
            r"^(?:(?:re-?)?review(?:er)?|adversar\w*|audit|council)[_:/-]+",
            "",
            clean_slug,
            flags=re.IGNORECASE,
        )
        stem = re.sub(r"[_:/-]+(?:r|round[_-]?)\d+[a-z]?(?:[_:/-].*)?$", "", stem, flags=re.IGNORECASE)
    else:
        stem = re.sub(r"[_:/-]+(?:r|round[_-]?)\d+[a-z]?$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(
        r"(?:[_:/-]+(?:refresh|recheck|final|delta|retry|again|pass|check|verify))+$",
        "",
        stem,
        flags=re.IGNORECASE,
    )
    return _slug_target_key(stem.strip("_-:/ ").lower())


def _slug_target_key(stem: str) -> str | None:
    if not stem or UUID_RE.fullmatch(stem):
        return None
    pr_match = re.fullmatch(r"(?:pr|issue)[_-]?(\d+)", stem)
    if pr_match:
        return f"#{pr_match.group(1)}"
    pr_wave_match = re.match(r"^(?:pr|issue)[_-]?(\d+)[_-]+(.+)$", stem)
    if pr_wave_match:
        m_wave = EXPLICIT_WAVE_RE.fullmatch(pr_wave_match.group(2))
        if m_wave:
            return f"#{pr_wave_match.group(1)} {m_wave.group(1).lower()} {m_wave.group(2).lower()}"
    if len(stem) < 3 or stem in GENERIC_LOOP_KEYS:
        return None
    return stem


def review_loop_keys(slug: str, title: str, body: str = "") -> tuple[str | None, str | None]:
    """Return `(title_key, slug_key)` for a review loop; structured `#N`/wave targets take precedence."""
    slug_key = _extract_slug_loop_key(slug)
    if slug_key and _GENERATED_REVIEW_SLUG_RE.fullmatch(_extract_slug(slug)):
        return slug_key, slug_key

    title_key = _extract_title_loop_key(title)
    has_issue = any(key and "#" in key for key in (title_key, slug_key))
    if body and not has_issue:
        stripped = _strip_leading_directives(body)
        lines = [ln.strip() for ln in stripped[:600].splitlines() if ln.strip()][:5]
        if title_key and lines:
            # A direct first-line assignment can clarify a descriptive title.
            # Issue references in the rest of the brief are review evidence.
            subject = re.match(r"^(?:review|audit|council)\s+(?:only\s+)?(?:(?:for|of|on)\s+)?", lines[0], re.IGNORECASE)
            if subject and REPO_OR_ISSUE_RE.match(lines[0][subject.end():]):
                title_key = _extract_title_loop_key(lines[0]) or title_key
        elif not title_key:
            for line in lines:
                if title_key := _extract_title_loop_key(line):
                    break
                if m := BODY_TARGET_ISSUE_RE.search(line[:240]):
                    _, wave = _extract_issue_and_wave(line[:240])
                    title_key = f"{m.group(1).lower()} {wave}" if wave else m.group(1).lower()
                    break
    # If the slug names an explicit `#N` PR/issue while the title is descriptive without `#N`,
    # anchor the canonical key on `#N` (preserving any explicit wave from the title).
    if slug_key and slug_key.startswith("#") and title_key and "#" not in title_key:
        _, wave = _extract_issue_and_wave(title_key)
        title_key = f"{slug_key} {wave}" if (wave and wave not in slug_key) else slug_key
    return title_key, slug_key


def canonical_loop_key(slug: str, title: str, body: str = "") -> str | None:
    """Shared stable loop identity across `model_guard.py` and `resource_watch.py`."""
    title_key, slug_key = review_loop_keys(slug, title, body)
    return title_key or slug_key


def _keys_conflict(a: object, b: object) -> bool:
    ea = _coerce_encoded_key(a)
    eb = _coerce_encoded_key(b)
    if not ea or not eb:
        return False
    return ea["d"] != eb["d"]


def _match_key_pair(a: object, b: object) -> bool:
    ea = _coerce_encoded_key(a)
    eb = _coerce_encoded_key(b)
    if not ea or not eb:
        return False
    return ea["d"] == eb["d"]


def _loops_match(
    title_key: object,
    slug_key: object,
    other_title_key: object,
    other_slug_key: object,
) -> bool:
    if _keys_conflict(title_key, other_title_key):
        return False
    canon = title_key or slug_key
    other_canon = other_title_key or other_slug_key
    if _match_key_pair(canon, other_canon):
        return True
    if _match_key_pair(slug_key, other_slug_key):
        return True
    return False


def group_review_candidates(candidates: list[dict[str, object]]) -> list[list[dict[str, object]]]:
    """Group `(title_key, slug_key)` review candidates within one `(parent, lane)` scope without transitive chaining."""
    titled_by_digest: dict[str, list[dict[str, object]]] = {}
    titleless: list[dict[str, object]] = []
    for cand in candidates:
        t_enc = _coerce_encoded_key(cand.get("title_key"))
        if t_enc is not None:
            titled_by_digest.setdefault(t_enc["d"], []).append(cand)
        else:
            titleless.append(cand)

    titled_groups = list(titled_by_digest.values())
    orig_titled = [list(group) for group in titled_groups]
    unmatched_by_slug: dict[str, list[dict[str, object]]] = {}
    for cand in titleless:
        s_enc = _coerce_encoded_key(cand.get("slug_key"))
        matched_indices = [
            idx for idx, orig_group in enumerate(orig_titled)
            if any(
                _loops_match(
                    None,
                    s_enc,
                    item.get("title_key"),
                    item.get("slug_key"),
                )
                for item in orig_group
            )
        ]
        if matched_indices:
            for idx in matched_indices:
                titled_groups[idx].append(cand)
        elif s_enc is not None:
            unmatched_by_slug.setdefault(s_enc["d"], []).append(cand)
    return titled_groups + list(unmatched_by_slug.values())


def _requests_review(message: str) -> bool:
    """True when a message asks its reader to review, not when it reports a review and asks for fixes."""
    if not REVIEW_SEND_MSG_RE.search(message):
        return False
    return not (REVIEW_RESULT_RE.search(message[:REVIEW_RESULT_HEAD_CHARS]) and FIX_REQUEST_RE.search(message))


def _check_thread_send(payload: dict, home: Path | None = None) -> dict | None:
    if payload.get("tool_name") not in THREAD_SEND_TOOLS:
        return None
    tool_input = _unwrap_input(payload)
    thread_id = tool_input.get("threadId")
    message = tool_input.get("message")
    if not isinstance(thread_id, str) or not thread_id.strip():
        return None
    tid = thread_id.strip()
    msg = message if isinstance(message, str) else ""
    root_home = Path.home() if home is None else home
    title, is_child, _, _, parent_id, payload_role, wt_path, row_found = _statev2_thread_record(tid, root_home)

    role = (
        resolve_thread_role(
            tid,
            title or "",
            home=root_home,
            parent_thread=parent_id if row_found else _current_parent_thread(payload),
            payload_role=payload_role,
            worktree_path=wt_path,
        )
        if is_child
        else "builder"
    )
    is_review_thread = is_child and role in ("review", "adversary")
    if is_review_thread or (is_child and _requests_review(msg)):
        return _deny(
            "Every new delegate review or re-check must be a fresh delegate_task (with brief, ledger, and diff), "
            "never t3_thread_send. Launch a new delegate_task instead."
        )

    if is_child:
        if tool_input.get("freshContext") is True:
            return _deny(
                "Do not recycle a delegated child thread with freshContext=true via t3_thread_send. "
                "Launch a fresh delegate_task so thread IDs, titles, and worktrees stay cleanly scoped."
            )
        if title and msg:
            old_issues = set(ISSUE_NUM_RE.findall(title))
            new_match = NEW_ISSUE_ASSIGN_RE.search(msg)
            if old_issues and new_match:
                new_issue = new_match.group(1)
                if new_issue not in old_issues:
                    return _deny(
                        f"Do not repurpose delegated child thread ({title[:60]!r}) for a different issue "
                        f"(#{new_issue}) via t3_thread_send. Launch a fresh delegate_task instead."
                    )
        if role == "builder" and not _has_leading_extension_opt_in(tool_input, "extend-builder"):
            run_cap = _configured_positive_int("AGENTS_MAX_BUILDER_RUNS", DEFAULT_MAX_BUILDER_FOLLOWUP_RUNS)
            completed_runs = _statev2_completed_run_count(tid, root_home)
            if completed_runs >= run_cap:
                return _deny(
                    f"Delegated builder thread already has {completed_runs} completed runs (cap {run_cap}). "
                    "Continuing to pump a bloated builder transcript degrades quality and wastes context. "
                    "Apply small edits directly, quarantine and escalate the PR to the user, or start a fresh "
                    "worktree fix delegate with a concise handoff (or start the message with "
                    "[extend-builder: <reason>] only if the user explicitly authorized extending)."
                )
    return None


def _is_compiled_workspace(cwd: object) -> bool:
    if not isinstance(cwd, str) or not cwd.strip():
        return False
    start = Path(cwd)
    try:
        cur = start.resolve()
    except OSError:
        cur = start
    for directory in (cur, *cur.parents):
        if any((directory / marker).is_file() for marker in COMPILED_MARKERS):
            return True
        if (directory / ".git").exists():
            break
    return False


def _target_workspace_paths(tool_input: dict, fallback_cwd: object) -> list[str]:
    paths: list[str] = []

    def add(val: object) -> None:
        if isinstance(val, str) and val.strip() and val.strip() not in paths:
            paths.append(val.strip())

    def collect(obj: dict) -> None:
        for key in ("cwd", "projectPath", "worktreePath", "basePath"):
            add(obj.get(key))
        ws = obj.get("workspaceStrategy")
        if isinstance(ws, dict):
            add(ws.get("worktreePath"))
            add(ws.get("basePath"))

    collect(tool_input)
    threads = tool_input.get("threads")
    if isinstance(threads, list):
        for item in threads:
            if isinstance(item, dict):
                collect(item)
    if not paths:
        add(fallback_cwd)
    return paths


def _host_resources(target_paths: tuple[str, ...] = ()) -> dict[str, float | None]:
    """Read live MemAvailable and free GiB on `/`, target mounts, and `/dev/shm` without subprocesses."""
    mem_avail_gib: float | None = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isascii() and parts[1].isdigit():
                    mem_avail_gib = int(parts[1]) / (1024.0 * 1024.0)
                break
    except OSError:
        pass

    def free_and_total_gib(path: str) -> tuple[float | None, float | None]:
        try:
            st = os.statvfs(path)
            free = (st.f_bavail * st.f_frsize) / (1024.0 ** 3)
            total = (st.f_blocks * st.f_frsize) / (1024.0 ** 3)
            return free, total
        except OSError:
            return None, None

    root_free, _ = free_and_total_gib("/")
    target_free: float | None = None
    for tpath in target_paths:
        free, _ = free_and_total_gib(tpath)
        if free is not None and (target_free is None or free < target_free):
            target_free = free
    shm_free, shm_total = free_and_total_gib("/dev/shm")
    return {
        "mem_avail_gib": mem_avail_gib,
        "root_free_gib": root_free,
        "target_free_gib": target_free,
        "shm_free_gib": shm_free,
        "shm_total_gib": shm_total,
    }


def _parse_iso_ts(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _active_builder_count(home: Path, now_ts: float | None = None) -> int:
    """Count currently running/queued delegated builder threads in T3's statev2 projection."""
    db_path = home / ".t3/userdata/statev2.sqlite"
    if not db_path.is_file():
        return 0
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            rows = conn.execute(
                "SELECT t.thread_id, t.title, json_extract(t.payload_json, '$.worktreePath'), "
                "json_extract(p.payload_json, '$.worktreePath'), "
                "json_extract(t.payload_json, '$.lineage.parentThreadId'), "
                "COALESCE("
                "  json_extract(t.payload_json, '$.role'),"
                "  json_extract(t.payload_json, '$.delegation.role'),"
                "  json_extract(t.payload_json, '$.lineage.role')"
                "), "
                "t.updated_at, r.requested_at "
                "FROM orchestration_v2_projection_runs r "
                "JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id "
                "LEFT JOIN orchestration_v2_projection_threads p "
                "  ON p.thread_id = json_extract(t.payload_json, '$.lineage.parentThreadId') "
                "WHERE r.status IN ('running', 'starting', 'preparing', 'queued') "
                "AND r.completed_at IS NULL "
                "AND t.archived_at IS NULL AND t.deleted_at IS NULL "
                "AND NOT EXISTS ("
                "    SELECT 1 FROM orchestration_v2_projection_runs r2 "
                "    WHERE r2.thread_id = r.thread_id AND r2.ordinal > r.ordinal "
                "    AND (r2.completed_at IS NOT NULL "
                "         OR r2.status NOT IN ('running', 'starting', 'preparing', 'queued'))"
                ") "
                "AND (t.thread_id LIKE 'thread:delegated-task:%' "
                "     OR json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent') "
                "ORDER BY r.ordinal DESC, r.run_id DESC"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return 0
    now = datetime.now(timezone.utc).timestamp() if now_ts is None else now_ts
    by_thread: dict[str, tuple[str, str | None, str | None, str | None, float | None]] = {}
    for tid, title, wt, parent_wt, parent_id, payload_role, updated_at, requested_at in rows:
        tid_s = tid if isinstance(tid, str) else ""
        if not tid_s:
            continue
        ts_vals = [ts for ts in (_parse_iso_ts(updated_at), _parse_iso_ts(requested_at)) if ts is not None]
        latest_ts = max(ts_vals) if ts_vals else None
        prev = by_thread.get(tid_s)
        if prev is not None:
            prev_title, prev_wt, prev_parent, prev_role, prev_ts = prev
            merged_ts = latest_ts if (latest_ts is not None and (prev_ts is None or latest_ts > prev_ts)) else prev_ts
            by_thread[tid_s] = (prev_title, prev_wt, prev_parent, prev_role, merged_ts)
        else:
            raw_wt = wt.strip() if isinstance(wt, str) and wt.strip() else None
            p_wt = parent_wt.strip() if isinstance(parent_wt, str) and parent_wt.strip() else None
            wt_s = raw_wt if (raw_wt and raw_wt != p_wt) else None
            parent_s = parent_id.strip() if isinstance(parent_id, str) and parent_id.strip() else None
            role_s = payload_role.strip().lower() if isinstance(payload_role, str) and payload_role.strip() else None
            by_thread[tid_s] = (title if isinstance(title, str) else "", wt_s, parent_s, role_s, latest_ts)
    role_store = _load_delegate_roles(home, now_ts=now)
    count = 0
    for tid_s, (title_s, wt_s, parent_s, role_s, latest_ts) in by_thread.items():
        if latest_ts is not None and (now - latest_ts) > ACTIVE_RUN_MAX_IDLE_SECONDS:
            continue
        if resolve_thread_role(
            tid_s,
            title_s,
            parent_thread=parent_s,
            payload_role=role_s,
            worktree_path=wt_s,
            role_store=role_store,
            now_ts=now,
        ) != "builder":
            continue
        count += 1
    return count


def _is_non_worktree_review_or_research(item: dict, text_keys: tuple[str, ...]) -> bool:
    role = str(item.get("role") or "").strip().lower()
    if role in ("review", "research", "design"):
        return True
    title = str(item.get("title") or "")
    body = next((str(item.get(k)) for k in text_keys if isinstance(item.get(k), str) and item.get(k).strip()), "")
    return bool(REVIEW_TITLE_RE.search(title) or REVIEW_DELEGATION_RE.search(body[:400]))


def _requested_builder_count(tool_name: str, tool_input: dict) -> int:
    if tool_name in ("Agent", "Task"):
        return 1 if tool_input.get("isolation") == "worktree" else 0
    if tool_name in ("mcp__t3-code__delegate_task", "mcp__t3_code__delegate_task"):
        if tool_input.get("isolation") == "worktree":
            return 1
        return 0 if _is_non_worktree_review_or_research(tool_input, ("task",)) else 1
    if tool_name in ("mcp__t3-code__t3_thread_launch", "mcp__t3_code__t3_thread_launch"):
        ws = tool_input.get("workspaceStrategy")
        if isinstance(ws, dict) and ws.get("type") == "worktree":
            return 1
        msg = str(tool_input.get("message") or "")
        if not msg.strip() or _is_non_worktree_review_or_research(tool_input, ("message",)):
            return 0
        return 1
    if tool_name in ("mcp__t3-code__create_threads", "mcp__t3_code__create_threads"):
        threads = tool_input.get("threads")
        if not isinstance(threads, list):
            return 0
        count = 0
        for item in threads:
            if not isinstance(item, dict):
                continue
            ws = item.get("workspaceStrategy")
            if isinstance(ws, dict) and ws.get("type") == "worktree":
                count += 1
                continue
            if item.get("isolation") == "worktree":
                count += 1
                continue
            prompt = str(item.get("prompt") or item.get("message") or "")
            if not prompt.strip() or _is_non_worktree_review_or_research(item, ("prompt", "message")):
                continue
            count += 1
        return count
    return 0


def _read_environment_id_file(path: Path) -> str | None:
    try:
        raw = path.read_text(encoding="utf-8").strip().lower()
    except (OSError, UnicodeError):
        return None
    return raw or None


def _is_valid_remote_http_url(url: object) -> bool:
    """True iff ``url`` is a valid HTTP(S) URL whose host is not loopback or unspecified."""
    if not isinstance(url, str):
        return False
    raw = url.strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    if ip.is_loopback or ip.is_unspecified:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return not (mapped is not None and (mapped.is_loopback or mapped.is_unspecified))


def _active_t3_state_dir(home: Path) -> Path:
    state_dir_env = os.environ.get("T3CODE_STATE_DIR", "").strip()
    t3_home_env = os.environ.get("T3CODE_HOME", "").strip()
    dev_url_env = os.environ.get("VITE_DEV_SERVER_URL", "").strip()
    if state_dir_env:
        return Path(state_dir_env).expanduser()
    if t3_home_env:
        return Path(t3_home_env).expanduser() / "userdata"
    if dev_url_env:
        return home / ".t3/dev"
    return home / ".t3/userdata"


def _is_verified_remote_peer(target_env_id: str | None, home: Path, now_ts: float | None = None) -> bool:
    """True iff ``target_env_id`` is a live, fenced, non-loopback linked peer of the active T3 server.

    Uses a positive allowlist from the calling server's own `peer_environment_links` table rather
    than treating arbitrary unknown UUIDs (such as a `--base-dir` local instance) as remote.
    """
    if not target_env_id:
        return False
    state_dir = _active_t3_state_dir(home)
    active_id = _read_environment_id_file(state_dir / "environment-id")
    if active_id is None:
        return False

    local_ids = {active_id}
    for sibling_dir in (home / ".t3/userdata", home / ".t3/dev"):
        sibling_id = _read_environment_id_file(sibling_dir / "environment-id")
        if sibling_id is not None:
            local_ids.add(sibling_id)
    if target_env_id in local_ids:
        return False

    endpoint = os.environ.get("T3_ACP_MCP_ENDPOINT", "").strip()
    if endpoint:
        try:
            endpoint_port = urllib.parse.urlsplit(endpoint).port
        except ValueError:
            return False
        if endpoint_port is None:
            return False
        try:
            runtime = json.loads((state_dir / "server-runtime.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return False
        if not isinstance(runtime, dict) or runtime.get("port") != endpoint_port:
            return False

    db_path = state_dir / "statev2.sqlite"
    if not db_path.is_file():
        return False

    now = time.time() if now_ts is None else now_ts
    caller_thread = os.environ.get("T3CODE_THREAD_ID", "").strip()
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            if caller_thread:
                has_threads = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'orchestration_v2_projection_threads'"
                ).fetchone()
                if not has_threads:
                    return False
                owns_thread = conn.execute(
                    "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id = ? LIMIT 1",
                    (caller_thread,),
                ).fetchone()
                if not owns_thread:
                    return False

            has_links = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'peer_environment_links'"
            ).fetchone()
            if not has_links:
                return False
            row = conn.execute(
                "SELECT urls_json, fenced, expires_at FROM peer_environment_links "
                "WHERE lower(environment_id) = ? LIMIT 1",
                (target_env_id,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False

    if not row:
        return False
    urls_json, fenced, expires_at = row
    if fenced != 1:
        return False
    expires_ts = _parse_iso_ts(expires_at)
    if expires_ts is None or expires_ts <= now:
        return False
    try:
        urls = json.loads(urls_json) if isinstance(urls_json, str) else None
    except ValueError:
        return False
    return isinstance(urls, list) and bool(urls) and all(_is_valid_remote_http_url(url) for url in urls)


def _target_environment_id(tool_name: str, item: dict) -> str | None:
    """Return the schema-honored remote-routing environmentId for a T3 launch tool.

    `create_threads` always runs in the caller's local checkout and ignores per-item
    `target.environmentId` for routing, so only `delegate_task` and `t3_thread_launch`
    can target a linked remote environment.
    """
    if tool_name in ("mcp__t3-code__t3_thread_launch", "mcp__t3_code__t3_thread_launch"):
        raw = item.get("environmentId")
    elif tool_name in ("mcp__t3-code__delegate_task", "mcp__t3_code__delegate_task"):
        target = item.get("target")
        raw = target.get("environmentId") if isinstance(target, dict) else None
    else:
        return None
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    return None


def _check_concurrency_and_resources(payload: dict, home: Path | None = None) -> dict | None:
    tool_name = payload.get("tool_name")
    tool_input = _unwrap_input(payload)
    is_native_worktree = tool_name in ("Agent", "Task") and tool_input.get("isolation") == "worktree"
    if tool_name not in T3_LAUNCH_TOOLS and not is_native_worktree:
        return None
    root_home = Path.home() if home is None else home
    if tool_name in T3_LAUNCH_TOOLS:
        if _is_verified_remote_peer(_target_environment_id(str(tool_name), tool_input), root_home):
            return None
    requested = _requested_builder_count(str(tool_name), tool_input)
    target_paths = tuple(_target_workspace_paths(tool_input, payload.get("cwd")))

    res = _host_resources(target_paths)
    mem_avail = res.get("mem_avail_gib")
    if mem_avail is not None and mem_avail < MIN_ANY_MEM_GIB:
        return _deny(
            f"Critically low host RAM ({mem_avail:.1f} GiB available < {MIN_ANY_MEM_GIB:.0f} GiB). "
            "Wait for active builds to finish or reclaim /dev/shm build directories before launching new agents."
        )

    if requested <= 0:
        return None

    if mem_avail is not None and mem_avail < MIN_BUILDER_MEM_GIB:
        return _deny(
            f"Low host RAM ({mem_avail:.1f} GiB available < {MIN_BUILDER_MEM_GIB:.0f} GiB) for a new builder. "
            "Wait for active builds to finish or clean /dev/shm and target/ build directories first."
        )
    root_free = res.get("root_free_gib")
    if root_free is not None and root_free < MIN_ROOT_DISK_GIB:
        return _deny(
            f"Low root disk space ({root_free:.1f} GiB free < {MIN_ROOT_DISK_GIB:.0f} GiB on /). "
            "Reclaim idle target/ or llvm-cov-target build directories before launching another builder."
        )
    target_free = res.get("target_free_gib")
    if target_free is not None and target_free < MIN_ROOT_DISK_GIB:
        return _deny(
            f"Low workspace disk space ({target_free:.1f} GiB free < {MIN_ROOT_DISK_GIB:.0f} GiB). "
            "Reclaim idle target/ or build artifacts before launching another builder."
        )
    shm_free = res.get("shm_free_gib")
    shm_total = res.get("shm_total_gib")
    if shm_free is not None and shm_total is not None and shm_total >= MIN_SHM_TOTAL_GIB and shm_free < MIN_SHM_GIB:
        return _deny(
            f"Low /dev/shm space ({shm_free:.1f} GiB free < {MIN_SHM_GIB:.0f} GiB). "
            "Delete stale /dev/shm build targets before launching another builder."
        )

    if is_native_worktree:
        return None

    cap_env = os.environ.get("AGENTS_MAX_BUILDERS", "").strip()
    if cap_env.isascii() and cap_env.isdigit() and int(cap_env) > 0:
        cap = int(cap_env)
    elif any(_is_compiled_workspace(p) for p in target_paths):
        cap = DEFAULT_COMPILED_MAX_BUILDERS
    else:
        cap = DEFAULT_MAX_BUILDERS

    active = _active_builder_count(root_home)
    if active + requested > cap:
        return _deny(
            f"Active builder concurrency cap reached ({active} active + {requested} requested > cap {cap}). "
            "Wait for an active builder to finish and clean its build directory before launching another."
        )
    return None


T3_FORK_DEPTH = 16  # forks of forks followed back to the original thread before giving up


def _is_top_level_t3_thread(payload: dict, home: Path | None) -> bool:
    """True when T3's statev2 projection lists the current thread as one the user works in: a
    thread with no parent, or a fork whose chain of forks starts at one. A delegate_task child
    (relationship "subagent", or a `thread:delegated-task:` id), a fork of one, an unknown or
    ambiguous thread, and an unreadable projection are not.

    The thread comes from the payload's session id, which T3 records as the thread's native id,
    and otherwise from T3CODE_THREAD_ID (a shared provider process such as Codex's app-server has
    no per-thread variable, and a stray inherited one would name the wrong thread).
    """
    db_path = (Path.home() if home is None else home) / ".t3/userdata/statev2.sqlite"
    if not db_path.is_file():
        return False
    session_id = payload.get("session_id") or payload.get("sessionId")
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            thread_id = None
            if isinstance(session_id, str) and session_id.strip():
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'orchestration_v2_projection_provider_threads'"
                ).fetchone()
                rows = conn.execute(
                    "SELECT DISTINCT thread_id FROM orchestration_v2_projection_provider_threads "
                    "WHERE json_extract(payload_json, '$.nativeThreadRef.nativeId') = ?",
                    (session_id.strip(),),
                ).fetchall() if has_table else []
                if len(rows) > 1:
                    return False
                if rows and isinstance(rows[0][0], str):
                    thread_id = rows[0][0]
            thread_id = thread_id or _current_parent_thread(payload)
            seen: set[str] = set()
            while thread_id and thread_id not in seen and len(seen) < T3_FORK_DEPTH:
                seen.add(thread_id)
                if thread_id.startswith("thread:delegated-task:"):
                    return False
                row = conn.execute(
                    "SELECT json_extract(payload_json, '$.lineage.relationshipToParent'), "
                    "json_extract(payload_json, '$.lineage.parentThreadId') "
                    "FROM orchestration_v2_projection_threads WHERE thread_id = ? LIMIT 1",
                    (thread_id,),
                ).fetchone()
                if row is None:
                    return False
                relationship, parent_id = row
                if relationship is None and parent_id is None:
                    return True
                if relationship != "fork" or not isinstance(parent_id, str):
                    return False
                thread_id = parent_id
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    return False


def _check_child_no_delegation(payload: dict, home: Path | None = None) -> dict | None:
    tool = payload.get("tool_name")
    if tool in THREAD_TRANSFER_TOOLS:
        raw = payload.get("tool_input")
        transfer = raw if isinstance(raw, dict) and "action" in raw else _unwrap_input(payload)
        if transfer.get("action") != "fork":
            return None
    elif tool not in DELEGATION_TOOLS:
        return None
    kind, body = _child_task_body(payload, home=home)
    if kind is None:
        return None
    # An explicit grant wins: a coordinator's brief also states its own delegates' limits
    # ("builders: no subagents"), which would otherwise read as a prohibition aimed at it.
    if body and CHILD_ALLOW_DELEGATE_RE.search(body):
        return None
    if body and CHILD_EXPLICIT_NO_DELEGATE_RE.search(body):
        return _deny(
            "This delegated child/council reviewer session must not spawn subagents or child tasks. "
            "Complete the work directly yourself."
        )
    if kind == "t3" and _is_top_level_t3_thread(payload, home):
        # Another agent opened this thread (t3_thread_launch, create_threads) but T3 records no
        # parent: like any top-level thread it may use subagents unless its brief forbids them,
        # as a coordinator's builder briefs do.
        return None
    return _deny(
        "Delegated child and subagent sessions must do the work themselves and must not spawn subagents "
        "unless the parent task explicitly authorizes delegation (e.g. 'you may delegate ...'). "
        "Complete this task directly yourself."
    )


def _check_review_target_leak(payload: dict) -> dict | None:
    texts = _extract_prompt_texts(payload.get("tool_input"))
    if not texts:
        return None
    combined = "\n".join(texts)
    if not REVIEW_DELEGATION_RE.search(combined):
        return None
    # Strip explicit anti-leak reminders ("do not share a target score of 9.5/10")? No—review briefs shouldn't mention target numbers at all.
    match = TARGET_SCORE_LEAK_RE.search(combined)
    if match:
        return _deny(
            f"Review/council brief leaks a numeric pass target ({match.group(0).strip()!r}). "
            "Keep reviewers blind to target scores and pass thresholds so scoring stays unanchored; "
            "send only the candidate, rubric anchors, and raw evidence, and compare against the target yourself."
        )
    return None


def _current_parent_thread(payload: dict) -> str | None:
    explicit = payload.get("parent_thread_id")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    env_tid = os.environ.get("T3CODE_THREAD_ID", "").strip()
    return env_tid or None


def _unit_slug_title_body(unit: dict) -> tuple[str, str, str]:
    role_label = str(unit.get("Role") or "")
    native_slug = _native_review_slug(role_label)
    slug = _extract_slug(str(unit.get("clientRequestId") or unit.get("task_name") or unit.get("name") or native_slug or ""))
    title = str(
        unit.get("title")
        or unit.get("description")
        or unit.get("summary")
        or (slug if native_slug else role_label)
        or unit.get("task_name")
        or ""
    )
    body = next(
        (
            str(unit.get(k))
            for k in ("task", "prompt", "Prompt", "brief", "message", "Message", "content", "input")
            if isinstance(unit.get(k), str) and unit.get(k).strip()
        ),
        "",
    )
    return slug, title, body


def _review_launch_units(tool: str, inputs: dict) -> list[dict]:
    batch_key = {"invoke_subagent": "Subagents", "mcp__t3-code__create_threads": "threads"}.get(tool)
    batch = inputs.get(batch_key) if batch_key else None
    return [item for item in batch if isinstance(item, dict)] if isinstance(batch, list) else [inputs]


def classify_launch_role(
    tool_name: str,
    unit: dict,
    slug: str,
    title: str,
    body: str,
) -> str:
    """Classify a launch into `'review'`, `'adversary'`, `'research'`, or `'builder'`."""
    role = str(unit.get("role") or "").strip().lower()
    if role == "review":
        return _review_lane(slug, title, body)
    if role == "research":
        return "research"
    if role == "implementation":
        return "builder"
    # Honor explicit reviewer/research subagent types before inferring builder from worktree isolation.
    sub_type = str(
        unit.get("subagent_type") or unit.get("agent_type") or unit.get("TypeName") or ""
    ).strip().lower()
    if sub_type in REVIEW_SUBAGENT_TYPES:
        return "adversary" if sub_type == "adversary" else _review_lane(slug, title, body)
    if sub_type in NON_REVIEW_SUBAGENT_TYPES:
        return "research"
    if unit.get("isolation") == "worktree":
        return "builder"
    ws = unit.get("workspaceStrategy")
    if isinstance(ws, dict) and ws.get("type") == "worktree":
        return "builder"

    thread_role = classify_thread_role(slug, title, body=body)
    if thread_role in ("review", "adversary", "research"):
        return thread_role
    if FIX_BUILDER_TITLE_RE.search(title) or (slug and FIX_BUILDER_SLUG_RE.search(slug)):
        return "builder"

    if tool_name in (
        "Agent", "Task", "spawn_agent", "invoke_subagent",
        "mcp__t3-code__delegate_task", "mcp__t3_code__delegate_task",
    ) and body:
        body_head = _strip_leading_directives(body)
        if FIX_BUILDER_TITLE_RE.search(body_head[:200]):
            return "builder"
        if RESEARCH_TITLE_RE.search(body_head[:200]):
            return "research"
        if REVIEW_DELEGATION_RE.search(body_head[:400]) or REVIEW_TITLE_RE.search(body_head[:200]):
            return _review_lane(slug, title, body_head)
    return "builder"


def _review_rounds_in_statev2(
    home: Path,
    *,
    parent_thread: str | None,
    title_key: object,
    slug_key: object,
    lane: str,
    now_ts: float | None = None,
) -> tuple[set[int], int]:
    """Return `(numbered_rounds, unnumbered_count)` of completed or active/pending review threads."""
    if not slug_key and not title_key:
        return set(), 0
    db_path = home / ".t3/userdata/statev2.sqlite"
    if not db_path.is_file():
        return set(), 0
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            rows = conn.execute(
                "SELECT t.thread_id, t.title, t.updated_at, "
                "json_extract(t.payload_json, '$.worktreePath'), "
                "json_extract(t.payload_json, '$.lineage.parentThreadId'), "
                "COALESCE("
                "  json_extract(t.payload_json, '$.role'),"
                "  json_extract(t.payload_json, '$.delegation.role'),"
                "  json_extract(t.payload_json, '$.lineage.role')"
                "), "
                "EXISTS (SELECT 1 FROM orchestration_v2_projection_runs rc "
                "        WHERE rc.thread_id = t.thread_id AND rc.status = 'completed'), "
                "(SELECT r.status FROM orchestration_v2_projection_runs r "
                " WHERE r.thread_id = t.thread_id ORDER BY r.ordinal DESC, r.run_id DESC LIMIT 1), "
                "(SELECT r.completed_at FROM orchestration_v2_projection_runs r "
                " WHERE r.thread_id = t.thread_id ORDER BY r.ordinal DESC, r.run_id DESC LIMIT 1), "
                "(SELECT r.requested_at FROM orchestration_v2_projection_runs r "
                " WHERE r.thread_id = t.thread_id ORDER BY r.ordinal DESC, r.run_id DESC LIMIT 1) "
                "FROM orchestration_v2_projection_threads t "
                "WHERE t.archived_at IS NULL AND t.deleted_at IS NULL "
                "AND (t.thread_id LIKE 'thread:delegated-task:%' "
                "     OR json_extract(t.payload_json, '$.lineage.relationshipToParent') = 'subagent')"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return set(), 0

    now = datetime.now(timezone.utc).timestamp() if now_ts is None else now_ts
    role_store = _load_delegate_roles(home, now_ts=now)
    candidates: list[dict[str, object]] = []
    for tid, row_title, updated_at, wt, row_parent, payload_role, has_completed, latest_status, latest_comp, latest_req in rows:
        if not isinstance(tid, str):
            continue
        is_completed = bool(has_completed)
        is_pending = latest_status in ("running", "starting", "preparing", "queued") and latest_comp is None
        if not is_completed and not is_pending:
            continue
        ts_vals = [ts for ts in (_parse_iso_ts(updated_at), _parse_iso_ts(latest_req)) if ts is not None]
        latest_ts = max(ts_vals) if ts_vals else None
        if not is_completed and is_pending and latest_ts is not None and (now - latest_ts) > ACTIVE_RUN_MAX_IDLE_SECONDS:
            continue
        if parent_thread is not None:
            if row_parent != parent_thread:
                continue
        elif latest_ts is not None and (now - latest_ts) > REVIEW_LOOKBACK_SECONDS:
            continue
        row_title_s = row_title if isinstance(row_title, str) else ""
        row_slug = _extract_slug(tid)
        row_wt = wt.strip() if isinstance(wt, str) and wt.strip() else None
        row_role = resolve_thread_role(
            tid,
            row_title_s,
            parent_thread=row_parent if isinstance(row_parent, str) else None,
            payload_role=payload_role,
            worktree_path=row_wt,
            role_store=role_store,
            now_ts=now,
        )
        if row_role not in ("review", "adversary") or row_role != lane:
            continue
        row_title_key, row_slug_key = review_loop_keys(row_slug, row_title_s)
        if not row_title_key and not row_slug_key:
            continue
        candidates.append({
            "title_key": row_title_key,
            "slug_key": row_slug_key,
            "round": _extract_review_round(row_slug, row_title_s),
        })

    probe: dict[str, object] = {"title_key": title_key, "slug_key": slug_key, "_probe": True}
    best_num: set[int] = set()
    best_un = 0
    best_eff = -1
    for group in group_review_candidates([*candidates, probe]):
        if not any(item is probe for item in group):
            continue
        g_num: set[int] = set()
        g_un = 0
        for item in group:
            if item is probe:
                continue
            rd = item.get("round")
            if isinstance(rd, int):
                g_num.add(rd)
            else:
                g_un += 1
        eff = effective_review_rounds(g_num, g_un)
        if eff > best_eff:
            best_num, best_un, best_eff = g_num, g_un, eff
    return best_num, best_un


_HISTORY_SCAN_RE = re.compile(
    rb'spawn_agent|followup_task|send_input|"Agent"|"Task"|"SendMessage"|'
    rb'invoke_subagent|send_message|tool_result|toolUseResult|function_call_output|'
    rb'TOOL_RESPONSE|TOOL_RESULT|FUNCTION_RESPONSE|tool_call_id|'
    rb'conversationId|conversation_id'
)
_AGENT_ID_TEXT_RE = re.compile(r"\bagentId\s*[:=]\s*[\"']?([A-Za-z0-9_-]{4,})", re.IGNORECASE)
_CONV_ID_TEXT_RE = re.compile(r"\bconversation_?id[\"'\s:=]+([A-Za-z0-9_-]{6,})", re.IGNORECASE)
_DENIED_OUTPUT_RE = re.compile(
    r"(?:permissionDecision[\"'\s:]+deny|hook\s+(?:denied|blocked)|denied\s+by|review\s+round\s+(?:cap|\d+\s+exceeds))",
    re.IGNORECASE,
)


def _normalize_native_target(target: object) -> str:
    if not isinstance(target, str):
        return ""
    cleaned = target.strip()
    if cleaned.startswith("/root/"):
        cleaned = cleaned[len("/root/"):].strip()
    return cleaned.lower()


def _antigravity_response_rows(content: str) -> list[dict]:
    """Read the structured seat results when the tool returned JSON."""
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        return []
    return [row for row in (value if isinstance(value, list) else [value]) if isinstance(row, dict)]


def _continuation_target(tool_name: str, unit: dict) -> str:
    if tool_name in ("Agent", "Task"):
        return _normalize_native_target(unit.get("resume"))
    if tool_name == "SendMessage":
        return _normalize_native_target(unit.get("to") or unit.get("recipient"))
    if tool_name in ("followup_task", "send_input"):
        return _normalize_native_target(unit.get("target") or unit.get("id") or unit.get("agent_id"))
    if tool_name == "send_message":
        return _normalize_native_target(unit.get("Recipient") or unit.get("recipient"))
    return ""


def _canonical_input_hash(inp: object) -> str:
    try:
        encoded = json.dumps(inp, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        encoded = repr(inp).encode("utf-8", errors="replace")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _make_compact_event(call_id: str, tool: str, inp: dict) -> dict:
    """Distill a transcript tool call into prompt-free hashed metadata safe to cache across turns."""
    target = _continuation_target(tool, inp)
    is_continuation = tool in NATIVE_CONTINUATION_TOOLS or bool(target)
    slug, title, body = _unit_slug_title_body(inp)
    aliases: set[str] = set()
    if not is_continuation:
        role = classify_launch_role(tool, inp, slug, title, body)
        lane = "adversary" if role == "adversary" else "review"
        tkey, skey = review_loop_keys(slug, title, body) if role in ("review", "adversary") else (None, None)
        rd = _extract_review_round(slug, title, body) if role in ("review", "adversary") else None
        for k in ("task_name", "name", "Role"):
            a = _normalize_native_target(inp.get(k))
            if a:
                aliases.add(_digest_str(a))
        if call_id:
            aliases.add(_digest_str(call_id.lower()))
    else:
        role = classify_thread_role(target, title, body=body) if (target or title) else "builder"
        lane = "adversary" if role == "adversary" else "review"
        tkey, skey = review_loop_keys(target, title, body)
        rd = _extract_review_round("", title, body)
    return {
        "call_id_hash": _digest_str(call_id) if call_id else "",
        "tool": tool,
        "is_continuation": is_continuation,
        "target_hash": _digest_str(target) if target else "",
        "role": role,
        "lane": lane,
        "title_key": _encode_loop_key(tkey),
        "slug_key": _encode_loop_key(skey),
        "declared_round": rd,
        "aliases": sorted(aliases),
        "has_result": False,
        "failed": False,
        "input_hash": _canonical_input_hash(inp),
    }


def _native_history_cache_path(path: Path, home: Path) -> Path:
    try:
        key_src = str(path.resolve())
    except OSError:
        key_src = str(path)
    digest = hashlib.sha256(key_src.encode("utf-8", errors="replace")).hexdigest()[:24]
    return home / ".agents" / "hooks" / "state" / "native-history" / f"{digest}.json"


def _prune_old_cache_files(directory: Path, retention_s: float, keep: Path) -> None:
    cutoff = time.time() - retention_s
    try:
        for entry in directory.iterdir():
            if entry == keep or entry.suffix != ".json":
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def _native_transcript_history(
    transcript_path: object,
    *,
    home: Path | None = None,
    current_tool_use_id: str | None = None,
    current_tool_name: str | None = None,
    current_tool_input: dict | None = None,
    write_cache: bool = True,
) -> tuple[dict[str, list[dict]], list[dict]]:
    """Scan full transcript history incrementally (with prompt-free offset cache) across Claude/Codex/Antigravity."""
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return {}, []
    path = Path(transcript_path)
    if path.name == "transcript.jsonl":
        full = path.with_name("transcript_full.jsonl")
        if full.is_file():
            path = full
    try:
        st = path.stat()
    except OSError:
        return {}, []
    size = st.st_size
    if size <= 0:
        return {}, []

    root_home = Path.home() if home is None else home
    cache_path = _native_history_cache_path(path, root_home)

    try:
        with path.open("rb") as head_stream:
            head_hash = hashlib.sha256(head_stream.read(4096)).hexdigest()[:16]
    except OSError:
        return {}, []

    events: list[dict] = []
    start_offset = 0
    last_open_agy_call_id_hash: str | None = None
    try:
        if cache_path.is_file():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("v") == NATIVE_HISTORY_VERSION
                and cached.get("ino") == st.st_ino
                and cached.get("head_hash") == head_hash
                and isinstance(cached.get("offset"), int)
                and 0 <= cached["offset"] <= size
                and isinstance(cached.get("events"), list)
            ):
                events = [ev for ev in cached["events"] if isinstance(ev, dict)]
                start_offset = cached["offset"]
                raw_last = cached.get("last_open_agy_call_id_hash")
                last_open_agy_call_id_hash = raw_last if isinstance(raw_last, str) and raw_last else None
    except (OSError, ValueError):
        events = []
        start_offset = 0
        last_open_agy_call_id_hash = None

    calls_by_id: dict[str, list[dict]] = {}
    for ev in events:
        if cid_hash := ev.get("call_id_hash"):
            calls_by_id.setdefault(cid_hash, []).append(ev)
    last_open_agy_spawns = calls_by_id.get(last_open_agy_call_id_hash or "", [])

    def add_alias(rec: dict, alias: str) -> None:
        if not alias:
            return
        hashed = _digest_str(alias)
        aliases = rec.setdefault("aliases", [])
        if hashed not in aliases:
            aliases.append(hashed)

    def record_call(call_id: str, tool: str, inp: dict) -> dict:
        rec = _make_compact_event(call_id, tool, inp)
        events.append(rec)
        cid_hash = rec.get("call_id_hash")
        if isinstance(cid_hash, str) and cid_hash:
            calls_by_id.setdefault(cid_hash, []).append(rec)
        return rec

    def process_line(raw_line: bytes) -> None:
        nonlocal last_open_agy_spawns
        if not _HISTORY_SCAN_RE.search(raw_line):
            return
        try:
            entry = json.loads(raw_line.decode("utf-8", errors="replace"))
        except ValueError:
            return
        if not isinstance(entry, dict):
            return
        etype = entry.get("type")

        # Claude assistant tool_use blocks
        if etype == "assistant":
            msg = entry.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict) or part.get("type") != "tool_use":
                        continue
                    name = part.get("name")
                    inp = part.get("input")
                    if name in ("Agent", "Task", "SendMessage") and isinstance(inp, dict):
                        record_call(str(part.get("id") or ""), name, inp)

        # Claude user tool_result / toolUseResult
        elif etype == "user":
            msg = entry.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            tur = entry.get("toolUseResult") if isinstance(entry.get("toolUseResult"), dict) else None
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict) or part.get("type") != "tool_result":
                        continue
                    raw_cid = str(part.get("tool_use_id") or "")
                    records = calls_by_id.get(_digest_str(raw_cid), [])
                    if not records:
                        continue
                    rec = records[-1]
                    rec["has_result"] = True
                    if part.get("is_error") is True:
                        rec["failed"] = True
                    if tur is not None:
                        for key in ("agentId", "resumedAgentId", "revivedAgentId"):
                            add_alias(rec, _normalize_native_target(tur.get(key)))
                        if str(tur.get("status") or "").lower() in ("failed", "error", "cancelled", "denied"):
                            rec["failed"] = True
                    body_val = part.get("content")
                    text = body_val if isinstance(body_val, str) else json.dumps(body_val) if body_val else ""
                    if text:
                        for m in _AGENT_ID_TEXT_RE.finditer(text):
                            add_alias(rec, m.group(1).lower())
                        if _DENIED_OUTPUT_RE.search(text[:400]):
                            rec["failed"] = True

        # Codex response_item function_call / function_call_output
        elif etype == "response_item":
            pl = entry.get("payload")
            if not isinstance(pl, dict):
                return
            ptype = pl.get("type")
            if ptype == "function_call":
                name = pl.get("name")
                if name in ("spawn_agent", "followup_task", "send_input"):
                    raw_args = pl.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            inp = json.loads(raw_args)
                        except ValueError:
                            inp = {}
                    elif isinstance(raw_args, dict):
                        inp = raw_args
                    else:
                        inp = {}
                    if isinstance(inp, dict):
                        record_call(str(pl.get("call_id") or ""), name, inp)
            elif ptype == "function_call_output":
                raw_cid = str(pl.get("call_id") or "")
                records = calls_by_id.get(_digest_str(raw_cid), [])
                if records:
                    rec = records[-1]
                    rec["has_result"] = True
                    out = pl.get("output")
                    out_text = out if isinstance(out, str) else ""
                    if out_text:
                        if _DENIED_OUTPUT_RE.search(out_text[:400]):
                            rec["failed"] = True
                        try:
                            parsed = json.loads(out_text)
                        except ValueError:
                            parsed = None
                        if isinstance(parsed, dict):
                            for key in ("task_name", "agent_id", "id", "nickname"):
                                add_alias(rec, _normalize_native_target(parsed.get(key)))
                            if parsed.get("error") or str(parsed.get("status") or "").lower() in ("failed", "error", "denied"):
                                rec["failed"] = True

        # Antigravity PLANNER_RESPONSE & tool response steps
        elif etype == "PLANNER_RESPONSE":
            tcs = entry.get("tool_calls")
            if isinstance(tcs, list):
                for idx, tc in enumerate(tcs):
                    if not isinstance(tc, dict):
                        continue
                    name = tc.get("name")
                    if name not in ("invoke_subagent", "send_message"):
                        continue
                    raw_args = tc.get("arguments") or tc.get("args")
                    if isinstance(raw_args, str):
                        try:
                            inp = json.loads(raw_args)
                        except ValueError:
                            inp = {}
                    elif isinstance(raw_args, dict):
                        inp = raw_args
                    else:
                        inp = {}
                    if not isinstance(inp, dict):
                        continue
                    cid = str(tc.get("id") or tc.get("call_id") or f"agy-{entry.get('step_index', len(events))}-{idx}")
                    records = [record_call(cid, name, unit) for unit in _review_launch_units(name, inp)]
                    if name == "invoke_subagent":
                        last_open_agy_spawns = records
        else:
            raw_cid = str(entry.get("tool_call_id") or entry.get("call_id") or "")
            records = calls_by_id.get(_digest_str(raw_cid), [])
            content_str = entry.get("content") if isinstance(entry.get("content"), str) else ""
            if not records and last_open_agy_spawns and _CONV_ID_TEXT_RE.search(content_str):
                records = last_open_agy_spawns
            if not records:
                return
            targets: dict[str, set[str]] = {m.group(1).lower(): set() for m in _CONV_ID_TEXT_RE.finditer(content_str)}
            rows = _antigravity_response_rows(content_str)
            batch_failed = str(entry.get("status") or "").upper() == "ERROR"
            for row in rows:
                target = _normalize_native_target(row.get("conversationId") or row.get("conversation_id"))
                label = _normalize_native_target(row.get("Role") or row.get("role"))
                label_hash = _digest_str(label) if label else ""
                if target:
                    roles = targets.setdefault(target, set())
                    if label_hash:
                        roles.add(label_hash)
                if row.get("error") or str(row.get("status") or "").lower() in ("failed", "error", "denied", "cancelled"):
                    for rec in records:
                        if len(records) == 1 or label_hash in rec["aliases"]:
                            rec["failed"] = True
            if (len(records) == 1 or not rows) and _DENIED_OUTPUT_RE.search(content_str[:400]):
                batch_failed = True
            for rec in records:
                rec["has_result"] = True
                rec["failed"] |= batch_failed
            for target, roles in targets.items():
                matches = [rec for rec in records if roles.intersection(rec["aliases"])]
                # Without an explicit match, every seat in the batch is possible.
                for rec in matches or records:
                    add_alias(rec, target)
            if last_open_agy_spawns and records[0] is last_open_agy_spawns[0]:
                last_open_agy_spawns = []

    committed_offset = start_offset
    trailing_partial: bytes | None = None
    try:
        with path.open("rb") as stream:
            if start_offset > 0:
                stream.seek(start_offset)
            while True:
                raw_line = stream.readline()
                if not raw_line:
                    break
                if raw_line.endswith(b"\n"):
                    process_line(raw_line)
                    committed_offset = stream.tell()
                else:
                    trailing_partial = raw_line
                    break
    except OSError:
        return {}, []

    if write_cache and committed_offset > start_offset:
        _atomic_write_json(cache_path, {
            "v": NATIVE_HISTORY_VERSION,
            "ino": st.st_ino,
            "head_hash": head_hash,
            "offset": committed_offset,
            "last_open_agy_call_id_hash": last_open_agy_spawns[0]["call_id_hash"] if last_open_agy_spawns else None,
            "events": events,
            "at": time.time(),
        })
        if start_offset == 0:
            _prune_old_cache_files(cache_path.parent, NATIVE_HISTORY_RETENTION_SECONDS, cache_path)

    if trailing_partial is not None:
        process_line(trailing_partial)

    # Exclude the current in-flight PreToolUse call itself if the harness flushed it to transcript first.
    excluded_call: str | None = None
    if current_tool_use_id:
        excluded_call = _digest_str(current_tool_use_id)
    elif events and current_tool_name and isinstance(current_tool_input, dict):
        last = events[-1]
        group = calls_by_id.get(last.get("call_id_hash"), [])
        unit_hashes = [_canonical_input_hash(unit) for unit in _review_launch_units(current_tool_name, current_tool_input)]
        if last.get("tool") == current_tool_name and group and not any(ev["has_result"] for ev in group):
            if [ev["input_hash"] for ev in group] == unit_hashes:
                excluded_call = last["call_id_hash"]

    agents: dict[str, list[dict]] = {}
    alias_calls: dict[str, str] = {}
    spawns: list[dict] = []
    for ev in events:
        if (excluded_call and ev.get("call_id_hash") == excluded_call) or ev.get("failed"):
            continue
        is_continuation = bool(ev.get("is_continuation"))
        aliases = [str(a) for a in ev.get("aliases", []) if isinstance(a, str) and a]

        if not is_continuation:
            role = str(ev.get("role") or "builder")
            lane = str(ev.get("lane") or ("adversary" if role == "adversary" else "review"))
            tkey = ev.get("title_key") if _is_encoded_key(ev.get("title_key")) else None
            skey = ev.get("slug_key") if _is_encoded_key(ev.get("slug_key")) else None
            rd = ev.get("declared_round") if isinstance(ev.get("declared_round"), int) else None
            agent_rec = {
                "role": role,
                "lane": lane,
                "title_key": tkey,
                "slug_key": skey,
                "turns": 1,
                "numbered": {rd} if rd is not None else set(),
                "unnumbered": 0 if rd is not None else 1,
                "shared_turns": set(),
            }
            spawns.append(agent_rec)
            for alias in aliases:
                call = ev["call_id_hash"]
                if call and alias_calls.get(alias) == call:
                    agents[alias].append(agent_rec)
                else:
                    agents[alias] = [agent_rec]
                alias_calls[alias] = call
        else:
            target_hash = str(ev.get("target_hash") or "")
            if not target_hash:
                continue
            matches = agents.get(target_hash, [])
            if not matches:
                inferred = str(ev.get("role") or "builder")
                if inferred in ("review", "adversary"):
                    tkey = ev.get("title_key") if _is_encoded_key(ev.get("title_key")) else None
                    skey = ev.get("slug_key") if _is_encoded_key(ev.get("slug_key")) else None
                    agent_rec = {
                        "role": inferred,
                        "lane": inferred,
                        "title_key": tkey,
                        "slug_key": skey,
                        "turns": 0,
                        "numbered": set(),
                        "unnumbered": 0,
                        "shared_turns": set(),
                    }
                    matches = [agent_rec]
                    agents[target_hash] = matches
                    spawns.append(agent_rec)
                else:
                    continue
            rd = ev.get("declared_round")
            ev_tkey = ev.get("title_key")
            for agent_rec in matches:
                agent_rec["turns"] += 1
                if agent_rec["role"] not in ("review", "adversary"):
                    continue
                if len(matches) > 1:
                    agent_rec["shared_turns"].add(ev["call_id_hash"] or ev["input_hash"])
                elif isinstance(rd, int):
                    agent_rec["numbered"].add(rd)
                else:
                    agent_rec["unnumbered"] += 1
                if agent_rec["title_key"] is None and _is_encoded_key(ev_tkey):
                    agent_rec["title_key"] = ev_tkey
            for alias in aliases:
                agents[alias] = matches
    return agents, spawns


def _native_loop_rounds(
    spawns: list[dict],
    *,
    title_key: object,
    slug_key: object,
    lane: str,
) -> tuple[set[int], int]:
    if not title_key and not slug_key:
        return set(), 0
    lane_spawns: list[dict[str, object]] = [
        rec for rec in spawns
        if rec["role"] in ("review", "adversary") and rec["lane"] == lane
    ]
    probe: dict[str, object] = {"title_key": title_key, "slug_key": slug_key, "_probe": True}
    best_num: set[int] = set()
    best_un = 0
    best_eff = -1
    for group in group_review_candidates([*lane_spawns, probe]):
        if not any(item is probe for item in group):
            continue
        g_num: set[int] = set()
        g_un = 0
        shared_turns: set[str] = set()
        for rec in group:
            if rec is probe:
                continue
            rec_num = rec["numbered"]
            g_num.update(rec_num)
            shared = rec.get("shared_turns", set())
            shared_turns.update(shared)
            extra = max(int(rec["unnumbered"]), int(rec["turns"]) - len(rec_num) - len(shared))
            g_un += max(0, extra)
        g_un += len(shared_turns)
        eff = effective_review_rounds(g_num, g_un)
        if eff > best_eff:
            best_num, best_un, best_eff = g_num, g_un, eff
    return best_num, best_un


def extract_review_round(slug: str, title: str, body: str = "") -> int | None:
    """Extract a declared review round from launch metadata (or body fallback when unnumbered)."""
    return _extract_review_round(slug, title, body)


def review_round_cap() -> int:
    """Return the active review-round cap (honoring AGENTS_MAX_REVIEW_ROUNDS)."""
    return _configured_positive_int("AGENTS_MAX_REVIEW_ROUNDS", DEFAULT_MAX_REVIEW_ROUNDS)


def query_review_rounds(
    home: Path,
    *,
    title_key: object,
    slug_key: object,
    lane: str,
    parent_thread: str | None = None,
    transcript_path: object = None,
    now_ts: float | None = None,
) -> tuple[set[int], int]:
    """Read-only combined review-round count across T3 statev2 and an optional native transcript."""
    s_num, s_un = _review_rounds_in_statev2(
        home,
        parent_thread=parent_thread,
        title_key=title_key,
        slug_key=slug_key,
        lane=lane,
        now_ts=now_ts,
    )
    n_num: set[int] = set()
    n_un = 0
    if isinstance(transcript_path, str) and transcript_path.strip():
        _, spawns = _native_transcript_history(
            transcript_path,
            home=home,
            write_cache=False,
        )
        n_num, n_un = _native_loop_rounds(
            spawns,
            title_key=title_key,
            slug_key=slug_key,
            lane=lane,
        )
    return s_num | n_num, s_un + n_un


def _deny_review_cap(reason: str) -> dict:
    return _deny(
        f"{reason} Stop looping, quarantine this PR, summarize open/disputed findings for the user, "
        "and wait for explicit user approval. For an approved fresh review, use the caller's "
        "[extend-review: <reason>] metadata described in the agent-roles skill."
    )


def _check_native_continuation(
    unit: dict,
    *,
    tool_name: str,
    payload: dict,
    parent_thread: str | None,
    home: Path,
    review_cap: int,
    builder_cap: int,
) -> dict | None:
    target = _continuation_target(tool_name, unit)
    _, summary, body = _unit_slug_title_body(unit)
    cur_id = str(payload.get("tool_use_id") or payload.get("call_id") or "") or None
    agents, spawns = _native_transcript_history(
        payload.get("transcript_path"),
        home=home,
        current_tool_use_id=cur_id,
        current_tool_name=tool_name,
        current_tool_input=unit,
    )
    matches = agents.get(_digest_str(target), []) if target else []

    if not matches:
        inferred = classify_thread_role(target, summary, body=body) if (target or summary) else "builder"
        if inferred not in ("review", "adversary"):
            if _requests_review(_strip_leading_directives(body)):
                inferred = _review_lane(target, summary, body)
            else:
                return None
        if _review_extension_approved(tool_name, unit):
            return None
        declared_round = _extract_review_round(target, summary, body)
        if declared_round is not None and declared_round > review_cap:
            return _deny_review_cap(
                f"Review round {declared_round} exceeds the {review_cap}-round cap "
                f"(agent-roles budget: 3 default, {review_cap} max)."
            )
        tkey, skey = review_loop_keys(target, summary, body)
        if tkey or skey:
            s_num, s_un = _review_rounds_in_statev2(
                home, parent_thread=parent_thread, title_key=tkey, slug_key=skey, lane=inferred,
            )
            counted = effective_review_rounds(s_num, s_un)
            if counted >= review_cap:
                return _deny_review_cap(
                    f"Review round cap reached for {(tkey or skey)!r} ({inferred} lane already has "
                    f"{counted} completed/active rounds, cap {review_cap})."
                )
        return None

    for agent_rec in matches:
        role = agent_rec["role"]
        if role == "research":
            continue
        if role == "builder":
            if _has_leading_extension_opt_in(unit, "extend-builder"):
                continue
            turns = int(agent_rec["turns"])
            if turns >= builder_cap:
                return _deny(
                    f"Native builder subagent {target!r} already has {turns} turns (cap {builder_cap}). "
                    "Apply small edits directly, quarantine and escalate to the user, or start a fresh "
                    "builder with a concise handoff (or start the message with [extend-builder: <reason>] "
                    "only if the user explicitly authorized extending)."
                )
            continue

        # Reviewer or adversary continuation.
        if _review_extension_approved(tool_name, unit):
            continue
        lane = agent_rec["lane"]
        declared_round = _extract_review_round("", summary, body)
        if declared_round is not None and declared_round > review_cap:
            return _deny_review_cap(
                f"Review round {declared_round} exceeds the {review_cap}-round cap "
                f"(agent-roles budget: 3 default, {review_cap} max)."
            )
        cur_tkey, cur_skey = review_loop_keys("", summary, body)
        tkey = agent_rec["title_key"] or cur_tkey
        skey = agent_rec["slug_key"] or cur_skey
        s_num, s_un = _review_rounds_in_statev2(
            home, parent_thread=parent_thread, title_key=tkey, slug_key=skey, lane=lane,
        )
        n_num, n_un = _native_loop_rounds(spawns, title_key=tkey, slug_key=skey, lane=lane)
        combined_rounds = effective_review_rounds(s_num | n_num, s_un + n_un)
        effective_prior = max(int(agent_rec["turns"]), combined_rounds)
        if effective_prior >= review_cap:
            label = cur_tkey or cur_skey or target or "this loop"
            return _deny_review_cap(
                f"Review round cap reached for {label!r} ({lane} lane already has {effective_prior} "
                f"completed/active rounds, cap {review_cap})."
            )
    return None


def _check_review_round_cap_unit(
    unit: dict,
    *,
    tool_name: str,
    payload: dict,
    parent_thread: str | None,
    home: Path,
    cap: int,
    builder_cap: int,
    batch_entries: list[tuple[str, str | None, str | None, int | None]] | None = None,
) -> dict | None:
    if tool_name in ("Agent", "Task") and _continuation_target(tool_name, unit):
        return _check_native_continuation(
            unit,
            tool_name=tool_name,
            payload=payload,
            parent_thread=parent_thread,
            home=home,
            review_cap=cap,
            builder_cap=builder_cap,
        )

    slug, title, body = _unit_slug_title_body(unit)
    role = classify_launch_role(tool_name, unit, slug, title, body)
    if role not in ("review", "adversary"):
        return None
    title_key, slug_key = review_loop_keys(slug, title, body)
    declared_round = _extract_review_round(slug, title, body)
    lane = role

    if _review_extension_approved(tool_name, unit):
        if batch_entries is not None:
            batch_entries.append((lane, title_key, slug_key, declared_round))
        return None

    if declared_round is not None and declared_round > cap:
        return _deny_review_cap(
            f"Review round {declared_round} exceeds the {cap}-round cap "
            f"(agent-roles budget: 3 default, {cap} max)."
        )

    s_num, s_un = _review_rounds_in_statev2(
        home,
        parent_thread=parent_thread,
        title_key=title_key,
        slug_key=slug_key,
        lane=lane,
    )
    cur_id = str(payload.get("tool_use_id") or payload.get("call_id") or "") or None
    _, spawns = _native_transcript_history(
        payload.get("transcript_path"),
        home=home,
        current_tool_use_id=cur_id,
        current_tool_name=tool_name,
        current_tool_input=_unwrap_input(payload) if tool_name == "invoke_subagent" else unit,
    )
    n_num, n_un = _native_loop_rounds(spawns, title_key=title_key, slug_key=slug_key, lane=lane)
    b_num: set[int] = set()
    b_un = 0
    if batch_entries:
        for b_lane, b_tkey, b_skey, b_rd in batch_entries:
            if b_lane != lane:
                continue
            if not _loops_match(title_key, slug_key, b_tkey, b_skey):
                continue
            if b_rd is not None:
                b_num.add(b_rd)
            else:
                b_un += 1
    numbered = s_num | n_num | b_num
    counted_rounds = effective_review_rounds(numbered, s_un + n_un + b_un)
    would_exceed = (
        (declared_round is None and counted_rounds >= cap)
        or (declared_round is not None and declared_round not in numbered and counted_rounds >= cap)
    )
    if would_exceed:
        loop_label = title_key or slug_key or "this loop"
        return _deny_review_cap(
            f"Review round cap reached for {loop_label!r} ({lane} lane already has {counted_rounds} "
            f"completed/active rounds, cap {cap})."
        )
    if batch_entries is not None:
        batch_entries.append((lane, title_key, slug_key, declared_round))
    return None


def _check_review_round_cap(payload: dict, home: Path | None = None) -> dict | None:
    tool_name = str(payload.get("tool_name") or "")
    if tool_name not in (DELEGATION_TOOLS | NATIVE_CONTINUATION_TOOLS):
        return None
    tool_input = _unwrap_input(payload)
    if not tool_input:
        return None
    root_home = Path.home() if home is None else home
    parent_thread = _current_parent_thread(payload)
    cap = _configured_positive_int("AGENTS_MAX_REVIEW_ROUNDS", DEFAULT_MAX_REVIEW_ROUNDS)
    builder_cap = _configured_positive_int("AGENTS_MAX_BUILDER_RUNS", DEFAULT_MAX_BUILDER_FOLLOWUP_RUNS)

    if tool_name in NATIVE_CONTINUATION_TOOLS:
        return _check_native_continuation(
            tool_input,
            tool_name=tool_name,
            payload=payload,
            parent_thread=parent_thread,
            home=root_home,
            review_cap=cap,
            builder_cap=builder_cap,
        )

    batch_entries: list[tuple[str, str | None, str | None, int | None]] = []
    for item in _review_launch_units(tool_name, tool_input):
        denied = _check_review_round_cap_unit(
            item,
            tool_name=tool_name,
            payload=payload,
            parent_thread=parent_thread,
            home=root_home,
            cap=cap,
            builder_cap=builder_cap,
            batch_entries=batch_entries,
        )
        if denied:
            return denied
    return None


def guard(payload: dict, home: Path | None = None) -> dict | None:
    raw_tool = payload.get("tool_name")
    tool = canonical_tool_name(raw_tool)
    if tool != raw_tool:
        payload = {**payload, "tool_name": tool}
    if tool in THREAD_TRANSFER_TOOLS:
        return _check_child_no_delegation(payload, home=home)
    if tool not in TOOLS:
        return None
    denied = (
        _check_child_no_delegation(payload, home=home)
        or _check_thread_send(payload, home=home)
        or _check_review_target_leak(payload)
        or _check_review_round_cap(payload, home=home)
        or _check_claude_max_effort(payload, home=home)
        or _check_claude_fork(payload)
        or _check_antigravity_3p_inherit(payload)
        or _check_ultra_tier(payload, home=home)
        or _check_concurrency_and_resources(payload, home=home)
    )
    if denied is None:
        _record_declared_launch_roles(payload, home=home)
    return denied
