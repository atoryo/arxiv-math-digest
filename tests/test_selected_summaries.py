"""固定評価の再利用と、選出ID限定の生成・保存・停止を実通信なしで確認する。"""

import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import independent_review
from digest_history import paper_path, read, write
from evaluate_research import path_for, reserve
from gemini_summary import CONFIG
from research_screen import PROFILE
from review_sample import REGRESSION, FIXED
from secondary_review import CONFIG as REVIEW, candidates
from selected_summaries import inspect, selection, persist
from summarize import Blocked, execute, SMOKE_MODEL
from test_gemini_summary import response
from datetime import datetime, UTC
from summary_budget import events, day


class SelectedTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        write(self.root / "cursor.json", {})
        self.cfg = json.loads(CONFIG.read_text())
        self.cfg["max_regenerations"] = 0
        creds = patch.dict(
            os.environ,
            GEMINI_API_KEY="fixture-key",
            GEMINI_VERIFIED_FREE_MODELS=SMOKE_MODEL,
            GEMINI_BILLING_DISABLED="true",
        )
        creds.start()
        self.addCleanup(creds.stop)
        settings = json.loads(REVIEW.read_text())
        settings.update(
            method_version=independent_review.METHOD,
            output_tokens_per_paper=950,
            legacy_output_budget=500,
        )
        for n in range(12):
            identifier = f"2612.{n:05}"
            meta = dict(
                arxiv_id=identifier,
                version=1,
                title="A curve",
                abstract="We study curves.",
                primary_category="math.AG",
                categories=["math.AG"],
            )
            entry = dict(metadata=meta, announcements=[dict(type="new")], summary_status="pending")
            write(
                paper_path(self.root, identifier),
                dict(
                    arxiv_id=identifier,
                    first_seen_at="2026-12-07T10:00:00+00:00",
                    versions={"1": entry},
                ),
            )
        rows, _ = candidates(
            self.root, json.loads(PROFILE.read_text()), settings, "fixed", SMOKE_MODEL
        )
        for n, row in enumerate(rows):
            scores = {
                a: dict(score=95 if n < 11 else 0, evidence_ids=[1]) for a in independent_review.AXES
            }
            result = dict(scores, arxiv_id=row["arxiv_id"], version=1)
            write(
                path_for(self.root, row),
                dict(row, status="evaluated", request_id="req", result=result),
            )
        self.manifest = selection(self.root, self.root, "fixed", "reviews", "2026-12-08", self.cfg)
        self.calls = []

    def send(self, model, payload, options):
        (p,) = json.loads(payload)
        self.calls.append(p["arxiv_id"])
        return json.dumps({"papers": [response(p["arxiv_id"])]}), {}

    def generate(self, sender=None):
        return execute(
            "persist",
            self.cfg,
            self.root,
            lambda code, dry, fn: fn(self.root),
            sender or self.send,
            selection=self.manifest,
            max_papers=10,
        )

    def test_order_limit_reuse_and_provenance(self):
        ids = [t["arxiv_id"] for t in self.manifest["selected"]]
        self.assertEqual((len(ids), len(self.manifest["carryover"])), (10, 1))
        persist(self.root, self.manifest)
        self.assertEqual(self.generate(), 0)
        self.assertEqual(self.calls, ids)
        saved = read(next(self.root.glob("summary-selections/*/*.json")))
        self.assertEqual(saved["selected"], self.manifest["selected"])
        self.assertEqual(inspect(self.root, self.manifest, self.cfg)["reused"], 10)
        self.assertEqual(self.generate(Mock(side_effect=AssertionError)), 0)
        self.assertEqual(len(events(self.root, day(datetime.now(UTC)))), 10)
        path = paper_path(self.root, ids[0])
        doc = read(path)
        doc["versions"]["1"]["summary_result"]["input_contract_hash"] = "old"
        write(path, doc)
        self.assertEqual(inspect(self.root, self.manifest, self.cfg)["planned_requests"], 1)
        self.generate()
        self.assertEqual(self.calls, ids + [ids[0]])
        self.assertEqual(len(list(self.root.glob("summary-archive/*.json"))), 1)

    def test_empty_and_version_mismatch(self):
        original = self.manifest
        self.manifest = selection(self.root, self.root, "fixed", "reviews", "2026-12-09", self.cfg)
        self.assertEqual(self.generate(), 0)
        self.assertEqual(inspect(self.root, self.manifest, self.cfg)["planned_requests"], 0)
        self.manifest = original
        self.manifest["selected"][0]["version"] = 2
        with self.assertRaises(Blocked):
            self.generate()
        self.assertFalse(list(self.root.glob("gemini-usage/*.json")))
        self.assertFalse(self.calls)

    def test_partial_failure(self):
        def send(*args):
            text, tokens = self.send(*args)
            return ("{" if len(self.calls) == 1 else text), tokens

        self.assertEqual(self.generate(send), 1)
        report = inspect(self.root, self.manifest, self.cfg)
        self.assertEqual(report["reused"], 9)
        self.assertEqual(report["papers"][0]["last_status"], "failed")
        self.assertEqual(report["papers"][0]["failure"], "json_syntax")

    def test_quota_and_stop(self):
        self.cfg["project_limits"]["rpd"] = 1
        self.assertEqual(self.generate(), 1)
        self.assertEqual(len(self.calls), 1)
        self.cfg["project_limits"]["rpd"] = 400
        error = RuntimeError("private")
        error.code = 403
        self.assertEqual(self.generate(Mock(side_effect=error)), 1)
        with self.assertRaises(Blocked):
            self.generate()
        self.assertEqual(len(events(self.root, day(datetime.now(UTC)))), 2)

    def test_headroom_blocks_review_leaves_shared_requests(self):
        settings = json.loads(REVIEW.read_text())
        settings["summary_rpd_headroom"] = 1
        self.cfg["project_limits"]["rpd"] = 1
        with self.assertRaises(Blocked):
            reserve(
                self.root,
                [{"key": "2612.10000v1", "cache_key": "unused", "legacy_key": "x"}],
                SMOKE_MODEL,
                100,
                self.cfg,
                "request",
                None,
                settings,
            )
        self.generate()
        self.assertEqual(len(self.calls), 1)


