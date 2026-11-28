import json

import pytest

from devtool.main_alarm import main
from devtool.merge_when_green import GitHubError

RUN = "https://github.com/o/r/actions/runs/42"


class FakeGitHub:
    """GitHub as main-alarm reads it: the open policy-violation issues."""

    def __init__(self, open_issues=(), fail=None):
        self.open_issues = list(open_issues)
        self.fail = fail or {}
        self.calls = []

    def rest(self, method, path, fields=None):
        self.calls.append((method, path, fields))
        if path in self.fail:
            raise GitHubError(self.fail[path])
        if method == "POST":
            return {"number": 31}
        return self.open_issues


def finished(conclusion="failure", branch="main", event="push", head_repo="o/r"):
    return {
        "workflow_run": {
            "name": "build",
            "conclusion": conclusion,
            "head_branch": branch,
            "head_sha": "abc1234",
            "event": event,
            "html_url": RUN,
            "head_repository": {"full_name": head_repo},
        },
        "repository": {"full_name": "o/r", "default_branch": "main"},
    }


def run(github, tmp_path, event):
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event))
    return main(["--repo", "o/r", "--event", str(path), "--assignee", "owner"], rest=github.rest)


ALARM = "`build` ended `failure` on main at abc1234.\n\nRun: " + RUN + "\n"


def test_a_failure_on_main_opens_an_issue_assigned_to_the_given_login(capsys, tmp_path):
    github = FakeGitHub()

    code = run(github, tmp_path, finished())

    assert code == 0
    issue = {
        "title": "main-alarm: a workflow failed on main",
        "body": f"A workflow failed on main:\n\n{ALARM}",
        "labels[]": "policy-violation",
        "assignees[]": "owner",
    }
    assert github.calls == [
        ("GET", "repos/o/r/issues?labels=policy-violation&state=open", None),
        ("POST", "repos/o/r/issues", issue),
    ]
    assert capsys.readouterr().out == f"{ALARM}\nmain-alarm: opened #31 for owner.\n"


def test_a_failure_while_a_policy_violation_is_open_comments_on_it(capsys, tmp_path):
    github = FakeGitHub(open_issues=[{"number": 30}])

    run(github, tmp_path, finished())

    assert github.calls[-1] == (
        "POST",
        "repos/o/r/issues/30/comments",
        {"body": f"Another failure:\n\n{ALARM}"},
    )
    assert capsys.readouterr().out.endswith("main-alarm: commented on #30.\n")


def test_a_timed_out_run_raises_the_alarm_too(tmp_path):
    github = FakeGitHub()

    run(github, tmp_path, finished(conclusion="timed_out"))

    assert "`build` ended `timed_out`" in github.calls[-1][2]["body"]


@pytest.mark.parametrize("conclusion", ["success", "cancelled", "skipped", "neutral"])
def test_a_run_that_did_not_fail_raises_nothing(capsys, tmp_path, conclusion):
    github = FakeGitHub()

    code = run(github, tmp_path, finished(conclusion=conclusion))

    assert code == 0
    assert github.calls == []
    assert capsys.readouterr().out == f"main-alarm: `build` ended `{conclusion}`; no alarm.\n"


def test_a_failure_on_another_branch_raises_nothing(capsys, tmp_path):
    github = FakeGitHub()

    run(github, tmp_path, finished(branch="topic"))

    assert github.calls == []
    assert capsys.readouterr().out == "main-alarm: `build` ran on topic, not main; no alarm.\n"


def test_a_forks_branch_named_main_raises_nothing(capsys, tmp_path):
    github = FakeGitHub()

    run(github, tmp_path, finished(event="pull_request", head_repo="someone/r"))

    assert github.calls == []
    assert capsys.readouterr().out == "main-alarm: `build` ran on someone/r's main; no alarm.\n"


@pytest.mark.parametrize("event", ["pull_request", "pull_request_target"])
def test_a_pull_request_run_raises_nothing(capsys, tmp_path, event):
    github = FakeGitHub()

    run(github, tmp_path, finished(event=event))

    assert github.calls == []
    assert capsys.readouterr().out == (
        f"main-alarm: `build` ran for a {event} event, not on main itself; no alarm.\n"
    )


def test_github_refusing_prints_what_it_said_and_the_fix_and_fails(capsys, tmp_path):
    refused = {"repos/o/r/issues": "HTTP 403: Resource not accessible by integration"}
    github = FakeGitHub(fail=refused)

    code = run(github, tmp_path, finished())

    assert code == 1
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "main-alarm: GitHub refused: HTTP 403: Resource not accessible by integration",
        "  The workflow's token needs `issues: write` and `contents: read`.",
    ]
