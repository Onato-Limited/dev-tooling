"""Run a PR's Claude review with the local `claude -p`, isolated from this machine's setup."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from devtool import review_comment, review_prompt, review_verdict
from devtool.local_ci import app_slug
from devtool.merge_when_green import GitHubError


class OffTheDiff(GitHubError):
    """GitHub can't place a comment on that line of the PR's diff."""


# Not offered locally: the review returns its inline comments in `inline` instead.
INLINE_TOOL = "mcp__github_inline_comment__create_inline_comment"
ALLOWED = "Read,Glob,Grep,Bash(gh pr view:*),Bash(gh pr diff:*),Bash(gh issue view:*)"
SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": list(review_verdict.VERDICTS)},
        "summary": {"type": "string"},
        "comment": {"type": "string", "minLength": 1},
        "inline": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line": {"type": "integer"},
                    "body": {"type": "string"},
                },
                "required": ["path", "line", "body"],
            },
        },
    },
    "required": ["verdict", "summary", "comment"],
}


def command(claude: str, tree: Path, model: str, effort: str) -> list[str]:
    return [
        claude,
        "-p",
        "--add-dir",
        str(tree),
        "--tools",
        "Read,Glob,Grep,Bash",
        "--allowedTools",
        ALLOWED,
        "--disallowedTools",
        "Read(~/**)",
        "--setting-sources",
        "local",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--permission-mode",
        "default",
        *(["--model", model] if model else []),
        "--effort",
        effort,
        "--json-schema",
        json.dumps(SCHEMA),
        "--output-format",
        "stream-json",
        "--verbose",
    ]


def messages(stdout: str) -> list:
    found = []
    for line in stdout.splitlines():
        with contextlib.suppress(ValueError):
            found.append(json.loads(line))
    return found


def without_inline_denials(run: list) -> list:
    """The run, with the inline-comment tool's denials dropped: it isn't offered locally, so a
    call to it is a finding the review should have returned in `inline`, not a refused read."""
    for message in run:
        if message.get("type") == "result":
            denials = message.get("permission_denials") or []
            kept = [denial for denial in denials if denial.get("tool_name") != INLINE_TOOL]
            message["permission_denials"] = kept
            count = message.get("permission_denials_count") or 0
            message["permission_denials_count"] = max(0, count - (len(denials) - len(kept)))
    return run


def failure(stderr: str, result: dict) -> str:
    """What a failed run says went wrong: an error result without text has a subtype and errors."""
    errors = "; ".join(str(error) for error in result.get("errors") or [])
    detail = ": ".join(part for part in (result.get("subtype"), errors) if part)
    text = str(result.get("result") or "").strip()
    return stderr.strip() or text or detail or "(no error text)"


FIELDS = {"path", "line", "body"}


AGAIN = "run local-ci again"
LOCAL = review_verdict.Next(
    AGAIN,
    AGAIN,
    "the model or effort the caller's review job gives, or your `claude` sign-in",
    "local-ci's allowed tools (`ALLOWED` in local_ci_review.py)",
)
UNREADABLE = "  The review returned an `inline` local-ci can't read; run local-ci again."


def post_inline(ctx, findings: object) -> int:
    """Posts each finding at its line, or on its file when GitHub can't place it there."""
    # The JSON schema should rule these out; a review that slips past it fails rather than crashes.
    if not isinstance(findings, list):
        print("Review: the review's `inline` isn't a list of comments.")
        print(UNREADABLE)
        return 1
    unreadable = refused = False
    for number, found in enumerate(findings, 1):
        # `line` goes to `gh api -F`, which reads a value starting with `@` as a file to send.
        if not (isinstance(found, dict) and found.keys() >= FIELDS and type(found["line"]) is int):
            print(
                f"Review: can't post inline comment {number}: it needs a path, a whole-number line "
                "and a body."
            )
            unreadable = True
            continue
        path, line, body = found["path"], found["line"], found["body"]
        try:
            try:
                ctx.forge.inline_comment(ctx.pr.repo, ctx.pr.number, ctx.pr.head, path, line, body)
            except OffTheDiff:
                text = f"Line {line}: {body}"
                ctx.forge.file_comment(ctx.pr.repo, ctx.pr.number, ctx.pr.head, path, text)
        except GitHubError as error:
            print(
                f"Review: can't post the comment on {path}:{line} to PR #{ctx.pr.number}: {error}"
            )
            refused = True
    if refused:
        print(
            "  Give the app read and write access to pull requests, or fix what GitHub names, then "
            "run local-ci again. Comments already posted are posted again."
        )
    if unreadable:
        print(UNREADABLE)
    return int(unreadable or refused)


