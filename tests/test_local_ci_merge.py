import subprocess

import pytest

from devtool.local_ci_forge import PullRequest
from devtool.local_ci_merge import merge_green
from devtool.merge_decision import PullRequest as MergeView

HEAD = "5ca1ab1e" * 5
MERGED_AS = "c0ffee00" * 5
PR = PullRequest(7, "o/r", HEAD, "main", "someone", "feat: a change", "Closes #3")


class MergeForge:
    """GitHub as the merge step uses it: the PR's merge view, the merge, and its audit."""

    def __init__(self, head=HEAD):
        self.view = MergeView(
            number=7,
            title="feat: a change",
            body="Closes #3",
            head_sha=head,
            labels=["merge-when-green"],
            draft=False,
            mergeable="MERGEABLE",
            behind=False,
            checks={},
            blocking_threads=0,
            comments=[],
        )
        self.merged, self.commit_comments = [], []

    def merge_view(self, repository, number):
        return self.view

    def merge(self, repository, number, title, body, sha):
        self.merged.append((repository, number, title, body, sha))
        return MERGED_AS

    def parents(self, repository, sha):
        return 1

    def commit_comment(self, repository, sha, body):
        self.commit_comments.append((repository, sha))


@pytest.fixture
def base(tmp_path, monkeypatch):
    """A base with no workflows, so no merge needs retro notes."""
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
         "-m", "base"],
        check=True,
    )  # fmt: skip
    return "HEAD"


def test_a_green_pr_at_the_head_its_checks_ran_on_is_merged_there_and_audited(base, capsys):
    forge = MergeForge()

    assert merge_green(PR, {"build": "SUCCESS"}, forge, base) == 0

    [(repository, number, title, _, sha)] = forge.merged
    assert (repository, number, title, sha) == ("o/r", 7, "feat: a change (#7)", HEAD)
    assert forge.commit_comments == [("o/r", MERGED_AS)]
    assert capsys.readouterr().out == "PR #7 merged: feat: a change (#7)\n"


def test_a_pr_whose_head_moved_is_refused_naming_the_new_head(base, capsys):
    forge = MergeForge(head="f00dfeed" * 5)

    assert merge_green(PR, {"build": "SUCCESS"}, forge, base) == 1

    assert (forge.merged, forge.commit_comments) == ([], [])
    assert capsys.readouterr().out == (
        "PR #7 is at f00dfee now, not 5ca1ab1, where the checks ran. Run local-ci again on the "
        "new head.\n"
    )
