import io
import os
import re
import subprocess
import sys
import time
import urllib.request
from dataclasses import replace
from datetime import datetime

import pytest
from ralph_fakes import FakeGitHub, FakeSession

from devtool import cli, local_ci_run, ralph_command
from devtool.gh import GitHubError
from devtool.ralph import TODO, Issue, Outcome, PullRequest
from devtool.ralph_command import NoDevices, Parts, assemble, branch_prefix, main, progress
from devtool.ralph_config import Config, ConfigError
from devtool.ralph_runs import Runs
from devtool.ralph_session import Bot
from devtool.ralph_token import TokenError
from devtool.ralph_wiring import CommandDevices, DevicesError
from devtool.review_threads import QueryError

CONFIG = Config(
    app_id="1", installation_id="2", app_slug="some-app", board_owner="someone", board_number=3,
    merge_mode="label", review_check="review / claude", audit_check="audit / main",
    update_hook="scripts/after-merge", inbox_url="https://mac.tail1234.ts.net",
)  # fmt: skip
REQUIRED = (
    "app_id=1\ninstallation_id=2\napp_slug=some-app\nboard_owner=someone\nboard_number=3\n"
    "merge_mode=auto\n"
)
GH = {
    ("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"): "owner/repo\n",
    ("api", "user", "--jq", ".login"): "The-Owner\n",
    ("api", "users/some-app[bot]", "--jq", ".id"): "123\n",
}


def gh(args, stdin):
    return GH[tuple(args)]


def git_identity(user="", email="someone@example.com"):
    def run(args, **kwargs):
        assert args[0] != "git" or args[2] != "None", args
        out = user if args[-1] == "github.user" else email
        return subprocess.CompletedProcess(args, 0 if out else 1, out, "")

    return run


def parts(tmp_path, config=CONFIG):
    return assemble(config, tmp_path, gh, git_identity(), subprocess.Popen, {}, tokens=None)


def test_the_adapter_and_session_are_built_from_the_config_and_what_github_says(tmp_path):
    built = parts(tmp_path)

    github, session = built.github, built.session
    assert f"{github.owner}/{github.repo} {github.board_owner}/{github.board_number}" == (
        "owner/repo someone/3"
    )
    assert [github.review_check, github.audit_check, github.merge_mode, github.approver] == [
        "review / claude", "audit / main", "label", "The-Owner"
    ]  # fmt: skip
    assert [session.bot, session.update_hook, session.repo] == [
        Bot("some-app", 123), "scripts/after-merge", tmp_path
    ]  # fmt: skip
    assert github.branch_prefix == session.branch_prefix == "someone"
    assert github.approver == session.approver == "The-Owner"
    assert github.bot == "some-app[bot]"
    assert github.inbox_url == "https://mac.tail1234.ts.net"


def test_the_check_before_the_loop_mints_a_token(tmp_path):
    minted = []
    tokens = type("Tokens", (), {"current": lambda self: minted.append(1) or "ghs_bot"})()

    assemble(CONFIG, tmp_path, gh, git_identity(), subprocess.Popen, {}, tokens=tokens).preflight()

    assert minted == [1]


def test_the_sessions_model_and_fallback_come_from_the_config(tmp_path):
    built = parts(tmp_path, replace(CONFIG, model="big", fallback_model="small"))

    assert (built.session.model, built.session.fallback_model) == ("big", "small")


def test_a_session_path_entry_starting_with_a_tilde_is_from_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")

    built = parts(tmp_path, replace(CONFIG, session_path="~/bin:~:tools/bin"))

    assert built.session.session_path == f"/home/someone/bin:/home/someone:{tmp_path}/tools/bin"


def test_a_doubled_slash_after_the_tilde_is_still_from_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/someone")

    built = parts(tmp_path, replace(CONFIG, session_path="~//bin"))

    assert built.session.session_path == "/home/someone/bin"


