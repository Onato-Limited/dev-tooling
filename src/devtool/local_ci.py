"""Run a PR's required checks on this machine, as CI runs them, for when Actions can't."""

from dataclasses import dataclass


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
