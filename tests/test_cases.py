import unittest
from copy import deepcopy
from datetime import datetime, timezone

from tools.check_cases import check_cases, model_inputs


def fixture():
    return [
        {
            "case_id": f"case-{index}",
            "event_id": f"event-{index}",
            "observed_at": "2026-01-02T10:00:00Z",
            "allowed_actions": ["reference", "analyze"],
            "project_id": "demo-reminders",
            "question": "Can exported reminders be restored?",
            "evidence_ref": f"fixture:note-{index}",
            "expected_action": "verify",
            "split": "tune" if index < 20 else "holdout",
        }
        for index in range(30)
    ]


def evidence_catalog(rows):
    return {
        row["evidence_ref"]: {
            "event_id": row["event_id"],
            "observed_at": row["observed_at"],
            "allowed_actions": row["allowed_actions"],
        }
        for row in rows
    }


class CasesTest(unittest.TestCase):
    def test_valid_fixture(self):
        rows = fixture()
        self.assertEqual(check_cases(rows, evidence_catalog(rows)), [])

    def test_event_overlap(self):
        rows = fixture()
        rows[20]["event_id"] = rows[0]["event_id"]
        self.assertTrue(any(
            "event crosses split" in problem for problem in check_cases(rows, evidence_catalog(rows))
        ))

    def test_hidden_answer(self):
        rows = fixture()
        result = model_inputs(rows, evidence_catalog(rows), "tune",
                              datetime(2026, 1, 2, 10, tzinfo=timezone.utc))
        self.assertEqual(len(result), 20)
        self.assertNotIn("expected_action", result[0])
        self.assertNotIn("split", result[0])
        self.assertNotIn("project_id", result[0])
        self.assertNotIn("question", result[0])
        self.assertEqual(result[0]["evidence_ref"], rows[0]["evidence_ref"])

    def test_later_material_not_exported(self):
        rows = fixture()
        rows[2]["observed_at"] = "2026-01-02T10:00:01Z"
        result = model_inputs(rows, evidence_catalog(rows), "tune",
                              datetime(2026, 1, 2, 10, tzinfo=timezone.utc))
        self.assertNotIn("case-2", {item["case_id"] for item in result})

    def test_forbidden_payload(self):
        rows = fixture()
        catalog = evidence_catalog(rows)
        rows[0].update(allowed_actions=[], evidence_ref="fixture:denied", expected_action="blocked")
        self.assertTrue(any("denied evidence" in problem for problem in check_cases(rows, catalog)))
        rows[0]["evidence_ref"] = None
        self.assertEqual(check_cases(rows, catalog), [])
        result = model_inputs(rows, catalog, "tune", datetime(2026, 1, 2, 10, tzinfo=timezone.utc))
        self.assertNotIn("case-0", {item["case_id"] for item in result})

    def test_unexpected_content_and_naive_time_are_rejected(self):
        for field, value in [("raw_body", "example"), ("observed_at", "2026-01-02T10:00:00")]:
            with self.subTest(field=field):
                rows = deepcopy(fixture())
                rows[0][field] = value
                self.assertTrue(check_cases(rows, evidence_catalog(rows)))

    def test_evidence_reference_requires_known_event_time_and_permissions(self):
        rows = fixture()
        for kind, change in (
            ("missing", None),
            ("event", {"event_id": rows[20]["event_id"]}),
            ("time", {"observed_at": "2026-01-03T10:00:00Z"}),
            ("permission", {"allowed_actions": ["reference"]}),
        ):
            with self.subTest(kind=kind):
                catalog = evidence_catalog(rows)
                ref = rows[0]["evidence_ref"]
                if change is None:
                    del catalog[ref]
                else:
                    catalog[ref].update(change)
                self.assertTrue(any("evidence" in problem for problem in check_cases(rows, catalog)))

    def test_link_requires_reference_permission(self):
        rows = fixture()
        rows[0].update(allowed_actions=["analyze"], expected_action="link")
        self.assertTrue(check_cases(rows, evidence_catalog(rows)))
