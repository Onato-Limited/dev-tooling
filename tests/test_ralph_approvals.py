from devtool.ralph_approvals import Approvals


def test_a_pr_waiting_for_approval_that_is_approved_is_taken_back_once():
    approvals = Approvals()
    approvals.wait(7, 3)
    approvals.red_since(7, 10.0)

    assert approvals.waiting() == [(7, 3)]
    approvals.approved(7)
    approvals.taken_back(7)

    assert (approvals.waiting(), approvals.was_taken_back(7)) == ([], True)
    assert approvals.red_since(7, 99.0) == 99.0
    assert not approvals.any_waiting()


def test_a_pr_first_seen_red_keeps_that_time_until_a_re_run_restarts_it():
    approvals = Approvals()

    assert approvals.red_since(7, 10.0) == 10.0
    assert approvals.red_since(7, 20.0) == 10.0
    approvals.red_again(7, 30.0)
    assert approvals.red_since(7, 40.0) == 30.0


def test_a_pr_whose_wait_runs_out_is_reported_as_without_approval_or_with_checks_unsettled():
    approvals = Approvals()
    approvals.wait(7, 3)
    approvals.wait(8, 4)

    told = approvals.run_out({8})

    assert (told, approvals.waiting()) == ([7, 8], [])
    assert approvals.unapproved_lines() == [
        "Still without your approval: PR #7. Once you approve it, move the issue back to Todo."
    ]
    assert approvals.unsettled_lines() == [
        "Approved, but its checks hadn't settled when the wait ran out: PR #8. Move the issue "
        "back to Todo, and its session fixes or re-runs them."
    ]


def test_an_improvers_pr_is_reported_apart_from_a_sessions():
    approvals = Approvals()
    approvals.wait(7, 3)
    approvals.hand_over(9)
    approvals.hand_over(10)

    assert approvals.is_handed_over(9) and not approvals.is_handed_over(7)
    approvals.run_out({10})

    assert approvals.unapproved_lines() == [
        "Still without your approval: PR #7. Once you approve it, move the issue back to Todo.",
        "Still without your approval: PR #9, the improver's. Once you approve it, it merges.",
    ]
    assert approvals.unsettled_lines() == [
        "Approved, but its checks hadn't settled when the wait ran out: PR #10, the improver's. "
        "Once they pass, it merges."
    ]


def test_an_issue_moved_back_to_todo_no_longer_waits_and_a_dropped_pr_keeps_its_red_time():
    approvals = Approvals()
    approvals.wait(7, 3)
    approvals.wait(8, 4)
    approvals.red_since(8, 5.0)

    approvals.forget_issue(3)
    approvals.drop(8)

    assert approvals.waiting() == []
    assert approvals.red_since(8, 9.0) == 5.0
    assert approvals.unapproved_lines() == approvals.unsettled_lines() == []
