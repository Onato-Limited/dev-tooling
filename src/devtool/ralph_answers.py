"""The Ralph loop's bookkeeping of PRs that wait for the owner's answer."""

from dataclasses import dataclass, field


@dataclass
class Answers:
    asked: dict[int, int] = field(default_factory=dict)  # PR → its issue, until answered
    # PR → its issue, for each open PR of an issue In review, whatever run stopped it; checked
    # for the owner's comment each pass, but not waited on.
    watched: dict[int, int] = field(default_factory=dict)
    answered: set[int] = field(default_factory=set)  # the owner's comments, once each
    unanswered: list[int] = field(default_factory=list)  # PRs whose answer wait ran out

    def ask(self, prs: tuple[int, ...], issue: int) -> None:
        self.asked.update(dict.fromkeys(prs, issue))

    def watch(self, prs: dict[int, int]) -> None:
        """The open PRs of the issues In review, an earlier run's included."""
        self.watched = prs

    def keep_in_review(self, in_review: set[int]) -> None:
        """Whatever moved a card out of In review, the owner by hand included, its PRs no longer
        wait for an answer."""
        self.asked = {pr: n for pr, n in self.asked.items() if n in in_review}

    def forget_issue(self, issue: int) -> None:
        """The issue has left In review, so none of its PRs waits for the owner's answer."""
        self.asked = {pr: i for pr, i in self.asked.items() if i != issue}

    def any_asked(self) -> bool:
        return bool(self.asked)

    def candidates(self) -> dict[int, int]:
        """Each PR that may hold the owner's answer → its issue."""
        return {**self.watched, **self.asked}

    def first_time(self, comment: int) -> bool:
        """Whether the owner's comment is new, so it is answered once."""
        if comment in self.answered:
            return False
        self.answered.add(comment)
        return True

    def run_out(self, told: list[int]) -> None:
        """The wait ran out. Each PR still asked is reported unanswered, but for those `told`
        reports already."""
        self.unanswered += [pr for pr in self.asked if pr not in told]
        self.asked.clear()

    def unanswered_lines(self) -> list[str]:
        if not self.unanswered:
            return []
        prs = ", ".join(f"PR #{n}" for n in self.unanswered)
        return [
            f"Still without your answer: {prs}. Comment on it, and the loop's next start resumes "
            "its session."
        ]
