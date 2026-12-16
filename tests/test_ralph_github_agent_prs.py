import pytest
from test_ralph_github import FakeGh, adapter, run, runs_commit, sent_query, sent_variables

from devtool.gh import GitHubError
from devtool.ralph import AgentPR
from devtool.ralph_github import AGENT_PRS_QUERY


def node(
    number,
    login="the-app",
    kind="Bot",
    state="BLOCKED",
    auto_merge=True,
    labels=(),
    disabled_by=None,
    unlabelled=(),
    runs=(),
    branch="someone/feature",
    threads=(),
):
    events = [{"actor": {"login": disabled_by}}] if disabled_by else []
    events += [{"actor": {"login": by}, "label": {"name": name}} for by, name in unlabelled]
    return {
        "number": number,
        "author": {"__typename": kind, "login": login},
        "headRefOid": f"{number}abc",
        "headRefName": branch,
        "reviewThreads": {"nodes": [{"isResolved": resolved} for resolved in threads]},
        "mergeStateStatus": state,
        "autoMergeRequest": {"enabledAt": "2026-12-17T08:00:00Z"} if auto_merge else None,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "timelineItems": {"nodes": events},
        "commits": {"nodes": [runs_commit(*runs)]},
    }


def agent_prs(*nodes, merge_mode="auto"):
    gh = FakeGh(
        "ci\n# a comment\nreview\nstatus\n", {"repository": {"pullRequests": {"nodes": [*nodes]}}}
    )
    found = adapter(gh, merge_mode=merge_mode).agent_prs()
    path = "repos/owner/repo/contents/.github/required-checks"
    assert gh.calls[0] == (["api", path, "-H", "Accept: application/vnd.github.raw"], None)
    assert sent_query(gh.calls[1]) == f"query={AGENT_PRS_QUERY}"
    assert sent_variables(gh.calls[1]) == ["owner=owner", "repo=repo"]
    return found


def test_only_the_open_prs_the_agent_app_opened_are_listed():
    found = agent_prs(
        node(60),
        node(61, login="the-app[bot]"),
        node(62, login="the-owner", kind="User"),
        node(63, kind="User"),
        {**node(64), "author": None},  # a deleted account's PR
    )

    assert [pr.number for pr in found] == [60, 61]


def test_an_agent_pr_reads_its_head_and_merge_state():
    found = agent_prs(node(60, state="DIRTY"), node(61))

    assert found == [
        AgentPR(60, head="60abc", state="DIRTY", merge_arranged=True, pending=True),
        AgentPR(61, head="61abc", state="BLOCKED", merge_arranged=True, pending=True),
    ]


@pytest.mark.parametrize(
    ("runs", "pending", "failed", "cancelled"),
    [
        ((), True, False, ()),
        ((run("ci", None, None),), True, False, ()),
        ((run("ci", "FAILURE", "2026-12-17T08:00:00Z"),), False, True, ()),
        ((run("ci", "TIMED_OUT", "2026-12-17T08:00:00Z"),), False, True, ()),
        (
            (
                run("review", "CANCELLED", "2026-12-17T08:00:00Z", run_id=9),
                run("review", "SUCCESS", "2026-12-17T07:00:00Z", run_id=8),
                run("ci", "CANCELLED", "2026-12-17T08:00:00Z", run_id=3),
                run("lint", "CANCELLED", "2026-12-17T08:00:00Z", run_id=4),
                run("status", "CANCELLED", "2026-12-17T08:00:00Z", run_id=None),
            ),
            False,
            False,
            (3, 9),
        ),
        # Two required checks, jobs of one workflow run: the run is re-run once.
        (
            (
                run("ci", "CANCELLED", "2026-12-17T08:00:00Z", run_id=3),
                run("review", "CANCELLED", "2026-12-17T08:00:00Z", run_id=3),
            ),
            False,
            False,
            (3,),
        ),
    ],
)
def test_an_agent_prs_checks_are_its_head_commits_newest_runs(runs, pending, failed, cancelled):
    (found,) = agent_prs(node(60, runs=runs))

    assert (found.pending, found.failed, found.cancelled_runs) == (pending, failed, cancelled)


GREEN = "merge-when-green"


@pytest.mark.parametrize(
    ("mode", "labels", "disabled_by", "unlabelled", "arranged", "turned_off"),
    [
        ("auto", (), "the-owner", [], False, True),
        ("auto", (), "someone-else", [], False, False),
        ("auto", (), None, [("the-owner", GREEN)], False, False),
        ("label", (), "the-owner", [("the-owner", GREEN), ("the-owner", "bug")], False, True),
        ("label", (), "the-owner", [("the-owner", GREEN), ("someone-else", GREEN)], False, False),
        ("label", (), "the-owner", [], False, False),
        ("label", (GREEN,), None, [("the-owner", GREEN)], True, True),
    ],
)
def test_the_owner_turned_the_merge_off_as_the_merge_mode_does_it_last(
    mode, labels, disabled_by, unlabelled, arranged, turned_off
):
    pr = node(60, auto_merge=False, labels=labels, disabled_by=disabled_by, unlabelled=unlabelled)

    (found,) = agent_prs(pr, merge_mode=mode)

    assert (found.merge_arranged, found.owner_turned_off) == (arranged, turned_off)


def test_a_repo_without_required_checks_has_no_cancelled_run_to_rerun():
    cancelled = node(60, runs=(run("ci", "CANCELLED", "2026-12-17T08:00:00Z", run_id=3),))
    gh = FakeGh(GitHubError("HTTP 404"), {"repository": {"pullRequests": {"nodes": [cancelled]}}})

    (found,) = adapter(gh).agent_prs()

    assert found.cancelled_runs == ()


def test_an_event_whose_actor_is_gone_isnt_the_owners():
    pr = node(60, auto_merge=False)
    pr["timelineItems"]["nodes"] = [{"actor": None}]

    (found,) = agent_prs(pr)

    assert found.owner_turned_off is False


@pytest.mark.parametrize(
    ("disabled_by", "unlabelled", "mode", "turned_off"),
    [
        (None, [], "auto", False),
        ("someone-else", [], "auto", True),
        (None, [("someone-else", GREEN)], "label", True),
        (None, [("someone-else", "bug")], "label", False),
    ],
)
def test_a_merge_turned_off_by_anyone_was_arranged_before(
    disabled_by, unlabelled, mode, turned_off
):
    pr = node(60, auto_merge=False, disabled_by=disabled_by, unlabelled=unlabelled)

    (found,) = agent_prs(pr, merge_mode=mode)

    assert found.turned_off is turned_off


def test_an_agent_pr_reads_its_unresolved_threads_and_the_issue_whose_branch_it_is_on():
    found = agent_prs(
        node(60, branch="someone/12-ralph", threads=(True, False, False)),
        node(61, branch="someone/12-ralph-2"),
        node(62, branch="other/12-ralph"),
    )

    assert [(pr.number, pr.issue, pr.unresolved_threads) for pr in found] == [
        (60, 12, 2),
        (61, None, 0),
        (62, None, 0),
    ]
