"""Which events start merge-when-green's billed job. A skipped job costs nothing."""

from pathlib import Path

import pytest
import yaml
from github_expr import evaluate

WORKFLOW = Path(__file__).parent.parent / ".github/workflows/merge-when-green.yml"
LABEL = "merge-when-green"


def starts(event_name, event):
    condition = yaml.safe_load(WORKFLOW.read_text())["jobs"]["merge"]["if"]
    event = {"repository": {"default_branch": "main"}, **event}
    github = {"event_name": event_name, "event": event, "repository": "o/r"}
    return bool(evaluate(condition, {"github": github}))


def pull(labels=(LABEL,), repo="o/r"):
    return {"labels": [{"name": n} for n in labels], "head": {"repo": {"full_name": repo}}}


def run(
    conclusion="success", prs=({"number": 7},), branch="topic", event="pull_request", repo="o/r"
):
    found = {"conclusion": conclusion, "pull_requests": list(prs), "head_branch": branch}
    found |= {"event": event, "head_repository": {"full_name": repo}}
    return {"workflow_run": found}


@pytest.mark.parametrize("event_name", ["schedule", "workflow_dispatch"])
def test_a_scheduled_or_manual_run_starts(event_name):
    assert starts(event_name, {})


@pytest.mark.parametrize("action", ["synchronize", "ready_for_review", "labeled"])
def test_a_labelled_prs_event_starts(action):
    event = {"action": action, "pull_request": pull(), "label": {"name": LABEL}}

    assert starts("pull_request", event)


def test_a_review_on_a_labelled_pr_starts():
    assert starts("pull_request_review", {"action": "submitted", "pull_request": pull()})


@pytest.mark.parametrize("event_name", ["pull_request", "pull_request_review"])
def test_an_unlabelled_prs_event_doesnt_start(event_name):
    assert not starts(event_name, {"action": "synchronize", "pull_request": pull(labels=["x"])})


def test_adding_another_label_to_a_labelled_pr_doesnt_start():
    event = {"action": "labeled", "pull_request": pull([LABEL, "x"]), "label": {"name": "x"}}

    assert not starts("pull_request", event)


def test_a_forks_pr_doesnt_start_since_it_gets_no_secrets():
    assert not starts("pull_request", {"action": "synchronize", "pull_request": pull(repo="f/r")})


def test_a_comment_on_a_labelled_pr_starts():
    issue = {"pull_request": {"url": "u"}, "labels": [{"name": LABEL}]}

    assert starts("issue_comment", {"action": "created", "issue": issue})


def test_a_comment_on_an_unlabelled_pr_doesnt_start():
    issue = {"pull_request": {"url": "u"}, "labels": []}

    assert not starts("issue_comment", {"action": "created", "issue": issue})


def test_a_comment_on_an_issue_doesnt_start():
    issue = {"labels": [{"name": LABEL}]}

    assert not starts("issue_comment", {"action": "created", "issue": issue})


def test_a_successful_workflow_run_for_a_pr_starts():
    assert starts("workflow_run", run())


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", "timed_out"])
def test_a_workflow_run_that_didnt_succeed_doesnt_start(conclusion):
    assert not starts("workflow_run", run(conclusion=conclusion))


def test_a_push_to_another_branch_with_no_pr_doesnt_start():
    assert not starts("workflow_run", run(prs=(), event="push"))


@pytest.mark.parametrize("event_name", ["status", "push", "check_suite", "repository_dispatch"])
def test_an_event_without_a_pr_that_isnt_named_still_starts(event_name):
    assert starts(event_name, {"state": "success"})


def test_a_successful_run_for_a_push_to_the_default_branch_starts_to_update_behind_prs():
    assert starts("workflow_run", run(prs=(), branch="main", event="push"))


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_a_scheduled_or_manual_run_on_the_default_branch_doesnt_start(event):
    assert not starts("workflow_run", run(prs=(), branch="main", event=event))


def test_a_forks_own_main_doesnt_start():
    assert not starts("workflow_run", run(prs=(), branch="main", event="push", repo="f/r"))


def test_a_run_for_a_forks_pr_doesnt_start():
    # What a fork's PR run sends: GitHub lists no PRs for a head in another repository.
    assert not starts("workflow_run", run(prs=(), branch="main", repo="f/r"))


def test_a_pr_run_on_the_default_branch_with_no_pr_listed_doesnt_start():
    assert not starts("workflow_run", run(prs=(), branch="main", event="pull_request"))
