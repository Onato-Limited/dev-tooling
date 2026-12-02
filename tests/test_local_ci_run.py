import subprocess
import tomllib
from pathlib import Path

import pytest

from devtool.local_ci_run import PullRequest, run

PYPROJECT = Path(__file__).parent.parent / "pyproject.toml"
DECLARED = tomllib.loads(PYPROJECT.read_text())["project"]["version"]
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

    def __init__(self, pr, threads=()):
        self.pr = pr
        self.threads = list(threads)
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
                        "nodes": self.threads,
                    }
                }
            }
        }


@pytest.fixture
def caller(tmp_path, monkeypatch):
    """A caller checkout, cloned before its origin's `main` took `files` and before PR #7, which
    adds pr.txt and `pr_files`, was pushed. Only `run()`'s fetch can bring either in."""

    def make(files, author="owner", pr_files=None, threads=()):
        origin, checkout = tmp_path / "origin", tmp_path / "checkout"
        git(tmp_path, "init", "-q", "-b", "main", str(origin))
        git(origin, "commit", "-q", "--allow-empty", "-m", "start")
        git(tmp_path, "clone", "-q", str(origin), str(checkout))
        for path, text in files.items():
            (origin / path).parent.mkdir(parents=True, exist_ok=True)
            (origin / path).write_text(text)
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "-m", "main")
        git(origin, "checkout", "-q", "-b", "pr")
        for path, text in {"pr.txt": "the PR\n", **(pr_files or {})}.items():
            (origin / path).write_text(text)
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "-m", "pr")
        head = git(origin, "rev-parse", "HEAD")
        git(origin, "update-ref", "refs/pull/7/head", head)
        git(origin, "checkout", "-q", "main")
        git(origin, "branch", "-q", "-D", "pr")
        monkeypatch.chdir(checkout)
        return FakeForge(PullRequest(7, "o/r", head, "main", author, "t", "b"), threads)

    return make


def run_local_ci(forge, tmp_path):
    return run(7, forge, logs=tmp_path / "logs")


def checks(toml, required):
    return {".github/local-ci.toml": "[checks]\n" + toml, ".github/required-checks": required}


def test_each_check_runs_at_the_prs_head_and_the_table_lists_each(caller, tmp_path, capsys):
    forge = caller(checks('build = "test -f pr.txt"\nlint = "false"\n', "build\nlint\n"))

    assert run_local_ci(forge, tmp_path) == 1
    out = capsys.readouterr().out
    assert out.startswith(f"PR #7 at {forge.pr.head[:7]}, with devtool {DECLARED}\n")
    assert "build: pass\n" in out
    assert "lint: fail\n" in out


def test_a_failed_checks_whole_log_is_kept_and_its_path_printed(caller, tmp_path, capsys):
    forge = caller(checks('lint = "echo the cause >&2; echo what came after; false"\n', "lint\n"))

    run_local_ci(forge, tmp_path)

    kept = tmp_path / "logs" / "7" / "lint.log"
    assert kept.read_text() == "the cause\nwhat came after\n"
    assert f"lint: fail\n  the whole log: {kept}\n" in capsys.readouterr().out


def test_a_pr_by_someone_else_is_refused_before_anything_runs(caller, tmp_path, capsys):
    forge = caller(checks(f'build = "touch {tmp_path}/ran"\n', "build\n"), author="stranger")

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


def test_review_threads_runs_last_whatever_its_place_in_the_list(caller, tmp_path, capsys):
    workflow = (
        "on: [pull_request]\njobs:\n  review-threads:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/review-threads.yml@v2\n"
    )
    files = checks('build = "true"\n', "review-threads / threads\nbuild\n")
    forge = caller(files | {".github/workflows/threads.yml": workflow})

    assert run_local_ci(forge, tmp_path) == 0
    out = capsys.readouterr().out
    assert out.index("build: pass") < out.index("review-threads / threads: pass")


def test_required_checks_runs_in_process_on_the_prs_tree_reading_workflows_through_github(
    caller, tmp_path, capsys
):
    workflow = (
        "on: [pull_request]\njobs:\n  policy:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@v2\n"
        "  build:\n    runs-on: ubuntu-latest\n    steps: [{run: make}]\n"
    )
    files = checks('build = "true"\n', "policy / required-checks\nbuild\n")
    ghost = {".github/required-checks": "policy / required-checks\nbuild\nghost\n"}
    forge = caller(files | {".github/workflows/pr.yml": workflow}, pr_files=ghost)

    assert run_local_ci(forge, tmp_path) == 1
    assert "policy / required-checks: fail\n" in capsys.readouterr().out
    kept = tmp_path / "logs" / "7" / "policy-required-checks.log"
    assert "ghost: matches no job that runs on pull requests." in kept.read_text()
    assert forge.fetched == [("Onato-Limited/dev-tooling", ".github/workflows/pr-policy.yml")]


