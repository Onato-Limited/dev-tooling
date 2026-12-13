"""`gh`, run one way for every GitHub client here."""

import re
import subprocess
from collections.abc import Callable

Run = Callable[[list[str], str | None], str]
BACKOFFS = (30, 60, 120, 240, 480)  # seconds before each retry of a passing failure
# What `gh` says when GitHub, or the network on the way to it, fails in a way that passes.
PASSING = re.compile(
    r"\bHTTP 5\d\d\b|operation timed out|i/o timeout|connection reset by peer"
    r"|connection refused|no such host|TLS handshake timeout|unexpected EOF"
)


class GitHubError(Exception):
    """A GitHub call failed; the message names the command and its error."""


def runner(
    subprocess_run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None] | None = None,
    say: Callable[[str], None] = print,
) -> Run:
    """With `sleep`, a call that fails with a 5xx or a network failure is tried again after
    each backoff."""
    backoffs = BACKOFFS if sleep else ()

    def run(args: list[str], stdin: str | None) -> str:
        command = " ".join(arg.partition("\n")[0] + "…" if "\n" in arg else arg for arg in args)
        retries = enumerate(backoffs, 1)
        while True:
            result = subprocess_run(["gh", *args], input=stdin, capture_output=True, text=True)
            if result.returncode == 0:
                return result.stdout
            error = result.stderr.strip()
            passing = PASSING.search(error)
            retry = next(retries, None) if passing else None
            if retry is None:
                gave_up = passing and backoffs
                after = f" (gave up after {len(backoffs)} retries)" if gave_up else ""
                raise GitHubError(f"gh {command}: {error}{after}")
            number, wait = retry
            say(
                f"gh {command} failed with {passing[0]}; "
                f"retrying in {wait} s ({number} of {len(backoffs)})"
            )
            sleep(wait)

    return run
