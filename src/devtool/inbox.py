"""A page for what the owner is waiting to decide: a PR's brief, an Approve button and a text
field. Everything it shows and posts is on GitHub; the page holds nothing."""

import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass
from html import escape
from typing import Protocol

from devtool import brief, inbox_loops
from devtool.gh import GitHubError
from devtool.inbox_loops import Runs

HTML = "text/html; charset=utf-8"
STYLE = (
    "body{font:16px/1.5 system-ui,sans-serif;max-width:44rem;margin:auto;padding:1rem}"
    "pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:0}"
    "#state{position:sticky;top:0;margin:0;padding:.5rem 0;background:#fff}"
    "textarea{width:100%;box-sizing:border-box;font:inherit}"
    "button{font:inherit;padding:.5rem 1.5rem;margin:.5rem 0}"
)
STALE = "This form is out of date, or wasn't sent from this page. Open the page again and retry."
# [0-9]: \d takes non-ASCII digits too.
PAGE = re.compile("/([^/]+/[^/]+)/(pull|issues)/([0-9]{1,10})")
LOOP = re.compile("/([^/]+/[^/]+)/loop/([0-9]{1,10})(/said)?")
OFFSET = re.compile("[0-9]{1,15}")
PASSED = ("success", "skipped", "neutral")
BACK = '<p><a href="/">← What needs you</a></p>'
# Nothing can be decided on a PR whose checks are still going: the loop rewrites its brief once
# they finish.
RUNNING = ("queued", "in_progress", "pending", "waiting", "requested", "expected")


@dataclass(frozen=True)
class Check:
    name: str
    state: str  # as GitHub words it, lowercased: success, failure, in_progress, …
    url: str


@dataclass(frozen=True)
class Pull:
    title: str
    url: str
    brief: str | None  # the brief comment's text, if the PR has one
    checks: tuple[Check, ...] = ()


@dataclass(frozen=True)
class Listed:
    """An open PR, as the list at `/` sees it."""

    number: int
    title: str
    brief: str | None
    checks: tuple[Check, ...] = ()


@dataclass(frozen=True)
class Proposal:
    """An issue the improver proposed, with its comments as (author, text)."""

    title: str
    url: str
    body: str
    comments: tuple[tuple[str, str], ...] = ()
    state: str = "open"
    approved: bool = False  # the owner added plan-approved
    is_pull: bool = False  # a PR proposed for the owner's review, which has its own page


@dataclass(frozen=True)
class Response:
    status: int
    body: str = ""
    location: str | None = None
    kind: str = HTML


class GitHub(Protocol):
    """Each method raises `devtool.gh.GitHubError` when GitHub refuses; the page shows it."""

    def pull(self, number: int) -> Pull: ...
    def open_pulls(self) -> list[Listed]: ...
    def approve(self, number: int) -> None: ...  # the owner's approving review
    def comment(self, number: int, text: str) -> None: ...  # the owner's PR comment
    def proposal(self, number: int) -> Proposal: ...
    def open_proposals(self) -> list[tuple[int, str]]: ...  # waiting ones: (number, title)
    def accept(self, number: int) -> None: ...  # plan-approved, as the owner
    def decline(self, number: int) -> None: ...  # closed as not planned
    def comment_issue(self, number: int, text: str) -> None: ...


def document(title: str, content: str) -> str:
    head = '<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
    return (
        f"<!doctype html>\n<html><head>{head}<title>{escape(title)}</title>"
        f"<style>{STYLE}</style></head>\n<body>\n{content}\n</body></html>\n"
    )


def message(status: int, text: str) -> Response:
    return Response(status, document(text, f"<p>{escape(text)}</p>"))


