"""公式形式の小さなフィクスチャで日次取得を検証する。"""
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree.ElementTree import fromstring

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from arxiv_sources import Client, SourceError
from fetch_math import collect, period

DAY = date(2024, 8, 24)
STAMP = "Fri, 23 Aug 2024 00:00:00 -0400"


def item(number=1, category="math.NT", kind="new", version=1):
    return f"""<item><guid>oai:arXiv.org:2408.{number:05}v{version}</guid>
    <title>Test</title><description>Abstract: Test abstract</description>
    <x:announce_type>{kind}</x:announce_type><category>cs.IT</category>
    <category>{category}</category></item>"""


def rss(items="", stamp=STAMP):
    return fromstring(f"""<rss xmlns:x="http://arxiv.org/schemas/atom"><channel>
    <title>math updates on arXiv.org</title><pubDate>{stamp}</pubDate>{items}</channel></rss>""")


def page(number, version=1):
    return fromstring(f"""<feed xmlns="http://www.w3.org/2005/Atom"
    xmlns:x="http://arxiv.org/schemas/atom"><entry>
    <id>http://arxiv.org/abs/2408.{number:05}v{version}</id>
    <published>2024-08-20T01:00:00Z</published><updated>2024-08-20T01:00:00Z</updated>
    <x:primary_category term="cs.IT"/><author><name>A</name></author></entry></feed>""")


def run_fetch(*responses, revisions=False):
    client = Mock()
    client.get.side_effect = responses
    return collect(DAY, revisions, client), client


