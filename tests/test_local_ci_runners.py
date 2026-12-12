import json
from pathlib import Path
from types import SimpleNamespace

from devtool import local_ci_run
from devtool.local_ci import Devtool, Job
from devtool.local_ci_run import authors, flags, reviews_file, run_pr_shape


def a_step(flags_by_input, inputs):
    return Devtool("policy.yml", "v2", Job("devtool x", flags_by_input), inputs)


def test_an_input_is_passed_only_when_its_job_has_a_flag_for_it_and_it_has_a_value():
    step = a_step(
        {"limit": "--limit", "repo": None, "exclude": "--exclude"},
        {"limit": "400", "repo": "o/r", "exclude": ""},
    )

    assert flags(step) == ["--limit", "400"]


def test_local_ci_runs_prs_by_no_one_when_there_is_no_viewer_and_no_app(monkeypatch):
    monkeypatch.setattr(local_ci_run, "app_slug", lambda ref: None)

    assert authors(None, "HEAD") == set()
    assert authors("owner", "HEAD") == {"owner"}


class Forge:
    def __init__(self):
        self.asked = []

    def reviews(self, repo, number):
        self.asked.append(("reviews", repo, number))
        return [{"state": "APPROVED"}]

    def labels(self, repo, number):
        self.asked.append(("labels", repo, number))
        return ["bug", "opened-by-owner"]


def a_context(tmp_path, forge):
    pr = SimpleNamespace(repo="o/r", number=7, title="t", body="b", author="a")
    return SimpleNamespace(scratch=tmp_path, forge=forge, pr=pr, base="base", tree=tmp_path)


def test_the_reviews_file_holds_this_prs_reviews(tmp_path):
    forge = Forge()

    path = reviews_file(a_context(tmp_path, forge))

    assert json.loads(Path(path).read_text()) == [{"state": "APPROVED"}]
    assert forge.asked == [("reviews", "o/r", 7)]


def test_pr_shape_is_given_this_prs_labels_one_a_line(tmp_path, monkeypatch):
    forge = Forge()
    given = []
    monkeypatch.setattr(local_ci_run.pr_shape, "main", lambda argv, stdin: given.append(argv) or 0)
    monkeypatch.setattr(local_ci_run, "diff", lambda ctx, spec: "")

    run_pr_shape(a_context(tmp_path, forge), a_step({}, {}))

    labels = given[0][given[0].index("--labels-file") + 1]
    assert Path(labels).read_text() == "bug\nopened-by-owner\n"
    assert forge.asked == [("labels", "o/r", 7)]
