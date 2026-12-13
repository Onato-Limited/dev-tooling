"""Run a PR's planned checks on this machine."""

import contextlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from importlib.metadata import version
from pathlib import Path
from typing import Protocol

from devtool import (
    codeowners,
    main_audit,
    merge_when_green,
    pr_create,
    pr_shape,
    pr_size,
    protected_paths,
    required_checks,
    review_threads,
    secrets_report,
)
from devtool.local_ci import (
    RESULTS_HEADING,
    TOML,
    BadToml,
    Devtool,
    NoRequiredChecks,
    Shell,
    Unplannable,
    app_slug,
    plan,
    posted_rows,
    read_at,
    retro_required,
    wrong_version,
)
from devtool.local_ci_review import OffTheDiff, run_review
from devtool.merge_decision import (
    FAILURE,
    SUCCESS,
    UpdateBranch,
    Wait,
    merge_blockers,
    merge_decision,
)
from devtool.merge_decision import PullRequest as MergeView
from devtool.merge_when_green import GitHubError
from devtool.ralph_config import ConfigError
from devtool.ralph_token import TokenError
from devtool.review_threads import QueryError

LOCAL_CI = "devtool local-ci"
LOGS = Path.home() / ".cache" / "devtool" / "local-ci"
TOKENS = ("GH_TOKEN", "GITHUB_TOKEN")
PASS, FAIL = "pass", "fail"
SIZE_DIFF = ["-c", "core.quotePath=false", "diff", "-z", "--numstat"]
OWNERS_DIFF = ["-c", "core.quotePath=false", "diff", "-z", "--name-only", "--no-renames"]
SHAPE_DIFF = ["-c", "core.quotePath=false", "diff", "-U0"]
GITLEAKS_FLAGS = ["--redact", "--no-banner", "--exit-code", "2", "--report-format", "json"]
# Where GitHub looks for CODEOWNERS, in its order.
OWNERS_PLACES = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


MERGE_VIEW_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{ {merge_when_green.PR_FIELDS} }}
  }}
}}
"""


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
    def viewer(self) -> str | None: ...
    def fetch(self, repository: str, path: str, ref: str) -> str: ...
    def query(self, text: str, variables: dict) -> dict: ...
    def reviews(self, repository: str, number: int) -> list[dict]: ...
    def labels(self, repository: str, number: int) -> list[str]: ...
    def merged_pr(self, sha: str) -> tuple[int, str] | None: ...
    def pr_numbers(self, sha: str) -> set[int]: ...
    def posted_results(
        self, repository: str, number: int, head: str, login: str
    ) -> list[tuple[str, str]] | None: ...
    def merge_view(self, repository: str, number: int) -> MergeView: ...
    def merge(self, repository: str, number: int, title: str, body: str, sha: str) -> str: ...
    def update_branch(self, repository: str, number: int, sha: str) -> None: ...
    def parents(self, repository: str, sha: str) -> int: ...
    def commit_comment(self, repository: str, sha: str, body: str) -> None: ...
    def raise_alarm(self, repository: str, alarm: str) -> None: ...
    def ready_to_comment(self) -> None: ...
    def comment(self, repository: str, number: int, body: str) -> None: ...
    def inline_comment(
        self, repository: str, number: int, commit: str, path: str, line: int, body: str
    ) -> None: ...
    def file_comment(
        self, repository: str, number: int, commit: str, path: str, body: str
    ) -> None: ...


@dataclass(frozen=True)
class Context:
    pr: PullRequest | None  # none for a branch checked before its push
    base: str
    tree: Path
    forge: Forge
    scratch: Path
    logs: Path  # where a failed check keeps what its log names
    head: str = ""  # the commit checked out in `tree`


def diff(ctx: Context, args: list[str]) -> str:
    """The PR's diff from where it left its base, as its job's step reads it. A line that isn't
    UTF-8 comes through as surrogate escapes, which pr-shape expects."""
    return subprocess.run(
        # The base's .gitattributes: the PR's could mark its own code `-diff`.
        ["git", f"--attr-source={ctx.base}", *args, f"{ctx.base}...HEAD"],
        cwd=ctx.tree,
        check=True,
        capture_output=True,
        errors="surrogateescape",
    ).stdout


def flags(step: Devtool) -> list[str]:
    """The step's inputs as its job passes them: an empty one isn't passed."""
    return [
        word
        for key, value in step.inputs.items()
        if (flag := step.job.flags[key]) and value
        for word in (flag, value)
    ]


def reviews_file(ctx: Context) -> str:
    # Only local-ci reads this file back, so any name in the scratch directory would do.
    path = ctx.scratch / "reviews.json"  # pragma: no mutate
    path.write_text(json.dumps(ctx.forge.reviews(ctx.pr.repo, ctx.pr.number) if ctx.pr else []))
    return str(path)


def author(ctx: Context) -> list[str]:
    return ["--author", ctx.pr.author] if ctx.pr else []


def run_size(ctx: Context, step: Devtool) -> int:
    # The job runs in the PR's checkout, where pr-size finds the PR's own exclude file.
    argv = [*flags(step), "--reviews", reviews_file(ctx), *author(ctx)]
    argv += ["--exclude-file", str(ctx.tree / ".github" / "pr-size-exclude")]
    return pr_size.main(argv, stdin=io.StringIO(diff(ctx, SIZE_DIFF)))


def owners_text(ctx: Context) -> str | None:
    """The base's CODEOWNERS, from the first place GitHub looks that has one."""
    found = (read_at(ctx.base, place) for place in OWNERS_PLACES)
    return next((t for t in found if t is not None), None)


