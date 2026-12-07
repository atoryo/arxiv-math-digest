"""保存履歴の縮約例を使い、一次選別と読み取り専用の集計を検証する。"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from research_screen import PROFILE, evaluate, screen, summary


class ResearchScreenTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(PROFILE.read_text())
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "papers" / "2612"
        self.folder.mkdir(parents=True)
        (self.root / "cursor.json").write_text("{}")

    def meta(self, title, abstract="We study this question.", category="math.AT"):
        return dict(
            title=title, abstract=abstract, categories=[category], primary_category=category, version=1
        )

    def save(self, id_, title, abstract="An abstract.", version=1, kind="new"):
        meta = self.meta(title, abstract) | {"version": version}
        doc = dict(
            schema_version=1,
            arxiv_id=id_,
            versions={
                str(version): dict(
                    metadata=meta,
                    announcements=[{"type": kind}],
                    summary_status="complete",
                    summary_result={"content": "旧要約"},
                )
            },
        )
        (self.folder / (id_ + ".json")).write_text(json.dumps(doc))

    def test_reference_titles_any_category(self):
        # 3論文の原題を使用。v4 の関連性と初版限定の対象条件を独立に検査する。
        for title, field in [
            ("Prisms and Prismatic Cohomology", "prismatic cohomology"),
            ("Rigid cohomology over Laurent series fields III", "rigid cohomology"),
            ("Arakelov motivic cohomology I", "motivic cohomology"),
            ("Mixed motives", "motives"),
            ("Arithmetic geometry", "arithmetic geometry"),
        ]:
            with self.subTest(title=title):
                r = evaluate(self.meta(title), self.cfg)
                self.assertGreaterEqual(r["score"], self.cfg["strong_threshold"])
                self.assertIn(field, r["fields"])
        self.save("1012.2523", "Arakelov motivic cohomology I", version=4, kind="replace")
        self.assertEqual(screen(self.root, self.cfg)["excluded"][0]["reason"], "revision_only")

    def test_ambiguous_words_category_and_context(self):
        for title in ("Prisms in optics", "Mapping class groups", "Supermotives", "Prismatoids"):
            r = evaluate(self.meta(title, category="math.AG"), self.cfg)
            self.assertEqual(r["score"], 8)
        self.assertEqual(evaluate(self.meta("Perfectoid rings and prisms"), self.cfg)["score"], 100)

    def test_normalization_and_repetition(self):
        for title in (r"$p$-adic cohomology", r"$\mathrm{p}$–adic cohomology", "Ｐ‐ＡＤＩＣ COHOMOLOGY"):
            self.assertEqual(evaluate(self.meta(title), self.cfg)["score"], 100)
        one = self.meta("Other", "Galois representation")
        repeated = one | {"abstract": "Galois representations, Galois representation"}
        self.assertEqual(evaluate(one, self.cfg)["score"], evaluate(repeated, self.cfg)["score"])
        self.assertGreater(
            evaluate(self.meta("Galois representations"), self.cfg)["score"],
            evaluate(one, self.cfg)["score"],
        )

    def test_read_only_population_cap_and_reproducible_audit(self):
        self.cfg.update(candidate_limit=1, audit_size=2)
        for i, title in enumerate(["Motives", "Rigid cohomology", "Category theory", "A", "B", "C"]):
            self.save(str(i), title, kind="cross")
        self.save("missing", "Motives", abstract=None)
        self.save("revised", "Motives", version=2, kind="replace")
        snapshot = {p: p.read_bytes() for p in self.folder.iterdir()}
        r = screen(self.root, self.cfg)
        self.assertEqual((r["saved"], r["evaluated"], len(r["excluded"])), (8, 7, 1))
        self.assertEqual(r["counts"], dict(strong=2, borderline=1, ordinary=3, insufficient=1))
        self.assertEqual((r["selected"], r["strong_overflow"]), (2, 1))
        rows = {x["arxiv_id"]: x for x in r["papers"]}
        self.assertTrue(rows["1"]["passed"])
        self.assertTrue(rows["2"]["over_limit"])
        self.assertFalse(rows["2"]["passed"])
        self.assertEqual(rows["missing"]["missing"], ["abstract"])
        self.assertTrue(rows["0"]["cross_only"])
        self.assertEqual(sum(r["score_histogram"].values()), r["evaluated"])
        self.assertEqual(len(r["audit_sample"]), 2)
        self.assertLessEqual(set(r["audit_sample"]), {"2", "3", "4", "5"})
        self.assertEqual(screen(self.root, self.cfg)["audit_sample"], r["audit_sample"])
        self.assertIn("有力 2", summary(r))
        self.assertEqual(snapshot, {p: p.read_bytes() for p in self.folder.iterdir()})

    def test_watch_author_and_profile_change(self):
        meta = self.meta("New topic") | {"authors": ["A. Example"]}
        self.cfg["watch_authors"] = ["A Example"]
        before = evaluate(meta, self.cfg)
        self.assertEqual(before["points"]["author"], 15)
        self.cfg["fields"][0]["terms"].append("new topic")
        self.assertGreater(evaluate(meta, self.cfg)["score"], before["score"])

    def test_one_population_with_mixed_versions_and_old_cross(self):
        self.save("2612.00001", "Motives")
        self.save("1905.08229", "Prisms", kind="cross")
        for path in self.folder.iterdir():
            doc = json.loads(path.read_text())
            entry = doc["versions"]["1"]
            entry["metadata"]["announcement_date"] = "2026-12-07"
            doc["versions"]["2"] = dict(entry, metadata=dict(entry["metadata"], version=2))
            path.write_text(json.dumps(doc))
        r = screen(self.root, self.cfg)
        self.assertEqual((r["saved"], r["evaluated"], r["selected"]), (2, 1, 1))
        self.assertEqual(r["excluded"][0]["reason"], "later_cross_listing")
        self.assertEqual(r["papers"][0]["version"], 1)

    def test_cross_category_and_no_minimum(self):
        meta = self.meta("Unrelated topic", category="cs.LO") | {"categories": ["cs.LO", "math.NT"]}
        self.assertEqual(evaluate(meta, self.cfg)["points"]["category"], 4)
        self.save("2612.00001", "Prisms in optics")
        r = screen(self.root, self.cfg)
        self.assertEqual(r["selected"], 0)
        self.assertEqual(r["counts"]["ordinary"], 1)
