import time
from dataclasses import replace

import pytest
from ralph_fakes import Clock, FakeDevices, FakeGitHub, FakeSession

from devtool.ralph import (
    ATTENDED,
    CHECKS_FAILED,
    CHECKS_PASSED,
    CHECKS_PENDING,
    DONE,
    IN_PROGRESS,
    IN_REVIEW,
    MERGE_TIMEOUT,
    NO_STATUS,
    POLL_SECONDS,
    TODO,
    Improvement,
    Issue,
    Outcome,
    PullRequest,
    RedCheck,
    Unstarted,
    needs_session,
    run,
)


def loop(
    github,
    session,
    notes=None,
    clock=None,
    max_iterations=10,
    improves=False,
    devices=None,
    said=None,
    local_ci=None,
    local_audit=None,
):
    notes = [] if notes is None else notes
    said = [] if said is None else said
    clock = clock or Clock()
    return run(
        2,
        github,
        session,
        notes.append,
        clock,
        clock.sleep,
        max_iterations,
        improves=improves,
        devices=devices or FakeDevices(),
        say=said.append,
        local_ci=local_ci,
        local_audit=local_audit,
    )


def merged_run(pr):
    return Outcome(pr=pr), PullRequest(number=pr), False


def test_takes_the_lowest_ready_todo_issue_and_marks_it_in_progress_first():
    github = FakeGitHub(
        [
            Issue(7, TODO),
            Issue(8, TODO),
            Issue(9, IN_PROGRESS),
            Issue(10, TODO),
        ],
        blocked_by={8: (7,), 10: (9,)},
    )
    github.open_prs = {9}
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})

    loop(github, session)

    assert session.worked == [7, 8]
    assert session.status_at_start == [IN_PROGRESS, IN_PROGRESS]
    assert github.moves[:2] == [(7, IN_PROGRESS), (8, IN_PROGRESS)]


@pytest.mark.parametrize(
    ("outcome", "pr", "reason"),
    [
        (
            Outcome(pr=40),
            PullRequest(number=40, changes_requested=3),
            "PR #40: the review requested changes 3 times",
        ),
        (
            Outcome(pr=40),
            PullRequest(number=40, ci_failure_streak=3, checks=CHECKS_FAILED),
            "PR #40: CI failed on 3 runs in a row",
        ),
        (
            Outcome(pr=None, needs_human="needs splitting: over 400 lines"),
            None,
            "needs a human: needs splitting: over 400 lines",
        ),
        (Outcome(pr=None), None, "no PR opened"),
    ],
    ids=["changes requested 3 times", "CI failed 3 runs in a row", "NEEDS_HUMAN", "no PR"],
)
def test_a_stuck_issue_goes_to_in_review_with_its_reason_and_the_loop_goes_on(outcome, pr, reason):
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: (outcome, pr, True), 8: merged_run(41)})

    loop(github, session)

    assert session.worked == [7, 8]
    assert github.moves[:2] == [(7, IN_PROGRESS), (7, IN_REVIEW)]
    assert github.comments == [(7, f"Moved to In review by the Ralph loop: {reason}.")]


def test_the_owner_is_messaged_as_soon_as_an_issue_needs_them():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    stuck = (Outcome(pr=None, needs_human="choose a database"), None, True)
    session = FakeSession(github, {7: stuck, 8: merged_run(41)})
    notes = []

    stop = loop(github, session, notes)

    assert notes == [
        "Ralph loop: #7 needs you (moved to In review): needs a human: choose a database.\n"
        "https://github.com/owner/repo/issues/7#issuecomment-1",
        stop,
    ]


def test_stops_with_milestone_complete_when_no_issues_are_open():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})
    notes = []

    stop = loop(github, session, notes)

    assert stop == "Ralph loop stopped: milestone complete."
    assert notes == [stop]


def test_stops_listing_what_is_left_when_open_issues_remain_but_none_is_ready():
    github = FakeGitHub(
        [
            Issue(9, IN_PROGRESS),
            Issue(10, TODO),
            Issue(11, TODO),
            Issue(12, IN_REVIEW),
        ],
        blocked_by={10: (9,), 11: (9, 10)},
    )
    github.open_prs = {9, 12}
    session = FakeSession(github, {})

    stop = loop(github, session)

    assert session.worked == []
    assert stop == (
        "Ralph loop stopped: nothing left to take.\n"
        "Open:\n"
        "- #9 In progress\n"
        "- #10 Todo, blocked by #9\n"
        "- #11 Todo, blocked by #9, #10\n"
        "- #12 In review"
    )


def test_stops_at_the_iteration_cap():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})

    stop = loop(github, session, max_iterations=1)

    assert session.worked == [7]
    assert stop.startswith("Ralph loop stopped: iteration cap (1) reached.\n")


def test_waits_for_a_pending_auto_merge_then_takes_the_issue_it_unblocks():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)], blocked_by={8: (7,)})
    session = FakeSession(
        github, {7: (Outcome(pr=40), PullRequest(number=40), True), 8: merged_run(41)}
    )
    clock = Clock()
    clock.on_sleep = lambda: github.merge(7, 40)

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 8]
    assert clock.sleeps == [60]
    assert stop == "Ralph loop stopped: milestone complete."


def pending_run(pr, behind=False):
    return Outcome(pr=pr), PullRequest(number=pr, behind=behind), True


def test_an_issue_whose_pr_waits_to_merge_stays_in_progress_though_the_board_moved_it():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    # The board's "Pull request linked to issue" workflow, if it is on, moves it when the PR opens.
    session.while_running[7] = lambda: github.set_status(7, IN_REVIEW)
    clock, while_waiting = Clock(), []

    def sleep():
        while_waiting.append(github.issues[7].status)
        github.merge(7, 40)

    clock.on_sleep = sleep

    loop(github, session, clock=clock)

    assert while_waiting == [IN_PROGRESS]


def test_the_issue_is_in_progress_before_its_merge_is_arranged(monkeypatch):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    session.while_running[7] = lambda: github.set_status(7, IN_REVIEW)
    clock, when_arranged = Clock(), []
    # Auto-merge on a green PR merges at once, and the board then moves the issue to Done.
    monkeypatch.setattr(
        github, "arrange_merge", lambda pr: when_arranged.append(github.issues[7].status)
    )
    clock.on_sleep = lambda: github.merge(7, 40)

    loop(github, session, clock=clock)

    assert when_arranged == [IN_PROGRESS]


def test_starts_without_the_board_moving_an_issue_when_its_pr_is_linked():
    github = FakeGitHub([Issue(7, TODO)])
    github.workflows["Pull request linked to issue"] = False
    session = FakeSession(github, {7: merged_run(40)})

    loop(github, session)

    assert session.worked == [7]


def test_after_a_session_whose_pr_merged_its_worktree_and_branch_are_removed():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})

    loop(github, session)

    assert session.removed == [7]


def test_a_pending_prs_worktree_is_removed_once_it_merges():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    clock = Clock()
    clock.on_sleep = lambda: github.merge(7, 40)

    loop(github, session, clock=clock)

    assert session.removed == [7]


def test_a_stuck_issues_worktree_is_kept_for_the_owner_even_if_its_pr_merged():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    stuck = (Outcome(pr=40, needs_human="pick a licence"), PullRequest(number=40), False)
    session = FakeSession(github, {7: stuck, 8: (Outcome(pr=None), None, False)})

    loop(github, session)

    assert session.removed == []
    assert github.review_requested == []  # its PR merged


def test_a_failed_removal_is_listed_in_the_stop_message_and_the_loop_goes_on():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})
    session.removal_fails = {7: "git worktree remove failed: fatal: contains modified files"}

    stop = loop(github, session)

    assert session.worked == [7, 8]
    assert stop.endswith(
        "Worktrees left in place:\n- #7: git worktree remove failed: fatal: contains modified files"
    )


def test_an_in_review_issue_nothing_holds_goes_back_to_todo_and_is_taken_in_the_same_run():
    github = FakeGitHub([Issue(7, IN_REVIEW)])
    session = FakeSession(github, {7: merged_run(40)})
    said = []

    loop(github, session, said=said)

    assert session.worked == [7]
    assert github.moves[:2] == [(7, TODO), (7, IN_PROGRESS)]
    assert "#7 → Todo (nothing holds it any more)" in said
    assert github.comments == [
        (7, "Moved back to Todo by the Ralph loop: nothing holds it any more.")
    ]


def test_an_in_progress_issue_nothing_holds_goes_back_to_todo_with_its_worktree_kept():
    github = FakeGitHub([Issue(7, IN_PROGRESS)])
    session = FakeSession(github, {7: merged_run(40)})
    removed_by_start = []
    session.while_running[7] = lambda: removed_by_start.extend(session.removed)
    said = []

    loop(github, session, said=said)

    assert session.worked == [7]
    assert removed_by_start == []
    assert github.moves[:2] == [(7, TODO), (7, IN_PROGRESS)]
    assert "#7 → Todo (nothing holds it any more)" in said
    assert github.comments == [
        (7, "Moved back to Todo by the Ralph loop: nothing holds it any more.")
    ]


def test_an_in_progress_issue_whose_pr_is_still_open_stays_in_progress():
    github = FakeGitHub([Issue(7, IN_PROGRESS)])
    github.open_prs = {7}
    session = FakeSession(github, {})

    loop(github, session)

    assert (session.worked, github.moves, github.comments) == ([], [], [])


def test_an_in_review_issue_whose_pr_is_still_open_stays_in_review():
    github = FakeGitHub([Issue(7, IN_REVIEW)])
    github.open_prs = {7}
    session = FakeSession(github, {})

    loop(github, session)

    assert (session.worked, github.moves, github.comments) == ([], [], [])


def test_an_in_review_issue_with_an_open_blocker_stays_in_review():
    github = FakeGitHub([Issue(7, IN_REVIEW), Issue(8, IN_PROGRESS)], blocked_by={7: (8,)})
    github.open_prs = {8}
    session = FakeSession(github, {})

    loop(github, session)

    assert (session.worked, github.moves, github.comments) == ([], [], [])


def test_a_released_issues_leftover_worktree_and_branch_are_removed_before_its_session():
    github = FakeGitHub([Issue(7, IN_REVIEW)])
    session = FakeSession(github, {7: merged_run(40)})
    removed_by_start = []
    session.while_running[7] = lambda: removed_by_start.extend(session.removed)

    loop(github, session)

    assert removed_by_start == [7]


def test_a_leftover_that_cannot_be_removed_is_reported_and_its_issue_stays_in_review():
    github = FakeGitHub([Issue(7, IN_REVIEW)])
    session = FakeSession(github, {})
    session.removal_fails = {7: "git worktree remove failed: fatal: contains modified files"}

    stop = loop(github, session)

    assert (session.worked, github.moves) == ([], [])
    assert stop.endswith(
        "Worktrees left in place:\n- #7: git worktree remove failed: fatal: contains modified files"
    )


def test_gives_up_waiting_for_auto_merge_after_an_hour():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)], blocked_by={8: (7,)})
    session = FakeSession(github, {7: (Outcome(pr=40), PullRequest(number=40), True)})
    clock = Clock()

    stop = loop(github, session, clock=clock)

    assert session.worked == [7]
    assert sum(clock.sleeps) == 3600
    assert stop.startswith(
        "Ralph loop stopped: auto-merge still pending after 60 minutes: PR #40.\n"
    )


def test_the_stop_message_lists_stuck_issues_and_prs_without_retro_notes():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO), Issue(9, TODO)])
    session = FakeSession(
        github,
        {
            7: (Outcome(pr=40), PullRequest(40, ci_failure_streak=3, checks=CHECKS_FAILED), True),
            8: (Outcome(pr=None, needs_human="a secret: the API key"), None, False),
            9: (Outcome(pr=42), PullRequest(number=42, has_retro_notes=False), False),
        },
    )
    notes = []

    stop = loop(github, session, notes)

    assert notes[-1] == stop
    assert stop == (
        "Ralph loop stopped: nothing left to take.\n"
        "Open:\n"
        "- #7 In review\n"
        "- #8 In review\n"
        "Moved to In review:\n"
        "- #7: PR #40: CI failed on 3 runs in a row\n"
        "- #8: needs a human: a secret: the API key\n"
        "Missing retro notes: PR #42\n"
        "Still without your answer: PR #40. Comment on it, and the loop's next start resumes "
        "its session."
    )


