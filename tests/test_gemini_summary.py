"""生成 API を呼ばず、実際の台帳ファイルと履歴形式で確認する。"""

import contextlib
import io
import json
import os
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from digest_history import paper_path, read, write
from gemini_summary import CONFIG, Summary, classify, validate
from summarize import SMOKE_MODEL, Blocked, execute, plan
from summary_budget import day, events, fits

NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
ID = "2612.00001"


def response(identifier=ID):
    result = dict.fromkeys(Summary.model_fields)
    return result | {
        "arxiv_id": identifier,
        "version": 1,
        "summary": "有限集合を数える。",
        "concepts": [],
        "unknowns": ["証明手法は不明。"],
        "results": [],
    }


class SummaryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = json.loads(CONFIG.read_text())
        self.path = paper_path(self.root, ID)
        self.meta = {
            "version": 1,
            "title": "Finite sets",
            "abstract": "We count finite sets.",
            "categories": ["math.CO"],
        }
        self.entry = {
            "summary_status": "pending",
            "metadata": self.meta,
            "announcements": [{"type": "cross"}],
        }
        write(self.root / "cursor.json", {})
        self.save()
        self.allowed = {SMOKE_MODEL}
        self.env = patch.dict(
            os.environ,
            GEMINI_API_KEY="fixture-secret",
            GEMINI_BILLING_DISABLED="true",
            GEMINI_VERIFIED_FREE_MODELS=SMOKE_MODEL,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def save(self):
        write(
            self.path,
            {"arxiv_id": ID, "versions": {"1": self.entry}, "first_seen_at": NOW.isoformat()},
        )

    def reserve(self, key="request", now=NOW):
        return plan(self.root, self.cfg, "persist", self.allowed, now, key)

    def test_grade(self):
        for title, category, grade in [
            ("Prismatic cohomology", "math.AG", "S"),
            ("x", "math.NT", "A"),
            ("x", "math.KT", "B"),
            ("x", "math.CO", "C"),
        ]:
            self.assertEqual(
                classify(self.meta | {"title": title, "categories": [category]}, self.cfg["rules"])[0],
                grade,
            )

    def test_filter_and_reservation(self):
        doc = read(self.path)
        doc["versions"]["2"] = self.entry | {"metadata": self.meta | {"version": 2}}
        write(self.path, doc)
        inputs, _, _ = self.reserve()
        self.assertEqual([p["arxiv_id"] for p in inputs], [ID])
        entries = read(self.path)["versions"]
        self.assertTrue(entries["1"]["summary_selection"]["initial_publication_uncertain"])
        self.assertEqual(entries["2"]["summary_selection"]["reason"], "revision")
        self.assertIsNone(self.reserve("second"))

    def test_output_validation(self):
        inputs = [{"arxiv_id": ID, "version": 1}, {"arxiv_id": "2612.00002", "version": 1}]
        a, b = response(), response("2612.00002")
        self.assertEqual(set(validate(json.dumps({"papers": [b, a]}), inputs)), {ID, "2612.00002"})
        for rows in (
            [a],
            [a, a],
            [a, b | {"version": 2}],
            [a, response("unknown")],
            [a, b | {"extra": 4}],
        ):
            with self.assertRaises(ValueError):
                validate(json.dumps({"papers": rows}), inputs)
        with self.assertRaises(ValueError):
            validate("{", inputs)

    def test_daily_reset(self):
        for month, hour in [(7, 7), (12, 8)]:
            reset = datetime(2026, month, 4, hour, tzinfo=UTC)
            self.assertNotEqual(day(reset), day(reset - timedelta(seconds=1)))
        for spring, hours in [
            (datetime(2026, 3, 8, 8, tzinfo=UTC), 23),
            (datetime(2026, 11, 1, 7, tzinfo=UTC), 25),
        ]:
            self.assertEqual(day(spring + timedelta(hours=hours - 1)), day(spring))
            self.assertNotEqual(day(spring + timedelta(hours=hours)), day(spring))

    def test_allowlist_and_fallback(self):
        self.cfg["routes"]["C"] = ["paid-model", SMOKE_MODEL]
        with self.assertRaises(Blocked):
            plan(self.root, self.cfg, "persist", {"paid-model"}, NOW, "bad")
        _, _, event = self.reserve()
        self.assertTrue(event["quality_may_differ"])
        self.assertEqual(event["model"], SMOKE_MODEL)

    def test_shared_and_model_limits(self):
        second = "gemini-3.1-flash-lite"
        self.allowed.add(second)
        self.cfg["models"][SMOKE_MODEL]["rpd"] = 1
        plan(self.root, self.cfg, "smoke", self.allowed, NOW, "old")
        _, _, event = self.reserve()
        self.assertEqual(event["model"], second)
        self.cfg["project_limits"]["rpd"] = 2
        with self.assertRaises(Blocked):
            plan(self.root, self.cfg, "smoke", self.allowed, NOW, "more")
        limits = {"rpm": 2, "rpd": 3, "tpm": 10}
        history = [event | {"reserved_input": 8}]
        self.assertFalse(fits(history, limits, NOW, 3))
        self.assertTrue(fits(history, limits, NOW + timedelta(seconds=91), 3))
        self.assertFalse(fits(history, limits | {"rpm": 1}, NOW, 1))

    def transaction(self, code, dry, fn):
        return fn(self.root)

    def test_success_and_no_repeat(self):
        send = Mock(return_value=(json.dumps({"papers": [response()]}), {"prompt_token_count": 12}))
        for _ in range(2):
            self.assertEqual(execute("persist", self.cfg, self.root, self.transaction, send), 0)
        send.assert_called_once()
        self.assertEqual(read(self.path)["versions"]["1"]["summary_status"], "complete")

    def test_errors_redacted_and_charged(self):
        for hours, code in enumerate((503, 429)):
            # 同じ論文の2回目は一時障害の待機時間を過ぎてから実行する。
            now = NOW + timedelta(hours=hours)
            err = RuntimeError("fixture-secret")
            err.code = code
            log = io.StringIO()
            with contextlib.redirect_stdout(log), patch("summarize.datetime", wraps=datetime) as clock:
                clock.now.return_value = now
                self.assertEqual(
                    execute("persist", self.cfg, self.root, self.transaction, Mock(side_effect=err)), 1
                )
            self.assertNotIn("fixture-secret", log.getvalue())
        records = events(self.root, day(now))
        self.assertEqual(len(records), 2)
        self.assertTrue(
            all(e["reserved_input"] > 0 and e["status"] == "failed" for e in records.values())
        )
        self.assertNotIn("fixture-secret", json.dumps(records))
        with self.assertRaises(Blocked):
            plan(self.root, self.cfg, "smoke", self.allowed, now, "blocked")

    def test_reservation_conflict_prevents_call(self):
        send = Mock()
        with self.assertRaises(RuntimeError):
            execute("persist", self.cfg, self.root, Mock(side_effect=RuntimeError("conflict")), send)
        send.assert_not_called()

    def test_no_api_in_plan(self):
        send = Mock()
        execute("plan", self.cfg, self.root, self.transaction, send)
        send.assert_not_called()
        self.assertFalse((self.root / "gemini-usage").exists())

    def test_late_cross_and_replacement(self):
        self.meta.update(arxiv_id="2601.00001", announcement_date="2026-12-06")
        self.save()
        self.assertIsNone(self.reserve())
        self.assertEqual(
            read(self.path)["versions"]["1"]["summary_selection"]["reason"], "later_cross_listing"
        )
        self.entry["announcements"] = [{"type": "replace-cross"}]
        self.save()
        self.assertIsNone(self.reserve())

    def test_configured_batch_and_age(self):
        other = "2612.00002"
        write(
            paper_path(self.root, other),
            {
                "arxiv_id": other,
                "versions": {"1": self.entry},
                "first_seen_at": (NOW - timedelta(days=40)).isoformat(),
            },
        )
        self.cfg["batch_size"] = 2
        args, _, _ = self.reserve()
        self.assertEqual([p["arxiv_id"] for p in args], [other, ID])

    def test_sdk_request_offline(self):
        try:
            import httpx2 as httpx
            from google import genai
        except ImportError:
            self.skipTest("SDK は要約専用依存。専用ワークフローで検証")
        from gemini_summary import generate

        calls = []

        def intercept(request):
            calls.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {
                                "role": "model",
                                "parts": [{"text": json.dumps({"papers": [response()]})}],
                            },
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 8,
                        "candidatesTokenCount": 20,
                        "totalTokenCount": 28,
                    },
                },
            )

        transport = httpx.MockTransport(intercept)
        factory = genai.Client

        def client(**kwargs):
            options = kwargs["http_options"]
            options.client_args = {"transport": transport}
            return factory(**kwargs)

        with patch.object(genai, "Client", side_effect=client):
            text, tokens = generate(SMOKE_MODEL, "[]", self.cfg["models"][SMOKE_MODEL])
        self.assertEqual(tokens["prompt_token_count"], 8)
        self.assertEqual(json.loads(text)["papers"][0]["arxiv_id"], ID)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("tools", calls[0])

    def test_interrupted_finalize_keeps_reservation(self):
        count = 0

        def transaction(code, dry, fn):
            nonlocal count
            count += 1
            if count == 2:
                raise RuntimeError("push conflict")
            return fn(self.root)

        send = Mock(return_value=(json.dumps({"papers": [response()]}), {}))
        with self.assertRaises(RuntimeError):
            execute("persist", self.cfg, self.root, transaction, send)
        self.assertEqual(read(self.path)["versions"]["1"]["summary_status"], "reserved")
        execute("persist", self.cfg, self.root, self.transaction, send)
        send.assert_called_once()

    def test_invalid_output_state(self):
        send = Mock(return_value=("not json", {"prompt_token_count": 8}))
        self.assertEqual(execute("persist", self.cfg, self.root, self.transaction, send), 1)
        entry = read(self.path)["versions"]["1"]
        self.assertEqual(entry["summary_failure"], "json_syntax")
        self.assertEqual(entry["summary_status"], "failed")
        self.assertEqual(entry["summary_result"]["request_tokens"]["prompt_token_count"], 8)
