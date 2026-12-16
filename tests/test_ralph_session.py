import contextlib
import json
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path

import pytest

from devtool.ralph import POLL_SECONDS, Improvement, Issue, Outcome, RedCheck, branch_name
from devtool.ralph_session import Bot, ClaudeSession
from devtool.ralph_token import TokenError


class FakeTokens:
    """Mints ghs_1, ghs_2, … in turn; the mints numbered in `fails` raise instead."""

    def __init__(self):
        self.minted = 0
        self.fails = set()
        self.env_fails = None  # what session_env raises, if it does

    def session_env(self, environ):
        if self.env_fails:
            raise TokenError(self.env_fails)
        return {**environ, "GH_TOKEN": "ghs_bot"}

    def current(self):
        self.minted += 1
        if self.minted in self.fails:
            raise TokenError("GitHub refused the token request: HTTP 502")
        return f"ghs_{self.minted}"


class FakeProcesses:
    """Records each command; `claude` streams `events` (a string as a raw line) to its stdout
    and exits with `exit` after `polls` waits have timed out."""

    def __init__(self, *events, exit=0, polls=0):
        self.events = events
        self.exit = exit
        self.polls = polls
        self.waits = []  # each wait's timeout
        self.calls = []
        self.fails = {}  # git subcommand, one word or two → the CompletedProcess it fails with
        self.outputs = {}  # git subcommand, or another command's first two words → its stdout
        self.on_wait = nothing  # called with claude's start kwargs at each wait
        self.killed_with_token = []  # at each kill, whether the token file was still there

    def start(self, args, **kwargs):
        self.calls.append((args, kwargs))
        for event in self.events:
            kwargs["stdout"].write((event if isinstance(event, str) else json.dumps(event)) + "\n")
        return FakeProcess(self, kwargs)

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        keys = (" ".join(args[3:5]), args[3]) if args[0] == "git" else (" ".join(args[:2]),)
        for key in keys:
            if key in self.fails:
                return self.fails[key]
        stdout = next((self.outputs[key] for key in keys if key in self.outputs), "")
        return subprocess.CompletedProcess(args, 0, stdout, "")

    def claude(self):
        return next((args, kwargs) for args, kwargs in self.calls if args[0] == "claude")


class FakeProcess:
    def __init__(self, processes, kwargs):
        self.processes = processes
        self.kwargs = kwargs

    def kill(self):
        self.processes.killed_with_token.append(token_file(self.kwargs).exists())
        self.killed = True

    def wait(self, timeout=None):
        if getattr(self, "killed", False):
            return -9
        self.processes.on_wait(self.kwargs)
        self.processes.waits.append(timeout)
        if len(self.processes.waits) <= self.processes.polls:
            raise subprocess.TimeoutExpired("claude", timeout)
        return self.processes.exit


def nothing(*_):
    pass


def token_file(kwargs):
    return Path(kwargs["env"]["RALPH_TOKEN_FILE"])


def result(text):
    return {"type": "result", "result": text}


def session(tmp_path, processes, **settings):
    repo = tmp_path / "checkout"
    (repo / ".ralph").mkdir(parents=True)
    (repo / ".ralph" / "PROMPT.md").write_text("Work on issue #{issue} on branch {branch}.\n")
    (repo / ".ralph" / "IMPROVE.md").write_text("Review {prs}.\n")
    return repo, ClaudeSession(
        repo=repo,
        branch_prefix="someone",
        bot=Bot("some-app", 123),
        tokens=FakeTokens(),
        session_path=None,
        update_hook=None,
        approver="the-owner",
        run=processes,
        start=processes.start,
        environ={"PATH": "/usr/bin"},
        now=lambda: datetime(2026, 11, 23, 1, 2, 3),
        **settings,
    )


def test_a_session_runs_claude_on_the_issue_in_its_own_worktree_and_logs_the_stream(tmp_path):
    processes = FakeProcesses({"type": "system"}, result("Opened it.\nPR: #52"))
    repo, claude = session(tmp_path, processes)

    outcome = claude.work(Issue(7, "In progress"), nothing)

    worktree = tmp_path / "checkout-7"
    assert outcome == Outcome(pr=52)
    assert [" ".join(args) for args, _ in processes.calls[:3]] == [
        f"git -C {repo} fetch origin",
        f"git -C {repo} for-each-ref --format=%(refname) refs/heads/someone/7-ralph"
        " refs/remotes/origin/someone/7-ralph",
        f"git -C {repo} worktree add {worktree} -b someone/7-ralph origin/main",
    ]
    args, kwargs = processes.claude()
    assert args[:3] == ["claude", "-p", "Work on issue #7 on branch someone/7-ralph.\n"]
    assert " ".join(args[3:]) == "--permission-mode auto --output-format stream-json --verbose"
    assert kwargs["cwd"] == worktree
    log = repo / ".ralph" / "logs" / "20261123-010203-7.log"
    assert log.read_text().splitlines()[-1] == json.dumps(result("Opened it.\nPR: #52"))


def test_an_issue_whose_worktree_is_still_there_is_resumed_in_it_without_adding_one(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)
    worktree = tmp_path / "checkout-7"
    worktree.mkdir()

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome == Outcome(pr=52)
    adds = [args for args, _ in processes.calls if args[3:5] == ["worktree", "add"]]
    assert adds == []
    args, kwargs = processes.claude()
    assert kwargs["cwd"] == worktree
    assert "\nResuming: an earlier session left branch `someone/7-ralph`" in args[2]


LIMIT = "You've hit your 5-hour limit · resets 6:30pm (Pacific/Auckland)"


def limited(text=LIMIT):
    return {"type": "result", "is_error": True, "result": text}


def rate_limit(status, resets_at, kind="five_hour"):
    info = {"status": status, "resetsAt": resets_at, "rateLimitType": kind}
    return {"type": "rate_limit_event", "rate_limit_info": info}


def test_a_session_the_usage_limit_cut_off_says_when_the_limit_resets(tmp_path):
    events = rate_limit("allowed", 1), rate_limit("rejected", 1796275800), limited()
    _, claude = session(tmp_path, FakeProcesses(*events))

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome == Outcome(pr=None, limit_resets=1796275800.0)


def test_without_a_rejected_event_the_reset_comes_from_the_messages_time_and_zone(tmp_path):
    _, claude = session(tmp_path, FakeProcesses(rate_limit("allowed", 1), limited()))
    # 01:02 UTC is 14:02 in Auckland, so 6:30pm is later that day and 1pm is the next.
    claude = replace(claude, now=lambda: datetime(2026, 11, 23, 1, 2, 3, tzinfo=UTC))

    later = claude.work(Issue(7, "In progress"), nothing)
    claude.start.__self__.events = (limited(LIMIT.replace("6:30pm", "1pm")),)
    tomorrow = claude.work(Issue(8, "In progress"), nothing)

    assert later.limit_resets == datetime(2026, 11, 23, 5, 30, tzinfo=UTC).timestamp()
    assert tomorrow.limit_resets == datetime(2026, 11, 24, 0, 0, tzinfo=UTC).timestamp()


