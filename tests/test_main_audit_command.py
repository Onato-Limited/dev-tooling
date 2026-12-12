import io
import json
import re

import pytest

from devtool.main_audit import main
from devtool.merge_when_green import GitHubError

RUN_URL = "https://github.com/o/r/actions/runs/99"


class FakeGitHub:
    """GitHub as main-audit reads it: a comparison, each commit's PRs, head checks and issues."""

    def __init__(
        self,
        commits,
        pulls=None,
        runs=None,
        statuses=None,
        open_issues=(),
        fail=None,
        comments=None,
    ):
        self.fail = fail or {}
        self.comments = comments or {}
        self.listed = 250
        self.after = commits[-1]["sha"] if commits else "bbb2222"
        self.commits = commits
        self.pulls = pulls or {}
        self.runs = runs or {}
        self.statuses = statuses or {}
        self.open_issues = list(open_issues)
        self.calls = []

    def rest(self, method, path, fields=None):
        self.calls.append((method, path, fields))
        if path in self.fail:
            raise GitHubError(self.fail[path])
        if method == "POST":
            return {"number": 31}
        assert method == "GET" and path.startswith("repos/o/r/"), (method, path)
        if "/compare/" in path:
            compared = re.fullmatch(
                r"repos/o/r/compare/aaa1111\.\.\.(\w+)\?per_page=100&page=(\d+)", path
            )
            assert compared and compared.group(1) == self.after, path
            page = int(compared.group(2))
            # GitHub lists at most 250 of a comparison's commits, whatever total_commits says.
            listed = self.commits[: self.listed]
            found = listed[(page - 1) * 100 : page * 100]
            return {"total_commits": len(self.commits), "commits": found}
        if found := re.fullmatch(r"repos/o/r/issues/(\d+)/comments\?per_page=100&page=(\d+)", path):
            page = int(found.group(2))
            return self.comments.get(int(found.group(1)), [])[(page - 1) * 100 : page * 100]
        sha = path.split("/commits/")[-1].split("/")[0]
        if path.endswith("/pulls"):
            return self.pulls.get(sha, [])
        if "/check-runs?" in path:
            runs = self.runs.get(sha, [])
            return {"total_count": len(runs), "check_runs": runs}
        if path.endswith("/status"):
            return {"statuses": self.statuses.get(sha, [])}
        return self.open_issues


def commit(sha, parents=1):
    return {"sha": sha, "parents": [{"sha": f"p{n}"} for n in range(parents)]}


def pull(number, merged_as, head, merged=True):
    return {
        "number": number,
        "merge_commit_sha": merged_as,
        "merged_at": "2026-11-27T05:34:17Z" if merged else None,
        "head": {"sha": head},
    }


def check_run(name, conclusion="success", started="2026-11-27T01:00:00Z"):
    return {"name": name, "status": "completed", "conclusion": conclusion, "started_at": started}


def squash(sha, number, head, checks=("lint",)):
    """A commit, its squash-merged PR and that PR's head checks, as the fake's arguments."""
    return commit(sha), {sha: [pull(number, sha, head)]}, {head: [check_run(c) for c in checks]}


def run(github, tmp_path, forced=False, after="bbb2222", required="# comment\nlint\n", config=None):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"forced": forced, "before": "aaa1111", "after": after}))
    checks = tmp_path / "required-checks"
    checks.write_text(required)
    argv = ["--repo", "o/r", "--event", str(event), "--required-checks", str(checks)]
    argv += ["--assignee", "owner", "--run-url", RUN_URL]
    if config is not None:
        (tmp_path / "ralph-config").write_text(config)
        argv += ["--ralph-config", str(tmp_path / "ralph-config")]
    return main(argv, stdin=io.StringIO(), rest=github.rest)


