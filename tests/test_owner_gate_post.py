import json

from gh_fakes import FakeGh

from devtool.owner_gate_post import NAME, main


def posted(gh):
    (call,) = gh.calls
    return call, json.loads(gh.options[0]["input"])


def test_a_verdict_is_posted_as_a_completed_check_run_on_the_head(tmp_path, capsys):
    verdict = tmp_path / "verdict.json"
    verdict.write_text(
        json.dumps({"conclusion": "success", "summary": "No owned files changed.\n"})
    )
    gh = FakeGh('{"html_url": "https://github.com/o/r/runs/9"}')

    code = main(["--verdict", str(verdict), "--repo", "o/r", "--sha", "c0ffee"], subprocess_run=gh)

    call, body = posted(gh)
    assert code == 0
    assert call == ["gh", "api", "-X", "POST", "repos/o/r/check-runs", "--input", "-"]
    assert body == {
        "name": NAME,
        "head_sha": "c0ffee",
        "status": "completed",
        "conclusion": "success",
        "output": {
            "title": "The owner gate passes this PR",
            "summary": "```\nNo owned files changed.\n```",
        },
    }
    assert capsys.readouterr().out == "Posted success: https://github.com/o/r/runs/9\n"


def test_a_failing_verdict_is_posted_as_a_failure_saying_an_owner_must_approve(tmp_path):
    verdict = tmp_path / "verdict.json"
    verdict.write_text(json.dumps({"conclusion": "failure", "summary": "Ask an owner.\n"}))
    gh = FakeGh('{"html_url": "u"}')

    assert (
        main(["--verdict", str(verdict), "--repo", "o/r", "--sha", "c0ffee"], subprocess_run=gh)
        == 0
    )

    _, body = posted(gh)
    assert body["conclusion"] == "failure"
    assert body["output"]["title"] == "An owner must approve this PR"


def test_without_a_verdict_nothing_is_posted_and_it_fails(tmp_path, capsys):
    gh = FakeGh("{}")

    code = main(
        ["--verdict", str(tmp_path / "none.json"), "--repo", "o/r", "--sha", "c0ffee"],
        subprocess_run=gh,
    )

    assert code == 1
    assert gh.calls == []
    assert capsys.readouterr().out == (
        "No verdict to post: the gate's check didn't finish. Nothing was posted, so the PR "
        "can't merge until the gate runs again.\n"
    )


def test_a_long_summary_is_cut_to_fit_a_check_run(tmp_path):
    verdict = tmp_path / "verdict.json"
    verdict.write_text(json.dumps({"conclusion": "failure", "summary": "x" * 70000}))
    gh = FakeGh('{"html_url": "u"}')

    main(["--verdict", str(verdict), "--repo", "o/r", "--sha", "c0ffee"], subprocess_run=gh)

    summary = posted(gh)[1]["output"]["summary"]
    assert len(summary) == 65535
    assert summary.endswith("…\n```")


def test_a_github_error_fails_naming_it(tmp_path, capsys):
    verdict = tmp_path / "verdict.json"
    verdict.write_text(json.dumps({"conclusion": "success", "summary": ""}))
    gh = FakeGh(fail="gh: Resource not accessible by integration (HTTP 403)")

    assert (
        main(["--verdict", str(verdict), "--repo", "o/r", "--sha", "c0ffee"], subprocess_run=gh)
        == 1
    )
    assert capsys.readouterr().out == (
        "Couldn't post the verdict: gh api -X POST repos/o/r/check-runs --input -: "
        "gh: Resource not accessible by integration (HTTP 403)\n"
        "No owner-gate check was posted, so the PR can't merge until the gate runs again. Check "
        "that the app is installed on the repo and has Checks: write.\n"
    )


def test_a_summary_that_just_fits_is_not_cut(tmp_path):
    verdict = tmp_path / "verdict.json"
    text = "x" * (65535 - len("```\n```"))
    verdict.write_text(json.dumps({"conclusion": "success", "summary": text}))
    gh = FakeGh('{"html_url": "u"}')

    main(["--verdict", str(verdict), "--repo", "o/r", "--sha", "c0ffee"], subprocess_run=gh)

    assert posted(gh)[1]["output"]["summary"] == f"```\n{text}```"
