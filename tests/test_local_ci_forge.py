import io
import json
import subprocess

import pytest

from devtool import local_ci, local_ci_forge, local_ci_run
from devtool.local_ci_forge import GhForge
from devtool.local_ci_review import OffTheDiff
from devtool.local_ci_run import PullRequest
from devtool.merge_when_green import GitHubError


class FakeGh:
    """`gh` as GhForge runs it: each command's output, by the start of its arguments."""

    def __init__(self, outputs, fail=None):
        self.outputs, self.fail = outputs, fail
        self.calls = []
        self.envs = []
        self.options = []  # every keyword but env, for each call

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        self.envs.append(kwargs.get("env"))
        self.options.append({k: v for k, v in kwargs.items() if k != "env"})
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
    assert gh.calls == [
        ["gh", "pr", "view", "7", "--json", "number,headRefOid,baseRefName,author,title,body"],
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        ["gh", "api", "user", "-q", ".login"],
    ]
    assert gh.options == [{"input": None, "capture_output": True, "text": True}] * 3


class FlakyGh(FakeGh):
    """`gh` whose first call meets a GitHub outage."""

    def __call__(self, args, **kwargs):
        if not self.calls:
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 1, "", "HTTP 504: Gateway Timeout\n")
        return super().__call__(args, **kwargs)


def test_ghforge_reads_a_pr_again_after_github_fails_with_a_5xx():
    gh = FlakyGh({"pr view 7": PR_JSON, "repo view": "o/r\n"})
    sleeps = []

    pr = GhForge(run=gh, sleep=sleeps.append).pull(7)

    assert (pr.number, sleeps) == (7, [30])
    assert [args[1:3] for args in gh.calls] == [["pr", "view"], ["pr", "view"], ["repo", "view"]]


def test_in_a_ralph_session_no_one_is_running_it_but_the_app(monkeypatch):
    # The session acts as the app, and GitHub refuses `gh api user` to an installation token.
    monkeypatch.setenv("RALPH_TOKEN_FILE", "/private/token")
    gh = FakeGh({}, fail="Resource not accessible by integration (HTTP 403)")

    assert GhForge(run=gh).viewer() is None
    assert gh.calls == []


def test_ghforge_raises_what_gh_said():
    with pytest.raises(GitHubError, match="no pull requests found"):
        GhForge(run=FakeGh({}, fail="no pull requests found")).pull(7)


def test_ghforge_fetches_files_and_queries_through_gh():
    gh = FakeGh({"api -H": "on: push\n", "api graphql": '{"data": {"viewer": {"login": "o"}}}'})
    forge = GhForge(run=gh)

    assert forge.fetch("o/r", ".github/workflows/x.yml", "v2") == "on: push\n"
    assert forge.query("{viewer{login}}", {}) == {"viewer": {"login": "o"}}
    assert gh.calls[0][-1] == "repos/o/r/contents/.github/workflows/x.yml?ref=v2"
    assert "query={viewer{login}}" in gh.calls[1]


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        (lambda forge: forge.fetch("o/r", ".github/workflows/x.yml", "v2"), "on: push\n"),
        (lambda forge: forge.query("{viewer{login}}", {}), {"viewer": {"login": "o"}}),
    ],
    ids=["fetch", "query"],
)
def test_ghforge_reads_a_file_or_a_query_again_after_github_fails_with_a_5xx(read, expected):
    gh = FlakyGh({"api -H": "on: push\n", "api graphql": '{"data": {"viewer": {"login": "o"}}}'})
    sleeps = []

    assert read(GhForge(run=gh, sleep=sleeps.append)) == expected
    assert (len(gh.calls), sleeps) == (2, [30])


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
    labels = '{"name": "opened-by-owner"}\n{"name": "bug"}\n'
    gh = FakeGh({"api --paginate repos/o/r/issues/7/labels": labels})

    assert GhForge(run=gh).labels("o/r", 7) == ["opened-by-owner", "bug"]
    assert gh.calls[0][-2:] == ["--jq", ".[]"]


def test_local_ci_with_a_pr_number_runs_its_checks_through_github(monkeypatch):
    seen = []
    monkeypatch.setattr(
        local_ci_run,
        "run",
        lambda number, forge, merge, blockers_first: (
            seen.append((number, forge, merge, blockers_first)) or 0
        ),
    )

    assert local_ci.main(["7"]) == 0
    assert local_ci.main(["7", "--merge"]) == 0
    assert [(n, merge, first) for n, _, merge, first in seen] == [
        (7, False, False),
        (7, True, True),
    ]
    assert isinstance(seen[0][1], GhForge)