def test_stops_before_any_session_when_a_required_board_workflow_is_off():
    github = FakeGitHub([Issue(7, TODO)])
    github.workflows["Item closed"] = False
    del github.workflows["Pull request merged"]
    session = FakeSession(github, {7: merged_run(40)})
    notes = []

    stop = loop(github, session, notes)

    assert session.worked == []
    assert github.moves == []
    assert notes == [stop]
    assert stop == (
        "Ralph loop stopped: board workflows are off: Item closed, Pull request merged. "
        "Turn them on in the project's Workflows settings."
    )


def test_closed_issues_left_off_done_are_moved_to_done_and_named_in_the_stop_message():
    github = FakeGitHub([Issue(6, IN_PROGRESS, is_open=False), Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})

    stop = loop(github, session)

    assert github.moves[:2] == [(6, DONE), (7, IN_PROGRESS)]
    assert stop == (
        "Ralph loop stopped: milestone complete.\n"
        "Moved to Done (closed, but the board had not moved them): #6"
    )


def test_at_the_iteration_cap_the_loop_still_waits_for_its_open_prs():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41)})
    clock = Clock()
    clock.on_sleep = lambda: github.merge(7, 40)

    stop = loop(github, session, clock=clock, max_iterations=1)

    assert (session.worked, clock.sleeps) == ([7], [60])
    assert stop.startswith("Ralph loop stopped: iteration cap (1) reached.\n")


def test_an_issue_whose_pr_merges_just_after_the_board_is_read_is_not_worked_again():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    session.while_running[7] = lambda: github.set_status(7, IN_REVIEW)
    clock = Clock()
    read = github.milestone_issues

    def merges_after_the_read(milestone):
        issues = read(milestone)
        if session.worked:
            github.merge(7, 40)
        return issues

    github.milestone_issues = merges_after_the_read

    stop = loop(github, session, clock=clock)

    assert (session.worked, clock.sleeps, github.comments) == ([7], [], [])
    assert stop == "Ralph loop stopped: milestone complete."


def test_a_closed_issue_the_board_left_in_review_is_moved_to_done_not_released():
    github = FakeGitHub([Issue(6, IN_REVIEW, is_open=False)])
    session = FakeSession(github, {})

    loop(github, session)

    assert (github.moves, github.comments, session.removed) == ([(6, DONE)], [], [])
    assert github.live_checks == []  # the read already showed it closed


def test_an_in_review_issue_closed_since_the_read_goes_to_done_not_todo():
    github = FakeGitHub([Issue(6, IN_REVIEW)])
    github.closed_since_read = {6}
    session = FakeSession(github, {})

    stop = loop(github, session)

    assert (github.moves, github.comments, session.worked, session.removed) == (
        [(6, DONE)],
        [],
        [],
        [],
    )
    assert "Moved to Done (closed, but the board had not moved them): #6" in stop


def test_a_todo_issue_closed_since_the_read_gets_no_session_and_the_next_is_taken():
    github = FakeGitHub([Issue(6, TODO), Issue(7, TODO)])
    github.closed_since_read = {6}
    session = FakeSession(github, {7: merged_run(40)})

    loop(github, session)

    assert session.worked == [7]
    assert github.moves[0] == (6, DONE)


def cut_off(resets):
    return Outcome(pr=None, limit_resets=resets), None, False


@pytest.fixture
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_session_the_usage_limit_cut_off_waits_for_the_reset_and_runs_again(utc):
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: [cut_off(5000.0), merged_run(40)], 8: merged_run(41)})
    clock = Clock()
    clock.now = 1000.0

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 7, 8]  # 8 waits for the reset too
    assert clock.sleeps == [4000.0]
    assert (7, IN_REVIEW) not in github.moves
    assert github.comments == []
    assert stop == "Ralph loop stopped: milestone complete."


def test_an_issue_closed_while_the_loop_waits_for_the_reset_goes_to_done_with_no_session():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: [cut_off(5000.0), merged_run(40)], 8: merged_run(41)})
    clock = Clock()
    clock.on_sleep = lambda: github.closed_since_read.add(7)

    stop = loop(github, session, clock=clock)

    assert (session.worked, (7, DONE) in github.moves) == ([7, 8], True)
    assert "Moved to Done (closed, but the board had not moved them): #7" in stop


def test_a_reset_already_past_runs_the_session_again_at_once():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: [cut_off(500.0), merged_run(40)]})
    clock = Clock()
    clock.now = 1000.0

    loop(github, session, clock=clock)

    assert (session.worked, clock.sleeps) == ([7, 7], [0.0])


def test_the_hour_to_merge_starts_again_after_a_session():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)], blocked_by={8: (7,)})
    session = FakeSession(github, {7: pending_run(40), 8: pending_run(41)})
    clock = Clock()
    session.while_running[8] = lambda: setattr(clock, "now", clock.now + 3600)
    merges = iter([(7, 40), (8, 41)])
    clock.on_sleep = lambda: github.merge(*next(merges))

    stop = loop(github, session, clock=clock)

    assert (session.worked, clock.sleeps) == ([7, 8], [60, 60])
    assert stop == "Ralph loop stopped: milestone complete."


def test_pending_prs_left_behind_main_are_brought_up_to_date_while_the_loop_works():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO), Issue(9, TODO)])
    session = FakeSession(
        github, {7: pending_run(40), 8: pending_run(41, behind=True), 9: merged_run(42)}
    )
    clock = Clock()
    clock.on_sleep = lambda: [github.merge(7, 40), github.merge(8, 41)]

    loop(github, session, clock=clock)

    assert session.worked == [7, 8, 9]
    assert github.updates == [41]


def test_a_pending_pr_that_falls_behind_while_a_session_runs_is_updated_before_it_ends():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41)})
    session.while_running = {8: lambda: github.prs.update({40: PullRequest(40, behind=True)})}
    clock = Clock()
    clock.on_sleep = lambda: github.merge(7, 40)

    loop(github, session, clock=clock)

    assert (session.updates_at_end[7], session.updates_at_end[8]) == ([], [40])


def test_a_github_error_while_a_session_runs_is_listed_in_the_stop_message_and_it_goes_on():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO), Issue(9, TODO)])
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41), 9: merged_run(42)})

    session.while_running = {8: lambda: github.pr_fails.append("gh api graphql failed: HTTP 502")}
    clock = Clock()
    clock.on_sleep = lambda: github.merge(7, 40)

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 8, 9]
    assert stop == (
        "Ralph loop stopped: milestone complete.\n"
        "GitHub errors while a session ran:\n"
        "- gh api graphql failed: HTTP 502"
    )


def test_a_pr_that_cannot_be_brought_up_to_date_puts_its_issue_in_review_and_is_not_waited_for():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: pending_run(40, behind=True), 8: merged_run(41)})
    session.update_fails = {40: "merging main conflicts in b.txt"}
    clock = Clock()
    notes = []

    stop = loop(github, session, notes=notes, clock=clock)

    reason = "PR #40 can't be brought up to date with main: merging main conflicts in b.txt"
    assert (7, IN_REVIEW) in github.moves
    assert github.comments == [(7, f"Moved to In review by the Ralph loop: {reason}.")]
    url = "https://github.com/owner/repo/pull/40#issuecomment-9"
    assert f"Ralph loop: #7 needs you (moved to In review): {reason}.\n{url}" in notes
    assert f"- #7: {reason}" in stop.splitlines()
    assert sum(clock.sleeps) == MERGE_TIMEOUT  # for the owner's answer, not the merge
    assert github.review_requested == [40]


def test_a_pr_with_no_issue_of_its_own_that_cannot_be_updated_is_reported_and_not_waited_for():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[127] = PullRequest(number=127, behind=True)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})
    session.update_fails = {127: "merging main conflicts in b.txt"}
    clock = Clock()
    notes = []

    stop = loop(github, session, notes=notes, clock=clock)

    reason = "PR #127 can't be brought up to date with main: merging main conflicts in b.txt"
    assert f"Ralph loop: {reason}." in notes
    assert stop.splitlines()[-2:] == ["Not brought up to date:", f"- {reason}"]
    assert clock.sleeps == []
    assert github.review_requested == [127]


def test_a_stop_that_needs_the_owner_requests_their_review_on_each_open_pr_of_the_issue():
    github = FakeGitHub([Issue(7, TODO)])
    github.prs[41] = PullRequest(number=41)
    github.prs[42] = PullRequest(number=42, merged=True)
    stuck = Outcome(pr=40, also=(41, 42), needs_human="I disagree with a review finding")
    session = FakeSession(github, {7: (stuck, PullRequest(number=40), True)})

    loop(github, session)

    assert github.review_requested == [40, 41]


def test_a_stop_with_no_pr_requests_no_review():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(
        github, {7: (Outcome(pr=None, needs_human="pick a licence"), None, False)}
    )

    loop(github, session)

    assert github.review_requested == []


def test_a_review_request_that_fails_is_in_the_stop_message():
    github = FakeGitHub([Issue(7, TODO)])
    github.review_request_fails[40] = "gh pr edit: could not request reviewer"
    github.prs[41] = PullRequest(number=41)
    stuck = Outcome(pr=40, also=(41,), needs_human="I disagree with a review finding")
    session = FakeSession(github, {7: (stuck, PullRequest(number=40), True)})

    stop = loop(github, session)

    assert github.review_requested == [41]  # the rest are still requested
    assert (7, IN_REVIEW) in github.moves
    assert stop.splitlines()[-3:-1] == [
        "Your review couldn't be requested:",
        "- PR #40: gh pr edit: could not request reviewer",
    ]


def held_by_threads(pr, threads):
    return PullRequest(number=pr, blocked_with_checks_passing=True, unresolved_threads=threads)


def test_a_green_pr_held_by_threads_goes_back_to_its_session_then_to_the_owner_if_unchanged():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: (Outcome(pr=40), held_by_threads(40, 2), True)})
    session.runs[8] = merged_run(41)
    clock = Clock()

    stop = loop(github, session, clock=clock)

    reason = (
        "PR #40 has 2 unresolved review threads, "
        "and the session it was sent back to pushed nothing new"
    )
    assert session.worked == [7, 7, 8]
    assert (7, IN_REVIEW) in github.moves
    back = "PR #40 has 2 unresolved review threads; a resumed session fixes it"
    assert github.comments == [
        (7, f"Moved back to Todo by the Ralph loop: {back}."),
        (7, f"Moved to In review by the Ralph loop: {reason}."),
    ]
    assert f"- #7: {reason}" in stop.splitlines()
    assert sum(clock.sleeps) == MERGE_TIMEOUT  # for the owner's answer, not the merge
    assert github.review_requested == [40]


def test_a_green_pr_with_no_issue_of_its_own_held_by_an_unresolved_thread_is_in_the_stop_message():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[127] = held_by_threads(127, 1)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})
    clock = Clock()

    stop = loop(github, session, clock=clock)

    reason = "PR #127 is held by 1 unresolved review thread"
    assert stop.splitlines()[-2:] == ["Held by review threads:", f"- {reason}"]
    assert clock.sleeps == []
    assert github.review_requested == [127]


def test_other_prs_a_session_opened_are_brought_up_to_date_and_waited_for():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[127] = PullRequest(number=127, behind=True)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})
    clock = Clock()
    clock.on_sleep = lambda: github.prs.update({127: PullRequest(number=127, merged=True)})

    loop(github, session, clock=clock)

    assert github.updates == [127]
    assert clock.sleeps == [60]
    assert session.removed == [18]


def test_the_loop_arranges_the_merge_of_each_pr_it_waits_for():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[126] = PullRequest(number=126, merged=True)
    github.prs[127] = PullRequest(number=127)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(126, 127)), PullRequest(130), True)})
    clock = Clock()
    clock.on_sleep = lambda: [github.merge(18, 130), github.merge(18, 127)]

    loop(github, session, clock=clock)

    assert github.arranged == [127, 130]


def test_a_stuck_issues_prs_are_left_to_the_owner_to_merge():
    github = FakeGitHub([Issue(7, TODO)])
    github.prs[41] = PullRequest(number=41)
    stuck = (Outcome(pr=40, needs_human="pick a licence", also=(41,)), PullRequest(40), True)
    session = FakeSession(github, {7: stuck})

    loop(github, session)

    assert github.arranged == []


def test_a_sessions_other_pr_without_retro_notes_is_named_in_the_stop_message():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[127] = PullRequest(number=127, merged=True, has_retro_notes=False)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})

    stop = loop(github, session)

    assert "Missing retro notes: PR #127" in stop.splitlines()


