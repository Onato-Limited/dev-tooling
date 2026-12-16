from ralph_fakes import FakeGitHub
from test_ralph_approval import a_loop

from devtool.ralph import (
    CHECKS_FAILED,
    CHECKS_PASSED,
    DONE,
    RERUN_GRACE,
    TODO,
    Issue,
    Outcome,
    PullRequest,
    Stop,
    Unstarted,
)

# Built directly: each test is one pass of the loop's bookkeeping over two PRs or issues at once,
# where the first is passed over and the second must still be dealt with.


def runs(*numbers):
    return tuple(Unstarted(n) for n in numbers)


def test_a_pr_handed_over_or_still_open_does_not_stop_a_later_merged_one_being_seen():
    github = FakeGitHub([Issue(5, "In progress"), Issue(6, "In progress"), Issue(8, "In progress")])
    github.prs[40] = PullRequest(number=40, checks=CHECKS_FAILED, failed_checks=("policy / size",))
    github.prs[50] = PullRequest(number=50, checks=CHECKS_PASSED)
    github.prs[60] = PullRequest(number=60, merged=True)
    said = []
    loop = a_loop(github, said)
    loop.improver_prs = [40]
    loop.pending = {40: None, 50: 5, 60: 6}
    loop.started_at = {6: 0.0}

    loop.refresh_pending()

    assert loop.pending == {50: 5}
    assert "PR #60 merged (#6 done, 0 min)" in said


def test_the_minutes_an_issue_took_count_from_when_it_started():
    loop = a_loop(FakeGitHub([Issue(5, "In progress")]))
    loop.started_at = {5: 60.0}
    loop.clock.now = 185.0

    assert loop.done_in(5) == "#5 done, 2 min"


def test_an_issue_found_closed_is_done_and_no_longer_open():
    loop = a_loop(FakeGitHub([Issue(5, "In review")]))

    assert loop.done(Issue(5, "In review")) == Issue(5, DONE, is_open=False)


def test_a_pr_that_passed_locally_does_not_stop_a_later_failed_one_being_sent_back():
    github = FakeGitHub([Issue(5, "In progress"), Issue(6, "In progress"), Issue(7, "In progress")])
    github.prs[50] = PullRequest(number=50, head="aaaaaaa1", local_passed=True)
    github.prs[60] = PullRequest(number=60, head="bbbbbbb2", local_passed=False)
    github.prs[70] = PullRequest(number=70, head="ccccccc3", local_passed=False)
    loop = a_loop(github)
    loop.local_ci = lambda *_: None
    loop.pending = {50: 5, 60: 6, 70: 7}
    loop.local_runs.sent_back = {60: "bbbbbbb2"}

    assert loop.send_back_failed() is True

    assert loop.pending == {50: 5}
    assert (7, "Todo") in github.moves


def test_a_pr_with_no_owner_comment_does_not_stop_a_later_one_being_taken_back():
    github = FakeGitHub([Issue(5, "In review"), Issue(6, "In review")])
    github.owner_comments = {60: 1}
    loop = a_loop(github)
    loop.answers.asked = {50: 5, 60: 6}
    loop.stuck = {5: "asked", 6: "asked"}

    assert loop.take_back_answered() is True

    assert loop.answers.asked == {50: 5}
    assert loop.stuck == {5: "asked"}


def test_a_run_github_refuses_to_re_run_does_not_stop_the_next_being_re_run():
    github = FakeGitHub([])
    github.rerun_refusals = ["its other jobs still run"]
    loop = a_loop(github)

    assert loop.rerun_never_started(PullRequest(number=50, never_started=runs(8, 9))) is True

    assert github.reran == [9]
    assert loop.unstarted_reruns == {9: 1}


def test_a_run_past_its_cap_does_not_stop_another_runs_re_run():
    github = FakeGitHub([])
    loop = a_loop(github)
    loop.unstarted_reruns[8] = 5

    assert loop.rerun_never_started(PullRequest(number=50, never_started=runs(8, 9))) is True

    assert github.reran == [9]


