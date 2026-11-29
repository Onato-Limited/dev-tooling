"""Which reviews start approval-rerun's billed job, and what that job may do."""

from pathlib import Path

import pytest
import yaml
from github_expr import evaluate

WORKFLOW = Path(__file__).parent.parent / ".github/workflows/approval-rerun.yml"


def job():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["rerun"]


def starts(state, head_repo="o/r", event_name="pull_request_review"):
    event = {
        "review": {"state": state},
        "pull_request": {"head": {"repo": {"full_name": head_repo}}},
    }
    github = {"event_name": event_name, "event": event, "repository": "o/r"}
    return bool(evaluate(job()["if"], {"github": github}))


def test_an_approval_of_a_same_repo_pr_starts():
    assert starts("approved")


@pytest.mark.parametrize("state", ["commented", "changes_requested"])
def test_a_review_that_isnt_an_approval_doesnt_start(state):
    assert not starts(state)


def test_an_approval_of_a_fork_pr_doesnt_start():
    assert not starts("approved", head_repo="someone/r")


def test_another_event_doesnt_start():
    assert not starts("approved", event_name="pull_request")


def test_the_job_may_rerun_jobs_and_read_devtool_and_nothing_more():
    assert job()["permissions"] == {"actions": "write", "contents": "read"}


def test_the_job_runs_approval_rerun_on_the_review_event():
    runs = [step["run"] for step in job()["steps"] if "approval-rerun" in step.get("run", "")]

    assert len(runs) == 1
    assert '--event "$GITHUB_EVENT_PATH"' in runs[0]
