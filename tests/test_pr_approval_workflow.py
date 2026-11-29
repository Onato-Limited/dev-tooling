"""pr-approval runs pr-policy's two approval jobs on their own, for review events."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parent.parent / ".github/workflows"
APPROVAL_JOBS = ("size", "codeowners")


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def inputs(workflow):
    return workflow[True]["workflow_call"]["inputs"]


def test_pr_approval_runs_pr_policys_size_and_codeowners_jobs_step_for_step():
    policy, approval = load("pr-policy.yml")["jobs"], load("pr-approval.yml")["jobs"]

    unswitched = {k: v for k, v in policy.items() if k in APPROVAL_JOBS}
    for job in unswitched.values():
        del job["if"]
    assert approval == unswitched


def test_pr_approval_takes_the_inputs_those_jobs_read_as_pr_policy_declares_them():
    policy, approval = inputs(load("pr-policy.yml")), inputs(load("pr-approval.yml"))

    assert approval == {name: policy[name] for name in ("limit", "approver")}


def test_pr_policys_approval_jobs_run_unless_the_caller_turns_them_off():
    policy = load("pr-policy.yml")

    assert inputs(policy)["approval-checks"]["default"] is True
    assert [policy["jobs"][name]["if"] for name in APPROVAL_JOBS] == [
        "${{ inputs.approval-checks }}"
    ] * 2
