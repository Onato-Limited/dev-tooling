"""Serve the page the owner decides from, on this machine only: a PR's brief, with Approve and
a text field that post through `gh`, as the owner."""

import argparse
import functools
import json
import re
import secrets
import subprocess
import sys
from collections.abc import Callable, Iterable
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TextIO
from urllib.parse import parse_qs

from devtool import brief
from devtool.gh import GitHubError, Run, paginate, runner
from devtool.inbox import Check, Inbox, Listed, Proposal, Pull, Response, message
from devtool.pr_create import app_settings, repo_root
from devtool.ralph_config import ConfigError
from devtool.ralph_github import PLAN_APPROVED, PROPOSAL
from devtool.ralph_runs import Runs
from devtool.ralph_wiring import approver

WHO = "devtool inbox"
LOCALHOST = "127.0.0.1"
MAX_FORM = 65536  # bytes; a comment is far shorter
WRONG_HOST = (
    "This page isn't served under that name. Open it as localhost, or start devtool inbox with "
    "--host <name> for each other name it is reached by."
)
TOO_LONG = "That form is too long, or didn't say how long it is. Shorten the text and retry."


# The 100 most recently updated open PRs, each with its first 100 comments (the brief is
# posted early in a PR's life) and its head's checks.
OPEN_PULLS = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number title
        comments(first: 100) { nodes { body author { __typename login } } }
        commits(last: 1) { nodes { commit {
          statusCheckRollup { contexts(first: 100) { nodes {
            __typename
            ... on CheckRun { name status conclusion startedAt detailsUrl }
            ... on StatusContext { context state targetUrl }
          } } }
        } } }
      }
    }
  }
}
"""


def rest_comment(comment: dict) -> dict:
    """A GraphQL comment as the REST API gives it, which `brief.find` reads. GraphQL names an
    app by its slug alone, where REST, and the brief rule, name it `<slug>[bot]`."""
    author = comment["author"]
    if author is None:  # a deleted account
        return {"body": comment["body"], "user": None}
    suffix = "[bot]" if author["__typename"] == "Bot" else ""
    return {"body": comment["body"], "user": {"login": author["login"] + suffix}}


def check(entry: dict) -> Check:
    """A check run, or a commit status from an older integration, from `statusCheckRollup`."""
    if entry["__typename"] == "StatusContext":
        return Check(entry["context"], entry["state"].lower(), entry["targetUrl"] or "")
    state = entry["conclusion"] or entry["status"]
    return Check(entry["name"], state.lower(), entry["detailsUrl"] or "")


def newest(rollup: list[dict]) -> tuple[Check, ...]:
    """Each check once, at the entry that started last: the rollup keeps every run made for the
    head commit, superseded ones included. GitHub may still block a merge on an older failed
    run that a newer one hides, which this list doesn't show."""
    latest: dict[str, tuple[str, Check]] = {}
    for entry in rollup:
        found = check(entry)
        started = entry.get("startedAt") or ""
        if found.name not in latest or started >= latest[found.name][0]:
            latest[found.name] = (started, found)
    return tuple(found for _, found in latest.values())


class GhGitHub:
    """The page's GitHub, through `gh`: what it posts is the owner's, as if made on GitHub."""

    def __init__(self, repo: str, run: Run, *, bot: str, owner: str):
        self.repo = repo
        self.run = run
        self.authors = (bot, owner)

    def pull(self, number: int) -> Pull:
        view = json.loads(self._pr("view", number, "--json", "title,url,statusCheckRollup"))
        comments = paginate(self.run, f"repos/{self.repo}/issues/{number}/comments")
        found = brief.find(comments, *self.authors)
        checks = newest(view["statusCheckRollup"])
        return Pull(view["title"], view["url"], found and found["body"], checks)

    def open_pulls(self) -> list[Listed]:
        owner, name = self.repo.split("/")
        args = ["api", "graphql", "-f", f"query={OPEN_PULLS}", "-f", f"owner={owner}"]
        args += ["-f", f"name={name}", "--jq", ".data.repository.pullRequests.nodes"]
        listed = []
        for pull in json.loads(self.run(args, None)):
            comments = [rest_comment(c) for c in pull["comments"]["nodes"]]
            found = brief.find(comments, *self.authors)
            rollup = pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
            checks = newest(rollup["contexts"]["nodes"]) if rollup else ()
            listed.append(Listed(pull["number"], pull["title"], found and found["body"], checks))
        return listed

    def approve(self, number: int) -> None:
        self._pr("review", number, "--approve")

    def comment(self, number: int, text: str) -> None:
        self._pr("comment", number, "--body-file", "-", stdin=text)

    def proposal(self, number: int) -> Proposal:
        issue = json.loads(self.run(["api", f"repos/{self.repo}/issues/{number}"]))
        comments = paginate(self.run, f"repos/{self.repo}/issues/{number}/comments")
        return Proposal(
            issue["title"],
            issue["html_url"],
            issue["body"] or "",
            tuple(((c["user"] or {}).get("login", "ghost"), c["body"]) for c in comments),
            state=issue["state"],
            approved=PLAN_APPROVED in labels(issue),
            is_pull="pull_request" in issue,
        )

    def open_proposals(self) -> list[tuple[int, str]]:
        path = f"repos/{self.repo}/issues?labels={PROPOSAL}&state=open&per_page=100"
        return [
            (issue["number"], issue["title"])
            for issue in paginate(self.run, path)
            if "pull_request" not in issue and PLAN_APPROVED not in labels(issue)
        ]

    def accept(self, number: int) -> None:
        self._issue("edit", number, "--add-label", PLAN_APPROVED)

    def decline(self, number: int) -> None:
        self._issue("close", number, "--reason", "not planned")

    def comment_issue(self, number: int, text: str) -> None:
        self._issue("comment", number, "--body-file", "-", stdin=text)

    def _pr(self, action: str, number: int, *args: str, stdin: str | None = None) -> str:
        return self.run(["pr", action, str(number), "-R", self.repo, *args], stdin)

    def _issue(self, action: str, number: int, *args: str, stdin: str | None = None) -> str:
        return self.run(["issue", action, str(number), "-R", self.repo, *args], stdin)


