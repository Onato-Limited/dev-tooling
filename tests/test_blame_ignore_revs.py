import subprocess

import pytest

from devtool.blame_ignore_revs import main, run_command


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    return done.stdout.decode().strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A checkout whose `main` has a commit for each title given, oldest first."""

    def make(*titles):
        git(tmp_path, "init", "-q", "-b", "main")
        git(tmp_path, "config", "user.email", "a@example.com")
        git(tmp_path, "config", "user.name", "a")
        shas = {}
        for title in titles:
            git(tmp_path, "commit", "-q", "--allow-empty", "-m", title)
            shas[title] = git(tmp_path, "rev-parse", "HEAD")
        monkeypatch.chdir(tmp_path)
        return shas

    return make


def run(capsys, *argv):
    code = main(["--branch", "main", *argv])
    return code, capsys.readouterr().out


def test_each_missing_structural_commit_is_appended_with_its_title_oldest_first(
    repo, tmp_path, capsys
):
    shas = repo("Structural: move a (#1)", "feat: b (#2)", "Structural: rename c (#3)")

    assert run(capsys) == (0, "Listed 2 commits in .git-blame-ignore-revs.\n")
    assert (tmp_path / ".git-blame-ignore-revs").read_text() == (
        f"# Structural: move a (#1)\n{shas['Structural: move a (#1)']}\n"
        f"# Structural: rename c (#3)\n{shas['Structural: rename c (#3)']}\n"
    )


def test_a_listed_commit_isnt_added_again_and_the_file_is_kept(repo, tmp_path, capsys):
    shas = repo("Structural: move a (#1)", "Structural: rename c (#3)")
    kept = f"# Older\n{'f' * 40}\n# Structural: move a (#1)\n{shas['Structural: move a (#1)']}\n"
    (tmp_path / ".git-blame-ignore-revs").write_text(kept)

    assert run(capsys) == (0, "Listed 1 commit in .git-blame-ignore-revs.\n")
    added = f"# Structural: rename c (#3)\n{shas['Structural: rename c (#3)']}\n"
    assert (tmp_path / ".git-blame-ignore-revs").read_text() == kept + added


def test_with_nothing_missing_the_file_is_unchanged(repo, tmp_path, capsys):
    shas = repo("Structural: move a (#1)", "fix: b (#2)")
    kept = f"# Structural: move a (#1)\n{shas['Structural: move a (#1)']}"
    (tmp_path / ".git-blame-ignore-revs").write_text(kept)

    assert run(capsys) == (0, "Nothing to list: .git-blame-ignore-revs is up to date.\n")
    assert (tmp_path / ".git-blame-ignore-revs").read_text() == kept


def test_a_file_without_a_final_newline_gets_one_before_the_new_entries(repo, tmp_path, capsys):
    shas = repo("Structural: move a (#1)")
    (tmp_path / ".git-blame-ignore-revs").write_text(f"{'f' * 40}")

    run(capsys)

    sha = shas["Structural: move a (#1)"]
    assert (tmp_path / ".git-blame-ignore-revs").read_text() == (
        f"{'f' * 40}\n# Structural: move a (#1)\n{sha}\n"
    )


def test_the_prefix_and_file_are_inputs(repo, tmp_path, capsys):
    shas = repo("Structural: move a (#1)", "refactor: b (#2)")

    assert run(capsys, "--prefix", "refactor:", "--file", "revs") == (
        0,
        "Listed 1 commit in revs.\n",
    )
    assert (tmp_path / "revs").read_text() == f"# refactor: b (#2)\n{shas['refactor: b (#2)']}\n"


def test_only_the_branchs_own_commits_count_not_those_a_merge_brought_in(repo, tmp_path, capsys):
    repo("feat: a (#1)")
    git(tmp_path, "checkout", "-q", "-b", "side")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "Structural: on a branch")
    git(tmp_path, "checkout", "-q", "main")
    git(tmp_path, "merge", "-q", "--no-ff", "-m", "merge side", "side")

    assert run(capsys) == (0, "Nothing to list: .git-blame-ignore-revs is up to date.\n")


class Commands:
    """git and gh as --publish runs them: each call, and an output by the call's start."""

    def __init__(self, outputs=None):
        self.calls, self.outputs = [], outputs or {}

    def __call__(self, args):
        self.calls.append(args)
        joined = " ".join(args)
        return next((out for start, out in self.outputs.items() if joined.startswith(start)), "")

    def starts(self):
        return [" ".join(call[:3]) for call in self.calls]

    def body(self, start):
        call = next(call for call in self.calls if " ".join(call).startswith(start))
        return call[call.index("--body") + 1]


