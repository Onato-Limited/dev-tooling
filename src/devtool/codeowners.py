"""Fail when a PR changes a file that CODEOWNERS gives owners, and none of them has approved it."""

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TextIO

from devtool import owner_gate, review_models
from devtool.gates import approved_by_review, codeowners_matcher, paths
from devtool.review_prompt import from_base

FIX = "Ask one of each file's owners to approve the PR."


def run_claude(argv: list[str], prompt: str, timeout: int) -> subprocess.CompletedProcess:
    # Not in the PR's checkout: claude reads settings and instructions from its working directory,
    # and a PR's own could run code beside the token.
    with tempfile.TemporaryDirectory() as empty:
        return subprocess.run(
            argv, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=empty
        )


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def workflows(base: str) -> list[tuple[str, str]]:
    """Each workflow file as the base has it and as the checked-out head has it."""
    listed = git("ls-tree", "-r", "-z", "--name-only", base, "--", ".github/workflows")
    found = [(path, from_base(base, path) or "") for path in listed.split("\0") if path]
    heads = sorted(p for p in Path(".github/workflows").glob("*") if p.is_file())
    return found + [(p.as_posix(), p.read_text(errors="replace")) for p in heads]


def assessed(base: str, waiting: list[str], args: argparse.Namespace) -> tuple[bool, str]:
    """Whether the base's owner gate lets the assessor pass these unapproved owned files, and
    what the gate says."""
    tier = from_base(base, owner_gate.PATH)
    if tier is None:
        return False, ""
    gates = owner_gate.gate_files(from_base(base, "REVIEW.md"), workflows(base))
    held = [p for p in waiting if owner_gate.owner_only(p, owner_gate.patterns(tier), gates)]
    if held:
        return False, f"Owner-only files changed, so the assessor didn't run: {', '.join(held)}"
    diff = git(
        f"--attr-source={base}",
        "-c",
        "core.quotePath=false",
        "diff",
        "--no-ext-diff",
        "--no-color",
        f"{base}...HEAD",
        "--",
        *waiting,
    )
    given = {"model": args.model or "", "fallback-model": args.fallback_model or ""}
    try:
        models = review_models.resolve(given, from_base(base, review_models.PATH))
    except review_models.ReviewModelError as error:
        return False, f"The assessor didn't run: {error}"
    model, fallback = models["model"] or None, models["fallback-model"] or None
    verdict, reason = owner_gate.assess(diff, run_claude, model, fallback)
    if verdict == "low-risk":
        return True, f"The assessor found nothing that weakens a check: {reason}"
    return False, f"The assessor says an owner must approve: {reason}"


def rules(text: str) -> list[tuple[str, list[str]]]:
    """Each line's pattern and owners, in file order; a line may name no owners."""
    found = []
    for line in text.splitlines():
        # A space in a path is written `\ `, so split only at unescaped whitespace.
        words = re.split(r"(?<!\\)\s+", line.split("#", 1)[0].strip())
        if words != [""]:
            found.append((words[0].replace("\\ ", " "), words[1:]))
    return found


def owners_of(path: str, rules: list[tuple[str, list[str]]]) -> list[str]:
    """The owners the last matching line names, as GitHub reads CODEOWNERS."""
    owners: list[str] = []
    for pattern, named in rules:
        if codeowners_matcher(pattern).fullmatch(path):
            owners = named
    return owners


def person(owner: str) -> str | None:
    """The login of an `@user` owner; a team (`@org/team`) or an email has none."""
    return owner[1:].lower() if owner.startswith("@") and "/" not in owner else None


def unapprovable(text: str, changed: str) -> list[str]:
    """The owned paths in `changed` whose owners are all teams or emails, so no review this
    check can read approves them."""
    table = rules(text)
    return [p for p in paths(changed) if (o := owners_of(p, table)) and not any(map(person, o))]


def check(argv: list[str], stdin: TextIO) -> int:
    parser = argparse.ArgumentParser(prog="devtool codeowners", description=__doc__)
    parser.add_argument("--codeowners", type=Path, required=True, help="the base branch's file")
    parser.add_argument("--reviews", type=Path, required=True, help="the PR's reviews, as JSON")
    parser.add_argument("--author", help="the PR's author, who can't approve their own PR")
    parser.add_argument("--base", help="the base branch's ref, for its owner gate")
    parser.add_argument("--model", help="the assessor's model")
    parser.add_argument("--fallback-model", help="the assessor's model when the first can't answer")
    args = parser.parse_args(argv)

    if not args.codeowners.exists():
        print("No CODEOWNERS file on the base branch.")
        return 0
    table = rules(args.codeowners.read_text())
    reviews = [
        {**r, "user": {"login": ((r["user"] or {}).get("login") or "").lower()}}
        for r in json.loads(args.reviews.read_text())
    ]
    author = (args.author or "").lower()
    owned = [(p, o) for p in paths(stdin.read()) if (o := owners_of(p, table))]
    if not owned:
        print("No owned files changed.")
        return 0

    def approved(owners: list[str]) -> bool:
        people = [login for o in owners if (login := person(o)) and login != author]
        return any(approved_by_review(reviews, login) for login in people)

    waiting = [(path, owners) for path, owners in owned if not approved(owners)]
    if not waiting:
        print("Owned files, each approved by one of its owners:")
        print("\n".join(f"  {path}  ({', '.join(owners)})" for path, owners in owned))
        return 0
    passed, note = assessed(args.base, [p for p, _ in waiting], args) if args.base else (False, "")
    listed = "\n".join(f"  {path}  ({', '.join(owners)})" for path, owners in waiting)
    if passed:
        print("Owned files the assessor may judge, changed without an owner's approval:")
        print(listed)
        print(note)
        return 0
    print("Owned files without an approving review from one of their owners:")
    print(listed)
    if note:
        print(note)
    print(FIX)
    unknown = dict.fromkeys(o for _, owners in waiting for o in owners if person(o) is None)
    if unknown:
        print(
            f"This check can't tell who is in a team or behind an email: {', '.join(unknown)}. "
            'Name people instead, or protect the branch with "Require review from Code Owners".'
        )
    if any(person(o) == author for _, owners in waiting for o in owners):
        print(
            f"GitHub doesn't let {args.author} approve their own PR, so another owner approves "
            "it, or an admin merges it."
        )
    return 1


def main(argv: list[str], stdin: TextIO = sys.stdin) -> int:
    """`check`, with what it says copied to the step summary when it runs in a workflow."""
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said):
            return check(argv, stdin)
    finally:
        print(said.getvalue(), end="")
        if (summary := os.environ.get("GITHUB_STEP_SUMMARY")) and said.getvalue():
            with open(summary, "a") as file:
                file.write(f"```\n{said.getvalue()}```\n")