def test_a_session_path_entry_naming_another_user_is_from_the_checkout(tmp_path):
    built = parts(tmp_path, replace(CONFIG, session_path="~nobody-here/bin"))

    assert built.session.session_path == f"{tmp_path}/~nobody-here/bin"


def test_a_relative_session_path_is_resolved_against_the_checkout(tmp_path):
    built = parts(tmp_path, replace(CONFIG, session_path="tools/bin:/opt/bin"))

    assert built.session.session_path == f"{tmp_path}/tools/bin:/opt/bin"


def test_the_session_and_adapter_run_what_the_loop_was_given(tmp_path):
    run, tokens, environ = git_identity(), object(), {"PATH": "/usr/bin"}
    built = assemble(CONFIG, tmp_path, gh, run, subprocess.Popen, environ, tokens=tokens)

    session = built.session
    assert (session.run, session.start, session.environ, session.tokens) == (
        run, subprocess.Popen, environ, tokens
    )  # fmt: skip
    assert session.now == datetime.now
    assert built.github.run is gh


@pytest.mark.parametrize(
    "commands", [{"cleanup_list": "scripts/devices list"}, {"cleanup_prune": "scripts/prune"}]
)
def test_one_cleanup_command_without_the_other_gives_no_devices(tmp_path, commands):
    assert isinstance(parts(tmp_path, replace(CONFIG, **commands)).devices, NoDevices)


def test_devices_come_from_the_cleanup_commands_and_without_them_there_are_none(tmp_path):
    config = replace(
        CONFIG, cleanup_list="scripts/devices list", cleanup_prune="scripts/devices prune"
    )

    run = git_identity()
    devices = assemble(config, tmp_path, gh, run, subprocess.Popen, {}, tokens=None).devices

    assert isinstance(devices, CommandDevices)
    assert (devices.list_command, devices.prune_command) == (
        "scripts/devices list",
        "scripts/devices prune",
    )
    assert devices.repo == tmp_path
    assert devices.run is run
    assert isinstance(parts(tmp_path).devices, NoDevices)
    assert (NoDevices().issues(), NoDevices().prune(7)) == ([], None)


def test_the_notifier_runs_the_projects_notify_command_in_the_checkout(tmp_path):
    ran = []
    identity = git_identity()
    run = lambda args, **kwargs: ran.append((args, kwargs)) or identity(args, **kwargs)  # noqa: E731
    config = replace(CONFIG, notify="scripts/notify")
    built = assemble(config, tmp_path, gh, run, subprocess.Popen, {}, tokens=None)

    built.notify("stopped")

    assert ran[-1] == (["scripts/notify", "stopped"], {"cwd": tmp_path, "check": False})


def test_the_improver_runs_only_when_the_project_has_its_prompt(tmp_path):
    assert parts(tmp_path).improves is False
    (tmp_path / ".ralph").mkdir()
    (tmp_path / ".ralph" / "IMPROVE.md").write_text("Review {prs}.\n")
    assert parts(tmp_path).improves is True


def test_the_branch_prefix_is_the_github_user_or_else_the_emails_name_or_says_to_set_one(tmp_path):
    named = [("someone", "x@example.com"), ("", "123+someone@users.noreply.github.com"),
             ("", "someone@example.com")]  # fmt: skip
    assert {branch_prefix(git_identity(*identity), tmp_path) for identity in named} == {"someone"}
    with pytest.raises(ConfigError, match="git config github.user <login>"):
        branch_prefix(git_identity(user="", email=""), tmp_path)


def config_file(tmp_path, text=REQUIRED):
    (tmp_path / ".ralph").mkdir(exist_ok=True)
    (tmp_path / ".ralph" / "config").write_text(text)


class Connect:
    """Hands `main` the parts it would build, and records whether it was asked."""

    def __init__(self, built=None, fails=None):
        self.built, self.fails, self.calls = built, fails, 0

    def __call__(self, config, repo, local_ci):
        self.calls += 1
        self.local_ci = local_ci
        if self.fails:
            raise self.fails
        return self.built


