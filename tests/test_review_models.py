import subprocess

import pytest

from devtool import review_models
from devtool.review_models import ReviewModelError, resolve

NONE = {"model": "", "fallback-model": ""}


def test_with_no_file_and_no_inputs_there_is_no_model_and_no_fallback():
    assert resolve(NONE, None) == NONE


def test_the_files_model_and_fallback_are_used():
    text = "# The review's models.\nmodel=big\n\nfallback-model = small\n"

    assert resolve(NONE, text) == {"model": "big", "fallback-model": "small"}


def test_a_set_input_wins_over_the_files_line_and_an_empty_one_doesnt():
    inputs = {"model": "given", "fallback-model": "", "effort": "high"}

    assert resolve(inputs, "model=big\nfallback-model=small\n") == {
        "model": "given",
        "fallback-model": "small",
        "effort": "high",
    }


def test_an_unknown_key_fails_naming_the_file_and_the_key():
    with pytest.raises(ReviewModelError) as error:
        resolve(NONE, "model=big\nmodle=small\n")

    assert str(error.value) == (
        "Review: .github/review-model on the base branch has an unknown key, modle, on line 2. "
        "Its keys are model and fallback-model."
    )


def test_a_line_that_isnt_name_equals_value_fails_naming_the_line():
    with pytest.raises(ReviewModelError) as error:
        resolve(NONE, "big\n")

    assert str(error.value) == (
        "Review: line 1 of .github/review-model on the base branch is 'big'. Write each "
        "setting as name=value, or start the line with # to make it a comment."
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository whose `base` branch sets the review's model, and whose HEAD changes it."""
    monkeypatch.chdir(tmp_path)

    def git(*args):
        subprocess.run(["git", *args], check=True, capture_output=True)

    git("init", "-q", "-b", "base")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "review-model").write_text("model=big\nfallback-model=small\n")
    git("add", ".")
    git("commit", "-qm", "base")
    git("switch", "-qc", "pr")
    (tmp_path / ".github" / "review-model").write_text("model=chosen-by-the-pr\n")
    git("commit", "-qam", "pr")
    return tmp_path


def test_the_command_prints_the_base_branchs_models_as_step_outputs(repo, capsys):
    assert review_models.main(["--base", "base", "--model", "", "--fallback-model", ""]) == 0

    assert capsys.readouterr().out == "model=big\nfallback-model=small\n"


def test_the_commands_inputs_win_over_the_base_branchs_file(repo, capsys):
    assert review_models.main(["--base", "base", "--model", "given", "--fallback-model", ""]) == 0

    assert capsys.readouterr().out == "model=given\nfallback-model=small\n"


def test_a_bad_file_fails_the_command_saying_why(repo, capsys):
    subprocess.run(["git", "switch", "-q", "base"], check=True)
    (repo / ".github" / "review-model").write_text("modle=big\n")
    subprocess.run(["git", "commit", "-qam", "typo"], check=True)

    assert review_models.main(["--base", "base", "--model", "", "--fallback-model", ""]) == 1

    said = capsys.readouterr()
    assert said.out == ""
    assert said.err == (
        "Review: .github/review-model on the base branch has an unknown key, modle, on line 1. "
        "Its keys are model and fallback-model.\n"
    )
