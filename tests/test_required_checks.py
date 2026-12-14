import io
import subprocess
import textwrap

import pytest

from devtool.required_checks import (
    FetchError,
    gh_fetch,
    main,
    parse_required,
    runs_on_pull_requests,
)

CI = """
on:
  pull_request:
  push:
    branches: [main]
jobs:
  lint:
    runs-on: ubuntu-latest
  coverage:
    name: Coverage gate
    runs-on: ubuntu-latest
"""


def repo(tmp_path, required, **workflows):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "required-checks").write_text(required)
    for name, text in workflows.items():
        (tmp_path / ".github" / "workflows" / f"{name}.yml").write_text(textwrap.dedent(text))
    return ["--root", str(tmp_path)]


def no_fetch(repository, path, ref):
    raise AssertionError(f"unexpected fetch of {repository}/{path}@{ref}")


def run(argv, fetch=no_fetch):
    return main(argv, stdin=io.StringIO(), fetch=fetch)


def test_the_file_parses_into_names_one_per_line_ignoring_comments_and_blank_lines():
    text = "# what a PR must pass\nlint\n\n  policy / size  \n# coverage\ncoverage\n"

    assert parse_required(text) == ["lint", "policy / size", "coverage"]


def test_a_name_that_matches_no_job_fails_naming_it_the_checks_that_exist_and_the_fix(
    tmp_path, capsys
):
    argv = repo(tmp_path, "lint\nlnt\n", ci=CI)

    code = run(argv)

    assert code == 1
    assert capsys.readouterr().out == (
        "lnt: matches no job that runs on pull requests.\n"
        "Checks that exist: Coverage gate, lint\n"
        "Every name in .github/required-checks must be a check a PR reports, or merges wait for it "
        "forever. Fix the name, or remove it.\n"
    )


def test_names_matching_a_job_by_its_name_or_its_id_pass(tmp_path, capsys):
    argv = repo(tmp_path, "lint\nCoverage gate\n", ci=CI)

    code = run(argv)

    assert code == 0
    assert capsys.readouterr().out == "All 2 required checks match a job that runs on PRs.\n"


RELEASE = """
on:
  push:
    branches: [main]
jobs:
  tag:
    runs-on: ubuntu-latest
"""


def test_a_job_in_a_workflow_that_does_not_run_on_pull_requests_fails_saying_so(tmp_path, capsys):
    argv = repo(tmp_path, "lint\ntag\n", ci=CI, release=RELEASE)

    code = run(argv)

    assert code == 1
    assert capsys.readouterr().out.splitlines()[:2] == [
        "tag: a job in release.yml, which doesn't run on pull requests, "
        "so it never reports on a PR.",
        "Checks that exist: Coverage gate, lint",
    ]


def test_the_string_and_list_forms_of_on_count_as_running_on_pull_requests(tmp_path, capsys):
    argv = repo(
        tmp_path,
        "a\nb\n",
        one="on: pull_request\njobs:\n  a:\n    runs-on: ubuntu-latest\n",
        many="on: [push, pull_request]\njobs:\n  b:\n    runs-on: ubuntu-latest\n",
    )

    assert run(argv) == 0


POLICY = """
on: workflow_call
jobs:
  size:
    runs-on: ubuntu-latest
  protected-paths:
    name: Protected paths
    runs-on: ubuntu-latest
"""

CALLS_LOCAL = """
on: pull_request
jobs:
  policy:
    uses: ./.github/workflows/policy.yml
"""


def test_a_job_calling_a_local_workflow_reports_caller_job_slash_called_job(tmp_path, capsys):
    argv = repo(
        tmp_path,
        "policy / size\npolicy / Protected paths\npolicy / sise\n",
        pr=CALLS_LOCAL,
        policy=POLICY,
    )

    code = run(argv)

    assert code == 1
    assert capsys.readouterr().out.splitlines()[:2] == [
        "policy / sise: matches no job that runs on pull requests.",
        "Checks that exist: policy / Protected paths, policy / size",
    ]


CALLS_REMOTE = """
on: pull_request
jobs:
  policy:
    uses: some-org/tools/.github/workflows/pr-policy.yml@v1
"""


