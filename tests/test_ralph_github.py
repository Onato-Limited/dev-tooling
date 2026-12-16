import json

import pytest

from devtool.gh import GitHubError
from devtool.local_ci_forge import PullRequest as LocalPullRequest
from devtool.local_ci_run import results_comment
from devtool.ralph import (
    CHECKS_FAILED,
    CHECKS_PASSED,
    CHECKS_PENDING,
    Issue,
    PullRequest,
    RedCheck,
    Unreadable,
    Unstarted,
)
from devtool.ralph_github import (
    MILESTONE_QUERY,
    OPEN_PRS_QUERY,
    PULL_REQUEST_QUERY,
    STATUS_LOOKUP_QUERY,
    GitHubAdapter,
)


class FakeGh:
    """Answers each `gh` call with the next canned reply and records what was sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, args, stdin=None):  # as `gh.Run`
        self.calls.append((args, stdin))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps({"data": reply})


def adapter(
    gh,
    board_owner="owner",
    review_check="claude-review",
    merge_mode="auto",
    inbox_url=None,
    local_ci=False,
    publish=None,
):
    return GitHubAdapter(
        "owner/repo",
        board_owner,
        2,
        review_check,
        gh,
        branch_prefix="someone",
        approver="the-owner",
        bot="the-app[bot]",
        merge_mode=merge_mode,
        audit_check="main-audit / audit",
        inbox_url=inbox_url,
        **({"local_ci": True} if local_ci else {}),
        **({"publish": publish} if publish else {}),
    )


def sub_issue(
    number,
    state="OPEN",
    status="Todo",
    blockers=(),
    project=2,
    labels=(),
    board_owner="owner",
    title="",
):
    return {
        "number": number,
        "title": title,
        "state": state,
        "closedAt": None,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "blockedBy": {"nodes": [{"number": n, "state": s} for n, s in blockers]},
        "projectItems": {
            "nodes": [
                {
                    "project": {"number": project, "owner": {"login": board_owner}},
                    "fieldValueByName": {"name": status},
                }
            ]
        },
    }


def test_milestone_issues_come_from_the_parents_sub_issues_with_status_and_open_blockers():
    gh = FakeGh(
        {
            "repository": {
                "issue": {
                    "subIssues": {
                        "nodes": [
                            {
                                **sub_issue(6, state="CLOSED", status="Done"),
                                "closedAt": "2026-12-01T09:00:00Z",
                            },
                            sub_issue(7, blockers=[(6, "CLOSED")], title="site skeleton"),
                            sub_issue(8, blockers=[(6, "CLOSED"), (7, "OPEN")]),
                            sub_issue(9, status="Todo", project=5),
                            sub_issue(10, labels=["bug", "draft"]),
                            sub_issue(11, labels=["bug"]),
                            sub_issue(12, labels=["proposal"]),
                            sub_issue(13, labels=["retro-proposal"]),
                            sub_issue(14, labels=["retro-proposal", "plan-approved"]),
                        ]
                    }
                }
            }
        }
    )

    issues = adapter(gh).milestone_issues(2)

    assert issues == [
        Issue(6, "Done", is_open=False, closed_at="2026-12-01T09:00:00Z"),
        Issue(7, "Todo", title="site skeleton"),
        Issue(8, "Todo", open_blockers=(7,)),
        Issue(9, "No status"),
        Issue(10, "Todo", draft=True),
        Issue(11, "Todo"),
        Issue(12, "Todo", unruled=True),
        Issue(13, "Todo", unruled=True),
        Issue(14, "Todo"),
    ]
    args, _ = gh.calls[0]
    assert args[:2] == ["api", "graphql"]
    assert "number=2" in args


def test_board_workflows_maps_each_built_in_workflow_to_whether_it_is_enabled():
    gh = FakeGh(
        {
            "repositoryOwner": {
                "projectV2": {
                    "workflows": {
                        "nodes": [
                            {"name": "Item closed", "enabled": False},
                            {"name": "Auto-add sub-issues to project", "enabled": True},
                        ]
                    }
                }
            }
        }
    )

    workflows = adapter(gh).board_workflows()

    assert workflows == {"Item closed": False, "Auto-add sub-issues to project": True}
    args, _ = gh.calls[0]
    assert "owner=owner" in args
    assert "project=2" in args


def sent_query(call):
    args, _ = call
    return args[args.index("-f") + 1]


def sent_variables(call):
    args, _ = call
    return [args[i + 1] for i, arg in enumerate(args) if arg in ("-f", "-F")][1:]


def test_a_board_owned_by_an_organization_or_another_user_is_read_from_that_owner():
    reply = {"repositoryOwner": {"projectV2": {"workflows": {"nodes": []}}}}
    for owner in ("some-org", "another-user"):
        gh = FakeGh(reply)

        adapter(gh, board_owner=owner).board_workflows()

        assert "repositoryOwner(login: $owner)" in sent_query(gh.calls[0])
        assert f"owner={owner}" in sent_variables(gh.calls[0])


def test_a_status_counts_only_from_the_board_owner_s_project_of_that_number():
    gh = FakeGh(
        {
            "repository": {
                "issue": {
                    "subIssues": {
                        "nodes": [
                            sub_issue(7, status="In review", board_owner="owner"),
                            sub_issue(8, status="In review", board_owner="some-org"),
                        ]
                    }
                }
            }
        }
    )

    issues = adapter(gh, board_owner="some-org").milestone_issues(2)

    assert issues == [Issue(7, "No status"), Issue(8, "In review")]


def test_the_board_owner_matches_whatever_its_case():
    gh = FakeGh(
        {
            "repository": {
                "issue": {
                    "subIssues": {"nodes": [sub_issue(7, status="Todo", board_owner="Some-Org")]}
                }
            }
        }
    )

    assert adapter(gh, board_owner="some-org").milestone_issues(2) == [Issue(7, "Todo")]


def test_a_board_owner_github_does_not_know_fails_naming_it_and_the_fix():
    gh = FakeGh({"repositoryOwner": None})

    with pytest.raises(GitHubError) as error:
        adapter(gh, board_owner="no-such-org").board_workflows()

    assert str(error.value) == (
        "GitHub has no user or organization no-such-org. Set board_owner in .ralph/config to "
        "the login that owns project 2."
    )


def test_text_is_sent_as_a_string_and_only_numbers_as_numbers():
    gh = FakeGh({"repositoryOwner": {"projectV2": {"workflows": {"nodes": []}}}})

    adapter(gh, board_owner="2048").board_workflows()

    args, _ = gh.calls[0]
    assert args[args.index("owner=2048") - 1] == "-f"
    assert args[args.index("project=2") - 1] == "-F"


def commit(**checks):
    """A PR commit and its check runs; no checks means GitHub ran none (a null rollup)."""
    if not checks:
        return {"commit": {"statusCheckRollup": None}}
    runs = [run(name.replace("_", "-"), c, "2026-11-27T08:00:00Z") for name, c in checks.items()]
    return runs_commit(*runs)


def run(name, conclusion, started_at, steps=1, run_id=1):
    """A check run, with its step count and its workflow run; no `run_id` for a check that no
    Actions run made."""
    return {
        "name": name,
        "conclusion": conclusion,
        "startedAt": started_at,
        "steps": {"totalCount": steps},
        "checkSuite": {"workflowRun": {"databaseId": run_id} if run_id else None},
        "annotations": {"nodes": []},
    }


def runs_commit(*runs):
    return {"commit": {"statusCheckRollup": {"contexts": {"nodes": [*runs, {}]}}}}


def pr_reply(
    merged=False, comments=(), commits=(), merge_state="CLEAN", head="", threads=(), head_oid=""
):
    return {
        "repository": {
            "pullRequest": {
                "merged": merged,
                "mergeStateStatus": merge_state,
                "headRefName": head,
                "headRefOid": head_oid,
                "reviewThreads": {"nodes": [{"isResolved": resolved} for resolved in threads]},
                "comments": {
                    "nodes": [c if isinstance(c, dict) else {"body": c} for c in comments]
                },
                "commits": {"nodes": list(commits)},
                "headCommit": {"nodes": list(commits)[-1:]},
            }
        }
    }


def test_pull_request_counts_review_change_requests_and_the_trailing_ci_failures():
    gh = FakeGh(
        pr_reply(
            commits=[
                commit(ci="FAILURE", claude_review="FAILURE"),
                commit(ci="SUCCESS", claude_review="FAILURE"),
                commit(ci="FAILURE", claude_review="SUCCESS"),
                commit(),
                commit(ci="FAILURE", claude_review="FAILURE"),
            ],
            comments=["## Standards\nNo hard findings."],
        )
    )

    pr = adapter(gh).pull_request(41)

    assert pr == PullRequest(
        41,
        changes_requested=3,
        ci_failure_streak=2,
        has_retro_notes=False,
        checks=CHECKS_FAILED,
        failed_checks=("ci", "claude-review"),
    )
    assert "number=41" in sent_variables(gh.calls[0])


def test_pull_request_reports_merged_and_a_retro_notes_comment():
    gh = FakeGh(
        pr_reply(
            merged=True, comments=["Done.\n\n## Retro notes\n- Went fine."], commits=[commit()]
        )
    )

    assert adapter(gh).pull_request(44) == PullRequest(
        44,
        merged=True,
        has_retro_notes=True,
        checks=CHECKS_PENDING,  # its commit ran nothing
    )


@pytest.mark.parametrize(
    ("state", "behind"), [("BEHIND", True), ("CLEAN", False), ("BLOCKED", False)]
)
def test_pull_request_says_whether_it_is_behind_main(state, behind):
    gh = FakeGh(pr_reply(merge_state=state, commits=[commit()]))

    assert adapter(gh).pull_request(54).behind is behind
    assert "mergeStateStatus" in sent_query(gh.calls[0])


@pytest.mark.parametrize(
    ("state", "conflicted"), [("DIRTY", True), ("BEHIND", False), ("CLEAN", False)]
)
def test_pull_request_says_whether_it_conflicts_with_its_base(state, conflicted):
    gh = FakeGh(pr_reply(merge_state=state, commits=[commit()]))

    assert adapter(gh).pull_request(54).conflicted is conflicted


def test_pull_request_names_the_checks_that_failed_on_its_head():
    commits = [
        commit(lint="FAILURE"),
        commit(lint="SUCCESS", policy_size="FAILURE", policy_codeowners="FAILURE", ci="SKIPPED"),
    ]
    gh = FakeGh(pr_reply(commits=commits))

    assert adapter(gh).pull_request(54).failed_checks == ("policy-codeowners", "policy-size")


def test_pull_request_names_its_branch():
    gh = FakeGh(pr_reply(head="someone/54-ralph", commits=[commit()]))

    assert adapter(gh).pull_request(54).branch == "someone/54-ralph"
    assert "headRefName" in sent_query(gh.calls[0])


def test_a_pull_request_github_keeps_failing_to_read_is_unreadable():
    gave_up = GitHubError(
        "gh api graphql: HTTP 502: Bad Gateway (gave up after 5 retries)", "HTTP 502: Bad Gateway"
    )

    with pytest.raises(Unreadable) as raised:
        adapter(FakeGh(gave_up)).pull_request(54)

    assert (raised.value.pr, str(raised.value)) == (54, str(gave_up))
    assert raised.value.said == "HTTP 502: Bad Gateway"


def test_a_pull_request_refused_for_any_other_reason_is_a_plain_github_error():
    refused = GitHubError("gh api graphql: HTTP 401: Bad credentials", "HTTP 401: Bad credentials")

    with pytest.raises(GitHubError) as raised:
        adapter(FakeGh(refused)).pull_request(54)

    assert raised.value is refused


@pytest.mark.parametrize(
    ("state", "commits", "held"),
    [
        ("BLOCKED", [commit(ci="FAILURE"), commit(ci="SUCCESS", claude_review="SUCCESS")], True),
        ("BLOCKED", [commit(ci="SUCCESS", claude_review="FAILURE")], False),
        ("BLOCKED", [commit(ci="SUCCESS"), commit()], False),
        ("CLEAN", [commit(ci="SUCCESS", claude_review="SUCCESS")], False),
        ("BLOCKED", [commit(ci="SKIPPED", lint="NEUTRAL", claude_review="SUCCESS")], True),
    ],
)
def test_a_pull_request_says_whether_github_blocks_it_once_every_check_passed(state, commits, held):
    gh = FakeGh(pr_reply(merge_state=state, commits=commits))

    assert adapter(gh).pull_request(201).blocked_with_checks_passing is held


def test_any_failing_check_but_the_review_counts_toward_the_ci_streak():
    gh = FakeGh(
        pr_reply(
            commits=[
                commit(lint="FAILURE", claude_review="SUCCESS"),
                commit(coverage="FAILURE", lint="SUCCESS"),
                commit(claude_review="FAILURE"),
                commit(lint="SUCCESS", coverage="FAILURE"),
            ],
            comments=["## Retro notes\n- fine"],
        )
    )

    pr = adapter(gh).pull_request(41)

    assert (pr.ci_failure_streak, pr.changes_requested) == (3, 1)


def test_a_pull_request_counts_its_unresolved_review_threads():
    gh = FakeGh(pr_reply(threads=[True, False, True, False, False], commits=[commit()]))

    assert adapter(gh).pull_request(201).unresolved_threads == 3
    assert "reviewThreads" in sent_query(gh.calls[0])


def test_the_review_check_is_the_one_the_config_names():
    commits = [
        commit(verdict="FAILURE"),
        commit(verdict="FAILURE"),
        commit(claude_review="FAILURE"),
    ]
    gh = FakeGh(pr_reply(commits=commits))

    pr = adapter(gh, review_check="verdict").pull_request(41)

    assert (pr.changes_requested, pr.ci_failure_streak) == (2, 1)


def test_a_check_run_more_than_once_counts_by_its_newest_run_wherever_github_lists_it():
    head = runs_commit(
        run("lint", "FAILURE", "2026-11-27T08:47:00Z"),
        run("lint", "SUCCESS", "2026-11-27T08:42:00Z"),
        run("claude-review", "SUCCESS", "2026-11-27T08:42:00Z"),
    )
    gh = FakeGh(pr_reply(merge_state="BLOCKED", commits=[head]))

    pr = adapter(gh).pull_request(93)

    assert (pr.ci_failure_streak, pr.blocked_with_checks_passing) == (1, False)
    assert "startedAt" in sent_query(gh.calls[0])


def test_a_queued_run_not_yet_started_is_the_newest():
    head = runs_commit(
        run("claude-review", None, None),
        run("claude-review", "SUCCESS", "2026-11-27T08:42:00Z"),
        run("lint", "SUCCESS", "2026-11-27T08:42:00Z"),
    )
    gh = FakeGh(pr_reply(merge_state="BLOCKED", commits=[head]))

    assert adapter(gh).pull_request(93).blocked_with_checks_passing is False


def test_a_comment_that_only_mentions_the_retro_heading_is_not_retro_notes():
    comments = ["Please add a `## Retro notes` comment.", "## Retro notes later"]
    gh = FakeGh(pr_reply(comments=comments, commits=[commit()]))

    assert adapter(gh).pull_request(93).has_retro_notes is False


def status_lookup(items, board_owner="owner"):
    """The board's Status field and the issue's board items, as (item id, project, owner)."""
    options = [("opt_progress", "In progress"), ("opt_review", "In review"), ("opt_done", "Done")]
    return {
        "repositoryOwner": {
            "projectV2": {
                "id": "PVT_board",
                "field": {
                    "id": "PVTSSF_status",
                    "options": [{"id": i, "name": name} for i, name in options],
                },
            }
        },
        "repository": {
            "issue": {
                "id": "I_38",
                "projectItems": {
                    "nodes": [
                        {"id": item, "project": {"number": n, "owner": {"login": owner}}}
                        for item, n, owner in items
                    ]
                },
            }
        },
    }


@pytest.mark.parametrize(
    ("status", "option"),
    [("In progress", "opt_progress"), ("In review", "opt_review"), ("Done", "opt_done")],
)
def test_set_status_edits_the_issues_status_field_on_the_board(status, option):
    items = [("PVTI_other", 5, "owner"), ("PVTI_38", 2, "Owner")]
    gh = FakeGh(status_lookup(items), {})

    adapter(gh).set_status(38, status)

    assert "board_owner=owner" in sent_variables(gh.calls[0])
    assert "updateProjectV2ItemFieldValue" in sent_query(gh.calls[1])
    assert sent_variables(gh.calls[1]) == [
        "project=PVT_board",
        "item=PVTI_38",
        "field=PVTSSF_status",
        f"option={option}",
    ]


def test_set_status_adds_an_issue_missing_from_the_board_before_editing_it():
    gh = FakeGh(
        status_lookup([("PVTI_other", 5, "owner"), ("PVTI_elsewhere", 2, "someone-else")]),
        {"addProjectV2ItemById": {"item": {"id": "PVTI_new"}}},
        {},
    )

    adapter(gh).set_status(38, "In progress")

    assert "addProjectV2ItemById" in sent_query(gh.calls[1])
    assert sent_variables(gh.calls[1]) == ["project=PVT_board", "content=I_38"]
    assert "item=PVTI_new" in sent_variables(gh.calls[2])


def test_set_status_to_a_status_the_board_lacks_fails_before_touching_the_board():
    gh = FakeGh(status_lookup([]))

    with pytest.raises(GitHubError) as error:
        adapter(gh).set_status(38, "Blocked")

    assert str(error.value) == (
        "project 2 of owner has no Status option 'Blocked'. Add it to the board's Status field."
    )
    assert len(gh.calls) == 1


def open_pr_reply(closing=(), on_branch=()):
    """`closing`: (number, state) of each PR that closes the issue; `on_branch`: the numbers of
    the open PRs on its branch."""
    nodes = [{"number": n, "state": s} for n, s in closing]
    return {
        "repository": {
            "issue": {"closedByPullRequestsReferences": {"nodes": nodes}},
            "pullRequests": {"nodes": [{"number": n} for n in on_branch]},
        }
    }


@pytest.mark.parametrize(
    ("reply", "held"),
    [
        (open_pr_reply(), False),
        (open_pr_reply(closing=[(40, "MERGED"), (41, "CLOSED")]), False),
        (open_pr_reply(closing=[(40, "MERGED"), (41, "OPEN")]), True),
        (open_pr_reply(on_branch=[42]), True),
    ],
    ids=["none", "only merged or closed", "an open one closes it", "one is on its branch"],
)
def test_an_issue_has_an_open_pr_when_one_closes_it_or_is_on_its_branch(reply, held):
    gh = FakeGh(reply)

    assert adapter(gh).has_open_pr(119) is held
    assert {"number=119", "branch=someone/119-ralph"} <= set(sent_variables(gh.calls[0]))


def test_an_issues_open_prs_are_those_that_close_it_and_those_on_its_branch_once_each():
    gh = FakeGh(
        open_pr_reply(closing=[(40, "MERGED"), (41, "OPEN"), (43, "OPEN")], on_branch=[43, 42])
    )

    assert adapter(gh).issue_prs(119) == (41, 42, 43)
    assert {"number=119", "branch=someone/119-ralph"} <= set(sent_variables(gh.calls[0]))


@pytest.mark.parametrize(("state", "is_open"), [("OPEN", True), ("CLOSED", False)])
def test_whether_an_issue_is_open_comes_from_its_state(state, is_open):
    gh = FakeGh(f"{state}\n")

    assert adapter(gh).is_open(120) is is_open
    assert gh.calls == [
        (["issue", "view", "120", "-R", "owner/repo", "--json", "state", "--jq", ".state"], None)
    ]


def test_reopen_reopens_the_issue():
    gh = FakeGh("")

    adapter(gh).reopen(12)

    assert gh.calls == [(["issue", "reopen", "12", "-R", "owner/repo"], None)]


def test_comment_posts_the_body_on_the_issue_under_the_agent_marker():
    gh = FakeGh("https://github.com/owner/repo/issues/7#issuecomment-1\n")

    url = adapter(gh).comment(7, "Moved to In review by the Ralph loop: no PR opened.")

    assert url == "https://github.com/owner/repo/issues/7#issuecomment-1"
    assert gh.calls == [
        (
            ["issue", "comment", "7", "-R", "owner/repo", "--body-file", "-"],
            "> 🤖 Agent comment — written by Claude Code\n\n"
            "Moved to In review by the Ralph loop: no PR opened.",
        )
    ]


def events(*events):
    """`gh api --paginate …/events --jq '.[]'` prints one event per line."""
    lines = [{"event": e, "label": {"name": n}, "actor": {"login": a}} for e, n, a in events]
    return "".join(json.dumps(line) + "\n" for line in lines)


@pytest.mark.parametrize(
    ("reply", "approved"),
    [
        (
            events(("labeled", "draft", "the-owner"), ("labeled", "plan-approved", "the-owner")),
            True,
        ),
        (events(("labeled", "plan-approved", "some-app[bot]")), False),
        (
            events(
                ("labeled", "plan-approved", "the-owner"),
                ("unlabeled", "plan-approved", "the-owner"),
            ),
            False,
        ),
        ("", False),
    ],
    ids=["the loop's login added it", "someone else added it", "removed later", "never added"],
)
def test_the_plan_is_approved_only_while_the_loops_login_added_plan_approved_last(reply, approved):
    gh = FakeGh(reply)

    assert adapter(gh).plan_approved(2) is approved
    args, _ = gh.calls[0]
    assert args == ["api", "--paginate", "repos/owner/repo/issues/2/events", "--jq", ".[]"]


def test_undraft_removes_the_draft_label():
    gh = FakeGh("")

    adapter(gh).undraft(7)

    assert gh.calls == [
        (["issue", "edit", "7", "-R", "owner/repo", "--remove-label", "draft"], None)
    ]


@pytest.mark.parametrize(
    ("mode", "command"),
    [
        ("auto", ["pr", "merge", "40", "-R", "owner/repo", "--auto", "--squash"]),
        ("label", ["pr", "edit", "40", "-R", "owner/repo", "--add-label", "merge-when-green"]),
    ],
)
def test_a_merge_is_arranged_the_way_the_projects_merge_mode_says(mode, command):
    gh = FakeGh("")

    adapter(gh, merge_mode=mode).arrange_merge(40)

    assert gh.calls == [(command, None)]


def audit_run(
    conclusion, started_at="2026-11-27T08:00:00Z", run_id=9, name="main-audit / audit", steps=1
):
    url = f"https://github.com/owner/repo/actions/runs/{run_id}"
    return {**run(name, conclusion, started_at, steps=steps), "detailsUrl": url}


def main_history(*commits):
    nodes = [
        {"statusCheckRollup": None} if runs is None else runs_commit(*runs)["commit"]
        for runs in commits
    ]
    for i, node in enumerate(nodes):
        node["comments"] = {"nodes": []}
        node["oid"] = main_sha(i)
        node["associatedPullRequests"] = {"nodes": []}
    return {"repository": {"defaultBranchRef": {"target": {"history": {"nodes": nodes}}}}}


def main_sha(i):
    """The sha of main's commit `i` back from its head, in `main_history`."""
    return f"{i + 1:040x}"


