"""Run a PR's required checks on this machine, as CI runs them, for when Actions can't."""

import argparse
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import TextIO

import yaml

from devtool import review_models
from devtool.gh import GitHubError
from devtool.required_checks import (
    EXPRESSION,
    find,
    job_label,
    parse_required,
    runs_on_pull_requests,
    switched_off,
)

# The heading of the results comment local-ci posts on a PR; the Ralph loop's local mode
# reads the app's comments under it.
RESULTS_HEADING = "## Checks run locally"
PASS, FAIL = "pass", "fail"  # a check's result, run locally

DEV_TOOLING = re.compile(r"^Onato-Limited/dev-tooling/\.github/workflows/([\w.-]+)@(.+)$")
TOML = ".github/local-ci.toml"


@dataclass(frozen=True)
class Job:
    """What a dev-tooling job runs, and the flag each input it reads becomes. None: an input
    that only matters on GitHub."""

    command: str
    flags: dict[str, str | None]
    switch: str | None = None  # the boolean input the job runs only when true


@dataclass(frozen=True)
class Workflow:
    """A dev-tooling reusable workflow: its jobs, and its inputs' defaults."""

    jobs: dict[str, Job]
    defaults: dict[str, str]


SIZE = Job("pr-size", {"limit": "--limit", "approver": "--approver"})
# Only the runner and the toolchain's setup: locally, your machine is both.
MUTATION_INPUTS = ("runs-on", "timeout-minutes", "setup")
CODEOWNERS = Job("codeowners", {})
# In pr-policy.yml, these two run only `if: inputs.approval-checks`.
SWITCHED = "approval-checks"
APPROVAL_DEFAULTS = {"limit": "400", "approver": ""}
JOBS = {
    "pr-policy.yml": Workflow(
        {
            "size": replace(SIZE, switch=SWITCHED),
            "protected-paths": Job(
                "protected-paths",
                {"protected-paths": "--patterns", "protected-paths-allow-additions": None},
            ),
            "codeowners": replace(CODEOWNERS, switch=SWITCHED),
            "required-checks": Job("required-checks", {}),
            "pr-shape": Job(
                "pr-shape",
                {
                    "concurrency-pattern": "--concurrency-pattern",
                    "concurrency-paths": "--concurrency-paths",
                    "approver": "--approver",
                    "max-title-length": "--max-title-length",
                },
            ),
            "secrets": Job("gitleaks + secrets-report", {}),
        },
        {
            **APPROVAL_DEFAULTS,
            "protected-paths": "",
            "protected-paths-allow-additions": "False",
            "concurrency-pattern": "",
            "concurrency-paths": "",
            "max-title-length": "0",
            "approval-checks": "True",
        },
    ),
    "pr-approval.yml": Workflow({"size": SIZE, "codeowners": CODEOWNERS}, APPROVAL_DEFAULTS),
    "claude-review.yml": Workflow(
        {
            "review": Job(
                "review-prompt + claude -p",
                {
                    "model": "--model",
                    "fallback-model": None,
                    "effort": "--effort",
                    "standards": "--standards",
                    "spec": "--spec",
                    "allowed-bots": None,
                },
            )
        },
        {
            "model": "",
            "fallback-model": "",
            "effort": "high",
            "standards": "CODING_STANDARDS.md",
            "spec": "SPEC.md",
            "allowed-bots": "",
        },
    ),
    "review-threads.yml": Workflow({"threads": Job("review-threads", {})}, {}),
    "mutation-test.yml": Workflow(
        {"mutation-test": Job("make mutation-test", dict.fromkeys(MUTATION_INPUTS))},
        {"runs-on": "ubuntu-latest", "timeout-minutes": "60", "setup": "make bootstrap"},
    ),
}


def one_line(value: str) -> str:
    return value.strip().replace("\n", "\\n")


@dataclass(frozen=True)
class Devtool:
    """One of dev-tooling's jobs, called at `ref`, with the inputs it reads."""

    workflow: str
    ref: str
    job: Job
    inputs: dict[str, str]

    def __str__(self) -> str:
        words = [self.job.command]
        for key, value in self.inputs.items():
            flag = self.job.flags[key]
            if flag and value:
                words += [flag, shlex.quote(one_line(value))]
        return f"{' '.join(words)} ({self.workflow}@{self.ref})"


