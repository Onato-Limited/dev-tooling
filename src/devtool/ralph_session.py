"""One Ralph loop iteration: a fresh `claude -p` on an issue, in that issue's own worktree."""

import contextlib
import json
import re
import shlex
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from devtool.ralph import (
    POLL_SECONDS,
    Improvement,
    Issue,
    Outcome,
    PullRequest,
    RedCheck,
    branch_name,
)
from devtool.ralph_token import TokenError, TokenFile

STREAM = ["--permission-mode", "auto", "--output-format", "stream-json", "--verbose"]
# The result Claude Code gives when the usage limit stops a session, as of 2026-12:
# "You've hit your 5-hour limit · resets 6:30pm (Pacific/Auckland)", or for a longer window
# "You've hit your Fable limit · resets Dec 20 at 5pm (Pacific/Auckland)".
LIMIT_MESSAGE = re.compile(
    r"hit your .*limit · resets (?:([A-Z][a-z]{2}) (\d{1,2}) at )?"
    r"(\d{1,2})(?::(\d{2}))?(am|pm) \(([^)]+)\)"
)
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# How long to wait when a usage-limit error gives no reset this module can read.
UNREAD_LIMIT_WAIT = timedelta(hours=5)
CONTINUING = (
    "\nContinuing: the last session was cut off by the usage limit; there is no owner ruling."
    " Commit or carry forward what the worktree holds.\n"
)
# With `devtool ralph --local-ci`, Actions can't run the PR's checks; `{devtool}` is this devtool.
REVERTED = (
    "\nReverted: {note}\nStart from that PR's work, on this branch cut from the new main: revert "
    "its revert, then find and fix what turned main red before you open a PR again.\n"
)
LOCAL_CI = (
    "\nThis project's Actions can't run, so no check or review runs on GitHub. In step 6, don't"
    " wait for `gh pr checks`: run `{devtool} local-ci <number>` from the worktree. It runs the"
    " required checks and the review here, and posts their results and the review's threads on"
    " the PR. Fix what it reports, threads included, by step 6's rules, then run it again; after"
    " three failed rounds, stop. Don't pass `--merge`: the loop merges the PR once it passes.\n"
)
# When the session cut off was itself resumed for a ruling, its resume note follows this.
CONTINUED_RESUME = (
    "\nContinuing: the last session was cut off by the usage limit. Commit or carry forward what"
    " the worktree holds.\n"
)


# What a Claude Code parent sets in its children's environment, which would make `claude` one of
# them. Only these go: the rest of CLAUDE* (config dir, provider, login) is the user's.
PARENT_MARKERS = frozenset(
    [
        "CLAUDECODE",
        "CLAUDE_CODE_CHILD_NOTES_DIR",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_EXECPATH",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "CLAUDE_CODE_MESSAGING_TOKEN",
        "CLAUDE_CODE_SESSION_ATTENDED",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_EFFORT",
        "CLAUDE_PID",
    ]
)


class SessionTokens(Protocol):
    def session_env(self, environ: dict[str, str]) -> dict[str, str]: ...

    def current(self) -> str: ...


@dataclass(frozen=True)
class Bot:
    """The GitHub App's bot user, from the config's `app_slug` and the bot's user ID."""

    app_slug: str
    user_id: int

    @property
    def login(self) -> str:
        return f"{self.app_slug}[bot]"

    def git_env(self, helper: str = "ralph") -> dict[str, str]:
        """Commits as the bot, pushed over HTTPS with the bot's token through `helper` (a session's
        `git-credential-ralph` by default): an SSH remote would push with the owner's key, and the
        helper list is emptied first so the keychain's owner credentials aren't offered."""
        email = f"{self.user_id}+{self.login}@users.noreply.github.com"
        return {
            "GIT_AUTHOR_NAME": self.login,
            "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": self.login,
            "GIT_COMMITTER_EMAIL": email,
            "GIT_CONFIG_COUNT": "4",
            "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf",
            "GIT_CONFIG_VALUE_0": "git@github.com:",
            "GIT_CONFIG_KEY_1": "url.https://github.com/.insteadOf",
            "GIT_CONFIG_VALUE_1": "ssh://git@github.com/",
            "GIT_CONFIG_KEY_2": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_2": "",
            "GIT_CONFIG_KEY_3": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_3": helper,
        }


