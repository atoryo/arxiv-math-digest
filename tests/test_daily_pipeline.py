"""固定した対象日で評価・要約・配信と障害復旧を模擬する。"""

import json
import os
import re
import sys
import unittest
from datetime import timedelta
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import daily_pipeline as dp
from digest_history import paper_path, read, write
from history_branch import git
from test_independent_review import scored
from test_gemini_summary import response

DAY = dp.date(2026, 12, 8)
START, END = dp.window(DAY)


class DailyFixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        git(self.root, "init", "-q")
        write(self.root / "cursor.json", {})
        for i in range(48):
            timestamp = START + timedelta(minutes=30*i+13)
            write(self.root / "runs/2026-12" / f"{i}.json", dict(
                retrieved_at=timestamp.isoformat(), rss_status="success",
                metadata_retry=dict(attempted=0, succeeded=0, failure_count=0)))
        self.webhook = Mock()
        self.env = patch.dict(os.environ, GEMINI_API_KEY="fixture-key", GEMINI_BILLING_DISABLED="true",
                              GEMINI_VERIFIED_FREE_MODELS=dp.summarize.SMOKE_MODEL)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.commit()

    def commit(self):
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "fixture")

    def paper(self, n, when=START):
        identifier = f"2612.{n:05}"
        meta = dict(arxiv_id=identifier, version=1, title="A curve", abstract="We study curves.",
                    categories=["math.AG"], primary_category="math.AG")
        write(paper_path(self.root, identifier), dict(arxiv_id=identifier, first_seen_at=when.isoformat(),
              versions={"1": dict(metadata=meta, summary_status="pending", announcements=[{"type": "new"}])}))

    def review(self, model, payload, *args):
        return json.dumps(dict(papers=[scored(p["arxiv_id"]) for p in json.loads(payload)["papers"]])), {}

    def execute(self, phase, **kwargs):
        def summary(model, payload, options):
            return json.dumps(dict(papers=[response(json.loads(payload)[0]["arxiv_id"])])), {}
        tx = lambda fn: fn(self.root)
        args = dict(evaluate=partial(dp.evaluate_research.run, send=self.review),
                    summarize_fn=partial(dp.summarize.execute, send=summary), send=self.webhook)
        return dp.pipeline(DAY, phase, tx, tx, END, **(args | kwargs))

    def paper_calls(self):
        return [c.args[0] for c in self.webhook.call_args_list if not c.args[0].startswith("数学ダイジェスト運用状況")]

