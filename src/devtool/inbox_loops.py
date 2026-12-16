"""What the inbox shows of the Ralph loops running on this machine: a list, and a page that
follows one loop's output."""

import json
from collections.abc import Mapping
from datetime import datetime
from html import escape
from importlib.resources import files
from typing import Protocol

from devtool.ralph_runs import Loop, Said


class Runs(Protocol):
    """A checkout's loops, as `devtool.ralph_runs.Runs` reads them."""

    def loops(self) -> list[Loop]: ...
    def said(self, log: str, offset: int) -> Said: ...


def title(repo: str, milestone: int) -> str:
    return f"{repo}, milestone #{milestone}"


def section(runs: Mapping[str, Runs]) -> str:
    items = "".join(
        f'<li><a href="/{escape(repo)}/loop/{loop.milestone}">'
        f"{escape(title(repo, loop.milestone))}</a>: {escape(latest(loop))}</li>\n"
        for repo, found in runs.items()
        for loop in found.loops()
    )
    return "<h2>Running loops</h2>\n" + (f"<ul>\n{items}</ul>" if items else "<p>None.</p>")


def latest(loop: Loop) -> str:
    if loop.written is None:
        return "no session yet"
    session = loop.log.removesuffix(".log").split("-", 2)[2]  # after its date and time
    named = f"#{session}" if session.isdecimal() else session
    written = datetime.fromtimestamp(loop.written)
    return f"latest session {named}, last output {written:%-d %b %H:%M}"


def page(repo: str, milestone: int) -> str:
    # No mutate: files(None) is this package too, and macOS finds a file in any case.
    script = files("devtool").joinpath("inbox_loop.js").read_text()  # pragma: no mutate
    return (
        f"<h1>{escape(title(repo, milestone))}</h1>\n"
        f'<p id="state">Loading…</p>\n<div id="said"></div>\n<script>\n{script}</script>'
    )


def said(runs: Runs, milestone: int, log: str, offset: int) -> str:
    """What the page's script polls for, as JSON."""
    read = runs.said(log, offset)
    running = any(loop.milestone == milestone for loop in runs.loops())
    answer = {"log": read.log, "offset": read.offset, "entries": read.entries, "running": running}
    return json.dumps(answer)
