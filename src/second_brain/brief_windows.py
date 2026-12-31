"""Consume due daily windows once, including windows missed during downtime."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from second_brain.brief_models import BriefSchedule
from second_brain.brief_schedule import (
    lock_schedule,
    pairing_matches,
    record_due_windows,
)
from second_brain.telegram.bot import lock_link
from second_brain.telegram.bot_config import BotConfig
from second_brain.telegram.delivery import confirmed

# The Bot API has a 25-second long poll and a 32-second client timeout.
# This bound leaves time for local processing while rejecting catch-up sends.
POLL_CONTINUITY = timedelta(seconds=60)


@dataclass(frozen=True)
class PollWindow:
    checked_at: datetime
    previous_success: datetime | None

    def covers(self, due_at: datetime) -> bool:
        prior = self.previous_success
        return prior is not None and prior < due_at <= self.checked_at <= prior + POLL_CONTINUITY


def reserve_window(db: Session, workspace: UUID, bot: BotConfig, poll: PollWindow) -> date | None:
    link = confirmed(lock_link(db, workspace, bot), bot)
    lock_schedule(db, workspace)
    schedule = db.get(BriefSchedule, workspace)
    if schedule is None or schedule.state != "active" or not pairing_matches(schedule, link):
        return None

    return record_due_windows(db, schedule, poll.checked_at, eligible=poll.covers)