def test_a_bad_config_prints_its_error_and_exits_1_before_touching_github(
    tmp_path, capsys, monkeypatch
):
    config_file(tmp_path, "app_id=1\n")
    monkeypatch.chdir(tmp_path)
    connect = Connect()

    assert main(["--milestone", "2"], connect=connect) == 1
    assert "is missing installation_id" in capsys.readouterr().out
    assert connect.calls == 0


def test_a_dry_run_prints_the_next_issue_and_starts_nothing(tmp_path, capsys):
    config_file(tmp_path)
    mint = Failing(TokenError("a dry run minted a token"))
    built = Parts(FakeGitHub([Issue(7, TODO)]), None, NoDevices(), None, False, mint)

    assert main(["--milestone", "2", "--dry-run"], repo=tmp_path, connect=Connect(built)) == 0
    assert capsys.readouterr().out == "Next: #7\n"


class Unreachable(FakeGitHub):
    def milestone_issues(self, milestone):
        raise GitHubError("gh api graphql failed: HTTP 502")


def test_a_dry_run_that_fails_on_github_only_prints_its_error(tmp_path, capsys):
    config_file(tmp_path)
    notes = []
    built = Parts(Unreachable([]), None, NoDevices(), notes.append, False)

    assert main(["--milestone", "2", "--dry-run"], repo=tmp_path, connect=Connect(built)) == 1
    assert capsys.readouterr().out == "Ralph loop stopped: gh api graphql failed: HTTP 502\n"
    assert notes == []


def test_without_connect_main_builds_the_live_parts(tmp_path, capsys, monkeypatch):
    config_file(tmp_path)
    built = Parts(FakeGitHub([Issue(7, TODO)]), None, NoDevices(), None, improves=False)
    monkeypatch.setattr(ralph_command, "assemble", lambda *args, **kwargs: built)

    assert main(["--milestone", "2", "--dry-run"], repo=tmp_path) == 0
    assert capsys.readouterr().out == "Next: #7\n"


def test_a_lookup_that_fails_stops_with_its_error_before_any_session(tmp_path, capsys):
    config_file(tmp_path)
    failed = GitHubError("gh api users/some-app[bot] failed: HTTP 404")

    assert main(["--milestone", "2"], repo=tmp_path, connect=Connect(fails=failed)) == 1
    assert capsys.readouterr().out == f"Ralph loop stopped: {failed}\n"


class Failing:
    """A session, devices, or the check before the loop, whose first call raises `error`."""

    def __init__(self, error):
        self.error = error

    def __call__(self):
        raise self.error

    def work(self, issue, while_running):
        raise self.error

    def issues(self):
        raise self.error


NO_KEY = "Ralph loop can't start: no private key for the some-app GitHub App in the login keychain"
NO_MINT = "Ralph loop can't get a GitHub token: POST /app/installations/2/access_tokens: HTTP 502"
NO_LIST = "scripts/devices list failed (exit 1): no pool"


@pytest.mark.parametrize(
    ("where", "error", "stop"),
    [
        ("start", TokenError(NO_KEY), NO_KEY),
        ("session", TokenError(NO_MINT), NO_MINT),
        ("devices", DevicesError(NO_LIST), f"Ralph loop stopped: {NO_LIST}"),
    ],
    ids=["a key missing at the start", "a mint that fails in a session", "a device list"],
)
def test_an_error_stops_the_loop_through_notify_only_and_exits_1(
    tmp_path, capsys, where, error, stop
):
    config_file(tmp_path)
    notes = []
    github = FakeGitHub([] if where == "devices" else [Issue(7, TODO)])
    fail = Failing(error)
    said = []
    preflight = fail if where == "start" else nothing
    built = Parts(github, fail, fail, notes.append, False, preflight, said.append)

    assert main(["--milestone", "2"], repo=tmp_path, connect=Connect(built)) == 1
    assert notes == [stop]  # a TokenError already says "Ralph loop can't …"
    assert said[-1:] == [stop]
    assert capsys.readouterr().out == ""
    if where == "start":  # nothing was taken, so no issue is left in In progress
        assert github.moves == []


