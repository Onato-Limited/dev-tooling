import pytest
from test_inbox import BRIEF, TOKEN, FakeGitHub

from devtool.gh import GitHubError
from devtool.inbox import Inbox, Listed, Proposal, document

ISSUE = "/owner/repo/issues/65"
URL = "https://github.com/owner/repo/issues/65"
PROPOSAL = Proposal(
    title="Loosen <size> for lockfiles",
    url=URL,
    body="The gate counts uv.lock & fails.",
    comments=(("the-agent[bot]", "Evidence: <three> PRs."),),
)


class Proposals(FakeGitHub):
    def __init__(self, proposal=PROPOSAL, proposed=(), **kwargs):
        super().__init__(**kwargs)
        self.proposal_ = proposal
        self.proposed = list(proposed)
        self.accepted, self.declined, self.issue_comments = [], [], []
        self.asked = []

    def proposal(self, number):
        self.asked.append(number)
        if self.fails:
            raise GitHubError(self.fails)
        return self.proposal_

    def open_proposals(self):
        return self.proposed

    def accept(self, number):
        self.accepted.append(number)

    def decline(self, number):
        self.declined.append(number)

    def comment_issue(self, number, text):
        self.issue_comments.append((number, text))


def inbox(github):
    return Inbox({"owner/repo": github}, TOKEN)


def test_a_proposals_page_shows_it_escaped_with_its_comments_and_a_way_back():
    page = inbox(Proposals()).get(ISSUE)

    assert page.status == 200
    assert page.body.count('<p><a href="/">← What needs you</a></p>') == 1
    assert "<h1>Loosen &lt;size&gt; for lockfiles</h1>" in page.body
    assert f'<a href="{URL}">Issue #65 on GitHub</a>' in page.body
    assert "<pre>The gate counts uv.lock &amp; fails.</pre>" in page.body
    assert "<h2>the-agent[bot]</h2>\n<pre>Evidence: &lt;three&gt; PRs.</pre>" in page.body


def test_a_proposals_page_offers_approve_decline_and_a_comment_each_with_the_token():
    body = inbox(Proposals()).get(ISSUE).body

    token = f'<input type="hidden" name="token" value="{TOKEN}">'
    form = f'<form method="post" action="{ISSUE}">\n{token}'
    assert (
        f'{form}\n<button name="action" value="approve">Approve: the loop builds it</button>'
        in (body)
    )
    assert f'{form}\n<button name="action" value="decline">Decline: close it</button>' in body
    assert f'{form}\n<textarea name="comment"' in body


@pytest.mark.parametrize(
    ("form", "accepted", "declined", "said"),
    [
        ({"action": "approve"}, [65], [], []),
        ({"action": "decline"}, [], [65], []),
        ({"comment": " Why now? "}, [], [], [(65, "Why now?")]),
        ({"comment": "  "}, [], [], []),
    ],
    ids=["approve", "decline", "comment", "empty"],
)
def test_a_proposals_buttons_act_then_return_to_its_page(form, accepted, declined, said):
    github = Proposals()

    answer = inbox(github).post(ISSUE, {"token": TOKEN, **form})

    assert (answer.status, answer.location) == (303, ISSUE)
    assert (github.accepted, github.declined, github.issue_comments) == (accepted, declined, said)
    assert github.approved == [] and github.comments == []


def test_a_proposal_post_without_the_token_does_nothing():
    github = Proposals()

    assert inbox(github).post(ISSUE, {"token": "old", "action": "approve"}).status == 403
    assert github.accepted == []


@pytest.mark.parametrize(
    ("proposal", "note"),
    [
        (Proposal("T", URL, "b", state="closed"), "<p>This proposal is closed.</p>"),
        (
            Proposal("T", URL, "b", approved=True),
            "<p>You approved it.</p>",
        ),
    ],
)
def test_a_decided_proposal_says_so_and_offers_no_buttons(proposal, note):
    body = inbox(Proposals(proposal)).get(ISSUE).body

    assert note in body
    assert 'value="approve"' not in body and 'value="decline"' not in body
    assert '<textarea name="comment"' in body


