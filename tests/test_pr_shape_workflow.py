"""pr-policy's pr-shape job: who opened the PR, its approver, and its labels as they are now."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parent.parent / ".github/workflows"


def pr_shape_job():
    return yaml.safe_load((WORKFLOWS / "pr-policy.yml").read_text())["jobs"]["pr-shape"]


def step_index(job, command):
    return next(i for i, step in enumerate(job["steps"]) if command in step.get("run", ""))


def test_pr_shape_is_given_the_author_and_the_approver():
    job = pr_shape_job()
    step = job["steps"][step_index(job, "devtool pr-shape")]

    assert step["env"]["AUTHOR"] == "${{ github.event.pull_request.user.login }}"
    assert step["env"]["APPROVER"] == "${{ inputs.approver }}"
    assert '--author "$AUTHOR" --approver "$APPROVER"' in step["run"]


def test_labels_are_read_from_the_api_in_a_step_of_their_own():
    # A re-run replays the event, with the labels the PR had then. A step of its own keeps `gh`
    # out of the step the quoted-paths test runs.
    job = pr_shape_job()
    reading, checking = step_index(job, "issues/$PR/labels"), step_index(job, "devtool pr-shape")
    read = job["steps"][reading]

    assert reading < checking
    assert job["permissions"]["pull-requests"] == "read"
    assert read["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert read["run"] == (
        "gh api --paginate \"repos/$REPO/issues/$PR/labels\" --jq '.[].name'"
        ' > "$RUNNER_TEMP/labels.txt"\n'
    )
    assert '--labels-file "$RUNNER_TEMP/labels.txt"' in job["steps"][checking]["run"]
    assert "gh " not in job["steps"][checking]["run"]
    assert "github.event.pull_request.labels" not in str(job)
