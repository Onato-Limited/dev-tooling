import subprocess

import pytest

from devtool import mutation_test
from devtool.mutation_test import scope

BEFORE = """import os

LIMIT = 3


def f(x):
    def inner(y):
        return y + 1

    return inner(x) * 2


# g's note
def g(x):
    return x - 1
    return x
# after g


class A:
    size = 1

    def m(self, x):
        return x + 1

    @staticmethod
    def s(x):
        return x - 1
"""


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A repo whose `main` holds src/devtool/mod.py, with a branch checked out."""
    (tmp_path / "src" / "devtool").mkdir(parents=True)
    (tmp_path / "src" / "devtool" / "mod.py").write_text(BEFORE)
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "switch", "-qc", "topic")
    return tmp_path


def change(repo, old, new):
    path = repo / "src" / "devtool" / "mod.py"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def test_a_changed_function_and_a_changed_method_are_named_as_mutmut_names_their_mutants(repo):
    change(repo, "return x - 1\n    return x", "return x - 2\n    return x")
    change(repo, "return x + 1", "return x + 2")

    assert scope("main", repo) == [
        "devtool.mod.x_g__mutmut_*",
        "devtool.mod.xǁAǁm__mutmut_*",
    ]


def test_a_committed_change_is_named_as_well_as_an_uncommitted_one(repo):
    change(repo, "return x + 1", "return x + 2")
    git(repo, "commit", "-qam", "change")

    assert scope("main", repo) == ["devtool.mod.xǁAǁm__mutmut_*"]


def test_a_change_inside_a_nested_function_names_the_function_holding_it(repo):
    change(repo, "return y + 1", "return y + 3")

    assert scope("main", repo) == ["devtool.mod.x_f__mutmut_*"]


def test_a_deleted_line_names_the_function_it_was_deleted_from(repo):
    change(repo, "    return x - 1\n    return x\n", "    return x - 1\n")

    assert scope("main", repo) == ["devtool.mod.x_g__mutmut_*"]


def test_a_change_outside_any_function_names_nothing(repo):
    change(repo, "import os\n", "import sys\n")
    change(repo, "LIMIT = 3", "LIMIT = 4")
    change(repo, "size = 1", "size = 2")

    assert scope("main", repo) == []


def test_a_changed_comment_just_above_or_below_a_function_names_nothing(repo):
    change(repo, "# g's note", "# g's other note")
    change(repo, "# after g", "# after g, still")

    assert scope("main", repo) == []


def test_a_change_running_from_above_a_function_into_it_names_it(repo):
    change(repo, "# g's note\ndef g(x):\n    return x - 1", "# g's\ndef g(x):\n    return x - 5")

    assert scope("main", repo) == ["devtool.mod.x_g__mutmut_*"]


def test_changes_in_two_files_name_the_functions_in_each(repo):
    (repo / "src" / "devtool" / "other.py").write_text("def o():\n    return 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "other")
    git(repo, "branch", "-qf", "main")
    change(repo, "return x + 1", "return x + 2")
    (repo / "src" / "devtool" / "other.py").write_text("def o():\n    return 2\n")

    assert scope("main", repo) == [
        "devtool.mod.xǁAǁm__mutmut_*",
        "devtool.other.x_o__mutmut_*",
    ]


def test_a_renamed_module_names_each_of_its_functions_under_its_new_name(repo):
    git(repo, "mv", "src/devtool/mod.py", "src/devtool/moved.py")
    git(repo, "commit", "-qm", "rename")

    assert scope("main", repo) == [
        "devtool.moved.x_f__mutmut_*",
        "devtool.moved.x_g__mutmut_*",
        "devtool.moved.xǁAǁm__mutmut_*",
        "devtool.moved.xǁAǁs__mutmut_*",
    ]


def test_a_deleted_first_line_names_nothing(repo):
    change(repo, "import os\n", "")

    assert scope("main", repo) == []


def test_an_unknown_base_fails_the_run_naming_the_ref(repo, capsys):
    mutmut = Mutmut()

    assert mutation_test.main(["--base", "nope"], run=mutmut, cwd=repo) == 2

    assert mutmut.calls == []
    assert capsys.readouterr().out == (
        "mutation-test: git found no fork point with nope. Fetch it (git fetch origin) or pass a "
        "ref that exists.\n"
    )


def test_a_deleted_file_names_nothing(repo):
    (repo / "src" / "devtool" / "z.py").write_text("def z():\n    return 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "z")
    git(repo, "branch", "-qf", "main")
    (repo / "src" / "devtool" / "mod.py").unlink()
    (repo / "src" / "devtool" / "z.py").write_text("def z():\n    return 2\n")

    assert scope("main", repo) == ["devtool.z.x_z__mutmut_*"]


def test_a_new_file_names_each_of_its_functions_committed_or_not(repo):
    (repo / "src" / "devtool" / "new.py").write_text("import os\n\n\ndef a():\n    return 1\n")
    (repo / "src" / "devtool" / "sub").mkdir()
    (repo / "src" / "devtool" / "sub" / "b.py").write_text("def b():\n    return 2\n")
    git(repo, "add", "src/devtool/sub/b.py")
    git(repo, "commit", "-qm", "b")

    assert scope("main", repo) == [
        "devtool.new.x_a__mutmut_*",
        "devtool.sub.b.x_b__mutmut_*",
    ]


def test_a_change_on_main_since_the_branch_left_it_names_nothing(repo):
    git(repo, "switch", "-q", "main")
    change(repo, "return x + 1", "return x + 2")
    git(repo, "commit", "-qam", "on main")
    git(repo, "switch", "-q", "topic")

    assert scope("main", repo) == []


def test_a_file_outside_the_source_or_not_python_names_nothing(repo):
    (repo / "tests").mkdir()
    (repo / "tests" / "test_mod.py").write_text("def test_a():\n    assert True\n")
    (repo / "tests" / "test_new.py").write_text("def test_b():\n    assert True\n")
    git(repo, "add", "tests/test_mod.py")
    git(repo, "commit", "-qm", "test")
    (repo / "src" / "devtool" / "a.md").write_text("def a():\n")

    assert scope("main", repo) == []


def test_an_ignored_python_file_names_nothing(repo):
    (repo / ".gitignore").write_text("gen.py\n")
    (repo / "src" / "devtool" / "gen.py").write_text("def made():\n    return 1\n")

    assert scope("main", repo) == []


def test_a_python_file_after_a_changed_data_file_is_still_named(repo):
    (repo / "src" / "devtool" / "a.md").write_text("notes\n")
    change(repo, "return x + 1", "return x + 2")

    assert scope("main", repo) == ["devtool.mod.xǁAǁm__mutmut_*"]


class Mutmut:
    """A fake `subprocess.run` for mutmut: `run` exits with `code`, `results` prints `results`
    and `show <name>` prints that mutant's diff."""

    def __init__(self, results="", code=0, cwd=None):
        self.results = results
        self.code = code
        self.cwd = cwd
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        captured = {"cwd": self.cwd, "capture_output": True, "text": True}
        assert kwargs == ({"cwd": self.cwd} if args[1] == "run" else captured)
        if args[:2] == ["mutmut", "run"]:
            return subprocess.CompletedProcess(args, self.code)
        if args[:2] == ["mutmut", "results"]:
            return subprocess.CompletedProcess(args, 0, self.results, "")
        if args[:2] == ["mutmut", "show"]:
            return subprocess.CompletedProcess(args, 0, f"# {args[2]}\n-a\n+b\n", "")
        raise AssertionError(args)


