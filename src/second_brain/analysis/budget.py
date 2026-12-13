"""Reserve provider tokens before calls, with a daily allowance for manual captures."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from second_brain.db import Base


class AnalysisBudget(Base):
    __tablename__ = "analysis_budget"
    __table_args__ = (CheckConstraint("background >= 0 AND total >= background", name="analysis_budget_totals"),)

    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("owners.workspace_id"), primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    total: Mapped[int] = mapped_column(BigInteger)
    background: Mapped[int] = mapped_column(BigInteger)


@dataclass(frozen=True)
class Reservation:
    workspace_id: UUID
    day: date
    tokens: int
    background: bool
    warn: bool


def remaining(
    db: Session, workspace_id: UUID, day: date, *, limit: int, background: bool,
) -> int:
    usage = db.get(AnalysisBudget, (workspace_id, day))
    available = limit - (usage.total if usage is not None else 0)
    if background:
        available = min(available, limit * 4 // 5 - (usage.background if usage is not None else 0))
    return max(0, available)


def reserve(
    db: Session, workspace_id: UUID, day: date, *, tokens: int, limit: int, background: bool,
) -> Reservation | None:
    if tokens < 1:
        raise ValueError("Invalid analysis reservation")
    background_tokens = tokens if background else 0
    background_limit = limit * 4 // 5
    if tokens > limit or background_tokens > background_limit:
        return None
    db.execute(insert(AnalysisBudget).values(
        workspace_id=workspace_id, day=day, total=0, background=0,
    ).on_conflict_do_nothing(index_elements=["workspace_id", "day"])).close()
    query = update(AnalysisBudget).where(
        AnalysisBudget.workspace_id == workspace_id, AnalysisBudget.day == day,
        AnalysisBudget.total + tokens <= limit,
    )
    if background:
        query = query.where(AnalysisBudget.background + tokens <= background_limit)
    total = db.scalar(query.values(
        total=AnalysisBudget.total + tokens, background=AnalysisBudget.background + background_tokens,
    ).returning(AnalysisBudget.total))
    if total is None:
        return None
    return Reservation(workspace_id, day, tokens, background, total - tokens < background_limit <= total)


def record_usage(db: Session, reservation: Reservation, used_tokens: int) -> None:
    correction = used_tokens - reservation.tokens
    db.execute(update(AnalysisBudget).where(
        AnalysisBudget.workspace_id == reservation.workspace_id, AnalysisBudget.day == reservation.day,
    ).values(
        total=AnalysisBudget.total + correction,
        background=AnalysisBudget.background + (correction if reservation.background else 0),
    )).close()
