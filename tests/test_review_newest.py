import json
import subprocess

import pytest

from devtool import review_newest
from devtool.review_skip import fingerprint, marker

HEAD = "a" * 40
DIFF = "diff --git a/src/a.py b/src/a.py\n+x = 1\n"
RULES = {"CODING_STANDARDS.md": "Write tests first.\n"}


def review(verdict, title="feat: a", body="Closes #1"):
    fp = fingerprint(DIFF, title, body, RULES)
    return {"author": {"login": "github-actions"}, "body": f"Fine.\n\n{marker(verdict, fp, HEAD)}"}


class PR:
    """A fake `subprocess.run`: `gh pr view` answers with each view in turn, the last for good,
    and git with the PR's diff. A view that is a string fails with it."""

    def __init__(self, *views):
        self.views = list(views)
        self.calls = []
        self.slept = []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        assert kwargs == {"capture_output": True, "text": True, "check": True}
        if args[0] == "git":
            assert args[1] == "--attr-source=origin/main" and args[-1] == "origin/main...HEAD"
            out = "src/a.py\n" if "--name-only" in args else DIFF
            return subprocess.CompletedProcess(args, 0, out, "")
        fields = "headRefOid,title,body" + (
            ",comments" if any(c[0] == "git" for c in self.calls) else ""
        )
        assert args == ["gh", "pr", "view", "7", "--json", fields]
        view = self.views.pop(0) if len(self.views) > 1 else self.views[0]
        if isinstance(view, str):
            raise subprocess.CalledProcessError(1, args, "", view)
        return subprocess.CompletedProcess(args, 0, json.dumps(view), "")


def view(head=HEAD, title="feat: a", body="Closes #1", comments=()):
    return {"headRefOid": head, "title": title, "body": body, "comments": list(comments)}


def newest(tmp_path, monkeypatch, capsys, pr, *extra):
    monkeypatch.chdir(tmp_path)
    rules = tmp_path / ".review-rules"
    rules.mkdir()
    (rules / "CODING_STANDARDS.md").write_text(RULES["CODING_STANDARDS.md"])
    monkeypatch.setenv("EVENT_TITLE", "feat: a")
    monkeypatch.setenv("EVENT_BODY", "Closes #1")
    args = ["--base", "origin/main", "--pr", "7", "--head", HEAD, *extra]
    code = review_newest.main(
        args, run=pr, sleep=pr.slept.append, clock=lambda: 1000 + sum(pr.slept)
    )
    out = capsys.readouterr()
    return code, out.out, out.err


def test_a_run_for_the_prs_head_title_and_body_is_the_newest(tmp_path, monkeypatch, capsys):
    assert newest(tmp_path, monkeypatch, capsys, PR(view())) == (0, "superseded=false\n", "")


@pytest.mark.parametrize(
    "now", [view(body="Closes #1, and more"), view(title="feat: b"), view(head="b" * 40)]
)
def test_a_pr_edited_or_pushed_since_the_run_started_supersedes_it(
    tmp_path, monkeypatch, capsys, now
):
    code, out, err = newest(tmp_path, monkeypatch, capsys, PR(now))

    assert (code, out) == (0, "superseded=true\n")
    assert err == (
        "Review: the PR's head, title or body changed after this run started, and the run that "
        "change started reviews it. This run takes that verdict.\n"
    )


@pytest.mark.parametrize(
    ("stderr", "detail"),
    [
        ("HTTP 502\n", "HTTP 502"),
        (
            "",
            "Command '['gh', 'pr', 'view', '7', '--json', 'headRefOid,title,body']' returned "
            "non-zero exit status 1.",
        ),
    ],
)
def test_a_pr_that_cant_be_read_leaves_the_run_to_review(
    tmp_path, monkeypatch, capsys, stderr, detail
):
    code, out, err = newest(tmp_path, monkeypatch, capsys, PR(stderr))

    assert (code, out) == (0, "superseded=false\n")
    assert err == f"Review: can't tell whether a newer run reviews this PR ({detail}); reviewing.\n"