def test_a_merged_pr_that_still_reads_as_held_is_simply_merged():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    clock = Clock()

    def merged_but_held():
        github.merge(7, 40)
        github.prs[40] = replace(held_by_threads(40, 1), merged=True)

    clock.on_sleep = merged_but_held

    stop = loop(github, session, clock=clock)

    assert (stop, github.comments) == ("Ralph loop stopped: milestone complete.", [])


@pytest.mark.parametrize(
    "pr",
    [
        PullRequest(number=40, unresolved_threads=1, checks=CHECKS_PENDING),
        PullRequest(number=40, blocked_with_checks_passing=True),
    ],
    ids=["a thread, but checks still running", "green, but held by something else"],
)
def test_a_pr_with_threads_but_not_green_or_green_but_no_threads_is_still_waited_for(pr):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: (Outcome(pr=40), pr, True)})
    clock = Clock()
    clock.on_sleep = lambda: github.merge(7, 40)

    loop(github, session, clock=clock)

    assert (clock.sleeps, github.comments) == ([60], [])


def test_a_pr_that_merged_while_it_still_reads_as_behind_is_not_updated():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    clock = Clock()

    def merged_but_behind():
        github.merge(7, 40)
        github.prs[40] = PullRequest(number=40, merged=True, behind=True)

    clock.on_sleep = merged_but_behind

    stop = loop(github, session, clock=clock)

    assert (github.updates, stop) == ([], "Ralph loop stopped: milestone complete.")


def test_other_prs_a_session_merged_are_given_to_the_improver():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[126] = PullRequest(number=126, merged=True)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(126,)), PullRequest(130), False)})

    loop(github, session, improves=True)

    assert session.improved == [((130, 126), 1)]


def test_after_five_merged_prs_an_improver_session_runs_before_the_next_issue():
    github = FakeGitHub([Issue(n, TODO) for n in range(1, 8)])
    session = FakeSession(github, {n: merged_run(40 + n) for n in range(1, 8)})

    loop(github, session, improves=True)

    assert session.worked == [1, 2, 3, 4, 5, 6, 7]
    assert session.improved[0] == ((41, 42, 43, 44, 45), 5)


def test_a_pending_pr_that_falls_behind_while_the_improver_runs_is_updated_before_it_ends():
    github = FakeGitHub([Issue(n, TODO) for n in range(1, 8)])
    session = FakeSession(
        github, {1: pending_run(41), **{n: merged_run(40 + n) for n in range(2, 8)}}
    )
    session.while_running = {
        "improve": lambda: github.prs.update({41: PullRequest(41, behind=True)})
    }
    clock = Clock()
    clock.on_sleep = lambda: github.merge(1, 41)

    loop(github, session, clock=clock, improves=True)

    assert session.updates_at_end["improve"][0] == [41]


def test_with_nothing_left_to_take_an_improver_reviews_the_rest_before_the_loop_stops():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)], blocked_by={8: (7,)})
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41)})
    clock = Clock()
    clock.on_sleep = lambda: github.merge(7, 40)

    stop = loop(github, session, clock=clock, improves=True)

    assert session.improved == [((40, 41), 2)]
    assert stop == "Ralph loop stopped: milestone complete."


def test_the_improvers_prs_and_proposals_are_reported_and_each_proposal_messages_the_owner():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})
    session.improvement = Improvement(prs=(50,), proposals=(51, 52))
    notes = []

    stop = loop(github, session, notes, improves=True)

    assert github.arranged == []  # PR #50 merged at once
    assert notes == [
        "Ralph loop: the improver proposes #51; it needs your decision: "
        "https://inbox.test/o/r/issues/51.",
        "Ralph loop: the improver proposes #52; it needs your decision: "
        "https://inbox.test/o/r/issues/52.",
        stop,
    ]
    assert github.proposed == [51, 52]
    assert stop == (
        "Ralph loop stopped: milestone complete.\n"
        "Improver PRs: PR #50\n"
        "Improver proposals: #51, #52"
    )


def test_an_improver_that_needs_the_owner_messages_them_and_the_loop_goes_on():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})
    session.improvement = Improvement(needs_human="git fetch origin failed: offline")
    notes = []

    stop = loop(github, session, notes, improves=True)

    assert notes[0] == "Ralph loop: the improver needs you: git fetch origin failed: offline."
    assert stop.endswith("\nImprover needs you: git fetch origin failed: offline")


def test_an_improver_worktree_left_in_place_is_listed_in_the_stop_message():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})
    session.improvement = Improvement(left_in_place="git worktree remove failed: modified files")

    stop = loop(github, session, improves=True)

    assert stop.endswith(
        "\nImprover worktree left in place: git worktree remove failed: modified files"
    )


def test_once_the_owner_approves_the_plan_the_drafts_move_to_todo_and_are_taken():
    github = FakeGitHub([Issue(7, "No status", draft=True), Issue(8, TODO, draft=True)])
    github.plan_is_approved = True
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})
    said = []

    loop(github, session, said=said)

    assert github.undrafted == [7, 8]
    assert github.moves[:2] == [(7, TODO), (8, TODO)]
    assert "#7 → Todo (plan approved)" in said
    assert session.worked == [7, 8]


def test_with_only_drafts_left_the_stop_message_asks_for_plan_approved_on_the_parent():
    github = FakeGitHub([Issue(7, TODO, draft=True), Issue(8, TODO, draft=True)])
    session = FakeSession(github, {})

    stop = loop(github, session)

    assert stop == (
        "Ralph loop stopped: drafts wait for the owner's plan-approved label on #2.\n"
        "Open:\n"
        "- #7 Todo, draft\n"
        "- #8 Todo, draft"
    )


def test_without_an_improve_prompt_no_improver_runs():
    github = FakeGitHub([Issue(n, TODO) for n in range(1, 7)])
    session = FakeSession(github, {n: merged_run(40 + n) for n in range(1, 7)})

    loop(github, session)

    assert (session.worked, session.improved) == ([1, 2, 3, 4, 5, 6], [])


def test_an_approved_draft_the_owner_holds_in_attended_is_undrafted_but_stays_attended():
    github = FakeGitHub([Issue(7, ATTENDED, draft=True), Issue(8, TODO, draft=True)])
    github.plan_is_approved = True
    session = FakeSession(github, {8: merged_run(41)})

    loop(github, session)

    assert github.undrafted == [7, 8]
    assert (7, TODO) not in github.moves
    assert session.worked == [8]


def test_the_improvers_open_pr_is_merged_like_any_other_and_not_reviewed_again():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})
    session.improvement = Improvement(prs=(50,))
    session.improver_merges = False
    clock = Clock()
    clock.on_sleep = lambda: github.prs.update({50: PullRequest(50, merged=True)})

    loop(github, session, clock=clock, improves=True)

    assert (github.arranged, clock.sleeps, session.improved) == ([50], [60], [((40,), 1)])


def test_the_improvers_pr_gets_its_own_hour_to_merge():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    session.improvement = Improvement(prs=(50,))
    session.improver_merges = False
    clock = Clock()
    session.while_running["improve"] = lambda: setattr(clock, "now", clock.now + 3600)
    merges = iter(
        [lambda: github.merge(7, 40), lambda: github.prs.update({50: PullRequest(50, merged=True)})]
    )
    clock.on_sleep = lambda: next(merges)()

    stop = loop(github, session, clock=clock, improves=True)

    assert clock.sleeps == [60, 60]
    assert stop == "Ralph loop stopped: milestone complete.\nImprover PRs: PR #50"


def test_at_the_iteration_cap_with_issues_left_the_improver_still_reviews_the_last_prs():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40)})

    stop = loop(github, session, max_iterations=1, improves=True)

    assert session.improved == [((40,), 1)]
    assert stop.startswith("Ralph loop stopped: iteration cap (1) reached.\n")


def test_the_last_improver_pass_waits_for_the_pending_prs_to_merge():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: pending_run(41)})
    clock = Clock()
    clock.on_sleep = lambda: github.merge(8, 41)

    loop(github, session, clock=clock, improves=True)

    assert session.improved == [((40, 41), 2)]


def test_a_pr_that_never_merges_stops_the_loop_without_an_improver_pass():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: pending_run(41)})
    clock = Clock()

    stop = loop(github, session, clock=clock, improves=True)

    assert (sum(clock.sleeps), session.improved) == (3600, [])
    assert stop.startswith("Ralph loop stopped: auto-merge still pending after 60 minutes: PR #41.")


def test_a_closed_draft_is_not_undrafted_or_moved_when_the_plan_is_approved():
    github = FakeGitHub([Issue(7, DONE, is_open=False, draft=True), Issue(8, TODO, draft=True)])
    github.plan_is_approved = True
    session = FakeSession(github, {8: merged_run(41)})

    loop(github, session)

    assert (github.undrafted, (7, TODO) in github.moves) == ([8], False)


def test_without_drafts_the_loop_does_not_ask_whether_the_plan_is_approved():
    github = FakeGitHub([Issue(7, TODO)])

    loop(github, FakeSession(github, {7: merged_run(40)}))

    assert github.plan_asked == 0


def test_a_milestone_finished_on_the_last_allowed_iteration_is_complete_not_capped():
    github = FakeGitHub([Issue(7, TODO)])

    stop = loop(github, FakeSession(github, {7: merged_run(40)}), max_iterations=1)

    assert stop == "Ralph loop stopped: milestone complete."


def test_a_timeout_with_only_drafts_left_keeps_its_own_headline():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO, draft=True)])
    session = FakeSession(github, {7: merged_run(40)})
    session.improvement = Improvement(prs=(50,))
    session.improver_merges = False

    stop = loop(github, session, improves=True)

    assert stop.startswith("Ralph loop stopped: auto-merge still pending after 60 minutes: PR #50.")


def test_an_issue_device_whose_issue_is_closed_is_pruned_after_a_pass():
    github = FakeGitHub([Issue(7, TODO)])
    devices = FakeDevices([7])

    loop(github, FakeSession(github, {7: merged_run(40)}), devices=devices)

    assert devices.pruned == [7]


def test_an_issue_device_whose_issue_is_still_open_is_left_alone():
    github = FakeGitHub([Issue(7, TODO), Issue(8, IN_PROGRESS)])
    github.open_prs = {8}
    devices = FakeDevices([7, 8])

    loop(github, FakeSession(github, {7: merged_run(40)}), devices=devices)

    assert devices.held == [8]


def test_a_prune_that_fails_is_listed_in_the_stop_message_and_the_loop_carries_on():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})
    devices = FakeDevices([7], fails={7: "keeping device-7: leased to 'issue-7 bench'"})

    stop = loop(github, session, devices=devices)

    assert session.worked == [7, 8]
    assert stop.endswith("Devices left running:\n- #7: keeping device-7: leased to 'issue-7 bench'")


def test_a_red_main_audit_stops_the_loop_before_any_session_naming_the_run():
    github = FakeGitHub([Issue(7, TODO)])
    github.audit_failed = "https://github.com/owner/repo/actions/runs/9"
    session = FakeSession(github, {7: merged_run(40)})

    stop = loop(github, session)

    assert session.worked == []
    assert stop == (
        "Ralph loop stopped: NEEDS_HUMAN: main's latest audit failed: "
        "https://github.com/owner/repo/actions/runs/9. The loop starts again once main's newest "
        "audit run is green (the next merged PR's, or a re-run of this one)."
    )


def test_an_open_policy_violation_issue_stops_the_loop_before_any_session_naming_it():
    github = FakeGitHub([Issue(7, TODO)])
    github.violations = [12]
    session = FakeSession(github, {7: merged_run(40)})

    stop = loop(github, session)

    assert session.worked == []
    assert stop == (
        "Ralph loop stopped: NEEDS_HUMAN: policy-violation issue #12 is open. "
        "Close it once it's dealt with."
    )


def test_a_red_audit_and_its_policy_violation_issue_are_named_together():
    github = FakeGitHub([Issue(7, TODO)])
    github.audit_failed = "https://github.com/owner/repo/actions/runs/9"
    github.violations = [12]

    stop = loop(github, FakeSession(github, {}))

    assert stop.endswith(
        "re-run of this one); policy-violation issue #12 is open. Close it once it's dealt with."
    )


def test_a_device_pruned_on_a_later_pass_is_not_listed_as_left_running():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})
    devices = FakeDevices([7])
    devices.fails_once = {7: "keeping device-7: leased to 'issue-7 bench'"}

    stop = loop(github, session, devices=devices)

    assert (devices.pruned, "Devices left running" in stop) == ([7], False)


def approval_stop(pr):
    reason = f"PR #{pr} needs your approval: it has to change 600 lines at once"
    # It stopped because size failed: until the approval's re-run, its checks are red.
    return Outcome(pr=pr, needs_human=reason), PullRequest(number=pr, checks=CHECKS_FAILED), True


