"""The model and fallback the Claude review runs on: the workflow's inputs when set, else the
base branch's `.github/review-model`. Read from the base so a PR can't choose its own reviewer,
and kept out of the calling workflow, since claude-code-action won't run for a PR that changes the
workflow that started it. Prints `model=` and `fallback-model=` lines for `$GITHUB_OUTPUT`."""

import argparse
import sys
from typing import TextIO

from devtool.review_prompt import from_base

PATH = ".github/review-model"
KEYS = ("model", "fallback-model")


class ReviewModelError(Exception):
    """The base branch's file can't be read; the message names the line and the fix."""


def parse(text: str) -> dict[str, str]:
    settings = {}
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, equals, value = (part.strip() for part in line.partition("="))
        if not (name and equals):
            raise ReviewModelError(
                f"Review: line {number} of {PATH} on the base branch is {line!r}. Write each "
                "setting as name=value, or start the line with # to make it a comment."
            )
        if name not in KEYS:
            raise ReviewModelError(
                f"Review: {PATH} on the base branch has an unknown key, {name}, on line "
                f"{number}. Its keys are {' and '.join(KEYS)}."
            )
        settings[name] = value
    return settings


def resolve(inputs: dict[str, str], text: str | None) -> dict[str, str]:
    """`inputs` with each empty model input taken from the file `text`, if there is one."""
    chosen = parse(text) if text is not None else {}
    return {**inputs, **{key: inputs.get(key) or chosen.get(key, "") for key in KEYS}}


def main(argv: list[str], stdin: TextIO = sys.stdin) -> int:
    parser = argparse.ArgumentParser(prog="devtool review-models", description=__doc__)
    parser.add_argument("--base", required=True, help="the PR's base ref, e.g. origin/main")
    parser.add_argument("--model", default="", help="the workflow's model input")
    parser.add_argument("--fallback-model", default="", help="the workflow's fallback input")
    args = parser.parse_args(argv)

    given = {"model": args.model, "fallback-model": args.fallback_model}
    try:
        chosen = resolve(given, from_base(args.base, PATH))
    except ReviewModelError as error:
        print(error, file=sys.stderr)
        return 1
    for key in KEYS:
        print(f"{key}={chosen[key]}")
    return 0
