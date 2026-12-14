"""The Ralph loop's bookkeeping of a red main: the PRs it blames, their fixes, and reverts."""

from collections.abc import Iterator
from dataclasses import dataclass, field


@dataclass
class RedMain:
    reverts: dict[int, tuple[int, ...]] = field(default_factory=dict)  # blamed PR → fix PRs
    fix_merged_at: dict[int, float] = field(default_factory=dict)  # fix PR → seen merged
    still_red: set[int] = field(default_factory=set)  # fix PRs main stayed red after
    fix_needs: list[str] = field(default_factory=list)  # why a fix-main session stopped
    reverted: list[str] = field(default_factory=list)  # each blamed PR, its fix, its issues
    twice: list[str] = field(default_factory=list)  # issues a second revert sent to the owner

    def owes_attention(self) -> bool:
        """Whether main is read even with no issue left: a fix may still be settling, or an
        issue reverted twice waits for the owner."""
        return bool(self.reverts or self.twice)

    def twice_halt(self) -> str | None:
        return "NEEDS_HUMAN: " + "; ".join(self.twice) if self.twice else None

    def green(self) -> None:
        """main went green after its fixes: a later red owes them nothing."""
        self.reverts, self.fix_merged_at, self.still_red, self.fix_needs = {}, {}, set(), []

    def why_stopped(self) -> list[str]:
        """Why main is still red though the loop tried to fix it."""
        return self.fix_needs + [
            f"main is still red an hour after PR #{n} merged" for n in sorted(self.still_red)
        ]

    def is_fixing(self, pr: int) -> bool:
        return pr in self.reverts

    def reverted_twice(self, issues: tuple[int, ...], check: str) -> None:
        self.twice.extend(f"#{n} was reverted twice: `{check}`" for n in issues)

    def fixing(self, pr: int, fixes: tuple[int, ...]) -> None:
        """A fix-main session opened `fixes` for the blamed PR."""
        self.reverts[pr] = fixes

    def needs(self, why: str) -> str:
        """A fix-main session stopped for the owner, for `why`."""
        self.fix_needs.append(why)
        return why

    def reverted_by(self, text: str) -> None:
        self.reverted.append(text)

    def unseen_fixes(self) -> Iterator[int]:
        """The fix PRs not yet seen merged."""
        for prs in self.reverts.values():
            yield from (n for n in prs if n not in self.fix_merged_at)

    def fix_merged(self, pr: int, now: float) -> None:
        self.fix_merged_at[pr] = now

    def settle(self, now: float, timeout: float) -> bool:
        """Whether a fix PR merged within `timeout`, so main's checks on it may not have run;
        one main is still red `timeout` after goes to `still_red`."""
        # The timeout is the deadline; a poll either side of it changes nothing.
        merged = self.fix_merged_at.items()
        self.still_red = {n for n, at in merged if now - at >= timeout}  # pragma: no mutate
        return len(self.still_red) < len(self.fix_merged_at)

    def any_still_red(self) -> bool:
        return bool(self.still_red)

    def reverted_lines(self) -> list[str]:
        if not self.reverted:
            return []
        return ["Reverted or fixed forward:", *(f"- {r}" for r in self.reverted)]