def test_a_workflow_in_another_repo_is_fetched_at_its_ref_and_its_jobs_matched_exactly(
    tmp_path, capsys
):
    fetched = []

    def fetch(repository, path, ref):
        fetched.append((repository, path, ref))
        return POLICY

    argv = repo(tmp_path, "policy / Protected paths\npolicy / sise\n", pr=CALLS_REMOTE)

    code = run(argv, fetch=fetch)

    assert code == 1
    assert fetched == [("some-org/tools", ".github/workflows/pr-policy.yml", "v1")]
    assert capsys.readouterr().out.splitlines()[:2] == [
        "policy / sise: matches no job that runs on pull requests.",
        "Checks that exist: policy / Protected paths, policy / size",
    ]


def test_a_missing_required_checks_file_fails_with_the_fix(tmp_path, capsys):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)

    code = run(["--root", str(tmp_path)])

    assert code == 1
    assert capsys.readouterr().out == (
        "No .github/required-checks. Add one listing the checks a PR must pass, one per line, "
        "as they appear on the PR (a called workflow's jobs as `<caller job> / <called job>`).\n"
    )


MATRIX = """
on: pull_request
jobs:
  test:
    strategy:
      matrix:
        python: ["3.12", "3.13"]
    runs-on: ubuntu-latest
  build:
    name: Build ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu, macos]
    runs-on: ${{ matrix.os }}-latest
"""


def test_names_only_known_when_a_job_runs_match_loosely_and_say_so(tmp_path, capsys):
    argv = repo(tmp_path, "test (3.12)\nBuild ubuntu\n", ci=MATRIX)

    code = run(argv)

    assert code == 0
    assert capsys.readouterr().out == (
        "All 2 required checks match a job that runs on PRs.\n"
        "Matched loosely, since these names are only known when the job runs:\n"
        "  test (3.12) ~ test (…)\n"
        "  Build ubuntu ~ Build …\n"
    )


def test_a_local_call_inside_a_fetched_workflow_is_fetched_from_that_repo_and_ref(tmp_path):
    files = {
        ".github/workflows/pr-policy.yml": (
            "on: workflow_call\njobs:\n  inner:\n    uses: ./.github/workflows/inner.yml\n"
        ),
        ".github/workflows/inner.yml": "on: workflow_call\njobs:\n  size:\n    runs-on: x\n",
    }
    fetched = []

    def fetch(repository, path, ref):
        fetched.append((repository, path, ref))
        return files[path]

    argv = repo(tmp_path, "policy / inner / size\n", pr=CALLS_REMOTE)

    assert run(argv, fetch=fetch) == 0
    assert fetched[1] == ("some-org/tools", ".github/workflows/inner.yml", "v1")


def test_gh_fetch_asks_the_contents_api_for_the_raw_file_at_the_ref():
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="on: workflow_call\n")

    text = gh_fetch("some-org/tools", ".github/workflows/pr-policy.yml", "v1", run=fake_run)

    assert text == "on: workflow_call\n"
    assert calls == [
        (
            [
                "gh",
                "api",
                "-H",
                "Accept: application/vnd.github.raw",
                "repos/some-org/tools/contents/.github/workflows/pr-policy.yml?ref=v1",
            ],
            {"input": None, "capture_output": True, "text": True},
        )
    ]


def test_gh_fetch_raises_fetch_error_with_what_gh_said_when_it_fails():
    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="gh: Not Found (HTTP 404)\n")

    with pytest.raises(FetchError) as error:
        gh_fetch("some-org/tools", ".github/workflows/nope.yml", "v1", run=fake_run)

    assert str(error.value) == "gh: Not Found (HTTP 404)"


def test_a_called_workflow_that_cannot_be_fetched_fails_naming_it_and_the_fix(tmp_path, capsys):
    def fetch(repository, path, ref):
        raise FetchError("gh: Not Found (HTTP 404)")

    argv = repo(tmp_path, "policy / size\n", pr=CALLS_REMOTE)

    code = run(argv, fetch=fetch)

    assert code == 1
    assert capsys.readouterr().out == (
        "Can't read some-org/tools/.github/workflows/pr-policy.yml@v1, called by a job in "
        "pr.yml: gh: Not Found (HTTP 404)\n"
        "Check the job's `uses:` path and ref. A workflow in a private repo needs a token that "
        "can read it.\n"
    )