def approved_then(github, pr, *states):
    """The owner approves `pr`, then each sleep shows the next state of its checks; once it
    is arranged, it merges."""
    states = list(states)

    def on_sleep():
        github.reviewed.add(pr)
        if states:
            github.prs[pr] = replace(github.prs[pr], **states.pop(0))
        elif pr in github.arranged:
            github.merge(7, pr)

    return on_sleep


def test_an_approved_pr_whose_checks_pass_is_merged_without_a_resumed_session():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, {"checks": CHECKS_PASSED})

    stop = loop(github, session, clock=clock)

    assert session.worked == [7]
    assert github.arranged == [12]
    assert (7, TODO) not in github.moves
    assert github.moves[-1] == (7, IN_PROGRESS)
    merging = "PR #12 was approved and its checks pass: the Ralph loop is merging it."
    assert (7, merging) in github.comments
    assert stop.startswith("Ralph loop stopped: milestone complete.")
    assert "Moved to In review" not in stop


def test_an_approved_green_pr_behind_main_is_brought_up_to_date_then_merged():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, {"checks": CHECKS_PASSED, "behind": True})

    loop(github, session, clock=clock)

    assert github.updates == [12]
    assert github.arranged == [12]
    assert session.worked == [7]


def test_an_approved_green_pr_behind_main_is_merged_without_an_update_when_main_doesnt_require_it():
    github = FakeGitHub([Issue(7, TODO)])
    github.up_to_date_required = False
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, {"checks": CHECKS_PASSED, "behind": True})

    loop(github, session, clock=clock)

    assert github.updates == []
    assert github.arranged == [12]
    assert session.worked == [7]


@pytest.mark.parametrize(
    "states",
    [
        [{"checks": CHECKS_PENDING}, {"checks": CHECKS_PENDING}, {"checks": CHECKS_PASSED}],
        [{}, {}, {"checks": CHECKS_PASSED}],  # still red from before, until the re-run starts
    ],
    ids=["re-runs running", "re-runs not started yet"],
)
def test_the_loop_waits_for_the_approvals_re_runs_before_deciding(states):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, *states)

    loop(github, session, clock=clock)

    assert session.worked == [7]
    assert github.arranged == [12]


# The approving review's own passing run of `size` hides the earlier failed run, which GitHub
# still counts: the checks read as passed, but the PR is blocked.
BLOCKED_BY_AN_OLD_RUN = {"checks": CHECKS_PASSED, "blocked_with_checks_passing": True}


def test_an_approved_pr_blocked_by_an_earlier_failed_run_waits_for_its_re_run():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    re_run = {"checks": CHECKS_PASSED, "blocked_with_checks_passing": False}
    states = approved_then(github, 12, BLOCKED_BY_AN_OLD_RUN, BLOCKED_BY_AN_OLD_RUN, re_run)
    arranged_while_blocked = []

    def on_sleep():
        if github.prs[12].blocked_with_checks_passing:
            arranged_while_blocked.extend(github.arranged)
        states()

    clock.on_sleep = on_sleep

    loop(github, session, clock=clock)

    assert arranged_while_blocked == []
    assert session.worked == [7]
    assert github.arranged == [12]


def test_an_approved_pr_still_blocked_by_an_earlier_failed_run_goes_back_to_todo():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, BLOCKED_BY_AN_OLD_RUN)

    loop(github, session, clock=clock)

    assert session.worked[:2] == [7, 7]
    assert (7, TODO) in github.moves


def test_an_approval_whose_re_runs_outlast_the_hour_is_reported_as_approved():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()

    def owner_approves_late():
        if clock.now >= MERGE_TIMEOUT - 2 * POLL_SECONDS:
            github.reviewed.add(12)

    clock.on_sleep = owner_approves_late

    stop = loop(github, session, clock=clock)

    assert "Still without your approval" not in stop
    assert (
        "Approved, but its checks hadn't settled when the wait ran out: PR #12. Move the issue "
        "back to Todo, and its session fixes or re-runs them." in stop.splitlines()
    )


@pytest.mark.parametrize(
    ("state", "update_fails"),
    [
        ({}, None),  # still red after the re-runs had their time
        ({"checks": CHECKS_PASSED, "unresolved_threads": 1}, None),
        ({"checks": CHECKS_PASSED, "behind": True}, "merging main conflicts in b.txt"),
    ],
    ids=["red", "an open thread", "a conflict"],
)
def test_an_approved_pr_that_is_not_ready_goes_back_to_todo_for_a_resumed_session(
    state, update_fails
):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    if update_fails:
        session.update_fails = {12: update_fails}
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, state)

    loop(github, session, clock=clock)

    assert session.worked[:2] == [7, 7]
    assert (7, TODO) in github.moves
    assert (7, "Moved back to Todo by the Ralph loop: PR #12 was approved.") in github.comments


def test_an_approval_the_owner_does_not_give_within_the_hour_is_left_with_them():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()

    stop = loop(github, session, clock=clock)

    assert github.moves == [(7, IN_PROGRESS), (7, IN_REVIEW)]
    assert github.arranged == []
    assert 12 in github.review_asks
    assert sum(clock.sleeps) == 3600
    assert stop.startswith("Ralph loop stopped: nothing left to take.")
    assert stop.endswith(
        "Still without your approval: PR #12. Once you approve it, move the issue back to Todo."
    )


def test_once_the_owner_approves_the_pr_the_issue_goes_back_to_todo_for_a_resumed_session():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()

    def owner_approves():
        if 12 not in github.reviewed:
            github.reviewed.add(12)
            session.runs[7] = pending_run(12)  # the resumed session finishes; the PR waits
        elif 12 in github.arranged:
            github.merge(7, 12)

    clock.on_sleep = owner_approves

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert github.arranged == [12]
    assert github.moves == [
        (7, IN_PROGRESS),
        (7, IN_REVIEW),
        (7, TODO),
        (7, IN_PROGRESS),
        (7, IN_PROGRESS),  # while its PR waits to merge
    ]
    assert (7, "Moved back to Todo by the Ralph loop: PR #12 was approved.") in github.comments
    assert stop.startswith("Ralph loop stopped: milestone complete.")


@pytest.mark.parametrize(
    "reason",
    [
        "pick a licence",
        "PR #12 needs review-approved: x",
        "PR #12 needs plan-approved: x",
        "PR #13 needs your approval: x",
    ],
    ids=["another kind of stop", "a label", "the plan label", "another PR"],
)
def test_any_other_needs_human_stop_leaves_the_pr_with_the_owner(reason):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(
        github, {7: (Outcome(pr=12, needs_human=reason), PullRequest(number=12), True)}
    )
    clock = Clock()

    stop = loop(github, session, clock=clock)

    assert github.review_asks == []
    assert sum(clock.sleeps) == MERGE_TIMEOUT  # for the owner's answer
    assert stop.startswith("Ralph loop stopped: nothing left to take.")


def test_an_approval_wait_that_runs_out_still_lets_the_improver_review_what_merged():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: approval_stop(12)})

    stop = loop(github, session, improves=True)

    assert session.improved == [((40,), 2)]
    assert "Still without your approval: PR #12." in stop


def test_an_issue_worked_again_without_the_approval_stops_its_wait():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()

    def owner_answers_and_moves_it_to_todo():
        if github.issues[7].status == IN_REVIEW:
            github.set_status(7, TODO)
            session.runs[7] = merged_run(12)  # split down to size instead

    clock.on_sleep = owner_answers_and_moves_it_to_todo

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert clock.sleeps == [60]
    assert "Still without your approval" not in stop


def test_a_closed_issue_is_not_taken_back_when_its_pr_is_approved():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()

    def owner_approves_and_merges_it_themselves():
        github.reviewed.add(12)
        github.merge(7, 12)

    clock.on_sleep = owner_approves_and_merges_it_themselves

    stop = loop(github, session, clock=clock)

    assert (7, TODO) not in github.moves
    assert not [body for _, body in github.comments if body.startswith("Moved back to Todo")]
    assert stop.startswith("Ralph loop stopped: milestone complete.")


def test_a_second_stop_for_an_approval_already_taken_back_stays_with_the_owner():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    clock.on_sleep = lambda: github.reviewed.add(12)

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert github.moves == [
        (7, IN_PROGRESS),
        (7, IN_REVIEW),
        (7, TODO),
        (7, IN_PROGRESS),
        (7, IN_REVIEW),
    ]
    assert stop.startswith("Ralph loop stopped: nothing left to take.")


def test_a_second_stop_after_a_push_dismissed_the_approval_is_watched_again():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    taken_back = github.set_status

    def owner_approves():
        if github.issues[7].status == IN_REVIEW:
            github.reviewed.add(12)

    def resumed_session_pushes(issue, status):
        taken_back(issue, status)
        if status == TODO:
            github.reviewed.discard(12)  # its push dismisses the stale approval
            if github.moves.count((7, TODO)) == 2:
                session.runs[7] = merged_run(12)

    clock.on_sleep = owner_approves
    github.set_status = resumed_session_pushes

    stop = loop(github, session, clock=clock)

    assert github.moves.count((7, TODO)) == 2
    assert stop.startswith("Ralph loop stopped: milestone complete.")


def test_a_run_says_its_start_each_pr_opened_and_merged_and_its_stop_in_order():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: pending_run(41)})
    clock = Clock()
    clock.on_sleep = lambda: github.merge(8, 41)
    said = []

    stop = run(
        2,
        github,
        session,
        [].append,
        clock,
        clock.sleep,
        10,
        improves=False,
        devices=FakeDevices(),
        say=said.append,
    )

    assert said == [
        "Ralph loop on #2: 2 issues to go, next #7",
        "#7 → In progress",
        "#7 opened PR #40",
        "PR #40 merged (#7 done, 0 min)",
        "#8 → In progress",
        "#8 opened PR #41",
        "PR #41 merged (#8 done, 1 min)",  # the loop's one 60 s poll merged it
        stop,
    ]


def test_a_cap_of_0_starts_sessions_until_the_milestone_is_complete():
    issues = list(range(7, 12))
    github = FakeGitHub([Issue(n, TODO) for n in issues])
    session = FakeSession(github, {n: merged_run(n + 33) for n in issues})

    stop = loop(github, session, max_iterations=0)

    assert session.worked == issues
    assert stop.startswith("Ralph loop stopped: milestone complete.")


def improver_needing_approval(github, **state):
    session = FakeSession(github, {7: merged_run(40)})
    session.improvement = Improvement(prs=(50,))
    session.improver_merges = False
    session.improver_pr = {
        "checks": CHECKS_FAILED,
        "failed_checks": ("policy / codeowners",),
        **state,
    }
    return session


def test_an_improver_pr_only_the_owners_approval_passes_is_handed_over_not_waited_on():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github)
    notes = []

    stop = loop(github, session, notes, improves=True)

    assert (github.arranged, github.review_requested) == ([50], [50])
    reason = "the improver's PR fails policy / codeowners, which only your approval passes"
    assert github.explained == [(50, reason, True)]
    assert f"Ralph loop: improver PR #50 needs your approval: {reason}." in notes[0]
    assert stop.startswith("Ralph loop stopped: milestone complete.")
    assert (
        "Still without your approval: PR #50, the improver's. Once you approve it, it merges."
        in stop
    )
    assert "auto-merge still pending" not in stop


def test_an_approved_green_improver_pr_is_merged_by_the_loop():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github)
    clock = Clock()

    def on_sleep():
        if 50 in github.review_requested:
            github.reviewed.add(50)
            github.prs[50] = replace(github.prs[50], checks=CHECKS_PASSED, failed_checks=())
        if github.arranged.count(50) == 2:
            github.prs[50] = replace(github.prs[50], merged=True)

    clock.on_sleep = on_sleep

    stop = loop(github, session, clock=clock, improves=True)

    assert (github.arranged, github.review_requested) == ([50, 50], [50])
    assert stop.startswith("Ralph loop stopped: milestone complete.")
    assert "Still without your approval" not in stop
    assert "auto-merge still pending" not in stop


def test_an_improver_pr_its_approval_merged_is_no_longer_watched():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github)
    clock = Clock()

    def on_sleep():
        if 50 in github.review_requested:
            github.prs[50] = replace(github.prs[50], merged=True)

    clock.on_sleep = on_sleep

    stop = loop(github, session, clock=clock, improves=True)

    assert (github.arranged, clock.sleeps) == ([50], [POLL_SECONDS])
    assert "Still without your approval" not in stop


