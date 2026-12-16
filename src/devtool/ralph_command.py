"""Run the Ralph loop on a milestone of the project in the current directory: one fresh Claude
session per issue, as the project's GitHub App, until the milestone is done or needs you."""

import argparse
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TextIO

from devtool import local_ci_forge, local_ci_run, ralph
from devtool.gh import GitHubError, Run, runner
from devtool.ralph import Devices, GitHub, Session, dry_run
from devtool.ralph_config import Config, ConfigError, load
from devtool.ralph_github import GitHubAdapter
from devtool.ralph_runs import running
from devtool.ralph_session import ClaudeSession, SessionTokens
from devtool.ralph_token import TokenError, Tokens, github_post, keychain_key, openssl_signer
from devtool.ralph_wiring import CommandDevices, DevicesError, Runner, approver, bot, notifier
from devtool.review_threads import QueryError


@dataclass(frozen=True)
class Parts:
    github: GitHub
    session: Session
    devices: Devices
    notify: Callable[[str], None]
    improves: bool  # the project has an improver prompt
    # Mints a token before the loop: a missing key then stops it before an issue moves.
    preflight: Callable[[], object] = lambda: None
    say: Callable[[str], None] = lambda _: None  # a progress line for the terminal
    local_ci: Callable[[int, bool], None] | None = None  # in local mode: PR, merge step only
    local_audit: Callable[[str], bool] | None = None  # in local mode: a commit of main


class NoDevices:
    def issues(self) -> list[int]:
        return []

    def prune(self, issue: int) -> str | None:
        return None


def from_home(entry: str) -> Path | None:
    """`~` or `~/…` from the home directory. `~name` isn't expanded: it stays from the checkout."""
    if entry == "~" or entry.startswith("~/"):
        return Path.home() / entry[1:].lstrip("/")
    return None


IMPROVE = Path(".ralph") / "IMPROVE.md"  # the improver runs only when the project has one


def as_app(run: Runner, tokens: SessionTokens) -> Run:
    """`gh` as the app, with a token minted for each call: installation tokens last an hour."""

    def publish(args: list[str], stdin: str | None = None) -> str:
        say = progress(datetime.now, sys.stdout)
        return runner(run, time.sleep, say, token=tokens.current())(args, stdin)

    return publish


def assemble(
    config: Config,
    repo: Path,
    gh: Run,
    run: Runner,
    start: Callable[..., subprocess.Popen],
    environ: dict[str, str],
    *,
    tokens: SessionTokens,
    local_ci: bool = False,
) -> Parts:
    """The loop's parts for the project checked out at `repo`; `gh` is the owner's login."""
    prefix, login = branch_prefix(run, repo), approver(gh)
    name = gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], None)
    github = GitHubAdapter(
        name.strip(),
        config.board_owner,
        config.board_number,
        config.review_check,
        gh,
        branch_prefix=prefix,
        approver=login,
        bot=f"{config.app_slug}[bot]",
        merge_mode=config.merge_mode,
        audit_check=config.audit_check,
        inbox_url=config.inbox_url,
        local_ci=local_ci,
        publish=as_app(run, tokens),
    )
    say = progress(datetime.now, sys.stdout)
    session_path = config.session_path and ":".join(
        str(from_home(entry) or repo / entry) for entry in config.session_path.split(":")
    )
    session = ClaudeSession(
        repo=repo,
        branch_prefix=prefix,
        bot=bot(config.app_slug, gh),
        tokens=tokens,
        session_path=session_path,
        update_hook=config.update_hook,
        approver=login,
        run=run,
        start=start,
        environ=environ,
        now=datetime.now,
        say=say,
        model=config.model,
        fallback_model=config.fallback_model,
        # The session runs local-ci with the devtool running this loop, so their versions match.
        local_ci=sys.argv[0] if local_ci else None,
        devtool=sys.argv[0],
    )
    devices: Devices = NoDevices()
    if config.cleanup_list and config.cleanup_prune:
        devices = CommandDevices(config.cleanup_list, config.cleanup_prune, repo, run)
    improves = (repo / IMPROVE).exists()
    notify = notifier(config.notify, repo, run)
    run_local = local_runner(repo, say) if local_ci else None
    audit = local_auditor(repo, say) if local_ci else None
    return Parts(
        github, session, devices, notify, improves, lambda: tokens.current(), say, run_local, audit
    )