SWITCHED = """
on:
  workflow_call:
    inputs:
      approval-checks:
        type: boolean
        default: true
jobs:
  size:
    if: ${{ inputs.approval-checks }}
    runs-on: ubuntu-latest
  secrets:
    runs-on: ubuntu-latest
"""


def calls_switched(with_block=""):
    return f"""
on: pull_request
jobs:
  policy:
    uses: ./.github/workflows/policy.yml
{with_block}"""


def test_a_job_its_caller_turns_off_reports_no_check_and_fails_saying_which_input(tmp_path, capsys):
    caller = calls_switched("    with:\n      approval-checks: false\n")
    argv = repo(tmp_path, "policy / size\npolicy / secrets\n", pr=caller, policy=SWITCHED)

    code = run(argv)

    assert code == 1
    assert capsys.readouterr().out == (
        "policy / size: pr.yml turns its job off with `approval-checks: false`, so it's skipped, "
        "and a skipped check passes. Remove the name from .github/required-checks, or list the "
        "check that replaces it.\n"
    )


BLOCK = "|-\n        ${{\n          github.event_name == 'pull_request'\n        }}"


@pytest.mark.parametrize(
    "value",
    ["'${{ false }}'", "'${{ inputs.size }}'", "'on-${{ vars.x }}'", BLOCK],
    ids=["false", "an input", "within a string", "across lines"],
)
def test_a_switch_set_from_an_expression_fails_saying_the_job_can_be_skipped(
    tmp_path, capsys, value
):
    caller = calls_switched(f"    with:\n      approval-checks: {value}\n")
    argv = repo(tmp_path, "policy / size\npolicy / secrets\n", pr=caller, policy=SWITCHED)

    code = run(argv)

    assert code == 1
    assert capsys.readouterr().out == (
        "policy / size: pr.yml sets `approval-checks` from an expression, so the job can be "
        "skipped, and a skipped check passes. Remove the name from .github/required-checks, or "
        "list the check that replaces it. Or keep the job: set `approval-checks` to a literal "
        "`true` in pr.yml.\n"
    )


def test_a_switch_set_to_a_plain_string_leaves_its_job_on(tmp_path, capsys):
    caller = calls_switched("    with:\n      approval-checks: 'yes'\n")
    argv = repo(tmp_path, "policy / size\npolicy / secrets\n", pr=caller, policy=SWITCHED)

    assert run(argv) == 0


def forwarding(
    default="", forwarded="", name="approval-checks", passes="approval-checks", calls="policy"
):
    """A called workflow that passes its own input `name` on to `calls`.yml's `passes`, as
    `forwarded`, which is just `${{ inputs.<name> }}` unless given."""
    declared = f"\n        default: {default}" if default else ""
    forwarded = forwarded or f"${{{{ inputs.{name} }}}}"
    return f"""
on:
  workflow_call:
    inputs:
      {name}:
        type: boolean{declared}
jobs:
  inner:
    uses: ./.github/workflows/{calls}.yml
    with:
      limit: 400
      {passes}: {forwarded}
"""


def calls_outer(with_block="", calls="outer"):
    return f"""
on: pull_request
jobs:
  outer:
    uses: ./.github/workflows/{calls}.yml
{with_block}"""


def sets(name, value):
    return f"    with:\n      {name}: {value}\n"


REQUIRED = "outer / inner / size\nouter / inner / secrets\n"
REMOVE = "Remove the name from .github/required-checks, or list the check that replaces it."


def turned_off_by(file, switch, check="outer / inner / size"):
    return (
        f"{check}: {file} turns its job off with `{switch}: false`, so it's skipped, and a "
        f"skipped check passes. {REMOVE}\n"
    )


def set_from_an_expression_by(file, switch="approval-checks"):
    return (
        f"outer / inner / size: {file} sets `{switch}` from an expression, so the job can be "
        f"skipped, and a skipped check passes. {REMOVE} Or keep the job: set `{switch}` to a "
        f"literal `true` in {file}.\n"
    )


def test_a_switch_forwarded_from_an_input_its_caller_sets_true_leaves_the_job_on(tmp_path):
    argv = repo(
        tmp_path,
        REQUIRED,
        pr=calls_outer(sets("approval-checks", "true")),
        outer=forwarding(),
        policy=SWITCHED,
    )

    assert run(argv) == 0