def test_an_approved_improver_pr_still_red_is_waited_on_not_handed_over_again():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github)
    clock = Clock()

    def on_sleep():
        if 50 in github.review_requested:
            github.reviewed.add(50)

    clock.on_sleep = on_sleep

    stop = loop(github, session, clock=clock, improves=True)

    assert (github.arranged, github.review_requested) == ([50, 50], [50])
    assert stop.startswith("Ralph loop stopped: auto-merge still pending after 60 minutes: PR #50")


def test_an_approved_improver_pr_whose_checks_never_settle_is_told_apart_from_a_sessions():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github)
    clock = Clock()

    def on_sleep():
        if 50 in github.review_requested:
            github.reviewed.add(50)
            github.prs[50] = replace(github.prs[50], checks=CHECKS_PENDING)

    clock.on_sleep = on_sleep

    stop = loop(github, session, clock=clock, improves=True)

    assert (
        "Approved, but its checks hadn't settled when the wait ran out: PR #50, the improver's. "
        "Once they pass, it merges."
    ) in stop
    assert "move the issue back to Todo" not in stop


def test_an_improver_pr_handed_over_is_not_brought_up_to_date_with_main():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github, behind=True)
    session.update_fails = {50: "merge conflict"}

    stop = loop(github, session, improves=True)

    assert github.review_requested == [50]
    assert "Not brought up to date" not in stop


def test_an_improver_pr_that_merged_with_a_failed_size_run_is_not_handed_over():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github, failed_checks=("policy / size",))
    real = github.pull_request
    reads = []

    def pull_request(number):
        reads.append(number)
        pr = real(number)
        return replace(pr, merged=True) if reads.count(50) > 1 and number == 50 else pr

    github.pull_request = pull_request

    stop = loop(github, session, improves=True)

    assert github.review_requested == []
    assert stop.startswith("Ralph loop stopped: milestone complete.")


def test_an_improver_pr_with_checks_still_running_is_waited_on_as_before():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github, checks=CHECKS_PENDING, failed_checks=())

    stop = loop(github, session, improves=True)

    assert github.review_requested == []
    assert stop.startswith("Ralph loop stopped: auto-merge still pending after 60 minutes: PR #50")


def test_an_improver_pr_failing_another_check_is_still_waited_on():
    github = FakeGitHub([Issue(7, TODO)])
    session = improver_needing_approval(github, failed_checks=("policy / codeowners", "ci / test"))

    stop = loop(github, session, improves=True)

    assert github.review_requested == []
    assert stop.startswith("Ralph loop stopped: auto-merge still pending after 60 minutes: PR #50")


def test_each_board_move_the_loop_makes_says_one_line_with_why():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: (Outcome(pr=None), None, False)})
    said = []

    loop(github, session, said=said)

    assert said[1:3] == ["#7 → In progress", "#7 → In review (no PR opened)"]


def test_an_issue_closed_without_the_board_moving_it_says_its_move_to_done():
    github = FakeGitHub([Issue(7, IN_PROGRESS, is_open=False)])
    said = []

    loop(github, FakeSession(github, {}), said=said)

    assert "#7 → Done" in said


def test_an_approved_pr_still_red_says_which_checks_failed_as_its_issue_goes_back_to_todo():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: [approval_stop(12), merged_run(12)]})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, {"failed_checks": ("policy / size",)})
    said = []

    loop(github, session, clock=clock, said=said)

    assert "#7 → Todo (PR #12 was approved, but policy / size failed)" in said


def test_an_owner_comment_says_its_issue_goes_back_to_todo():
    github = FakeGitHub([Issue(7, TODO)])
    asks = (Outcome(pr=40, needs_human="a question"), PullRequest(40), True)
    session = FakeSession(github, {7: [asks, merged_run(40)]})
    clock = Clock()
    clock.on_sleep = lambda: github.owner_comments.setdefault(40, 1)
    said = []

    loop(github, session, clock=clock, said=said)

    assert "#7 → Todo (you commented on PR #40)" in said


def test_a_pr_brought_up_to_date_with_main_says_so():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[127] = PullRequest(number=127, behind=True)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})
    said = []

    loop(github, session, said=said)

    assert "PR #127 brought up to date with main" in said


@pytest.mark.parametrize(
    ("held", "line"),
    [
        (
            {"behind": True},
            "PR #127 can't be brought up to date with main: merging main conflicts in b.txt",
        ),
        ({"blocked_with_checks_passing": True, "unresolved_threads": 1}, None),
    ],
    ids=["not brought up to date", "held by a thread"],
)
def test_a_pr_with_no_issue_of_its_own_that_stops_being_waited_on_says_why(held, line):
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[127] = PullRequest(number=127, **held)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})
    session.update_fails = {127: "merging main conflicts in b.txt"}
    said = []

    loop(github, session, said=said)

    assert (line or "PR #127 is held by 1 unresolved review thread") in said


def test_the_improvers_proposals_and_needs_are_said():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})
    session.improvement = Improvement(proposals=(51,), needs_human="offline")
    said = []

    loop(github, session, improves=True, said=said)

    assert (
        "the improver proposes #51; it needs your decision: https://inbox.test/o/r/issues/51"
    ) in said
    assert "the improver needs you: offline" in said


def test_the_usage_limit_wait_is_said_with_its_reset_time(utc):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: [cut_off(5000.0), merged_run(40)]})
    clock = Clock()
    clock.now = 1000.0
    said = []

    loop(github, session, clock=clock, said=said)

    assert "#7 was cut off by the usage limit; it carries on at 01:23" in said


@pytest.mark.parametrize(
    ("state", "line"),
    [
        (
            {"checks": CHECKS_PASSED, "behind": True},
            "#7 → Todo (PR #12 was approved, but it can't be brought up to date with main: "
            "merging main conflicts in b.txt)",
        ),
        (
            {"checks": CHECKS_PASSED, "unresolved_threads": 1},
            "#7 → Todo (PR #12 was approved, but a review thread is open)",
        ),
    ],
    ids=["a conflict", "an open thread"],
)
def test_an_approved_pr_the_loop_cannot_merge_says_why_as_its_issue_goes_back_to_todo(state, line):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: [approval_stop(12), merged_run(12)]})
    session.update_fails = {12: "merging main conflicts in b.txt"}
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, state)
    said = []

    loop(github, session, clock=clock, said=said)

    assert line in said


def test_an_approved_green_pr_brought_up_to_date_before_its_merge_says_so():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, {"checks": CHECKS_PASSED, "behind": True})
    said = []

    loop(github, session, clock=clock, said=said)

    assert "PR #12 brought up to date with main" in said


def test_an_improver_pr_handed_over_says_which_checks_failed():
    github = FakeGitHub([Issue(7, TODO)])
    said = []

    loop(github, improver_needing_approval(github), improves=True, said=said)

    assert (
        "improver PR #50 needs your approval: the improver's PR fails policy / codeowners, "
        "which only your approval passes" in said
    )


def test_an_approved_green_pr_says_its_issue_moves_back_to_in_progress_for_the_merge():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, {"checks": CHECKS_PASSED})
    said = []

    loop(github, session, clock=clock, said=said)

    in_review = next(i for i, line in enumerate(said) if line.startswith("#7 → In review"))
    assert said[in_review + 1] == "#7 → In progress (PR #12 was approved and its checks pass)"


NOT_ACQUIRED = "The job was not acquired by Runner of type hosted even after multiple attempts"
NEVER_STARTED = {
    "checks": CHECKS_FAILED,
    "failed_checks": (),
    "never_started": (Unstarted(900, ("ci-ios",), NOT_ACQUIRED),),
}


def test_an_approved_pr_whose_job_never_started_is_re_run_and_waited_on():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    re_run_passes = {"checks": CHECKS_PASSED, "never_started": ()}
    clock.on_sleep = approved_then(github, 12, NEVER_STARTED, re_run_passes)
    said = []

    stop = loop(github, session, clock=clock, said=said)

    assert github.reran == [900]
    assert (7, TODO) not in github.moves
    assert github.arranged == [12]
    assert (
        "PR #12: ci-ios in run 900 was cancelled before any step ran; re-running it (1/5)" in said
    )
    assert stop.startswith("Ralph loop stopped: milestone complete.")


def test_a_job_that_never_starts_is_re_run_up_to_five_times_and_counted():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: approval_stop(12)})
    clock = Clock()
    passes = {"checks": CHECKS_PASSED, "never_started": ()}
    clock.on_sleep = approved_then(github, 12, *[NEVER_STARTED] * 5, passes)
    said = []

    loop(github, session, clock=clock, said=said)

    assert github.reran == [900] * 5
    assert (
        "PR #12: ci-ios in run 900 was cancelled before any step ran; re-running it (5/5)" in said
    )
    assert (7, TODO) not in github.moves
    assert github.arranged == [12]


def test_a_job_that_never_starts_after_five_re_runs_goes_back_as_a_failure():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: [approval_stop(12), merged_run(12)]})
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, *[NEVER_STARTED] * 20)
    said = []

    loop(github, session, clock=clock, said=said)

    assert github.reran == [900] * 5
    assert (7, TODO) in github.moves
    gave_up = (
        "PR #12: ci-ios in run 900 was cancelled before any step ran after 5 re-runs; "
        f"it counts as failed: {NOT_ACQUIRED}"
    )
    assert said.count(gave_up) == 1


def test_a_pending_pr_whose_job_never_started_is_re_run_up_to_the_cap():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[127] = PullRequest(number=127, **NEVER_STARTED)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})

    loop(github, session)

    assert github.reran == [900] * 5


def test_a_re_run_github_refuses_while_the_run_goes_on_is_tried_again_next_pass():
    github = FakeGitHub([Issue(18, TODO)])
    github.prs[127] = PullRequest(number=127, **NEVER_STARTED)
    github.rerun_refusals = ["run 900 cannot be rerun; This workflow is already running"]
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})
    said = []

    loop(github, session, said=said)

    assert github.reran == [900] * 5  # the refused try isn't counted
    assert (
        "PR #127: run 900 can't be re-run yet: run 900 cannot be rerun; "
        "This workflow is already running" in said
    )


def test_an_approved_pr_whose_re_run_github_always_refuses_goes_back_to_todo():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: [approval_stop(12), merged_run(12)]})
    github.rerun_refusals = ["the run is past its re-run window"] * 100
    clock = Clock()
    clock.on_sleep = approved_then(github, 12, *[NEVER_STARTED] * 8)

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert "hadn't settled" not in stop


class LocalRuns:
    """`local-ci --merge` as the loop runs it: each call's PR, whether only the merge step was
    asked for, and when. `then` changes the PR after a run, as posting results or merging would."""

    def __init__(self, github, clock, then=None):
        self.github, self.clock, self.then = github, clock, then or (lambda pr, merge_only: {})
        self.calls, self.running = [], False

    def __call__(self, pr, merge_only):
        assert not self.running, "two local-ci runs at once"
        self.running = True
        self.calls.append((pr, merge_only, self.clock()))
        self.github.prs[pr] = replace(self.github.prs[pr], **self.then(pr, merge_only))
        self.running = False


def waiting_on(*prs):
    """A loop whose one session leaves `prs` pending, each a PullRequest."""
    github = FakeGitHub([Issue(18, TODO)])
    for pr in prs:
        github.prs[pr.number] = pr
    others = tuple(pr.number for pr in prs)
    session = FakeSession(github, {18: (Outcome(pr=130, also=others), PullRequest(130), False)})
    return github, session


def test_a_pending_pr_with_no_local_results_at_its_head_gets_one_full_run():
    github, session = waiting_on(PullRequest(127, head="a" * 40))
    clock = Clock()
    runs = LocalRuns(github, clock, then=lambda pr, merge_only: {"merged": True})

    loop(github, session, clock=clock, local_ci=runs)

    assert [(pr, merge_only) for pr, merge_only, _ in runs.calls] == [(127, False)]


def test_a_green_head_still_waiting_gets_only_the_merge_step_every_ten_minutes():
    github, session = waiting_on(PullRequest(127, head="a" * 40, local_passed=True))
    clock = Clock()
    runs = LocalRuns(github, clock)

    loop(github, session, clock=clock, local_ci=runs)

    assert {merge_only for _, merge_only, _ in runs.calls} == {True}
    times = [at for _, _, at in runs.calls]
    assert len(times) > 1
    assert all(later - earlier >= 600 for earlier, later in zip(times, times[1:], strict=False))


def test_a_head_whose_local_run_failed_isnt_run_again():
    github, session = waiting_on(PullRequest(127, head="a" * 40, local_passed=False))
    runs = LocalRuns(github, Clock())

    loop(github, session, local_ci=runs)

    assert runs.calls == []


