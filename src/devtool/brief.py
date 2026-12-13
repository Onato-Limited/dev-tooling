"""The brief: the PR comment a Ralph session keeps, which says what the owner decides from."""

from dataclasses import dataclass
from itertools import pairwise

MARKER = "<!-- devtool:brief -->"
HEADINGS = ("Why this needs you", "Summary", "Changes", "Risk", "Use cases")
ORDER = ", ".join(f"`## {heading}`" for heading in HEADINGS)
NOTHING_YET = "Nothing yet."  # the why of a brief that doesn't need the owner
# On the line after MARKER, outside every section, so the inbox never shows it and any why the
# loop writes drops it: the owner is needed only until the PR's checks pass.
UNTIL_GREEN = "<!-- devtool:until-green -->"


def needs_owner(body: str) -> bool:
    """Whether a brief says the owner is needed. One with no why section counts, so a brief
    written wrongly is still seen."""
    why = parse(body).sections.get(HEADINGS[0])
    return why is None or why.rstrip(".").casefold() != NOTHING_YET.rstrip(".").casefold()


def has_mark(body: str) -> bool:
    """Whether a brief carries UNTIL_GREEN; its lines are read as `parse` reads the marker."""
    return [line.rstrip() for line in body.splitlines()[:2]] == [MARKER, UNTIL_GREEN]


def until_green(body: str) -> bool:
    """Whether a brief needs the owner only until its PR's checks pass."""
    return has_mark(body) and needs_owner(body)


def marked(body: str, mark: bool) -> str:
    """A brief's text with UNTIL_GREEN on its second line, or without it."""
    first, _, rest = body.partition("\n")
    if has_mark(body):
        rest = rest.partition("\n")[2]
    return f"{first}\n{UNTIL_GREEN}\n{rest}" if mark else f"{first}\n{rest}"


@dataclass(frozen=True)
class Brief:
    sections: dict[str, str]
    problems: tuple[str, ...]


def parse(body: str) -> Brief | None:
    """Reads a comment's sections, or gives None for a comment that isn't a brief."""
    lines = body.splitlines()
    if [line.rstrip() for line in lines[:1]] != [MARKER]:
        return None
    found: dict[str, list[str]] = {}
    problems = []
    current: list[str] = []
    for line in lines[1:]:
        heading = line[3:].rstrip() if line.startswith("## ") else None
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


def with_why(body: str | None, reason: str) -> str:
    """A brief's text with `reason` as why the owner is needed; `body` is the brief so far."""
    sections = {} if body is None else parse(body).sections
    sections = {**sections, HEADINGS[0]: reason}
    parts = [f"## {heading}\n{sections[heading]}\n" for heading in HEADINGS if heading in sections]
    return f"{MARKER}\n" + "\n".join(parts)


def by(comment: dict, *logins: str) -> bool:
    """Whether one of these wrote the comment. GitHub matches logins in any case, and a
    deleted account's comment has no author."""
    author = (comment["user"] or {}).get("login", "")
    return author.casefold() in {login.casefold() for login in logins}


def is_brief(comment: dict, *logins: str) -> bool:
    """Anyone can comment on a public repo's PR, so a brief counts only from these logins: the
    app's bot and the owner."""
    return by(comment, *logins) and parse(comment["body"]) is not None


def find(comments: list[dict], *logins: str) -> dict | None:
    """A PR's brief among its comments, as GitHub's REST API lists them."""
    return next((c for c in comments if is_brief(c, *logins)), None)
