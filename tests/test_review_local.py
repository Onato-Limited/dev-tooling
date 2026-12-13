import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from devtool import review_local
from devtool.cli import main as cli
from devtool.ralph import GitHubError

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
    shapes = (Path(review_local.__file__).parent / "test_shapes.md").read_text()
    assert passes.replace("$test_shapes", shapes) in prompt
    assert f"- `{tree}/.review-rules/CODING_STANDARDS.md`" in prompt
    assert f"`{tree}/{review_local.INPUT_DIR}/diff.patch`" in prompt
    assert "1. There is no PR yet." in prompt
    assert "1. `gh pr view" not in prompt
    assert "No earlier review threads." in prompt
    assert f"The branch is checked out at `{tree}`." in prompt
    assert "\n## Running locally\n\nThis review runs on the author's machine" in prompt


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


def based_on(checkout, removed):
    """A base one commit back that lacks `removed`, with the branch's change on top of it."""
    git(checkout, "rm", "-q", removed)
    git(checkout, "commit", "-q", "-m", "base")
    (checkout / "app.py").write_text("x = 3\n")
    git(checkout, "commit", "-qam", "Change x again")
    return "HEAD~1"


def stopped(capsys, seen, *argv, gh=gh):
    """What the review said when it stopped, after checking it exited 1 without running claude."""
    assert review(*argv, gh=gh) == 1
    assert not (seen / "args").exists()
    return capsys.readouterr().err


def test_outside_a_git_repository_it_says_where_to_run(tmp_path, claude, capsys, monkeypatch):
    seen = claude()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert stopped(capsys, seen) == (
        "Review: this isn't a git repository. Run devtool review --local from your checkout of "
        "the branch.\n"
    )


def test_a_base_that_is_not_there_says_to_fetch_it(branch, claude, capsys):
    seen = claude()

    err = stopped(capsys, seen, "--base", "origin/nowhere")

    assert err == (
        "Review: there is no origin/nowhere. Fetch it with `git fetch origin`, or name the base "
        "with --base.\n"
    )


def test_a_branch_with_no_commits_of_its_own_says_to_commit(branch, claude, capsys):
    seen = claude()

    err = stopped(capsys, seen, "--base", "HEAD")

    assert "Review: HEAD has no commits that HEAD lacks. Commit the change first." in err


def test_a_base_with_no_review_job_says_so(branch, claude, capsys):
    seen = claude()
    base = based_on(branch, ".github/workflows/claude.yml")

    err = stopped(capsys, seen, "--base", base)

    assert err == (
        f"Review: no workflow on {base} calls claude-review.yml, so there is no review to run "
        "here.\n"
    )


def test_a_base_with_no_standards_says_what_the_pr_review_says(branch, claude, capsys):
    seen = claude()
    base = based_on(branch, "CODING_STANDARDS.md")

    err = stopped(capsys, seen, "--base", base)

    assert f"Review: no CODING_STANDARDS.md on {base}." in err


def test_no_claude_on_the_path_says_to_install_it(branch, claude, capsys, monkeypatch, tmp_path):
    seen = claude()
    only_git = tmp_path / "only-git"
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(only_git))

    assert stopped(capsys, seen) == (
        "Review: no `claude` on the PATH. Install Claude Code, or put it on the PATH.\n"
    )


def test_gh_that_cannot_name_the_repository_says_why(branch, claude, capsys):
    seen = claude()

    def failing(args, stdin):
        raise GitHubError("gh repo view: no git remotes found")

    err = stopped(capsys, seen, gh=failing)

    assert err == (
        "Review: gh can't name this repository: gh repo view: no git remotes found. Check "
        "`gh auth status`, and that the checkout has a GitHub remote.\n"
    )


def test_no_gh_on_the_path_says_to_install_it(branch, claude, capsys, monkeypatch, tmp_path):
    seen = claude()
    only_git = tmp_path / "only-git"
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", f"{only_git}{os.pathsep}{seen.parent / 'claude-bin'}")

    assert review_local.main(["--local"]) == 1
    assert not (seen / "args").exists()
    assert capsys.readouterr().err == (
        "Review: no `gh` on the PATH. Install the GitHub CLI, and sign in with `gh auth login`.\n"
    )


def test_a_failed_claude_run_says_so_and_what_to_try(branch, claude, capsys):
    claude(status=3)

    assert review() == 1
    err = capsys.readouterr().err
    assert "Review: claude exited 3." in err
    assert "Check that `claude` is signed in (`claude -p hi`)" in err


def test_a_run_with_no_review_in_it_says_so_and_fails(branch, claude, capsys):
    claude(output=None)

    assert review() == 1
    assert "Review: the run ended without a review." in capsys.readouterr().err


def test_devtool_review_local_runs_from_the_cli(branch, claude, monkeypatch):
    seen = claude()
    given = []
    monkeypatch.setattr(review_local, "runner", lambda run: given.append(run) or gh)

    assert cli(["review", "--local"]) == 0
    assert (seen / "args").exists()
    assert given == [subprocess.run]


def test_the_prompt_lists_the_skills_on_the_base(branch, claude):
    seen = claude()
    skill = branch / ".claude/skills/rust/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: rust\ndescription: Idiomatic Rust.\n---\n")
    git(branch, "add", "-A")
    git(branch, "commit", "-qm", "Add the Rust skill")
    (branch / "app.py").write_text("x = 3\n")
    git(branch, "commit", "-qam", "x = 3")

    review("--base", "HEAD~1")

    prompt = seen.joinpath("stdin").read_text()
    tree = seen.joinpath("args").read_text().splitlines()[2]
    assert f"- `{tree}/.review-rules/.claude/skills/rust/SKILL.md`: Idiomatic Rust.\n" in prompt
    copied = seen / "tree/.review-rules/.claude/skills/rust/SKILL.md"
    assert copied.read_text() == skill.read_text()


def with_review_model(checkout, text):
    """A base one commit back with `text` as its `.github/review-model`, and a change on top."""
    (checkout / ".github" / "review-model").write_text(text)
    git(checkout, "add", "-A")
    git(checkout, "commit", "-q", "-m", "base")
    (checkout / "app.py").write_text("x = 3\n")
    git(checkout, "commit", "-qam", "Change x again")
    return "HEAD~1"


def test_a_base_with_an_unreadable_review_model_file_says_what_is_wrong(branch, claude, capsys):
    seen = claude()
    base = with_review_model(branch, "modle=big\n")

    assert stopped(capsys, seen, "--base", base) == (
        "Review: .github/review-model on the base branch has an unknown key, modle, on line 1. "
        "Its keys are model and fallback-model.\n"
    )