class FetchTests(unittest.TestCase):
    def test_categories_cross_and_duplicates(self):
        report, _ = run_fetch(rss(item(kind="cross") * 2 + item(2, "cs.IT")), page(1))
        self.assertFalse(report["fetch_failed"])
        self.assertEqual((report["count"], report["duplicates"]), (1, 1))
        self.assertEqual(report["papers"][0]["primary_category"], "cs.IT")
        self.assertIsNone(report["papers"][0]["public_at"])

    def test_revisions(self):
        feed = rss(item(kind="replace-cross", version=2))
        self.assertEqual(run_fetch(feed)[0]["count"], 0)
        report, _ = run_fetch(feed, page(1, 2), revisions=True)
        self.assertEqual(report["papers"][0]["version"], 2)
        self.assertFalse(report["fetch_failed"])

    def test_empty(self):
        report, _ = run_fetch(rss())
        self.assertEqual(report["count"], 0)
        self.assertFalse(report["fetch_failed"])

    def test_boundaries(self):
        from datetime import timedelta
        start, end = period(DAY)
        self.assertEqual(end - start, timedelta(hours=24))
        self.assertEqual(start.hour, 9)
        from fetch_math import EASTERN, overlaps_announcement_day
        midnight = start.astimezone(EASTERN).replace(hour=0, minute=0)
        self.assertFalse(overlaps_announcement_day(midnight, midnight - timedelta(days=1), midnight))
        self.assertTrue(overlaps_announcement_day(midnight, midnight, midnight + timedelta(days=1)))
        self.assertFalse(overlaps_announcement_day(midnight, midnight + timedelta(days=1),
                                                    midnight + timedelta(days=2)))

    def test_eastern_offsets(self):
        for month, expected in [(8, 13), (1, 14)]:
            from zoneinfo import ZoneInfo
            from datetime import datetime
            from fetch_math import JST
            eastern = datetime(2024, month, 23, tzinfo=ZoneInfo("America/New_York"))
            converted = eastern.astimezone(JST)
            self.assertEqual(converted.hour, expected)
            start, end = period(date(2024, month, 24))
            self.assertTrue(start <= eastern < end)

    def test_invalid_response(self):
        for invalid in (fromstring("<html/>"), rss("<item/>")):
            self.assertTrue(run_fetch(invalid)[0]["fetch_failed"])

    def test_pagination(self):
        report, client = run_fetch(rss(item(1) + item(2)), page(1), page(2))
        self.assertFalse(report["fetch_failed"])
        self.assertEqual(client.get.call_args.args[1]["start"], 1)
        self.assertEqual(report["count"], 2)

    def test_missing_page(self):
        self.assertTrue(run_fetch(rss(item()), fromstring("<feed/>"))[0]["fetch_failed"])

    @patch("arxiv_sources.time.sleep")
    @patch("arxiv_sources.requests.get", side_effect=requests.Timeout)
    def test_network_retry_limit(self, get, sleep):
        with self.assertRaises(SourceError):
            Client().get("https://example.invalid")
        self.assertEqual(get.call_count, 3)

    @patch("arxiv_sources.time.sleep")
    @patch("arxiv_sources.requests.get")
    def test_rate_limit_recovery(self, get, sleep):
        get.side_effect = [Mock(status_code=429, headers={"Retry-After": "9"}),
                           Mock(status_code=200, content=b"<rss/>")]
        self.assertEqual(Client().get("https://example.invalid").tag, "rss")
        sleep.assert_any_call(9)

    @patch("fetch_math.MATH", ["NT", "AG"])
    def test_saturated_archive_splits_categories(self):
        initial = rss()
        initial.find("channel").extend([fromstring("<item/>") for _ in range(2000)])
        feeds = []
        for suffix in ("NT", "AG"):
            child = rss(item())
            child.find("channel/title").text = f"math.{suffix} updates on arXiv.org"
            feeds.append(child)
        report, _ = run_fetch(initial, *feeds, page(1))
        self.assertFalse(report["fetch_failed"])
        self.assertEqual((report["count"], report["duplicates"]), (1, 1))

    def test_multiple_id_groups(self):
        pages = [page(1)]
        pages[0].extend(page(number)[0] for number in range(2, 51))
        pages.append(page(51))
        report, client = run_fetch(rss("".join(item(n) for n in range(1, 52))), *pages)
        self.assertFalse(report["fetch_failed"])
        self.assertEqual(report["count"], 51)
        self.assertEqual(client.get.call_args.args[1]["id_list"], "2408.00051v1")

    def test_weekend_and_holiday_empty(self):
        for stamp in ["Sat, 05 Dec 2026 00:00:00 -0500", "Sun, 06 Dec 2026 00:00:00 -0500",
                      "Thu, 26 Nov 2026 00:00:00 -0500"]:
            with self.subTest(stamp=stamp):
                client = Mock()
                client.get.return_value = rss(stamp=stamp)
                result = collect(DAY, client=client, mode="latest")
                self.assertEqual(result["status"], "empty")
                self.assertIsNone(result["period_start"])
                self.assertEqual(result["rss_feeds"][0]["item_count"], 0)
                client.get.assert_called_once()

    def test_reported_run(self):
        stamp = "Sun, 06 Dec 2026 00:00:00 -0500"
        client = Mock()
        client.get.return_value = rss(stamp=stamp)
        result = collect(date(2026, 12, 6), client=client)
        self.assertEqual(result["status"], "out_of_period")
        self.assertFalse(result["fetch_failed"])
        self.assertEqual(result["period_coverage"], "unknown")

    def test_latest_reaches_atom_and_keeps_dates(self):
        from tempfile import TemporaryDirectory
        stamp = "Sun, 06 Dec 2026 00:00:00 -0500"
        raw = rss(item(), stamp)
        from xml.etree.ElementTree import SubElement, tostring
        channel = raw.find("channel")
        SubElement(channel, "lastBuildDate").text = "Sun, 06 Dec 2026 05:15:10 GMT"
        SubElement(channel.find("item"), "pubDate").text = stamp
        with TemporaryDirectory() as directory, patch("arxiv_sources.time.sleep"), patch("arxiv_sources.requests.get") as get:
            get.side_effect = [Mock(status_code=200, content=tostring(raw)),
                               Mock(status_code=200, content=tostring(page(1)))]
            result = collect(DAY, mode="latest", xml_dir=Path(directory))
            self.assertEqual((Path(directory) / "math.xml").read_bytes(), tostring(raw))
        self.assertEqual(result["status"], "success")
        diag = result["rss_feeds"][0]
        self.assertEqual(diag["http_status"], 200)
        self.assertNotEqual(diag["last_build_date"], diag["pub_date"])
        self.assertEqual(diag["announcement_counts"], {"new": 1})
        paper = result["papers"][0]
        self.assertEqual(paper["rss_item_pub_date"], stamp)
        self.assertEqual(paper["announcement_date"], "2026-12-06")
        self.assertIsNotNone(paper["observed_at"])
        self.assertIsNone(paper["scheduled_public_at"])
        self.assertIsNone(paper["public_at"])

    def test_period_candidates(self):
        result, _ = run_fetch(rss(item()), page(1))
        self.assertEqual(result["status"], "coverage_unknown")
        self.assertEqual(result["period_coverage"], "unknown")
        self.assertIsNone(result["papers"][0]["public_at"])
        self.assertFalse(result["fetch_failed"])
        empty, _ = run_fetch(rss())
        self.assertEqual((empty["status"], empty["period_coverage"]), ("empty", "unknown"))

    def test_atom_failure_preserves_rss(self):
        result, _ = run_fetch(rss(item()), SourceError("HTTP 503"))
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["fetch_failed"])
        self.assertEqual(result["papers"][0]["abstract"], "Test abstract")
        self.assertIsNone(result["papers"][0]["submitted_at"])

    def test_one_bad_item_preserves_other_items(self):
        result, _ = run_fetch(rss("<item/>" + item()), page(1))
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["fetch_failed"])
        self.assertEqual(result["count"], 1)
        self.assertIsNotNone(result["papers"][0]["submitted_at"])
