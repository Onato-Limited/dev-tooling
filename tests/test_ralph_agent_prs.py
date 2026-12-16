from dataclasses import replace

import pytest
from ralph_fakes import FakeGitHub, FakeSession
from test_ralph_approval import a_loop
from test_ralph_loop import loop, merged_run

from devtool.ralph import TODO, AgentPR, Issue

BLOCKED = AgentPR(60, head="a", state="BLOCKED", merge_arranged=True, cancelled_runs=(5, 7))


def passes(*states, issues=3, refusals=()):
    """A loop over `issues` merged issues, each taken after the agent PRs are looked after; the
    agent PRs are `states[i]` from the i-th pass on (the last one holds after)."""
    github = FakeGitHub([Issue(n, TODO) for n in range(7, 7 + issues)])
    github.agent_prs_, github.rerun_refusals = list(states[0]), list(refusals)
    session = FakeSession(github, {n: merged_run(40 + n) for n in range(7, 7 + issues)})
    for i, state in enumerate(states[1:]):
        session.while_running[7 + i] = lambda state=state: setattr(
            github, "agent_prs_", list(state)
        )
    notes, said = [], []
    loop(github, session, notes, said=said)
    assert notes.pop() == "Ralph loop stopped: milestone complete."
    return github, session, notes, said


def test_a_blocked_agent_pr_has_its_cancelled_runs_rerun_once_per_head():
    moved = replace(BLOCKED, head="b", cancelled_runs=(6,))

    github, session, _, said = passes([BLOCKED], [BLOCKED], [moved])

    assert github.reran == [5, 7, 6]
    assert session.worked == [7, 8, 9]
    assert said[1] == "PR #60 is blocked by its cancelled runs 5, 7; re-running them"


@pytest.mark.parametrize(
    "unsettled", [{"pending": True}, {"failed": True}, {"state": "CLEAN"}, {"state": "DIRTY"}]
)
def test_only_a_blocked_pr_whose_checks_finished_and_none_failed_is_rerun(unsettled):
    github, *_ = passes([replace(BLOCKED, issue=9, **unsettled)])

    assert github.reran == []


def test_a_pr_still_blocked_after_its_reruns_is_told_to_the_owner_once():
    rerun = replace(BLOCKED, cancelled_runs=())

    github, _, notes, _ = passes([BLOCKED], [rerun])

    assert github.reran == [5, 7]
    assert notes == [
        "Ralph loop: PR #60 is still blocked with no check failed after the loop re-ran its "
        "cancelled runs 5, 7; it needs you."
    ]


def test_a_clean_pr_with_auto_merge_off_gets_it_turned_back_on():
    clean = AgentPR(60, head="a", state="CLEAN", issue=9)

    github, _, notes, said = passes([clean], [replace(clean, merge_arranged=True)])

    assert github.arranged == [60]
    assert notes == []
    assert said[1] == "PR #60 was ready to merge with auto-merge off; the loop turned it back on"


def test_a_clean_pr_whose_auto_merge_the_owner_turned_off_is_told_to_them_once():
    github, _, notes, _ = passes([AgentPR(60, head="a", state="CLEAN", owner_turned_off=True)])

    assert github.arranged == []
    assert notes == [
        "Ralph loop: PR #60 is ready to merge, but you turned its auto-merge off; merge it or "
        "turn auto-merge back on."
    ]


@pytest.mark.parametrize(
    ("trouble", "why"),
    [
        ({"state": "DIRTY"}, "conflicts with its base"),
        ({"failed": True}, "has a failed check"),
        ({"unresolved_threads": 1}, "has unresolved review threads"),
        ({"state": "DIRTY", "failed": True}, "conflicts with its base and has a failed check"),
    ],
)
def test_a_troubled_pr_no_loop_issue_holds_is_told_to_the_owner_once(trouble, why):
    pr = AgentPR(60, **{"head": "a", "state": "BLOCKED", "merge_arranged": True, **trouble})

    _, _, notes, _ = passes([pr])

    assert notes == [f"Ralph loop: PR #60 {why}, and no loop issue holds it; it needs you."]


def test_a_troubled_pr_on_a_loop_issues_branch_is_left_to_its_session():
    held = AgentPR(60, head="a", state="DIRTY", merge_arranged=True, issue=12)

    _, _, notes, _ = passes([held])

    assert notes == []


def test_a_troubled_pr_the_loop_waits_on_is_left_to_that_wait():
    github = FakeGitHub([])
    github.agent_prs_ = [AgentPR(48, head="a", state="DIRTY", merge_arranged=True)]
    notes = []
    waiting = a_loop(github)
    waiting.notify = notes.append
    waiting.pending = {48: None}

    waiting.look_after_agent_prs()
    assert notes == []

    waiting.pending = {}
    waiting.look_after_agent_prs()
    assert len(notes) == 1


def test_a_rerun_github_refuses_is_said_and_tried_again_next_pass():
    github, session, _, said = passes([BLOCKED], issues=2, refusals=["run 5 is still running"])

    assert session.worked == [7, 8]
    assert github.reran == [5, 7]
    assert "PR #60: run 5 can't be re-run yet: run 5 is still running" in said
