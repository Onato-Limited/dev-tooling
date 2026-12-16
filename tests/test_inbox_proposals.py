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
            "<p>It is labelled plan-approved. The loop takes it only if you added that.</p>",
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

    answer = inbox(github).post(ISSUE, {"token": TOKEN})

    assert answer.status == 303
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
        "a proposal&#x27;s /&lt;owner&gt;/&lt;repo&gt;/issues/&lt;n&gt;, "
        "and a loop&#x27;s /&lt;owner&gt;/&lt;repo&gt;/loop/&lt;milestone&gt;."
    )
    assert f"<p>{text}</p>" in answer.body


@pytest.mark.parametrize(
    ("form", "approved"), [({"action": "decline"}, []), ({"action": "approve"}, [40])]
)
def test_a_post_to_a_prs_page_never_reaches_the_issue_actions(form, approved):
    github = Proposals()

    answer = inbox(github).post("/owner/repo/pull/40", {"token": TOKEN, **form})

    assert answer.status == 303
    assert (github.accepted, github.declined, github.issue_comments) == ([], [], [])
    assert github.approved == approved


def test_a_post_to_a_proposed_prs_issue_page_goes_to_its_pr_page_and_acts_on_nothing():
    github = Proposals(Proposal("T", URL, "b", is_pull=True))

    answer = inbox(github).post(ISSUE, {"token": TOKEN, "action": "decline"})

    assert (answer.status, answer.location) == (303, "/owner/repo/pull/65")
    assert (github.accepted, github.declined, github.issue_comments) == ([], [], [])
    assert github.asked == [65]


def test_a_pr_proposed_in_a_repo_named_issues_is_sent_to_its_pr_page():
    pull = Proposal("T", URL, "b", is_pull=True)
    pages = Inbox({"owner/issues": Proposals(pull)}, TOKEN)

    shown = pages.get("/owner/issues/issues/65")
    posted = pages.post("/owner/issues/issues/65", {"token": TOKEN, "action": "decline"})

    assert shown.location == posted.location == "/owner/issues/pull/65"
