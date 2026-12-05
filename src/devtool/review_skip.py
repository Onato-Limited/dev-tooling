"""Whether a PR's Claude review can be skipped: the last review approved the same diff, title,
body and rules. Prints `fingerprint=` and `skip=` lines for `$GITHUB_OUTPUT`, and why on stderr."""

import argparse
import hashlib
import json
import re
import subprocess
import sys

from devtool.review_prompt import RULES_DIR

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
    """The rules files the prompt step copied from the base branch, by path."""
    found = RULES_DIR.rglob("*") if RULES_DIR.is_dir() else []
    return {str(p.relative_to(RULES_DIR)): p.read_text() for p in found if p.is_file()}


def decide(base: str, pr: int, run) -> tuple[str | None, str | None, str | None]:
    """The fingerprint, why the review runs, and the commit whose approval stands if it doesn't."""

    def out(*args: str) -> str:
        return run(list(args), capture_output=True, text=True, check=True).stdout

    try:
        diff = out("git", "diff", f"{base}...HEAD")
        touched = out("git", "log", "--format=", "--name-only", f"{base}..HEAD").splitlines()
        view = json.loads(out("gh", "pr", "view", str(pr), "--json", "title,body,comments"))
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip() or str(error)
        return None, f"can't tell whether this PR changed since its last review ({detail})", None
    fp = fingerprint(diff, view["title"], view["body"], rules())
    # A workflow any push of this PR added could post a forged marker as github-actions, so a PR
    # that ever touched .github/ is always reviewed, and the approval must name a commit of its
    # own. A workflow in another PR could still forge one; such a workflow can already read the
    # review's token, so that is trusted to whoever can push a branch. One quoted from the title or
    # body can't match: the fingerprint covers them.
    if any(name.startswith(".github/") for name in touched):
        return fp, "a commit on this PR changes .github/, so it is always reviewed", None
    last = last_review(view["comments"])
    if last is None:
        return fp, "no earlier review of this PR to compare with", None
    verdict, reviewed, head = last
    if reviewed != fp:
        return fp, "the diff, title, body or rules changed since the last review", None
    if verdict != "APPROVE":
        return fp, "the last review of these asked for changes", None
    ancestor = run(["git", "merge-base", "--is-ancestor", head, "HEAD"], capture_output=True)
    if ancestor.returncode != 0:
        return fp, f"the approval names {head}, which isn't in this PR's history", None
    return fp, None, head


def main(argv: list[str], run=subprocess.run) -> int:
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
