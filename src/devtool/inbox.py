"""A page for what the owner is waiting to decide: a PR's brief, an Approve button and a text
field. Everything it shows and posts is on GitHub; the page holds nothing."""

import hmac
import re
from dataclasses import dataclass
from html import escape
from typing import Protocol

from devtool import brief
from devtool.ralph import GitHubError

STYLE = (
    "body{font:16px/1.5 system-ui,sans-serif;max-width:44rem;margin:auto;padding:1rem}"
    "pre{white-space:pre-wrap;font:inherit;margin:0}"
    "textarea{width:100%;box-sizing:border-box;font:inherit}"
    "button{font:inherit;padding:.5rem 1.5rem;margin:.5rem 0}"
)
STALE = "This form is out of date, or wasn't sent from this page. Open the page again and retry."


@dataclass(frozen=True)
class Pull:
    title: str
    url: str
    brief: str | None  # the brief comment's text, if the PR has one


@dataclass(frozen=True)
class Response:
    status: int
    body: str = ""
    location: str | None = None


class GitHub(Protocol):
    """Each method raises `devtool.ralph.GitHubError` when GitHub refuses; the page shows it."""

    def pull(self, number: int) -> Pull: ...
    def approve(self, number: int) -> None: ...  # the owner's approving review
    def comment(self, number: int, text: str) -> None: ...  # the owner's PR comment


def document(title: str, content: str) -> str:
    head = '<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
    return (
        f"<!doctype html>\n<html><head>{head}<title>{escape(title)}</title>"
        f"<style>{STYLE}</style></head>\n<body>\n{content}\n</body></html>\n"
    )


def message(status: int, text: str) -> Response:
    return Response(status, document(text, f"<p>{escape(text)}</p>"))


class Inbox:
    """Answers the page's requests for one repo, `owner/name`. `token` goes out in each form
    and must come back with a post, so another site can't post through the owner's browser."""

    def __init__(self, repo: str, github: GitHub, token: str):
        if not token:
            raise ValueError("the page's token is empty: a post with no token would then pass")
        self.github = github
        self.token = token
        self.path = re.compile(rf"/{re.escape(repo)}/pull/([0-9]{{1,10}})")

    def get(self, path: str) -> Response:
        return self._answer(path, lambda number: Response(200, self._page(path, number)))

    def post(self, path: str, form: dict[str, str]) -> Response:
        def act(number: int) -> Response:
            # As bytes: compare_digest raises on a string that isn't ASCII.
            if not hmac.compare_digest(form.get("token", "").encode(), self.token.encode()):
                return message(403, STALE)
            text = form.get("comment", "").strip()
            if form.get("action") == "approve":
                self.github.approve(number)
            elif text:
                self.github.comment(number, text)
            return Response(303, location=path)

        return self._answer(path, act)

    def _answer(self, path: str, act) -> Response:
        found = self.path.fullmatch(path)
        if not found:
            return message(404, "There is no page here. A PR's page is /<owner>/<repo>/pull/<n>.")
        try:
            return act(int(found[1]))
        except GitHubError as error:
            return message(502, f"GitHub said no: {error}")

    def _page(self, path: str, number: int) -> str:
        pull = self.github.pull(number)
        parts = [
            f"<h1>{escape(pull.title)}</h1>",
            f'<p><a href="{escape(pull.url)}">PR #{number} on GitHub</a></p>',
        ]
        parsed = brief.parse(pull.brief) if pull.brief is not None else None
        if parsed is None:
            parts.append("<p>This PR has no brief.</p>")
        else:
            problems = "".join(f"<li>{escape(problem)}</li>" for problem in parsed.problems)
            parts.append(f"<ul>{problems}</ul>")
            parts += [
                f"<h2>{heading}</h2>\n<pre>{escape(text)}</pre>"
                for heading, text in parsed.sections.items()
            ]
        token = f'<input type="hidden" name="token" value="{escape(self.token)}">'
        form = f'<form method="post" action="{escape(path)}">\n{token}'
        parts += [
            f'{form}\n<button name="action" value="approve">Approve</button>\n</form>',
            f'{form}\n<textarea name="comment" rows="5" placeholder="Ask or answer"></textarea>\n'
            "<button>Send</button>\n</form>",
        ]
        return document(pull.title, "\n".join(parts))