@pytest.mark.parametrize(
    ("history", "failed"),
    [
        ([[audit_run("FAILURE")]], "https://github.com/owner/repo/actions/runs/9"),
        ([[audit_run("SUCCESS")]], None),
        (
            [[audit_run(None, run_id=10)], [audit_run("FAILURE")]],
            "https://github.com/owner/repo/actions/runs/9",
        ),
        ([[run("lint", "FAILURE", "2026-11-27T08:00:00Z")], [audit_run("SUCCESS")]], None),
        (
            [[audit_run("FAILURE", run_id=8), audit_run("SUCCESS", "2026-11-27T09:00:00Z")]],
            None,
        ),
        ([[run("lint", "SUCCESS", "2026-11-27T08:00:00Z")]], None),
        ([None, [audit_run("FAILURE")]], "https://github.com/owner/repo/actions/runs/9"),
        (
            [[audit_run("FAILURE"), audit_run("SKIPPED", "2026-11-27T09:00:00Z", run_id=10)]],
            "https://github.com/owner/repo/actions/runs/9",
        ),
        (
            [[audit_run("SKIPPED", run_id=10)], [audit_run("FAILURE")]],
            "https://github.com/owner/repo/actions/runs/9",
        ),
        ([[audit_run("FAILURE", steps=0)]], "https://github.com/owner/repo/actions/runs/9"),
    ],
    ids=[
        "red",
        "green",
        "still running",
        "other checks",
        "re-run green",
        "no audit",
        "no runs",
        "skipped after red",
        "only skipped",
        "refused before any step, no local audit",
    ],
)
def test_the_latest_completed_audit_run_on_main_names_its_url_when_it_failed(history, failed):
    gh = FakeGh(main_history(*history))

    assert adapter(gh).failed_audit() == failed
    assert sent_variables(gh.calls[0]) == ["owner=owner", "repo=repo"]