class FixedSelection(unittest.TestCase):
    @unittest.skipUnless(os.getenv("SELECTED_FIXED_REVIEWS"), "固定二次評価のコピーを指定してください")
    def test_cached_twelve(self):
        data = Path(os.environ["SELECTED_FIXED_DATA"])
        history = Path(os.environ["SELECTED_FIXED_REVIEWS"])
        cfg = json.loads(CONFIG.read_text())
        m = selection(
            data,
            history,
            FIXED,
            "c465df84990eaf471b46120d7892c57f2c4a1675",
            "2026-12-08",
            cfg,
            REGRESSION,
        )
        self.assertEqual(m["review_status"], {"evaluated": 12})
        self.assertEqual(
            [p["key"] for p in m["selected"]],
            ["2612." + n + "v1" for n in ("06352", "06353", "06363", "06709", "07621")],
        )
        report = inspect(history, m, cfg)
        self.assertEqual((report["planned_requests"], report["reused"]), (5, 0))
        self.assertTrue(all(p["reserved_input_estimate"] > 0 for p in report["papers"]))

        # 固定入力を使って、実運用と同じ予約・検証・確定経路を一時台帳だけで通す。
        with (
            TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                GEMINI_API_KEY="fixture-key",
                GEMINI_BILLING_DISABLED="true",
                GEMINI_VERIFIED_FREE_MODELS=SMOKE_MODEL,
            ),
        ):
            root = Path(tmp)
            write(root / "cursor.json", {})
            for key in REGRESSION:
                identifier = key.rsplit("v", 1)[0]
                write(paper_path(root, identifier), read(paper_path(history, identifier)))
            sent = []

            def send(model, payload, options):
                (item,) = json.loads(payload)
                sent.append(item["arxiv_id"] + "v" + str(item["version"]))
                return json.dumps({"papers": [response(item["arxiv_id"])]}), {}

            for _ in range(2):
                self.assertEqual(
                    execute(
                        "persist",
                        cfg,
                        root,
                        lambda code, dry, fn: fn(root),
                        send,
                        selection=m,
                        max_papers=10,
                    ),
                    0,
                )
            self.assertEqual(sent, [p["key"] for p in m["selected"]])
            self.assertEqual(inspect(root, m, cfg)["reused"], 5)
