import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from devtool import review_local

WORKFLOW = (
    "on: [pull_request]\njobs:\n  policy:\n"
    "    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@v2\n"
    "  claude:\n"
    "    uses: Onato-Limited/dev-tooling/.github/workflows/claude-review.yml@v2\n"
    "    with:\n      model: claude-opus-5-5\n      effort: low\n"
)
APPROVED = {"verdict": "APPROVE", "summary": "s", "comment": "## Standards\nNo findings"}


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def branch(tmp_path, monkeypatch):
    """A checkout whose origin/main has the rules and the review job, on a branch one commit on."""
    origin, checkout = tmp_path / "origin", tmp_path / "checkout"
    git(tmp_path, "init", "-q", "-b", "main", str(origin))
    files = {
        "CODING_STANDARDS.md": "Rule 1.\n",
        ".github/workflows/claude.yml": WORKFLOW,
        "app.py": "x = 1\n",
    }
    for path, text in files.items():
        (origin / path).parent.mkdir(parents=True, exist_ok=True)
        (origin / path).write_text(text)
    git(origin, "add", "-A")
    git(origin, "commit", "-q", "-m", "start")
    git(tmp_path, "clone", "-q", str(origin), str(checkout))
    git(checkout, "switch", "-q", "-c", "work")
    (checkout / "app.py").write_text("x = 2\n")
    git(checkout, "commit", "-qam", "Change x")
    monkeypatch.chdir(checkout)
    return checkout


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A claude on the PATH that records how it was started and prints a run's messages."""
    bin_dir, seen = tmp_path / "claude-bin", tmp_path / "claude-seen"
    bin_dir.mkdir()
    seen.mkdir()

    def install(output=APPROVED, status=0):
        result = {"type": "result", "is_error": False, "structured_output": output}
        messages = [{"type": "system", "subtype": "init"}, result]
        (seen / "stdout").write_text("".join(f"{json.dumps(m)}\n" for m in messages))
        q = shlex.quote
        script = bin_dir / "claude"
        script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" > {q(str(seen / "args"))}\n'
            f"pwd > {q(str(seen / 'cwd'))}\n"
            f"ls -A > {q(str(seen / 'listing'))}\n"
            f'cp -R "$3" {q(str(seen / "tree"))}\n'
            'printf "%s\\n" "$CLAUDE_CODE_DISABLE_AUTO_MEMORY" "$GH_REPO"'
            f" > {q(str(seen / 'env'))}\n"
            f"cat > {q(str(seen / 'stdin'))}\n"
            f"cat {q(str(seen / 'stdout'))}\n"
            f"exit {status}\n"
        )
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        return seen

    return install


def gh(args, stdin):
    assert args == ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
    return "o/r\n"


def review(*argv, gh=gh):
    return review_local.main(["--local", *argv], gh=gh)


def test_the_review_runs_claude_isolated_from_an_empty_directory(branch, claude):
    seen = claude()

    assert review() == 0

    args = seen.joinpath("args").read_text().splitlines()
    for flag in ("--no-session-persistence", "--strict-mcp-config"):
        assert flag in args
    assert args[args.index("--setting-sources") + 1] == "local"
    assert args[args.index("--model") + 1] == "claude-opus-5-5"
    assert args[args.index("--effort") + 1] == "low"
    assert seen.joinpath("listing").read_text() == ""
    assert Path(seen.joinpath("cwd").read_text().strip()) != branch
    assert seen.joinpath("env").read_text() == "1\no/r\n"


def test_the_reviewed_tree_is_heads_commit_not_the_working_tree(branch, claude):
    seen = claude()
    (branch / "app.py").write_text("x = 3\n")
    (branch / "notes.txt").write_text("not committed\n")

    review()

    tree = seen / "tree"
    assert tree.joinpath("app.py").read_text() == "x = 2\n"
    assert not tree.joinpath("notes.txt").exists()
    assert Path(seen.joinpath("args").read_text().splitlines()[2]) != branch


