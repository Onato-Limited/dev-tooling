import json
import subprocess

import pytest

from devtool import local_ci, local_ci_run
from devtool.local_ci_run import GhForge, PullRequest
from devtool.merge_when_green import GitHubError
from devtool.ralph_config import ConfigError


class FakeGh:
    """`gh` as GhForge runs it: each command's output, by the start of its arguments."""

    def __init__(self, outputs, fail=None):
        self.outputs, self.fail = outputs, fail
        self.calls = []
        self.envs = []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        self.envs.append(kwargs.get("env"))
        if self.fail:
            return subprocess.CompletedProcess(args, 1, "", self.fail)
        key = next(k for k in self.outputs if " ".join(args[1:]).startswith(k))
        return subprocess.CompletedProcess(args, 0, self.outputs[key], "")


PR_JSON = json.dumps(
    {
        "number": 7,
        "headRefOid": "abc1234",
        "baseRefName": "main",
        "author": {"login": "app/loop-app"},
        "title": "t",
        "body": "b",
    }
)


def test_ghforge_reads_the_pr_its_repository_and_who_is_running_it_through_gh():
    gh = FakeGh({"pr view 7": PR_JSON, "repo view": "o/r\n", "api user": "owner\n"})
    forge = GhForge(run=gh)

    assert forge.pull(7) == PullRequest(7, "o/r", "abc1234", "main", "app/loop-app", "t", "b")
    assert forge.viewer() == "owner"


def test_ghforge_raises_what_gh_said():
    with pytest.raises(GitHubError, match="no pull requests found"):
        GhForge(run=FakeGh({}, fail="no pull requests found")).pull(7)


def test_ghforge_fetches_files_and_queries_through_gh():
    gh = FakeGh({"api -H": "on: push\n", "api graphql": '{"data": {"viewer": {"login": "o"}}}'})
    forge = GhForge(run=gh)

    assert forge.fetch("o/r", ".github/workflows/x.yml", "v2") == "on: push\n"
    assert forge.query("{viewer{login}}", {}) == {"viewer": {"login": "o"}}
    assert [call[:2] for call in gh.calls] == [["gh", "api"], ["gh", "api"]]


def test_ghforge_reads_every_page_of_the_prs_reviews():
    # `--paginate --jq '.[]'` prints one review per line, across pages.
    # gh's encoder leaves U+2028 raw inside a string, where only "\n" ends a review.
    first = {"user": {"login": "a"}, "state": "COMMENTED", "body": "pasted text"}
    second = {"user": {"login": "b"}, "state": "APPROVED"}
    lines = [json.dumps(review, ensure_ascii=False) for review in (first, second)]
    gh = FakeGh({"api --paginate repos/o/r/pulls/7/reviews": "\n".join(lines) + "\n"})

    assert GhForge(run=gh).reviews("o/r", 7) == [first, second]
    assert gh.calls[0][-2:] == ["--jq", ".[]"]


def test_ghforge_reads_every_page_of_the_prs_labels():
    gh = FakeGh({"api --paginate repos/o/r/issues/7/labels": "opened-by-owner\nbug\n"})

    assert GhForge(run=gh).labels("o/r", 7) == ["opened-by-owner", "bug"]
    assert gh.calls[0][-2:] == ["--jq", ".[].name"]


def test_local_ci_with_a_pr_number_runs_its_checks_through_github(monkeypatch):
    seen = []
    monkeypatch.setattr(
        local_ci_run, "run", lambda number, forge: seen.append((number, forge)) or 0
    )

    assert local_ci.main(["7"]) == 0
    assert seen[0][0] == 7
    assert isinstance(seen[0][1], GhForge)


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        ([], "give a PR number to run its checks, or --plan"),
        (["7", "--plan"], "--plan prints the plan for --base, not a PR's: drop the 7"),
        (["7", "--base", "release"], "--base is for --plan: a PR's checks come from its own base"),
    ],
)
def test_arguments_that_dont_go_together_run_nothing_and_exit_2(argv, error, capsys):
    with pytest.raises(SystemExit) as exit_:
        local_ci.main(argv)

    assert exit_.value.code == 2
    assert error in capsys.readouterr().err


def test_a_gh_call_that_fails_names_the_command():
    with pytest.raises(GitHubError, match="^gh api user: no access$"):
        GhForge(run=FakeGh({}, fail="no access")).viewer()


def test_a_pr_github_cant_read_fails_with_its_message(monkeypatch, capsys):
    monkeypatch.setattr(local_ci_run, "GhForge", lambda: GhForge(run=FakeGh({}, fail="not found")))

    assert local_ci.main(["7"]) == 1
    assert capsys.readouterr().out == "Can't run PR #7's checks: gh pr view: not found\n"


def test_ghforge_posts_a_comment_as_the_app_with_its_token():
    gh = FakeGh({"api repos/o/r/issues/7/comments": "{}"})
    forge = GhForge(run=gh, app_token=lambda: "ghs_app")

    forge.comment("o/r", 7, "## Checks run locally\n")

    assert gh.calls == [
        ["gh", "api", "repos/o/r/issues/7/comments", "-f", "body=## Checks run locally\n"]
    ]
    assert gh.envs[0]["GH_TOKEN"] == "ghs_app"


def test_ghforge_says_why_it_cant_get_the_apps_token():
    def no_token():
        raise ConfigError("devtool local-ci can't start: .ralph/config is missing.")

    with pytest.raises(GitHubError, match=r"\.ralph/config is missing"):
        GhForge(run=FakeGh({}), app_token=no_token).comment("o/r", 7, "x")
