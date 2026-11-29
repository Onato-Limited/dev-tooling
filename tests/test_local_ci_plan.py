import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from devtool.local_ci import JOBS, main

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"


def git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A caller whose `main` holds `files`. The checkout is a PR branch that may change them."""

    def make(files, pr_files=None):
        git(tmp_path, "init", "-q", "-b", "main")
        for path, text in files.items():
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text(text)
        git(tmp_path, "add", "-A")
        git(tmp_path, "commit", "-q", "-m", "main")
        git(tmp_path, "checkout", "-q", "-b", "pr")
        for path, text in (pr_files or {}).items():
            (tmp_path / path).write_text(text)
        git(tmp_path, "commit", "-q", "--allow-empty", "-am", "pr")
        monkeypatch.chdir(tmp_path)
        return tmp_path

    return make


def caller(with_=None, job="policy", name=None, workflow="pr-policy.yml"):
    lines = ["on: [pull_request]", "jobs:", f"  {job}:"]
    if name:
        lines.append(f"    name: {name}")
    lines.append(f"    uses: Onato-Limited/dev-tooling/.github/workflows/{workflow}@v2")
    if with_:
        lines.append("    with:")
        lines += [f"      {key}: {value}" for key, value in with_.items()]
    return "\n".join(lines) + "\n"


def plan(capsys):
    code = main(["--plan", "--base", "main"])
    return code, capsys.readouterr().out


def test_a_dev_tooling_job_plans_its_command_with_the_callers_inputs(repo, capsys):
    repo(
        {
            ".github/workflows/pr.yml": caller({"limit": 300, "approver": "owner"}),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (
        0,
        "policy / size: pr-size --limit 300 --approver owner (pr-policy.yml@v2)\n",
    )


def test_with_no_with_the_called_workflows_defaults_are_used(repo, capsys):
    repo(
        {
            ".github/workflows/pr.yml": caller(),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_a_repos_own_check_plans_its_command_from_local_ci_toml(repo, capsys):
    repo(
        {
            ".github/local-ci.toml": '[checks]\nbuild = "make test"\n',
            ".github/required-checks": "build\n",
        }
    )

    assert plan(capsys) == (0, "build: $ make test\n")


def test_a_name_with_no_command_fails_and_names_local_ci_toml(repo, capsys):
    repo({".github/required-checks": "nightly\n"})

    assert plan(capsys) == (
        1,
        "nightly: no local command. Add one under [checks] in .github/local-ci.toml on the base "
        "branch.\n",
    )


def test_the_base_branchs_local_ci_toml_wins_over_the_prs(repo, capsys):
    repo(
        {
            ".github/local-ci.toml": '[checks]\nbuild = "make test"\n',
            ".github/required-checks": "build\n",
        },
        pr_files={".github/local-ci.toml": '[checks]\nbuild = "true"\n'},
    )

    assert plan(capsys) == (0, "build: $ make test\n")


def test_a_caller_job_with_a_name_maps_under_that_name(repo, capsys):
    repo(
        {
            ".github/workflows/pr.yml": caller(name="Policy"),
            ".github/required-checks": "Policy / size\n",
        }
    )

    assert plan(capsys) == (0, "Policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_an_input_set_from_an_expression_is_refused(repo, capsys):
    repo(
        {
            ".github/workflows/pr.yml": caller({"limit": "${{ vars.LIMIT }}"}),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (
        1,
        "policy / size: pr.yml sets `limit` from an expression, which local-ci can't work out. "
        "Give it a literal value.\n",
    )


def test_a_base_with_no_required_checks_fails_naming_the_ref(repo, capsys):
    repo({"README.md": "a\n"})

    assert plan(capsys) == (1, "No .github/required-checks at main. Check --base, and the file.\n")


def test_without_plan_it_runs_nothing_and_exits_2(repo, capsys):
    repo({".github/required-checks": "build\n"})

    with pytest.raises(SystemExit) as exit_:
        main(["--base", "main"])

    assert exit_.value.code == 2
    assert "the following arguments are required: --plan" in capsys.readouterr().err


def test_workflows_are_found_from_a_subdirectory(repo, capsys):
    root = repo(
        {
            ".github/workflows/pr.yml": caller(),
            ".github/required-checks": "policy / size\n",
            "src/a.txt": "a\n",
        }
    )
    os.chdir(root / "src")

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_a_workflow_that_doesnt_run_on_pull_requests_isnt_planned(repo, capsys):
    workflow = caller().replace("on: [pull_request]", "on: [push]")
    repo(
        {
            ".github/workflows/release.yml": workflow,
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (
        1,
        "policy / size: no local command. Add one under [checks] in .github/local-ci.toml on the "
        "base branch.\n",
    )


def test_each_required_name_is_planned_in_the_lists_order(repo, capsys):
    repo(
        {
            ".github/workflows/pr.yml": caller(),
            ".github/workflows/approval.yml": caller(job="approval", workflow="pr-approval.yml"),
            ".github/local-ci.toml": '[checks]\nbuild = "make test"\n',
            ".github/required-checks": "build\napproval / codeowners\npolicy / secrets\n",
        }
    )

    assert plan(capsys) == (
        0,
        "build: $ make test\n"
        "approval / codeowners: codeowners (pr-approval.yml@v2)\n"
        "policy / secrets: gitleaks + secrets-report (pr-policy.yml@v2)\n",
    )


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
    assert table.defaults == {key: str(spec.get("default", "")) for key, spec in declared.items()}


def test_jobs_that_call_no_planned_dev_tooling_workflow_come_from_local_ci_toml(repo, capsys):
    workflow = caller(job="merge", workflow="merge-when-green.yml") + (
        "  build:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make test\n"
    )
    repo(
        {
            ".github/workflows/pr.yml": workflow,
            ".github/local-ci.toml": '[checks]\nbuild = "make test"\n',
            ".github/required-checks": "build\nmerge / merge\n",
        }
    )

    assert plan(capsys) == (
        1,
        "build: $ make test\n"
        "merge / merge: no local command. Add one under [checks] in .github/local-ci.toml on the "
        "base branch.\n",
    )


def test_a_multi_line_input_prints_on_one_line(repo, capsys):
    workflow = caller() + "    with:\n      protected-paths: |\n        legacy/\n        vendor/\n"
    repo(
        {
            ".github/workflows/pr.yml": workflow,
            ".github/required-checks": "policy / protected-paths\n",
        }
    )

    assert plan(capsys) == (
        0,
        "policy / protected-paths: protected-paths --patterns 'legacy/\\nvendor/' "
        "(pr-policy.yml@v2)\n",
    )


def test_the_review_plans_its_options_and_leaves_out_github_only_inputs(repo, capsys):
    with_ = {"model": "m", "allowed-bots": "some-app"}
    repo(
        {
            ".github/workflows/pr.yml": caller(with_, job="claude", workflow="claude-review.yml"),
            ".github/required-checks": "claude / review\n",
        }
    )

    assert plan(capsys) == (
        0,
        "claude / review: review-prompt + claude -p --model m --effort high "
        "--standards CODING_STANDARDS.md --spec SPEC.md (claude-review.yml@v2)\n",
    )
