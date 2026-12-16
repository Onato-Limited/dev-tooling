"""The Ralph loops running from a checkout, and what their sessions' logs say."""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from devtool.ralph_session import parsed

LOGS = Path(".ralph") / "logs"
FIRST_LINES = 200  # of the newest log, for a reader that has just come
ARGUMENT = 120  # characters of a tool call's command or file


@contextmanager
def running(repo: Path, milestone: int) -> Iterator[None]:
    """Marks the loop as running until it ends. The mark is a lock, which the system drops
    however the process ends, so a killed loop leaves none. It is shared, for a second loop on
    the same milestone."""
    logs = repo / LOGS
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / f"loop-{milestone}.lock").open("w") as mark:
        fcntl.flock(mark, fcntl.LOCK_SH)
        yield


@dataclass(frozen=True)
class Loop:
    milestone: int
    log: str  # its checkout's newest session log, or "" before the first
    written: float | None  # when that log last grew, as epoch seconds


@dataclass(frozen=True)
class Said:
    log: str
    offset: int  # where the next read of `log` starts, in bytes
    entries: tuple[str, ...]


class Runs:
    """A checkout's loops. They share its logs, so two at once both show the newest."""

    def __init__(self, repo: Path):
        self.logs = repo / LOGS

    def loops(self) -> list[Loop]:
        marks = [mark for mark in self.logs.glob("loop-*.lock") if held(mark)]
        names = self._names()
        newest = names[-1] if names else ""
        written = (self.logs / newest).stat().st_mtime if newest else None
        milestones = sorted(int(mark.stem.removeprefix("loop-")) for mark in marks)
        return [Loop(milestone, newest, written) for milestone in milestones]

    def said(self, log: str, offset: int) -> Said:
        """What `log` says from `offset` on or, once it has no more, what the newest log says.
        A reader with no log yet gets the newest one's last lines."""
        names = self._names()
        if not names:
            return Said("", 0, ())
        if log not in names:  # `log` comes from a request, so only a listed name is opened
            end, lines = self._lines(names[-1], 0)
            return Said(names[-1], end, entries(lines[-FIRST_LINES:]))
        end, lines = self._lines(log, offset)
        if not lines and log != names[-1]:
            log = names[-1]
            end, lines = self._lines(log, 0)
        return Said(log, end, entries(lines))

    def _names(self) -> list[str]:
        """Oldest first: a log's name starts with when its session did."""
        return sorted(log.name for log in self.logs.glob("*.log"))

    def _lines(self, name: str, offset: int) -> tuple[int, list[str]]:
        """The whole lines from `offset` on, and where they end: the last may be half written."""
        with (self.logs / name).open("rb") as log:
            log.seek(offset)
            whole = log.read().rpartition(b"\n")[0]
        if not whole:
            return offset, []
        return offset + len(whole) + 1, whole.decode(errors="replace").split("\n")


def held(mark: Path) -> bool:
    with mark.open() as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def entries(lines: list[str]) -> tuple[str, ...]:
    """The assistant's text and its tool calls, one entry each."""
    found = []
    for event in parsed(lines):
        if event.get("type") != "assistant":
            continue
        for part in event["message"]["content"]:
            if part["type"] == "text":
                found.append(f"💬 {part['text']}")
            elif part["type"] == "tool_use":
                given = part["input"]
                argument = str(given.get("command") or given.get("file_path") or "")
                found.append(f"🔧 {part['name']} {argument[:ARGUMENT]}".rstrip())
    return tuple(found)
