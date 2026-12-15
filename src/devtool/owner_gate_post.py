"""Post the owner gate's verdict as a check run, as the GitHub App whose token `gh` holds.

The gate's verdict counts only when it comes from the app: a ruleset requires this check with
its source set to that app, and the app's key lives in an environment that only the default
branch's runs can enter. So a PR can't post the check for itself."""

import argparse
import json
import subprocess
from pathlib import Path
from typing import TextIO

from devtool import gh as gh_cli

NAME = "owner-gate"
TITLES = {"success": "The owner gate passes this PR", "failure": "An owner must approve this PR"}
LIMIT = 65535  # GitHub's most characters for a check run's summary


def summary(text: str) -> str:
    fenced = f"```\n{text}```"
    if len(fenced) <= LIMIT:
        return fenced
    return f"```\n{text[: LIMIT - len('```\n…\n```')]}…\n```"


PARSER = argparse.ArgumentParser(prog="devtool owner-gate-post", description=__doc__)
PARSER.add_argument("--verdict", type=Path, required=True, help="`codeowners --verdict`'s file")
PARSER.add_argument("--repo", required=True, help="owner/name")
PARSER.add_argument("--sha", required=True, help="the PR's head commit")


def main(argv: list[str], stdin: TextIO | None = None, subprocess_run=subprocess.run) -> int:
    args = PARSER.parse_args(argv)

    if not args.verdict.exists():
        print(
            "No verdict to post: the gate's check didn't finish. Nothing was posted, so the PR "
            "can't merge until the gate runs again."
        )
        return 1
    verdict = json.loads(args.verdict.read_text())
    conclusion = verdict["conclusion"]
    body = {
        "name": NAME,
        "head_sha": args.sha,
        "status": "completed",
        "conclusion": conclusion,
        "output": {"title": TITLES[conclusion], "summary": summary(verdict["summary"])},
    }
    run = gh_cli.runner(subprocess_run)
    try:
        said = run(
            ["api", "-X", "POST", f"repos/{args.repo}/check-runs", "--input", "-"], json.dumps(body)
        )
    except gh_cli.GitHubError as error:
        print(
            f"Couldn't post the verdict: {error}\n"
            f"No {NAME} check was posted, so the PR can't merge until the gate runs again. Check "
            "that the app is installed on the repo and has Checks: write."
        )
        return 1
    print(f"Posted {conclusion}: {json.loads(said)['html_url']}")
    return 0
