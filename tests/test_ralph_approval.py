import pytest
from ralph_fakes import Clock, FakeDevices, FakeGitHub, FakeSession

from devtool.ralph import (
    CHECKS_FAILED,
    CHECKS_PASSED,
    CHECKS_PENDING,
    RERUN_GRACE,
    TODO,
    Issue,
    PullRequest,
    _Loop,
    only_approval_fails,
)

# Built directly: these test one pass of the approval bookkeeping, with two PRs waiting at once,
# which a whole run reaches only through one long scenario per case.


def a_loop(github, said=None):
    clock = Clock()
    return _Loop(
        2,
        github,
        FakeSession(github, {}),
        lambda _: None,
        clock,
        clock.sleep,
        10,
        False,
        FakeDevices(),
        (said if said is not None else []).append,
    )


def first_waits(first_state, said=None):
    """PR 50 for #5, set up per case, waits ahead of PR 60 for #6, approved but red."""
    github = FakeGitHub([Issue(5, "In review"), Issue(6, "In review")])
    github.prs[50] = PullRequest(number=50, checks=CHECKS_PASSED)
    github.prs[60] = PullRequest(number=60, checks=CHECKS_FAILED, failed_checks=("ci / test",))
    github.reviewed = {60}
    first_state(github)
    loop = a_loop(github, said)
    loop.approvals.awaiting = {50: 5, 60: 6}
    loop.answers.asked = {50: 5, 60: 6, 70: 7}
    loop.stuck = {6: "stopped for approval", 7: "other"}
    loop.approvals.red_at = {60: -RERUN_GRACE, 70: 0.0}
    return github, loop


def closed(github):
    github.issues[5] = Issue(5, "Done", is_open=False)


def unapproved(github):
    pass


def rerunning(github):
    github.reviewed.add(50)
    github.prs[50] = PullRequest(number=50, checks=CHECKS_PENDING)


def merging(github):
    github.reviewed.add(50)


@pytest.mark.parametrize(
    "first_state",
    [closed, unapproved, rerunning, merging],
    ids=["closed", "not yet approved", "re-runs still running", "merged by the loop"],
)
def test_a_first_pr_still_waiting_or_done_does_not_stop_the_next_from_being_taken_back(first_state):
    said = []
    github, loop = first_waits(first_state, said)

    assert loop.take_back_approved() is True
    assert "#6 → Todo (PR #60 was approved, but ci / test failed)" in said

    assert 60 not in loop.approvals.awaiting
    assert loop.approvals.red_at == {70: 0.0}
    assert loop.stuck == {7: "other"}
    assert loop.answers.asked == ({70: 7} if first_state is merging else {50: 5, 70: 7})
    assert (6, TODO) in github.moves


def test_an_approved_pr_never_stuck_is_taken_back_all_the_same():
    github, loop = first_waits(unapproved)
    loop.stuck = {}

    assert loop.take_back_approved() is True
    assert (6, TODO) in github.moves


def test_an_improver_pr_waiting_first_does_not_stop_the_next_from_being_taken_back():
    github, loop = first_waits(unapproved)
    github.prs[40] = PullRequest(number=40, checks=CHECKS_PENDING)
    loop.approvals.awaiting = {40: None, 60: 6}

    loop.take_back_approved()

    assert loop.approvals.awaiting == {40: None}
    assert (6, TODO) in github.moves


def test_an_approved_pr_merged_by_the_loop_is_no_longer_stuck_or_asked_about():
    github = FakeGitHub([Issue(5, "In review"), Issue(7, "In review")])
    loop = a_loop(github)
    loop.answers.asked = {50: 5, 70: 7}
    loop.stuck = {5: "stopped for approval", 7: "other"}

    assert loop.merge_approved(PullRequest(number=50, checks=CHECKS_PASSED), 5) is None

    assert loop.answers.asked == {70: 7}
    assert loop.stuck == {7: "other"}


@pytest.mark.parametrize(
    ("state", "why"),
    [
        (PullRequest(50, failed_checks=("ci / test", "ci / lint")), "ci / test, ci / lint failed"),
        (PullRequest(50, checks=CHECKS_FAILED), "its checks don't pass"),
    ],
    ids=["named checks failed", "red with none named"],
)
def test_an_approved_pr_the_loop_cannot_merge_says_exactly_why(state, why):
    loop = a_loop(FakeGitHub([Issue(5, "In review")]))

    assert loop.merge_approved(state, 5) == why


@pytest.mark.parametrize(
    ("failed", "only"),
    [
        (("policy / size",), True),
        (("pr / policy / codeowners",), True),
        (("policy / codeowners", "ci / test"), False),
        (("policy/size extra / test",), False),
        (("size / policy",), False),
        (("a b / size",), True),
        (("policy/size",), True),
        (("size",), True),
        (("owner-gate",), True),
        (("owner-gate", "ci / test"), False),
    ],
)
def test_only_the_last_part_of_a_check_name_decides_whether_approval_passes_it(failed, only):
    assert only_approval_fails(PullRequest(50, failed_checks=failed)) is only


def test_an_approved_pr_red_only_from_before_its_approval_is_re_run_by_the_loop_then_merged():
    github = FakeGitHub([Issue(6, "In review")])
    github.prs[60] = PullRequest(
        number=60,
        checks=CHECKS_FAILED,
        failed_checks=("policy / codeowners", "policy / size"),
        approval_runs=(901,),
    )
    github.reviewed = {60}
    loop = a_loop(github)
    loop.approvals.awaiting = {60: 6}
    loop.approvals.red_at = {60: -RERUN_GRACE}

    assert loop.take_back_approved() is False
    assert github.reran == [901]
    assert loop.approvals.awaiting == {60: 6}

    github.prs[60] = PullRequest(number=60, checks=CHECKS_PASSED)
    loop.take_back_approved()

    assert loop.approvals.awaiting == {}
    assert loop.pending == {60: 6}
    assert (6, TODO) not in github.moves
