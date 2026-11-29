"""Run a PR's required checks on this machine, as CI runs them, for when Actions can't."""

import argparse
import re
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
class Workflow:
    """A dev-tooling reusable workflow: each job with the inputs it reads, and their defaults."""

    jobs: dict[str, tuple[str, ...]]
    defaults: dict[str, str]


APPROVAL_DEFAULTS = {"limit": "400", "approver": ""}
JOBS = {
    "pr-policy.yml": Workflow(
        {
            "size": ("limit", "approver"),
            "protected-paths": ("protected-paths",),
            "codeowners": (),
            "required-checks": (),
            "pr-shape": ("concurrency-pattern", "concurrency-paths"),
            "secrets": (),
        },
        {
            **APPROVAL_DEFAULTS,
            "protected-paths": "",
            "concurrency-pattern": "",
            "concurrency-paths": "",
            "approval-checks": "True",
        },
    ),
    "pr-approval.yml": Workflow(
        {"size": ("limit", "approver"), "codeowners": ()}, APPROVAL_DEFAULTS
    ),
    "claude-review.yml": Workflow(
        {"review": ("model", "effort", "standards", "spec", "allowed-bots")},
        {
            "model": "",
            "effort": "high",
            "standards": "CODING_STANDARDS.md",
            "spec": "SPEC.md",
            "allowed-bots": "",
        },
    ),
    "review-threads.yml": Workflow({"threads": ()}, {}),
}


def one_line(value: str) -> str:
    return value.strip().replace("\n", "\\n")


@dataclass(frozen=True)
class Devtool:
    """One of dev-tooling's jobs, called at `ref`, with the inputs it reads."""

    workflow: str
    ref: str
    job: str
    inputs: dict[str, str]

    def __str__(self) -> str:
        given = ", ".join(f"{key}={one_line(value)}" for key, value in self.inputs.items() if value)
        return f"{self.job} from {self.workflow}@{self.ref}" + (f" ({given})" if given else "")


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
        ["git", "ls-tree", "--name-only", ref, ".github/workflows/"],
        capture_output=True,
        text=True,
    )
    return sorted(path for path in result.stdout.split() if path.endswith((".yml", ".yaml")))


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
            for called_job, reads in called.jobs.items():
                name = f"{job_label(job_id, job)} / {called_job}"
                computed = [key for key in reads if EXPRESSION.search(given.get(key, ""))]
                if computed:
                    planned[name] = Unplannable(
                        f"{path.rsplit('/', 1)[-1]} sets `{computed[0]}` from an expression, "
                        "which local-ci can't work out. Give it a literal value."
                    )
                    continue
                inputs = {key: given.get(key, called.defaults[key]) for key in reads}
                planned[name] = Devtool(match.group(1), match.group(2), called_job, inputs)
    return planned


def plan(ref: str) -> list[tuple[str, Devtool | Shell | Unplannable]]:
    """Each name in the base's required-checks, in order, with what local-ci would run for it."""
    required = parse_required(read_at(ref, ".github/required-checks") or "")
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
    parser.add_argument("--plan", action="store_true", help="print each check's command, and stop")
    parser.add_argument("--base", default="origin/HEAD", help="the ref to read the checks from")
    args = parser.parse_args(argv)

    planned = plan(args.base)
    for name, step in planned:
        print(f"{name}: {step}")
    return 1 if any(isinstance(step, Unplannable) for _, step in planned) else 0
