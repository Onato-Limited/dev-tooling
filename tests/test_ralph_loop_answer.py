from dataclasses import replace

from ralph_fakes import Clock, FakeGitHub, FakeSession
from test_ralph_loop import loop

from devtool.ralph import IN_REVIEW, MERGE_TIMEOUT, POLL_SECONDS, TODO, Issue, Outcome, PullRequest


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
        "Still without your answer: PR #40. Once you've commented on it, move the issue back "
        "to Todo." in stop.splitlines()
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
