"""claude-review's fallback: a second model reviews when the first gives no verdict."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml
from github_expr import evaluate

WORKFLOW = Path(__file__).parent.parent / ".github/workflows/claude-review.yml"
VERDICT = '{"verdict":"APPROVE","summary":"s","comment":"c"}'


def workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def step(step_id):
    steps = workflow()["jobs"]["review"]["steps"]
    return next(s for s in steps if s.get("id") == step_id or s.get("name") == step_id)


def expr(value):
    """The expression inside one `${{ }}`, as a step's `if:` or an env value holds it."""
    found = re.fullmatch(r"\$\{\{(.*)\}\}", str(value).strip(), re.S)
    return found[1] if found else str(value)


def context(fallback="", review=None, fallback_run=None, cancelled=False, prompt="success"):
    """`review` and `fallback_run` are each step's outputs; None means the step didn't run."""
    return {
        "inputs": {"fallback-model": fallback},
        "steps": {
            "prompt": {"outcome": prompt},
            "review": {"outputs": review or {}},
            "fallback": {"outputs": fallback_run or {}},
        },
        "cancelled": cancelled,
    }


def test_fallback_model_is_an_optional_string_input_empty_by_default():
    declared = workflow()[True]["workflow_call"]["inputs"]["fallback-model"]

    assert declared["type"] == "string"
    assert declared["default"] == ""


def test_the_first_review_may_always_fail_and_the_verdict_step_is_the_gate():
    # An expression here, on an input of the called workflow, didn't take on GitHub (#290).
    assert step("review")["continue-on-error"] is True
    verdict = expr(step("Fail unless the review approves")["if"])
    assert evaluate(verdict, context("", review={"execution_file": "/a"}))
    assert evaluate(verdict, context(""))
    assert not evaluate(verdict, context("", cancelled=True))


@pytest.mark.parametrize(
    ("fallback", "review", "cancelled", "runs"),
    [
        ("claude-opus-5-5", {"execution_file": "/x"}, False, True),  # ran, but no verdict
        ("claude-opus-5-5", None, False, True),  # failed before it ran
        ("claude-opus-5-5", {"structured_output": VERDICT}, False, False),
        ("", None, False, False),
        ("claude-opus-5-5", None, True, False),
    ],
)
def test_the_fallback_reviews_only_when_the_first_gave_no_verdict_and_one_is_set(
    fallback, review, cancelled, runs
):
    runs_now = evaluate(expr(step("fallback")["if"]), context(fallback, review, None, cancelled))

    assert bool(runs_now) is runs


def test_the_fallback_doesnt_review_without_a_prompt():
    given = context("claude-opus-5-5", prompt="failure")

    assert not evaluate(expr(step("fallback")["if"]), given)


def test_the_fallback_reviews_as_the_first_does_on_the_fallback_model():
    first, second = step("review"), step("fallback")
    model_line = "${{ inputs.model != '' && format('--model {0}', inputs.model) || '' }}"

    assert second["uses"] == first["uses"]
    assert model_line in first["with"]["claude_args"]
    assert second["with"] == {
        **first["with"],
        "claude_args": first["with"]["claude_args"].replace(
            model_line, "--model ${{ inputs.fallback-model }}"
        ),
    }


@pytest.mark.parametrize("name", ["Post the review comment", "Fail unless the review approves"])
@pytest.mark.parametrize(
    ("review", "fallback_run", "read"),
    [
        ({"structured_output": VERDICT, "execution_file": "/a"}, None, (VERDICT, "/a")),
        (
            {"execution_file": "/a"},
            {"structured_output": "{}", "execution_file": "/b"},
            ("{}", "/b"),
        ),
    ],
)
def test_the_comment_and_verdict_read_the_review_that_answered(name, review, fallback_run, read):
    env = step(name)["env"]
    given = context("claude-opus-5-5", review, fallback_run)

    output = evaluate(expr(env["OUTPUT"]), given)
    assert (output, evaluate(expr(env["EXECUTION_FILE"]), given)) == read


