"""RSS、補完キュー、および実 Git リポジトリを使う保存境界の検証。"""
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from test_fetch_math import item, page, rss
from arxiv_sources import SourceError
from digest_history import paper_path, read, run, write
from history_branch import REF, git, update
from recent_listing import candidates


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.paper = paper_path(self.root, "2408.00001")

    def observe(self, *responses):
        client = Mock()
        def get(url, *args, **kwargs):
            if "diagnostic" in kwargs:
                kwargs["diagnostic"]["observed_at"] = self.seen
            response = next(stream)
            if isinstance(response, Exception):
                raise response
            return response
        stream = iter(responses)
        client.get.side_effect = get
        failed = run(self.root, client)
        return failed, client.get.call_count

    seen = "2024-08-23T08:00:00+00:00"

    def test_first_repeat_new_and_versions(self):
        self.assertEqual(self.observe(rss(item()), page(1)), (False, 2))
        self.seen = "2024-08-23T09:00:00+00:00"
        self.assertEqual(self.observe(rss(item())), (False, 1))
        self.assertEqual(self.observe(rss(item(2)), page(2)), (False, 2))
        self.assertEqual(self.observe(rss(item(version=2, kind="replace")), page(1, 2)), (False, 2))
        doc = read(self.paper)
        self.assertEqual(doc["first_seen_at"], HistoryTests.seen)
        self.assertEqual(doc["last_seen_at"], self.seen)
        self.assertIsNone(doc["last_absent_at"])
        self.assertEqual(set(doc["versions"]), {"1", "2"})
        self.assertEqual(len(doc["versions"]["1"]["announcements"]), 1)
        self.assertEqual(doc["versions"]["2"]["metadata_status"], "complete")

    def test_multiple_types_same_version(self):
        self.observe(rss(item() + item(kind="cross")), page(1))
        events = read(self.paper)["versions"]["1"]["announcements"]
        self.assertEqual({e["type"] for e in events}, {"new", "cross"})

    def test_retry_disappeared_version(self):
        self.assertTrue(self.observe(rss(item()), SourceError("timeout"))[0])
        self.assertEqual(read(self.paper)["versions"]["1"]["metadata_status"], "pending")
        self.assertFalse(self.observe(rss(), page(1))[0])
        self.assertEqual(read(self.paper)["versions"]["1"]["metadata_status"], "complete")

    def test_rss_failure_recovery_gap_and_empty(self):
        self.assertFalse(self.observe(rss())[0])
        self.assertTrue(self.observe(SourceError("timeout"))[0])
        self.assertFalse(self.observe(rss(), "Total of 1 entries <a title='Abstract' href='/abs/2408.00003'>3</a>")[0])
        events = [read(p) for p in sorted(self.root.glob("runs/*/*.json"))]
        self.assertEqual([e["rss_status"] for e in events], ["empty", "failed", "empty"])
        self.assertIn("resumed_after_failure", events[-1]["suspected_gap"]["reasons"])
        self.assertEqual(events[-1]["recent_listing"]["unmatched"], 1)

    def test_skipped_days(self):
        self.observe(rss())
        self.observe(rss(stamp="Mon, 26 Aug 2024 00:00:00 -0400"), "Total of 0 entries")
        event = read(sorted(self.root.glob("runs/*/*.json"))[-1])
        self.assertIn("announcement_day_discontinuity", event["suspected_gap"]["reasons"])

    def test_invalid_saved_json(self):
        self.observe(rss(item()), page(1))
        self.paper.write_text("{")
        with self.assertRaises(ValueError):
            self.observe(rss(item()))

    def test_recent_inconsistent_page(self):
        client = Mock()
        client.get.return_value = "Total of 2 entries <a title='Abstract' href='/abs/2408.00003'>3</a>"
        with self.assertRaises(SourceError):
            list(candidates(client))


class BranchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.code = Path(temp.name) / "code"
        self.remote = Path(temp.name) / "remote"
        git(Path(temp.name), "init", "--bare", str(self.remote))
        git(Path(temp.name), "init", str(self.code))
        git(self.code, "remote", "add", "origin", str(self.remote))
        self.save(1)

    def save(self, n, dry=False):
        return update(self.code, dry, lambda root: write(root / "cursor.json", {"n": n}))

    def head(self):
        return git(self.remote, "rev-parse", REF)

    def test_dry_run_and_no_change(self):
        first = self.head()
        self.save(2, dry=True)
        self.assertEqual(self.head(), first)
        self.save(1)
        self.assertEqual(self.head(), first)
        self.save(2)
        self.assertNotEqual(self.head(), first)

    def test_conflicting_update(self):
        def concurrent(root):
            self.save(2)
            write(root / "cursor.json", {"n": 3})
        with self.assertRaises(subprocess.CalledProcessError):
            update(self.code, False, concurrent)
        self.assertIn('"n": 2', git(self.remote, "show", REF + ":cursor.json"))

    def test_save_failure(self):
        first = self.head()
        def broken(root):
            write(root / "cursor.json", {"n": 2})
            raise OSError("disk full")
        with self.assertRaises(OSError):
            update(self.code, False, broken)
        self.assertEqual(self.head(), first)
