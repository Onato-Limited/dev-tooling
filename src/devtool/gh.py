"""`gh`, run one way for every GitHub client here."""

import json
import os
import re
import subprocess
from collections.abc import Callable
from typing import Protocol


class Run(Protocol):
    def __call__(self, args: list[str], stdin: str | None = None) -> str: ...


BACKOFFS = (30, 60, 120, 240, 480)  # seconds before each retry of a passing failure
# What `gh` says when GitHub, or the network on the way to it, fails in a way that passes.
PASSING = re.compile(
    r"\bHTTP 5\d\d\b|operation timed out|i/o timeout|connection reset by peer"
    r"|connection refused|no such host|TLS handshake timeout|unexpected EOF"
)


class GitHubError(Exception):
    """A GitHub call failed; the message names the command and its error. `said` is what `gh`
    wrote, apart from the command, which may quote anything a caller sent."""

    def __init__(self, message: str, said: str = ""):
        super().__init__(message)
        self.said = said


def runner(
    subprocess_run: Callable[..., subprocess.CompletedProcess],
    sleep: Callable[[float], None] | None = None,
    say: Callable[[str], None] = print,
    token: str | None = None,
) -> Run:
    """With `sleep`, a call that fails with a 5xx or a network failure is tried again after
    each backoff. With `token`, `gh` acts as the token's holder."""
    backoffs = BACKOFFS if sleep else ()
    env = {"env": {**os.environ, "GH_TOKEN": token}} if token else {}

    def run(args: list[str], stdin: str | None = None) -> str:
        command = " ".join(arg.partition("\n")[0] + "…" if "\n" in arg else arg for arg in args)
        retries = enumerate(backoffs, 1)
        while True:
            result = subprocess_run(
                ["gh", *args], input=stdin, capture_output=True, text=True, **env
            )
            if result.returncode == 0:
                return result.stdout
            error = result.stderr.strip()
            passing = PASSING.search(error)
            retry = next(retries, None) if passing else None
            if retry is None:
                gave_up = passing and backoffs
                after = f" (gave up after {len(backoffs)} retries)" if gave_up else ""
                raise GitHubError(f"gh {command}: {error}{after}", error)
            number, wait = retry
            say(
                f"gh {command} failed with {passing[0]}; "
                f"retrying in {wait} s ({number} of {len(backoffs)})"
            )
            sleep(wait)

    return run


def paginate(run: Run, path: str) -> list[dict]:
    """Every item of a REST listing, across its pages."""
    lines = run(["api", "--paginate", path, "--jq", ".[]"]).split("\n")
    return [json.loads(line) for line in lines if line]


def rest(run: Run, method: str, path: str, fields: dict[str, str] | None = None) -> dict:
    # -f sends the value raw; -F would read a value starting with @ as a file name.
    pairs = [arg for key, value in (fields or {}).items() for arg in ("-f", f"{key}={value}")]
    return json.loads(run(["api", "-X", method, path, *pairs]))


def graphql(run: Run, query: str, variables: dict) -> dict:
    """The `data` of a GraphQL query. A variable that is None is left out."""
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is not None:
            # -F sends a number as a number; -f keeps a string, such as a cursor, a string.
            args += ["-F" if isinstance(value, int) else "-f", f"{key}={value}"]
    return json.loads(run(args))["data"]


def fetch(run: Run, repository: str, path: str, ref: str) -> str:
    """A file from a repo at a ref, as it is."""
    raw = "Accept: application/vnd.github.raw"
    return run(["api", "-H", raw, f"repos/{repository}/contents/{path}?ref={ref}"])
