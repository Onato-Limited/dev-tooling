"""Set a repo up for the owner gate's app: an environment only the default branch can deploy
from, holding the app's ID and key.

The key is read from the login keychain, from an item stored with no trusted apps, so macOS asks
before each read. An agent on this Mac can't read it unnoticed."""

import argparse
import base64
import json
import re
import subprocess
from typing import TextIO

from devtool import gh as gh_cli

ENVIRONMENT = "owner-gate"
SERVICE = "devtool-owner-gate"  # the keychain item; its account is the app's ID
ACCOUNT = re.compile(r'"acct"<blob>="([^"]+)"')

PARSER = argparse.ArgumentParser(prog="devtool owner-gate-setup", description=__doc__)
PARSER.add_argument("--repo", required=True, help="owner/name")


class KeychainError(Exception):
    """The keychain has no item for the app, or wouldn't give its key."""


def keychain(security) -> tuple[str, str]:
    """The app's ID and its key. The item's secret is the key in base64, since `security -w`
    prints a secret with newlines in it as hex."""
    item = security(
        ["security", "find-generic-password", "-s", SERVICE], capture_output=True, text=True
    )
    found = ACCOUNT.search(item.stdout)  # a missing item prints nothing to stdout
    if found is None:
        raise KeychainError(
            f"No keychain item {SERVICE}. Store the app's key once, so that every read asks you:\n"
            f'  security add-generic-password -U -s {SERVICE} -a <app-id> -T "" '
            '-w "$(base64 -i key.pem)"\n'
            "then delete key.pem."
        )
    key = security(
        ["security", "find-generic-password", "-s", SERVICE, "-w"], capture_output=True, text=True
    )
    if key.returncode != 0:
        raise KeychainError(
            f"Couldn't read the key from {SERVICE}: {key.stderr.strip()}\n"
            "Run this yourself, and allow the keychain's prompt."
        )
    return found.group(1), base64.b64decode(key.stdout.strip()).decode()


def main(
    argv: list[str],
    stdin: TextIO | None = None,
    subprocess_run=subprocess.run,
    security=subprocess.run,
) -> int:
    args = PARSER.parse_args(argv)
    try:
        app_id, key = keychain(security)
    except KeychainError as error:
        print(error)
        return 1
    run = gh_cli.runner(subprocess_run)
    repo, environment = args.repo, f"repos/{args.repo}/environments/{ENVIRONMENT}"
    branch = run(["api", f"repos/{repo}", "--jq", ".default_branch"]).strip()
    policy = {"protected_branches": False, "custom_branch_policies": True}
    run(
        ["api", "-X", "PUT", environment, "--input", "-"],
        json.dumps({"deployment_branch_policy": policy}),
    )
    policies = f"{environment}/deployment-branch-policies"
    # Every page: a branch on a later page could otherwise use the key unnoticed.
    names = run(["api", "--paginate", policies, "--jq", ".branch_policies[].name"]).splitlines()
    others = [name for name in names if name != branch]
    if others:
        print(
            f"Environment {ENVIRONMENT} on {repo} also lets {', '.join(others)} deploy, so a run "
            f"from there could use the app's key. Remove {'them' if len(others) > 1 else 'it'} "
            f"under Settings → Environments → {ENVIRONMENT}, then run this again."
        )
        return 1
    if branch not in names:
        run(
            ["api", "-X", "POST", policies, "--input", "-"],
            json.dumps({"name": branch, "type": "branch"}),
        )
    for name, value in (("OWNER_GATE_APP_ID", app_id), ("OWNER_GATE_APP_KEY", key)):
        run(["secret", "set", name, "--env", ENVIRONMENT, "--repo", repo], value)
    print(
        f"Environment {ENVIRONMENT} on {repo}: deployments only from {branch}, with "
        "OWNER_GATE_APP_ID and OWNER_GATE_APP_KEY.\n"
        f"Install the owner-gate app on {repo} too, if it isn't already."
    )
    return 0