def nothing():
    pass


def test_devtool_ralph_runs_on_the_project_in_the_current_directory(tmp_path, capsys, monkeypatch):
    config_file(tmp_path, "app_id=1\n")
    monkeypatch.chdir(tmp_path)

    assert cli.main(["ralph", "--milestone", "2"]) == 1
    assert f"{tmp_path}/.ralph/config is missing installation_id" in capsys.readouterr().out


def test_a_run_gets_the_iteration_cap_and_the_improver_and_tells_only_the_owner(tmp_path, capsys):
    config_file(tmp_path)
    notes = []
    github = FakeGitHub([Issue(7, TODO), Issue(8, TODO)])
    session = FakeSession(github, {7: (Outcome(pr=40), PullRequest(40), False)})
    built = Parts(github, session, NoDevices(), notes.append, improves=True)

    assert (
        main(["--milestone", "2", "--max-iterations", "1"], repo=tmp_path, connect=Connect(built))
        == 0
    )
    assert notes[-1].startswith("Ralph loop stopped: iteration cap (1) reached.")
    assert (session.improved, capsys.readouterr().out) == ([((40,), 1)], "")


def test_the_loop_gets_the_checkout_and_really_sleeps(tmp_path, monkeypatch):
    config_file(tmp_path)
    connected, ran = [], []
    built = Parts(FakeGitHub([]), None, NoDevices(), None, improves=False)
    monkeypatch.setattr(ralph_command.ralph, "run", lambda *args, **kwargs: ran.append(args))

    def connect(config, repo, local_ci):
        connected.append(repo)
        return built

    assert main(["--milestone", "2"], repo=tmp_path, connect=connect) == 0
    assert connected == [tmp_path]
    assert ran[0][4:6] == (time.time, time.sleep)


def test_its_help_names_the_command_and_says_what_each_option_is_for(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "500")

    with pytest.raises(SystemExit):
        main(["--help"])

    out = capsys.readouterr().out
    helps = {line.rsplit("  ", 1)[-1] for line in out.splitlines()}  # each after its option
    assert out.startswith("usage: devtool ralph ")
    assert "Run the Ralph loop on a milestone of the project in the current directory" in out
    assert {
        "the parent issue",
        "print the next issue and stop",
        "sessions to start at most; 0 for no cap",
        "for when Actions can't run: count the PRs' local-ci runs, not their check runs",
    } <= helps


def test_without_a_milestone_it_says_one_is_required(capsys):
    with pytest.raises(SystemExit):
        main([])

    assert "the following arguments are required: --milestone" in capsys.readouterr().err


@pytest.mark.parametrize(("argv", "listed"), [([], [2]), (["--dry-run"], [])])
def test_a_loop_is_marked_as_running_until_it_ends_but_a_dry_run_is_not(tmp_path, argv, listed):
    config_file(tmp_path)
    seen = []

    class Watched(FakeGitHub):
        def milestone_issues(self, milestone):
            seen.append([loop.milestone for loop in Runs(tmp_path).loops()])
            return super().milestone_issues(milestone)

    github = Watched([])
    built = Parts(github, FakeSession(github, {}), NoDevices(), lambda _: None, improves=False)

    assert main(["--milestone", "2", *argv], repo=tmp_path, connect=Connect(built)) == 0
    assert seen[0] == listed
    assert Runs(tmp_path).loops() == []


