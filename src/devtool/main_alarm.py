"""Open a policy-violation issue when a watched workflow fails on the default branch."""

import argparse
import json
import sys
from pathlib import Path
from typing import TextIO

from devtool.gh import GitHubError
from devtool.main_audit import Wording, raise_alarm
from devtool.merge_when_green import Rest, gh_rest

RED = ("failure", "timed_out")
# A PR's run reports its head branch, which can be called main, even in this repo.
PR_EVENTS = ("pull_request", "pull_request_target")
ALARM = Wording(
    "main-alarm",
    "main-alarm: a workflow failed on main",
    "A workflow failed on main:",
    "Another failure:",
)
REFUSED_FIX = "  The workflow's token needs `issues: write`."


def why_not(repo: str, event: dict) -> str | None:
    """Why this run raises no alarm, or None when it should."""
    run = event["workflow_run"]
    name, main = f"`{run['name']}`", event["repository"]["default_branch"]
    if run["conclusion"] not in RED:
        return f"{name} ended `{run['conclusion']}`"
    if run["head_repository"]["full_name"] != repo:
        return f"{name} ran on {run['head_repository']['full_name']}'s {run['head_branch']}"
    if run["event"] in PR_EVENTS:
        return f"{name} ran for a {run['event']} event, not on {main} itself"
    if run["head_branch"] != main:
        return f"{name} ran on {run['head_branch']}, not {main}"
    return None


def main(argv: list[str], stdin: TextIO = sys.stdin, rest: Rest = gh_rest) -> int:
    parser = argparse.ArgumentParser(prog="devtool main-alarm", description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name of the repository")
    parser.add_argument("--event", required=True, help="the workflow_run event's JSON")
    parser.add_argument("--assignee", required=True, help="who the policy-violation issue is for")
    args = parser.parse_args(argv)

    event = json.loads(Path(args.event).read_text())
    reason = why_not(args.repo, event)
    if reason:
        print(f"main-alarm: {reason}; no alarm.")
        return 0
    run = event["workflow_run"]
    alarm = (
        f"`{run['name']}` ended `{run['conclusion']}` on {run['head_branch']} at "
        f"{run['head_sha']}.\n\nRun: {run['html_url']}\n"
    )
    print(alarm)
    try:
        print(raise_alarm(args.repo, alarm, args.assignee, rest, ALARM))
    except GitHubError as error:
        print(f"main-alarm: GitHub refused: {error}")
        print(REFUSED_FIX)
        return 1
    return 0
