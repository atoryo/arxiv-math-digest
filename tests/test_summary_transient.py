"""初版要約の一時障害を、模擬時計・模擬APIと予約済みの台帳で検証する。"""

import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import test_selected_summaries as selected
from digest_history import paper_path, read, write
from gemini_summary import select
from summarize import selected_state
from summary_budget import day, events, put


class TemporaryFailureTests(unittest.TestCase):
    setUp = selected.SelectedTests.setUp
    generate = selected.SelectedTests.generate
    send = selected.SelectedTests.send
    start = datetime(2026, 12, 9, 12, tzinfo=UTC)

    def run_at(self, now, sender=None):
        with patch("summarize.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            return self.generate(sender)

    def status(self, now):
        return selected_state(self.root, self.cfg, self.manifest["selected"][0], now)[0]

    def test_stops_then_waits_and_reuses(self):
        err = RuntimeError("fixture")
        err.code = 503
        mock = Mock(side_effect=err)
        self.cfg["max_regenerations"] = 1
        self.assertEqual(self.run_at(self.start, mock), 1)
        mock.assert_called_once()  # 未着手の後続論文・同一実行内の再生成にも進まない。
        self.manifest["selected"] = self.manifest["selected"][:1]
        before = events(self.root, day(self.start))
        self.assertEqual(self.status(self.start + timedelta(seconds=3599)), "transient_cooldown")
        self.run_at(self.start + timedelta(seconds=3599), mock)
        mock.assert_called_once()
        self.assertEqual(events(self.root, day(self.start)), before)
        self.assertEqual(self.run_at(self.start + timedelta(hours=1)), 0)
        self.assertEqual(self.status(self.start + timedelta(days=8)), "reused")
        self.run_at(self.start + timedelta(days=8))
        self.assertEqual(len(self.calls), 1)
        after = events(self.root, day(self.start))
        self.assertEqual(len(after), 2)
        for key, event in before.items():
            self.assertEqual(after[key], event)
            self.assertGreater(event["reserved_input"], 0)

    def test_daily_cap_and_fixed_expiry(self):
        self.manifest["selected"] = self.manifest["selected"][:1]
        err = RuntimeError("service")
        err.code = 504
        mock = Mock(side_effect=err)
        for hours in (0, 1, 2):
            self.assertEqual(self.run_at(self.start + timedelta(hours=hours), mock), 1)
        self.assertEqual(self.status(self.start + timedelta(hours=4)), "transient_daily_limit")
        self.run_at(self.start + timedelta(hours=4), mock)
        self.assertEqual(mock.call_count, 3)
        self.assertEqual(self.status(self.start + timedelta(hours=20)), "pending")  # 太平洋の日付境界
        self.assertEqual(self.run_at(self.start + timedelta(days=6), mock), 1)
        self.assertEqual(self.status(self.start + timedelta(days=7)), "transient_window_expired")
        self.run_at(self.start + timedelta(days=7), mock)
        self.assertEqual(mock.call_count, 4)

    def test_legacy_mixed_quality_and_transient(self):
        target = self.manifest["selected"][0]
        self.manifest["selected"] = [target]
        path = paper_path(self.root, target["arxiv_id"])
        doc = read(path)
        entry = doc["versions"]["1"]
        entry.update(
            summary_status="failed",
            summary_attempts=2,
            summary_failure="http_503",
            summary_request="old2",
        )
        write(path, doc)
        for key, reason in [("old1", "json_syntax"), ("old2", "http_503")]:
            put(
                self.root,
                str(day(self.start)),
                key,
                dict(
                    mode="persist",
                    status="failed",
                    day=str(day(self.start)),
                    reason=reason,
                    ids=[target["arxiv_id"]],
                    model="gemini-3.5-flash-lite",
                    timestamp=self.start.timestamp(),
                    finished_at=self.start.isoformat(),
                    reserved_input=100,
                ),
            )
        now = self.start + timedelta(hours=1)
        self.assertEqual(self.status(now), "pending")
        self.assertIn(target["arxiv_id"], [r[2] for r in select(self.root, self.cfg, now, False)])
        self.assertEqual(self.run_at(now, Mock(return_value=("{", {}))), 1)
        self.assertEqual(self.status(now + timedelta(days=1)), "retry_limit")
        self.assertEqual(len(events(self.root, day(now))), 3)

    def test_unconfirmed_and_unattributed_attempts_remain_charged(self):
        target = self.manifest["selected"][0]
        path = paper_path(self.root, target["arxiv_id"])
        doc = read(path)
        entry = doc["versions"]["1"]
        entry.update(summary_status="reserved", summary_attempts=2, summary_request="request")
        write(path, doc)
        self.assertEqual(self.status(self.start), "reserved")
        entry.update(summary_status="failed", summary_failure="http_503")
        write(path, doc)
        # 最新理由だけでは過去2回を503と認定しない。
        self.assertEqual(self.status(self.start), "retry_limit")
