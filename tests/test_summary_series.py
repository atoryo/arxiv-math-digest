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
from summary_retry import Attempt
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
        with patch("summarize.one", side_effect=[ShortLimit(2), Attempt([ID])]) as calls:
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

    def test_identity_failure_is_recorded_per_paper(self):
        send = Mock(return_value=(json.dumps({"papers": [response("unknown")]}), {}))
        self.assertEqual(self.run_mode(max_papers=3, send=send), 1)
        self.assertEqual(
            read(paper_path(self.root, ID))["versions"]["1"]["summary_failure"], "identity_mismatch"
        )
        self.assertEqual(send.call_count, 3)

    def ledger(self):
        return events(self.root, day(datetime.now(UTC)))

    def test_regenerate_japanese_and_reserve_twice(self):
        self.cfg["max_regenerations"] = 1
        calls = []

        def send(model, payload, opts):
            calls.append((payload, opts))
            records = list(self.ledger().values())
            self.assertEqual(sum(e["status"] == "reserved" for e in records), 1)
            if len(calls) == 1:
                return json.dumps({"papers": [response(ID) | {"summary": "ZZZ-original-output"}]}), {
                    "total_token_count": 17
                }
            return self.call(model, payload, opts)

        self.assertEqual(self.run_mode(send=send), 0)
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertIn("non_japanese_summary", calls[1][1]["detail"])
        self.assertIn('["papers", 0, "summary"]', calls[1][1]["detail"])
        self.assertNotIn("ZZZ-original-output", calls[1][1]["detail"])
        records = self.ledger()
        ((key, first),) = [(k, e) for k, e in records.items() if not e["retry_of"]]
        (second,) = [e for e in records.values() if e["retry_of"] == key]
        self.assertEqual(
            first["diagnostic"]["statistics"],
            dict(characters=19, japanese_characters=0, whitespace_only=False),
        )
        self.assertEqual(first["tokens"]["total_token_count"], 17)
        self.assertEqual((first["status"], second["status"]), ("failed", "success"))
        self.assertGreater(second["reserved_input"], first["reserved_input"])
        self.assertNotIn("ZZZ-original-output", json.dumps(records))
        self.assertEqual(read(paper_path(self.root, ID))["versions"]["1"]["summary_attempts"], 2)

    def test_local_failures_continue_and_do_not_reselect(self):
        self.cfg["max_regenerations"] = 1
        ids = []

        def send(model, payload, opts):
            identifier = json.loads(payload)[0]["arxiv_id"]
            ids.append(identifier)
            if identifier == ID:
                return "{", {}
            return self.call(model, payload, opts)

        with patch("builtins.print") as printer:
            self.assertEqual(self.run_mode(send=send, max_papers=3), 1)
        stats = json.loads(printer.call_args.args[1])
        self.assertEqual(
            (stats["success"], stats["failed"], stats["regenerations"], stats["reservations"]),
            (2, 1, 1, 4),
        )
        self.assertEqual(ids, [ID, ID, "2612.00002", "2612.00003"])
        self.assertEqual(self.run_mode(send=send, max_papers=3), 0)
        self.assertEqual(len(ids), 4)

    def test_retry_stops_at_daily_limit(self):
        self.cfg.update(max_regenerations=1)
        self.cfg["project_limits"]["rpd"] = 1
        send = Mock(return_value=("{", {}))
        with patch("builtins.print") as printer:
            self.assertEqual(self.run_mode(send=send, max_papers=3), 1)
        self.assertEqual(json.loads(printer.call_args.args[1])["stop"], "quota_limit")
        send.assert_called_once()
        self.assertEqual(len(self.ledger()), 1)

    def test_disabled_and_quality_on_second_attempt(self):
        from test_math_quality import claim

        send = Mock(return_value=("{", {}))
        self.assertEqual(self.run_mode(send=send), 1)
        send.assert_called_once()
        self.cfg["max_regenerations"] = 1
        # 先頭の論文は既に1回消費済み。別実行でも累積上限は2。
        self.assertEqual(self.run_mode(send=send), 1)
        self.assertEqual(send.call_count, 2)
        identifier = "2612.00002"
        outputs = Mock(
            side_effect=[
                ("{", {}),
                (
                    json.dumps(
                        {"papers": [response(identifier) | {"results": [claim("not in source")]}]}
                    ),
                    {},
                ),
            ]
        )
        self.assertEqual(self.run_mode(send=outputs), 1)
        second = next(e for e in self.ledger().values() if e["retry_of"])
        self.assertEqual(second["reason"], "evidence_not_in_abstract")
        self.assertIsNone(
            read(paper_path(self.root, identifier))["versions"]["1"]["summary_result"]["content"]
        )

    def test_system_failure_on_second_call_stops(self):
        self.cfg["max_regenerations"] = 1
        exc = RuntimeError("private details")
        exc.code = 429
        send = Mock(side_effect=[("{", {}), exc])
        self.assertEqual(self.run_mode(send=send, max_papers=3), 1)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(read(self.root / "gemini-usage/control.json")["stop"]["reason"], "http_429")
        with self.assertRaises(Blocked):
            self.run_mode(send=send)
        self.assertEqual(send.call_count, 2)

    def test_retry_reservation_and_finalize_conflicts(self):
        self.cfg["max_regenerations"] = 1
        send = Mock(return_value=("{", {}))
        for fail_at in (3, 4):
            count = 0

            def transaction(code, dry, fn):
                nonlocal count
                count += 1
                if count == fail_at:
                    raise RuntimeError("conflict")
                return fn(self.root)

            with self.assertRaises(RuntimeError):
                execute("persist", self.cfg, self.root, transaction, send, max_papers=3)
            if fail_at == 3:
                self.assertEqual(send.call_count, 1)
                self.assertEqual(len(self.ledger()), 1)
                # 次の論文を対象に確定失敗を再現する。
                path = paper_path(self.root, ID)
                doc = read(path)
                doc["versions"]["1"]["summary_attempts"] = 2
                write(path, doc)
            else:
                self.assertEqual(send.call_count, 3)
                (open_key,) = [k for k, e in self.ledger().items() if e["status"] == "reserved"]
                self.assertTrue(self.ledger()[open_key]["retry_of"])
                self.run_mode("recover", argument=open_key)
                self.assertEqual(self.ledger()[open_key]["status"], "released_unknown")

    def test_authentication_and_billing_never_regenerate(self):
        self.cfg["max_regenerations"] = 1
        for code in (401, 402, 403):
            with self.subTest(code=code):
                err = RuntimeError("secret")
                err.code = code
                send = Mock(side_effect=err)
                self.assertEqual(self.run_mode(send=send, max_papers=3), 1)
                send.assert_called_once()
                latch = read(self.root / "gemini-usage/control.json")["stop"]
                self.assertIsNone(self.ledger()[latch["request"]]["retry_of"])
                self.run_mode("unlock", argument=latch["request"])
