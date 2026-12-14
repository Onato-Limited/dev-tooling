import pytest
from ralph_fakes import FakeGitHub, FakeSession
from test_ralph_approval import a_loop
from test_ralph_loop import loop, merged_run, pending_run

from devtool.gh import GitHubError
from devtool.ralph import IN_PROGRESS, IN_REVIEW, TODO, Issue, Stop, Unreadable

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
    assert notes[0].startswith(f"Ralph loop: #7 needs you (moved to In review): {REASON}.")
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


def test_a_pr_waiting_for_approval_is_no_longer_waited_on():
    waiting, error, _, _ = unreadable_pending()
    waiting.approvals.wait(40, 7)

    waiting.set_aside(error)

    assert not waiting.approvals.any_waiting()


def test_a_pr_read_again_after_it_was_set_aside_stops_the_loop():
    waiting, error, said, notes = unreadable_pending()
    waiting.set_aside(error)

    assert waiting.set_aside(error) == Stop(REASON)
    assert (said, notes) == ([REASON], [f"Ralph loop: {REASON}."])  # told once


def test_a_session_whose_pr_was_set_aside_before_stops_the_loop():
    github = FakeGitHub([Issue(7, TODO)])
    github.unreadable = {40}
    working = a_loop(github)
    working.session = FakeSession(github, {7: pending_run(40)})
    working.unreadable = {40}

    with pytest.raises(Unreadable):
        working.work(Issue(7, TODO))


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
