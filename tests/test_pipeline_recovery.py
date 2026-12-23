"""二度の準備停止と配信・別日復旧を合成履歴だけで検証する。"""
import json
import os
from datetime import datetime, timedelta
from functools import partial
from unittest.mock import patch

from test_daily_pipeline import DailyFixture, DAY, END, START, dp, paper_path, read, write, response


class Unavailable(Exception):
    code = 503


class RecoveryTests(DailyFixture):
    def setUp(self):
        super().setUp()
        self.now = END - timedelta(minutes=95)
        self.calls = []

        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.now.astimezone(tz)

        for module in (dp.summarize, dp.evaluate_research, dp.selected_summaries):
            self.enterContext(patch.object(module, "datetime", Frozen))

    def run_phase(self, phase, day=DAY, fail_at=0, summary_error=False):
        def review(model, payload, *args):
            self.calls.append(("review", [p["arxiv_id"] for p in json.loads(payload)["papers"]]))
            if sum(k == "review" for k, _ in self.calls) == fail_at:
                raise Unavailable
            return self.review(model, payload)

        def summary(model, payload, options):
            identifier = json.loads(payload)[0]["arxiv_id"]
            self.calls.append(("summary", identifier))
            if summary_error:
                raise Unavailable
            return json.dumps(dict(papers=[response(identifier)])), {}

        self.calls.clear()
        tx = lambda fn: fn(self.root)
        return dp.pipeline(day, phase, tx, tx, self.now,
                           evaluate=partial(dp.evaluate_research.run, send=review),
                           summarize_fn=partial(dp.summarize.execute, send=summary), send=self.webhook)

    def seed(self, count=6):
        for n in range(1, count+1):
            self.paper(n)
        self.commit()
        report = self.run_phase("prepare", fail_at=2)
        self.assertEqual(report["review_stop"], "http_503")
        self.assertEqual(report["counts"]["selected"], 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(report["summary_requests"], 0)

    def test_runs_34_to_37(self):
        self.seed()
        cooling = self.calls[-1][1]
        self.now += timedelta(minutes=57)
        second = self.run_phase("prepare", fail_at=1)
        self.assertEqual([k for k, _ in self.calls], ["summary", "summary", "review"])
        self.assertTrue(set(cooling).isdisjoint(self.calls[-1][1]))
        self.assertEqual(second["review_stop"], "http_503")
        self.assertEqual(second["counts"]["summary_complete"], 2)
        self.now = END
        for _ in range(2):
            published = self.run_phase("publish")
            self.assertFalse(self.calls)
            self.assertEqual(published["delivery"], {"sent": 2})
            self.assertIn("transient_hold", published["signals"])
            self.assertEqual(dp.exit_code(published), 0)
        self.assertEqual(len(self.paper_calls()), 2)
        self.assertEqual(self.webhook.call_count, 3)
        self.paper(99, START-3*dp.DAY)
        self.commit()
        self.now += timedelta(hours=2)
        recovery = self.run_phase("recover", DAY-3*dp.DAY, fail_at=1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(dp.exit_code(recovery), 1)

    def test_summary_failure_prevents_review(self):
        self.seed()
        self.now = END
        report = self.run_phase("recover", summary_error=True)
        self.assertEqual([k for k, _ in self.calls], ["summary"])
        self.assertEqual(dp.exit_code(report), 1)

    def test_cooldown_and_limit(self):
        self.paper(1)
        self.commit()
        for minute, expected in [(0, 1), (59, 0), (60, 1), (120, 1), (180, 1), (240, 0)]:
            self.now = END + timedelta(minutes=minute)
            self.run_phase("prepare", fail_at=1)
            self.assertEqual(len(self.calls), expected)

    def test_metadata_and_contract(self):
        self.paper(1)
        path = paper_path(self.root, "2612.00001")
        for change, count in [({"primary_category": None}, 1), ({"authors": ["A"]}, 0),
                              ({"primary_category": "math.AG"}, 1), ({"title": "B"}, 1)]:
            doc = read(path)
            doc["versions"]["1"]["metadata"].update(change)
            write(path, doc)
            self.commit()
            report = self.run_phase("prepare")
            self.assertEqual(report["evaluation_requests"], count)
            self.assertEqual(report["reused_evaluations"], 1-count)
            self.assertEqual(report["primary_changed"], ["2612.00001v1"] if
                             change.get("primary_category") else [])
        with patch.object(dp.independent_review, "VALIDATION", "different"):
            self.assertEqual(self.run_phase("prepare")["evaluation_requests"], 1)

    def test_deadline_and_unrecoverable(self):
        self.now = END
        first = DAY-6*dp.DAY
        for offset in range(7):
            day = first+offset*dp.DAY
            write(dp.ledger_path(self.root, day), dict(day=str(day), selections=[], published=True,
                  retryable=False, attempts=[]))
        self.paper(1, START-6*dp.DAY)
        self.paper(2, START-5*dp.DAY)
        self.commit()
        for d in (first+dp.DAY, first):
            self.run_phase("recover", d, fail_at=1)
            self.now += timedelta(minutes=61)
        self.assertEqual(dp.choose_day(self.root, "recover", first, self.now), first)
        self.assertEqual(dp.choose_day(self.root, "recover", first, END+dp.DAY), first+dp.DAY)
        self.run_phase("recover", first, summary_error=False)
        self.assertEqual(dp.choose_day(self.root, "recover", first, self.now), first+dp.DAY)

    def test_quality_exhausted_skips_day(self):
        self.seed(4)
        self.now += timedelta(minutes=1)
        for path in (self.root / "research-reviews").glob("*/*.json"):
            saved = read(path)
            if saved["status"] == "system_error":
                write(path, dict(saved, attempts=4))
        for path in (self.root / "papers").glob("*/*.json"):
            doc = read(path)
            doc["versions"]["1"].update(summary_status="failed", summary_attempts=2)
            write(path, doc)
        self.now = END
        self.run_phase("publish")
        self.assertIsNone(dp.choose_day(self.root, "recover", DAY, END))

    def test_billing_guard_and_reservation_failure(self):
        self.paper(1)
        self.commit()
        with patch.dict(os.environ, GEMINI_BILLING_DISABLED=""):
            self.run_phase("prepare")
            self.assertFalse(self.calls)
        with patch.object(dp.evaluate_research, "put", side_effect=OSError):
            with self.assertRaises(RuntimeError):
                self.run_phase("prepare")
        self.assertFalse(self.calls)
        self.webhook.assert_not_called()

    def test_exhausted_shared_quota_stops_before_new_review(self):
        self.seed()
        cfg = json.loads(dp.GEMINI.read_text())
        cfg["project_limits"]["rpd"] = 3  # 2予約済み。要約1件だけ可能。
        limits = self.root / "limits.json"
        limits.write_text(json.dumps(cfg))
        with patch.object(dp, "GEMINI", limits):
            report = self.run_phase("prepare")
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.calls[0][0], "summary")
            self.assertEqual(report["shared_budget"]["remaining"], 0)
            self.assertEqual(report["exit_code"], 1)
            self.assertIn("budget_limited", report["signals"])
            self.now = END
            published = self.run_phase("publish")
            self.assertEqual(published["delivery"], {"sent": 1})
            self.assertFalse(self.calls)
            self.assertIsNone(dp.choose_day(self.root, "recover", DAY, END))

    def test_partial_ranking_and_shared_summary_limit(self):
        for n in range(1, 15):
            self.paper(n)
        self.commit()
        report = self.run_phase("prepare", fail_at=7)
        self.assertEqual(report["review_status"]["evaluated"], 12)
        group, = dp.saved_groups(self.root, DAY)
        self.assertEqual([p["position"] for p in group["selected"]], list(range(1, 11)))
        self.assertEqual([p["arxiv_id"] for p in group["selected"]],
                         [f"2612.{n:05}" for n in range(1, 11)])
        self.now += timedelta(hours=1)
        report = self.run_phase("prepare")
        self.assertEqual(report["summary_requests"], 10)
        self.assertEqual(report["evaluation_requests"], 1)
        self.assertEqual(report["counts"]["selected"], 10)
        self.assertEqual(len(set(self.calls[i][1] for i in range(10))), 10)
        self.assertEqual(len(report["route_carryover"]), 4)

    def test_recover_sends_after_new_failure(self):
        self.seed()
        self.now = END
        report = self.run_phase("recover", fail_at=1)
        self.assertEqual(report["exit_code"], 1)
        self.assertIn("transient_stopped", report["signals"])
        self.assertEqual(report["delivery"], {"sent": 2})
        self.assertEqual(len(self.calls), 3)
        self.assertIn("今回の一時障害", report["notice_preview"])

    def test_missing_input_becomes_eligible(self):
        self.paper(1)
        path = paper_path(self.root, "2612.00001")
        doc = read(path)
        doc["versions"]["1"]["metadata"]["abstract"] = ""
        write(path, doc)
        self.commit()
        self.now = END
        report = self.run_phase("publish")
        self.assertTrue(report["retryable"])
        self.assertEqual(report["recovery_work"], {"missing_input": 1})
        self.assertIsNone(dp.choose_day(self.root, "recover", DAY, END))
        self.paper(1)
        self.assertEqual(dp.choose_day(self.root, "recover", DAY, END), DAY)

    def test_summary_finalize_failure_keeps_open_reservation(self):
        self.seed()
        with patch.object(dp.summarize, "finish", side_effect=OSError):
            with self.assertRaises(OSError):
                self.run_phase("prepare")
        self.assertEqual(len(self.calls), 1)
        ledger = dp.events(self.root, dp.quota_day(self.now))
        self.assertEqual(sum(e["status"] == "reserved" for e in ledger.values()), 1)
        self.now = END
        report = self.run_phase("publish")
        self.assertIn("reservation_pending", report["signals"])
        self.assertEqual(report["exit_code"], 1)
        self.assertFalse(self.calls)

    def test_corrupt_selection_stops_before_reservation(self):
        self.seed()
        path, = (self.root / "summary-selections" / str(DAY)).glob("*.json")
        group = read(path)
        group["selected"].reverse()
        write(path, group)
        with self.assertRaises(ValueError):
            self.run_phase("prepare")
        self.assertFalse(self.calls)

    def test_actions_outputs(self):
        import sys
        from contextlib import chdir
        self.seed()
        self.now = END
        report = self.run_phase("publish")
        summary = self.root / "summary.md"
        with chdir(self.root), patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary), GITHUB_EVENT_NAME="test"), \
                patch.object(sys, "argv", ["daily_pipeline.py", "publish", "--date", str(DAY)]), \
                patch.object(dp, "pipeline", return_value=report):
            self.assertEqual(dp.main(), 0)
        artifact = json.loads((self.root / "daily-pipeline.json").read_text())
        self.assertEqual(artifact["outcome"], "partial")
        self.assertIn("transient_hold", artifact["signals"])
        self.assertNotIn("transient_stopped", artifact["signals"])
        self.assertIn("exit_code　0", summary.read_text())
        self.assertIn("transient_hold", summary.read_text())

    def test_ready_delivery_precedes_summary_and_review(self):
        first = DAY - 2*dp.DAY
        self.now = END
        for n in range(3):
            self.paper(1+n, START-n*dp.DAY)
        self.commit()
        self.run_phase("publish", first)
        self.run_phase("prepare", DAY-dp.DAY, summary_error=True)
        self.run_phase("publish", DAY-dp.DAY)
        self.run_phase("prepare")
        self.now += timedelta(hours=1)
        scan = {}
        self.assertEqual(dp.bind_dispatch(self.root, "777", "recover", first, self.now, scan), DAY)
        self.assertEqual(scan[str(first)], {"review": 1})
        self.assertEqual(scan[str(DAY-dp.DAY)], {"summary": 1})
        self.assertEqual(scan[str(DAY)], {"delivery": 1})
        self.run_phase("recover")
        self.assertEqual(dp.choose_day(self.root, "recover", first, self.now), DAY-dp.DAY)
        self.assertEqual(dp.bind_dispatch(self.root, "777", "recover", first, self.now), DAY)
        self.run_phase("recover")
        self.assertEqual(len(self.paper_calls()), 1)

    def test_summary_transport_error_halts_current_execution(self):
        self.seed()
        with patch.object(dp.summarize, "api_failure", return_value="transport_error"):
            report = self.run_phase("prepare", summary_error=True)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(report["summary_stops"], ["transport_error"])
        self.assertEqual(report["exit_code"], 1)

    def test_cache_identity_and_corrupt_attribution(self):
        self.paper(1)
        self.commit()
        self.run_phase("prepare")
        path, = (self.root / "research-reviews").glob("*/*.json")
        saved = read(path)
        profile = json.loads(dp.PROFILE.read_text())
        model = dp.summarize.SMOKE_MODEL

        def key(name):
            rows, _ = dp.evaluate_research.candidates(self.root, profile, dp.review_settings(), "other", name)
            return rows[0]["cache_key"]

        self.assertEqual(key(model), saved["cache_key"])
        self.assertNotEqual(key("different"), saved["cache_key"])
        profile["fields"][0]["terms"].append("other")
        self.assertNotEqual(key(model), saved["cache_key"])
        write(path, dict(saved, key="2612.99999v1"))
        with self.assertRaises(ValueError):
            self.run_phase("prepare")
        self.assertFalse(self.calls)

    def update_metadata(self, **changes):
        for path in (self.root / "papers").glob("*/*.json"):
            doc = read(path)
            doc["versions"]["1"]["metadata"].update(changes)
            write(path, doc)
        self.commit()

    def supplemented(self):
        for n in range(1, 5):
            self.paper(n)
        self.update_metadata(primary_category=None)
        report = self.run_phase("prepare", fail_at=2)
        self.assertEqual(report["counts"]["selected"], 2)
        self.update_metadata(primary_category="math.AG")
        self.now += timedelta(minutes=57)
        return report["selections"][0]

    def scan(self):
        scan = {}
        self.assertEqual(dp.choose_day(self.root, "recover", DAY, self.now, scan), DAY)
        return scan[str(DAY)]

    def test_r1_01_second_prepare_summary_503(self):
        original = self.supplemented()
        second = self.run_phase("prepare", summary_error=True)
        self.assertEqual(second["counts"]["selected"], 2)
        self.assertEqual(dp.state(self.root, DAY)["prepared"], [original])
        self.assertEqual(second["summary_stops"], ["http_503"])
        self.assertEqual(second["evaluation_requests"], 0)
        self.now = END
        self.assertEqual(self.run_phase("publish")["counts"]["selected"], 2)
        self.assertFalse(self.calls)
        self.now += timedelta(hours=2)
        report = self.run_phase("recover", fail_at=1)
        self.assertEqual([k for k, _ in self.calls], ["summary", "summary", "review"])
        self.assertEqual(report["delivery"], {"sent": 2})
        self.assertEqual(report["review_stop"], "http_503")
        self.assertEqual(report["reused_evaluations"], 0)

    def test_r1_02_publish_without_second_prepare(self):
        original = self.supplemented()
        self.now = END
        report = self.run_phase("publish")
        self.assertEqual(report["selections"], [original])
        self.assertFalse(self.calls)
        self.assertEqual(self.scan(), {"review": 4, "summary": 2})
        self.now += timedelta(hours=2)
        report = self.run_phase("recover", fail_at=1)
        self.assertEqual(report["delivery"], {"sent": 2})
        self.assertEqual(self.calls[0][0], "summary")

    def test_r1_03_cooldown_retains_both(self):
        self.supplemented()
        self.run_phase("prepare", summary_error=True)
        self.now += timedelta(minutes=59)
        report = self.run_phase("publish")
        self.assertEqual(report["delivery_pending"], 2)
        self.assertEqual(self.scan(), {"summary": 1, "cooldown": 1, "review": 4})
        self.run_phase("recover", fail_at=1)
        self.assertEqual(self.calls[0], ("summary", "2612.00002"))
        self.assertEqual(len(self.calls), 2)

    def test_r1_04_exact_cooldown_boundary(self):
        self.supplemented()
        self.run_phase("prepare", summary_error=True)
        self.now += timedelta(minutes=60)
        self.run_phase("publish")
        self.assertEqual(self.scan()["summary"], 2)
        report = self.run_phase("recover", fail_at=1)
        self.assertEqual(report["summary_requests"], 2)
        self.assertEqual(report["delivery"], {"sent": 2})

    def test_r1_05_changed_title_or_abstract(self):
        original = self.supplemented()
        self.now = END
        for change in [dict(title="Changed"), dict(title="A curve", abstract="Changed.")]:
            self.update_metadata(**change)
            report = self.run_phase("publish")
            self.assertEqual(report["counts"]["selected"], 0)
            self.assertEqual(len(report["selection_holds"]), 2)
            for item in report["selection_holds"].values():
                self.assertEqual(item, dict(selection_id=original, reason="source_changed"))
            self.assertNotIn("summary", self.scan())
        self.run_phase("recover", fail_at=1)
        self.assertEqual([k for k, _ in self.calls], ["review"])
        self.assertFalse(self.paper_calls())

    def test_r1_06_new_scores_exclude_previous_selection(self):
        from test_independent_review import scored
        self.supplemented()
        self.now = END
        self.run_phase("publish")
        def below_threshold(model, payload):
            return json.dumps(dict(papers=[scored(p["arxiv_id"], R=10, F=10, I=10, L=10)
                                           for p in json.loads(payload)["papers"]])), {}
        with patch.object(self, "review", side_effect=below_threshold):
            report = self.run_phase("recover")
        self.assertEqual(report["review_status"], {"evaluated": 4})
        self.assertEqual(report["counts"]["selected"], 0)
        self.assertFalse(self.paper_calls())
        self.run_phase("recover")
        self.assertFalse(self.calls)
        self.assertFalse(self.paper_calls())

    def test_r1_07_current_ranking_precedes_old_at_daily_limit(self):
        self.supplemented()
        for n in range(5, 15):
            self.paper(n)
        self.commit()
        # 現在の10件だけの評価を確定し、選出保存直前の状態を作る。
        tx = lambda fn: fn(self.root)
        ids = [f"2612.{n:05}v1" for n in range(5, 15)]
        dp.evaluate_research.run("evaluate", self.root, "fixture", json.loads(dp.PROFILE.read_text()),
                                 dp.review_settings(), json.loads(dp.GEMINI.read_text()), self.root,
                                 tx, send=self.review, maximum=10, target_ids=ids)
        self.now = END
        report = self.run_phase("publish")
        self.assertEqual(report["counts"]["selected"], 10)
        self.assertEqual(report["outstanding"], ids)
        self.assertEqual(report["route_carryover"], ["2612.00001v1", "2612.00002v1"])
        self.assertEqual(self.scan()["summary"], 10)

    def test_r1_08_sent_unknown_and_other_owner(self):
        self.supplemented()
        self.now = END
        self.run_phase("publish")
        self.webhook.side_effect = [None, TimeoutError, None]
        report = self.run_phase("recover", fail_at=1)
        self.assertEqual(report["delivery"], {"sent": 1, "unknown": 1})
        self.webhook.side_effect = None
        write(dp.deliver_digest.path(self.root, str(DAY-dp.DAY)),
              dict(papers={"2612.00003": dict(selection_id="other", parts=[dict(status="sent")])}))
        self.now += timedelta(hours=2)
        report = self.run_phase("recover")
        self.assertEqual([v for k, v in self.calls if k == "summary"], ["2612.00004"])
        self.assertEqual(report["delivery"], {"sent": 2, "unknown": 1})
        self.assertEqual(len(set(self.paper_calls())), 3)
        self.assertEqual(len(self.paper_calls()), 3)

    def test_r1_09_published_legacy_prepared_only(self):
        original = self.supplemented()
        self.now = END
        for selections in ([original], []):
            write(dp.ledger_path(self.root, DAY), dict(day=str(DAY), published=True, retryable=True,
                  attempts=[], prepared=[original], selections=selections))
            self.assertEqual(self.scan()["summary"], 2)
        self.assertEqual(self.run_phase("recover", fail_at=1)["delivery"], {"sent": 2})

    def test_r1_10_scan_matches_execution_and_reselection(self):
        self.supplemented()
        self.now = END
        self.run_phase("publish")
        planned = self.scan()
        report = self.run_phase("recover")
        first_review = next(i for i, (kind, _) in enumerate(self.calls) if kind == "review")
        self.assertEqual(first_review, planned["summary"])
        self.assertEqual([v for k, v in self.calls if k == "summary"],
                         [f"2612.{n:05}" for n in range(1, 5)])
        self.assertEqual(report["review_status"], {"evaluated": 4})
        self.assertEqual(report["delivery"], {"sent": 4})
        self.assertEqual([k for k, _ in self.calls][:3], ["summary", "summary", "review"])
        self.run_phase("recover")
        self.assertEqual(len(self.paper_calls()), 4)

    def test_r1_contract_change_holds_old_selection(self):
        self.supplemented()
        self.now = END
        with patch.object(dp.independent_review, "VALIDATION", "new"):
            report = self.run_phase("publish")
            self.assertEqual(len(report["selection_holds"]), 2)
            self.assertNotIn("summary", self.scan())
            self.run_phase("recover", fail_at=1)
        self.assertEqual([k for k, _ in self.calls], ["review"])

    def test_r1_partial_delivery_does_not_revive_excluded_sibling(self):
        from test_independent_review import scored
        self.supplemented()
        self.run_phase("prepare", summary_error=True)
        self.now = END
        self.run_phase("publish")
        # 先頭は待機中。後続の1件だけ同一選出から送信する。
        first = self.run_phase("recover", fail_at=1)
        self.assertEqual(first["delivery"], {"sent": 1})
        owner = read(dp.deliver_digest.path(self.root, str(DAY)))["papers"]["2612.00002"]
        self.now += timedelta(hours=2)

        def below_threshold(model, payload):
            return json.dumps(dict(papers=[scored(p["arxiv_id"], R=10, F=10, I=10, L=10)
                                           for p in json.loads(payload)["papers"]])), {}

        with patch.object(self, "review", side_effect=below_threshold):
            second = self.run_phase("recover")
        self.assertEqual(second["review_status"], {"evaluated": 4})
        self.assertEqual(second["counts"]["selected"], 1)
        self.assertEqual(second["delivery_pending"], 0)
        self.assertEqual(len(self.paper_calls()), 1)
        self.assertEqual(read(dp.deliver_digest.path(self.root, str(DAY)))["papers"],
                         {"2612.00002": owner})

    def test_r1_category_correction_is_not_null_completion(self):
        self.seed(4)
        self.update_metadata(primary_category="math.NT")
        self.now = END
        report = self.run_phase("publish")
        self.assertEqual(len(report["selection_holds"]), 2)
        self.assertIn("selection_held", report["signals"])
        self.assertNotIn("summary", self.scan())
        self.run_phase("recover", fail_at=1)
        self.assertEqual([k for k, _ in self.calls], ["review"])