RESULTS = """    devtool.mod.x_g__mutmut_1: killed
    devtool.mod.x_g__mutmut_2: survived
    devtool.mod.x_g__mutmut_3: no tests
    devtool.mod.x_g__mutmut_4: timeout
    devtool.mod.x_f__mutmut_1: survived
"""


def test_with_no_changed_function_nothing_is_mutated_and_it_passes(repo, capsys):
    mutmut = Mutmut()

    assert mutation_test.main(["--base", "main"], run=mutmut, cwd=repo) == 0

    assert mutmut.calls == []
    assert capsys.readouterr().out == (
        "mutation-test: no function changed since main, so nothing to mutate.\n"
    )


def test_a_survivor_of_a_changed_function_is_shown_and_fails_the_run(repo, capsys):
    change(repo, "return x - 1\n    return x", "return x - 2\n    return x")
    mutmut = Mutmut(RESULTS, cwd=repo)

    assert mutation_test.main(["--base", "main"], run=mutmut, cwd=repo) == 1

    assert mutmut.calls == [
        ["mutmut", "run", "devtool.mod.x_g__mutmut_*"],
        ["mutmut", "results", "--all", "true"],
        ["mutmut", "show", "devtool.mod.x_g__mutmut_2"],
        ["mutmut", "show", "devtool.mod.x_g__mutmut_3"],
    ]
    assert capsys.readouterr().out == (
        "# devtool.mod.x_g__mutmut_2\n-a\n+b\n\n"
        "# devtool.mod.x_g__mutmut_3\n-a\n+b\n\n"
        "mutation-test: 2 of 4 mutants survived (survived: a test could tell nothing; "
        "no tests: no test runs the code). Add a test that fails on each, or say in the PR why "
        "none can.\n"
    )


