import pytest

from devtool import brief
from devtool.inbox import Inbox, Pull, Response
from devtool.ralph import GitHubError

BRIEF = """<!-- devtool:brief -->
## Why this needs you
`size` fails: 520 lines.

## Summary
Moves <session> rows to one per device.

## Changes
- Storage: a new table.

## Risk
Low & covered by a round-trip test.

## Use cases
Signing in on a second phone no longer signs out the first.
"""
PATH = "/owner/repo/pull/40"
URL = "https://github.com/owner/repo/pull/40"
TOKEN = "page-token"


class FakeGitHub:
    def __init__(self, body=BRIEF, fails=None):
        self.body = body
        self.fails = fails
        self.approved = []
        self.comments = []

    def pull(self, number):
        if self.fails:
            raise GitHubError(self.fails)
        return Pull("Sessions <per device>", URL, self.body)

    def approve(self, number):
        self.pull(number)
        self.approved.append(number)

    def comment(self, number, text):
        self.comments.append((number, text))


def inbox(github=None):
    return Inbox("owner/repo", github or FakeGitHub(), TOKEN)


def test_a_prs_page_shows_its_title_its_link_and_each_section_of_its_brief_escaped():
    page = inbox().get(PATH)

    assert page.status == 200
    assert "<h1>Sessions &lt;per device&gt;</h1>" in page.body
    assert f'<a href="{URL}">PR #40 on GitHub</a>' in page.body
    for heading, text in [
        ("Why this needs you", "`size` fails: 520 lines."),
        ("Summary", "Moves &lt;session&gt; rows to one per device."),
        ("Changes", "- Storage: a new table."),
        ("Risk", "Low &amp; covered by a round-trip test."),
        ("Use cases", "Signing in on a second phone no longer signs out the first."),
    ]:
        assert f"<h2>{heading}</h2>\n<pre>{text}</pre>" in page.body
    assert "<session>" not in page.body


def test_a_page_has_an_approve_button_and_a_text_field_each_with_the_token():
    body = inbox().get(PATH).body

    assert body.count(f'<form method="post" action="{PATH}">') == 2
    assert body.count(f'<input type="hidden" name="token" value="{TOKEN}">') == 2
    assert '<button name="action" value="approve">Approve</button>' in body
    assert '<textarea name="comment"' in body


def test_a_briefs_problems_are_listed():
    body = inbox(FakeGitHub(BRIEF.replace("## Risk\n", "") + "## Summary\nAgain.\n")).get(PATH).body

    assert (
        "<ul><li>The brief has two `## Summary` sections. Keep one.</li>"
        "<li>The brief has no `## Risk` section. Its sections are, in order: "
        "`## Why this needs you`, `## Summary`, `## Changes`, `## Risk`, `## Use cases`.</li></ul>"
    ) in body
    assert "<ul></ul>" in inbox().get(PATH).body


def test_a_pr_without_a_brief_says_so_and_still_offers_the_text_field():
    body = inbox(FakeGitHub(body=None)).get(PATH).body

    assert "This PR has no brief." in body
    assert "<h2>" not in body
    assert '<textarea name="comment"' in body


def test_approve_posts_an_approving_review_then_redirects_to_the_page():
    github = FakeGitHub()

    answer = inbox(github).post(PATH, {"token": TOKEN, "action": "approve"})

    assert answer == Response(303, location=PATH)
    assert (github.approved, github.comments) == ([40], [])


def test_the_text_field_posts_its_text_as_a_comment():
    github = FakeGitHub()

    answer = inbox(github).post(PATH, {"token": TOKEN, "comment": "  Use Postgres.\n"})

    assert answer == Response(303, location=PATH)
    assert (github.approved, github.comments) == ([], [(40, "Use Postgres.")])


def test_an_empty_text_field_posts_nothing():
    github = FakeGitHub()

    answer = inbox(github).post(PATH, {"token": TOKEN, "comment": " \n"})

    assert answer == Response(303, location=PATH)
    assert (github.approved, github.comments) == ([], [])


@pytest.mark.parametrize(
    "form", [{"action": "approve"}, {"token": "guess", "comment": "Hi"}, {"token": "gäss"}]
)
def test_a_post_without_the_pages_token_is_refused_and_posts_nothing(form):
    github = FakeGitHub()

    answer = inbox(github).post(PATH, form)

    assert answer.status == 403
    assert "Open the page again and retry" in answer.body
    assert (github.approved, github.comments) == ([], [])


@pytest.mark.parametrize(
    "path", ["/", "/other/repo/pull/40", "/owner/repo/pull/x", PATH + "/files"]
)
def test_any_other_path_is_not_found(path):
    github = FakeGitHub()

    assert inbox(github).get(path).status == 404
    assert inbox(github).post(path, {"token": TOKEN, "action": "approve"}).status == 404
    assert github.approved == []


def test_a_github_error_is_shown_not_raised():
    github = FakeGitHub(fails="gh pr view 40: no pull requests found <for 40>")

    for answer in (
        inbox(github).get(PATH),
        inbox(github).post(PATH, {"token": TOKEN, "action": "approve"}),
    ):
        assert answer.status == 502
        assert "gh pr view 40: no pull requests found &lt;for 40&gt;" in answer.body


BY_BOT = {"id": 12, "body": BRIEF, "user": {"login": "the-app[bot]"}}


def test_the_brief_is_the_first_marker_comment_from_the_bot_or_the_owner():
    stranger = {**BY_BOT, "id": 11, "user": {"login": "a-stranger"}}
    ghost = {**BY_BOT, "id": 10, "user": None}
    retro = {"id": 9, "body": "## Retro notes", "user": {"login": "the-app[bot]"}}

    comments = [retro, ghost, stranger, BY_BOT, {**BY_BOT, "id": 13}]

    assert brief.find(comments, "The-App[bot]", "the-owner") == BY_BOT
    assert brief.find([stranger, {**BY_BOT, "user": {"login": "The-Owner"}}], "x", "the-owner")
    assert brief.find([retro, ghost, stranger], "the-app[bot]", "the-owner") is None
