import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tomllib
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path

import pytest
import yaml

from devtool import local_ci_run, review_prompt
from devtool.gh import GitHubError
from devtool.local_ci_forge import PullRequest
from devtool.local_ci_review import OffTheDiff, post_inline
from devtool.local_ci_run import (
    GITLEAKS_FLAGS,
    OWNERS_DIFF,
    SHAPE_DIFF,
    SIZE_DIFF,
    audit_posted,
    merge_posted,
    run,
)
from devtool.merge_decision import PullRequest as MergeView
from devtool.review_threads import QueryError

PYPROJECT = Path(__file__).parent.parent / "pyproject.toml"
DECLARED = tomllib.loads(PYPROJECT.read_text())["project"]["version"]
WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"
MERGED_AS = "5ca1ab1e" * 5


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class FakeForge:
    """GitHub as local-ci reads it: the PR, who is running it, and the PR's review threads."""

    def __init__(self, pr, threads=(), reviews=(), labels=()):
        self.pr = pr
        self.threads = list(threads)
        self.given_reviews = list(reviews)
        self.given_labels = list(labels)
        self.fetched = []
        self.comments = []
        self.refuse_comment = None
        self.cant_comment = None  # why no comment could be posted at all
        self.inline = []
        self.files = []
        self.off_the_diff = set()  # (path, line)s GitHub can't place a comment on
        self.refused_at = {}  # (path, line) → what GitHub says refusing a comment there
        self.refuse_inline = None
        self.github_view = None  # the PR as merge-when-green would see it
        self.merged = []
        self.updated = []
        self.merge_parents = 1  # of the commit the PR merged as
        self.commit_comments = []
        self.posted = {}  # head → the app's results posted there, as (check, result) rows
        self.asked_for = []
        self.alarms = []
        self.refuse = {}  # an error a merge step raises, by the step's name
        self.merged_as = {}  # a commit on main → the PR that merged as it
        self.listed = {}  # a commit → every PR GitHub lists it in
        self.on_update = lambda: None  # what GitHub does to the PR when its branch is updated

    def merged_pr(self, sha):
        found = ((number, full) for full, number in self.merged_as.items() if full.startswith(sha))
        return next(found, None)

    def pr_numbers(self, sha):
        return self.listed.get(sha, set())

    def posted_results(self, repository, number, head, login):
        self.asked_for.append((repository, number, head, login))
        return self.posted.get(head)

    def merge_view(self, repository, number):
        assert (repository, number) == (self.pr.repo, self.pr.number)
        if "merge_view" in self.refuse:
            raise self.refuse["merge_view"]
        return self.github_view

    def merge(self, repository, number, title, body, sha):
        if "merge" in self.refuse:
            raise self.refuse["merge"]
        self.merged.append((repository, number, title, body, sha))
        return MERGED_AS

    def parents(self, repository, sha):
        assert repository == self.pr.repo and sha is not None
        return self.merge_parents

    def commit_comment(self, repository, sha, body):
        if "commit_comment" in self.refuse:
            raise self.refuse["commit_comment"]
        self.commit_comments.append((repository, sha, body))

    def raise_alarm(self, repository, alarm):
        if "raise_alarm" in self.refuse:
            raise self.refuse["raise_alarm"]
        self.alarms.append((repository, alarm))

    def update_branch(self, repository, number, sha):
        self.updated.append((repository, number, sha))
        self.on_update()

    def ready_to_comment(self):
        if self.cant_comment:
            raise GitHubError(self.cant_comment)

    def inline_comment(self, repository, number, commit, path, line, body):
        if self.refuse_inline:
            raise GitHubError(self.refuse_inline)
        if (path, line) in self.refused_at:
            raise GitHubError(self.refused_at[path, line])
        if (path, line) in self.off_the_diff:
            raise OffTheDiff(f"{path}:{line} isn't in the diff")
        self.inline.append((repository, number, commit, path, line, body))

    def file_comment(self, repository, number, commit, path, body):
        self.files.append((repository, number, commit, path, body))

    def comment(self, repository, number, body):
        if self.refuse_comment:
            raise GitHubError(self.refuse_comment)
        self.comments.append((repository, number, body))

    def labels(self, repository, number):
        return self.given_labels

    def reviews(self, repository, number):
        return self.given_reviews

    def pull(self, number):
        assert number is not None
        return self.pr

    def viewer(self):
        return "owner"

    def fetch(self, repository, path, ref):
        """A called workflow, served from this repo's own files."""
        self.fetched.append((repository, path))
        return (WORKFLOWS / Path(path).name).read_text()

    def query(self, text, variables):
        if "reviewThreads" not in text:  # the head commit
            commit = {"commit": {"committedDate": "2026-12-05T00:00:00Z"}}
            return {"repository": {"pullRequest": {"commits": {"nodes": [commit]}}}}
        return {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": self.threads,
                    }
                }
            }
        }


@pytest.fixture
def caller(tmp_path, monkeypatch):
    """A caller checkout, cloned before its origin's `main` took `files` and before PR #7, which
    adds pr.txt and `pr_files`, was pushed. Only `run()`'s fetch can bring either in. `main_after`
    is committed to `main` after the PR branched from it."""

    def make(
        files,
        author="owner",
        pr_files=None,
        threads=(),
        reviews=(),
        labels=(),
        title="t",
        body="b",
        main_after=None,
    ):
        origin, checkout = tmp_path / "origin", tmp_path / "checkout"
        git(tmp_path, "init", "-q", "-b", "main", str(origin))
        git(origin, "commit", "-q", "--allow-empty", "-m", "start")
        git(tmp_path, "clone", "-q", str(origin), str(checkout))
        for path, text in files.items():
            (origin / path).parent.mkdir(parents=True, exist_ok=True)
            (origin / path).write_text(text)
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "-m", "main")
        git(origin, "checkout", "-q", "-b", "pr")
        for path, text in {"pr.txt": "the PR\n", **(pr_files or {})}.items():
            (origin / path).parent.mkdir(parents=True, exist_ok=True)
            (origin / path).write_bytes(text if isinstance(text, bytes) else text.encode())
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "-m", "pr")
        head = git(origin, "rev-parse", "HEAD")
        git(origin, "update-ref", "refs/pull/7/head", head)
        git(origin, "checkout", "-q", "main")
        git(origin, "branch", "-q", "-D", "pr")
        if main_after:
            for path, text in main_after.items():
                (origin / path).write_text(text)
            git(origin, "add", "-A")
            git(origin, "commit", "-q", "-m", "main, after the PR branched")
        monkeypatch.chdir(checkout)
        pr = PullRequest(7, "o/r", head, "main", author, title, body)
        return FakeForge(pr, threads, reviews, labels)

    return make


def run_local_ci(forge, tmp_path):
    return run(7, forge, logs=tmp_path / "logs")


def checks(toml, required):
    return {".github/local-ci.toml": "[checks]\n" + toml, ".github/required-checks": required}


def test_each_check_runs_at_the_prs_head_and_the_table_lists_each(caller, tmp_path, capsys):
    forge = caller(checks('build = "test -f pr.txt"\nlint = "false"\n', "build\nlint\n"))

    assert run_local_ci(forge, tmp_path) == 1
    out = capsys.readouterr().out
    assert out.startswith(f"PR #7 at {forge.pr.head[:7]}, with devtool {DECLARED}\n")
    assert "build: pass\n" in out
    assert "lint: fail\n" in out


def test_a_failed_checks_whole_log_is_kept_and_its_path_printed(caller, tmp_path, capsys):
    forge = caller(checks('lint = "echo the cause >&2; echo what came after; false"\n', "lint\n"))

    run_local_ci(forge, tmp_path)

    kept = tmp_path / "logs" / "7" / "lint.log"
    assert kept.read_text() == "the cause\nwhat came after\n"
    assert f"lint: fail\n  the whole log: {kept}\n" in capsys.readouterr().out


def test_a_pr_by_someone_else_is_refused_before_anything_runs(caller, tmp_path, capsys):
    forge = caller(checks(f'build = "touch {tmp_path}/ran"\n', "build\n"), author="stranger")

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "PR #7 is by stranger. local-ci runs only PRs by owner or the Ralph app, since the PR's "
        "code runs here as you.\n"
    )
    assert not (tmp_path / "ran").exists()


def test_the_ralph_apps_prs_are_run(caller, tmp_path, capsys):
    files = checks('build = "true"\n', "build\n") | {".ralph/config": "app_slug = loop-app\n"}
    forge = caller(files, author="app/loop-app")

    assert run_local_ci(forge, tmp_path) == 0


def test_in_a_ralph_session_the_ralph_apps_prs_are_run(caller, tmp_path):
    files = checks('build = "true"\n', "build\n") | {".ralph/config": "app_slug = loop-app\n"}
    forge = caller(files, author="app/loop-app")
    forge.viewer = lambda: None

    assert run_local_ci(forge, tmp_path) == 0


def test_in_a_ralph_session_a_persons_pr_is_refused(caller, tmp_path, capsys):
    files = checks('build = "true"\n', "build\n") | {".ralph/config": "app_slug = loop-app\n"}
    forge = caller(files, author="owner")
    forge.viewer = lambda: None

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "PR #7 is by owner. local-ci in a Ralph session runs only the Ralph app's PRs.\n"
    )


