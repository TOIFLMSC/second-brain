import os
from uuid import uuid4

import pytest

from second_brain.analysis.extract import AnalysisInvalid
from second_brain.project_materials import materials
from second_brain.project_research import Observation, checked_refs


def example(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_follow_evidence_from_spec_to_code_tests_and_data(tmp_path):
    root = tmp_path.resolve()
    project = uuid4()
    example(root, "engine/docs/spec.md", "При экспорте используется runArchive. Проверь появление файла.")
    path = example(root, "engine/lib/runner.ts", "export function runArchive() {\n  return startJob();\n}")
    example(root, "engine/tests/runner.test.ts", "test('export', () => { expect(runArchive()).toBeTruthy() })")
    example(root, "engine/fixtures/export.jsonl", '{"duration": 8, "label":"private row"}\n{"duration": 17}')
    example(root, "engine/CONTRIBUTING.md", "Check export failures in each review.")
    found = materials(root, project, "экспорт файла export")
    assert {"spec", "code", "test", "data", "practice"} <= {item.kind for item in found}
    assert all(item.project == project and str(root) not in item.label for item in found)
    sample = next(f for f in found if f.kind == "data")
    assert "duration" in sample.text and "private row" not in sample.text
    code = next(f for f in found if f.kind == "code")
    assert "startJob" in code.text and code.label == "engine/lib/runner.ts:1–3"
    path.write_text("export function runArchive() { return verifyOutput(); }", encoding="utf-8")
    assert any("verifyOutput" in f.text for f in materials(root, project, "экспорт файла export"))


def test_excludes_secrets_generated_files_and_escapes(tmp_path):
    root = (tmp_path / "repo").resolve()
    for name in (".private/README.md", "src/auth/secrets.py", "node_modules/pkg/query.js",
                 "credentials.json", "tokens.py", "logs/export.csv", "tmp/account.py",
                 "src/db.sqlite", ".env", "backup/export.py", "src/input.py.bak"):
        example(root, name, "def export(): return 'never-share-this'")
    example(root, "src/export.py", "def export():\n    password = 'never-share-this'\n    return True")
    example(root, "src/export_parts.py", "PASSWORD = (\n 'never-share-this'\n)\ndef export(): ...")
    example(root, "src/export.sql", "INSERT INTO sample VALUES ('never-share-this');")
    example(root, "src/export_safe.py", "def export(): return do_export()")
    outside = example(tmp_path, "outside.py", "def export(): return 'never-share-this'")
    os.link(outside, root / "export.py")
    try:
        (root / "src/link.py").symlink_to(outside)
    except OSError:
        pass
    found = materials(root, uuid4(), "export ../../outside.py")
    assert all("never-share-this" not in row.text for row in found)
    assert found and all(row.label.startswith("src/export_safe.py:") for row in found)


def test_separate_implementation_from_intent():
    project = uuid4()
    rows = [Observation(project, "request", "Recent", "Implement the export."),
            Observation(project, "code", "export.ts:1", "function exportArchive() {}")]
    with pytest.raises(AnalysisInvalid):
        checked_refs(project, [1], rows, require_artifact=True)
    assert checked_refs(project, [1, 2], rows, require_artifact=True) == rows


def test_nested_source_paths_and_other_projects(tmp_path):
    root = tmp_path.resolve()
    example(root, "application/backend/src/feature/reporting/export.py", "def export_report(): return report")
    example(root, "application/other/report.py", "def export_report(): return unrelated")
    example(root, "application/docs/archive.md", "The old agenda is in the attic.")
    rows = materials(root, uuid4(), "Improve the export workflow", excluded={root / "application/other"})
    assert [r.label for r in rows] == ["application/backend/src/feature/reporting/export.py:1–1"]


@pytest.mark.parametrize("body", [
    "DB_PWD = 'example'", "credentials = (\n    'example'\n)", "passphrase is example",
])
def test_block_sensitive_file_fragments(tmp_path, body):
    example(tmp_path, "lookup.py", f"{body}\nlookup()")
    assert "example" not in str(materials(tmp_path.resolve(), uuid4(), "lookup"))


def test_pair_event_test_with_handler_before_unrelated_recent_code(tmp_path):
    root = tmp_path.resolve()
    example(root, "tests/test_export.py", 'send("exportReady")\nassert status == "ready"')
    example(root, "src/handler.ts", 'if (event === "exportReady") writeFile(result);')
    for n in range(15):
        file = example(root, f"src/cache{n}.ts", "function exportCache() { return ready; }")
        os.utime(file, (2_000_000_000, 2_000_000_000))
    rows = materials(root, uuid4(), "check export ready")
    assert {row.label.split(":")[0] for row in rows[:2]} == {"tests/test_export.py", "src/handler.ts"}


def test_comparison_schema_restricts_primary_evidence_to_current_implementation():
    from second_brain.telegram.local_research import Report, output_schema

    data = {"catalog": [{"project": 4}], "post": {1: "A valid example."}, "evidence": [
        {"project": None, "ref": 1, "kind": "global"},
        {"project": 4, "ref": 2, "kind": "rule"},
        {"project": 4, "ref": 3, "kind": "docs"},
        {"project": 4, "ref": 4, "kind": "code"},
        {"project": 4, "ref": 5, "kind": "test"},
    ]}
    fields = output_schema(Report, data)["$defs"]["Application"]["properties"]
    assert fields["primary"]["enum"] == [4, 5]
    assert fields["references"]["items"]["enum"] == [1, 2, 3, 4, 5]
    assert fields["project"]["enum"] == [4] and fields["excerpt"]["enum"] == [1]
    data["evidence"] = data["evidence"][:1]
    assert output_schema(Report, data)["properties"]["applications"]["maxItems"] == 0