def test_a_switch_forwarded_from_an_input_its_caller_sets_false_names_that_caller(tmp_path, capsys):
    argv = repo(
        tmp_path,
        REQUIRED,
        pr=calls_outer(sets("approval-checks", "false")),
        outer=forwarding(),
        policy=SWITCHED,
    )

    assert run(argv) == 1
    assert capsys.readouterr().out == turned_off_by("pr.yml", "approval-checks")


def test_a_switch_forwarded_under_another_name_names_the_input_its_caller_set(tmp_path, capsys):
    argv = repo(
        tmp_path,
        REQUIRED,
        pr=calls_outer(sets("run-approval", "false")),
        outer=forwarding(name="run-approval"),
        policy=SWITCHED,
    )

    assert run(argv) == 1
    assert capsys.readouterr().out == turned_off_by("pr.yml", "run-approval")


def test_a_switch_forwarded_twice_names_the_file_and_input_that_set_it(tmp_path, capsys):
    top = forwarding(name="gate", passes="run-approval", calls="outer")
    argv = repo(
        tmp_path,
        "outer / inner / inner / size\n",
        pr=calls_outer(sets("gate", "false"), calls="top"),
        top=top,
        outer=forwarding(name="run-approval"),
        policy=SWITCHED,
    )

    assert run(argv) == 1
    assert capsys.readouterr().out == turned_off_by(
        "pr.yml", "gate", "outer / inner / inner / size"
    )


def test_a_switch_forwarded_from_an_input_that_defaults_to_false_says_so(tmp_path, capsys):
    argv = repo(tmp_path, REQUIRED, pr=calls_outer(), outer=forwarding("false"), policy=SWITCHED)

    assert run(argv) == 1
    assert capsys.readouterr().out == (
        "outer / inner / size: outer.yml's `approval-checks` defaults to false and pr.yml doesn't "
        f"set it, so its job is skipped, and a skipped check passes. {REMOVE}\n"
    )


def test_a_switch_forwarded_from_a_default_that_is_an_expression_names_that_default(
    tmp_path, capsys
):
    outer = forwarding("${{ vars.APPROVALS }}")
    argv = repo(tmp_path, REQUIRED, pr=calls_outer(), outer=outer, policy=SWITCHED)

    assert run(argv) == 1
    assert capsys.readouterr().out == set_from_an_expression_by("outer.yml")


def test_a_switch_its_caller_sets_from_an_expression_and_is_forwarded_names_that_caller(
    tmp_path, capsys
):
    argv = repo(
        tmp_path,
        REQUIRED,
        pr=calls_outer(sets("approval-checks", "${{ vars.x }}")),
        outer=forwarding(),
        policy=SWITCHED,
    )

    assert run(argv) == 1
    assert capsys.readouterr().out == set_from_an_expression_by("pr.yml")


@pytest.mark.parametrize(
    "value",
    ["${{ inputs.approval-checks && vars.x }}", "${{ inputs.undeclared }}"],
    ids=["within a larger expression", "an input outer.yml doesn't declare"],
)
def test_a_switch_forwarded_any_other_way_still_counts_as_an_expression(tmp_path, capsys, value):
    argv = repo(
        tmp_path,
        REQUIRED,
        pr=calls_outer(sets("approval-checks", "true")),
        outer=forwarding(forwarded=value),
        policy=SWITCHED,
    )

    assert run(argv) == 1
    assert capsys.readouterr().out == set_from_an_expression_by("outer.yml")


APPROVAL = """
on: pull_request
jobs:
  approval:
    uses: ./.github/workflows/approval-jobs.yml
"""
APPROVAL_JOBS = """
on: workflow_call
jobs:
  size:
    runs-on: ubuntu-latest
"""


def test_a_turned_off_job_whose_check_another_workflow_reports_names_that_check(tmp_path, capsys):
    caller = calls_switched("    with:\n      approval-checks: false\n")
    argv = repo(
        tmp_path,
        "policy / size\n",
        pr=caller,
        policy=SWITCHED,
        approval=APPROVAL,
        **{"approval-jobs": APPROVAL_JOBS},
    )

    code = run(argv)

    assert code == 1
    assert capsys.readouterr().out == (
        "policy / size: pr.yml turns its job off with `approval-checks: false`, so it's skipped, "
        "and a skipped check passes. In .github/required-checks, rename it to `approval / size`.\n"
    )