def test_a_dated_reset_in_the_message_is_used_for_that_day(tmp_path):
    dated = (
        "You've hit your Fable limit · resets Dec 20 at 5pm (Pacific/Auckland). "
        "Switch to another model, or manage usage credits at https://claude.ai"
    )
    _, claude = session(tmp_path, FakeProcesses(limited(dated)))
    claude = replace(claude, now=lambda: datetime(2026, 12, 15, 1, 2, 3, tzinfo=UTC))

    outcome = claude.work(Issue(7, "In progress"), nothing)

    # 5pm on 20 December in Auckland (NZDT, UTC+13) is 04:00 UTC that day.
    assert outcome.limit_resets == datetime(2026, 12, 20, 4, 0, tzinfo=UTC).timestamp()


def test_the_messages_clock_reads_twelve_as_noon_or_midnight_to_the_minute(tmp_path):
    _, claude = session(tmp_path, FakeProcesses(limited(LIMIT.replace("6:30pm", "12am"))))
    # 05:30 UTC is 18:30 in Auckland, to the microsecond: a reset at that minute is tomorrow's.
    now = datetime(2026, 11, 23, 5, 30, 0, 123, tzinfo=UTC)
    claude = replace(claude, now=lambda: now)

    midnight = claude.work(Issue(7, "In progress"), nothing)
    claude.start.__self__.events = (limited(LIMIT.replace("6:30pm", "12pm")),)
    noon = claude.work(Issue(8, "In progress"), nothing)
    claude.start.__self__.events = (limited(),)
    claude = replace(claude, now=lambda: datetime(2026, 11, 23, 5, 30, tzinfo=UTC))
    same_minute = claude.work(Issue(9, "In progress"), nothing)

    assert midnight.limit_resets == datetime(2026, 11, 23, 11, 0, tzinfo=UTC).timestamp()
    assert noon.limit_resets == datetime(2026, 11, 23, 23, 0, tzinfo=UTC).timestamp()
    assert same_minute.limit_resets == datetime(2026, 11, 24, 5, 30, tzinfo=UTC).timestamp()


def test_a_dated_reset_just_past_stays_this_years(tmp_path):
    dated = "You've hit your Fable limit · resets Dec 15 at 1am (UTC)."
    _, claude = session(tmp_path, FakeProcesses(limited(dated)))
    claude = replace(claude, now=lambda: datetime(2026, 12, 15, 1, 2, 3, tzinfo=UTC))

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome.limit_resets == datetime(2026, 12, 15, 1, 0, tzinfo=UTC).timestamp()


def test_a_dated_reset_on_february_29_is_the_next_leap_day(tmp_path):
    leap = "You've hit your Fable limit · resets Feb 29 at 9am (UTC)."
    _, claude = session(tmp_path, FakeProcesses(limited(leap)))

    late_2027 = replace(claude, now=lambda: datetime(2027, 12, 20, tzinfo=UTC))
    in_2028 = replace(claude, now=lambda: datetime(2028, 2, 25, tzinfo=UTC))

    first = late_2027.work(Issue(7, "In progress"), nothing)
    claude.start.__self__.events = (limited(leap),)
    second = in_2028.work(Issue(8, "In progress"), nothing)

    assert first.limit_resets == datetime(2028, 2, 29, 9, 0, tzinfo=UTC).timestamp()
    assert second.limit_resets == datetime(2028, 2, 29, 9, 0, tzinfo=UTC).timestamp()


def test_a_dated_reset_late_last_year_read_on_new_years_day_is_last_years(tmp_path):
    dated = "You've hit your Fable limit · resets Dec 31 at 11pm (UTC)."
    _, claude = session(tmp_path, FakeProcesses(limited(dated)))
    claude = replace(claude, now=lambda: datetime(2027, 1, 1, 0, 5, tzinfo=UTC))

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome.limit_resets == datetime(2026, 12, 31, 23, 0, tzinfo=UTC).timestamp()


def test_a_dated_reset_no_year_has_waits_the_default_period(tmp_path):
    _, claude = session(
        tmp_path, FakeProcesses(limited(LIMIT.replace("resets ", "resets Feb 30 at ")))
    )
    now = datetime(2026, 12, 15, 1, 2, 3, tzinfo=UTC)
    claude = replace(claude, now=lambda: now)

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome.limit_resets == (now + timedelta(hours=5)).timestamp()


def test_a_dated_reset_early_next_year_is_next_years(tmp_path):
    dated = "You've hit your Fable limit · resets Jan 2 at 9am (UTC)."
    _, claude = session(tmp_path, FakeProcesses(limited(dated)))
    claude = replace(claude, now=lambda: datetime(2026, 12, 30, 1, 2, 3, tzinfo=UTC))

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome.limit_resets == datetime(2027, 1, 2, 9, 0, tzinfo=UTC).timestamp()


def test_a_usage_limit_error_whose_text_doesnt_parse_waits_the_default_period(tmp_path):
    cut = {**limited("You've hit a limit we can't word yet"), "api_error": "usage_limit_reached"}
    _, claude = session(tmp_path, FakeProcesses(cut))
    now = datetime(2026, 12, 15, 1, 2, 3, tzinfo=UTC)
    claude = replace(claude, now=lambda: now)

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome.limit_resets == (now + timedelta(hours=5)).timestamp()


def test_a_rejected_five_hour_window_alone_counts_as_cut_off(tmp_path):
    events = rate_limit("rejected", 1796275800), result("Stopping here.")
    _, claude = session(tmp_path, FakeProcesses(*events))

    assert claude.work(Issue(7, "In progress"), nothing).limit_resets == 1796275800.0


def test_any_other_error_result_is_an_ordinary_end_without_a_pr(tmp_path):
    events = rate_limit("rejected", 1796275800, kind="seven_day"), limited("API Error: 500")
    _, claude = session(tmp_path, FakeProcesses(*events))

    assert claude.work(Issue(7, "In progress"), nothing) == Outcome(pr=None)


def test_a_finished_session_quoting_the_limit_message_was_not_cut_off(tmp_path):
    quoted = result(f"The review's last run died on the usage limit ({LIMIT}).\nPR: #52")
    _, claude = session(tmp_path, FakeProcesses(quoted))

    assert claude.work(Issue(7, "In progress"), nothing) == Outcome(pr=52)


