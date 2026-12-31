from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from second_brain.evaluation import ArmScore, CardAssessment, DeliveryWindow, PilotDay, score

START = date(2026, 12, 1)
RATED = CardAssessment("yes", "yes", "yes", "yes")
LOW_RELEVANCE = CardAssessment("yes", "yes", "no", "partial")


def pilot_days() -> list[PilotDay]:
    observed = [
        PilotDay(
            START + timedelta(days=index), "ready", (RATED, RATED), (RATED, LOW_RELEVANCE),
            choice="project" if index < 6 else "control", active_seconds=140 + index,
            longest_pause_seconds=0, cost=Decimal("0.072"),
        )
        for index in range(10)
    ]
    observed.extend(PilotDay(START + timedelta(days=index), "quiet", cost=Decimal(0)) for index in range(10, 14))
    observed[-1] = replace(
        observed[-1], follow_up_ids=frozenset({"first", "second"}), useful_decision_ids=frozenset({"first", "second"}),
        holdout_cases=10, holdout_hits=8,
    )
    return observed


def test_sufficient_pilot_uses_separate_cost_per_decision() -> None:
    report = score(list(reversed(pilot_days())))
    assert report.recommendation == "continue"
    assert report.calendar_days == 14 and report.comparable_days == 10
    assert report.project == ArmScore(shown=20, rated=20, useful=20)
    assert report.control == ArmScore(shown=20, rated=20, useful=10)
    assert report.cost == Decimal("0.72")
    assert report.useful_decisions == 2 and report.cost_per_useful_decision == Decimal("0.36")
    assert report.confirmed_useful_decisions == 2


def test_nineteen_ratings() -> None:
    days = pilot_days()
    days[0] = replace(days[0], project_cards=(RATED, CardAssessment(relevance="yes")))
    report = score(days)
    assert report.project == ArmScore(shown=20, rated=19, useful=19)
    assert report.comparable_days == 9
    assert report.recommendation == "extend"


def test_zero_useful() -> None:
    days = pilot_days()
    days[-1] = replace(days[-1], useful_decision_ids=frozenset())
    report = score(days)
    assert report.recommendation == "revise"
    assert report.project.useful == 20 and report.useful_decisions == 0
    assert report.cost == Decimal("0.72") and report.cost_per_useful_decision is None


def test_ties() -> None:
    days = pilot_days()
    days[0] = replace(days[0], choice="tie")
    first = score(days)
    assert first.comparable_days == 10 and first.tied_days == 1 and first.first_ten_project_wins == 5
    assert first.recommendation == "revise"
    assert score([*days[:-1], replace(days[-1], owner_prefers_search=True)]).recommendation == "search_only"


def test_incomplete_day() -> None:
    days = pilot_days()
    days[0] = replace(days[0], state="incomplete", choice=None)
    days[1] = replace(days[1], choice="skipped")
    days[2] = replace(days[2], choice="unmatched")
    report = score([*days[:11], *days[12:]])
    assert (report.calendar_days, report.missing_days, report.quiet_days) == (14, 1, 3)
    assert report.incomplete_days == report.skipped_days == report.incomparable_days == 1
    assert report.recommendation == "extend" and report.cost is None


@pytest.mark.parametrize("violation", ["access_violation", "unauthorized_execution", "unverifiable_draft"])
def test_leak_stops(violation: str) -> None:
    day = replace(PilotDay(START, "incomplete"), **{violation: True})
    assert score([day]).recommendation == "stop"


def test_pc_offline_window() -> None:
    due = datetime(2026, 12, 12, 16, tzinfo=UTC)
    offline = (due - timedelta(minutes=5), due + timedelta(hours=2))
    window = DeliveryWindow(
        due, due + timedelta(hours=2, minutes=5), due - timedelta(hours=1), "pc_offline", offline,
        importance_answer=True,
    )
    late_marker = replace(window, marked_important_at=due + timedelta(minutes=1))
    report = score([PilotDay(START, "quiet", delivery=window), PilotDay(START + timedelta(days=1), "quiet", delivery=late_marker)])
    assert report.delivery.windows == report.delivery.late == 2
    assert report.delivery.important == report.delivery.important_late == report.delivery.important_confirmed_pc_delay == 1
    assert report.delivery.important_unknown_delay == 0


def test_unknown_outage() -> None:
    due = datetime(2026, 12, 12, 16, tzinfo=UTC)
    late = DeliveryWindow(
        due, marked_important_at=due - timedelta(hours=1), cause="unknown", release_state="unknown", importance_answer=True,
    )
    diagnosed_but_unconfirmed = replace(late, cause="pc_offline")
    report = score([PilotDay(START, "quiet", delivery=late), PilotDay(START + timedelta(days=1), "quiet", delivery=diagnosed_but_unconfirmed)])
    assert report.delivery.important_confirmed_pc_delay == 0
    assert report.delivery.important_unknown_delay == 2


def test_pending_and_quiet_windows_are_not_late() -> None:
    due = datetime(2026, 12, 12, 16, tzinfo=UTC)
    pending = DeliveryWindow(due, marked_important_at=due - timedelta(hours=1), importance_answer=True)
    quiet = replace(pending, importance_answer=False, release_state="not_required")
    unanswered = replace(pending, importance_answer=None, marked_important_at=None)
    report = score([PilotDay(START + timedelta(days=index), "quiet", delivery=window)
                    for index, window in enumerate((pending, quiet, unanswered))])
    assert report.delivery.pending == 2 and report.delivery.no_release_expected == 1
    assert report.delivery.importance_answers == 2 and report.delivery.important == 1
    assert report.delivery.late == report.delivery.important_unknown_delay == 0


def test_acknowledgement_inside_the_release_window_is_on_time() -> None:
    due = datetime(2026, 12, 12, 16, tzinfo=UTC)
    on_time = DeliveryWindow(due, due + timedelta(seconds=58), tolerance_seconds=60)
    late = replace(on_time, delivered_at=due + timedelta(seconds=61))
    report = score([PilotDay(START, "quiet", delivery=on_time), PilotDay(START + timedelta(days=1), "quiet", delivery=late)])
    assert report.delivery.windows == 2 and report.delivery.late == 1


def test_sparse_timing_and_distinct_follow_up_ids() -> None:
    days = pilot_days()
    days[0] = replace(days[0], active_seconds=10_000, longest_pause_seconds=301, follow_up_ids=frozenset({"first"}))
    days[1] = replace(days[1], active_seconds=None)
    report = score(days)
    assert report.measured_days == 9 and report.long_pause_days == 1
    assert report.median_active_seconds == 146
    assert report.documented_outcomes == 2


def test_long_pause_does_not_discard_recorded_active_time() -> None:
    days = pilot_days()
    days[:9] = [replace(day, active_seconds=220, longest_pause_seconds=600) for day in days[:9]]
    report = score(days)
    assert report.measured_days == 10 and report.long_pause_days == 9
    assert report.median_active_seconds == 220
    assert report.recommendation == "revise"


def test_continue_requires_documented_useful_outcome() -> None:
    days = pilot_days()
    days[-1] = replace(days[-1], useful_decision_ids=frozenset({"unrelated"}))
    report = score(days)
    assert report.useful_decisions == 1 and report.confirmed_useful_decisions == 0
    assert report.recommendation == "revise"
