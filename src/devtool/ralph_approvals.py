"""The Ralph loop's bookkeeping of PRs that wait for the owner's approval."""

from dataclasses import dataclass, field


@dataclass
class Approvals:
    # PR → its issue, or None for an improver PR, until approved
    awaiting: dict[int, int | None] = field(default_factory=dict)
    unapproved: list[int] = field(default_factory=list)  # PRs whose approval wait ran out
    unsettled: list[int] = field(default_factory=list)  # approved, but checks still settling
    taken: set[int] = field(default_factory=set)  # PRs taken back once approved, once each
    red_at: dict[int, float] = field(default_factory=dict)  # PR → first seen red since approval
    handed_over: list[int] = field(default_factory=list)  # improver PRs, once each

    def wait(self, pr: int, issue: int) -> None:
        self.awaiting[pr] = issue

    def hand_over(self, pr: int) -> None:
        """An improver PR waits for approval, as a session's does."""
        self.handed_over.append(pr)
        self.awaiting[pr] = None

    def is_handed_over(self, pr: int) -> bool:
        return pr in self.handed_over

    def any_waiting(self) -> bool:
        return bool(self.awaiting)

    def waiting(self) -> list[tuple[int, int | None]]:
        return list(self.awaiting.items())

    def drop(self, pr: int) -> None:
        """The PR waits no longer: merged or closed meanwhile."""
        del self.awaiting[pr]

    def approved(self, pr: int) -> None:
        """The PR is approved and its re-runs are done, so it waits no longer."""
        del self.awaiting[pr]
        self.red_at.pop(pr, None)

    def taken_back(self, pr: int) -> None:
        """The approved PR's issue went back to Todo for a resumed session to finish."""
        self.taken.add(pr)

    def was_taken_back(self, pr: int) -> bool:
        return pr in self.taken

    def forget_issue(self, issue: int) -> None:
        """The owner answered an approval wait another way and moved the issue back to Todo."""
        self.awaiting = {pr: i for pr, i in self.awaiting.items() if i != issue}

    def red_since(self, pr: int, now: float) -> float:
        """When the PR was first seen red since its approval."""
        return self.red_at.setdefault(pr, now)

    def red_again(self, pr: int, now: float) -> None:
        """A re-run started, so the PR's grace starts again."""
        self.red_at[pr] = now

    def run_out(self, approved: set[int]) -> list[int]:
        """The wait ran out: each PR is left with the owner, as before it was watched, and
        `approved` holds those the owner approved. The PRs each have a line of their own in the
        stop report."""
        for pr in self.awaiting:
            (self.unsettled if pr in approved else self.unapproved).append(pr)
        self.awaiting.clear()
        return self.unapproved + self.unsettled

    def unapproved_lines(self) -> list[str]:
        lines = []
        if sessions := [n for n in self.unapproved if n not in self.handed_over]:
            prs = ", ".join(f"PR #{n}" for n in sessions)
            lines.append(
                f"Still without your approval: {prs}. Once you approve it, move the issue back to "
                "Todo."
            )
        if improver := [n for n in self.unapproved if n in self.handed_over]:
            prs = ", ".join(f"PR #{n}" for n in improver)
            lines.append(
                f"Still without your approval: {prs}, the improver's. Once you approve it, it "
                "merges."
            )
        return lines

    def unsettled_lines(self) -> list[str]:
        lines = []
        if sessions := [n for n in self.unsettled if n not in self.handed_over]:
            prs = ", ".join(f"PR #{n}" for n in sessions)
            lines.append(
                f"Approved, but its checks hadn't settled when the wait ran out: {prs}. Move the "
                "issue back to Todo, and its session fixes or re-runs them."
            )
        if improver := [n for n in self.unsettled if n in self.handed_over]:
            prs = ", ".join(f"PR #{n}" for n in improver)
            lines.append(
                f"Approved, but its checks hadn't settled when the wait ran out: {prs}, the "
                "improver's. Once they pass, it merges."
            )
        return lines
