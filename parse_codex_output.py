#!/usr/bin/env python3
"""JSON-shape validator for Codex review output (spec §4 A5).

Returns a canonical telemetry dict; parse_path in
{strict_json, json_extracted, unparseable}. Markdown fallback retired.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, List, Optional

# Map between severity names and P-levels for backward compatibility
SEVERITY_TO_PRIORITY = {
    "critical": "P0",
    "high": "P1",
    "medium": "P2",
    "low": "P3",
}

PRIORITY_TO_SEVERITY = {v: k for k, v in SEVERITY_TO_PRIORITY.items()}

SEVERITY_LEVELS = {"critical": 0, "high": 1, "medium": 2, "low": 3}

# The only verdicts that can clear the gate (compared after normalize_verdict).
# The review prompt asks for 'pass'; 'approve' is the clean verdict of the
# structured and native text contracts. Any other verdict, known ('fix',
# 'needs-attention') or not ('reject'), is not an approval.
APPROVING_VERDICTS = frozenset({"pass", "approve"})
PRIORITY_LEVELS = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, "P4": 4}


def parse_codex_review(output: str) -> Dict[str, Any]:
    """Validate Codex JSON output against the schema contract.

    Returns the canonical telemetry dict per spec §4 A5:
        {
            "verdict": str | None,
            "findings": list[dict],
            "parseable": bool,
            "parse_path": "strict_json" | "json_extracted" | "unparseable",
            "schema_valid": bool,
            "missing_fields": list[str],
            "parse_warnings": list[str],
        }

    Markdown fallback was retired in A5 — JSON issues now telemeter
    via parse_path='unparseable' rather than fall back to markdown.
    """
    if not output or not output.strip():
        return _unparseable_result(["empty output"])

    try:
        # Strict JSON: companion emits a single JSON object.
        strict = _try_parse_strict_json(output)
        if strict is not None:
            return strict

        # JSON extracted from surrounding text (less ideal; companion-emit drift).
        extracted = _try_extract_json(output)
        if extracted is not None:
            return extracted
    except _RepeatedKeyError as exc:
        return _refused_extraction(
            "unique_keys",
            f"a JSON object repeats the key {exc.args[0]!r}; refusing to pick a value",
        )
    except RecursionError:
        return _refused_extraction(
            "readable_json", "the output holds JSON that is nested too deeply to read")
    except _UnreadableNumberError as exc:
        return _refused_extraction("readable_json", f"the output holds a number {exc}")

    return _unparseable_result(["no parseable JSON object found"])


class _RepeatedKeyError(Exception):
    """A JSON object repeats a key. Not a ValueError, so no JSON fallback eats it."""


def _unique_keys(pairs: List[tuple]) -> dict:
    """object_pairs_hook that refuses a repeated key at any depth.

    json keeps the last value, so a later "pass" would silently replace a
    "fix" and its findings.
    """
    data: Dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise _RepeatedKeyError(key)
        data[key] = value
    return data


class _UnreadableNumberError(Exception):
    """A number the report cannot carry. Not a ValueError, as above."""


# An own limit: the one of Python is a setting that a user can switch off.
_MAX_NUMBER_LENGTH = 100


def _to_int(text: str) -> int:
    if len(text) > _MAX_NUMBER_LENGTH:
        raise _UnreadableNumberError("with too many digits to read")
    return int(text)


def _to_float(text: str) -> float:
    """Also takes NaN and Infinity, which json reads although JSON has neither."""
    if len(text) > _MAX_NUMBER_LENGTH:
        raise _UnreadableNumberError("with too many digits to read")
    number = float(text)
    if not math.isfinite(number):
        raise _UnreadableNumberError(f"that is not finite ({text})")
    return number


_JSON_DECODER = json.JSONDecoder(
    object_pairs_hook=_unique_keys,
    parse_int=_to_int,
    parse_float=_to_float,
    parse_constant=_to_float,
)


def _try_parse_strict_json(output: str) -> Optional[Dict[str, Any]]:
    """Try to parse the entire output as a single JSON object."""
    text = output.strip()
    try:
        data = _JSON_DECODER.decode(text)
    except json.JSONDecodeError:
        return None
    except _UnreadableNumberError:
        if text.startswith("{"):
            raise
        return None  # a text that starts with a number, or a list
    if not isinstance(data, dict):
        return None
    if _is_stream_event(data):
        return _refused_event_stream()
    return _validate_and_finalize(data, parse_path="strict_json")


def _try_extract_json(output: str) -> Optional[Dict[str, Any]]:
    """Scan surrounding text for top-level JSON objects.

    Uses json.JSONDecoder().raw_decode from each '{' position (quote-aware:
    braces inside strings don't confuse it), retries the next '{' on failure,
    and skips past each decoded object so nested objects are not counted on
    their own. A candidate verdict object is a top-level object with a
    "verdict" key. More than one candidate is refused rather than guessed
    at: text quoted from the code under review can carry an object shaped
    like a verdict, and picking one would let planted text decide the
    review. A single candidate must also be the first object: picking a
    later one would let a planted approval win behind any other JSON. And a
    verdict object next to a text verdict line or finding markers outside
    the objects is refused too: two verdicts in two formats.
    Otherwise the first object is validated, as before. An approving verdict
    is then refused unless a lone code fence is all the text around it. A
    verdict that does not approve is kept, because it blocks anyway. Signals
    companion-emit drift via parse_warnings.
    """
    objects: List[dict] = []
    outside: List[str] = []
    pos = 0
    scanned = 0
    while True:
        start = output.find("{", pos)
        if start < 0:
            break
        try:
            data, end = _JSON_DECODER.raw_decode(output, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        if not isinstance(data, dict):
            pos = start + 1
            continue
        objects.append(data)
        outside.append(output[scanned:start])
        pos = scanned = end
    outside.append(output[scanned:])

    if not objects:
        return None

    if _is_stream_event(objects[0]):
        return _refused_event_stream()

    candidates = sum(1 for obj in objects if "verdict" in obj)
    if candidates > 1:
        return _refused_extraction(
            "single_verdict_object",
            f"{candidates} candidate verdict objects in surrounding text; "
            "refusing to pick one",
        )
    if candidates and _has_text_verdict_evidence("\n".join(outside)):
        # A JSON verdict next to a text verdict line or finding markers is
        # two verdicts in two formats. Taking the JSON one would let a quoted
        # approval silence the reviewer's own text findings.
        return _refused_extraction(
            "single_verdict_format",
            "a JSON verdict object and a text verdict or finding markers in "
            "the same output; refusing to pick one",
        )
    if candidates == 1 and "verdict" not in objects[0]:
        # Selecting the later verdict object would let a planted approval
        # win whenever any other JSON object precedes it.
        return _refused_extraction(
            "verdict_object_first",
            "the verdict object is not the first JSON object in surrounding "
            "text; refusing to pick it",
        )

    result = _validate_and_finalize(objects[0], parse_path="json_extracted")
    if (
        result["schema_valid"]
        and normalize_verdict(result["verdict"]) in APPROVING_VERDICTS
        and not _is_lone_code_fence(outside)
    ):
        # An approval is trusted only as the whole answer. Beside other text
        # it may be a quote from the code under review, with the reviewer's
        # own objection in plain words next to it.
        return _refused_extraction(
            "approval_is_whole_output",
            "a JSON approval with other text around it; refusing it. The "
            "reviewer must return only the JSON object",
        )
    result["parse_warnings"].append(
        "JSON extracted from surrounding text; companion should emit strict JSON"
    )
    return result


def _is_stream_event(obj: dict) -> bool:
    """True for one line of the event stream that `codex exec --json` prints.

    Only an object without a verdict counts. Such an object at the start of the
    output never led to an approval, so this names a refusal, it adds no way in.
    """
    kind = obj.get("type")
    return (
        "verdict" not in obj
        and isinstance(kind, str)
        and kind.startswith(("thread.", "turn.", "item."))
    )


def _refused_event_stream() -> Dict[str, Any]:
    """The stream is refused whole, even when its last message is an approval.

    It also carries tool results, so text from the code under review, and
    several messages. Which one is the review is for the reviewer command to
    say, by printing only that one.
    """
    return _refused_extraction(
        "review_not_event_stream",
        "the output is a stream of events, not a review. Take "
        "--json out of reviewer_command, or leave the key out to use the default",
    )


def _is_lone_code_fence(outside: List[str]) -> bool:
    """True when one code fence, bare or marked json, is all the text there is.

    `outside` holds the text before, between, and after the JSON objects, so
    two entries mean one object.
    """
    around = [text.strip().lower() for text in outside]
    return around in (["```", "```"], ["```json", "```"])


# A text-format finding marker on a line start, bulleted or not, with any
# bracketed word ('- [high] ...', '[P1] ...', '- [blocker] ...'). Broader
# than _FINDING_MARKER_RE on purpose: it only decides refusal, never what a
# finding says, so an unknown severity counts as evidence instead of being
# ignored. A markdown checkbox ('- [x]') also matches; that only blocks.
_TEXT_FINDING_EVIDENCE_RE = re.compile(r"(?m)^[^\w\n]*\[[A-Za-z][\w-]*\]")


def _has_text_verdict_evidence(text: str) -> bool:
    """True when text outside the JSON objects carries a text-format verdict."""
    return bool(
        _VERDICT_LINE_CANDIDATE_RE.search(text)
        or _TEXT_FINDING_EVIDENCE_RE.search(text)
    )


def _refused_extraction(
    missing_field: str, warning: str, parse_path: str = "json_extracted"
) -> Dict[str, Any]:
    """An output refused as ambiguous or unreadable.

    parseable=True with schema_valid=False makes the pipeline report
    parse_error directly. parseable=False would send the output on to the
    native text parser, a second chance for planted text (a quoted
    'Verdict: pass' line) to be read as the verdict.
    """
    return {
        "verdict": None,
        "findings": [],
        "parseable": True,
        "parse_path": parse_path,
        "schema_valid": False,
        "missing_fields": [missing_field],
        "parse_warnings": [warning],
    }


def starts_like_json(output: str) -> bool:
    """True when the output opens with '{', alone or after one opening code fence.

    Such output is a JSON review even when it does not parse. The text parser
    must not get it: a string in it can quote a 'Verdict: pass' line.
    """
    before, brace, _ = output.partition("{")
    before = before.strip()
    if before.startswith(("```", "~~~")):
        before = before.partition("\n")[2]  # drop the fence line
    return bool(brace) and not before.strip()


def normalize_verdict(verdict: Any) -> Optional[str]:
    """Lowercase a verdict and strip surrounding quotes and punctuation.

    Returns None for a verdict that is not a string or is empty once
    stripped: that is a missing verdict, never a clean one.
    """
    if not isinstance(verdict, str):
        return None
    return verdict.strip().strip("\"'.,;:").strip().lower() or None


def _canonical_severity(severity: Any) -> Optional[str]:
    """Map a severity name or P-level onto the severity enum.

    Returns None for anything that is not a string naming a known level.
    """
    if not isinstance(severity, str):
        return None
    key = severity.strip().lower()
    key = _P_LEVEL_SEVERITY.get(key, key)
    return key if key in SEVERITY_LEVELS else None


# A review needs three levels: the object, its findings, one finding.
_MAX_NESTING = 100


def _nested_too_deeply(data: dict) -> bool:
    """True when objects and lists go deeper than _MAX_NESTING, level by level."""
    level: List[Any] = [data]
    for _ in range(_MAX_NESTING):
        level = [
            child
            for item in level
            for child in (item.values() if isinstance(item, dict) else item)
            if isinstance(child, (dict, list))
        ]
        if not level:
            return False
    return True


def _validate_and_finalize(data: dict, *, parse_path: str) -> Dict[str, Any]:
    """Validate JSON shape against the contract; return canonical result."""
    if _nested_too_deeply(data):
        # How much the decoder reads before it gives up depends on the Python
        # version. Some read more than the report can then be written with.
        raise RecursionError

    missing: List[str] = []
    parse_warnings: List[str] = []

    # A null, non-string, or blank verdict counts as missing, not as clean.
    verdict = data.get("verdict")
    normalized = normalize_verdict(verdict)
    if normalized is None:
        missing.append("verdict")
    if "findings" not in data:
        missing.append("findings")

    # findings must be a list of objects. A null, a scalar, or an entry that
    # is not an object is malformed evidence, not an empty review: coercing it
    # to an empty list would let a "pass" over a broken payload clear the gate.
    raw_findings = data.get("findings", [])
    if not isinstance(raw_findings, list):
        parse_warnings.append("findings is not a list; treating as empty")
        if "findings" in data:
            missing.append("findings_list")
        raw_findings = []

    findings: List[Dict[str, Any]] = []
    for i, f in enumerate(raw_findings):
        if not isinstance(f, dict):
            parse_warnings.append(f"finding[{i}] is not a dict; skipped")
            missing.append(f"finding[{i}]")
            continue
        # Per-finding required-key check. A severity must name a level in the
        # enum, or the P-level alias of one (P0 is critical). Anything else is
        # a schema error: the threshold filter would read an unknown severity
        # as below every threshold and drop the finding, so a "pass" carrying
        # a critical finding would clear the gate.
        severity = _canonical_severity(f.get("severity"))
        if severity is None:
            missing.append(f"finding[{i}].severity")
        if "file" not in f:
            missing.append(f"finding[{i}].file")
        if not f.get("body") and not f.get("title"):
            missing.append(f"finding[{i}].body_or_title")
        findings.append({
            "severity": severity or f.get("severity"),
            "file": f.get("file"),
            "line_start": f.get("line_start"),
            "line_end": f.get("line_end"),
            "title": f.get("title", ""),
            "body": f.get("body", ""),
            "confidence": f.get("confidence"),
            "recommendation": f.get("recommendation", ""),
        })

    # Verdict-vs-findings consistency, the same rule the native text path
    # applies: a verdict that implies actionable findings must carry at least
    # one finding that cites a file. An empty findings list is the
    # contradiction too, not a clean review.
    if normalized in ("fix", "needs-attention") and not any(f.get("file") for f in findings):
        parse_warnings.append(
            f"verdict={verdict!r} implies findings but none cites a file"
        )
        missing.append("findings_with_file")

    schema_valid = not missing
    return {
        "verdict": data.get("verdict"),
        "findings": findings,
        "parseable": True,
        "parse_path": parse_path,
        "schema_valid": schema_valid,
        "missing_fields": missing,
        "parse_warnings": parse_warnings,
    }


def _unparseable_result(parse_warnings: List[str]) -> Dict[str, Any]:
    return {
        "verdict": None,
        "findings": [],
        "parseable": False,
        "parse_path": "unparseable",
        "schema_valid": False,
        "missing_fields": [],
        "parse_warnings": parse_warnings,
    }


# ---------------------------------------------------------------------------
# Native standard review extractor (review --json emits rendered text in
# codex.stdout — runAppServerReview does NOT enforce an outputSchema).
# ---------------------------------------------------------------------------

# Both sides of the colon stay on one line, as in the count below: a verdict
# split over two lines would be read here but not counted there.
_VERDICT_RE = re.compile(r"(?im)^verdict[ \t]*:[ \t]*(.+?)[ \t]*$")
# Any line that looks like a verdict header, decorated or not ('Verdict:',
# '**Verdict**:', '## Verdict:', '> Verdict:'). Used only to count candidate
# verdict lines; more than one is refused rather than first-wins.
_VERDICT_LINE_CANDIDATE_RE = re.compile(r"(?im)^[^\w\n]*verdict[^\w\n]*:")
_FINDING_MARKER_RE = re.compile(
    r"(?im)^[-*]\s*\[(critical|high|medium|low|P[0-3])\]\s*"
    r"(?P<rest>.*?)$"
)

# codex CLI >=~0.13x native review renders '[P1] Title — abs/path:start-end'
# (P-level marker + trailing em-dash path:range, no Verdict line). Map
# P-levels onto the canonical severity enum.
_P_LEVEL_SEVERITY = {"p0": "critical", "p1": "high", "p2": "medium", "p3": "low"}

# Trailing ' — path[:start[-end]]' layout (em-dash, en-dash, or ' -- ').
# Anchored at end-of-line; path must be path-shaped per _is_path_shaped.
_TRAILING_EMDASH_PATH_RE = re.compile(
    r"^(?P<title>.+?)\s+(?:[—–]|--)\s+"
    r"(?P<file>[\w./~-]+)"
    r"(?::(?P<line>\d+)(?:[:-](?P<line_end>\d+))?)?"
    r"[ \t.,;]*$"
)
# Path-shape rule: token is path-shaped iff it has '/' OR ends with .<2+ alphanumeric>.
# Backticked tokens skip this check (the backticks are the explicit caller signal).
_PATH_SHAPED_RE = re.compile(
    r"^(?:[\w./-]*/[\w./-]*"           # contains /
    r"|[\w./-]+\.[A-Za-z][A-Za-z0-9]+)$"  # ends with .ext (2+ alphanumeric)
)

# Leading path-or-backtick token, with optional :line(:col|-end) modifier,
# followed by space / common punctuation / EOL via lookahead.
_LEADING_PATH_RE = re.compile(
    r"^(?:`(?P<bt>[^`]+?)`"
    r"|(?P<bare>[\w./-]+))"
    r"(?::(?P<line>\d+)(?:[:-]\d+)?)?"
    r"(?=\s|[,)\]]|$)"
)

# Paren-wrapped (path:line) — only after a leading non-paren prefix (title).
# `_PAREN_AFTER_TEXT_RE` requires at least one non-`(` non-whitespace char
# before the paren so leading-paren-only rest stays unmatched (preserves
# Task 7's "parens-wrapped first-token isn't a file" behavior).
_PAREN_AFTER_TEXT_RE = re.compile(
    r"(?P<prefix>[^(\s][^(]*)"
    r"\((?P<file>[\w./-]+(?:/[\w./-]*|\.[A-Za-z][A-Za-z0-9]+))"
    r"(?::(?P<line>\d+)(?:[:-]\d+)?)?\)"
)


def _is_path_shaped(token: str) -> bool:
    """A token is path-shaped iff it has '/' OR ends with .<2+ alphanumeric>."""
    return bool(_PATH_SHAPED_RE.match(token))


def _split_file_from_body(rest: str) -> tuple[Optional[str], Optional[int], str]:
    """Extract a path-shaped file token + optional line number from the rest of a finding line.

    Strategy:
      1. Try a leading backticked token (always path-shaped per the caller's signal).
      2. Try a leading bare token; require it to be path-shaped.
      3. Try paren-wrapped (path:line) anywhere AFTER a non-paren prefix.
      4. Fall through: file=None, line=None, body=rest.

    Returns (file_or_none, line_or_none, body). Body is stripped of leading
    whitespace and common trailing punctuation after the path token.
    """
    m = _LEADING_PATH_RE.match(rest)
    if m:
        bt = m.group("bt")
        bare = m.group("bare")
        if bt is not None:
            file: Optional[str] = bt
        elif bare is not None and _is_path_shaped(bare):
            file = bare
        else:
            file = None
        if file is not None:
            line = _to_int(m.group("line")) if m.group("line") else None
            # Strip leading whitespace and trailing punctuation that bordered the token.
            body = rest[m.end():].lstrip(" \t,)]")
            return file, line, body

    paren = _PAREN_AFTER_TEXT_RE.search(rest)
    if paren:
        file = paren.group("file")
        line = _to_int(paren.group("line")) if paren.group("line") else None
        # Body = surrounding text minus the paren-wrapped reference, joined and stripped.
        body = (rest[:paren.start("prefix")] + paren.group("prefix") + rest[paren.end():]).strip()
        return file, line, body

    # codex >=~0.13x layout: 'Title — path:start-end' (path trails the title).
    emdash = _TRAILING_EMDASH_PATH_RE.match(rest)
    if emdash and _is_path_shaped(emdash.group("file")):
        line = _to_int(emdash.group("line")) if emdash.group("line") else None
        return emdash.group("file"), line, emdash.group("title").strip()

    return None, None, rest.strip()


def parse_native_review_stdout(stdout: str) -> Dict[str, Any]:
    """Extract findings from native standard review's rendered text output.

    The companion's `review --json` emits {codex.stdout: rendered_text} —
    runAppServerReview does NOT enforce an outputSchema. This extractor
    handles that text by recognizing finding markers like:
        - [high] src/auth.py:42 Missing auth check
          The endpoint /admin lacks auth.

    Returns the canonical telemetry dict with parse_path='native_text'.
    A clean review (no finding markers) returns verdict='approve' if a
    'Verdict: approve' line is present, else verdict=None with
    schema_valid=False.

    Bounded to finding-marker recognition. NO broader markdown handling —
    arbitrary prose without finding markers + Verdict line becomes
    parse_warnings + schema_valid=False, NOT silent extraction.
    """
    if not stdout or not stdout.strip():
        return _unparseable_result(["empty native-review stdout"])

    # More than one verdict line (agreeing or not) is refused: text quoted
    # from the code under review can carry a 'Verdict: pass' line, and taking
    # the first one would let planted text decide the review.
    verdict_lines = len(_VERDICT_LINE_CANDIDATE_RE.findall(stdout))
    if verdict_lines > 1:
        return {
            "verdict": None,
            "findings": [],
            "parseable": True,
            "parse_path": "native_text",
            "schema_valid": False,
            "missing_fields": ["single_verdict_line"],
            "parse_warnings": [
                f"{verdict_lines} verdict lines in native-review stdout; refusing to pick one"
            ],
        }

    verdict_match = _VERDICT_RE.search(stdout)
    # Normalize verdict to lowercase + strip surrounding quotes/punctuation so
    # the Step 2 elif's literal-set check is robust to LLM stylistic variations
    # ('Fix', 'FIX', '"fix"', 'fix.'). Round 7 adv-r7-01: case-sensitivity here
    # was a silent-MERGE_READY pathway when Codex emitted titlecase verdicts.
    if verdict_match:
        raw = verdict_match.group(1).strip()
        verdict = raw.strip("\"'.,;:").lower() or None
    else:
        verdict = None

    findings: List[Dict[str, Any]] = []
    for m in _FINDING_MARKER_RE.finditer(stdout):
        severity = m.group(1).lower()
        severity = _P_LEVEL_SEVERITY.get(severity, severity)
        rest = m.group("rest") or ""
        try:
            file, line, body = _split_file_from_body(rest)
        except _UnreadableNumberError as exc:
            return _refused_extraction(
                "readable_line_number",
                f"a finding has a line number {exc}",
                parse_path="native_text",
            )
        findings.append({
            "severity": severity,
            "file": file,
            "line_start": line,
            "line_end": None,
            "title": body[:120] if body else "",
            "body": body,
            "confidence": None,
            "recommendation": "",
        })

    parse_warnings: List[str] = []
    schema_valid = True
    missing_fields: List[str] = []

    # Step 1: resolve implied verdict BEFORE validating. Findings present without
    # an explicit 'Verdict:' line imply verdict='fix' (Codex emitted markers but
    # not the header — also covers markdown-decorated headers like '**Verdict**:'
    # that the strict regex misses). Resolving first means step 2's file-presence
    # check runs on the resolved state regardless of how verdict was determined.
    if verdict is None and findings:
        parse_warnings.append(
            "native-review stdout had findings but no Verdict: line"
        )
        verdict = "fix"  # implied by presence of finding markers

    # Step 2: validate verdict-vs-findings consistency.
    if verdict is None and not findings:
        # Total parse miss — no verdict, no findings. Fail closed.
        parse_warnings.append(
            "native-review stdout had no Verdict: line and no finding markers"
        )
        schema_valid = False
        missing_fields.append("verdict_or_findings")
    elif verdict in ("fix", "needs-attention") and not any(f.get("file") for f in findings):
        # Verdict implies actionable findings (explicit OR inferred), but parser
        # extracted none with a file. Contradictory state — pipeline must block
        # MERGE_READY. Closes Round 4 adversarial findings (leading-paren+path,
        # indented bullets, range+col) AND Round 6 inferred-verdict variant.
        parse_warnings.append(
            f"verdict={verdict!r} implies findings but parser extracted none with a file"
        )
        schema_valid = False
        missing_fields.append("findings_with_file")

    # Step 3: an approval beside a bracketed marker line that did not become a
    # finding ('- [blocker] ...', an indented '- [critical] ...') is not clean:
    # the reviewer listed something this parser did not read. Every finding
    # above comes from one such line, so a surplus of lines means one was missed.
    unread = len(_TEXT_FINDING_EVIDENCE_RE.findall(stdout)) - len(findings)
    if normalize_verdict(verdict) in APPROVING_VERDICTS and unread > 0:
        parse_warnings.append(
            f"verdict={verdict!r} beside {unread} bracketed marker line(s) not read as a finding"
        )
        schema_valid = False
        missing_fields.append("all_markers_read")

    return {
        "verdict": verdict,
        "findings": findings,
        "parseable": True,
        "parse_path": "native_text",
        "schema_valid": schema_valid,
        "missing_fields": missing_fields,
        "parse_warnings": parse_warnings,
    }


# ---------------------------------------------------------------------------
# Filtering helpers (used by orchestrator)
# ---------------------------------------------------------------------------

def _severity_level(severity: str) -> int:
    """Convert severity string to numeric level."""
    return SEVERITY_LEVELS.get(severity.lower(), 99)


def _threshold_level(threshold: str) -> int:
    """Convert threshold (severity name or P-level) to numeric level."""
    if threshold.lower() in SEVERITY_LEVELS:
        return SEVERITY_LEVELS[threshold.lower()]
    if threshold.upper() in PRIORITY_LEVELS:
        p_level = PRIORITY_LEVELS[threshold.upper()]
        # P0=critical(0), P1=high(1), P2=medium(2)
        return p_level
    return 2  # default: medium


def findings_at_or_above(findings: List[Dict[str, Any]], threshold: str) -> List[Dict[str, Any]]:
    """Filter findings to those at or above the given severity/priority threshold.

    Accepts both severity names (critical, high, medium) and P-levels (P0, P1, P2).
    """
    max_level = _threshold_level(threshold)
    return [
        f for f in findings
        if _severity_level(f.get("severity", "low")) <= max_level
    ]


def fixable_findings(findings: List[Dict[str, Any]], threshold: str = "medium") -> List[Dict[str, Any]]:
    """Filter to findings with a file reference at or above threshold."""
    above = findings_at_or_above(findings, threshold)
    return [f for f in above if f.get("file") is not None]


def unfixable_findings(findings: List[Dict[str, Any]], threshold: str = "medium") -> List[Dict[str, Any]]:
    """Filter to findings without a file reference (design-level concerns)."""
    above = findings_at_or_above(findings, threshold)
    return [f for f in above if f.get("file") is None]