def test_a_local_ci_toml_command_sees_no_github_token(caller, tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghs_secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    forge = caller(checks('build = "test -z \\"$GH_TOKEN$GITHUB_TOKEN\\""\n', "build\n"))

    assert run_local_ci(forge, tmp_path) == 0


def test_review_threads_runs_last_whatever_its_place_in_the_list(caller, tmp_path, capsys):
    workflow = (
        "on: [pull_request]\njobs:\n  review-threads:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/review-threads.yml@v2\n"
    )
    # zz sorts after review-threads, so only the threads-last rule puts it first.
    files = checks('zz = "true"\n', "review-threads / threads\nzz\n")
    forge = caller(files | {".github/workflows/threads.yml": workflow})

    assert run_local_ci(forge, tmp_path) == 0
    out = capsys.readouterr().out
    assert out.index("zz: pass") < out.index("review-threads / threads: pass")


def test_required_checks_runs_in_process_on_the_prs_tree_reading_workflows_through_github(
    caller, tmp_path, capsys
):
    workflow = (
        "on: [pull_request]\njobs:\n  policy:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@v2\n"
        "  build:\n    runs-on: ubuntu-latest\n    steps: [{run: make}]\n"
    )
    files = checks('build = "true"\n', "policy / required-checks\nbuild\n")
    ghost = {".github/required-checks": "policy / required-checks\nbuild\nghost\n"}
    forge = caller(files | {".github/workflows/pr.yml": workflow}, pr_files=ghost)

    assert run_local_ci(forge, tmp_path) == 1
    assert "policy / required-checks: fail\n" in capsys.readouterr().out
    kept = tmp_path / "logs" / "7" / "policy-required-checks.log"
    assert "ghost: matches no job that runs on pull requests." in kept.read_text()
    assert forge.fetched == [("Onato-Limited/dev-tooling", ".github/workflows/pr-policy.yml")]


def test_unresolved_review_threads_fail_the_threads_check(caller, tmp_path, capsys):
    workflow = (
        "on: [pull_request]\njobs:\n  review-threads:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/review-threads.yml@v2\n"
    )
    thread = {
        "isResolved": False,
        "isOutdated": False,
        "path": "a.py",
        "line": 1,
        "comments": {"nodes": [{"author": {"login": "r"}, "body": "fix this", "url": "u"}]},
    }
    files = checks("", "review-threads / threads\n") | {".github/workflows/t.yml": workflow}
    forge = caller(files, threads=[thread])

    assert run_local_ci(forge, tmp_path) == 1
    assert "review-threads / threads: fail\n" in capsys.readouterr().out
    assert "fix this" in (tmp_path / "logs" / "7" / "review-threads-threads.log").read_text()


def test_the_worktree_is_removed_after_a_failure(caller, tmp_path):
    forge = caller(checks('lint = "false"\n', "lint\n"))

    run_local_ci(forge, tmp_path)

    assert git(".", "worktree", "list").count("\n") == 0


THREADS_WORKFLOW = (
    "on: [pull_request]\njobs:\n  review-threads:\n"
    "    uses: Onato-Limited/dev-tooling/.github/workflows/review-threads.yml@v2\n"
)


def test_the_worktree_is_removed_when_a_check_raises(caller, tmp_path, monkeypatch):
    files = checks("", "review-threads / threads\n") | {".github/workflows/t.yml": THREADS_WORKFLOW}
    forge = caller(files)
    answer = forge.query

    def query(text, variables):
        if "reviewThreads" in text:
            raise RuntimeError("the query broke")
        return answer(text, variables)

    monkeypatch.setattr(forge, "query", query)

    with pytest.raises(RuntimeError, match="the query broke"):
        run_local_ci(forge, tmp_path)

    assert git(".", "worktree", "list").count("\n") == 0


def test_two_failed_checks_in_one_run_each_keep_their_log(caller, tmp_path):
    forge = caller(checks('lint = "echo l; false"\ntype = "echo t; false"\n', "lint\ntype\n"))

    assert run_local_ci(forge, tmp_path) == 1
    logs = tmp_path / "logs" / "7"
    assert ((logs / "lint.log").read_text(), (logs / "type.log").read_text()) == ("l\n", "t\n")


def test_a_command_that_prints_a_byte_that_isnt_utf8_fails_with_its_log_kept(
    caller, tmp_path, capsys
):
    forge = caller(checks("lint = \"printf 'bad \\\\377 byte\\\\n'; false\"\n", "lint\n"))

    assert run_local_ci(forge, tmp_path) == 1
    assert "lint: fail\n" in capsys.readouterr().out
    assert (tmp_path / "logs" / "7" / "lint.log").read_text() == "bad \ufffd byte\n"


def test_a_failed_checks_log_quoting_a_line_that_isnt_utf8_is_kept_byte_for_byte(
    caller, tmp_path, capsys
):
    files = policy("pr-shape", "      concurrency-pattern: threading\n")
    forge = caller(files, pr_files={"a.py": b"import threading  # \xff\n"}, **WELL_SHAPED)

    assert run_local_ci(forge, tmp_path) == 1
    assert "call / pr-shape: fail\n" in capsys.readouterr().out
    kept = (tmp_path / "logs" / "7" / "call-pr-shape.log").read_bytes()
    assert b"  a.py:1: import threading  # \xff\n" in kept


def test_a_name_with_no_command_is_not_run_and_fails(caller, tmp_path, capsys):
    forge = caller({".github/required-checks": "nightly\n"})

    assert run_local_ci(forge, tmp_path) == 1
    assert "nightly: not run: no local command." in capsys.readouterr().out


def test_a_base_with_no_required_checks_says_so_naming_the_prs_base(caller, tmp_path, capsys):
    forge = caller({"README": "x\n"})

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "No .github/required-checks at origin/main, PR #7's base. Add it there.\n"
    )


def test_a_bad_local_ci_toml_says_so_naming_the_prs_base(caller, tmp_path, capsys):
    forge = caller(checks("build = [\n", "build\n"))

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out.startswith("Can't read .github/local-ci.toml at origin/main: ")


def test_a_fetch_that_fails_says_what_git_said(caller, tmp_path, capsys):
    forge = caller(checks('build = "true"\n', "build\n"))

    assert run(8, forge, logs=tmp_path / "logs") == 1
    out = capsys.readouterr().out
    assert out.startswith("Can't fetch PR #8 from origin: ")
    assert "refs/pull/8/head" in out


MAJOR = "2"  # what callers pin, `@v2`; a new major changes it here


def calling(ref, file="pr-policy.yml", on="[pull_request]", inputs=""):
    return (
        f"on: {on}\njobs:\n  call:\n"
        f"    uses: Onato-Limited/dev-tooling/.github/workflows/{file}@{ref}\n{inputs}"
    )


@pytest.mark.parametrize("ref", ["v1", "main", f"v{MAJOR}0", f"v{MAJOR}-beta"])
def test_a_call_to_dev_tooling_at_another_major_or_no_version_is_refused(
    caller, tmp_path, capsys, ref
):
    files = checks('build = "true"\n', "build\n") | {".github/workflows/pr.yml": calling(ref)}

    assert run_local_ci(caller(files), tmp_path) == 1
    assert capsys.readouterr().out == (
        f"pr.yml calls dev-tooling at {ref}, but this is devtool {DECLARED}. Run the devtool its "
        f"workflows call, or call dev-tooling at v{MAJOR}.\n"
    )


def test_every_workflow_at_another_version_is_named_in_one_refusal(caller, tmp_path, capsys):
    files = checks('build = "true"\n', "build\n") | {
        ".github/workflows/pr.yml": calling("v1"),
        ".github/workflows/ok.yml": calling(f"v{MAJOR}"),
        ".github/workflows/release.yml": calling("main"),
    }

    assert run_local_ci(caller(files), tmp_path) == 1
    assert capsys.readouterr().out == (
        f"pr.yml calls dev-tooling at v1, release.yml at main, but this is devtool {DECLARED}. "
        f"Run the devtool its workflows call, or call dev-tooling at v{MAJOR}.\n"
    )


@pytest.mark.parametrize("ref", [f"v{MAJOR}", f"v{MAJOR}.5.1"])
def test_a_call_at_a_version_tag_of_this_major_is_run(caller, tmp_path, ref):
    files = checks('build = "true"\n', "build\n") | {".github/workflows/pr.yml": calling(ref)}

    assert run_local_ci(caller(files), tmp_path) == 0


@pytest.mark.parametrize(
    "workflow",
    [
        calling("v1", "claude-review.yml", inputs="    with:\n      model: ${{ vars.MODEL }}\n"),
        calling("v1", "not-a-planned-job.yml"),
        calling("v1", on="[push]"),
    ],
    ids=["an input that is an expression", "a workflow outside JOBS", "a push-only workflow"],
)
def test_every_call_to_dev_tooling_has_its_version_checked(caller, tmp_path, capsys, workflow):
    files = checks('build = "true"\n', "build\n") | {".github/workflows/r.yml": workflow}

    assert run_local_ci(caller(files), tmp_path) == 1
    assert capsys.readouterr().out.startswith("r.yml calls dev-tooling at v1, ")


def test_dev_toolings_own_calls_by_path_need_no_version(caller, tmp_path):
    workflow = "on: [pull_request]\njobs:\n  policy:\n    uses: ./.github/workflows/pr-policy.yml\n"
    files = checks('build = "true"\n', "build\n") | {
        "pyproject.toml": '[project]\nname = "devtool"\n',
        ".github/workflows/pr.yml": workflow,
    }

    assert run_local_ci(caller(files), tmp_path) == 0


def policy(check, inputs=""):
    """A caller whose required check `check` comes from pr-policy.yml, called with `inputs`."""
    workflow = calling(f"v{MAJOR}", inputs=f"    with:\n{inputs}" if inputs else "")
    return {".github/workflows/pr.yml": workflow, ".github/required-checks": f"call / {check}\n"}


def approval(login):
    return {"user": {"login": login}, "state": "APPROVED"}


TEN_LINES = {"big.txt": "".join(f"{n}\n" for n in range(10))}


@pytest.mark.parametrize(
    ("limit", "reviews", "result"),
    [
        ("400", [], "pass"),
        ("5", [], "fail"),
        ("5", [approval("boss")], "pass"),
        ("5", [approval("someone")], "fail"),
    ],
    ids=["under the limit", "over it", "over it, approved", "approved by another"],
)
def test_size_counts_the_prs_lines_against_its_limit_and_the_approvers_review(
    caller, tmp_path, capsys, limit, reviews, result
):
    files = policy("size", f"      limit: {limit}\n      approver: boss\n")
    forge = caller(files, pr_files=TEN_LINES, reviews=reviews)

    run_local_ci(forge, tmp_path)

    assert f"call / size: {result}\n" in capsys.readouterr().out


def test_size_ignores_what_main_gained_after_the_pr_branched(caller, tmp_path, capsys):
    forge = caller(policy("size", "      limit: 5\n"), main_after=TEN_LINES)

    run_local_ci(forge, tmp_path)

    assert "call / size: pass\n" in capsys.readouterr().out


def test_size_knows_the_prs_author_so_it_tells_an_approver_who_opened_it_to_ask_an_admin(
    caller, tmp_path
):
    forge = caller(policy("size", "      limit: 5\n      approver: owner\n"), pr_files=TEN_LINES)

    run_local_ci(forge, tmp_path)

    log = (tmp_path / "logs" / "7" / "call-size.log").read_text()
    assert "GitHub doesn't let owner approve their own PR" in log


def test_an_input_its_command_refuses_fails_that_check_alone_keeping_the_commands_error(
    caller, tmp_path, capsys
):
    files = policy("size", "      limit: 400.0\n")
    files[".github/required-checks"] += "build\n"
    files[".github/local-ci.toml"] = '[checks]\nbuild = "true"\n'
    forge = caller(files)

    assert run_local_ci(forge, tmp_path) == 1
    out = capsys.readouterr().out
    assert "call / size: fail\n" in out
    assert "build: pass\n" in out
    log = (tmp_path / "logs" / "7" / "call-size.log").read_text()
    assert "argument --limit: invalid int value: '400.0'" in log


def test_size_leaves_out_the_prs_excluded_files(caller, tmp_path, capsys):
    files = policy("size", "      limit: 5\n") | {".github/pr-size-exclude": "big.txt\n"}
    forge = caller(files, pr_files=TEN_LINES)

    run_local_ci(forge, tmp_path)

    assert "call / size: pass\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("reviews", "result"),
    [([], "fail"), ([approval("boss")], "pass")],
    ids=["no review", "the owner approved"],
)
def test_codeowners_needs_an_owners_approval_for_an_owned_file(
    caller, tmp_path, capsys, reviews, result
):
    files = policy("codeowners") | {".github/CODEOWNERS": "pr.txt @boss\n"}
    forge = caller(files, reviews=reviews)

    run_local_ci(forge, tmp_path)

    assert f"call / codeowners: {result}\n" in capsys.readouterr().out


def test_codeowners_reads_codeowners_from_the_base_not_the_pr(caller, tmp_path, capsys):
    forge = caller(policy("codeowners"), pr_files={".github/CODEOWNERS": "* @boss\n"})

    run_local_ci(forge, tmp_path)

    assert "call / codeowners: pass\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("first", "later"),
    [(".github/CODEOWNERS", "CODEOWNERS"), ("CODEOWNERS", "docs/CODEOWNERS")],
    ids=[".github before the root", "the root before docs"],
)
def test_codeowners_reads_the_first_file_github_looks_at(caller, tmp_path, capsys, first, later):
    files = {first: "nothing.txt @boss\n", later: "pr.txt @boss\n"}
    forge = caller(policy("codeowners") | files)

    run_local_ci(forge, tmp_path)

    assert "call / codeowners: pass\n" in capsys.readouterr().out


