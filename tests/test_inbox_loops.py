import json
import subprocess
from datetime import datetime
from importlib.resources import files
from pathlib import Path

import pytest
from test_inbox import BRIEF, FakeGitHub

from devtool.inbox import Inbox, Listed
from devtool.ralph_runs import Loop, Said

LOG = "20261216-160434-715.log"
WRITTEN = datetime(2026, 12, 16, 16, 17).timestamp()
PAGE = "/owner/repo/loop/707"


class FakeRuns:
    def __init__(self, *loops, said=None):
        self.running = list(loops)
        self.answer = said
        self.asked = []

    def loops(self):
        return self.running

    def said(self, log, offset):
        self.asked.append((log, offset))
        return self.answer


def inbox(runs, github=None):
    return Inbox({"owner/repo": github or FakeGitHub()}, "token", {"owner/repo": runs})


def test_the_list_shows_each_running_loop_even_when_nothing_needs_the_owner():
    runs = FakeRuns(Loop(707, LOG, WRITTEN), Loop(1000, "20261216-143454-fix-main.log", WRITTEN))

    body = inbox(runs).get("/").body

    assert "<title>What needs you</title>" in body
    assert (
        "<p>Nothing needs you.</p>\n<h2>Running loops</h2>\n<ul>\n"
        '<li><a href="/owner/repo/loop/707">owner/repo, milestone #707</a>: '
        "latest session #715, last output 16 Dec 16:17</li>\n"
        '<li><a href="/owner/repo/loop/1000">owner/repo, milestone #1000</a>: '
        "latest session fix-main, last output 16 Dec 16:17</li>\n</ul>"
    ) in body


def test_the_running_loops_come_after_what_needs_the_owner():
    github = FakeGitHub(listed=[Listed(40, "Sessions", BRIEF)])

    body = inbox(FakeRuns(Loop(707, "", None)), github).get("/").body

    assert body.index("pull/40") < body.index(
        '<a href="/owner/repo/loop/707">owner/repo, milestone #707</a>: no session yet</li>'
    )


def test_with_no_loop_running_the_list_says_so():
    body = inbox(FakeRuns()).get("/").body

    assert "<h2>Running loops</h2>\n<p>None.</p>" in body


def test_a_loops_page_names_it_and_links_back_to_the_list():
    page = inbox(FakeRuns()).get(PAGE)

    assert page.status == 200
    assert "<title>owner/repo, milestone #707</title>" in page.body
    assert (
        '<body>\n<p><a href="/">← What needs you</a></p>\n'
        "<h1>owner/repo, milestone #707</h1>\n"
        '<p id="state">Loading…</p>\n<div id="said"></div>\n<script>\n'
        'const state = document.getElementById("state");\n'
    ) in page.body


def test_what_a_loop_says_is_json_from_where_the_page_has_read_to():
    said = Said(LOG, 90, ("💬 <b>Done</b>", "🔧 Bash make test"))
    runs = FakeRuns(Loop(707, LOG, WRITTEN), said=said)

    answer = inbox(runs).get(PAGE + "/said", {"log": LOG, "offset": "40"})

    assert (answer.status, answer.kind) == (200, "application/json")
    assert json.loads(answer.body) == {
        "log": LOG,
        "offset": 90,
        "entries": ["💬 <b>Done</b>", "🔧 Bash make test"],
        "running": True,
    }
    assert runs.asked == [(LOG, 40)]


def test_a_first_read_names_no_log_and_another_milestones_loop_is_not_this_one():
    runs = FakeRuns(Loop(1000, LOG, WRITTEN), said=Said("", 0, ()))

    answer = inbox(runs).get(PAGE + "/said")

    assert json.loads(answer.body)["running"] is False
    assert runs.asked == [("", 0)]


@pytest.mark.parametrize("offset", ["-1", "x", "", "４", "1" * 16])
def test_a_malformed_offset_is_refused(offset):
    runs = FakeRuns()

    answer = inbox(runs).get(PAGE + "/said", {"offset": offset})

    assert answer.status == 400
    said = "The offset isn&#x27;t a number of bytes. Open the loop&#x27;s page again."
    assert f"<p>{said}</p>" in answer.body
    assert runs.asked == []


@pytest.mark.parametrize(
    "path", ["/owner/other/loop/707", "/owner/repo/loop/x", PAGE + "/", PAGE + "/saidx"]
)
def test_any_other_loop_path_and_any_post_are_not_found(path):
    assert inbox(FakeRuns()).get(path).status == 404
    assert inbox(FakeRuns()).post(PAGE, {"token": "token"}).status == 404


def test_the_pages_script_follows_the_logs_adding_what_they_say_as_text():
    script = files("devtool").joinpath("inbox_loop.js").read_text()
    answers = [
        {"log": "a.log", "offset": 9, "entries": ["<img onerror=x>"], "running": True},
        {"status": 502},
        {"log": "b.log", "offset": 5, "entries": ["Hi"], "running": False, "height": 900},
    ]
    sent = json.dumps({"script": script, "answers": answers}).encode()
    page = Path(__file__).with_name("inbox_loop_page.js")
    did = json.loads(
        subprocess.run(["node", page], input=sent, stdout=subprocess.PIPE, check=True).stdout
    )

    assert did["asked"] == [
        f"/o/r/loop/7/said?{q}"
        for q in ("log=&offset=0", "log=a.log&offset=9", "log=a.log&offset=9")
    ]
    assert did["shown"] == [
        {"tag": "h2", "textContent": "a.log"}, {"tag": "pre", "textContent": "<img onerror=x>"},
        {"tag": "h2", "textContent": "b.log"}, {"tag": "pre", "textContent": "Hi"},
    ]  # fmt: skip
    assert [text.split(".")[0] for text in did["states"]] == [
        "Running", "Can't read the loop's log, retrying: the inbox answered 502",
        "This loop isn't running",
    ]  # fmt: skip
    assert did["scrolls"] == [100]  # not at 900, where the reader has scrolled up
