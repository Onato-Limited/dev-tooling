"""local-ci's command line: what it parses, what it refuses, and the git it needs."""

import pytest
from test_local_ci_forge import FakeGh

from devtool import local_ci, local_ci_forge, local_ci_run
from devtool.local_ci_forge import GhForge


def test_local_ci_with_a_pr_number_runs_its_checks_through_github(monkeypatch):
    seen = []
    monkeypatch.setattr(
        local_ci_run,
        "run",
        lambda number, forge, merge, blockers_first: (
            seen.append((number, forge, merge, blockers_first)) or 0
        ),
    )

    assert local_ci.main(["7"]) == 0
    assert local_ci.main(["7", "--merge"]) == 0
    assert [(n, merge, first) for n, _, merge, first in seen] == [
        (7, False, False),
        (7, True, True),
    ]
    assert isinstance(seen[0][1], GhForge)


def test_local_ci_audit_audits_a_commit_on_main_through_github(monkeypatch):
    seen = []
    monkeypatch.setattr(
        local_ci_run, "audit_posted", lambda sha, forge: seen.append((sha, forge)) or 0
    )

    assert local_ci.main(["--audit", "5ca1ab1e"]) == 0
    assert [sha for sha, _ in seen] == ["5ca1ab1e"]
    assert isinstance(seen[0][1], GhForge)


USAGE = "usage: devtool local-ci [-h] [--plan] [--base BASE] [--merge] [--audit SHA] [pr]\n"


def test_local_ci_help_says_what_it_does_and_what_each_option_is_for(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit) as exit_:
        local_ci.main(["--help"])

    assert exit_.value.code == 0
    assert capsys.readouterr().out == (
        f"{USAGE}\nRun a PR's required checks on this machine, as CI runs them, for when Actions "
        "can't.\n\n"
        "positional arguments:\n"
        "  pr           the PR whose checks to run; with none, the branch's\n\n"
        "options:\n"
        "  -h, --help   show this help message and exit\n"
        "  --plan       print each check's command, and stop\n"
        "  --base BASE  --plan's ref to read the checks from (origin/HEAD)\n"
        "  --merge      merge the PR, as merge-when-green would, if green\n"
        "  --audit SHA  audit a commit on main that a PR merged as, from the results posted at "
        "its head\n"
    )


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (["7", "--audit", "5ca1ab1e"], "--audit audits a commit on main: drop the 7"),
        (["--audit", "5ca1ab1e", "--merge"], "--audit audits a commit on main: drop --merge"),
        (["--audit", "5ca1ab1e", "--plan"], "--audit audits a commit on main: drop --plan"),
        (["--audit", "5ca1ab1e", "--base", "x"], "--audit audits a commit on main: drop --base"),
    ],
)
def test_local_ci_audit_takes_no_pr_merge_or_plan(argv, error, capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit):
        local_ci.main(argv)

    assert capsys.readouterr().err == f"{USAGE}devtool local-ci: error: {error}\n"


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        (["--merge"], "--merge merges a PR: give its number"),
        (["7", "--plan"], "--plan prints the plan for --base, not a PR's: drop the 7"),
        (["7", "--base", "release"], "--base is for --plan: a PR's checks come from its own base"),
        (["--plan", "--merge"], "--merge merges a PR: give its number instead of --plan"),
    ],
)
def test_arguments_that_dont_go_together_run_nothing_and_exit_2(argv, error, capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit) as exit_:
        local_ci.main(argv)

    assert exit_.value.code == 2
    assert capsys.readouterr().err == f"{USAGE}devtool local-ci: error: {error}\n"


def test_a_pr_github_cant_read_fails_with_its_message(monkeypatch, capsys):
    monkeypatch.setattr(
        local_ci_forge, "GhForge", lambda: GhForge(run=FakeGh({}, fail="not found"))
    )

    assert local_ci.main(["7"]) == 1
    assert capsys.readouterr().out == (
        "Can't run PR #7's checks: gh pr view 7 --json "
        "number,headRefOid,baseRefName,author,title,body: not found\n"
    )


def test_an_audit_github_cant_read_fails_with_its_message(monkeypatch, capsys):
    monkeypatch.setattr(
        local_ci_forge, "GhForge", lambda: GhForge(run=FakeGh({}, fail="no access"))
    )

    assert local_ci.main(["--audit", "5ca1ab1e"]) == 1
    assert capsys.readouterr().out == (
        "Can't audit 5ca1ab1: gh repo view --json nameWithOwner -q .nameWithOwner: no access\n"
    )


APPLE_GIT = "git version 2.39.5 (Apple Git-154)\n"


@pytest.mark.parametrize("argv", [["7"], ["7", "--merge"]])
def test_local_ci_refuses_a_git_too_old_to_read_the_bases_attributes(monkeypatch, capsys, argv):
    ran = []
    monkeypatch.setattr(local_ci, "git_version", lambda: APPLE_GIT)
    monkeypatch.setattr(local_ci_run, "run", lambda *a, **k: ran.append(a) or 0)
    monkeypatch.setattr(local_ci_run, "audit_posted", lambda *a: ran.append(a) or 0)

    assert local_ci.main(argv) == 1
    assert ran == []
    assert capsys.readouterr().out == (
        "local-ci needs git 2.41 or newer, to read .gitattributes from the PR's base; this is "
        "git version 2.39.5 (Apple Git-154). Install a newer git, such as Homebrew's, and put it "
        "first on PATH.\n"
    )


@pytest.mark.parametrize("version", ["git version 2.41.0\n", "git version 3.0.1\n"])
def test_local_ci_runs_on_git_2_41_or_newer(monkeypatch, version):
    monkeypatch.setattr(local_ci, "git_version", lambda: version)
    monkeypatch.setattr(local_ci_run, "run", lambda number, forge, merge, blockers_first: 0)

    assert local_ci.main(["7"]) == 0


def test_the_git_version_is_gits_own_answer():
    assert local_ci.git_version().startswith("git version ")


def test_a_git_version_it_cant_read_isnt_refused():
    assert local_ci.too_old("git version (custom build)") is None


def test_an_audit_runs_no_diff_so_any_git_will_do(monkeypatch):
    monkeypatch.setattr(local_ci, "git_version", lambda: APPLE_GIT)
    monkeypatch.setattr(local_ci_run, "audit_posted", lambda sha, forge: 0)

    assert local_ci.main(["--audit", "5ca1ab1e"]) == 0


def test_with_no_pr_it_checks_the_branch(monkeypatch):
    ran = []
    monkeypatch.setattr(local_ci, "too_old", lambda version: None)
    monkeypatch.setattr("devtool.local_ci_run.run_branch", lambda forge: ran.append(forge) or 0)

    assert local_ci.main([]) == 0
    assert [type(forge).__name__ for forge in ran] == ["GhForge"]
