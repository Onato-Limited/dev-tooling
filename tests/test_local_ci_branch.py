import pytest
from test_local_ci_run import (
    DECLARED,
    TEN_LINES,
    THREADS_WORKFLOW,
    FakeForge,
    checks,
    git,
    policy,
    reviewed,
)

from devtool.local_ci_run import run_branch


@pytest.fixture
def branch(tmp_path, monkeypatch):
    """A checkout on a branch, cut from origin's `main` once it took `files`, that commits
    `branch_files` and pr.txt. `main` then gains `main_after`."""

    def make(files, branch_files=None, main_after=None):
        origin, checkout = tmp_path / "origin", tmp_path / "checkout"
        git(tmp_path, "init", "-q", "-b", "main", str(origin))
        for path, text in files.items():
            (origin / path).parent.mkdir(parents=True, exist_ok=True)
            (origin / path).write_text(text)
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "--allow-empty", "-m", "main")
        git(tmp_path, "clone", "-q", str(origin), str(checkout))
        git(checkout, "checkout", "-q", "-b", "work")
        for path, text in {"pr.txt": "the branch\n", **(branch_files or {})}.items():
            (checkout / path).write_text(text)
        git(checkout, "add", "-A")
        git(checkout, "commit", "-q", "-m", "work")
        if main_after:
            for path, text in main_after.items():
                (origin / path).write_text(text)
            git(origin, "add", "-A")
            git(origin, "commit", "-q", "-m", "main, after the branch")
        monkeypatch.chdir(checkout)
        return FakeForge(None)

    return make


def run_it(forge, tmp_path):
    return run_branch(forge, logs=tmp_path / "logs")


def test_the_branchs_checks_run_against_origins_default_branch(branch, tmp_path, capsys):
    lint = "lint = 'test \"$(git diff --name-only $LOCAL_CI_BASE...HEAD)\" = pr.txt'\n"
    forge = branch(checks(lint, "lint\n"), main_after={"later.txt": "main moved on\n"})

    assert run_it(forge, tmp_path) == 0
    head = git(tmp_path / "checkout", "rev-parse", "HEAD")
    assert capsys.readouterr().out == (
        f"Branch work at {head[:7]}, with devtool {DECLARED}. Nothing is posted.\nlint: pass\n"
    )
    fetched = git(tmp_path / "checkout", "rev-parse", "origin/main")
    assert fetched == git(tmp_path / "origin", "rev-parse", "main")


@pytest.mark.parametrize(
    ("files", "name"),
    [
        (policy("pr-shape"), "call / pr-shape"),
        (reviewed(), "call / review"),
        (
            checks("", "review-threads / threads\n")
            | {".github/workflows/t.yml": THREADS_WORKFLOW},
            "review-threads / threads",
        ),
    ],
    ids=["pr-shape", "the review", "review threads"],
)
def test_a_check_that_needs_a_pr_is_listed_as_skipped(branch, tmp_path, capsys, files, name):
    forge = branch(files)

    assert run_it(forge, tmp_path) == 0
    assert f"{name}: skipped, it needs a PR\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("files", "branch_files", "name", "said"),
    [
        (
            policy("size", "      limit: 5\n      approver: boss\n"),
            TEN_LINES,
            "call / size",
            "11 changed lines, limit 5",
        ),
        (
            policy("codeowners") | {".github/CODEOWNERS": "pr.txt @org/team @boss\n"},
            None,
            "call / codeowners",
            "  pr.txt  (@org/team, @boss)",
        ),
    ],
    ids=["oversized", "owned"],
)
def test_a_check_only_an_approval_passes_says_so_keeps_its_log_and_doesnt_fail(
    branch, tmp_path, capsys, files, branch_files, name, said
):
    forge = branch(files, branch_files)

    assert run_it(forge, tmp_path) == 0
    kept = tmp_path / "logs" / "work" / f"{name.replace(' / ', '-')}.log"
    assert f"{name}: needs approval\n  the whole log: {kept}\n" in capsys.readouterr().out
    assert said in kept.read_text()