@dataclass(frozen=True)
class Shell:
    command: str

    def __str__(self) -> str:
        return f"$ {self.command}"


class Unplannable(Exception):
    """A required check local-ci can't work out a command for; the message says why."""


def read_at(ref: str, path: str) -> str | None:
    result = subprocess.run(["git", "show", f"{ref}:{path}"], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def app_slug(ref: str) -> str | None:
    """The Ralph app's slug, from `.ralph/config` at `ref`, if the project has one."""
    return slug_in(read_at(ref, ".ralph/config"))


def slug_in(config: str | None) -> str | None:
    """The Ralph app's slug in a `.ralph/config`'s text, if it names one."""
    found = config and re.search(r"^\s*app_slug\s*=\s*(\S+)", config, re.M)
    return found.group(1) if found else None


def posted_rows(comments: Iterable[dict], head: str, login: str) -> list[tuple[str, str]] | None:
    """The rows of `login`'s newest results comment at `head`, of a PR's issue comments as the
    REST API gives them; None if there is none."""
    posted = None
    for comment in comments:
        body = comment["body"]
        by_app = (comment["user"]["login"], comment["user"]["type"]) == (login, "Bot")
        if by_app and body.startswith(RESULTS_HEADING) and f" at {head}," in body:
            rows = re.findall(r"^\| (.+?) \| (.+?) \|$", body, re.M)
            posted = [(name, result) for name, result in rows if name != "Check"]
    return posted


def workflow_files(ref: str) -> list[str]:
    result = subprocess.run(
        ["git", "ls-tree", "--full-tree", "-z", "--name-only", ref, ".github/workflows/"],
        capture_output=True,
        text=True,
    )
    return sorted(path for path in result.stdout.split("\0") if path.endswith((".yml", ".yaml")))


def workflows(ref: str) -> Iterator[tuple[str, dict]]:
    """Each workflow at `ref`, by its file's name, as YAML: an empty file is an empty dict."""
    for path in workflow_files(ref):
        yield PurePosixPath(path).name, yaml.safe_load(read_at(ref, path) or "") or {}


LOCAL = re.compile(r"^\./\.github/workflows/([\w.-]+)$")


def is_dev_tooling(ref: str) -> bool:
    """Whether the base is dev-tooling itself. A pyproject.toml it can't read says it isn't."""
    if (pyproject := read_at(ref, "pyproject.toml")) is None:
        return False
    try:
        project = tomllib.loads(pyproject).get("project")
    except tomllib.TOMLDecodeError:
        return False
    return isinstance(project, dict) and project.get("name") == "devtool"


def called_workflow(uses: str, here_is_dev_tooling: bool) -> tuple[str, str | None] | None:
    """The dev-tooling workflow file a `uses:` calls, and the ref it's called at: None for a
    call by path, which is at the caller's own ref."""
    match = DEV_TOOLING.match(uses)
    if match:
        return match.group(1), match.group(2)
    # dev-tooling calls its own workflows by path; anywhere else, a same-named file isn't them.
    match = LOCAL.match(uses)
    if match and here_is_dev_tooling:
        return match.group(1), None
    return None


def wrong_version(ref: str, running: str) -> str | None:
    """Why devtool `running` isn't the one the workflows at `ref` call, if it isn't, so that one
    run is one devtool version. Every call counts, whatever its workflow's triggers and whether
    or not its inputs can be planned; dev-tooling's own `./` calls are always the running one."""
    major = running.split(".")[0]
    found: list[tuple[str, str]] = []  # (file, ref), in file order, each once
    for file, workflow in workflows(ref):
        for job in (workflow.get("jobs") or {}).values():
            match = DEV_TOOLING.match(str(job.get("uses")))
            call = (file, match.group(2)) if match else None
            if call and not re.fullmatch(rf"v{major}(\.\d+)*", call[1]) and call not in found:
                found.append(call)
    if not found:
        return None
    (file, called_at), *rest = found
    calls = ", ".join(
        [f"{file} calls dev-tooling at {called_at}", *(f"{f} at {r}" for f, r in rest)]
    )
    return (
        f"{calls}, but this is devtool {running}. Run the devtool its workflows call, or call "
        f"dev-tooling at v{major}."
    )


def retro_required(ref: str) -> bool:
    """Whether a workflow at `ref` calls merge-when-green with `require-retro-notes`."""
    here_is_dev_tooling = is_dev_tooling(ref)
    for _, workflow in workflows(ref):
        for job in (workflow.get("jobs") or {}).values():
            call = called_workflow(str(job.get("uses")), here_is_dev_tooling)
            if call and call[0] == "merge-when-green.yml":
                return str((job.get("with") or {}).get("require-retro-notes")).lower() == "true"
    return False


def dev_tooling_jobs(ref: str) -> dict[str, Devtool | Unplannable]:
    """Each check a dev-tooling job reports on a PR, by name, with what it would run."""
    planned: dict[str, Devtool | Unplannable] = {}
    here_is_dev_tooling = is_dev_tooling(ref)
    for caller, workflow in workflows(ref):
        if not runs_on_pull_requests(workflow):
            continue
        for job_id, job in (workflow.get("jobs") or {}).items():
            call = called_workflow(str(job.get("uses")), here_is_dev_tooling)
            if not call or call[0] not in JOBS:
                continue
            file, called_at = call
            raw = job.get("with") or {}
            for called_job, spec in JOBS[file].jobs.items():
                name = f"{job_label(job_id, job)} / {called_job}"
                planned[name] = planned_job(ref, caller, file, called_at or ref, spec, raw)
    return planned


def planned_job(
    ref: str, caller: str, file: str, called_at: str, spec: Job, raw: dict
) -> Devtool | Unplannable:
    """What one of `file`'s jobs would run, as the `caller` workflow at `ref` calls it with
    `raw`, its `with:`."""
    called = JOBS[file]
    # A key with no value is null in YAML, and arrives on GitHub as empty.
    given = {key: "" if value is None else str(value) for key, value in raw.items()}
    computed = [
        key
        for key, flag in spec.flags.items()
        if flag and key in given and EXPRESSION.search(given[key])
    ]
    if computed:
        return Unplannable(
            f"{caller} sets `{computed[0]}` from an expression, which local-ci can't work out. "
            "Give it a literal value."
        )
    # The table keeps defaults as text; required-checks reads the YAML's values.
    defaults = {spec.switch: called.defaults.get(spec.switch) == "True"}
    gate = {"if": f"inputs.{spec.switch}"} if spec.switch else {}
    if off := switched_off(gate, defaults, raw):
        if off[1] == "expression":
            return Unplannable(
                f"{caller} sets `{spec.switch}` from an expression, which local-ci can't work "
                "out. Give it a literal value."
            )
        return Unplannable(
            f"{caller} sets `{spec.switch}` off, so {file} doesn't run it. Take it out of "
            ".github/required-checks, or turn it on."
        )
    inputs = {key: given.get(key, called.defaults[key]) for key in spec.flags}
    if file == "claude-review.yml":
        try:
            inputs = review_models.resolve(inputs, read_at(ref, review_models.PATH))
        except review_models.ReviewModelError as error:
            return Unplannable(str(error))
    return Devtool(file, called_at, spec, inputs)


class NoRequiredChecks(Exception):
    pass


class BadToml(Exception):
    """local-ci.toml doesn't parse; the message is what tomllib said."""


def plan(ref: str) -> list[tuple[str, Devtool | Shell | Unplannable]]:
    """Each name in the base's required-checks, in order, with what local-ci would run for it."""
    listed = read_at(ref, ".github/required-checks")
    if listed is None:
        raise NoRequiredChecks
    required = parse_required(listed)
    try:
        own = tomllib.loads(read_at(ref, TOML) or "").get("checks", {})
    except tomllib.TOMLDecodeError as error:
        raise BadToml(str(error)) from error
    jobs = dev_tooling_jobs(ref)
    planned: list[tuple[str, Devtool | Shell | Unplannable]] = []
    for name in required:
        # As required-checks matches: a matrix or an expression in a job's name is a wildcard.
        if label := name if name in jobs else find(name, jobs):
            planned.append((name, jobs[label]))
        elif name in own and not isinstance(own[name], str):
            wrong = (
                f"its command in {TOML} isn't a string. Write it as one shell command, such as "
                f'`"{name}" = "make test"`.'
            )
            planned.append((name, Unplannable(wrong)))
        elif name in own:
            planned.append((name, Shell(own[name])))
        else:
            missing = f"no local command. Add one under [checks] in {TOML} on the base branch."
            planned.append((name, Unplannable(missing)))
    return planned


MIN_GIT = (2, 41)  # git --attr-source


def git_version() -> str:
    return subprocess.run(["git", "version"], capture_output=True, text=True).stdout


def too_old(version: str) -> str | None:
    """`git version`'s answer, if it is older than local-ci needs."""
    found = re.search(r"(\d+)\.(\d+)", version)
    if found and (int(found[1]), int(found[2])) < MIN_GIT:
        return version.strip()
    return None


def main(argv: list[str], stdin: TextIO = sys.stdin) -> int:
    parser = argparse.ArgumentParser(prog="devtool local-ci", description=__doc__)
    parser.add_argument(
        "pr", type=int, nargs="?", help="the PR whose checks to run; with none, the branch's"
    )
    parser.add_argument("--plan", action="store_true", help="print each check's command, and stop")
    parser.add_argument("--base", help="--plan's ref to read the checks from (origin/HEAD)")
    parser.add_argument(
        "--merge", action="store_true", help="merge the PR, as merge-when-green would, if green"
    )
    parser.add_argument(
        "--audit",
        metavar="SHA",
        help="audit a commit on main that a PR merged as, from the results posted at its head",
    )
    args = parser.parse_args(argv)
    if args.audit is None and not args.plan and (old := too_old(git_version())):
        print(
            f"local-ci needs git {'.'.join(map(str, MIN_GIT))} or newer, to read .gitattributes "
            f"from the PR's base; this is {old}. Install a newer git, such as Homebrew's, and put "
            "it first on PATH."
        )
        return 1
    if args.audit is not None:
        for given, name in (
            (args.pr, f"the {args.pr}"),
            (args.merge, "--merge"),
            (args.plan, "--plan"),
            (args.base, "--base"),
        ):
            if given:
                parser.error(f"--audit audits a commit on main: drop {name}")
        # Imported here, since both build on this module.
        from devtool import local_ci_forge, local_ci_run

        try:
            return local_ci_run.audit_posted(args.audit, local_ci_forge.GhForge())
        except GitHubError as error:
            print(f"Can't audit {args.audit[:7]}: {error}")
            return 1
    if args.plan and args.merge:
        parser.error("--merge merges a PR: give its number instead of --plan")
    if args.plan and args.pr is not None:
        parser.error(f"--plan prints the plan for --base, not a PR's: drop the {args.pr}")
    if not args.plan:
        if args.merge and args.pr is None:
            parser.error("--merge merges a PR: give its number")
        if args.base is not None:
            parser.error("--base is for --plan: a PR's checks come from its own base")
        # Imported here, since both build on this module.
        from devtool import local_ci_forge, local_ci_run

        if args.pr is None:
            return local_ci_run.run_branch(local_ci_forge.GhForge())
        try:
            return local_ci_run.run(
                args.pr, local_ci_forge.GhForge(), merge=args.merge, blockers_first=args.merge
            )
        except GitHubError as error:
            print(f"Can't run PR #{args.pr}'s checks: {error}")
            return 1

    args.base = args.base or "origin/HEAD"
    try:
        planned = plan(args.base)
    except BadToml as error:
        print(f"Can't read {TOML} at {args.base}: {error}")
        return 1
    except NoRequiredChecks:
        print(f"No .github/required-checks at {args.base}. Check --base, and the file.")
        return 1
    for name, step in planned:
        print(f"{name}: {step}")
    return 1 if any(isinstance(step, Unplannable) for _, step in planned) else 0
