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

    def commit(repo, files):
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "--allow-empty", "-m", "c")

    def make(files, branch_files=None, main_after=None):
        origin, checkout = tmp_path / "origin", tmp_path / "checkout"
        git(tmp_path, "init", "-q", "-b", "main", str(origin))
        commit(origin, files)
        git(tmp_path, "clone", "-q", str(origin), str(checkout))
        git(checkout, "checkout", "-q", "-b", "work")
        commit(checkout, {"pr.txt": "the branch\n", **(branch_files or {})})
        if main_after:
            commit(origin, main_after)
        monkeypatch.chdir(checkout)
        return FakeForge(None)

    return make


def run_it(forge, tmp_path):
    return run_branch(forge, logs=tmp_path / "logs")


def test_the_branchs_checks_run_against_origins_default_branch_posting_nothing(
    branch, tmp_path, capsys
):
    lint = "lint = 'test \"$(git diff --name-only $LOCAL_CI_BASE...HEAD)\" = pr.txt'\n"
    forge = branch(checks(lint, "lint\n"), main_after={"later.txt": "main moved on\n"})
    forge.cant_comment = "no token can be minted"

    assert run_it(forge, tmp_path) == 0
    head = git(tmp_path / "checkout", "rev-parse", "HEAD")
    assert capsys.readouterr().out == (
        f"Branch work at {head[:7]}, with devtool {DECLARED}. Nothing is posted.\nlint: pass\n"
    )
    fetched = git(tmp_path / "checkout", "rev-parse", "origin/main")
    assert fetched == git(tmp_path / "origin", "rev-parse", "main")
    assert forge.comments == []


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
        (policy("size", "      limit: 400.0\n      approver: boss\n"), None, "call / size"),
        (
            policy("protected-paths", "      protected-paths: pr.txt\n"),
            None,
            "call / protected-paths",
        ),
    ],
    ids=["no approver", "owned only by a team and an email", "a bad input", "not approvable"],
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


def test_a_failing_command_fails_the_run_and_keeps_its_log(branch, tmp_path, capsys):
    forge = branch(checks('lint = "echo the cause; false"\n', "lint\n"))

    assert run_it(forge, tmp_path) == 1
    kept = tmp_path / "logs" / "work" / "lint.log"
    assert kept.read_text() == "the cause\n"
    assert f"lint: fail\n  the whole log: {kept}\n" in capsys.readouterr().out


def test_uncommitted_changes_refuse_the_run_naming_them(branch, tmp_path, capsys):
    forge = branch(checks(f'lint = "touch {tmp_path}/ran"\n', "lint\n"))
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
        "No .github/required-checks at origin/main, the branch's base. Add it there.\n"
    )


NO_DEFAULT = (
    "origin has no default branch here. Run `git remote set-head origin --auto`, then local-ci "
    "again.\n"
)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (["remote set-url origin gone"], "Can't fetch from origin: "),
        # From git 2.48 a fetch puts origin/HEAD back, unless told not to.
        (["remote set-head origin -d", "config remote.origin.followRemoteHEAD never"], NO_DEFAULT),
    ],
    ids=["unreachable", "no default branch"],
)
def test_an_origin_it_cant_use_runs_nothing(branch, tmp_path, capsys, change, said):
    forge = branch(checks(f'lint = "touch {tmp_path}/ran"\n', "lint\n"))
    for args in change:
        git(tmp_path / "checkout", *args.split())

    assert run_it(forge, tmp_path) == 1
    assert capsys.readouterr().out.startswith(said)
    assert not (tmp_path / "ran").exists()


def test_a_required_check_that_cant_be_run_fails_the_branch(branch, tmp_path, capsys):
    forge = branch({".github/required-checks": "nightly\n"})

    assert run_it(forge, tmp_path) == 1
    assert "nightly: not run: " in capsys.readouterr().out


def test_outside_a_git_repository_it_says_where_to_run_it(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))

    assert run_it(FakeForge(None), tmp_path) == 1
    assert capsys.readouterr().out == "Run local-ci from your checkout of the project.\n"
