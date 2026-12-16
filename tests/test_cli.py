import inspect
import io
import json
import tomllib
from pathlib import Path

import pytest

from devtool.cli import COMMANDS, main

PYPROJECT = Path(__file__).parent.parent / "pyproject.toml"


def test_version_flag_prints_the_package_version(capsys):
    declared = tomllib.loads(PYPROJECT.read_text())["project"]["version"]

    with pytest.raises(SystemExit) as exit_:
        main(["--version"])

    assert exit_.value.code == 0
    assert capsys.readouterr().out == f"devtool {declared}\n"


def test_an_unknown_command_exits_2_and_lists_the_commands(capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["no-such-command"])

    assert exit_.value.code == 2
    err = capsys.readouterr().err
    assert "invalid choice: 'no-such-command'" in err
    assert (
        "choose from pr-size, pr-shape, protected-paths, codeowners, required-checks, "
        "secrets-report, "
        "review-verdict, review-comment, review-prompt, review-threads, review-newest, "
        "review-skip, "
        "review-models, review, "
        "merge-when-green, "
        "main-audit, main-alarm, ralph, local-ci, approval-rerun, pr" in err
    )


def test_main_alarm_runs_from_the_cli(tmp_path, capsys):
    event = tmp_path / "event.json"
    run = {"name": "build", "conclusion": "success"}
    event.write_text(json.dumps({"workflow_run": run, "repository": {"default_branch": "main"}}))

    code = main(["main-alarm", "--repo", "o/r", "--event", str(event), "--assignee", "owner"])

    assert code == 0
    assert capsys.readouterr().out == "main-alarm: `build` ended `success`; no alarm.\n"


def test_pr_size_runs_on_the_numstat_from_stdin_and_returns_its_exit_code(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("11\t0\tsrc/a.kt\n"))

    code = main(["pr-size", "--limit", "10", "--exclude-file", "/nonexistent"])

    assert code == 1
    assert capsys.readouterr().out.startswith("11 changed lines, limit 10\n")


@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_every_command_takes_the_stdin_the_cli_passes(name):
    # The CLI calls each command's main(rest, stdin=sys.stdin).
    inspect.signature(COMMANDS[name].main).bind([], stdin=io.StringIO())


def test_help_names_the_program_and_lists_each_command_with_its_summary(capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["--help"])

    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: devtool [-h] [--version] command ...\n")
    # argparse wraps each summary, at a hyphen too, so whitespace is left out of the comparison.
    flat = "".join(out.split())
    assert "pr-sizeFailwhenaPRchangesmorelinesthanthelimit." in flat
    assert "protected-pathsFailwhenaPRchangesafileunderaprotectedpath." in flat
    for name, module in COMMANDS.items():
        assert module.__doc__, f"{name} has no summary"
        assert name + "".join(module.__doc__.split()) in flat


def test_no_command_exits_2_and_asks_for_one(capsys):
    with pytest.raises(SystemExit) as exit_:
        main([])

    assert exit_.value.code == 2
    assert capsys.readouterr().err == (
        "usage: devtool [-h] [--version] command ...\n"
        "devtool: error: the following arguments are required: command\n"
    )


def test_a_commands_help_is_its_own(capsys):
    with pytest.raises(SystemExit) as exit_:
        main(["pr-size", "--help"])

    assert exit_.value.code == 0
    assert capsys.readouterr().out.startswith("usage: devtool pr-size [-h] [--limit LIMIT]")