def test_policy_violations_are_the_open_issues_with_the_label():
    gh = FakeGh("12\n15\n")

    assert adapter(gh).policy_violations() == [12, 15]
    assert gh.calls[0][0] == [
        "issue",
        "list",
        "-R",
        "owner/repo",
        "--label",
        "policy-violation",
        "--state",
        "open",
        "--json",
        "number",
        "--jq",
        ".[].number",
    ]


def reviews(*reviews):
    return "".join(json.dumps({"user": {"login": who}, "state": st}) + "\n" for who, st in reviews)


@pytest.mark.parametrize(
    ("reply", "approved"),
    [
        (reviews(("the-owner", "APPROVED")), True),
        (reviews(("some-app[bot]", "APPROVED")), False),
        (reviews(("the-owner", "APPROVED"), ("the-owner", "CHANGES_REQUESTED")), False),
        ("", False),
    ],
    ids=["the loop's login approved", "another login approved", "changes requested since", "none"],
)
def test_a_pr_is_approved_only_by_the_loops_logins_latest_deciding_review(reply, approved):
    gh = FakeGh(reply)

    assert adapter(gh).approved(12) is approved
    args, _ = gh.calls[0]
    assert args == ["api", "--paginate", "repos/owner/repo/pulls/12/reviews", "--jq", ".[]"]