def test_a_green_pr_with_a_run_never_started_still_waits_for_its_re_run():
    loop = a_loop(FakeGitHub([]))

    assert loop.reruns_running(PullRequest(number=50, never_started=runs(8))) is True
    assert loop.rerun_never_started(PullRequest(number=60)) is False


def test_a_red_pr_is_waited_on_from_its_first_red_pass_until_the_grace_runs_out():
    loop = a_loop(FakeGitHub([]))
    loop.clock.now = 100.0
    red = PullRequest(number=50, checks=CHECKS_FAILED)

    assert loop.reruns_running(red) is True
    assert loop.approvals.red_at == {50: 100.0}
    loop.clock.now = 100.0 + RERUN_GRACE
    assert loop.reruns_running(red) is False


def test_an_improver_pr_handed_over_names_each_check_only_approval_passes():
    github = FakeGitHub([])
    said = []
    loop = a_loop(github, said)
    loop.pending = {40: None}

    loop.hand_over(PullRequest(number=40, failed_checks=("policy / size", "policy / codeowners")))

    reason = "the improver's PR fails policy / size, policy / codeowners"
    assert f"improver PR #40 needs your approval: {reason}, which only your approval passes" in said


def test_an_approved_improver_pr_is_no_longer_timed_as_red_since_its_approval():
    github = FakeGitHub([])
    github.prs[40] = PullRequest(number=40, checks=CHECKS_PASSED)
    github.reviewed = {40}
    loop = a_loop(github)
    loop.approvals.awaiting = {40: None}
    loop.approvals.red_at = {40: 0.0, 70: 0.0}

    loop.take_back_improver(40)

    assert loop.approvals.red_at == {70: 0.0}


def test_a_merge_wait_that_runs_out_keeps_earlier_unanswered_prs_and_names_each_pending():
    loop = a_loop(FakeGitHub([]))
    loop.pending = {50: 5, 60: 6}
    loop.answers.asked = {70: 7}
    loop.answers.unanswered = [30]
    loop.waiting_since = -3600.0

    stop = loop.wait_for_merges(Stop("milestone complete"))

    assert loop.answers.unanswered == [30, 70]
    assert stop == Stop("auto-merge still pending after 60 minutes: PR #50, PR #60")


SIZE_RED = ("policy / codeowners", "policy / size")


def test_after_the_grace_the_loop_re_runs_the_runs_only_the_approval_passes_and_waits_again():
    github = FakeGitHub([])
    said = []
    loop = a_loop(github, said)
    loop.clock.now = 100.0 + RERUN_GRACE
    loop.approvals.red_at = {50: 100.0}
    red = PullRequest(
        number=50, checks=CHECKS_FAILED, failed_checks=SIZE_RED, approval_runs=(901, 902)
    )

    assert loop.reruns_running(red) is True

    assert github.reran == [901, 902]
    assert loop.rerun == {901, 902}
    assert loop.approvals.red_at == {50: 100.0 + RERUN_GRACE}
    assert "PR #50: re-running run 901, which failed before your approval" in said


def test_runs_only_the_approval_passes_are_re_run_once():
    github = FakeGitHub([])
    loop = a_loop(github)
    loop.clock.now = 100.0 + RERUN_GRACE
    loop.approvals.red_at = {50: 100.0}
    loop.rerun = {901}
    red = PullRequest(number=50, checks=CHECKS_FAILED, failed_checks=SIZE_RED, approval_runs=(901,))

    assert loop.reruns_running(red) is False
    assert github.reran == []


def test_a_re_run_github_refuses_falls_back_to_a_resumed_session():
    github = FakeGitHub([Issue(5, "In review")])
    github.rerun_refusals = ["the app has no Actions permission"]
    github.prs[50] = PullRequest(
        number=50, checks=CHECKS_FAILED, failed_checks=SIZE_RED, approval_runs=(901,)
    )
    github.reviewed = {50}
    said = []
    loop = a_loop(github, said)
    loop.approvals.awaiting = {50: 5}
    loop.clock.now = 100.0 + RERUN_GRACE
    loop.approvals.red_at = {50: 100.0}

    assert loop.take_back_approved() is True

    assert "PR #50: run 901 can't be re-run: the app has no Actions permission" in said
    assert (5, TODO) in github.moves
    assert loop.approvals.awaiting == {}


