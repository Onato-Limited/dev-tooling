import io
import json

import pytest

from devtool.review_comment import main


def write_output(tmp_path, output):
    path = tmp_path / "output.json"
    path.write_text(json.dumps(output))
    return path


def write_run(tmp_path, *messages):
    path = tmp_path / "execution.json"
    path.write_text(json.dumps([*messages, {"type": "result"}]))
    return path


INIT = {"type": "system", "subtype": "init", "model": "claude-fable-5-2"}


def run(output, execution, effort="high"):
    argv = ["--output", str(output), "--execution", str(execution), "--effort", effort]
    return main(argv, stdin=io.StringIO())


def test_the_comment_gets_a_footer_naming_the_model_that_ran_and_the_effort(tmp_path, capsys):
    output = write_output(tmp_path, {"verdict": "APPROVE", "comment": "## Standards\nNo findings"})
    execution = write_run(tmp_path, INIT)

    code = run(output, execution, effort="xhigh")

    assert code == 0
    assert capsys.readouterr().out == (
        "## Standards\nNo findings\n\n---\nReviewed by `claude-fable-5-2` at effort `xhigh`.\n"
    )


def test_the_model_comes_from_the_init_message_not_other_system_messages(tmp_path, capsys):
    output = write_output(tmp_path, {"comment": "## Spec"})
    execution = write_run(
        tmp_path,
        {"type": "system", "subtype": "hook_response", "model": "not-this-one"},
        {"type": "assistant", "model": "nor-this-one"},
        INIT,
    )

    run(output, execution)

    assert capsys.readouterr().out.endswith("Reviewed by `claude-fable-5-2` at effort `high`.\n")


def test_an_unknown_model_is_said_to_be_unknown(tmp_path, capsys):
    output = write_output(tmp_path, {"comment": "## Spec"})
    garbled = tmp_path / "garbled.json"
    garbled.write_text("not json")
    for execution in [
        write_run(tmp_path),
        write_run(tmp_path, {"type": "system", "subtype": "init"}),
        garbled,
        tmp_path / "absent.json",
    ]:
        code = run(output, execution)

        assert code == 0, execution
        assert capsys.readouterr().out.endswith(
            "Reviewed by an unknown model (the run has no init message naming one) "
            "at effort `high`.\n"
        ), execution


def test_a_missing_or_empty_comment_fails_naming_the_rule_and_the_fix(tmp_path, capsys):
    execution = write_run(tmp_path, INIT)
    garbled = tmp_path / "garbled.json"
    garbled.write_text("not json")
    for output in [
        write_output(tmp_path, {"verdict": "APPROVE"}),
        write_output(tmp_path, {"comment": "  \n"}),
        write_output(tmp_path, ["## Spec"]),
        garbled,
        tmp_path / "absent.json",
    ]:
        code = run(output, execution)

        assert code == 1, output
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == (
            f"Review: no comment to post in {output}. The review's structured output needs a "
            "non-empty `comment`; re-run the review job.\n"
        ), output


def test_with_a_fingerprint_the_comment_ends_with_a_hidden_marker_of_the_verdict(tmp_path, capsys):
    output = write_output(tmp_path, {"verdict": "REQUEST_CHANGES", "comment": "## Spec"})
    execution = write_run(tmp_path, INIT)
    fp = "a" * 64

    code = main(
        ["--output", str(output), "--execution", str(execution), "--effort", "high"]
        + ["--fingerprint", fp, "--head", "b" * 40],
        stdin=io.StringIO(),
    )

    assert code == 0
    assert capsys.readouterr().out.endswith(
        f"at effort `high`.\n\n<!-- devtool-review: REQUEST_CHANGES {fp} on {'b' * 40} -->\n"
    )


def test_with_no_head_the_marker_names_an_empty_head(tmp_path, capsys):
    output = write_output(tmp_path, {"verdict": "APPROVE", "comment": "## Spec"})
    execution = write_run(tmp_path, INIT)
    files = ["--output", str(output), "--execution", str(execution)]

    assert main([*files, "--effort", "high", "--fingerprint", "a" * 64], stdin=io.StringIO()) == 0
    assert capsys.readouterr().out == (
        "## Spec\n\n---\nReviewed by `claude-fable-5-2` at effort `high`.\n\n"
        f"<!-- devtool-review: APPROVE {'a' * 64} on  -->\n"
    )


LIMIT = "You've hit your Fable limit · resets 5pm (Pacific/Auckland)."
OPUS = {"type": "system", "subtype": "init", "model": "claude-opus-5-5"}


def errored_run(tmp_path, text=LIMIT, is_error=True):
    path = tmp_path / "first.json"
    result = {"type": "result", "subtype": "success", "is_error": is_error, "result": text}
    path.write_text(json.dumps([INIT, result]))
    return path


def test_a_first_model_that_errored_is_named_in_the_footer_with_its_error(tmp_path, capsys):
    output = write_output(tmp_path, {"verdict": "APPROVE", "comment": "## Spec"})
    argv = ["--output", str(output), "--execution", str(write_run(tmp_path, OPUS))]
    argv += ["--effort", "high", "--first-execution", str(errored_run(tmp_path))]

    assert main(argv, stdin=io.StringIO()) == 0
    assert capsys.readouterr().out == (
        "## Spec\n\n---\nReviewed by `claude-opus-5-5` at effort `high`.\n"
        f"`claude-fable-5-2` ended in an error first, so the fallback reviewed: {LIMIT}\n"
    )


def test_a_first_run_without_an_error_or_none_given_leaves_the_footer_alone(tmp_path, capsys):
    output = write_output(tmp_path, {"verdict": "APPROVE", "comment": "## Spec"})
    base = ["--output", str(output), "--execution", str(write_run(tmp_path, OPUS))]
    base += ["--effort", "high"]
    footer = "## Spec\n\n---\nReviewed by `claude-opus-5-5` at effort `high`.\n"

    for extra in (
        [],
        ["--first-execution", str(errored_run(tmp_path, is_error=False))],
        ["--first-execution", ""],
    ):
        assert main(base + extra, stdin=io.StringIO()) == 0
        assert capsys.readouterr().out == footer, extra


def test_help_names_every_option(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")

    with pytest.raises(SystemExit):
        main(["--help"])

    assert capsys.readouterr().out == (
        "usage: devtool review-comment [-h] --output OUTPUT --execution EXECUTION --effort EFFORT "
        "[--fingerprint FINGERPRINT] [--head HEAD] [--first-execution FIRST_EXECUTION]\n"
        "\n"
        "Print a Claude review's top-level comment, with a footer naming the model and effort.\n"
        "\n"
        "options:\n"
        "  -h, --help            show this help message and exit\n"
        "  --output OUTPUT       the review's structured output\n"
        "  --execution EXECUTION\n"
        "                        the run's execution file\n"
        "  --effort EFFORT       the effort the review ran at\n"
        "  --fingerprint FINGERPRINT\n"
        "                        what was reviewed, from review-skip; recorded in a hidden marker\n"
        "  --head HEAD           the PR's head commit the review judged\n"
        "  --first-execution FIRST_EXECUTION\n"
        "                        the review's model's run, when the fallback ran\n"
    )