@pytest.mark.parametrize(("verdict", "code"), [("APPROVE", 0), ("REQUEST_CHANGES", 1)])
def test_waiting_ends_with_the_review_of_the_pr_as_it_is_now(
    tmp_path, monkeypatch, capsys, verdict, code
):
    edited = {"body": "Closes #1, and more"}
    pr = PR(
        view(**edited, comments=[review("APPROVE")]),
        "HTTP 502",
        view(**edited, comments=[review("APPROVE"), review(verdict, **edited)]),
    )

    got, out, err = newest(tmp_path, monkeypatch, capsys, pr, "--wait")

    assert (got, out) == (code, "")
    assert err == (
        f"Review: the newest review of this PR as it is now says {verdict}, and this run ends as "
        "it did. To review again, re-run the newest run, not this one.\n"
    )
    assert sum(c[0] == "gh" for c in pr.calls) == 3
    assert pr.slept == [20, 20]


def test_waiting_ends_at_once_when_the_pr_moved_to_a_new_head(tmp_path, monkeypatch, capsys):
    pr = PR(view(head="b" * 40))

    code, out, err = newest(tmp_path, monkeypatch, capsys, pr, "--wait")

    assert (code, out) == (0, "")
    assert pr.slept == []
    assert sum(c[0] == "gh" for c in pr.calls) == 1
    assert err == (
        f"Review: the PR's head is now {'b' * 40}, so this run's commit won't merge and its check "
        "doesn't matter.\n"
    )


def test_help_names_the_command_and_each_argument(capsys):
    with pytest.raises(SystemExit) as exit_:
        review_newest.main(["--help"])

    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert " ".join(out.split()).startswith(
        "usage: devtool review-newest [-h] --base BASE --pr PR --head HEAD [--wait] "
        "[--deadline DEADLINE] "
    )
    # argparse wraps the text, so whitespace is left out of the comparison.
    assert " ".join(out.split()).endswith(
        f"{' '.join(review_newest.__doc__.split())} options: -h, --help show this help message "
        "and exit --base BASE the PR's base ref, e.g. origin/main --pr PR the PR number "
        "--head HEAD the head commit this run's event carried "
        "--wait end with the newest run's verdict "
        "--deadline DEADLINE when --wait gives up, in seconds since the epoch (default 45 "
        "minutes from now)"
    )


def test_each_argument_but_wait_is_required(capsys):
    with pytest.raises(SystemExit):
        review_newest.main(["--wait"])

    assert capsys.readouterr().err.endswith(
        "error: the following arguments are required: --base, --pr, --head\n"
    )


def test_the_pr_is_a_number(capsys):
    with pytest.raises(SystemExit):
        review_newest.main(["--base", "origin/main", "--pr", "seven", "--head", HEAD])

    assert capsys.readouterr().err.endswith("error: argument --pr: invalid int value: 'seven'\n")


def test_waiting_gives_up_before_the_jobs_timeout_would_cancel_it(tmp_path, monkeypatch, capsys):
    pr = PR(view(body="Closes #1, and more", comments=[review("APPROVE")]))

    code, out, err = newest(tmp_path, monkeypatch, capsys, pr, "--wait", "--deadline", "1060")

    assert (code, out) == (1, "")
    assert pr.slept == [20, 20, 20]
    assert err == (
        "Review: the newest run posted no review of this PR as it is now by this run's deadline, "
        "so this run has no verdict to take. Once the newest run has posted one, re-run this "
        "run.\n"
    )


def test_waiting_gives_up_after_45_minutes_by_default(tmp_path, monkeypatch, capsys):
    pr = PR(view(body="Closes #1, and more"))

    assert newest(tmp_path, monkeypatch, capsys, pr, "--wait")[0] == 1
    assert sum(pr.slept) == 45 * 60
