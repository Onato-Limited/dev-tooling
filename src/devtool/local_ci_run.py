"""Run a PR's planned checks on this machine."""

import contextlib
import io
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
from devtool.local_ci import Devtool, Shell, Unplannable, dev_tooling_jobs, plan, read_at

LOGS = Path.home() / ".cache" / "devtool" / "local-ci"
TOKENS = ("GH_TOKEN", "GITHUB_TOKEN")
PASS, FAIL = "pass", "fail"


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


def wrong_version(ref: str) -> str | None:
    """Why this devtool isn't the one the caller's workflows call, if it isn't."""
    running = version("devtool")
    major = running.split(".")[0]
    for step in dev_tooling_jobs(ref).values():
        if not isinstance(step, Devtool) or step.local:
            continue
        if not re.fullmatch(rf"v{major}(\.\d+)*", step.ref):
            return (
                f"{step.caller} calls dev-tooling at {step.ref}, but this is devtool {running}. "
                f"Run the devtool its workflows call, or call dev-tooling at v{major}."
            )
    return None


def is_threads(item: tuple) -> bool:
    step = item[1]
    return isinstance(step, Devtool) and step.job.command == "review-threads"


def run_step(ctx: Context, step: object, log: io.StringIO) -> str:
    """The step's result: pass, fail, or why it wasn't run."""
    if isinstance(step, Unplannable):
        return f"not run: {step}"
    if isinstance(step, Shell):
        env = {key: value for key, value in os.environ.items() if key not in TOKENS}
        done = subprocess.run(
            step.command, shell=True, cwd=ctx.tree, env=env, capture_output=True, text=True
        )
        log.write(done.stdout + done.stderr)
        return PASS if done.returncode == 0 else FAIL
    assert isinstance(step, Devtool)
    runner = RUNNERS.get(step.job.command)
    if runner is None:
        return f"not run: local-ci can't run {step.job.command} yet (#206)"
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
    git("fetch", "-q", "origin", pr.base, f"refs/pull/{number}/head")
    base = f"origin/{pr.base}"
    allowed = authors(forge.viewer(), base)
    if pr.author not in allowed:
        people = " or ".join(sorted(name for name in allowed if not name.startswith("app/")))
        print(
            f"PR #{number} is by {pr.author}. local-ci runs only PRs by {people} or the Ralph "
            "app, since the PR's code runs here as you."
        )
        return 1
    if reason := wrong_version(base):
        print(reason)
        return 1
    steps = sorted(plan(base), key=is_threads)
    print(f"PR #{number} at {pr.head[:7]}, with devtool {version('devtool')}")
    with tempfile.TemporaryDirectory() as scratch:
        tree = Path(scratch) / "tree"
        git("worktree", "add", "-q", "--detach", str(tree), pr.head)
        try:
            passed = run_all(Context(pr, tree, forge), steps, logs)
        finally:
            git("worktree", "remove", "--force", str(tree))
    return 0 if passed else 1