def verdict_says(tmp_path, outcome, execution_file="/a"):
    """What the verdict step prints, run with `uv` stubbed, after a fallback with `outcome`."""
    verdict = step("Fail unless the review approves")
    given = context("claude-opus-5-5", fallback_run={}) | {
        "steps": {**context()["steps"], "fallback": {"outcome": outcome, "outputs": {}}}
    }
    env = {key: str(evaluate(expr(value), given) or "") for key, value in verdict["env"].items()}
    stub = tmp_path / "uv"
    stub.write_text("#!/bin/sh\necho verdict read\n")
    stub.chmod(0o755)
    env |= {"EXECUTION_FILE": execution_file, "RUNNER_TEMP": str(tmp_path)}
    env |= {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    done = subprocess.run(["bash", "-c", verdict["run"]], env=env, capture_output=True, text=True)
    return done.stdout


@pytest.mark.parametrize("execution_file", ["/a", ""])
def test_when_the_fallback_failed_too_the_verdict_names_its_model_and_its_log(
    tmp_path, execution_file
):
    said = verdict_says(tmp_path, "failure", execution_file)

    assert (
        "The fallback review on claude-opus-5-5 failed too: the Review on the fallback model "
        "step's log says why." in said
    )


@pytest.mark.parametrize("outcome", ["success", "skipped"])
def test_a_fallback_that_didnt_fail_isnt_mentioned(tmp_path, outcome):
    said = verdict_says(tmp_path, outcome)

    assert said == "verdict read\n"


def test_the_comment_is_posted_only_when_a_review_gave_a_verdict():
    condition = expr(step("Post the review comment")["if"])
    ran = {"execution_file": "/a"}

    assert evaluate(condition, context(review={**ran, "structured_output": VERDICT}))
    assert evaluate(condition, context(review=ran, fallback_run={**ran, "structured_output": "{}"}))
    assert not evaluate(condition, context(review=ran))
    assert not evaluate(condition, context(review=ran, fallback_run=ran))


def skipping(skip, fallback="claude-opus-5-5"):
    given = context(fallback)
    given["steps"]["unchanged"] = {"outputs": {"skip": skip}}
    return given


def runs(step_id, given):
    """A step with no `if:` runs once the steps before it succeeded."""
    condition = step(step_id).get("if")
    return bool(evaluate(expr(condition), given)) if condition else True


@pytest.mark.parametrize("step_id", ["review", "fallback"])
def test_neither_review_runs_when_review_skip_says_skip(step_id):
    assert not runs(step_id, skipping("true"))
    assert runs(step_id, skipping("false"))


def test_review_skip_runs_after_the_prompt_and_writes_its_outputs(tmp_path):
    unchanged = step("unchanged")
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\necho "$*" > "$RUNNER_TEMP/args"\necho skip=true\n')
    stub.chmod(0o755)
    output = tmp_path / "output"
    env = {"RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output), "PATH": f"{tmp_path}:/bin"}
    env |= {"BASE_REF": "main", "PR": "7"}

    subprocess.run(["bash", "-c", unchanged["run"]], env=env, check=True)

    steps = [s.get("id") for s in workflow()["jobs"]["review"]["steps"]]
    assert steps.index("prompt") < steps.index("unchanged") < steps.index("review")
    assert "devtool review-skip --base origin/main --pr 7" in (tmp_path / "args").read_text()
    assert output.read_text() == "skip=true\n"
    assert unchanged["env"]["GH_TOKEN"] == "${{ github.token }}"


def test_a_skipped_review_passes_the_verdict_step_without_reading_a_verdict(tmp_path):
    verdict = step("Fail unless the review approves")
    assert evaluate(expr(verdict["env"]["SKIP"]), skipping("true")) == "true"
    assert expr(verdict["env"]["APPROVED"]).strip() == "steps.unchanged.outputs.approved"
    env = {"SKIP": "true", "APPROVED": "c" * 40, "EXECUTION_FILE": "", "PATH": "/usr/bin:/bin"}

    done = subprocess.run(["bash", "-c", verdict["run"]], env=env, capture_output=True, text=True)

    assert done.returncode == 0
    assert done.stdout == (
        f"Review: skipped. Nothing it judges changed since the review that approved {'c' * 40}.\n"
    )


def test_the_comment_records_what_was_reviewed():
    comment = step("Post the review comment")

    assert expr(comment["env"]["FINGERPRINT"]).strip() == "steps.unchanged.outputs.fingerprint"
    assert '--fingerprint "$FINGERPRINT" --head "$HEAD_SHA"' in comment["run"]
    assert expr(comment["env"]["HEAD_SHA"]).strip() == "github.event.pull_request.head.sha"


def test_the_prompt_diffs_the_prs_head_where_inline_comments_go(tmp_path):
    # The checkout is the merge ref; its line numbers differ from the head's once main moves.
    prompt = step("prompt")
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\necho "$*" > "$RUNNER_TEMP/args"\n')
    stub.chmod(0o755)
    env = {"RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "output")}
    env |= {"PATH": f"{tmp_path}:/bin:/usr/bin", "BASE_REF": "main", "PR": "7", "HEAD": "abc123"}
    env |= {"STANDARDS": "CODING_STANDARDS.md", "SPEC": "SPEC.md", "GITHUB_REPOSITORY": "o/r"}

    subprocess.run(["bash", "-c", prompt["run"]], env=env, check=True)

    assert "--head abc123" in (tmp_path / "args").read_text()
    assert prompt["env"]["HEAD"] == "${{ github.event.pull_request.head.sha }}"
