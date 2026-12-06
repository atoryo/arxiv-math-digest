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
        self.assertFalse(run_fetch(rss(stamp="Fri, 23 Aug 2024 00:00:00 GMT"))[0]["fetch_failed"])
        self.assertTrue(run_fetch(rss(stamp="Sat, 24 Aug 2024 00:00:00 GMT"))[0]["fetch_failed"])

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
