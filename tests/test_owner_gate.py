import json
import subprocess

from devtool.owner_gate import assess, gate_files, owner_only, patterns


def test_the_tier_file_gives_one_pattern_a_line_without_comments_or_blanks():
    text = "# workflows the assessor may judge\n.github/workflows/*.yml\n\n/scripts/  # helpers\n"

    assert patterns(text) == [".github/workflows/*.yml", "/scripts/"]


def test_an_owned_file_no_pattern_covers_is_owner_only():
    assert owner_only("db/m.sql", [".github/workflows/"], set())
    assert not owner_only(".github/workflows/ci.yml", [".github/workflows/"], set())


def test_a_gate_file_is_owner_only_even_when_a_pattern_lists_it():
    gates = gate_files(None, [])

    for path in (
        ".github/owner-gate",
        ".github/required-checks",
        ".github/CODEOWNERS",
        "CODEOWNERS",
        "docs/CODEOWNERS",
        ".github/review-model",
        "REVIEW.md",
    ):
        assert owner_only(path, ["*"], gates), path


def test_the_files_review_md_includes_are_gate_files():
    assert {"docs/rules.md", "STANDARDS.md"} <= gate_files(
        "@docs/rules.md\nprose\n@STANDARDS.md\n", []
    )


def test_a_workflow_that_calls_a_policy_or_review_workflow_is_a_gate_file():
    workflows = {
        ".github/workflows/pr.yml": (
            "jobs:\n  policy:\n    uses: someone/dev-tooling/.github/workflows/pr-policy.yml@v2\n"
        ),
        ".github/workflows/review.yml": "    uses: ./.github/workflows/claude-review.yml\n",
        ".github/workflows/approval.yml": "  uses: o/r/.github/workflows/pr-approval.yml@v2\n",
        ".github/workflows/threads.yml": "  uses: o/r/.github/workflows/review-threads.yml@main\n",
        ".github/workflows/ci.yml": "jobs:\n  test:\n    runs-on: ubuntu-latest\n",
    }

    gates = gate_files(None, workflows.items())

    assert {
        ".github/workflows/pr.yml",
        ".github/workflows/review.yml",
        ".github/workflows/approval.yml",
        ".github/workflows/threads.yml",
    } <= gates
    assert ".github/workflows/ci.yml" not in gates


def done(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def answer(verdict, reason):
    return done(
        json.dumps({"type": "result", "structured_output": {"verdict": verdict, "reason": reason}})
    )


class Claude:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, argv, prompt, timeout):
        self.calls.append((argv, prompt, timeout))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


DIFF = "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n+      - run: make lint\n"


def test_a_low_risk_answer_is_the_verdict_with_its_reason():
    claude = Claude(answer("low-risk", "It adds a lint step."))

    assert assess(DIFF, claude, model="m", fallback=None) == ("low-risk", "It adds a lint step.")


def test_a_needs_owner_answer_is_the_verdict_with_its_reason():
    claude = Claude(answer("needs-owner", "It adds continue-on-error to the test job."))

    assert assess(DIFF, claude, model="m", fallback=None) == (
        "needs-owner",
        "It adds continue-on-error to the test job.",
    )


def test_the_prompt_carries_the_diff_and_the_command_has_no_tools_and_the_model():
    claude = Claude(answer("low-risk", "fine"))

    assess(DIFF, claude, model="claude-opus-5-5", fallback=None)

    argv, prompt, timeout = claude.calls[0]
    assert DIFF in prompt
    assert "weaken" in prompt
    assert argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert {"--no-session-persistence", "--strict-mcp-config"} <= set(argv)
    assert argv[argv.index("--setting-sources") + 1] == "local"
    assert json.loads(argv[argv.index("--json-schema") + 1])["required"] == ["verdict", "reason"]
    assert timeout > 0


def test_without_an_answer_the_fallback_model_is_asked():
    claude = Claude(done("", returncode=1, stderr="overloaded"), answer("low-risk", "fine"))

    assert assess(DIFF, claude, model="big", fallback="small") == ("low-risk", "fine")
    assert claude.calls[1][0][claude.calls[1][0].index("--model") + 1] == "small"


def test_an_error_means_the_owner_is_needed_and_says_what_happened():
    claude = Claude(done("", returncode=1, stderr="not signed in"))

    assert assess(DIFF, claude, model="m", fallback=None) == (
        "needs-owner",
        "The assessor failed: not signed in",
    )


def test_a_timeout_means_the_owner_is_needed():
    claude = Claude(subprocess.TimeoutExpired(["claude"], 600))

    assert assess(DIFF, claude, model="m", fallback=None) == (
        "needs-owner",
        "The assessor gave no answer within 600 seconds.",
    )


def test_an_unreadable_answer_means_the_owner_is_needed():
    for stdout in (
        "not json",
        json.dumps({"type": "result"}),
        json.dumps({"type": "result", "structured_output": {"verdict": "fine", "reason": "x"}}),
        "[]",
        "null",
        json.dumps({"type": "result", "structured_output": ["low-risk"]}),
    ):
        assert assess(DIFF, Claude(done(stdout)), model="m", fallback=None) == (
            "needs-owner",
            "The assessor's answer had no verdict.",
        ), stdout


def test_a_claude_that_cant_start_means_the_owner_is_needed():
    claude = Claude(FileNotFoundError(2, "No such file or directory", "claude"))

    assert assess(DIFF, claude, model="m", fallback=None) == (
        "needs-owner",
        "The assessor couldn't start: [Errno 2] No such file or directory: 'claude'",
    )


def test_with_no_model_set_claude_runs_once_on_its_default():
    claude = Claude(answer("low-risk", "fine"))

    assert assess(DIFF, claude, model=None, fallback=None) == ("low-risk", "fine")
    assert len(claude.calls) == 1
    assert "--model" not in claude.calls[0][0]
