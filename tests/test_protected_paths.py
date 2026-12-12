import io

import pytest

from devtool.protected_paths import main


def test_a_change_under_a_protected_path_fails_naming_the_files_and_the_fix(capsys):
    changed = io.StringIO("legacy/old.py\nsrc/new.py\nlegacy/nested/util.py\n")

    code = main(["--patterns", "# frozen code\nlegacy/\n"], stdin=changed)

    assert code == 1
    assert capsys.readouterr().out == (
        "Changed under protected paths:\n"
        "  legacy/old.py\n"
        "  legacy/nested/util.py\n"
        "Files matching the protected-paths input may not change in a PR. Revert the changes to "
        "these files. If one must change, remove its pattern from protected-paths in a PR of its "
        "own first.\n"
    )


def test_with_no_protected_paths_the_check_passes(capsys):
    code = main([], stdin=io.StringIO("legacy/old.py\n"))

    assert code == 0
    assert capsys.readouterr().out == "No protected paths changed.\n"


def test_changes_only_outside_the_protected_paths_pass(capsys):
    code = main(["--patterns", "legacy/"], stdin=io.StringIO("src/legacy.py\ndocs/a.md\n"))

    assert code == 0
    assert capsys.readouterr().out == "No protected paths changed.\n"


def test_help_says_what_it_fails_its_option_and_what_stdin_holds(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit):
        main(["--help"])

    assert capsys.readouterr().out == (
        "usage: devtool protected-paths [-h] [--patterns PATTERNS]\n\n"
        "Fail when a PR changes a file under a protected path.\n\n"
        "options:\n"
        "  -h, --help           show this help message and exit\n"
        "  --patterns PATTERNS  gitignore-style patterns, one per line; `#` starts a comment\n\n"
        "Reads the changed files from stdin, NUL-separated as `git diff -z --name-only` lists "
        "them, or one a line. A unified diff there matches nothing, so every PR passes.\n"
    )


def test_with_no_patterns_no_path_is_protected_whatever_its_name(capsys):
    changed = io.StringIO("legacy/old.py\nXXXX\n*\n.github/workflows/ci.yml\n")

    assert main([], stdin=changed) == 0
    assert capsys.readouterr().out == "No protected paths changed.\n"
