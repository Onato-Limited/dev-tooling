"""What the page the owner decides from reads and posts, through `gh`, as the owner."""

import json

from devtool import brief
from devtool.inbox import Pull
from devtool.ralph_github import Run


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