def test_a_live_run_mints_as_the_configured_app_reading_its_key_only_to_sign(tmp_path, monkeypatch):
    built, read = {}, []
    monkeypatch.setattr(ralph_command, "assemble", lambda *args, **kwargs: built.update(kwargs))
    monkeypatch.setattr(ralph_command, "keychain_key", lambda slug, run: read.append(slug) or "key")
    signer = lambda key, run: lambda data: f"{key} signed {data.decode()}".encode()  # noqa: E731
    monkeypatch.setattr(ralph_command, "openssl_signer", signer)

    ralph_command.live(CONFIG, tmp_path, False)

    tokens = built["tokens"]
    assert (tokens.app_id, tokens.installation_id, read) == ("1", "2", [])
    assert (tokens.sign(b"claims"), read) == (b"key signed claims", ["some-app"])


def test_a_progress_line_starts_with_the_time_and_indents_what_follows():
    out = io.StringIO()

    progress(lambda: datetime(2026, 12, 3, 16, 9, 59), out)(
        "#17 started: a title\nlog x, worktree y"
    )

    assert out.getvalue() == "16:09 #17 started: a title\n      log x, worktree y\n"


def test_a_run_says_its_progress_through_the_parts(tmp_path):
    config_file(tmp_path)
    said = []
    github = FakeGitHub([Issue(7, TODO)])
    session = FakeSession(github, {7: (Outcome(pr=40), PullRequest(40), False)})
    built = Parts(github, session, NoDevices(), [].append, improves=False, say=said.append)

    assert main(["--milestone", "2"], repo=tmp_path, connect=Connect(built)) == 0
    assert (said[:1], said[-1:]) == (
        ["Ralph loop on #2: 1 issue to go, next #7"],
        ["Ralph loop stopped: milestone complete."],
    )


def test_the_loop_and_its_sessions_print_progress_to_the_same_terminal(tmp_path, capsys):
    built = parts(tmp_path)

    built.say("a line")

    assert built.session.say is built.say
    assert re.fullmatch(r"\d\d:\d\d a line\n", capsys.readouterr().out)


def test_the_iteration_cap_is_3_unless_given(tmp_path):
    config_file(tmp_path)
    notes = []
    issues = [7, 8, 9, 10]
    github = FakeGitHub([Issue(n, TODO) for n in issues])
    runs = {n: (Outcome(pr=n + 33), PullRequest(n + 33), False) for n in issues}
    built = Parts(github, FakeSession(github, runs), NoDevices(), notes.append, improves=False)

    assert main(["--milestone", "2"], repo=tmp_path, connect=Connect(built)) == 0
    assert notes[-1].startswith("Ralph loop stopped: iteration cap (3) reached.")


def test_a_live_run_retries_githubs_5xx_answers_with_a_real_sleep_and_says_each(
    tmp_path, monkeypatch, capsys
):
    given = []
    monkeypatch.setattr(ralph_command, "assemble", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        ralph_command, "runner", lambda run, sleep=None, say=None: given.append((sleep, say))
    )

    ralph_command.live(CONFIG, tmp_path, False)
    [(sleep, say)] = given
    say("gh api graphql failed with HTTP 504")

    assert sleep == ralph_command.time.sleep
    assert re.fullmatch(r"\d\d:\d\d gh api graphql failed with HTTP 504\n", capsys.readouterr().out)


def test_the_adapter_counts_local_runs_only_in_local_mode(tmp_path):
    assert parts(tmp_path).github.local_ci is False
    local = assemble(
        CONFIG, tmp_path, gh, git_identity(), subprocess.Popen, {}, tokens=None, local_ci=True
    )
    assert local.github.local_ci is True


@pytest.mark.parametrize(("argv", "local_ci"), [([], False), (["--local-ci"], True)])
def test_local_ci_puts_the_loop_in_local_mode(tmp_path, argv, local_ci):
    config_file(tmp_path)
    connect = Connect(Parts(FakeGitHub([Issue(7, TODO)]), None, NoDevices(), None, improves=False))

    main(["--milestone", "2", "--dry-run", *argv], repo=tmp_path, connect=connect)

    assert connect.local_ci is local_ci


def local_parts(tmp_path):
    return assemble(
        CONFIG, tmp_path, gh, git_identity(), subprocess.Popen, {}, tokens=None, local_ci=True
    )