def test_a_new_head_after_a_local_run_gets_a_full_run_again():
    github, session = waiting_on(PullRequest(127, head="a" * 40, local_passed=False))
    clock = Clock()
    runs = LocalRuns(github, clock, then=lambda pr, merge_only: {"merged": True})

    def a_fix_is_pushed():
        if github.prs[127].head == "a" * 40:
            github.prs[127] = replace(github.prs[127], head="b" * 40, local_passed=None)

    clock.on_sleep = a_fix_is_pushed

    loop(github, session, clock=clock, local_ci=runs)

    assert [(pr, merge_only) for pr, merge_only, _ in runs.calls] == [(127, False)]


def test_two_waiting_prs_are_run_one_after_the_other():
    github, session = waiting_on(PullRequest(127, head="a" * 40), PullRequest(128, head="b" * 40))
    clock = Clock()
    runs = LocalRuns(github, clock, then=lambda pr, merge_only: {"merged": True})

    loop(github, session, clock=clock, local_ci=runs)

    assert sorted(pr for pr, _, _ in runs.calls) == [127, 128]


def test_without_local_ci_nothing_runs_locally():
    github, session = waiting_on(PullRequest(127, head="a" * 40))

    loop(github, session)

    assert github.prs[127].local_passed is None


def test_a_full_run_that_goes_green_without_merging_waits_ten_minutes_for_the_merge_step():
    github, session = waiting_on(PullRequest(127, head="a" * 40))
    clock = Clock()
    runs = LocalRuns(github, clock, then=lambda pr, merge_only: {"local_passed": True})

    loop(github, session, clock=clock, local_ci=runs)

    [(_, full, ran_at), (_, merge_only, next_at), *_] = runs.calls
    assert (full, merge_only) == (False, True)
    assert next_at - ran_at >= 600


def test_a_pr_its_local_run_merged_isnt_brought_up_to_date_after():
    github, session = waiting_on(PullRequest(127, head="a" * 40, behind=True))
    runs = LocalRuns(github, Clock(), then=lambda pr, merge_only: {"merged": True})

    loop(github, session, local_ci=runs)

    assert github.updates == []


def test_a_full_run_that_posts_no_results_isnt_run_again_at_that_head():
    github, session = waiting_on(PullRequest(127, head="a" * 40))
    runs = LocalRuns(github, Clock())

    loop(github, session, local_ci=runs)

    assert [(pr, merge_only) for pr, merge_only, _ in runs.calls] == [(127, False)]


def test_an_open_milestone_issue_with_no_status_is_moved_to_todo_and_taken():
    github = FakeGitHub([Issue(7, "No status")])
    session = FakeSession(github, {7: merged_run(40)})
    said = []

    loop(github, session, said=said)

    assert github.moves[:2] == [(7, TODO), (7, IN_PROGRESS)]
    assert "#7 → Todo (a milestone sub-issue with no board status)" in said


def test_a_drafted_issue_with_no_status_is_left_alone():
    github = FakeGitHub([Issue(7, "No status", draft=True)])

    loop(github, FakeSession(github, {}))

    assert github.moves == []


def test_a_closed_issue_with_no_status_goes_to_done():
    github = FakeGitHub([Issue(7, "No status", is_open=False)])

    loop(github, FakeSession(github, {}))

    assert github.moves == [(7, DONE)]


def test_a_waited_on_pr_whose_head_failed_locally_sends_its_issue_back_to_todo():
    github = FakeGitHub([Issue(18, TODO)])
    failed = PullRequest(130, head="a" * 40, local_passed=False)
    fixed = Outcome(pr=130), PullRequest(130, head="b" * 40), True
    session = FakeSession(github, {18: [(Outcome(pr=130), failed, True), fixed]})
    runs = LocalRuns(github, Clock(), then=lambda pr, merge_only: {"merged": True})
    said = []

    loop(github, session, local_ci=runs, said=said)

    assert session.worked == [18, 18]
    assert (18, TODO) in github.moves
    assert "#18 → Todo (PR #130's local run failed at aaaaaaa; a session fixes it)" in said


def test_without_local_ci_a_failed_head_isnt_sent_back():
    github = FakeGitHub([Issue(18, TODO)])
    failed = PullRequest(130, head="a" * 40, local_passed=False)
    session = FakeSession(github, {18: (Outcome(pr=130), failed, True)})

    loop(github, session)

    assert session.worked == [18]


def test_a_head_sent_back_once_that_its_resumed_session_left_failing_goes_to_in_review():
    github = FakeGitHub([Issue(18, TODO)])
    failed = PullRequest(130, head="a" * 40, local_passed=False)
    session = FakeSession(github, {18: [(Outcome(pr=130), failed, True)] * 3})

    loop(github, session, local_ci=LocalRuns(github, Clock()))

    assert session.worked == [18, 18]
    assert github.moves[-1] == (18, IN_REVIEW)
    assert github.comments[0][1] == (
        "Moved to In review by the Ralph loop: PR #130's local run still fails at aaaaaaa, and "
        "the session it was sent back to pushed no fix."
    )


def test_a_sent_back_pr_whose_local_runs_failed_three_times_stops_as_stuck():
    github = FakeGitHub([Issue(18, TODO)])
    first = PullRequest(130, head="a" * 40, local_passed=False)
    third = PullRequest(130, head="b" * 40, local_passed=False, ci_failure_streak=3)
    session = FakeSession(
        github, {18: [(Outcome(pr=130), first, True), (Outcome(pr=130), third, True)]}
    )

    loop(github, session, local_ci=LocalRuns(github, Clock()))

    assert session.worked == [18, 18]
    assert github.moves[-1] == (18, IN_REVIEW)
    assert "CI failed on 3 runs in a row" in github.comments[0][1]
    assert github.green_marks == set()  # GitHub's checks don't run here


AUDIT_RUN = "https://github.com/owner/repo/actions/runs/9"
OLDER, NEWER = "0ld" * 13 + "0", "5ca1ab1e" * 5


def refused_audits(github):
    """main's two newest merges, each with its audit run refused by Actions."""
    github.audit_failed = AUDIT_RUN
    github.unaudited = [OLDER, NEWER]


def test_merges_whose_audits_actions_refused_are_audited_locally_and_the_loop_starts():
    github = FakeGitHub([Issue(7, TODO)])
    refused_audits(github)
    audited = []

    def audit(sha):
        audited.append(sha)
        if sha == NEWER:
            github.audit_failed = None
        return True

    session = FakeSession(github, {7: merged_run(40)})

    loop(github, session, local_audit=audit)

    assert audited == [OLDER, NEWER]
    assert session.worked == [7]


def test_a_merge_the_local_audit_refuses_stops_the_loop_before_any_newer_one_is_audited():
    # Auditing the newer one would hide the older one: the gate reads main's newest audit.
    github = FakeGitHub([Issue(7, TODO)])
    refused_audits(github)
    audited = []
    session = FakeSession(github, {7: merged_run(40)})

    stop = loop(github, session, local_audit=lambda sha: audited.append(sha) or False)

    assert audited == [OLDER]
    assert session.worked == []
    assert stop == (
        f"Ralph loop stopped: NEEDS_HUMAN: `local-ci --audit` couldn't audit {OLDER[:7]}, a merge "
        "Actions couldn't audit either. Audit it by hand, then post the app's "
        "`## Audit run locally` comment on it; the next start audits the newer merges."
    )


def test_an_audit_that_ran_and_failed_isnt_audited_locally():
    github = FakeGitHub([Issue(7, TODO)])
    github.audit_failed = AUDIT_RUN
    audited = []

    stop = loop(github, FakeSession(github, {}), local_audit=audited.append)

    assert audited == []
    assert stop.startswith("Ralph loop stopped: NEEDS_HUMAN: main's latest audit failed")


def test_a_gate_still_red_after_every_local_audit_posted_still_stops_the_loop():
    # The comment may not be in the next read yet, or a re-run with a step may have failed since.
    github = FakeGitHub([Issue(7, TODO)])
    refused_audits(github)
    audited = []
    session = FakeSession(github, {7: merged_run(40)})

    stop = loop(github, session, local_audit=lambda sha: audited.append(sha) or True)

    assert audited == [OLDER, NEWER]
    assert session.worked == []
    assert stop.startswith(
        f"Ralph loop stopped: NEEDS_HUMAN: main's latest audit failed: {AUDIT_RUN}."
    )


def test_the_worktree_of_an_issue_closed_while_the_loop_was_stopped_goes_on_its_first_pass():
    github = FakeGitHub([Issue(7, TODO), Issue(9, DONE, is_open=False)])
    session = FakeSession(github, {7: merged_run(40)})
    session.trees = [9]

    loop(github, session)

    assert 9 in session.removed
    assert session.trees == []


def test_the_worktree_of_an_open_issue_stays():
    github = FakeGitHub([Issue(7, TODO), Issue(8, IN_PROGRESS)])
    github.open_prs = {8}
    session = FakeSession(github, {7: merged_run(40)})
    session.trees = [8]

    loop(github, session)

    assert 8 not in session.removed
    assert session.trees == [8]


def test_a_worktree_something_is_working_in_stays_and_is_listed():
    github = FakeGitHub([Issue(7, TODO), Issue(9, DONE, is_open=False)])
    session = FakeSession(github, {7: merged_run(40)})
    session.trees = [9]
    session.busy = {9: "DTServiceHub (pid 412) is working in it"}

    stop = loop(github, session)

    assert 9 not in session.removed
    assert stop.endswith("- #9: DTServiceHub (pid 412) is working in it")


def test_a_closed_issues_worktree_that_cant_be_removed_is_listed():
    github = FakeGitHub([Issue(7, TODO), Issue(9, DONE, is_open=False)])
    session = FakeSession(github, {7: merged_run(40)})
    session.trees = [9]
    session.removal_fails = {9: "git worktree remove: contains modified files"}

    stop = loop(github, session)

    assert stop.endswith("- #9: git worktree remove: contains modified files")


def test_a_worktree_left_for_a_process_is_said_once_and_removed_once_the_process_goes():
    github = FakeGitHub([Issue(7, TODO), Issue(9, DONE, is_open=False)])
    session = FakeSession(github, {7: pending_run(40)})
    session.trees = [9]
    session.busy = {9: "DTServiceHub (pid 412) is working in it"}
    clock = Clock()
    sleeps = []

    def sleep():
        sleeps.append(1)
        if len(sleeps) == 2:
            session.busy = {}
            github.merge(7, 40)

    clock.on_sleep = sleep
    said = []

    stop = loop(github, session, clock=clock, said=said)

    assert 9 in session.removed
    assert "#9" not in stop
    left = [line for line in said if "#9" in line]
    assert left == ["Left #9's worktree in place: DTServiceHub (pid 412) is working in it"]


def test_a_merged_prs_worktree_something_is_working_in_stays_and_is_listed():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})
    session.busy = {7: "DTServiceHub (pid 412) is working in it"}

    stop = loop(github, session)

    assert 7 not in session.removed
    assert stop.endswith("- #7: DTServiceHub (pid 412) is working in it")


RUN_5 = "https://github.com/owner/repo/actions/runs/5"
UNBLAMED = [RedCheck("lint", RUN_5, None)]
RED = "`lint` (https://github.com/owner/repo/actions/runs/5), with no PR to blame"


def test_a_red_required_check_on_main_stops_the_loop_before_it_takes_an_issue():
    github = FakeGitHub([Issue(7, TODO)])
    github.red = UNBLAMED
    session = FakeSession(github, {7: merged_run(40)})

    stop = loop(github, session)

    assert session.worked == []
    assert stop.startswith(
        f"Ralph loop stopped: NEEDS_HUMAN: main is red: {RED}. The loop takes no issue until "
        "main's newest push run of each required check is green: revert or fix the PR that "
        "broke it.\n"
    )


def test_main_turning_red_during_a_session_lets_it_finish_and_takes_no_next_issue():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})
    session.while_running[7] = lambda: setattr(github, "red", UNBLAMED)

    stop = loop(github, session)

    assert session.worked == [7]
    assert github.prs[40].merged
    assert stop.startswith(f"Ralph loop stopped: NEEDS_HUMAN: main is red: {RED}.")


def test_a_red_main_starts_no_improver_session():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})
    session.while_running[7] = lambda: setattr(github, "red", UNBLAMED)

    stop = loop(github, session, improves=True)

    assert session.improved == []
    assert stop.startswith(f"Ralph loop stopped: NEEDS_HUMAN: main is red: {RED}.")