def test_any_other_red_check_falls_back_with_no_re_run():
    github = FakeGitHub([])
    loop = a_loop(github)
    loop.clock.now = 100.0 + RERUN_GRACE
    loop.approvals.red_at = {50: 100.0}
    red = PullRequest(
        number=50,
        checks=CHECKS_FAILED,
        failed_checks=("ci / test", "policy / size"),
        approval_runs=(901,),
    )

    assert loop.reruns_running(red) is False
    assert github.reran == []


def test_a_run_only_the_approval_passes_github_refuses_doesnt_stop_the_next_being_re_run():
    github = FakeGitHub([])
    github.rerun_refusals = ["its other jobs still run"]
    loop = a_loop(github)
    loop.clock.now = 100.0 + RERUN_GRACE
    loop.approvals.red_at = {50: 100.0}
    red = PullRequest(
        number=50, checks=CHECKS_FAILED, failed_checks=SIZE_RED, approval_runs=(901, 902)
    )

    assert loop.reruns_running(red) is True
    assert github.reran == [902]
    assert loop.rerun == {902}


def test_a_run_past_its_cap_is_said_once_naming_its_jobs():
    said = []
    loop = a_loop(FakeGitHub([]), said)
    loop.unstarted_reruns[8] = 5
    pr = PullRequest(number=50, never_started=(Unstarted(8, ("ci-ios", "ci-mac")),))

    assert loop.rerun_never_started(pr) is False
    assert loop.rerun_never_started(pr) is False

    assert said == [
        "PR #50: ci-ios, ci-mac in run 8 was cancelled before any step ran after 5 re-runs; "
        "it counts as failed"
    ]


def test_a_pr_sent_to_the_owner_does_not_stop_the_next_being_sent_back():
    github = FakeGitHub([Issue(17, "In progress"), Issue(18, "In progress")])
    for number in (129, 130):
        github.prs[number] = PullRequest(number, head="a" * 40, conflicted=True)
    loop = a_loop(github)
    loop.wait_on(129, 17)
    loop.send_back_stuck()  # its session is resumed, and leaves the head as it was
    loop.wait_on(129, 17)
    loop.wait_on(130, 18)

    assert loop.send_back_stuck() is True

    assert github.moves[-2:] == [(17, "In review"), (18, "Todo")]
    assert github.comments[-2:] == [
        (
            17,
            "Moved to In review by the Ralph loop: PR #129 conflicts with main, "
            "and the session it was sent back to pushed nothing new.",
        ),
        (
            18,
            "Moved back to Todo by the Ralph loop: PR #130 conflicts with main; "
            "a resumed session fixes it.",
        ),
    ]


def test_a_merged_pr_does_not_stop_the_next_being_sent_back():
    github = FakeGitHub([Issue(17, "In progress"), Issue(18, "In progress")])
    github.prs[129] = PullRequest(129, merged=True)
    github.prs[130] = PullRequest(130, head="a" * 40, conflicted=True)
    loop = a_loop(github)
    loop.wait_on(129, 17)
    loop.wait_on(130, 18)

    assert loop.send_back_stuck() is True

    assert github.moves[-1] == (18, "Todo")


def test_a_sent_back_issue_comes_first_only_until_its_session_runs():
    github = FakeGitHub([Issue(16, TODO), Issue(18, "In progress")])
    github.prs[130] = PullRequest(130, head="a" * 40, conflicted=True)
    loop = a_loop(github)
    loop.session.runs[18] = (Outcome(pr=131), PullRequest(131), True)  # left open
    loop.wait_on(130, 18)
    loop.send_back_stuck()
    both = [Issue(16, TODO), Issue(18, TODO)]

    assert loop.next_open(both).number == 18
    loop.work(Issue(18, TODO))
    assert loop.next_open(both).number == 16
