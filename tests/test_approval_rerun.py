import json

import pytest

from devtool.approval_rerun import main
from devtool.merge_when_green import GitHubError

HEAD = "abc1234"
DENIED = "HTTP 403: Resource not accessible by integration"


class FakeGitHub:
    """GitHub as approval-rerun reads it: a PR head's workflow runs and their jobs. Like GitHub,
    it refuses to re-run a run a second time while the first re-run is still going."""

    def __init__(self, runs, refuse=None, unreadable=False):
        self.runs = runs
        self.refuse = refuse or {}
        self.unreadable = unreadable
        self.reran = []

    def rest(self, method, path, fields=None):
        if self.unreadable:
            raise GitHubError("HTTP 404: Not Found")
        run_id = int(path.split("/runs/")[1].split("/")[0]) if "/runs/" in path else None
        if method == "POST":
            assert path.endswith("/rerun-failed-jobs"), path
            if run_id in self.refuse:
                raise GitHubError(self.refuse[run_id])
            if run_id in self.reran:
                raise GitHubError("HTTP 403: This workflow is already running")
            self.reran.append(run_id)
            return {}
        if run_id is not None:
            return {"jobs": next(run["jobs"] for run in self.runs if run["id"] == run_id)}
        listed = [{k: v for k, v in run.items() if k != "jobs"} for run in self.runs]
        return {"workflow_runs": listed}


def job(name, conclusion="failure"):
    return {"name": name, "conclusion": conclusion}


def run(id_, jobs, event="pull_request", sha=HEAD, status="completed"):
    found = {"id": id_, "event": event, "head_sha": sha, "status": status}
    return found | {"html_url": f"u/{id_}", "jobs": jobs}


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


def test_an_approval_reruns_each_run_with_a_failed_size_or_codeowners_job_once(tmp_path, capsys):
    github = FakeGitHub(
        [
            run(1, [job("policy / size"), job("policy / codeowners"), job("policy / pr-shape")]),
            run(2, [job("approval / codeowners"), job("approval / size", "success")]),
            run(3, [job("policy / pr-shape")]),
        ]
    )

    assert rerun(tmp_path, github) == 0
    assert github.reran == [1, 2]
    assert capsys.readouterr().out == (
        "Re-running the failed jobs of u/1, for policy / size and policy / codeowners\n"
        "Re-running the failed jobs of u/2, for approval / codeowners\n"
    )


def test_a_review_that_isnt_an_approval_reruns_nothing(tmp_path, capsys):
    github = FakeGitHub([run(1, [job("policy / size")])])

    assert rerun(tmp_path, github, state="commented") == 0
    assert github.reran == []
    assert capsys.readouterr().out == "The review isn't an approval, so nothing is re-run.\n"


@pytest.mark.parametrize(
    "other",
    [{"sha": "def5678"}, {"event": "pull_request_review"}],
)
def test_runs_at_another_head_or_from_another_event_are_left_alone(tmp_path, capsys, other):
    github = FakeGitHub([run(1, [job("policy / size")], **other)])

    assert rerun(tmp_path, github) == 0
    assert github.reran == []
    assert capsys.readouterr().out == f"No failed size or codeowners job at {HEAD}.\n"


def test_a_job_named_only_size_isnt_a_called_size_check(tmp_path, capsys):
    github = FakeGitHub([run(1, [job("size")])])

    assert rerun(tmp_path, github) == 0
    assert github.reran == []


def test_a_run_still_going_is_skipped_and_the_others_rerun(tmp_path, capsys):
    github = FakeGitHub(
        [
            run(1, [job("policy / size")], status="in_progress"),
            run(2, [job("approval / size")]),
        ]
    )

    assert rerun(tmp_path, github) == 0
    assert github.reran == [2]
    assert capsys.readouterr().out == (
        "Skipping u/1, for policy / size: it is still in_progress. Re-run it by hand once it "
        "ends.\n"
        "Re-running the failed jobs of u/2, for approval / size\n"
    )


def test_a_refusal_for_permission_names_the_fix_and_the_others_still_rerun(tmp_path, capsys):
    github = FakeGitHub(
        [run(1, [job("policy / size")]), run(2, [job("approval / size")])], refuse={1: DENIED}
    )

    assert rerun(tmp_path, github) == 1
    assert github.reran == [2]
    assert capsys.readouterr().out == (
        "Re-running the failed jobs of u/1, for policy / size\n"
        f"GitHub refused: {DENIED}\n"
        "The calling job needs `permissions: actions: write`.\n"
        "Re-running the failed jobs of u/2, for approval / size\n"
    )


def test_any_other_refusal_says_to_rerun_by_hand(tmp_path, capsys):
    github = FakeGitHub([run(1, [job("policy / size")])], refuse={1: "HTTP 403: Logs expired"})

    assert rerun(tmp_path, github) == 1
    assert capsys.readouterr().out == (
        "Re-running the failed jobs of u/1, for policy / size\n"
        "GitHub refused: HTTP 403: Logs expired\n"
        "Re-run it by hand: u/1\n"
    )


def test_runs_that_cant_be_read_fail_with_githubs_message(tmp_path, capsys):
    github = FakeGitHub([], unreadable=True)

    assert rerun(tmp_path, github) == 1
    assert capsys.readouterr().out == (
        f"Can't read the workflow runs at {HEAD}: HTTP 404: Not Found\n"
    )