def test_a_push_that_kept_to_the_policy_opens_nothing_and_passes(capsys, tmp_path):
    sha, pulls, runs = squash("bbb2222", 7, "head7")
    github = FakeGitHub([sha], pulls, runs)

    code = run(github, tmp_path)

    assert code == 0
    assert capsys.readouterr().out == "main-audit: aaa1111...bbb2222 kept to the policy.\n"
    assert [call for call in github.calls if call[0] != "GET"] == []


ALARM = (
    "- **every commit on main comes from a merged PR** (ccc3333): This commit was pushed to main "
    "without a PR. Revert it on main and open the change as a PR.\n"
    "\n"
    "Run: https://github.com/o/r/actions/runs/99\n"
)


def test_a_violation_opens_an_issue_assigned_to_the_given_login_and_fails(capsys, tmp_path):
    github = FakeGitHub([commit("ccc3333")])

    code = run(github, tmp_path, after="ccc3333")

    assert code == 1
    issue = {
        "title": "main-audit: a push to main bypassed the policy",
        "body": f"A push to main broke the policy:\n\n{ALARM}",
        "labels[]": "policy-violation",
        "assignees[]": "owner",
    }
    assert github.calls[-1] == ("POST", "repos/o/r/issues", issue)
    assert capsys.readouterr().out == f"{ALARM}\nmain-audit: opened #31 for owner.\n"


def no_pr(sha):
    return (
        f"- **every commit on main comes from a merged PR** ({sha}): This commit was pushed to "
        "main without a PR. Revert it on main and open the change as a PR."
    )


def test_pushed_commits_past_the_first_hundred_are_audited(capsys, tmp_path):
    pushed = [squash(f"s{n}", n, f"h{n}") for n in range(100)]
    commits = [found for found, _, _ in pushed] + [commit("ccc3333")]
    pulls = {sha: prs for _, its, _ in pushed for sha, prs in its.items()}
    runs = {head: checks for _, _, its in pushed for head, checks in its.items()}

    run(FakeGitHub(commits, pulls, runs), tmp_path, after="ccc3333")

    assert capsys.readouterr().out.splitlines()[0] == no_pr("ccc3333")


def test_a_commit_whose_only_pr_is_still_open_has_no_merged_pr(capsys, tmp_path):
    # An open PR's merge_commit_sha is its test merge, not a commit on main.
    pulls = {"ooo7777": [pull(44, "test-merge", "h44", merged=False)]}

    run(FakeGitHub([commit("ooo7777")], pulls), tmp_path, after="ooo7777")

    assert capsys.readouterr().out.splitlines()[0] == no_pr("ooo7777")


def test_of_a_commits_merged_prs_the_one_it_was_merged_as_counts(capsys, tmp_path):
    pulls = {
        "zzz9999": [pull(41, "x", "h41"), pull(42, "zzz9999", "h42")],
        "rrr8888": [pull(43, "zzz9999", "h43")],
    }
    runs = {head: [check_run("lint")] for head in ("h41", "h42", "h43")}
    github = FakeGitHub([commit("zzz9999"), commit("rrr8888")], pulls, runs)

    run(github, tmp_path, after="rrr8888")

    assert capsys.readouterr().out.splitlines()[0] == (
        "- **PRs merge by squash** (rrr8888): #43 was rebase-merged: it merged as zzz9999, not as "
        "this commit. Merge PRs by squash only: turn off merge commits and rebase merging in the "
        "repo's settings, under Pull Requests."
    )


def test_commit_statuses_on_the_prs_head_count_as_checks(capsys, tmp_path):
    found, pulls, runs = squash("zzz9999", 42, "h42")
    statuses = {"h42": [{"context": "ci/legacy", "state": "error"}]}
    github = FakeGitHub([found], pulls, runs, statuses)

    run(github, tmp_path, after="zzz9999", required="lint\nci/legacy\n")

    assert capsys.readouterr().out.splitlines()[0] == (
        "- **PRs merge only with every required check green** (zzz9999): #42 merged with "
        "ci/legacy (error). Fix what those checks found in a new PR, and wait for green before "
        "merging."
    )


