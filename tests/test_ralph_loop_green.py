from dataclasses import replace

import pytest
from ralph_fakes import Clock, FakeGitHub, FakeSession
from test_ralph_loop import loop

from devtool.brief import NOTHING_YET
from devtool.ralph import (
    CHECKS_FAILED,
    CHECKS_PASSED,
    CHECKS_PENDING,
    IN_REVIEW,
    MERGE_TIMEOUT,
    TODO,
    Issue,
    Outcome,
    PullRequest,
)

RERUN = "PR #40 needs a re-run of review-threads: the app has no Actions permission"
RED = PullRequest(number=40, checks=CHECKS_FAILED, failed_checks=("review-threads / threads",))


def turns(github, **state):
    """While the loop waits, the PR's checks become `state`."""
    return lambda: github.prs.update({40: replace(github.prs[40], **state)})


GREEN = {"checks": CHECKS_PASSED, "failed_checks": ()}


CI_STREAK = replace(RED, ci_failure_streak=3)


@pytest.mark.parametrize(
    ("first", "green"),
    [
        (Outcome(pr=40, needs_human=RERUN), RED),
        (Outcome(pr=40), CI_STREAK),  # a session doesn't fix CI that keeps failing
    ],
    ids=["a re-run", "ci kept failing"],
)
def test_a_pr_stopped_only_for_its_checks_goes_back_to_todo_once_they_pass(first, green):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: [(first, green, True), (Outcome(pr=40), RED, False)]})
    clock = Clock()
    clock.on_sleep = turns(github, **GREEN, ci_failure_streak=0)

    loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert (7, TODO) in github.moves
    back = "Moved back to Todo by the Ralph loop: PR #40's checks pass now."
    assert (7, back) in github.comments
    assert (40, NOTHING_YET, True) in github.explained


APPROVAL = "PR #40 needs your approval: it is 600 lines"


@pytest.mark.parametrize(
    ("first", "state"),
    [
        (Outcome(pr=40, needs_human=RERUN), {"checks": CHECKS_FAILED}),
        (Outcome(pr=40, needs_human=RERUN), {"checks": CHECKS_PENDING}),
        # An old failed run still blocks it.
        (Outcome(pr=40, needs_human=RERUN), {**GREEN, "blocked_with_checks_passing": True}),
        (Outcome(pr=40, needs_human=APPROVAL), GREEN),
        (Outcome(pr=40), GREEN),  # with CI failing, the review also kept asking for changes
    ],
    ids=["red", "pending", "blocked", "an approval", "changes requested"],
)
def test_a_pr_waits_for_the_owner_unless_it_stopped_only_for_checks_that_now_pass(first, state):
    github = FakeGitHub([Issue(7, TODO)])
    stuck = replace(CI_STREAK, changes_requested=3)
    session = FakeSession(github, {7: [(first, stuck if first.needs_human is None else RED, True)]})
    clock = Clock()
    clock.on_sleep = turns(github, **state)

    loop(github, session, clock=clock)

    assert session.worked == [7]
    assert sum(clock.sleeps) == MERGE_TIMEOUT
    assert github.issues[7].status == IN_REVIEW


def left_in_review(github, issue, pr, marked=True, **state):
    """An earlier run left `issue` In review on `pr`, with the PR's checks in `state`."""
    github.issues[issue] = Issue(issue, IN_REVIEW)
    github.prs_of[issue] = github.prs_of.get(issue, ()) + (pr,)
    github.open_prs.add(issue)
    github.prs[pr] = PullRequest(number=pr, **(state or GREEN))
    github.whys[pr] = RERUN
    if marked:
        github.green_marks.add(pr)


@pytest.mark.parametrize(
    ("left", "commented", "back"),
    [
        ([(7, 40, False, {}), (8, 41, True, {"checks": CHECKS_FAILED}), (9, 42, True, {})], (), 9),
        ([(7, 40, True, {}), (7, 41, True, {})], (), 7),  # two green PRs: back once
        ([(7, 40, True, {}), (8, 41, False, {})], (40,), 7),  # the comment took it back first
    ],
    ids=["after ones not taken back", "two green prs", "commented on"],
)
def test_an_issue_an_earlier_run_left_for_its_checks_goes_back_to_todo_once(left, commented, back):
    github = FakeGitHub([])
    for issue, pr, marked, state in left:
        left_in_review(github, issue, pr, marked, **state)
    github.owner_comments.update(dict.fromkeys(commented, 501))
    session = FakeSession(github, {back: [(Outcome(pr=40), RED, False)]})

    loop(github, session, clock=Clock(), max_iterations=1)

    assert session.worked == [back]
    moved = [issue for issue, body in github.comments if body.startswith("Moved back to Todo")]
    assert moved == [back]


@pytest.mark.parametrize(
    "first",
    [(Outcome(pr=40, needs_human=RERUN, also=(41,)), RED, True)]
    + [(Outcome(pr=40, also=(41,)), CI_STREAK, True)],
    ids=["a re-run", "ci kept failing"],
)
def test_only_the_pr_the_stop_is_about_is_marked_so_another_green_pr_takes_nothing_back(first):
    github = FakeGitHub([Issue(7, TODO)])
    github.prs[41] = PullRequest(number=41)
    session = FakeSession(github, {7: [first]})

    loop(github, session, clock=Clock())

    assert github.green_marks == {40}
    assert session.worked == [7]


def test_a_marked_pr_whose_resumed_session_stops_on_a_question_waits_though_checks_pass():
    github = FakeGitHub([Issue(7, TODO)])  # the owner moved the card back by hand
    github.green_marks.add(40)  # from an earlier stop; the session keeps its brief's mark line
    session = FakeSession(github, {7: [(Outcome(pr=40, needs_human=APPROVAL), RED, True)]})
    clock = Clock()
    clock.on_sleep = turns(github, **GREEN)

    loop(github, session, clock=clock)

    assert session.worked == [7]
    assert github.issues[7].status == IN_REVIEW