class DailyTests(DailyFixture):
    def test_status_messages_are_distinct_and_idempotent(self):
        first = self.execute("publish")
        self.assertEqual(first["notice"], "sent")
        self.assertIn("正常終了", self.webhook.call_args.args[0])
        self.execute("publish")
        self.webhook.assert_called_once()
        # 観測が欠けた日の0件は別の状態として通知する。
        for path in (self.root / "runs/2026-12").glob("*.json"):
            path.unlink()
        self.execute("publish")
        self.assertIn("欠測", self.webhook.call_args.args[0])
        self.assertNotIn("正常終了", self.webhook.call_args.args[0])

    def test_unknown_notice_never_retried(self):
        self.webhook.side_effect = TimeoutError
        self.assertEqual(self.execute("publish")["notice"], "unknown")
        self.assertEqual(self.execute("publish")["notice"], "unknown")
        self.webhook.assert_called_once()

    def test_unknown_paper_does_not_block_other_papers(self):
        self.paper(1)
        self.paper(2)
        self.commit()
        self.execute("prepare")
        self.webhook.side_effect = [TimeoutError, None]
        first = self.execute("publish")
        self.assertTrue(first["retryable"])
        self.webhook.side_effect = None
        second = self.execute("recover")
        self.assertEqual(second["delivery"], {"sent": 1, "unknown": 1})
        self.assertEqual(len(set(self.paper_calls())), 2)
        self.assertFalse(second["retryable"])
        self.execute("publish")
        self.assertEqual(len(self.paper_calls()), 2)

    def test_notice_finalization_failure_leaves_unknown(self):
        tx = lambda fn: fn(self.root)
        def broken(fn):
            if self.webhook.called:
                raise OSError("保存失敗")
            return tx(fn)
        with self.assertRaises(OSError):
            dp.daily_notice.notify(broken, DAY, "状態", self.webhook)
        self.assertEqual(dp.daily_notice.notify(tx, DAY, "状態", self.webhook), "unknown")
        self.webhook.assert_called_once()

    def test_plan_reports_failed_metadata_without_sending(self):
        path = self.root / "runs/2026-12/0.json"
        event = read(path)
        event["metadata_retry"]["failed"] = True
        write(path, event)
        report = self.execute("plan")
        self.assertIn("観測後のメタデータ補完・一覧照合が未完了", report["notice_preview"])
        self.assertEqual(report["outcome"], "partial")
        self.webhook.assert_not_called()

    def test_backlog_respects_today_and_expiry(self):
        first = DAY - 20*dp.DAY
        self.assertEqual(dp.choose_day(self.root, "prepare", first, END-timedelta(hours=1)), DAY)
        self.assertEqual(dp.choose_day(self.root, "publish", first, END), DAY)
        self.assertEqual(dp.choose_day(self.root, "recover", first, END), DAY-6*dp.DAY)

    def test_prepare_publish_resume(self):
        self.paper(1)
        self.paper(2, END)
        self.commit()
        planned = self.execute("plan")
        self.assertEqual(planned["observed"], 1)
        self.assertFalse((self.root / "daily-pipeline").exists())
        self.assertEqual(self.execute("prepare")["counts"]["summary_complete"], 1)
        self.webhook.assert_not_called()
        report = self.execute("publish")
        self.assertEqual(report["counts"]["already_sent"], 1)
        self.assertEqual(report["outcome"], "with_candidates")
        self.execute("publish")
        self.assertEqual(len(self.paper_calls()), 1)

    def test_empty_gap_and_delayed_calendar(self):
        self.assertEqual(self.execute("publish")["outcome"], "empty")
        later = END + 3*dp.DAY
        self.assertEqual(dp.choose_day(self.root, "publish", DAY, later), DAY + 3*dp.DAY)
        self.assertIsNone(dp.choose_day(self.root, "publish", DAY, END))
        self.assertEqual(dp.choose_day(self.root, "recover", DAY, later), DAY + dp.DAY)
        self.assertIn("observation_gap", dp.coverage(self.root, DAY+dp.DAY, later)["warnings"])
        with self.assertRaises(ValueError):
            dp.pipeline(DAY, "publish", None, None, END - timedelta(seconds=1))

    def test_partial_recovery_and_unknown(self):
        self.paper(1)
        self.paper(2)
        self.commit()
        def partial_reviews(model, payload, *args):
            papers = json.loads(self.review(model, payload)[0])["papers"]
            papers[-1]["R"]["score"] = 42
            return json.dumps(dict(papers=papers)), {}
        self.execute("prepare", evaluate=partial(dp.evaluate_research.run, send=partial_reviews))
        self.webhook.side_effect = TimeoutError
        report = self.execute("publish")
        self.assertIn("evaluation_incomplete", report["signals"])
        self.assertIn("delivery_unknown", report["signals"])
        self.execute("publish")
        self.assertEqual(len(self.paper_calls()), 1)
        self.assertFalse(dp.state(self.root, DAY)["retryable"])

    def test_quota_and_system_stop(self):
        self.paper(1)
        self.commit()
        for code in (429, 503, 504):
            with self.subTest(code=code):
                error = Exception()
                error.code = code
                with patch.object(dp.evaluate_research, "api_failure", return_value=f"http_{code}"):
                    report = self.execute("prepare", evaluate=partial(dp.evaluate_research.run,
                                          send=Mock(side_effect=error)))
                self.assertIn("review_stopped", report["signals"])
                if code == 429:
                    self.assertTrue(read(self.root / "gemini-usage/control.json")["stop"])
                    from summary_recovery import manage
                    key = read(self.root / "gemini-usage/control.json")["stop"]["request"]
                    manage(self.root, "unlock", key, END)
                    # 次の障害は独立した利用台帳で再現する。
                    self.tearDown_fixture_for_next_case()
                else:
                    self.assertIn("transient_hold", report["signals"])
                    self.tearDown_fixture_for_next_case()
        with patch.object(dp, "HEADROOM", 400):
            report = self.execute("prepare")
        self.assertIn("budget_limited", report["signals"])
        self.assertEqual(report["evaluation_requests"], 0)

    def tearDown_fixture_for_next_case(self):
        import shutil
        for directory in ("research-reviews", "gemini-usage"):
            shutil.rmtree(self.root / directory)

    def test_late_metadata_preserves_valid_prepared_summary(self):
        self.paper(1)
        self.commit()
        self.execute("prepare")
        path = paper_path(self.root, "2612.00001")
        document = read(path)
        document["versions"]["1"]["metadata"]["primary_category"] = "math.NT"
        write(path, document)
        self.commit()
        published = self.execute("publish")
        self.assertEqual(published["evaluation_requests"], 0)
        self.assertIn("evaluation_incomplete", published["signals"])
        self.assertEqual(published["delivery"], {"sent": 1})

    def test_unfinished_summary_carried_into_recovery(self):
        self.paper(1)
        self.commit()
        def suspend(*args, result_report, **kwargs):
            result_report.update(stop="quota_limit", reservations=0)
            return 1
        self.assertIn("budget_limited", self.execute("prepare", summarize_fn=suspend)["signals"])
        due = self.execute("publish")
        self.assertIn("予算不足", self.webhook.call_args.args[0])
        self.assertIn("要約が未完了", self.webhook.call_args.args[0])
        self.assertEqual(due["delivery_pending"], 1)
        self.assertIn("summary_incomplete", due["signals"])
        self.assertEqual(dp.choose_day(self.root, "recover", DAY, END), DAY)
        self.assertEqual(self.execute("recover")["delivery"], {"sent": 1})
        self.assertIsNone(dp.choose_day(self.root, "recover", DAY, END))
        self.assertEqual(len(self.paper_calls()), 1)

    def test_cron_phase_and_jst(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/daily-pipeline.yml").read_text()
        guard = workflow.split("  integrate:", 1)[1].split("runs-on:", 1)[0]
        self.assertIn("github.event_name == 'schedule' && vars.DAILY_PIPELINE_ENABLED == 'true'", guard)
        self.assertIn("vars.DAILY_PIPELINE_FIRST_DAY != ''", guard)
        self.assertIn("github.event_name == 'workflow_dispatch' &&", guard)
        routes = dict(re.findall(r"github.event.schedule == '([^']+)' && '([^']+)'", workflow))
        slots = []
        for cron in re.findall(r"^    - cron: '([^']+)'", workflow, re.MULTILINE):
            minute, hours, *calendar = cron.split()
            self.assertEqual(calendar, ["*"] * 3)
            for hour in hours.split(","):
                utc = dp.datetime(2026, 12, 7, int(hour), int(minute), tzinfo=dp.UTC)
                slots.append((utc.astimezone(dp.JST).strftime("%H:%M"), routes[cron]))
        self.assertEqual(sorted(slots), [("07:22", "prepare"), ("08:22", "prepare"),
                                         ("09:00", "publish"), ("11:22", "recover")])

    def test_schedule_stops_before_history_access(self):
        for enabled, first in ((None, DAY), ("false", DAY), ("true", DAY + dp.DAY)):
            env = {"GITHUB_EVENT_NAME": "schedule"}
            if enabled is not None:
                env["DAILY_PIPELINE_ENABLED"] = enabled
            with patch.dict(os.environ, env, clear=True), patch.object(dp, "datetime") as clock, \
                    patch.object(dp, "update") as update, patch.object(dp, "pipeline") as pipeline, \
                    patch.object(sys, "argv", ["daily_pipeline.py", "recover", "--first-day", str(first)]):
                clock.now.return_value = END
                self.assertEqual(dp.main(), 0)
                update.assert_not_called()
                pipeline.assert_not_called()

    def test_first_day_jst_boundary_and_experiment_exclusion(self):
        midnight = END - timedelta(hours=9)
        self.assertIsNone(dp.choose_day(self.root, "prepare", DAY, midnight - timedelta(seconds=1)))
        self.assertEqual(dp.choose_day(self.root, "prepare", DAY, midnight), DAY)
        self.assertIsNone(dp.choose_day(self.root, "publish", DAY, END - timedelta(seconds=1)))
        self.assertEqual(dp.choose_day(self.root, "publish", DAY, END), DAY)
        self.assertEqual(dp.bind_dispatch(self.root, "900", "recover", DAY, END), DAY)
        self.assertIsNone(dp.bind_dispatch(self.root, "900", "recover", DAY+dp.DAY, END+dp.DAY))
        write(dp.ledger_path(self.root, DAY), dict(day=str(DAY), published=True, retryable=True,
                                                 attempts=[dict(started=END.isoformat())]))
        self.assertIsNone(dp.choose_day(self.root, "recover", DAY+dp.DAY, END+timedelta(hours=23)))
        self.assertEqual(dp.choose_day(self.root, "recover", DAY+dp.DAY, END+dp.DAY), DAY+dp.DAY)

    def test_dispatch_rerun_keeps_original_day_after_midnight(self):
        self.assertEqual(dp.bind_dispatch(self.root, "123", "publish", DAY, END), DAY)
        self.execute("publish")
        self.assertEqual(dp.bind_dispatch(self.root, "123", "publish", DAY, END+dp.DAY), DAY)
        self.assertEqual(dp.bind_dispatch(self.root, "124", "publish", DAY, END+dp.DAY), DAY+dp.DAY)

    def test_expired_day_advances_with_auditable_gap(self):
        tx = lambda fn: fn(self.root)
        later = END + dp.DAY*8
        result = dp.pipeline(DAY, "publish", tx, tx, later, send=self.webhook)
        self.assertEqual(result["signals"], ["missed_deadline"])
        self.assertEqual(dp.choose_day(self.root, "publish", DAY, later), DAY+8*dp.DAY)
        self.webhook.assert_not_called()

    def test_saved_failure_blocks_send(self):
        with self.assertRaises(OSError):
            dp.pipeline(DAY, "publish", Mock(), Mock(side_effect=OSError), END, send=self.webhook)
        self.webhook.assert_not_called()
