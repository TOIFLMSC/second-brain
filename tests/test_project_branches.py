import subprocess
from uuid import uuid4

from second_brain.codex_context import Workspace
from second_brain.project_branches import evidence, snapshot
from second_brain.relevance import activity_key


def test_branch_only_evidence_and_revision(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Synthetic")
    git("config", "user.email", "synthetic@example.invalid")
    (tmp_path / "README.md").write_text("Example project", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "initial")
    git("switch", "-c", "experiment-retrieval")
    (tmp_path / "bench.py").write_text("def retrieval_miss():\n    return 'candidate unavailable'\n", encoding="utf-8")
    (tmp_path / ".env").write_text("retrieval_miss = private value", encoding="utf-8")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "other.py").write_text("retrieval_miss = 'other project'", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "experiment")
    branch_head = git("rev-parse", "HEAD")
    git("switch", "main")
    root = tmp_path.resolve()
    state = snapshot(root)
    rows = evidence(root, uuid4(), "retrieval miss candidate", state=state, excluded={root / "nested"})
    assert any("retrieval_miss" in row.text and branch_head in row.label for row in rows)
    assert all("other project" not in row.text and "private value" not in row.text for row in rows)
    assert git("branch", "--show-current") == "main"
    assert not (root / "bench.py").exists()
    key = activity_key(Workspace("project", root, frozenset(), (), state))
    git("branch", "new-branch")
    assert activity_key(Workspace("project", root, frozenset(), (), snapshot(root))) != key


def test_tracking_main_contains_the_decision_missing_from_old_checkout(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Synthetic")
    git("config", "user.email", "synthetic@example.invalid")
    git("remote", "add", "origin", "https://example.invalid/synthetic.git")
    (tmp_path / "README.md").write_text("Project goal: retrieval.", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "initial")
    git("switch", "-c", "completed-experiment")
    (tmp_path / "decision.md").write_text("Retrieval benchmark finished. Selected the local engine; rejected the external engine.", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "closed research")
    chosen = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", chosen)
    git("switch", "main")
    git("branch", "--set-upstream-to=origin/main")
    root = tmp_path.resolve()
    state = snapshot(root)
    assert any(b.name == "origin/main" and b.integration and b.tracking for b in state.branches)
    rows = evidence(root, uuid4(), "retrieval benchmark engine", state=state, excluded=set())
    assert any("Selected the local engine" in row.text and "origin/main" in row.label for row in rows)
    assert not (root / "decision.md").exists()
    previous = activity_key(Workspace("project", root, frozenset(), (), state))
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
    assert activity_key(Workspace("project", root, frozenset(), (), snapshot(root))) != previous
