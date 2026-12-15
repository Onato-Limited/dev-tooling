import json

import pytest
from test_ralph_github import FakeGh, adapter, sent_query, sent_variables

from devtool.ralph_github import CLOSED_QUERY

BRIEF = "<!-- devtool:brief -->\n## Why this needs you\nNothing yet.\n\n## Summary\nAdds a cache.\n"
BRIEF_URL = "https://github.com/owner/repo/pull/40#issuecomment-12"
PR_COMMENTS = ["api", "--paginate", "repos/owner/repo/issues/40/comments", "--jq", ".[]"]


by_bot = {"id": 12, "body": BRIEF, "html_url": BRIEF_URL, "user": {"login": "the-app[bot]"}}
# A brief whose session wrote its own why, which the loop leaves alone.
kept = {**by_bot, "body": BRIEF.replace("Nothing yet.", "Pick a DB.")}


def comment_lines(*comments):
    return "".join(json.dumps(comment) + "\n" for comment in comments)


def test_explain_writes_the_reason_into_the_prs_brief_and_gives_its_url():
    retro = {"id": 11, "body": "## Retro notes\nSlow CI.", "user": {"login": "the-app[bot]"}}
    gh = FakeGh(comment_lines(retro, by_bot), BRIEF_URL)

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
    gh = FakeGh(comment_lines(kept))

    url = adapter(gh).explain(40, "needs a human: choose a database", overwrite=False)

    assert url == BRIEF_URL
    assert gh.calls == [(PR_COMMENTS, None)]


def test_explain_writes_the_reason_into_a_brief_whose_session_left_its_why_nothing_yet():
    gh = FakeGh(comment_lines(by_bot), BRIEF_URL)

    adapter(gh).explain(40, "needs a human: choose a database", overwrite=False)

    assert gh.calls[1] == (
        [
            *["api", "-X", "PATCH", "repos/owner/repo/issues/comments/12"],
            *["-F", "body=@-", "--jq", ".html_url"],
        ],
        "<!-- devtool:brief -->\n## Why this needs you\nneeds a human: choose a database\n\n"
        "## Summary\nAdds a cache.\n",
    )


@pytest.mark.parametrize("overwrite", [True, False])
def test_explain_gives_a_pr_without_a_brief_one_holding_the_reason(overwrite):
    gh = FakeGh(comment_lines({"id": 11, "body": "LGTM", "user": {"login": "the-owner"}}), "u\n")

    url = adapter(gh).explain(40, "no brief was written.", overwrite=overwrite)

    assert url == "u"
    assert gh.calls[1] == (
        ["api", "repos/owner/repo/issues/40/comments", "-F", "body=@-", "--jq", ".html_url"],
        "<!-- devtool:brief -->\n## Why this needs you\nno brief was written.\n",
    )


PAGE = "https://mac.tail1234.ts.net/owner/repo/pull/40"


@pytest.mark.parametrize(
    "inbox_url", ["https://mac.tail1234.ts.net", "https://mac.tail1234.ts.net/"]
)
@pytest.mark.parametrize("comments", [comment_lines(by_bot), ""])
def test_with_an_inbox_url_explain_still_writes_the_brief_and_gives_the_prs_page(
    inbox_url, comments
):
    gh = FakeGh(comments, "u\n")

    url = adapter(gh, inbox_url=inbox_url).explain(40, "needs a human: x", overwrite=True)

    assert url == PAGE
    assert gh.calls[1][1].startswith("<!-- devtool:brief -->\n## Why this needs you\nneeds a")


def test_with_an_inbox_url_a_brief_its_session_wrote_is_linked_by_its_page():
    gh = FakeGh(comment_lines(kept))

    url = adapter(gh, inbox_url="https://mac.tail1234.ts.net").explain(40, "x", overwrite=False)

    assert url == PAGE


def test_a_marker_comment_from_someone_else_is_not_the_brief():
    ghost = {**by_bot, "user": None}  # a deleted account's comment
    gh = FakeGh(comment_lines(ghost, {**by_bot, "user": {"login": "a-stranger"}}), "u\n")

    adapter(gh).explain(40, "PR #40: CI failed on 3 runs in a row.", overwrite=True)

    assert gh.calls[1][0][:2] == ["api", "repos/owner/repo/issues/40/comments"]