def run_codeowners(ctx: Context, step: Devtool) -> int:
    # Left missing when the base has none. Only local-ci reads it back, so any name in the
    # scratch directory would do.
    owners = ctx.scratch / "CODEOWNERS"  # pragma: no mutate
    if (text := owners_text(ctx)) is not None:
        owners.write_text(text)
    argv = ["--codeowners", str(owners), "--reviews", reviews_file(ctx), *author(ctx)]
    changed = diff(ctx, OWNERS_DIFF)
    with contextlib.chdir(ctx.tree):  # where the owner gate reads the PR's workflows
        return codeowners.main([*argv, "--base", ctx.base], stdin=io.StringIO(changed))


def run_protected_paths(ctx: Context, step: Devtool) -> int:
    allowed = step.inputs["protected-paths-allow-additions"].lower() == "true"
    only = ["--diff-filter=MDT"] if allowed else []  # every change but an added file
    return protected_paths.main(flags(step), stdin=io.StringIO(diff(ctx, [*OWNERS_DIFF, *only])))


def run_pr_shape(ctx: Context, step: Devtool) -> int:
    # Only local-ci reads this file back, so any name in the scratch directory would do.
    body = ctx.scratch / "body.md"  # pragma: no mutate
    body.write_text(ctx.pr.body)
    # Only local-ci reads this file back, so any name in the scratch directory would do.
    labels = ctx.scratch / "labels.txt"  # pragma: no mutate
    labels.write_text("".join(f"{name}\n" for name in ctx.forge.labels(ctx.pr.repo, ctx.pr.number)))
    argv = ["--title", ctx.pr.title, "--body-file", str(body), *flags(step)]
    argv += ["--author", ctx.pr.author, "--labels-file", str(labels)]
    return pr_shape.main(argv, stdin=io.StringIO(diff(ctx, SHAPE_DIFF)))


def run_secrets(ctx: Context, step: Devtool) -> int:
    gitleaks = shutil.which("gitleaks")
    if gitleaks is None:
        print(
            "No gitleaks on your PATH. Install it (`brew install gitleaks`, or a release from "
            "https://github.com/gitleaks/gitleaks/releases), then run local-ci again."
        )
        # Any exit but 0 fails the check, and nothing else reads this one.
        return 1  # pragma: no mutate
    # Only local-ci reads this file back, so any name in the scratch directory would do.
    report = ctx.scratch / "gitleaks.json"  # pragma: no mutate
    # Two dots, as the job's --log-opts: the commits on the PR's branch, not the diff.
    command = [gitleaks, "git", f"--log-opts={ctx.base}..HEAD", *GITLEAKS_FLAGS]
    done = subprocess.run(
        [*command, "--report-path", str(report)],
        cwd=ctx.tree,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        errors="replace",  # which reads its output as text too
    )
    print(done.stdout, end="")
    if done.returncode not in (0, 2):  # 2: it found leaks; anything else: it failed to run
        print(f"gitleaks failed to run (exit {done.returncode})")
        return done.returncode
    return secrets_report.main(["--report", str(report)])


