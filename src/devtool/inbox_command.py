"""The page the owner decides from: what it reads and posts through `gh`, as the owner, and the
server it runs in, on this machine only."""

import json
import re
from collections.abc import Callable, Iterable
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from devtool import brief
from devtool.inbox import Inbox, Pull, Response, message
from devtool.ralph_github import Run

LOCALHOST = "127.0.0.1"
MAX_FORM = 65536  # bytes; a comment is far shorter
WRONG_HOST = (
    "This page isn't served under that name. Open it as localhost, or start devtool inbox with "
    "--host <name> for each other name it is reached by."
)
TOO_LONG = "That form is too long, or didn't say how long it is. Shorten the text and retry."


class GhGitHub:
    """The page's GitHub, through `gh`: what it posts is the owner's, as if made on GitHub."""

    def __init__(self, repo: str, run: Run, *, bot: str, owner: str):
        self.repo = repo
        self.run = run
        self.authors = (bot, owner)

    def pull(self, number: int) -> Pull:
        view = json.loads(self._pr("view", number, "--json", "title,url"))
        listing = ["api", "--paginate", f"repos/{self.repo}/issues/{number}/comments"]
        lines = self.run([*listing, "--jq", ".[]"], None).splitlines()
        found = brief.find([json.loads(line) for line in lines], *self.authors)
        return Pull(view["title"], view["url"], found and found["body"])

    def approve(self, number: int) -> None:
        self._pr("review", number, "--approve")

    def comment(self, number: int, text: str) -> None:
        self._pr("comment", number, "--body-file", "-", stdin=text)

    def _pr(self, action: str, number: int, *args: str, stdin: str | None = None) -> str:
        return self.run(["pr", action, str(number), "-R", self.repo, *args], stdin)


def host_name(host: str) -> str:
    return re.sub(":[0-9]*$", "", host).casefold()


def handler(inbox: Inbox, hosts: Iterable[str]) -> type[BaseHTTPRequestHandler]:
    """Requests are answered only under a name the page is known by. Without that, a site whose
    name is rebound to this machine could read the page's token and post as the owner."""
    names = {"localhost", LOCALHOST, *map(host_name, hosts)}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._answer(inbox.get)

        def do_POST(self) -> None:
            def post(path: str) -> Response:
                length = self.headers.get("Content-Length", "")
                if not re.fullmatch("[0-9]{1,6}", length) or int(length) > MAX_FORM:
                    return message(413, TOO_LONG)
                sent = self.rfile.read(int(length)).decode("utf-8", "replace")
                fields = parse_qs(sent, keep_blank_values=True)
                return inbox.post(path, {name: values[-1] for name, values in fields.items()})

            self._answer(post)

        def _answer(self, act: Callable[[str], Response]) -> None:
            name = host_name(self.headers.get("Host", ""))
            answer = act(self.path.partition("?")[0]) if name in names else message(403, WRONG_HOST)
            body = answer.body.encode()
            self.send_response(answer.status)
            if answer.location:
                self.send_header("Location", answer.location)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def server(inbox: Inbox, port: int, hosts: Iterable[str]) -> ThreadingHTTPServer:
    """Bound to this machine only: the page has no login, so whoever reaches it is the owner."""
    return ThreadingHTTPServer((LOCALHOST, port), handler(inbox, hosts))


def forever(serving: ThreadingHTTPServer) -> None:
    with suppress(KeyboardInterrupt):  # Ctrl-C is how it is stopped
        serving.serve_forever()