def test_request_review_asks_for_the_approvers_review_on_the_pr():
    gh = FakeGh("")

    adapter(gh).request_review(40)

    assert gh.calls == [
        (["pr", "edit", "40", "-R", "owner/repo", "--add-reviewer", "the-owner"], None)
    ]


@pytest.mark.parametrize(
    ("commits", "checks"),
    [
        ([commit(ci="SUCCESS", claude_review="SUCCESS")], CHECKS_PASSED),
        ([commit(ci="SKIPPED", lint="NEUTRAL")], CHECKS_PASSED),
        ([commit(ci="FAILURE"), commit(ci="SUCCESS", size="FAILURE")], CHECKS_FAILED),
        ([commit(ci="SUCCESS", size=None)], CHECKS_PENDING),  # a re-run, queued
        ([commit(ci="FAILURE", size=None)], CHECKS_PENDING),
        ([commit(ci="SUCCESS"), commit()], CHECKS_PENDING),  # nothing has run on the head yet
    ],
    ids=["green", "skipped", "red", "queued", "red-but-running", "no-runs"],
)
def test_a_pull_requests_checks_are_its_newest_commits(commits, checks):
    gh = FakeGh(pr_reply(commits=commits))

    assert adapter(gh).pull_request(201).checks == checks


def job(name, conclusion, steps, run_id, started_at="2026-11-27T08:00:00Z", note=None):
    notes = [{"message": note}] if note else []
    return {**run(name, conclusion, started_at, steps, run_id), "annotations": {"nodes": notes}}


NOT_ACQUIRED = "The job was not acquired by Runner of type hosted even after multiple attempts"


def test_pull_request_lists_the_runs_whose_head_job_was_cancelled_before_any_step():
    head = runs_commit(
        job("other-app", "CANCELLED", 0, None),  # not an Actions run
        job("ci-ios", "CANCELLED", 0, 900, note=NOT_ACQUIRED),
        job("ci-android", "CANCELLED", 0, 900),  # one run, listed once
        job("lint", "CANCELLED", 2, 901),  # a step ran: cancelled for real
        job("build", "FAILURE", 0, 902),
        job("ci-mac", "CANCELLED", 0, 903, started_at="2026-11-27T07:00:00Z"),
        job("ci-mac", "SUCCESS", 4, 903),  # its re-run passed
        job("matrix-a", "FAILURE", 3, 904),  # fail-fast: a real failure...
        job("matrix-b", "CANCELLED", 0, 904),  # ...cancelled the rest, so --failed would rerun it
        job("suite-a", "CANCELLED", 1, 905),  # cancelled after a step...
        job("suite-b", "CANCELLED", 0, 905),  # ...so the run holds a real cancellation
    )
    earlier = runs_commit(job("ci-ios", "CANCELLED", 0, 800))
    gh = FakeGh(pr_reply(commits=[earlier, head]))

    pr = adapter(gh).pull_request(54)

    assert pr.never_started == (Unstarted(900, ("ci-android", "ci-ios"), NOT_ACQUIRED),)
    assert "steps(first: 1) { totalCount }" in sent_query(gh.calls[0])
    assert "workflowRun { databaseId }" in sent_query(gh.calls[0])
    assert "annotations(first: 1) { nodes { message } }" in sent_query(gh.calls[0])


