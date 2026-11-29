"""Re-run a PR head's failed size and codeowners jobs once the PR is approved."""

import argparse
import json
import sys
from pathlib import Path
from typing import TextIO

from devtool.merge_when_green import GitHubError, Rest, gh_rest

# The two checks an approving review passes. Where main is protected, their failed run from
# before the approval keeps blocking the merge until it is re-run.
APPROVAL_JOBS = {"size", "codeowners"}
REFUSED_FIX = "The calling job needs `permissions: actions: write`."


def failed_approval_jobs(repo: str, sha: str, rest: Rest) -> list[tuple[dict, dict]]:
    """Each failed size or codeowners job in the head's pull_request runs, with its run."""
    runs = rest("GET", f"repos/{repo}/actions/runs?head_sha={sha}&event=pull_request&per_page=100")
    found = []
    for run in runs["workflow_runs"]:
        if run["head_sha"] != sha or run["event"] != "pull_request":
            continue
        jobs = rest("GET", f"repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")
        for job in jobs["jobs"]:
            if job["conclusion"] == "failure" and job["name"].rsplit(" / ")[-1] in APPROVAL_JOBS:
                found.append((run, job))
    return found


def main(argv: list[str], stdin: TextIO = sys.stdin, rest: Rest = gh_rest) -> int:
    parser = argparse.ArgumentParser(prog="devtool approval-rerun", description=__doc__)
    parser.add_argument("--event", required=True, help="the pull_request_review event's JSON")
    args = parser.parse_args(argv)

    event = json.loads(Path(args.event).read_text())
    if event["review"]["state"] != "approved":
        print("The review isn't an approval, so nothing is re-run.")
        return 0
    repo, sha = event["repository"]["full_name"], event["pull_request"]["head"]["sha"]
    found = failed_approval_jobs(repo, sha, rest)
    if not found:
        print(f"No failed size or codeowners job at {sha}.")
        return 0
    for run, job in found:
        print(f"Re-running {job['name']}, from {run['html_url']}")
        try:
            rest("POST", f"repos/{repo}/actions/jobs/{job['id']}/rerun")
        except GitHubError as error:
            print(f"GitHub refused: {error}")
            print(REFUSED_FIX)
            return 1
    return 0
