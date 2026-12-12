from ralph_fakes import Clock, FakeDevices, FakeGitHub, FakeSession

from devtool.ralph import PullRequest, _Loop


def test_the_stop_message_lists_every_section_with_each_entry():
    github = FakeGitHub([])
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
    loop.reverted = ["PR #40 by PR #70", "PR #41 by PR #71"]
    loop.fixed = [8, 9]
    loop.left_in_place = {3: "dirty", 4: "busy"}
    loop.left_running = {3: "booted", 4: "in use"}
    loop.errors_while_running = ["e1", "e2"]
    loop.not_brought_up_to_date = ["u1", "u2"]
    loop.held_by_threads = ["t1", "t2"]
    loop.review_requests_failed = ["r1", "r2"]
    loop.handed_over = [62, 63, 66, 67]
    loop.unapproved = [60, 61, 62, 63]
    loop.unanswered = [64, 65]
    loop.unsettled = [68, 69, 66, 67]

    assert loop.stop_message("it stopped").split("\n") == [
        "Ralph loop stopped: it stopped.",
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
        "Approved, but its checks hadn't settled when the wait ran out: PR #68, PR #69. Once "
        "they pass, move the issue back to Todo.",
        "Approved, but its checks hadn't settled when the wait ran out: PR #66, PR #67, the "
        "improver's. Once they pass, it merges.",
    ]
