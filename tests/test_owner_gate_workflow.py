import textwrap
from pathlib import Path

import yaml

WORKFLOW = yaml.safe_load(Path(".github/workflows/owner-gate.yml").read_text())
JOB = WORKFLOW["jobs"]["gate"]
STEPS = JOB["steps"]
README = Path("README.md").read_text()
CROSS_OWNER = "# .github/workflows/owner-gate.yml, in a repo another owner holds\n"


def readme_yaml(marker):
    return yaml.safe_load(textwrap.dedent(README.split(marker, 1)[1].split("```", 1)[0]))


def test_it_runs_in_the_owner_gate_environment_from_base_only_events():
    # PyYAML reads the key `on` as True.
    assert list(WORKFLOW[True]) == ["workflow_call"]
    assert JOB["environment"] == "owner-gate"
    assert "github.event_name == 'pull_request_target'" in JOB["if"]
    assert "github.event.workflow_run.event == 'pull_request_review'" in JOB["if"]
    assert "'pull_request'" not in JOB["if"].replace("'pull_request_target'", "")
    assert JOB["timeout-minutes"] == 30


def test_it_runs_the_action_from_devtool_at_this_workflows_commit():
    checkout, gate = STEPS[-2:]
    assert checkout["with"] == {
        "repository": "${{ job.workflow_repository }}",
        "ref": "${{ job.workflow_sha }}",
        "path": ".devtool",
        "persist-credentials": False,
    }
    assert gate["uses"] == "./.devtool/.github/actions/owner-gate"
    assert gate["with"] == {
        "app-id": "${{ secrets.OWNER_GATE_APP_ID }}",
        "app-key": "${{ secrets.OWNER_GATE_APP_KEY }}",
        "claude-code-oauth-token": "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}",
    }


def test_a_prs_runs_post_one_at_a_time_in_the_order_they_started():
    assert JOB["concurrency"] == {
        "group": "owner-gate-${{ github.event.pull_request.number"
        " || github.event.workflow_run.pull_requests[0].number }}",
        "cancel-in-progress": False,
    }


def test_the_apps_secrets_are_not_declared_so_the_environments_are_read():
    # A secret declared under workflow_call reads as the caller's value, empty when not passed,
    # even with the job's environment holding one of the same name.
    assert list(WORKFLOW[True]["workflow_call"]["secrets"]) == ["CLAUDE_CODE_OAUTH_TOKEN"]


def test_the_readme_requires_the_check_from_the_app_not_any_source():
    assert "require the status check `owner-gate`, with its source set to the app" in README


def test_the_readmes_caller_passes_the_token_by_name_as_inherit_works_only_in_one_org():
    job = readme_yaml("# .github/workflows/owner-gate.yml\n")["jobs"]["owner-gate"]
    assert job["secrets"] == {"CLAUDE_CODE_OAUTH_TOKEN": "${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}"}
    assert "`secrets: inherit` works only for a caller in the same organization" in README


def test_the_readmes_cross_owner_caller_runs_the_action_in_its_own_environment_job():
    job = readme_yaml(CROSS_OWNER)["jobs"]["gate"]
    assert job["if"] == JOB["if"]
    assert job["environment"] == "owner-gate"
    assert job["concurrency"] == JOB["concurrency"]
    assert job["permissions"] == JOB["permissions"]
    assert job["timeout-minutes"] == 30
    assert job["steps"] == [
        {
            "uses": "Onato-Limited/dev-tooling/.github/actions/owner-gate@v2",
            "with": STEPS[-1]["with"],
        }
    ]


def test_the_readme_says_a_public_repo_must_allow_pull_request_target():
    assert (
        "GitHub blocks `pull_request_target` on a public repo until its Actions policy allows it"
    ) in README
