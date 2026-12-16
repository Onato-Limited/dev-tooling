import pytest
from ralph_fakes import FakeGitHub, FakeSession
from test_ralph_approval import a_loop
from test_ralph_loop import loop, merged_run, pending_run

from devtool.gh import GitHubError
from devtool.ralph import (
    IN_PROGRESS,
    IN_REVIEW,
    TODO,
    Improvement,
    Issue,
    Outcome,
    PullRequest,
    Stop,
    Unreadable,
)

REASON = "PR #40 can't be read: gh api graphql: HTTP 502: Bad Gateway"


def test_a_pending_pr_github_cant_read_puts_its_issue_in_review_and_the_loop_goes_on():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41)})
    session.while_running = {8: lambda: github.unreadable.add(40)}
    notes = []

    stop = loop(github, session, notes)

    assert session.worked == [7, 8]
    assert github.moves.count((7, IN_REVIEW)) == 1
    assert github.comments == [(7, f"Moved to In review by the Ralph loop: {REASON}.")]
    assert notes[0] == (
        f"Ralph loop: #7 needs you (moved to In review): {REASON}.\n"
        "https://github.com/owner/repo/pull/40#issuecomment-9"
    )
    assert f"Moved to In review:\n- #7: {REASON}\n" in stop


def test_a_session_whose_own_pr_github_cant_read_leaves_its_issue_in_review_not_in_progress():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41)})
    session.while_running = {7: lambda: github.unreadable.add(40)}

    loop(github, session)

    assert session.worked == [7, 8]
    assert github.moves[:2] == [(7, IN_PROGRESS), (7, IN_REVIEW)]
    assert github.comments == [(7, f"Moved to In review by the Ralph loop: {REASON}.")]


def unreadable_pending(issue=None):
    """A loop waiting on PR 40, held by `issue`, which GitHub keeps failing to read."""
    github = FakeGitHub([])
    github.unreadable = {40}
    said, notes = [], []
    waiting = a_loop(github, said)
    waiting.notify = notes.append
    waiting.pending = {40: issue}
    with pytest.raises(Unreadable) as raised:
        waiting.refresh_pending()
    return waiting, raised.value, said, notes


def test_a_pr_no_issue_holds_is_said_notified_and_listed_when_the_loop_stops():
    waiting, error, said, notes = unreadable_pending()

    assert waiting.set_aside(error) is None

    assert (waiting.pending, said, notes) == ({}, [REASON], [f"Ralph loop: {REASON}."])
    assert waiting.stop_message(None) == (
        f"Ralph loop stopped: milestone complete.\nCouldn't be read, so set aside:\n- {REASON}"
    )


def test_a_pr_waiting_for_approval_is_its_issues_and_no_longer_waited_on():
    github = FakeGitHub([Issue(7, IN_REVIEW)])
    github.unreadable = {40}
    waiting = a_loop(github)
    waiting.approvals.wait(40, 7)
    github.reviewed = {40}  # approved, so the loop reads it to merge it

    with pytest.raises(Unreadable) as raised:
        waiting.take_back_approved()
    waiting.set_aside(raised.value)

    assert not waiting.approvals.any_waiting()
    assert github.comments == [(7, f"Moved to In review by the Ralph loop: {REASON}.")]


def until_green_in_review(github):
    """#7 is In review with PR 40, stopped until its checks pass; GitHub can't read PR 40."""
    github.prs_of = {7: (40,)}
    github.open_prs = {7}
    github.green_marks = {40}
    github.unreadable = {40}


def test_a_pr_stopped_until_green_is_its_issues_and_the_loop_goes_on_to_the_next():
    github = FakeGitHub([Issue(7, IN_REVIEW), Issue(8, TODO)])
    until_green_in_review(github)
    session = FakeSession(github, {8: merged_run(41)})

    stop = loop(github, session)

    assert session.worked == [8]
    assert github.comments == [(7, f"Moved to In review by the Ralph loop: {REASON}.")]
    assert f"Moved to In review:\n- #7: {REASON}\n" in stop