def test_a_brief_the_owner_posted_is_the_brief():
    gh = FakeGh(comment_lines({**kept, "user": {"login": "the-owner"}}))

    assert adapter(gh).explain(40, "needs a human: x", overwrite=False) == BRIEF_URL


def test_a_brief_counts_whatever_case_its_authors_login_is_written_in():
    gh = FakeGh(comment_lines({**kept, "user": {"login": "The-App[bot]"}}))

    assert adapter(gh).explain(40, "needs a human: x", overwrite=False) == BRIEF_URL


def said(number, login, body, at):
    return {"id": number, "body": body, "user": {"login": login}, "updated_at": at}


EDITED = {**by_bot, "updated_at": "2026-12-03T10:00:00Z"}
MARKED = "Fixed.\n\n> 🤖 Agent comment — written by Claude Code"


def test_owner_comment_is_the_owners_newest_comment_since_the_brief_was_edited():
    comments = [
        said(1, "the-owner", "Before the brief.", "2026-12-03T09:00:00Z"),
        EDITED,
        said(12, "the-owner", "Thinking.", "2026-12-03T10:04:00Z"),
        said(13, "The-Owner", "Use Postgres.", "2026-12-03T10:05:00Z"),
        said(14, "the-owner", "And keep the old table.", "2026-12-03T10:06:00Z"),
        said(15, "a-stranger", "Use SQLite.", "2026-12-03T10:07:00Z"),
        said(16, "the-app[bot]", "## Retro notes", "2026-12-03T10:08:00Z"),
        said(17, "the-owner", MARKED, "2026-12-03T10:09:00Z"),
        {**said(18, "x", "gone", "2026-12-03T10:10:00Z"), "user": None},
    ]
    gh = FakeGh(comment_lines(*comments))

    assert adapter(gh).owner_comment(40) == 14
    assert gh.calls == [(PR_COMMENTS, None)]


def test_owner_comment_is_none_when_the_owner_has_said_nothing_since_the_brief():
    older = said(1, "the-owner", "Before the brief.", "2026-12-03T09:00:00Z")
    own = {**EDITED, "id": 19, "user": {"login": "the-owner"}}  # a brief the loop made

    assert adapter(FakeGh(comment_lines(older, EDITED, own))).owner_comment(40) is None


def test_owner_comment_on_a_pr_without_a_brief_is_none_so_a_pr_worked_by_hand_isnt_taken():
    comments = [said(1, "the-owner", "Why did this stop?", "2026-12-03T09:00:00Z")]

    assert adapter(FakeGh(comment_lines(*comments))).owner_comment(40) is None


def test_owner_comment_counts_from_a_brief_the_owner_posted():
    brief_by_owner = {**EDITED, "user": {"login": "the-owner"}}
    comments = [brief_by_owner, said(13, "the-owner", "Use Postgres.", "2026-12-03T10:05:00Z")]

    assert adapter(FakeGh(comment_lines(*comments))).owner_comment(40) == 13


LINT_NOTE = (
    "Back in Todo: main's `lint` failed (https://github.com/owner/repo/actions/runs/5) after "
    "PR #40 merged, and the loop is reverting PR #40."
)


def test_revert_notes_are_the_loops_revert_comments_on_the_issue_oldest_first():
    marked = "> 🤖 Agent comment — written by Claude Code\n\n"
    comments = [
        said(
            1,
            "the-app[bot]",
            marked + LINT_NOTE,
            "2026-12-03T09:00:00Z",
        ),
        said(
            2,
            "a-stranger",
            marked + LINT_NOTE,
            "2026-12-03T09:01:00Z",
        ),
        said(
            3, "the-owner", marked + "Back in Todo: main's `build` failed.", "2026-12-03T09:02:00Z"
        ),
        said(4, "the-app[bot]", marked + "Moved to In review.", "2026-12-03T09:03:00Z"),
    ]
    gh = FakeGh(comment_lines(*comments))

    notes = adapter(gh).revert_notes(12)

    assert notes == [
        LINT_NOTE,
        "Back in Todo: main's `build` failed.",
    ]
    assert gh.calls[0][0][:3] == ["api", "--paginate", "repos/owner/repo/issues/12/comments"]


