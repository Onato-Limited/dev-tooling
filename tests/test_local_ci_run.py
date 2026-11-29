import subprocess
from importlib.metadata import version
from pathlib import Path

import pytest

from devtool.local_ci_run import PullRequest, run

MAJOR = version("devtool").split(".")[0]
WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class FakeForge:
    """GitHub as local-ci reads it: the PR, who is running it, and the PR's review threads."""

    def __init__(self, pr):
        self.pr = pr
        self.fetched = []

    def pull(self, number):
        return self.pr

    def viewer(self):
        return "owner"

    def fetch(self, repository, path, ref):
        """A called workflow, served from this repo's own files."""
        self.fetched.append((repository, path))
        return (WORKFLOWS / Path(path).name).read_text()

    def query(self, text, variables):
        return {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [],
                    }
                }
            }
        }


@pytest.fixture
def caller(tmp_path, monkeypatch):
    """A caller checkout whose origin has `main` holding `files`, and PR #7 adding pr.txt."""

    def make(files, author="owner"):
        origin, checkout = tmp_path / "origin", tmp_path / "checkout"
        git(tmp_path, "init", "-q", "-b", "main", str(origin))
        for path, text in files.items():
            (origin / path).parent.mkdir(parents=True, exist_ok=True)
            (origin / path).write_text(text)
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "-m", "main")
        git(origin, "checkout", "-q", "-b", "pr")
        (origin / "pr.txt").write_text("the PR\n")
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "-m", "pr")
        head = git(origin, "rev-parse", "HEAD")
        git(origin, "update-ref", "refs/pull/7/head", head)
        git(origin, "checkout", "-q", "main")
        git(tmp_path, "clone", "-q", str(origin), str(checkout))
        monkeypatch.chdir(checkout)
        return FakeForge(PullRequest(7, "o/r", head, "main", author, "t", "b"))

    return make


def run_local_ci(forge, tmp_path):
    return run(7, forge, logs=tmp_path / "logs")


def checks(toml, required):
    return {".github/local-ci.toml": "[checks]\n" + toml, ".github/required-checks": required}


def test_each_check_runs_at_the_prs_head_and_the_table_lists_each(caller, tmp_path, capsys):
    forge = caller(checks('build = "test -f pr.txt"\nlint = "false"\n', "build\nlint\n"))

    assert run_local_ci(forge, tmp_path) == 1
    out = capsys.readouterr().out
    assert out.startswith(f"PR #7 at {forge.pr.head[:7]}, with devtool {version('devtool')}\n")
    assert "build: pass\n" in out
    assert "lint: fail\n" in out


def test_a_failed_checks_whole_log_is_kept_and_its_path_printed(caller, tmp_path, capsys):
    forge = caller(checks('lint = "echo first; echo the cause; false"\n', "lint\n"))

    run_local_ci(forge, tmp_path)

    kept = tmp_path / "logs" / "7" / "lint.log"
    assert kept.read_text() == "first\nthe cause\n"
    assert f"lint: fail\n  the whole log: {kept}\n" in capsys.readouterr().out


def test_a_pr_by_someone_else_is_refused_before_anything_runs(caller, tmp_path, capsys):
    forge = caller(checks('build = "touch ../ran"\n', "build\n"), author="stranger")

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "PR #7 is by stranger. local-ci runs only PRs by owner or the Ralph app, since the PR's "
        "code runs here as you.\n"
    )
    assert not (tmp_path / "ran").exists()


def test_the_ralph_apps_prs_are_run(caller, tmp_path, capsys):
    files = checks('build = "true"\n', "build\n") | {".ralph/config": "app_slug = loop-app\n"}
    forge = caller(files, author="app/loop-app")

    assert run_local_ci(forge, tmp_path) == 0


def test_a_local_ci_toml_command_sees_no_github_token(caller, tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghs_secret")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    forge = caller(checks('build = "test -z \\"$GH_TOKEN$GITHUB_TOKEN\\""\n', "build\n"))

    assert run_local_ci(forge, tmp_path) == 0


@pytest.mark.parametrize("ref", ["v1", "main"])
def test_a_call_to_dev_tooling_at_another_major_or_no_version_is_refused(
    caller, tmp_path, capsys, ref
):
    workflow = (
        "on: [pull_request]\njobs:\n  policy:\n"
        f"    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@{ref}\n"
    )
    forge = caller({".github/workflows/pr.yml": workflow, ".github/required-checks": "build\n"})

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        f"pr.yml calls dev-tooling at {ref}, but this is devtool {version('devtool')}. Run the "
        f"devtool its workflows call, or call dev-tooling at v{MAJOR}.\n"
    )


def test_review_threads_runs_last_whatever_its_place_in_the_list(caller, tmp_path, capsys):
    workflow = (
        "on: [pull_request]\njobs:\n  review-threads:\n"
        f"    uses: Onato-Limited/dev-tooling/.github/workflows/review-threads.yml@v{MAJOR}\n"
    )
    files = checks('build = "true"\n', "review-threads / threads\nbuild\n")
    forge = caller(files | {".github/workflows/threads.yml": workflow})

    assert run_local_ci(forge, tmp_path) == 0
    out = capsys.readouterr().out
    assert out.index("build: pass") < out.index("review-threads / threads: pass")


def test_required_checks_runs_in_process_reading_called_workflows_through_github(
    caller, tmp_path, capsys
):
    workflow = (
        "on: [pull_request]\njobs:\n  policy:\n"
        f"    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@v{MAJOR}\n"
        "  build:\n    runs-on: ubuntu-latest\n    steps: [{run: make}]\n"
    )
    files = checks('build = "true"\n', "policy / required-checks\nbuild\n")
    forge = caller(files | {".github/workflows/pr.yml": workflow})

    assert run_local_ci(forge, tmp_path) == 0
    assert "policy / required-checks: pass\n" in capsys.readouterr().out
    assert forge.fetched == [("Onato-Limited/dev-tooling", ".github/workflows/pr-policy.yml")]


def test_the_worktree_is_removed_after_a_failure(caller, tmp_path):
    forge = caller(checks('lint = "false"\n', "lint\n"))

    run_local_ci(forge, tmp_path)

    assert git(".", "worktree", "list").count("\n") == 0


def test_a_dev_tooling_check_with_no_runner_yet_is_not_run_and_fails(caller, tmp_path, capsys):
    workflow = (
        "on: [pull_request]\njobs:\n  policy:\n"
        f"    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@v{MAJOR}\n"
    )
    forge = caller(
        {".github/workflows/pr.yml": workflow, ".github/required-checks": "policy / size\n"}
    )

    assert run_local_ci(forge, tmp_path) == 1
    assert (
        "policy / size: not run: local-ci can't run pr-size yet (#206)\n" in capsys.readouterr().out
    )


def test_a_name_with_no_command_is_not_run_and_fails(caller, tmp_path, capsys):
    forge = caller({".github/required-checks": "nightly\n"})

    assert run_local_ci(forge, tmp_path) == 1
    assert "nightly: not run: no local command." in capsys.readouterr().out


def test_dev_toolings_own_calls_by_path_need_no_version(caller, tmp_path, capsys):
    workflow = "on: [pull_request]\njobs:\n  policy:\n    uses: ./.github/workflows/pr-policy.yml\n"
    files = checks('build = "true"\n', "build\n") | {
        "pyproject.toml": '[project]\nname = "devtool"\n'
    }
    forge = caller(files | {".github/workflows/pr.yml": workflow})

    assert run_local_ci(forge, tmp_path) == 0