def test_the_session_after_a_cut_off_one_is_told_to_continue_not_to_look_for_a_ruling(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    _, claude = session(tmp_path, processes)
    claude.work(Issue(7, "In progress"), nothing)
    assert "\nResuming:" not in processes.claude()[0][2]
    (tmp_path / "checkout-7").mkdir()
    processes.events, processes.calls = (result("PR: #52"),), []

    assert claude.work(Issue(7, "In progress"), nothing) == Outcome(pr=52)

    assert processes.claude()[0][2] == (
        "Work on issue #7 on branch someone/7-ralph.\n"
        "\nContinuing: the last session was cut off by the usage limit; there is no owner ruling."
        " Commit or carry forward what the worktree holds.\n"
    )
    assert not [args for args, _ in processes.calls if args[0] == "gh"]
    processes.calls = []
    claude.work(Issue(7, "In progress"), nothing)
    assert "\nResuming:" in processes.claude()[0][2]  # only the run right after the cut-off


def test_a_resumed_session_the_limit_cuts_off_keeps_pointing_its_successors_at_the_ruling(
    tmp_path,
):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    processes.outputs = {"for-each-ref": "refs/heads/someone/7-ralph\n", "gh pr": "52\n"}
    _, claude = session(tmp_path, processes)
    (tmp_path / "checkout-7").mkdir()
    claude.work(Issue(7, "In progress"), nothing)
    processes.calls = []

    claude.work(Issue(7, "In progress"), nothing)  # cut off again
    processes.events, processes.calls = (result("PR: #52"),), []
    claude.work(Issue(7, "In progress"), nothing)

    assert processes.claude()[0][2] == (
        "Work on issue #7 on branch someone/7-ralph.\n"
        "\nContinuing: the last session was cut off by the usage limit. Commit or carry forward"
        " what the worktree holds.\n"
        "\nResuming: an earlier session left branch `someone/7-ralph` with open PR #52. Before"
        " anything else, read the latest comments on the issue and on the PR: the owner's"
        " ruling is there.\n"
    )


def test_a_session_on_a_branch_still_there_is_told_it_resumes_and_where_the_ruling_is(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    processes.outputs = {"for-each-ref": "refs/heads/someone/7-ralph\n", "gh pr": "52\n"}
    _, claude = session(tmp_path, processes)

    claude.work(Issue(7, "In progress"), nothing)

    gh = next(kwargs for args, kwargs in processes.calls if args[0] == "gh")
    assert gh["env"]["GH_TOKEN"] == "ghs_bot"
    assert processes.claude()[0][2] == (
        "Work on issue #7 on branch someone/7-ralph.\n"
        "\nResuming: an earlier session left branch `someone/7-ralph` with open PR #52. Before"
        " anything else, read the latest comments on the issue and on the PR: the owner's"
        " ruling is there.\n"
    )


def test_a_session_resuming_a_branch_whose_pr_was_never_opened_is_told_there_is_none(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    processes.outputs = {"for-each-ref": "refs/heads/someone/7-ralph\n"}
    _, claude = session(tmp_path, processes)

    claude.work(Issue(7, "In progress"), nothing)

    assert processes.claude()[0][2].splitlines()[2] == (
        "Resuming: an earlier session left branch `someone/7-ralph` with no open PR. Before"
        " anything else, read the latest comments on the issue and on the PR: the owner's"
        " ruling is there."
    )


def test_an_issue_whose_branch_is_still_there_gets_a_worktree_on_that_branch(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    processes.outputs = {"for-each-ref": "refs/remotes/origin/someone/7-ralph\n"}
    repo, claude = session(tmp_path, processes)

    claude.work(Issue(7, "In progress"), nothing)

    worktree = tmp_path / "checkout-7"
    adds = [args for args, _ in processes.calls if args[3:5] == ["worktree", "add"]]
    assert adds == [["git", "-C", str(repo), "worktree", "add", str(worktree), "someone/7-ralph"]]


def test_while_claude_runs_the_session_calls_while_running_every_poll(tmp_path):
    processes = FakeProcesses(result("PR: #52"), polls=2)
    _, claude = session(tmp_path, processes)
    calls = []

    outcome = claude.work(Issue(7, "In progress"), lambda: calls.append(len(processes.waits)))

    assert calls == [1, 2]
    assert processes.waits == [POLL_SECONDS] * 3
    assert outcome == Outcome(pr=52)


def test_each_session_starts_fresh_even_when_the_loop_runs_inside_claude_code(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)
    claude.environ = {
        "PATH": "/usr/bin",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_CODE_SESSION_ID": "parent",
        "CLAUDE_CODE_CHILD_SESSION": "1",
        "CLAUDE_PID": "4242",
    }

    claude.work(Issue(7, "In progress"), nothing)

    env = processes.claude()[1]["env"]
    assert [k for k in env if k.startswith("CLAUDE")] == []
    assert behind_session_bin(env["PATH"]) == "/usr/bin"


@pytest.mark.parametrize(
    "name", ["CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SKIP_BEDROCK_AUTH", "CLAUDE_CODE_MAX_OUTPUT_TOKENS"]
)
def test_the_users_own_claude_settings_reach_the_session(tmp_path, name):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)
    claude.environ = {"PATH": "/usr/bin", "CLAUDECODE": "1", name: "set"}

    claude.work(Issue(7, "In progress"), nothing)

    env = processes.claude()[1]["env"]
    assert [(k, v) for k, v in env.items() if k.startswith("CLAUDE")] == [(name, "set")]


def test_the_configured_session_path_goes_first_on_the_sessions_path(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)
    claude.session_path = "/opt/tools/bin"

    claude.work(Issue(7, "In progress"), nothing)

    env = processes.claude()[1]["env"]
    assert behind_session_bin(env["PATH"]) == "/opt/tools/bin:/usr/bin"


@pytest.mark.parametrize(
    ("token_fails", "commands", "reason"),
    [
        (None, ["git", "git", "git", "gh"], "gh pr list failed: HTTP 401: Bad credentials"),
        ("HTTP 502", ["git", "git", "git"], "the bot's token: HTTP 502"),
    ],
    ids=["the lookup", "the bot's token"],
)
def test_a_failed_pr_lookup_when_resuming_needs_a_human_and_starts_no_claude(
    tmp_path, token_fails, commands, reason
):
    processes = FakeProcesses(result("PR: #52"))
    processes.outputs = {"for-each-ref": "refs/heads/someone/7-ralph\n"}
    error = "HTTP 401: Bad credentials\n"
    processes.fails = {"gh pr": subprocess.CompletedProcess([], 1, "", error)}
    _, claude = session(tmp_path, processes)
    claude.tokens.env_fails = token_fails

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome == Outcome(pr=None, needs_human=reason)
    assert [args[0] for args, _ in processes.calls] == commands


def test_a_worktree_that_cannot_be_made_needs_a_human_and_starts_no_claude(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    error = "fatal: invalid reference: origin/main\n"
    processes.fails = {"worktree": subprocess.CompletedProcess([], 128, "", error)}
    _, claude = session(tmp_path, processes)

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome == Outcome(
        pr=None,
        needs_human="git worktree add failed: fatal: invalid reference: origin/main",
    )
    assert [args[0] for args, _ in processes.calls] == ["git", "git", "git"]


def test_a_needs_human_marker_is_reported_to_the_loop_as_its_reason(tmp_path):
    text = "Stopped.\nPR: #53\nNEEDS_HUMAN: the spec doesn't say which SQLite version to pin\n"
    _, claude = session(tmp_path, FakeProcesses(result(text)))

    outcome = claude.work(Issue(8, "In progress"), nothing)

    assert outcome == Outcome(pr=53, needs_human="the spec doesn't say which SQLite version to pin")


def test_the_first_pr_line_is_the_issues_pr_and_the_rest_are_other_prs_it_opened(tmp_path):
    text = "Done.\nPR: #130\nPR: #126\nPR: #127\n"
    _, claude = session(tmp_path, FakeProcesses(result(text)))

    outcome = claude.work(Issue(18, "In progress"), nothing)

    assert outcome == Outcome(pr=130, also=(126, 127))


def test_a_session_that_ends_without_a_result_needs_a_human_and_points_at_its_log(tmp_path):
    repo, claude = session(tmp_path, FakeProcesses({"type": "system"}, exit=1))

    outcome = claude.work(Issue(9, "In progress"), nothing)

    log = repo / ".ralph" / "logs" / "20261123-010203-9.log"
    assert outcome == Outcome(pr=None, needs_human=f"the session ended without a result; see {log}")


def test_a_fetch_that_fails_needs_a_human_and_starts_no_claude(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    error = "fatal: unable to access 'https://github.com/': Could not resolve host\n"
    processes.fails = {"fetch": subprocess.CompletedProcess([], 128, "", error)}
    _, claude = session(tmp_path, processes)

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome == Outcome(
        pr=None,
        needs_human="git fetch origin failed: fatal: unable to access 'https://github.com/':"
        " Could not resolve host",
    )
    assert [args[3] for args, _ in processes.calls] == ["fetch"]


@pytest.mark.parametrize(
    "last", [{"type": "result", "subtype": "error_max_turns"}, '{"type": "assistant", "mess']
)
def test_a_result_without_text_or_a_cut_off_line_is_a_session_without_a_result(tmp_path, last):
    repo, claude = session(tmp_path, FakeProcesses(last))

    outcome = claude.work(Issue(9, "In progress"), nothing)

    log = repo / ".ralph" / "logs" / "20261123-010203-9.log"
    assert outcome == Outcome(pr=None, needs_human=f"the session ended without a result; see {log}")


def test_a_session_starts_with_a_freshly_minted_token_in_a_file_only_it_can_read(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)
    seen = {}

    def start(args, **kwargs):
        seen.update(token=token_file(kwargs).read_text(), mode=token_file(kwargs).stat().st_mode)
        return processes.start(args, **kwargs)

    claude.start = start
    claude.work(Issue(7, "In progress"), nothing)

    assert (seen["token"], oct(seen["mode"] & 0o777)) == ("ghs_1", "0o600")


@pytest.mark.parametrize(
    ("fails", "tokens"),
    [(set(), ["ghs_1", "ghs_1", "ghs_2", "ghs_2"]), ({2}, ["ghs_1", "ghs_1", "ghs_1", "ghs_3"])],
    ids=["renewed", "a failed renewal keeps the old token and is tried again"],
)
def test_the_token_file_gets_a_new_token_once_45_minutes_pass_and_not_before(
    tmp_path, fails, tokens
):
    processes = FakeProcesses(result("PR: #52"), polls=3)
    _, claude = session(tmp_path, processes)
    claude.tokens.fails = fails
    clock = [datetime(2026, 11, 23, 1, 0, 0)]
    claude.now = lambda: clock[0]
    seen = []

    def on_wait(kwargs):
        seen.append(token_file(kwargs).read_text())
        clock[0] += timedelta(minutes=30) if len(seen) == 1 else timedelta(minutes=15)

    processes.on_wait = on_wait
    outcome = claude.work(Issue(7, "In progress"), nothing)

    # Waits at 0, 30, 45 and 60 minutes: renewed at 45 (or, failing that, at 60).
    assert (seen, outcome) == (tokens, Outcome(pr=52))


def test_the_session_is_told_where_its_token_file_is_and_given_no_token_itself(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)
    claude.environ = {"PATH": "/usr/bin", "GH_TOKEN": "owner-token", "GITHUB_TOKEN": "owner-token"}

    claude.work(Issue(7, "In progress"), nothing)

    env = processes.claude()[1]["env"]
    assert [k for k in env if not k.startswith("GIT_")] == ["PATH", "RALPH_TOKEN_FILE"]
    assert [v for v in env.values() if "ghs_" in v or "owner-token" in v] == []


def behind_session_bin(path):
    """The PATH the session would have had without its own `bin` in front."""
    first, rest = path.split(":", 1)
    assert first.endswith("/bin")
    return rest


def in_session(claude, processes, command):
    """What `command` prints when run in the claude session's environment, as it starts."""
    printed = []

    def start(args, **kwargs):
        shell = ["/bin/sh", "-c", command]
        printed.append(subprocess.run(shell, env=kwargs["env"], capture_output=True, text=True))
        return processes.start(args, **kwargs)

    claude.start = start
    claude.work(Issue(7, "In progress"), nothing)
    return printed[0].stdout


def test_gh_in_the_session_runs_the_real_gh_with_the_token_from_the_file(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)
    real = tmp_path / "real-bin"
    real.mkdir()
    (real / "gh").write_text('#!/bin/sh\necho "$GH_TOKEN $*"\n')
    (real / "gh").chmod(0o755)
    claude.environ = {"PATH": f"{real}:/usr/bin:/bin"}

    assert in_session(claude, processes, "gh pr view 52") == "ghs_1 pr view 52\n"


def test_git_in_the_session_pushes_to_github_with_the_token_from_the_file(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)
    # The owner's own git config stays out of it.
    claude.environ = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    printed = in_session(
        claude, processes, "printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill"
    )

    assert printed == "protocol=https\nhost=github.com\nusername=x-access-token\npassword=ghs_1\n"


def interrupted():
    raise KeyboardInterrupt


@pytest.mark.parametrize("while_running", [nothing, interrupted])
def test_the_token_file_is_deleted_when_the_session_ends_however_it_ends(tmp_path, while_running):
    processes = FakeProcesses(result("PR: #52"), polls=1)
    _, claude = session(tmp_path, processes)

    with contextlib.suppress(KeyboardInterrupt):
        claude.work(Issue(7, "In progress"), while_running)

    private = token_file(processes.claude()[1]).parent
    assert [path for path in [private] if path.exists()] == []
    assert processes.killed_with_token == [True]  # claude stopped before its token went


def test_the_session_commits_and_pushes_as_the_bot_not_the_owner(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)

    claude.work(Issue(7, "In progress"), nothing)

    env = processes.claude()[1]["env"]
    bot = "some-app[bot]"
    email = "123+some-app[bot]@users.noreply.github.com"
    assert {k: env[k] for k in env if k.startswith("GIT_")} == {
        "GIT_AUTHOR_NAME": bot,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": bot,
        "GIT_COMMITTER_EMAIL": email,
        # The remote is SSH, which would push with the owner's key: go over HTTPS with the
        # token file's token, through git-credential-ralph.
        "GIT_CONFIG_COUNT": "4",
        "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_0": "git@github.com:",
        "GIT_CONFIG_KEY_1": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_1": "ssh://git@github.com/",
        "GIT_CONFIG_KEY_2": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_2": "",
        "GIT_CONFIG_KEY_3": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_3": "ralph",
    }
    assert behind_session_bin(env["PATH"]) == "/usr/bin"


@pytest.mark.parametrize("remote", ["git@github.com:o/r.git", "ssh://git@github.com/o/r.git"])
def test_the_bot_fetches_and_pushes_over_https_however_the_ssh_remote_is_written(tmp_path, remote):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "remote", "add", "origin", remote], check=True)
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null", **Bot("a", 1).git_env()}

    url = subprocess.run(
        ["git", "-C", tmp_path, "ls-remote", "--get-url", "origin"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert url.stdout == "https://github.com/o/r.git\n"


def test_the_improver_reviews_the_merged_prs_in_a_detached_worktree_of_main_then_removes_it(
    tmp_path,
):
    processes = FakeProcesses(result("Done.\nPR: #63\nPR: #64\nPROPOSED: #65\n"))
    repo, claude = session(tmp_path, processes)

    improvement = claude.improve((60, 61, 62), nothing)

    worktree = tmp_path / "checkout-improve-20261123-010203"
    assert improvement == Improvement(prs=(63, 64), proposals=(65,))
    assert [args for args, _ in processes.calls[:2]] == [
        ["git", "-C", str(repo), "fetch", "origin"],
        ["git", "-C", str(repo), "worktree", "add", str(worktree), "--detach", "origin/main"],
    ]
    args, kwargs = processes.claude()
    assert args[2] == "Review PRs #60, #61, #62.\n" + IMPROVER_TAIL
    assert kwargs["cwd"] == worktree
    assert (repo / ".ralph" / "logs" / "20261123-010203-improve.log").exists()
    assert processes.calls[-1][0] == ["git", "-C", str(repo), "worktree", "remove", str(worktree)]


LINT = RedCheck("lint", "https://github.com/o/r/actions/runs/9", 40, (12,))


def test_a_fix_main_session_reverts_the_blamed_pr_in_a_detached_worktree_of_main(tmp_path):
    processes = FakeProcesses(result("Reverted it.\nPR: #70\n"))
    repo, claude = session(tmp_path, processes)

    fixed = claude.fix_main(LINT, nothing)

    worktree = tmp_path / "checkout-fix-main-20261123-010203"
    assert fixed == Improvement(prs=(70,))
    assert [args for args, _ in processes.calls[:2]] == [
        ["git", "-C", str(repo), "fetch", "origin"],
        ["git", "-C", str(repo), "worktree", "add", str(worktree), "--detach", "origin/main"],
    ]
    args, kwargs = processes.claude()
    assert kwargs["cwd"] == worktree
    assert "`lint`" in args[2]
    assert "https://github.com/o/r/actions/runs/9" in args[2]
    assert "and PR #40 turned it red" in args[2]
    assert "{" not in args[2]
    assert (repo / ".ralph" / "logs" / "20261123-010203-fix-main.log").exists()
    assert processes.calls[-1][0] == ["git", "-C", str(repo), "worktree", "remove", str(worktree)]


@pytest.mark.parametrize(
    ("issues", "said"),
    [
        (
            (12, 13),
            "PR #40 closed #12, #13, which are back in Todo, so their work will be redone.",
        ),
        ((12,), "PR #40 closed #12, which is back in Todo, so their work will be redone."),
        ((), "PR #40 closed no issue, so nothing will do its work again."),
    ],
    ids=["closed issues", "closed one", "closed none"],
)
def test_the_fix_main_prompt_says_whether_the_blamed_prs_work_comes_back(tmp_path, issues, said):
    processes = FakeProcesses(result("PR: #70"))
    _, claude = session(tmp_path, processes)

    claude.fix_main(RedCheck("lint", "https://github.com/o/r/actions/runs/9", 40, issues), nothing)

    assert said in processes.claude()[0][2]


def test_a_check_with_no_pr_to_blame_starts_no_fix_main_session(tmp_path):
    processes = FakeProcesses(result("PR: #70"))
    _, claude = session(tmp_path, processes)

    fixed = claude.fix_main(
        RedCheck("lint", "https://github.com/o/r/actions/runs/9", None), nothing
    )

    assert fixed == Improvement(needs_human="`lint` is red with no PR to blame")
    assert processes.calls == []


def test_a_fix_main_session_without_a_worktree_needs_a_human_and_starts_no_claude(tmp_path):
    processes = FakeProcesses(result("PR: #70"))
    processes.fails = {"fetch": subprocess.CompletedProcess([], 128, "", "fatal: offline\n")}
    _, claude = session(tmp_path, processes)

    assert claude.fix_main(LINT, nothing) == Improvement(
        needs_human="git fetch origin failed: fatal: offline"
    )
    assert [args[0] for args, _ in processes.calls] == ["git"]


def test_a_fix_main_session_that_needs_the_owner_says_why(tmp_path):
    processes = FakeProcesses(result("NEEDS_HUMAN: the revert's own checks fail\n"))
    _, claude = session(tmp_path, processes)

    assert claude.fix_main(LINT, nothing) == Improvement(needs_human="the revert's own checks fail")


def test_a_fix_main_session_that_ends_without_a_result_points_at_its_log(tmp_path):
    repo, claude = session(tmp_path, FakeProcesses({"type": "system"}, exit=1))

    log = repo / ".ralph" / "logs" / "20261123-010203-fix-main.log"
    assert claude.fix_main(LINT, nothing) == Improvement(
        needs_human=f"the session ended without a result; see {log}"
    )


@pytest.mark.parametrize("kind", ["improve", "fix-main"])
def test_a_session_off_main_calls_while_running_every_poll(tmp_path, kind):
    processes = FakeProcesses(result("PR: #70"), polls=2)
    _, claude = session(tmp_path, processes)
    calls = []
    running = lambda: calls.append(len(processes.waits))  # noqa: E731

    claude.improve((60,), running) if kind == "improve" else claude.fix_main(LINT, running)

    assert calls == [1, 2]


def test_the_fix_main_sessions_start_line_names_its_log_and_worktree(tmp_path):
    repo, claude = session(tmp_path, FakeProcesses(result("PR: #70")))
    said = []
    claude = replace(claude, say=said.append)

    claude.fix_main(LINT, nothing)

    assert said == [
        "Fix-main session started\n"
        f"log {repo}/.ralph/logs/20261123-010203-fix-main.log,"
        f" worktree {tmp_path}/checkout-fix-main-20261123-010203"
    ]


def test_a_fix_main_worktree_left_by_a_session_without_a_result_is_reported(tmp_path):
    processes = FakeProcesses({"type": "system"}, exit=1)
    processes.fails = {"worktree remove": subprocess.CompletedProcess([], 128, "", "fatal: busy\n")}
    repo, claude = session(tmp_path, processes)

    log = repo / ".ralph" / "logs" / "20261123-010203-fix-main.log"
    assert claude.fix_main(LINT, nothing) == Improvement(
        needs_human=f"the session ended without a result; see {log}",
        left_in_place="git worktree remove failed: fatal: busy",
    )


def test_the_fix_main_prompt_reverts_as_a_pr_of_its_own_and_fixes_forward_only_when_obvious():
    prompt = files("devtool").joinpath("ralph_fix_main.md").read_text()

    for promise in ("git revert", 'Revert "', "PR: #", "one or two"):
        assert promise in prompt


def test_an_improver_without_a_worktree_needs_a_human_and_starts_no_claude(tmp_path):
    processes = FakeProcesses(result("PR: #63"))
    processes.fails = {"fetch": subprocess.CompletedProcess([], 128, "", "fatal: offline\n")}
    _, claude = session(tmp_path, processes)

    improvement = claude.improve((60,), nothing)

    assert improvement == Improvement(needs_human="git fetch origin failed: fatal: offline")
    assert [args[0] for args, _ in processes.calls] == ["git"]


def test_an_improver_that_ends_without_a_result_needs_a_human_and_points_at_its_log(tmp_path):
    repo, claude = session(tmp_path, FakeProcesses({"type": "system"}, exit=1))

    improvement = claude.improve((60,), nothing)

    log = repo / ".ralph" / "logs" / "20261123-010203-improve.log"
    assert improvement == Improvement(needs_human=f"the session ended without a result; see {log}")


def test_removing_an_issues_worktree_keeps_uncommitted_work_and_deletes_its_branch(tmp_path):
    processes = FakeProcesses()
    repo, claude = session(tmp_path, processes)
    (tmp_path / "checkout-7").mkdir()

    failed = claude.remove(7)

    assert failed is None
    assert [args for args, _ in processes.calls] == [
        ["git", "-C", str(repo), "worktree", "remove", str(tmp_path / "checkout-7")],
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", "refs/heads/someone/7-ralph"],
        ["git", "-C", str(repo), "branch", "-D", "someone/7-ralph"],
    ]


def test_a_worktree_with_uncommitted_work_is_kept_with_its_branch_and_the_failure_reported(
    tmp_path,
):
    processes = FakeProcesses()
    error = "fatal: contains modified or untracked files, use --force to delete it\n"
    processes.fails = {"worktree remove": subprocess.CompletedProcess([], 128, "", error)}
    _, claude = session(tmp_path, processes)
    (tmp_path / "checkout-7").mkdir()

    failed = claude.remove(7)

    assert failed == (
        "git worktree remove failed: fatal: contains modified or untracked files, "
        "use --force to delete it"
    )
    assert [args[3] for args, _ in processes.calls] == ["worktree"]


def test_removing_an_issue_with_no_worktree_or_branch_left_over_succeeds(tmp_path):
    processes = FakeProcesses()
    processes.fails = {"show-ref --verify": subprocess.CompletedProcess([], 1, "", "")}
    repo, claude = session(tmp_path, processes)

    failed = claude.remove(7)

    assert failed is None
    assert [args for args, _ in processes.calls] == [
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", "refs/heads/someone/7-ralph"],
    ]


def test_an_improver_worktree_that_cannot_be_removed_is_reported_with_its_prs(tmp_path):
    processes = FakeProcesses(result("PR: #63"))
    error = "fatal: contains modified or untracked files, use --force to delete it\n"
    processes.fails = {"worktree remove": subprocess.CompletedProcess([], 128, "", error)}
    _, claude = session(tmp_path, processes)

    improvement = claude.improve((60,), nothing)

    assert improvement == Improvement(
        prs=(63,),
        left_in_place="git worktree remove failed: fatal: contains modified or untracked files, "
        "use --force to delete it",
    )


def test_without_a_project_prompt_the_default_one_is_filled_in(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    repo, claude = session(tmp_path, processes)
    (repo / ".ralph" / "PROMPT.md").unlink()

    claude.work(Issue(7, "In progress"), nothing)

    prompt = processes.claude()[0][2]
    assert "issue #7." in prompt
    assert "branch `someone/7-ralph`" in prompt
    assert "{issue}" not in prompt and "{branch}" not in prompt
    assert "--add-reviewer the-owner" in prompt and "{approver}" not in prompt


def test_a_sessions_start_line_names_its_issue_log_and_worktree(tmp_path):
    repo, claude = session(tmp_path, FakeProcesses(result("PR: #52")))
    said = []
    claude = replace(claude, say=said.append)

    claude.work(Issue(7, "Todo", title="snarkdoc: site skeleton"), nothing)

    assert said == [
        "#7 started: snarkdoc: site skeleton\n"
        f"log {repo}/.ralph/logs/20261123-010203-7.log, worktree {tmp_path}/checkout-7"
    ]


def test_the_improvers_start_line_names_its_log_and_worktree(tmp_path):
    repo, claude = session(tmp_path, FakeProcesses(result("Nothing to fix.")))
    said = []
    claude = replace(claude, say=said.append)

    claude.improve((40, 41), nothing)

    assert said == [
        "Improver started\n"
        f"log {repo}/.ralph/logs/20261123-010203-improve.log,"
        f" worktree {tmp_path}/checkout-improve-20261123-010203"
    ]


def test_in_local_mode_the_session_is_told_to_run_local_ci_itself(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    repo, claude = session(tmp_path, processes)
    claude = replace(claude, local_ci="/opt/devtool/bin/devtool")

    claude.work(Issue(7, "In progress"), nothing)

    prompt = processes.claude()[0][2]
    assert prompt.startswith("Work on issue #7 on branch someone/7-ralph.\n")
    assert "`/opt/devtool/bin/devtool local-ci <number>`" in prompt


def test_the_prompt_names_the_devtool_running_the_loop(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    repo, claude = session(tmp_path, processes, devtool="/opt/devtool/bin/devtool")
    (repo / ".ralph" / "PROMPT.md").write_text("Run {devtool} review --local.\n")

    claude.work(Issue(7, "In progress"), nothing)

    assert processes.claude()[0][2].startswith("Run /opt/devtool/bin/devtool review --local.\n")


def test_outside_local_mode_the_prompt_says_nothing_of_local_ci(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)

    claude.work(Issue(7, "In progress"), nothing)

    assert "local-ci" not in processes.claude()[0][2]


def porcelain(*trees):
    """`git worktree list --porcelain`: each (path, branch or None for detached)."""
    blocks = []
    for path, branch in trees:
        tip = f"branch refs/heads/{branch}" if branch else "detached"
        blocks.append(f"worktree {path}\nHEAD {'a' * 40}\n{tip}\n")
    return "\n".join(blocks)


def test_the_loops_worktrees_are_those_on_an_issues_path_and_branch(tmp_path):
    processes = FakeProcesses()
    repo, claude = session(tmp_path, processes)
    processes.outputs["worktree list"] = porcelain(
        (repo, "main"),
        (tmp_path / "checkout-7", branch_name("someone", 7)),
        (tmp_path / "checkout-8", "someone/8-by-hand"),
        (tmp_path / "checkout-update-40", None),
        (tmp_path / "elsewhere" / "checkout-9", branch_name("someone", 9)),
        (tmp_path / "checkout-12", branch_name("someone", 12)),
    )

    assert claude.worktrees() == [7, 12]
    assert processes.calls[-1][0] == ["git", "-C", str(repo), "worktree", "list", "--porcelain"]


def test_a_worktree_list_git_refuses_is_no_worktrees(tmp_path):
    processes = FakeProcesses()
    _, claude = session(tmp_path, processes)
    processes.fails = {"worktree list": subprocess.CompletedProcess([], 128, "", "fatal")}

    assert claude.worktrees() == []


def lsof(*processes):
    """`lsof -d cwd -F pcn`: each (pid, command, cwd)."""
    return "".join(f"p{pid}\nc{command}\nn{cwd}\n" for pid, command, cwd in processes)


def test_a_process_whose_cwd_is_in_the_worktree_is_working_in_it(tmp_path):
    processes = FakeProcesses()
    _, claude = session(tmp_path, processes)
    processes.outputs["lsof -d"] = lsof(
        (100, "zsh", str(tmp_path / "checkout")),
        (101, "zsh", str(tmp_path / "checkout-90")),
        (412, "DTServiceHub", str(tmp_path / "checkout-9" / "ios")),
    )

    assert claude.in_use(9) == "DTServiceHub (pid 412) is working in it"
    assert claude.in_use(90) == "zsh (pid 101) is working in it"
    assert claude.in_use(7) is None
    assert processes.calls[-1][0] == ["lsof", "-d", "cwd", "-F", "pcn"]


def test_without_lsof_nothing_is_working_in_a_worktree(tmp_path):
    def missing(args, **kwargs):
        raise FileNotFoundError("lsof")

    _, claude = session(tmp_path, FakeProcesses())
    claude.run = missing

    assert claude.in_use(9) is None


def test_the_default_prompt_lists_the_test_shapes_the_review_refuses(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    repo, claude = session(tmp_path, processes)
    (repo / ".ralph" / "PROMPT.md").unlink()

    claude.work(Issue(7, "In progress"), nothing)

    prompt = processes.claude()[0][2]
    shapes = files("devtool").joinpath("test_shapes.md").read_text()
    assert "Write no test of these shapes; the CI review refuses them:\n\n" + shapes in prompt
    assert "{test_shapes}" not in prompt
    for shape in (
        "**Can't fail:**",
        "**Tests the fake:**",
        "**Name claims more:**",
        "**Repeats another:**",
        "**Pinned to the implementation:**",
        "**Loose oracle:**",
    ):
        assert shape in prompt


def test_a_project_prompt_gets_the_test_shapes_in_place_of_its_placeholder(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    repo, claude = session(tmp_path, processes)
    (repo / ".ralph" / "PROMPT.md").write_text("Issue {issue}. Avoid:\n{test_shapes}End.\n")

    claude.work(Issue(7, "In progress"), nothing)

    shapes = files("devtool").joinpath("test_shapes.md").read_text()
    assert processes.claude()[0][2] == f"Issue 7. Avoid:\n{shapes}End.\n"


def models(args):
    """The model flags in a `claude` command: everything between the prompt and STREAM."""
    return args[3 : args.index("--permission-mode")]


def claudes(processes):
    return [args for args, _ in processes.calls if args[0] == "claude"]


def test_a_session_runs_with_the_model_and_fallback_set(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes, model="big", fallback_model="small,tiny")

    claude.work(Issue(7, "In progress"), nothing)

    assert models(processes.claude()[0]) == ["--model", "big", "--fallback-model", "small,tiny"]


def test_without_a_model_or_fallback_the_session_names_none(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    _, claude = session(tmp_path, processes)

    claude.work(Issue(7, "In progress"), nothing)

    assert models(processes.claude()[0]) == []


def test_the_improver_runs_with_the_model_and_fallback_set(tmp_path):
    processes = FakeProcesses(result("PR: #60"))
    _, claude = session(tmp_path, processes, model="big", fallback_model="small")

    claude.improve((52,), nothing)

    assert models(processes.claude()[0]) == ["--model", "big", "--fallback-model", "small"]


def then(processes, *events):
    """After the first `claude` run, every later one streams `events`."""

    def swap(_):
        processes.events = events

    processes.on_wait = swap


RESETS = datetime.fromtimestamp(1796275800, UTC)  # the rejected event's resetsAt
CUT_OFF = Outcome(pr=None, limit_resets=1796275800.0)


def test_a_limit_with_a_fallback_carries_the_session_straight_on_with_the_fallback(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    then(processes, result("PR: #52"))
    _, claude = session(tmp_path, processes, model="big", fallback_model="small,tiny")

    assert claude.work(Issue(7, "In progress"), nothing) == Outcome(pr=52)

    first, second = claudes(processes)
    assert models(first) == ["--model", "big", "--fallback-model", "small,tiny"]
    assert models(second) == ["--model", "small", "--fallback-model", "tiny"]
    assert second[2] == (
        "Work on issue #7 on branch someone/7-ralph.\n"
        "\nContinuing: the last session was cut off by the usage limit; there is no owner ruling."
        " Commit or carry forward what the worktree holds.\n"
    )


def test_a_resumed_session_carried_on_with_the_fallback_still_points_at_the_ruling(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    processes.outputs = {"for-each-ref": "refs/heads/someone/7-ralph\n", "gh pr": "52\n"}
    then(processes, result("PR: #52"))
    _, claude = session(tmp_path, processes, model="big", fallback_model="small")
    (tmp_path / "checkout-7").mkdir()

    assert claude.work(Issue(7, "In progress"), nothing) == Outcome(pr=52)

    assert claudes(processes)[1][2] == (
        "Work on issue #7 on branch someone/7-ralph.\n"
        "\nContinuing: the last session was cut off by the usage limit. Commit or carry forward"
        " what the worktree holds.\n"
        "\nResuming: an earlier session left branch `someone/7-ralph` with open PR #52. Before"
        " anything else, read the latest comments on the issue and on the PR: the owner's"
        " ruling is there.\n"
    )


@pytest.fixture
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_the_switch_to_the_fallback_is_said_with_its_model_and_until_when(tmp_path, utc):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    then(processes, result("PR: #52"))
    repo, claude = session(tmp_path, processes, model="big", fallback_model="small,tiny")
    said = []
    claude.say = said.append

    claude.work(Issue(7, "Todo", title="Sessions per device"), nothing)

    log = f"log {repo}/.ralph/logs/20261123-010203-7.log, worktree {tmp_path}/checkout-7"
    assert said == [
        f"#7 started: Sessions per device\n{log}",
        "usage limit reached; sessions run on small,tiny until 05:30",  # 1796275800 in UTC
        f"#7 carries on with small\n{log}",
    ]


def test_sessions_use_the_fallback_until_the_reset_then_the_model_again(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    then(processes, result("PR: #52"))
    _, claude = session(tmp_path, processes, model="big", fallback_model="small")
    claude.work(Issue(7, "In progress"), nothing)
    started = []

    for now in (RESETS - timedelta(seconds=1), RESETS):
        processes.calls = []
        claude.now = lambda now=now: now
        claude.improve((52,), nothing)
        started.append(models(processes.claude()[0]))

    assert started == [["--model", "small"], ["--model", "big", "--fallback-model", "small"]]


def test_without_a_fallback_a_limit_still_waits_for_the_reset(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    _, claude = session(tmp_path, processes, model="big")

    assert claude.work(Issue(7, "In progress"), nothing) == CUT_OFF
    assert [models(args) for args in claudes(processes)] == [["--model", "big"]]


def test_a_session_cut_off_on_the_fallback_waits_for_the_reset(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    _, claude = session(tmp_path, processes, model="big", fallback_model="small")

    assert claude.work(Issue(7, "In progress"), nothing) == CUT_OFF
    assert [models(args) for args in claudes(processes)] == [
        ["--model", "big", "--fallback-model", "small"],
        ["--model", "small"],
    ]


def test_a_session_started_on_the_fallback_and_cut_off_after_the_reset_waits(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    _, claude = session(tmp_path, processes, model="big", fallback_model="small")
    claude.fallback_until = datetime(2026, 11, 23, 2, 0, 0).timestamp()
    later = datetime(2026, 11, 23, 3, 0, 0)

    def pass_the_reset(_):
        claude.now = lambda: later  # the session outlasts the reset it started before

    processes.on_wait = pass_the_reset

    assert claude.work(Issue(7, "In progress"), nothing) == CUT_OFF
    assert [models(args) for args in claudes(processes)] == [["--model", "small"]]


LINT_NOTE = (
    "Back in Todo: main's `lint` failed (https://github.com/owner/repo/actions/runs/5) after "
    "PR #40 merged, and the loop is reverting PR #40."
)


def test_a_session_on_a_reverted_issue_is_told_why_and_to_start_from_the_reverted_work(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    repo, claude = session(tmp_path, processes)

    claude.work(Issue(7, "In progress", reverted=LINT_NOTE), nothing)

    prompt = processes.claude()[0][2]
    assert prompt.startswith("Work on issue #7 on branch someone/7-ralph.\n")
    assert prompt.endswith(
        "\nReverted: " + LINT_NOTE + "\nStart from that PR's work, on this branch cut from "
        "the new main: revert its revert, then find and fix what turned main red before you "
        "open a PR again.\n"
    )


def test_a_session_on_an_issue_never_reverted_has_no_reverted_note(tmp_path):
    processes = FakeProcesses(result("PR: #52"))
    repo, claude = session(tmp_path, processes)

    claude.work(Issue(7, "In progress"), nothing)

    assert "Reverted:" not in processes.claude()[0][2]


def test_the_session_carried_on_with_the_fallback_still_calls_while_running(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    polled = []

    def fallback_polls_once(_):
        processes.events = (result("PR: #52"),)
        if len(claudes(processes)) == 2 and not polled:
            polled.append(True)
            processes.polls = len(processes.waits) + 1

    processes.on_wait = fallback_polls_once
    _, claude = session(tmp_path, processes, model="big", fallback_model="small")
    calls = []

    outcome = claude.work(Issue(7, "In progress"), lambda: calls.append(len(claudes(processes))))

    assert outcome == Outcome(pr=52)
    assert calls == [2]  # once, while the fallback ran


def test_a_fallback_session_cut_off_by_a_limit_message_waits_for_that_reset(tmp_path):
    processes = FakeProcesses(rate_limit("rejected", 1796275800), limited())
    then(processes, limited())
    _, claude = session(tmp_path, processes, model="big", fallback_model="small")

    outcome = claude.work(Issue(7, "In progress"), nothing)

    assert outcome.pr is None and outcome.limit_resets is not None


def test_the_improvers_prompt_ends_with_how_to_see_its_prs_through_review(tmp_path):
    processes = FakeProcesses(result("Done.\nPR: #63\n"))
    _, claude = session(tmp_path, processes)

    claude.improve((60,), nothing)

    assert processes.claude()[0][2] == "Review PRs #60.\n" + IMPROVER_TAIL


IMPROVER_TAIL = """
## Your PRs

Stay with each PR you open until it merges or needs the owner; nobody else answers its review.
Wait for its checks and the review (`gh pr checks <n> --watch`). Fix what they report with new
commits, never force pushes, and give a PR up after three failed rounds. Fix every hard finding,
reply on its thread saying what changed, then resolve it. Fix a judgement finding when that's
cheap; otherwise reply that you won't and why, then resolve it. After resolving threads, re-run
the PR's latest `review-threads` run (`gh run rerun <run-id>`), as resolving a thread starts no
run. When only `size` or `codeowners` fails, request the owner's review
(`gh pr edit <n> --add-reviewer the-owner`) and leave the PR to them. A PR you give up on or
leave to the owner goes in `NEEDS_HUMAN:` with why. End with a `PR: #<n>` line for each PR you
opened, merged or not.
"""
