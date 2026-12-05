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
MARKER = re.compile(r"<!-- devtool-review: (APPROVE|REQUEST_CHANGES) ([0-9a-f]{64}) -->")


def fingerprint(diff: str, title: str, body: str, rules: dict[str, str]) -> str:
    fields = json.dumps([diff, title, body, sorted(rules.items())])
    return hashlib.sha256(fields.encode()).hexdigest()


def marker(verdict: str, fp: str) -> str:
    return f"<!-- devtool-review: {verdict} {fp} -->"


def last_review(comments: list[dict]) -> tuple[str, str] | None:
    """The newest review comment's verdict and fingerprint."""
    for comment in reversed(comments):
        found = MARKER.search(comment["body"])
        if found and (comment["author"] or {}).get("login") == POSTER:
            return found[1], found[2]
    return None


def rules() -> dict[str, str]:
    """The rules files the prompt step copied from the base branch, by path."""
    found = RULES_DIR.rglob("*") if RULES_DIR.is_dir() else []
    return {str(p.relative_to(RULES_DIR)): p.read_text() for p in found if p.is_file()}


def decide(base: str, pr: int, run) -> tuple[str | None, str | None]:
    """The fingerprint, and why the review runs; no reason means it is skipped."""

    def out(*args: str) -> str:
        return run(list(args), capture_output=True, text=True, check=True).stdout

    try:
        diff = out("git", "diff", f"{base}...HEAD")
        names = out("git", "diff", "--name-only", f"{base}...HEAD").splitlines()
        view = json.loads(out("gh", "pr", "view", str(pr), "--json", "title,body,comments"))
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip() or str(error)
        return None, f"can't tell whether this PR changed since its last review ({detail})"
    fp = fingerprint(diff, view["title"], view["body"], rules())
    # A PR's own workflow could post a forged marker as github-actions. One quoted from the title
    # or body can't match: the fingerprint covers them.
    if any(name.startswith(".github/") for name in names):
        return fp, "the diff changes .github/, so it is always reviewed"
    last = last_review(view["comments"])
    if last is None:
        return fp, "no earlier review of this PR to compare with"
    if last[1] != fp:
        return fp, "the diff, title, body or rules changed since the last review"
    if last[0] != "APPROVE":
        return fp, "the last review of these asked for changes"
    return fp, None


def main(argv: list[str], run=subprocess.run) -> int:
    parser = argparse.ArgumentParser(prog="devtool review-skip", description=__doc__)
    parser.add_argument("--base", required=True, help="the PR's base ref, e.g. origin/main")
    parser.add_argument("--pr", type=int, required=True, help="the PR number")
    args = parser.parse_args(argv)

    fp, why = decide(args.base, args.pr, run)
    if fp is not None:
        print(f"fingerprint={fp}")
    print(f"skip={'false' if why else 'true'}")
    if why:
        print(f"Review: {why}; reviewing.", file=sys.stderr)
    else:
        print(
            "Review: skipped. The diff, title, body and rules are those the last review approved.",
            file=sys.stderr,
        )
    return 0
