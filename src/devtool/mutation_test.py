"""Mutation-test the functions changed since --base with mutmut, or every function without it.
Fails when a mutant survives, after showing each survivor's change."""

import argparse
import ast
import fnmatch
import re
import subprocess
import sys
from pathlib import Path
from typing import TextIO

SOURCE = Path("src")
HUNK = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
RESULT = re.compile(r"^\s*(\S+): (.+)$", re.MULTILINE)
FAILED = {"survived", "no tests"}
# Module constants, which mutmut leaves alone: a case-insensitive disk finds "GIT" and "head" too.
GIT = ["git"]
HEAD = "HEAD"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def changed_lines(base: str, cwd: Path) -> dict[Path, set[int]]:
    """Each source file's lines changed since the branch left `base`, committed or not."""
    fork = git(cwd, "merge-base", base, HEAD).strip()
    lines: dict[Path, set[int]] = {}
    diff = git(cwd, "diff", "--unified=0", "--no-renames", fork, str(SOURCE))
    for chunk in re.split(r"^diff --git ", diff, flags=re.MULTILINE)[1:]:
        target = re.search(r"^\+\+\+ b/(.+)$", chunk, re.MULTILINE)
        if target is None:  # a deleted file
            continue
        changed = lines.setdefault(Path(target[1]), set())
        for start, count in HUNK.findall(chunk):
            start, count = int(start), int(count or 1)
            # A deletion's hunk starts at the line before it, in the function it left; one at
            # line 0 left no function. Line 0 stays the new file's "every line".
            changed.update(range(start, start + count) if count else {start} - {0})
    new = git(cwd, "ls-files", "--others", "--exclude-standard", str(SOURCE))
    for name in new.splitlines():
        lines[Path(name)] = {0}  # every line
    return lines


def mutmut_names(module: str, source: str, lines: set[int]) -> list[str]:
    """The mutmut name patterns of the functions holding `lines`. mutmut mutates module-level
    functions and the methods of module-level classes; a nested function is part of its outer."""
    tree = ast.parse(source)
    found = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            members = [(f"xǁ{node.name}ǁ", child) for child in node.body]
        else:
            members = [("x_", node)]
        for prefix, member in members:
            if not isinstance(member, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            held = range(member.lineno, member.end_lineno + 1)
            if 0 in lines or any(line in held for line in lines):
                found.append(f"{module}.{prefix}{member.name}__mutmut_*")
    return found


def scope(base: str, cwd: Path) -> list[str]:
    names = []
    for path, lines in sorted(changed_lines(base, cwd).items()):
        if path.suffix != ".py":
            continue
        module = ".".join(path.relative_to(SOURCE).with_suffix("").parts)
        names += mutmut_names(module, (cwd / path).read_text(), lines)
    return names


def main(
    argv: list[str], stdin: TextIO = sys.stdin, run=subprocess.run, cwd: Path = Path(".")
) -> int:
    parser = argparse.ArgumentParser(prog="devtool mutation-test", description=__doc__)
    parser.add_argument("--base", help="mutate only the functions changed since this ref")
    args = parser.parse_args(argv)

    names = ["*"]
    if args.base:
        try:
            names = scope(args.base, cwd)
        except subprocess.CalledProcessError:
            print(
                f"mutation-test: git found no fork point with {args.base}. Fetch it "
                "(git fetch origin) or pass a ref that exists."
            )
            return 2
        if not names:
            print(f"mutation-test: no function changed since {args.base}, so nothing to mutate.")
            return 0
    code = run(["mutmut", "run", *(names if args.base else [])], cwd=cwd).returncode
    results = run(
        ["mutmut", "results", "--all", "true"], cwd=cwd, capture_output=True, text=True
    ).stdout
    mutants = {
        name: status
        for name, status in RESULT.findall(results)
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in names)
    }
    if code:
        # mutmut refuses a run whose names match no mutant, after writing the project's other
        # mutants: the changed code has none. A crash before that leaves no results at all.
        if args.base and not mutants and RESULT.search(results):
            print(f"mutation-test: the functions changed since {args.base} have no mutants.")
            return 0
        print(
            f"mutation-test: mutmut run failed (exit {code}); its output is above. If it names a "
            "stale mutants/ directory, delete that and run again."
        )
        return code
    survivors = [name for name, status in mutants.items() if status in FAILED]
    for name in survivors:
        show = run(["mutmut", "show", name], cwd=cwd, capture_output=True, text=True)
        print(show.stdout)
    if survivors:
        print(
            f"mutation-test: {len(survivors)} of {len(mutants)} mutants survived (survived: a "
            "test could tell nothing; no tests: no test runs the code). Add a test that fails "
            "on each, or say in the PR why none can."
        )
        return 1
    print(f"mutation-test: {len(mutants)} killed, none survived.")
    return 0
