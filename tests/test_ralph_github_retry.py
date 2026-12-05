import subprocess

import pytest

from devtool.ralph import GitHubError
from devtool.ralph_github import gh_runner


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


def test_a_5xx_is_retried_after_the_backoff_and_the_call_carries_on(capsys):
    process = Replies(GATEWAY_TIMEOUT, (0, "ok\n"))
    sleeps = []

    output = gh_runner(process, sleeps.append)(["api", "graphql"], None)

    assert (output, process.calls, sleeps) == ("ok\n", 2, [30])
    assert capsys.readouterr().out == (
        "Ralph loop: gh api graphql answered HTTP 504; retrying in 30 s (1 of 5).\n"
    )


def test_a_5xx_six_times_gives_up_after_five_retries():
    process = Replies(*[GATEWAY_TIMEOUT] * 6)
    sleeps = []

    with pytest.raises(GitHubError) as error:
        gh_runner(process, sleeps.append)(["api", "graphql"], None)

    assert sleeps == [30, 60, 120, 240, 480]
    assert str(error.value) == (
        "gh api graphql: HTTP 504: Gateway Timeout (https://api.github.com/graphql) "
        "(gave up after 5 retries)"
    )


def test_a_4xx_fails_at_once_with_no_retry():
    process = Replies((1, "HTTP 404: Not Found\n"), (0, "ok\n"))
    sleeps = []

    with pytest.raises(GitHubError) as error:
        gh_runner(process, sleeps.append)(["api", "repos/o/r"], None)

    assert (process.calls, sleeps) == (1, [])
    assert str(error.value) == "gh api repos/o/r: HTTP 404: Not Found"


def test_without_a_sleep_a_5xx_fails_at_once():
    process = Replies(GATEWAY_TIMEOUT)

    with pytest.raises(GitHubError):
        gh_runner(process)(["api", "graphql"], None)

    assert process.calls == 1
