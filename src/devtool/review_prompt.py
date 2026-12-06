"""Copy a review's rule files from the base branch and print the Claude review prompt."""

import argparse
import os
import shutil
import subprocess
import sys
from importlib.resources import files
from pathlib import Path, PurePosixPath
from string import Template
from typing import TextIO

import yaml

from devtool.gates import load_patterns, matches_any, paths
from devtool.review_threads import (
    REVIEWER,
    Query,
    QueryError,
    by_reviewer,
    gh_graphql,
    login,
    threads,
)

RULES_DIR = Path(".review-rules")
SKILLS = ".claude/skills"
SKILLS_INTRO = (
    "\n\n## Skills\n\n"
    "Experts' guides to the languages and frameworks here, copied from the base branch:\n\n"
)
SKILLS_USE = (
    "\n\nRead the `SKILL.md` of each skill that matches the PR's files, and the references it "
    "points to beside it. Code that goes against a skill's guidance is a `[Standards]` judgement "
    "finding, unless it is also wrong as Pass 1 defines hard: name the skill and quote its "
    "guidance. Use only these copies, never the skills under `.claude/skills/` in the PR's "
    "checkout."
)
CI_WHERE = "The PR branch is checked out in the working\ndirectory."
CI_INLINE = (
    "Post each finding that concerns specific lines as an inline comment with\n"
    "  `mcp__github_inline_comment__create_inline_comment` (`confirmed: true`)."
)
LOCAL_INLINE = (
    "Return each finding that concerns specific lines in the structured output's `inline`\n  list."
)
CI_GATHER = (
    "`gh pr view {pr} --json title,body`, and the PR's diff at `{diff}`: "
    "`git diff {base}...{head}`, made before the review, since GitHub serves no diff of more "
    "than 300 files."
)
LEFT_OUT = (
    "\n   The diff leaves out {n} {files} that the base branch's `.github/pr-size-exclude` marks "
    "as vendored or generated, listed in `{listed}`. Don't review their contents; raise a "
    "`[Standards]` finding only for one that plainly isn't vendored or generated."
)
DIFF, EXCLUDED = "pr.diff", "excluded.txt"
LOCAL = """
## Running locally

This review runs on the owner's machine, not in CI. The PR branch is checked out at `{tree}`,
not in the working directory: read the PR's files there. The rules are under `{rules}/`.

There is no tool for inline comments. Return each in the structured output's `inline` list as
`{{path, line, body}}`: `path` from the repository's root, and `line` an added or context line of
the diff, on the new side. local-ci posts them.
"""


def from_base(base: str, path: str) -> str | None:
    # cat-file blob, not show: `git show base:docs` prints a directory listing and succeeds.
    shown = subprocess.run(
        ["git", "cat-file", "blob", f"{base}:{path}"], capture_output=True, text=True
    )
    return shown.stdout if shown.returncode == 0 else None


def missing_standards(base: str, standards: str) -> str | None:
    """Why the review can't run, if `base` has no `standards` file to judge a PR against."""
    if from_base(base, standards) is not None:
        return None
    return (
        f"Review: no {standards} on {base}. The review judges a PR against the "
        f"repository's coding standards; add {standards} to the base branch, or set "
        "the workflow's `standards` input to the file that holds them."
    )


def includes(review: str) -> list[str]:
    """The paths of `REVIEW.md` lines that are only `@<path>`, if they stay inside the repo."""
    paths = [line.strip()[1:] for line in review.splitlines() if line.strip().startswith("@")]
    return [p for p in paths if ".." not in PurePosixPath(p).parts]


def copy_rules(base: str, paths: list[str], rules_dir: Path) -> list[str]:
    """Copies each rules file `base` has into `rules_dir`, with the files `REVIEW.md` includes."""
    shutil.rmtree(rules_dir, ignore_errors=True)
    copied: list[str] = []
    pending = list(paths)
    while pending:
        path = pending.pop(0)
        text = None if path in copied else from_base(base, path)
        if text is None:
            continue
        (rules_dir / path).parent.mkdir(parents=True, exist_ok=True)
        (rules_dir / path).write_text(text)
        copied.append(path)
        if path == "REVIEW.md":
            pending += includes(text)
    return copied


