"""List a branch's squash commits with a given title prefix in .git-blame-ignore-revs."""

import argparse
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

SHA = re.compile(r"^[0-9a-f]{40}$")
BRANCH = "devtool/blame-ignore-revs"
TITLE = "chore: list structural commits in .git-blame-ignore-revs"
# pr-shape wants each PR to close an issue; this one stands for keeping the list up to date.
ISSUE = "Keep .git-blame-ignore-revs up to date"

Run = Callable[[list[str]], str]


def run_command(args: list[str]) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def missing(branch: str, prefix: str, listed: set[str]) -> list[tuple[str, str]]:
    """The branch's own commits, oldest first, whose title starts with `prefix` and which
    aren't listed: first-parent only, so a merge's side commits never count."""
    log = subprocess.run(
        ["git", "log", "--first-parent", "--reverse", "--format=%H%x09%s", branch],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    commits = (line.split("\t", 1) for line in log.splitlines())
    return [
        (sha, title) for sha, title in commits if title.startswith(prefix) and sha not in listed
    ]


def tracking_issue(run: Run) -> str:
    """The open tracking issue's number, opening one when there's none."""
    exact = f'.[] | select(.title == "{ISSUE}") | .number'
    search = ["gh", "issue", "list", "--search", f'in:title "{ISSUE}"']
    found = run([*search, "--json", "number,title", "--jq", exact]).split()
    if found:
        return found[0]
    body = "Closed by each PR that lists new commits in .git-blame-ignore-revs."
    url = run(["gh", "issue", "create", "--title", ISSUE, "--body", body])
    return url.strip().rsplit("/", 1)[-1]


def publish(run: Run, file: str, found: list[tuple[str, str]]) -> str:
    """Pushes the list to BRANCH and opens its PR with auto-merge on, or rewrites the open one's
    body. Pushes nothing when the open PR already holds this list: each push restarts its
    checks, and while it is open every run finds the same commits."""
    count = f"{len(found)} commit{'' if len(found) == 1 else 's'}"
    jq = ".[0].number // empty"
    pr = run(["gh", "pr", "list", "--head", BRANCH, "--json", "number", "--jq", jq]).strip()
    if pr:
        run(["git", "fetch", "origin", BRANCH])
        if run(["git", "show", f"FETCH_HEAD:{file}"]) == Path(file).read_text():
            return f"PR #{pr} already lists {count}."
    run(["git", "switch", "-C", BRANCH])
    run(["git", "add", file])
    run(["git", "commit", "-m", TITLE])
    run(["git", "push", "-f", "origin", BRANCH])
    titles = "".join(f"- {title}\n" for _, title in found)
    body = (
        f"Closes #{tracking_issue(run)}\n\n"
        f"Lists these commits, so `git blame` skips them:\n\n{titles}"
    )
    if pr:
        run(["gh", "pr", "edit", pr, "--body", body])
        return f"Updated PR #{pr} to list {count}."
    url = run(["gh", "pr", "create", "--head", BRANCH, "--title", TITLE, "--body", body]).strip()
    run(["gh", "pr", "merge", url, "--auto", "--squash"])
    return f"Opened PR {url} to list {count}."


def main(argv: list[str], stdin: TextIO = sys.stdin, run: Run = run_command) -> int:
    parser = argparse.ArgumentParser(prog="devtool blame-ignore-revs", description=__doc__)
    parser.add_argument("--prefix", default="Structural:", help="the titles to list")
    parser.add_argument("--file", default=".git-blame-ignore-revs", help="the list")
    parser.add_argument("--branch", default="origin/HEAD", help="the branch whose commits count")
    parser.add_argument(
        "--publish", action="store_true", help=f"push the list to {BRANCH} and open its PR"
    )
    args = parser.parse_args(argv)

    path = Path(args.file)
    text = path.read_text() if path.exists() else ""
    listed = {line.strip() for line in text.splitlines() if SHA.match(line.strip())}
    found = missing(args.branch, args.prefix, listed)
    if not found:
        print(f"Nothing to list: {args.file} is up to date.")
        return 0
    if text and not text.endswith("\n"):
        text += "\n"
    path.write_text(text + "".join(f"# {title}\n{sha}\n" for sha, title in found))
    print(f"Listed {len(found)} commit{'' if len(found) == 1 else 's'} in {args.file}.")
    if args.publish:
        print(publish(run, args.file, found))
    return 0
