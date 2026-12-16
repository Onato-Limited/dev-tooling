import pytest

from devtool.gh import GitHubError
from devtool.inbox import Check, Inbox, Listed, Pull, Response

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
    def __init__(self, body=BRIEF, fails=None, listed=(), checks=()):
        self.body = body
        self.fails = fails
        self.listed = list(listed)
        self.checks = tuple(checks)
        self.approved = []
        self.comments = []

    def pull(self, number):
        if self.fails:
            raise GitHubError(self.fails)
        return Pull("Sessions <per device>", URL, self.body, self.checks)

    def open_pulls(self):
        if self.fails:
            raise GitHubError(self.fails)
        return self.listed

    def approve(self, number):
        self.pull(number)
        self.approved.append(number)

    def comment(self, number, text):
        self.comments.append((number, text))

    def open_proposals(self):
        return []


def inbox(github=None):
    return Inbox({"owner/repo": github or FakeGitHub()}, TOKEN)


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

    assert "\n<p>This PR has no brief.</p>\n" in body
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


def test_a_prs_page_shows_each_checks_state_linked_to_its_run():
    checks = [
        Check("lint", "success", "https://ci.example/1"),
        Check("claude / review", "in_progress", "https://ci.example/2?a=1&b=<2>"),
    ]

    body = inbox(FakeGitHub(checks=checks)).get(PATH).body

    assert (
        '<ul class="checks"><li><a href="https://ci.example/1">lint</a>: success</li>'
        '<li><a href="https://ci.example/2?a=1&amp;b=&lt;2&gt;">claude / review</a>: in_progress'
        "</li></ul>"
    ) in body


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", " javascript:alert(1)", "data:text/html,x", "/relative", ""]
)
def test_a_check_whose_url_isnt_http_is_shown_unlinked(url):
    checks = [Check("lint", "failure", url), Check("plain", "success", "http://ci.example/3")]

    body = inbox(FakeGitHub(checks=checks)).get(PATH).body

    assert (
        '<ul class="checks"><li>lint: failure</li>'
        '<li><a href="http://ci.example/3">plain</a>: success</li></ul>'
    ) in body


def test_a_pr_with_no_checks_says_so():
    assert "<p>No checks have run.</p>" in inbox().get(PATH).body


PASSING = "<p>Every check passes now. The note below is from when the loop stopped, so part of it may already be done.</p>"  # noqa: E501


def test_with_a_brief_and_every_check_passed_or_skipped_the_page_says_so_above_the_brief():
    checks = [Check("lint", "success", ""), Check("size", "skipped", "")]

    body = inbox(FakeGitHub(checks=checks)).get(PATH).body

    assert PASSING in body
    assert body.index(PASSING) < body.index("<h2>Why this needs you</h2>")


@pytest.mark.parametrize("state", ["failure", "in_progress", "cancelled", "pending"])
def test_with_a_check_not_passed_the_page_doesnt_say_every_check_passes(state):
    checks = [Check("lint", "success", ""), Check("review", state, "")]

    assert PASSING not in inbox(FakeGitHub(checks=checks)).get(PATH).body


def test_without_a_brief_or_without_checks_the_page_doesnt_say_every_check_passes():
    passed = [Check("lint", "success", "")]

    assert PASSING not in inbox(FakeGitHub(body=None, checks=passed)).get(PATH).body
    assert PASSING not in inbox(FakeGitHub(checks=())).get(PATH).body


def why(text):
    return BRIEF.replace("`size` fails: 520 lines.", text)


def test_the_list_shows_each_pr_that_needs_the_owner_with_why_linked_to_its_page():
    listed = [
        Listed(40, "Sessions <per device>", BRIEF),
        Listed(41, "Done already", why("Nothing yet.")),
        Listed(42, "No brief", None),
        Listed(43, "Tokens", why("Which <store>?")),
    ]

    page = inbox(FakeGitHub(listed=listed)).get("/")

    assert page.status == 200
    assert (
        '<li><a href="/owner/repo/pull/40">Sessions &lt;per device&gt;</a>: '
        "`size` fails: 520 lines.</li>\n"
        '<li><a href="/owner/repo/pull/43">Tokens</a>: Which &lt;store&gt;?</li>'
    ) in page.body
    assert "pull/41" not in page.body and "pull/42" not in page.body


@pytest.mark.parametrize("nothing", ["Nothing yet.", "Nothing yet", "nothing YET.\n"])
def test_a_brief_whose_why_is_nothing_yet_is_not_listed(nothing):
    page = inbox(FakeGitHub(listed=[Listed(41, "Done", why(nothing))])).get("/")

    assert "pull/41" not in page.body
    assert "<p>Nothing needs you.</p>" in page.body


def test_a_brief_without_a_why_section_is_listed_so_it_isnt_missed():
    listed = [Listed(44, "Odd", "<!-- devtool:brief -->\n## Summary\nNo why.\n")]

    body = inbox(FakeGitHub(listed=listed)).get("/").body

    assert '<li><a href="/owner/repo/pull/44">Odd</a>: </li>' in body


OTHER_PATHS = ["/other/repo/pull/40", "/owner/repo/pull/x", PATH + "/files"]
# A number past the 10-digit bound, one too long for int(), and digits that aren't ASCII.
OTHER_PATHS += ["/owner/repo/pull/" + "4" * n for n in (11, 5000)] + ["/owner/repo/pull/４０"]


