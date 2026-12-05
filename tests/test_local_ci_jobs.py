import re
from pathlib import Path

import pytest
import yaml

from devtool.local_ci import JOBS
from devtool.required_checks import SWITCH

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"


def inputs_read(job):
    """The inputs a job's steps read, leaving out its `if:`, which only turns it on or off."""
    text = yaml.safe_dump({key: value for key, value in job.items() if key != "if"})
    return set(re.findall(r"inputs\.([\w-]+)", text))


@pytest.mark.parametrize("file", sorted(JOBS))
def test_the_table_of_dev_toolings_jobs_matches_its_workflow(file):
    workflow = yaml.safe_load((WORKFLOWS / file).read_text())
    declared = (workflow.get("on", workflow.get(True))["workflow_call"] or {}).get("inputs") or {}
    table = JOBS[file]

    assert set(table.jobs) == set(workflow["jobs"])
    for job_id, job in workflow["jobs"].items():
        assert "name" not in job, f"{file}'s {job_id} is named, so its check isn't its id"
        assert set(table.jobs[job_id].flags) == inputs_read(job), f"{file}'s {job_id}"
        switch = SWITCH.match(str(job.get("if", "")))
        assert table.jobs[job_id].switch == (switch and switch.group(1)), f"{file}'s {job_id}"
        steps = yaml.safe_dump(job)
        for flag in filter(None, table.jobs[job_id].flags.values()):
            assert flag in steps, f"{file}'s {job_id} doesn't pass {flag}"
    assert table.defaults == {key: str(spec.get("default", "")) for key, spec in declared.items()}
