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
    """A fake `subprocess.run` for one PR: its diff against the base, the files that diff
    names, and `gh pr view`."""

    def __init__(
        self,
        comments=(),
        diff=DIFF,
        title="feat: a",
        body="Closes #1",
        fails=None,
    ):
        self.diff = diff
        self.view = {"title": title, "body": body, "comments": list(comments)}
        self.fails = fails

    def __call__(self, args, **kwargs):
        if self.fails:
            raise subprocess.CalledProcessError(1, args, "", self.fails)
        if args[:3] == ["git", "diff", "--name-only"]:
            out = "".join(
                line[13:].split(" ")[0] + "\n"
                for line in self.diff.splitlines()
                if line.startswith("diff --git a/")
            )
        elif args[:2] == ["git", "diff"]:
            out = self.diff
        else:
            assert args[:3] == ["gh", "pr", "view"]
            out = json.dumps(self.view)
        return subprocess.CompletedProcess(args, 0, out, "")


def review(verdict, fp, login="github-actions", quoting=""):
    body = f"{quoting}Looks fine.\n\n{marker(verdict, fp, APPROVED_ON)}\n"
    return {"author": {"login": login}, "body": body}


def decide(tmp_path, monkeypatch, capsys, repo, written=None):
    """review-skip's outputs, with the rules folder holding the standards and `written`."""
    monkeypatch.chdir(tmp_path)
    rules = tmp_path / ".review-rules"
    rules.mkdir()
    for name, text in (RULES | (written or {})).items():
        (rules / name).write_text(text)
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


def test_a_diff_that_changes_github_is_always_reviewed(tmp_path, monkeypatch, capsys):
    diff = "diff --git a/.github/workflows/x.yml b/.github/workflows/x.yml\n+on: push\n"
    approved = fingerprint(diff, "feat: a", "Closes #1", RULES)

    code, outputs, err = decide(
        tmp_path, monkeypatch, capsys, Repo([review("APPROVE", approved)], diff=diff)
    )

    assert (code, outputs) == (0, {"fingerprint": approved, "skip": "false"})
    assert "the diff changes .github/, so it is always reviewed" in err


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


def test_a_binary_rules_file_counts_by_its_bytes(tmp_path, monkeypatch):
    # A skill copied from the base branch can hold an image beside its SKILL.md.
    monkeypatch.chdir(tmp_path)
    icon = tmp_path / ".review-rules/.claude/skills/swiftui/icon.png"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"\x89PNG\xff\x00")
    first = review_skip.rules()
    icon.write_bytes(b"\x89PNG\xfe\x00")

    assert first != review_skip.rules()
    assert first[".claude/skills/swiftui/icon.png"].startswith("sha256:")


def test_the_prs_diff_file_isnt_a_rule_but_the_files_left_out_of_it_are(tmp_path, monkeypatch):
    # pr.diff's hunk offsets move when the branch is brought up to date; the skip hashes the
    # PR's diff itself, so the review isn't run again for that.
    monkeypatch.chdir(tmp_path)
    rules = tmp_path / ".review-rules"
    rules.mkdir()
    (rules / "CODING_STANDARDS.md").write_text("standards\n")
    (rules / "pr.diff").write_text("@@ -1,2 +1,3 @@\n")
    (rules / "excluded.txt").write_text("vendor/a.py\n")
    first = review_skip.rules()
    (rules / "pr.diff").write_text("@@ -11,2 +11,3 @@\n")

    assert review_skip.rules() == first
    assert "pr.diff" not in first
    (rules / "excluded.txt").write_text("vendor/b.py\n")
    assert review_skip.rules() != first


@pytest.mark.parametrize("diff", ["@@ -1,2 +1,3 @@\n", "@@ -11,2 +11,3 @@\n"])
def test_the_review_is_skipped_whatever_the_prs_diff_file_holds(
    tmp_path, monkeypatch, capsys, diff
):
    repo = Repo([review("APPROVE", PRINT)])

    code, outputs, _ = decide(tmp_path, monkeypatch, capsys, repo, {"pr.diff": diff})

    assert (code, outputs["skip"], outputs["fingerprint"]) == (0, "true", PRINT)


def test_a_change_to_the_files_left_out_of_the_diff_runs_the_review(tmp_path, monkeypatch, capsys):
    repo = Repo([review("APPROVE", PRINT)])

    code, outputs, err = decide(
        tmp_path, monkeypatch, capsys, repo, {"excluded.txt": "vendor/a.py\n"}
    )

    assert (code, outputs["skip"]) == (0, "false")
    assert "the diff, title, body or rules changed since the last review" in err
