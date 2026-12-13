"""Fail unless a Claude review approved and was refused no tool it needs."""

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

VERDICTS = ("APPROVE", "REQUEST_CHANGES")
REQUIRED_TOOLS = {"mcp__github_inline_comment__create_inline_comment"}
REQUIRED_COMMANDS = ("gh pr view", "gh pr diff", "gh issue view")


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def run_result(execution: Path) -> dict | None:
    messages = read_json(execution)
    if not isinstance(messages, list):
        return None
    results = [m for m in messages if isinstance(m, dict) and m.get("type") == "result"]
    return results[-1] if results else None


def model_that_ran(execution: Path) -> str | None:
    messages = read_json(execution)
    for message in messages if isinstance(messages, list) else []:
        if isinstance(message, dict) and message.get("subtype") == "init":
            return message.get("model")
    return None


def error_text(result: dict) -> str:
    return str(result.get("result") or "").strip() or "(the run gave no error text)"


def first_model_error(execution: Path | None) -> str | None:
    """Why the review's model failed before the fallback reviewed, from its run's result."""
    if execution is None or not execution.name:
        return None
    result = run_result(execution)
    if not result or not result.get("is_error"):
        return None
    model = model_that_ran(execution)
    named = f"`{model}`" if model else "The review's model"
    return f"{named} ended in an error first, so the fallback reviewed: {error_text(result)}"


def is_required(denial: dict) -> bool:
    if denial.get("tool_name") in REQUIRED_TOOLS:
        return True
    command = (denial.get("tool_input") or {}).get("command") or ""
    # Anywhere in the command: a chain that includes the diff still means the diff was refused.
    return any(required in command for required in REQUIRED_COMMANDS)


def describe(denial: dict) -> str:
    tool_input = denial.get("tool_input") or {}
    detail = tool_input.get("command") or tool_input.get("file_path") or json.dumps(tool_input)
    return f"{denial.get('tool_name', '?')}: {detail}"


FIX = "Fix the hard findings in the review comment and push."
AGAIN = "re-run the review job"


@dataclass(frozen=True)
class Next:
    """How to run the review again, and what can make its run fail, where it runs."""

    again: str = AGAIN
    unfinished: str = f"{AGAIN}, and check its Review step's log if it fails again"
    cause: str = "the model, effort or CLAUDE_CODE_OAUTH_TOKEN the workflow was given"
    tools: str = "the workflow's allowed tools"


def main(argv: list[str], stdin: TextIO = sys.stdin, fix: str = FIX, then: Next = Next()) -> int:
    parser = argparse.ArgumentParser(prog="devtool review-verdict", description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="the review's structured output")
    parser.add_argument("--execution", type=Path, required=True, help="the run's execution file")
    parser.add_argument(
        "--first-execution", type=Path, help="the review's model's run, when the fallback ran"
    )
    args = parser.parse_args(argv)

    if failed := first_model_error(args.first_execution):
        print(failed)
    result = run_result(args.execution)
    if result is None:
        print(
            f"Review: no run result in {args.execution}. A review counts only once its run "
            f"finishes; {then.unfinished}."
        )
        return 1
    if result.get("is_error"):
        # claude-code-action hides Claude's output, so this is the only place the cause shows.
        print(f"Review: the Claude run ended in an error: {error_text(result)}")
        print(f"  Fix the cause it names ({then.cause}), then {then.again}.")
        return 1
    denials = result.get("permission_denials") or []
    count = max(len(denials), result.get("permission_denials_count") or 0)
    # Unlisted denials can't be told apart, so they count as required.
    fatal = count > len(denials) or any(map(is_required, denials))
    if count:
        kind = "" if fatal else "optional "
        print(f"{count} {kind}tool calls were denied during the review:")
        for denial in denials:
            print(f"  {describe(denial)}")
    if fatal:
        print(
            "Review: a review that was refused a tool it needs to read the PR or post its "
            "findings does not count, whatever its verdict. Re-run it; if the same calls are "
            f"refused again, {then.tools} are missing them."
        )
        return 1
    output = read_json(args.output)
    verdict = output.get("verdict") if isinstance(output, dict) else None
    if verdict not in VERDICTS:
        print(
            f"Review: no verdict in {args.output}. A review counts only when it returns "
            f"{' or '.join(VERDICTS)}; {then.again}."
        )
        return 1
    if verdict == "APPROVE":
        return 0
    print(str(output.get("summary") or "").strip())
    print(f"Review: changes were requested. {fix}")
    return 1
