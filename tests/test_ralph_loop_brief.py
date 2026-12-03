from ralph_fakes import FakeGitHub, FakeSession
from test_ralph_loop import loop, pending_run

from devtool.ralph import TODO, Issue, Outcome, PullRequest


def test_a_stop_the_loop_made_is_written_into_the_prs_brief_and_the_message_links_there():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40, behind=True)})
    session.update_fails = {40: "merging main conflicts in b.txt"}
    notes = []

    loop(github, session, notes=notes)

    reason = "PR #40 can't be brought up to date with main: merging main conflicts in b.txt"
    assert github.explained == [(40, reason, True)]
    assert notes[0] == (
        f"Ralph loop: #7 needs you (moved to In review): {reason}.\n"
        "https://github.com/owner/repo/pull/40#issuecomment-9"
    )


def test_a_stop_the_session_made_keeps_what_the_session_wrote_in_the_brief():
    github = FakeGitHub([Issue(7, TODO)])
    github.prs[41] = PullRequest(number=41)
    stuck = Outcome(pr=40, also=(41,), needs_human="I disagree with a review finding")
    session = FakeSession(github, {7: (stuck, PullRequest(number=40), True)})
    notes = []

    loop(github, session, notes=notes)

    reason = "needs a human: I disagree with a review finding"
    assert github.explained == [(40, reason, False), (41, reason, False)]
    assert notes[0].endswith(".\nhttps://github.com/owner/repo/pull/40#issuecomment-9")


def test_a_pr_that_fails_the_review_three_times_has_the_loops_reason_in_its_brief():
    github = FakeGitHub([Issue(7, TODO)])
    pr = PullRequest(number=40, changes_requested=3)
    session = FakeSession(github, {7: (Outcome(pr=40), pr, True)})

    loop(github, session)

    assert github.explained == [(40, "PR #40: the review requested changes 3 times", True)]
