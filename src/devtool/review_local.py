"""Run the Claude review on this branch before it has a PR, in a session of its own. It posts
nothing and counts for nothing: the PR's own review still decides."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TextIO

from devtool import local_ci, review_prompt, review_verdict
from devtool.local_ci import Devtool
from devtool.local_ci_review import command, messages, without_inline_denials
from devtool.ralph_github import Run, gh_runner

INPUT_DIR = ".review-pr"
GATHER = (
    "There is no PR yet. Read its title, body and diff from `{d}/title.txt`, `{d}/body.md` and\n"
    "   `{d}/diff.patch`, with Read."
)
LOCAL = """
## Running locally

This review runs on the author's machine before the PR is opened. The branch is checked out at
`{tree}`: read its files there. The rules are under `{rules}/`. Your findings are printed to the
author; nothing is posted.

There is no tool for inline comments. Return each in the structured output's `inline` list as
`{{path, line, body}}`: `path` from the repository's root, and `line` on the new side of the diff.
"""
FIX = "Fix the hard findings, commit, and run devtool review --local again."


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True)


def review_inputs(base: str) -> dict[str, str]:
    """The inputs the base's workflows call claude-review.yml with, so the author can't pick
    the model, effort or rules the review runs on."""
    return next(
        step.inputs
        for step in local_ci.dev_tooling_jobs(base).values()
        if isinstance(step, Devtool) and step.workflow == "claude-review.yml"
    )


def print_findings(output: dict) -> None:
    inline = [f for f in output.get("inline") or [] if isinstance(f, dict)]
    inline.sort(key=lambda f: "hard:" not in str(f.get("body", "")).split("\n")[0])
    for finding in inline:
        print(f"{finding.get('path')}:{finding.get('line')}: {finding.get('body')}\n")
    print(f"{output.get('comment') or ''}\n")


def review(args, inputs: dict[str, str], repo: str, work: Path) -> int:
    tree, empty = work / "tree", work / "cwd"
    empty.mkdir()
    git("worktree", "add", "-q", "--detach", str(tree), "HEAD")
    try:
        given = tree / INPUT_DIR
        given.mkdir()
        title = args.title or git("log", "-1", "--format=%s").stdout.strip()
        given.joinpath("title.txt").write_text(f"{title}\n")
        given.joinpath("body.md").write_text(args.body_file.read_text() if args.body_file else "")
        given.joinpath("diff.patch").write_text(git("diff", f"{args.base}...HEAD").stdout)
        rules_dir = tree / review_prompt.RULES_DIR
        rules = [inputs["standards"], "CLAUDE.md", inputs["spec"], "REVIEW.md"]
        prompt = review_prompt.render(
            rules_dir,
            review_prompt.copy_rules(args.base, rules, rules_dir),
            repo=repo,
            pr="none yet",
            earlier="No earlier review threads.",
            where=f"The branch is checked out at `{tree}`.",
            inline=review_prompt.LOCAL_INLINE,
            local=LOCAL.format(tree=tree, rules=rules_dir),
            gather=GATHER.format(d=given),
        )
        done = subprocess.run(
            command("claude", tree, inputs["model"], inputs["effort"]),
            input=prompt,
            cwd=empty,
            env={**os.environ, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "GH_REPO": repo},
            capture_output=True,
            text=True,
        )
    finally:
        git("worktree", "remove", "--force", str(tree))
    found = without_inline_denials(messages(done.stdout))
    result = next((m for m in reversed(found) if m.get("type") == "result"), {})
    output, execution = work / "output.json", work / "execution.json"
    output.write_text(json.dumps(result.get("structured_output")))
    execution.write_text(json.dumps(found))
    print_findings(result.get("structured_output"))
    return review_verdict.main(["--output", str(output), "--execution", str(execution)], fix=FIX)


def main(argv: list[str], stdin: TextIO = sys.stdin, gh: Run | None = None) -> int:
    parser = argparse.ArgumentParser(prog="devtool review", description=__doc__)
    parser.add_argument(
        "--local", action="store_true", required=True, help="review on this machine"
    )
    parser.add_argument("--base", default="origin/main", help="what the branch is compared with")
    parser.add_argument("--title", help="the PR's title (default: the last commit's subject)")
    parser.add_argument("--body-file", type=Path, help="the PR's body")
    args = parser.parse_args(argv)

    gh = gh or gh_runner(subprocess.run)
    repo = gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], None)
    work = Path(tempfile.mkdtemp())
    try:
        return review(args, review_inputs(args.base), repo.strip(), work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
