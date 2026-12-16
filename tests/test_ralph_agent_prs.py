from dataclasses import replace

import pytest
from ralph_fakes import FakeGitHub, FakeSession
from test_ralph_approval import a_loop
from test_ralph_loop import loop, merged_run

from devtool.ralph import TODO, AgentPR, Issue

BLOCKED = AgentPR(60, head="a", state="BLOCKED", merge_arranged=True, cancelled_runs=(5, 7))


def passes(*states, issues=3, refusals=(), arrange_refusals=()):
    """A loop over `issues` merged issues, each taken after the agent PRs are looked after; the
    agent PRs are `states[i]` from the i-th pass on (the last one holds after)."""
    github = FakeGitHub([Issue(n, TODO) for n in range(7, 7 + issues)])
    github.agent_prs_, github.rerun_refusals = list(states[0]), list(refusals)
    github.arrange_refusals = list(arrange_refusals)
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
    "unsettled",
    [
        {"pending": True},
        {"failed": True},
        {"state": "CLEAN"},
        {"state": "DIRTY"},
        {"cancelled_runs": ()},
    ],
)
def test_only_a_blocked_pr_whose_checks_finished_and_none_failed_is_rerun(unsettled):
    pr = replace(BLOCKED, **unsettled)

    github, _, notes, said = passes([pr], [pr])

    assert github.reran == []
    assert not any("re-ran" in note for note in notes)
    assert not any("re-run" in line for line in said)


def test_a_pr_still_blocked_after_its_reruns_is_told_to_the_owner_once():
    rerun = replace(BLOCKED, cancelled_runs=())

    github, _, notes, _ = passes([BLOCKED], [rerun])

    assert github.reran == [5, 7]
    assert notes == [
        "Ralph loop: PR #60 is still blocked with no check failed after the loop re-ran its "
        "cancelled runs 5, 7; it needs you."
    ]


def test_a_clean_pr_with_auto_merge_off_gets_it_turned_back_on():
    clean = AgentPR(60, head="a", state="CLEAN", turned_off=True)

    github, _, notes, said = passes([clean], [replace(clean, merge_arranged=True)])

    assert github.arranged == [60]
    assert notes == []
    assert said[1] == "PR #60 was ready with auto-merge off; the loop turned it back on"


def test_a_clean_pr_whose_auto_merge_the_owner_turned_off_is_told_to_them_once():
    owners = AgentPR(60, head="a", state="CLEAN", turned_off=True, owner_turned_off=True)

    github, _, notes, _ = passes([owners])

    assert github.arranged == []
    assert notes == [
        "Ralph loop: PR #60 is ready to merge, but you turned its auto-merge off; merge it or "
        "turn auto-merge back on."
    ]


def test_a_rerun_github_refuses_is_said_and_tried_again_next_pass():
    github, session, _, said = passes([BLOCKED], issues=2, refusals=["run 5 is still running"])

    assert session.worked == [7, 8]
    assert github.reran == [5, 7]
    assert "PR #60: run 5 can't be re-run yet: run 5 is still running" in said


def test_a_merge_github_refuses_to_arrange_is_said_and_tried_again_next_pass():
    clean = AgentPR(60, head="a", state="CLEAN", turned_off=True)

    github, session, _, said = passes([clean], issues=2, arrange_refusals=["not allowed"])

    assert session.worked == [7, 8]
    assert github.arranged == [60]
    assert "PR #60: its auto-merge can't be turned back on yet: not allowed" in said


def test_a_clean_pr_whose_merge_was_never_arranged_is_left_alone():
    # Such as a loop issue's PR handed to the owner with a question: arranging its merge could
    # merge it before they answer.
    github, _, notes, said = passes([AgentPR(60, head="a", state="CLEAN")])

    assert github.arranged == []
    assert notes == []
    assert not any("PR #60" in line for line in said)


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


@pytest.mark.parametrize(
    "held",
    [
        lambda loop: setattr(loop, "pending", {48: None}),  # the loop waits on it
        lambda loop: loop.answers.watch({48: 12}),  # its issue waits In review
        lambda loop: loop.resuming.add(12),  # its issue's session is resumed next
    ],
)
def test_a_troubled_pr_the_loop_holds_is_left_to_it_and_one_it_doesnt_is_told(held):
    github = FakeGitHub([])
    github.agent_prs_ = [AgentPR(48, head="a", state="DIRTY", merge_arranged=True, issue=12)]
    notes = []
    looking = a_loop(github)
    looking.notify = notes.append

    looking.look_after_agent_prs()
    assert len(notes) == 1  # on a loop issue's branch, but nothing of the loop's holds it

    held(looking)
    looking.agent_told.clear()
    looking.look_after_agent_prs()
    assert len(notes) == 1