def local_runner(repo: Path, say: Callable[[str], None]) -> Callable[[int, bool], None]:
    """`local-ci --merge` on a PR, or only its merge step, in this process; what GitHub refuses
    is said, and the loop carries on."""
    forge = local_ci_forge.GhForge(root=repo)

    def run_local(pr: int, merge_only: bool) -> None:
        try:
            if merge_only:
                local_ci_run.merge_posted(pr, forge)
            else:
                local_ci_run.run(pr, forge, merge=True)
        except (GitHubError, QueryError, TokenError, ConfigError) as error:
            say(f"PR #{pr}: local-ci couldn't run: {error}")

    return run_local


def local_auditor(repo: Path, say: Callable[[str], None]) -> Callable[[str], bool]:
    """`local-ci --audit` on a commit of main, in this process: whether it posted the audit.
    What GitHub refuses is said."""
    forge = local_ci_forge.GhForge(root=repo)

    def audit(sha: str) -> bool:
        try:
            return local_ci_run.audit_posted(sha, forge) == 0
        except (GitHubError, QueryError, TokenError, ConfigError) as error:
            say(f"{sha[:7]}: local-ci --audit couldn't run: {error}")
            return False

    return audit


def progress(now: Callable[[], datetime], out: TextIO) -> Callable[[str], None]:
    """Prints a progress line as `HH:MM text`, with any further lines indented under the text;
    plain lines, so they read the same piped or through `tee`."""

    def say(text: str) -> None:
        first, *rest = text.splitlines()
        out.write("".join([f"{now():%H:%M} {first}\n", *(f"      {line}\n" for line in rest)]))
        out.flush()

    return say


def branch_prefix(run: Runner, repo: Path) -> str:
    """The repo's git identity: `github.user`, else the email's name without GitHub's `NNN+`."""
    for key in ("github.user", "user.email"):
        done = run(["git", "-C", str(repo), "config", key], capture_output=True, text=True)
        if done.returncode == 0 and done.stdout.strip():
            return re.sub(r"^\d+\+", "", done.stdout.strip().split("@")[0])
    raise ConfigError(
        "Ralph loop can't start: git has no github.user or user.email for this repo. Set one: "
        "git config github.user <login>"
    )


def live(config: Config, repo: Path, local_ci: bool) -> Parts:
    def sign(data: bytes) -> bytes:
        # The key is read from the keychain only when a token is minted, so a dry run needs none.
        return openssl_signer(keychain_key(config.app_slug, subprocess.run), subprocess.run)(data)

    post = github_post(urllib.request.urlopen)
    tokens = Tokens(config.app_id, config.installation_id, sign, post, time.time)
    gh = runner(subprocess.run, time.sleep, progress(datetime.now, sys.stdout))
    return assemble(
        config,
        repo,
        gh,
        subprocess.run,
        subprocess.Popen,
        dict(os.environ),
        tokens=tokens,
        local_ci=local_ci,
    )


def main(
    argv: list[str],
    stdin: TextIO = sys.stdin,
    *,
    repo: Path | None = None,
    connect: Callable[[Config, Path, bool], Parts] = live,
) -> int:
    parser = argparse.ArgumentParser(prog="devtool ralph", description=__doc__)
    parser.add_argument("--milestone", type=int, required=True, help="the parent issue")
    parser.add_argument("--dry-run", action="store_true", help="print the next issue and stop")
    parser.add_argument(
        "--max-iterations", type=int, default=3, help="sessions to start at most; 0 for no cap"
    )
    parser.add_argument(
        "--local-ci",
        action="store_true",
        help="for when Actions can't run: count the PRs' local-ci runs, not their check runs",
    )
    args = parser.parse_args(argv)
    repo = repo or Path.cwd()
    parts = None  # pragma: no mutate  (only its truth is read)
    try:
        config = load(repo / ".ralph" / "config")
        parts = connect(config, repo, args.local_ci)
        if args.dry_run:
            print(dry_run(args.milestone, parts.github))
            return 0
        with running(repo, args.milestone):
            parts.preflight()
            ralph.run(
                args.milestone,
                parts.github,
                parts.session,
                parts.notify,
                time.time,
                time.sleep,
                args.max_iterations,
                improves=parts.improves,
                devices=parts.devices,
                say=parts.say,
                local_ci=parts.local_ci,
                local_audit=parts.local_audit,
            )
    except ConfigError as error:
        print(error)
        return 1
    except (GitHubError, TokenError, DevicesError) as error:
        said = str(error)  # a TokenError already says "Ralph loop can't …"
        stop = said if said.startswith("Ralph loop") else f"Ralph loop stopped: {said}"
        if parts and not args.dry_run:
            parts.notify(stop)
            parts.say(stop)
        else:
            print(stop)
        return 1
    return 0