def test_a_red_main_still_heads_the_stop_when_the_hour_runs_out_with_a_pr_open():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: pending_run(40), 8: merged_run(41)})
    session.while_running[7] = lambda: setattr(github, "red", UNBLAMED)
    clock = Clock()

    stop = loop(github, session, clock=clock)

    assert session.worked == [7]
    assert sum(clock.sleeps) == 3600
    assert stop.startswith(
        f"Ralph loop stopped: NEEDS_HUMAN: main is red: {RED}. The loop takes no issue until "
        "main's newest push run of each required check is green: revert or fix the PR that "
        "broke it; auto-merge still pending after 60 minutes: PR #40.\n"
    )


def test_main_turning_red_in_the_last_session_starts_no_improver_and_heads_the_stop():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: merged_run(40)})
    session.while_running[7] = lambda: setattr(github, "red", UNBLAMED)

    stop = loop(github, session, improves=True)

    assert session.improved == []
    assert stop.startswith(f"Ralph loop stopped: NEEDS_HUMAN: main is red: {RED}.")


def test_a_red_main_at_the_iteration_cap_starts_no_improver_and_is_named():
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: merged_run(40), 8: merged_run(41)})
    session.while_running[7] = lambda: setattr(github, "red", UNBLAMED)

    stop = loop(github, session, max_iterations=1, improves=True)

    assert session.improved == []
    assert stop.startswith(
        f"Ralph loop stopped: iteration cap (1) reached; NEEDS_HUMAN: main is red: {RED}."
    )


def test_a_red_main_heads_the_stop_when_the_hour_runs_out_after_the_last_issue():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    session.while_running[7] = lambda: setattr(github, "red", UNBLAMED)
    clock = Clock()

    stop = loop(github, session, clock=clock)

    assert sum(clock.sleeps) == 3600
    assert stop.startswith(
        f"Ralph loop stopped: NEEDS_HUMAN: main is red: {RED}. The loop takes no issue until "
        "main's newest push run of each required check is green: revert or fix the PR that "
        "broke it; auto-merge still pending after 60 minutes: PR #40.\n"
    )


BLAMED = RedCheck("lint", RUN_5, 40, (12,))


def red_with_blame():
    """Issue 7 to do, and main red since PR #40 merged, closing issue 12 (Done)."""
    github = FakeGitHub([Issue(7, TODO), Issue(12, "Done", is_open=False)])
    github.red = [BLAMED]
    return github, FakeSession(github, {7: merged_run(41), 12: merged_run(42)})


def test_a_red_main_with_a_pr_to_blame_reopens_its_issues_before_the_fix_main_session():
    github, session = red_with_blame()
    said = []

    loop(github, session, said=said)

    check, reopened, moves, comments = session.fixed_main[0]
    assert "#12 → Todo (PR #40 turned main red)" in said
    assert check == BLAMED
    assert reopened == [12]
    assert (12, TODO) in moves
    [(issue, body)] = comments
    assert issue == 12
    assert body == (
        f"Back in Todo: main's `lint` failed ({RUN_5}) after PR #40 merged, and the loop is "
        "reverting PR #40."
    )


def test_once_the_revert_merges_and_main_is_green_the_loop_takes_issues_again():
    github, session = red_with_blame()

    loop(github, session)

    assert len(session.fixed_main) == 1
    assert session.worked == [7, 12]


def test_the_notifier_names_the_revert_and_the_issues_back_in_todo():
    github, session = red_with_blame()
    notes = []

    stop = loop(github, session, notes=notes)

    assert (
        "Ralph loop: main's `lint` is red since PR #40: PR #70 reverts or fixes it, "
        "and #12 is back in Todo."
    ) in notes
    assert stop == (
        "Ralph loop stopped: milestone complete.\n"
        "Reverted or fixed forward:\n- PR #40 by PR #70 (#12 back in Todo)"
    )


def test_a_revert_that_does_not_merge_within_the_hour_stops_with_main_red():
    github, session = red_with_blame()
    session.fix_merges = False
    session.fix_pr = {"checks": "failed", "failed_checks": ("lint",)}

    stop = loop(github, session)

    assert github.arranged == [70]
    assert session.worked == []
    assert stop.startswith("Ralph loop stopped: NEEDS_HUMAN: main is red: ")
    assert "auto-merge still pending after 60 minutes: PR #70" in stop


def test_a_blamed_pr_that_closed_no_issue_is_reverted_with_nothing_reopened():
    github = FakeGitHub([Issue(7, TODO)])
    github.red = [RedCheck("lint", RUN_5, 40)]
    session = FakeSession(github, {7: merged_run(41)})
    notes = []

    stop = loop(github, session, notes=notes)

    assert github.reopened == [] and github.comments == []
    assert len(session.fixed_main) == 1
    assert "Ralph loop: main's `lint` is red since PR #40: PR #70 reverts or fixes it." in notes
    assert stop == (
        "Ralph loop stopped: milestone complete.\nReverted or fixed forward:\n- PR #40 by PR #70"
    )
    assert session.worked == [7]


def test_a_fix_main_session_that_needs_the_owner_stops_the_loop_saying_why():
    github, session = red_with_blame()
    session.fix = Improvement(needs_human="the revert conflicts")
    notes = []

    stop = loop(github, session, notes=notes)

    assert "Ralph loop: the fix-main session for PR #40 needs you: the revert conflicts." in notes
    assert session.worked == []
    assert stop.startswith("Ralph loop stopped: NEEDS_HUMAN: main is red: ")
    assert "the fix-main session for PR #40 needs you: the revert conflicts" in stop


def test_main_still_red_an_hour_after_the_revert_merged_stops_without_a_second_revert():
    github, session = red_with_blame()
    session.red_after_fix = [BLAMED]
    clock = Clock()
    clock.now = 1_000_000.0

    stop = loop(github, session, clock=clock)

    assert len(session.fixed_main) == 1
    assert session.worked == []
    assert sum(clock.sleeps) >= 3600
    assert stop.splitlines()[0] == (
        f"Ralph loop stopped: NEEDS_HUMAN: main is red: {BLAMED}. The loop takes no issue until "
        "main's newest push run of each required check is green: revert or fix the PR that "
        "broke it; main is still red an hour after PR #70 merged."
    )


def test_a_fix_main_session_that_opened_no_pr_stops_the_loop_saying_so():
    github, session = red_with_blame()
    session.fix = Improvement()

    stop = loop(github, session)

    assert session.worked == []
    assert "the fix-main session for PR #40 needs you: it opened no PR" in stop


BUILD = RedCheck("build", "https://github.com/owner/repo/actions/runs/6", 41, (13,))


def test_each_blamed_pr_gets_its_session_when_an_earlier_one_needs_the_owner():
    done = [Issue(n, "Done", is_open=False) for n in (12, 13)]
    github = FakeGitHub([Issue(7, TODO), *done])
    github.red = [BLAMED, BUILD]
    session = FakeSession(github, {7: merged_run(42)})
    session.fix = Improvement(needs_human="the revert conflicts")

    stop = loop(github, session)

    assert [check for check, *_ in session.fixed_main] == [BLAMED, BUILD]
    assert f"main is red: {BLAMED}, {BUILD}. The loop takes no issue" in stop
    assert (
        "revert or fix the PR that broke it; the fix-main session for PR #40 needs you: the "
        "revert conflicts; the fix-main session for PR #41 needs you: the revert conflicts"
    ) in stop


def test_main_still_red_when_another_fix_pr_never_merges_names_both():
    github, session = red_with_blame()
    session.fix = Improvement(prs=(70, 71))
    session.fix_unmerged = (70,)
    session.red_after_fix = [BLAMED]

    stop = loop(github, session)

    assert "main is still red an hour after PR #71 merged" in stop
    assert "auto-merge still pending after 60 minutes: PR #70" in stop


def test_with_no_issue_left_the_loop_waits_for_main_s_checks_on_the_merged_revert():
    github = FakeGitHub([])
    github.red = [RedCheck("lint", RUN_5, 40)]
    session = FakeSession(github, {})
    session.red_after_fix = [RedCheck("lint", RUN_5, 40)]
    clock = Clock()
    clock.on_sleep = lambda: len(clock.sleeps) == 3 and setattr(github, "red", [])  # checks done

    stop = loop(github, session, clock=clock)

    assert len(session.fixed_main) == 1
    assert len(clock.sleeps) >= 3
    assert stop == (
        "Ralph loop stopped: milestone complete.\nReverted or fixed forward:\n- PR #40 by PR #70"
    )


def test_a_later_red_main_names_no_revert_main_went_green_after():
    github, session = red_with_blame()
    session.while_running[12] = lambda: setattr(github, "red", UNBLAMED)
    clock = Clock()

    stop = loop(github, session, clock=clock)

    assert session.worked == [7, 12]
    assert clock.sleeps == []
    assert stop.splitlines()[0] == (
        f"Ralph loop stopped: NEEDS_HUMAN: main is red: {RED}. The loop takes no issue until "
        "main's newest push run of each required check is green: revert or fix the PR that "
        "broke it."
    )


def test_a_revert_opened_late_in_another_prs_wait_gets_its_own_hour():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: pending_run(40)})
    session.fix_merges = False
    clock = Clock()

    def pr_40_merges_and_turns_main_red():
        if clock.now == 3000:
            github.prs[40] = replace(github.prs[40], merged=True)
            github.red = [RedCheck("lint", RUN_5, 40, (7,))]

    clock.on_sleep = pr_40_merges_and_turns_main_red

    stop = loop(github, session, clock=clock)

    assert len(session.fixed_main) == 1
    assert clock.now >= 3000 + 3600
    assert "auto-merge still pending after 60 minutes: PR #70" in stop


def test_the_notifier_names_every_fix_pr_and_every_issue_back_in_todo():
    done = [Issue(n, "Done", is_open=False) for n in (12, 13)]
    github = FakeGitHub([Issue(7, TODO), *done])
    github.red = [RedCheck("lint", RUN_5, 40, (12, 13))]
    session = FakeSession(github, {7: merged_run(41), 12: merged_run(42), 13: merged_run(43)})
    session.fix = Improvement(prs=(70, 71))
    notes = []

    loop(github, session, notes=notes)

    assert (
        "Ralph loop: main's `lint` is red since PR #40: PR #70, PR #71 reverts or fixes it, "
        "and #12, #13 are back in Todo."
    ) in notes


LINT_NOTE = (
    "Back in Todo: main's `lint` failed (https://github.com/owner/repo/actions/runs/5) after "
    "PR #40 merged, and the loop is reverting PR #40."
)


EARLIER_NOTE = (
    "Back in Todo: main's `build` failed (https://github.com/owner/repo/actions/runs/3) after "
    "PR #31 merged, and the loop is reverting PR #31."
)


def test_the_session_on_a_reverted_issue_is_given_its_latest_revert_note():
    github = FakeGitHub([Issue(7, TODO)])
    github.notes = {7: ["Back in Todo: main's `build` failed. Older.", EARLIER_NOTE]}
    session = FakeSession(github, {7: merged_run(41)})

    loop(github, session)

    assert session.given[0].reverted == EARLIER_NOTE


def test_the_retry_after_a_revert_in_this_run_is_given_that_revert_note():
    github, session = red_with_blame()

    loop(github, session)

    [retry] = [issue for issue in session.given if issue.number == 12]
    assert retry.reverted == LINT_NOTE
    assert [issue.reverted for issue in session.given if issue.number == 7] == [""]


def test_an_issue_reverted_a_second_time_is_reverted_but_not_reopened_and_stops_the_loop():
    github, session = red_with_blame()
    github.notes = {12: [EARLIER_NOTE]}

    stop = loop(github, session)

    assert len(session.fixed_main) == 1
    assert github.reopened == [] and github.comments == []
    assert session.worked == []
    assert stop.startswith("Ralph loop stopped: NEEDS_HUMAN: #12 was reverted twice: `lint`.\n")


def test_every_issue_reverted_a_second_time_is_named_in_the_stop():
    done = [Issue(n, "Done", is_open=False) for n in (12, 13)]
    github = FakeGitHub([Issue(7, TODO), *done])
    github.red = [RedCheck("lint", RUN_5, 40, (12, 13))]
    github.notes = {12: [EARLIER_NOTE], 13: [EARLIER_NOTE]}
    session = FakeSession(github, {7: merged_run(41)})

    stop = loop(github, session)

    assert stop.startswith(
        "Ralph loop stopped: NEEDS_HUMAN: #12 was reverted twice: `lint`; "
        "#13 was reverted twice: `lint`.\n"
    )


