"""review-threads' workflow: a burst of review events leaves one billed run."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).parent.parent / ".github/workflows/review-threads.yml"


def test_a_newer_event_on_the_same_pr_cancels_the_older_run():
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["threads"]

    assert job["concurrency"] == {
        "group": "review-threads-${{ github.event.pull_request.number }}",
        "cancel-in-progress": True,
    }
