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


def context(
    fallback="", review=None, fallback_run=None, cancelled=False, prompt="success", models="success"
):
    """`review` and `fallback_run` are each step's outputs; None means the step didn't run.
    `fallback` is the fallback model review-models chose."""
    return {
        "github": {},  # the verdict step's CALLER, BASE_REF and HEAD, left empty in these tests
        "inputs": {},
        "steps": {
            "prompt": {"outcome": prompt},
            "models": {"outcome": models, "outputs": {"fallback-model": fallback}},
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
    chosen = "steps.models.outputs.model"
    model_line = f"${{{{ {chosen} != '' && format('--model {{0}}', {chosen}) || '' }}}}"

    assert second["uses"] == first["uses"]
    assert model_line in first["with"]["claude_args"]
    assert second["with"] == {
        **first["with"],
        "claude_args": first["with"]["claude_args"].replace(
            model_line, "--model ${{ steps.models.outputs.fallback-model }}"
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
        "steps": {
            **context("claude-opus-5-5")["steps"],
            "fallback": {"outcome": outcome, "outputs": {}},
        }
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


def test_review_models_runs_after_the_prompt_with_the_inputs_and_writes_its_outputs(tmp_path):
    models = step("models")
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\necho "$*" > "$RUNNER_TEMP/args"\necho model=big\n')
    stub.chmod(0o755)
    output = tmp_path / "output"
    env = {"RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output), "PATH": f"{tmp_path}:/bin"}
    env |= {"BASE_REF": "main", "MODEL": "", "FALLBACK_MODEL": "small"}

    subprocess.run(["bash", "-c", models["run"]], env=env, check=True)

    steps = [s.get("id") for s in workflow()["jobs"]["review"]["steps"]]
    assert steps.index("prompt") < steps.index("models") < steps.index("review")
    assert (tmp_path / "args").read_text() == (
        "run --quiet --frozen --no-dev --project .devtool devtool review-models "
        "--base origin/main --model  --fallback-model small\n"
    )
    assert output.read_text() == "model=big\n"
    assert models["env"]["MODEL"] == "${{ inputs.model }}"
    assert models["env"]["FALLBACK_MODEL"] == "${{ inputs.fallback-model }}"


@pytest.mark.parametrize("step_id", ["fallback", "Fail unless the review approves"])
def test_a_failed_review_models_stops_the_fallback_and_the_verdict(step_id):
    review_said_nothing = {"execution_file": "/a"}

    assert runs(step_id, context("small", review_said_nothing))
    assert not runs(step_id, context("small", review_said_nothing, models="failure"))


def test_the_verdict_names_the_fallback_review_models_chose():
    verdict = step("Fail unless the review approves")

    assert evaluate(expr(verdict["env"]["FALLBACK_MODEL"]), context("small")) == "small"


def verdict_without_a_run(tmp_path, changed):
    """The verdict step's output when Claude didn't run, on a PR that changes the calling workflow
    if `changed`, in a repository with the base and the PR's head."""

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    caller = tmp_path / ".github" / "workflows" / "claude.yml"
    caller.parent.mkdir(parents=True)
    caller.write_text("on: pull_request\n")
    git("add", ".")
    git("commit", "-qm", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (caller if changed else tmp_path / "other.txt").write_text("changed\n")
    git("add", ".")
    git("commit", "-qm", "pr")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True
    ).stdout.strip()
    verdict = step("Fail unless the review approves")
    env = {"EXECUTION_FILE": "", "SKIP": "", "FALLBACK_OUTCOME": "", "PATH": "/usr/bin:/bin"}
    env |= {"BASE_REF": "main", "HEAD": head, "GITHUB_REPOSITORY": "owner/repo"}
    env |= {"CALLER": "owner/repo/.github/workflows/claude.yml@refs/pull/7/merge"}
    done = subprocess.run(
        ["bash", "-e", "-c", verdict["run"]], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert done.returncode == 1
    return done.stdout


def test_when_the_pr_changes_the_calling_workflow_the_verdict_says_that_is_why(tmp_path):
    assert verdict_without_a_run(tmp_path, changed=True) == (
        "Review: Claude did not run because this PR changes .github/workflows/claude.yml, the\n"
        "workflow that starts the review. claude-code-action runs only when that file matches the\n"
        "default branch's copy, so no PR can change its own reviewer. To change the review's\n"
        "model, set it in .github/review-model on the base branch instead. A PR that must change\n"
        "the workflow merges without this review.\n"
    )


def test_when_the_pr_leaves_the_calling_workflow_alone_the_verdict_gives_the_usual_causes(
    tmp_path,
):
    assert verdict_without_a_run(tmp_path, changed=False) == (
        "Review: Claude did not run, so there is no review. The Review step's log says\n"
        "why. Most often the Claude GitHub App is not installed on this repository, or\n"
        "the calling workflow differs from the default branch's copy: a PR cannot add or\n"
        "change its own reviewer. Fix that, then re-run this job.\n"
    )


def test_the_verdict_reads_the_calling_workflow_base_and_head_from_github():
    env = step("Fail unless the review approves")["env"]

    assert env["CALLER"] == "${{ github.workflow_ref }}"
    assert env["BASE_REF"] == "${{ github.base_ref }}"
    assert env["HEAD"] == "${{ github.event.pull_request.head.sha }}"


def first_execution(step_name, fallback_outcome):
    ctx = context("small", review={"execution_file": "/tmp/first.json"})
    ctx["steps"]["fallback"]["outcome"] = fallback_outcome
    return evaluate(expr(step(step_name)["env"]["FIRST_EXECUTION"]), ctx)


def test_the_comment_and_verdict_get_the_first_run_only_when_the_fallback_ran():
    for name in ("Post the review comment", "Fail unless the review approves"):
        assert first_execution(name, "success") == "/tmp/first.json", name
        assert first_execution(name, "failure") == "/tmp/first.json", name
        assert first_execution(name, "skipped") == "", name
        assert '--first-execution "$FIRST_EXECUTION"' in step(name)["run"], name


def superseded(start="false", end="false"):
    ran = {"execution_file": "/a"}
    given = context("claude-opus-5-5", ran, {**ran, "structured_output": VERDICT})
    given["steps"]["newest"] = {"outputs": {"superseded": start}}
    given["steps"]["newest_end"] = {"outputs": {"superseded": end}}
    given["steps"]["unchanged"] = {"outputs": {"skip": "false"}}
    return given


def test_no_run_is_cancelled_for_a_newer_one():
    job = workflow()["jobs"]["review"]

    assert "concurrency" not in job
    # Callers grant the job's permissions; one more would stop every caller's review starting.
    assert set(job["permissions"]) == {"contents", "pull-requests", "issues", "id-token"}
    assert job["timeout-minutes"] == 60


@pytest.mark.parametrize("step_id", ["newest", "newest_end"])
def test_each_check_asks_review_newest_about_the_prs_head(tmp_path, step_id):
    checked = step(step_id)
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\necho "$*" > "$RUNNER_TEMP/args"\necho superseded=true\n')
    stub.chmod(0o755)
    output = tmp_path / "output"
    env = {"RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(output), "PATH": f"{tmp_path}:/bin"}
    env |= {"PR": "7", "HEAD": "a" * 40, "BASE_REF": "main"}

    subprocess.run(["bash", "-c", checked["run"]], env=env, check=True)

    assert (tmp_path / "args").read_text() == (
        "run --quiet --frozen --no-dev --project .devtool devtool review-newest "
        f"--base origin/main --pr 7 --head {'a' * 40}\n"
    )
    assert expr(checked["env"]["EVENT_TITLE"]).strip() == "github.event.pull_request.title"
    assert expr(checked["env"]["EVENT_BODY"]).strip() == "github.event.pull_request.body"
    # The first check notes when the job got going, for the wait's deadline.
    started = r"started=[0-9]{10}\n" if step_id == "newest" else ""
    assert re.fullmatch(started + "superseded=true\n", output.read_text())
    assert expr(checked["env"]["HEAD"]).strip() == "github.event.pull_request.head.sha"
    assert checked["env"]["GH_TOKEN"] == "${{ github.token }}"


def test_the_checks_come_before_the_review_and_before_the_comment():
    steps = [s.get("id") or s.get("name") for s in workflow()["jobs"]["review"]["steps"]]

    assert steps.index("newest") < steps.index("prompt") < steps.index("review")
    assert steps.index("fallback") < steps.index("newest_end")
    assert steps.index("newest_end") < steps.index("Post the review comment")
    assert steps[-1] == "Take the newest run's verdict"


@pytest.mark.parametrize("step_id", ["review", "fallback"])
def test_a_run_superseded_before_it_reviews_doesnt_review(step_id):
    assert not runs(step_id, superseded(start="true"))
    assert runs(step_id, superseded())


@pytest.mark.parametrize("step_id", ["Post the review comment", "Fail unless the review approves"])
def test_a_superseded_run_posts_no_verdict(step_id):
    assert not runs(step_id, superseded(start="true"))
    assert not runs(step_id, superseded(end="true"))
    assert runs(step_id, superseded())


def test_a_superseded_run_ends_as_the_newest_did():
    mirror = step("Take the newest run's verdict")

    assert runs(mirror["name"], superseded(start="true"))
    assert runs(mirror["name"], superseded(end="true"))
    assert not runs(mirror["name"], superseded())
    # It reads the rules the prompt step copied, to know the review of the PR as it is now.
    assert not runs(
        mirror["name"],
        {
            **superseded(start="true"),
            "steps": {**superseded(start="true")["steps"], "prompt": {"outcome": "failure"}},
        },
    )


def test_the_newest_verdict_is_waited_for_on_the_prs_head(tmp_path):
    mirror = step("Take the newest run's verdict")
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\necho "$*" > "$RUNNER_TEMP/args"\n')
    stub.chmod(0o755)
    env = {"RUNNER_TEMP": str(tmp_path), "PATH": f"{tmp_path}:/bin"}
    env |= {"PR": "7", "HEAD": "a" * 40, "BASE_REF": "main", "STARTED": "1000"}

    subprocess.run(["bash", "-c", mirror["run"]], env=env, check=True)

    # 50 minutes from the job's start: inside its 60-minute timeout, which would cancel the run.
    assert (tmp_path / "args").read_text() == (
        "run --quiet --frozen --no-dev --project .devtool devtool review-newest "
        f"--base origin/main --pr 7 --head {'a' * 40} --wait --deadline 4000\n"
    )
    assert expr(mirror["env"]["STARTED"]).strip() == "steps.newest.outputs.started"
    assert expr(mirror["env"]["HEAD"]).strip() == "github.event.pull_request.head.sha"
    assert expr(mirror["env"]["BASE_REF"]).strip() == "github.base_ref"
    assert expr(mirror["env"]["PR"]).strip() == "github.event.pull_request.number"
    assert mirror["env"]["GH_TOKEN"] == "${{ github.token }}"
