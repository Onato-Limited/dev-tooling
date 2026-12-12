import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "main-audit.yml"


def steps():
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["audit"]
    return {step["name"]: step for step in job["steps"] if "name" in step}


@pytest.mark.parametrize(
    ("gh", "config"),
    [
        ('printf "app_slug = loop-app\\n"', "app_slug = loop-app\n"),
        ('echo "gh: Not Found (HTTP 404)" >&2; exit 1', ""),
    ],
    ids=["found", "missing"],
)
def test_the_ralph_config_from_before_the_push_is_read_or_left_empty(tmp_path, gh, config):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(f"#!/bin/sh\n{gh}\n")
    (bin_dir / "gh").chmod(0o755)
    step = steps()["Read the Ralph config from before the push"]
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_REPOSITORY": "o/r",
        "BEFORE": "aaa1111",
    }

    subprocess.run(["bash", "-e", "-c", step["run"]], env=env, check=True, capture_output=True)

    assert (tmp_path / "ralph-config").read_text() == config


def test_the_audit_reads_the_ralph_config_from_before_the_push():
    read = steps()["Read the Ralph config from before the push"]
    audit = steps()["Audit the push"]

    assert read["env"]["BEFORE"] == "${{ github.event.before }}"
    assert '--ralph-config "$RUNNER_TEMP/ralph-config"' in audit["run"]
