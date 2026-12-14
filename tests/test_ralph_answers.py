from devtool.ralph_answers import Answers


def test_an_owners_comment_on_a_watched_pr_is_answered_once():
    answers = Answers()
    answers.watch({7: 3})
    answers.ask((8,), 4)

    assert answers.candidates() == {7: 3, 8: 4}
    assert answers.first_time(101)
    assert not answers.first_time(101)


def test_an_asked_pr_counts_over_a_watched_one_for_the_same_pr():
    answers = Answers()
    answers.watch({7: 3})
    answers.ask((7,), 5)

    assert answers.candidates() == {7: 5}


def test_only_prs_whose_issue_is_still_in_review_wait_for_an_answer():
    answers = Answers()
    answers.ask((7, 8), 3)
    answers.ask((9,), 4)

    answers.keep_in_review({4})
    assert answers.candidates() == {9: 4}
    answers.forget_issue(4)
    assert not answers.any_asked()


def test_a_pr_whose_wait_runs_out_is_reported_as_unanswered_unless_told_otherwise():
    answers = Answers()
    answers.ask((7, 8), 3)
    answers.ask((9,), 4)

    answers.run_out(told=[8])

    assert (answers.any_asked(), answers.candidates()) == (False, {})
    assert answers.unanswered_lines() == [
        "Still without your answer: PR #7, PR #9. Comment on it, and the loop's next start "
        "resumes its session."
    ]


def test_nothing_unanswered_reports_nothing():
    assert Answers().unanswered_lines() == []