def run_review(ctx, step) -> int:
    claude = shutil.which("claude")
    if claude is None:
        print(
            "No claude on your PATH. Install Claude Code (https://claude.com/claude-code) and "
            "sign in, then run local-ci again."
        )
        return 1
    argv = [
        "--base",
        ctx.base,
        "--head",
        ctx.pr.head,
        "--repo",
        ctx.pr.repo,
        "--pr",
        str(ctx.pr.number),
    ]
    argv += ["--standards", step.inputs["standards"], "--spec", step.inputs["spec"]]
    # Earlier findings came from CI's reviewer, or from local runs posted as the Ralph app.
    for reviewer in (review_prompt.REVIEWER, app_slug(ctx.base)):
        argv += ["--reviewer", reviewer] if reviewer else []
    tree = ctx.tree.resolve()  # one path in the prompt and --add-dir alike
    work = Path(tempfile.mkdtemp(dir=ctx.scratch))  # a run can hold more than one review
    empty = work / "cwd"  # where the session starts: nothing of this machine's in it
    empty.mkdir()
    effort = step.inputs["effort"]
    # The rules are the review's alone: the checks after it share the tree, and CI's don't see them.
    try:
        prompt = io.StringIO()
        with contextlib.redirect_stdout(prompt):
            code = review_prompt.main([*argv, "--local", str(tree)], query=ctx.forge.query)
        if code:
            return code

        def review_on(model: str) -> tuple[subprocess.CompletedProcess, list[dict], dict]:
            done = subprocess.run(
                command(claude, tree, model, effort),
                input=prompt.getvalue(),
                cwd=empty,
                env={**os.environ, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "GH_REPO": ctx.pr.repo},
                capture_output=True,
                text=True,
            )
            run = without_inline_denials(messages(done.stdout))
            return done, run, next((m for m in reversed(run) if m.get("type") == "result"), {})

        model, fallback = step.inputs["model"], step.inputs.get("fallback-model", "")
        done, run, result = review_on(model)
        # As claude-review.yml: a verdict from `model`, REQUEST_CHANGES included, stands.
        if fallback and not result.get("structured_output"):
            why, by = failure(done.stderr, result), model or "the default model"
            print(f"Review: no verdict from {by} ({why}), so it runs on {fallback}.")
            done, run, result = review_on(fallback)
    finally:
        shutil.rmtree(tree / review_prompt.RULES_DIR, ignore_errors=True)
    if done.returncode:
        print(f"Review: claude -p failed (exit {done.returncode}): {failure(done.stderr, result)}")
        print(
            "  Sign in with `claude` if it says you aren't, or fix what it names, then run "
            "local-ci again."
        )
        return 1
    # Under the logs folder, so the files a failure's messages name outlive the scratch folder.
    (ctx.logs / str(ctx.pr.number)).mkdir(parents=True, exist_ok=True)
    kept = Path(tempfile.mkdtemp(dir=ctx.logs / str(ctx.pr.number), prefix="review-"))
    execution, output = kept / "execution.json", kept / "output.json"
    execution.write_text(json.dumps(run))
    output.write_text(json.dumps(result.get("structured_output")))
    files = ["--output", str(output), "--execution", str(execution)]
    comment = io.StringIO()
    said = io.StringIO()  # after the path to the run's messages, so the log ends with what to do
    with contextlib.redirect_stdout(comment), contextlib.redirect_stderr(said):
        commented = review_comment.main([*files, "--effort", effort], again=AGAIN)
    found = result.get("structured_output")
    with contextlib.redirect_stdout(said):
        if commented == 0:
            try:
                ctx.forge.comment(ctx.pr.repo, ctx.pr.number, comment.getvalue())
            except GitHubError as error:
                print(f"Review: can't post the review comment to PR #{ctx.pr.number}: {error}")
                print(
                    "  Give the app read and write access to pull requests, or fix what GitHub "
                    "names, then run local-ci again."
                )
                commented = 1
        inline = (found.get("inline") if isinstance(found, dict) else None) or []
        failed = post_inline(ctx, inline)
        failed = review_verdict.main(files, then=LOCAL) or commented or failed
    if failed:
        print(f"Review: failed. The run's messages are in {execution}.")
    else:
        shutil.rmtree(kept)
        with contextlib.suppress(OSError):  # left when another check kept its log there
            kept.parent.rmdir()
            kept.parent.parent.rmdir()
    print(said.getvalue(), end="")
    return failed
