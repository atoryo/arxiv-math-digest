"""独立評価の生成・保存と配信判定を、実通信なしで照合する。"""

import json
import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import test_secondary_review as legacy

import independent_review as independent
import review_routes
from secondary_review import batches, candidates, estimate, packet, validate
from summarize import SMOKE_MODEL


def scored(identifier, **values):
    return dict(
        arxiv_id=identifier,
        version=1,
        roles=[],
        rationale="主要結果を検討した。",
        uncertainty=None,
        inference=None,
        unknowns=[],
        **{k: dict(score=values.get(k, 85), evidence_ids=[1]) for k in independent.AXES},
    )


class IndependentContract(unittest.TestCase):
    setUp = legacy.ReviewTests.setUp
    generate = legacy.ReviewTests.generate
    execute = legacy.ReviewTests.execute

    def configure(self):
        self.cfg.update(
            method_version=independent.METHOD,
            output_tokens_per_paper=950,
            legacy_output_budget=500,
            registered_interests=[f["name"] for f in self.profile["fields"]],
        )
        return candidates(self.root, self.profile, self.cfg, "abc", SMOKE_MODEL)

    def test_axis_validation_and_attribution(self):
        rows, sources = self.configure()
        batch = [r for r in rows if r["key"] in sources][:2]
        valid = [scored(r["arxiv_id"]) for r in reversed(batch)]
        for field, value in [
            ("score", -5),
            ("score", 101),
            ("score", 54),
            ("score", True),
            ("score", 5.0),
            ("score", "5"),
            ("evidence_ids", []),
            ("evidence_ids", [1, 1]),
            ("evidence_ids", [2]),
            ("evidence_ids", [True]),
            ("evidence_ids", [1] * 4),
        ]:
            with self.subTest(field=field, value=value):
                papers = deepcopy(valid)
                papers[0]["R"][field] = value
                good, bad = validate(json.dumps(dict(papers=papers)), batch, sources, self.cfg)
                self.assertEqual(set(good), {batch[0]["key"]})
                self.assertEqual(set(bad), {batch[1]["key"]})
        valid[0]["I"] = dict(score=None, evidence_ids=[])
        valid[0]["R"] = dict(score=0, evidence_ids=[])
        good, bad = validate(json.dumps(dict(papers=valid)), batch, sources, self.cfg)
        self.assertFalse(bad)
        result = good[batch[1]["key"]]
        self.assertEqual(result["evidence_spans"], sources[batch[1]["key"]]["abstract_segments"])
        self.assertIsNone(result["I"]["score"])
        self.assertEqual(result["R"]["score"], 0)
        self.assertNotIn("total", result)

    def test_partial_retry_comparison_and_rule_change(self):
        old, _ = self.execute(maximum=2)
        rows, sources = self.configure()
        ids = old["run_ids"]

        def generate(model, payload, options, instruction, schema):
            self.assertIs(schema, independent.Output)
            self.assertEqual(instruction, independent.SYSTEM)
            papers = [scored(p["arxiv_id"]) for p in json.loads(payload)["papers"]]
            if self.sender.call_count == 1:
                self.assertEqual(len(papers), 2)
                papers[1]["R"]["score"] = 23
            else:
                self.assertEqual(len(papers), 1)
            return json.dumps(dict(papers=papers)), {"total_token_count": 10}

        self.sender = Mock(side_effect=generate)
        report, code = self.execute(regenerate=True, target_ids=ids)
        self.assertEqual(
            (code, report["usage"]["requests"], report["usage"]["regenerations"]), (0, 2, 1)
        )
        self.assertTrue(all(c["old_total"] == 100 for c in report["comparison"].values()))
        self.assertEqual(len(report["delivery"]), 2)
        policy = json.loads(review_routes.CONFIG.read_text())
        policy.update(limit=0, version="test")
        cached, _ = self.execute(mode="plan", policy=policy, target_ids=ids)
        self.assertEqual(cached["usage"]["requests"], 0)
        self.assertEqual(cached["planned_requests"], 0)
        self.assertEqual(len(cached["carryover"]), 2)
        self.assertEqual(self.sender.call_count, 2)
        batch = [r for r in rows if r["key"] in ids]
        limits = self.limits["models"][SMOKE_MODEL]
        groups, oversized = batches(
            batch, sources, self.profile, self.cfg, dict(limits, output_limit=950)
        )
        self.assertEqual(list(map(len, groups)), [1, 1])
        self.assertFalse(oversized)
        budget = estimate(packet(batch, sources, self.profile), cfg=self.cfg)
        self.assertGreater(report["usage"]["reserved_input"], budget)
        _, oversized = batches(batch, sources, self.profile, self.cfg, dict(limits, input_limit=100))
        self.assertEqual(oversized, batch)