@pytest.mark.parametrize("path", OTHER_PATHS)
def test_any_other_path_is_not_found(path):
    github = FakeGitHub()

    assert inbox(github).get(path).status == 404
    assert inbox(github).post(path, {"token": TOKEN, "action": "approve"}).status == 404
    assert github.approved == []


def test_a_post_to_the_list_is_not_found():
    github = FakeGitHub()

    assert inbox(github).post("/", {"token": TOKEN, "action": "approve"}).status == 404
    assert github.approved == []


def test_a_github_error_is_shown_not_raised():
    github = FakeGitHub(fails="gh pr view 40: no pull requests found <for 40>")

    for answer in (
        inbox(github).get(PATH),
        inbox(github).post(PATH, {"token": TOKEN, "action": "approve"}),
    ):
        assert answer.status == 502
        assert "gh pr view 40: no pull requests found &lt;for 40&gt;" in answer.body


def test_an_inbox_is_not_built_with_an_empty_token():
    with pytest.raises(ValueError, match="^the page's token is empty: .* pass$"):
        Inbox({"owner/repo": FakeGitHub()}, "")


def two_repos(first=None, second=None):
    first, second = first or FakeGitHub(), second or FakeGitHub()
    return Inbox({"owner/repo": first, "owner/other": second}, TOKEN), first, second


def test_each_served_repos_page_acts_through_that_repos_github():
    page, first, second = two_repos()

    assert page.get("/owner/other/pull/41").status == 200
    page.post("/owner/other/pull/41", {"token": TOKEN, "action": "approve"})
    page.post(PATH, {"token": TOKEN, "comment": "Use Postgres."})

    assert (first.approved, second.approved) == ([], [41])
    assert (first.comments, second.comments) == ([(40, "Use Postgres.")], [])
    assert page.get("/someone/else/pull/40").status == 404


def test_the_list_shows_each_served_repos_waiting_prs_under_its_name():
    page, _, _ = two_repos(
        FakeGitHub(listed=[Listed(40, "Sessions", BRIEF)]),
        FakeGitHub(listed=[Listed(7, "Tokens", why("Which store?"))]),
    )

    body = page.get("/").body

    assert (
        "<h2>owner/repo</h2>\n<ul>\n"
        '<li><a href="/owner/repo/pull/40">Sessions</a>: `size` fails: 520 lines.</li>\n</ul>\n'
        "<h2>owner/other</h2>\n<ul>\n"
        '<li><a href="/owner/other/pull/7">Tokens</a>: Which store?</li>\n</ul>'
    ) in body
    assert "Nothing needs you." not in body


def test_a_repo_with_nothing_waiting_has_no_section():
    page, _, _ = two_repos(FakeGitHub(listed=[Listed(40, "Sessions", BRIEF)]))

    body = page.get("/").body

    assert "<h2>owner/repo</h2>" in body and "owner/other" not in body


def test_one_repos_github_error_shows_in_its_section_and_the_others_still_list():
    page, _, _ = two_repos(
        FakeGitHub(fails="gh api graphql: <rate limited>"),
        FakeGitHub(listed=[Listed(7, "Tokens", why("Which store?"))]),
    )

    answer = page.get("/")

    assert answer.status == 200
    assert (
        "<h2>owner/repo</h2>\n<p>GitHub said no: gh api graphql: &lt;rate limited&gt;</p>"
        in answer.body
    )
    assert '<a href="/owner/other/pull/7">Tokens</a>' in answer.body


def ran(state):
    return Check("ci", state, "https://ci.example/ci")


def test_a_pr_that_needs_the_owner_with_every_check_complete_is_listed():
    checks = (ran("success"), Check("lint", "failure", ""))
    page = inbox(FakeGitHub(listed=[Listed(40, "Sessions", BRIEF, checks)])).get("/")

    assert 'href="/owner/repo/pull/40"' in page.body


@pytest.mark.parametrize(
    "state", ["in_progress", "queued", "pending", "waiting", "requested", "expected"]
)
def test_a_pr_with_a_check_not_yet_complete_is_not_listed(state):
    listed = [Listed(40, "Sessions", BRIEF, (ran("success"), Check("ios", state, "")))]
    page = inbox(FakeGitHub(listed=listed)).get("/")

    assert "pull/40" not in page.body
    assert "<p>Nothing needs you.</p>" in page.body


def test_a_repo_whose_waiting_prs_all_have_running_checks_has_no_section():
    page, _, _ = two_repos(
        FakeGitHub(listed=[Listed(40, "Sessions", BRIEF, (ran("in_progress"),))]),
        FakeGitHub(listed=[Listed(7, "Tokens", why("Which store?"))]),
    )

    body = page.get("/").body

    assert "<h2>owner/repo</h2>" not in body
    assert '<h2>owner/other</h2>\n<ul>\n<li><a href="/owner/other/pull/7">' in body


def test_a_prs_page_links_back_to_the_list_first():
    body = inbox().get(PATH).body

    assert '<body>\n<p><a href="/">← What needs you</a></p>\n<h1>' in body


def test_a_prs_comment_form_is_whole():
    body = inbox().get(PATH).body

    assert (
        f'<form method="post" action="{PATH}">\n'
        f'<input type="hidden" name="token" value="{TOKEN}">\n'
        '<textarea name="comment" rows="5" placeholder="Ask or answer"></textarea>\n'
        "<button>Send</button>\n</form>\n</body>"
    ) in body


def test_a_post_with_no_token_field_is_refused_whatever_the_pages_token():
    github = FakeGitHub()

    answer = Inbox({"owner/repo": github}, "XXXX").post(PATH, {"action": "approve"})

    assert answer.status == 403 and github.approved == []
