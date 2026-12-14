import io
import json
import subprocess

import pytest

from devtool.review_threads import QueryError, gh_graphql, main

FIX = (
    "  Resolve every thread before the PR merges. Fix a hard finding with a commit, or with an "
    "edit to the PR body for a finding about the body, then reply and resolve it. A judgement "
    "finding can be fixed, or declined with a reply saying why, then resolved.\n"
)


def person(login):
    """A comment's author as GraphQL gives it: the Claude app is the Bot `claude`."""
    return {"__typename": "Bot" if login == "claude" else "User", "login": login}


FOUND = "2026-12-05T01:00:00Z"  # when a fake thread's finding was posted
BEFORE, AFTER = "2026-12-05T00:00:00Z", "2026-12-05T02:00:00Z"


def thread(path, line, author, body, resolved=False, outdated=False, url="https://x/1", replies=()):
    first = {"author": person(author), "body": body, "url": url, "createdAt": FOUND}
    others = [{"author": person(who), "body": text, "url": url} for who, text in replies]
    return {
        "isResolved": resolved,
        "isOutdated": outdated,
        "path": path,
        "line": line,
        "comments": {"nodes": [first, *others]},
    }


def pages(*pages, head=AFTER, edited=None):
    """A fake GraphQL client serving `pages` of threads in order, recording each call, a head
    commit made at `head`, and a body last edited at `edited`."""
    calls = []

    def query(text, variables):
        if "reviewThreads" not in text:
            commit = {"commit": {"committedDate": head}}
            pr = {"lastEditedAt": edited, "commits": {"nodes": [commit]}}
            return {"repository": {"pullRequest": pr}}
        calls.append(variables)
        index = len(calls) - 1
        more = index + 1 < len(pages)
        return {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "pageInfo": {"hasNextPage": more, "endCursor": f"c{index + 1}"},
                        "nodes": pages[index],
                    }
                }
            }
        }

    query.calls = calls
    return query


def run(query):
    return main(["--repo", "o/r", "--pr", "12"], stdin=io.StringIO(), query=query)


def test_a_review_with_an_unresolved_thread_fails_listing_each_one_and_the_fix(capsys):
    query = pages(
        [
            thread("a.swift", 4, "claude", "[Standards] hard: C3\nmore", url="https://x/4"),
            thread("b.swift", 9, "onato", "Done?", resolved=True),
            thread("c.swift", 2, "onato", "Why not `async let`?", url="https://x/2"),
        ]
    )

    code = run(query)

    assert code == 1
    assert capsys.readouterr().out == (
        "Review threads: 2 blocking on PR #12.\n"
        "  a.swift:4  claude: [Standards] hard: C3  https://x/4\n"
        "  c.swift:2  onato: Why not `async let`?  https://x/2\n" + FIX
    )
    assert query.calls == [{"owner": "o", "name": "r", "number": 12, "after": None}]


def test_an_answered_judgement_thread_blocks_until_it_is_resolved(capsys):
    judgement = "[Spec] judgement: maybe guard the branch"
    answered = thread(
        "w.yml", 3, "claude", judgement, url="https://x/3", replies=[("onato", "Leaving it: …")]
    )

    code = run(pages([answered]))

    assert code == 1
    assert capsys.readouterr().out == (
        "Review threads: 1 blocking on PR #12.\n"
        "  w.yml:3  claude: [Spec] judgement: maybe guard the branch  https://x/3\n" + FIX
    )


def test_a_resolved_judgement_thread_whose_reply_declines_it_passes_with_no_commit(capsys):
    declined = thread(
        "a.py",
        3,
        "claude",
        "[Spec] judgement: rename it",
        resolved=True,
        replies=[("onato", "Not applying it: the name matches the issue's wording.")],
    )

    assert run(pages([declined], head=BEFORE)) == 0
    assert capsys.readouterr().out == "Review threads: none unresolved on PR #12.\n"


def test_a_resolved_hard_thread_with_no_commit_after_it_fails(capsys):
    hard = thread(
        "a.py", 3, "claude", "[Standards] hard: no test", resolved=True, url="https://x/5"
    )

    assert run(pages([hard], head=BEFORE)) == 1
    assert capsys.readouterr().out == (
        "Review threads: 1 blocking on PR #12.\n"
        "  a.py:3 (resolved, no commit or body edit since)  claude: [Standards] hard: no test  https://x/5\n"
        + FIX
    )
    assert run(pages([hard], head=FOUND)) == 1
    assert run(pages([hard], head=AFTER)) == 0