@pytest.mark.parametrize(
    ("files", "branch_files", "name"),
    [
        (policy("size", "      limit: 5\n"), TEN_LINES, "call / size"),
        (
            policy("codeowners") | {".github/CODEOWNERS": "pr.txt @org/team you@example.com\n"},
            None,
            "call / codeowners",
        ),
    ],
    ids=["no approver", "owned only by a team and an email"],
)
def test_a_check_no_approval_can_pass_fails(branch, tmp_path, capsys, files, branch_files, name):
    forge = branch(files, branch_files)

    assert run_it(forge, tmp_path) == 1
    assert f"{name}: fail\n" in capsys.readouterr().out


def test_required_checks_reads_the_called_workflows_through_the_forge(branch, tmp_path, capsys):
    forge = branch(policy("required-checks"))

    assert run_it(forge, tmp_path) == 0
    assert "call / required-checks: pass\n" in capsys.readouterr().out
    assert forge.fetched == [("Onato-Limited/dev-tooling", ".github/workflows/pr-policy.yml")]


def test_a_failed_check_an_approval_cant_pass_fails(branch, tmp_path, capsys):
    forge = branch(policy("protected-paths", "      protected-paths: pr.txt\n"))

    assert run_it(forge, tmp_path) == 1
    assert "call / protected-paths: fail\n" in capsys.readouterr().out


def test_a_size_check_that_fails_for_another_reason_fails(branch, tmp_path, capsys):
    forge = branch(policy("size", "      limit: 400.0\n"))

    assert run_it(forge, tmp_path) == 1
    assert "call / size: fail\n" in capsys.readouterr().out


def test_a_failing_command_fails_the_run_and_keeps_its_log(branch, tmp_path, capsys):
    forge = branch(checks('lint = "echo the cause; false"\n', "lint\n"))

    assert run_it(forge, tmp_path) == 1
    kept = tmp_path / "logs" / "work" / "lint.log"
    assert kept.read_text() == "the cause\n"
    assert f"lint: fail\n  the whole log: {kept}\n" in capsys.readouterr().out


def test_nothing_is_posted_and_no_token_is_minted(branch, tmp_path):
    forge = branch(checks('lint = "true"\n', "lint\n"))
    forge.cant_comment = "no token can be minted"

    assert run_it(forge, tmp_path) == 0
    assert forge.comments == []


def test_uncommitted_changes_refuse_the_run_naming_them(branch, tmp_path, capsys):
    forge = branch(checks('lint = "touch ../ran"\n', "lint\n"))
    (tmp_path / "checkout" / "pr.txt").write_text("changed\n")
    (tmp_path / "checkout" / "new.txt").write_text("new\n")

    assert run_it(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "The checkout has uncommitted changes, and local-ci checks the branch as committed: "
        "commit or stash them, then run it again.\n"
        "   M pr.txt\n"
        "  ?? new.txt\n"
    )
    assert not (tmp_path / "ran").exists()


def test_a_base_with_no_required_checks_runs_nothing(branch, tmp_path, capsys):
    forge = branch({"README.md": "no checks\n"})

    assert run_it(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "No .github/required-checks at origin/HEAD, the branch's base. Add it there.\n"
    )


def test_an_origin_it_cant_fetch_from_runs_nothing(branch, tmp_path, capsys):
    forge = branch(checks('lint = "touch ../ran"\n', "lint\n"))
    git(tmp_path / "checkout", "remote", "set-url", "origin", str(tmp_path / "gone"))

    assert run_it(forge, tmp_path) == 1
    assert capsys.readouterr().out.startswith("Can't fetch from origin: ")
    assert not (tmp_path / "ran").exists()


def test_an_origin_with_no_default_branch_names_the_fix(branch, tmp_path, capsys):
    forge = branch(checks('lint = "touch ../ran"\n', "lint\n"))
    git(tmp_path / "checkout", "remote", "set-head", "origin", "--delete")
    # A fetch puts it back otherwise, from git 2.48.
    git(tmp_path / "checkout", "config", "remote.origin.followRemoteHEAD", "never")

    assert run_it(forge, tmp_path) == 1
    assert capsys.readouterr().out == (
        "origin has no default branch here. Run `git remote set-head origin --auto`, then "
        "local-ci again.\n"
    )
    assert not (tmp_path / "ran").exists()
