from ralph_fakes import Clock, FakeDevices, FakeGitHub, FakeSession

from devtool.ralph import MERGE_TIMEOUT, RED_MAIN, PullRequest, RedCheck, Stop, _Loop, joined


def test_the_reasons_to_stop_are_joined_in_order_leaving_out_those_that_dont_hold():
    assert joined("main is red", "auto-merge still pending") == Stop(
        "main is red; auto-merge still pending"
    )
    assert joined(None, "main is red") == Stop("main is red")


def test_main_green_at_the_second_read_leaves_only_the_pending_prs_in_the_headline():
    """main is red when `step` reads it, then green when a fix it stayed red after makes the
    loop read it again, with another fix PR still open after the hour."""
    github = FakeGitHub([])
    clock = Clock()
    clock.now = 10_000.0
    loop = _Loop(
        2, github, FakeSession(github, {}), lambda _: None, clock, clock.sleep, 10, False,
        FakeDevices(), lambda _: None,
    )  # fmt: skip
    loop.red.fixing(40, (70, 71))
    loop.red.fix_merged(71, clock.now - MERGE_TIMEOUT)
    github.prs[70] = PullRequest(number=70)
    loop.pending = {70: None}
    loop.waiting_since = clock.now - MERGE_TIMEOUT
    reads = iter([[RedCheck("lint", "https://run/5", 40)], []])
    github.red_checks = lambda: next(reads)

    stop = loop.wind_down(f"{RED_MAIN}: lint")

    assert stop == Stop("auto-merge still pending after 60 minutes: PR #70")
