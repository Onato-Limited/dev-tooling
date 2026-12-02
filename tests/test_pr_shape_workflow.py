"""pr-policy's pr-shape job: who opened the PR, its approver, and its labels as they are now."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parent.parent / ".github/workflows"


def pr_shape_job():
    return yaml.safe_load((WORKFLOWS / "pr-policy.yml").read_text())["jobs"]["pr-shape"]


def step_running(job, command):
    return next(step for step in job["steps"] if command in step.get("run", ""))


def test_pr_shape_is_given_the_author_and_the_approver():
    step = step_running(pr_shape_job(), "devtool pr-shape")

    assert step["env"]["AUTHOR"] == "${{ github.event.pull_request.user.login }}"
    assert step["env"]["APPROVER"] == "${{ inputs.approver }}"
    assert '--author "$AUTHOR" --approver "$APPROVER"' in step["run"]


def test_labels_are_read_from_the_api_since_a_re_run_replays_the_event():
    job = pr_shape_job()
    step = step_running(job, "devtool pr-shape")

    assert job["permissions"]["pull-requests"] == "read"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "gh api --paginate \"repos/$REPO/issues/$PR/labels\" --jq '.[].name'" in step["run"]
    assert '--labels "$labels"' in step["run"]
    assert "github.event.pull_request.labels" not in str(job)
