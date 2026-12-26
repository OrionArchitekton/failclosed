# failclosed

Part of [Cosmocrat OS](https://www.cosmocrat.ai/), a family of independent tools for human-directed AI work. [Choose a starting workflow](https://www.cosmocrat.ai/docs). This project keeps its own installation identifiers, releases, license and support boundaries.

![License: MIT](https://img.shields.io/github/license/OrionArchitekton/failclosed?style=flat&color=1a1a1a)
![CI](https://github.com/OrionArchitekton/failclosed/actions/workflows/ci.yml/badge.svg)
![Python](https://img.shields.io/badge/Python-1a1a1a?style=flat&logo=python&logoColor=3776AB)

Fail-closed merge admission control for agent-written code.

![failclosed gate: run the reviewer, distrust the verdict, halt on ambiguity](assets/gate-diagram.png)

## The problem

AI coding agents write and merge code faster than review can govern it. Most
LLM-review tools relay the model's own verdict: when the model says "looks
good," the change is treated as mergeable. That is advisory governance. It fails
open. When the reviewer's output is truncated, malformed, or self-contradictory
— for example, a `fix` verdict where no finding cites a file — an advisory tool
defaults to letting the merge through. The reviewer becomes a single point of
silent failure precisely when its output is least trustworthy.

## What failclosed does

failclosed runs an LLM reviewer and then refuses to trust its verdict. The
reviewer output passes through a hardened parser, and a gate **refuses to report
`MERGE_READY`** when the output is:

- unparseable (output that opens with `{` and is not valid JSON is not retried
  as text; JSON nested deeper than 100 levels, a number longer than 100
  characters, `NaN` and infinity count as unreadable),
- schema-invalid (a required field is missing; a null, blank, or non-string
  verdict counts as missing, `findings` must be a list of objects, and a
  finding severity must be `critical`, `high`, `medium`, `low`, or the
  P-level `P0` to `P3`),
- self-contradictory (a `fix` or `needs-attention` verdict with no finding
  citing a file, including one with an empty findings list), or
- ambiguous (a JSON approval with any other text around it, a JSON object that
  repeats a key, more than one verdict object, a verdict object behind other
  JSON, a verdict object next to a text verdict line or any bracketed finding
  marker, an unknown severity included, a text approval next to a bracketed
  marker line that was not read as a finding, or more than one `Verdict:` line
  in the output, such as a verdict quoted from a file under review ahead of the
  reviewer's own).

It also refuses `MERGE_READY` unless every review ends in a known approving
verdict, `pass` or `approve`. An unknown verdict such as `reject` blocks, and
so does a `fix` or `needs-attention` verdict even when all its findings sit
below `fix_threshold`. An approving verdict that carries a finding at or above
`fix_threshold` with no file blocks too: there is nothing to auto-fix, so the
report lists it under `unfixable` for a person to read. And it refuses when any required phase failed or did
not report: a reviewer that cannot start, exits non-zero, times out, or is
skipped (an empty `reviewer_command`, or a `--dry-run`, which never runs the
reviewer), a bot-thread phase that errors, and a final sweep that reports no
open-thread count. `MERGE_READY` needs positive evidence that every required
phase ran and succeeded; the adversarial pass is required unless
`adversarial_review` is off.

Enforcement precedes the merge decision. When the review cannot be deterministically
evaluated, the merge does not proceed. That is the whole point: a merge that can
proceed when governance cannot be evaluated is not governed.

It runs one path, with no advisory fallback:

1. **Wait for review bots**, then fetch and classify their threads.
2. **Run the reviewer** (standard pass, then an adversarial pass) through a
   configurable command seam, each pass in a checkout of its own at exactly the
   commit under review.
3. **Parse** the output through the multi-shape parser.
4. **Fail-closed gate**: any unparseable / schema-invalid / contradictory /
   ambiguous result becomes a `parse_error`, which blocks `MERGE_READY`, and
   so does any required phase that did not report success or any verdict
   that is not an approval.
5. **Emit fix requests** (structured; the agent applies them — failclosed does
   not edit code inline).
6. **Resolve bot threads** via the GitHub GraphQL API.
7. **Report** `MERGE_READY`, `FINDINGS_REMAIN`, or `THREADS_UNRESOLVED`.

## The reviewer seam

The reviewer is a command, not a vendor. `reviewer_command` receives the review
prompt on **stdin** and returns the reviewer output on **stdout**, exiting 0
when the review completed. A non-zero exit blocks the merge whatever the output
says. The parser accepts one JSON object as the whole output, or rendered native
text (at most one `Verdict:` line, and findings as `- [high] path:line title` at
the start of a line), so any command that honors the contract works:

```toml
reviewer_command = "/path/to/your-reviewer"
```

### The default reviewer

Without that key, failclosed runs the Codex CLI:

```sh
codex exec --output-schema <this clone>/review_schema.json -
```

[`review_schema.json`](review_schema.json) asks for one JSON object with a
verdict and a list of findings, and Codex prints only that object on stdout. Two
answers of Codex CLI 0.180.0, the second one shortened. A corrected typo in a
docstring:

```json
{"verdict":"pass","findings":[]}
```

Both review passes answered like this, and the status was `MERGE_READY`. An
average that divides by `len(values) - 1`:

```json
{"verdict":"fix","findings":[{"severity":"high","file":"calc.py","line_start":6,"title":"Average divides by one fewer element","body":"...","recommendation":"Divide by `len(values)` ..."}]}
```

The status was `FINDINGS_REMAIN`, with the finding in `fix_requests`.

The default used to be `codex exec --json -`, and it could never pass. `--json`
prints a stream of events, one JSON object per line, with the review inside one
of them:

```text
{"type":"thread.started","thread_id":"..."}
{"type":"turn.started"}
...
{"type":"item.completed","item":{"id":"item_7","type":"agent_message","text":"**Verdict: pass**\n\nNo correctness bugs, ...","phase":"final_answer"}}
{"type":"turn.completed","usage":{...}}
```

The gate refuses every such stream, because it also carries tool results, and
with them text from the code under review. **If you copied `failclosed.toml.example` before
0.3.0, delete the `reviewer_command` line from your `failclosed.toml`.** The
report names the reason: `review_not_event_stream`.

The default needs `codex` on the `PATH`, signed in, with the `--output-schema`
option. If it is missing or fails, the gate stays closed.

### Answers in JSON

A JSON approval (`pass` or `approve`) counts only when it is the whole answer.
Whitespace around it is fine, and so is one code fence that holds only that
object. The fence is three backticks, bare or directly followed by `json`; a
tilde fence, a space before `json`, or any other label is refused. With any other
text around it the approval is refused as a `parse_error`: it may be a string
quoted from the code under review, and the gate does not read the prose to find
out. A verdict object that does not approve is still read out of prose (exactly
one verdict object, the first JSON object, with no text verdict or finding
markers beside it), because it blocks anyway.

The built-in prompt asks for a verdict and findings, not for JSON; with the
default reviewer the schema does that. If another reviewer answers in JSON with a
sentence around it, add the instruction yourself with a small wrapper command:

```sh
#!/bin/sh
# Add one instruction to the review prompt, then run the real reviewer.
{
  cat
  echo
  echo 'Answer with one JSON object and nothing else, in this shape:'
  echo '{"verdict": "pass" or "fix", "findings": [{"severity": "critical, high, medium or low", "file": "path", "line_start": 1, "title": "...", "body": "..."}]}'
  echo 'Use an empty findings list when there is nothing to report.'
} | your-reviewer
```

```toml
reviewer_command = "/path/to/json-review.sh"
```

Make it executable and use an absolute path outside the repository under review,
because the command runs inside that repository. The reviewer comes last in the
pipe, so its exit code still reaches the gate. A model can ignore the
instruction; if it still puts text around its JSON approval, the approval is
refused again. Do not cut the JSON out of the prose in the wrapper: that throws
away the text this check exists for.

The product is not the reviewer. The product is the gate that distrusts it.

## Quickstart

> **PyPI package note:** The package at `pypi.org/project/failclosed/` (`nickharris808/failclosed`, ASGI middleware) is an unrelated project. Get this merge-admission gate by cloning `https://github.com/OrionArchitekton/failclosed` (`git clone`), then run it from the clone with `python run_review_pipeline.py --context ctx.json --json` as shown below. Installable packaging is not supported yet.

Requires Python 3.9+, the `gh` CLI (authenticated) and, for the default
reviewer, the Codex CLI. Reviewer overrides via `failclosed.toml` require Python 3.11+.

```bash
git clone https://github.com/OrionArchitekton/failclosed
cd failclosed

# Optional: override defaults (reviewer command, thresholds, trunk branches).
cp failclosed.toml.example failclosed.toml

# Describe the push in a small context JSON.
cat > ctx.json <<'JSON'
{ "repo_root": "/path/to/your/repo", "branch": "feature-x", "sha": "abc1234" }
JSON

python run_review_pipeline.py --context ctx.json --json
```

`repo_root` is your local clone of the repository under review, and its remote
`origin` has to be that repository on GitHub. A run takes minutes: with the default
settings the tool first waits 240 seconds for review bots (`bot_wait_seconds`), then
the reviewer runs twice (once with `adversarial_review` off).

The exit code says whether the gate is open, with and without `--json`:

| Exit code | Meaning |
|---|---|
| `0` | The status is `MERGE_READY`. No other status ends with 0. `--help` does too, without a review, so do not pass on flags that you do not know. |
| `1` | Any other status: do not merge. A usage error ends with 2, and a crash never with 0. |
| `3` | `BOTS_PENDING`: too early to tell, run it again later. |

So a merge can depend on it. The number and the commit come from the report of the
same run, and `you/your-repo` has to be the repository in `repo_root`:

```bash
field() { python -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

report=$(python run_review_pipeline.py --context ctx.json --json) &&
  number=$(field pr_number <<< "$report") &&
  sha=$(field sha <<< "$report") &&
  gh pr merge "$number" --repo you/your-repo --merge --match-head-commit "$sha"
```

When nothing was merged, `cat <<< "$report"` shows why. Do not put a pipe such as
`| tee report.json` behind the first command without `set -o pipefail`: the shell
would then look at the exit code of `tee`.

**Do not use v0.2.0 or earlier to authorize automated merges.** These versions can
return exit code 0 when the gate is closed and can incorrectly report `MERGE_READY`.
Upgrade to v0.3.0 before relying on automated merge decisions. Until then, disable
automated merging and review changes manually.

`--dry-run` runs without running the reviewer or resolving threads, so it never
reports `MERGE_READY`. `--non-blocking`
returns `BOTS_PENDING` immediately when the push is younger than the bot-wait
window instead of sleeping.

`sha` is the commit under review, in full or as an unambiguous short id. Each
pass reads that commit in a temporary worktree of its own, never in your
checkout: another branch or an open edit there plays no part. If the commit is
missing from the context, still unknown after one `git fetch` of the branch, or
cannot be checked out, or if the reviewer leaves it, the pass is an error and
the gate stays closed. The report names the full commit in `sha`.

The pull request is the open one from `branch` whose head is that commit. Without
exactly one there is no approval, and no bot thread is read or answered. A pull
request from a fork is refused. So is every pull request of a branch name that 100
or more open ones share, because the list may then be cut off.

Both passes compare the commit with the base branch as it is on GitHub when the
review starts. A change that is empty or has no common history with it is not
approved. Before `MERGE_READY` the tool looks once more: the pull request must
still be open, with the same head, the same base branch and the same merge base.

The approval holds for `base_sha`, the base commit in the report. The base branch
may move on during and after the review; what others merge there in the meantime
is not part of it. A pull request that gets another base branch needs a new run,
and so does one whose base branch was rewritten (a force push).

## Wiring it in

Write the context JSON from a `post-push` git hook or a GitHub Action after a
push to a PR branch, then invoke failclosed. The deterministic status is the
signal a merge gate consumes: `MERGE_READY` is the only status that clears the
gate, and the only one with exit code 0. Merge with the commit that the report
names, so that a later push is not merged along with it:
`gh pr merge --match-head-commit <sha>`.

## Configuration

All keys are optional and self-contained; see
[`failclosed.toml.example`](failclosed.toml.example). No file outside the repo
is required to run.

## Status codes

| Status | Meaning |
|---|---|
| `MERGE_READY` | Every required phase succeeded, each review's verdict is `pass` or `approve`, and no fixes or threads remain. |
| `FINDINGS_REMAIN` | Fixes outstanding, a review verdict that is not an approval, a review refused as `parse_error` (a JSON approval with other text around it included), or a required phase failed, was skipped, or did not report (fail-closed). |
| `THREADS_UNRESOLVED` | Bot review threads still open. |
| `BOTS_PENDING` | Push too recent for bots to have landed (non-blocking mode). |

## Known limits

The gate checks the form of a review, not whether the review is right. These are
the limits known today; there may be others.

- **Prose in a text review is not read.** A text review normally has prose
  around its verdict line, so a review that reports a problem in plain words and
  also contains one `Verdict: pass` line, for example quoted from a file under
  review, still counts as an approval.
- **Only the verdict and the findings of a JSON approval are read.** A `pass`
  that reports a problem in its summary, in an extra key such as `blockers`, or
  in a second verdict nested inside it still counts as an approval. So does one
  whose finding below `fix_threshold` describes a serious problem in words. The
  schema of the default reviewer has no place for a summary or an extra key, but
  the gate does not check an answer against that schema.
- **A verdict or finding in any other form than the documented ones is not
  seen.** Beside a `Verdict: pass` line, a numbered `1. [critical] ...`, a
  `Final verdict: fix`, a full-width colon, or a YAML list of findings does not
  stop the approval. Broken JSON that does not open the output, such as one
  behind a sentence, is read as text too.
- **A pull request from a fork is refused.** That holds for a contributor who works
  in a clone of the fork and for a maintainer who has checked out the branch of a
  contributor. A fork can have the same branch name and the same commit as the
  repository itself, and the tool cannot tell yet that the fork is meant. When
  both have an open pull request, the one of the repository itself counts.
- **A finding cannot be declined.** The tool has no way to say that a finding is
  wrong. A person decides that, and merges without the gate.
- **A base branch that is rewritten after the report is not noticed.** The tool
  reads the base branch at the start and at the end of a run, not when you merge.

Some good reviews are refused as well. A commit that your clone does not have is
fetched only from `origin`, so there is no approval if the base commit is missing
and `origin` is another repository than the one of the pull request. A line that
opens with a bracketed word, such as `- [x] tests ran` or a Markdown link, blocks a
text approval, and so does a JSON object quoted anywhere in the text or a code
block starting with `{` at the top of it.

## Three-way fix proof

`three_way_proof.py` holds a bug fix to a stricter bar than "the test passes".
A fix only counts when its regression test:

1. **fails before** the fix,
2. **passes after** the fix,
3. **fails again** when the fix is reverted,

and prints a ran-marker, the line `THREEWAY-RAN:<test-id>`, in every run, plus a
pass-marker, `THREEWAY-PASS:<test-id>`, as its last step. A test that never
failed proves nothing. A test that never ran (wrong selector, skipped, not
collected) can look exactly like a failure. A pass that survives the revert came
from run order or leftover state, not from the fix. A failure that belonged to
another test in the same run is not this test failing. Each of those is
rejected.

```python
def test_add_handles_positive_numbers():
    print("THREEWAY-RAN:add-positive")   # after imports and setup
    assert add(2, 3) == 5
    print("THREEWAY-PASS:add-positive")  # last: only reached when the test passes
```

```bash
python three_way_proof.py --fix HEAD --test-id add-positive --fail-exit-code 1 \
  -- python -m pytest -q -rA tests/test_calc.py::test_add_handles_positive_numbers
```

- `--fix REV` compares the fix with its parent. `--base REV` sets the base
  explicitly: required for merge and root commits, and how you prove a whole
  branch (`--base "$(git merge-base main HEAD)" --fix HEAD`). The base must be
  an ancestor of the fix. `--base REV --fix-diff PATCH` takes the fix as a patch
  file instead.
- Changed files split into test paths, kept at the fix version in every leg, and
  fix paths, which are what gets reverted. The defaults cover common test files
  and directories plus test data (`testdata/`, `fixtures/`, `__snapshots__/`,
  `*.golden`, `*.snap`, and similar); `--test-path GLOB` (repeatable) adds to
  them and never removes one. Calling a fix file a test can only make a proof fail. Calling a test
  file fix code is the dangerous direction (rewriting an expected output would
  then count as the fix), so check the `fix code` line of the summary: every
  path there should be production code.
- Each leg runs in its own fresh checkout of a throwaway clone with git hooks
  disabled. Your repository and working tree are not touched.
- Both markers must be whole output lines, so a runner echoing the test source
  in a traceback does not count. With pytest, use `-rA` so passing tests show
  their output (or `-s`, printing each marker after a newline).
- The pass-marker ties each outcome to the marked test: a failing leg that
  printed it, or a passing leg that did not, is not proven. Still, select only
  the marked test: if it stopped early without failing while another test in
  the command failed, that failure would count.
- `--fail-exit-code N` counts only exit `N` as a failure (1 for pytest, which
  rules out collection and usage errors). `--timeout SECONDS` bounds each leg.
- `--json` prints a machine-readable receipt; without it you get a short summary
  you can paste into a PR description. Captured output shows the throwaway
  checkout as `<scratch>` and your home directory as `~`.

| Verdict | Exit | Meaning |
|---|---|---|
| `PROVEN` | 0 | All three legs met their expectation, each with the right markers. |
| `NOT_PROVEN` | 1 | A leg missed its expectation, lacked a marker, timed out, or was killed. |
| `ERROR` | 2 | The proof could not be evaluated: invalid input (including `--help`), nothing to revert, a patch that does not apply, a tree that cannot be built exactly, or an internal error. |

For a commit or range, the `reverted` leg checks out the same code as `before`.
It runs after the passing leg, so a pass that persists through state left
outside the checkout (a warm cache, a sentinel file) is caught.

Limits a reviewer still covers: a test that fails for a reason other than the
bug (calling a function only the fix adds, say) still fails its leg; a test
helper outside the default conventions counts as fix code unless `--test-path`
names it; a flaky test, or one whose outcome depends on how many times it has run, can
pass all three legs; and a test written to game its own markers defeats the
proof, so the test itself still gets read. The receipt and summary carry the
test's own output, so treat them like a test log. For
a parametrized test, select the case that reproduces the bug or print a per-case
id (`THREEWAY-RAN:add[negative]`).

## Tests

```bash
pip install pytest
pytest -q
```

---

failclosed is a narrow, runnable demonstration of one principle: governance
evaluated deterministically, before state mutation, in a fail-closed
configuration — applied here to the merge boundary. The same enforcement model,
applied across an enterprise agent stack, is a
[Runtime Governance Readiness Scan](https://danmercede.com).
