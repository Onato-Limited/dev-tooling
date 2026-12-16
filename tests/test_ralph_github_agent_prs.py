import pytest
from test_ralph_github import FakeGh, adapter, run, runs_commit, sent_query, sent_variables

from devtool.gh import GitHubError
from devtool.ralph import AgentPR
from devtool.ralph_github import AGENT_PRS_QUERY


def node(
    number,
    login="the-app",
    kind="Bot",
    branch="feature",
    state="BLOCKED",
    auto_merge=True,
    labels=(),
    threads=(),
    disabled_by=None,
    runs=(),
):
    return {
        "number": number,
        "author": {"__typename": kind, "login": login},
        "headRefName": branch,
        "headRefOid": f"{number}abc",
        "mergeStateStatus": state,
        "autoMergeRequest": {"enabledAt": "2026-12-17T08:00:00Z"} if auto_merge else None,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "reviewThreads": {"nodes": [{"isResolved": resolved} for resolved in threads]},
        "timelineItems": {"nodes": [{"actor": {"login": disabled_by}}] if disabled_by else []},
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
    )

    assert [pr.number for pr in found] == [60, 61]


def test_an_agent_pr_reads_its_state_head_threads_and_the_issue_whose_branch_it_is_on():
    found = agent_prs(
        node(60, branch="someone/12-ralph", state="DIRTY", threads=(True, False, False)),
        node(61, branch="someone/12-ralph-2"),
    )

    assert found == [
        AgentPR(
            60,
            head="60abc",
            state="DIRTY",
            issue=12,
            merge_arranged=True,
            pending=True,
            unresolved_threads=2,
        ),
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
    ],
)
def test_an_agent_prs_checks_are_its_head_commits_newest_runs(runs, pending, failed, cancelled):
    (found,) = agent_prs(node(60, runs=runs))

    assert (found.pending, found.failed, found.cancelled_runs) == (pending, failed, cancelled)


@pytest.mark.parametrize(
    ("disabled_by", "turned_off"), [("the-owner", True), ("someone-else", False), (None, False)]
)
def test_the_owner_turned_auto_merge_off_when_they_last_disabled_it(disabled_by, turned_off):
    (found,) = agent_prs(node(60, auto_merge=False, disabled_by=disabled_by))

    assert (found.merge_arranged, found.owner_turned_off) == (False, turned_off)


@pytest.mark.parametrize(("labels", "arranged"), [((), False), (("merge-when-green",), True)])
def test_in_label_mode_a_merge_is_arranged_by_the_label(labels, arranged):
    (found,) = agent_prs(node(60, labels=labels, disabled_by="the-owner"), merge_mode="label")

    assert (found.merge_arranged, found.owner_turned_off) == (arranged, False)


def test_a_repo_without_required_checks_has_no_cancelled_run_to_rerun():
    cancelled = node(60, runs=(run("ci", "CANCELLED", "2026-12-17T08:00:00Z", run_id=3),))
    gh = FakeGh(
        GitHubError("gh: Not Found (HTTP 404)"),
        {"repository": {"pullRequests": {"nodes": [cancelled]}}},
    )

    (found,) = adapter(gh).agent_prs()

    assert found.cancelled_runs == ()