def test_local_ci_audit_audits_a_commit_on_main_through_github(monkeypatch):
    seen = []
    monkeypatch.setattr(
        local_ci_run, "audit_posted", lambda sha, forge: seen.append((sha, forge)) or 0
    )

    assert local_ci.main(["--audit", "5ca1ab1e"]) == 0
    assert [sha for sha, _ in seen] == ["5ca1ab1e"]
    assert isinstance(seen[0][1], GhForge)


USAGE = "usage: devtool local-ci [-h] [--plan] [--base BASE] [--merge] [--audit SHA] [pr]\n"


def test_local_ci_help_says_what_it_does_and_what_each_option_is_for(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit) as exit_:
        local_ci.main(["--help"])

    assert exit_.value.code == 0
    assert capsys.readouterr().out == (
        f"{USAGE}\nRun a PR's required checks on this machine, as CI runs them, for when Actions "
        "can't.\n\n"
        "positional arguments:\n"
        "  pr           the PR whose checks to run; with none, the branch's\n\n"
        "options:\n"
        "  -h, --help   show this help message and exit\n"
        "  --plan       print each check's command, and stop\n"
        "  --base BASE  --plan's ref to read the checks from (origin/HEAD)\n"
        "  --merge      merge the PR, as merge-when-green would, if green\n"
        "  --audit SHA  audit a commit on main that a PR merged as, from the results posted at "
        "its head\n"
    )


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (["7", "--audit", "5ca1ab1e"], "--audit audits a commit on main: drop the 7"),
        (["--audit", "5ca1ab1e", "--merge"], "--audit audits a commit on main: drop --merge"),
        (["--audit", "5ca1ab1e", "--plan"], "--audit audits a commit on main: drop --plan"),
        (["--audit", "5ca1ab1e", "--base", "x"], "--audit audits a commit on main: drop --base"),
    ],
)
def test_local_ci_audit_takes_no_pr_merge_or_plan(argv, error, capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit):
        local_ci.main(argv)

    assert capsys.readouterr().err == f"{USAGE}devtool local-ci: error: {error}\n"


SHA = "5ca1ab1e" * 5


def pulls(*prs):
    """`commits/<sha>/pulls` as GitHub answers it: every PR the commit belongs to."""
    return json.dumps([{"number": n, "merge_commit_sha": merged} for n, merged in prs])


@pytest.mark.parametrize("given", [SHA, SHA[:7]])
def test_ghforge_finds_the_pr_that_merged_as_the_commit(given):
    reply = pulls((11, None), (12, "d" * 40), (13, SHA))
    gh = FakeGh({"repo view": "o/r\n", f"api repos/o/r/commits/{given}/pulls": reply})

    assert GhForge(run=gh).merged_pr(given) == (13, SHA)
    assert gh.calls[0] == ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]


def test_ghforge_finds_no_pr_for_a_commit_its_prs_didnt_merge_as():
    # A rebase merge lists the PR on each of its commits, but merges as the last one only.
    reply = pulls((12, "d" * 40))
    gh = FakeGh({"repo view": "o/r\n", f"api repos/o/r/commits/{SHA}/pulls": reply})

    assert GhForge(run=gh).merged_pr(SHA) is None


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (["--merge"], "--merge merges a PR: give its number"),
        (["7", "--plan"], "--plan prints the plan for --base, not a PR's: drop the 7"),
        (["7", "--base", "release"], "--base is for --plan: a PR's checks come from its own base"),
        (["--plan", "--merge"], "--merge merges a PR: give its number instead of --plan"),
    ],
)
def test_arguments_that_dont_go_together_run_nothing_and_exit_2(argv, error, capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit) as exit_:
        local_ci.main(argv)

    assert exit_.value.code == 2
    assert capsys.readouterr().err == f"{USAGE}devtool local-ci: error: {error}\n"


def test_a_gh_call_that_fails_names_the_command():
    with pytest.raises(GitHubError, match="^gh api user -q .login: no access$"):
        GhForge(run=FakeGh({}, fail="no access")).viewer()