@pytest.mark.parametrize("place", ["CODEOWNERS", "docs/CODEOWNERS"])
def test_codeowners_finds_the_file_where_github_looks(caller, tmp_path, capsys, place):
    forge = caller(policy("codeowners") | {place: "pr.txt @boss\n"})

    run_local_ci(forge, tmp_path)

    assert "call / codeowners: fail\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("job", "diff"),
    [
        ("size", SIZE_DIFF),
        ("codeowners", OWNERS_DIFF),
        ("protected-paths", OWNERS_DIFF),
        ("pr-shape", SHAPE_DIFF),
    ],
)
def test_each_runners_git_diff_is_its_jobs(job, diff):
    workflow = yaml.safe_load((WORKFLOWS / "pr-policy.yml").read_text())
    runs = " ".join(step.get("run", "") for step in workflow["jobs"][job]["steps"])

    expected = f'git --attr-source="origin/$BASE_REF" {shlex.join(diff)} "origin/$BASE_REF...HEAD"'
    assert expected in " ".join(runs.split())


@pytest.mark.parametrize(
    ("patterns", "result"), [("pr.txt", "fail"), ("docs/**", "pass")], ids=["touched", "untouched"]
)
def test_protected_paths_fails_a_pr_touching_a_protected_path(
    caller, tmp_path, capsys, patterns, result
):
    forge = caller(policy("protected-paths", f"      protected-paths: {patterns}\n"))

    run_local_ci(forge, tmp_path)

    assert f"call / protected-paths: {result}\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("patterns", "result"),
    [("pr.txt", "pass"), ("frozen.txt", "fail")],
    ids=["added", "changed"],
)
def test_with_additions_allowed_protected_paths_passes_an_added_file_not_a_changed_one(
    caller, tmp_path, capsys, patterns, result
):
    inputs = f"      protected-paths: {patterns}\n      protected-paths-allow-additions: true\n"
    files = policy("protected-paths", inputs) | {"frozen.txt": "as it was\n"}
    forge = caller(files, pr_files={"frozen.txt": "changed\n"})

    run_local_ci(forge, tmp_path)

    assert f"call / protected-paths: {result}\n" in capsys.readouterr().out.splitlines(True)


WELL_SHAPED = {"title": "feat: a change", "body": "Closes #1.\n"}


@pytest.mark.parametrize(
    ("shape", "result"),
    [
        (WELL_SHAPED, "pass"),
        ({**WELL_SHAPED, "title": "a change"}, "fail"),
        ({**WELL_SHAPED, "body": "No issue.\n"}, "fail"),
    ],
    ids=["well shaped", "a bad title", "no Closes"],
)
def test_pr_shape_checks_the_prs_title_and_body(caller, tmp_path, capsys, shape, result):
    forge = caller(policy("pr-shape"), **shape)

    run_local_ci(forge, tmp_path)

    assert f"call / pr-shape: {result}\n" in capsys.readouterr().out


def test_pr_shape_runs_on_a_pr_adding_a_line_that_isnt_utf_8(caller, tmp_path, capsys):
    forge = caller(policy("pr-shape"), pr_files={"latin.txt": b"caf\xe9\n"}, **WELL_SHAPED)

    run_local_ci(forge, tmp_path)

    assert "call / pr-shape: pass\n" in capsys.readouterr().out


def test_pr_shape_reads_the_prs_diff_for_the_concurrency_pattern(caller, tmp_path, capsys):
    files = policy("pr-shape", "      concurrency-pattern: threading\n")
    forge = caller(files, pr_files={"a.py": "import threading\n"}, **WELL_SHAPED)

    run_local_ci(forge, tmp_path)

    assert "call / pr-shape: fail\n" in capsys.readouterr().out
    assert "Concurrency notes" in (tmp_path / "logs" / "7" / "call-pr-shape.log").read_text()


@pytest.mark.parametrize(
    ("labels", "result"),
    [([], "fail"), (["opened-by-owner"], "pass")],
    ids=["unlabelled", "labelled"],
)
def test_pr_shape_fails_a_pr_its_approver_opened_unless_it_is_labelled(
    caller, tmp_path, capsys, labels, result
):
    forge = caller(policy("pr-shape", "      approver: owner\n"), labels=labels, **WELL_SHAPED)

    run_local_ci(forge, tmp_path)

    assert f"call / pr-shape: {result}\n" in capsys.readouterr().out


FINDING = {
    "File": "config.py",
    "StartLine": 3,
    "RuleID": "generic-api-key",
    "Commit": "abcdef1234567",
    "Fingerprint": "abcdef1:config.py:generic-api-key:3",
}


@pytest.fixture
def gitleaks(tmp_path, monkeypatch):
    """A gitleaks on the PATH that records its arguments, writes `report` where it's told and
    exits with `status`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    args = tmp_path / "gitleaks-args"

    def install(report=(), status=0):
        script = bin_dir / "gitleaks"
        script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" > {shlex.quote(str(args))}\n'
            # Where it runs, on both its outputs, and a byte that isn't UTF-8.
            'echo "cwd=$(basename "$PWD")"; echo "to stderr" >&2; printf "bad \\377 byte\\n"\n'
            'while [ "$1" != "--report-path" ]; do shift; done\n'
            f"printf '%s' {shlex.quote(json.dumps(list(report)))} > \"$2\"\n"
            f"exit {status}\n"
        )
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        return args

    return install


@pytest.mark.parametrize(
    ("report", "status", "result"),
    [([], 0, "pass"), ([FINDING], 2, "fail")],
    ids=["no secrets", "a secret"],
)
def test_secrets_runs_gitleaks_and_reports_what_it_found(
    caller, tmp_path, capsys, gitleaks, report, status, result
):
    gitleaks(report, status)

    run_local_ci(caller(policy("secrets")), tmp_path)

    assert f"call / secrets: {result}\n" in capsys.readouterr().out
    if report:
        log = (tmp_path / "logs" / "7" / "call-secrets.log").read_text()
        assert log.startswith(
            "cwd=tree\nto stderr\nbad \ufffd byte\n"
            "Secrets: gitleaks found 1 possible secret in this PR's commits.\n"
        )
        assert "config.py:3  generic-api-key" in log


def test_secrets_scans_the_prs_commits_with_the_jobs_flags(caller, tmp_path, gitleaks):
    args = gitleaks()

    run_local_ci(caller(policy("secrets")), tmp_path)

    given = args.read_text().splitlines()
    assert given[:2] == ["git", "--log-opts=origin/main..HEAD"]
    assert given[2:-2] == GITLEAKS_FLAGS
    assert given[-2] == "--report-path"


def test_a_gitleaks_that_fails_to_run_fails_secrets_saying_so(caller, tmp_path, capsys, gitleaks):
    gitleaks(status=1)

    run_local_ci(caller(policy("secrets")), tmp_path)

    assert "call / secrets: fail\n" in capsys.readouterr().out
    log = (tmp_path / "logs" / "7" / "call-secrets.log").read_text()
    assert "gitleaks failed to run (exit 1)" in log


def test_no_gitleaks_fails_secrets_saying_how_to_install_it(caller, tmp_path, capsys, monkeypatch):
    forge = caller(policy("secrets"))
    monkeypatch.setattr(shutil, "which", lambda name: None)

    run_local_ci(forge, tmp_path)

    assert "call / secrets: fail\n" in capsys.readouterr().out
    log = (tmp_path / "logs" / "7" / "call-secrets.log").read_text()
    assert (
        "No gitleaks on your PATH. Install it (`brew install gitleaks`, or a release from "
        "https://github.com/gitleaks/gitleaks/releases), then run local-ci again.\n"
    ) in log


def test_the_gitleaks_flags_are_the_jobs():
    workflow = yaml.safe_load((WORKFLOWS / "pr-policy.yml").read_text())
    runs = " ".join(step.get("run", "") for step in workflow["jobs"]["secrets"]["steps"])
    expected = (
        f'gitleaks" git --log-opts="origin/$BASE_REF..HEAD" {shlex.join(GITLEAKS_FLAGS)} '
        '--report-path "$report"'
    )

    assert expected in " ".join(runs.replace("\\\n", " ").split())


def test_the_results_are_posted_as_one_comment_on_the_pr(caller, tmp_path, monkeypatch):
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    forge = caller(checks('build = "true"\nlint = "true"\n', "build\nlint\n"))

    assert run_local_ci(forge, tmp_path) == 0
    [(repository, number, body)] = forge.comments
    assert (repository, number) == ("o/r", 7)
    assert body == (
        f"## Checks run locally\n\nOn Darwin arm64, at {forge.pr.head}, with devtool {DECLARED}."
        f"\n\n| Check | Result |\n|---|---|\n| build | pass |\n| lint | pass |\n"
        "\nGitHub still shows the jobs that couldn't start as failed. These results are the "
        "ones that count.\n"
    )


def test_the_comment_is_posted_when_a_check_fails_and_the_run_still_fails(caller, tmp_path):
    forge = caller(checks('build = "true"\nlint = "false"\n', "build\nlint\nnightly\n"))

    assert run_local_ci(forge, tmp_path) == 1
    [(_, _, body)] = forge.comments
    assert "| lint | fail |\n" in body
    assert "| nightly | not run: no local command. " in body


def test_github_refusing_the_comment_fails_the_run_saying_why(caller, tmp_path, capsys):
    forge = caller(checks('build = "true"\n', "build\n"))
    forge.refuse_comment = "gh api: HTTP 403: Resource not accessible by integration"

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out.endswith(
        "Can't post the results to PR #7, and they count only once posted: gh api: HTTP 403: "
        "Resource not accessible by integration\n"
    )


def test_no_comment_is_posted_when_the_run_is_refused_before_any_check(caller, tmp_path):
    forge = caller(checks('build = "true"\n', "build\n"), author="someone")

    assert run_local_ci(forge, tmp_path) == 1
    assert forge.comments == []


def test_a_run_that_cant_post_its_comment_fails_before_any_check_runs(caller, tmp_path, capsys):
    forge = caller(checks('build = "true"\n', "build\n"))
    forge.cant_comment = "devtool local-ci can't start: /r/.ralph/config is missing."

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "Can't post the results to PR #7, and they count only once posted, so no check is run: "
        "devtool local-ci can't start: /r/.ralph/config is missing.\n"
    )


APPROVED = {"verdict": "APPROVE", "summary": "s", "comment": "Looks good."}
FALLBACK = "claude-sonnet-5-5"
INLINE_TOOL = "mcp__github_inline_comment__create_inline_comment"


def reviewed(inputs="    with:\n      model: claude-opus-5-5\n      effort: low\n"):
    """A caller whose required check `call / review` is claude-review.yml, called with `inputs`."""
    return {
        ".github/workflows/pr.yml": calling(f"v{MAJOR}", "claude-review.yml", inputs=inputs),
        ".github/required-checks": "call / review\n",
        "CODING_STANDARDS.md": "Rule 1.\n",
    }


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A claude on the PATH that records how it was started and prints a run's messages."""
    bin_dir, seen = tmp_path / "claude-bin", tmp_path / "claude-seen"
    bin_dir.mkdir()
    seen.mkdir()

    def install(output=APPROVED, denials=(), status=0, stdout=None, stderr="", fallback=None):
        """`fallback` is the output of a run on FALLBACK; any other model gives `output`."""
        result = {"type": "result", "is_error": False, "structured_output": output}
        result |= {"permission_denials": list(denials), "permission_denials_count": len(denials)}
        messages = [{"type": "system", "subtype": "init", "model": "claude-opus-5-5"}, result]
        given = "".join(f"{json.dumps(m)}\n" for m in messages) if stdout is None else stdout
        (seen / "stdout").write_text(given)
        on_fallback = [
            {"type": "system", "subtype": "init", "model": FALLBACK},
            {"type": "result", "is_error": False, "structured_output": fallback},
        ]
        (seen / "fallback").write_text("".join(f"{json.dumps(m)}\n" for m in on_fallback))
        q = shlex.quote
        script = bin_dir / "claude"
        script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" > {q(str(seen / "args"))}\n'
            f"pwd > {q(str(seen / 'cwd'))}\n"
            f"ls -A > {q(str(seen / 'listing'))}\n"
            f'ls -A "$3" > {q(str(seen / "tree"))}\n'
            f'cat "$3/.review-rules/CODING_STANDARDS.md" > {q(str(seen / "rules"))}\n'
            f'cat "$3/.review-rules/pr.diff" > {q(str(seen / "diff"))}\n'
            'printf "%s\\n" "$CLAUDE_CODE_DISABLE_AUTO_MEMORY" "$GH_REPO"'
            f" > {q(str(seen / 'env'))}\n"
            f"cat > {q(str(seen / 'stdin'))}\n"
            'model=""; prev=""\n'
            'for a in "$@"; do [ "$prev" = --model ] && model="$a"; prev="$a"; done\n'
            f'echo "$model" >> {q(str(seen / "models"))}\n'
            f'[ "$model" = {FALLBACK} ] && cat {q(str(seen / "fallback"))} && exit 0\n'
            f"cat {q(str(seen / 'stdout'))}\n"
            f"printf '%s' {q(stderr)} >&2\n"
            f"exit {status}\n"
        )
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        return seen

    return install


