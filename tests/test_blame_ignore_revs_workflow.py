from pathlib import Path

import yaml

WORKFLOW = yaml.safe_load(
    (Path(__file__).parent.parent / ".github/workflows/blame-ignore-revs.yml").read_text()
)
CALL = WORKFLOW[True]["workflow_call"]
STEPS = WORKFLOW["jobs"]["list"]["steps"]


def step(name):
    return next(s for s in STEPS if s.get("name") == name)


def test_the_caller_gives_the_app_and_may_change_the_prefix():
    assert CALL["inputs"]["app-id"]["required"] is True
    assert CALL["inputs"]["prefix"]["default"] == "Structural:"
    assert CALL["secrets"]["app-private-key"]["required"] is True


def test_it_reads_the_whole_default_branch_and_pushes_as_the_app():
    checkout = step("Check out the default branch")["with"]

    assert checkout["ref"] == "${{ github.event.repository.default_branch }}"
    assert checkout["fetch-depth"] == 0
    assert checkout["token"] == "${{ steps.token.outputs.token }}"
    assert WORKFLOW["jobs"]["list"]["permissions"] == {"contents": "read"}


def test_it_publishes_with_the_prefix_from_the_default_branchs_head_as_the_app():
    listing = step("List the missing commits, and open or update their PR")

    assert listing["env"]["GH_TOKEN"] == "${{ steps.token.outputs.token }}"
    assert listing["env"]["PREFIX"] == "${{ inputs.prefix }}"
    assert 'blame-ignore-revs --prefix "$PREFIX" --branch HEAD --publish' in listing["run"]
    assert "--project .devtool devtool" in listing["run"]