def test_the_title_body_and_diff_reach_the_reviewer_as_files(branch, claude, tmp_path):
    seen = claude()
    body = tmp_path / "body.md"
    body.write_text("Closes #5\n")

    review("--title", "feat: x is 2", "--body-file", str(body))

    given = seen / "tree" / review_local.INPUT_DIR
    assert given.joinpath("title.txt").read_text() == "feat: x is 2\n"
    assert given.joinpath("body.md").read_text() == "Closes #5\n"
    assert "-x = 1\n+x = 2\n" in given.joinpath("diff.patch").read_text()


def test_the_prompt_is_the_pr_reviews_with_the_pr_read_from_the_files(branch, claude):
    seen = claude()

    review()

    given = seen / "tree" / review_local.INPUT_DIR
    assert given.joinpath("title.txt").read_text() == "Change x\n"  # the last commit's subject
    assert given.joinpath("body.md").read_text() == ""

    prompt = seen.joinpath("stdin").read_text()
    tree = seen.joinpath("args").read_text().splitlines()[2]
    template = (Path(review_local.__file__).parent / "review_prompt.md").read_text()
    passes = template[template.index("## Pass 1") : template.index("## Earlier findings")]
    assert passes in prompt
    assert f"- `{tree}/.review-rules/CODING_STANDARDS.md`" in prompt
    assert f"`{tree}/{review_local.INPUT_DIR}/diff.patch`" in prompt
    assert "1. There is no PR yet." in prompt
    assert "1. `gh pr view" not in prompt
    assert "No earlier review threads." in prompt
    assert f"The branch is checked out at `{tree}`." in prompt
    assert "This review runs on the author's machine before the PR is opened." in prompt


def test_hard_findings_print_first_and_fail_the_review(branch, claude, capsys):
    inline = [
        {"path": "app.py", "line": 1, "body": "[Spec] judgement: name it better"},
        {"path": "app.py", "line": 1, "body": "[Standards] hard: no test"},
    ]
    claude(
        {
            "verdict": "REQUEST_CHANGES",
            "summary": "No test.",
            "comment": "Overall: thin.",
            "inline": inline,
        }
    )

    assert review() == 1

    out = capsys.readouterr().out
    assert out.index("[Standards] hard: no test") < out.index("[Spec] judgement: name it better")
    assert "app.py:1" in out
    assert "No test." in out
    assert "Overall: thin." in out
    assert "run devtool review --local again" in out


def test_the_diff_rules_model_and_effort_come_from_the_base_not_the_branch(branch, claude):
    seen = claude()
    workflow = branch / ".github" / "workflows" / "claude.yml"
    for rules, model, effort, x in (("Rule 2.", "m2", "medium", 3), ("Anything.", "m3", "max", 4)):
        (branch / "CODING_STANDARDS.md").write_text(f"{rules}\n")
        workflow.write_text(
            WORKFLOW.replace("claude-opus-5-5", model).replace("effort: low", f"effort: {effort}")
        )
        (branch / "app.py").write_text(f"x = {x}\n")
        git(branch, "commit", "-qam", f"x = {x}")

    review("--base", "HEAD~1")

    assert seen.joinpath("tree/.review-rules/CODING_STANDARDS.md").read_text() == "Rule 2.\n"
    args = seen.joinpath("args").read_text().splitlines()
    assert args[args.index("--model") + 1] == "m2"
    assert args[args.index("--effort") + 1] == "medium"
    diff = seen.joinpath("tree", review_local.INPUT_DIR, "diff.patch").read_text()
    assert diff.startswith("diff --git a/.github") and "-x = 3\n+x = 4\n" in diff
    assert "x = 2" not in diff


def test_judgement_findings_alone_exit_zero(branch, claude, capsys):
    inline = [{"path": "app.py", "line": 1, "body": "[Spec] judgement: name it better"}]
    claude(APPROVED | {"inline": inline})

    assert review() == 0
    assert "[Spec] judgement: name it better" in capsys.readouterr().out


def test_its_worktree_and_temp_files_are_removed_afterwards(branch, claude, tmp_path, monkeypatch):
    claude({"verdict": "REQUEST_CHANGES", "summary": "s", "comment": "c"})
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(review_local.tempfile, "tempdir", str(temp))

    review()

    assert git(branch, "worktree", "list").count("\n") == 0
    assert list(temp.iterdir()) == []