def test_a_pr_github_cant_read_fails_with_its_message(monkeypatch, capsys):
    monkeypatch.setattr(
        local_ci_forge, "GhForge", lambda: GhForge(run=FakeGh({}, fail="not found"))
    )

    assert local_ci.main(["7"]) == 1
    assert capsys.readouterr().out == (
        "Can't run PR #7's checks: gh pr view 7 --json "
        "number,headRefOid,baseRefName,author,title,body: not found\n"
    )


KEY = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"


class AppGh(FakeGh):
    """`gh`, plus the `security` and `openssl` the app's token is minted with."""

    def __init__(self, outputs, missing=None):
        super().__init__(outputs)
        self.missing = missing  # a program that isn't installed

    def __call__(self, args, **kwargs):
        if args[0] == self.missing:
            raise FileNotFoundError(2, "No such file or directory", args[0])
        if args[0] == "security":
            return subprocess.CompletedProcess(args, 0, KEY.encode().hex() + "\n", "")
        if args[0] == "openssl":
            return subprocess.CompletedProcess(args, 0, b"signature", b"")
        return super().__call__(args, **kwargs)


def token_endpoint(request):
    return io.BytesIO(json.dumps({"token": "ghs_app"}).encode())


@pytest.fixture
def caller_repo(tmp_path):
    (tmp_path / ".ralph").mkdir()
    (tmp_path / ".ralph" / "config").write_text("app_id=12\ninstallation_id=34\napp_slug=a\n")
    return tmp_path


def test_ghforge_posts_a_comment_with_the_token_github_gave_the_app(caller_repo):
    gh = AppGh({"api repos/o/r/issues/7/comments": "{}"})
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    forge.ready_to_comment()
    forge.comment("o/r", 7, "## Checks run locally\n")

    [call] = [args for args in gh.calls if args[0] == "gh"]
    assert call == [
        "gh",
        "api",
        "repos/o/r/issues/7/comments",
        "-f",
        "body=## Checks run locally\n",
    ]
    assert gh.envs[-1]["GH_TOKEN"] == "ghs_app"


def test_ghforge_without_the_apps_config_says_local_ci_cant_start(tmp_path):
    forge = GhForge(run=AppGh({}), urlopen=token_endpoint, root=tmp_path)

    with pytest.raises(GitHubError) as raised:
        forge.ready_to_comment()

    assert str(raised.value).startswith(
        f"devtool local-ci can't start: {tmp_path}/.ralph/config is missing."
    )


def test_ghforge_outside_a_git_repo_says_to_run_from_the_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # not a git repo

    with pytest.raises(GitHubError, match=r"^devtool local-ci can't start: .* isn't in a git repo"):
        GhForge(run=AppGh({}), urlopen=token_endpoint).ready_to_comment()


def test_ghforge_inside_the_callers_checkout_posts_with_its_apps_token(caller_repo, monkeypatch):
    subprocess.run(["git", "init", "-q", str(caller_repo)], check=True)
    (caller_repo / "sub").mkdir()
    monkeypatch.chdir(caller_repo / "sub")
    asked = []

    def endpoint(request):
        asked.append(request.full_url)
        return token_endpoint(request)

    gh = AppGh({"api repos/o/r/issues/7/comments": "{}"})
    GhForge(run=gh, urlopen=endpoint).comment("o/r", 7, "## Checks run locally\n")

    assert asked == ["https://api.github.com/app/installations/34/access_tokens"]
    assert gh.envs[-1]["GH_TOKEN"] == "ghs_app"


@pytest.mark.parametrize("missing", ["security", "openssl"])
def test_ghforge_says_which_program_it_couldnt_run_for_the_token_and_the_fix(caller_repo, missing):
    forge = GhForge(run=AppGh({}, missing=missing), urlopen=token_endpoint, root=caller_repo)

    with pytest.raises(GitHubError) as raised:
        forge.ready_to_comment()

    assert str(raised.value) == (
        f"devtool local-ci can't get the app's token: [Errno 2] No such file or directory: "
        f"'{missing}'. The app's key is read from the macOS login keychain with `security` and "
        "signed with `openssl`: both must be on the PATH."
    )


def gh_calls(gh):
    return [args for args in gh.calls if args[0] == "gh"]


def test_ghforge_posts_an_inline_comment_on_the_new_side_of_its_line(caller_repo):
    gh = AppGh({"api repos/o/r/pulls/7/comments": "{}"})
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    forge.inline_comment("o/r", 7, "abc1234", "a.py", 3, "[Spec] hard: x")

    assert gh_calls(gh) == [
        [
            "gh",
            "api",
            "repos/o/r/pulls/7/comments",
            "-f",
            "commit_id=abc1234",
            "-f",
            "path=a.py",
            "-F",
            "line=3",
            "-f",
            "side=RIGHT",
            "-f",
            "body=[Spec] hard: x",
        ]
    ]
    assert gh.envs[-1]["GH_TOKEN"] == "ghs_app"