@dataclass
class ClaudeSession:
    repo: Path
    branch_prefix: str
    bot: Bot
    tokens: SessionTokens
    session_path: str | None
    update_hook: str | None
    approver: str
    run: Callable[..., subprocess.CompletedProcess]
    start: Callable[..., subprocess.Popen]
    environ: dict[str, str]
    now: Callable[[], datetime]
    # Issues whose last session the limit ended → that session's resume note, if it had one.
    cut_off: dict[int, str] = field(default_factory=dict)
    say: Callable[[str], None] = lambda _: None  # a progress line for the terminal
    model: str | None = None
    fallback_model: str | None = None
    # When the model's usage limit resets: until then, sessions start on the fallback.
    fallback_until: float | None = None
    started_on_fallback: bool = False  # the last session's
    local_ci: str | None = None  # with --local-ci: the devtool the session runs it with
    devtool: str = "devtool"  # the devtool running this loop, for the session's own runs

    def work(self, issue: Issue, while_running: Callable[[], None]) -> Outcome:
        branch, worktree = self._branch(issue.number), self._worktree(issue.number)
        resuming, failed = self._open_worktree(worktree, branch)
        if failed:
            return Outcome(pr=None, needs_human=failed)
        own = self.repo / ".ralph" / "PROMPT.md"
        prompt = (own if own.exists() else files("devtool").joinpath("ralph_prompt.md")).read_text()
        for name, value in (
            ("issue", str(issue.number)),
            ("branch", branch),
            ("approver", self.approver),
            ("devtool", self.devtool),
            ("test_shapes", files("devtool").joinpath("test_shapes.md").read_text()),
        ):
            prompt = prompt.replace("{" + name + "}", value)
        if self.local_ci:
            prompt += LOCAL_CI.replace("{devtool}", self.local_ci)
        if issue.reverted:
            prompt += REVERTED.format(note=issue.reverted)
        note, base = "", prompt
        if issue.number in self.cut_off:
            note = self.cut_off.pop(issue.number)
            prompt += CONTINUED_RESUME + note if note else CONTINUING
        elif resuming:
            note, failed = self._resuming(branch)
            if failed:
                return Outcome(pr=None, needs_human=failed)
            prompt += note
        started = f"#{issue.number} started: {issue.title}"
        text, log = self._claude(prompt, worktree, str(issue.number), while_running, started)
        resets = limit_resets(log, self.now())
        if resets is not None and self._fall_back(resets):
            prompt = base + (CONTINUED_RESUME + note if note else CONTINUING)
            carries_on = f"#{issue.number} carries on with {self._models()[1]}"
            text, log = self._claude(prompt, worktree, str(issue.number), while_running, carries_on)
            resets = limit_resets(log, self.now())
        if resets is not None:
            self.cut_off[issue.number] = note
            return Outcome(pr=None, limit_resets=resets)
        if text is None:
            return Outcome(pr=None, needs_human=f"the session ended without a result; see {log}")
        return outcome(text)

    def _open_worktree(self, worktree: Path, branch: str) -> tuple[bool, str | None]:
        """Whether an earlier session's worktree or branch is still there, and what failed, if the
        worktree couldn't be had. A worktree still there is reused; else one is added on the
        branch, locally or on `origin` (git checks the remote one out as a tracking branch), else
        on a new branch cut from `origin/main`."""
        if failed := self._git(["fetch", "origin"]):
            return False, failed
        if worktree.exists():
            return True, None
        resuming = self._has_branch(branch)
        start = [branch] if resuming else ["-b", branch, "origin/main"]
        return resuming, self._git(["worktree", "add", str(worktree), *start])

    def _has_branch(self, branch: str) -> bool:
        refs = [f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"]
        found = self.run(
            ["git", "-C", str(self.repo), "for-each-ref", "--format=%(refname)", *refs],
            capture_output=True,
            text=True,
        ).stdout
        return bool(found.strip())

    def _resuming(self, branch: str) -> tuple[str, str | None]:
        """The prompt's note that the session resumes, or what failed in looking for its PR."""
        try:
            env = self.tokens.session_env(own_environ(self.environ))
        except TokenError as error:
            return "", f"the bot's token: {error}"
        done = self.run(
            ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number"]
            + ["--jq", ".[].number"],
            capture_output=True,
            text=True,
            cwd=self.repo,
            env=env,
        )
        if done.returncode != 0:
            return "", f"gh pr list failed: {done.stderr.strip()}"
        found = done.stdout.split()
        pr = f"open PR #{found[0]}" if found else "no open PR"
        return (
            f"\nResuming: an earlier session left branch `{branch}` with {pr}. Before anything"
            " else, read the latest comments on the issue and on the PR: the owner's ruling is"
            " there.\n"
        ), None

    def remove(self, issue: int) -> str | None:
        """What failed, or None once the issue's worktree and branch are gone or never existed."""
        worktree, branch = self._worktree(issue), self._branch(issue)
        if worktree.exists() and (failed := self._git(["worktree", "remove", str(worktree)])):
            return failed
        if self._git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]):
            return None
        return self._git(["branch", "-D", branch])  # -D: a squash merge leaves it unmerged

    def worktrees(self) -> list[int]:
        """The issues with a worktree of the loop's: on the issue's path and branch."""
        done = self.run(
            ["git", "-C", str(self.repo), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
        )
        if done.returncode != 0:
            return []
        found = []
        for block in done.stdout.split("\n\n"):
            fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
            path = Path(fields.get("worktree", ""))
            number = path.name.removeprefix(f"{self.repo.name}-")
            if path.parent != self.repo.parent or not number.isdigit():
                continue
            if fields.get("branch") == f"refs/heads/{self._branch(int(number))}":
                found.append(int(number))
        return found

    def in_use(self, issue: int) -> str | None:
        """What is working in the issue's worktree: a process whose directory is in it, such as an
        IDE's service, would be left in a deleted directory."""
        try:
            done = self.run(["lsof", "-d", "cwd", "-F", "pcn"], capture_output=True, text=True)
        except FileNotFoundError:
            return None
        worktree = self._worktree(issue)
        pid = command = ""
        for line in done.stdout.splitlines():
            field, value = line[:1], line[1:]
            if field == "p":
                pid = value
            elif field == "c":
                command = value
            elif field == "n" and Path(value).is_relative_to(worktree):
                return f"{command} (pid {pid}) is working in it"
        return None

    def update(self, pr: PullRequest) -> str | None:
        """Merges `main` into the PR's branch and pushes it as the bot; what failed, if it didn't.
        Not GitHub's update-branch, so that `update_hook` can resolve conflicts or add commits."""
        try:  # minted first: a failure must leave no worktree, nor reach a running session
            env = self.tokens.session_env(
                {**own_environ(self.environ), **self.bot.git_env("!gh auth git-credential")}
            )
        except TokenError as error:
            return f"the bot's token: {error}"
        worktree = self.repo.parent / f"{self.repo.name}-update-{pr.number}"
        if failed := self._add_worktree(worktree, ["--detach", f"origin/{pr.branch}"]):
            return failed
        failed = self._merge_main(worktree, env) or self._git_in(
            worktree, env, ["push", "origin", f"HEAD:refs/heads/{pr.branch}"]
        )
        # --force: after a failed merge the worktree holds its conflicts, which nothing needs.
        left = self._git(["worktree", "remove", "--force", str(worktree)])
        return failed or left

    def _merge_main(self, worktree: Path, env: dict[str, str]) -> str | None:
        merge_failed = self._git_in(worktree, env, ["merge", "--no-edit", "origin/main"])
        if self.update_hook:
            done = self._run_in(worktree, env, ["/bin/sh", "-c", self.update_hook])
            if done.returncode != 0:
                return f"update_hook failed (exit {done.returncode}): {done.stderr.strip()}"
        conflicted = self._run_in(worktree, env, ["git", "diff", "--name-only", "--diff-filter=U"])
        conflicted = conflicted.stdout.split()
        if conflicted:
            return f"merging main conflicts in {', '.join(conflicted)}"
        merging = self._git_in(worktree, env, ["rev-parse", "-q", "--verify", "MERGE_HEAD"]) is None
        # The hook resolved the conflict; the commit takes only what it staged.
        if merging and (failed := self._git_in(worktree, env, ["commit", "--no-edit"])):
            return failed
        status = self._run_in(worktree, env, ["git", "status", "--porcelain"]).stdout
        if self.update_hook and (left := [line[3:] for line in status.splitlines()]):
            return f"update_hook left uncommitted changes in {', '.join(left)}"
        if self._git_in(worktree, env, ["merge-base", "--is-ancestor", "origin/main", "HEAD"]):
            return merge_failed or "main is not merged in after update_hook"
        return None

    def improve(self, prs: tuple[int, ...], while_running: Callable[[], None]) -> Improvement:
        named = "PRs " + ", ".join(f"#{n}" for n in prs)
        prompt = (self.repo / ".ralph" / "IMPROVE.md").read_text().replace("{prs}", named)
        prompt += files("devtool").joinpath("ralph_improve.md").read_text()
        prompt = prompt.replace("{approver}", self.approver)
        return self._off_main(prompt, "improve", while_running, "Improver started")

    def fix_main(self, check: RedCheck, while_running: Callable[[], None]) -> Improvement:
        if check.pr is None:
            return Improvement(needs_human=f"`{check.name}` is red with no PR to blame")
        prompt = (
            files("devtool")
            .joinpath("ralph_fix_main.md")
            .read_text()
            .format(check=check.name, run=check.url, pr=check.pr, comes_back=comes_back(check))
        )
        return self._off_main(prompt, "fix-main", while_running, "Fix-main session started")

    def _off_main(
        self, prompt: str, kind: str, while_running: Callable[[], None], started: str
    ) -> Improvement:
        """A session in a detached worktree of main, which is removed after it."""
        worktree = self.repo.parent / f"{self.repo.name}-{kind}-{self.now():%Y%m%d-%H%M%S}"
        if failed := self._add_worktree(worktree, ["--detach", "origin/main"]):
            return Improvement(needs_human=failed)
        text, log = self._claude(prompt, worktree, kind, while_running, started)
        left = self._git(["worktree", "remove", str(worktree)])
        if text is None:
            return Improvement(
                needs_human=f"the session ended without a result; see {log}", left_in_place=left
            )
        return Improvement(
            prs=numbers("PR", text),
            proposals=numbers("PROPOSED", text),
            needs_human=outcome(text).needs_human,
            left_in_place=left,
        )

    def _on_fallback(self) -> bool:
        return self.fallback_until is not None and self.now().timestamp() < self.fallback_until

    def _fall_back(self, resets: float) -> bool:
        """Whether sessions move to the fallback until `resets`: not if there is none, or the
        session cut off started on it. Not judged by the clock: a session can outlast the reset."""
        if not self.fallback_model or self.started_on_fallback:
            return False
        self.fallback_until = resets
        until = datetime.fromtimestamp(resets)
        self.say(f"usage limit reached; sessions run on {self.fallback_model} until {until:%H:%M}")
        return True

    def _models(self) -> list[str]:
        """`--model` and `--fallback-model` for the next session. On the fallback, its first model
        is the session's and the rest are its fallbacks."""
        model, fallback = self.model, self.fallback_model
        if self._on_fallback():
            model, _, fallback = self.fallback_model.partition(",")
        return [
            *(["--model", model.strip()] if model else []),
            *(["--fallback-model", fallback.strip()] if fallback else []),
        ]

    def _add_worktree(self, worktree: Path, start: list[str]) -> str | None:
        return self._git(["fetch", "origin"]) or self._git(
            ["worktree", "add", str(worktree), *start]
        )

    def _git_in(self, worktree: Path, env: dict[str, str], step: list[str]) -> str | None:
        if (done := self._run_in(worktree, env, ["git", *step])).returncode != 0:
            return f"git {' '.join(step[:2])} failed: {done.stderr.strip()}"
        return None

    def _run_in(
        self, worktree: Path, env: dict[str, str], args: list[str]
    ) -> subprocess.CompletedProcess[str]:
        return self.run(args, cwd=worktree, env=env, capture_output=True, text=True)

    def _branch(self, issue: int) -> str:
        return branch_name(self.branch_prefix, issue)

    def _worktree(self, issue: int) -> Path:
        return self.repo.parent / f"{self.repo.name}-{issue}"

    def _git(self, step: list[str]) -> str | None:
        """What failed, or None if it ran."""
        done = self.run(["git", "-C", str(self.repo), *step], capture_output=True, text=True)
        if done.returncode != 0:
            return f"git {' '.join(step[:2])} failed: {done.stderr.strip()}"
        return None

    def _claude(
        self,
        prompt: str,
        worktree: Path,
        name: str,
        while_running: Callable[[], None],
        started: str,
    ) -> tuple[str | None, Path]:
        """The session's final result, if it reached one, and its log."""
        logs = self.repo / ".ralph" / "logs"
        logs.mkdir(exist_ok=True)
        log = logs / f"{self.now():%Y%m%d-%H%M%S}-{name}.log"
        self.say(f"{started}\nlog {log}, worktree {worktree}")
        with tempfile.TemporaryDirectory() as tmp, log.open("w") as out:
            private = Path(tmp)
            token = TokenFile(private / "token", self.tokens.current, self.now)
            environ = with_session_path(self.session_path, without_token(own_environ(self.environ)))
            self.started_on_fallback = self._on_fallback()
            process = self.start(
                ["claude", "-p", prompt, *self._models(), *STREAM],
                cwd=worktree,
                env={
                    **with_token_file(private / "bin", environ),
                    **self.bot.git_env(),
                    "RALPH_TOKEN_FILE": str(token.path),
                },
                stdout=out,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                while not exited(process):
                    with contextlib.suppress(TokenError):  # the old token has a while left
                        token.refresh()
                    while_running()
            finally:
                process.kill()  # before its token and tools go with the directory
                process.wait()
        return final_result(log), log


def exited(process: subprocess.Popen) -> bool:
    try:
        process.wait(timeout=POLL_SECONDS)
    except subprocess.TimeoutExpired:
        return False
    return True


def own_environ(environ: dict[str, str]) -> dict[str, str]:
    """Without the CLAUDE* variables a Claude Code parent sets, which make `claude` a child."""
    return {k: v for k, v in environ.items() if k not in PARENT_MARKERS}


def without_token(environ: dict[str, str]) -> dict[str, str]:
    """Without the owner's tokens: the session's `gh` reads the bot's from its token file."""
    return {k: v for k, v in environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}


def with_session_path(session_path: str | None, environ: dict[str, str]) -> dict[str, str]:
    if session_path is None:
        return environ
    return {**environ, "PATH": f"{session_path}:{environ['PATH']}"}


def with_token_file(bin: Path, environ: dict[str, str]) -> dict[str, str]:
    """With a `gh` first on the PATH that runs the real one with the token file's token, and
    the git credential helper that answers with it."""
    bin.mkdir()
    path = shlex.quote(environ["PATH"])
    script(bin / "gh", f'GH_TOKEN=$(cat "$RALPH_TOKEN_FILE") PATH={path} exec gh "$@"')
    script(
        bin / "git-credential-ralph",
        'test "$1" = get || exit 0\n'
        "echo username=x-access-token\n"
        'echo "password=$(cat "$RALPH_TOKEN_FILE")"',
    )
    return {**environ, "PATH": f"{bin}:{environ['PATH']}"}


def script(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o700)


def events(log: Path) -> list[dict]:
    """The log's stream events, newest last."""
    return parsed(log.read_text().splitlines())


def parsed(lines: list[str]) -> list[dict]:
    """The lines that are stream events; stderr shares the log, and a killed session cuts its
    last line."""
    found = []
    for line in lines:
        with contextlib.suppress(json.JSONDecodeError):
            event = json.loads(line)
            found += [event] if isinstance(event, dict) else []
    return found


def final_result(log: Path) -> str | None:
    """The last result's text."""
    results = [event for event in events(log) if event.get("type") == "result"]
    return results[-1].get("result") if results else None


def limit_resets(log: Path, now: datetime) -> float | None:
    """When the usage limit that cut the session off resets, as epoch seconds, or None when it
    wasn't cut off: by an error result saying so, or by a rejected five-hour window."""
    found = events(log)
    windows = [e.get("rate_limit_info") or {} for e in found if e.get("type") == "rate_limit_event"]
    rejected = windows[-1] if windows and windows[-1].get("status") == "rejected" else {}
    if rejected.get("rateLimitType") == "five_hour" and rejected.get("resetsAt"):
        return float(rejected["resetsAt"])
    results = [e for e in found if e.get("type") == "result"]
    last = results[-1] if results else {}
    if not last.get("is_error"):
        return None
    said = LIMIT_MESSAGE.search(str(last.get("result")))
    if said is None:
        if last.get("api_error") == "usage_limit_reached":
            return (now + UNREAD_LIMIT_WAIT).timestamp()
        return None
    month, day, hour, minute, half, zone = said.groups()
    local = now.astimezone(ZoneInfo(zone))
    hour = int(hour) % 12 + (12 if half == "pm" else 0)
    reset = local.replace(hour=hour, minute=int(minute or 0), second=0, microsecond=0)
    if month is None:
        return (reset + timedelta(days=1 if reset <= local else 0)).timestamp()
    # The message names no year: the reset is the nearest year's that has the date (Feb 29).
    dates = []
    for year in (local.year - 1, local.year, local.year + 1):
        with contextlib.suppress(ValueError):
            dates.append(reset.replace(year=year, month=MONTHS.index(month) + 1, day=int(day)))
    if not dates:  # a date no year has, which only a changed message could give
        return (now + UNREAD_LIMIT_WAIT).timestamp()
    return min(dates, key=lambda d: abs(d - local)).timestamp()


def comes_back(check: RedCheck) -> str:
    """Whether the blamed PR's work will be done again: its issues are back in Todo."""
    if not check.issues:
        return f"PR #{check.pr} closed no issue, so nothing will do its work again."
    closed = ", ".join(f"#{n}" for n in check.issues)
    are = "is" if len(check.issues) == 1 else "are"
    return (
        f"PR #{check.pr} closed {closed}, which {are} back in Todo, so their work will be redone."
    )


def outcome(text: str) -> Outcome:
    prs = numbers("PR", text)
    human = re.search(r"^NEEDS_HUMAN: (.+?)\s*$", text, re.MULTILINE)
    return Outcome(
        pr=prs[0] if prs else None,
        needs_human=human.group(1) if human else None,
        also=prs[1:],
    )


def numbers(marker: str, text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(rf"^{marker}: #(\d+)\s*$", text, re.MULTILINE))