def closed_reply(state="CLOSED", merged_at=None, closer="PullRequest", title="feat: redo it"):
    node = {"createdAt": "2026-12-03T11:00:00Z", "closer": None}
    if closer == "PullRequest":
        node["closer"] = {"mergedAt": merged_at, "title": title}
    return {"repository": {"issue": {"state": state, "timelineItems": {"nodes": [node]}}}}


REVERT_COMMENT = said(
    9, "the-app[bot]", "> 🤖 Agent comment — written by Claude Code\n\n" + LINT_NOTE, ""
)


@pytest.mark.parametrize(
    ("reply", "left"),
    [
        (closed_reply(state="OPEN"), False),
        (closed_reply(merged_at="2026-12-03T10:30:00Z"), False),
        (closed_reply(merged_at="2026-12-03T09:30:00Z"), True),
        (closed_reply(closer=None), True),
        (closed_reply(merged_at="2026-12-03T10:30:00Z", title='Revert "feat: x (#40)"'), True),
    ],
    ids=["open", "a pr merged after the note", "a pr merged before it", "by hand", "the revert"],
)
def test_a_reverted_issue_is_left_closed_unless_open_or_closed_by_a_pr_merged_since(reply, left):
    note = {**REVERT_COMMENT, "created_at": "2026-12-03T10:00:00Z"}
    gh = FakeGh(comment_lines(note), reply)

    assert adapter(gh).left_closed_after_revert(12) is left
    assert gh.calls[0][0][:3] == ["api", "--paginate", "repos/owner/repo/issues/12/comments"]
    assert sent_query(gh.calls[1]) == f"query={CLOSED_QUERY}"
    assert sent_variables(gh.calls[1]) == ["owner=owner", "repo=repo", "number=12"]


def test_a_revert_note_the_owner_posted_counts_too():
    note = {**REVERT_COMMENT, "user": {"login": "the-owner"}, "created_at": "2026-12-03T10:00:00Z"}
    gh = FakeGh(comment_lines(note), closed_reply(closer=None))

    assert adapter(gh).left_closed_after_revert(12) is True


def test_an_issue_never_reverted_is_not_left_closed_and_is_not_read_further():
    gh = FakeGh(comment_lines(said(1, "the-app[bot]", "Moved to In review.", "")))

    assert adapter(gh).left_closed_after_revert(12) is False
    assert len(gh.calls) == 1


GREEN = BRIEF.replace("-->\n", "-->\n<!-- devtool:until-green -->\n", 1)
PATCH_BRIEF = [
    *["api", "-X", "PATCH", "repos/owner/repo/issues/comments/12"],
    *["-F", "body=@-", "--jq", ".html_url"],
]


def test_explain_until_green_marks_a_brief_whose_session_wrote_the_reason():
    gh = FakeGh(comment_lines(kept), BRIEF_URL)

    url = adapter(gh).explain(40, "needs a human: x", overwrite=False, until_green=True)

    assert url == BRIEF_URL
    assert gh.calls[1] == (PATCH_BRIEF, GREEN.replace("Nothing yet.", "Pick a DB."))


def test_explain_until_green_marks_the_why_the_loop_writes():
    gh = FakeGh(comment_lines(by_bot), BRIEF_URL)

    adapter(gh).explain(40, "CI failed on 3 runs in a row", overwrite=True, until_green=True)

    assert gh.calls[1] == (
        PATCH_BRIEF,
        GREEN.replace("Nothing yet.", "CI failed on 3 runs in a row"),
    )


def test_explain_until_green_gives_a_pr_without_a_brief_a_marked_one():
    gh = FakeGh("", BRIEF_URL)

    adapter(gh).explain(40, "CI failed", overwrite=False, until_green=True)

    assert gh.calls[1][1] == (
        "<!-- devtool:brief -->\n<!-- devtool:until-green -->\n## Why this needs you\nCI failed\n"
    )


