import json

import pytest

from devtool.approval_rerun import main
from devtool.merge_when_green import GitHubError

HEAD = "abc1234"


class FakeGitHub:
    """GitHub as approval-rerun reads it: a PR head's workflow runs and their jobs."""

    def __init__(self, runs, refuse=False):
        self.runs = runs
        self.refuse = refuse
        self.reran = []

    def rest(self, method, path, fields=None):
        if method == "POST":
            if self.refuse:
                raise GitHubError("HTTP 403: Resource not accessible by integration")
            self.reran.append(int(path.split("/")[-2]))
            return {}
        if "/jobs" in path:
            run_id = int(path.split("/runs/")[1].split("/")[0])
            return {"jobs": next(run["jobs"] for run in self.runs if run["id"] == run_id)}
        listed = [{k: v for k, v in run.items() if k != "jobs"} for run in self.runs]
        return {"workflow_runs": listed}


def job(id_, name, conclusion="failure"):
    return {"id": id_, "name": name, "conclusion": conclusion}


def run(id_, jobs, event="pull_request", sha=HEAD):
    return {"id": id_, "event": event, "head_sha": sha, "html_url": f"u/{id_}", "jobs": jobs}


def review(tmp_path, state="approved"):
    event = {
        "review": {"state": state},
        "pull_request": {"number": 7, "head": {"sha": HEAD}},
        "repository": {"full_name": "o/r"},
    }
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event))
    return str(path)


def rerun(tmp_path, github, state="approved"):
    return main(["--event", review(tmp_path, state)], rest=github.rest)


def test_an_approval_reruns_the_failed_size_and_codeowners_jobs_and_nothing_else(tmp_path, capsys):
    github = FakeGitHub(
        [
            run(
                1,
                [
                    job(11, "policy / size"),
                    job(12, "policy / codeowners"),
                    job(13, "policy / pr-shape"),
                    job(14, "approval / size", "success"),
                ],
            ),
            run(2, [job(21, "approval / codeowners")]),
        ]
    )

    assert rerun(tmp_path, github) == 0
    assert github.reran == [11, 12, 21]
    assert capsys.readouterr().out == (
        "Re-running policy / size, from u/1\n"
        "Re-running policy / codeowners, from u/1\n"
        "Re-running approval / codeowners, from u/2\n"
    )


def test_a_review_that_isnt_an_approval_reruns_nothing(tmp_path, capsys):
    github = FakeGitHub([run(1, [job(11, "policy / size")])])

    assert rerun(tmp_path, github, state="commented") == 0
    assert github.reran == []
    assert capsys.readouterr().out == "The review isn't an approval, so nothing is re-run.\n"


@pytest.mark.parametrize("other", [{"sha": "def5678"}, {"event": "pull_request_review"}])
def test_runs_at_another_head_or_from_another_event_are_left_alone(tmp_path, capsys, other):
    github = FakeGitHub([run(1, [job(11, "policy / size")], **other)])

    assert rerun(tmp_path, github) == 0
    assert github.reran == []
    assert capsys.readouterr().out == f"No failed size or codeowners job at {HEAD}.\n"


def test_github_refusing_the_rerun_says_what_the_caller_needs_and_fails(tmp_path, capsys):
    github = FakeGitHub([run(1, [job(11, "policy / size")])], refuse=True)

    assert rerun(tmp_path, github) == 1
    assert capsys.readouterr().out == (
        "Re-running policy / size, from u/1\n"
        "GitHub refused: HTTP 403: Resource not accessible by integration\n"
        "The calling job needs `permissions: actions: write`.\n"
    )
