"""Whether a PR's Claude review can be skipped: the last review approved the same diff, title,
body and rules. Prints `fingerprint=` and `skip=` lines for `$GITHUB_OUTPUT`, and why on stderr."""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from typing import TextIO

from devtool.review_prompt import DIFF, RULES_DIR

# The review comment is posted with the job's GITHUB_TOKEN.
POSTER = "github-actions"
# Only as the comment's last line, where review-comment writes it: the review's own text above
# can quote any marker the PR holds.
MARKER = re.compile(
    r"<!-- devtool-review: (APPROVE|REQUEST_CHANGES) ([0-9a-f]{64}) on ([0-9a-f]{40}) -->\s*\Z"
)


def fingerprint(diff: str, title: str, body: str, rules: dict[str, str]) -> str:
    fields = json.dumps([diff, title, body, sorted(rules.items())])
    return hashlib.sha256(fields.encode()).hexdigest()


def marker(verdict: str, fp: str, head: str) -> str:
    return f"<!-- devtool-review: {verdict} {fp} on {head} -->"


def last_review(comments: list[dict]) -> tuple[str, str, str] | None:
    """The newest review comment's verdict, fingerprint and the head commit it judged."""
    for comment in reversed(comments):
        found = MARKER.search(comment["body"])
        if found and (comment["author"] or {}).get("login") == POSTER:
            return found[1], found[2], found[3]
    return None


def rules() -> dict[str, str]:
    """The rules files the prompt step copied from the base branch, by path: each one's text, or
    a hash of its bytes if it isn't text (a skill can hold an image). Not the PR's diff file: the
    fingerprint holds the diff already, and the file's hunk offsets move when the branch is
    brought up to date."""
    found = (p for p in RULES_DIR.rglob("*") if p.is_file() and p != RULES_DIR / DIFF)
    return {str(p.relative_to(RULES_DIR)): content(p) for p in found}


def content(path) -> str:
    data = path.read_bytes()
    try:
        return data.decode()
    except UnicodeDecodeError:
        return f"sha256:{hashlib.sha256(data).hexdigest()}"


def current(base: str, pr: int, run) -> tuple[str, list[str], dict]:
    """The PR's fingerprint as it is now, the files its diff names, and its title, body and
    comments. Raises CalledProcessError when git or gh can't say."""

    def out(*args: str) -> str:
        return run(list(args), capture_output=True, text=True, check=True).stdout

    # The base's .gitattributes, as the review's own diff reads them, and whole blob ids, so a
    # binary file's change can't hide behind an abbreviation.
    git = ["git", f"--attr-source={base}"]
    diff = out(*git, "diff", "--full-index", f"{base}...HEAD")
    names = out(*git, "diff", "--name-only", f"{base}...HEAD").splitlines()
    view = json.loads(out("gh", "pr", "view", str(pr), "--json", "headRefOid,title,body,comments"))
    return fingerprint(diff, view["title"], view["body"], rules()), names, view


def decide(base: str, pr: int, run) -> tuple[str | None, str | None, str | None]:
    """The fingerprint, why the review runs, and the commit whose approval stands if it doesn't."""
    try:
        fp, names, view = current(base, pr, run)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip() or str(error)
        return None, f"can't tell whether this PR changed since its last review ({detail})", None
    # A change to the workflows is always reviewed. The marker isn't a defence against a
    # workflow: any workflow a branch here adds, in this PR's history or another's, can post a
    # forged one as github-actions, as it can already post a passing `claude / review` check or
    # read the review's token. The skip trusts whoever can push a branch that far. A marker the
    # review quotes from the PR doesn't count: only the comment's last line does.
    if any(name.startswith(".github/") for name in names):
        return fp, "the diff changes .github/, so it is always reviewed", None
    last = last_review(view["comments"])
    if last is None:
        return fp, "no earlier review of this PR to compare with", None
    verdict, reviewed, head = last
    if reviewed != fp:
        return fp, "the diff, title, body or rules changed since the last review", None
    if verdict != "APPROVE":
        return fp, "the last review of these asked for changes", None
    return fp, None, head


def main(argv: list[str], stdin: TextIO = sys.stdin, run=subprocess.run) -> int:
    parser = argparse.ArgumentParser(prog="devtool review-skip", description=__doc__)
    parser.add_argument("--base", required=True, help="the PR's base ref, e.g. origin/main")
    parser.add_argument("--pr", type=int, required=True, help="the PR number")
    args = parser.parse_args(argv)

    fp, why, approved = decide(args.base, args.pr, run)
    if fp is not None:
        print(f"fingerprint={fp}")
    if why is not None:
        print("skip=false")
        print(f"Review: {why}; reviewing.", file=sys.stderr)
        return 0
    print(f"skip=true\napproved={approved}")
    print(
        "Review: skipped. The diff, title, body and rules are those the review approved on "
        f"{approved}.",
        file=sys.stderr,
    )
    return 0