def test_a_push_past_what_github_lists_is_a_violation_and_the_listed_commits_are_audited(
    capsys, tmp_path
):
    pushed = [squash(f"s{n}", n, f"h{n}") for n in range(3)]
    commits = [found for found, _, _ in pushed] + [commit("ccc3333")]
    pulls = {sha: prs for _, its, _ in pushed for sha, prs in its.items()}
    runs = {head: checks for _, _, its in pushed for head, checks in its.items()}
    github = FakeGitHub(commits, pulls, runs)
    github.listed = 3

    code = run(github, tmp_path, after="ccc3333")

    assert code == 1
    assert capsys.readouterr().out.splitlines()[:2] == [
        "- **every pushed commit is audited** (ccc3333): the push added 4 commits and GitHub "
        "lists only the first 3. Audit the rest by hand with `git log --first-parent` on main, "
        "then close this issue.",
        "",
    ]


def test_github_refusing_a_call_prints_what_it_said_and_the_fix_and_fails(capsys, tmp_path):
    refused = {"repos/o/r/issues": "HTTP 403: Resource not accessible by integration"}
    github = FakeGitHub([commit("ccc3333")], fail=refused)

    code = run(github, tmp_path, after="ccc3333")

    assert code == 1
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "main-audit: GitHub refused: HTTP 403: Resource not accessible by integration",
        "  The workflow's token needs `issues: write`, and read access to contents, pull "
        "requests, checks and statuses.",
    ]


def test_a_violation_while_one_is_open_comments_on_it_instead(capsys, tmp_path):
    github = FakeGitHub([commit("ccc3333")], open_issues=[{"number": 30}])

    code = run(github, tmp_path, after="ccc3333")

    assert code == 1
    assert github.calls[-2:] == [
        ("GET", "repos/o/r/issues?labels=policy-violation&state=open", None),
        ("POST", "repos/o/r/issues/30/comments", {"body": f"Another push:\n\n{ALARM}"}),
    ]
    assert capsys.readouterr().out == f"{ALARM}\nmain-audit: commented on #30.\n"


def test_a_push_that_created_main_is_not_audited_and_says_why(capsys, tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"forced": False, "before": "0" * 40, "after": "ccc3333"}))
    # The workflow skips reading the required checks for this push, so there is no file.
    argv = ["--repo", "o/r", "--event", str(event), "--required-checks", str(tmp_path / "none")]
    argv += ["--assignee", "owner", "--run-url", RUN_URL]
    github = FakeGitHub([])

    code = main(argv, stdin=io.StringIO(), rest=github.rest)

    assert code == 1
    assert capsys.readouterr().out == (
        "main-audit: this push created main, so there is nothing before it to audit against.\n"
        "  If main was deleted and pushed again, check its history by hand.\n"
    )
    assert github.calls == []


def results(head, rows, login="loop-app[bot]", kind="Bot"):
    """A `## Checks run locally` comment at `head`, as the Ralph app posts it."""
    table = "".join(f"| {name} | {result} |\n" for name, result in rows)
    body = (
        f"## Checks run locally\n\nOn Darwin arm64, at {head}, with devtool 2.71.0.\n\n"
        f"| Check | Result |\n|---|---|\n{table}"
    )
    return {"user": {"login": login, "type": kind}, "body": body}


LOOP_CONFIG = "model = opus\napp_slug = loop-app\n"


def red_squash():
    """PR #7, squash-merged as bbb2222 at head7, whose `lint` run failed: Actions couldn't run."""
    return squash("bbb2222", 7, "head7", checks=())[:2] + (
        {"head7": [check_run("lint", "failure")]},
    )


def test_the_apps_local_results_at_the_merged_head_count_as_its_checks(capsys, tmp_path):
    sha, pulls, runs = red_squash()
    github = FakeGitHub([sha], pulls, runs, comments={7: [results("head7", [("lint", "pass")])]})

    assert run(github, tmp_path, config=LOOP_CONFIG) == 0
    assert capsys.readouterr().out == "main-audit: aaa1111...bbb2222 kept to the policy.\n"


