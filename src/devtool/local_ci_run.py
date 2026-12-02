"""Run a PR's planned checks on this machine."""

import contextlib
import io
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Protocol

from devtool import required_checks, review_threads
from devtool.local_ci import (
    TOML,
    BadToml,
    Devtool,
    NoRequiredChecks,
    Shell,
    Unplannable,
    plan,
    read_at,
    wrong_version,
)
from devtool.merge_when_green import GitHubError

LOGS = Path.home() / ".cache" / "devtool" / "local-ci"
TOKENS = ("GH_TOKEN", "GITHUB_TOKEN")
PASS, FAIL = "pass", "fail"
# The sub-issue of #171 that adds each check local-ci can't run yet.
PENDING = {
    "pr-size": "#206",
    "codeowners": "#206",
    "protected-paths": "#206",
    "pr-shape": "#206",
    "gitleaks + secrets-report": "#206",
    "review-prompt + claude -p": "#189",
}


@dataclass(frozen=True)
class PullRequest:
    number: int
    repo: str
    head: str
    base: str
    author: str
    title: str
    body: str


class Forge(Protocol):
    def pull(self, number: int) -> PullRequest: ...
    def viewer(self) -> str: ...
    def fetch(self, repository: str, path: str, ref: str) -> str: ...
    def query(self, text: str, variables: dict) -> dict: ...


@dataclass(frozen=True)
class Context:
    pr: PullRequest
    tree: Path
    forge: Forge


Runner = Callable[[Context, Devtool], int]
RUNNERS: dict[str, Runner] = {
    "required-checks": lambda ctx, step: required_checks.main(
        ["--root", str(ctx.tree)], fetch=ctx.forge.fetch
    ),
    "review-threads": lambda ctx, step: review_threads.main(
        ["--repo", ctx.pr.repo, "--pr", str(ctx.pr.number)], query=ctx.forge.query
    ),
}


def authors(viewer: str, ref: str) -> set[str]:
    """Who local-ci runs PRs by: the person running it, and the Ralph app if there is one."""
    config = read_at(ref, ".ralph/config") or ""
    slug = re.search(r"^\s*app_slug\s*=\s*(\S+)", config, re.MULTILINE)
    return {viewer} | ({f"app/{slug.group(1)}"} if slug else set())


def is_threads(item: tuple) -> bool:
    step = item[1]
    return isinstance(step, Devtool) and step.job.command == "review-threads"


def run_step(ctx: Context, step: object, log: io.StringIO) -> str:
    """The step's result: pass, fail, or why it wasn't run."""
    if isinstance(step, Unplannable):
        return f"not run: {step}"
    if isinstance(step, Shell):
        env = {key: value for key, value in os.environ.items() if key not in TOKENS}
        # One stream, so an error stays next to the output it came after.
        done = subprocess.run(
            step.command,
            shell=True,
            cwd=ctx.tree,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        log.write(done.stdout)
        return PASS if done.returncode == 0 else FAIL
    assert isinstance(step, Devtool)
    runner = RUNNERS.get(step.job.command)
    if runner is None:
        return f"not run: local-ci can't run {step.job.command} yet ({PENDING[step.job.command]})"
    with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        return PASS if runner(ctx, step) == 0 else FAIL


def git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def run_all(ctx: Context, steps: list, logs: Path) -> bool:
    passed = True
    for name, step in steps:
        log = io.StringIO()
        result = run_step(ctx, step, log)
        passed &= result == PASS
        print(f"{name}: {result}")
        if result == FAIL:
            kept = logs / str(ctx.pr.number) / f"{re.sub(r'[^\w.-]+', '-', name)}.log"
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_text(log.getvalue())
            print(f"  the whole log: {kept}")
    return passed


def run(number: int, forge: Forge, logs: Path = LOGS) -> int:
    pr = forge.pull(number)
    try:
        git("fetch", "-q", "origin", pr.base, f"refs/pull/{number}/head")
    except subprocess.CalledProcessError as error:
        print(f"Can't fetch PR #{number} from origin: {error.stderr.decode().strip()}")
        return 1
    base = f"origin/{pr.base}"
    allowed = authors(forge.viewer(), base)
    if pr.author not in allowed:
        people = " or ".join(sorted(name for name in allowed if not name.startswith("app/")))
        print(
            f"PR #{number} is by {pr.author}. local-ci runs only PRs by {people} or the Ralph "
            "app, since the PR's code runs here as you."
        )
        return 1
    if reason := wrong_version(base, version("devtool")):
        print(reason)
        return 1
    try:
        steps = sorted(plan(base), key=is_threads)
    except BadToml as error:
        print(f"Can't read {TOML} at {base}: {error}")
        return 1
    except NoRequiredChecks:
        print(f"No .github/required-checks at {base}, PR #{number}'s base. Add it there.")
        return 1
    print(f"PR #{number} at {pr.head[:7]}, with devtool {version('devtool')}")
    with tempfile.TemporaryDirectory() as scratch:
        tree = Path(scratch) / "tree"
        git("worktree", "add", "-q", "--detach", str(tree), pr.head)
        try:
            passed = run_all(Context(pr, tree, forge), steps, logs)
        finally:
            git("worktree", "remove", "--force", str(tree))
    return 0 if passed else 1


@dataclass
class GhForge:
    """GitHub through `gh` and the token of whoever runs local-ci."""

    run: Callable = subprocess.run

    def _gh(self, *args: str) -> str:
        result = self.run(["gh", *args], capture_output=True, text=True)
        if result.returncode != 0:
            raise GitHubError(f"gh {' '.join(args[:2])}: {result.stderr.strip()}")
        return result.stdout

    def pull(self, number: int) -> PullRequest:
        fields = "number,headRefOid,baseRefName,author,title,body"
        found = json.loads(self._gh("pr", "view", str(number), "--json", fields))
        repo = self._gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner")
        return PullRequest(
            found["number"],
            repo.strip(),
            found["headRefOid"],
            found["baseRefName"],
            found["author"]["login"],
            found["title"],
            found["body"],
        )

    def viewer(self) -> str:
        return self._gh("api", "user", "-q", ".login").strip()

    def fetch(self, repository: str, path: str, ref: str) -> str:
        return required_checks.gh_fetch(repository, path, ref, run=self.run)

    def query(self, text: str, variables: dict) -> dict:
        return review_threads.gh_graphql(text, variables, run=self.run)
