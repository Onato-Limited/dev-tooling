"""The brief: the PR comment a Ralph session keeps, which says what the owner decides from."""

from dataclasses import dataclass
from itertools import pairwise

MARKER = "<!-- devtool:brief -->"
HEADINGS = ("Why this needs you", "Summary", "Changes", "Risk", "Use cases")
ORDER = ", ".join(f"`## {heading}`" for heading in HEADINGS)


@dataclass(frozen=True)
class Brief:
    sections: dict[str, str]
    problems: tuple[str, ...]


def parse(body: str) -> Brief | None:
    """Reads a comment's sections, or gives None for a comment that isn't a brief."""
    lines = body.splitlines()
    if lines[:1] != [MARKER]:
        return None
    found: dict[str, list[str]] = {}
    problems = []
    current: list[str] = []
    for line in lines[1:]:
        heading = line[3:] if line.startswith("## ") else None
        if heading not in HEADINGS:
            current.append(line)
        elif heading in found:
            problems.append(f"The brief has two `## {heading}` sections. Keep one.")
            current = []
        else:
            current = found[heading] = []
    for earlier, later in pairwise(found):
        if HEADINGS.index(earlier) > HEADINGS.index(later):
            problems.append(
                f"The brief's sections are out of order: `## {earlier}` comes before "
                f"`## {later}`. Their order is: {ORDER}."
            )
    problems += [
        f"The brief has no `## {heading}` section. Its sections are, in order: {ORDER}."
        for heading in HEADINGS
        if heading not in found
    ]
    sections = {heading: "\n".join(text).strip() for heading, text in found.items()}
    return Brief(sections, tuple(problems))
