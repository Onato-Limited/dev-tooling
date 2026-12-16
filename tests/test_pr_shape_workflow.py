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


def test_max_title_length_is_an_input_off_by_default_and_passed_to_pr_shape():
    workflow = yaml.safe_load((WORKFLOWS / "pr-policy.yml").read_text())
    inputs = workflow[True]["workflow_call"]["inputs"]
    assert inputs["max-title-length"]["type"] == "number"
    assert inputs["max-title-length"]["default"] == 0

    job = pr_shape_job()
    step = job["steps"][step_index(job, "devtool pr-shape")]
    assert step["env"]["MAX_TITLE_LENGTH"] == "${{ inputs.max-title-length }}"
    assert '--max-title-length "$MAX_TITLE_LENGTH"' in step["run"]


def test_a_renamed_pr_is_checked_again_without_a_push():
    # pr-shape reads the title from the event, so `edited` re-runs it with the new one.
    caller = yaml.safe_load((WORKFLOWS / "pr.yml").read_text())
    assert "edited" in caller[True]["pull_request"]["types"]