def test_the_apps_newest_results_at_the_head_are_the_ones_that_count(tmp_path):
    sha, pulls, runs = red_squash()
    posted = [results("head7", [("lint", "pass")]), results("head7", [("lint", "fail")])]
    github = FakeGitHub([sha], pulls, runs, comments={7: posted})

    assert run(github, tmp_path, config=LOOP_CONFIG) == 1


@pytest.mark.parametrize(
    "comment",
    [
        results("head7", [("lint", "pass")], login="someone", kind="User"),
        results("head7", [("lint", "pass")], login="other-app[bot]"),
        results("head6", [("lint", "pass")]),
        results("head7", [("lint", "fail")]),
    ],
    ids=["by a person", "by another app", "at another sha", "failed there too"],
)
def test_results_by_another_login_at_another_sha_or_not_passed_dont_count(
    capsys, tmp_path, comment
):
    sha, pulls, runs = red_squash()
    github = FakeGitHub([sha], pulls, runs, comments={7: [comment]})

    assert run(github, tmp_path, config=LOOP_CONFIG) == 1
    assert "#7 merged with lint (failure)" in capsys.readouterr().out


@pytest.mark.parametrize("config", [None, "model = opus\n"], ids=["no config", "no app"])
def test_with_no_ralph_app_no_comment_is_read(tmp_path, config):
    sha, pulls, runs = red_squash()
    github = FakeGitHub([sha], pulls, runs, comments={7: [results("head7", [("lint", "pass")])]})

    assert run(github, tmp_path, config=config) == 1
    assert not [path for _, path, _ in github.calls if "/comments" in path]


def test_a_forced_push_is_reported(capsys, tmp_path):
    sha, pulls, runs = squash("bbb2222", 7, "head7")
    github = FakeGitHub([sha], pulls, runs)

    assert run(github, tmp_path, forced=True) == 1
    assert "main was force-pushed to bbb2222" in capsys.readouterr().out


HELP = (
    "usage: devtool main-audit [-h] --repo REPO --event EVENT --required-checks REQUIRED_CHECKS "
    "--assignee ASSIGNEE --run-url RUN_URL [--ralph-config RALPH_CONFIG]\n"
    "\n"
    "Whether a push to main kept to the policy: squash-merged PRs, required checks green, no "
    "force.\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --repo REPO           owner/name of the repository\n"
    "  --event EVENT         the push event's JSON\n"
    "  --required-checks REQUIRED_CHECKS\n"
    "                        main's .github/required-checks before the push\n"
    "  --assignee ASSIGNEE   who the policy-violation issue is for\n"
    "  --run-url RUN_URL     this run, for the issue to link\n"
    "  --ralph-config RALPH_CONFIG\n"
    "                        main's .ralph/config before the push: its app's local-ci results "
    "count as checks\n"
)


def test_help_names_every_option(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")

    with pytest.raises(SystemExit):
        main(["--help"])

    assert capsys.readouterr().out == HELP


def test_the_apps_newest_results_past_the_first_hundred_comments_are_read(tmp_path):
    sha, pulls, runs = red_squash()
    chatter = [{"user": {"login": "someone", "type": "User"}, "body": "ok"}] * 99
    posted = [results("head7", [("lint", "pass")]), *chatter, results("head7", [("lint", "fail")])]
    github = FakeGitHub([sha], pulls, runs, comments={7: posted})

    assert run(github, tmp_path, config=LOOP_CONFIG) == 1


def test_the_apps_results_on_the_first_page_still_count_when_more_pages_follow(tmp_path):
    sha, pulls, runs = red_squash()
    chatter = [{"user": {"login": "someone", "type": "User"}, "body": "ok"}] * 150
    posted = [results("head7", [("lint", "pass")]), *chatter]
    github = FakeGitHub([sha], pulls, runs, comments={7: posted})

    assert run(github, tmp_path, config=LOOP_CONFIG) == 0