def test_a_body_edit_after_a_hard_finding_counts_as_its_fix(capsys):
    hard = thread("a.py", 3, "claude", "[Spec] hard: the body lacks Closes #n", resolved=True)

    assert run(pages([hard], head=BEFORE, edited=AFTER)) == 0
    assert run(pages([hard], head=BEFORE, edited=BEFORE)) == 1
    assert run(pages([hard], head=AFTER, edited=BEFORE)) == 0


def test_a_head_committed_with_an_offset_is_compared_as_a_time_not_as_text(capsys):
    hard = thread("a.py", 3, "claude", "[Standards] hard: no test", resolved=True)
    # 09:00+13:00 is 20:00Z the day before the finding, though it sorts after it as text.
    earlier = "2026-12-05T09:00:00+13:00"
    # 2026-12-04T20:30:00-05:00 is 01:30Z, after the finding, though it sorts before it.
    later = "2026-12-04T20:30:00-05:00"

    assert run(pages([hard], head=earlier)) == 1
    assert run(pages([hard], head=later)) == 0


def test_an_untagged_resolved_thread_counts_as_hard(capsys):
    question = thread("a.py", 3, "onato", "Why not a set?", resolved=True)
    quoting = thread("a.py", 4, "onato", "As it said, [Spec] judgement: rename", resolved=True)

    assert run(pages([question], head=BEFORE)) == 1
    assert run(pages([quoting], head=BEFORE)) == 1
    assert run(pages([question, quoting], head=AFTER)) == 0


def test_resolved_threads_or_none_at_all_pass(capsys):
    for query in [pages([thread("a.swift", 1, "x", "y", resolved=True)]), pages([])]:
        code = run(query)

        assert code == 0
        assert capsys.readouterr().out == "Review threads: none unresolved on PR #12.\n"


def test_an_outdated_unresolved_thread_still_fails(capsys):
    long = "x" * 100
    query = pages([thread("a.swift", None, "claude", long, outdated=True, url="https://x/7")])

    code = run(query)

    assert code == 1
    assert capsys.readouterr().out == (
        "Review threads: 1 blocking on PR #12.\n"
        f"  a.swift (outdated)  claude: {'x' * 79}…  https://x/7\n" + FIX
    )


def test_threads_past_the_first_page_are_read(capsys):
    query = pages(
        [thread("a.swift", 1, "x", "y", resolved=True)],
        [thread("z.swift", 3, "x", "late", url="https://x/9")],
    )

    code = run(query)

    assert code == 1
    assert "  z.swift:3  x: late  https://x/9\n" in capsys.readouterr().out
    assert [call["after"] for call in query.calls] == [None, "c1"]


def test_threads_that_cannot_be_read_fail_naming_the_error_and_the_fix(capsys):
    def query(text, variables):
        raise QueryError("gh: Resource not accessible by integration")

    code = run(query)

    assert code == 1
    assert capsys.readouterr().out == (
        "Review threads: can't read PR #12's threads: gh: Resource not accessible by "
        "integration\n"
        "  The job needs `pull-requests: read`. Grant it in the calling workflow, then re-run "
        "this job.\n"
    )


def test_gh_graphql_sends_the_query_and_typed_variables_and_returns_the_data():
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"data": {"ok": 1}}))

    data = gh_graphql("query Q", {"owner": "o", "number": 12, "after": "c1"}, run=fake_run)

    assert data == {"ok": 1}
    assert calls == [
        (
            [
                "gh",
                "api",
                "graphql",
                "-f",
                "query=query Q",
                "-f",
                "owner=o",
                "-F",
                "number=12",
                "-f",
                "after=c1",
            ],
            {"input": None, "capture_output": True, "text": True},
        )
    ]


def test_gh_graphql_leaves_out_a_variable_that_is_none():
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"data": {}}))

    gh_graphql("query Q", {"after": None}, run=fake_run)

    assert calls == [["gh", "api", "graphql", "-f", "query=query Q"]]


def test_gh_graphql_raises_with_what_gh_said_when_it_fails():
    def fake_run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="gh: Not Found (HTTP 404)\n")

    with pytest.raises(QueryError) as error:
        gh_graphql("query Q", {}, run=fake_run)

    assert str(error.value) == "gh: Not Found (HTTP 404)"


def test_a_thread_whose_author_was_deleted_is_listed_as_ghost(capsys):
    gone = thread("a.swift", 1, "x", "old", url="https://x/3")
    gone["comments"]["nodes"][0]["author"] = None

    run(pages([gone]))

    assert "  a.swift:1  ghost: old  https://x/3\n" in capsys.readouterr().out
