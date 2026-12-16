"""Whether a newer run reviews this PR: one starts on every push and body edit, so a PR whose
head, title or body is no longer what this run's event carried has one. Prints `superseded=` for
`$GITHUB_OUTPUT`. With --wait, a superseded run waits for the review of the PR as it is now and
ends with its verdict, so no run of the check is left cancelled or out of step with the newest.

Reads the event's title and body from EVENT_TITLE and EVENT_BODY."""

import argparse
import json
import os
import subprocess
import sys
import time
from typing import TextIO

from devtool.review_skip import current, last_review

POLL_SECONDS = 20


def changed(pr: int, head: str, run) -> bool:
    fields = ["gh", "pr", "view", str(pr), "--json", "headRefOid,title,body"]
    view = json.loads(run(fields, capture_output=True, text=True, check=True).stdout)
    event = (head, os.environ["EVENT_TITLE"], os.environ["EVENT_BODY"])
    return (view["headRefOid"], view["title"], view["body"]) != event


def verdict(base: str, pr: int, head: str, run) -> int | None:
    """This run's exit code, once the PR says what it is, or None to look again. A failed read is
    None: ending on one would leave this run's check failed beside the newest verdict."""
    try:
        fp, _, view = current(base, pr, run)
    except subprocess.CalledProcessError:
        return None
    if view["headRefOid"] != head:
        print(
            f"Review: the PR's head is now {view['headRefOid']}, so this run's commit won't "
            "merge and its check doesn't matter.",
            file=sys.stderr,
        )
        return 0
    last = last_review(view["comments"])
    if last is None or last[1] != fp:
        return None
    print(
        f"Review: the newest review of this PR as it is now says {last[0]}, and this run "
        "ends as it did. To review again, re-run the newest run, not this one.",
        file=sys.stderr,
    )
    return 0 if last[0] == "APPROVE" else 1


def wait(base: str, pr: int, head: str, deadline: float, run, sleep, clock) -> int:
    """Gives up at the deadline, set before the job's timeout, which would leave it cancelled."""
    while (code := verdict(base, pr, head, run)) is None:
        if clock() >= deadline:
            print(
                "Review: the newest run posted no review of this PR as it is now by this run's "
                "deadline, so this run has no verdict to take. Once the newest run has posted one, "
                "re-run this run.",
                file=sys.stderr,
            )
            return 1
        sleep(POLL_SECONDS)
    return code


def main(
    argv: list[str],
    stdin: TextIO = sys.stdin,
    run=subprocess.run,
    sleep=time.sleep,
    clock=time.time,
) -> int:
    parser = argparse.ArgumentParser(prog="devtool review-newest", description=__doc__)
    parser.add_argument("--base", required=True, help="the PR's base ref, e.g. origin/main")
    parser.add_argument("--pr", type=int, required=True, help="the PR number")
    parser.add_argument("--head", required=True, help="the head commit this run's event carried")
    parser.add_argument("--wait", action="store_true", help="end with the newest run's verdict")
    parser.add_argument(
        "--deadline",
        type=int,
        help="when --wait gives up, in seconds since the epoch (default 45 minutes from now)",
    )
    args = parser.parse_args(argv)

    if args.wait:
        deadline = clock() + 45 * 60 if args.deadline is None else args.deadline
        return wait(args.base, args.pr, args.head, deadline, run, sleep, clock)
    try:
        superseded = changed(args.pr, args.head, run)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip() or str(error)
        print("superseded=false")
        print(
            f"Review: can't tell whether a newer run reviews this PR ({detail}); reviewing.",
            file=sys.stderr,
        )
        return 0
    print(f"superseded={'true' if superseded else 'false'}")
    if superseded:
        print(
            "Review: the PR's head, title or body changed after this run started, and the run "
            "that change started reviews it. This run takes that verdict.",
            file=sys.stderr,
        )
    return 0