ISSUE = "gh issue create"
PR_CREATE = "gh pr create"
OPEN_PR = "gh pr list"
OPEN_ISSUE = "gh issue list"
PUSHED = "git show FETCH_HEAD:.git-blame-ignore-revs"
PUSH = ["git switch -C", "git add .git-blame-ignore-revs", "git commit -m", "git push -f"]


def test_publish_pushes_the_list_opens_a_tracking_issue_and_a_pr_and_turns_on_auto_merge(
    repo, capsys
):
    repo("Structural: move a (#1)")
    commands = Commands(
        {ISSUE: "https://github.com/o/r/issues/9\n", PR_CREATE: "https://github.com/o/r/pull/10\n"}
    )

    assert main(["--branch", "main", "--publish"], run=commands) == 0

    assert commands.starts() == [
        "gh pr list",
        *PUSH,
        "gh issue list",
        "gh issue create",
        "gh pr create",
        "gh pr merge",
    ]
    assert commands.calls[1][3] == "devtool/blame-ignore-revs"
    assert commands.calls[4][3:] == ["origin", "devtool/blame-ignore-revs"]
    assert commands.body(PR_CREATE).startswith("Closes #9\n")
    assert commands.calls[-1][3:] == ["https://github.com/o/r/pull/10", "--auto", "--squash"]
    assert "Opened PR https://github.com/o/r/pull/10 to list 1 commit." in capsys.readouterr().out


def test_publish_with_the_tracking_issue_open_reuses_it(repo):
    repo("Structural: move a (#1)")
    commands = Commands({OPEN_ISSUE: "4\n", PR_CREATE: "https://github.com/o/r/pull/10\n"})

    main(["--branch", "main", "--publish"], run=commands)

    assert "gh issue create" not in commands.starts()
    assert commands.body(PR_CREATE).startswith("Closes #4\n")


def test_publish_with_the_listing_pr_open_pushes_and_rewrites_its_body_with_every_commit(
    repo, capsys
):
    repo("Structural: move a (#1)", "Structural: rename c (#3)")
    commands = Commands({OPEN_PR: "12\n", OPEN_ISSUE: "4\n", PUSHED: "# older list\n"})

    main(["--branch", "main", "--publish"], run=commands)

    assert commands.starts() == [
        "gh pr list",
        "git fetch origin",
        "git show FETCH_HEAD:.git-blame-ignore-revs",
        *PUSH,
        "gh issue list",
        "gh pr edit",
    ]
    assert commands.calls[-1][3] == "12"
    body = commands.body("gh pr edit")
    assert body.startswith("Closes #4\n")
    assert "- Structural: move a (#1)\n- Structural: rename c (#3)\n" in body
    assert "Updated PR #12 to list 2 commits." in capsys.readouterr().out


def test_publish_with_the_listing_pr_already_holding_the_list_pushes_nothing(
    repo, tmp_path, capsys
):
    shas = repo("Structural: move a (#1)")
    listed = f"# Structural: move a (#1)\n{shas['Structural: move a (#1)']}\n"
    commands = Commands({OPEN_PR: "12\n", PUSHED: listed})

    main(["--branch", "main", "--publish"], run=commands)

    assert commands.starts() == [
        "gh pr list",
        "git fetch origin",
        "git show FETCH_HEAD:.git-blame-ignore-revs",
    ]
    assert "PR #12 already lists 1 commit." in capsys.readouterr().out


def test_publish_with_nothing_missing_pushes_nothing(repo, tmp_path):
    shas = repo("Structural: move a (#1)")
    (tmp_path / ".git-blame-ignore-revs").write_text(shas["Structural: move a (#1)"] + "\n")
    commands = Commands()

    main(["--branch", "main", "--publish"], run=commands)

    assert commands.calls == []


def test_a_command_runs_and_gives_its_output():
    assert run_command(["git", "--version"]).startswith("git version")
