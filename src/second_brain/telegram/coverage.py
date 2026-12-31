"""Keep observed positions separate from ranges the adapter has reconciled."""

from dataclasses import dataclass, replace
from datetime import datetime


@dataclass(frozen=True)
class VerifiedSnapshot:
    """Bounds around the final active difference request at a known position."""

    requested_at: datetime
    received_at: datetime
    position: int

    def __post_init__(self) -> None:
        if (
            self.requested_at.utcoffset() is None or self.received_at.utcoffset() is None
            or self.requested_at > self.received_at or self.position < 1
        ):
            raise ValueError("Invalid source verification snapshot")


@dataclass(frozen=True, order=True)
class VerifiedRange:
    """Half-open range (after, through] from one completed adapter reconciliation."""

    after: int
    through: int

    def __post_init__(self) -> None:
        if not 0 <= self.after < self.through <= 2**63 - 1:
            raise ValueError("Invalid verified range")


@dataclass(frozen=True)
class Coverage:
    through: int
    highest_seen: int
    verified_later: tuple[VerifiedRange, ...] = ()

    def __post_init__(self) -> None:
        if not 0 <= self.through <= self.highest_seen <= 2**63 - 1:
            raise ValueError("Invalid coverage positions")
        previous = self.through
        for span in self.verified_later:
            if span.after <= previous or span.through > self.highest_seen:
                raise ValueError("Later ranges must be disjoint, ordered and beyond the frontier")
            previous = span.through

    @property
    def gap(self) -> tuple[int, int] | None:
        if self.highest_seen == self.through:
            return None
        return (
            self.through,
            self.verified_later[0].after if self.verified_later else self.highest_seen,
        )

    def observe(self, position: int) -> "Coverage":
        if not 0 <= position <= 2**63 - 1:
            raise ValueError("Invalid observed position")
        return replace(self, highest_seen=max(self.highest_seen, position))

    def before(self, position: int) -> "Coverage":
        """Keep the proof before an unsettled update, including any earlier islands."""
        ceiling = max(0, position - 1)
        earlier = tuple(
            VerifiedRange(span.after, min(span.through, ceiling))
            for span in self.verified_later if span.after < ceiling
        )
        return Coverage(min(self.through, ceiling), self.highest_seen, earlier)

    def reconcile(self, span: VerifiedRange) -> "Coverage":
        frontier = self.through
        pending: list[VerifiedRange] = []
        for verified in sorted((*self.verified_later, span)):
            if verified.after <= frontier:
                frontier = max(frontier, verified.through)
            elif pending and verified.after <= pending[-1].through:
                previous = pending.pop()
                pending.append(VerifiedRange(previous.after, max(previous.through, verified.through)))
            else:
                pending.append(verified)
        return Coverage(frontier, max(self.highest_seen, span.through), tuple(pending))
