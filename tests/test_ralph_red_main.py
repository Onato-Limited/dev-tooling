from devtool.ralph_red_main import RedMain


def test_a_fix_pr_main_stays_red_an_hour_after_is_named():
    red = RedMain()
    red.fixing(50, (60, 61))

    assert list(red.unseen_fixes()) == [60, 61]
    red.fix_merged(60, 100.0)
    assert list(red.unseen_fixes()) == [61]

    assert red.settle(100.0 + 3599, 3600) is True
    assert not red.any_still_red()
    assert red.settle(100.0 + 3600, 3600) is False
    assert red.any_still_red()
    assert red.why_stopped() == ["main is still red an hour after PR #60 merged"]


def test_a_fix_session_that_needs_the_owner_is_named_before_any_fix_main_stayed_red_after():
    red = RedMain()
    red.fixing(50, (60,))
    red.fix_merged(60, 0.0)
    red.settle(3600.0, 3600)

    told = red.needs("the fix-main session for PR #51 needs you: it opened no PR")

    assert told == "the fix-main session for PR #51 needs you: it opened no PR"
    assert red.why_stopped() == [
        "the fix-main session for PR #51 needs you: it opened no PR",
        "main is still red an hour after PR #60 merged",
    ]


def test_a_second_revert_of_one_issue_is_reported_to_the_owner():
    red = RedMain()
    assert red.twice_halt() is None and not red.owes_attention()

    red.reverted_twice((3, 4), "ci / test")

    assert red.owes_attention()
    assert red.twice_halt() == (
        "NEEDS_HUMAN: #3 was reverted twice: `ci / test`; #4 was reverted twice: `ci / test`"
    )


def test_main_going_green_forgets_its_fixes_but_not_what_was_reverted_or_sent_to_the_owner():
    red = RedMain()
    red.fixing(50, (60,))
    red.fix_merged(60, 0.0)
    red.settle(3600.0, 3600)
    red.needs("why")
    red.reverted_by("PR #50 by PR #60")
    red.reverted_twice((3,), "ci / test")

    red.green()

    assert (red.is_fixing(50), red.any_still_red(), red.why_stopped()) == (False, False, [])
    assert list(red.unseen_fixes()) == []
    assert red.settle(7200.0, 3600) is False
    assert not red.any_still_red()
    assert red.twice_halt() == "NEEDS_HUMAN: #3 was reverted twice: `ci / test`"
    assert red.reverted_lines() == ["Reverted or fixed forward:", "- PR #50 by PR #60"]


def test_a_blamed_pr_is_fixed_once_and_with_nothing_reverted_nothing_is_reported():
    red = RedMain()
    assert red.reverted_lines() == []

    red.fixing(50, ())

    assert (red.is_fixing(50), red.is_fixing(51), red.owes_attention()) == (True, False, True)
