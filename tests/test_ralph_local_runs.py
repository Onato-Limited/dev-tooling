from devtool.ralph_local_runs import LocalRuns

EVERY = 600


def test_a_head_never_run_is_due_a_run():
    assert LocalRuns().due(7, "abc", full=True, now=0.0, every=EVERY)


def test_a_head_run_in_full_is_not_built_again():
    runs = LocalRuns()
    runs.ran(7, "abc", 0.0)

    assert not runs.due(7, "abc", full=True, now=10_000.0, every=EVERY)
    assert runs.due(7, "def", full=True, now=0.0, every=EVERY)
    assert runs.due(8, "abc", full=True, now=0.0, every=EVERY)


def test_a_green_head_gets_the_merge_step_again_once_the_interval_has_passed():
    runs = LocalRuns()
    runs.ran(7, "abc", 100.0)

    assert not runs.due(7, "abc", full=False, now=100.0 + EVERY - 1, every=EVERY)
    assert runs.due(7, "abc", full=False, now=100.0 + EVERY, every=EVERY)


def test_a_pr_sent_back_is_known_by_the_head_that_failed():
    runs = LocalRuns()
    assert not runs.was_sent_back(7, "abc")

    runs.send_back(7, "abc")

    assert runs.was_sent_back(7, "abc")
    assert not runs.was_sent_back(7, "def")
    assert not runs.was_sent_back(8, "abc")
