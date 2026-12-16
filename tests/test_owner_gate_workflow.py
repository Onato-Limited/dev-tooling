import os
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

WORKFLOW = yaml.safe_load(Path(".github/workflows/owner-gate.yml").read_text())
JOB = WORKFLOW["jobs"]["gate"]
STEPS = JOB["steps"]


def step(name):
    return next(s for s in STEPS if s.get("name") == name)


def test_it_runs_in_the_owner_gate_environment_from_base_only_events():
    # PyYAML reads the key `on` as True.
    assert list(WORKFLOW[True]) == ["workflow_call"]
    assert JOB["environment"] == "owner-gate"
    assert "github.event_name == 'pull_request_target'" in JOB["if"]
    assert "github.event.workflow_run.event == 'pull_request_review'" in JOB["if"]
    assert "'pull_request'" not in JOB["if"].replace("'pull_request_target'", "")


def test_only_the_default_branch_and_devtool_are_checked_out_and_the_pr_only_fetched():
    checkouts = [s["with"] for s in STEPS if s.get("uses", "").startswith("actions/checkout@")]
    assert checkouts[0]["ref"] == "${{ github.event.repository.default_branch }}"
    assert checkouts[1]["repository"] == "${{ job.workflow_repository }}"
    assert checkouts[1]["ref"] == "${{ job.workflow_sha }}"
    assert len(checkouts) == 2
    fetch = step("Fetch the PR's commits")["run"]
    assert 'git fetch --no-tags origin "+refs/pull/$PR/head:' in fetch


def test_the_judgement_is_made_before_the_apps_token_exists_and_written_to_a_file():
    names = [s.get("name") for s in STEPS]
    judge = step("Judge the PR")
    assert names.index("Judge the PR") < names.index("Make the owner-gate app's token")
    assert '--head "$SHA" --verdict "$RUNNER_TEMP/verdict.json"' in judge["run"]
    assert '"origin/$BASE_REF...$SHA"' in judge["run"]
    assert judge["shell"] == "bash"
    assert "OWNER_GATE" not in str(judge)


def test_the_owners_and_the_gates_rules_come_from_the_base():
    owners = step("Read CODEOWNERS from the base branch")["run"]
    assert 'git show "origin/$BASE_REF:$path"' in owners
    assert '--base "origin/$BASE_REF"' in step("Judge the PR")["run"]


def test_the_verdict_is_posted_with_the_apps_token_and_not_the_assessors():
    token = step("Make the owner-gate app's token")
    post = step("Post the verdict as the app")
    assert token["with"] == {
        "app-id": "${{ secrets.OWNER_GATE_APP_ID }}",
        "private-key": "${{ secrets.OWNER_GATE_APP_KEY }}",
    }
    assert post["env"]["GH_TOKEN"] == "${{ steps.app.outputs.token }}"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in str(post)
    assert "devtool owner-gate-post" in post["run"]
    assert '--verdict "$RUNNER_TEMP/verdict.json"' in post["run"]


def test_the_verdict_lands_on_the_prs_head_as_the_api_has_it_now():
    find = step("Find the PR")["run"]
    assert "--jq '\"PR=\\(.number)\\nSHA=\\(.head.sha)" in find
    assert '--sha "$SHA"' in step("Post the verdict as the app")["run"]
    assert "head_sha" not in str(STEPS) and "head.sha }}" not in str(STEPS)


def test_the_readme_requires_the_check_from_the_app_not_any_source():
    readme = Path("README.md").read_text()
    assert "require the status check `owner-gate`, with its source set to the app" in readme


def test_only_a_pr_into_the_default_branch_is_judged():
    names = [s.get("name") for s in STEPS]
    refuse = step("Refuse a PR not into the default branch")
    assert names.index("Find the PR") < names.index(refuse["name"]) < names.index("Judge the PR")
    assert refuse["env"] == {"DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}"}
    assert 'if [ "$BASE_REF" != "$DEFAULT_BRANCH" ]; then' in refuse["run"]
    assert "exit 1" in refuse["run"]


def test_a_prs_runs_post_one_at_a_time_in_the_order_they_started():
    assert JOB["concurrency"] == {
        "group": "owner-gate-${{ github.event.pull_request.number"
        " || github.event.workflow_run.pull_requests[0].number }}",
        "cancel-in-progress": False,
    }


def test_the_readmes_caller_passes_the_token_by_name_as_inherit_works_only_in_one_org():
    readme = Path("README.md").read_text()
    caller = readme.split("# .github/workflows/owner-gate.yml\n", 1)[1].split("```", 1)[0]
    job = yaml.safe_load(textwrap.dedent(caller))["jobs"]["owner-gate"]
    assert job["secrets"] == {"CLAUDE_CODE_OAUTH_TOKEN": "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"}
    assert "`secrets: inherit` works only for a caller in the same organization" in readme


def test_the_apps_secrets_are_not_declared_so_the_environments_are_read():
    # A secret declared under workflow_call reads as the caller's value, empty when not passed,
    # even with the job's environment holding one of the same name.
    assert list(WORKFLOW[True]["workflow_call"]["secrets"]) == ["CLAUDE_CODE_OAUTH_TOKEN"]
    assert JOB["environment"] == "owner-gate"


def guard_run(app_id, app_key):
    return subprocess.run(
        ["bash", "-c", step("Refuse an empty app secret")["run"]],
        env={"PATH": os.environ["PATH"], "APP_ID": app_id, "APP_KEY": app_key},
        capture_output=True,
        text=True,
    )


def test_the_app_secrets_are_checked_just_before_the_token_is_made():
    names = [s.get("name") for s in STEPS]
    guard = step("Refuse an empty app secret")

    assert names.index(guard["name"]) == names.index("Make the owner-gate app's token") - 1
    assert guard["env"] == {
        "APP_ID": "${{ secrets.OWNER_GATE_APP_ID }}",
        "APP_KEY": "${{ secrets.OWNER_GATE_APP_KEY }}",
    }
    assert guard_run("1", "key").returncode == 0


@pytest.mark.parametrize(
    ("app_id", "app_key", "empty"),
    [("", "key", "OWNER_GATE_APP_ID"), ("1", "", "OWNER_GATE_APP_KEY")],
)
def test_an_empty_app_secret_fails_naming_it(app_id, app_key, empty):
    run = guard_run(app_id, app_key)

    assert run.returncode == 1
    assert run.stdout == (
        f"::error::{empty} reads as empty in this job. Either it isn't set in the repository's "
        "`owner-gate` environment, or that environment's secrets don't reach this workflow.\n"
    )