class Inbox:
    """Answers the page's requests for each repo in `githubs`, `owner/name` → its GitHub, and
    for the loops of each in `runs`. `token` goes out in each form and must come back with a
    post, so another site can't post through the owner's browser."""

    def __init__(
        self, githubs: dict[str, GitHub], token: str, runs: Mapping[str, Runs] | None = None
    ):
        if not token:
            raise ValueError("the page's token is empty: a post with no token would then pass")
        self.githubs = githubs
        self.token = token
        self.runs = runs or {}

    def get(self, path: str, query: Mapping[str, str] | None = None) -> Response:
        if path == "/":
            return Response(200, self._list())
        if (loop := LOOP.fullmatch(path)) and loop[1] in self.runs:
            return self._loop(loop[1], int(loop[2]), query or {} if loop[3] else None)

        def show(github: GitHub, repo: str, kind: str, number: int) -> Response:
            if kind == "pull":
                return Response(200, self._page(github, path, number))
            proposal = github.proposal(number)
            if proposal.is_pull:
                return Response(303, location=f"/{repo}/pull/{number}")
            return Response(200, self._proposal(proposal, path, number))

        return self._answer(path, show)

    def post(self, path: str, form: dict[str, str]) -> Response:
        def act(github: GitHub, repo: str, kind: str, number: int) -> Response:
            # As bytes: compare_digest raises on a string that isn't ASCII.
            if not hmac.compare_digest(form.get("token", "").encode(), self.token.encode()):
                return message(403, STALE)
            text = form.get("comment", "").strip()
            action = form.get("action")
            if kind == "pull":
                if action == "approve":
                    github.approve(number)
                elif text:
                    github.comment(number, text)
                return Response(303, location=path)
            if github.proposal(number).is_pull:
                return Response(303, location=f"/{repo}/pull/{number}")
            if action == "approve":
                github.accept(number)
            elif action == "decline":
                github.decline(number)
            elif text:
                github.comment_issue(number, text)
            return Response(303, location=path)

        return self._answer(path, act)

    def _loop(self, repo: str, milestone: int, asked: Mapping[str, str] | None) -> Response:
        """A loop's page or, when it is asked what the loop says, the JSON that page polls."""
        if asked is None:
            content = f"{BACK}\n{inbox_loops.page(repo, milestone)}"
            return Response(200, document(inbox_loops.title(repo, milestone), content))
        offset = asked.get("offset", "0")
        if not OFFSET.fullmatch(offset):
            return message(400, "The offset isn't a number of bytes. Open the loop's page again.")
        log = asked.get("log", "")
        found = inbox_loops.said(self.runs[repo], milestone, log, int(offset))
        return Response(200, found, kind="application/json")

    def _answer(self, path: str, act) -> Response:
        found = PAGE.fullmatch(path)
        github = found and self.githubs.get(found[1])
        if not github:
            return message(
                404,
                "There is no page here. A PR's page is /<owner>/<repo>/pull/<n>, a "
                "proposal's /<owner>/<repo>/issues/<n>, and a loop's "
                "/<owner>/<repo>/loop/<milestone>.",
            )
        return self._shown(lambda: act(github, found[1], found[2], int(found[3])))

    @staticmethod
    def _shown(act) -> Response:
        try:
            return act()
        except GitHubError as error:
            return message(502, f"GitHub said no: {error}")

    def _list(self) -> str:
        sections = [self._section(repo, github) for repo, github in self.githubs.items()]
        sections = [section for section in sections if section]
        content = "\n".join(sections) if sections else "<p>Nothing needs you.</p>"
        content += f"\n{inbox_loops.section(self.runs)}"
        return document("What needs you", f"<h1>What needs you</h1>\n{content}")

    @staticmethod
    def _section(repo: str, github: GitHub) -> str:
        """A repo's waiting PRs and proposals under its name, or what GitHub said; nothing if
        none wait."""
        heading = f"<h2>{escape(repo)}</h2>"
        try:
            pulls = github.open_pulls()
            proposed = github.open_proposals()
        except GitHubError as error:
            return f"{heading}\n<p>{escape(f'GitHub said no: {error}')}</p>"
        waiting = [
            pull
            for pull in pulls
            if pull.brief
            and brief.needs_owner(pull.brief)
            and not any(check.state in RUNNING for check in pull.checks)
        ]
        items = "".join(
            f'<li><a href="/{escape(repo)}/pull/{pull.number}">{escape(pull.title)}</a>: '
            f"{escape(brief.parse(pull.brief).sections.get(brief.HEADINGS[0], ''))}</li>\n"
            for pull in waiting
        )
        items += "".join(
            f'<li><a href="/{escape(repo)}/issues/{number}">{escape(title)}</a>: '
            "proposed by the improver</li>\n"
            for number, title in proposed
        )
        return f"{heading}\n<ul>\n{items}</ul>" if items else ""

    def _page(self, github: GitHub, path: str, number: int) -> str:
        pull = github.pull(number)
        parts = [
            BACK,
            f"<h1>{escape(pull.title)}</h1>",
            f'<p><a href="{escape(pull.url)}">PR #{number} on GitHub</a></p>',
            self._checks(pull.checks),
        ]
        parsed = brief.parse(pull.brief) if pull.brief is not None else None
        if parsed is None:
            parts.append("<p>This PR has no brief.</p>")
        else:
            if pull.checks and all(c.state in PASSED for c in pull.checks):
                parts.append(
                    "<p>Every check passes now. The note below is from when the loop stopped, "
                    "so part of it may already be done.</p>"
                )
            problems = "".join(f"<li>{escape(problem)}</li>" for problem in parsed.problems)
            parts.append(f"<ul>{problems}</ul>")
            parts += [
                f"<h2>{heading}</h2>\n<pre>{escape(text)}</pre>"
                for heading, text in parsed.sections.items()
            ]
        form = self._form(path)
        parts += [
            f'{form}\n<button name="action" value="approve">Approve</button>\n</form>',
            f'{form}\n<textarea name="comment" rows="5" placeholder="Ask or answer"></textarea>\n'
            "<button>Send</button>\n</form>",
        ]
        return document(pull.title, "\n".join(parts))

    def _proposal(self, proposal: Proposal, path: str, number: int) -> str:
        parts = [
            BACK,
            f"<h1>{escape(proposal.title)}</h1>",
            f'<p><a href="{escape(proposal.url)}">Issue #{number} on GitHub</a></p>',
            f"<pre>{escape(proposal.body)}</pre>",
        ]
        parts += [
            f"<h2>{escape(who)}</h2>\n<pre>{escape(text)}</pre>" for who, text in proposal.comments
        ]
        form = self._form(path)
        if proposal.state != "open":
            parts.append("<p>This proposal is closed.</p>")
        elif proposal.approved:
            parts.append(
                "<p>It is labelled plan-approved. The loop takes it only if you added that.</p>"
            )
        else:
            parts += [
                f'{form}\n<button name="action" value="approve">'
                "Approve: the loop builds it</button>\n</form>",
                f'{form}\n<button name="action" value="decline">'
                "Decline: close it</button>\n</form>",
            ]
        parts.append(
            f'{form}\n<textarea name="comment" rows="5" placeholder="Ask or answer"></textarea>\n'
            "<button>Send</button>\n</form>"
        )
        return document(proposal.title, "\n".join(parts))

    def _form(self, path: str) -> str:
        token = f'<input type="hidden" name="token" value="{escape(self.token)}">'
        return f'<form method="post" action="{escape(path)}">\n{token}'

    @staticmethod
    def _checks(checks: tuple[Check, ...]) -> str:
        if not checks:
            return "<p>No checks have run.</p>"
        items = "".join(f"<li>{Inbox._linked(c)}: {escape(c.state)}</li>" for c in checks)
        return f'<ul class="checks">{items}</ul>'

    @staticmethod
    def _linked(check: Check) -> str:
        # Whoever posted the check chose its URL, and a `javascript:` link would run in a page
        # that approves as the owner.
        if not check.url.startswith(("https://", "http://")):
            return escape(check.name)
        return f'<a href="{escape(check.url)}">{escape(check.name)}</a>'
