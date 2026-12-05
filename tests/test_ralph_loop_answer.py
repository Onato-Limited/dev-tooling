from dataclasses import replace

import pytest
from ralph_fakes import Clock, FakeGitHub, FakeSession
from test_ralph_loop import approval_stop, loop, pending_run

from devtool.ralph import (
    ATTENDED,
    CHECKS_PASSED,
    IN_REVIEW,
    MERGE_TIMEOUT,
    POLL_SECONDS,
    TODO,
    Issue,
    Outcome,
    PullRequest,
)


def stuck_on(pr, reason="choose a database"):
    return Outcome(pr=pr, needs_human=reason), PullRequest(number=pr), True


def test_the_owners_comment_on_a_waiting_pr_moves_its_issue_back_to_todo_for_a_resumed_session():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: stuck_on(40)})
    clock = Clock()
    clock.on_sleep = lambda: github.owner_comments.update({40: 501})

    loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert clock.sleeps[0] == POLL_SECONDS
    assert (7, TODO) in github.moves
    assert (7, "Moved back to Todo by the Ralph loop: you commented on PR #40.") in github.comments


def test_a_comment_the_loop_has_resumed_for_does_not_resume_a_second_session():
    github = FakeGitHub([Issue(7, TODO)])
    github.owner_comments[40] = 501  # made before the session stopped
    session = FakeSession(github, {7: stuck_on(40)})
    clock = Clock()

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert sum(clock.sleeps) == MERGE_TIMEOUT
    assert "Still without your answer: PR #40." in stop


def test_a_later_comment_resumes_the_session_again():
    github = FakeGitHub([Issue(7, TODO)])
    github.owner_comments[40] = 501
    session = FakeSession(github, {7: stuck_on(40)})
    clock = Clock()
    clock.on_sleep = lambda: github.owner_comments.update({40: 502})

    loop(github, session, clock=clock)

    assert session.worked == [7, 7, 7]


def test_the_loop_waits_an_hour_for_the_owners_answer_then_says_how_to_resume():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: stuck_on(40)})
    clock = Clock()

    stop = loop(github, session, clock=clock)

    assert session.worked == [7]
    assert sum(clock.sleeps) == MERGE_TIMEOUT
    assert (
        "Still without your answer: PR #40. Comment on it, and the loop's next start resumes "
        "its session." in stop.splitlines()
    )
    assert github.issues[7].status == IN_REVIEW


def test_an_issue_closed_while_its_pr_waits_for_an_answer_is_not_waited_for():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: stuck_on(40)})
    clock = Clock()
    clock.on_sleep = lambda: github.issues.update({7: replace(github.issues[7], is_open=False)})

    stop = loop(github, session, clock=clock)

    assert clock.sleeps == [POLL_SECONDS]
    assert "Still without your answer" not in stop


def test_a_stop_with_no_pr_waits_for_nothing():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: (Outcome(pr=None, needs_human="pick a licence"), None, True)})
    clock = Clock()

    loop(github, session, clock=clock)

    assert clock.sleeps == []


def test_a_pr_the_loop_is_merging_on_the_owners_approval_no_longer_waits_for_an_answer():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()

    def approved_then_commented():
        github.reviewed.add(12)
        github.prs[12] = replace(github.prs[12], checks=CHECKS_PASSED)
        if 12 in github.arranged:  # its merge is arranged, and never happens
            github.owner_comments[12] = 501

    clock.on_sleep = approved_then_commented

    stop = loop(github, session, clock=clock)

    assert stop.startswith("Ralph loop stopped: auto-merge still pending after 60 minutes: PR #12")
    assert "Still without your answer" not in stop
    assert (7, TODO) not in github.moves


def test_an_issue_the_owner_moved_back_to_todo_by_hand_no_longer_waits_for_an_answer():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: stuck_on(40)})
    clock = Clock()

    def moved_by_hand():
        if session.worked == [7]:
            session.runs[7] = pending_run(40)  # the resumed session leaves the PR to merge
            github.set_status(7, TODO)

    clock.on_sleep = moved_by_hand

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert "Still without your answer" not in stop


@pytest.mark.parametrize("comments", [True, False])
def test_an_issue_the_owner_took_to_attended_is_not_resumed_or_waited_on(comments):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: stuck_on(40)})
    clock = Clock()

    def taken_over():
        github.issues[7] = replace(github.issues[7], status=ATTENDED)
        if comments:
            github.owner_comments[40] = 501  # "Taking this one myself"

    clock.on_sleep = taken_over

    stop = loop(github, session, clock=clock)

    assert session.worked == [7]
    assert github.issues[7].status == ATTENDED
    assert clock.sleeps == [POLL_SECONDS]
    assert "Still without your answer" not in stop


def test_at_the_cap_an_approved_pr_taken_back_to_todo_is_not_waited_on_for_an_answer():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})  # its checks stay red
    clock = Clock()
    clock.on_sleep = lambda: github.reviewed.add(12)

    stop = loop(github, session, clock=clock, max_iterations=1)

    assert stop.startswith("Ralph loop stopped: iteration cap (1) reached.")
    assert "Still without your answer" not in stop
    assert sum(clock.sleeps) < MERGE_TIMEOUT


def test_at_the_cap_a_comment_on_one_of_an_issues_prs_ends_the_wait_on_them_all():
    github = FakeGitHub([Issue(7, TODO)])
    github.prs[41] = PullRequest(number=41)
    github.owner_comments = {40: 501, 41: 502}
    stuck = Outcome(pr=40, also=(41,), needs_human="choose a database")
    session = FakeSession(github, {7: (stuck, PullRequest(number=40), True)})
    clock = Clock()

    stop = loop(github, session, clock=clock, max_iterations=1)

    assert github.moves.count((7, TODO)) == 1
    assert "Still without your answer" not in stop
    assert clock.sleeps == []
