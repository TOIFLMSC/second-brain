import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from tools import check_daily, check_public


class DailyCheckTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(root))
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.org")
        self.git("commit", "--allow-empty", "-qm", "Base")
        self.git("branch", "published")

    def git(self, *args):
        check_public.git(*args)

    def test_reuse_only_success_for_same_tip_index_base_and_checker(self):
        with patch.object(check_public, "scan", wraps=check_public.scan) as scan:
            def run(expected_calls, status=0, base="published"):
                self.assertEqual(check_daily.main([base]), status)
                self.assertEqual(scan.call_count, expected_calls)

            run(1)
            run(1)
            Path("sample.txt").write_text("example")
            self.git("add", "sample.txt")
            run(2)
            self.git("commit", "-qm", "Change")
            run(3)
            run(4, base="HEAD")
            run(4, base="HEAD")
            with patch.object(check_public, "__file__", __file__):
                run(5, base="HEAD")
            run(5, 2, "unknown-base")
            Path("sample.txt").write_text("SECOND_BRAIN_" + "FAKE_SECRET")
            self.git("add", "sample.txt")
            run(6, 1)
            run(7, 1)

    def test_changed_inputs_and_errors_are_never_cached(self):
        with patch.object(check_public, "scan", return_value=2):
            self.assertEqual(check_daily.main(["published"]), 2)
        with patch.object(check_public, "scan", side_effect=self.change_index):
            self.assertEqual(check_daily.main(["published"]), 2)
        with patch.object(check_public, "scan", return_value=0) as scan:
            self.assertEqual(check_daily.main(["published"]), 0)
            scan.assert_called_once()

    def test_transient_clean_index_cannot_approve_dirty_snapshot(self):
        target = Path("sample.txt")
        target.write_text("SECOND_BRAIN_" + "FAKE_SECRET")
        self.git("add", target.name)
        original_scan = check_public.scan

        def scan_with_clean_index(tip, commits, index):
            self.git("rm", "--cached", "-q", target.name)
            try:
                return original_scan(tip, commits, index)
            finally:
                self.git("add", target.name)

        with patch.object(check_public, "scan", side_effect=scan_with_clean_index):
            self.assertEqual(check_daily.main(["published"]), 1)
        self.assertEqual(check_daily.main(["published"]), 1)

    def change_index(self, *args):
        Path("change").write_text("changed while checking")
        self.git("add", "change")
        return 0
