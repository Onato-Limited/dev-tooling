from ralph_fakes import Clock, FakeDevices, FakeGitHub, FakeSession

from devtool.ralph import Improvement, Issue, PullRequest, _Loop


def test_the_stop_message_lists_every_section_with_each_entry():
    # Built directly: reaching every section at once through `run` would take a whole scenario
    # per section, and this test is about how the message lays each one out.
    github = FakeGitHub([Issue(5, "Todo"), Issue(6, "Blocked")], blocked_by={6: [5]})
    for number in (50, 51):
        github.prs[number] = PullRequest(number=number, has_retro_notes=False)
    clock = Clock()
    loop = _Loop(
        2,
        github,
        FakeSession(github, {}),
        lambda _: None,
        clock,
        clock.sleep,
        10,
        False,
        FakeDevices(),
        lambda _: None,
    )
    loop.opened = [50, 51]
    loop.stuck = {1: "CI failed", 2: "no PR"}
    loop.improvements = [
        Improvement(prs=(80,), proposals=(90,), needs_human="h1", left_in_place="w1"),
        Improvement(prs=(81,), proposals=(91,), needs_human="h2", left_in_place="w2"),
    ]
    loop.red.reverted = ["PR #40 by PR #70", "PR #41 by PR #71"]
    loop.fixed = [8, 9]
    loop.left_in_place = {3: "dirty", 4: "busy"}
    loop.left_running = {3: "booted", 4: "in use"}
    loop.errors_while_running = ["e1", "e2"]
    loop.not_brought_up_to_date = ["u1", "u2"]
    loop.held_by_threads = ["t1", "t2"]
    loop.review_requests_failed = ["r1", "r2"]
    loop.approvals.handed_over = [62, 63, 66, 67]
    loop.approvals.unapproved = [60, 61, 62, 63]
    loop.answers.unanswered = [64, 65]
    loop.approvals.unsettled = [68, 69, 66, 67]

    assert loop.stop_message("it stopped").split("\n") == [
        "Ralph loop stopped: it stopped.",
        "Open:",
        "- #5 Todo",
        "- #6 Blocked, blocked by #5",
        "Moved to In review:",
        "- #1: CI failed",
        "- #2: no PR",
        "Missing retro notes: PR #50, PR #51",
        "Reverted or fixed forward:",
        "- PR #40 by PR #70",
        "- PR #41 by PR #71",
        "Moved to Done (closed, but the board had not moved them): #8, #9",
        "Worktrees left in place:",
        "- #3: dirty",
        "- #4: busy",
        "Devices left running:",
        "- #3: booted",
        "- #4: in use",
        "GitHub errors while a session ran:",
        "- e1",
        "- e2",
        "Not brought up to date:",
        "- u1",
        "- u2",
        "Held by review threads:",
        "- t1",
        "- t2",
        "Your review couldn't be requested:",
        "- r1",
        "- r2",
        "Still without your approval: PR #60, PR #61. Once you approve it, move the issue back "
        "to Todo.",
        "Still without your approval: PR #62, PR #63, the improver's. Once you approve it, it "
        "merges.",
        "Still without your answer: PR #64, PR #65. Comment on it, and the loop's next start "
        "resumes its session.",
        "Approved, but its checks hadn't settled when the wait ran out: PR #68, PR #69. Move "
        "the issue back to Todo, and its session fixes or re-runs them.",
        "Approved, but its checks hadn't settled when the wait ran out: PR #66, PR #67, the "
        "improver's. Once they pass, it merges.",
        "Improver PRs: PR #80, PR #81",
        "Improver proposals: #90, #91",
        "Improver needs you: h1",
        "Improver needs you: h2",
        "Improver worktree left in place: w1",
        "Improver worktree left in place: w2",
    ]