def test_rerun_failed_reruns_the_runs_failed_and_cancelled_jobs():
    gh = FakeGh("")

    adapter(gh).rerun_failed(900)

    assert gh.calls == [(["run", "rerun", "900", "--failed", "--repo", "owner/repo"], None)]


def local_audit(
    login="the-app", at="2026-11-27T09:00:00Z", body="## Audit run locally\n\nok", kind="Bot"
):
    return {"author": {"__typename": kind, "login": login}, "body": body, "createdAt": at}


def commented(history, *comments):
    """`history` with `comments` on its newest commit."""
    history["repository"]["defaultBranchRef"]["target"]["history"]["nodes"][0]["comments"] = {
        "nodes": list(comments)
    }
    return history


RUN_9 = "https://github.com/owner/repo/actions/runs/9"


@pytest.mark.parametrize(
    ("history", "failed"),
    [
        (commented(main_history([audit_run("FAILURE")]), local_audit()), None),
        (commented(main_history(None, [audit_run("FAILURE")]), local_audit()), None),
        (commented(main_history([audit_run("FAILURE")]), local_audit(login="the-app[bot]")), None),
        (commented(main_history([audit_run("FAILURE")]), local_audit(login="someone")), RUN_9),
        (commented(main_history([audit_run("FAILURE")]), local_audit(kind="User")), RUN_9),
        (
            commented(main_history([audit_run("FAILURE")]), local_audit(body="## Retro notes")),
            RUN_9,
        ),
        (
            commented(main_history([audit_run("FAILURE")]), local_audit(at="2026-11-27T07:00:00Z")),
            RUN_9,
        ),
        (
            commented(
                main_history([audit_run("FAILURE", "2026-11-27T09:00:02Z", steps=0)]),
                local_audit(),
            ),
            None,
        ),
    ],
    ids=[
        "local audit after a failed run",
        "local audit, no runs, red before",
        "bot login as REST gives it",
        "another login",
        "a user with the app's login",
        "another comment",
        "failed run after the local audit",
        "a run refused before any step, after the local audit",
    ],
)
def test_the_apps_local_audit_comment_counts_as_green_when_it_is_the_newest_result(history, failed):
    gh = FakeGh(history)

    assert adapter(gh).failed_audit() == failed
    assert "steps(first: 1) { totalCount }" in sent_query(gh.calls[0])


def results(head, *rows, login="the-app", kind="Bot"):
    """A `## Checks run locally` comment, as local-ci posts it."""
    table = "".join(f"| {name} | {result} |\n" for name, result in rows)
    body = (
        f"## Checks run locally\n\nOn Darwin arm64, at {head}, with devtool 2.33.0.\n\n"
        f"| Check | Result |\n|---|---|\n{table}\nGitHub still shows the jobs that couldn't start "
        "as failed. These results are the ones that count.\n"
    )
    return {"author": {"__typename": kind, "login": login}, "body": body}


HEAD_A, HEAD_B, HEAD_C = ("a" * 40, "b" * 40, "c" * 40)
RED = [commit(ci="FAILURE")] * 4


@pytest.mark.parametrize(
    ("comments", "streak"),
    [
        (
            [
                results(HEAD_A, ("build", "fail")),
                results(HEAD_B, ("build", "fail")),
                results(HEAD_C, ("build", "pass")),
            ],
            0,
        ),
        (
            [
                results(HEAD_A, ("build", "fail")),
                results(HEAD_B, ("build", "not run: no command")),
                results(HEAD_C, ("lint", "pass"), ("build", "fail")),
            ],
            3,
        ),
        ([results(HEAD_A, ("build", "fail")), results(HEAD_A, ("build", "fail"))], 1),
        ([results(HEAD_A, ("build", "fail"), login="someone")], 0),
        ([results(HEAD_A, ("build", "fail"), kind="User")], 0),
        ([results(HEAD_A, ("build", "pass"), ("claude-review", "fail"))], 0),
        (["## Retro notes\n\n- fine"], 0),
    ],
    ids=[
        "two red then green",
        "three red",
        "one per head",
        "another login",
        "a user with the app's login",
        "the review alone",
        "no results",
    ],
)
def test_with_local_ci_the_streak_is_the_trailing_failed_local_runs(comments, streak):
    gh = FakeGh(pr_reply(commits=RED, comments=comments))

    assert adapter(gh, local_ci=True).pull_request(40).ci_failure_streak == streak


def test_without_local_ci_the_streak_still_comes_from_githubs_check_runs():
    comments = [results(HEAD_A, ("build", "pass"))]
    gh = FakeGh(pr_reply(commits=RED, comments=comments))

    assert adapter(gh).pull_request(40).ci_failure_streak == 4


REVIEW_REFUSED = [commit(claude_review="FAILURE", ci="FAILURE")] * 3


def test_with_local_ci_githubs_failed_review_jobs_arent_review_rounds():
    comments = [
        results(head, ("build", "pass"), ("claude-review", "pass"))
        for head in (HEAD_A, HEAD_B, HEAD_C)
    ]
    gh = FakeGh(pr_reply(commits=REVIEW_REFUSED, comments=comments))

    assert adapter(gh, local_ci=True).pull_request(40).changes_requested == 0


def test_with_local_ci_each_head_whose_local_review_failed_is_a_review_round():
    comments = [
        results(HEAD_A, ("build", "pass"), ("claude-review", "fail")),
        results(HEAD_B, ("build", "pass"), ("claude-review", "fail")),
        results(HEAD_B, ("build", "pass"), ("claude-review", "fail")),
        results(HEAD_C, ("build", "fail"), ("claude-review", "fail")),
    ]
    gh = FakeGh(pr_reply(commits=[commit(ci="SUCCESS")], comments=comments))

    assert adapter(gh, local_ci=True).pull_request(40).changes_requested == 3


def test_with_local_ci_a_review_that_didnt_run_isnt_a_review_round():
    comments = [results(HEAD_A, ("build", "pass"), ("claude-review", "not run: no model"))]
    gh = FakeGh(pr_reply(commits=[commit(ci="SUCCESS")], comments=comments))

    assert adapter(gh, local_ci=True).pull_request(40).changes_requested == 0


def test_without_local_ci_review_rounds_still_come_from_githubs_check_runs():
    comments = [results(HEAD_A, ("claude-review", "pass"))]
    gh = FakeGh(pr_reply(commits=REVIEW_REFUSED, comments=comments))

    assert adapter(gh).pull_request(40).changes_requested == 3


def test_the_streak_reads_the_results_comment_local_ci_writes():
    def posted(head, result):
        pr = LocalPullRequest(7, "owner/repo", head, "main", "app/the-app", "t", "b")
        body = results_comment(pr, [("build", result), ("claude-review", "pass")])
        return {"author": {"__typename": "Bot", "login": "the-app"}, "body": body}

    comments = [posted(HEAD_A, "pass"), posted(HEAD_B, "fail"), posted(HEAD_C, "fail")]
    gh = FakeGh(pr_reply(commits=RED, comments=comments))

    assert adapter(gh, local_ci=True).pull_request(40).ci_failure_streak == 2


