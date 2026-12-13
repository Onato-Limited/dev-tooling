import os
import socket
import subprocess

import pytest

from devtool.gh import GitHubError, fetch, graphql, paginate, rest, runner


class Replies:
    """A fake `subprocess.run` that answers each `gh` call with the next result."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0

    def __call__(self, args, **kwargs):
        self.calls += 1
        returncode, out = self.results.pop(0)
        stdout, stderr = (out, "") if returncode == 0 else ("", out)
        return subprocess.CompletedProcess(args, returncode, stdout, stderr)


GATEWAY_TIMEOUT = (1, "HTTP 504: Gateway Timeout (https://api.github.com/graphql)\n")


def test_a_5xx_is_retried_after_the_backoff_and_the_call_carries_on():
    process = Replies(GATEWAY_TIMEOUT, (0, "ok\n"))
    sleeps, said = [], []

    output = runner(process, sleeps.append, said.append)(["api", "graphql"], None)

    assert (output, process.calls, sleeps) == ("ok\n", 2, [30])
    assert said == ["gh api graphql failed with HTTP 504; retrying in 30 s (1 of 5)"]


def test_a_5xx_six_times_gives_up_after_five_retries():
    process = Replies(*[GATEWAY_TIMEOUT] * 6)
    sleeps = []

    with pytest.raises(GitHubError) as error:
        runner(process, sleeps.append)(["api", "graphql"], None)

    assert sleeps == [30, 60, 120, 240, 480]
    assert str(error.value) == (
        "gh api graphql: HTTP 504: Gateway Timeout (https://api.github.com/graphql) "
        "(gave up after 5 retries)"
    )


def test_a_4xx_fails_at_once_with_no_retry():
    process = Replies((1, "HTTP 404: Not Found\n"), (0, "ok\n"))
    sleeps = []

    with pytest.raises(GitHubError) as error:
        runner(process, sleeps.append)(["api", "repos/o/r"], None)

    assert (process.calls, sleeps) == (1, [])
    assert str(error.value) == "gh api repos/o/r: HTTP 404: Not Found"


def test_without_a_sleep_a_5xx_fails_at_once():
    process = Replies(GATEWAY_TIMEOUT)

    with pytest.raises(GitHubError):
        runner(process)(["api", "graphql"], None)

    assert process.calls == 1


TIMED_OUT = (
    1,
    'Post "https://api.github.com/graphql": read tcp 10.0.0.2:50000->140.82.112.6:443: '
    "read: operation timed out\n",
)


def test_a_transport_failure_is_retried_after_the_backoff_and_the_call_carries_on():
    process = Replies(TIMED_OUT, (0, "ok\n"))
    sleeps, said = [], []

    output = runner(process, sleeps.append, said.append)(["api", "graphql"], None)

    assert (output, process.calls, sleeps) == ("ok\n", 2, [30])
    assert said == ["gh api graphql failed with operation timed out; retrying in 30 s (1 of 5)"]


@pytest.mark.parametrize(
    "error",
    [
        "read: operation timed out",
        "dial tcp: i/o timeout",
        "read: connection reset by peer",
        "dial tcp 140.82.112.6:443: connect: connection refused",
        "dial tcp: lookup api.github.com: no such host",
        "net/http: TLS handshake timeout",
        'Post "https://api.github.com/graphql": unexpected EOF',
    ],
)
def test_each_transport_failure_is_retried(error):
    process = Replies((1, f"{error}\n"), (0, "ok\n"))

    assert runner(process, [].append)(["api", "graphql"], None) == "ok\n"


def test_six_transport_failures_give_up_after_five_retries():
    process = Replies(*[TIMED_OUT] * 6)

    with pytest.raises(GitHubError) as error:
        runner(process, [].append)(["api", "graphql"], None)

    assert str(error.value).endswith("read: operation timed out (gave up after 5 retries)")


class FakeSubprocess:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.result = subprocess.CompletedProcess([], returncode, stdout, stderr)
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


def test_the_runner_sends_stdin_to_gh_and_returns_its_output():
    process = FakeSubprocess(stdout="ok\n")

    output = runner(process)(["issue", "comment", "7"], "body")

    assert output == "ok\n"
    args, kwargs = process.calls[0]
    assert args == ["gh", "issue", "comment", "7"]
    assert kwargs == {"input": "body", "capture_output": True, "text": True}


def test_the_runner_raises_the_command_and_its_error_when_gh_fails():
    process = FakeSubprocess(returncode=1, stderr="HTTP 401: Bad credentials\n")

    with pytest.raises(GitHubError) as error:
        runner(process)(["api", "graphql"], None)

    assert str(error.value) == "gh api graphql: HTTP 401: Bad credentials"
    assert error.value.said == "HTTP 401: Bad credentials"


def test_an_error_gh_didnt_write_holds_nothing_gh_said():
    assert GitHubError("can't get the app's token").said == ""


def test_the_runner_errors_shorten_a_multi_line_query_to_its_name():
    process = FakeSubprocess(returncode=1, stderr="HTTP 502\n")

    with pytest.raises(GitHubError) as error:
        runner(process)(["api", "graphql", "-f", "query=\nquery {\n}\n", "-F", "n=1"], None)

    assert str(error.value) == "gh api graphql -f query=… -F n=1: HTTP 502"


def test_tests_cannot_reach_github():
    with pytest.raises(RuntimeError, match="tests must not touch the network"):
        runner(subprocess.run)(["--version"], None)
    with pytest.raises(RuntimeError, match="tests must not touch the network"):
        socket.create_connection(("api.github.com", 443))


def test_a_call_with_a_token_runs_gh_as_its_holder_and_leaves_the_environment_alone(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghp_whoever_runs_it")
    process = FakeSubprocess(stdout="ok\n")

    runner(process, token="ghs_app")(["api", "user"], None)

    env = process.calls[0][1]["env"]
    assert (env["GH_TOKEN"], env["PATH"]) == ("ghs_app", os.environ["PATH"])
    assert os.environ["GH_TOKEN"] == "ghp_whoever_runs_it"


class Answers:
    """A fake `Run`: records each call and answers it with `output`."""

    def __init__(self, output):
        self.output = output
        self.calls = []

    def __call__(self, args, stdin=None):
        self.calls.append(args)
        return self.output


def test_a_paginated_listing_is_one_parsed_item_per_json_line_across_pages():
    # `gh --paginate --jq '.[]'` writes each item of each page on its own line.
    run = Answers('{"id": 1}\n{"id": 2}\n{"id": 3}\n')

    assert paginate(run, "repos/o/r/issues/7/comments") == [{"id": 1}, {"id": 2}, {"id": 3}]
    assert run.calls == [["api", "--paginate", "repos/o/r/issues/7/comments", "--jq", ".[]"]]


def test_a_listed_item_holding_a_line_separator_stays_one_item():
    # gh's encoder leaves U+2028 raw inside a string, where only "\n" ends an item.
    run = Answers('{"body": "pasted text"}\n')

    assert paginate(run, "repos/o/r/pulls/7/reviews") == [{"body": "pasted text"}]


def test_an_empty_listing_is_no_items():
    assert paginate(Answers(""), "repos/o/r/issues/7/comments") == []


def test_a_rest_call_sends_each_field_raw_and_returns_what_github_answered():
    run = Answers('{"sha": "abc"}')

    assert rest(run, "PUT", "repos/o/r/pulls/7/merge", {"commit_message": "@me"}) == {"sha": "abc"}
    assert run.calls == [
        ["api", "-X", "PUT", "repos/o/r/pulls/7/merge", "-f", "commit_message=@me"]
    ]


def test_a_graphql_query_sends_each_variable_typed_and_returns_the_data():
    run = Answers('{"data": {"ok": 1}}')

    data = graphql(run, "query Q", {"owner": "o", "number": 12, "after": "c1", "before": None})

    assert data == {"ok": 1}
    # -F sends a number as a number; -f keeps a string, such as a cursor, a string.
    assert run.calls == [
        ["api", "graphql", "-f", "query=query Q", "-f", "owner=o", "-F", "number=12",
         "-f", "after=c1"]
    ]  # fmt: skip


def test_a_file_is_fetched_raw_from_a_repo_at_a_ref():
    run = Answers("on: workflow_call\n")

    assert fetch(run, "some-org/tools", ".github/workflows/x.yml", "v1") == "on: workflow_call\n"
    assert run.calls == [
        ["api", "-H", "Accept: application/vnd.github.raw",
         "repos/some-org/tools/contents/.github/workflows/x.yml?ref=v1"]
    ]  # fmt: skip
