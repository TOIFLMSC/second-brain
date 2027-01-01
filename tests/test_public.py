import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import check_public

CHECKER = Path(__file__).resolve().parents[1] / "tools" / "check_public.py"
MARKER = "SECOND_BRAIN_" + "FAKE_SECRET"


class GitProcessTest(unittest.TestCase):
    def test_git_is_windowless_and_keeps_captured_output(self):
        with patch.object(subprocess, "run") as run:
            run.return_value.stdout = b"fixture"
            self.assertEqual(check_public.git("rev-list", "HEAD"), b"fixture")
            run.assert_called_once_with(
                ["git", "rev-list", "HEAD"], check=True, capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )


class PublicCheckTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.git("init", "--quiet")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@users.noreply.github.com")

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.root, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )

    def stage(self, path, body="sample\n"):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(body, encoding="utf-8")
        self.git("add", "--", path)

    def check(self, *args):
        return subprocess.run(
            [sys.executable, str(CHECKER), *args],
            cwd=self.root,
            check=False,
            capture_output=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def test_renamed_memory_profiles_block_index_and_outgoing_history(self):
        self.stage("README.md")
        self.git("commit", "-qm", "Base")
        base = self.git("rev-parse", "HEAD").decode().strip()
        client = {"token": "db" * 32, "port": 18443, "root": "/example", "write": False}
        for i, profile in enumerate((client, {"bindings": [client]})):
            path = f"example-{i}.txt"
            self.stage(path, json.dumps(profile, indent=2))
            result = self.check()
            self.assertEqual(result.returncode, 1)
            self.assertNotIn(client["token"], result.stdout + result.stderr)
            self.git("commit", "-qm", "Add test fixture")
            self.git("rm", "--quiet", path)
            self.git("commit", "-qm", "Remove test fixture")
        self.assertEqual(self.check().returncode, 0)
        result = self.check("--history", "--since", base)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("possible secret in 'example-"), 2)
        self.assertNotIn(client["token"], result.stdout + result.stderr)

    def test_public_example_is_allowed(self):
        self.stage(".env.example", "BOT_TOKEN=\nPASSWORD=\nPUBLIC=true\n")
        self.stage("README.md", "[Example](.env.example)\n")
        self.assertEqual(self.check().returncode, 0)

    def test_index_checks_staged_content(self):
        for path in ["reader.session-journal", "reader.sessionbackup", "recovery.sbk", "recovery.sbp"]:
            with self.subTest(path=path):
                self.stage(path)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn(repr(path), result.stdout)

    def test_secret_is_not_printed(self):
        self.stage("notes.md", MARKER + "\n")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("possible secret", result.stdout)
        self.assertNotIn(MARKER, result.stdout + result.stderr)

    def test_sealed_session_is_blocked_by_its_header(self):
        self.stage("telegram.dat", "second-brain/telegram-session/v1\0synthetic")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("possible secret", result.stdout)

    def test_restore_proof_is_blocked_even_with_another_extension(self):
        self.stage("proof.dat", "second-brain/restore-proof/v1\0synthetic")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("possible secret", result.stdout)

    def test_link_must_stay_inside_staged_tree(self):
        self.stage("docs/guide.md", "[Outside](../../private.md)\n")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("invalid relative link", result.stdout)

    def test_index_checks_links_even_when_target_exists_on_disk(self):
        (self.root / "private.md").write_text("private", encoding="utf-8")
        self.stage("README.md", "[Private](private.md)\n")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("invalid relative link", result.stdout)

    def test_outgoing_history_detects_removed_secret(self):
        self.stage("README.md")
        self.git("commit", "-qm", "Base")
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.stage("notes.md", MARKER + "\n")
        self.git("commit", "-qm", "Add example")
        self.git("rm", "--quiet", "notes.md")
        self.git("commit", "-qm", "Remove example")
        self.assertEqual(self.check().returncode, 0)
        result = self.check("--history", "--since", base)
        self.assertEqual(result.returncode, 1)
        self.assertIn("possible secret", result.stdout)
        self.assertNotIn(MARKER, result.stdout + result.stderr)

    def test_history_checks_commit_message(self):
        self.stage("README.md")
        self.git("commit", "-qm", MARKER)
        result = self.check("--history")
        self.assertEqual(result.returncode, 1)
        self.assertIn("commit metadata", result.stdout)
        self.assertNotIn(MARKER, result.stdout + result.stderr)

    def test_history_accepts_link_fixed_before_public_tip(self):
        self.stage("README.md", "[Guide](guide.md)\n")
        self.git("commit", "-qm", "Write README")
        self.assertEqual(self.check("--history").returncode, 1)
        self.stage("guide.md")
        self.git("commit", "-qm", "Add guide")
        self.assertEqual(self.check("--history").returncode, 0)