@pytest.mark.parametrize(
    ("comments", "passed"),
    [
        ([results(HEAD_A, ("build", "pass"), ("claude-review", "pass"))], True),
        ([results(HEAD_A, ("build", "pass"), ("claude-review", "fail"))], False),
        ([results(HEAD_A, ("build", "fail")), results(HEAD_A, ("build", "pass"))], True),
        ([results(HEAD_B, ("build", "pass"))], None),
        ([results(HEAD_A, ("build", "pass"), login="someone")], None),
    ],
    ids=["green", "review failed", "newest at the head", "an older head's", "another login"],
)
def test_with_local_ci_a_pr_says_whether_its_heads_local_run_passed(comments, passed):
    gh = FakeGh(pr_reply(commits=RED, comments=comments, head_oid=HEAD_A))

    pr = adapter(gh, local_ci=True).pull_request(40)

    assert (pr.head, pr.local_passed) == (HEAD_A, passed)


def test_without_local_ci_no_local_result_is_read():
    comments = [results(HEAD_A, ("build", "pass"))]
    gh = FakeGh(pr_reply(commits=RED, comments=comments, head_oid=HEAD_A))

    assert adapter(gh).pull_request(40).local_passed is None


REFUSED = audit_run("FAILURE", "2026-11-27T09:00:02Z", steps=0)


def audited_locally(history, i):
    """`history` with the app's local audit comment on commit `i`."""
    nodes = history["repository"]["defaultBranchRef"]["target"]["history"]["nodes"]
    nodes[i]["comments"] = {"nodes": [local_audit()]}
    return history


@pytest.mark.parametrize(
    ("history", "shas"),
    [
        (main_history([REFUSED]), [main_sha(0)]),
        (main_history(None, [REFUSED]), [main_sha(1)]),
        (
            main_history([REFUSED], [REFUSED], None, [REFUSED]),
            [main_sha(3), main_sha(1), main_sha(0)],
        ),
        (main_history([REFUSED], [audit_run("SUCCESS")], [REFUSED]), [main_sha(0)]),
        (main_history([REFUSED], [audit_run("FAILURE")], [REFUSED]), [main_sha(0)]),
        (audited_locally(main_history([REFUSED], [REFUSED], [REFUSED]), 1), [main_sha(0)]),
        (main_history([audit_run("FAILURE")]), []),
        (main_history([audit_run("SUCCESS")]), []),
        (main_history([REFUSED, audit_run("SUCCESS", "2026-11-27T09:10:00Z", run_id=10)]), []),
        (commented(main_history([REFUSED]), local_audit()), []),
        (main_history(None), []),
        (main_history([audit_run("FAILURE", "2026-11-27T08:55:00Z", run_id=8), REFUSED]), []),
        (main_history([REFUSED, audit_run(None, "2026-11-27T09:10:00Z", run_id=10)]), []),
    ],
    ids=[
        "refused at the head",
        "refused, before a commit with no run",
        "three refused merges, oldest first",
        "back to a green audit",
        "back to an audit that ran and failed",
        "back to a local audit",
        "ran and failed",
        "green",
        "a green re-run after it",
        "audited locally",
        "no runs",
        "a refused re-run of a run that failed",
        "a re-run in progress",
    ],
)
def test_the_unaudited_merges_are_mains_refused_audits_back_to_a_real_result(history, shas):
    gh = FakeGh(history)

    assert adapter(gh).unaudited_merges() == shas
    assert " oid" in sent_query(gh.calls[0])


REQUIRED = "# checks\nlint\npolicy / size\n"
LINT_RED = "`lint` (https://github.com/owner/repo/actions/runs/9), with no PR to blame"


@pytest.mark.parametrize(
    ("history", "red"),
    [
        ([[audit_run("FAILURE", name="lint")]], LINT_RED),
        ([[audit_run("SUCCESS", name="lint")], [audit_run("FAILURE", name="lint")]], None),
        ([[audit_run(None, name="lint")], [audit_run("FAILURE", name="lint")]], LINT_RED),
        ([[audit_run("FAILURE", name="build")]], None),
        (
            [
                [
                    audit_run("FAILURE", name="lint"),
                    audit_run("FAILURE", name="policy / size", run_id=10),
                ]
            ],
            LINT_RED + ", `policy / size` (https://github.com/owner/repo/actions/runs/10), "
            "with no PR to blame",
        ),
        (
            [
                [
                    audit_run("FAILURE", name="lint"),
                    audit_run("SUCCESS", "2026-11-27T09:00:00Z", 10, "lint"),
                ]
            ],
            None,
        ),
        ([None], None),
        ([[audit_run("FAILURE", name="lint", steps=0)]], None),
        ([[audit_run("CANCELLED", name="lint")], [audit_run("SUCCESS", name="lint")]], None),
        ([[audit_run("TIMED_OUT", name="lint")]], LINT_RED),
        ([[audit_run("FAILURE", name="lint", steps=0)], [audit_run("FAILURE", name="lint")]], None),
    ],
    ids=[
        "red",
        "green since",
        "still running",
        "not required",
        "two",
        "re-run green",
        "no runs",
        "refused before any step",
        "cancelled after green",
        "timed out",
        "red, then refused",
    ],
)
def test_main_is_red_when_a_required_checks_newest_completed_run_failed(history, red):
    gh = FakeGh(REQUIRED, main_history(*history))

    assert ", ".join(map(str, adapter(gh).red_checks())) == (red or "")
    assert gh.calls[0][0] == [
        "api",
        "repos/owner/repo/contents/.github/required-checks",
        "-H",
        "Accept: application/vnd.github.raw",
    ]


def merged_by(history, i, pr, *issues):
    """`history` with commit `i` merged by PR `pr`, which closed `issues`."""
    nodes = history["repository"]["defaultBranchRef"]["target"]["history"]["nodes"]
    closes = {"nodes": [{"number": n} for n in issues]}
    nodes[i]["associatedPullRequests"] = {
        "nodes": [{"number": pr, "closingIssuesReferences": closes}]
    }
    return history


LINT = "https://github.com/owner/repo/actions/runs/9"


@pytest.mark.parametrize(
    ("history", "blamed"),
    [
        (
            merged_by(
                main_history(
                    [audit_run("FAILURE", name="lint")], [audit_run("SUCCESS", name="lint")]
                ),
                0,
                40,
                12,
            ),
            RedCheck("lint", LINT, 40, (12,)),
        ),
        (
            merged_by(
                main_history(
                    [audit_run("FAILURE", name="lint")],
                    None,
                    [audit_run("FAILURE", name="lint")],
                    [audit_run("FAILURE", name="lint", steps=0)],
                    [audit_run("CANCELLED", name="lint")],
                    [audit_run("FAILURE", name="lint")],
                    [audit_run("SUCCESS", name="lint")],
                    [audit_run("FAILURE", name="lint")],
                ),
                5,
                38,
            ),
            RedCheck("lint", LINT, 38, ()),
        ),
        (
            merged_by(
                main_history(
                    [audit_run("FAILURE", name="lint")],
                    [audit_run("CANCELLED", name="lint")],
                    [audit_run("SUCCESS", name="lint")],
                ),
                0,
                40,
                12,
            ),
            RedCheck("lint", LINT, None),
        ),
        (
            merged_by(main_history([audit_run("FAILURE", name="lint")]), 0, 40, 12),
            RedCheck("lint", LINT, None),
        ),
        (
            main_history([audit_run("FAILURE", name="lint")], [audit_run("SUCCESS", name="lint")]),
            RedCheck("lint", LINT, None),
        ),
    ],
    ids=[
        "red since one commit",
        "the oldest of a red streak",
        "an unchecked commit below the oldest red one",
        "no green run in the commits read",
        "a commit with no PR",
    ],
)
def test_a_red_check_blames_the_pr_that_merged_the_oldest_commit_of_its_red_streak(history, blamed):
    gh = FakeGh(REQUIRED, history)

    assert adapter(gh).red_checks() == [blamed]
    assert "associatedPullRequests" in sent_query(gh.calls[1])
    assert sent_variables(gh.calls[1]) == ["owner=owner", "repo=repo"]


