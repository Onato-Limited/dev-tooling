"""local-ci's way to GitHub: what it reads of a PR, and what it posts and merges."""

import json
import os
import re
import subprocess
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from devtool import gh, main_audit, merge_when_green, pr_create, required_checks, review_threads
from devtool.local_ci import posted_rows
from devtool.local_ci_review import OffTheDiff
from devtool.merge_decision import PullRequest as MergeView
from devtool.merge_when_green import GitHubError
from devtool.ralph_config import ConfigError
from devtool.ralph_token import TokenError

LOCAL_CI = "devtool local-ci"


MERGE_VIEW_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{ {merge_when_green.PR_FIELDS} }}
  }}
}}
"""


@dataclass(frozen=True)
class PullRequest:
    number: int
    repo: str
    head: str
    base: str
    author: str
    title: str
    body: str


class Forge(Protocol):
    def pull(self, number: int) -> PullRequest: ...
    def viewer(self) -> str | None: ...
    def fetch(self, repository: str, path: str, ref: str) -> str: ...
    def query(self, text: str, variables: dict) -> dict: ...
    def reviews(self, repository: str, number: int) -> list[dict]: ...
    def labels(self, repository: str, number: int) -> list[str]: ...
    def merged_pr(self, sha: str) -> tuple[int, str] | None: ...
    def pr_numbers(self, sha: str) -> set[int]: ...
    def posted_results(
        self, repository: str, number: int, head: str, login: str
    ) -> list[tuple[str, str]] | None: ...
    def merge_view(self, repository: str, number: int) -> MergeView: ...
    def merge(self, repository: str, number: int, title: str, body: str, sha: str) -> str: ...
    def update_branch(self, repository: str, number: int, sha: str) -> None: ...
    def parents(self, repository: str, sha: str) -> int: ...
    def commit_comment(self, repository: str, sha: str, body: str) -> None: ...
    def raise_alarm(self, repository: str, alarm: str) -> None: ...
    def ready_to_comment(self) -> None: ...
    def comment(self, repository: str, number: int, body: str) -> None: ...
    def inline_comment(
        self, repository: str, number: int, commit: str, path: str, line: int, body: str
    ) -> None: ...
    def file_comment(
        self, repository: str, number: int, commit: str, path: str, body: str
    ) -> None: ...


@dataclass
class GhForge:
    """GitHub through `gh`: reads with the token of whoever runs local-ci, the results comment
    with the project's app's."""

    run: Callable = subprocess.run
    urlopen: Callable = urllib.request.urlopen
    root: Path | None = None  # the caller's checkout, holding .ralph/config; else git finds it
    sleep: Callable[[float], None] = time.sleep

    @property
    def _gh(self) -> gh.Run:
        return gh.runner(self.run, self.sleep)

    def _as_app(self) -> gh.Run:
        return gh.runner(self.run, self.sleep, token=self.app_token())

    def pull(self, number: int) -> PullRequest:
        fields = "number,headRefOid,baseRefName,author,title,body"
        found = json.loads(self._gh(["pr", "view", str(number), "--json", fields]))
        return PullRequest(
            found["number"],
            self._repository(),
            found["headRefOid"],
            found["baseRefName"],
            found["author"]["login"],
            found["title"],
            found["body"],
        )

    def _repository(self) -> str:
        return self._gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]).strip()

    def viewer(self) -> str | None:
        """Who is running local-ci. None in a Ralph session, which acts as the app: GitHub
        refuses `user` to an installation token."""
        if os.environ.get("RALPH_TOKEN_FILE"):
            return None
        return self._gh(["api", "user", "-q", ".login"]).strip()

    def fetch(self, repository: str, path: str, ref: str) -> str:
        return required_checks.gh_fetch(repository, path, ref, self.run, self.sleep)

    def query(self, text: str, variables: dict) -> dict:
        return review_threads.gh_graphql(text, variables, self.run, self.sleep)

    def reviews(self, repository: str, number: int) -> list[dict]:
        return gh.paginate(self._gh, f"repos/{repository}/pulls/{number}/reviews")

    def app_token(self) -> str:
        """A fresh token for the project's app: each is minted, as Tokens does."""
        try:
            root = self.root or pr_create.repo_root(LOCAL_CI)
            return pr_create.app_token(root, LOCAL_CI, self.run, self.urlopen)
        except (ConfigError, TokenError) as error:
            raise GitHubError(str(error)) from error
        except OSError as error:  # no `security` or `openssl` to run
            raise GitHubError(
                f"{LOCAL_CI} can't get the app's token: {error}. The app's key is read from the "
                "macOS login keychain with `security` and signed with `openssl`: both must be on "
                "the PATH."
            ) from error

    def ready_to_comment(self) -> None:
        """Mints a token, so a run that couldn't post its results stops before any check."""
        self.app_token()

    def _review_comment(self, repository: str, number: int, fields: list[str]) -> None:
        self._as_app()(["api", f"repos/{repository}/pulls/{number}/comments", *fields])

    def inline_comment(
        self, repository: str, number: int, commit: str, path: str, line: int, body: str
    ) -> None:
        fields = ["-f", f"commit_id={commit}", "-f", f"path={path}", "-F", f"line={line}"]
        try:
            self._review_comment(
                repository, number, [*fields, "-f", "side=RIGHT", "-f", f"body={body}"]
            )
        except GitHubError as error:
            # GitHub's answer for a line that isn't an added or context line of the diff.
            if "(HTTP 422)" in error.said:
                raise OffTheDiff(str(error)) from error
            raise

    def file_comment(self, repository: str, number: int, commit: str, path: str, body: str) -> None:
        fields = ["-f", f"commit_id={commit}", "-f", f"path={path}", "-f", "subject_type=file"]
        self._review_comment(repository, number, [*fields, "-f", f"body={body}"])

    def comment(self, repository: str, number: int, body: str) -> None:
        path = f"repos/{repository}/issues/{number}/comments"
        self._as_app()(["api", path, "-f", f"body={body}"])

    def labels(self, repository: str, number: int) -> list[str]:
        path = f"repos/{repository}/issues/{number}/labels"
        return [label["name"] for label in gh.paginate(self._gh, path)]

    def merged_pr(self, sha: str) -> tuple[int, str] | None:
        """The PR that merged as `sha` (or a commit it starts) and the commit's full sha. A PR
        that merged as another commit doesn't count: a rebase merge lists the PR on each of its
        commits."""
        repo = self._repository()
        for pr in json.loads(self._gh(["api", f"repos/{repo}/commits/{sha}/pulls"])):
            merged = pr["merge_commit_sha"]
            if merged and merged.startswith(sha):
                return pr["number"], merged
        return None

    def pr_numbers(self, sha: str) -> set[int]:
        """Every PR GitHub lists `sha` in."""
        repo = self._repository()
        found = self._gh(["api", f"repos/{repo}/commits/{sha}/pulls", "--jq", ".[].number"])
        return {int(number) for number in found.split()}

    def posted_results(
        self, repository: str, number: int, head: str, login: str
    ) -> list[tuple[str, str]] | None:
        """The rows of `login`'s newest results comment at `head`; None if there is none."""
        path = f"repos/{repository}/issues/{number}/comments"
        return posted_rows(gh.paginate(self._gh, path), head, login)

    def merge_view(self, repository: str, number: int) -> MergeView:
        owner, name = re.fullmatch(r"([^/]+)/([^/]+)", repository).groups()
        variables = {"owner": owner, "name": name, "number": number}
        node = self.query(MERGE_VIEW_QUERY, variables)["repository"]["pullRequest"]

        def rest(method: str, path: str) -> dict:  # a snapshot only reads
            return gh.rest(self._gh, method, path)

        return merge_when_green.snapshot(repository, node, self.query, rest)

    def merge(self, repository: str, number: int, title: str, body: str, sha: str) -> str:
        fields = {"merge_method": "squash", "commit_title": title, "commit_message": body}
        path = f"repos/{repository}/pulls/{number}/merge"
        return gh.rest(self._as_app(), "PUT", path, fields | {"sha": sha})["sha"]

    def update_branch(self, repository: str, number: int, sha: str) -> None:
        path = f"repos/{repository}/pulls/{number}/update-branch"
        gh.rest(self._as_app(), "PUT", path, {"expected_head_sha": sha})

    def parents(self, repository: str, sha: str) -> int:
        return int(
            self._gh(["api", f"repos/{repository}/commits/{sha}", "--jq", ".parents | length"])
        )

    def commit_comment(self, repository: str, sha: str, body: str) -> None:
        path = f"repos/{repository}/commits/{sha}/comments"
        gh.rest(self._as_app(), "POST", path, {"body": body})

    def raise_alarm(self, repository: str, alarm: str) -> None:
        def rest(method: str, path: str, fields: dict | None = None) -> dict:
            return gh.rest(self._as_app(), method, path, fields)

        print(main_audit.raise_alarm(repository, alarm, self.viewer(), rest, main_audit.AUDIT))