def test_only_local_mode_hands_the_loop_a_local_ci_runner(tmp_path):
    assert parts(tmp_path).local_ci is None
    assert callable(local_parts(tmp_path).local_ci)


def test_the_runner_runs_local_ci_merge_or_only_its_merge_step(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        local_ci_run, "run", lambda n, forge, merge: seen.append(("run", n, merge, forge.root))
    )
    monkeypatch.setattr(
        local_ci_run, "merge_posted", lambda n, forge: seen.append(("merge", n, forge.root))
    )
    runner = local_parts(tmp_path).local_ci

    runner(7, False)
    runner(8, True)

    assert seen == [("run", 7, True, tmp_path), ("merge", 8, tmp_path)]


@pytest.mark.parametrize(
    "error",
    [
        GitHubError("HTTP 502"),
        QueryError("HTTP 502"),
        TokenError("HTTP 502"),
        ConfigError("HTTP 502"),
    ],
)
def test_a_runner_that_github_refuses_says_so_and_the_loop_carries_on(
    tmp_path, monkeypatch, capsys, error
):
    def refused(number, forge):
        raise error

    monkeypatch.setattr(local_ci_run, "merge_posted", refused)

    local_parts(tmp_path).local_ci(8, True)

    assert re.search(r"\d\d:\d\d PR #8: local-ci couldn't run: HTTP 502\n", capsys.readouterr().out)


def test_the_loop_is_given_the_runner_it_was_built_with(tmp_path, monkeypatch):
    config_file(tmp_path)
    given = {}
    monkeypatch.setattr(
        ralph_command.ralph, "run", lambda *args, **kwargs: given.update(kwargs) or "done"
    )
    runner = object()
    built = Parts(FakeGitHub([]), None, NoDevices(), print, False, local_ci=runner)

    main(["--milestone", "2", "--local-ci"], repo=tmp_path, connect=Connect(built))

    assert given["local_ci"] is runner


def test_only_local_mode_hands_the_loop_a_local_audit(tmp_path):
    assert parts(tmp_path).local_audit is None
    assert callable(local_parts(tmp_path).local_audit)


@pytest.mark.parametrize(("status", "posted"), [(0, True), (1, False)])
def test_the_local_audit_runs_local_ci_audit_and_says_if_it_posted(
    tmp_path, monkeypatch, status, posted
):
    seen = []
    monkeypatch.setattr(
        local_ci_run, "audit_posted", lambda sha, forge: seen.append((sha, forge.root)) or status
    )

    assert local_parts(tmp_path).local_audit("5ca1ab1e") is posted
    assert seen == [("5ca1ab1e", tmp_path)]


@pytest.mark.parametrize(
    "error",
    [
        GitHubError("HTTP 502"),
        QueryError("HTTP 502"),
        TokenError("HTTP 502"),
        ConfigError("HTTP 502"),
    ],
)
def test_a_local_audit_github_refuses_says_so(tmp_path, monkeypatch, capsys, error):
    def refused(sha, forge):
        raise error

    monkeypatch.setattr(local_ci_run, "audit_posted", refused)

    assert local_parts(tmp_path).local_audit("5ca1ab1e" * 5) is False

    out = capsys.readouterr().out
    assert re.search(r"\d\d:\d\d 5ca1ab1: local-ci --audit couldn't run: HTTP 502\n", out)


def test_the_loop_is_given_the_local_audit_it_was_built_with(tmp_path, monkeypatch):
    config_file(tmp_path)
    given = {}
    monkeypatch.setattr(
        ralph_command.ralph, "run", lambda *args, **kwargs: given.update(kwargs) or "done"
    )
    audit = object()
    built = Parts(FakeGitHub([]), None, NoDevices(), print, False, local_audit=audit)

    main(["--milestone", "2", "--local-ci"], repo=tmp_path, connect=Connect(built))

    assert given["local_audit"] is audit