@pytest.mark.parametrize(
    ("check", "text"),
    [
        (
            RedCheck("lint", LINT, 40, (12, 13)),
            f"`lint` ({LINT}), turned red by PR #40 (closes #12, #13)",
        ),
        (RedCheck("lint", LINT, 40), f"`lint` ({LINT}), turned red by PR #40"),
        (RedCheck("lint", LINT, None), f"`lint` ({LINT}), with no PR to blame"),
    ],
    ids=["with issues", "closing none", "no PR"],
)
def test_a_red_checks_text_names_the_pr_it_blames(check, text):
    assert str(check) == text


def test_red_checks_name_each_red_check_with_the_pr_it_blames():
    history = main_history(
        [audit_run("FAILURE", name="lint"), audit_run("FAILURE", name="policy / size", run_id=10)],
        [audit_run("SUCCESS", name="lint")],
    )
    gh = FakeGh(REQUIRED, merged_by(history, 0, 40, 12))

    assert ", ".join(map(str, adapter(gh).red_checks())) == (
        f"`lint` ({LINT}), turned red by PR #40 (closes #12), "
        "`policy / size` (https://github.com/owner/repo/actions/runs/10), with no PR to blame"
    )


def test_a_repo_without_required_checks_has_no_red_checks():
    gh = FakeGh(GitHubError("gh api: HTTP 404: Not Found"))

    assert adapter(gh).red_checks() == []
    assert len(gh.calls) == 1


def test_a_required_checks_read_that_fails_otherwise_is_raised_not_taken_as_none():
    gh = FakeGh(GitHubError("gh api: HTTP 403: rate limited"))

    with pytest.raises(GitHubError, match="HTTP 403"):
        adapter(gh).red_checks()


@pytest.mark.parametrize(
    ("query", "reply", "read", "variables"),
    [
        (
            MILESTONE_QUERY,
            {"repository": {"issue": {"subIssues": {"nodes": []}}}},
            lambda github: github.milestone_issues(2),
            ["owner=owner", "repo=repo", "number=2"],
        ),
        (
            PULL_REQUEST_QUERY,
            pr_reply(commits=[commit()]),
            lambda github: github.pull_request(41),
            ["owner=owner", "repo=repo", "number=41"],
        ),
        (
            OPEN_PRS_QUERY,
            open_pr_reply(),
            lambda github: github.issue_prs(119),
            ["owner=owner", "repo=repo", "number=119", "branch=someone/119-ralph"],
        ),
        (
            STATUS_LOOKUP_QUERY,
            status_lookup([("PVTI_38", 2, "the-board")]),
            lambda github: github.set_status(38, "Done"),
            ["board_owner=the-board", "owner=owner", "repo=repo", "number=38", "project=2"],
        ),
    ],
    ids=["milestone issues", "pull request", "issue PRs", "status lookup"],
)
def test_each_graphql_read_sends_its_query_with_this_repo_and_the_number_asked_about(
    query, reply, read, variables
):
    gh = FakeGh(reply, {})

    read(adapter(gh, board_owner="the-board"))

    assert sent_query(gh.calls[0]) == f"query={query}"
    assert sent_variables(gh.calls[0]) == variables


def test_with_local_ci_a_results_comment_from_another_author_is_skipped_not_the_end():
    comments = [
        results(HEAD_A, ("build", "fail"), login="someone"),
        results(HEAD_B, ("build", "fail")),
    ]
    gh = FakeGh(pr_reply(commits=RED, comments=comments))

    assert adapter(gh, local_ci=True).pull_request(40).ci_failure_streak == 1


def test_with_local_ci_a_head_run_again_after_another_counts_as_the_newest():
    comments = [
        results(HEAD_A, ("build", "fail")),
        results(HEAD_B, ("build", "pass")),
        results(HEAD_A, ("build", "fail")),
    ]
    gh = FakeGh(pr_reply(commits=RED, comments=comments))

    assert adapter(gh, local_ci=True).pull_request(40).ci_failure_streak == 1


def test_with_local_ci_a_results_comment_that_names_no_head_still_counts():
    headless = results(HEAD_A, ("build", "fail"))
    headless = {**headless, "body": headless["body"].replace(f" at {HEAD_A},", "")}
    gh = FakeGh(pr_reply(commits=RED, comments=[headless]))

    assert adapter(gh, local_ci=True).pull_request(40).ci_failure_streak == 1


def history(commit_node):
    """A commit as the PR query's history gives it: each run's name, conclusion and start only."""
    rollup = commit_node["commit"]["statusCheckRollup"]
    runs = [
        {key: node[key] for key in ("name", "conclusion", "startedAt")} if node else node
        for node in rollup["contexts"]["nodes"]
    ]
    return {"commit": {"statusCheckRollup": {"contexts": {"nodes": runs}}}}


def test_pull_request_reads_step_counts_from_the_head_commit_alone():
    older = runs_commit(run("ci", "FAILURE", "2026-11-27T08:00:00Z"))
    head = runs_commit(
        run("ci", "CANCELLED", "2026-11-27T09:00:00Z", steps=0, run_id=900),
        run("build", "SUCCESS", "2026-11-27T09:00:00Z", run_id=901),
    )
    reply = pr_reply(commits=[history(older), history(head)])
    reply["repository"]["pullRequest"]["headCommit"] = {"nodes": [head]}

    pr = adapter(FakeGh(reply)).pull_request(41)

    assert pr.never_started == (Unstarted(900, ("ci",)),)
    assert pr.failed_checks == ()


def test_the_pr_query_asks_for_steps_and_workflow_runs_on_the_head_commit_only():
    history_part, head_part = PULL_REQUEST_QUERY.split("headCommit: commits(last: 1)")

    assert "commits(last: 100)" in history_part
    assert "steps" not in history_part
    assert "workflowRun" not in history_part
    assert "steps(first: 1) { totalCount }" in head_part
    assert "checkSuite { workflowRun { databaseId } }" in head_part


def test_pull_request_names_the_runs_of_the_heads_failed_size_and_codeowners():
    head = runs_commit(
        run("policy / size", "FAILURE", "2026-11-27T09:00:00Z", run_id=901),
        run("policy / codeowners", "FAILURE", "2026-11-27T09:00:00Z", run_id=902),
        run("policy / protected-paths", "FAILURE", "2026-11-27T09:00:00Z", run_id=903),
        run("approval / size", "SUCCESS", "2026-11-27T09:00:00Z", run_id=904),
        run("codeowners", "FAILURE", "2026-11-27T09:00:00Z", run_id=None),
    )

    pr = adapter(FakeGh(pr_reply(commits=[head]))).pull_request(41)

    assert pr.approval_runs == (901, 902)


