"""送信前後の境界を、予約保存と送信を分けた合成台帳で検証する。"""
from contextlib import chdir
import json
import os
from datetime import datetime, timedelta
from functools import partial
from unittest.mock import Mock, patch

from test_daily_pipeline import DailyFixture, DAY, END, dp, paper_path, read, response, write
import summary_budget as budget


class ExpiryTests(DailyFixture):
    def setUp(self):
        super().setUp()
        self.now = END
        self.elapsed = 0
        self.calls = []
        self.after_reserve = lambda mode: None
        self.sleep = self.advance
        self.error = None

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.now.astimezone(tz)

        for module in (dp.evaluate_research, dp.summarize, dp.selected_summaries):
            self.enterContext(patch.object(module, "datetime", Frozen))

    def seed(self, n=1):
        for i in range(1, n+1):
            self.paper(i)
        self.commit()

    def advance(self, seconds):
        self.elapsed += seconds
        self.now += timedelta(seconds=seconds)

    def transaction(self, fn):
        result = fn(self.root)
        if isinstance(result, dict) and result.get("status") == "reserved":
            self.after_reserve("review")
        elif isinstance(result, tuple) and len(result) == 3 and isinstance(result[2], dict):
            if result[2].get("status") == "reserved":
                self.after_reserve("summary")
        return result

    def review_api(self, model, payload, *args):
        self.calls.append("review")
        if self.error:
            raise self.error
        return self.review(model, payload)

    def summary_api(self, model, payload, options):
        self.calls.append("summary")
        if self.error:
            raise self.error
        return json.dumps(dict(papers=[response(json.loads(payload)[0]["arxiv_id"])])), {}

    def phase(self, phase="prepare", *, review_clock=None, summary_clock=None):
        self.calls.clear()
        return dp.pipeline(DAY, phase, lambda fn: fn(self.root), self.transaction, self.now,
            evaluate=partial(dp.evaluate_research.run, send=self.review_api,
                             clock=review_clock or (lambda: self.elapsed), sleep=self.sleep),
            summarize_fn=partial(dp.summarize.execute, send=self.summary_api,
                                 monotonic=summary_clock or (lambda: self.elapsed), sleep=self.sleep),
            send=self.webhook)

    def records(self):
        return {k: e for p in (self.root / "gemini-usage").glob("????-??-??.json")
                for k, e in read(p)["requests"].items()}

    def expire(self, mode="review", seconds=300):
        self.after_reserve = lambda stage: self.advance(seconds) if stage == mode else None
        report = self.phase()
        self.after_reserve = lambda stage: None
        self.assertIn("reservation_expired", report["signals"])
        self.assertEqual(report["exit_code"], 1)
        self.assertNotIn(mode, self.calls)
        return report

    def test_e01_review_time(self):
        self.seed()
        report = self.phase(review_clock=Mock(side_effect=[0, 297]))
        self.assertEqual(report["review_stop"], "time_deferred")
        self.assertEqual(report["recovery_work"], {"review": 1})
        self.assertEqual((report["outcome"], report["exit_code"]), ("partial", 0))
        self.assertFalse(self.records())
        self.assertFalse(self.calls)

    def test_e02_summary_time(self):
        self.seed()
        report = self.phase(summary_clock=Mock(side_effect=[0, 297, 297]))
        self.assertEqual(report["summary_stops"], ["time_deferred"])
        self.assertEqual(report["recovery_work"], {"summary": 1})
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(report["exit_code"], 0)

    def test_e03_short_limit_wait(self):
        self.seed()
        self.sleep = Mock(side_effect=lambda _: self.advance(297))
        with patch.object(dp.evaluate_research, "quota_wait", return_value=2):
            report = self.phase()
        self.sleep.assert_called_once_with(2)
        self.assertIn("time_deferred", report["signals"])
        self.assertFalse(self.records())

    def test_e04_deadline_during_persistence(self):
        self.seed()
        report = self.expire()
        event, = self.records().values()
        self.assertIs(event["request_sent"], False)
        self.assertEqual(report["expiration_cause"], "execution_deadline")
        self.assertEqual(event["expiration_cause"], "execution_deadline")
        self.assertEqual(report["recovery_work"], {"cooldown": 1})

    def test_e05_exact_age(self):
        self.seed()
        self.assertEqual(self.expire(seconds=30)["expiration_cause"], "reservation_age")

    def test_e06_pacific_boundary(self):
        self.seed()
        self.now = datetime(2026, 12, 8, 7, 59, 10, tzinfo=dp.UTC)
        self.assertEqual(self.phase()["review_stop"], "pacific_deferred")
        self.assertFalse(self.records())
        # 送信直前の既存の日付検査も独立に維持する。
        now = self.now + timedelta(seconds=21)
        event = dict(day=str(budget.day(self.now)), timestamp=self.now.timestamp())
        self.assertEqual(budget.expiration(event, now, 100), "pacific_boundary")

    def test_e07_clock_reversal(self):
        self.seed()
        report = self.expire("summary", -1)
        self.assertEqual(report["expiration_cause"], "clock_reversal")
        self.assertEqual(report["recovery_work"], {"cooldown": 1})

    def test_e08_confirmed_unsent(self):
        self.seed(2)
        self.expire()
        self.advance(3599)
        self.assertEqual(self.phase()["evaluation_requests"], 0)
        self.advance(1)
        self.assertEqual(self.phase()["review_status"], {"evaluated": 2})
        self.assertEqual(self.calls, ["review", "summary", "summary"])

    def test_e09_no_proof(self):
        self.seed()
        self.expire()
        key, = self.records()
        event = self.records()[key]
        for field in ("request_sent", "expiration_cause", "reservation_version", "diagnostic"):
            event.pop(field)
        budget.put(self.root, event["day"], key, event)
        self.advance(3600)
        report = self.phase()
        self.assertEqual(report["recovery_work"], {"reservation_unverified": 1})
        self.assertFalse(self.calls)
        self.assertEqual(report["exit_code"], 1)

    def test_e10_timeout_after_send(self):
        self.seed()
        self.error = TimeoutError()
        report = self.phase()
        event, = self.records().values()
        self.assertIs(event["request_sent"], True)
        self.assertNotIn("expiration_cause", event)
        self.assertIn("api_timeout", report["signals"])
        self.assert_unknown(report)
        self.advance(3600)
        self.assert_unknown(self.phase())
        self.assertFalse(self.calls)

    def test_e11_failed_finalize(self):
        self.seed()
        with patch.object(dp.evaluate_research, "finish", side_effect=OSError):
            with self.assertRaises(dp.HistoryError):
                self.phase()
        record, = self.records().values()
        self.assertEqual(record["status"], "reserved")
        self.assertNotIn("request_sent", record)
        self.assertIn("reservation_pending", self.phase()["signals"])
        self.assertFalse(self.calls)

    def test_e12_review_cap(self):
        self.seed()
        for _ in range(4):
            self.expire(seconds=30)
            self.advance(3600)
        self.assertEqual(self.phase()["recovery_work"], {"retry_limit": 1})
        self.assertEqual(len(self.records()), 4)

    def test_e13_recovery_deadline(self):
        self.seed()
        self.expire()
        self.phase("publish")
        self.now = END + 7*dp.DAY
        self.assertNotEqual(dp.choose_day(self.root, "recover", DAY, self.now), DAY)
        with self.assertRaises(ValueError):
            self.phase("recover")
        self.assertFalse(self.calls)

    def test_e14_summary_repeated_expiration(self):
        self.seed()
        self.expire("summary")
        self.advance(3600)
        self.expire("summary")
        self.advance(3600)
        self.assertEqual(self.phase()["recovery_work"], {"retry_limit": 1})
        self.assertFalse(self.calls)
        entry = read(paper_path(self.root, "2612.00001"))["versions"]["1"]
        self.assertEqual(entry["summary_attempts"], 2)

    def test_e15_run_39(self):
        from test_independent_review import scored
        self.seed(36)

        def timed_review(model, payload, *args):
            # 17予約で34件を確定し8件を選出。18回目の2件だけを未着手にする。
            self.advance(297 / 17)
            rows = []
            for p in json.loads(payload)["papers"]:
                identifier = p["arxiv_id"]
                low = dict(R=10, F=10, I=10, L=10) if identifier > "2612.00008" else {}
                rows.append(scored(identifier, **low))
            return json.dumps(dict(papers=rows)), {}

        with patch.object(self, "review", side_effect=timed_review):
            report = self.phase()
        self.assertEqual(self.calls, ["review"]*17 + ["summary"]*8)
        self.assertEqual(report["review_status"], {"evaluated": 34, "unevaluated": 2})
        self.assertEqual(report["counts"]["summary_complete"], 8)
        self.assertEqual(report["review_stop"], "time_deferred")
        self.assertEqual(len(self.records()), 25)
        self.assertEqual(report["exit_code"], 0)
        published = self.phase("publish")
        self.assertEqual(published["delivery"], {"sent": 8})
        self.assertIn("予約前に繰越", published["notice_preview"])
        self.assertFalse(self.calls)
        self.advance(3600)
        scan = {}
        self.assertEqual(dp.choose_day(self.root, "recover", DAY, self.now, scan), DAY)
        self.assertEqual(scan[str(DAY)], {"review": 2})
        self.assertEqual(self.phase("recover")["delivery"], {"sent": 10})
        self.assertEqual(self.calls, ["review", "summary", "summary"])

    def test_e16_partial_delivery_after_summary_time(self):
        self.seed(2)
        send = self.summary_api
        def timed_summary(*args):
            self.advance(297)
            return send(*args)
        self.summary_api = timed_summary
        report = self.phase("recover")
        self.assertEqual(report["delivery"], {"sent": 1})
        self.assertEqual(report["recovery_work"], {"summary": 1})
        self.assertIn("time_deferred", report["signals"])
        self.assertEqual(report["exit_code"], 0)

    def test_e17_service_stop(self):
        self.seed(4)
        self.error = Exception()
        self.error.code = 503
        self.assertIn("transient_stopped", self.phase()["signals"])
        self.assertEqual(self.calls, ["review"])

    def test_e18_no_refund(self):
        self.seed()
        self.expire("summary")
        previous = self.records()
        self.advance(3600)
        self.phase()
        after = self.records()
        self.assertEqual(len(after), 3)
        for key, event in previous.items():
            self.assertEqual(after[key], event)
            self.assertGreater(event["reserved_input"], 0)

    def test_e19_legacy_pair(self):
        self.seed(2)
        self.expire()
        (key, event), = self.records().items()
        for field in ("request_sent", "expiration_cause", "reservation_version"):
            event.pop(field)
        budget.put(self.root, event["day"], key, event)
        self.advance(3600)
        report = self.phase("plan")
        self.assertEqual(report["recovery_work"], {"retry": 2})
        self.assertFalse(self.calls)

    def test_e20_scan_and_resume(self):
        self.seed()
        self.expire("summary")
        self.phase("publish")
        self.assertIsNone(dp.choose_day(self.root, "recover", DAY, self.now))
        self.advance(3600)
        scan = {}
        self.assertEqual(dp.choose_day(self.root, "recover", DAY, self.now, scan), DAY)
        self.assertEqual(scan[str(DAY)], {"summary": 1})
        self.assertEqual(self.phase("recover")["delivery"], {"sent": 1})
        self.assertEqual(self.calls, ["summary"])

    def test_e21_publish(self):
        self.seed()
        self.expire()
        report = self.phase("publish")
        self.assertEqual(report["evaluation_requests"], 0)
        self.assertEqual(report["exit_code"], 0)
        self.assertIn("expiration_hold", report["signals"])
        self.assertNotIn("reservation_expired", report["signals"])
        self.assertFalse(self.calls)

    def test_e22_no_repeat(self):
        self.seed(2)
        self.phase()
        self.webhook.side_effect = [None, TimeoutError, None]
        self.phase("publish")
        self.webhook.side_effect = None
        self.assertEqual(self.phase("recover")["delivery"], {"sent": 1, "unknown": 1})
        self.assertEqual(len(self.paper_calls()), 2)

    def test_e23_prior_summaries_before_expiry(self):
        self.seed(4)
        paths = list((self.root / "papers").glob("*/*.json"))
        for value in (None, "math.AG"):
            for path in paths:
                doc = read(path)
                doc["versions"]["1"]["metadata"]["primary_category"] = value
                write(path, doc)
            self.commit()
            if value is None:
                prior = self.phase(review_clock=Mock(side_effect=[0, 0, 0, 0, 297]),
                                   summary_clock=Mock(side_effect=[0, 297, 297]))
                self.assertEqual(prior["counts"]["selected"], 2)
                self.assertEqual(prior["summary_requests"], 0)
        self.advance(3600)
        self.phase("publish")
        self.after_reserve = lambda mode: self.advance(300) if mode == "review" else None
        report = self.phase("recover")
        self.assertEqual(report["delivery"], {"sent": 2})
        self.assertEqual(self.calls, ["summary", "summary"])
        self.assertEqual(report["expiration_cause"], "execution_deadline")

    def test_e24_billing_and_quota(self):
        self.seed()
        with patch.dict(os.environ, GEMINI_BILLING_DISABLED=""):
            self.assertIn("review_stopped", self.phase()["signals"])
        with patch.object(dp, "HEADROOM", 400):
            self.assertIn("budget_limited", self.phase()["signals"])
        self.assertFalse(self.records())
        self.assertFalse(self.calls)

    def slow_history(self, module, seconds):
        original = module.checked_history

        def delayed(root, now):
            result = original(root, now)
            self.advance(seconds)
            return result

        with patch.object(module, "checked_history", side_effect=delayed):
            return self.phase()

    def test_review_inner_guard_after_checkout(self):
        self.seed()
        report = self.slow_history(dp.evaluate_research, 297)
        self.assertEqual(report["review_stop"], "time_deferred")
        self.assertFalse(self.records())
        self.assertFalse(self.calls)

    def test_inner_guard_after_checkout(self):
        self.seed()
        report = self.slow_history(dp.summarize, 297)
        self.assertEqual(report["summary_stops"], ["time_deferred"])
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.calls, ["review"])

    def test_summary_timeout_never_marks_unsent(self):
        self.seed()
        with patch.object(self, "summary_api", side_effect=TimeoutError):
            report = self.phase()
        event, = [e for e in self.records().values() if e["mode"] == "persist"]
        self.assertIs(event["request_sent"], True)
        self.assertIn("api_timeout", report["signals"])
        self.assert_unknown(report)
        self.advance(3600)
        self.assert_unknown(self.phase())
        self.assertFalse(self.calls)

    def test_unverified_summary_expiry_not_retried(self):
        self.seed()
        self.expire("summary")
        (key, event), = [(k, e) for k, e in self.records().items() if e["mode"] == "persist"]
        event["request_sent"] = True
        budget.put(self.root, event["day"], key, event)
        self.advance(3600)
        self.assertEqual(self.phase()["recovery_work"], {"reservation_unverified": 1})
        self.assertFalse(self.calls)

    def test_legacy_attempt_disagreement(self):
        self.seed()
        self.expire()
        path, = (self.root / "research-review-attempts").glob("*/*.json")
        write(path, dict(read(path), attempts=2))
        self.advance(3600)
        self.assertIn("reservation_unverified", self.phase()["signals"])
        self.assertFalse(self.calls)

    def assert_unknown(self, report):
        self.assertEqual(report["exit_code"], 1)
        self.assertIn("api_unknown", report["signals"])
        self.assertFalse({"transient_hold", "transient_stopped"}.intersection(report["signals"]))

    def test_transport_error_requires_reconciliation(self):
        self.seed(4)
        self.error = ConnectionError()
        self.assert_unknown(self.phase())
        self.assertEqual(self.calls, ["review"])
        self.assert_unknown(self.phase("publish"))
        self.assertFalse(self.calls)

    def test_review_short_limit_skips_sleep_and_summary(self):
        self.seed(4)
        self.sleep = Mock(side_effect=AssertionError)
        for delay in (57, 60):
            # 初回だけ先頭2件を選出し、次の2件の評価で上限に達する。
            waits = iter([0, delay] if delay == 57 else [delay])
            ticks = iter([0])
            with patch.object(dp.evaluate_research, "quota_wait", side_effect=lambda *_: next(waits, 0)):
                report = self.phase(review_clock=lambda: next(ticks, 240))
            self.assertEqual(report["review_stop"], "短期上限の解除が期限外")
            self.assertIn("budget_limited", report["signals"])
            self.assertEqual(report["exit_code"], 1)
            if delay == 57:
                self.assertEqual(self.calls, ["review"])
                self.assertEqual(report["counts"]["selected"], 2)
        self.sleep.assert_not_called()

    def test_summary_short_limit_skips_sleep(self):
        self.seed()
        self.sleep = Mock(side_effect=AssertionError)
        for delay in (57, 60):
            ticks = iter([0])
            with patch.object(dp.summarize, "available_in", return_value=delay):
                report = self.phase(summary_clock=lambda: next(ticks, 240))
            self.assertEqual(report["summary_stops"], ["short_limit_deadline"])
            self.assertIn("budget_limited", report["signals"])
            self.assertEqual(report["exit_code"], 1)
            self.assertNotIn("summary", self.calls)
        self.sleep.assert_not_called()

    def test_pacific_wait_forecast(self):
        self.seed()
        self.now = datetime(2026, 12, 8, 7, 58, 55, tzinfo=dp.UTC)
        self.sleep = Mock(side_effect=AssertionError)
        with patch.object(dp.evaluate_research, "quota_wait", return_value=10):
            self.assertEqual(self.phase()["review_stop"], "pacific_deferred")
        with patch.object(dp.summarize, "available_in", return_value=10):
            report = self.phase()
        self.assertEqual(report["summary_stops"], ["pacific_deferred"])
        self.assertEqual(report["exit_code"], 0)
        self.sleep.assert_not_called()

    def test_inner_pacific_rollover(self):
        self.seed()
        start = datetime(2026, 12, 8, 7, 58, 55, tzinfo=dp.UTC)
        self.now = start
        report = self.slow_history(dp.evaluate_research, 66)
        self.assertEqual(report["review_stop"], "pacific_deferred")
        self.assertFalse(self.records())
        self.now = start
        report = self.slow_history(dp.summarize, 66)
        self.assertEqual(report["summary_stops"], ["pacific_deferred"])
        self.assertEqual(self.calls, ["review"])

    def check_unverified(self):
        report = self.phase()
        self.assertEqual(report["recovery_work"], {"reservation_unverified": 1})
        self.assertIn("reservation_unverified", report["signals"])
        self.assertEqual(report["exit_code"], 1)
        self.assertFalse(self.calls)

    def damaged_events(self, mode, fields):
        self.seed()
        self.expire(mode)
        self.advance(3600)
        (key, event), = [(k, e) for k, e in self.records().items() if e.get("reason") == "reservation_expired"]
        for field in fields:
            for value in (None, ["invalid"]):
                with self.subTest(field=field, value=value):
                    damaged = dict(event)
                    if value is None:
                        del damaged[field]
                    else:
                        damaged[field] = value
                    budget.put(self.root, event["day"], key, damaged)
                    self.check_unverified()

    def test_review_damaged_event(self):
        self.damaged_events("review", ("timestamp", "model", "day", "finished_at", "diagnostic"))

    def test_summary_damaged_event(self):
        self.damaged_events("summary", ("timestamp", "model", "day", "input_contract_hashes", "finished_at"))

    def test_review_damaged_record(self):
        self.seed()
        self.expire()
        self.advance(3600)
        path, = (self.root / "research-reviews").glob("*/*.json")
        saved = read(path)
        for field in ("day", "request_id", "key", "model", "evaluated_at", "cache_key", "attempts"):
            with self.subTest(field=field):
                write(path, {k: v for k, v in saved.items() if k != field})
                self.check_unverified()

    def test_legacy_summary_with_diagnostic(self):
        self.seed()
        self.expire("summary")
        (key, event), = [(k, e) for k, e in self.records().items() if e["mode"] == "persist"]
        for field in ("request_sent", "expiration_cause", "reservation_version"):
            del event[field]
        self.assertEqual(event["diagnostic"]["request_id"], key)
        budget.put(self.root, event["day"], key, event)
        self.advance(3600)
        self.check_unverified()

    def manual_hold(self, expected):
        send = Mock(side_effect=AssertionError)
        report, code = dp.evaluate_research.run(
            "evaluate", self.root, "fixture", json.loads(dp.PROFILE.read_text()), dp.review_settings(),
            json.loads(dp.GEMINI.read_text()), self.root, self.transaction, send=send, daily_retry_at=None)
        self.assertEqual(code, 1)
        self.assertEqual(report["papers"][0]["retry_state"], expected)
        self.assertEqual(report["usage"]["requests"], 0)
        send.assert_not_called()

    def test_manual_expiration_holds(self):
        self.seed()
        self.expire()
        self.manual_hold("cooldown")
        self.advance(7*86400)
        self.manual_hold("transient_window_expired")
        (key, event), = self.records().items()
        budget.put(self.root, event["day"], key, dict(event, request_sent=True))
        self.manual_hold("reservation_unverified")

    def test_manual_timeout(self):
        self.seed()
        self.error = TimeoutError()
        self.phase()
        self.advance(3600)
        self.manual_hold("api_unknown")

    def test_summary_cooldown_boundary(self):
        self.seed()
        self.expire("summary")
        self.advance(3599)
        self.assertEqual(self.phase()["recovery_work"], {"cooldown": 1})
        self.assertFalse(self.calls)
        self.advance(1)
        self.assertEqual(self.phase()["summary_requests"], 1)
        self.assertEqual(self.calls, ["summary"])

    def test_mixed_summary_daily_limit(self):
        self.seed()
        error = Exception()
        error.code = 503
        for i in range(3):
            if i == 1:
                self.expire("summary")
            else:
                with patch.object(self, "summary_api", side_effect=error):
                    self.assertIn("transient_stopped", self.phase()["signals"])
            self.advance(3600)
        self.assertEqual(self.phase()["recovery_work"], {"budget": 1})
        self.assertFalse(self.calls)

    def test_scan_only_manual_holds_are_partial(self):
        for kind in ("reservation_unverified", "api_unknown"):
            def bind(*args):
                args[-1][str(DAY)] = {kind: 1}

            with (chdir(self.root), patch.dict(os.environ, GITHUB_RUN_ID="1", GITHUB_STEP_SUMMARY="",
                                               GITHUB_EVENT_NAME="test"),
                  patch("sys.argv", ["pipeline", "recover", "--first-day", str(DAY)]),
                  patch.object(dp, "update", side_effect=lambda code, dry, fn: fn(self.root)),
                  patch.object(dp, "bind_dispatch", side_effect=bind)):
                self.assertEqual(dp.main(), 1)
            saved = json.loads((self.root / "daily-pipeline.json").read_text())
            self.assertEqual((saved["outcome"], saved["signals"]), ("partial", [kind]))

    def check_summary_group_time(self, remaining):
        self.seed(4)
        self.phase(review_clock=Mock(side_effect=[0, 0, 0, 0, 297]),
                   summary_clock=Mock(side_effect=[0, 297, 297]))
        with patch.object(dp, "clock") as clock:
            clock.monotonic.side_effect = [0, 300 - remaining]
            report = self.phase()
        self.assertEqual(report["summary_stops"][-1], "time_deferred")
        self.assertIn("time_deferred", report["signals"])
        self.assertEqual(self.calls, ["summary", "summary", "review"])

    def test_summary_group_subsecond(self):
        self.check_summary_group_time(0.5)

    def test_summary_group_three_seconds(self):
        self.check_summary_group_time(3)
