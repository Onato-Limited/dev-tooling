import json
import subprocess

import pytest

from devtool import review_skip
from devtool.review_skip import fingerprint, marker

DIFF = "diff --git a/src/a.py b/src/a.py\n+x = 1\n"
RULES = {"CODING_STANDARDS.md": "Write tests first.\n"}
PRINT = fingerprint(DIFF, "feat: a", "Closes #1", RULES)
APPROVED_ON = "c" * 40


class Repo:
    """A fake `subprocess.run` for one PR: its diff against the base, the files its commits
    touched, the commits in its history, and `gh pr view`."""

    def __init__(
        self,
        comments=(),
        diff=DIFF,
        title="feat: a",
        body="Closes #1",
        fails=None,
        touched=("src/a.py",),
        history=(APPROVED_ON,),
    ):
        self.diff = diff
        self.view = {"title": title, "body": body, "comments": list(comments)}
        self.fails = fails
        self.touched = touched
        self.history = history

    def __call__(self, args, **kwargs):
        if self.fails:
            raise subprocess.CalledProcessError(1, args, "", self.fails)
        code = 0
        if args[:3] == ["git", "log", "--format="]:
            assert args[3:] == ["--name-only", "origin/main..HEAD"]
            out = "".join(f"{name}\n\n" for name in self.touched)
        elif args[:3] == ["git", "merge-base", "--is-ancestor"]:
            assert args[4] == "HEAD"
            out, code = "", 0 if args[3] in self.history else 1
        elif args[:2] == ["git", "diff"]:
            out = self.diff
        else:
            assert args[:3] == ["gh", "pr", "view"]
            out = json.dumps(self.view)
        return subprocess.CompletedProcess(args, code, out, "")


def review(verdict, fp, login="github-actions", quoting=""):
    body = f"{quoting}Looks fine.\n\n{marker(verdict, fp, APPROVED_ON)}\n"
    return {"author": {"login": login}, "body": body}


def decide(tmp_path, monkeypatch, capsys, repo):
    monkeypatch.chdir(tmp_path)
    rules = tmp_path / ".review-rules"
    rules.mkdir()
    (rules / "CODING_STANDARDS.md").write_text(RULES["CODING_STANDARDS.md"])
    code = review_skip.main(["--base", "origin/main", "--pr", "7"], run=repo)
    out, err = capsys.readouterr()
    return code, dict(line.split("=", 1) for line in out.splitlines()), err


def test_an_unchanged_diff_after_a_merge_from_the_base_branch_skips_the_review(
    tmp_path, monkeypatch, capsys
):
    repo = Repo([review("APPROVE", PRINT)])

    code, outputs, err = decide(tmp_path, monkeypatch, capsys, repo)

    assert (code, outputs) == (0, {"fingerprint": PRINT, "skip": "true", "approved": "c" * 40})
    assert err == (
        "Review: skipped. The diff, title, body and rules are those the review approved on "
        f"{'c' * 40}.\n"
    )


@pytest.mark.parametrize(
    ("repo", "why"),
    [
        (Repo(), "no earlier review of this PR to compare with"),
        (Repo([review("APPROVE", "0" * 64)]), "the diff, title, body or rules changed since"),
        (Repo([review("APPROVE", PRINT), review("REQUEST_CHANGES", PRINT)]), "asked for changes"),
        (Repo([review("APPROVE", PRINT, login="a-stranger")]), "no earlier review of this PR"),
        (
            Repo(
                [
                    review(
                        "REQUEST_CHANGES",
                        PRINT,
                        quoting=f"> {marker('APPROVE', PRINT, 'd' * 40)}\n",
                    )
                ]
            ),
            "asked for changes",
        ),
        (
            Repo(
                [
                    {
                        "author": {"login": "github-actions"},
                        "body": f"{marker('APPROVE', PRINT, 'd' * 40)}\nNo.",
                    }
                ]
            ),
            "no earlier review of this PR",
        ),
    ],
    ids=[
        "a first run",
        "a changed diff",
        "changes requested last",
        "a marker by someone else",
        "an approval quoted above the verdict",
        "a marker that isn't the last line",
    ],
)
def test_the_review_runs_unless_the_last_one_approved_the_same_fingerprint(
    tmp_path, monkeypatch, capsys, repo, why
):
    code, outputs, err = decide(tmp_path, monkeypatch, capsys, repo)

    assert (code, outputs["skip"]) == (0, "false")
    assert why in err


def test_a_pr_whose_commits_ever_changed_github_is_always_reviewed(tmp_path, monkeypatch, capsys):
    # An earlier push's workflow could have posted the approval; this diff no longer shows it.
    repo = Repo([review("APPROVE", PRINT)], touched=("src/a.py", ".github/workflows/x.yml"))

    code, outputs, err = decide(tmp_path, monkeypatch, capsys, repo)

    assert (code, outputs) == (0, {"fingerprint": PRINT, "skip": "false"})
    assert "a commit on this PR changes .github/, so it is always reviewed" in err


def test_an_approval_of_a_commit_outside_the_prs_history_is_not_trusted(
    tmp_path, monkeypatch, capsys
):
    repo = Repo([review("APPROVE", PRINT)], history=("d" * 40,))

    code, outputs, err = decide(tmp_path, monkeypatch, capsys, repo)

    assert (code, outputs["skip"]) == (0, "false")
    assert f"the approval names {'c' * 40}, which isn't in this PR's history" in err


def test_when_the_pr_cant_be_read_the_review_runs(tmp_path, monkeypatch, capsys):
    code, outputs, err = decide(tmp_path, monkeypatch, capsys, Repo(fails="HTTP 502"))

    assert (code, outputs) == (0, {"skip": "false"})
    assert "can't tell whether this PR changed since its last review" in err
    assert "HTTP 502" in err


@pytest.mark.parametrize(
    "changed",
    [
        (DIFF + "+y = 2\n", "feat: a", "Closes #1", RULES),
        (DIFF, "feat: b", "Closes #1", RULES),
        (DIFF, "feat: a", "Closes #1\nTests seen failing.", RULES),
        (DIFF, "feat: a", "Closes #1", {"CODING_STANDARDS.md": "Lint first.\n"}),
        (DIFF, "feat: a", "Closes #1", {**RULES, "SPEC.md": "x"}),
    ],
    ids=["diff", "title", "body", "a rule", "a rules file added"],
)
def test_the_fingerprint_covers_the_diff_title_body_and_rules(changed):
    assert fingerprint(*changed) != PRINT


def test_the_fingerprint_doesnt_run_one_field_into_the_next():
    assert fingerprint("a", "b", "", {}) != fingerprint("a", "", "b", {})


def test_the_fingerprint_is_the_sha256_of_the_json_list_of_what_is_reviewed():
    # The SHA-256 of ["diff --git a/src/a.py b/src/a.py\n+x = 1\n", "feat: a", "Closes #1",
    # [["CODING_STANDARDS.md", "Write tests first.\n"]]], with json.dumps's default separators.
    assert PRINT == "2efe2e82f2b27a627463faad86b48de904ac5ec76fb77766298fcda2eb81bd26"
