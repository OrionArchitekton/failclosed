#!/usr/bin/env python3
"""The review must read exactly the commit that the context names.

Each test runs the pipeline on a real small git repository with a real origin.
GitHub is stubbed. The reviewer is a real subprocess that approves everything
and logs which commit and which files it saw, so an approval of the wrong
commit shows up in the log.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import run_review_pipeline as rrp

# Logs what the pass saw, then does the extra step a test asks for, then approves.
REVIEWER = """
import json, os, subprocess, sys
log, extra = sys.argv[1], sys.argv[2]
entry = {
    "head": subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
    "file": open("app.txt").read(),
    "shown": subprocess.run(["git", "show", "HEAD:app.txt"], capture_output=True, text=True).stdout,
    "cwd": os.getcwd(),
    "prompt": sys.stdin.read(),
}
with open(log, "a") as f:
    f.write(json.dumps(entry) + "\\n")
if extra:
    subprocess.run(extra, shell=True, check=True, capture_output=True)
print('{"verdict": "pass", "findings": []}')
"""


def git(repo, *args: str, stdin: bytes | None = None) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Dev", "-c", "user.email=dev@example.com",
         "-c", "core.hooksPath=/dev/null", *args],
        input=stdin, capture_output=True, check=True)
    return out.stdout.decode().strip()


def commit(repo, text: str) -> str:
    (Path(repo) / "app.txt").write_text(text)
    git(repo, "add", "app.txt")
    git(repo, "commit", "-q", "-m", text)
    return git(repo, "rev-parse", "HEAD")


class Setup:
    """origin, the user's clone, and a second clone that pushes a newer commit."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.monkeypatch = tmp_path, monkeypatch
        self.repo, self.other = tmp_path / "repo", tmp_path / "other"
        self.worktrees, self.log = tmp_path / "worktrees", tmp_path / "log.jsonl"
        self.gh_answer = tmp_path / "pull_requests.json"
        self.github = tmp_path / "origin.git"  # the repository that gh answers about
        # The same commit ids in every run, so that no two share a short id by chance.
        monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")
        monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00Z")
        git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
        git(tmp_path, "init", "-q", "-b", "main", "repo")
        git(self.repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
        self.root = commit(self.repo, "root")
        self.trunk = commit(self.repo, "trunk")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", "-b", "feature-x")
        self.old = commit(self.repo, "old")
        git(self.repo, "push", "-q", "origin", "feature-x")
        git(tmp_path, "clone", "-q", "-b", "feature-x", str(tmp_path / "origin.git"), "other")
        self.fake_gh([self.pr()])

    def pr(self, **fields) -> dict:
        """An open pull request of a branch named feature-x, as gh describes it.

        `baseRefOid` is what GitHub noted down some time ago, not the base branch as it is.
        """
        return {"number": 7, "baseRefName": "main", "baseRefOid": self.trunk,
                "headRefOid": self.old, "isCrossRepository": False, **fields}

    def fake_gh(self, pull_requests: list, exit_code: int = 0) -> None:
        """A `gh` on the PATH.

        `gh pr list` answers from a file, only the fields asked for, up to --limit.
        `gh api` reads a branch of the repository `self.github` as it is at that moment.
        """
        self.gh_answer.write_text(json.dumps(pull_requests))
        gh = self.tmp / "bin" / "gh"
        gh.parent.mkdir(exist_ok=True)
        gh.write_text(
            f"#!{sys.executable}\nimport json, subprocess, sys, urllib.parse\n"
            "option = lambda name: sys.argv[sys.argv.index(name) + 1]\n"
            "if sys.argv[1] == 'api':\n"
            "    assert option('--jq') == '.object.sha'\n"
            "    repository, ref = sys.argv[2].split('/git/ref/')\n"
            "    assert repository == 'repos/{owner}/{repo}'\n"
            f"    found = subprocess.run(['git', '--git-dir', {str(self.github)!r}, 'rev-parse', '--verify',\n"
            "        'refs/' + urllib.parse.unquote(ref)], capture_output=True, text=True)\n"
            "    sys.exit('gh: Not Found (HTTP 404)' if found.returncode else print(found.stdout.strip()))\n"
            f"prs = json.load(open({str(self.gh_answer)!r}))[:int(option('--limit'))]\n"
            "print(json.dumps([{k: pr[k] for k in option('--json').split(',')} for pr in prs]))\n"
            f"sys.exit({exit_code})\n")
        gh.chmod(0o755)
        self.monkeypatch.setenv("PATH", str(gh.parent), prepend=os.pathsep)

    def changing_to(self, pull_requests: list) -> str:
        """A command after which gh gives this answer instead."""
        later = self.tmp / "later.json"
        later.write_text(json.dumps(pull_requests))
        return f"cp '{later}' '{self.gh_answer}'"

    def setting_main(self, commit_id: str | None) -> str:
        """A command after which main on GitHub is at this commit, or gone."""
        change = f"refs/heads/main {commit_id}" if commit_id else "-d refs/heads/main"
        return f"git --git-dir '{self.github}' update-ref {change}"

    def set_main(self, commit_id: str | None) -> None:
        subprocess.run(self.setting_main(commit_id), shell=True, check=True)

    def push_unrelated(self) -> str:
        """A commit on origin that shares no history with the others."""
        tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        unrelated = git(self.repo, "commit-tree", "-m", "no common history", tree)
        git(self.repo, "push", "-q", "origin", f"{unrelated}:refs/heads/unrelated")
        return unrelated

    def refs(self) -> str:
        assert not (self.repo / ".git" / "FETCH_HEAD").exists()
        return git(self.repo, "for-each-ref")

    def push_newer(self) -> str:
        """A commit on origin that the user's clone does not have yet."""
        newer = commit(self.other, "newer")
        git(self.other, "push", "-q", "origin", "feature-x")
        return newer

    def push_newer_base(self) -> str:
        """The same for main."""
        git(self.other, "checkout", "-q", "main")
        newer = commit(self.other, "hotfix")
        git(self.other, "push", "-q", "origin", "main")
        return newer

    def run(self, extra: str = "", dry_run: bool = False, skip_delay: bool = True, **ctx) -> dict:
        config = dict(rrp.DEFAULTS)
        config.update(
            reviewer_command=[sys.executable, "-c", REVIEWER, str(self.log), extra],
            bot_wait_seconds=0, worktree_dir=str(self.worktrees))
        self.monkeypatch.setattr(rrp, "load_config", lambda config_path=None: config)
        self.threads_read_of: list = []

        def threads(repo_path, pr_number):
            self.threads_read_of.append(pr_number)
            return {"pr": {}, "threads": [], "summary": {}}

        self.monkeypatch.setattr(rrp, "resolve_bot_threads_run", threads)
        path = self.tmp / "ctx.json"
        path.write_text(json.dumps({"repo_root": str(self.repo), "branch": "feature-x", **ctx}))
        return rrp.run_pipeline(str(path), skip_delay=skip_delay, dry_run=dry_run)

    def passes(self) -> list:
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def leftovers(self) -> list:
        return sorted(self.worktrees.iterdir()) if self.worktrees.exists() else []


@pytest.fixture
def setup(tmp_path, monkeypatch):
    return Setup(tmp_path, monkeypatch)


def assert_refused(report: dict, reason: str) -> None:
    assert report["status"] == "FINDINGS_REMAIN"
    for phase in ("2_standard", "3_adversarial"):
        assert report["phases"][phase]["status"] == "error"
        assert reason in report["phases"][phase]["error"]


def test_both_passes_read_the_named_commit_in_a_checkout_of_their_own(setup):
    report = setup.run(sha=setup.old)
    assert report["status"] == "MERGE_READY"
    assert report["sha"] == setup.old
    passes = setup.passes()
    assert [(p["head"], p["file"]) for p in passes] == [(setup.old, "old")] * 2
    assert len({p["cwd"] for p in passes} | {str(setup.repo)}) == 3
    for p in passes:
        assert setup.old in p["prompt"]
        assert "main" in p["prompt"]
    assert setup.leftovers() == []
    assert git(setup.repo, "worktree", "list").count("\n") == 0


def test_stale_local_branch_is_not_what_gets_approved(setup):
    newer = setup.push_newer()
    setup.fake_gh([setup.pr(headRefOid=newer)])
    report = setup.run(sha=newer)
    assert [(p["head"], p["file"]) for p in setup.passes()] == [(newer, "newer")] * 2
    assert (report["status"], report["sha"]) == ("MERGE_READY", newer)
    assert git(setup.repo, "rev-parse", "feature-x") == setup.old


def test_local_branch_that_moves_between_the_passes_does_not_move_the_review(setup):
    git(setup.repo, "checkout", "-q", "main")
    report = setup.run(sha=setup.old, extra=f"git -C '{setup.repo}' branch -f feature-x main")
    assert git(setup.repo, "rev-parse", "feature-x") == setup.trunk
    assert [p["head"] for p in setup.passes()] == [setup.old] * 2
    assert (report["status"], report["sha"]) == ("MERGE_READY", setup.old)


def test_dirty_checkout_of_the_user_is_neither_read_nor_touched(setup):
    (setup.repo / "app.txt").write_text("half-done edit")
    (setup.repo / "new.txt").write_text("not added")
    before = git(setup.repo, "status", "--porcelain")
    report = setup.run(sha=setup.old)
    assert [p["file"] for p in setup.passes()] == ["old"] * 2
    assert report["status"] == "MERGE_READY"
    assert (setup.repo / "app.txt").read_text() == "half-done edit"
    assert git(setup.repo, "status", "--porcelain") == before
    assert git(setup.repo, "rev-parse", "--abbrev-ref", "HEAD") == "feature-x"


def test_worktree_of_the_user_is_neither_used_nor_removed(setup):
    git(setup.repo, "checkout", "-q", "main")
    mine = setup.worktrees / "review-worktree-feature-x"
    git(setup.repo, "worktree", "add", "-q", str(mine), "feature-x")
    (mine / "app.txt").write_text("half-done edit")
    report = setup.run(sha=setup.old)
    assert [p["file"] for p in setup.passes()] == ["old"] * 2
    assert report["status"] == "MERGE_READY"
    assert setup.leftovers() == [mine]
    assert (mine / "app.txt").read_text() == "half-done edit"


def test_unknown_commit_is_an_error(setup):
    report = setup.run(sha="0123456789" * 4)
    assert_refused(report, "0123456789")
    assert setup.passes() == []


@pytest.mark.parametrize("ctx", [
    {}, {"sha": None}, {"sha": ""}, {"sha": 1234567}, {"sha": "HEAD"}, {"sha": "feature-x"},
    {"sha": "main"}, {"sha": "HEAD~1"}, {"sha": "--all"},
], ids=str)
def test_context_without_a_commit_id_is_an_error(setup, ctx):
    assert_refused(setup.run(**ctx), "names no commit id")
    assert setup.passes() == []


def test_short_id_is_allowed_and_reported_in_full(setup):
    report = setup.run(sha=setup.old[:8].upper())
    assert (report["status"], report["sha"]) == ("MERGE_READY", setup.old)


@pytest.mark.parametrize("branch_with_that_name", [False, True])
def test_ambiguous_short_id_is_an_error(setup, branch_with_that_name):
    tree = git(setup.repo, "rev-parse", "HEAD^{tree}")
    seen: dict = {}
    for n in range(100_000):
        body = f"tree {tree}\nauthor D <d@e.f> 0 +0000\ncommitter D <d@e.f> 0 +0000\n\n{n}\n".encode()
        prefix = hashlib.sha1(b"commit %d\0" % len(body) + body).hexdigest()[:4]
        if prefix in seen:
            break
        seen[prefix] = body
    for twin in (seen[prefix], body):
        full = git(setup.repo, "hash-object", "-t", "commit", "-w", "--stdin", stdin=twin)
    if branch_with_that_name:
        git(setup.repo, "branch", prefix, full)
    assert_refused(setup.run(sha=prefix), prefix)
    assert setup.passes() == []


def test_branch_named_like_the_short_id_is_not_taken_for_it(setup):
    git(setup.repo, "branch", setup.old[:7], "main")
    report = setup.run(sha=setup.old[:7])
    assert [p["head"] for p in setup.passes()] == [setup.old] * 2
    assert (report["status"], report["sha"]) == ("MERGE_READY", setup.old)


def test_short_id_that_a_file_shares_is_still_one_commit(setup):
    for n in itertools.count():
        text = b"%d" % n
        if hashlib.sha1(b"blob %d\0" % len(text) + text).hexdigest()[:4] == setup.old[:4]:
            break
    git(setup.repo, "hash-object", "-w", "--stdin", stdin=text)
    report = setup.run(sha=setup.old[:4])
    assert (report["status"], report["sha"]) == ("MERGE_READY", setup.old)


def test_replacement_of_the_commit_is_not_what_gets_reviewed(setup):
    git(setup.repo, "replace", setup.old, setup.trunk)
    assert git(setup.repo, "show", f"{setup.old}:app.txt") == "trunk"
    report = setup.run(sha=setup.old)
    assert [(p["head"], p["file"], p["shown"]) for p in setup.passes()] == [(setup.old, "old", "old")] * 2
    assert report["status"] == "MERGE_READY"


def test_change_is_compared_with_the_base_commit_of_the_pull_request(setup):
    # The pull request goes to release/1, which lacks what main has since the root.
    # Here and on origin, which is another repository than the one of the pull
    # request, a branch of that name has the change already.
    setup.github = setup.tmp / "upstream.git"
    git(setup.tmp, "clone", "-q", "--bare", str(setup.tmp / "origin.git"), "upstream.git")
    git(setup.github, "branch", "release/1", setup.root)
    setup.fake_gh([setup.pr(baseRefName="release/1")])
    git(setup.repo, "branch", "release/1", setup.old)
    git(setup.repo, "push", "-q", "origin", "release/1")
    report = setup.run(sha=setup.old)
    passes = setup.passes()
    assert len(passes) == 2
    for p in passes:
        assert f"git diff {setup.root}...{setup.old}" in p["prompt"]
        assert "release/1" in p["prompt"]
        assert "main" not in p["prompt"]
    assert (report["status"], report["base"], report["base_sha"]) == ("MERGE_READY", "release/1", setup.root)
    # What main has and the release branch lacks is part of the reviewed change.
    assert "-root\n" in git(setup.repo, "diff", f"{report['base_sha']}...{report['sha']}")


@pytest.mark.parametrize("pull_requests, exit_code, reason", [
    ([], 0, "no open pull request"),
    ([{}], 1, "gh pr list failed"),
    ([{"headRefOid": "0123456789" * 4}], 0, "no open pull request"),
    ([{"number": 7}, {"number": 8, "baseRefName": "release/1"}, {"number": 9}], 0, "3 open pull requests"),
], ids=["none", "gh fails", "another commit under the same name", "more than one"])
def test_without_the_one_pull_request_of_the_commit_there_is_no_review(
        setup, pull_requests, exit_code, reason):
    setup.fake_gh([setup.pr(**fields) for fields in pull_requests], exit_code)
    report = setup.run(sha=setup.old)
    assert_refused(report, reason)
    assert setup.passes() == []
    # Nor is any thread read or answered, of whatever pull request.
    assert setup.threads_read_of == []
    assert report["phases"]["1_bot_threads"]["status"] == "error"


def test_same_branch_name_in_a_fork_does_not_matter(setup):
    forks = [setup.pr(number=n, headRefOid=f"{n:040}", baseRefName="other") for n in range(10, 50)]
    setup.fake_gh([*forks, setup.pr()])
    report = setup.run(sha=setup.old)
    assert (report["status"], report["pr_number"], report["base"]) == ("MERGE_READY", 7, "main")
    assert setup.threads_read_of == [7, 7]


def test_pull_request_from_a_fork_beside_ours_does_not_count(setup):
    # The same commit under the same branch name, in a fork and in the repository itself.
    setup.fake_gh([setup.pr(number=8, baseRefName="other", isCrossRepository=True), setup.pr()])
    report = setup.run(sha=setup.old)
    assert (report["status"], report["pr_number"], report["base"]) == ("MERGE_READY", 7, "main")
    assert setup.threads_read_of == [7, 7]


@pytest.mark.parametrize("ours", [[], [{"headRefOid": "0123456789" * 4}]], ids=["alone", "ours has moved on"])
def test_pull_request_from_a_fork_is_refused_by_that_name(setup, capsys, ours):
    fork = setup.pr(number=8, isCrossRepository=True)
    setup.fake_gh([*(setup.pr(**fields) for fields in ours), fork])
    report = setup.run(sha=setup.old)
    assert_refused(report, "pull request #8 comes from a fork")
    assert "no open pull request" not in report["phases"]["2_standard"]["error"]
    assert setup.passes() == []
    assert setup.threads_read_of == []
    rrp._print_human(report)
    assert "#8 comes from a fork" in capsys.readouterr().out


@pytest.mark.parametrize("total", [100, 101])
def test_list_that_may_be_cut_off_proves_no_single_pull_request(setup, total):
    others = [setup.pr(number=n, headRefOid=f"{n:040}") for n in range(1000, 1000 + total - 2)]
    # The last one is about the same commit. gh shows it only within the limit.
    setup.fake_gh([setup.pr(), *others, setup.pr(number=8, baseRefName="release/1")])
    assert_refused(setup.run(sha=setup.old), "100")
    assert setup.passes() == []
    assert setup.threads_read_of == []


def test_pull_request_is_looked_up_after_the_wait(setup):
    setup.fake_gh([setup.pr(headRefOid=setup.trunk)])  # GitHub does not show the push yet
    waited = []

    def sleep(seconds):
        waited.append(seconds)
        setup.fake_gh([setup.pr()])

    # Not the shared module: subprocess waits with the same time.sleep.
    setup.monkeypatch.setattr(rrp, "time", SimpleNamespace(sleep=sleep))
    assert setup.run(sha=setup.old, skip_delay=False)["status"] == "MERGE_READY"
    assert waited == [0]


def test_missing_base_commit_is_fetched_without_moving_a_ref(setup):
    base = setup.push_newer_base()
    before = setup.refs()
    report = setup.run(sha=setup.old)
    assert (report["status"], report["base_sha"]) == ("MERGE_READY", base)
    assert setup.refs() == before


def test_dry_run_moves_no_ref(setup):
    newer, base = setup.push_newer(), setup.push_newer_base()
    setup.fake_gh([setup.pr(headRefOid=newer)])
    before = setup.refs()
    report = setup.run(sha=newer, dry_run=True)
    assert report["phases"]["2_standard"]["status"] == "dry_run"
    assert (report["status"], report["sha"], report["base_sha"]) == ("FINDINGS_REMAIN", newer, base)
    assert setup.refs() == before


def test_base_commit_that_origin_does_not_have_is_an_error(setup):
    git(setup.tmp, "clone", "-q", "--bare", str(setup.tmp / "origin.git"), "upstream.git")
    git(setup.other, "checkout", "-q", "main")
    commit(setup.other, "only upstream")
    git(setup.other, "push", "-q", str(setup.tmp / "upstream.git"), "main")
    setup.github = setup.tmp / "upstream.git"
    setup.fake_gh([setup.pr()])
    assert_refused(setup.run(sha=setup.old), "git fetch failed")
    assert setup.passes() == []


@pytest.mark.parametrize("base", ["old", "unrelated"])
def test_nothing_to_compare_is_not_a_pass(setup, base):
    base_commit, reason = {
        "old": (setup.old, "nothing to review"),
        "unrelated": (setup.push_unrelated(), "no merge base"),
    }[base]
    setup.set_main(base_commit)
    assert_refused(setup.run(sha=setup.old), reason)
    assert setup.passes() == []


def test_base_branch_that_is_gone_is_an_error(setup):
    setup.set_main(None)
    assert_refused(setup.run(sha=setup.old), "git/ref/heads/main failed: gh: Not Found")
    assert setup.passes() == []


def test_answer_without_a_commit_id_for_the_base_is_an_error(setup):
    # An empty name would make git compare with HEAD.
    gh = setup.tmp / "bin" / "gh"
    gh.write_text(gh.read_text().replace("print(found.stdout.strip())", "print('')"))
    assert_refused(setup.run(sha=setup.old), "no commit id for the base branch main")
    assert setup.passes() == []


def test_base_branch_that_was_rolled_back_is_read_as_it_is(setup):
    # GitHub still names the old base commit. The merge would bring "trunk" back.
    setup.set_main(setup.root)
    report = setup.run(sha=setup.old)
    assert (report["status"], report["base_sha"]) == ("MERGE_READY", setup.root)
    passes = setup.passes()
    assert len(passes) == 2
    for p in passes:
        assert f"git diff {setup.root}...{setup.old}" in p["prompt"]


@pytest.mark.parametrize("change, reason", [
    (None, "no open pull request"),
    ({"headRefOid": "0123456789" * 4}, "no open pull request"),
    ({"baseRefName": "release/1"}, "release/1"),
    ({"number": 8}, "#8"),
], ids=["closed", "pushed to", "retargeted", "replaced"])
def test_pull_request_that_changes_during_the_review_is_not_approved(setup, capsys, change, reason):
    later = [] if change is None else [setup.pr(**change)]
    report = setup.run(sha=setup.old, extra=setup.changing_to(later))
    assert len(setup.passes()) == 2
    assert report["status"] == "FINDINGS_REMAIN"
    assert report["phases"]["2_standard"]["verdict"] == "pass"
    assert report["phases"]["5_final_sweep"]["status"] == "error"
    assert reason in report["phases"]["5_final_sweep"]["error"]
    rrp._print_human(report)
    assert reason in capsys.readouterr().out


def test_base_branch_that_only_moves_on_does_not_undo_the_approval(setup):
    newer_base = setup.push_newer_base()
    setup.set_main(setup.trunk)
    before = setup.refs()
    report = setup.run(sha=setup.old, extra=setup.setting_main(newer_base))
    assert (report["status"], report["base_sha"]) == ("MERGE_READY", setup.trunk)
    assert git(setup.github, "rev-parse", "main") == newer_base
    assert setup.refs() == before


@pytest.mark.parametrize("base, reason", [
    ("rolled back", "the base branch main changed during the review"),
    ("has a part of the change", "the base branch main changed during the review"),
    ("has another history", "no merge base"),
    ("gone", "git/ref/heads/main failed: gh: Not Found"),
])
def test_comparison_that_changes_during_the_review_is_not_approved(setup, capsys, base, reason):
    newer = setup.push_newer()
    setup.fake_gh([setup.pr(headRefOid=newer)])
    later = {"rolled back": setup.root, "has a part of the change": setup.old,
             "has another history": setup.push_unrelated(), "gone": None}[base]
    report = setup.run(sha=newer, extra=setup.setting_main(later))
    assert len(setup.passes()) == 2
    assert report["status"] == "FINDINGS_REMAIN"
    assert report["phases"]["3_adversarial"]["verdict"] == "pass"
    assert report["phases"]["5_final_sweep"]["status"] == "error"
    assert reason in report["phases"]["5_final_sweep"]["error"]
    rrp._print_human(report)
    assert reason in capsys.readouterr().out


def test_failed_worktree_never_falls_back_to_the_checkout_of_the_user(setup):
    (setup.repo / ".git" / "worktrees").write_text("a file, so git cannot add a worktree")
    assert_refused(setup.run(sha=setup.old), "git worktree failed")
    assert setup.passes() == []
    assert setup.leftovers() == []


def test_reviewer_that_leaves_the_commit_is_an_error(setup):
    assert_refused(setup.run(sha=setup.old, extra="git checkout -q --detach HEAD~1"), "after the pass")
    assert [p["head"] for p in setup.passes()] == [setup.old] * 2
    assert setup.leftovers() == []


def test_variables_of_a_calling_git_hook_do_not_redirect_the_review(setup):
    git(setup.other, "checkout", "-q", "main")
    setup.monkeypatch.setenv("GIT_DIR", str(setup.other / ".git"))
    setup.monkeypatch.setenv("GIT_INDEX_FILE", str(setup.other / ".git" / "index"))
    report = setup.run(sha=setup.old)
    assert [(p["head"], p["file"]) for p in setup.passes()] == [(setup.old, "old")] * 2
    assert report["status"] == "MERGE_READY"


def test_human_report_names_the_full_commit_and_the_base(setup, capsys):
    rrp._print_human(setup.run(sha=setup.old[:8]))
    out = capsys.readouterr().out
    assert setup.old in out
    assert f"main ({setup.trunk})" in out
