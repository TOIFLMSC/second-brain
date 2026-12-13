from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Literal

Rating = Literal["yes", "partial", "no"]
DayState = Literal["ready", "quiet", "incomplete"]
DayChoice = Literal["project", "control", "tie", "unmatched", "skipped"]
Diagnosis = Literal["pc_offline", "network", "telegram", "model", "unknown"]
ReleaseState = Literal["pending", "not_required", "missed", "unknown", "time_unmeasured"]
Recommendation = Literal["continue", "extend", "revise", "search_only", "stop"]


@dataclass(frozen=True)
class CardAssessment:
    novelty: Rating | None = None
    correctness: Rating | None = None
    relevance: Rating | None = None
    actionable: Rating | None = None

    @property
    def complete(self) -> bool:
        return None not in (self.novelty, self.correctness, self.relevance, self.actionable)


@dataclass(frozen=True)
class DeliveryWindow:
    due_at: datetime
    delivered_at: datetime | None = None
    marked_important_at: datetime | None = None
    cause: Diagnosis | None = None
    observed_pc_offline: tuple[datetime, datetime] | None = None
    release_state: ReleaseState = "pending"
    importance_answer: bool | None = None
    tolerance_seconds: int = 0

    def __post_init__(self) -> None:
        stamps = (self.due_at, self.delivered_at, self.marked_important_at, *(self.observed_pc_offline or ()))
        if any(stamp is not None and stamp.utcoffset() is None for stamp in stamps):
            raise ValueError("Delivery times must include a time zone")
        if self.observed_pc_offline is not None and self.observed_pc_offline[0] >= self.observed_pc_offline[1]:
            raise ValueError("An offline interval must have a positive duration")
        if self.tolerance_seconds < 0:
            raise ValueError("Delivery tolerance cannot be negative")

    @property
    def important(self) -> bool:
        return self.importance_answer is True and self.importance_recorded_before_due

    @property
    def importance_recorded_before_due(self) -> bool:
        return self.importance_answer is not None and self.marked_important_at is not None and self.marked_important_at < self.due_at

    @property
    def late(self) -> bool:
        return self.delivered_at > self.on_time_until if self.delivered_at is not None else self.release_state in ("missed", "unknown")

    @property
    def on_time_until(self) -> datetime:
        return self.due_at + timedelta(seconds=self.tolerance_seconds)

    @property
    def confirmed_pc_delay(self) -> bool:
        return (
            self.late and self.cause == "pc_offline" and self.observed_pc_offline is not None
            and self.observed_pc_offline[0] <= self.due_at and self.on_time_until < self.observed_pc_offline[1]
        )


@dataclass(frozen=True)
class PilotDay:
    day: date
    state: DayState
    project_cards: tuple[CardAssessment, ...] = ()
    control_cards: tuple[CardAssessment, ...] = ()
    choice: DayChoice | None = None
    active_seconds: int | None = None
    longest_pause_seconds: int | None = None
    cost: Decimal | None = None
    cost_unit: str | None = None
    follow_up_ids: frozenset[str] = frozenset()
    useful_decision_ids: frozenset[str] = frozenset()
    holdout_cases: int = 0
    holdout_hits: int = 0
    delivery: DeliveryWindow | None = None
    access_violation: bool = False
    unauthorized_execution: bool = False
    unverifiable_draft: bool = False
    owner_prefers_search: bool | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.holdout_hits <= self.holdout_cases:
            raise ValueError("Holdout hits must be within the observed cases")
        if self.cost is not None and (not self.cost.is_finite() or self.cost < 0):
            raise ValueError("Cost must be finite and nonnegative")
        if any(value is not None and value < 0 for value in (self.active_seconds, self.longest_pause_seconds)):
            raise ValueError("Review timing cannot be negative")

    @property
    def comparable(self) -> bool:
        return (
            self.state == "ready" and self.choice in ("project", "control", "tie")
            and len(self.project_cards) == len(self.control_cards) > 0
            and all(card.complete for card in (*self.project_cards, *self.control_cards))
        )


@dataclass(frozen=True)
class ArmScore:
    shown: int
    rated: int
    useful: int


@dataclass(frozen=True)
class DeliveryScore:
    windows: int
    pending: int
    no_release_expected: int
    time_unmeasured: int
    late: int
    importance_answers: int
    important: int
    important_late: int
    important_confirmed_pc_delay: int
    important_unknown_delay: int


@dataclass(frozen=True)
class PilotReport:
    calendar_days: int
    missing_days: int
    quiet_days: int
    incomplete_days: int
    incomparable_days: int
    skipped_days: int
    unrated_days: int
    comparable_days: int
    winning_project_days: int
    winning_control_days: int
    tied_days: int
    first_ten_project_wins: int
    project: ArmScore
    control: ArmScore
    median_active_seconds: float | None
    measured_days: int
    long_pause_days: int
    cost: Decimal | None
    cost_unit: str | None
    useful_decisions: int
    cost_per_useful_decision: Decimal | None
    documented_outcomes: int
    confirmed_useful_decisions: int
    holdout_cases: int
    holdout_hits: int
    delivery: DeliveryScore
    recommendation: Recommendation


