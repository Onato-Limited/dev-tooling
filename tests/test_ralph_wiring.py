import io
import subprocess
import sys
from importlib.resources import files
from pathlib import Path

import pytest

from devtool.gh import GitHubError
from devtool.ralph import branch_name
from devtool.ralph_session import Bot
from devtool.ralph_wiring import CommandDevices, DevicesError, approver, bot, notifier


def test_the_default_prompt_names_no_project_and_has_the_placeholders_and_the_lines_read_back():
    prompt = files("devtool").joinpath("ralph_prompt.md").read_text()

    assert all(
        part in prompt for part in ("{issue}", "{branch}", "`PR: #<number>`", "`NEEDS_HUMAN: ")
    )
    assert not [name for name in ("onato", "bench") if name in prompt.lower()]
    assert "GH_TOKEN" not in prompt  # the session's gh reads a token file; there's none to read


def test_the_default_prompt_runs_the_mutation_test_and_kills_survivors_with_tests():
    prompt = " ".join(files("devtool").joinpath("ralph_prompt.md").read_text().split())

    assert "lists `make mutation-test`, also run `make mutation-test BASE=origin/main`" in prompt
    assert "for each mutant it reports, add a test that fails on it" in prompt
    assert "Never weaken a test, or mark code `no mutate`, to kill one" in prompt
    assert "say why in the PR body" in prompt


def test_the_branch_name_is_the_prefix_then_the_issue():
    assert branch_name("someone", 7) == "someone/7-ralph"


