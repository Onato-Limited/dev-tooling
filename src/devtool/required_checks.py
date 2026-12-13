"""Fail when .github/required-checks names a check that no job produces on a PR."""

import argparse
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TextIO

import yaml

from devtool.gates import load_patterns

FIX = (
    "Every name in .github/required-checks must be a check a PR reports, or merges wait for it "
    "forever. Fix the name, or remove it."
)
UNREADABLE_FIX = (
    "Check the job's `uses:` path and ref. A workflow in a private repo needs a token that can "
    "read it."
)
MISSING = (
    "No .github/required-checks. Add one listing the checks a PR must pass, one per line, "
    "as they appear on the PR (a called workflow's jobs as `<caller job> / <called job>`)."
)


def parse_required(text: str) -> list[str]:
    return load_patterns(text)


PR_EVENTS = {"pull_request", "pull_request_target"}


def triggers(workflow: dict) -> object:
    # YAML 1.1 reads the bare key `on` as the boolean True.
    return workflow.get("on", workflow.get(True))


def runs_on_pull_requests(workflow: dict) -> bool:
    on = triggers(workflow)
    events = {on} if isinstance(on, str) else set(on or ())
    return bool(events & PR_EVENTS)


UNKNOWN = "…"
EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)  # a `|` block keeps its newlines


def job_label(job_id: str, job: dict) -> str:
    """The job's check name, with … for the parts only known when it runs."""
    # A matrix job's name gets its matrix values appended, unless the name already uses them.
    has_matrix = "matrix" in job.get("strategy", {})
    name = job.get("name", job_id)
    if EXPRESSION.search(name):
        return EXPRESSION.sub(UNKNOWN, name)
    return f"{name} ({UNKNOWN})" if has_matrix else name


def find(name: str, labels) -> str | None:
    for label in labels:
        parts = (re.escape(part) for part in label.split(UNKNOWN))
        if re.fullmatch(".+".join(parts), name):
            return label
    return None


Fetch = Callable[[str, str, str], str]


class FetchError(Exception):
    """A called workflow couldn't be read; the message is what `gh` said."""


class Unreadable(Exception):
    def __init__(self, target: str, reason: str):
        super().__init__(target, reason)
        self.target, self.reason, self.caller = target, reason, ""


