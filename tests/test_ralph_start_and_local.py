from ralph_fakes import FakeDevices, FakeGitHub, FakeSession
from test_ralph_approval import a_loop
from test_ralph_loop import merged_run

from devtool.ralph import LOCAL_MERGE_EVERY, TODO, Issue, PullRequest, dry_run

# Built directly: each test is one of the loop's steps, checked for exactly what it says or keeps.


def test_a_dry_run_with_workflows_off_and_nothing_to_take_says_both_and_names_each_workflow():
    github = FakeGitHub([Issue(5, "Blocked")], blocked_by={5: [4]})
    github.workflows = {"Auto-add to project": True}

    lines = dry_run(2, github).splitlines()

    assert lines[0] == (
        "Board workflows are off: Item closed, Pull request merged. "
        "Turn them on in the project's Workflows settings."
    )
    assert lines[1] == "Nothing to take. Open:"


def test_a_start_with_nothing_to_take_says_so():
    said = []
    loop = a_loop(FakeGitHub([]), said)

    loop.say_start([Issue(5, "Blocked")], None)

    assert said == ["Ralph loop on #2: 1 issue to go, none to take now"]


def test_a_failed_audit_with_none_stuck_is_named_and_so_is_each_violation():
    github = FakeGitHub([])
    github.audit_failed = "https://github.com/owner/repo/actions/runs/9"
    github.violations = [12, 13]
    loop = a_loop(github)

    hold = loop.audit_hold()

    assert hold == (
        "main's latest audit failed: https://github.com/owner/repo/actions/runs/9. The loop "
        "starts again once main's newest audit run is green (the next merged PR's, or a re-run "
        "of this one); policy-violation issue #12, #13 is open. Close it once it's dealt with"
    )


def test_a_device_whose_issue_is_open_does_not_stop_a_later_closed_ones_being_pruned():
    github = FakeGitHub([Issue(5, "In progress"), Issue(6, "Done", is_open=False)])
    loop = a_loop(github)
    loop.devices = FakeDevices([5, 6])

    loop.prune_devices()

    assert loop.devices.pruned == [6]


def local_pr(**fields):
    return PullRequest(number=50, head="abcdef1234", **fields)


def test_a_first_local_run_says_so_with_the_heads_short_sha():
    said, runs = [], []
    loop = a_loop(FakeGitHub([]), said)

    loop.run_locally(lambda *args: runs.append(args), local_pr())

    assert runs == [(50, False)]
    assert said == ["PR #50: running local-ci at abcdef1"]


def test_a_head_with_no_local_results_is_run_even_when_it_is_empty():
    runs = []
    loop = a_loop(FakeGitHub([]))

    loop.run_locally(lambda *args: runs.append(args), PullRequest(number=50, head=""))

    assert runs == [(50, False)]


def test_a_green_head_retries_only_the_merge_quietly_once_the_interval_has_passed():
    said, runs = [], []
    loop = a_loop(FakeGitHub([]), said)
    loop.local_runs.last_run = {50: ("abcdef1234", 0.0)}
    loop.clock.now = LOCAL_MERGE_EVERY - 1
    green = local_pr(local_passed=True)

    loop.run_locally(lambda *args: runs.append(args), green)
    assert runs == []
    loop.clock.now = LOCAL_MERGE_EVERY
    loop.run_locally(lambda *args: runs.append(args), green)

    assert runs == [(50, True)]
    assert said == []


def test_a_worktree_kept_for_the_same_reason_is_said_once_and_a_new_reason_again():
    said = []
    github = FakeGitHub([])
    loop = a_loop(github, said)
    loop.session = FakeSession(github, {})
    loop.session.in_use = lambda issue: loop.reasons.pop(0)
    loop.reasons = ["busy", "busy", "dirty"]

    for _ in range(3):
        assert loop.remove_worktree(5) is False

    assert said == ["Left #5's worktree in place: busy", "Left #5's worktree in place: dirty"]


def test_an_unplaced_sub_issue_is_returned_in_todo():
    loop = a_loop(FakeGitHub([Issue(5, "No status")]))

    assert loop.take_up_unplaced([Issue(5, "No status")]) == [Issue(5, TODO)]


def test_working_an_issue_drops_only_its_own_approval_and_answer_waits():
    github = FakeGitHub([Issue(5, TODO), Issue(6, "In review")])
    loop = a_loop(github)
    loop.session = FakeSession(github, {5: merged_run(52)})
    loop.approvals.awaiting = {50: 5, 60: 6}
    loop.answers.asked = {51: 5, 61: 6}

    loop.work(Issue(5, TODO))

    assert loop.approvals.awaiting == {60: 6}
    assert loop.answers.asked == {61: 6}