def test_a_pr_proposed_is_sent_to_its_pr_page():
    answer = inbox(Proposals(Proposal("T", URL, "b", is_pull=True))).get(ISSUE)

    assert (answer.status, answer.location) == (303, "/owner/repo/pull/65")


def test_the_list_shows_open_proposals_after_waiting_prs():
    github = Proposals(listed=[Listed(40, "Sessions", BRIEF)], proposed=[(65, "Loosen <size>")])

    body = inbox(github).get("/").body

    assert (
        "<h2>owner/repo</h2>\n<ul>\n"
        '<li><a href="/owner/repo/pull/40">Sessions</a>: `size` fails: 520 lines.</li>\n'
        '<li><a href="/owner/repo/issues/65">Loosen &lt;size&gt;</a>: proposed by the improver'
        "</li>\n</ul>"
    ) in body


def test_a_repo_with_only_a_proposal_has_a_section():
    body = inbox(Proposals(proposed=[(65, "Loosen size")])).get("/").body

    assert '<a href="/owner/repo/issues/65">' in body and "Nothing needs you." not in body


def test_a_proposals_github_error_is_shown_not_raised():
    answer = inbox(Proposals(fails="HTTP 502")).get(ISSUE)

    assert answer.status == 502
    assert "GitHub said no: HTTP 502" in answer.body


def form(field):
    token = f'<input type="hidden" name="token" value="{TOKEN}">'
    return f'<form method="post" action="{ISSUE}">\n{token}\n{field}\n</form>'


COMMENT = form(
    '<textarea name="comment" rows="5" placeholder="Ask or answer"></textarea>\n'
    "<button>Send</button>"
)
HEAD = (
    '<p><a href="/">← What needs you</a></p>\n<h1>T</h1>\n'
    f'<p><a href="{URL}">Issue #65 on GitHub</a></p>\n<pre>b</pre>\n'
)


@pytest.mark.parametrize(
    ("proposal", "middle"),
    [
        (
            Proposal("T", URL, "b"),
            form('<button name="action" value="approve">Approve: the loop builds it</button>')
            + "\n"
            + form('<button name="action" value="decline">Decline: close it</button>'),
        ),
        (Proposal("T", URL, "b", state="closed"), "<p>This proposal is closed.</p>"),
        (
            Proposal("T", URL, "b", approved=True),
            "<p>You approved it.</p>",
        ),
    ],
    ids=["open", "closed", "approved"],
)
def test_a_proposals_whole_page(proposal, middle):
    github = Proposals(proposal)

    body = inbox(github).get(ISSUE).body

    assert body == document("T", HEAD + middle + "\n" + COMMENT)
    assert github.asked == [65]


def test_a_post_with_neither_an_action_nor_text_does_nothing():
    github = Proposals()

    inbox(github).post(ISSUE, {"token": TOKEN})

    assert (github.accepted, github.declined, github.issue_comments) == ([], [], [])


def test_each_proposal_is_its_own_list_item():
    github = Proposals(proposed=[(65, "A"), (66, "B")])

    body = inbox(github).get("/").body

    assert (
        '<ul>\n<li><a href="/owner/repo/issues/65">A</a>: proposed by the improver</li>\n'
        '<li><a href="/owner/repo/issues/66">B</a>: proposed by the improver</li>\n</ul>'
    ) in body


def test_an_unknown_page_says_where_pages_are():
    answer = inbox(Proposals()).get("/owner/repo/wiki/1")

    assert answer.status == 404
    text = (
        "There is no page here. A PR&#x27;s page is /&lt;owner&gt;/&lt;repo&gt;/pull/&lt;n&gt;, "
        "and a proposal&#x27;s /&lt;owner&gt;/&lt;repo&gt;/issues/&lt;n&gt;."
    )
    assert f"<p>{text}</p>" in answer.body
