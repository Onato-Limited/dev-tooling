import argparse
import sys
from importlib.metadata import version

from devtool import (
    approval_rerun,
    blame_ignore_revs,
    codeowners,
    inbox_command,
    local_ci,
    main_alarm,
    main_audit,
    merge_when_green,
    mutation_test,
    owner_gate_post,
    owner_gate_setup,
    pr_create,
    pr_shape,
    pr_size,
    protected_paths,
    ralph_command,
    required_checks,
    review_comment,
    review_local,
    review_models,
    review_newest,
    review_prompt,
    review_skip,
    review_threads,
    review_verdict,
    run_failed,
    secrets_report,
)

COMMANDS = {
    "pr-size": pr_size,
    "pr-shape": pr_shape,
    "protected-paths": protected_paths,
    "codeowners": codeowners,
    "required-checks": required_checks,
    "secrets-report": secrets_report,
    "review-verdict": review_verdict,
    "review-comment": review_comment,
    "review-prompt": review_prompt,
    "review-threads": review_threads,
    "review-newest": review_newest,
    "review-skip": review_skip,
    "review-models": review_models,
    "review": review_local,
    "merge-when-green": merge_when_green,
    "main-audit": main_audit,
    "main-alarm": main_alarm,
    "ralph": ralph_command,
    "local-ci": local_ci,
    "approval-rerun": approval_rerun,
    "pr": pr_create,
    "inbox": inbox_command,
    "blame-ignore-revs": blame_ignore_revs,
    "mutation-test": mutation_test,
    "owner-gate-post": owner_gate_post,
    "owner-gate-setup": owner_gate_setup,
    "run-failed": run_failed,
}


# Unpacked, so it can't be swapped for `add_help=None`, which turns argparse's -h off as well.
OWN_HELP = {"add_help": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="devtool")
    parser.add_argument("--version", action="version", version=f"devtool {version(__package__)}")
    commands = parser.add_subparsers(dest="command", metavar="command", required=True)
    for name, module in COMMANDS.items():
        # Each command parses its own options, so its --help is its own. argparse.REMAINDER
        # can't be used for that: it drops arguments that start with "-".
        commands.add_parser(name, help=module.__doc__, **OWN_HELP)
    args, rest = parser.parse_known_args(argv)
    # sys.stdin is read here, not as a default argument, so a replaced stdin is the one used.
    return COMMANDS[args.command].main(rest, stdin=sys.stdin)