def run_mutation_test(ctx: Context, step: Devtool) -> int:
    """The PR's own `make mutation-test`, scoped to its base as the workflow scopes it."""
    env = {key: value for key, value in os.environ.items() if key not in TOKENS}
    done = subprocess.run(
        ["make", "--no-print-directory", "mutation-test", f"BASE={ctx.base}"],
        cwd=ctx.tree,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    print(done.stdout, end="")
    return done.returncode


Runner = Callable[[Context, Devtool], int]
# A branch checked before its push has no PR for these to read.
NEEDS_PR = {"review-threads", "pr-shape", "review-prompt + claude -p"}
# Each exits 1 only when an approving review is missing, and these say whether one could pass
# it. A branch has no reviews yet.
APPROVABLE: dict[str, Callable[[Context, Devtool], bool]] = {
    "pr-size": lambda ctx, step: bool(step.inputs.get("approver")),
    "codeowners": lambda ctx, step: (
        not codeowners.unapprovable(owners_text(ctx) or "", diff(ctx, OWNERS_DIFF))
    ),
}
SKIPPED, NEEDS_APPROVAL = "skipped, it needs a PR", "needs approval"

RUNNERS: dict[str, Runner] = {
    "required-checks": lambda ctx, step: required_checks.main(
        ["--root", str(ctx.tree)], fetch=ctx.forge.fetch
    ),
    "review-threads": lambda ctx, step: review_threads.main(
        ["--repo", ctx.pr.repo, "--pr", str(ctx.pr.number)], query=ctx.forge.query
    ),
    "pr-size": run_size,
    "codeowners": run_codeowners,
    "protected-paths": run_protected_paths,
    "pr-shape": run_pr_shape,
    "gitleaks + secrets-report": run_secrets,
    "review-prompt + claude -p": run_review,
    "make mutation-test": run_mutation_test,
}


def authors(viewer: str | None, ref: str) -> set[str]:
    """Who local-ci runs PRs by: the person running it, if any, and the Ralph app if there is
    one."""
    slug = app_slug(ref)
    return ({viewer} if viewer else set()) | ({f"app/{slug}"} if slug else set())


def is_threads(item: tuple) -> bool:
    step = item[1]
    return isinstance(step, Devtool) and step.job.command == "review-threads"


def run_step(ctx: Context, step: object, log: io.StringIO) -> str:
    """The step's result: pass, fail, or why it wasn't run."""
    if isinstance(step, Unplannable):
        return f"not run: {step}"
    if isinstance(step, Shell):
        env = {key: value for key, value in os.environ.items() if key not in TOKENS}
        # The tree is a worktree of this checkout, so the base's remote ref resolves in it.
        env |= {
            **(
                {"LOCAL_CI_PR": str(ctx.pr.number), "LOCAL_CI_TITLE": ctx.pr.title}
                if ctx.pr
                else {}
            ),
            "LOCAL_CI_BASE": ctx.base,
            "LOCAL_CI_HEAD": ctx.head,
        }
        # One stream, so an error stays next to the output it came after.
        done = subprocess.run(
            step.command,
            shell=True,
            cwd=ctx.tree,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            errors="replace",  # which also reads the output as text
        )
        log.write(done.stdout)
        return PASS if done.returncode == 0 else FAIL
    assert isinstance(step, Devtool)
    if ctx.pr is None and step.job.command in NEEDS_PR:
        return SKIPPED
    runner = RUNNERS[step.job.command]
    with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        try:
            code = runner(ctx, step)
        except SystemExit:  # argparse refusing an input the caller's `with:` passed
            return FAIL
    approvable = APPROVABLE.get(step.job.command)
    if code == 1 and ctx.pr is None and approvable and approvable(ctx, step):
        return NEEDS_APPROVAL
    return PASS if code == 0 else FAIL


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def run_all(ctx: Context, steps: list, kept_in: Path) -> list[tuple[str, str]]:
    """Each check's name and its result, in the order they ran. A failed check's log is kept in
    `kept_in`."""
    results = []
    for name, step in steps:
        log = io.StringIO()
        result = run_step(ctx, step, log)
        results.append((name, result))
        print(f"{name}: {result}")
        if result in (FAIL, NEEDS_APPROVAL):
            kept = kept_in / f"{slug(name)}.log"
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_text(log.getvalue(), errors="surrogateescape")  # as diff() decodes
            print(f"  the whole log: {kept}")
    return results


def results_comment(pr: PullRequest, results: list[tuple[str, str]]) -> str:
    rows = "".join(f"| {name} | {result} |\n" for name, result in results)
    # The OS, not the hostname, which often names its owner: the comment may be public.
    machine = f"{platform.system()} {platform.machine()}"
    return (
        f"{RESULTS_HEADING}\n\nOn {machine}, at {pr.head}, with devtool "
        f"{version(__package__)}.\n\n| Check | Result |\n|---|---|\n{rows}\n"
        "GitHub still shows the jobs that couldn't start as failed. These results are the ones "
        "that count.\n"
    )


def merge_green(
    pr: PullRequest, results: list[tuple[str, str]], forge: Forge, base: str
) -> int | UpdateBranch:
    """Merges the PR as merge-when-green would, with the local results in place of the check
    runs, which hold failures for the jobs that couldn't start."""
    seen = forge.merge_view(pr.repo, pr.number)
    if seen.head_sha != pr.head:
        print(
            f"PR #{pr.number} is at {seen.head_sha[:7]} now, not {pr.head[:7]}, where the checks "
            "ran. Run local-ci again on the new head."
        )
        return 1
    local = {name: SUCCESS if result == PASS else FAILURE for name, result in results}
    required = [name for name, _ in results]
    decision = merge_decision(
        replace(seen, checks=seen.checks | local), required, retro_required(base)
    )
    if isinstance(decision, Wait):
        print(f"PR #{pr.number} waits: {decision.reason}")
        return 1
    if isinstance(decision, UpdateBranch):
        forge.update_branch(pr.repo, pr.number, decision.sha)
        return decision
    merged_as = forge.merge(pr.repo, pr.number, decision.title, decision.body, decision.sha)
    print(f"PR #{pr.number} merged: {decision.title}")
    try:
        return audit_merge(pr, local, forge, merged_as)
    except (GitHubError, QueryError) as error:
        print(
            f"PR #{pr.number} merged as {merged_as}, but its audit couldn't be recorded: {error}\n"
            "  The app's token needs read and write access to Contents (the commit comment) and "
            f"Issues (the alarm) here. Until that commit has the app's `{main_audit.LOCAL_AUDIT}` "
            "comment, the Ralph loop won't start: audit it by hand, then post that comment as "
            "the app."
        )
        return 1


def audit_merge(
    pr: PullRequest,
    local: dict[str, str],
    forge: Forge,
    sha: str,
    found_by: str = "",
    earlier: str | None = None,
) -> int:
    """Audits the merge as main-audit would, which can't run when Actions can't. `earlier` is
    the commit before `sha` when the same PR's commits put it there. A clean audit is posted on
    the commit, where the Ralph loop reads it; a violation raises the alarm."""
    merged = main_audit.MergedPR(pr.number, sha, local)
    before = [main_audit.Commit(earlier, 1, merged)] if earlier else []
    commits = [*before, main_audit.Commit(sha, forge.parents(pr.repo, sha), merged)]
    violations = main_audit.commit_violations(commits, list(local))  # a merge forces no push
    if violations:
        alarm = main_audit.report(
            violations, f"{found_by or f'{LOCAL_CI} --merge'} of PR #{pr.number}"
        )
        print(f"PR #{pr.number}: the audit run locally found:\n{alarm}")
        forge.raise_alarm(pr.repo, alarm)
        return 1
    machine = f"{platform.system()} {platform.machine()}"
    forge.commit_comment(
        pr.repo,
        sha,
        f"{main_audit.LOCAL_AUDIT}\n\nPR #{pr.number} merged as {sha} by squash, at "
        f"{pr.head}, with every required check green when run locally: {', '.join(local)}."
        f"\n\nOn {machine}, with devtool {version(__package__)}. It stands for main-audit, which "
        "couldn't run.\n",
    )
    return 0


def fetch(number: int, forge: Forge) -> PullRequest | None:
    """The PR, with its base and head fetched from origin."""
    pr = forge.pull(number)
    try:
        git("fetch", "origin", pr.base, f"refs/pull/{number}/head")
    except subprocess.CalledProcessError as error:
        print(f"Can't fetch PR #{number} from origin: {error.stderr.strip()}")
        return None
    return pr


def fetched(number: int, forge: Forge) -> tuple[PullRequest, str] | None:
    """The PR and its base, fetched, if local-ci may run it here."""
    if not (pr := fetch(number, forge)):
        return None
    base = f"origin/{pr.base}"
    viewer = forge.viewer()
    allowed = authors(viewer, base)
    if pr.author not in allowed and viewer is None:
        print(
            f"PR #{number} is by {pr.author}. local-ci in a Ralph session runs only the Ralph "
            "app's PRs."
        )
        return None
    if pr.author not in allowed:
        print(
            f"PR #{number} is by {pr.author}. local-ci runs only PRs by {viewer} or the Ralph "
            "app, since the PR's code runs here as you."
        )
        return None
    return pr, base


def mergeable(pr: PullRequest, forge: Forge, base: str) -> bool:
    """Whether nothing but its checks keeps the PR from merging, so a run doesn't spend its
    checks on a PR that would wait. Each thing that does is listed."""
    try:
        blockers = merge_blockers(forge.merge_view(pr.repo, pr.number), retro_required(base))
    except (GitHubError, QueryError) as error:
        print(
            f"Can't read PR #{pr.number}'s merge state, so no check is run: {error}\n"
            "The `gh` login running local-ci needs to read the PR. Run it again once it can."
        )
        return False
    if blockers:
        print(f"PR #{pr.number} can't merge, so no check is run:")
        print("".join(f"- {blocker}\n" for blocker in blockers), end="")
        print(
            f"Fix each, then run local-ci --merge again. `devtool local-ci {pr.number}` without "
            "--merge runs the checks, and its review-threads log names each blocking thread."
        )
    return not blockers


def merge_step(
    pr: PullRequest, results: list[tuple[str, str]], forge: Forge, base: str
) -> int | UpdateBranch:
    try:
        return merge_green(pr, results, forge, base)
    except (GitHubError, QueryError) as error:
        print(
            f"PR #{pr.number}'s checks ran and their results are posted, but GitHub refused the "
            f"merge: {error}\n{merge_when_green.REFUSED_FIX}\nRun local-ci --merge again."
        )
        return 1


def merge_posted(number: int, forge: Forge, sleep: Callable[[float], None] = time.sleep) -> int:
    """The merge step alone, with the results the app posted at the PR's head: for a green PR
    that was waiting, so its checks aren't run again."""
    if not (found := fetched(number, forge)):
        return 1
    pr, base = found
    if (steps := checks_at(base, f"PR #{number}'s base")) is None:
        return 1
    results = forge.posted_results(pr.repo, number, pr.head, f"{app_slug(base)}[bot]")
    if results is None:
        print(f"PR #{number} has no local-ci results at {pr.head[:7]}: run local-ci --merge on it.")
        return 1
    if {name for name, _ in results} != {name for name, _ in steps}:
        print(f"{base} requires other checks than PR #{number}'s results at {pr.head[:7]} hold.")
        return run(number, forge, merge=True, sleep=sleep)
    done = merge_step(pr, results, forge, base)
    return merged_or_run_again(done, pr, forge, LOGS, sleep, 0)


HAND_AUDIT = f"Audit it by hand, then post the app's `{main_audit.LOCAL_AUDIT}` comment on it."


def audit_posted(sha: str, forge: Forge) -> int:
    """Audits a commit on main that a PR merged as some other way than `--merge` (on GitHub, say),
    with the results the app posted at the PR's merged head: what main-audit would do, when
    Actions can't run it. The checks are the ones the PR's base required before it merged."""
    found = forge.merged_pr(sha)
    if found is None:
        print(f"No PR merged as {sha[:7]}: only a PR's squash can be audited. {HAND_AUDIT}")
        return 1
    number, sha = found
    # Unlike a run, an audit runs none of the PR's code, so it's not limited by author: the
    # trust is in the app's results at the head.
    if not (pr := fetch(number, forge)):
        return 1
    before = f"{sha}^"
    if (steps := checks_at(before, f"PR #{number}'s base")) is None:
        return 1
    results = forge.posted_results(pr.repo, number, pr.head, f"{app_slug(before)}[bot]")
    if results is None:
        print(
            f"PR #{number} has no local-ci results at {pr.head[:7]}, the head that merged. "
            f"{HAND_AUDIT}"
        )
        return 1
    if {name for name, _ in results} != {name for name, _ in steps}:
        print(
            f"{before} required other checks than PR #{number}'s results at {pr.head[:7]} hold. "
            f"{HAND_AUDIT}"
        )
        return 1
    if failed := [f"{name}: {result}" for name, result in results if result != PASS]:
        print(
            f"PR #{number} merged at {pr.head[:7]} without every check green: "
            f"{'; '.join(failed)}. {HAND_AUDIT}"
        )
        return 1
    local = {name: "SUCCESS" for name, _ in results}
    # A rebase merge's last commit is the PR's merge_commit_sha too: only the commit before it,
    # if it's the same PR's, tells it from a squash.
    parent = git("rev-parse", before).strip()
    earlier = parent if number in forge.pr_numbers(parent) else None
    return audit_merge(pr, local, forge, sha, f"{LOCAL_CI} --audit {sha}", earlier)


def slug(name: str) -> str:
    return re.sub(r"[^\w.-]+", "-", name)


def checks_at(base: str, whose: str) -> list[tuple[str, Devtool | Shell | Unplannable]] | None:
    """The checks the base requires, if this devtool may run them."""
    if reason := wrong_version(base, version(__package__)):
        print(reason)
        return None
    try:
        return sorted(plan(base), key=is_threads)
    except BadToml as error:
        print(f"Can't read {TOML} at {base}: {error}")
    except NoRequiredChecks:
        print(f"No .github/required-checks at {base}, {whose}. Add it there.")
    return None


MAX_UPDATES = 3
WAIT_STEP, WAIT_STEPS = 5, 12  # GitHub makes an update's merge commit in a few seconds


def run(
    number: int,
    forge: Forge,
    logs: Path = LOGS,
    merge: bool = False,
    blockers_first: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    updates: int = 0,
) -> int:
    """With `blockers_first`, a merge that would wait on something the checks don't decide
    stops before them. The Ralph loop leaves it off: it runs a head in full once, then only the
    merge step, so a blocked head needs its results posted. A PR behind its base has its branch
    updated and is run again on the new head, up to MAX_UPDATES times."""
    if not (found := fetched(number, forge)):
        return 1
    pr, base = found
    if (steps := checks_at(base, f"PR #{number}'s base")) is None:
        return 1
    try:
        forge.ready_to_comment()
    except GitHubError as error:
        print(
            f"Can't post the results to PR #{number}, and they count only once posted, so no "
            f"check is run: {error}"
        )
        return 1
    if blockers_first and not mergeable(pr, forge, base):
        return 1
    print(f"PR #{number} at {pr.head[:7]}, with devtool {version(__package__)}")
    results = checked_out(pr.head, pr, base, forge, steps, logs, logs / str(number))
    try:
        forge.comment(pr.repo, number, results_comment(pr, results))
    except GitHubError as error:
        print(f"Can't post the results to PR #{number}, and they count only once posted: {error}")
        return 1
    if not merge:
        return 0 if all(result == PASS for _, result in results) else 1
    done = merge_step(pr, results, forge, base)
    return merged_or_run_again(done, pr, forge, logs, sleep, updates, blockers_first)


def checked_out(
    head: str,
    pr: PullRequest | None,
    base: str,
    forge: Forge,
    steps: list,
    logs: Path,
    kept_in: Path,
) -> list[tuple[str, str]]:
    """The steps' results, run in a worktree of `head` that is removed after."""
    with tempfile.TemporaryDirectory() as scratch:
        tree = Path(scratch) / "tree"
        git("worktree", "add", str(tree), head)  # a sha, so its HEAD is detached
        try:
            ctx = Context(pr, base, tree, forge, Path(scratch), logs, head)
            return run_all(ctx, steps, kept_in)
        finally:
            git("worktree", "remove", "--force", str(tree))


def run_branch(forge: Forge, logs: Path = LOGS) -> int:
    """The checks that don't need a PR, on the branch as committed, from where it left origin's
    default branch. Nothing is posted."""
    if changed := git("status", "--porcelain").splitlines():
        print(
            "The checkout has uncommitted changes, and local-ci checks the branch as committed: "
            "commit or stash them, then run it again."
        )
        print("\n".join(f"  {line}" for line in changed))
        return 1
    try:
        git("fetch", "origin")
    except subprocess.CalledProcessError as error:
        print(f"Can't fetch from origin: {error.stderr.strip()}")
        return 1
    base = "origin/HEAD"
    try:
        git("rev-parse", base)
    except subprocess.CalledProcessError:
        print(
            "origin has no default branch here. Run `git remote set-head origin --auto`, then "
            "local-ci again."
        )
        return 1
    branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    head = git("rev-parse", "HEAD").strip()
    if (steps := checks_at(base, "the branch's base")) is None:
        return 1
    print(f"Branch {branch} at {head[:7]}, with devtool {version(__package__)}. Nothing is posted.")
    results = checked_out(head, None, base, forge, steps, logs, logs / slug(branch))
    return 1 if any(result == FAIL for _, result in results) else 0


def merged_or_run_again(
    done: int | UpdateBranch,
    pr: PullRequest,
    forge: Forge,
    logs: Path,
    sleep: Callable[[float], None],
    updates: int,
    blockers_first: bool = False,
) -> int:
    """The merge step's exit code; or, when it updated a branch that was behind, a run of the
    checks on the new head and its merge."""
    if not isinstance(done, UpdateBranch):
        return done
    updates += 1
    if updates == MAX_UPDATES:
        print(
            f"PR #{pr.number} was behind {pr.base} {MAX_UPDATES} times in this run, and its "
            f"branch has been updated again. Run local-ci --merge again once {pr.base} is quiet."
        )
        return 1
    if not (head := moved_head(pr, forge, sleep)):
        print(
            f"PR #{pr.number} is behind {pr.base}: updated its branch, but GitHub hasn't moved "
            "its head after a minute. Run local-ci again on the new head."
        )
        return 1
    print(
        f"PR #{pr.number} is behind {pr.base}: updated its branch, so the checks run again on "
        f"{head[:7]}."
    )
    return run(pr.number, forge, logs, True, blockers_first, sleep, updates)


def moved_head(pr: PullRequest, forge: Forge, sleep: Callable[[float], None]) -> str | None:
    """The PR's head once GitHub has moved it off the one the checks ran on, if it does in time."""
    for _ in range(WAIT_STEPS):
        sleep(WAIT_STEP)
        with contextlib.suppress(GitHubError, QueryError):
            if (head := forge.merge_view(pr.repo, pr.number).head_sha) != pr.head:
                return head
    return None


@dataclass
class GhForge:
    """GitHub through `gh`: reads with the token of whoever runs local-ci, the results comment
    with the project's app's."""

    run: Callable = subprocess.run
    urlopen: Callable = urllib.request.urlopen
    root: Path | None = None  # the caller's checkout, holding .ralph/config; else git finds it

    def _gh(self, *args: str, env: dict[str, str] | None = None) -> str:
        result = self.run(["gh", *args], capture_output=True, text=True, env=env)
        if result.returncode != 0:
            raise GitHubError(f"gh {' '.join(args[:2])}: {result.stderr.strip()}")
        return result.stdout

    def pull(self, number: int) -> PullRequest:
        fields = "number,headRefOid,baseRefName,author,title,body"
        found = json.loads(self._gh("pr", "view", str(number), "--json", fields))
        return PullRequest(
            found["number"],
            self._repository(),
            found["headRefOid"],
            found["baseRefName"],
            found["author"]["login"],
            found["title"],
            found["body"],
        )

    def _repository(self) -> str:
        return self._gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()

    def viewer(self) -> str | None:
        """Who is running local-ci. None in a Ralph session, which acts as the app: GitHub
        refuses `user` to an installation token."""
        if os.environ.get("RALPH_TOKEN_FILE"):
            return None
        return self._gh("api", "user", "-q", ".login").strip()

    def fetch(self, repository: str, path: str, ref: str) -> str:
        return required_checks.gh_fetch(repository, path, ref, run=self.run)

    def query(self, text: str, variables: dict) -> dict:
        return review_threads.gh_graphql(text, variables, run=self.run)

    def reviews(self, repository: str, number: int) -> list[dict]:
        path = f"repos/{repository}/pulls/{number}/reviews"
        lines = self._gh("api", "--paginate", path, "--jq", ".[]").split("\n")
        return [json.loads(line) for line in lines if line]

    def app_token(self) -> str:
        """A fresh token for the project's app: each is minted, as Tokens does."""
        try:
            root = self.root or pr_create.repo_root(LOCAL_CI)
            return pr_create.app_token(root, LOCAL_CI, self.run, self.urlopen)
        except (ConfigError, TokenError) as error:
            raise GitHubError(str(error)) from error
        except OSError as error:  # no `security` or `openssl` to run
            raise GitHubError(
                f"{LOCAL_CI} can't get the app's token: {error}. The app's key is read from the "
                "macOS login keychain with `security` and signed with `openssl`: both must be on "
                "the PATH."
            ) from error

    def ready_to_comment(self) -> None:
        """Mints a token, so a run that couldn't post its results stops before any check."""
        self.app_token()

    def _review_comment(self, repository: str, number: int, fields: list[str]) -> None:
        env = {**os.environ, "GH_TOKEN": self.app_token()}
        self._gh("api", f"repos/{repository}/pulls/{number}/comments", *fields, env=env)

    def inline_comment(
        self, repository: str, number: int, commit: str, path: str, line: int, body: str
    ) -> None:
        fields = ["-f", f"commit_id={commit}", "-f", f"path={path}", "-F", f"line={line}"]
        try:
            self._review_comment(
                repository, number, [*fields, "-f", "side=RIGHT", "-f", f"body={body}"]
            )
        except GitHubError as error:
            # GitHub's answer for a line that isn't an added or context line of the diff.
            if "(HTTP 422)" in str(error):
                raise OffTheDiff(str(error)) from error
            raise

    def file_comment(self, repository: str, number: int, commit: str, path: str, body: str) -> None:
        fields = ["-f", f"commit_id={commit}", "-f", f"path={path}", "-f", "subject_type=file"]
        self._review_comment(repository, number, [*fields, "-f", f"body={body}"])

    def comment(self, repository: str, number: int, body: str) -> None:
        token = self.app_token()
        path = f"repos/{repository}/issues/{number}/comments"
        self._gh("api", path, "-f", f"body={body}", env={**os.environ, "GH_TOKEN": token})

    def labels(self, repository: str, number: int) -> list[str]:
        path = f"repos/{repository}/issues/{number}/labels"
        return self._gh("api", "--paginate", path, "--jq", ".[].name").splitlines()

    def merged_pr(self, sha: str) -> tuple[int, str] | None:
        """The PR that merged as `sha` (or a commit it starts) and the commit's full sha. A PR
        that merged as another commit doesn't count: a rebase merge lists the PR on each of its
        commits."""
        repo = self._repository()
        for pr in json.loads(self._gh("api", f"repos/{repo}/commits/{sha}/pulls")):
            merged = pr["merge_commit_sha"]
            if merged and merged.startswith(sha):
                return pr["number"], merged
        return None

    def pr_numbers(self, sha: str) -> set[int]:
        """Every PR GitHub lists `sha` in."""
        repo = self._repository()
        found = self._gh("api", f"repos/{repo}/commits/{sha}/pulls", "--jq", ".[].number")
        return {int(number) for number in found.split()}

    def posted_results(
        self, repository: str, number: int, head: str, login: str
    ) -> list[tuple[str, str]] | None:
        """The rows of `login`'s newest results comment at `head`; None if there is none."""
        path = f"repos/{repository}/issues/{number}/comments"
        lines = self._gh("api", "--paginate", path, "--jq", ".[]").splitlines()
        return posted_rows(map(json.loads, lines), head, login)

    def merge_view(self, repository: str, number: int) -> MergeView:
        owner, name = re.fullmatch(r"([^/]+)/([^/]+)", repository).groups()
        variables = {"owner": owner, "name": name, "number": number}
        node = self.query(MERGE_VIEW_QUERY, variables)["repository"]["pullRequest"]

        def rest(method: str, path: str) -> dict:  # a snapshot only reads
            return merge_when_green.gh_rest(method, path, run=self.run)

        return merge_when_green.snapshot(repository, node, self.query, rest)

    def _as_app(self, method: str, path: str, fields: dict[str, str]) -> str:
        pairs = [arg for key, value in fields.items() for arg in ("-f", f"{key}={value}")]
        env = {**os.environ, "GH_TOKEN": self.app_token()}
        return self._gh("api", "-X", method, path, *pairs, env=env)

    def merge(self, repository: str, number: int, title: str, body: str, sha: str) -> str:
        fields = {"merge_method": "squash", "commit_title": title, "commit_message": body}
        merged = self._as_app(
            "PUT", f"repos/{repository}/pulls/{number}/merge", fields | {"sha": sha}
        )
        return json.loads(merged)["sha"]

    def update_branch(self, repository: str, number: int, sha: str) -> None:
        path = f"repos/{repository}/pulls/{number}/update-branch"
        self._as_app("PUT", path, {"expected_head_sha": sha})

    def parents(self, repository: str, sha: str) -> int:
        return int(
            self._gh("api", f"repos/{repository}/commits/{sha}", "--jq", ".parents | length")
        )

    def commit_comment(self, repository: str, sha: str, body: str) -> None:
        self._as_app("POST", f"repos/{repository}/commits/{sha}/comments", {"body": body})

    def raise_alarm(self, repository: str, alarm: str) -> None:
        def rest(method: str, path: str, fields: dict | None = None) -> dict:
            return json.loads(self._as_app(method, path, fields or {}))

        print(main_audit.raise_alarm(repository, alarm, self.viewer(), rest, main_audit.AUDIT))