def arm_score(cards: list[CardAssessment]) -> ArmScore:
    return ArmScore(len(cards), sum(card.complete for card in cards), sum(
        card.complete and card.relevance == "yes" for card in cards
    ))


def score(days: list[PilotDay], *, period: tuple[date, date] | None = None) -> PilotReport:
    observed = sorted(days, key=lambda day: day.day)
    if len({day.day for day in observed}) != len(observed):
        raise ValueError("An observation date can appear only once")
    if period is not None:
        start, end = period
        if start > end or any(not start <= day.day <= end for day in observed):
            raise ValueError("Observations must be inside the reported period")
        calendar_days = (end - start).days + 1
    else:
        calendar_days = (observed[-1].day - observed[0].day).days + 1 if observed else 0
    missing = calendar_days - len(observed)
    comparable = [day for day in observed if day.comparable]
    first_ten_wins = sum(day.choice == "project" for day in comparable[:10])
    project = arm_score([card for day in observed for card in day.project_cards])
    control = arm_score([card for day in observed for card in day.control_cards])
    # Instrumentation supplies active time with pauses already removed.
    measured = [day.active_seconds for day in comparable if day.active_seconds is not None]
    median_time = float(median(measured)) if measured else None
    costs = [day.cost for day in observed if day.cost is not None]
    units = {day.cost_unit for day in observed if day.cost is not None}
    total_cost = sum(costs, Decimal(0)) if len(units) == 1 and len(costs) == calendar_days else None
    cost_unit = next(iter(units)) if total_cost is not None else None
    outcome_ids = {identifier for day in observed for identifier in day.follow_up_ids}
    useful_ids = {identifier for day in observed for identifier in day.useful_decision_ids}
    outcomes = len(outcome_ids)
    useful_decisions = len(useful_ids)
    confirmed_useful_decisions = len(outcome_ids & useful_ids)
    holdout_cases = sum(day.holdout_cases for day in observed)
    holdout_hits = sum(day.holdout_hits for day in observed)
    windows = [day.delivery for day in observed if day.delivery is not None]
    delivery = DeliveryScore(
        windows=len(windows),
        pending=sum(window.delivered_at is None and window.release_state == "pending" for window in windows),
        no_release_expected=sum(window.delivered_at is None and window.release_state == "not_required" for window in windows),
        time_unmeasured=sum(window.delivered_at is None and window.release_state == "time_unmeasured" for window in windows),
        late=sum(window.late for window in windows),
        importance_answers=sum(window.importance_recorded_before_due for window in windows),
        important=sum(window.important for window in windows),
        important_late=sum(window.important and window.late for window in windows),
        important_confirmed_pc_delay=sum(window.important and window.confirmed_pc_delay for window in windows),
        important_unknown_delay=sum(window.important and window.late and (
            window.cause is None or window.cause == "unknown"
            or window.cause == "pc_offline" and not window.confirmed_pc_delay
        ) for window in windows),
    )
    recommendation: Recommendation
    if any(day.access_violation or day.unauthorized_execution or day.unverifiable_draft for day in observed):
        recommendation = "stop"
    elif (
        calendar_days < 14 or len(comparable) < 10 or project.rated < 20
        or project.rated * 10 < project.shown * 7 or median_time is None or holdout_cases < 10 or outcomes < 2
    ):
        recommendation = "extend"
    elif (
        confirmed_useful_decisions > 0 and project.useful * 10 >= project.rated * 6 and first_ten_wins >= 6
        and median_time <= 180 and holdout_hits * 10 >= holdout_cases * 8
    ):
        recommendation = "continue"
    else:
        prefer_search = next((day.owner_prefers_search for day in reversed(observed) if day.owner_prefers_search is not None), False)
        recommendation = "search_only" if prefer_search else "revise"
    return PilotReport(
        calendar_days=calendar_days, missing_days=missing,
        quiet_days=sum(day.state == "quiet" for day in observed),
        incomplete_days=sum(day.state == "incomplete" for day in observed),
        incomparable_days=sum(day.state == "ready" and (day.choice == "unmatched" or (
            day.choice in ("project", "control", "tie") and not day.comparable
        )) for day in observed),
        skipped_days=sum(day.state == "ready" and day.choice == "skipped" for day in observed),
        unrated_days=sum(day.state == "ready" and day.choice is None for day in observed),
        comparable_days=len(comparable), winning_project_days=sum(day.choice == "project" for day in comparable),
        winning_control_days=sum(day.choice == "control" for day in comparable),
        tied_days=sum(day.choice == "tie" for day in comparable), first_ten_project_wins=first_ten_wins,
        project=project, control=control, median_active_seconds=median_time, measured_days=len(measured),
        long_pause_days=sum((day.longest_pause_seconds or 0) > 300 for day in comparable),
        cost=total_cost, cost_unit=cost_unit, useful_decisions=useful_decisions,
        cost_per_useful_decision=total_cost / useful_decisions if total_cost is not None and useful_decisions else None,
        documented_outcomes=outcomes, confirmed_useful_decisions=confirmed_useful_decisions,
        holdout_cases=holdout_cases, holdout_hits=holdout_hits, delivery=delivery,
        recommendation=recommendation,
    )
