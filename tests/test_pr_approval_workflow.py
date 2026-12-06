"""pr-approval runs pr-policy's two approval jobs on their own, for review events."""

import os
import subprocess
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


def test_size_counts_a_file_the_pr_marks_as_binary(tmp_path):
    def git(*args):
        who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]  # a runner has neither
        subprocess.run(["git", *who, *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (tmp_path / "big.txt").write_text("".join(f"{n}\n" for n in range(10)))
    (tmp_path / ".gitattributes").write_text("big.txt -diff\n")
    git("add", "-A")
    git("commit", "-q", "-m", "pr")
    stub = tmp_path / "bin/uv"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\ncat > "$RUNNER_TEMP/numstat"\n')
    stub.chmod(0o755)
    step = next(
        s
        for s in load("pr-policy.yml")["jobs"]["size"]["steps"]
        if s.get("name") == "Count changed lines"
    )
    env = {
        "PATH": f"{stub.parent}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "HOME": str(tmp_path),
    }
    env |= {"BASE_REF": "main", "LIMIT": "5", "AUTHOR": "a"}

    subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, env=env, check=True)

    assert "10\t0\tbig.txt\0" in (tmp_path / "numstat").read_text()