class FakeRun:
    """Answers each command with the next (exit, stdout, stderr) and records what ran."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        code, out, err = self.replies.pop(0)
        return subprocess.CompletedProcess(args, code, out, err)


def test_the_devices_are_the_issues_the_list_command_prints(tmp_path):
    run = FakeRun((0, "7\n12\n", ""))

    assert CommandDevices(
        "scripts/devices list", "scripts/devices prune", tmp_path, run
    ).issues() == [7, 12]
    args, kwargs = run.calls[0]
    assert (args, kwargs["cwd"]) == (["scripts/devices", "list"], tmp_path)


def test_a_list_command_that_fails_raises_naming_it_and_its_error(tmp_path):
    run = FakeRun((1, "", "no pool\n"))
    devices = CommandDevices("scripts/devices list", "scripts/devices prune", tmp_path, run)

    with pytest.raises(DevicesError, match=r"^scripts/devices list failed \(exit 1\): no pool$"):
        devices.issues()


def test_a_list_command_that_prints_something_else_raises_saying_what_it_must_print(tmp_path):
    run = FakeRun((0, "issue-7\n", ""))
    devices = CommandDevices("scripts/devices list", "scripts/devices prune", tmp_path, run)

    with pytest.raises(DevicesError) as error:
        devices.issues()

    assert str(error.value) == (
        "scripts/devices list printed 'issue-7': it must print one issue number per line"
    )


def test_a_device_is_pruned_with_the_prune_command_and_its_issue(tmp_path):
    run = FakeRun((0, "", ""))

    failed = CommandDevices("scripts/devices list", "scripts/devices prune", tmp_path, run).prune(7)

    assert failed is None
    assert run.calls[0][0] == ["scripts/devices", "prune", "7"]


def test_a_prune_that_fails_says_what_ran_and_its_error(tmp_path):
    run = FakeRun((2, "", "leased to 'issue-7 bench'\n"))

    failed = CommandDevices("scripts/devices list", "scripts/devices prune", tmp_path, run).prune(7)

    assert failed == "scripts/devices prune 7 failed (exit 2): leased to 'issue-7 bench'"


def test_notify_prints_the_message_and_runs_the_project_command_in_the_checkout(capsys, tmp_path):
    run = FakeRun((0, "", ""))

    notifier("scripts/notify --quiet", tmp_path, run)("Ralph loop stopped: milestone complete.")

    assert run.calls[0][1]["cwd"] == tmp_path

    assert capsys.readouterr().out == "Ralph loop stopped: milestone complete.\n"
    assert run.calls[0][0] == [
        "scripts/notify",
        "--quiet",
        "Ralph loop stopped: milestone complete.",
    ]


def test_without_a_notify_command_the_message_is_only_printed(capsys):
    run = FakeRun()

    notifier(None, Path("."), run)("Ralph loop stopped: milestone complete.")

    assert (capsys.readouterr().out, run.calls) == ("Ralph loop stopped: milestone complete.\n", [])


def test_the_approver_is_the_login_gh_is_signed_in_as_exactly_as_github_returns_it():
    calls = []

    login = approver(lambda args, stdin: calls.append(args) or "The-Owner\n")

    assert (login, calls) == ("The-Owner", [["api", "user", "--jq", ".login"]])


def test_the_bot_is_the_app_slug_and_its_bot_users_id():
    calls = []

    found = bot("some-app", lambda args, stdin: calls.append(args) or "123\n")

    assert (found, calls) == (Bot("some-app", 123), [["api", "users/some-app[bot]", "--jq", ".id"]])


def test_a_bot_lookup_that_fails_raises_the_github_error():
    def refused(args, stdin):
        raise GitHubError("gh api users/some-app[bot] failed: HTTP 404")

    with pytest.raises(GitHubError, match=r"users/some-app\[bot\] failed: HTTP 404"):
        bot("some-app", refused)


def prompt_text():
    return " ".join(files("devtool").joinpath("ralph_prompt.md").read_text().split())


def test_a_check_only_the_owners_approval_passes_is_not_fixed_with_commits():
    prompt = prompt_text()

    assert "don't try to make it pass with more commits" in prompt
    assert (
        "When either fails, request {approver}'s review "
        "(`gh pr edit <number> --add-reviewer {approver}`)" in prompt
    )
    assert "already requested" not in prompt
    assert "label" not in prompt.replace("plan-approved", "").lower()


def test_the_approval_request_is_in_the_brief_not_the_pr_body():
    prompt = prompt_text()

    assert (
        "name the check, and why the PR needs it, in the brief's `## Why this needs you`" in prompt
    )
    assert "Keep all this out of the PR body" in prompt
    assert "`NEEDS_HUMAN: PR #<number> needs your approval: <one-line reason>`" in prompt
    assert "say why in its body" not in prompt


def test_a_resumed_session_answers_the_owners_pr_comment_by_comment_or_by_commit():
    prompt = prompt_text()

    assert "read the latest comments on the issue and on that PR" in prompt
    assert (
        "When {approver} commented on the PR, that comment is why you were resumed: answer a "
        "question in a PR comment, make a change they asked for, or both" in prompt
    )
    assert "set its `## Why this needs you` to what you still need from them" in prompt


def test_the_prompt_says_the_loop_merges_an_approved_green_pr_or_else_resumes_the_issue():
    assert (
        "Once {approver} approves the PR, the loop merges it itself if every check then passes "
        "and no review thread is open. Otherwise it moves the issue back to Todo, and a resumed "
        "session finishes the PR." in prompt_text()
    )


class Recording(io.StringIO):
    def __init__(self):
        super().__init__()
        self.at_flush = []

    def flush(self):
        self.at_flush.append(self.getvalue())


def test_each_message_reaches_stdout_before_the_notify_command_runs(monkeypatch):
    out = Recording()
    monkeypatch.setattr(sys, "stdout", out)
    seen = []

    notifier("notify", Path("."), lambda args, **kw: seen.append(list(out.at_flush)))("one")

    assert seen == [["one\n"]]


def test_a_resumed_session_re_runs_the_checks_that_failed_before_the_approval():
    text = prompt_text()

    assert (
        "That session re-runs each `pull_request` run whose `size` or `codeowners` failed before "
        "the approval (`gh run rerun <run-id> --failed`): the approving review's own run passes, "
        "but where `main` is protected the earlier failure keeps blocking the merge until it is "
        "re-run." in text
    )
    assert (
        "If GitHub refuses the re-run, carry on when the PR isn't blocked by it; otherwise stop "
        "with `NEEDS_HUMAN: PR #<number> needs a re-run of <check>: the app has no Actions "
        "permission`." in text
    )


def test_a_resumed_session_posts_its_own_retro_heading():
    assert "a resumed session heads its comment `## Retro notes (resumed)`" in prompt_text()


def test_after_resolving_threads_the_session_re_runs_the_prs_latest_threads_check():
    prompt = prompt_text()

    assert (
        "After resolving threads, re-run the PR's latest `review-threads` run "
        "(`gh run rerun <run-id>`): resolving a thread starts no run, and where `threads` is a "
        "required check its last red run keeps blocking the merge." in prompt
    )
    assert (
        "`NEEDS_HUMAN: PR #<number> needs a re-run of review-threads: the app has no Actions "
        "permission`" in prompt
    )


def test_before_the_push_that_opens_the_pr_the_session_runs_the_review_locally():
    assert (
        "Before the push that opens the PR, write its body to a file and run `{devtool} review "
        "--local --base origin/main --body-file <file>`. Fix each hard finding and run it once "
        "more, at most twice in all. Fix or answer in the PR body each finding still open after "
        "that, hard or judgement, and leave it to the PR's own review. The local review posts "
        "nothing and decides nothing." in prompt_text()
    )


def test_before_the_push_the_session_checks_the_pr_body_against_the_branch():
    assert (
        "Before that push, check the PR body: each new test is named with how it was seen "
        "failing; every count in it comes from the files, not from memory; every commit SHA it "
        "names is one `git log` shows; and the checks it says passed ran to the end, not in the "
        "background." in prompt_text()
    )


def test_a_test_that_passed_from_the_start_names_the_mutant_it_kills_instead():
    assert (
        "A test added for coverage, or a guard that passed from the start, names instead the "
        "mutant from `make mutation-test` that it kills, or, where the project has none, says it "
        "passed from the start and why it is kept." in prompt_text()
    )


def test_before_the_first_push_the_session_runs_local_ci_on_its_branch():
    assert (
        "Before the first push, run `{devtool} local-ci` with no PR number: it runs the "
        "project's checks on the branch as committed, and posts nothing. Fix each check that "
        "fails; one that needs approval is decided on the PR. A check that is `not run` is the "
        "base branch's to fix: carry on. So is a run that says why it ran nothing, unless the "
        "reason is uncommitted changes: commit them and run it again." in prompt_text()
    )