def test_in_local_mode_the_session_runs_local_ci_with_this_devtool(tmp_path, monkeypatch):
    monkeypatch.setattr(ralph_command.sys, "argv", ["/opt/uv/devtool/bin/devtool", "ralph"])

    assert local_parts(tmp_path).session.local_ci == "/opt/uv/devtool/bin/devtool"
    assert parts(tmp_path).session.local_ci is None


def test_the_session_runs_the_devtool_running_this_loop(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["/opt/devtool/bin/devtool", "ralph"])

    assert parts(tmp_path).session.devtool == "/opt/devtool/bin/devtool"


def test_a_live_run_wires_the_real_processes_network_clock_and_mode(tmp_path, monkeypatch):
    built, ran = {}, {}

    def assemble_(*args, **kwargs):
        built.update(kwargs, args=args)

    def key(slug, run):
        ran["key"] = run
        return "key"

    def signer(key, run):
        ran["sign"] = run
        return lambda data: b"signed"

    monkeypatch.setattr(ralph_command, "assemble", assemble_)
    monkeypatch.setattr(ralph_command, "runner", lambda run, sleep=None, say=None: ("gh", run))
    monkeypatch.setattr(ralph_command, "github_post", lambda urlopen: ("post", urlopen))
    monkeypatch.setattr(ralph_command, "keychain_key", key)
    monkeypatch.setattr(ralph_command, "openssl_signer", signer)

    ralph_command.live(CONFIG, tmp_path, True)
    tokens = built["tokens"]
    tokens.sign(b"claims")

    assert built["args"] == (
        CONFIG, tmp_path, ("gh", subprocess.run), subprocess.run, subprocess.Popen, dict(os.environ)
    )  # fmt: skip
    assert built["local_ci"] is True
    assert (tokens.post, tokens.clock) == (("post", urllib.request.urlopen), time.time)
    assert ran == {"key": subprocess.run, "sign": subprocess.run}


def test_what_the_loop_writes_is_posted_as_the_app_with_a_token_minted_for_it(tmp_path):
    class Tokens:
        minted = 0

        def current(self):
            self.minted += 1
            return f"ghs_{self.minted}"

    calls = []

    def run(args, **kwargs):
        if args[0] == "gh":
            calls.append((args, kwargs["env"]["GH_TOKEN"], kwargs["input"]))
            return subprocess.CompletedProcess(args, 0, "https://github.com/o/r/issues/7#c\n", "")
        return git_identity()(args, **kwargs)

    built = assemble(CONFIG, tmp_path, gh, run, subprocess.Popen, {}, tokens=Tokens())
    built.github.comment(7, "one")
    built.github.comment(7, "two")

    assert [(args[1:3], token) for args, token, _ in calls] == [
        (["issue", "comment"], "ghs_1"),
        (["issue", "comment"], "ghs_2"),
    ]
    assert calls[0][2] == "> 🤖 Agent comment — written by Claude Code\n\none"


def test_a_post_as_the_app_is_tried_again_after_a_github_5xx(tmp_path, monkeypatch, capsys):
    class Tokens:
        def current(self):
            return "ghs_1"

    waits, tries = [], []

    def run(args, **kwargs):
        if args[0] != "gh":
            return git_identity()(args, **kwargs)
        tries.append(args)
        if len(tries) == 1:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502: Bad Gateway")
        return subprocess.CompletedProcess(args, 0, "https://github.com/o/r/issues/7#c\n", "")

    monkeypatch.setattr(ralph_command.time, "sleep", waits.append)
    built = assemble(CONFIG, tmp_path, gh, run, subprocess.Popen, {}, tokens=Tokens())

    assert built.github.comment(7, "one") == "https://github.com/o/r/issues/7#c"
    assert (len(tries), waits) == (2, [30])
    # Said as the loop says everything, with the time first.
    assert re.match(r"\d\d:\d\d ", capsys.readouterr().out)
