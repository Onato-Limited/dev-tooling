"""The owner's comment made while a session runs, before the loop writes its stop's why."""

from ralph_fakes import Clock, FakeSession
from test_ralph_loop import held_by_threads, loop
from test_ralph_loop_answer import stuck_on
from test_ralph_loop_restart import waiting_from_before

from devtool.brief import NOTHING_YET
from devtool.ralph import TODO, Issue, Outcome

MOVED_BACK = (7, "Moved back to Todo by the Ralph loop: you commented on PR #40.")


def comment_during_the_first_session(session, github, comment):
    """The owner comments on PR 40 while issue 7's first session runs, and never again."""
    said = []

    def once():
        if not said:
            said.append(comment)
            github.owner_comments[40] = comment

    session.while_running[7] = once


def test_a_comment_during_a_resumed_session_that_stops_without_a_why_resumes_it_again():
    github = waiting_from_before(comment=501)
    session = FakeSession(github, {7: stuck_on(40, "pick a licence")})
    comment_during_the_first_session(session, github, 502)

    loop(github, session, clock=Clock())

    assert session.worked == [7, 7]
    assert github.comments.count(MOVED_BACK) == 2


def test_a_comment_during_a_session_the_loop_then_stops_for_its_own_reason_resumes_it():
    github = waiting_from_before()
    github.issues[7] = Issue(7, TODO)
    session = FakeSession(github, {7: (Outcome(pr=40), held_by_threads(40, 2), True)})
    comment_during_the_first_session(session, github, 502)

    loop(github, session, clock=Clock())

    assert session.worked[:2] == [7, 7]
    assert MOVED_BACK in github.comments


def test_with_the_owners_comment_waiting_the_why_isnt_written_and_the_owner_isnt_pinged():
    github = waiting_from_before(comment=501)
    session = FakeSession(github, {7: stuck_on(40, "pick a licence")})
    comment_during_the_first_session(session, github, 502)
    notes = []

    loop(github, session, notes, clock=Clock())

    assert github.explained == [
        (40, NOTHING_YET, True),  # taken back for 501
        (40, NOTHING_YET, True),  # taken back for 502; the first stop wrote nothing
        (40, "needs a human: pick a licence", False),  # the second stop
    ]
    assert sum("#7 needs you" in note for note in notes) == 1  # two stops, one ping
