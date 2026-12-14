"""Re-run a PR head's failed size and codeowners jobs once the PR is approved."""

import argparse
import json
import sys
from pathlib import Path
from typing import TextIO

from devtool.gh import GitHubError
from devtool.merge_when_green import Rest, gh_rest

# The two checks an approving review passes, as a called workflow's jobs. Where main is
# protected, their failed run from before the approval keeps blocking the merge until re-run.
APPROVAL_CHECKS = (" / size", " / codeowners")
DENIED = "Resource not accessible by integration"
DENIED_FIX = "The calling job needs `permissions: actions: write`."


def failed_approval_jobs(repo: str, sha: str, rest: Rest) -> list[tuple[dict, list[str]]]:
    """The head's pull_request runs with a failed size or codeowners job, with those jobs."""
    runs = rest("GET", f"repos/{repo}/actions/runs?head_sha={sha}&event=pull_request&per_page=100")
    found = []
    for run in runs["workflow_runs"]:
        if run["head_sha"] != sha or run["event"] != "pull_request":
            continue
        jobs = rest("GET", f"repos/{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")
        names = [
            job["name"]
            for job in jobs["jobs"]
            if job["conclusion"] == "failure" and job["name"].endswith(APPROVAL_CHECKS)
        ]
        if names:
            found.append((run, names))
    return found


def rerun(repo: str, run: dict, names: list[str], rest: Rest) -> bool:
    """Re-run the run's failed jobs; whether GitHub took it."""
    checks = " and ".join(names)
    if run["status"] != "completed":
        print(
            f"Skipping {run['html_url']}, for {checks}: it is still {run['status']}. Re-run it by "
            "hand once it ends."
        )
        return True
    # One call per run: re-running a job starts a new attempt of its whole run, and GitHub
    # refuses a second re-run while that attempt is going.
    print(f"Re-running the failed jobs of {run['html_url']}, for {checks}")
    try:
        rest("POST", f"repos/{repo}/actions/runs/{run['id']}/rerun-failed-jobs")
    except GitHubError as error:
        print(f"GitHub refused: {error}")
        print(DENIED_FIX if DENIED in str(error) else f"Re-run it by hand: {run['html_url']}")
        return False
    return True


def main(argv: list[str], stdin: TextIO = sys.stdin, rest: Rest = gh_rest) -> int:
    parser = argparse.ArgumentParser(prog="devtool approval-rerun", description=__doc__)
    parser.add_argument("--event", required=True, help="the pull_request_review event's JSON")
    args = parser.parse_args(argv)

    event = json.loads(Path(args.event).read_text())
    if event["review"]["state"] != "approved":
        print("The review isn't an approval, so nothing is re-run.")
        return 0
    repo, sha = event["repository"]["full_name"], event["pull_request"]["head"]["sha"]
    try:
        found = failed_approval_jobs(repo, sha, rest)
    except GitHubError as error:
        print(f"Can't read the workflow runs at {sha}: {error}")
        return 1
    if not found:
        print(f"No failed size or codeowners job at {sha}.")
        return 0
    taken = [rerun(repo, run, names, rest) for run, names in found]
    return 0 if all(taken) else 1
