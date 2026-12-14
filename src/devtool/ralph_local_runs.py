"""The Ralph loop's bookkeeping of local-ci runs, in local mode."""

from dataclasses import dataclass, field


@dataclass
class LocalRuns:
    last_run: dict[int, tuple[str, float]] = field(default_factory=dict)  # PR → head, when
    sent_back: dict[int, str] = field(default_factory=dict)  # PR → the failed head sent back

    def due(self, pr: int, head: str, full: bool, now: float, every: float) -> bool:
        """Whether the PR's head is due a run: any head not yet run, and a green one's merge
        step again `every` seconds. A full run that posted no results said why, so a build
        isn't repeated for it."""
        last = self.last_run.get(pr)
        if last is None or last[0] != head:
            return True
        return not full and now - last[1] >= every

    def ran(self, pr: int, head: str, now: float) -> None:
        self.last_run[pr] = (head, now)

    def send_back(self, pr: int, head: str) -> None:
        self.sent_back[pr] = head

    def was_sent_back(self, pr: int, head: str) -> bool:
        """Whether the PR went back to its session already at this failed head."""
        return self.sent_back.get(pr) == head