class RouteTests(unittest.TestCase):
    def row(self, n, **scores):
        key = f"2612.{n:05}v1"
        return dict(
            key=key,
            status="evaluated",
            digest_date="2026-12-08",
            first_candidate_date="2026-12-07",
            result=scored(key[:-2], **scores),
        )

    def test_independent_routes_and_unknown(self):
        row = self.row(1, R=0, I=90, F=None, L=80, Q=65)
        report = review_routes.preview([row])
        states = report["routes"][row["key"]]
        self.assertEqual(
            [states[n]["state"] for n in ("direct", "related", "important", "learning")],
            ["below_threshold", "needs_review", "eligible", "needs_review"],
        )
        for q, reason in [(60, "low_Q"), (None, "missing_Q")]:
            row["result"]["Q"]["score"] = q
            report = review_routes.preview([row])
            self.assertEqual(report["routes"][row["key"]]["important"]["reason"], reason)
            self.assertEqual(report["delivery"], [])
        for status, expected in [
            ("failed", "failed"),
            ("unevaluated", "unevaluated"),
            ("insufficient", "unevaluated"),
        ]:
            row["status"] = status
            self.assertEqual(
                review_routes.preview([row])["routes"][row["key"]]["direct"]["state"], expected
            )

    def test_allocations_and_determinism(self):
        rows = [self.row(i) for i in range(13)]
        rows[12]["first_candidate_date"] = "2026-12-06"
        for case in (rows, list(reversed(rows))):
            result = review_routes.preview(case)
            self.assertEqual(result["delivery"], [rows[12]["key"]] + [r["key"] for r in rows[:9]])
            self.assertEqual(len(result["carryover"]), 3)
        # 他経路の空席を重要成果に回す。
        for row in rows:
            for axis in ("R", "F", "L"):
                row["result"][axis]["score"] = 0
        self.assertEqual(len(review_routes.preview(rows)["delivery"]), 10)
        # 全経路適格な先頭論文は後続経路の枠を使わない。
        rows = [self.row(0)] + [self.row(i, F=0, L=0, I=0) for i in range(1, 7)]
        rows += [self.row(i, R=0, I=0, L=0) for i in (7, 8)]
        rows += [self.row(i, R=0, F=0, L=0) for i in (9, 10)]
        rows += [self.row(11, R=40, F=0, I=0)]
        chosen = review_routes.preview(rows)["delivery"]
        self.assertEqual(chosen, [rows[i]["key"] for i in (0, 1, 2, 3, 7, 8, 9, 10, 11, 4)])


class RegressionSample(unittest.TestCase):
    def test_fixed_twelve(self):
        import os

        from evaluate_research import run
        from gemini_summary import CONFIG as GEMINI
        from research_screen import PROFILE
        from review_sample import FIXED, REGRESSION, sample
        from secondary_review import CONFIG

        if not os.getenv("REVIEW_FIXED_HISTORY") or not os.getenv("REVIEW_FIXED_DATA"):
            self.skipTest("固定した論文・履歴のチェックアウトを指定してください")
        data = Path(os.environ["REVIEW_FIXED_DATA"])
        history = Path(os.environ["REVIEW_FIXED_HISTORY"])
        profile = json.loads(PROFILE.read_text())
        output = sample(data, profile, FIXED)
        cfg = json.loads(CONFIG.read_text())
        cfg.update(
            method_version=independent.METHOD,
            legacy_output_budget=cfg["output_tokens_per_paper"],
            output_tokens_per_paper=cfg["independent_output_tokens_per_paper"],
        )
        report, code = run(
            "plan",
            data,
            FIXED,
            profile,
            cfg,
            json.loads(GEMINI.read_text()),
            history,
            self.fail,
            send=self.fail,
            maximum=12,
            target_ids=REGRESSION,
        )
        self.assertEqual((code, report["usage"]["requests"], report["run_requests"]), (0, 0, 6))
        self.assertEqual(report["status"], {"unevaluated": 12})
        self.assertEqual(report["run_output_budget"], 12 * 950)
        self.assertEqual(
            sorted(v["old_total"] for v in report["comparison"].values()),
            [0, 0, 0, 0, 5, 14, 15, 46, 55, 57, 57, 73],
        )
        self.assertEqual(len(output["papers"]), 12)
        for paper in output["papers"]:
            self.assertEqual(
                set(paper),
                {
                    "arxiv_id",
                    "version",
                    "title",
                    "primary_category",
                    "categories",
                    "abstract",
                    "abstract_segments",
                },
            )
            spans = paper["abstract_segments"]
            self.assertEqual("".join(s["text"] for s in spans), paper["abstract"])
            for span in spans:
                self.assertEqual(span["text"], paper["abstract"][span["start"] : span["end"]])