def gh_fetch(repository: str, path: str, ref: str, run=subprocess.run) -> str:
    """A file from another repo at a ref, through `gh` and its GH_TOKEN."""
    result = run(
        [
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github.raw",
            f"repos/{repository}/contents/{path}?ref={ref}",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise FetchError(result.stderr.strip())
    return result.stdout


@dataclass(frozen=True)
class Source:
    """Where a workflow lives: the caller's checkout, or another repo at a ref."""

    root: Path
    fetch: Fetch
    repository: str | None = None
    ref: str | None = None

    def load(self, uses: str) -> tuple[dict, "Source"]:
        # A `./` path is in the same repo and commit as the workflow that names it.
        if uses.startswith("./"):
            if self.repository is None:
                return yaml.safe_load((self.root / uses).read_text()), self
            return self._fetch(self.repository, uses[2:], self.ref), self
        location, ref = uses.split("@", 1)
        owner, repo, path = location.split("/", 2)
        repository = f"{owner}/{repo}"
        return self._fetch(repository, path, ref), Source(self.root, self.fetch, repository, ref)

    def _fetch(self, repository: str, path: str, ref: str) -> dict:
        try:
            return yaml.safe_load(self.fetch(repository, path, ref))
        except FetchError as error:
            raise Unreadable(f"{repository}/{path}@{ref}", str(error)) from error


# A job whose `if:` is just one of its workflow's inputs: its caller can turn it off.
SWITCH = re.compile(r"^\s*(?:\$\{\{)?\s*inputs\.([\w-]+)\s*(?:\}\})?\s*$")


def switched_off(job: dict, defaults: dict, given: dict) -> tuple[str, str] | None:
    """The input that turns this job off, and what did: the caller, the input's default, or the
    input being undeclared, which leaves it always empty. A caller's expression may turn it off
    when the workflow runs. None when the job runs."""
    # str(): `if: false` reads as a boolean, and isn't a switch.
    match = SWITCH.match(str(job.get("if")))
    if not match:
        return None
    switch = match.group(1)
    if switch not in defaults:
        return switch, "undeclared"
    if switch in given:
        if isinstance(given[switch], str) and EXPRESSION.search(given[switch]):
            return switch, "expression"
        return (switch, "caller") if not given[switch] else None
    return (switch, "default") if not defaults[switch] else None


def input_defaults(workflow: dict) -> dict:
    on = triggers(workflow)
    declared = on.get("workflow_call") if isinstance(on, dict) else None
    return {k: v.get("default") for k, v in ((declared or {}).get("inputs") or {}).items()}


# A check its caller's inputs turn off: the input, what turned it off, the called workflow, and
# the workflow whose `with:` it is read from.
Off = tuple[str, str, str, str]


# A `with:` value that passes on one of its own workflow's inputs, as it is.
FORWARD = re.compile(r"^\s*\$\{\{\s*inputs\.([\w-]+)\s*\}\}\s*$")
# Where each forwarded value was written, as an `Off`: under what name and by which workflow,
# either `caller`, in its `with:` for `called`, or `default`, as `called`'s default that `caller`
# left alone.
Origins = dict[str, Off]


def forwarded(
    passing: dict, given: dict, defaults: dict, file: str, caller: str, origins: Origins
) -> tuple[dict, Origins]:
    """`passing`, a `with:` in `file`, with each input it forwards as it is read from `given`, or
    else from its default, and where each such value came from."""
    passed, came_from = dict(passing), {}
    for key, value in passing.items():
        if not (isinstance(value, str) and (found := FORWARD.match(value))):
            continue
        own = found.group(1)
        if own in given:
            passed[key], came_from[key] = (
                given[own],
                origins.get(own, (own, "caller", file, caller)),
            )
        elif own in defaults:
            passed[key], came_from[key] = defaults[own], (own, "default", file, caller)
    return passed, came_from


def traced(switch: tuple[str, str], file: str, caller: str, origins: Origins) -> Off:
    """Why a job is off, named where the value that turned it off was written."""
    name, by = switch
    if by == "undeclared" or name not in origins:
        return name, by, file, caller
    written_as, where, called, writer = origins[name]
    if by == "expression":
        return written_as, by, called, writer if where == "caller" else called
    return written_as, where, called, writer


def job_names(
    workflow: dict,
    source: Source,
    file: str,
    given: dict | None = None,
    caller: str = "",
    origins: Origins | None = None,
) -> tuple[list[str], dict[str, Off]]:
    """The checks a workflow's jobs report; a job calling a workflow reports one per called job.
    Also the checks of jobs their caller's inputs turn off. `file` is this workflow's file name,
    `caller` the one whose `with:` gave `given`, and `origins` where its forwarded values came
    from."""
    names, off, origins = [], {}, origins or {}
    defaults = input_defaults(workflow)
    for job_id, job in workflow.get("jobs", {}).items():
        name = job_label(job_id, job)
        # Only a called workflow's inputs come from its caller; read directly, its jobs are left
        # alone, as `inputs` is empty on a pull_request run whatever the default says.
        if given is not None and (switch := switched_off(job, defaults, given)):
            off[name] = traced(switch, file, caller, origins)
        elif "uses" in job:
            called, called_from = source.load(job["uses"])
            called_file = PurePosixPath(job["uses"].split("@", 1)[0]).name
            passing, came_from = job.get("with") or {}, {}
            if given is not None:  # only a called workflow has inputs to pass on
                passing, came_from = forwarded(passing, given, defaults, file, caller, origins)
            inner, inner_off = job_names(called, called_from, called_file, passing, file, came_from)
            names += [f"{name} / {called_name}" for called_name in inner]
            off |= {f"{name} / {called_name}": why for called_name, why in inner_off.items()}
        else:
            names.append(name)
    return names, off


def turned_off(name: str, off: Off, existing: set[str], required: list[str]) -> str:
    switch, by, called, caller = off
    if by == "undeclared":
        why = (
            f"{called}'s job reads `inputs.{switch}`, which {called} doesn't declare, so the job "
            "is always skipped"
        )
    elif by == "default":
        why = (
            f"{called}'s `{switch}` defaults to false and {caller} doesn't set it, so its job is "
            "skipped"
        )
    elif by == "expression":
        why = f"{caller} sets `{switch}` from an expression, so the job can be skipped"
    else:
        why = f"{caller} turns its job off with `{switch}: false`, so it's skipped"
    job = name.rsplit(" / ", 1)[-1]
    replacements = sorted(e for e in existing if e.rsplit(" / ", 1)[-1] == job)
    listed = [r for r in replacements if r in required]
    if listed:
        advice = f"Remove it from .github/required-checks, since `{listed[0]}` is listed already."
    elif replacements:
        names = " or ".join(f"`{r}`" for r in replacements)
        advice = f"In .github/required-checks, rename it to {names}."
    else:
        advice = "Remove the name from .github/required-checks, or list the check that replaces it."
    if by == "expression":
        advice += f" Or keep the job: set `{switch}` to a literal `true` in {caller}."
    return f"{name}: {why}, and a skipped check passes. {advice}"


def check_names(root: Path, fetch: Fetch) -> tuple[set[str], dict[str, str], dict[str, Off]]:
    """The checks jobs report on PRs, the jobs that never do with their workflow file, and the
    jobs their callers' inputs turn off."""
    on_prs, elsewhere, off = set(), {}, {}
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        workflow = yaml.safe_load(path.read_text())
        try:
            names, switched = job_names(workflow, Source(root, fetch), path.name)
        except Unreadable as error:
            error.caller = path.name
            raise
        for name in names:
            if runs_on_pull_requests(workflow):
                on_prs.add(name)
            else:
                elsewhere[name] = path.name
        # Off a PR, a turned-off job never reports anyway, which is the truer message.
        if runs_on_pull_requests(workflow):
            off |= switched
        else:
            elsewhere |= dict.fromkeys(switched, path.name)
    return on_prs, elsewhere, off


def main(argv: list[str], stdin: TextIO = sys.stdin, fetch: Fetch = gh_fetch) -> int:
    parser = argparse.ArgumentParser(prog="devtool required-checks", description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."), help="the caller's checkout")
    args = parser.parse_args(argv)

    required_file = args.root / ".github" / "required-checks"
    if not required_file.exists():
        print(MISSING)
        return 1
    required = parse_required(required_file.read_text())
    try:
        existing, elsewhere, off = check_names(args.root, fetch)
    except Unreadable as error:
        print(f"Can't read {error.target}, called by a job in {error.caller}: {error.reason}")
        print(UNREADABLE_FIX)
        return 1
    matches = {name: find(name, existing) for name in required}
    unmatched = [name for name, label in matches.items() if label is None]
    if not unmatched:
        print(f"All {len(required)} required checks match a job that runs on PRs.")
        loose = [(name, label) for name, label in matches.items() if label != name]
        if loose:
            print("Matched loosely, since these names are only known when the job runs:")
        for name, label in loose:
            print(f"  {name} ~ {label}")
        return 0
    for name in unmatched:
        label = find(name, elsewhere)
        if name in off:
            print(turned_off(name, off[name], existing, required))
        elif label is not None:
            print(
                f"{name}: a job in {elsewhere[label]}, which doesn't run on pull requests, "
                "so it never reports on a PR."
            )
        else:
            print(f"{name}: matches no job that runs on pull requests.")
    # A turned-off check never blocks, so the advice for a name that waits forever doesn't apply.
    if any(name not in off for name in unmatched):
        print(f"Checks that exist: {', '.join(sorted(existing))}")
        print(FIX)
    return 1