def test_explain_leaves_a_marked_brief_its_session_wrote_alone():
    marked = {**kept, "body": GREEN.replace("Nothing yet.", "Pick a DB.")}
    gh = FakeGh(comment_lines(marked))

    assert adapter(gh).explain(40, "x", overwrite=False, until_green=True) == BRIEF_URL
    assert gh.calls == [(PR_COMMENTS, None)]


def test_a_why_the_loop_writes_without_until_green_drops_the_mark():
    gh = FakeGh(comment_lines({**by_bot, "body": GREEN}), BRIEF_URL)

    adapter(gh).explain(40, "Nothing yet.", overwrite=True)

    assert gh.calls[1] == (PATCH_BRIEF, BRIEF)


@pytest.mark.parametrize(
    ("comments", "expected"),
    [
        ([{**by_bot, "body": GREEN.replace("Nothing yet.", "Re-run threads.")}], True),
        ([{**by_bot, "body": GREEN}], False),
        ([kept], False),
        ([], False),
        ([{**by_bot, "body": GREEN.replace("Nothing yet.", "x"), "user": {"login": "y"}}], False),
        (
            [
                {
                    **by_bot,
                    "body": GREEN.replace("Nothing yet.", "x"),
                    "user": {"login": "the-owner"},
                }
            ],
            True,
        ),
    ],
    ids=["marked", "reset", "unmarked", "no brief", "not the bot's or owner's", "the owner's"],
)
def test_until_green_is_whether_the_prs_brief_needs_the_owner_only_until_its_checks_pass(
    comments, expected
):
    gh = FakeGh(comment_lines(*comments))

    assert adapter(gh).until_green(40) is expected
    assert gh.calls == [(PR_COMMENTS, None)]


def test_explain_without_until_green_unmarks_a_brief_whose_session_wrote_the_reason():
    marked = {**kept, "body": GREEN.replace("Nothing yet.", "Pick a DB.")}
    gh = FakeGh(comment_lines(marked), BRIEF_URL)

    adapter(gh).explain(40, "needs a human: x", overwrite=False)

    assert gh.calls[1] == (PATCH_BRIEF, kept["body"])


def test_a_mark_line_with_trailing_whitespace_still_counts_and_isnt_added_again():
    body = GREEN.replace("Nothing yet.", "x").replace("-->\n", "--> \n")
    comments = comment_lines({**by_bot, "body": body})
    gh = FakeGh(comments)

    assert adapter(FakeGh(comments)).until_green(40) is True
    assert adapter(gh).explain(40, "x", overwrite=False, until_green=True) == BRIEF_URL
    assert gh.calls == [(PR_COMMENTS, None)]


def test_a_new_brief_is_posted_as_the_app_after_reading_with_the_owners_login():
    gh, app = FakeGh(""), FakeGh(BRIEF_URL)

    adapter(gh, publish=app).explain(40, "needs a human: x", overwrite=True)

    assert gh.calls == [(PR_COMMENTS, None)]
    assert [args[:2] for args, _ in app.calls] == [["api", "repos/owner/repo/issues/40/comments"]]


def test_the_apps_brief_is_edited_as_the_app():
    gh, app = FakeGh(comment_lines(by_bot)), FakeGh(BRIEF_URL)

    adapter(gh, publish=app).explain(40, "needs a human: x", overwrite=True)

    assert gh.calls == [(PR_COMMENTS, None)]
    assert [args[:4] for args, _ in app.calls] == [
        ["api", "-X", "PATCH", "repos/owner/repo/issues/comments/12"]
    ]


def test_a_brief_the_owner_posted_is_edited_with_their_login_as_only_they_can():
    by_owner = {**by_bot, "user": {"login": "the-owner"}}
    gh, app = FakeGh(comment_lines(by_owner), BRIEF_URL), FakeGh("")

    adapter(gh, publish=app).explain(40, "needs a human: x", overwrite=True)

    assert app.calls == []
    assert [args[:4] for args, _ in gh.calls[1:]] == [
        ["api", "-X", "PATCH", "repos/owner/repo/issues/comments/12"]
    ]
