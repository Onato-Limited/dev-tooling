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


def stopped(reason=RERUN, pr=RED):
    """The issue's session stops for `reason`; a resumed one sees the PR merge."""
    return [(Outcome(pr=40, needs_human=reason), pr, True), (Outcome(pr=40), pr, False)]


def turns(github, **state):
    """While the loop waits, the PR's checks become `state`."""
    return lambda: github.prs.update({40: replace(github.prs[40], **state)})


GREEN = {"checks": CHECKS_PASSED, "failed_checks": ()}


def test_a_pr_stopped_for_a_rerun_goes_back_to_todo_once_its_checks_pass():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: stopped()})
    clock = Clock()
    clock.on_sleep = turns(github, **GREEN)

    loop(github, session, clock=clock)

    assert session.worked == [7, 7]
    assert (7, TODO) in github.moves
    back = "Moved back to Todo by the Ralph loop: PR #40's checks pass now."
    assert (7, back) in github.comments
    assert (40, NOTHING_YET, True) in github.explained


@pytest.mark.parametrize(
    "state",
    [
        {"checks": CHECKS_FAILED},
        {"checks": CHECKS_PENDING},
        {**GREEN, "blocked_with_checks_passing": True},  # an old failed run still blocks it
    ],
    ids=["red", "pending", "blocked"],
)
def test_a_pr_stopped_for_a_rerun_waits_for_the_owner_while_its_checks_dont_pass(state):
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: stopped()})
    clock = Clock()
    clock.on_sleep = turns(github, **state)

    loop(github, session, clock=clock)

    assert session.worked == [7]
    assert sum(clock.sleeps) == MERGE_TIMEOUT
    assert github.issues[7].status == IN_REVIEW


def test_a_pr_stopped_for_anything_else_waits_for_the_owner_though_its_checks_pass():
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: stopped("PR #40 needs your approval: it is 600 lines")})
    clock = Clock()
    clock.on_sleep = turns(github, **GREEN)

    loop(github, session, clock=clock)

    assert session.worked == [7]
    assert github.issues[7].status == IN_REVIEW


def test_a_pr_whose_ci_kept_failing_goes_back_to_todo_once_its_checks_pass():
    github = FakeGitHub([Issue(7, TODO)])
    failing = replace(RED, ci_failure_streak=3)
    session = FakeSession(
        github, {7: [(Outcome(pr=40), failing, True), (Outcome(pr=40), RED, False)]}
    )
    clock = Clock()
    clock.on_sleep = turns(github, **GREEN, ci_failure_streak=0)

    loop(github, session, clock=clock)

    assert session.worked == [7, 7]


def test_a_pr_whose_review_kept_asking_for_changes_waits_for_the_owner_though_ci_kept_failing():
    github = FakeGitHub([Issue(7, TODO)])
    failing = replace(RED, ci_failure_streak=3, changes_requested=3)
    session = FakeSession(github, {7: [(Outcome(pr=40), failing, True)]})
    clock = Clock()
    clock.on_sleep = turns(github, **GREEN)

    loop(github, session, clock=clock)

    assert session.worked == [7]


def test_a_pr_an_earlier_run_left_for_its_checks_goes_back_to_todo_once_they_pass():
    github = FakeGitHub([Issue(7, IN_REVIEW)])
    github.prs_of[7] = (40,)
    github.open_prs.add(7)
    github.prs[40] = replace(RED, **GREEN)
    github.whys[40] = RERUN
    github.green_marks.add(40)
    session = FakeSession(github, {7: [(Outcome(pr=40), RED, False)]})

    loop(github, session, clock=Clock())

    assert session.worked == [7]
    assert github.moves[0] == (7, TODO)


def left_in_review(github, issue, pr, marked=True, **state):
    """An earlier run left `issue` In review on `pr`, with the PR's checks in `state`."""
    github.issues[issue] = Issue(issue, IN_REVIEW)
    github.prs_of[issue] = github.prs_of.get(issue, ()) + (pr,)
    github.open_prs.add(issue)
    github.prs[pr] = PullRequest(number=pr, **(state or GREEN))
    github.whys[pr] = RERUN
    if marked:
        github.green_marks.add(pr)


def back_in_todo(github):
    return [issue for issue, body in github.comments if body.startswith("Moved back to Todo")]


def test_a_pr_not_taken_back_leaves_the_next_ones_to_be_taken_back():
    github = FakeGitHub([])
    left_in_review(github, 7, 40, marked=False)
    left_in_review(github, 8, 41, checks=CHECKS_FAILED)
    left_in_review(github, 9, 42)
    session = FakeSession(github, {9: [(Outcome(pr=42), RED, False)]})

    loop(github, session, clock=Clock(), max_iterations=1)

    assert back_in_todo(github) == [9]


def test_an_issue_with_two_green_prs_goes_back_to_todo_once():
    github = FakeGitHub([])
    left_in_review(github, 7, 40)
    left_in_review(github, 7, 41)
    session = FakeSession(github, {7: [(Outcome(pr=40), RED, False)]})

    loop(github, session, clock=Clock(), max_iterations=1)

    assert back_in_todo(github) == [7]


def test_an_issue_the_owners_comment_took_back_is_not_taken_back_again_for_its_checks():
    github = FakeGitHub([])
    left_in_review(github, 7, 40)
    left_in_review(github, 8, 41, marked=False)
    github.owner_comments[40] = 501
    session = FakeSession(github, {7: [(Outcome(pr=40), RED, False)]})

    loop(github, session, clock=Clock(), max_iterations=1)

    assert back_in_todo(github) == [7]


@pytest.mark.parametrize(
    "first",
    [(Outcome(pr=40, needs_human=RERUN, also=(41,)), RED, True)]
    + [(Outcome(pr=40, also=(41,)), replace(RED, ci_failure_streak=3), True)],
    ids=["a re-run", "ci kept failing"],
)
def test_only_the_pr_the_stop_is_about_is_marked_so_another_green_pr_takes_nothing_back(first):
    github = FakeGitHub([Issue(7, TODO)])
    github.prs[41] = PullRequest(number=41)
    session = FakeSession(github, {7: [first]})
    clock = Clock()

    loop(github, session, clock=clock)

    assert github.green_marks == {40}
    assert session.worked == [7]