OFF_BY_DEFAULT = SWITCHED.replace("default: true", "default: false")


def test_a_job_its_inputs_default_turns_off_reports_no_check_and_says_the_default_did_it(
    tmp_path, capsys
):
    argv = repo(tmp_path, "policy / size\n", pr=calls_switched(), policy=OFF_BY_DEFAULT)

    code = run(argv)

    assert code == 1
    assert capsys.readouterr().out.startswith(
        "policy / size: policy.yml's `approval-checks` defaults to false and pr.yml doesn't set "
        "it, so its job is skipped, and a skipped check passes."
    )


def test_a_caller_switching_on_a_job_its_default_turns_off_reports_its_check(tmp_path):
    caller = calls_switched("    with:\n      approval-checks: true\n")
    argv = repo(tmp_path, "policy / size\n", pr=caller, policy=OFF_BY_DEFAULT)

    assert run(argv) == 0


def test_a_job_switched_on_by_its_inputs_default_reports_its_check(tmp_path, capsys):
    argv = repo(tmp_path, "policy / size\n", pr=calls_switched(), policy=SWITCHED)

    assert run(argv) == 0


def test_a_job_switched_by_a_bare_inputs_if_is_read_as_turned_off(tmp_path, capsys):
    bare = SWITCHED.replace("if: ${{ inputs.approval-checks }}", "if: inputs.approval-checks")
    caller = calls_switched("    with:\n      approval-checks: false\n")
    argv = repo(tmp_path, "policy / size\n", pr=caller, policy=bare)

    assert run(argv) == 1
    assert "turns its job off with `approval-checks: false`" in capsys.readouterr().out


def test_an_input_with_no_default_that_the_caller_doesnt_set_turns_its_job_off(tmp_path):
    no_default = SWITCHED.replace("        default: true\n", "")
    argv = repo(tmp_path, "policy / size\n", pr=calls_switched(), policy=no_default)

    assert run(argv) == 1


DIRECT = """
on:
  pull_request:
  workflow_call:
    inputs:
      full:
        type: boolean
        default: false
jobs:
  lint:
    if: inputs.full
    runs-on: ubuntu-latest
"""


def test_a_job_in_a_workflow_read_directly_is_left_alone_whatever_its_if(tmp_path, capsys):
    argv = repo(tmp_path, "lint\n", ci=DIRECT)

    assert run(argv) == 0


def test_a_job_switched_by_an_input_its_workflow_doesnt_declare_is_always_off(tmp_path, capsys):
    undeclared = SWITCHED.replace("inputs.approval-checks }}", "inputs.missing }}")
    argv = repo(tmp_path, "policy / size\n", pr=calls_switched(), policy=undeclared)

    assert run(argv) == 1
    assert capsys.readouterr().out.startswith(
        "policy / size: policy.yml's job reads `inputs.missing`, which policy.yml doesn't "
        "declare, so the job is always skipped, and a skipped check passes."
    )


def test_a_called_job_whose_if_isnt_a_string_is_left_alone(tmp_path):
    literal = SWITCHED.replace("if: ${{ inputs.approval-checks }}", "if: false")
    argv = repo(tmp_path, "policy / size\n", pr=calls_switched(), policy=literal)

    assert run(argv) == 0


def test_a_fetched_workflows_turned_off_job_names_its_file_without_the_ref(tmp_path, capsys):
    argv = repo(tmp_path, "policy / size\n", pr=CALLS_REMOTE)

    code = run(argv, fetch=lambda repository, path, ref: OFF_BY_DEFAULT)

    assert code == 1
    assert capsys.readouterr().out.startswith(
        "policy / size: pr-policy.yml's `approval-checks` defaults to false and pr.yml doesn't "
    )


TOP_LEVEL_SIZE = """
on: pull_request
jobs:
  size:
    runs-on: ubuntu-latest
"""


def test_two_checks_that_could_replace_a_turned_off_one_are_both_named(tmp_path, capsys):
    caller = calls_switched("    with:\n      approval-checks: false\n")
    argv = repo(
        tmp_path,
        "policy / size\n",
        pr=caller,
        policy=SWITCHED,
        approval=APPROVAL,
        ci=TOP_LEVEL_SIZE,
        **{"approval-jobs": APPROVAL_JOBS},
    )

    run(argv)

    assert capsys.readouterr().out.endswith(
        "In .github/required-checks, rename it to `approval / size` or `size`.\n"
    )


