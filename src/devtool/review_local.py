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

from devtool import local_ci, review_models, review_prompt, review_verdict
from devtool.gh import GitHubError, Run, runner
from devtool.local_ci import Devtool
from devtool.local_ci_review import command, messages, without_inline_denials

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


class Stop(Exception):
    """What stops the review before it gives a verdict, and how to fix it."""


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True)


def review_inputs(base: str) -> dict[str, str] | None:
    """The inputs the base's workflows call claude-review.yml with, so the author can't pick
    the model, effort or rules the review runs on."""
    return next(
        (
            step.inputs
            for step in local_ci.dev_tooling_jobs(base).values()
            if isinstance(step, Devtool) and step.workflow == "claude-review.yml"
        ),
        None,
    )


def checked(base: str, gh: Run | None) -> tuple[dict[str, str], str]:
    """The review's inputs and the repository's name, once nothing stands in the review's way."""
    # Only the exit codes of these `rev-parse` calls count: it echoes a flag it doesn't know, and
    # fails only outside a repository or on a revision that isn't there.
    inside = git("rev-parse", "--is-inside-work-tree")  # pragma: no mutate
    if inside.returncode != 0:
        raise Stop(
            "Review: this isn't a git repository. Run devtool review --local from your checkout "
            "of the branch."
        )
    found = git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")  # pragma: no mutate
    if found.returncode != 0:
        raise Stop(
            f"Review: there is no {base}. Fetch it with `git fetch origin`, or name the base "
            "with --base."
        )
    if git("rev-list", "--count", f"{base}..HEAD").stdout.strip() == "0":
        raise Stop(f"Review: HEAD has no commits that {base} lacks. Commit the change first.")
    models = local_ci.read_at(base, review_models.PATH)
    try:
        review_models.parse(models or "")
    except review_models.ReviewModelError as error:
        raise Stop(str(error)) from None
    inputs = review_inputs(base)
    if inputs is None:
        raise Stop(
            f"Review: no workflow on {base} calls claude-review.yml, so there is no review to "
            "run here."
        )
    missing = review_prompt.missing_standards(base, inputs["standards"])
    if missing:
        raise Stop(missing)
    # A case-insensitive file system, as macOS has, finds a program under any case of its name.
    claude = "claude"  # pragma: no mutate
    if not shutil.which(claude):
        raise Stop("Review: no `claude` on the PATH. Install Claude Code, or put it on the PATH.")
    if gh is None:
        gh_cli = "gh"  # pragma: no mutate  (as for claude)
        if not shutil.which(gh_cli):
            raise Stop(
                "Review: no `gh` on the PATH. Install the GitHub CLI, and sign in with "
                "`gh auth login`."
            )
        gh = runner(subprocess.run)
    try:
        repo = gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], None)
    except GitHubError as error:
        raise Stop(
            f"Review: gh can't name this repository: {error}. Check `gh auth status`, and that "
            "the checkout has a GitHub remote."
        ) from None
    return inputs, repo.strip()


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
        copied = review_prompt.copy_rules(args.base, rules, rules_dir)
        prompt = review_prompt.render(
            rules_dir,
            copied,
            review_prompt.copy_skills(args.base, rules_dir),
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
    if done.returncode != 0:
        raise Stop(
            f"Review: claude exited {done.returncode}. {done.stderr.strip()}\n"
            "Check that `claude` is signed in (`claude -p hi`), then run devtool review --local "
            "again."
        )
    found = without_inline_denials(messages(done.stdout))
    result = next((m for m in reversed(found) if m.get("type") == "result"), {})
    if not isinstance(result.get("structured_output"), dict):
        raise Stop("Review: the run ended without a review. Run devtool review --local again.")
    output, execution = work / "output.json", work / "execution.json"
    output.write_text(json.dumps(result.get("structured_output")))
    execution.write_text(json.dumps(found))
    print_findings(result.get("structured_output"))
    return review_verdict.main(["--output", str(output), "--execution", str(execution)], fix=FIX)


def main(argv: list[str], stdin: TextIO = sys.stdin, gh: Run | None = None) -> int:
    parser = argparse.ArgumentParser(prog="devtool review", description=__doc__)
    parser.add_argument("--local", action="store_true", required=True, help="on this machine")
    parser.add_argument("--base", default="origin/main", help="what the branch is compared with")
    parser.add_argument("--title", help="the PR's title (default: the last commit's subject)")
    parser.add_argument("--body-file", type=Path, help="the PR's body")
    args = parser.parse_args(argv)

    work = Path(tempfile.mkdtemp())
    try:
        inputs, repo = checked(args.base, gh)
        return review(args, inputs, repo, work)
    except Stop as stop:
        print(stop, file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
