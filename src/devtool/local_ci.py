"""Run a PR's required checks on this machine, as CI runs them, for when Actions can't."""

import argparse
import re
import shlex
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from typing import TextIO

import yaml

from devtool.required_checks import EXPRESSION, job_label, parse_required, runs_on_pull_requests

DEV_TOOLING = re.compile(r"^Onato-Limited/dev-tooling/\.github/workflows/([\w.-]+)@(.+)$")
TOML = ".github/local-ci.toml"


@dataclass(frozen=True)
class Job:
    """What a dev-tooling job runs, and the flag each input it reads becomes. None: an input
    that only matters on GitHub."""

    command: str
    flags: dict[str, str | None]


@dataclass(frozen=True)
class Workflow:
    """A dev-tooling reusable workflow: its jobs, and its inputs' defaults."""

    jobs: dict[str, Job]
    defaults: dict[str, str]


SIZE = Job("pr-size", {"limit": "--limit", "approver": "--approver"})
CODEOWNERS = Job("codeowners", {})
APPROVAL_DEFAULTS = {"limit": "400", "approver": ""}
JOBS = {
    "pr-policy.yml": Workflow(
        {
            "size": SIZE,
            "protected-paths": Job("protected-paths", {"protected-paths": "--patterns"}),
            "codeowners": CODEOWNERS,
            "required-checks": Job("required-checks", {}),
            "pr-shape": Job(
                "pr-shape",
                {
                    "concurrency-pattern": "--concurrency-pattern",
                    "concurrency-paths": "--concurrency-paths",
                },
            ),
            "secrets": Job("gitleaks + secrets-report", {}),
        },
        {
            **APPROVAL_DEFAULTS,
            "protected-paths": "",
            "concurrency-pattern": "",
            "concurrency-paths": "",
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
                    "effort": "--effort",
                    "standards": "--standards",
                    "spec": "--spec",
                    "allowed-bots": None,
                },
            )
        },
        {
            "model": "",
            "effort": "high",
            "standards": "CODING_STANDARDS.md",
            "spec": "SPEC.md",
            "allowed-bots": "",
        },
    ),
    "review-threads.yml": Workflow({"threads": Job("review-threads", {})}, {}),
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


def workflow_files(ref: str) -> list[str]:
    result = subprocess.run(
        ["git", "ls-tree", "--full-tree", "-z", "--name-only", ref, ".github/workflows/"],
        capture_output=True,
        text=True,
    )
    return sorted(path for path in result.stdout.split("\0") if path.endswith((".yml", ".yaml")))


def dev_tooling_jobs(ref: str) -> dict[str, Devtool | Unplannable]:
    """Each check a dev-tooling job reports on a PR, by name, with what it would run."""
    planned: dict[str, Devtool | Unplannable] = {}
    for path in workflow_files(ref):
        workflow = yaml.safe_load(read_at(ref, path) or "") or {}
        if not runs_on_pull_requests(workflow):
            continue
        for job_id, job in (workflow.get("jobs") or {}).items():
            match = DEV_TOOLING.match(str(job.get("uses", "")))
            if not match or match.group(1) not in JOBS:
                continue
            called = JOBS[match.group(1)]
            given = {key: str(value) for key, value in (job.get("with") or {}).items()}
            for called_job, spec in called.jobs.items():
                name = f"{job_label(job_id, job)} / {called_job}"
                computed = [key for key in spec.flags if EXPRESSION.search(given.get(key, ""))]
                if computed:
                    planned[name] = Unplannable(
                        f"{path.rsplit('/', 1)[-1]} sets `{computed[0]}` from an expression, "
                        "which local-ci can't work out. Give it a literal value."
                    )
                    continue
                inputs = {key: given.get(key, called.defaults[key]) for key in spec.flags}
                planned[name] = Devtool(match.group(1), match.group(2), spec, inputs)
    return planned


class NoRequiredChecks(Exception):
    pass


def plan(ref: str) -> list[tuple[str, Devtool | Shell | Unplannable]]:
    """Each name in the base's required-checks, in order, with what local-ci would run for it."""
    listed = read_at(ref, ".github/required-checks")
    if listed is None:
        raise NoRequiredChecks
    required = parse_required(listed)
    own = tomllib.loads(read_at(ref, TOML) or "").get("checks", {})
    jobs = dev_tooling_jobs(ref)
    planned: list[tuple[str, Devtool | Shell | Unplannable]] = []
    for name in required:
        if name in jobs:
            planned.append((name, jobs[name]))
        elif name in own:
            planned.append((name, Shell(own[name])))
        else:
            missing = f"no local command. Add one under [checks] in {TOML} on the base branch."
            planned.append((name, Unplannable(missing)))
    return planned


def main(argv: list[str], stdin: TextIO = sys.stdin) -> int:
    parser = argparse.ArgumentParser(prog="devtool local-ci", description=__doc__)
    # Required until local-ci can run the checks, so no call passes having run none.
    parser.add_argument(
        "--plan", action="store_true", required=True, help="print each check's command, and stop"
    )
    parser.add_argument("--base", default="origin/HEAD", help="the ref to read the checks from")
    args = parser.parse_args(argv)

    try:
        planned = plan(args.base)
    except NoRequiredChecks:
        print(f"No .github/required-checks at {args.base}. Check --base, and the file.")
        return 1
    for name, step in planned:
        print(f"{name}: {step}")
    return 1 if any(isinstance(step, Unplannable) for _, step in planned) else 0
