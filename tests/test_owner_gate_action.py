"""The owner gate's steps, as a composite action: the job that runs them is the caller's, so it can
enter the caller repo's `owner-gate` environment, whose secrets a reusable workflow called from
another owner's repo doesn't get."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ACTION = yaml.safe_load(Path(".github/actions/owner-gate/action.yml").read_text())
STEPS = ACTION["runs"]["steps"]
DEVTOOL = '--project "$GITHUB_ACTION_PATH/../../.." devtool'


def step(name):
    return next(s for s in STEPS if s.get("name") == name)


def names():
    return [s.get("name") for s in STEPS]


def test_it_is_a_composite_action_given_the_apps_id_and_key_as_inputs():
    assert ACTION["runs"]["using"] == "composite"
    inputs = ACTION["inputs"]
    assert inputs["app-id"]["required"] is True
    assert inputs["app-key"]["required"] is True
    assert inputs["claude-code-oauth-token"]["required"] is False
    assert all(s["shell"] == "bash" for s in STEPS if "run" in s)


def test_only_the_default_branch_is_checked_out_and_the_pr_only_fetched():
    checkouts = [s["with"] for s in STEPS if s.get("uses", "").startswith("actions/checkout@")]
    assert checkouts == [
        {
            "ref": "${{ github.event.repository.default_branch }}",
            "fetch-depth": 0,
            "path": "base",
        }
    ]
    fetch = step("Fetch the PR's commits")
    assert fetch["working-directory"] == "base"
    assert 'git fetch --no-tags origin "+refs/pull/$PR/head:' in fetch["run"]


def test_devtool_runs_from_the_actions_own_copy_of_its_repo():
    for name in ("Judge the PR", "Post the verdict as the app"):
        assert DEVTOOL in step(name)["run"]
    assert "workflow_sha" not in str(STEPS) and "workflow_repository" not in str(STEPS)


def test_the_judgement_is_made_in_the_base_before_the_apps_token_exists():
    judge = step("Judge the PR")
    assert names().index("Judge the PR") < names().index("Make the owner-gate app's token")
    assert judge["working-directory"] == "base"
    assert judge["env"] == {"CLAUDE_CODE_OAUTH_TOKEN": "${{ inputs.claude-code-oauth-token }}"}
    assert '--head "$SHA" --verdict "$RUNNER_TEMP/verdict.json"' in judge["run"]
    assert '"origin/$BASE_REF...$SHA"' in judge["run"]
    assert "set -o pipefail" in judge["run"]
    # A composite action's step can't set timeout-minutes, so the assessor is capped here.
    assert (
        f"| timeout 25m uv run --no-config --quiet --frozen --no-dev {DEVTOOL} codeowners"
        in (judge["run"])
    )
    assert "app-id" not in str(judge) and "app-key" not in str(judge)


def test_the_owners_and_the_gates_rules_come_from_the_base():
    owners = step("Read CODEOWNERS from the base branch")
    assert owners["working-directory"] == "base"
    assert 'git show "origin/$BASE_REF:$path"' in owners["run"]
    assert '--base "origin/$BASE_REF"' in step("Judge the PR")["run"]
    install = step("Install Claude Code for the owner gate")["run"]
    assert 'git -C "$GITHUB_WORKSPACE/base" cat-file -e "origin/$BASE_REF:.github/owner-gate"' in (
        install
    )


def test_the_verdict_is_posted_with_the_apps_token_and_not_the_assessors():
    token = step("Make the owner-gate app's token")
    post = step("Post the verdict as the app")
    assert token["with"] == {
        "app-id": "${{ inputs.app-id }}",
        "private-key": "${{ inputs.app-key }}",
    }
    assert post["env"]["GH_TOKEN"] == "${{ steps.app.outputs.token }}"
    assert "claude-code-oauth-token" not in str(post)
    assert "devtool owner-gate-post" in post["run"]
    assert '--verdict "$RUNNER_TEMP/verdict.json"' in post["run"]


def test_the_verdict_lands_on_the_prs_head_as_the_api_has_it_now():
    find = step("Find the PR")["run"]
    assert "--jq '\"PR=\\(.number)\\nSHA=\\(.head.sha)" in find
    assert '--sha "$SHA"' in step("Post the verdict as the app")["run"]
    assert "head_sha" not in str(STEPS) and "head.sha }}" not in str(STEPS)


def test_only_a_pr_into_the_default_branch_is_judged():
    refuse = step("Refuse a PR not into the default branch")
    assert names().index("Find the PR") < names().index(refuse["name"])
    assert names().index(refuse["name"]) < names().index("Judge the PR")
    assert refuse["env"] == {"DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}"}
    assert 'if [ "$BASE_REF" != "$DEFAULT_BRANCH" ]; then' in refuse["run"]
    assert "exit 1" in refuse["run"]


def guard_run(app_id, app_key):
    return subprocess.run(
        ["bash", "-c", step("Refuse an empty app secret")["run"]],
        env={"PATH": os.environ["PATH"], "APP_ID": app_id, "APP_KEY": app_key},
        capture_output=True,
        text=True,
    )


def test_the_app_secrets_are_checked_just_before_the_token_is_made():
    guard = step("Refuse an empty app secret")

    assert names().index(guard["name"]) == names().index("Make the owner-gate app's token") - 1
    assert guard["env"] == {"APP_ID": "${{ inputs.app-id }}", "APP_KEY": "${{ inputs.app-key }}"}
    assert guard_run("1", "key").returncode == 0


@pytest.mark.parametrize(
    ("app_id", "app_key", "empty", "secret"),
    [("", "key", "app-id", "OWNER_GATE_APP_ID"), ("1", "", "app-key", "OWNER_GATE_APP_KEY")],
)
def test_an_empty_app_secret_fails_naming_it(app_id, app_key, empty, secret):
    run = guard_run(app_id, app_key)

    assert run.returncode == 1
    assert run.stdout == (
        f"::error::The owner gate's {empty} input is empty. Pass it the `owner-gate` "
        f"environment's {secret}, from a job that sets `environment: owner-gate`.\n"
    )
