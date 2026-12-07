"""RSS、補完キュー、および実 Git リポジトリを使う保存境界の検証。"""
import subprocess
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from xml.etree.ElementTree import SubElement, tostring

from test_fetch_math import item, page, rss
from arxiv_sources import A, API, RSS, SourceError
from digest_history import paper_path, read, run, write
from history_branch import REF, git, main, update, write_summary
from recent_listing import candidates


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.paper = paper_path(self.root, "2408.00001")

    def observe(self, *responses, **kwargs):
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
        failed = run(self.root, client, **kwargs)
        return failed, client.get.call_count

    def events(self):
        return [read(path) for path in sorted(self.root.glob("runs/*/*.json"))]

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
        self.observe(rss(item() * 2 + item(kind="cross")), page(1))
        events = read(self.paper)["versions"]["1"]["announcements"]
        self.assertEqual({e["type"] for e in events}, {"new", "cross"})
        event = self.events()[-1]
        self.assertEqual(event["observed_items"], 2)
        self.assertEqual(event["observed_papers"], 1)
        self.assertEqual(event["duplicates"], 1)
        self.assertEqual(event["metadata_retry"]["attempted"], 1)

    def test_batches_counts_and_summary(self):
        initial = rss(item())
        self.observe(initial, page(1))
        self.observe(initial)
        self.observe(rss(item() + item(2)), page(2))
        summary = self.root / "summary.md"
        self.observe(rss(item(version=2, kind="replace") + item(3),
                         stamp="Sat, 24 Aug 2024 00:00:00 -0400"),
                     page(1, 2), page(3), report=lambda event: write_summary(summary, event))
        events = self.events()
        self.assertEqual([event["batch_status"] for event in events],
                         ["new", "repeat", "changed_content", "new"])
        self.assertEqual(events[1]["observed_versions_needing_atom"], 0)
        self.assertEqual(events[1]["metadata_retry"]["attempted"], 0)
        self.assertEqual(events[2]["observed_versions_needing_atom"], 1)
        last = events[-1]
        self.assertEqual([last[key] for key in ("observed_papers", "first_seen_papers",
                                              "known_papers", "revised_papers")], [2, 1, 1, 1])
        self.assertIn("新しいバッチ", summary.read_text())
        self.assertIn("試行 2 件、成功 2 件、失敗 0 件、残り 0 件", summary.read_text())

    def test_retry_disappeared_version(self):
        self.assertTrue(self.observe(rss(item()), SourceError("timeout"))[0])
        self.assertEqual(read(self.paper)["versions"]["1"]["metadata_status"], "pending")
        self.assertFalse(self.observe(rss(), page(1))[0])
        self.assertEqual(read(self.paper)["versions"]["1"]["metadata_status"], "complete")

    def test_retry_during_same_batch_and_rss_failure(self):
        subset = rss(item() + item(2))
        self.assertEqual(self.observe(subset, page(1), SourceError("missing")), (True, 3))
        self.assertEqual(self.observe(subset, SourceError("timeout")), (True, 2))
        self.assertEqual(self.observe(SourceError("HTTP 503"), page(2)), (True, 2))
        first, repeat, failed = self.events()
        self.assertEqual(first["metadata_retry"],
                         dict(attempted=2, succeeded=1, failure_count=1, failed=True, remaining=1))
        self.assertEqual(repeat["batch_status"], "repeat")
        self.assertEqual(repeat["metadata_retry"]["attempted"], 1)
        self.assertEqual(failed["batch_status"], "unconfirmed")
        self.assertEqual(failed["metadata_retry"]["remaining"], 0)

    def test_queue_limit_and_next_empty_feed(self):
        feed = rss("".join(item(number) for number in range(1, 52)))
        first_page = page(1)
        first_page.extend(page(number)[0] for number in range(2, 51))
        self.assertEqual(self.observe(feed, first_page), (False, 2))
        self.assertEqual(self.observe(rss(), page(51)), (False, 2))
        first, next_run = self.events()
        self.assertEqual(first["observed_papers"], 51)
        self.assertEqual(first["metadata_retry"],
                         dict(attempted=50, succeeded=50, failure_count=0, failed=False, remaining=1))
        self.assertEqual(next_run["rss_status"], "empty")
        self.assertEqual(next_run["metadata_retry"]["remaining"], 0)

    def test_atom_fills_abstract_when_rss_has_none(self):
        raw = rss(item().replace("Test abstract", ""))
        self.assertEqual(self.observe(raw, page(1)), (True, 2))
        entry = read(self.paper)["versions"]["1"]
        self.assertEqual(entry["metadata_status"], "pending")
        self.assertIsNone(entry["metadata"]["abstract"])
        atom = page(1)
        SubElement(atom[0], A + "summary").text = "Atom abstract"
        self.assertEqual(self.observe(raw, atom), (False, 2))
        self.assertEqual(self.observe(raw), (False, 1))
        self.assertEqual(read(self.paper)["versions"]["1"]["metadata"]["abstract"], "Atom abstract")
        self.assertEqual(self.events()[0]["observed_versions_with_rss_content"], 0)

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

    def test_possible_schedule_gap(self):
        self.observe(rss())
        cursor_path = self.root / "cursor.json"
        cursor = read(cursor_path)
        write(cursor_path, dict(cursor, last_success=(datetime.now(UTC) - timedelta(minutes=95)).isoformat()))
        self.observe(rss(), "Total of 0 entries", scheduled=True)
        self.assertIn("scheduled_observation_interval_over_90m",
                      self.events()[-1]["suspected_gap"]["reasons"])

    @patch("fetch_math.MATH", ["NT"])
    def test_saturated_rss_retains_items_when_category_fails(self):
        self.assertEqual(self.observe(rss(item() * 2000), SourceError("timeout"), page(1)),
                         (True, 3))
        event = self.events()[-1]
        self.assertEqual(event["rss_status"], "partial")
        self.assertEqual(event["observed_papers"], 1)
        self.assertTrue(self.paper.exists())

    @patch("arxiv_sources.time.sleep")
    @patch("requests.sessions.Session.request")
    def test_observer_uses_only_arxiv_even_with_notification_secrets(self, request, sleep):
        request.side_effect = [Mock(status_code=200, content=tostring(rss(item()))),
                               Mock(status_code=200, content=tostring(page(1)))]
        with patch.dict("os.environ", GEMINI_API_KEY="unused", DISCORD_WEBHOOK_URL="unused"):
            self.assertFalse(run(self.root))
        self.assertEqual([call.kwargs["url"] for call in request.call_args_list], [RSS + "math", API])
        self.assertIsNone(read(self.paper)["versions"]["1"]["metadata"]["public_at"])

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

    def test_cli_reports_save_failure_in_job_summary(self):
        summary = self.code / "summary.md"
        with (patch("sys.argv", ["history_branch.py", "--write"]),
              patch.dict("os.environ", GITHUB_STEP_SUMMARY=str(summary)),
              patch("history_branch.update", side_effect=OSError("disk full")),
              self.assertRaises(OSError)):
            main()
        self.assertIn("永続保存失敗", summary.read_text())

    def test_cli_defaults_to_dry_run(self):
        with (patch("sys.argv", ["history_branch.py"]),
              patch("history_branch.update", return_value=False) as save):
            self.assertEqual(main(), 0)
        self.assertTrue(save.call_args.kwargs["dry_run"])