def write_diff(base: str, head: str, rules_dir: Path) -> list[str]:
    """Writes the PR's diff into `rules_dir`, leaving out what the base branch's size exclusions
    match: those are vendored or generated, and a PR can't hide its own code by adding one.
    Gives the files left out."""

    def diff(*args: str) -> bytes:
        return subprocess.run(
            # The same patch on any machine, whatever the owner's diff, color and prefix config.
            [
                "git",
                # The base's .gitattributes: the PR's could mark its own code `-diff`.
                f"--attr-source={base}",
                "-c",
                "core.quotePath=false",
                "diff",
                "--no-ext-diff",
                "--no-color",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                *args,
            ],
            capture_output=True,
            check=True,
        ).stdout

    rules = from_base(base, ".github/pr-size-exclude")
    excludes = load_patterns(rules) if rules else []
    # Names keep their bytes, so a pathspec still matches; `top`: names are from the repo's root,
    # and a pathspec would otherwise be read from the current directory.
    # --no-renames for the names alone: both sides of a move are checked and passed. With both
    # in the pathspec, the diff itself still shows the move as a rename.
    changed = paths(os.fsdecode(diff("--no-renames", "-z", "--name-only", f"{base}...{head}")))
    left_out = [path for path in changed if matches_any(path, excludes)]
    kept = [path for path in changed if path not in left_out]
    spec = [f":(top,literal){path}" for path in kept]
    text = diff(f"{base}...{head}", "--", *spec) if kept else b""
    rules_dir.mkdir(parents=True, exist_ok=True)
    # Valid UTF-8, with each line's ending as it is, for the review to read. A file in another
    # encoding shows its odd bytes as U+FFFD.
    (rules_dir / DIFF).write_text(text.decode(errors="replace"), newline="")
    if left_out:
        listed = b"".join(os.fsencode(path) + b"\n" for path in left_out)
        (rules_dir / EXCLUDED).write_text(listed.decode(errors="replace"))
    return left_out


def gather(pr: int, base: str, head: str, rules_dir: Path, left_out: list[str]) -> str:
    said = CI_GATHER.format(pr=pr, diff=rules_dir / DIFF, base=base, head=head)
    if left_out:
        files = "file" if len(left_out) == 1 else "files"
        said += LEFT_OUT.format(n=len(left_out), files=files, listed=rules_dir / EXCLUDED)
    return said


def copy_skills(base: str, rules_dir: Path) -> list[tuple[str, str | None]]:
    """Copies every file under `base`'s skills folder into `rules_dir`, so a PR can't change
    its own reviewer's guidance; gives each skill's `SKILL.md` and its description. Only regular
    files: a submodule has no content here, and a symlink's would be its target's path. A name
    that isn't UTF-8 is skipped too, since some filesystems can't hold it."""
    # --full-tree: from a subdirectory, ls-tree would list only that part of the tree.
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "-z", "--full-tree", f"{base}:{SKILLS}"], capture_output=True
    ).stdout
    found = []
    for raw in filter(None, listed.split(b"\0")):
        try:
            entry = raw.decode()
        except UnicodeDecodeError:
            continue
        meta, name = entry.split("\t", 1)
        if meta.split()[0] not in ("100644", "100755"):
            continue
        path = f"{SKILLS}/{name}"
        blob = subprocess.run(
            ["git", "cat-file", "blob", f"{base}:{path}"], capture_output=True, check=True
        ).stdout
        (rules_dir / path).parent.mkdir(parents=True, exist_ok=True)
        (rules_dir / path).write_bytes(blob)
        if PurePosixPath(path).name == "SKILL.md":
            found.append((path, description(blob.decode(errors="replace"))))
    return found


def description(skill: str) -> str | None:
    """The `description` in a `SKILL.md`'s frontmatter, on one line, if it has one."""
    head, sep, rest = skill.partition("---\n")
    if head or not sep:
        return None
    try:
        front = yaml.safe_load(rest.partition("\n---")[0])
    except (yaml.YAMLError, ValueError):  # a date like 2025-02-30 fails as a ValueError
        return None
    text = front.get("description") if isinstance(front, dict) else None
    return " ".join(text.split()) if isinstance(text, str) else None