def test_a_turned_off_name_beside_a_misspelt_one_gets_both_lines_and_the_fix(tmp_path, capsys):
    caller = calls_switched("    with:\n      approval-checks: false\n")
    argv = repo(tmp_path, "policy / size\npolicy / sise\n", pr=caller, policy=SWITCHED)

    assert run(argv) == 1
    assert capsys.readouterr().out == (
        "policy / size: pr.yml turns its job off with `approval-checks: false`, so it's skipped, "
        "and a skipped check passes. Remove the name from .github/required-checks, or list the "
        "check that replaces it.\n"
        "policy / sise: matches no job that runs on pull requests.\n"
        "Checks that exist: policy / secrets\n"
        "Every name in .github/required-checks must be a check a PR reports, or merges wait for it "
        "forever. Fix the name, or remove it.\n"
    )


def test_a_turned_off_job_in_a_workflow_not_run_on_prs_says_it_never_reports(tmp_path, capsys):
    caller = calls_switched("    with:\n      approval-checks: false\n").replace(
        "on: pull_request", "on: push"
    )
    argv = repo(tmp_path, "policy / size\n", release=caller, policy=SWITCHED)

    assert run(argv) == 1
    assert capsys.readouterr().out.splitlines()[0] == (
        "policy / size: a job in release.yml, which doesn't run on pull requests, so it never "
        "reports on a PR."
    )


OUTER = """
on: workflow_call
jobs:
  inner:
    uses: ./.github/workflows/policy.yml
    with:
      approval-checks: false
"""
CALLS_OUTER = """
on: pull_request
jobs:
  policy:
    uses: ./.github/workflows/outer.yml
"""


def test_a_nested_call_names_the_workflow_whose_with_turns_the_job_off(tmp_path, capsys):
    argv = repo(tmp_path, "policy / inner / size\n", pr=CALLS_OUTER, outer=OUTER, policy=SWITCHED)

    assert run(argv) == 1
    assert capsys.readouterr().out.startswith(
        "policy / inner / size: outer.yml turns its job off with `approval-checks: false`"
    )


def test_a_nested_call_names_the_workflow_that_doesnt_set_an_off_default(tmp_path, capsys):
    outer = OUTER.replace("    with:\n      approval-checks: false\n", "")
    argv = repo(
        tmp_path, "policy / inner / size\n", pr=CALLS_OUTER, outer=outer, policy=OFF_BY_DEFAULT
    )

    assert run(argv) == 1
    assert "defaults to false and outer.yml doesn't set it" in capsys.readouterr().out


def test_a_turned_off_name_whose_replacement_is_listed_is_told_to_go(tmp_path, capsys):
    caller = calls_switched("    with:\n      approval-checks: false\n")
    argv = repo(
        tmp_path,
        "policy / size\napproval / size\n",
        pr=caller,
        policy=SWITCHED,
        approval=APPROVAL,
        **{"approval-jobs": APPROVAL_JOBS},
    )

    run(argv)

    assert capsys.readouterr().out.endswith(
        "Remove it from .github/required-checks, since `approval / size` is listed already.\n"
    )


def test_a_quoted_on_key_names_the_triggers():
    assert runs_on_pull_requests({"on": ["pull_request"]})


def test_a_workflow_with_no_triggers_doesnt_run_on_pull_requests():
    assert not runs_on_pull_requests({})


def test_a_forwarded_switch_the_called_workflow_doesnt_declare_is_blamed_on_it(tmp_path, capsys):
    policy = SWITCHED.replace(
        "      approval-checks:\n        type: boolean\n        default: true\n", ""
    )
    argv = repo(
        tmp_path,
        REQUIRED,
        pr=calls_outer(sets("approval-checks", "true")),
        outer=forwarding(),
        policy=policy,
    )

    assert run(argv) == 1
    assert capsys.readouterr().out == (
        "outer / inner / size: policy.yml's job reads `inputs.approval-checks`, which policy.yml "
        f"doesn't declare, so the job is always skipped, and a skipped check passes. {REMOVE}\n"
    )
