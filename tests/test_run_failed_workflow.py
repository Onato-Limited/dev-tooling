import re
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/run-failed.yml").read_text())
JOB = WORKFLOW["jobs"]["report"]


def readme_caller():
    readme = (ROOT / "README.md").read_text()
    block = re.search(r"```yaml\n((?:(?!```).)*run-failed\.yml@v2(?:(?!```).)*)```", readme, re.S)
    return yaml.safe_load(block.group(1))


def test_it_reports_with_the_runs_own_token_so_a_failed_app_token_cant_stop_it():
    step = JOB["steps"][-1]

    assert JOB["permissions"] == {"contents": "read", "issues": "write"}
    assert JOB["if"] == "github.event_name == 'schedule'"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step["env"]["WORKFLOW"] == "${{ github.workflow }}"
    assert step["env"]["RUN_URL"] == (
        "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
    )
    assert (
        'devtool run-failed --repo "$REPO" --workflow "$WORKFLOW" --run-url "$RUN_URL"'
        in (step["run"])
    )


def test_the_readmes_caller_reports_only_a_failed_scheduled_run():
    jobs = readme_caller()["jobs"]
    report = jobs["run-failed"]

    assert report["needs"] == "blame-ignore-revs"
    assert report["if"] == "failure() && github.event_name == 'schedule'"
    assert report["permissions"] == {"contents": "read", "issues": "write"}
    assert report["uses"] == "Onato-Limited/dev-tooling/.github/workflows/run-failed.yml@v2"
