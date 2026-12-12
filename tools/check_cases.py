"""Validate the synthetic evaluation dataset and build time-limited inputs."""

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path


MODEL_FIELDS = (
    "case_id", "event_id", "observed_at", "allowed_actions",
    "evidence_ref",
)
CASE_FIELDS = {*MODEL_FIELDS, "expected_action", "project_id", "question", "split"}
SPLIT_COUNTS = {"tune": 20, "holdout": 10}
PERMISSIONS = {"reference", "analyze"}
EXPECTED_ACTIONS = {"blocked", "clarify", "ignore", "link", "verify", "revisit"}


def parse_time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("timezone required")
    return timestamp


def nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def evidence_matches(entry, event_id, observed_at, permissions) -> bool:
    if not isinstance(entry, dict) or entry.get("event_id") != event_id:
        return False
    available = entry.get("allowed_actions")
    if not isinstance(available, list) or not all(
        isinstance(action, str) and action in PERMISSIONS for action in available
    ):
        return False
    try:
        return set(permissions) <= set(available) and (
            parse_time(entry.get("observed_at")) <= parse_time(observed_at)
        )
    except (TypeError, ValueError):
        return False


def check_cases(rows: list[dict], evidence_catalog: dict[str, dict]) -> list[str]:
    problems = []
    counts = Counter()
    seen_cases = set()
    event_splits = {}
    for number, row in enumerate(rows, start=1):
        prefix = f"row {number}:"
        if not isinstance(row, dict) or set(row) != CASE_FIELDS:
            problems.append(f"{prefix} unexpected or missing fields")
            continue
        case_id, event_id, split = row["case_id"], row["event_id"], row["split"]
        if not all(nonempty(value) for value in (case_id, event_id, split, row["question"])):
            problems.append(f"{prefix} missing case, event, split or question")
            continue
        if split not in SPLIT_COUNTS:
            problems.append(f"{prefix} unknown split")
            continue
        counts[split] += 1
        if case_id in seen_cases:
            problems.append(f"{prefix} duplicate case")
        seen_cases.add(case_id)
        if event_splits.setdefault(event_id, split) != split:
            problems.append(f"{prefix} event crosses split")
        try:
            parse_time(row["observed_at"])
        except (TypeError, ValueError):
            problems.append(f"{prefix} observation time needs a timezone")
        project_id = row["project_id"]
        if project_id is not None and not nonempty(project_id):
            problems.append(f"{prefix} invalid project")
        permissions = row["allowed_actions"]
        if not isinstance(permissions, list) or not all(
            isinstance(action, str) and action in PERMISSIONS for action in permissions
        ):
            problems.append(f"{prefix} invalid permissions")
            continue
        if len(permissions) != len(set(permissions)):
            problems.append(f"{prefix} duplicate permission")
        action = row["expected_action"]
        if not isinstance(action, str) or action not in EXPECTED_ACTIONS:
            problems.append(f"{prefix} invalid expected action")
            continue
        evidence = row["evidence_ref"]
        if not permissions:
            if evidence is not None or action != "blocked":
                problems.append(f"{prefix} denied evidence or action")
        elif not nonempty(evidence) or action == "blocked":
            problems.append(f"{prefix} missing allowed evidence or action")
        elif not evidence_matches(
            evidence_catalog.get(evidence), event_id, row["observed_at"], permissions
        ):
            problems.append(f"{prefix} evidence does not match event, time or permissions")
        if action == "link" and "reference" not in permissions:
            problems.append(f"{prefix} link requires reference permission")
        if action in {"verify", "revisit"} and ("analyze" not in permissions or not project_id):
            problems.append(f"{prefix} expected action lacks analysis permission or project")
    if counts != SPLIT_COUNTS:
        problems.append("expected exactly 20 tune and 10 holdout cases")
    return problems


def model_inputs(
    rows: list[dict], evidence_catalog: dict[str, dict], split: str, as_of: datetime
) -> list[dict]:
    if split not in SPLIT_COUNTS or as_of.utcoffset() is None:
        raise ValueError("supported split and timezone-aware cutoff required")
    if check_cases(rows, evidence_catalog):
        raise ValueError("invalid evaluation dataset")
    return [
        {field: row[field] for field in MODEL_FIELDS}
        for row in rows
        if row["split"] == split
        and "analyze" in row["allowed_actions"]
        and parse_time(row["observed_at"]) <= as_of
    ]


def read_json_lines(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", type=Path)
    args = parser.parse_args()
    try:
        rows = read_json_lines(args.dataset)
        entries = read_json_lines(args.dataset.with_name("evidence.jsonl"))
        catalog = {entry["id"]: entry for entry in entries}
        if len(catalog) != len(entries):
            raise ValueError("duplicate evidence ID")
        if any("observation" in entry and "analyze" not in entry["allowed_actions"]
               for entry in entries):
            raise ValueError("restricted observation content")
    except (OSError, KeyError, TypeError, ValueError):
        print("Evaluation dataset or evidence catalogue is invalid.")
        return 2
    problems = check_cases(rows, catalog)
    if problems:
        print("\n".join(problems))
        return 1
    print(f"{len(rows)} synthetic cases, 20 tune, 10 holdout, 0 validation errors.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