def test_on_a_second_revert_only_the_issues_reopened_are_said_to_be_back_in_todo():
    done = [Issue(n, "Done", is_open=False) for n in (12, 13)]
    github = FakeGitHub([Issue(7, TODO), *done])
    github.red = [RedCheck("lint", RUN_5, 40, (12, 13))]
    github.notes = {12: [EARLIER_NOTE]}
    session = FakeSession(github, {7: merged_run(41), 13: merged_run(43)})
    notes = []

    stop = loop(github, session, notes=notes)

    assert session.fixed_main[0][0] == RedCheck("lint", RUN_5, 40, (13,))
    assert github.reopened == [13]
    assert (
        "Ralph loop: main's `lint` is red since PR #40: PR #70 reverts or fixes it, "
        "and #13 is back in Todo."
    ) in notes
    assert "- PR #40 by PR #70 (#13 back in Todo)" in stop.splitlines()


def test_a_run_that_finds_a_reverted_issue_left_closed_reopens_it_and_takes_it():
    github = FakeGitHub([Issue(12, "Done", is_open=False), Issue(13, "Done", is_open=False)])
    github.left_closed = {12}
    session = FakeSession(github, {12: merged_run(42)})
    said = []

    loop(github, session, said=said)

    assert github.reopened == [12]
    assert "#12 → Todo (reverted, then closed with no PR that redid it)" in said
    assert session.worked == [12]


def test_a_closed_issue_the_check_clears_is_not_reopened():
    github = FakeGitHub([Issue(12, "Done", is_open=False)])
    session = FakeSession(github, {})

    stop = loop(github, session)

    assert github.closed_checked == [12]
    assert github.reopened == [] and session.worked == []
    assert stop.startswith("Ralph loop stopped: milestone complete.")


def test_a_closed_issue_is_checked_once_a_close_and_again_once_closed_again():
    github, session = red_with_blame()
    github.issues[12] = replace(github.issues[12], closed_at="2026-12-01T09:00:00Z")
    github.issues[13] = Issue(13, "Done", is_open=False, closed_at="2026-12-01T08:00:00Z")
    session.fix_merges = False
    clock = Clock()

    def closed_again():
        if github.reopened == [12] and github.issues[12].is_open:
            again = replace(github.issues[12], is_open=False, closed_at="2026-12-01T10:00:00Z")
            github.issues[12] = again
            github.left_closed = {12}

    clock.on_sleep = closed_again

    loop(github, session, clock=clock)

    assert github.reopened == [12, 12]
    assert github.closed_checked.count(13) == 1
    assert github.closed_checked.count(12) == 2


def test_a_job_on_main_cancelled_before_any_step_is_re_run_up_to_the_cap():
    github = FakeGitHub([Issue(n, TODO) for n in range(1, 8)])
    github.main_unstarted = (Unstarted(950, ("ci-mac",)),)
    session = FakeSession(github, {n: merged_run(100 + n) for n in range(1, 8)})
    said = []

    loop(github, session, said=said)

    assert github.reran == [950] * 5
    assert "main: ci-mac in run 950 was cancelled before any step ran; re-running it (1/5)" in said
    assert "main: ci-mac in run 950 was cancelled before any step ran; re-running it (5/5)" in said
    assert (
        said.count(
            "main: ci-mac in run 950 was cancelled before any step ran after 5 re-runs; "
            "giving up on it, as a cancelled run doesn't hold main red"
        )
        == 1
    )
    assert session.worked == list(range(1, 8))


def left_waiting(pr, then=None):
    """Issue 18's session leaves `pr` pending; its second session, if `then` is given, fixes it."""
    github = FakeGitHub([Issue(18, TODO), Issue(19, TODO)])
    runs = [(Outcome(pr=pr.number), pr, True)]
    if then is not None:
        runs.append((Outcome(pr=pr.number), then, False))
    session = FakeSession(github, {18: runs, 19: merged_run(140)})
    return github, session


@pytest.mark.parametrize(
    ("stuck", "why"),
    [
        ({"conflicted": True}, "PR #130 conflicts with main"),
        ({"checks": CHECKS_FAILED, "failed_checks": ("test",)}, "PR #130's test failed"),
        ({"unresolved_threads": 2}, "PR #130 has 2 unresolved review threads"),
    ],
)
def test_a_waited_on_pr_that_needs_its_session_is_resumed_before_a_new_issue(stuck, why):
    pr = PullRequest(130, head="a" * 40, **stuck)
    github, session = left_waiting(pr, then=PullRequest(130, head="b" * 40))
    said = []

    loop(github, session, said=said)

    assert session.worked == [18, 18, 19]
    assert f"{why}; resuming #18" in said
    assert f"#18 → Todo ({why}; a resumed session fixes it)" in said
    # The resumed session reads the issue's comments to learn why it was resumed.
    assert github.comments[0] == (
        18,
        f"Moved back to Todo by the Ralph loop: {why}; a resumed session fixes it.",
    )


@pytest.mark.parametrize(
    "waiting",
    [
        {"checks": CHECKS_PENDING},
        {"checks": CHECKS_FAILED, "failed_checks": ("policy / size",)},
        {"checks": CHECKS_FAILED, "failed_checks": (), "never_started": (Unstarted(9),)},
        {"checks": CHECKS_PENDING, "unresolved_threads": 1},  # its review may add more
    ],
)
def test_a_waited_on_pr_waiting_on_ci_or_the_owner_is_left_alone(waiting):
    github, session = left_waiting(PullRequest(130, head="a" * 40, **waiting))
    said = []

    loop(github, session, said=said)

    assert session.worked == [18, 19]
    assert not any("resuming" in line for line in said)


def test_a_pr_its_resumed_session_left_as_it_was_goes_to_the_owner():
    pr = PullRequest(130, head="a" * 40, conflicted=True)
    github, session = left_waiting(pr, then=pr)
    session.runs[18][1] = (Outcome(pr=130), pr, True)

    loop(github, session)

    assert session.worked == [18, 18, 19]
    assert (18, IN_REVIEW) in github.moves
    assert github.comments[-1] == (
        18,
        "Moved to In review by the Ralph loop: PR #130 conflicts with main, "
        "and the session it was sent back to pushed nothing new.",
    )


def test_needs_session_names_each_failed_check_but_leaves_a_local_head_to_its_local_run():
    red = PullRequest(130, checks=CHECKS_FAILED, failed_checks=("lint", "test"))

    assert needs_session(red, local=False) == "PR #130's lint, test failed"
    assert needs_session(red, local=True) is None


def test_each_waited_on_pr_is_looked_at_even_after_one_left_alone():
    github = FakeGitHub([Issue(17, TODO), Issue(18, TODO), Issue(19, TODO)])
    fine = PullRequest(129, head="a" * 40, checks=CHECKS_PENDING)
    stuck = PullRequest(130, head="b" * 40, conflicted=True)
    session = FakeSession(
        github,
        {
            17: (Outcome(pr=129), fine, True),
            18: [(Outcome(pr=130), stuck, True)] * 3,
            19: merged_run(140),
        },
    )
    clock = Clock()
    clock.on_sleep = lambda: github.merge(17, 129)
    said = []

    loop(github, session, clock=clock, said=said)

    assert "PR #130 conflicts with main; resuming #18" in said
    assert (18, IN_REVIEW) in github.moves
    assert session.worked == [17, 18, 18, 19]


def test_in_local_mode_a_waited_on_pr_is_not_sent_back_for_its_ci_checks():
    red = PullRequest(130, head="a" * 40, local_passed=True, checks=CHECKS_FAILED)
    github, session = left_waiting(replace(red, failed_checks=("test",)))

    def merged(pr, merge_only):  # its `Closes #18` closes the issue
        github.merge(18, pr)
        return {"merged": True}

    runs = LocalRuns(github, Clock(), then=merged)
    said = []

    loop(github, session, local_ci=runs, said=said)

    assert session.worked == [18, 19]
    assert not any("resuming" in line for line in said)


def test_a_waited_on_pr_failing_only_what_an_approval_passes_tells_the_owner_once():
    failed = ("policy / codeowners", "policy / size")
    pr = PullRequest(130, head="a" * 40, checks=CHECKS_FAILED, failed_checks=failed)
    github, session = left_waiting(pr)
    notes, said = [], []

    loop(github, session, notes=notes, said=said)

    reason = "PR #130 fails policy / codeowners, policy / size, which only your approval passes"
    assert github.review_requested == [130]
    assert [note.splitlines()[0] for note in notes if "approval" in note] == [
        f"Ralph loop: {reason}."
    ]
    assert github.explained[-1] == (130, reason, True)
    assert session.worked == [18, 19]


def test_a_waited_on_pr_left_to_its_checks_is_said_once_a_head():
    pr = PullRequest(130, head="a" * 40, checks=CHECKS_PENDING)
    github, session = left_waiting(pr)
    clock = Clock()

    def new_head():
        if github.prs[130].head == "a" * 40 and len(clock.sleeps) == 3:
            github.prs[130] = replace(pr, head="b" * 40)

    clock.on_sleep = new_head
    said = []

    loop(github, session, clock=clock, said=said)

    assert [line for line in said if "waits on its checks" in line] == [
        "PR #130 waits on its checks at aaaaaaa; left to them",
        "PR #130 waits on its checks at bbbbbbb; left to them",
    ]


def test_a_sent_back_issue_is_taken_before_a_lower_one_that_became_ready_since():
    pr = PullRequest(130, head="a" * 40, conflicted=True)
    github, session = left_waiting(pr, then=PullRequest(130, head="b" * 40))
    github.issues[16] = Issue(16, "Backlog")
    session.runs[16] = merged_run(116)

    def sixteen_is_ready():
        github.issues[16] = replace(github.issues[16], status=TODO)

    session.while_running[18] = sixteen_is_ready

    loop(github, session)

    assert session.worked == [18, 18, 16, 19]


def test_a_behind_pr_is_left_alone_when_main_doesnt_require_up_to_date_branches():
    github = FakeGitHub([Issue(18, TODO)])
    github.up_to_date_required = False
    github.prs[127] = PullRequest(number=127, behind=True)
    session = FakeSession(github, {18: (Outcome(pr=130, also=(127,)), PullRequest(130), False)})
    clock = Clock()
    clock.on_sleep = lambda: github.prs.update({127: PullRequest(number=127, merged=True)})

    loop(github, session, clock=clock)

    assert github.updates == []


def test_a_proposal_the_owner_approved_joins_the_milestone_and_is_worked():
    github = FakeGitHub([])
    github.approved_proposals_ = [65]
    session = FakeSession(github, {65: merged_run(40)})
    said = []

    loop(github, session, said=said)

    assert "#65: you approved the improver's proposal; it joins #2" in said

    assert github.adopted == [(65, 2, False)]
    assert (65, TODO) in github.moves
    assert session.worked == [65]


def test_an_approved_proposal_already_a_sub_issue_is_only_unlabelled():
    # A pass that made it a sub-issue, then failed to take off `proposal`, left it listed again.
    github = FakeGitHub([Issue(65, NO_STATUS)])
    github.approved_proposals_ = [65]
    session = FakeSession(github, {65: merged_run(40)})

    loop(github, session)

    assert github.adopted == [(65, 2, True)]
    assert session.worked == [65]


def test_a_proposal_waits_for_its_own_plan_approved():
    github = FakeGitHub([Issue(7, TODO, unruled=True), Issue(8, TODO)])
    session = FakeSession(github, {8: merged_run(48)})

    stop = loop(github, session)

    assert session.worked == [8]
    assert stop == (
        "Ralph loop stopped: proposals wait for the owner's plan-approved label on each.\n"
        "Open:\n"
        "- #7 Todo, proposal"
    )


def test_with_drafts_and_proposals_left_the_stop_message_names_both_waits():
    github = FakeGitHub([Issue(7, TODO, draft=True), Issue(8, TODO, unruled=True)])

    stop = loop(github, FakeSession(github, {}))

    assert stop.splitlines()[0] == (
        "Ralph loop stopped: drafts wait for the owner's plan-approved label on #2, and "
        "proposals on each."
    )


def test_a_proposal_the_improver_put_in_the_milestone_is_proposed_as_linked_to_it():
    github = FakeGitHub([Issue(7, TODO), Issue(51, TODO, unruled=True)])
    session = FakeSession(github, {7: merged_run(40)})
    session.improvement = Improvement(proposals=(51, 52))

    loop(github, session, improves=True)

    assert (github.proposed, github.proposed_linked) == ([51, 52], [True, False])
