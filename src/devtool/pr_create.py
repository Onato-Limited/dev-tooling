"""Open a PR as the project's GitHub App, so the owner can approve it."""

import argparse
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import TextIO

from devtool.ralph_config import ConfigError, read_settings
from devtool.ralph_token import TokenError, Tokens, github_post, keychain_key, openssl_signer

WHO = "devtool pr create"
APP_KEYS = ("app_id", "installation_id", "app_slug")


def app_settings(config: Path, who: str = WHO) -> dict[str, str]:
    if not config.exists():
        raise ConfigError(
            f"{who} can't start: {config} is missing. Add it with the project's GitHub App, one "
            f"name=value per line: {', '.join(APP_KEYS)}."
        )
    settings = read_settings(config, who)
    if missing := [key for key in APP_KEYS if key not in settings]:
        raise ConfigError(
            f"{who} can't start: {config} is missing {', '.join(missing)}. "
            "Add each as a name=value line."
        )
    return settings


def repo_root(who: str = WHO) -> Path:
    found = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if found.returncode != 0:
        raise ConfigError(
            f"{who} can't start: {Path.cwd()} isn't in a git repo. Run it from inside the repo's "
            "checkout."
        )
    return Path(found.stdout.strip())


def app_token(
    root: Path, who: str = WHO, run=subprocess.run, urlopen=urllib.request.urlopen
) -> str:
    """An installation token for the project's GitHub App, named in `root`'s .ralph/config."""
    settings = app_settings(root / ".ralph" / "config", who)

    def sign(data: bytes) -> bytes:
        key = keychain_key(settings["app_slug"], run, who)
        return openssl_signer(key, run, who)(data)

    post = github_post(urlopen, who)
    return Tokens(settings["app_id"], settings["installation_id"], sign, post, time.time).current()


def main(
    argv: list[str],
    stdin: TextIO = sys.stdin,
    run=subprocess.run,
    urlopen=urllib.request.urlopen,
    environ: dict[str, str] | None = None,
    root: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="devtool pr", description=__doc__)
    parser.add_argument(
        "action", choices=["create"], help="create: `gh pr create`, as the project's app"
    )
    args, gh_args = parser.parse_known_args(argv)
    try:
        token = app_token(root or repo_root(), WHO, run, urlopen)
    except (ConfigError, TokenError) as error:
        print(error)
        return 1
    # The token goes to this one call only: commits and pushes keep the git identity.
    env = {**(os.environ if environ is None else environ), "GH_TOKEN": token}
    return run(["gh", "pr", args.action, *gh_args], env=env).returncode
