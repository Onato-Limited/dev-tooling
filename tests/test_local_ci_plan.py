import os
import subprocess

import pytest

from devtool import local_ci
from devtool.local_ci import main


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


def test_an_expression_in_an_input_local_ci_doesnt_use_is_allowed(repo, capsys):
    with_ = {"allowed-bots": "${{ vars.BOTS }}"}
    repo(
        {
            ".github/workflows/pr.yml": caller(with_, job="claude", workflow="claude-review.yml"),
            ".github/required-checks": "claude / review\n",
        }
    )

    assert plan(capsys) == (
        0,
        "claude / review: review-prompt + claude -p --effort high "
        "--standards CODING_STANDARDS.md --spec SPEC.md (claude-review.yml@v2)\n",
    )


def test_an_input_given_no_value_is_empty(repo, capsys):
    repo(
        {
            ".github/workflows/pr.yml": caller({"approver": ""}),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


NO_COMMAND = (
    "policy / size: no local command. Add one under [checks] in .github/local-ci.toml on the base "
    "branch.\n"
)
LOCAL_POLICY = "on: [pull_request]\njobs:\n  policy:\n    uses: ./.github/workflows/pr-policy.yml\n"


def test_in_dev_tooling_a_local_call_to_its_own_workflow_is_planned(repo, capsys):
    repo(
        {
            "pyproject.toml": '[project]\nname = "devtool"\n',
            ".github/workflows/pr.yml": LOCAL_POLICY,
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@main)\n")


def test_elsewhere_a_local_workflow_of_the_same_name_isnt_dev_toolings(repo, capsys):
    repo(
        {
            "pyproject.toml": '[project]\nname = "something-else"\n',
            ".github/workflows/pr.yml": LOCAL_POLICY,
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (1, NO_COMMAND)


@pytest.mark.parametrize("pyproject", ["[project\n", 'project = "x"\n'])
def test_a_pyproject_that_cant_be_read_isnt_dev_toolings(repo, capsys, pyproject):
    repo(
        {
            "pyproject.toml": pyproject,
            ".github/workflows/pr.yml": LOCAL_POLICY,
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (1, NO_COMMAND)


def test_a_local_ci_toml_that_doesnt_parse_fails_naming_the_file_and_ref(repo, capsys):
    repo(
        {
            ".github/local-ci.toml": "[checks]\nbuild = make test\n",
            ".github/required-checks": "build\n",
        }
    )

    code, out = plan(capsys)

    assert code == 1
    assert out.startswith("Can't read .github/local-ci.toml at main: Invalid value")


def test_a_check_whose_command_isnt_a_string_is_refused(repo, capsys):
    repo(
        {
            ".github/local-ci.toml": '[checks]\nbuild = ["make", "test"]\n',
            ".github/required-checks": "build\n",
        }
    )

    assert plan(capsys) == (
        1,
        "build: its command in .github/local-ci.toml isn't a string. Write it as one shell "
        'command, such as `"build" = "make test"`.\n',
    )


def test_a_required_name_a_matrix_caller_job_reports_plans_that_job(repo, capsys):
    workflow = caller(job="policy").replace(
        "    uses:", "    strategy:\n      matrix:\n        os: [a]\n    uses:"
    )
    repo({".github/workflows/pr.yml": workflow, ".github/required-checks": "policy (a) / size\n"})

    assert plan(capsys) == (0, "policy (a) / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_a_name_with_an_expression_in_the_callers_job_name_is_matched_loosely(repo, capsys):
    workflow = caller(name="Policy ${{ github.event_name }}")
    repo(
        {
            ".github/workflows/pr.yml": workflow,
            ".github/required-checks": "Policy pull_request / size\n",
        }
    )

    assert plan(capsys) == (
        0,
        "Policy pull_request / size: pr-size --limit 400 (pr-policy.yml@v2)\n",
    )


@pytest.mark.parametrize("off", ["false", "False", "''"])
def test_a_job_its_caller_switches_off_isnt_planned_from_that_workflow(repo, capsys, off):
    repo(
        {
            ".github/workflows/pr.yml": caller({"approval-checks": off}),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (
        1,
        "policy / size: pr.yml sets `approval-checks` off, so pr-policy.yml doesn't run it. Take "
        "it out of .github/required-checks, or turn it on.\n",
    )


def test_a_switch_set_from_an_expression_asks_for_a_literal(repo, capsys):
    switch = "${{ github.event_name == 'pull_request' }}"
    repo(
        {
            ".github/workflows/pr.yml": caller({"approval-checks": switch}),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (
        1,
        "policy / size: pr.yml sets `approval-checks` from an expression, which local-ci can't "
        "work out. Give it a literal value.\n",
    )


def test_a_quoted_false_is_read_as_required_checks_reads_it(repo, capsys):
    repo(
        {
            ".github/workflows/pr.yml": caller({"approval-checks": "'false'"}),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_with_no_base_the_plan_is_origin_heads(repo, capsys):
    checkout = repo(
        {
            ".github/local-ci.toml": '[checks]\nbuild = "make test"\n',
            ".github/required-checks": "build\n",
        },
        {".github/required-checks": "lint\n"},
    )
    git(checkout, "update-ref", "refs/remotes/origin/main", "main")
    git(checkout, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    assert main(["--plan"]) == 0
    assert capsys.readouterr().out == "build: $ make test\n"


def test_the_apps_slug_is_read_from_any_line_of_the_ralph_config(repo):
    repo({".ralph/config": "model = opus\napp_slug = loop-app\n"})

    assert local_ci.app_slug("main") == "loop-app"


def test_a_project_with_no_ralph_config_has_no_app(repo):
    repo({"README.md": "x\n"})

    assert local_ci.app_slug("main") is None


def test_a_pyproject_that_isnt_there_isnt_dev_toolings(repo, capsys):
    repo({".github/workflows/pr.yml": LOCAL_POLICY, ".github/required-checks": "policy / size\n"})

    assert plan(capsys) == (1, NO_COMMAND)


def test_a_workflow_named_yaml_is_read_too(repo, capsys):
    repo({".github/workflows/pr.yaml": caller(), ".github/required-checks": "policy / size\n"})

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_a_workflow_file_git_cant_show_reads_as_empty(repo, capsys, monkeypatch):
    repo({".github/workflows/pr.yml": caller(), ".github/required-checks": "policy / size\n"})
    read_at = local_ci.read_at
    monkeypatch.setattr(
        local_ci,
        "read_at",
        lambda ref, path: None if path.endswith("pr.yml") else read_at(ref, path),
    )

    assert plan(capsys) == (1, NO_COMMAND)


def test_a_workflow_that_doesnt_run_on_pull_requests_doesnt_hide_the_ones_after_it(repo, capsys):
    repo(
        {
            ".github/workflows/a-release.yml": caller(job="release").replace(
                "[pull_request]", "[push]"
            ),
            ".github/workflows/pr.yml": caller(),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_a_job_that_isnt_dev_toolings_doesnt_hide_the_jobs_after_it(repo, capsys):
    workflow = caller().replace(
        "jobs:\n", "jobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make\n"
    )
    repo({".github/workflows/pr.yml": workflow, ".github/required-checks": "policy / size\n"})

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_a_job_switched_off_or_set_from_an_expression_doesnt_hide_the_jobs_after_it(repo, capsys):
    with_ = {"approval-checks": "false", "protected-paths": "${{ vars.PATHS }}"}
    repo(
        {
            ".github/workflows/pr.yml": caller(with_),
            ".github/required-checks": "policy / protected-paths\npolicy / required-checks\n",
        }
    )

    assert plan(capsys) == (
        1,
        "policy / protected-paths: pr.yml sets `protected-paths` from an expression, which "
        "local-ci can't work out. Give it a literal value.\n"
        "policy / required-checks: required-checks (pr-policy.yml@v2)\n",
    )


def test_the_reviews_model_comes_from_the_bases_review_model_file_when_not_given(repo, capsys):
    repo(
        {
            ".github/workflows/pr.yml": caller(job="claude", workflow="claude-review.yml"),
            ".github/review-model": "model=base-model\n",
            ".github/required-checks": "claude / review\n",
        }
    )

    assert plan(capsys) == (
        0,
        "claude / review: review-prompt + claude -p --model base-model --effort high "
        "--standards CODING_STANDARDS.md --spec SPEC.md (claude-review.yml@v2)\n",
    )


def test_a_review_model_file_that_cant_be_read_says_why_and_hides_nothing_after_it(repo, capsys):
    repo(
        {
            ".github/workflows/a-review.yml": caller(job="claude", workflow="claude-review.yml"),
            ".github/review-model": "nonsense\n",
            ".github/workflows/pr.yml": caller(),
            ".github/required-checks": "claude / review\npolicy / size\n",
        }
    )

    assert plan(capsys) == (
        1,
        "claude / review: Review: line 1 of .github/review-model on the base branch is "
        "'nonsense'. Write each setting as name=value, or start the line with # to make it a "
        "comment.\n"
        "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n",
    )


def test_a_name_a_job_reports_exactly_wins_over_one_that_matches_loosely(repo, capsys):
    loose = caller(name="${{ github.event_name }}", job="wild", with_={"limit": 100})
    exact = caller(with_={"limit": 300})
    workflow = loose + exact.split("jobs:\n", 1)[1]
    repo({".github/workflows/pr.yml": workflow, ".github/required-checks": "policy / size\n"})

    assert plan(capsys) == (0, "policy / size: pr-size --limit 300 (pr-policy.yml@v2)\n")


def test_an_empty_workflow_file_is_passed_over(repo, capsys):
    repo(
        {
            ".github/workflows/empty.yml": "",
            ".github/workflows/pr.yml": caller(),
            ".github/required-checks": "policy / size\n",
        }
    )

    assert plan(capsys) == (0, "policy / size: pr-size --limit 400 (pr-policy.yml@v2)\n")


def test_in_dev_tooling_a_local_call_to_merge_when_green_can_require_retro_notes(repo):
    merge = (
        "on: [pull_request]\njobs:\n  merge:\n"
        "    uses: ./.github/workflows/merge-when-green.yml\n"
        "    with:\n      require-retro-notes: true\n"
    )
    repo({"pyproject.toml": '[project]\nname = "devtool"\n', ".github/workflows/merge.yml": merge})

    assert local_ci.retro_required("main") is True
