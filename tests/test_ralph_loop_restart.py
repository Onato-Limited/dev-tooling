"""The owner's comment on a PR whose issue a past run left in In review."""

import pytest
from ralph_fakes import Clock, FakeGitHub, FakeSession
from test_ralph_loop import loop, pending_run
from test_ralph_loop_answer import stuck_on

from devtool.brief import NOTHING_YET
from devtool.gh import GitHubError
from devtool.ralph import ATTENDED, IN_REVIEW, TODO, Issue


def waiting_from_before(comment=None):
    """Issue 7, In review from an earlier run, with PR 40 open, and the owner's comment on it."""
    github = FakeGitHub([Issue(7, IN_REVIEW)])
    github.open_prs.add(7)
    github.prs_of[7] = (40,)
    if comment is not None:
        github.owner_comments[40] = comment
    return github


def test_an_in_review_issue_whose_pr_has_the_owners_comment_is_taken_on_the_first_pass():
    github = waiting_from_before(comment=501)
    session = FakeSession(github, {7: pending_run(40)})

    loop(github, session, clock=Clock())

    assert session.worked == [7]
    assert github.moves[0] == (7, TODO)
    assert (7, "Moved back to Todo by the Ralph loop: you commented on PR #40.") in github.comments


def test_taking_an_issue_back_for_a_comment_sets_its_briefs_why_to_nothing_yet():
    github = waiting_from_before(comment=501)
    github.prs_of[7] = (40, 41)
    session = FakeSession(github, {7: pending_run(40)})

    loop(github, session, clock=Clock())

    assert github.explained[:2] == [(40, NOTHING_YET, True), (41, NOTHING_YET, True)]


def test_an_issue_with_the_owners_comment_on_two_of_its_prs_is_taken_back_once():
    github = waiting_from_before(comment=501)
    github.prs_of[7] = (40, 41)
    github.owner_comments[41] = 502
    session = FakeSession(github, {7: pending_run(40)})

    loop(github, session, clock=Clock())

    assert github.moves.count((7, TODO)) == 1
    assert [c for c in github.comments if c[0] == 7 and "Moved back" in c[1]] == [
        (7, "Moved back to Todo by the Ralph loop: you commented on PR #40.")
    ]


def test_an_issue_is_in_todo_before_its_briefs_are_reset_so_a_failed_reset_loses_no_comment():
    github = waiting_from_before(comment=501)
    github.prs_of[7] = (40, 41)
    github.explain_fails[41] = "502 Bad Gateway"

    with pytest.raises(GitHubError, match="502 Bad Gateway"):
        loop(github, FakeSession(github, {}), clock=Clock())

    assert github.issues[7].status == TODO
    assert (7, "Moved back to Todo by the Ralph loop: you commented on PR #40.") in github.comments


def test_one_whose_owners_comment_is_older_than_its_brief_is_left_in_review():
    github = waiting_from_before()
    session = FakeSession(github, {})

    loop(github, session, clock=Clock())

    assert session.worked == []
    assert github.issues[7].status == IN_REVIEW


def test_an_in_review_issue_from_an_earlier_run_doesnt_hold_the_loop_open():
    github = waiting_from_before()
    clock = Clock()

    stop = loop(github, FakeSession(github, {}), clock=clock)

    assert clock.sleeps == []
    assert "Still without your answer" not in stop


def test_a_resumed_session_that_stops_again_without_a_why_gets_its_reason_written_in():
    github = waiting_from_before(comment=501)
    session = FakeSession(github, {7: stuck_on(40, "pick a licence")})

    loop(github, session, clock=Clock())

    assert github.whys[40] == "needs a human: pick a licence"


def test_after_a_resumed_session_stops_again_a_restart_doesnt_resume_it_for_the_same_comment():
    github = waiting_from_before(comment=501)
    session = FakeSession(github, {7: stuck_on(40)})
    loop(github, session, clock=Clock())

    loop(github, session, clock=Clock())

    assert session.worked == [7]


def test_an_attended_issue_is_never_taken():
    github = waiting_from_before(comment=501)
    github.issues[7] = Issue(7, ATTENDED)

    loop(github, FakeSession(github, {}), clock=Clock())

    assert github.moves == []
    assert github.explained == []