def test_unresolved_review_threads_fail_the_threads_check(caller, tmp_path, capsys):
    workflow = (
        "on: [pull_request]\njobs:\n  review-threads:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/review-threads.yml@v2\n"
    )
    thread = {
        "isResolved": False,
        "isOutdated": False,
        "path": "a.py",
        "line": 1,
        "comments": {"nodes": [{"author": {"login": "r"}, "body": "fix this", "url": "u"}]},
    }
    files = checks("", "review-threads / threads\n") | {".github/workflows/t.yml": workflow}
    forge = caller(files, threads=[thread])

    assert run_local_ci(forge, tmp_path) == 1
    assert "review-threads / threads: fail\n" in capsys.readouterr().out
    assert "fix this" in (tmp_path / "logs" / "7" / "review-threads-threads.log").read_text()


def test_the_worktree_is_removed_after_a_failure(caller, tmp_path):
    forge = caller(checks('lint = "false"\n', "lint\n"))

    run_local_ci(forge, tmp_path)

    assert git(".", "worktree", "list").count("\n") == 0


def test_a_dev_tooling_check_with_no_runner_yet_is_not_run_and_fails(caller, tmp_path, capsys):
    workflow = (
        "on: [pull_request]\njobs:\n  policy:\n"
        "    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@v2\n"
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


def test_a_base_with_no_required_checks_says_so_naming_the_prs_base(caller, tmp_path, capsys):
    forge = caller({"README": "x\n"})

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "No .github/required-checks at origin/main, PR #7's base. Add it there.\n"
    )


def test_a_bad_local_ci_toml_says_so_naming_the_prs_base(caller, tmp_path, capsys):
    forge = caller(checks("build = [\n", "build\n"))

    assert run_local_ci(forge, tmp_path) == 1
    assert capsys.readouterr().out.startswith("Can't read .github/local-ci.toml at origin/main: ")


def test_a_fetch_that_fails_says_what_git_said(caller, tmp_path, capsys):
    forge = caller(checks('build = "true"\n', "build\n"))

    assert run(8, forge, logs=tmp_path / "logs") == 1
    out = capsys.readouterr().out
    assert out.startswith("Can't fetch PR #8 from origin: ")
    assert "refs/pull/8/head" in out


MAJOR = "2"  # what callers pin, `@v2`; a new major changes it here


def calling(ref, file="pr-policy.yml", on="[pull_request]", inputs=""):
    return (
        f"on: {on}\njobs:\n  call:\n"
        f"    uses: Onato-Limited/dev-tooling/.github/workflows/{file}@{ref}\n{inputs}"
    )


@pytest.mark.parametrize("ref", ["v1", "main", f"v{MAJOR}0", f"v{MAJOR}-beta"])
def test_a_call_to_dev_tooling_at_another_major_or_no_version_is_refused(
    caller, tmp_path, capsys, ref
):
    files = checks('build = "true"\n', "build\n") | {".github/workflows/pr.yml": calling(ref)}

    assert run_local_ci(caller(files), tmp_path) == 1
    assert capsys.readouterr().out == (
        f"pr.yml calls dev-tooling at {ref}, but this is devtool {DECLARED}. Run the devtool its "
        f"workflows call, or call dev-tooling at v{MAJOR}.\n"
    )


def test_every_workflow_at_another_version_is_named_in_one_refusal(caller, tmp_path, capsys):
    files = checks('build = "true"\n', "build\n") | {
        ".github/workflows/pr.yml": calling("v1"),
        ".github/workflows/ok.yml": calling(f"v{MAJOR}"),
        ".github/workflows/release.yml": calling("main"),
    }

    assert run_local_ci(caller(files), tmp_path) == 1
    assert capsys.readouterr().out == (
        f"pr.yml calls dev-tooling at v1, release.yml at main, but this is devtool {DECLARED}. "
        f"Run the devtool its workflows call, or call dev-tooling at v{MAJOR}.\n"
    )


@pytest.mark.parametrize("ref", [f"v{MAJOR}", f"v{MAJOR}.5.1"])
def test_a_call_at_a_version_tag_of_this_major_is_run(caller, tmp_path, ref):
    files = checks('build = "true"\n', "build\n") | {".github/workflows/pr.yml": calling(ref)}

    assert run_local_ci(caller(files), tmp_path) == 0


@pytest.mark.parametrize(
    "workflow",
    [
        calling("v1", "claude-review.yml", inputs="    with:\n      model: ${{ vars.MODEL }}\n"),
        calling("v1", "not-a-planned-job.yml"),
        calling("v1", on="[push]"),
    ],
    ids=["an input that is an expression", "a workflow outside JOBS", "a push-only workflow"],
)
def test_every_call_to_dev_tooling_has_its_version_checked(caller, tmp_path, capsys, workflow):
    files = checks('build = "true"\n', "build\n") | {".github/workflows/r.yml": workflow}

    assert run_local_ci(caller(files), tmp_path) == 1
    assert capsys.readouterr().out.startswith("r.yml calls dev-tooling at v1, ")


def test_dev_toolings_own_calls_by_path_need_no_version(caller, tmp_path):
    workflow = "on: [pull_request]\njobs:\n  policy:\n    uses: ./.github/workflows/pr-policy.yml\n"
    files = checks('build = "true"\n', "build\n") | {
        "pyproject.toml": '[project]\nname = "devtool"\n',
        ".github/workflows/pr.yml": workflow,
    }

    assert run_local_ci(caller(files), tmp_path) == 0
