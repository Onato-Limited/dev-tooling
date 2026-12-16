"""Fail when a PR's title, body or diff breaks the PR shape rules."""

import argparse
import re
import sys
from pathlib import Path
from typing import TextIO

from devtool.gates import load_patterns, matches_any

TYPES = [
    "feat",
    "fix",
    "docs",
    "style",
    "refactor",
    "perf",
    "test",
    "build",
    "ci",
    "chore",
    "revert",
]
TITLE = re.compile(rf"^(({'|'.join(TYPES)})(\([^)]+\))?!?: \S|Structural: \S)")


CLOSES = re.compile(r"\b(close[sd]?|fix(e[sd])?|resolve[sd]?):?\s+([\w.-]+/[\w.-]+)?#\d+", re.I)


def title_problem(title: str) -> str | None:
    if TITLE.match(title):
        return None
    return (
        f"Title: `{title}` isn't a conventional commit.\n"
        "  Start it with a type and a colon, like `feat: add pr-shape` or `fix(cli): …` "
        f"(types: {', '.join(TYPES)}), or with `Structural: ` for a change that only moves or "
        "renames code."
    )


def length_problem(title: str, limit: int) -> str | None:
    """A title longer than `limit` characters; 0 sets no limit."""
    if not limit or len(title) <= limit:
        return None
    return (
        f"Title: title is {len(title)} characters; the limit is {limit}\n"
        f"  Shorten it to {limit} characters or fewer; renaming the PR re-runs this check."
    )


def body_problem(body: str) -> str | None:
    if CLOSES.search(body):
        return None
    return (
        "Body: doesn't close an issue.\n"
        "  Add a line like `Closes #12` (or Fixes/Resolves, or `Closes owner/repo#12`), so the "
        "issue closes when the PR merges."
    )


HUNK = re.compile(r"^@@ -\S+ \+(\d+)")
NOTES = re.compile(r"^## Concurrency notes\s*$", re.M)


ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def header_path(header: str) -> str:
    """The path a patch's `+++` header names, as written. Git adds a tab after a name with a
    space in it, and C-quotes one with a quote, a backslash or a control character in it. Text
    that isn't valid C-quoting is left as it is."""
    header = header.removesuffix("\t")  # a quoted name never ends in a raw tab
    if len(header) < 2 or not (header.startswith('"') and header.endswith('"')):
        return header
    raw, out, i = header[1:-1].encode(errors="surrogateescape"), bytearray(), 0
    while i < len(raw):
        if raw[i] != ord("\\"):
            out.append(raw[i])
            i += 1
        elif re.fullmatch(rb"[0-3][0-7]{2}", raw[i + 1 : i + 4]):
            out.append(int(raw[i + 1 : i + 4], 8))
            i += 4
        elif (escape := ESCAPES.get(chr(raw[i + 1]) if i + 1 < len(raw) else "")) is not None:
            out.append(escape)
            i += 2
        else:
            return header
    return out.decode(errors="surrogateescape")


def added_lines(diff: str):
    """(path, line number, text) for each added line of a `git diff -U0`."""
    path, number = None, 0
    # Not splitlines(), which would also break a name at U+2028. A raw \r can only end a CRLF
    # line: git escapes one in a name.
    for line in diff.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("+++ "):
            path = header_path(line[4:]).removeprefix("b/")
        elif hunk := HUNK.match(line):
            number = int(hunk[1])
        elif line.startswith("+"):
            yield path, number, line[1:]
            number += 1


def concurrency_problem(body: str, diff: str, pattern: str, paths: list[str]) -> str | None:
    if not pattern or NOTES.search(body):
        return None
    found = [
        f"  {path}:{number}: {text.strip()}"
        for path, number, text in added_lines(diff)
        if (not paths or matches_any(path, paths)) and re.search(pattern, text)
    ]
    if not found:
        return None
    return "\n".join(
        [
            "Concurrency: added lines match the concurrency pattern, and the body has no "
            "`## Concurrency notes` section.",
            *found,
            "  Add a `## Concurrency notes` section saying what runs concurrently and why it is "
            "safe.",
        ]
    )


OPENED_BY_OWNER = "opened-by-owner"


def owner_problem(author: str, approver: str, labels: list[str]) -> str | None:
    """GitHub won't let a PR's author approve it, so the approver mustn't be its author."""
    if not approver or author != approver or OPENED_BY_OWNER in labels:
        return None
    return (
        f"PR by {author}, the approver: GitHub won't let them approve their own PR.\n"
        "  Open it with `devtool pr create`, so the project's GitHub App is its author. If you "
        f"meant to open it yourself, add the `{OPENED_BY_OWNER}` label and re-run this check."
    )


PARSER = argparse.ArgumentParser(prog="devtool pr-shape", description=__doc__)
PARSER.add_argument("--title", required=True)
PARSER.add_argument("--body-file", type=Path, required=True)
PARSER.add_argument(
    "--max-title-length", type=int, default=0, help="the longest title allowed; 0 for any"
)
PARSER.add_argument(
    "--concurrency-pattern",
    default="",
    help="a regex; added lines matching it need a `## Concurrency notes` section",
)
PARSER.add_argument(
    "--concurrency-paths",
    default="",
    help="gitignore-style patterns, one per line, limiting where the pattern applies",
)
PARSER.add_argument("--author", default="", help="the PR's author's login")
PARSER.add_argument(
    "--approver", default="", help="the only login whose approval counts; empty for none"
)
PARSER.add_argument("--labels-file", type=Path, help="a file of the PR's labels, one per line")


def main(argv: list[str], stdin: TextIO = sys.stdin) -> int:
    args = PARSER.parse_args(argv)

    body = args.body_file.read_text()
    labels = args.labels_file.read_text().splitlines() if args.labels_file else []
    paths = load_patterns(args.concurrency_paths)
    problems = [
        problem
        for problem in (
            title_problem(args.title),
            length_problem(args.title, args.max_title_length),
            body_problem(body),
            concurrency_problem(body, stdin.read(), args.concurrency_pattern, paths),
            owner_problem(args.author, args.approver, labels),
        )
        if problem is not None
    ]
    if not problems:
        print("PR shape OK.")
        return 0
    for problem in problems:
        print(problem)
    return 1