def review_log(tmp_path):
    return (tmp_path / "logs" / "7" / "call-review.log").read_text()


def test_the_review_runs_the_local_claude_isolated_from_an_empty_directory(
    caller, tmp_path, claude
):
    seen = claude()

    run_local_ci(caller(reviewed()), tmp_path)

    args = seen.joinpath("args").read_text().splitlines()
    tree = args[2]
    at = args.index("--json-schema")
    schema = json.loads(args.pop(at + 1))
    args.pop(at)
    assert args == [
        "-p",
        "--add-dir",
        tree,
        "--tools",
        "Read,Glob,Grep,Bash",
        "--allowedTools",
        "Read,Glob,Grep,Bash(gh pr view:*),Bash(gh pr diff:*),Bash(gh issue view:*)",
        "--disallowedTools",
        "Read(~/**)",
        "--setting-sources",
        "local",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--permission-mode",
        "default",
        "--model",
        "claude-opus-5-5",
        "--effort",
        "low",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    assert schema["required"] == ["verdict", "summary", "comment"]
    assert schema["properties"]["inline"]["items"]["required"] == ["path", "line", "body"]
    assert seen.joinpath("listing").read_text() == ""
    started = Path(seen.joinpath("cwd").read_text().strip()).resolve()
    # A folder of its own, in the run's scratch folder beside the tree.
    assert (started.name, started.parent.parent) == ("cwd", Path(tree).parent)
    assert seen.joinpath("env").read_text() == "1\no/r\n"
    prompt = seen.joinpath("stdin").read_text()
    assert f"The PR branch is checked out at `{tree}`." in prompt
    assert f"- `{tree}/.review-rules/CODING_STANDARDS.md`" in prompt
    assert "pr.txt" in seen.joinpath("tree").read_text().split()  # only PR #7 adds it
    assert seen.joinpath("rules").read_text() == "Rule 1.\n"
    assert "+++ b/pr.txt" in seen.joinpath("diff").read_text()


def test_with_no_inputs_the_review_runs_on_claudes_default_model_at_high_effort(
    caller, tmp_path, claude
):
    seen = claude()

    run_local_ci(caller(reviewed(inputs="")), tmp_path)

    args = seen.joinpath("args").read_text().splitlines()
    assert "--model" not in args
    assert args[args.index("--effort") + 1] == "high"


def test_an_approving_review_passes_and_its_comment_is_posted(caller, tmp_path, capsys, claude):
    claude()
    forge = caller(reviewed())

    assert run_local_ci(forge, tmp_path) == 0
    assert "call / review: pass\n" in capsys.readouterr().out
    assert forge.comments[0] == (
        "o/r",
        7,
        "Looks good.\n\n---\nReviewed by `claude-opus-5-5` at effort `low`.\n",
    )


def test_a_review_that_requests_changes_fails_with_its_summary(caller, tmp_path, capsys, claude):
    claude({"verdict": "REQUEST_CHANGES", "summary": "A hard finding.", "comment": "Fix it."})
    forge = caller(reviewed())

    assert run_local_ci(forge, tmp_path) == 1
    assert "call / review: fail\n" in capsys.readouterr().out
    assert forge.comments[0][2].startswith("Fix it.\n")
    assert "A hard finding." in review_log(tmp_path)


def test_a_denial_of_the_inline_comment_tool_alone_doesnt_fail_the_review(
    caller, tmp_path, capsys, claude
):
    claude(denials=[{"tool_name": INLINE_TOOL, "tool_input": {}}])

    assert run_local_ci(caller(reviewed()), tmp_path) == 0
    assert "call / review: pass\n" in capsys.readouterr().out


def test_a_denial_of_a_tool_the_review_needs_still_fails_it(caller, tmp_path, capsys, claude):
    claude(denials=[{"tool_name": "Bash", "tool_input": {"command": "gh pr diff 7"}}])

    assert run_local_ci(caller(reviewed()), tmp_path) == 1
    assert "call / review: fail\n" in capsys.readouterr().out
    assert review_log(tmp_path).endswith(
        "if the same calls are refused again, local-ci's allowed tools (`ALLOWED` in "
        "local_ci_review.py) are missing them.\n"
    )


ERROR_RESULT = json.dumps({"type": "result", "is_error": True, "result": "Prompt is too long"})
TURNS = {"type": "result", "is_error": True, "subtype": "error_max_turns", "errors": ["Max turns"]}


@pytest.mark.parametrize(
    ("stdout", "stderr", "error"),
    [
        ("not json\n", "Invalid API key", "Invalid API key"),
        (ERROR_RESULT, "", "Prompt is too long"),
        (json.dumps(TURNS), "", "error_max_turns: Max turns"),
    ],
    ids=["an error on stderr", "an error result", "an error result with no text"],
)
def test_a_failed_claude_run_fails_the_review_with_its_error(
    caller, tmp_path, capsys, claude, stdout, stderr, error
):
    claude(status=1, stdout=stdout, stderr=stderr)
    forge = caller(reviewed())

    assert run_local_ci(forge, tmp_path) == 1
    assert "call / review: fail\n" in capsys.readouterr().out
    assert f"Review: claude -p failed (exit 1): {error}\n" in review_log(tmp_path)
    assert (
        "  Sign in with `claude` if it says you aren't, or fix what it names, then run local-ci "
        "again.\n" in review_log(tmp_path)
    )
    assert len(forge.comments) == 1  # only the results


def kept_path(log, name):
    """The path the log names for the review's `name` file, kept under the logs folder."""
    return Path(re.search(rf"(\S+/{name})", log).group(1))


def test_a_review_with_no_verdict_keeps_its_runs_messages_under_the_logs_folder(
    caller, tmp_path, claude
):
    claude({"summary": "s", "comment": "c"})

    assert run_local_ci(caller(reviewed()), tmp_path) == 1
    log = review_log(tmp_path)
    output = kept_path(log, "output.json")
    assert output.parent.parent == tmp_path / "logs" / "7"
    assert output.parent.name.startswith("review-")
    assert json.loads(output.read_text()) == {"summary": "s", "comment": "c"}
    messages = json.loads((output.parent / "execution.json").read_text())
    assert [m["type"] for m in messages] == ["system", "result"]
    assert f"Review: failed. The run's messages are in {output.parent / 'execution.json'}.\n" in log
    assert log.endswith("; run local-ci again.\n")


def test_a_review_whose_run_ended_in_an_error_says_to_run_local_ci_again(caller, tmp_path, claude):
    claude(stdout=ERROR_RESULT)

    assert run_local_ci(caller(reviewed()), tmp_path) == 1
    log = review_log(tmp_path)
    assert "Review: the Claude run ended in an error: Prompt is too long\n" in log
    assert log.endswith(
        "  Fix the cause it names (the model or effort the caller's review job gives, or your "
        "`claude` sign-in), then run local-ci again.\n"
    )
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in log
    assert "re-run the review job" not in log


def test_a_review_whose_run_never_finished_names_its_kept_messages_and_says_to_run_again(
    caller, tmp_path, claude
):
    claude(stdout=json.dumps({"type": "system", "subtype": "init", "model": "m"}) + "\n")

    assert run_local_ci(caller(reviewed()), tmp_path) == 1
    log = review_log(tmp_path)
    execution = kept_path(log, "execution.json")
    assert execution.parent.parent == tmp_path / "logs" / "7"
    assert log.endswith(
        f"Review: no run result in {execution}. A review counts only once its run finishes; "
        "run local-ci again.\n"
    )


def test_a_review_with_no_comment_says_to_run_local_ci_again(caller, tmp_path, claude):
    claude({"verdict": "APPROVE", "summary": "s"})

    run_local_ci(caller(reviewed()), tmp_path)

    log = review_log(tmp_path)
    assert log.startswith("Review: failed. The run's messages are in ")
    assert log.endswith("a non-empty `comment`; run local-ci again.\n")
    assert "re-run the review job" not in log


def test_a_review_that_passes_after_a_failed_check_leaves_that_checks_log(
    caller, tmp_path, capsys, claude
):
    claude()
    files = reviewed() | checks('lint = "false"\n', "lint\ncall / review\n")

    run_local_ci(caller(files), tmp_path)

    out = capsys.readouterr().out
    assert "lint: fail\n" in out and "call / review: pass\n" in out
    assert [p.name for p in (tmp_path / "logs" / "7").iterdir()] == ["lint.log"]


def test_a_review_that_passes_keeps_nothing_under_the_logs_folder(caller, tmp_path, claude):
    claude()

    assert run_local_ci(caller(reviewed()), tmp_path) == 0
    assert not (tmp_path / "logs").exists()


def test_a_review_with_no_comment_fails_even_when_it_approves(caller, tmp_path, capsys, claude):
    claude({"verdict": "APPROVE", "summary": "s"})

    assert run_local_ci(caller(reviewed()), tmp_path) == 1
    assert "call / review: fail\n" in capsys.readouterr().out
    assert "no comment to post" in review_log(tmp_path)


def test_a_review_comment_github_refuses_fails_the_review(caller, tmp_path, capsys, claude):
    claude()
    forge = caller(reviewed())
    forge.refuse_comment = "HTTP 403"

    run_local_ci(forge, tmp_path)

    assert "call / review: fail\n" in capsys.readouterr().out
    log = review_log(tmp_path)
    assert log.startswith("Review: failed. The run's messages are in ")
    assert log.endswith(
        "Review: can't post the review comment to PR #7: HTTP 403\n"
        "  Give the app read and write access to pull requests, or fix what GitHub names, then "
        "run local-ci again.\n"
    )


@pytest.fixture
def review_returns(monkeypatch):
    """What each review run returned, as local-ci's runner saw it."""
    returned, review = [], local_ci_run.RUNNERS["review-prompt + claude -p"]

    def recorded(ctx, step):
        returned.append(review(ctx, step))
        return returned[-1]

    monkeypatch.setitem(local_ci_run.RUNNERS, "review-prompt + claude -p", recorded)
    return returned


def test_a_failed_claude_run_returns_1(caller, tmp_path, claude, review_returns):
    claude(output=None, status=1, stderr=LIMIT)

    run_local_ci(caller(reviewed()), tmp_path)

    assert review_returns == [1]


def test_a_refused_review_comment_returns_1(caller, tmp_path, claude, review_returns):
    claude()
    forge = caller(reviewed())
    forge.refuse_comment = "Resource not accessible by integration"

    run_local_ci(forge, tmp_path)

    assert review_returns == [1]


def test_with_no_ralph_config_only_cis_reviewer_counts(caller, tmp_path, claude, monkeypatch):
    claude()
    given, prompt = [], review_prompt.main
    monkeypatch.setattr(
        review_prompt, "main", lambda argv, **kw: given.append(argv) or prompt(argv, **kw)
    )

    run_local_ci(caller(reviewed()), tmp_path)

    (argv,) = given
    reviewers = [argv[at + 1] for at, word in enumerate(argv) if word == "--reviewer"]
    assert reviewers == [review_prompt.REVIEWER]


def test_no_claude_fails_the_review_saying_how_to_install_it(
    caller, tmp_path, capsys, monkeypatch, review_returns
):
    forge = caller(reviewed())
    monkeypatch.setattr(shutil, "which", lambda name: None)

    run_local_ci(forge, tmp_path)

    assert "call / review: fail\n" in capsys.readouterr().out
    assert review_returns == [1]
    assert review_log(tmp_path) == (
        "No claude on your PATH. Install Claude Code (https://claude.com/claude-code) and sign "
        "in, then run local-ci again.\n"
    )


def test_a_review_whose_standards_are_missing_fails_without_running_claude(
    caller, tmp_path, capsys, claude
):
    seen = claude()
    files = reviewed()
    del files["CODING_STANDARDS.md"]

    run_local_ci(caller(files), tmp_path)

    assert "call / review: fail\n" in capsys.readouterr().out
    assert "Review: no CODING_STANDARDS.md on origin/main." in review_log(tmp_path)
    assert not seen.joinpath("args").exists()


def test_two_reviews_in_one_run_each_run(caller, tmp_path, capsys, claude):
    claude()
    job = "    uses: Onato-Limited/dev-tooling/.github/workflows/claude-review.yml@v{}\n"
    workflow = f"on: [pull_request]\njobs:\n  a:\n{job}  b:\n{job}".format(MAJOR, MAJOR)
    files = {
        ".github/workflows/pr.yml": workflow,
        ".github/required-checks": "a / review\nb / review\n",
        "CODING_STANDARDS.md": "Rule 1.\n",
    }

    assert run_local_ci(caller(files), tmp_path) == 0
    out = capsys.readouterr().out
    assert "a / review: pass\n" in out
    assert "b / review: pass\n" in out


def test_the_checks_after_the_review_dont_see_its_rules(caller, tmp_path, capsys, claude):
    claude()
    files = reviewed() | checks('clean = "test ! -e .review-rules"\n', "call / review\nclean\n")

    assert run_local_ci(caller(files), tmp_path) == 0
    assert "clean: pass\n" in capsys.readouterr().out


def finding(path, line, body):
    return {"path": path, "line": line, "body": body}


def test_each_inline_comment_is_posted_at_its_line(caller, tmp_path, claude):
    inline = [finding("pr.txt", 1, "[Standards] judgement: a"), finding("pr.txt", 2, "b")]
    claude(APPROVED | {"inline": inline})
    forge = caller(reviewed())

    assert run_local_ci(forge, tmp_path) == 0
    head = forge.pr.head
    assert forge.inline == [
        ("o/r", 7, head, "pr.txt", 1, "[Standards] judgement: a"),
        ("o/r", 7, head, "pr.txt", 2, "b"),
    ]
    assert forge.files == []


def test_a_comment_github_cant_place_on_its_line_goes_on_the_file(caller, tmp_path, claude):
    claude(APPROVED | {"inline": [finding("pr.txt", 9, "[Spec] hard: c")]})
    forge = caller(reviewed())
    forge.off_the_diff = {("pr.txt", 9)}

    assert run_local_ci(forge, tmp_path) == 0
    assert forge.inline == []
    assert forge.files == [("o/r", 7, forge.pr.head, "pr.txt", "Line 9: [Spec] hard: c")]


def test_an_inline_comment_that_cant_be_posted_fails_the_review(caller, tmp_path, capsys, claude):
    claude(APPROVED | {"inline": [finding("pr.txt", 1, "a")]})
    forge = caller(reviewed())
    forge.refuse_inline = "HTTP 403"

    assert run_local_ci(forge, tmp_path) == 1
    assert "call / review: fail\n" in capsys.readouterr().out
    assert "Review: can't post the comment on pr.txt:1 to PR #7: HTTP 403\n" in review_log(tmp_path)
    assert (
        "  Give the app read and write access to pull requests, or fix what GitHub names, then "
        "run local-ci again. Comments already posted are posted again." in review_log(tmp_path)
    )


UNREADABLE = "  The review returned an `inline` local-ci can't read; run local-ci again.\n"
ACCESS = "Give the app read and write access to pull requests"


@pytest.mark.parametrize(
    "inline",
    [[{"path": "pr.txt", "line": 1}], "pr.txt:1"],
    ids=["a malformed entry", "inline that isn't a list"],
)
def test_an_unreadable_inline_says_to_run_again_and_not_to_give_access(
    caller, tmp_path, claude, inline
):
    claude(APPROVED | {"inline": inline})

    assert run_local_ci(caller(reviewed()), tmp_path) == 1
    log = review_log(tmp_path)
    assert log.endswith(UNREADABLE)
    assert ACCESS not in log


def test_an_inline_that_isnt_a_list_fails_with_its_step_and_nothing_else(capsys):
    assert post_inline(None, "pr.txt:1") == 1
    assert capsys.readouterr().out == (
        "Review: the review's `inline` isn't a list of comments.\n" + UNREADABLE
    )


def test_after_a_refused_comment_and_a_malformed_entry_the_next_ones_are_still_posted(
    caller, tmp_path, claude
):
    inline = [finding("pr.txt", 1, "a"), finding("pr.txt", 2, "b"), {"path": "pr.txt"}]
    claude(APPROVED | {"inline": [*inline, finding("pr.txt", 3, "c")]})
    forge = caller(reviewed())
    forge.refused_at = {("pr.txt", 1): "HTTP 422"}

    assert run_local_ci(forge, tmp_path) == 1
    assert [found[3:] for found in forge.inline] == [("pr.txt", 2, "b"), ("pr.txt", 3, "c")]
    log = review_log(tmp_path)
    assert ACCESS in log
    assert UNREADABLE in log


def bot_thread(login, body):
    author = {"__typename": "Bot", "login": login}
    return {
        "isResolved": True,
        "isOutdated": False,
        "path": "pr.txt",
        "line": 1,
        "comments": {"nodes": [{"author": author, "body": body, "url": "u"}]},
    }


def test_earlier_threads_by_the_ci_reviewer_and_the_ralph_app_both_count(caller, tmp_path, claude):
    seen = claude()
    files = reviewed() | {".ralph/config": "app_slug = loop-app\n"}
    threads = [bot_thread("claude", "from CI"), bot_thread("loop-app", "from a local run")]

    run_local_ci(caller(files, threads=threads), tmp_path)

    prompt = seen.joinpath("stdin").read_text()
    assert "claude: from CI" in prompt
    assert "loop-app: from a local run" in prompt


@pytest.mark.parametrize(
    ("output", "error"),
    [
        (
            APPROVED | {"inline": [{"path": "pr.txt", "line": 1}]},
            "Review: can't post inline comment 1: it needs a path, a whole-number line and a body",
        ),
        (
            APPROVED | {"inline": [7]},
            "Review: can't post inline comment 1: it needs a path, a whole-number line and a body",
        ),
        (
            APPROVED | {"inline": [{"path": "pr.txt", "line": "@/etc/hosts", "body": "b"}]},
            "Review: can't post inline comment 1: it needs a path, a whole-number line and a body",
        ),
        (
            APPROVED | {"inline": "pr.txt:1"},
            "Review: the review's `inline` isn't a list of comments",
        ),
        (["not", "an", "object"], "Review: no verdict in "),
    ],
    ids=[
        "an entry missing its body",
        "an entry that isn't an object",
        "a line that isn't a number, which gh -F would read as a file",
        "inline that isn't a list",
        "output that isn't an object",
    ],
)
def test_a_malformed_review_output_fails_the_review_without_a_crash(
    caller, tmp_path, capsys, claude, output, error
):
    claude(output)
    forge = caller(reviewed())

    assert run_local_ci(forge, tmp_path) == 1
    assert "call / review: fail\n" in capsys.readouterr().out
    assert error in review_log(tmp_path)
    assert forge.inline == []


def on_github(forge, **changes):
    """GitHub's view of PR #7 as merge-when-green sees it: labelled, mergeable and up to date
    at the head the checks ran on, unless `changes` say otherwise."""
    seen = MergeView(
        number=7,
        title="t",
        body="b",
        head_sha=forge.pr.head,
        labels=["merge-when-green"],
        draft=False,
        mergeable="MERGEABLE",
        behind=False,
        checks={},
        blocking_threads=0,
        comments=[],
    )
    forge.github_view = replace(seen, **changes)
    return forge


def merge_local_ci(forge, tmp_path):
    return run(7, forge, logs=tmp_path / "logs", merge=True)


def merge_by_hand(forge, tmp_path):
    """`local-ci <pr> --merge` as the owner runs it, listing what blocks the merge first."""
    return run(7, forge, logs=tmp_path / "logs", merge=True, blockers_first=True)


GREEN = checks('build = "true"\n', "build\n")


def test_merge_with_every_check_green_and_the_label_squashes_at_the_checked_head(
    caller, tmp_path, capsys
):
    forge = on_github(caller(GREEN))

    assert merge_local_ci(forge, tmp_path) == 0
    assert forge.merged == [("o/r", 7, "t (#7)", "b", forge.pr.head)]
    assert "PR #7 merged: t (#7)\n" in capsys.readouterr().out


def test_the_local_results_stand_in_for_failed_check_runs_of_the_same_name(caller, tmp_path):
    forge = on_github(caller(GREEN), checks={"build": "FAILURE"})

    assert merge_local_ci(forge, tmp_path) == 0
    assert len(forge.merged) == 1


def test_a_check_that_fails_locally_isnt_merged(caller, tmp_path, capsys):
    forge = on_github(caller(checks('build = "false"\n', "build\n")), checks={"build": "SUCCESS"})

    assert merge_local_ci(forge, tmp_path) == 1
    assert forge.merged == []
    assert "PR #7 waits: required checks not green: build (failure)\n" in capsys.readouterr().out


def test_a_head_that_moved_since_the_checks_ran_isnt_merged(caller, tmp_path, capsys):
    forge = on_github(caller(GREEN), head_sha="f00dfeed" * 5)

    assert merge_local_ci(forge, tmp_path) == 1
    assert forge.merged == []
    assert (
        f"PR #7 is at f00dfee now, not {forge.pr.head[:7]}, where the checks ran. Run local-ci "
        "again on the new head.\n"
    ) in capsys.readouterr().out


def test_results_github_refused_to_post_arent_merged(caller, tmp_path):
    forge = on_github(caller(GREEN))
    forge.refuse_comment = "HTTP 403"

    assert merge_local_ci(forge, tmp_path) == 1
    assert forge.merged == []


def update_on_origin(forge, tmp_path, still_behind=False):
    """When local-ci updates PR #7's branch, GitHub gives it a new head, up to date unless
    the base moved again."""

    def update():
        origin = tmp_path / "origin"
        git(origin, "checkout", "-q", "--detach", forge.pr.head)
        git(origin, "commit", "-q", "--allow-empty", "-m", "Merge main into the PR")
        head = git(origin, "rev-parse", "HEAD")
        git(origin, "update-ref", "refs/pull/7/head", head)
        git(origin, "checkout", "-q", "main")
        forge.pr = replace(forge.pr, head=head)
        forge.github_view = replace(forge.github_view, head_sha=head, behind=still_behind)

    forge.on_update = update
    return forge


def merge_local_ci_waiting(forge, tmp_path, waited):
    return run(7, forge, logs=tmp_path / "logs", merge=True, sleep=waited.append)


def test_a_pr_behind_its_base_is_updated_checked_again_and_merged_in_one_run(
    caller, tmp_path, capsys
):
    forge = update_on_origin(on_github(caller(GREEN), behind=True), tmp_path)
    first = forge.pr.head

    assert merge_local_ci_waiting(forge, tmp_path, []) == 0
    assert forge.updated == [("o/r", 7, first)]
    assert forge.merged == [("o/r", 7, "t (#7)", "b", forge.pr.head)]
    assert len(forge.comments) == 2
    out = capsys.readouterr().out
    assert (
        "PR #7 is behind main: updated its branch, so the checks run again on "
        f"{forge.pr.head[:7]}.\n" in out
    )


def test_a_base_that_keeps_moving_stops_the_run_after_three_updates(caller, tmp_path, capsys):
    forge = on_github(caller(GREEN), behind=True)
    update_on_origin(forge, tmp_path, still_behind=True)

    assert merge_local_ci_waiting(forge, tmp_path, []) == 1
    assert len(forge.updated) == 3
    assert forge.merged == []
    assert capsys.readouterr().out.endswith(
        "PR #7 was behind main 3 times in this run, and its branch has been updated again. Run "
        "local-ci --merge again once main is quiet.\n"
    )


def test_a_branch_update_github_hasnt_made_yet_stops_the_run(caller, tmp_path, capsys):
    forge = on_github(caller(GREEN), behind=True)
    waited = []

    assert merge_local_ci_waiting(forge, tmp_path, waited) == 1
    assert forge.merged == []
    assert sum(waited) == 60
    assert capsys.readouterr().out.endswith(
        "PR #7 is behind main: updated its branch, but GitHub hasn't moved its head after a "
        "minute. Run local-ci again on the new head.\n"
    )


def test_a_pr_without_the_label_waits_saying_why(caller, tmp_path, capsys):
    forge = on_github(caller(GREEN), labels=[])

    assert merge_by_hand(forge, tmp_path) == 1
    assert forge.merged == []
    assert "- no `merge-when-green` label\n" in capsys.readouterr().out


def test_retro_notes_are_waited_for_when_the_callers_merge_when_green_asks(
    caller, tmp_path, capsys
):
    workflow = (
        "on: [workflow_run]\njobs:\n  merge:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/merge-when-green.yml@v2\n"
        "    with:\n      require-retro-notes: true\n"
    )
    forge = on_github(caller(GREEN | {".github/workflows/merge.yml": workflow}))

    assert merge_by_hand(forge, tmp_path) == 1
    assert "- no `## Retro notes` comment\n" in capsys.readouterr().out


def test_without_merge_nothing_is_merged(caller, tmp_path):
    forge = on_github(caller(GREEN))

    assert run_local_ci(forge, tmp_path) == 0
    assert forge.merged == []


def test_retro_notes_arent_waited_for_when_the_callers_merge_when_green_doesnt_ask(
    caller, tmp_path
):
    other = "on: [push]\njobs:\n  build:\n    runs-on: ubuntu-latest\n"
    workflow = (
        "on: [workflow_run]\njobs:\n  policy:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@v2\n"
        "  merge:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/merge-when-green.yml@v2\n"
    )
    files = {".github/workflows/a.yml": other, ".github/workflows/merge.yml": workflow}
    forge = on_github(caller(GREEN | files))

    assert merge_local_ci(forge, tmp_path) == 0


@pytest.mark.parametrize(
    ("step", "error"),
    [("merge_view", QueryError("rate limited")), ("merge", GitHubError("HTTP 403"))],
)
def test_github_refusing_the_merge_step_says_the_checks_ran_and_what_github_said(
    caller, tmp_path, capsys, step, error
):
    forge = on_github(caller(GREEN))
    forge.refuse[step] = error

    assert merge_local_ci(forge, tmp_path) == 1
    out = capsys.readouterr().out
    assert (
        f"PR #7's checks ran and their results are posted, but GitHub refused the merge: {error}"
        in out
    )
    assert "Contents and Pull requests" in out


def test_a_local_merge_is_audited_and_the_clean_audit_posted_on_its_commit(caller, tmp_path):
    forge = on_github(caller(GREEN))

    assert merge_local_ci(forge, tmp_path) == 0
    [(repository, sha, body)] = forge.commit_comments
    assert (repository, sha) == ("o/r", MERGED_AS)
    assert body.startswith(
        f"## Audit run locally\n\nPR #7 merged as {MERGED_AS} by squash, at {forge.pr.head}, "
        "with every required check green when run locally: build."
    )
    assert forge.alarms == []


def test_a_local_merge_that_breaks_the_policy_raises_the_alarm_and_posts_no_audit(
    caller, tmp_path, capsys
):
    forge = on_github(caller(GREEN))
    forge.merge_parents = 2

    assert merge_local_ci(forge, tmp_path) == 1
    assert forge.commit_comments == []
    [(repository, alarm)] = forge.alarms
    assert repository == "o/r"
    assert f"- **PRs merge by squash** ({MERGED_AS}): #7 was merged with a merge commit." in alarm
    assert "Run: devtool local-ci --merge of PR #7" in alarm
    assert "the audit run locally found" in capsys.readouterr().out


@pytest.mark.parametrize(("step", "parents"), [("commit_comment", 1), ("raise_alarm", 2)])
def test_github_refusing_the_audit_after_a_merge_says_it_merged_and_what_to_do(
    caller, tmp_path, capsys, step, parents
):
    forge = on_github(caller(GREEN))
    forge.merge_parents = parents
    forge.refuse[step] = GitHubError("HTTP 403")

    assert merge_local_ci(forge, tmp_path) == 1
    out = capsys.readouterr().out
    assert out.endswith(
        f"PR #7 merged as {MERGED_AS}, but its audit couldn't be recorded: HTTP 403\n"
        "  The app's token needs read and write access to Contents (the commit comment) and "
        "Issues (the alarm) here. Until that commit has the app's `## Audit run locally` comment, "
        "the Ralph loop won't start: audit it by hand, then post that comment as the app.\n"
    )
    assert "refused the merge" not in out


def test_the_merge_step_alone_merges_with_the_results_posted_and_runs_no_check(caller, tmp_path):
    files = checks(f'build = "touch {tmp_path}/ran"\n', "build\n")
    forge = on_github(caller(files | {".ralph/config": "app_slug = loop-app\n"}))
    forge.posted[forge.pr.head] = [("build", "pass")]

    assert merge_posted(7, forge) == 0
    assert forge.merged == [("o/r", 7, "t (#7)", "b", forge.pr.head)]
    assert not (tmp_path / "ran").exists()
    assert forge.comments == []
    assert forge.asked_for == [("o/r", 7, forge.pr.head, "loop-app[bot]")]


def test_the_merge_step_alone_with_no_results_at_the_head_merges_nothing(caller, tmp_path, capsys):
    forge = on_github(caller(GREEN | {".ralph/config": "app_slug = loop-app\n"}))

    assert merge_posted(7, forge) == 1
    assert forge.merged == []
    assert (
        f"PR #7 has no local-ci results at {forge.pr.head[:7]}: run local-ci --merge on it.\n"
        in capsys.readouterr().out
    )


def test_the_merge_step_alone_runs_only_prs_local_ci_would(caller, tmp_path, capsys):
    forge = on_github(caller(GREEN, author="stranger"))
    forge.posted[forge.pr.head] = [("build", "pass")]

    assert merge_posted(7, forge) == 1
    assert forge.merged == []
    assert "PR #7 is by stranger." in capsys.readouterr().out


def test_the_merge_step_alone_runs_the_checks_when_the_base_requires_others(
    caller, tmp_path, capsys
):
    files = checks(f'build = "true"\nlint = "touch {tmp_path}/ran"\n', "build\nlint\n")
    forge = on_github(caller(files | {".ralph/config": "app_slug = loop-app\n"}))
    forge.posted[forge.pr.head] = [("build", "pass")]

    assert merge_posted(7, forge) == 0
    assert (
        f"origin/main requires other checks than PR #7's results at {forge.pr.head[:7]} hold.\n"
        in capsys.readouterr().out
    )
    assert (tmp_path / "ran").exists()
    assert len(forge.comments) == 1
    assert forge.merged == [("o/r", 7, "t (#7)", "b", forge.pr.head)]


def test_the_merge_step_alone_checks_the_devtool_version_as_a_full_run_does(
    caller, tmp_path, capsys
):
    files = GREEN | {".github/workflows/pr.yml": calling("v1")}
    forge = on_github(caller(files | {".ralph/config": "app_slug = loop-app\n"}))
    forge.posted[forge.pr.head] = [("build", "pass")]

    assert merge_posted(7, forge) == 1
    assert forge.merged == []
    assert "pr.yml calls dev-tooling at v1" in capsys.readouterr().out


WITH_FALLBACK = f"    with:\n      model: claude-opus-5-5\n      fallback-model: {FALLBACK}\n"
LIMIT = "You've hit your limit · resets 5pm"


def test_a_review_with_no_verdict_runs_again_on_the_fallback_model_whose_verdict_counts(
    caller, tmp_path, claude
):
    seen = claude(output=None, status=1, stderr=LIMIT, fallback=APPROVED)
    forge = caller(reviewed(WITH_FALLBACK))

    assert run_local_ci(forge, tmp_path) == 0
    assert seen.joinpath("models").read_text().split() == ["claude-opus-5-5", FALLBACK]
    assert f"`{FALLBACK}`" in forge.comments[0][2]


def test_with_no_model_given_the_fallback_line_names_the_default_model(caller, tmp_path, claude):
    claude(output=None, status=1, stderr=LIMIT, fallback=None)

    run_local_ci(caller(reviewed(f"    with:\n      fallback-model: {FALLBACK}\n")), tmp_path)

    expected = f"Review: no verdict from the default model ({LIMIT}), so it runs on {FALLBACK}.\n"
    assert expected in review_log(tmp_path)


def test_a_fallback_with_no_verdict_either_fails_and_its_log_says_both_ran(
    caller, tmp_path, claude
):
    claude(output=None, status=1, stderr=LIMIT, fallback=None)

    assert run_local_ci(caller(reviewed(WITH_FALLBACK)), tmp_path) == 1
    assert (
        f"Review: no verdict from claude-opus-5-5 ({LIMIT}), so it runs on {FALLBACK}.\n"
        in review_log(tmp_path)
    )


def test_a_verdict_from_the_model_stands_and_the_fallback_isnt_run(caller, tmp_path, claude):
    changes = {"verdict": "REQUEST_CHANGES", "summary": "x", "comment": "Fix."}
    seen = claude(changes, fallback=APPROVED)

    assert run_local_ci(caller(reviewed(WITH_FALLBACK)), tmp_path) == 1
    assert seen.joinpath("models").read_text().split() == ["claude-opus-5-5"]


def test_without_a_fallback_model_a_review_with_no_verdict_fails_after_one_run(
    caller, tmp_path, claude
):
    seen = claude(output=None, status=1, stderr=LIMIT, fallback=APPROVED)

    assert run_local_ci(caller(reviewed()), tmp_path) == 1
    assert seen.joinpath("models").read_text().split() == ["claude-opus-5-5"]
    assert f"Review: claude -p failed (exit 1): {LIMIT}\n" in review_log(tmp_path)


def test_a_shell_check_is_given_the_prs_number_title_base_and_head(caller, tmp_path):
    seen = tmp_path / "seen"
    command = f'printf "%s\\\\n" "$LOCAL_CI_PR" "$LOCAL_CI_TITLE" "$LOCAL_CI_HEAD" > {seen}'
    forge = caller(checks(f"build = '{command}'\n", "build\n"), title="feat: a thing")

    assert run_local_ci(forge, tmp_path) == 0
    assert seen.read_text().splitlines() == ["7", "feat: a thing", forge.pr.head]


def test_a_shell_checks_base_diffs_to_the_prs_files_in_its_tree(caller, tmp_path):
    seen = tmp_path / "seen"
    command = f'git diff --name-only "$LOCAL_CI_BASE"...HEAD > {seen}'
    forge = caller(checks(f"build = '{command}'\n", "build\n"), pr_files={"b.txt": "b\n"})

    assert run_local_ci(forge, tmp_path) == 0
    assert seen.read_text().splitlines() == ["b.txt", "pr.txt"]


LOOP_APP = {".ralph/config": "app_slug = loop-app\n"}


def merged_from_github(forge, tmp_path, *rows, required=None):
    """PR #7, squash-merged on origin's main some other way than local-ci --merge, with the
    app's results at its head; `required` is the squash's new .github/required-checks. Gives
    the merge commit."""
    origin = tmp_path / "origin"
    (origin / "pr.txt").write_text("the PR\n")
    if required is not None:
        (origin / ".github/required-checks").write_text(required)
    git(origin, "add", "-A")
    git(origin, "commit", "-q", "-m", "t (#7)")
    sha = git(origin, "rev-parse", "HEAD")
    forge.merged_as[sha] = 7
    if rows:
        forge.posted[forge.pr.head] = list(rows)
    return sha


def test_a_merge_audited_from_the_results_posted_at_its_head_records_the_audit(
    caller, tmp_path, capsys
):
    forge = caller(checks(f'build = "touch {tmp_path}/ran"\n', "build\n") | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, ("build", "pass"))

    assert audit_posted(sha[:7], forge) == 0
    [(repo, commented, body)] = forge.commit_comments
    assert (repo, commented) == ("o/r", sha)
    assert body.startswith(f"## Audit run locally\n\nPR #7 merged as {sha} by squash, at ")
    assert forge.asked_for == [("o/r", 7, forge.pr.head, "loop-app[bot]")]
    assert forge.merged == []
    assert not (tmp_path / "ran").exists()


def test_the_checks_are_the_ones_the_base_required_before_the_merge(caller, tmp_path):
    forge = caller(GREEN | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, ("build", "pass"), required="build\nlint\n")

    assert audit_posted(sha, forge) == 0
    assert len(forge.commit_comments) == 1


HAND_AUDIT = "Audit it by hand, then post the app's `## Audit run locally` comment on it."


@pytest.mark.parametrize(
    ("rows", "said"),
    [
        ((("build", "fail"),), "PR #7 merged at {head} without every check green: build: fail. "),
        ((), "PR #7 has no local-ci results at {head}, the head that merged. "),
        ((("lint", "pass"),), "{sha}^ required other checks than PR #7's results at {head} hold. "),
    ],
    ids=["a check failed", "no results at the head", "other checks"],
)
def test_a_merge_whose_results_at_its_head_arent_all_green_isnt_audited(
    caller, tmp_path, capsys, rows, said
):
    forge = caller(GREEN | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, *rows)

    assert audit_posted(sha, forge) == 1
    assert forge.commit_comments == []
    lines = capsys.readouterr().out.splitlines()
    assert said.format(head=forge.pr.head[:7], sha=sha) + HAND_AUDIT in lines


def test_a_commit_no_pr_merged_as_isnt_audited(caller, capsys):
    forge = caller(GREEN | LOOP_APP)

    assert audit_posted(MERGED_AS, forge) == 1
    assert forge.commit_comments == []
    out = capsys.readouterr().out
    assert (
        out == f"No PR merged as {MERGED_AS[:7]}: only a PR's squash can be audited. {HAND_AUDIT}\n"
    )


def test_a_merge_commit_raises_the_alarm_naming_the_audit(caller, tmp_path):
    forge = caller(GREEN | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, ("build", "pass"))
    forge.merge_parents = 2

    assert audit_posted(sha, forge) == 1
    assert forge.commit_comments == []
    [(_, alarm)] = forge.alarms
    assert f"Run: devtool local-ci --audit {sha} of PR #7" in alarm


def test_a_merge_by_anyone_is_audited_from_the_apps_results(caller, tmp_path):
    # --audit runs none of the PR's code: the trust is in the app's results at the head.
    forge = caller(GREEN | LOOP_APP, author="stranger")
    sha = merged_from_github(forge, tmp_path, ("build", "pass"))

    assert audit_posted(sha, forge) == 0
    assert len(forge.commit_comments) == 1


def test_a_merge_whose_base_required_no_checks_isnt_audited(caller, tmp_path, capsys):
    forge = caller({".github/local-ci.toml": "[checks]\n"} | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, ("build", "pass"))

    assert audit_posted(sha, forge) == 1
    assert forge.commit_comments == []
    assert forge.asked_for == []
    assert f"No .github/required-checks at {sha}^, PR #7's base. Add it there.\n" in (
        capsys.readouterr().out
    )


def test_a_rebase_merge_of_several_commits_raises_the_alarm(caller, tmp_path):
    forge = caller(GREEN | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, ("build", "pass"))
    earlier = git(tmp_path / "origin", "rev-parse", f"{sha}^")
    forge.listed[earlier] = {3, 7}

    assert audit_posted(sha, forge) == 1
    assert forge.commit_comments == []
    [(_, alarm)] = forge.alarms
    assert f"({earlier}): #7 was rebase-merged: it merged as {sha}, not as this commit" in alarm
    assert f"Run: devtool local-ci --audit {sha} of PR #7" in alarm


def test_a_squash_after_another_prs_commit_is_audited(caller, tmp_path):
    forge = caller(GREEN | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, ("build", "pass"))
    forge.listed[git(tmp_path / "origin", "rev-parse", f"{sha}^")] = {3}

    assert audit_posted(sha, forge) == 0
    assert forge.alarms == []


def test_a_merge_whose_pr_cant_be_fetched_isnt_audited(caller, tmp_path, capsys):
    forge = caller(GREEN | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, ("build", "pass"))
    forge.merged_as[sha] = 8

    assert audit_posted(sha, forge) == 1
    assert forge.asked_for == []
    [said] = capsys.readouterr().out.splitlines()
    assert said.startswith("Can't fetch PR #8 from origin: ")


def test_size_counts_a_file_the_pr_marks_as_binary(caller, tmp_path, capsys):
    pr_files = TEN_LINES | {".gitattributes": "big.txt -diff\n"}
    forge = caller(policy("size", "      limit: 5\n"), pr_files=pr_files)

    run_local_ci(forge, tmp_path)

    assert "call / size: fail\n" in capsys.readouterr().out


def test_merge_lists_every_blocker_and_runs_no_check_when_any_is_there(caller, tmp_path, capsys):
    workflow = (
        "on: [workflow_run]\njobs:\n  merge:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/merge-when-green.yml@v2\n"
        "    with:\n      require-retro-notes: true\n"
    )
    ran = tmp_path / "ran"
    files = checks(f'build = "touch {ran}"\n', "build\n") | {
        ".github/workflows/merge.yml": workflow
    }
    forge = on_github(caller(files), labels=[], mergeable="CONFLICTING")

    assert merge_by_hand(forge, tmp_path) == 1
    out = capsys.readouterr().out
    assert out.endswith(
        "PR #7 can't merge, so no check is run:\n"
        "- no `merge-when-green` label\n"
        "- no `## Retro notes` comment\n"
        "- conflicts with the base branch; resolve them and push\n"
        "Fix each, then run local-ci --merge again. `devtool local-ci 7` without --merge "
        "runs the checks, and its review-threads log names each blocking thread.\n"
    )
    assert not ran.exists()
    assert forge.comments == []
    assert forge.merged == []


def test_the_loops_merge_run_posts_results_on_a_blocked_head(caller, tmp_path, capsys):
    # The loop runs a head in full once, then only the merge step until it merges: a blocked
    # head needs its results posted, or the loop never comes back to it.
    forge = on_github(caller(GREEN), blocking_threads=1)

    assert merge_local_ci(forge, tmp_path) == 1
    assert len(forge.comments) == 1
    assert "PR #7 waits: 1 blocking review threads\n" in capsys.readouterr().out


def test_without_merge_a_pr_without_the_label_still_has_its_checks_run(caller, tmp_path):
    forge = on_github(caller(GREEN), labels=[])

    assert run_local_ci(forge, tmp_path) == 0
    assert len(forge.comments) == 1


@pytest.mark.parametrize("error", [QueryError("rate limited"), GitHubError("HTTP 403")])
def test_github_refusing_the_merge_state_stops_before_any_check(caller, tmp_path, capsys, error):
    forge = on_github(caller(GREEN))
    forge.refuse["merge_view"] = error

    assert merge_by_hand(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        f"Can't read PR #7's merge state, so no check is run: {error}\n"
        "The `gh` login running local-ci needs to read the PR. Run it again once it can.\n"
    )
    assert forge.comments == []


def test_a_merge_by_hand_with_nothing_blocking_runs_its_checks_and_merges(caller, tmp_path):
    forge = on_github(caller(GREEN))

    assert merge_by_hand(forge, tmp_path) == 0
    assert len(forge.comments) == 1
    assert len(forge.merged) == 1


def test_github_failing_to_answer_once_while_the_head_moves_is_waited_out(caller, tmp_path):
    forge = update_on_origin(on_github(caller(GREEN), behind=True), tmp_path)
    answer = forge.merge_view
    failed = []

    def once_refused(repository, number):
        if forge.updated and not failed:
            failed.append(1)
            raise QueryError("rate limited")
        return answer(repository, number)

    forge.merge_view = once_refused
    waited = []

    assert merge_local_ci_waiting(forge, tmp_path, waited) == 0
    assert waited == [5, 5]
    assert len(forge.merged) == 1


def test_the_merge_step_alone_on_a_behind_pr_updates_it_checks_the_new_head_and_merges(
    caller, tmp_path, capsys
):
    files = checks('build = "true"\n', "build\n") | {".ralph/config": "app_slug = loop-app\n"}
    forge = update_on_origin(on_github(caller(files), behind=True), tmp_path)
    forge.posted[forge.pr.head] = [("build", "pass")]

    assert merge_posted(7, forge, sleep=[].append) == 0
    assert len(forge.updated) == 1
    assert forge.merged == [("o/r", 7, "t (#7)", "b", forge.pr.head)]
    assert len(forge.comments) == 1  # the new head's checks were run and posted
    assert "updated its branch, so the checks run again on" in capsys.readouterr().out


def test_a_run_by_hand_lists_a_blocker_that_came_with_the_update(caller, tmp_path, capsys):
    forge = update_on_origin(on_github(caller(GREEN), behind=True), tmp_path)
    update = forge.on_update

    def update_and_comment():
        update()
        forge.github_view = replace(forge.github_view, blocking_threads=1)

    forge.on_update = update_and_comment

    assert (
        run(7, forge, logs=tmp_path / "logs", merge=True, blockers_first=True, sleep=[].append) == 1
    )
    assert len(forge.comments) == 1  # only the first head's checks ran
    assert capsys.readouterr().out.endswith(
        "PR #7 can't merge, so no check is run:\n- 1 blocking review threads\n"
        "Fix each, then run local-ci --merge again. `devtool local-ci 7` without --merge "
        "runs the checks, and its review-threads log names each blocking thread.\n"
    )


def test_the_merge_step_alone_passes_its_sleep_on_when_it_runs_the_checks(caller, tmp_path):
    files = checks('build = "true"\nlint = "true"\n', "build\nlint\n")
    forge = on_github(caller(files | {".ralph/config": "app_slug = loop-app\n"}), behind=True)
    update_on_origin(forge, tmp_path)
    forge.posted[forge.pr.head] = [("build", "pass")]
    waited = []

    assert merge_posted(7, forge, sleep=waited.append) == 0
    assert waited == [5]


def from_file(text):
    return reviewed("") | {".github/review-model": text}


def test_the_review_runs_on_the_base_branchs_review_model_and_its_fallback(
    caller, tmp_path, claude
):
    seen = claude(output=None, status=1, stderr=LIMIT, fallback=APPROVED)
    forge = caller(from_file(f"model=claude-opus-5-5\nfallback-model={FALLBACK}\n"))

    assert run_local_ci(forge, tmp_path) == 0
    assert seen.joinpath("models").read_text().split() == ["claude-opus-5-5", FALLBACK]


def test_the_workflows_model_input_wins_over_the_review_model_file(caller, tmp_path, claude):
    seen = claude()
    files = reviewed("    with:\n      model: claude-opus-5-5\n")
    forge = caller(files | {".github/review-model": "model=claude-haiku-5-5\n"})

    assert run_local_ci(forge, tmp_path) == 0
    assert seen.joinpath("models").read_text().split() == ["claude-opus-5-5"]


def test_a_review_model_file_local_ci_cant_read_fails_the_review_saying_why(
    caller, tmp_path, claude, capsys
):
    claude()

    assert run_local_ci(caller(from_file("modle=claude-opus-5-5\n")), tmp_path) == 1
    assert "has an unknown key, modle, on line 1" in capsys.readouterr().out


def test_codeowners_runs_the_base_owner_gate_at_the_prs_head(caller, tmp_path, capsys, monkeypatch):
    prompts = []

    def claude(argv, prompt, timeout):
        prompts.append(prompt)
        answer = {"verdict": "low-risk", "reason": "It adds a line of prose."}
        return subprocess.CompletedProcess(argv, 0, json.dumps({"structured_output": answer}), "")

    monkeypatch.setattr("devtool.codeowners.run_claude", claude)
    files = policy("codeowners") | {
        ".github/CODEOWNERS": "pr.txt @boss\n",
        ".github/owner-gate": "pr.txt\n",
    }

    run_local_ci(caller(files), tmp_path)

    assert "call / codeowners: pass\n" in capsys.readouterr().out
    assert len(prompts) == 1 and "+the PR" in prompts[0]


MUTATION_CALLER = (
    "on: [pull_request]\njobs:\n  mutation:\n"
    "    uses: Onato-Limited/dev-tooling/.github/workflows/mutation-test.yml@v2\n"
    "    with:\n      runs-on: macos-latest\n      setup: make tools\n"
)


@pytest.mark.parametrize(("exit_code", "result"), [(0, "pass"), (1, "fail")])
def test_mutation_test_runs_the_prs_make_target_with_its_base_and_no_github_token(
    caller, tmp_path, capsys, monkeypatch, exit_code, result
):
    monkeypatch.setenv("GH_TOKEN", "ghs_secret")
    makefile = (
        'mutation-test:\n\t@echo "base=$(BASE) token=$$GH_TOKEN"\n\t@echo "to stderr" >&2\n'
        f"\t@exit {exit_code}\n"
    )
    files = checks("", "mutation / mutation-test\n") | {
        ".github/workflows/m.yml": MUTATION_CALLER,
        "Makefile": makefile,
    }

    run_local_ci(caller(files), tmp_path)

    assert f"mutation / mutation-test: {result}\n" in capsys.readouterr().out
    if exit_code:
        log = (tmp_path / "logs" / "7" / "mutation-mutation-test.log").read_text()
        # Run under make, as `make test` does, the nested make names itself make[1]; GNU make 4
        # names the makefile and line, make 3.81 (macOS's) doesn't.
        error = r"make(\[\d+\])?: \*\*\* \[(Makefile:\d+: )?mutation-test\] Error 1\n"
        assert re.fullmatch("base=origin/main token=\nto stderr\n" + error, log)


RETRO_WORKFLOW = (
    "on: [workflow_run]\njobs:\n  merge:\n"
    "    uses: Onato-Limited/dev-tooling/.github/workflows/merge-when-green.yml@v2\n"
    "    with:\n      require-retro-notes: true\n"
)


def test_a_merge_after_the_checks_waits_for_retro_notes_when_the_caller_asks(
    caller, tmp_path, capsys
):
    forge = on_github(caller(GREEN | {".github/workflows/merge.yml": RETRO_WORKFLOW}))

    assert merge_local_ci(forge, tmp_path) == 1
    assert forge.merged == []
    assert "PR #7 waits: no `## Retro notes` comment\n" in capsys.readouterr().out


def test_the_merge_step_alone_names_the_pr_whose_base_has_no_required_checks(
    caller, tmp_path, capsys
):
    forge = on_github(caller({".github/local-ci.toml": "[checks]\n"}))
    forge.posted[forge.pr.head] = [("build", "pass")]

    assert merge_posted(7, forge) == 1
    assert "No .github/required-checks at origin/main, PR #7's base." in capsys.readouterr().out


def failing_after_the_update():
    """A check that passes on the PR's head and fails once its branch is updated."""
    build = 'build = "test \\"$(git log -1 --format=%s)\\" != \\"Merge main into the PR\\""\n'
    return checks(build, "build\n") | {".ralph/config": "app_slug = loop-app\n"}


def test_the_merge_step_alone_logs_the_new_heads_checks_where_local_ci_logs(
    caller, tmp_path, monkeypatch
):
    monkeypatch.setattr(local_ci_run, "LOGS", tmp_path / "logs")
    forge = update_on_origin(on_github(caller(failing_after_the_update()), behind=True), tmp_path)
    forge.posted[forge.pr.head] = [("build", "pass")]

    assert merge_posted(7, forge, sleep=[].append) == 1
    assert (tmp_path / "logs" / "7" / "build.log").exists()


def test_a_run_logs_the_new_heads_checks_where_it_was_told_to(caller, tmp_path):
    forge = update_on_origin(on_github(caller(failing_after_the_update()), behind=True), tmp_path)

    assert merge_local_ci_waiting(forge, tmp_path, []) == 1
    assert (tmp_path / "logs" / "7" / "build.log").exists()


def test_the_merge_step_alone_runs_the_new_heads_checks_even_with_a_blocker(caller, tmp_path):
    files = checks('build = "true"\n', "build\n") | {".ralph/config": "app_slug = loop-app\n"}
    forge = update_on_origin(on_github(caller(files), behind=True), tmp_path)
    forge.posted[forge.pr.head] = [("build", "pass")]
    update = forge.on_update

    def update_and_comment():
        update()
        forge.github_view = replace(forge.github_view, blocking_threads=1)

    forge.on_update = update_and_comment

    assert merge_posted(7, forge, sleep=[].append) == 1
    assert len(forge.comments) == 1  # the new head's checks ran and were posted


def test_the_merge_step_alone_on_a_base_that_keeps_moving_updates_it_three_times(caller, tmp_path):
    files = checks('build = "true"\n', "build\n") | {".ralph/config": "app_slug = loop-app\n"}
    forge = on_github(caller(files), behind=True)
    update_on_origin(forge, tmp_path, still_behind=True)
    forge.posted[forge.pr.head] = [("build", "pass")]

    assert merge_posted(7, forge, sleep=[].append) == 1
    assert len(forge.updated) == 3


def test_github_failing_to_answer_while_the_head_moves_is_asked_again(caller, tmp_path):
    forge = update_on_origin(on_github(caller(GREEN), behind=True), tmp_path)
    view = forge.merge_view
    failures = []

    def once_refused(repository, number):
        if forge.updated and not failures:
            failures.append(1)
            raise GitHubError("HTTP 502")
        return view(repository, number)

    forge.merge_view = once_refused

    assert merge_local_ci_waiting(forge, tmp_path, []) == 0
    assert failures == [1]


def test_a_check_that_leaves_files_in_the_tree_has_the_tree_removed_all_the_same(caller, tmp_path):
    forge = caller(checks('build = "touch made.txt"\n', "build\n"))

    assert run_local_ci(forge, tmp_path) == 0
    trees = subprocess.run(["git", "worktree", "list"], capture_output=True, text=True).stdout
    assert "/tree " not in trees


def test_a_clean_audit_names_every_check_where_it_ran_and_what_it_stands_for(caller, tmp_path):
    forge = on_github(caller(checks('build = "true"\nlint = "true"\n', "build\nlint\n")))

    assert merge_local_ci(forge, tmp_path) == 0
    [(_, _, body)] = forge.commit_comments
    assert body == (
        f"## Audit run locally\n\nPR #7 merged as {MERGED_AS} by squash, at {forge.pr.head}, "
        "with every required check green when run locally: build, lint.\n\n"
        f"On {platform.system()} {platform.machine()}, with devtool {version('devtool')}. "
        "It stands for main-audit, which couldn't run.\n"
    )


def test_a_merge_with_several_checks_failed_names_each_and_isnt_audited(caller, tmp_path, capsys):
    forge = caller(checks('build = "true"\nlint = "true"\n', "build\nlint\n") | LOOP_APP)
    sha = merged_from_github(forge, tmp_path, ("build", "fail"), ("lint", "fail"))

    assert audit_posted(sha, forge) == 1
    lines = capsys.readouterr().out.splitlines()
    assert (
        f"PR #7 merged at {forge.pr.head[:7]} without every check green: build: fail; lint: fail. "
        + HAND_AUDIT
    ) in lines


def test_a_diff_git_cant_make_is_an_error_not_an_empty_diff(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    ctx = local_ci_run.Context(None, "no-such-ref", tmp_path, None, tmp_path, tmp_path)

    with pytest.raises(subprocess.CalledProcessError):
        local_ci_run.diff(ctx, ["diff"])


def test_a_shell_check_inherits_the_environment_local_ci_runs_in(
    caller, tmp_path, capsys, monkeypatch
):
    monkeypatch.setenv("LOCAL_CI_TEST_SEEN", "inherited")
    forge = caller(checks('build = "test \\"$LOCAL_CI_TEST_SEEN\\" = inherited"\n', "build\n"))

    assert run_local_ci(forge, tmp_path) == 0
    assert "build: pass" in capsys.readouterr().out.splitlines()


def test_every_failed_checks_log_is_kept_beside_the_others(caller, tmp_path):
    forge = caller(checks('build = "echo b; false"\nlint = "echo l; false"\n', "build\nlint\n"))

    assert run_local_ci(forge, tmp_path) == 1
    kept = tmp_path / "logs" / "7"
    assert (kept / "build.log").read_text() == "b\n"
    assert (kept / "lint.log").read_text() == "l\n"


def test_pr_shape_holds_the_title_to_the_callers_max_title_length(caller, tmp_path, capsys):
    forge = caller(policy("pr-shape", "      max-title-length: 10\n"), **WELL_SHAPED)

    run_local_ci(forge, tmp_path)

    assert "call / pr-shape: fail\n" in capsys.readouterr().out
    log = (tmp_path / "logs" / "7" / "call-pr-shape.log").read_text()
    assert "title is 14 characters; the limit is 10" in log
