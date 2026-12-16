import pytest

from devtool.gh import GitHubError
from devtool.run_failed import main

RUN = "https://github.com/o/r/actions/runs/99"
TITLE = "nightly: a scheduled run failed"


class FakeGitHub:
    """Open issues, a page at a time, and what was posted."""

    def __init__(self, pages=(), fail=False):
        self.pages = list(pages)
        self.fail = fail
        self.posted = []

    def rest(self, method, path, fields=None):
        if self.fail:
            raise GitHubError("HTTP 403: Resource not accessible by integration")
        if method == "POST":
            self.posted.append((path, fields))
            return {"number": 40}
        prefix = "repos/o/r/issues?state=open&per_page=100&page="
        assert method == "GET" and path.startswith(prefix), path
        page = int(path.removeprefix(prefix))
        return self.pages[page - 1] if page <= len(self.pages) else []


def report(github):
    return main(["--repo", "o/r", "--workflow", "nightly", "--run-url", RUN], rest=github.rest)


def test_the_first_failure_opens_an_issue_named_after_the_workflow(capsys):
    github = FakeGitHub()

    assert report(github) == 0

    [(path, fields)] = github.posted
    assert path == "repos/o/r/issues"
    assert fields["title"] == TITLE
    assert fields["body"] == (
        f"The scheduled run of `nightly` failed: {RUN}\n\n"
        "Each later failure adds a comment here while this issue is open. "
        "Close it once a run passes.\n"
    )
    assert capsys.readouterr().out == "run-failed: opened #40.\n"


def test_a_later_failure_comments_on_the_open_issue(capsys):
    github = FakeGitHub([[{"number": 12, "title": TITLE}]])

    assert report(github) == 0

    assert github.posted == [("repos/o/r/issues/12/comments", {"body": f"Failed again: {RUN}\n"})]
    assert capsys.readouterr().out == "run-failed: commented on #12.\n"


def test_the_issue_is_found_on_a_later_page():
    first = [{"number": n, "title": f"issue {n}"} for n in range(100)]
    github = FakeGitHub([first, [{"number": 140, "title": TITLE}]])

    report(github)

    assert [path for path, _ in github.posted] == ["repos/o/r/issues/140/comments"]


@pytest.mark.parametrize(
    "item",
    [
        {"number": 12, "title": "other: a scheduled run failed"},
        {"number": 12, "title": TITLE, "pull_request": {"url": "…"}},
    ],
    ids=["another workflow's", "a pull request"],
)
def test_only_an_open_issue_with_the_workflows_title_counts(item):
    github = FakeGitHub([[item]])

    report(github)

    assert [path for path, _ in github.posted] == ["repos/o/r/issues"]


def test_a_refusal_says_what_the_token_needs_and_fails(capsys):
    assert report(FakeGitHub(fail=True)) == 1

    assert capsys.readouterr().out == (
        "run-failed: GitHub refused: HTTP 403: Resource not accessible by integration\n"
        "  The calling job needs `issues: write` (and `contents: read`) in its permissions.\n"
    )
