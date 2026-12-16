"""Open an issue for a failed scheduled run, or comment on the one already open."""

import argparse
import sys
from typing import TextIO

from devtool.gh import GitHubError
from devtool.merge_when_green import Rest, gh_rest

PARSER = argparse.ArgumentParser(prog="devtool run-failed", description=__doc__)
PARSER.add_argument("--repo", required=True, help="owner/name of the repository")
PARSER.add_argument("--workflow", required=True, help="the failed workflow's name")
PARSER.add_argument("--run-url", required=True, help="the failed run, for the issue to link")


def open_issue(repo: str, title: str, rest: Rest) -> int | None:
    page = 1
    while found := rest("GET", f"repos/{repo}/issues?state=open&per_page=100&page={page}"):
        for issue in found:
            if issue["title"] == title and "pull_request" not in issue:
                return issue["number"]
        page += 1
    return None


def report(repo: str, workflow: str, run_url: str, rest: Rest) -> str:
    title = f"{workflow}: a scheduled run failed"
    if (number := open_issue(repo, title, rest)) is not None:
        rest(
            "POST", f"repos/{repo}/issues/{number}/comments", {"body": f"Failed again: {run_url}\n"}
        )
        return f"run-failed: commented on #{number}."
    body = (
        f"The scheduled run of `{workflow}` failed: {run_url}\n\n"
        "Each later failure adds a comment here while this issue is open. "
        "Close it once a run passes.\n"
    )
    opened = rest("POST", f"repos/{repo}/issues", {"title": title, "body": body})
    return f"run-failed: opened #{opened['number']}."


def main(argv: list[str], stdin: TextIO = sys.stdin, rest: Rest = gh_rest) -> int:
    args = PARSER.parse_args(argv)
    try:
        print(report(args.repo, args.workflow, args.run_url, rest))
    except GitHubError as error:
        print(f"run-failed: GitHub refused: {error}")
        print("  The calling job needs `issues: write` (and `contents: read`) in its permissions.")
        return 1
    return 0
