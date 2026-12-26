#!/usr/bin/env python3
"""Post-push review pipeline orchestrator (fail-closed PR review gate).

Reads a small context JSON and executes the review pipeline:
  Phase 1: Bot thread resolution (with configurable delay)
  Phase 2: LLM standard review
  Phase 3: LLM adversarial review
  Phase 4: Re-review loop (driven by the calling Agent; we emit fix_requests)
  Phase 5: Final comment sweep + status report

Deterministic parts (run the reviewer command, parse output, resolve threads)
happen here. AI-dependent parts (read file, fix code) are reported as
structured fix requests for the calling Agent to execute.

The VALUE of this tool is the fail-closed gate: the reviewer output is fed
through a hardened multi-shape parser (parse_codex_output) and the pipeline
REFUSES to report MERGE_READY when the output is unparseable, schema-invalid,
or self-contradictory (e.g. verdict='fix' but no finding references a file).

Reviewer provider seam (stdin -> stdout contract)
--------------------------------------------------
The reviewer is invoked as a configurable subprocess command
(``reviewer_command``, a shell command string or argv list). The pipeline:
  - writes the review prompt to the command's STDIN, and
  - reads the reviewer's output from the command's STDOUT.
The captured stdout is handed unchanged to the parser functions in
``parse_codex_output``. Any executable that honors this stdin->stdout contract
can be plugged in; the default merely shells out to a generic ``codex exec``
that has to answer in the shape of ``review_schema.json``.

Usage:
    python run_review_pipeline.py [--context PATH] [--skip-delay] [--dry-run] [--json]

Exit code: 0 only for MERGE_READY, 3 for BOTS_PENDING, 1 for every other status.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import quote

# ---------------------------------------------------------------------------
# Resolve sibling imports
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from graphql_helpers import reply_and_resolve
from parse_codex_output import (
    APPROVING_VERDICTS,
    _unparseable_result,
    fixable_findings,
    normalize_verdict,
    parse_codex_review,
    parse_native_review_stdout,
    starts_like_json,
    unfixable_findings,
)
from resolve_bot_threads import run as resolve_bot_threads_run
from three_way_proof import scrubbed_env

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# Self-contained defaults. No file outside this repo is required to run.
# An optional `failclosed.toml` next to this script may override any of them.
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "failclosed.toml"

# Branches treated as trunk; pushes to these are skipped (not PR branches).
DEFAULT_TRUNK_BRANCHES = ["main", "master"]

# Reviewer provider seam. The command receives the review prompt on stdin and
# returns the reviewer output on stdout. Override via failclosed.toml. The
# default references a generic `codex exec`; no private plugin path is baked in.
# The schema makes the answer one JSON object, the form the gate can approve.
# No --json here: that prints a stream of events, not the review. A list, not a
# string, so that a space in the path of this clone does no harm.
DEFAULT_REVIEWER_COMMAND = [
    "codex", "exec", "--output-schema", str(SCRIPT_DIR / "review_schema.json"), "-",
]

# Seconds to wait for bot reviews to land before phase 1.
DEFAULT_BOT_WAIT_SECONDS = 240

# Severity/priority threshold: findings at or above this are auto-fixed.
# "P2" == medium in parse_codex_output's threshold vocabulary.
DEFAULT_FIX_THRESHOLD = "P2"

# Working directory for temporary review worktrees.
DEFAULT_WORKTREE_DIR = "/tmp"

DEFAULTS: Dict[str, Any] = {
    "trunk_branches": DEFAULT_TRUNK_BRANCHES,
    "reviewer_command": DEFAULT_REVIEWER_COMMAND,
    "bot_wait_seconds": DEFAULT_BOT_WAIT_SECONDS,
    "fix_threshold": DEFAULT_FIX_THRESHOLD,
    "worktree_dir": DEFAULT_WORKTREE_DIR,
    "reviewer_timeout_seconds": 600,
    "adversarial_review": True,
    "min_thread_age_minutes": 30,
    "max_fix_cycles": 1,
}


def _load_overrides(path: Path) -> dict:
    """Load optional config overrides from a TOML file.

    Returns {} if the file is missing or the stdlib lacks tomllib (py<3.11).
    Only the keys present in DEFAULTS are honored; unknown keys are ignored.
    """
    try:
        import tomllib  # py3.11+
    except ModuleNotFoundError:
        return {}
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (FileNotFoundError, OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if k in DEFAULTS}


def load_config(config_path: Optional[Path] = None) -> dict:
    """Build the runtime config: inline defaults overlaid with optional TOML.

    Self-contained: requires no file outside this repo. If `failclosed.toml`
    is absent, the inline DEFAULTS are used as-is.
    """
    cfg = dict(DEFAULTS)
    cfg.update(_load_overrides(config_path or DEFAULT_CONFIG_PATH))

    # Normalize types for the seam-critical fields.
    if isinstance(cfg["trunk_branches"], str):
        cfg["trunk_branches"] = [
            b.strip() for b in cfg["trunk_branches"].split(",") if b.strip()
        ]
    cfg["bot_wait_seconds"] = int(cfg["bot_wait_seconds"])
    cfg["reviewer_timeout_seconds"] = int(cfg["reviewer_timeout_seconds"])
    cfg["min_thread_age_minutes"] = int(cfg["min_thread_age_minutes"])
    cfg["max_fix_cycles"] = int(cfg["max_fix_cycles"])
    cfg["adversarial_review"] = bool(cfg["adversarial_review"])
    return cfg


def _reviewer_argv(reviewer_command: Any) -> list:
    """Normalize the configured reviewer_command to an argv list."""
    if isinstance(reviewer_command, (list, tuple)):
        return [str(x) for x in reviewer_command]
    return shlex.split(str(reviewer_command))


# ---------------------------------------------------------------------------
# PR resolution
# ---------------------------------------------------------------------------

# gh returns no more pull requests than this and does not say that it left some out.
PR_LIST_LIMIT = 100


def _gh(repo_root: str, *args: str) -> str:
    """Run gh in `repo_root` and return its output; RuntimeError when it fails."""
    result = subprocess.run(["gh", *args], capture_output=True, text=True, cwd=repo_root)
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()[-300:]}")
    return result.stdout.strip()


def resolve_pr(repo_root: str, branch: str, commit: str) -> dict:
    """The one open PR whose head is `commit`; RuntimeError without exactly one.

    The branch name only narrows the search: after another push the PR is about
    another commit. A PR from a fork never counts, since it can have the same
    branch name and the same commit. `baseCommit` is the base branch as it is now,
    in the repository of the PR: `baseRefOid` can be an older commit, and
    origin can be another repository.
    """
    listed = json.loads(_gh(
        repo_root, "pr", "list", "--head", branch, "--limit", str(PR_LIST_LIMIT),
        "--json", "number,baseRefName,headRefOid,isCrossRepository"))
    if len(listed) >= PR_LIST_LIMIT:
        raise RuntimeError(
            f"{PR_LIST_LIMIT} or more open pull requests from branches named {branch}: the list may be cut off")
    matching = [pr for pr in listed if pr["headRefOid"] == commit]
    prs = [pr for pr in matching if pr["isCrossRepository"] is False]
    if matching and not prs:
        raise RuntimeError(f"pull request #{matching[0]['number']} comes from a fork, which is not supported")
    if len(prs) != 1:
        raise RuntimeError(f"{len(prs) or 'no'} open pull requests with the head commit {commit}")
    base = prs[0]["baseRefName"]
    base_commit = _gh(repo_root, "api", f"repos/{{owner}}/{{repo}}/git/ref/heads/{quote(base)}",
                      "--jq", ".object.sha")
    if not re.fullmatch(r"[0-9a-f]{40,64}", base_commit):
        raise RuntimeError(f"no commit id for the base branch {base}")
    return {**prs[0], "baseCommit": base_commit}


# ---------------------------------------------------------------------------
# Phase runners
# ---------------------------------------------------------------------------

def _seconds_since_push(pushed_at: str) -> Optional[int]:
    """Parse ISO 8601 UTC timestamp and return seconds elapsed, or None."""
    if not pushed_at:
        return None
    try:
        from datetime import datetime, timezone
        ts = datetime.strptime(pushed_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return int((datetime.now(timezone.utc) - ts).total_seconds())
    except Exception:
        return None


def phase1_bot_threads(
    repo_root: str,
    branch: str,
    config: dict,
    pr_number: Optional[int] = None,
    dry_run: bool = False,
) -> dict:
    """Phase 1: Resolve bot-authored review threads."""
    print("[phase1] Fetching bot threads...", file=sys.stderr)
    try:
        result = resolve_bot_threads_run(
            repo_path=repo_root,
            pr_number=pr_number,
        )
    except Exception as e:
        return {"status": "error", "error": str(e), "threads": []}

    threads = result.get("threads", [])
    code_fix_threads = [t for t in threads if t["classification"] == "code_fix"]
    info_threads = [t for t in threads if t["classification"] == "informational"]

    return {
        "status": "ok",
        "pr": result.get("pr", {}),
        "summary": result.get("summary", {}),
        "code_fix_threads": code_fix_threads,
        "informational_threads": info_threads,
    }


def _git_env() -> dict:
    """The environment for git calls of this tool and of the reviewer.

    Without the variables a calling git hook leaves behind, which would point
    to another repository, and without replacement refs, which would show other
    files under the id of the commit.
    """
    return {**scrubbed_env(), "GIT_NO_REPLACE_OBJECTS": "1"}


def _git(repo: str, *args: str) -> str:
    """Run git in `repo` and return its output; RuntimeError when it fails.

    Without hooks, which could edit the checkout.
    """
    result = subprocess.run(
        ["git", "-C", repo, "-c", "core.hooksPath=/dev/null", *args],
        capture_output=True, text=True, env=_git_env(),
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()[-300:]}")
    return result.stdout.strip()


def _fetch(repo_root: str, what: str) -> None:
    """Get `what` from origin. Adds objects only: no ref, tag or FETCH_HEAD changes."""
    _git(repo_root, "fetch", "--quiet", "--no-tags", "--refmap=", "--no-write-fetch-head",
         "origin", what)


def _resolve_commit(repo_root: str, sha: Any, branch: str) -> str:
    """The full id of the commit that the context names; RuntimeError without one.

    Only a hex id counts: a branch, a tag or HEAD can move during the review.
    """
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{4,64}", sha):
        raise RuntimeError("the context names no commit id in 'sha'")
    for fetch in (False, True):
        with suppress(RuntimeError):
            if fetch:
                _fetch(repo_root, f"refs/heads/{branch}")
            # Looks for objects only: a branch or tag can be named like a short id.
            found = _git(repo_root, "rev-parse", f"--disambiguate={sha}").split()
            commits = [x for x in found if _git(repo_root, "cat-file", "-t", x) == "commit"]
            if len(commits) == 1:
                return commits[0]
    raise RuntimeError(f"commit {sha} is unknown or ambiguous, also after a fetch of {branch}")


def _check_comparison(repo_root: str, base_commit: str, commit: str) -> List[str]:
    """The merge bases, on which the reviewed change depends.

    RuntimeError unless `commit` adds a change to its base that git can show.
    """
    try:
        _git(repo_root, "cat-file", "-e", f"{base_commit}^{{commit}}")
    except RuntimeError:
        _fetch(repo_root, base_commit)
    if not _git(repo_root, "diff", "--name-only", f"{base_commit}...{commit}"):
        raise RuntimeError(f"nothing to review: {commit} adds no change to its base {base_commit}")
    return sorted(_git(repo_root, "merge-base", "--all", base_commit, commit).split())


@contextmanager
def _review_checkout(repo_root: str, commit: str, worktree_dir: str) -> Iterator[str]:
    """A new worktree for one review pass, detached at `commit`, removed afterwards.

    Never the checkout of the user: its branch and files can differ from the
    commit. RuntimeError when HEAD is not the commit, before or after the pass.
    """
    parent = Path(worktree_dir).resolve()
    parent.mkdir(parents=True, exist_ok=True)
    path = tempfile.mkdtemp(prefix="review-worktree-", dir=parent)

    def check(when: str) -> None:
        head = _git(path, "rev-parse", "--verify", "HEAD")
        if head != commit:
            raise RuntimeError(f"the checkout was at {head} {when} the pass, not at {commit}")

    try:
        _git(repo_root, "worktree", "add", "--detach", path, commit)
        check("before")
        yield path
        check("after")
    finally:
        with suppress(Exception):
            _git(repo_root, "worktree", "remove", "--force", path)
        shutil.rmtree(path, ignore_errors=True)


def _build_review_prompt(
    review_type: str, branch: str, commit: str, base: str, base_commit: str
) -> str:
    """Build the review prompt fed to the reviewer command on stdin.

    review_type is "review" (standard) or "adversarial-review". The reviewer
    is expected to emit findings that parse_codex_output can consume.
    """
    scope = f"commit {commit} of branch {branch}"
    where = (
        f" The checkout is detached at that commit on purpose. The change is everything "
        f"that commit adds to its base, branch {base} at commit {base_commit}: "
        f"`git diff {base_commit}...{commit}`. If you cannot see the change, the verdict is 'fix'."
    )
    if review_type == "adversarial-review":
        return (
            f"Adversarially review {scope}. Actively try to break the change: "
            f"hunt for correctness bugs, edge cases, regressions, security and "
            f"data-integrity hazards. Report findings with file, line, severity, "
            f"and a recommendation. Emit a verdict of 'pass' or 'fix'."
        ) + where
    return (
        f"Review {scope} for correctness bugs, regressions, and quality issues. "
        f"Report findings with file, line, severity, and a recommendation. "
        f"Emit a verdict of 'pass' or 'fix'."
    ) + where


def phase2_review(
    repo_root: str,
    config: dict,
    commit: str,
    base: str,
    base_commit: str,
    branch: str = "",
    review_type: str = "review",
    dry_run: bool = False,
) -> dict:
    """Phase 2/3: Run the standard or adversarial reviewer through the seam.

    Invokes the configured `reviewer_command` in a new checkout of `commit` (a
    full id), feeding the review prompt on stdin and capturing stdout, then runs
    the captured stdout through the fail-closed parser. The fail-closed gate
    (load-bearing) refuses to treat parseable-but-schema-invalid or unparseable
    output as a clean review.
    """
    if review_type == "adversarial-review" and not config["adversarial_review"]:
        return {"status": "skipped", "reason": "adversarial_review is disabled"}

    argv = _reviewer_argv(config["reviewer_command"])
    if not argv:
        return {"status": "skipped", "reason": "reviewer_command is empty"}

    prompt = _build_review_prompt(review_type, branch, commit, base, base_commit)

    if dry_run:
        return {"status": "dry_run", "command": argv}

    try:
        with _review_checkout(repo_root, commit, config["worktree_dir"]) as cwd:
            print(f"[phase2] Running reviewer: {' '.join(argv)} (cwd: {cwd})", file=sys.stderr)
            result = subprocess.run(
                argv,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=config["reviewer_timeout_seconds"],
                cwd=cwd,
                env=_git_env(),
            )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "timeout_seconds": config["reviewer_timeout_seconds"]}
    except Exception as e:
        return {"status": "error", "error": str(e)}

    output = result.stdout
    raw_output_hash = hashlib.sha256(
        output.encode("utf-8", errors="replace")
    ).hexdigest()[:16]

    # A reviewer that exits non-zero did not complete its review; whatever it
    # printed is not a verdict to trust, even a clean-looking one.
    if result.returncode != 0:
        return {
            "status": "error",
            "error": f"reviewer exited with code {result.returncode}",
            "returncode": result.returncode,
            "raw_output": output[:2000],
            "stderr": result.stderr[:1000] if result.stderr else "",
            "raw_output_hash": raw_output_hash,
        }

    # The reviewer output may be structured JSON or rendered text. Try the
    # structured parser first; if it produces nothing parseable, fall back to
    # the native (rendered-text) parser, unless the output is JSON that does
    # not parse. Either way the fail-closed gate below decides whether the
    # result is clean.
    parsed = parse_codex_review(output)
    if not parsed["parseable"] and not starts_like_json(output):
        native = parse_native_review_stdout(output)
        if native["parseable"]:
            parsed = native
        else:
            # Keep the structured-parse warnings; ensure a clean unparseable shape.
            parsed = _unparseable_result(parsed.get("parse_warnings", []))

    # Fail-closed gate (load-bearing): any parseable-but-schema-invalid
    # result is NOT a clean review. Without this gate, the orchestrator
    # could falsely emit MERGE_READY when the underlying reviewer output
    # was unparseable OR when the parser flagged a contradictory state
    # (e.g., verdict='fix' AND no finding has a file). Runs BEFORE the
    # parseable check so that ok-shape-but-invalid results fail closed
    # regardless of whether the findings list is empty.
    if parsed["parseable"] and not parsed["schema_valid"]:
        return {
            "status": "parse_error",
            "raw_output": output[:2000],
            "stderr": result.stderr[:1000] if result.stderr else "",
            "parsed_review": parsed,
            "raw_output_hash": raw_output_hash,
        }

    if not parsed["parseable"]:
        return {
            "status": "parse_error",
            "raw_output": output[:2000],
            "stderr": result.stderr[:1000] if result.stderr else "",
            "parsed_review": parsed,
            "raw_output_hash": raw_output_hash,
        }

    threshold = config["fix_threshold"]
    fixable = fixable_findings(parsed["findings"], threshold)
    unfixable = unfixable_findings(parsed["findings"], threshold)

    return {
        "status": "ok",
        "verdict": parsed["verdict"],
        "total_findings": len(parsed["findings"]),
        "fixable_findings": fixable,
        "unfixable_findings": unfixable,
        "raw_output": output[:3000],
        "parsed_review": parsed,
        "raw_output_hash": raw_output_hash,
    }


def phase5_final_sweep(
    repo_root: str,
    branch: str,
    commit: str,
    pr: dict,
    dry_run: bool = False,
) -> dict:
    """Phase 5: Final bot thread sweep after all fixes, then a last look at the PR.

    An error unless `commit` is still the head of the same open PR into the same
    base branch, with the same merge base. The base branch itself may have moved on.
    """
    print("[phase5] Running final bot thread sweep...", file=sys.stderr)
    try:
        result = resolve_bot_threads_run(
            repo_path=repo_root,
            pr_number=pr["number"],
        )
        now = resolve_pr(repo_root, branch, commit)
        if (now["number"], now["baseRefName"]) != (pr["number"], pr["baseRefName"]):
            raise RuntimeError(
                f"the pull request changed during the review: now #{now['number']} into {now['baseRefName']}")
        if _check_comparison(repo_root, now["baseCommit"], commit) != pr.get("mergeBases"):
            raise RuntimeError(
                f"the base branch {pr['baseRefName']} changed during the review: the commit now has another merge base")
    except Exception as e:
        return {"status": "error", "error": str(e)}

    threads = result.get("threads", [])
    return {
        "status": "ok",
        "remaining_threads": len(threads),
        "threads": threads,
        "summary": result.get("summary", {}),
    }


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def determine_status(
    phase1: dict,
    findings_remain: bool,
    phase5: dict,
    review_phase_failed: bool = False,
) -> str:
    """Determine final pipeline status.

    review_phase_failed: True when any required review phase has a status
    other than "ok" (parse_error, timeout, error, skipped, dry_run). The
    phase-level fail-closed gate would
    otherwise be inert — a parse-failed phase produces zero fix_requests,
    so findings_remain stays False, and the pipeline would falsely
    report MERGE_READY.

    The bot-thread phases need positive evidence too: phase 1 and phase 5
    must each report status "ok", and phase 5 must carry an integer
    remaining_threads count. An errored phase has no count, and reading the
    missing count as zero would clear the gate with threads unchecked.
    """
    if review_phase_failed:
        return "FINDINGS_REMAIN"
    remaining = phase5.get("remaining_threads")
    threads_checked = (
        phase1.get("status") == "ok"
        and phase5.get("status") == "ok"
        and isinstance(remaining, int)
        and not isinstance(remaining, bool)
        and remaining >= 0
    )
    if not threads_checked:
        return "FINDINGS_REMAIN"
    if findings_remain:
        return "FINDINGS_REMAIN"
    if remaining > 0:
        return "THREADS_UNRESOLVED"
    return "MERGE_READY"


def run_pipeline(
    context_path: str,
    skip_delay: bool = False,
    dry_run: bool = False,
    non_blocking: bool = False,
) -> dict:
    """Execute the full pipeline. Returns a structured result.

    When non_blocking=True and bots have not had time to land
    (now - pushed_at < bot_wait_seconds), returns immediately with
    {"status": "BOTS_PENDING", "retry_after_seconds": <remaining>}
    instead of sleeping. Caller should reschedule and re-invoke.
    """

    config = load_config()

    # Load context
    try:
        with open(context_path) as f:
            ctx = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        return {"status": "error", "error": f"Cannot read context: {e}"}

    repo_root = ctx["repo_root"]
    branch = ctx["branch"]
    sha = ctx.get("sha")
    pushed_at = ctx.get("pushed_at", "")

    bot_wait = config["bot_wait_seconds"]

    # Skip if pushing to a default/trunk branch
    if branch in config["trunk_branches"]:
        return {"status": "skipped", "reason": f"Branch is {branch}, not a PR branch"}

    # Non-blocking early-return: if bots haven't had time to land, tell caller to retry.
    if non_blocking and not skip_delay:
        elapsed = _seconds_since_push(pushed_at)
        if elapsed is not None and elapsed < bot_wait:
            remaining = bot_wait - elapsed
            return {
                "status": "BOTS_PENDING",
                "retry_after_seconds": remaining,
                "elapsed_since_push": elapsed,
                "branch": branch,
                "sha": sha,
                "context_path": context_path,
            }
        # Enough time has elapsed (or no pushed_at) — proceed without sleeping.
        skip_delay = True

    if not skip_delay:
        # Wait for bot reviews to land, and for GitHub to show the push in the PR.
        print(f"[pipeline] Waiting {bot_wait}s for bot reviews to land...", file=sys.stderr)
        time.sleep(bot_wait)

    # The one commit that both passes read, and the one PR whose head it is: its
    # base and its threads count. Without both there is no review, and each phase
    # is an error.
    pr: dict = {}
    commit = no_review = None
    try:
        commit = _resolve_commit(repo_root, sha, branch)
        pr = resolve_pr(repo_root, branch, commit)
        pr["mergeBases"] = _check_comparison(repo_root, pr["baseCommit"], commit)
    except Exception as e:
        no_review = {"status": "error", "error": str(e)}
        print(f"[pipeline] No review of branch {branch}: {e}", file=sys.stderr)

    report: Dict[str, Any] = {
        "repo_root": repo_root,
        "branch": branch,
        "sha": commit or sha,
        "base": pr.get("baseRefName"),
        "base_sha": pr.get("baseCommit"),
        "pr_number": pr.get("number"),
        "phases": {},
    }

    # --- Phase 1: Bot thread resolution ---
    p1 = no_review if not pr else phase1_bot_threads(
        repo_root=repo_root,
        branch=branch,
        config=config,
        pr_number=pr["number"],
        dry_run=dry_run,
    )
    report["phases"]["1_bot_threads"] = p1

    # Collect fix requests for the Agent
    fix_requests: List[dict] = []

    # Phase 1 code_fix threads → Agent needs to fix these
    for thread in p1.get("code_fix_threads", []):
        fix_requests.append({
            "source": "bot_thread",
            "thread_id": thread["id"],
            "file": thread.get("path"),
            "line": thread.get("line"),
            "body": thread.get("body", ""),
            "author": thread.get("author"),
        })

    # Phase 1 informational threads → auto-resolve
    for thread in p1.get("informational_threads", []):
        if not dry_run and thread.get("id"):
            try:
                reply_and_resolve(
                    thread["id"],
                    "Acknowledged (auto-resolved by review pipeline).",
                )
                print(f"[phase1] Resolved informational thread {thread['id']}", file=sys.stderr)
            except Exception as e:
                print(f"[phase1] Failed to resolve {thread['id']}: {e}", file=sys.stderr)

    # --- Phase 2: Standard review ---
    p2 = no_review or phase2_review(
        repo_root=repo_root,
        config=config,
        commit=commit,
        base=pr["baseRefName"],
        base_commit=pr["baseCommit"],
        branch=branch,
        review_type="review",
        dry_run=dry_run,
    )
    report["phases"]["2_standard"] = {
        k: v for k, v in p2.items() if k != "raw_output"
    }

    for finding in p2.get("fixable_findings", []):
        fix_requests.append({
            "source": "review_standard",
            "severity": finding.get("priority") or finding.get("severity"),
            "file": finding.get("file"),
            "line": finding.get("line") or finding.get("line_start"),
            "description": finding.get("description") or finding.get("body", ""),
            "recommendation": finding.get("recommendation", ""),
        })

    # --- Phase 3: Adversarial review ---
    p3 = no_review or phase2_review(
        repo_root=repo_root,
        config=config,
        commit=commit,
        base=pr["baseRefName"],
        base_commit=pr["baseCommit"],
        branch=branch,
        review_type="adversarial-review",
        dry_run=dry_run,
    )
    report["phases"]["3_adversarial"] = {
        k: v for k, v in p3.items() if k != "raw_output"
    }

    for finding in p3.get("fixable_findings", []):
        fix_requests.append({
            "source": "review_adversarial",
            "severity": finding.get("priority") or finding.get("severity"),
            "file": finding.get("file"),
            "line": finding.get("line") or finding.get("line_start"),
            "description": finding.get("description") or finding.get("body", ""),
            "recommendation": finding.get("recommendation", ""),
        })

    # --- Phase 4 is handled by the Agent (fix + re-review loop) ---
    # We report what needs fixing; the Agent does the fixing and calls us again.
    findings_remain = len(fix_requests) > 0 and any(
        fr["source"].startswith("review_") for fr in fix_requests
    )
    report["phases"]["4_rereviews_needed"] = findings_remain

    # --- Phase 5: Final sweep ---
    p5 = no_review if not pr else phase5_final_sweep(
        repo_root=repo_root,
        branch=branch,
        commit=commit,
        pr=pr,
        dry_run=dry_run,
    )
    report["phases"]["5_final_sweep"] = p5

    # --- Determine status ---
    # Positive evidence only: every required review phase must report "ok".
    # Any other status (parse_error, timeout, error, skipped, dry_run) means
    # no trustworthy review ran. The adversarial phase is required unless the
    # config disables it.
    required_reviews = [p2] + ([p3] if config["adversarial_review"] else [])
    review_phase_failed = any(p.get("status") != "ok" for p in required_reviews)
    # Only a known approving verdict can clear the gate. An unknown verdict
    # ("reject"), or a fix verdict whose findings all sit below fix_threshold,
    # yields no fix request, but it is not an approval either.
    review_approved = all(
        normalize_verdict(p.get("verdict")) in APPROVING_VERDICTS
        for p in required_reviews
    )
    # A finding at or above fix_threshold that cites no file yields no fix
    # request, but it is still a finding: an approving verdict over it is not
    # a clean review. It blocks, and the report lists it under "unfixable".
    unfixable_remain = any(p.get("unfixable_findings") for p in required_reviews)
    status = determine_status(
        p1,
        findings_remain or unfixable_remain or not review_approved,
        p5,
        review_phase_failed,
    )
    report["status"] = status
    report["fix_requests"] = fix_requests
    report["unfixable"] = (
        p2.get("unfixable_findings", []) + p3.get("unfixable_findings", [])
    )

    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def exit_code(result: dict) -> int:
    """0 only when the gate is open, 3 when a later run can tell, 1 for any other status."""
    return {"MERGE_READY": 0, "BOTS_PENDING": 3}.get(result.get("status"), 1)


def main() -> int:
    parser = argparse.ArgumentParser(description="Post-push review pipeline orchestrator.")
    parser.add_argument("--context", required=True, help="Path to context JSON")
    parser.add_argument("--skip-delay", action="store_true", help="Skip the bot-wait delay")
    parser.add_argument("--dry-run", action="store_true", help="Don't execute commands or resolve threads")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    parser.add_argument(
        "--non-blocking",
        action="store_true",
        help="Return BOTS_PENDING immediately if push is younger than the bot-wait window, instead of sleeping",
    )
    args = parser.parse_args()

    result = run_pipeline(
        context_path=args.context,
        skip_delay=args.skip_delay,
        dry_run=args.dry_run,
        non_blocking=args.non_blocking,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _print_human(result)
    # Fails when nobody can read the report. Without it the exit code could still be 0.
    sys.stdout.flush()
    return exit_code(result)


def _refusal_reason(phase: dict) -> str:
    """Why a review phase was refused, for the human report ("" when it was not)."""
    if phase.get("status") == "error":
        return f", refused because {str(phase.get('error'))[:300]}"
    if phase.get("status") != "parse_error":
        return ""
    parsed = phase["parsed_review"]
    reason = (parsed["parse_warnings"] or ["fields are missing or malformed"])[0]
    fields = f" ({', '.join(parsed['missing_fields'][:5])})" if parsed["missing_fields"] else ""
    return f", refused because {reason[:300]}{fields}"


def _print_human(result: dict) -> None:
    status = result.get("status", "unknown")
    branch = result.get("branch", "?")
    sha = result.get("sha", "?")

    print(f"Pipeline result for {branch} ({sha}): {status}")
    if result.get("base_sha"):
        print(f"Base: {result['base']} ({result['base_sha']})")
    print()

    phases = result.get("phases", {})

    # Phase 1
    p1 = phases.get("1_bot_threads", {})
    code_fix = len(p1.get("code_fix_threads", []))
    info = len(p1.get("informational_threads", []))
    print(f"  Phase 1 (bot threads): {code_fix} code_fix, {info} informational")

    # Phases 2-3
    for key, label in [("2_standard", "Standard review"), ("3_adversarial", "Adversarial review")]:
        p = phases.get(key, {})
        pstatus = p.get("status", "?")
        if pstatus == "ok":
            print(f"  {label}: verdict={p.get('verdict')}, findings={p.get('total_findings', 0)}, fixable={len(p.get('fixable_findings', []))}")
        else:
            print(f"  {label}: {pstatus}{_refusal_reason(p)}")

    p5 = phases.get("5_final_sweep", {})
    if p5.get("status") == "error":
        print(f"  Final sweep: error{_refusal_reason(p5)}")

    # Fix requests
    fixes = result.get("fix_requests", [])
    if fixes:
        print(f"\n  Fix requests ({len(fixes)}):")
        for fr in fixes:
            loc = f"{fr.get('file', '?')}:{fr.get('line', '?')}" if fr.get("file") else "(no file)"
            print(f"    [{fr['source']}] {loc}")
            desc = (fr.get("description") or fr.get("body", ""))[:100]
            if desc:
                print(f"      {desc}")

    # Unfixable
    unfixable = result.get("unfixable", [])
    if unfixable:
        print(f"\n  Unfixable findings ({len(unfixable)}):")
        for uf in unfixable:
            print(f"    [{uf.get('priority', '?')}] {(uf.get('description', ''))[:100]}")

    print(f"\n  Status: {status}")


if __name__ == "__main__":
    sys.exit(main())