def render(
    rules_dir: Path,
    copied: list[str],
    skills: list[tuple[str, str | None]],
    **fields: object,
) -> str:
    rules = "\n".join(f"- `{rules_dir / path}`" for path in copied)
    listed = "\n".join(
        f"- `{rules_dir / path}`" + (f": {said}" if said else "") for path, said in skills
    )
    section = SKILLS_INTRO + listed + SKILLS_USE if skills else ""
    template = Template(files("devtool").joinpath("review_prompt.md").read_text())
    return template.substitute(rules=rules, skills=section, test_shapes=TEST_SHAPES, **fields)


TEST_SHAPES = files("devtool").joinpath("test_shapes.md").read_text()


def earlier_threads(repo: str, pr: int, query: Query, reviewers: tuple[str, ...]) -> str:
    """The reviewer's earlier threads on the PR, each with its replies, as a Markdown list."""
    found = [
        t for t in threads(repo, pr, query) if by_reviewer(t["comments"]["nodes"][0], reviewers)
    ]
    if not found:
        return "No earlier review threads."
    lines = []
    for thread in found:
        where = f"{thread['path']}:{thread['line']}" if thread["line"] else thread["path"]
        state = "resolved" if thread["isResolved"] else "open"
        lines.append(f"- `{where}`, {state}")
        for comment in thread["comments"]["nodes"]:
            first, *rest = comment["body"].splitlines() or [""]
            lines.append(f"  - {login(comment)}: {first}")
            lines += [f"    {line}" for line in rest]
    return "\n".join(lines)


def main(argv: list[str], stdin: TextIO = sys.stdin, query: Query = gh_graphql) -> int:
    parser = argparse.ArgumentParser(prog="devtool review-prompt", description=__doc__)
    parser.add_argument("--base", required=True, help="the PR's base ref, e.g. origin/main")
    parser.add_argument("--repo", required=True, help="owner/name of the PR's repository")
    parser.add_argument("--pr", type=int, required=True, help="the PR number")
    parser.add_argument("--standards", default="CODING_STANDARDS.md", help="required")
    parser.add_argument("--spec", default="SPEC.md", help="used if the base branch has it")
    parser.add_argument(
        "--reviewer",
        action="append",
        help="the app login (a Bot) whose threads are the review's; repeatable, `claude` if none",
    )
    parser.add_argument(
        "--head", default="HEAD", help="the PR's head, whose diff from --base is reviewed"
    )
    parser.add_argument(
        "--local",
        type=lambda tree: Path(tree).resolve(),
        help="the PR's tree, for a review local-ci runs",
    )
    args = parser.parse_args(argv)

    missing = missing_standards(args.base, args.standards)
    if missing:
        print(missing, file=sys.stderr)
        return 1
    rules_dir = args.local / RULES_DIR if args.local else RULES_DIR
    copied = copy_rules(args.base, [args.standards, "CLAUDE.md", args.spec, "REVIEW.md"], rules_dir)
    skills = copy_skills(args.base, rules_dir)
    left_out = write_diff(args.base, args.head, rules_dir)
    try:
        earlier = earlier_threads(args.repo, args.pr, query, tuple(args.reviewer or [REVIEWER]))
    except QueryError as error:
        print(f"Review: can't read PR #{args.pr}'s review threads: {error}", file=sys.stderr)
        print(
            "  The job needs `pull-requests: read` and GH_TOKEN set. Grant it in the calling "
            "workflow, then re-run this job.",
            file=sys.stderr,
        )
        return 1
    prompt = render(
        rules_dir,
        copied,
        skills,
        repo=args.repo,
        pr=args.pr,
        earlier=earlier,
        where=f"The PR branch is checked out at `{args.local}`." if args.local else CI_WHERE,
        inline=LOCAL_INLINE if args.local else CI_INLINE,
        local=LOCAL.format(tree=args.local, rules=rules_dir) if args.local else "",
        gather=gather(args.pr, args.base, args.head, rules_dir, left_out),
    )
    print(prompt, end="")
    return 0
