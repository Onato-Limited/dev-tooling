import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = yaml.safe_load(
    (Path(__file__).parent.parent / ".github/workflows/blame-ignore-revs.yml").read_text()
)
CALL = WORKFLOW[True]["workflow_call"]
STEPS = WORKFLOW["jobs"]["list"]["steps"]


def step(name):
    return next(s for s in STEPS if s.get("name") == name)


def test_the_caller_gives_the_app_by_client_id_or_app_id_and_may_change_the_prefix():
    assert CALL["inputs"]["client-id"] == {
        "description": "Client ID of the GitHub App that pushes the list and opens its PR",
        "type": "string",
        "default": "",
    }
    assert CALL["inputs"]["app-id"] == {
        "description": "The app's ID, in place of client-id; deprecated by create-github-app-token",
        "type": "string",
        "default": "",
    }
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


def test_the_token_is_made_from_the_client_id_or_else_the_app_id_never_both():
    # A JWT's issuer may be the app's client ID or its app ID; `app-id` itself is deprecated.
    assert step("Get the app's token")["with"] == {
        "client-id": "${{ inputs.client-id || inputs.app-id }}",
        "private-key": "${{ secrets.app-private-key }}",
    }


def guard(client_id, app_id):
    names = [s.get("name") for s in STEPS]
    guard = step("Refuse anything but one app input")
    assert names.index(guard["name"]) == names.index("Get the app's token") - 1
    assert guard["env"] == {
        "CLIENT_ID": "${{ inputs.client-id }}",
        "APP_ID": "${{ inputs.app-id }}",
    }
    return subprocess.run(
        ["bash", "-c", guard["run"]],
        env={"PATH": os.environ["PATH"], "CLIENT_ID": client_id, "APP_ID": app_id},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(("client_id", "app_id"), [("Iv23li", ""), ("", "123456")])
def test_either_app_input_alone_passes_the_check(client_id, app_id):
    assert guard(client_id, app_id).returncode == 0


@pytest.mark.parametrize(
    ("client_id", "app_id", "why"),
    [("", "", "neither is set"), ("Iv23li", "123456", "both are set")],
)
def test_neither_or_both_fails_before_the_token_naming_the_inputs(client_id, app_id, why):
    run = guard(client_id, app_id)

    assert run.returncode == 1
    assert run.stdout == (
        f"::error::Give blame-ignore-revs.yml exactly one of `client-id` and `app-id`; {why}. "
        "Prefer `client-id`: create-github-app-token deprecates `app-id`.\n"
    )


def test_the_readmes_callers_give_the_client_id():
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    caller = "/blame-ignore-revs.yml@v2\n    with:\n"

    assert readme.count(caller) == readme.count(caller + "      client-id: ") == 2