def test_when_every_mutant_of_the_changed_functions_is_killed_it_passes(repo, capsys):
    change(repo, "return y + 1", "return y + 3")
    mutmut = Mutmut(RESULTS.replace("x_f__mutmut_1: survived", "x_f__mutmut_1: killed"), cwd=repo)

    assert mutation_test.main(["--base", "main"], run=mutmut, cwd=repo) == 0

    assert capsys.readouterr().out == "mutation-test: 1 killed, none survived.\n"


def test_without_a_base_every_function_is_mutated_and_every_survivor_counts(repo, capsys):
    mutmut = Mutmut(RESULTS, cwd=repo)

    assert mutation_test.main([], run=mutmut, cwd=repo) == 1

    assert mutmut.calls[0] == ["mutmut", "run"]
    assert capsys.readouterr().out == (
        "# devtool.mod.x_g__mutmut_2\n-a\n+b\n\n"
        "# devtool.mod.x_g__mutmut_3\n-a\n+b\n\n"
        "# devtool.mod.x_f__mutmut_1\n-a\n+b\n\n"
        "mutation-test: 3 of 5 mutants survived (survived: a test could tell nothing; "
        "no tests: no test runs the code). Add a test that fails on each, or say in the PR why "
        "none can.\n"
    )


def test_changed_functions_that_have_no_mutants_pass(repo, capsys):
    change(repo, "return x + 1", "return x + 2")
    mutmut = Mutmut(RESULTS, code=1, cwd=repo)

    assert mutation_test.main(["--base", "main"], run=mutmut, cwd=repo) == 0

    assert capsys.readouterr().out == (
        "mutation-test: the functions changed since main have no mutants.\n"
    )


def test_a_failed_mutmut_run_with_mutants_in_scope_fails_with_its_code(repo, capsys):
    change(repo, "return x - 1\n    return x", "return x - 2\n    return x")
    mutmut = Mutmut(RESULTS, code=2, cwd=repo)

    assert mutation_test.main(["--base", "main"], run=mutmut, cwd=repo) == 2

    assert capsys.readouterr().out == (
        "mutation-test: mutmut run failed (exit 2); its output is above. If it names a stale "
        "mutants/ directory, delete that and run again.\n"
    )


def test_help_names_the_command_and_what_base_does(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    with pytest.raises(SystemExit):
        mutation_test.main(["--help"])

    assert capsys.readouterr().out == (
        "usage: devtool mutation-test [-h] [--base BASE]\n"
        "\n"
        "Mutation-test the functions changed since --base with mutmut, or every function "
        "without it. Fails\n"
        "when a mutant survives, after showing each survivor's change.\n"
        "\n"
        "options:\n"
        "  -h, --help   show this help message and exit\n"
        "  --base BASE  mutate only the functions changed since this ref\n"
    )


def test_a_failed_run_without_a_base_fails_with_its_code(repo, capsys):
    mutmut = Mutmut("", code=2, cwd=repo)

    assert mutation_test.main([], run=mutmut, cwd=repo) == 2

    assert capsys.readouterr().out == (
        "mutation-test: mutmut run failed (exit 2); its output is above. If it names a stale "
        "mutants/ directory, delete that and run again.\n"
    )


def test_a_scoped_run_that_crashed_before_writing_mutants_fails_with_its_code(repo, capsys):
    change(repo, "return x + 1", "return x + 2")
    mutmut = Mutmut("", code=1, cwd=repo)

    assert mutation_test.main(["--base", "main"], run=mutmut, cwd=repo) == 1

    assert capsys.readouterr().out == (
        "mutation-test: mutmut run failed (exit 1); its output is above. If it names a stale "
        "mutants/ directory, delete that and run again.\n"
    )