def labels(issue: dict) -> set[str]:
    return {label["name"] for label in issue["labels"]}


def fields(text: str) -> dict[str, str]:
    """A form's or a query's fields, each with the last value it was given."""
    return {name: values[-1] for name, values in parse_qs(text, keep_blank_values=True).items()}


def host_name(host: str) -> str:
    return re.sub(":[0-9]*$", "", host).casefold()


def handler(inbox: Inbox, hosts: Iterable[str]) -> type[BaseHTTPRequestHandler]:
    """Requests are answered only under a name the page is known by. Without that, a site whose
    name is rebound to this machine could read the page's token and post as the owner."""
    names = {"localhost", LOCALHOST, *map(host_name, hosts)}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._answer(lambda path: inbox.get(path, fields(self.path.partition("?")[2])))

        def do_POST(self) -> None:
            def post(path: str) -> Response:
                length = self.headers.get("Content-Length", "")  # pragma: no mutate  (in any case)
                if not re.fullmatch("[0-9]{1,6}", length) or int(length) > MAX_FORM:
                    return message(413, TOO_LONG)
                sent = self.rfile.read(int(length)).decode(errors="replace")
                return inbox.post(path, fields(sent))

            self._answer(post)

        def _answer(self, act: Callable[[str], Response]) -> None:
            name = host_name(self.headers.get("Host", ""))  # pragma: no mutate  (in any case)
            answer = act(self.path.partition("?")[0]) if name in names else message(403, WRONG_HOST)
            body = answer.body.encode()
            self.send_response(answer.status)
            if answer.location:
                self.send_header("Location", answer.location)
            self.send_header("Content-Type", answer.kind)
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


def port_number(text: str) -> int:
    number = int(text)
    if not 0 <= number <= 65535:
        raise argparse.ArgumentTypeError(f"{text} is not a port: give one from 0 to 65535")
    return number


def main(
    argv: list[str],
    stdin: TextIO = sys.stdin,
    *,
    gh_at: Callable[[Path], Run] | None = None,
    root: Path | None = None,
    serve: Callable[[ThreadingHTTPServer], None] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog=WHO, description=__doc__)
    parser.add_argument(
        "checkouts",
        nargs="*",
        type=Path,
        help="each repo's checkout to serve, with its .ralph/config (this checkout)",
    )
    parser.add_argument(
        "--port", type=port_number, default=8377, help="the port on 127.0.0.1 (8377)"
    )
    parser.add_argument(
        "--host",
        action="append",
        default=[],
        help="another name the page is reached by, such as this machine's name on your private "
        "network; repeat for more",
    )
    args = parser.parse_args(argv)
    gh_at = gh_at or (lambda checkout: runner(functools.partial(subprocess.run, cwd=checkout)))
    try:
        named = {}  # repo → its gh, and its app's bot
        runs = {}  # repo → its checkout's loops
        for checkout in args.checkouts or [root or repo_root(WHO)]:
            settings = app_settings(checkout / ".ralph" / "config", WHO)
            gh = gh_at(checkout)  # `gh repo view` names the repo of the directory it runs in
            view = ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
            repo = gh(view, None)  # pragma: no mutate  (a runner's stdin is None unless given)
            named[repo.strip()] = (gh, f"{settings['app_slug']}[bot]")
            runs[repo.strip()] = Runs(checkout)
        owner = approver(next(iter(named.values()))[0])
        githubs = {
            repo: GhGitHub(repo, gh, bot=bot, owner=owner) for repo, (gh, bot) in named.items()
        }
    except ConfigError as error:
        print(error)
        return 1
    except (GitHubError, OSError) as error:
        print(f"{WHO} can't start: {error}")
        return 1
    try:
        token = secrets.token_urlsafe(32)  # pragma: no mutate  (None is 32 bytes too)
        serving = server(Inbox(githubs, token, runs), args.port, args.host)
    except OSError as error:
        print(f"{WHO} can't start: port {args.port} can't be used ({error}). Pass --port <other>.")
        return 1
    with serving:
        port = serving.server_address[1]
        print(f"{WHO}: what needs you is http://{LOCALHOST}:{port}/")
        for repo in githubs:
            print(f"{WHO}: a PR's page is http://{LOCALHOST}:{port}/{repo}/pull/<number>")
        sys.stdout.flush()
        (serve or forever)(serving)
    return 0
