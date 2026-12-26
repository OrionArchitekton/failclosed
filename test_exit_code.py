#!/usr/bin/env python3
"""The exit code says whether the gate is open: `run_review_pipeline.py ... && merge`.

Each test runs the command line itself, from a copy of the tool, on a small real
git repository. `gh` and `codex` are stand-ins on the PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from test_review_commit import commit, git

HERE = Path(__file__).resolve().parent
CLEAN = {"verdict": "pass", "findings": []}
FINDING = {"verdict": "fix", "findings": [{
    "severity": "high", "file": "app.txt", "line_start": 1,
    "title": "Broken", "body": "It is broken.", "recommendation": "Repair it."}]}
OPEN_THREAD = {
    "id": "T1", "isResolved": False, "isOutdated": False, "path": "app.txt", "line": 1,
    "comments": {"nodes": [{"body": "Broken.", "createdAt": "2026-01-01T00:00:00Z",
                            "author": {"login": "github-actions[bot]"}}]}}

GH = """#!{python}
import json, sys
args = sys.argv[1:]
empty = {{"pageInfo": {{"hasNextPage": False, "endCursor": None}}, "nodes": []}}
if args[:2] == ["auth", "status"]:
    pass
elif args[:2] == ["pr", "list"]:
    print(json.dumps([{{"number": 7, "baseRefName": "main", "headRefOid": {head!r},
                        "isCrossRepository": False}}]))
elif args[:2] == ["repo", "view"]:
    print(json.dumps({{"owner": {{"login": "example"}}, "name": "example"}}))
elif args[0] == "api" and args[1].endswith("/git/ref/heads/main"):
    print({base!r})
elif args[:2] == ["api", "graphql"]:
    sys.stdin.read()
    print(json.dumps({{"data": {{"repository": {{"pullRequest": {{
        "number": 7, "url": "https://example.invalid/7", "title": "example", "state": "OPEN",
        "comments": empty, "reviews": empty,
        "reviewThreads": {{**empty, "nodes": json.loads({threads!r})}}}}}}}}}}))
else:
    sys.exit(f"gh stand-in: no answer for {{args}}")
"""


class CommandLine:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.tool, self.repo = tmp_path, tmp_path / "tool", tmp_path / "repo"
        self.tool.mkdir()
        for file in [*HERE.glob("*.py"), *HERE.glob("*.yaml"), HERE / "review_schema.json"]:
            shutil.copy(file, self.tool)
        self.replace_in_tool('DEFAULT_WORKTREE_DIR = "/tmp"', f"DEFAULT_WORKTREE_DIR = {str(tmp_path)!r}")
        git(tmp_path, "init", "-q", "-b", "main", "repo")
        self.base = commit(self.repo, "base")
        git(self.repo, "checkout", "-q", "-b", "feature-x")
        self.head = commit(self.repo, "change")
        monkeypatch.setenv("PATH", str(tmp_path / "bin"), prepend=os.pathsep)
        self.stand_ins()

    def replace_in_tool(self, old: str, new: str) -> None:
        file = self.tool / "run_review_pipeline.py"
        assert file.read_text().count(old) == 1
        file.write_text(file.read_text().replace(old, new))

    def stand_ins(self, answer: dict = CLEAN, threads: tuple = ()) -> None:
        texts = {
            "gh": GH.format(python=sys.executable, head=self.head, base=self.base,
                            threads=json.dumps(list(threads))),
            "codex": f"#!{sys.executable}\nimport sys\nsys.stdin.read()\nprint({json.dumps(answer)!r})\n",
        }
        (self.tmp / "bin").mkdir(exist_ok=True)
        for name, text in texts.items():
            (self.tmp / "bin" / name).write_text(text)
            (self.tmp / "bin" / name).chmod(0o755)

    def command(self, *flags: str, **context) -> list:
        path = self.tmp / "ctx.json"
        path.write_text(json.dumps(
            {"repo_root": str(self.repo), "branch": "feature-x", "sha": self.head, **context}))
        return [sys.executable, str(self.tool / "run_review_pipeline.py"), "--context", str(path), *flags]


@pytest.fixture
def cli(tmp_path, monkeypatch):
    return CommandLine(tmp_path, monkeypatch)


def open_gate(cli) -> list:
    return cli.command("--skip-delay")


def finding(cli) -> list:
    cli.stand_ins(answer=FINDING)
    return cli.command("--skip-delay")


def open_thread(cli) -> list:
    cli.stand_ins(threads=(OPEN_THREAD,))
    return cli.command("--skip-delay")


def dry_run(cli) -> list:
    return cli.command("--skip-delay", "--dry-run")


def trunk(cli) -> list:
    return cli.command("--skip-delay", branch="main")


def no_context_file(cli) -> list:
    command = cli.command("--skip-delay")
    (cli.tmp / "ctx.json").unlink()
    return command


def too_early(cli) -> list:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return cli.command("--non-blocking", pushed_at=now)


def unforeseen_status(cli) -> list:
    cli.replace_in_tool('return "MERGE_READY"', 'return "ALMOST_READY"')
    return cli.command("--skip-delay")


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
@pytest.mark.parametrize("case, status, code", [
    (open_gate, "MERGE_READY", 0),
    (finding, "FINDINGS_REMAIN", 1),
    (open_thread, "THREADS_UNRESOLVED", 1),
    (dry_run, "FINDINGS_REMAIN", 1),
    (trunk, "skipped", 1),
    (no_context_file, "error", 1),
    (unforeseen_status, "ALMOST_READY", 1),
    (too_early, "BOTS_PENDING", 3),
])
def test_exit_code_belongs_to_the_status(cli, case, status, code, as_json):
    run = subprocess.run(
        [*case(cli), *(["--json"] if as_json else [])], capture_output=True, text=True)
    reported = json.loads(run.stdout)["status"] if as_json else run.stdout.rsplit("Status: ", 1)[1].strip()
    assert (reported, run.returncode) == (status, code), run.stderr


def test_usage_error_and_crash_are_no_approval(cli):
    usage = subprocess.run(cli.command("--no-such-flag"), capture_output=True)
    assert usage.returncode == 2
    command = cli.command("--skip-delay")
    (cli.tmp / "ctx.json").write_text("{}")
    crash = subprocess.run(command, capture_output=True, text=True)
    assert "Traceback" in crash.stderr
    assert crash.returncode == 1


@pytest.mark.parametrize("flags", [["--json"], []], ids=["json", "text"])
@pytest.mark.parametrize("output", ["closed pipe", "closed"])
def test_open_gate_whose_report_cannot_be_written_is_no_approval(cli, output, flags):
    command = [*open_gate(cli), *flags]
    if output == "closed":
        run = subprocess.run(["sh", "-c", 'exec "$@" >&-', "sh", *command], stderr=subprocess.PIPE)
    else:
        read, write = os.pipe()
        os.close(read)
        run = subprocess.run(command, stdout=write, stderr=subprocess.PIPE)
        os.close(write)
    assert run.returncode not in (0, 3), run.stderr.decode()
