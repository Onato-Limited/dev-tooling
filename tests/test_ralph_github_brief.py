import json

import pytest
from test_ralph_github import FakeGh, adapter

BRIEF = "<!-- devtool:brief -->\n## Why this needs you\nNothing yet.\n\n## Summary\nAdds a cache.\n"
BRIEF_URL = "https://github.com/owner/repo/pull/40#issuecomment-12"
PR_COMMENTS = ["api", "--paginate", "repos/owner/repo/issues/40/comments", "--jq", ".[]"]


def comment_lines(*comments):
    return "".join(json.dumps(comment) + "\n" for comment in comments)


def test_explain_writes_the_reason_into_the_prs_brief_and_gives_its_url():
    retro = {"id": 11, "body": "## Retro notes\nSlow CI.", "html_url": "https://example/11"}
    gh = FakeGh(comment_lines(retro, {"id": 12, "body": BRIEF, "html_url": BRIEF_URL}), BRIEF_URL)

    url = adapter(gh).explain(40, "PR #40: CI failed on 3 runs in a row.", overwrite=True)

    assert url == BRIEF_URL
    patch = ["api", "-X", "PATCH", "repos/owner/repo/issues/comments/12"]
    assert gh.calls == [
        (PR_COMMENTS, None),
        (
            [*patch, "-F", "body=@-", "--jq", ".html_url"],
            "<!-- devtool:brief -->\n## Why this needs you\n"
            "PR #40: CI failed on 3 runs in a row.\n\n## Summary\nAdds a cache.\n",
        ),
    ]


def test_explain_leaves_a_brief_alone_when_its_session_wrote_the_reason():
    gh = FakeGh(comment_lines({"id": 12, "body": BRIEF, "html_url": BRIEF_URL}))

    url = adapter(gh).explain(40, "needs a human: choose a database", overwrite=False)

    assert url == BRIEF_URL
    assert gh.calls == [(PR_COMMENTS, None)]


@pytest.mark.parametrize("overwrite", [True, False])
def test_explain_gives_a_pr_without_a_brief_one_holding_the_reason(overwrite):
    gh = FakeGh(comment_lines({"id": 11, "body": "LGTM", "html_url": "https://example/11"}), "u\n")

    url = adapter(gh).explain(40, "no brief was written.", overwrite=overwrite)

    assert url == "u"
    assert gh.calls[1] == (
        ["api", "repos/owner/repo/issues/40/comments", "-F", "body=@-", "--jq", ".html_url"],
        "<!-- devtool:brief -->\n## Why this needs you\nno brief was written.\n",
    )
