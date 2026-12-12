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


LOOKUP = (
    "open=$(gh issue list --label mutation-test --state open --limit 1 --json number "
    "--jq '.[0].number // empty')\n"
)


def test_a_failed_whole_run_comments_on_the_open_issue_or_opens_one():
    failed = step("Open or update the mutation-test issue")

    assert failed["if"] == "failure() && github.event_name != 'pull_request'"
    assert failed["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert failed["run"] == (
        'gh label create mutation-test --force --description "make mutation-test found survivors"\n'
        + LOOKUP
        + 'if [ -n "$open" ]; then\n'
        '  gh issue comment "$open" --body "Mutants still survive: $RUN"\n'
        "else\n"
        '  gh issue create --label mutation-test --title "make mutation-test: mutants survive" \\\n'
        '    --body "The whole-project run left mutants alive, or failed: $RUN. Its log lists each '
        "survivor's change. Add a test that fails on each, or say why none can.\"\n"
        "fi\n"
    )
    assert JOB["permissions"] == {"contents": "read", "issues": "write"}


def test_a_passing_whole_run_closes_the_open_issue():
    passed = step("Close the mutation-test issue")

    assert passed["if"] == "success() && github.event_name != 'pull_request'"
    assert passed["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert passed["run"] == (
        LOOKUP + 'if [ -n "$open" ]; then\n'
        '  gh issue close "$open" --comment "No mutant survives: $RUN"\n'
        "fi\n"
    )