class WorkflowTests(unittest.TestCase):
    workflow = (Path(__file__).resolve().parents[1]
                / ".github" / "workflows" / "observe-history.yml").read_text(encoding="utf-8")

    def test_schedule_requires_opt_in_and_default_branch(self):
        self.assertIn("schedule:\n    - cron: '13,43 * * * *'", self.workflow)
        workflow, persist = self.workflow.split("  persist:\n")
        self.assertNotIn("concurrency:", workflow.split("jobs:")[0])
        guard, concurrency = persist.split("    concurrency:", 1)
        self.assertEqual(" ".join(guard.split()),
                         "if: >- github.ref == format('refs/heads/{0}', github.event.repository.default_branch) && "
                         "((github.event_name == 'schedule' && vars.ARXIV_OBSERVE_ENABLED == 'true') || "
                         "(github.event_name == 'workflow_dispatch' && !inputs.dry_run))")
        self.assertIn("group: digest-data-writer\n      cancel-in-progress: false", concurrency)
        self.assertIn("contents: write", persist)

    def test_manual_preview_remains_default_and_read_only(self):
        preview = self.workflow.split("  persist:\n")[0]
        self.assertIn("type: boolean\n        default: true", preview)
        self.assertIn("if: github.event_name == 'workflow_dispatch' && inputs.dry_run", preview)
        self.assertIn("contents: read", preview)
        self.assertIn("mode: dry-run", preview)
