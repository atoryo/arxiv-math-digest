"""連続生成・停止・管理操作を外部通信なしで確認する。"""

import json
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from test_gemini_summary import ID, response
from digest_history import paper_path, read, write
from gemini_summary import CONFIG
from summary_budget import day, events, available_in
from summarize import Blocked, SMOKE_MODEL, ShortLimit, execute
from summary_recovery import list_open, manage
from arxiv_sources import verification_paper, SourceError
from test_fetch_math import page
from xml.etree.ElementTree import SubElement
from arxiv_sources import A


class SeriesTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = json.loads(CONFIG.read_text())
        env = patch.dict(
            os.environ,
            GEMINI_BILLING_DISABLED="true",
            GEMINI_VERIFIED_FREE_MODELS=SMOKE_MODEL,
            GEMINI_API_KEY="test-secret",
        )
        env.start()
        self.addCleanup(env.stop)
        write(self.root / "cursor.json", {})
        for i, cat in enumerate(["math.NT", "math.AG", "math.CO"], 1):
            id_ = f"2612.0000{i}"
            entry = dict(
                summary_status="pending",
                metadata=dict(
                    arxiv_id=id_,
                    version=1,
                    title="Example",
                    abstract="Prismatic cohomology" if i == 1 else "Finite sets",
                    categories=[cat],
                    primary_category=cat,
                ),
                announcements=[dict(type="new")],
            )
            write(
                paper_path(self.root, id_),
                dict(arxiv_id=id_, first_seen_at="2026-12-01T00:00:00+00:00", versions={"1": entry}),
            )
        self.inputs = []

    def call(self, model, payload, options):
        self.assertEqual(model, SMOKE_MODEL)
        (p,) = json.loads(payload)
        self.inputs.append(p)
        return json.dumps({"papers": [response(p["arxiv_id"]) | {"version": p["version"]}]}), {}

    def run_mode(self, mode="persist", send=None, **kwargs):
        return execute(
            mode, self.cfg, self.root, lambda code, dry, fn: fn(self.root), send or self.call, **kwargs
        )

    def test_series_cap_and_resume(self):
        self.assertEqual(self.run_mode(max_papers=2), 0)
        self.assertEqual(len(self.inputs), 2)
        self.assertEqual([p["primary_category"] for p in self.inputs], ["math.NT", "math.AG"])
        self.assertEqual(self.inputs[0]["title"], "Example")
        self.assertEqual(self.inputs[0]["categories"], ["math.NT"])
        self.run_mode(max_papers=3)
        self.assertEqual(len(self.inputs), 3)

    def test_deadline(self):
        self.run_mode(max_papers=3, max_seconds=2, monotonic=Mock(side_effect=[0, 3]))
        self.assertFalse(self.inputs)

    def test_daily_cap(self):
        self.cfg["project_limits"]["rpd"] = 1
        self.run_mode(max_papers=3)
        self.assertEqual(len(self.inputs), 1)

    def test_short_limits(self):
        now = datetime.now(UTC)
        event = dict(timestamp=now.timestamp() - 12, day=str(day(now)), reserved_input=11)
        for rpm, tpm in [(1, 100), (3, 12)]:
            self.assertAlmostEqual(
                available_in([event], dict(rpm=rpm, tpm=tpm, rpd=5), now, 3), 78.01, places=2
            )
        sleeper = Mock()
        with patch("summarize.one", side_effect=[ShortLimit(2), (1, False)]) as calls:
            self.run_mode(sleep=sleeper, max_seconds=10)
            sleeper.assert_called_once_with(2)
            self.assertEqual(calls.call_count, 2)
        with patch("summarize.one", side_effect=ShortLimit(12)):
            self.run_mode(sleep=sleeper, max_seconds=10)
            self.assertEqual(sleeper.call_count, 1)

    def test_latch_and_explicit_unlock(self):
        for code in [401, 403, 402]:
            with self.subTest(code=code):
                exc = RuntimeError("secret")
                exc.code = code
                self.assertEqual(self.run_mode("smoke", send=Mock(side_effect=exc)), 1)
                with self.assertRaises(Blocked):
                    self.run_mode(max_papers=2)
                stop = read(self.root / "gemini-usage/control.json")["stop"]
                manage(self.root, "unlock", stop["request"], datetime.now(UTC))
        self.assertEqual(len(read(self.root / "gemini-usage/control.json")["history"]), 3)

    def test_recover_after_previous_success(self):
        def interrupt(model, payload, opts):
            if self.inputs:
                raise KeyboardInterrupt()
            return self.call(model, payload, opts)

        with self.assertRaises(KeyboardInterrupt):
            self.run_mode(send=interrupt, max_papers=3)
        now = datetime.now(UTC)
        ledger = events(self.root, day(now))
        (key,) = [k for k, e in ledger.items() if e["status"] == "reserved"]
        with patch("builtins.print") as printer:
            list_open(self.root)
            self.assertIn(key, str(printer.call_args_list))
        self.run_mode("recover", argument=key)
        self.assertEqual(events(self.root, day(now))[key]["status"], "released_unknown")
        self.run_mode(max_papers=3)
        self.assertEqual(len(events(self.root, day(now))), 4)
        self.assertEqual(len(set(p["arxiv_id"] for p in self.inputs)), 3)
        with self.assertRaises(ValueError):
            self.run_mode("recover", argument=key)

    def test_real_paper_isolated(self):
        root = page(1, 2)
        entry = root.find(A + "entry")
        SubElement(entry, A + "title").text = "Original"
        SubElement(entry, A + "summary").text = "Abstract text"
        SubElement(entry, A + "category", term="math.NT")
        client = Mock()
        client.get.return_value = root
        meta = verification_paper("2408.00001", client)
        with self.assertRaises(SourceError):
            verification_paper("2408.00001v1", client)
        initial = {p: p.read_bytes() for p in self.root.glob("papers/*/*")}
        with patch("summarize.verification_paper", return_value=meta):
            from contextlib import chdir

            with chdir(self.root):
                self.run_mode("paper", argument="2408.00001v2", max_papers=3)
        artifact = json.loads((self.root / "gemini-preview.json").read_text())
        self.assertEqual(artifact["source"]["version"], 2)
        self.assertEqual(artifact["source"]["title"], "Original")
        self.assertEqual(initial, {p: p.read_bytes() for p in self.root.glob("papers/*/*")})

    def test_sdk_does_not_retry_http_failure(self):
        try:
            import httpx2 as httpx
            from google import genai
        except ImportError:
            self.skipTest("要約 SDK は専用ワークフローで検証")
        from gemini_summary import generate

        handler = Mock(
            return_value=httpx.Response(503, json={"error": {"code": 503, "message": "test"}})
        )
        factory = genai.Client

        def client(**kwargs):
            kwargs["http_options"].client_args = {"transport": httpx.MockTransport(handler)}
            return factory(**kwargs)

        with patch.object(genai, "Client", side_effect=client):
            self.assertEqual(self.run_mode(max_papers=3, send=generate), 1)
        handler.assert_called_once()
        self.assertEqual(read(paper_path(self.root, ID))["versions"]["1"]["summary_failure"], "http_503")

    def test_identity_failure_stops(self):
        send = Mock(return_value=(json.dumps({"papers": [response("unknown")]}), {}))
        self.assertEqual(self.run_mode(max_papers=3, send=send), 1)
        self.assertEqual(
            read(paper_path(self.root, ID))["versions"]["1"]["summary_failure"], "identity_mismatch"
        )
        send.assert_called_once()
