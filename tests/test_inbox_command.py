import json

from test_ralph_github import FakeGh

from devtool.inbox import Pull
from devtool.inbox_command import GhGitHub

BRIEF = "<!-- devtool:brief -->\n## Why this needs you\nNothing yet.\n"
URL = "https://github.com/owner/repo/pull/40"
VIEW = json.dumps({"title": "Sessions per device", "url": URL})
COMMENTS = ["api", "--paginate", "repos/owner/repo/issues/40/comments", "--jq", ".[]"]


def said(login, body=BRIEF):
    return json.dumps({"id": 1, "body": body, "user": {"login": login}}) + "\n"


def github(gh):
    return GhGitHub("owner/repo", gh, bot="the-app[bot]", owner="the-owner")


def test_a_prs_title_url_and_brief_are_read_through_gh():
    gh = FakeGh(VIEW, said("a-stranger", BRIEF + "Not this one.") + said("the-app[bot]"))

    assert github(gh).pull(40) == Pull("Sessions per device", URL, BRIEF)
    assert gh.calls == [
        (["pr", "view", "40", "-R", "owner/repo", "--json", "title,url"], None),
        (COMMENTS, None),
    ]


def test_a_pr_whose_only_marker_comment_is_a_strangers_has_no_brief():
    gh = FakeGh(VIEW, said("a-stranger"))

    assert github(gh).pull(40).brief is None


def test_the_owners_marker_comment_is_a_brief():
    gh = FakeGh(VIEW, said("the-owner"))

    assert github(gh).pull(40).brief == BRIEF


def test_approve_and_comment_go_through_gh_as_the_owner():
    gh = FakeGh("", "")

    github(gh).approve(40)
    github(gh).comment(40, "Use Postgres.")

    assert gh.calls == [
        (["pr", "review", "40", "-R", "owner/repo", "--approve"], None),
        (["pr", "comment", "40", "-R", "owner/repo", "--body-file", "-"], "Use Postgres."),
    ]