def test_ghforge_posts_a_file_comment(caller_repo):
    gh = AppGh({"api repos/o/r/pulls/7/comments": "{}"})
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    forge.file_comment("o/r", 7, "abc1234", "a.py", "Line 9: x")

    assert gh_calls(gh) == [
        [
            "gh",
            "api",
            "repos/o/r/pulls/7/comments",
            "-f",
            "commit_id=abc1234",
            "-f",
            "path=a.py",
            "-f",
            "subject_type=file",
            "-f",
            "body=Line 9: x",
        ]
    ]
    assert gh.envs[-1]["GH_TOKEN"] == "ghs_app"


class RefusingGh(AppGh):
    """`gh` refusing every API call with `error`."""

    def __init__(self, error):
        super().__init__({})
        self.error = error

    def __call__(self, args, **kwargs):
        if args[0] == "gh":
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 1, "", self.error)
        return super().__call__(args, **kwargs)


def test_a_line_github_cant_place_a_comment_on_is_off_the_diff(caller_repo):
    gh = RefusingGh("gh: Validation Failed (HTTP 422)")
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    with pytest.raises(OffTheDiff, match=r"Validation Failed \(HTTP 422\)"):
        forge.inline_comment("o/r", 7, "abc1234", "a.py", 99, "x")


def test_a_finding_that_quotes_a_422_is_refused_as_what_github_said(caller_repo):
    gh = RefusingGh("gh: Resource not accessible by integration (HTTP 403)")
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    with pytest.raises(GitHubError) as raised:
        forge.inline_comment("o/r", 7, "abc1234", "a.py", 1, "Maps (HTTP 422) to OffTheDiff")

    assert not isinstance(raised.value, OffTheDiff)


def test_any_other_refusal_of_an_inline_comment_is_a_github_error(caller_repo):
    gh = RefusingGh("gh: Resource not accessible by integration (HTTP 403)")
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    with pytest.raises(GitHubError) as raised:
        forge.inline_comment("o/r", 7, "abc1234", "a.py", 1, "x")

    assert not isinstance(raised.value, OffTheDiff)
    assert "(HTTP 403)" in str(raised.value)


def test_ghforge_merges_and_updates_a_branch_as_the_app(caller_repo):
    gh = AppGh({"api -X PUT": '{"sha": "5ca1ab1e"}'})
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    assert forge.merge("o/r", 7, "t (#7)", "b", "abc1234") == "5ca1ab1e"
    forge.update_branch("o/r", 7, "abc1234")

    merge, update = [args for args in gh.calls if args[0] == "gh"]
    assert merge == [
        "gh", "api", "-X", "PUT", "repos/o/r/pulls/7/merge",
        "-f", "merge_method=squash", "-f", "commit_title=t (#7)", "-f", "commit_message=b",
        "-f", "sha=abc1234",
    ]  # fmt: skip
    assert update == [
        "gh", "api", "-X", "PUT", "repos/o/r/pulls/7/update-branch",
        "-f", "expected_head_sha=abc1234",
    ]  # fmt: skip
    assert [env["GH_TOKEN"] for env in gh.envs if env] == ["ghs_app", "ghs_app"]


class FlakyAppGh(AppGh):
    """`gh` as the app, whose first call meets a GitHub outage."""

    def __call__(self, args, **kwargs):
        if args[0] == "gh" and not self.calls:
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502: Bad Gateway\n")
        return super().__call__(args, **kwargs)


def test_ghforge_merges_again_after_github_fails_with_a_5xx(caller_repo):
    gh = FlakyAppGh({"api -X PUT": '{"sha": "5ca1ab1e"}'})
    sleeps = []
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo, sleep=sleeps.append)

    assert forge.merge("o/r", 7, "t (#7)", "b", "abc1234") == "5ca1ab1e"
    assert (len(gh.calls), sleeps) == (2, [30])