def test_the_loops_comment_is_posted_as_the_app():
    gh, app = FakeGh(""), FakeGh("https://github.com/owner/repo/issues/7#issuecomment-1\n")

    adapter(gh, publish=app).comment(7, "Moved to In review.")

    assert gh.calls == []
    assert [args for args, _ in app.calls] == [
        ["issue", "comment", "7", "-R", "owner/repo", "--body-file", "-"]
    ]


def test_main_never_started_lists_the_runs_on_mains_newest_commit_cancelled_before_any_step():
    history = main_history(
        [job("ci-ios", "CANCELLED", 0, 900, note=NOT_ACQUIRED), job("lint", "CANCELLED", 2, 901)],
        [job("ci-ios", "CANCELLED", 0, 800)],  # an older commit's: main moved on
    )
    gh = FakeGh(history)

    assert adapter(gh).main_never_started() == (Unstarted(900, ("ci-ios",), NOT_ACQUIRED),)
    assert "history(first: 1)" in sent_query(gh.calls[0])
    assert "annotations(first: 1) { nodes { message } }" in sent_query(gh.calls[0])
    assert sent_variables(gh.calls[0]) == ["owner=owner", "repo=repo"]


def test_main_never_started_is_empty_for_a_main_head_with_no_checks_yet():
    assert adapter(FakeGh(main_history(None))).main_never_started() == ()


STRICT = {
    "type": "required_status_checks",
    "parameters": {"strict_required_status_checks_policy": True},
}
LOOSE = {
    "type": "required_status_checks",
    "parameters": {"strict_required_status_checks_policy": False},
}
NOT_PROTECTED = GitHubError(
    "gh api …/protection/required_status_checks: HTTP 404: Branch not protected"
)


@pytest.mark.parametrize(
    ("rules", "protection", "required"),
    [
        ([{"type": "pull_request"}, STRICT], None, True),
        ([LOOSE], NOT_PROTECTED, False),
        ([], NOT_PROTECTED, False),
        ([LOOSE], "true\n", True),
        ([], "false\n", False),
    ],
    ids=[
        "a ruleset's",
        "a ruleset's, not strict",
        "no rules",
        "branch protection's",
        "loose protection",
    ],
)
def test_requires_up_to_date_reads_the_default_branchs_rules_then_its_protection(
    rules, protection, required
):
    replies = ["main\n", json.dumps(rules)] + ([] if protection is None else [protection])
    gh = FakeGh(*replies)

    assert adapter(gh).requires_up_to_date() is required
    protection_call = [
        "api",
        "repos/owner/repo/branches/main/protection/required_status_checks",
        "--jq",
        ".strict",
    ]
    assert gh.calls == [
        (["api", "repos/owner/repo", "--jq", ".default_branch"], None),
        (["api", "repos/owner/repo/rules/branches/main"], None),
        *([] if protection is None else [(protection_call, None)]),
    ]


def test_requires_up_to_date_is_read_once_a_run():
    gh = FakeGh("main\n", json.dumps([STRICT]))
    github = adapter(gh)

    assert github.requires_up_to_date() is True
    assert github.requires_up_to_date() is True
    assert len(gh.calls) == 2


def test_requires_up_to_date_raises_on_any_other_protection_error():
    gh = FakeGh("main\n", "[]", GitHubError("HTTP 500: Server Error"))

    with pytest.raises(GitHubError, match="HTTP 500"):
        adapter(gh).requires_up_to_date()


LABEL = ["label", "create", "proposal", "-R", "owner/repo", "--force", "--color", "5319e7"]
LABEL += ["--description", "An improver proposal, waiting for the owner's decision"]


@pytest.mark.parametrize(
    ("inbox_url", "url"),
    [
        ("https://inbox.test/", "https://inbox.test/owner/repo/issues/65"),
        (None, "https://github.com/owner/repo/issues/65"),
    ],
    ids=["inbox", "no inbox"],
)
def test_propose_clears_the_milestone_then_labels_as_the_app_and_gives_where_to_decide_it(
    inbox_url, url
):
    app = FakeGh("", "")

    gh = FakeGh("")

    assert adapter(gh, inbox_url=inbox_url, publish=app).propose(65, 2, linked=False) == url
    assert gh.calls == [
        (["issue", "edit", "65", "-R", "owner/repo", "--remove-milestone"], None),
    ]
    assert app.calls == [
        (LABEL, None),
        (["issue", "edit", "65", "-R", "owner/repo", "--add-label", "proposal"], None),
    ]


def test_propose_takes_a_proposal_the_improver_linked_out_of_the_milestone_first():
    gh, app = FakeGh("123\n", "{}", ""), FakeGh("", "")

    url = adapter(gh, publish=app, inbox_url=None).propose(65, 2, linked=True)

    assert url == "https://github.com/owner/repo/issues/65"

    assert gh.calls == [
        (["api", "repos/owner/repo/issues/65", "--jq", ".id"], None),
        (
            [
                "api",
                "-X",
                "DELETE",
                "repos/owner/repo/issues/2/sub_issue",
                "-F",
                "sub_issue_id=123",
            ],
            None,
        ),
        (["issue", "edit", "65", "-R", "owner/repo", "--remove-milestone"], None),
    ]
    assert app.calls[-1] == (
        ["issue", "edit", "65", "-R", "owner/repo", "--add-label", "proposal"],
        None,
    )


def test_only_proposals_the_owner_approved_are_approved():
    listed = [
        {"number": 65},
        {"number": 66},
        {"number": 67, "pull_request": {}},
    ]
    gh = FakeGh(
        "".join(json.dumps(item) + "\n" for item in listed),
        events(("labeled", "plan-approved", "the-owner")),
        events(("labeled", "plan-approved", "some-app[bot]")),
    )

    assert adapter(gh).approved_proposals() == [65]
    path = "repos/owner/repo/issues?labels=proposal,plan-approved&state=open&per_page=100"
    assert [args for args, _ in gh.calls] == [
        ["api", "--paginate", path, "--jq", ".[]"],
        ["api", "--paginate", "repos/owner/repo/issues/65/events", "--jq", ".[]"],
        ["api", "--paginate", "repos/owner/repo/issues/66/events", "--jq", ".[]"],
    ]


MILESTONE_OF_PARENT = ["api", "repos/owner/repo/issues/2", "--jq", ".milestone.number // empty"]


def test_adopt_makes_the_proposal_a_sub_issue_in_the_parents_milestone_and_unlabels_it():
    gh = FakeGh("123\n", "{}", "8\n", "{}", "")

    adapter(gh).adopt(65, 2, linked=False)

    assert gh.calls == [
        (["api", "repos/owner/repo/issues/65", "--jq", ".id"], None),
        (
            ["api", "-X", "POST", "repos/owner/repo/issues/2/sub_issues", "-F", "sub_issue_id=123"],
            None,
        ),
        (MILESTONE_OF_PARENT, None),
        (["api", "-X", "PATCH", "repos/owner/repo/issues/65", "-F", "milestone=8"], None),
        (["issue", "edit", "65", "-R", "owner/repo", "--remove-label", "proposal"], None),
    ]


def test_adopt_of_a_linked_proposal_under_a_parent_with_no_milestone_only_unlabels_it():
    gh = FakeGh("\n", "")

    adapter(gh).adopt(65, 2, linked=True)

    assert gh.calls == [
        (MILESTONE_OF_PARENT, None),
        (["issue", "edit", "65", "-R", "owner/repo", "--remove-label", "proposal"], None),
    ]
