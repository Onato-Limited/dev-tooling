from pathlib import Path

import yaml

WORKFLOW = yaml.safe_load(
    (Path(__file__).parent.parent / ".github/workflows/mutation-test.yml").read_text()
)
CALL = WORKFLOW[True]["workflow_call"]
JOB = WORKFLOW["jobs"]["mutation-test"]
STEPS = JOB["steps"]


def step(name):
    return next(s for s in STEPS if s.get("name") == name)


def test_the_caller_picks_the_runner_the_time_limit_and_the_setup():
    assert CALL["inputs"]["runs-on"]["default"] == "ubuntu-latest"
    assert CALL["inputs"]["timeout-minutes"]["default"] == 60
    assert CALL["inputs"]["setup"]["default"] == "make bootstrap"
    assert JOB["runs-on"] == "${{ inputs.runs-on }}"
    assert JOB["timeout-minutes"] == "${{ inputs.timeout-minutes }}"
    assert step("Set up")["run"] == "${{ inputs.setup }}"


def test_it_reads_the_whole_history_so_the_base_can_be_diffed():
    assert step("Check out")["with"]["fetch-depth"] == 0


def test_on_a_pr_it_mutates_only_what_the_pr_changed_since_its_base():
    pr = step("Mutation-test the PR's changes")

    assert pr["if"] == "github.event_name == 'pull_request'"
    assert pr["env"]["BASE_REF"] == "${{ github.base_ref }}"
    assert pr["run"] == 'make mutation-test BASE="origin/$BASE_REF"'


def test_any_other_run_mutates_everything_and_passes_no_base():
    whole = step("Mutation-test everything")

    assert whole["if"] == "github.event_name != 'pull_request'"
    assert whole["run"] == "make mutation-test"
    assert "env" not in whole


def test_a_failed_whole_run_opens_or_updates_one_labelled_issue_and_a_passing_one_closes_it():
    failed = step("Open or update the mutation-test issue")
    passed = step("Close the mutation-test issue")

    assert failed["if"] == "failure() && github.event_name != 'pull_request'"
    assert passed["if"] == "success() && github.event_name != 'pull_request'"
    for s in (failed, passed):
        assert s["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert "--label mutation-test" in s["run"]
    assert "gh issue comment" in failed["run"]
    assert "gh issue create" in failed["run"]
    assert "gh issue close" in passed["run"]
    assert JOB["permissions"] == {"contents": "read", "issues": "write"}