def test_ghforge_reads_the_pr_as_merge_when_green_would():
    node = {
        "number": 7,
        "title": "t",
        "body": "b",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "headRefOid": "abc1234",
        "baseRefName": "main",
        "labels": {"nodes": [{"name": "merge-when-green"}]},
        "comments": {"nodes": [{"body": "## Retro notes"}]},
        "commits": {"nodes": [{"commit": {"committedDate": "2026-12-05T00:00:00Z",
                                          "statusCheckRollup": None}}]},
        "reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
    }  # fmt: skip
    runs = [{"name": "build", "status": "completed", "conclusion": "failure", "started_at": "t"}]
    gh = FakeGh(
        {
            "api graphql": json.dumps({"data": {"repository": {"pullRequest": node}}}),
            "api -X GET repos/o/r/compare/main...abc1234": json.dumps({"behind_by": 2}),
            "api -X GET repos/o/r/commits/abc1234/check-runs": json.dumps(
                {"total_count": 1, "check_runs": runs}
            ),
        }
    )

    seen = GhForge(run=gh).merge_view("o/r", 7)

    assert (seen.head_sha, seen.labels, seen.behind) == ("abc1234", ["merge-when-green"], True)
    assert (seen.checks, seen.blocking_threads, seen.comments) == (
        {"build": "FAILURE"},
        0,
        ["## Retro notes"],
    )
    assert gh.calls[0][-6:] == ["-f", "owner=o", "-f", "name=r", "-F", "number=7"]
    assert f"query={local_ci_run.MERGE_VIEW_QUERY}" in gh.calls[0]


def test_ghforge_counts_a_commits_parents(caller_repo):
    gh = AppGh({"api repos/o/r/commits/5ca1ab1e": "2\n"})

    assert GhForge(run=gh, root=caller_repo).parents("o/r", "5ca1ab1e") == 2
    assert gh.calls == [["gh", "api", "repos/o/r/commits/5ca1ab1e", "--jq", ".parents | length"]]


def test_ghforge_comments_on_a_commit_as_the_app(caller_repo):
    gh = AppGh({"api -X POST": "{}"})
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    forge.commit_comment("o/r", "5ca1ab1e", "## Audit run locally\n")

    [call] = [args for args in gh.calls if args[0] == "gh"]
    assert call == [
        "gh", "api", "-X", "POST", "repos/o/r/commits/5ca1ab1e/comments",
        "-f", "body=## Audit run locally\n",
    ]  # fmt: skip
    assert gh.envs[-1]["GH_TOKEN"] == "ghs_app"


def test_ghforge_raises_the_alarm_as_the_app_for_whoever_runs_it(caller_repo, capsys):
    gh = AppGh(
        {
            "api user": "owner\n",
            "api -X GET repos/o/r/issues?labels=policy-violation": "[]",
            "api -X POST repos/o/r/issues": '{"number": 12}',
        }
    )
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    forge.raise_alarm("o/r", "- **PRs merge by squash** (5ca1ab1e): ...")

    opened = [args for args in gh.calls if args[3:5] == ["POST", "repos/o/r/issues"]]
    assert "assignees[]=owner" in opened[0]
    assert any("- **PRs merge by squash** (5ca1ab1e): ..." in arg for arg in opened[0])
    assert gh.envs[-1]["GH_TOKEN"] == "ghs_app"
    assert capsys.readouterr().out == "main-audit: opened #12 for owner.\n"


def test_in_a_ralph_session_the_alarm_is_raised_with_no_assignee(caller_repo, capsys, monkeypatch):
    monkeypatch.setenv("RALPH_TOKEN_FILE", "/private/token")
    gh = AppGh(
        {
            "api -X GET repos/o/r/issues?labels=policy-violation": "[]",
            "api -X POST repos/o/r/issues": '{"number": 12}',
        }
    )
    forge = GhForge(run=gh, urlopen=token_endpoint, root=caller_repo)

    forge.raise_alarm("o/r", "- **PRs merge by squash** (5ca1ab1e): ...")

    opened = [args for args in gh.calls if args[3:5] == ["POST", "repos/o/r/issues"]]
    assert not any(arg.startswith("assignees[]") for arg in opened[0])
    assert capsys.readouterr().out == "main-audit: opened #12.\n"


def results_body(head, result):
    return (
        f"## Checks run locally\n\nOn Darwin arm64, at {head}, with devtool 2.35.0.\n\n"
        f"| Check | Result |\n|---|---|\n| build | {result} |\n| claude / review | pass |\n"
    )


