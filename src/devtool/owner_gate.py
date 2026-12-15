"""Which owned files an assessor may pass without their owner, and the assessor itself."""

import json
import re
import subprocess
from collections.abc import Callable, Iterable
from importlib.resources import files

from devtool.gates import codeowners_matcher
from devtool.review_prompt import includes

PATH = ".github/owner-gate"
# The files that set the gates: a PR changing one always needs its owner.
GATES = (
    PATH,
    ".github/required-checks",
    ".github/CODEOWNERS",
    "CODEOWNERS",
    "docs/CODEOWNERS",
    ".github/review-model",
    "REVIEW.md",
)
GATE_WORKFLOW = re.compile(
    r"uses:\s*\S*\.github/workflows/(?:pr-policy|pr-approval|claude-review|review-threads|owner-gate)\.yml\b"
)
TIMEOUT = 600
VERDICTS = ("low-risk", "needs-owner")
SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "reason": {"type": "string"},
    },
    "required": ["verdict", "reason"],
}

Run = Callable[[list[str], str, int], subprocess.CompletedProcess]


def patterns(text: str) -> list[str]:
    """The tier file's assessable patterns, one a line."""
    lines = (line.split("#", 1)[0].strip() for line in text.splitlines())
    return [line for line in lines if line]


def gate_files(review: str | None, workflows: Iterable[tuple[str, str]]) -> set[str]:
    """The gate files: the fixed ones, the files `REVIEW.md` includes, and each workflow that
    calls a policy or review workflow."""
    found = set(GATES) | set(includes(review or ""))
    return found | {path for path, text in workflows if GATE_WORKFLOW.search(text)}


def owner_only(path: str, assessable: list[str], gates: set[str]) -> bool:
    return path in gates or not any(codeowners_matcher(p).fullmatch(path) for p in assessable)


def command(model: str | None) -> list[str]:
    return [
        "claude",
        "-p",
        "--tools",
        "",
        "--setting-sources",
        "local",
        "--strict-mcp-config",
        "--no-session-persistence",
        *(["--model", model] if model else []),
        "--json-schema",
        json.dumps(SCHEMA),
        "--output-format",
        "json",
    ]


def verdict(stdout: str) -> tuple[str, str] | None:
    try:
        result = json.loads(stdout)
    except ValueError:
        return None
    found = result.get("structured_output") if isinstance(result, dict) else None
    if not isinstance(found, dict):
        return None
    if found.get("verdict") in VERDICTS and isinstance(found.get("reason"), str):
        return found["verdict"], found["reason"]
    return None


def assess(diff: str, run: Run, model: str | None, fallback: str | None) -> tuple[str, str]:
    """The assessor's verdict on the diff. It can only refuse: anything but a clear `low-risk`
    answer is `needs-owner`."""
    prompt = files("devtool").joinpath("owner_gate_prompt.md").read_text() + "\n" + diff
    why = ""
    for chosen in dict.fromkeys(m for m in (model, fallback) if m) or [None]:
        try:
            done = run(command(chosen), prompt, TIMEOUT)
        except subprocess.TimeoutExpired:
            why = f"The assessor gave no answer within {TIMEOUT} seconds."
            continue
        except OSError as error:
            why = f"The assessor couldn't start: {error}"
            continue
        if done.returncode != 0:
            why = f"The assessor failed: {done.stderr.strip() or '(no error text)'}"
            continue
        if (found := verdict(done.stdout)) is not None:
            return found
        why = "The assessor's answer had no verdict."
    return "needs-owner", why
