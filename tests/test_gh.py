import socket
import subprocess

import pytest

from devtool.gh import GitHubError, runner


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