def test_ghforge_reads_the_apps_newest_results_at_the_head():
    head, older = "a" * 40, "b" * 40
    comments = [
        {"user": {"login": "loop-app[bot]", "type": "Bot"}, "body": results_body(head, "fail")},
        {"user": {"login": "loop-app[bot]", "type": "Bot"}, "body": results_body(head, "pass")},
        {"user": {"login": "loop-app[bot]", "type": "Bot"}, "body": results_body(older, "fail")},
        {"user": {"login": "someone", "type": "User"}, "body": results_body(head, "fail")},
        {"user": {"login": "loop-app[bot]", "type": "User"}, "body": results_body(head, "fail")},
        {"user": {"login": "loop-app[bot]", "type": "Bot"}, "body": "## Retro notes\n"},
    ]
    gh = FakeGh(
        {
            "api --paginate repos/o/r/issues/7/comments": "".join(
                json.dumps(c) + "\n" for c in comments
            )
        }
    )

    posted = GhForge(run=gh).posted_results("o/r", 7, head, "loop-app[bot]")

    assert posted == [("build", "pass"), ("claude / review", "pass")]
    assert gh.calls[0][-2:] == ["--jq", ".[]"]
    assert GhForge(run=gh).posted_results("o/r", 7, "c" * 40, "loop-app[bot]") is None


def test_an_audit_github_cant_read_fails_with_its_message(monkeypatch, capsys):
    monkeypatch.setattr(
        local_ci_forge, "GhForge", lambda: GhForge(run=FakeGh({}, fail="no access"))
    )

    assert local_ci.main(["--audit", "5ca1ab1e"]) == 1
    assert capsys.readouterr().out == (
        "Can't audit 5ca1ab1: gh repo view --json nameWithOwner -q .nameWithOwner: no access\n"
    )


def test_ghforge_lists_every_pr_a_commit_is_in():
    gh = FakeGh({"repo view": "o/r\n", f"api repos/o/r/commits/{SHA}/pulls": "3\n7\n"})

    assert GhForge(run=gh).pr_numbers(SHA) == {3, 7}
    assert gh.calls[0] == ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]
    assert gh.calls[-1][-2:] == ["--jq", ".[].number"]


APPLE_GIT = "git version 2.39.5 (Apple Git-154)\n"


@pytest.mark.parametrize("argv", [["7"], ["7", "--merge"]])
def test_local_ci_refuses_a_git_too_old_to_read_the_bases_attributes(monkeypatch, capsys, argv):
    ran = []
    monkeypatch.setattr(local_ci, "git_version", lambda: APPLE_GIT)
    monkeypatch.setattr(local_ci_run, "run", lambda *a, **k: ran.append(a) or 0)
    monkeypatch.setattr(local_ci_run, "audit_posted", lambda *a: ran.append(a) or 0)

    assert local_ci.main(argv) == 1
    assert ran == []
    assert capsys.readouterr().out == (
        "local-ci needs git 2.41 or newer, to read .gitattributes from the PR's base; this is "
        "git version 2.39.5 (Apple Git-154). Install a newer git, such as Homebrew's, and put it "
        "first on PATH.\n"
    )


@pytest.mark.parametrize("version", ["git version 2.41.0\n", "git version 3.0.1\n"])
def test_local_ci_runs_on_git_2_41_or_newer(monkeypatch, version):
    monkeypatch.setattr(local_ci, "git_version", lambda: version)
    monkeypatch.setattr(local_ci_run, "run", lambda number, forge, merge, blockers_first: 0)

    assert local_ci.main(["7"]) == 0


def test_the_git_version_is_gits_own_answer():
    assert local_ci.git_version().startswith("git version ")


def test_a_git_version_it_cant_read_isnt_refused():
    assert local_ci.too_old("git version (custom build)") is None


def test_an_audit_runs_no_diff_so_any_git_will_do(monkeypatch):
    monkeypatch.setattr(local_ci, "git_version", lambda: APPLE_GIT)
    monkeypatch.setattr(local_ci_run, "audit_posted", lambda sha, forge: 0)

    assert local_ci.main(["--audit", "5ca1ab1e"]) == 0


def test_with_no_pr_it_checks_the_branch(monkeypatch):
    ran = []
    monkeypatch.setattr(local_ci, "too_old", lambda version: None)
    monkeypatch.setattr("devtool.local_ci_run.run_branch", lambda forge: ran.append(forge) or 0)

    assert local_ci.main([]) == 0
    assert [type(forge).__name__ for forge in ran] == ["GhForge"]
