import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from tools import check_public

CHECKER = Path(__file__).resolve().parents[1] / "tools" / "check_public.py"
MARKER = "SECOND_BRAIN_" + "FAKE_SECRET"


class GitProcessTest(unittest.TestCase):
    def test_git_is_windowless_and_keeps_captured_output(self):
        with patch.object(subprocess, "run") as run:
            run.return_value.stdout = b"fixture"
            self.assertEqual(check_public.git("rev-list", "HEAD"), b"fixture")
            run.assert_called_once_with(
                ["git", "--no-replace-objects", "rev-list", "HEAD"],
                check=True, capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    def test_batch_fails_closed_on_protocol_errors_and_bad_exit(self):
        oid = "a" * 40
        header = oid.encode() + b" blob 3\n"
        valid = header + b"abc\n"
        failures = [
            (b"", 0),
            (oid.encode() + b" missing\n", 0),
            (b"b" * 40 + b" blob 3\nabc\n", 0),
            (valid.replace(b"blob", b"commit"), 0),
            (valid.replace(b" 3\n", b" -1\n"), 0),
            (header + b"ab", 0),
            (header + b"abc", 0),
            (valid + b"extra", 0),
            (valid, 1),
        ]
        for response, status in failures:
            with (
                self.subTest(response=response, status=status),
                patch.object(subprocess, "Popen") as popen,
                patch.object(check_public, "entries", return_value=[("a.txt", "100644", oid)]),
                redirect_stdout(io.StringIO()),
            ):
                process = popen.return_value.__enter__.return_value
                process.stdin = io.BytesIO()
                process.stdout = io.BytesIO(response)
                process.wait.return_value = status
                self.assertEqual(check_public.scan(None, [], b""), 2)
                popen.assert_called_once_with(
                    ["git", "--no-replace-objects", "cat-file", "--batch"], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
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

    def test_release_checks_each_blob_once_and_every_path_in_each_tree(self):
        self.stage("a.txt", MARKER)
        self.stage("b.txt", MARKER)
        self.git("commit", "-qm", "Base")
        oid = self.git("rev-parse", "HEAD:a.txt").decode().strip()
        self.git("update-index", "--add", "--cacheinfo", "120000", oid, "link")
        self.git("commit", "-qm", "Another mode")
        self.stage("private.db", MARKER)
        with (
            chdir(self.root),
            patch.object(check_public, "possible_secret", wraps=check_public.possible_secret) as scan,
            patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(check_public.main(["--release"]), 1)
        self.assertEqual(scan.call_args_list.count(call(MARKER.encode())), 1)
        batches = [item for item in popen.call_args_list if "--batch" in item.args[0]]
        self.assertEqual(len(batches), 1)
        for path in ("a.txt", "b.txt"):
            self.assertEqual(output.getvalue().count(f"possible secret in {path!r}"), 3)
        self.assertEqual(output.getvalue().count("forbidden path 'link'"), 2)
        self.assertEqual(output.getvalue().count("forbidden path 'private.db'"), 1)
        self.assertNotIn(MARKER, output.getvalue())

    def test_release_resolves_shared_markdown_per_path_and_tree(self):
        self.stage("one/guide.md", "[Page](page.txt)\n")
        self.stage("two/guide.md", "[Page](page.txt)\n")
        self.stage("one/page.txt")
        self.git("commit", "-qm", "Base")
        self.git("mv", "one/page.txt", "two/page.txt")
        result = self.check("--release")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("invalid relative link"), 2)
        self.assertIn("invalid relative link in 'one/guide.md'", result.stdout)
        self.assertIn("invalid relative link in 'two/guide.md'", result.stdout)

    def test_daily_checks_index_and_only_outgoing_history(self):
        self.stage("README.md")
        self.git("commit", "-qm", MARKER)
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.git("commit", "--allow-empty", "-qm", "Outgoing")
        self.assertEqual(self.check("--daily", base).returncode, 0)
        self.assertEqual(self.check("--release").returncode, 1)
        self.git("commit", "--allow-empty", "-qm", MARKER)
        self.stage("new.txt", MARKER)
        result = self.check("--daily", base)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("commit metadata"), 1)
        self.assertIn("possible secret in 'new.txt'", result.stdout)
        self.assertNotIn(MARKER, result.stdout + result.stderr)

    def test_daily_rejects_missing_or_non_ancestor_base(self):
        self.stage("README.md")
        self.git("commit", "-qm", "Base")
        self.git("branch", "published")
        self.git("switch", "-q", "published")
        self.git("commit", "--allow-empty", "-qm", "Diverged")
        self.git("switch", "-q", "-")
        for base in ("", "missing-ref", "published"):
            with self.subTest(base=base):
                self.assertEqual(self.check("--daily", base).returncode, 2)

    def test_daily_pins_tip_and_fails_if_head_changes_during_scan(self):
        self.stage("README.md")
        self.git("commit", "-qm", "Base")
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.git("commit", "--allow-empty", "-qm", "Outgoing")
        tip = self.git("rev-parse", "HEAD").decode().strip()

        def move_head(*args):
            result = self.git(*args)
            if args[0] == "rev-list":
                self.git("commit", "--allow-empty", "-qm", "New tip")
            return result

        with (
            chdir(self.root),
            patch.object(check_public, "git", side_effect=move_head) as git,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(check_public.main(["--daily", base]), 2)
        git.assert_any_call("merge-base", "--is-ancestor", base, tip)
        git.assert_any_call("rev-list", tip, "^" + base)

    def test_release_rejects_shallow_clone(self):
        self.stage("README.md")
        self.git("commit", "-qm", "Base")
        self.git("commit", "--allow-empty", "-qm", "Tip")
        # Mark the tip as the shallow boundary without starting a Git transport.
        (self.root / ".git" / "shallow").write_bytes(self.git("rev-parse", "HEAD"))
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), b"1")
        with chdir(self.root), redirect_stdout(io.StringIO()):
            self.assertEqual(check_public.main(["--history"]), 0)
            self.assertEqual(check_public.main(["--release"]), 2)

    def test_combined_modes_reject_index_changes_before_reporting_success(self):
        self.stage("README.md")
        self.git("commit", "-qm", "Base")
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.git("commit", "--allow-empty", "-qm", "Outgoing")
        for args in (["--release"], ["--daily", base]):
            self.git("reset", "-q", "HEAD")

            def change_index(*command):
                result = self.git(*command)
                if command[0] == "ls-tree":
                    self.stage("new.txt", MARKER)
                return result

            with (
                self.subTest(args=args),
                chdir(self.root),
                patch.object(check_public, "git", side_effect=change_index) as git,
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(check_public.main(args), 2)
            self.assertNotIn("passed", output.getvalue())
            self.assertEqual(git.call_args_list.count(call("ls-files", "--stage", "-z")), 2)

    def test_scan_uses_only_supplied_snapshot(self):
        self.stage("README.md")
        self.git("commit", "-qm", "Base")
        self.git("commit", "--allow-empty", "-qm", MARKER)
        tip = self.git("rev-parse", "HEAD").decode().strip()
        self.stage("new.txt", MARKER)
        index = self.git("ls-files", "--stage", "-z")
        self.git("reset", "-q", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "Later")
        with (
            chdir(self.root),
            patch.object(check_public, "git", wraps=check_public.git) as git,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(check_public.scan(tip, [tip], index), 1)
        git.assert_called_once_with("ls-tree", "-rz", tip)
        self.assertIn("possible secret in 'new.txt'", output.getvalue())
        self.assertIn("commit metadata", output.getvalue())

    def test_replace_refs_cannot_hide_blob_or_commit(self):
        self.stage("clean.txt")
        self.git("commit", "-qm", "Base")
        base = self.git("rev-parse", "HEAD").decode().strip()
        self.stage("unsafe.txt", MARKER)
        self.git("commit", "-qm", MARKER)
        unsafe = self.git("rev-parse", "HEAD:unsafe.txt").decode().strip()
        self.git("replace", unsafe, "HEAD:clean.txt")
        self.git("replace", "HEAD", base)
        self.assertEqual(self.git("cat-file", "blob", unsafe), b"sample\n")
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), b"1")
        result = self.check("--daily", base)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("possible secret in 'unsafe.txt'"), 2)
        self.assertIn("commit metadata", result.stdout)
        self.assertNotIn(MARKER, result.stdout + result.stderr)