def test_a_pr_read_again_after_it_was_set_aside_stops_the_loop_with_its_reason():
    github = FakeGitHub([Issue(7, IN_REVIEW), Issue(8, TODO)])
    until_green_in_review(github)
    # The owner answers on PR 40, so #7 is resumed, and its session reports PR 40 again.
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41)})
    session.while_running = {8: lambda: github.owner_comments.update({40: 123})}

    stop = loop(github, session)

    assert session.worked == [8, 7]
    assert stop.startswith(f"Ralph loop stopped: {REASON}.\n")


def test_a_pr_set_aside_twice_is_told_once_and_gives_the_stop():
    waiting, error, said, notes = unreadable_pending()
    waiting.set_aside(error)

    assert waiting.set_aside(error) == Stop(REASON)
    assert (said, notes) == ([REASON], [f"Ralph loop: {REASON}."])  # told once


def test_its_retro_notes_are_not_read_when_the_loop_stops():
    waiting, error, _, _ = unreadable_pending()
    waiting.opened = [40]
    waiting.set_aside(error)

    assert "Missing retro notes" not in waiting.stop_message(None)


def test_any_other_github_error_still_stops_the_loop():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41)})
    session.while_running = {8: lambda: github.pr_fails.extend(["boom", "HTTP 401"])}

    with pytest.raises(GitHubError, match="HTTP 401"):
        loop(github, session)


def a_session_with_an_unreadable_pr(unreadable, needs_human=None):
    """#7's session opens PR 40, and PR 41 besides; GitHub can't read `unreadable`."""
    github = FakeGitHub([Issue(7, TODO)])
    github.prs[41] = PullRequest(number=41)
    outcome = Outcome(pr=40, also=(41,), needs_human=needs_human)
    session = FakeSession(github, {7: (outcome, PullRequest(number=40), True)})
    session.while_running = {7: lambda: github.unreadable.add(unreadable)}
    return github, session


def test_a_session_whose_own_pr_cant_be_read_still_has_its_other_pr_waited_on():
    github, session = a_session_with_an_unreadable_pr(40)

    loop(github, session)

    assert github.arranged[0] == 41
    assert github.comments[0] == (7, f"Moved to In review by the Ralph loop: {REASON}.")


def test_a_session_that_stopped_itself_keeps_its_reason_and_brief_when_its_pr_cant_be_read():
    github, session = a_session_with_an_unreadable_pr(40, needs_human="pick a licence")

    loop(github, session)

    reason = "needs a human: pick a licence"
    assert github.comments == [(7, f"Moved to In review by the Ralph loop: {reason}.")]
    assert github.explained == [(40, reason, False), (41, reason, False)]
    assert github.review_requested == [40, 41]


def test_a_sessions_other_pr_that_cant_be_read_is_told_and_its_own_pr_still_waited_on():
    github, session = a_session_with_an_unreadable_pr(41)
    notes = []

    loop(github, session, notes)

    reason = REASON.replace("#40", "#41")
    assert github.arranged[0] == 40
    assert notes[0] == f"Ralph loop: {reason}."
    assert (7, IN_REVIEW) not in github.moves


def test_an_improver_pr_that_cant_be_read_leaves_the_rest_of_its_outcome_taken():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(39)})
    session.improvement = Improvement(prs=(40, 41), proposals=(52,), needs_human="offline")
    session.improver_merges = False
    session.while_running = {"improve": lambda: github.unreadable.add(40)}
    notes = []

    loop(github, session, notes, improves=True)

    assert 41 in github.arranged
    assert notes[:3] == [
        f"Ralph loop: {REASON}.",
        "Ralph loop: the improver proposes #52; it needs your decision: "
        "https://inbox.test/o/r/issues/52.",
        "Ralph loop: the improver needs you: offline.",
    ]
