"""Copy a review's rule files from the base branch and print the Claude review prompt."""

import argparse
import shutil
import subprocess
import sys
from importlib.resources import files
from pathlib import Path, PurePosixPath
from string import Template
from typing import TextIO

from devtool.review_threads import (
    REVIEWER,
    Query,
    QueryError,
    by_reviewer,
    gh_graphql,
    login,
    threads,
)

RULES_DIR = Path(".review-rules")
CI_WHERE = "The PR branch is checked out in the working\ndirectory."
CI_INLINE = (
    "Post each finding that concerns specific lines as an inline comment with\n"
    "  `mcp__github_inline_comment__create_inline_comment` (`confirmed: true`)."
)
LOCAL_INLINE = (
    "Return each finding that concerns specific lines in the structured output's `inline`\n  list."
)
CI_GATHER = "`gh pr view {pr} --json title,body,files` and `gh pr diff {pr}`."
LOCAL = """
## Running locally

This review runs on the owner's machine, not in CI. The PR branch is checked out at `{tree}`,
not in the working directory: read the PR's files there. The rules are under `{rules}/`.

There is no tool for inline comments. Return each in the structured output's `inline` list as
`{{path, line, body}}`: `path` from the repository's root, and `line` an added or context line of
the diff, on the new side. local-ci posts them.
"""


def from_base(base: str, path: str) -> str | None:
    # cat-file blob, not show: `git show base:docs` prints a directory listing and succeeds.
    shown = subprocess.run(
        ["git", "cat-file", "blob", f"{base}:{path}"], capture_output=True, text=True
    )
    return shown.stdout if shown.returncode == 0 else None


def missing_standards(base: str, standards: str) -> str | None:
    """Why the review can't run, if `base` has no `standards` file to judge a PR against."""
    if from_base(base, standards) is not None:
        return None
    return (
        f"Review: no {standards} on {base}. The review judges a PR against the "
        f"repository's coding standards; add {standards} to the base branch, or set "
        "the workflow's `standards` input to the file that holds them."
    )


def includes(review: str) -> list[str]:
    """The paths of `REVIEW.md` lines that are only `@<path>`, if they stay inside the repo."""
    paths = [line.strip()[1:] for line in review.splitlines() if line.strip().startswith("@")]
    return [p for p in paths if ".." not in PurePosixPath(p).parts]


def copy_rules(base: str, paths: list[str], rules_dir: Path) -> list[str]:
    """Copies each rules file `base` has into `rules_dir`, with the files `REVIEW.md` includes."""
    shutil.rmtree(rules_dir, ignore_errors=True)
    copied: list[str] = []
    pending = list(paths)
    while pending:
        path = pending.pop(0)
        text = None if path in copied else from_base(base, path)
        if text is None:
            continue
        (rules_dir / path).parent.mkdir(parents=True, exist_ok=True)
        (rules_dir / path).write_text(text)
        copied.append(path)
        if path == "REVIEW.md":
            pending += includes(text)
    return copied


def render(rules_dir: Path, copied: list[str], **fields: object) -> str:
    rules = "\n".join(f"- `{rules_dir / path}`" for path in copied)
    template = Template(files("devtool").joinpath("review_prompt.md").read_text())
    return template.substitute(rules=rules, **fields)


def earlier_threads(repo: str, pr: int, query: Query, reviewers: tuple[str, ...]) -> str:
    """The reviewer's earlier threads on the PR, each with its replies, as a Markdown list."""
    found = [
        t for t in threads(repo, pr, query) if by_reviewer(t["comments"]["nodes"][0], reviewers)
    ]
    if not found:
        return "No earlier review threads."
    lines = []
    for thread in found:
        where = f"{thread['path']}:{thread['line']}" if thread["line"] else thread["path"]
        state = "resolved" if thread["isResolved"] else "open"
        lines.append(f"- `{where}`, {state}")
        for comment in thread["comments"]["nodes"]:
            first, *rest = comment["body"].splitlines() or [""]
            lines.append(f"  - {login(comment)}: {first}")
            lines += [f"    {line}" for line in rest]
    return "\n".join(lines)


def main(argv: list[str], stdin: TextIO = sys.stdin, query: Query = gh_graphql) -> int:
    parser = argparse.ArgumentParser(prog="devtool review-prompt", description=__doc__)
    parser.add_argument("--base", required=True, help="the PR's base ref, e.g. origin/main")
    parser.add_argument("--repo", required=True, help="owner/name of the PR's repository")
    parser.add_argument("--pr", type=int, required=True, help="the PR number")
    parser.add_argument("--standards", default="CODING_STANDARDS.md", help="required")
    parser.add_argument("--spec", default="SPEC.md", help="used if the base branch has it")
    parser.add_argument(
        "--reviewer",
        action="append",
        help="the app login (a Bot) whose threads are the review's; repeatable, `claude` if none",
    )
    parser.add_argument(
        "--local",
        type=lambda tree: Path(tree).resolve(),
        help="the PR's tree, for a review local-ci runs",
    )
    args = parser.parse_args(argv)

    missing = missing_standards(args.base, args.standards)
    if missing:
        print(missing, file=sys.stderr)
        return 1
    rules_dir = args.local / RULES_DIR if args.local else RULES_DIR
    copied = copy_rules(args.base, [args.standards, "CLAUDE.md", args.spec, "REVIEW.md"], rules_dir)
    try:
        earlier = earlier_threads(args.repo, args.pr, query, tuple(args.reviewer or [REVIEWER]))
    except QueryError as error:
        print(f"Review: can't read PR #{args.pr}'s review threads: {error}", file=sys.stderr)
        print(
            "  The job needs `pull-requests: read` and GH_TOKEN set. Grant it in the calling "
            "workflow, then re-run this job.",
            file=sys.stderr,
        )
        return 1
    prompt = render(
        rules_dir,
        copied,
        repo=args.repo,
        pr=args.pr,
        earlier=earlier,
        where=f"The PR branch is checked out at `{args.local}`." if args.local else CI_WHERE,
        inline=LOCAL_INLINE if args.local else CI_INLINE,
        local=LOCAL.format(tree=args.local, rules=rules_dir) if args.local else "",
        gather=CI_GATHER.format(pr=args.pr),
    )
    print(prompt, end="")
    return 0
