import json
import os
import subprocess
import sys
import textwrap

import pytest

from devtool.ralph_runs import Loop, Runs, Said, running

FIRST = "20261216-152431-714.log"
SECOND = "20261216-160434-715.log"
THIRD = "20261216-170000-improve.log"


def text(said):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": said}]}}


def tool(name, **given):
    call = {"type": "tool_use", "name": name, "input": given}
    return {"type": "assistant", "message": {"content": [call]}}


def lines(*events):
    return "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)


def log(repo, name, content):
    logs = repo / ".ralph" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / name).write_text(content, encoding="utf-8")
    return logs / name


def test_a_loop_is_listed_while_it_runs_and_not_after(tmp_path):
    with running(tmp_path, 707):
        assert [loop.milestone for loop in Runs(tmp_path).loops()] == [707]

    assert Runs(tmp_path).loops() == []


def test_a_loop_that_fails_is_no_longer_listed(tmp_path):
    with pytest.raises(ValueError), running(tmp_path, 707):
        raise ValueError

    assert Runs(tmp_path).loops() == []


def test_a_killed_loop_is_no_longer_listed(tmp_path):
    held = textwrap.dedent("""
        import sys
        from pathlib import Path
        from devtool.ralph_runs import running
        with running(Path(sys.argv[1]), 707):
            print("held", flush=True)
            sys.stdin.read()
    """)
    loop = subprocess.Popen(
        [sys.executable, "-c", held, str(tmp_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    with loop:
        assert loop.stdout.readline() == b"held\n"
        assert [found.milestone for found in Runs(tmp_path).loops()] == [707]
        loop.kill()

    assert Runs(tmp_path).loops() == []


def test_loops_are_listed_by_milestone_until_the_last_on_each_ends(tmp_path):
    with running(tmp_path, 1000), running(tmp_path, 707):
        with running(tmp_path, 707):
            pass
        assert [loop.milestone for loop in Runs(tmp_path).loops()] == [707, 1000]


def test_a_checkout_no_loop_ran_in_has_none(tmp_path):
    assert Runs(tmp_path).loops() == []
    assert Runs(tmp_path).said("", 0) == Said("", 0, ())


def test_a_loop_names_its_newest_log_and_when_that_was_written(tmp_path):
    os.utime(log(tmp_path, THIRD, ""), (1000, 1000))
    os.utime(log(tmp_path, FIRST, ""), (2000, 2000))
    os.utime(log(tmp_path, SECOND, ""), (3000, 3000))

    with running(tmp_path, 707):
        assert Runs(tmp_path).loops() == [Loop(707, THIRD, 1000.0)]


def test_a_loop_yet_to_start_a_session_has_no_log(tmp_path):
    with running(tmp_path, 707):
        assert Runs(tmp_path).loops() == [Loop(707, "", None)]


def test_a_log_says_the_assistants_text_and_its_tool_calls(tmp_path):
    content = lines(
        {"type": "system", "subtype": "init"},
        text("Reading the issue. Then tests."),
        tool("Bash", command="x" * 121, description="Run it"),
        tool("Read", file_path="/src/app.kt"),
        tool("ToolSearch", query="select:Monitor"),
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "Hm"}]}},
        {"type": "user", "message": {"content": [{"type": "text", "text": "not shown"}]}},
    )
    log(tmp_path, FIRST, content + "a line from stderr\n404\n")

    assert Runs(tmp_path).said("", 0).entries == (
        "💬 Reading the issue. Then tests.",
        "🔧 Bash " + "x" * 120,
        "🔧 Read /src/app.kt",
        "🔧 ToolSearch",
    )


def test_a_first_read_gives_only_the_last_200_lines(tmp_path):
    content = lines(*(text(str(n)) for n in range(1, 202)))
    path = log(tmp_path, FIRST, content)

    said = Runs(tmp_path).said("", 0)

    assert (said.entries[0], said.entries[-1], len(said.entries)) == ("💬 2", "💬 201", 200)
    assert (said.log, said.offset) == (FIRST, path.stat().st_size)


def test_the_next_read_gives_only_the_whole_lines_added(tmp_path):
    before, added = lines(text("é one")), lines(text("two"))
    log(tmp_path, FIRST, before)
    first = Runs(tmp_path).said("", 0)
    log(tmp_path, FIRST, before + added + '{"type": "assis')

    second = Runs(tmp_path).said(first.log, first.offset)

    assert second == Said(FIRST, len((before + added).encode()), ("💬 two",))
    assert Runs(tmp_path).said(second.log, second.offset) == Said(FIRST, second.offset, ())


def test_a_reader_gets_the_rest_of_a_log_then_the_whole_of_the_newest(tmp_path):
    old, new = lines(text("one"), text("two")), lines(*(text(str(n)) for n in range(201)))
    log(tmp_path, FIRST, old)
    log(tmp_path, SECOND, "")
    log(tmp_path, THIRD, new)

    rest = Runs(tmp_path).said(FIRST, len(lines(text("one"))))
    moved = Runs(tmp_path).said(rest.log, rest.offset)

    assert rest == Said(FIRST, len(old), ("💬 two",))
    assert (moved.log, moved.offset, len(moved.entries)) == (THIRD, len(new), 201)


def test_a_name_that_is_not_one_of_the_checkouts_logs_reads_the_newest(tmp_path):
    log(tmp_path, FIRST, lines(text("ours")))
    (tmp_path / "other.log").write_text(lines(text("theirs")))

    said = Runs(tmp_path).said("../../other.log", 0)

    assert (said.log, said.entries) == (FIRST, ("💬 ours",))


def test_bytes_that_are_not_utf8_do_not_stop_a_read(tmp_path):
    path = log(tmp_path, FIRST, "")
    path.write_bytes(b"\xff from a tool's stderr\n" + lines(text("café")).encode())

    assert Runs(tmp_path).said("", 0).entries == ("💬 café",)
