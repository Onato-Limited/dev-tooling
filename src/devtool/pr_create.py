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


def app_settings(config: Path) -> dict[str, str]:
    if not config.exists():
        raise ConfigError(
            f"{WHO} can't start: {config} is missing. Add it with the project's GitHub App, one "
            f"name=value per line: {', '.join(APP_KEYS)}."
        )
    settings = read_settings(config, WHO)
    if missing := [key for key in APP_KEYS if key not in settings]:
        raise ConfigError(
            f"{WHO} can't start: {config} is missing {', '.join(missing)}. "
            "Add each as a name=value line."
        )
    return settings


def repo_root() -> Path:
    found = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if found.returncode != 0:
        raise ConfigError(
            f"{WHO} can't start: {Path.cwd()} isn't in a git repo. Run it from inside the repo's "
            "checkout."
        )
    return Path(found.stdout.strip())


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
        settings = app_settings((root or repo_root()) / ".ralph" / "config")

        def sign(data: bytes) -> bytes:
            key = keychain_key(settings["app_slug"], run, WHO)
            return openssl_signer(key, run, WHO)(data)

        post = github_post(urlopen, WHO)
        token = Tokens(
            settings["app_id"], settings["installation_id"], sign, post, time.time
        ).current()
    except (ConfigError, TokenError) as error:
        print(error)
        return 1
    # The token goes to this one call only: commits and pushes keep the git identity.
    env = {**(os.environ if environ is None else environ), "GH_TOKEN": token}
    return run(["gh", "pr", args.action, *gh_args], env=env).returncode
