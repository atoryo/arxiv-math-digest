"""指定3論文に由来する語句と縮約例を使うオフライン回帰テスト。"""

import json
import unittest

from test_gemini_summary import response
from gemini_summary import exclusion, validate
from math_quality import QualityError, prepare

PHI = r"$(\varphi,\nabla)$"
ELL = r"$\ell\neq p$"
FIELD = r"$\mathcal{E}_K^\dagger$"
RING = r"$\mathcal{R}_K$"
ID = "1503.02461"
# 利用者の報告にある表現から構成した縮約入力。Abstract 全文の転載ではない。
CURVES = "smooth (not necessarily proper) curves"
COEFF = "with coefficients"


def source(text, title="", identifier=ID, version=1):
    return dict(arxiv_id=identifier, version=version, title=title, abstract=text)


def claim(evidence):
    return dict(
        name=None,
        object="曲線",
        assumptions=["滑らか"],
        unnecessary_assumptions=["固有性"],
        conclusion="係数付きの場合にも成り立つ。",
        methods=[],
        evidence=evidence,
        unknowns=["証明の詳細"],
    )


def checked(paper, **fields):
    row = response(paper["arxiv_id"]) | {"version": paper["version"]} | fields
    return validate(json.dumps({"papers": [row]}, ensure_ascii=False), [paper])[paper["arxiv_id"]]


class FormulaTests(unittest.TestCase):
    def test_rigid_laurent_roundtrip(self):
        paper = source(f"{PHI}-modules over {FIELD}; {RING}; {ELL}.", f"Example {PHI}")
        payload, tables = prepare([paper])
        tokens = list(tables[ID])
        self.assertEqual(len(tokens), 5)
        self.assertNotIn("\\", payload[0]["abstract"] + payload[0]["title"])
        text = f"{tokens[2]} 上の {tokens[1]}-加群。比較条件は {tokens[4]}。再び {tokens[1]}。"
        result = checked(paper, summary=text, japanese_title=tokens[0])
        self.assertEqual(result["summary"], f"{FIELD} 上の {PHI}-加群。比較条件は {ELL}。再び {PHI}。")
        self.assertEqual(result["japanese_title"], PHI)
        self.assertEqual(result["quality"]["unused_in_summary"], [tokens[3]])
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_json_escape_damage(self):
        # 有効な JSON の単一エスケープは標準デコーダで改行になる。
        broken = json.loads(r'"\nabla, \neq"')
        self.assertEqual(broken, "\nabla, \neq")
        with self.assertRaisesRegex(QualityError, "control"):
            checked(source(PHI), summary="接続 " + broken)

    def test_unknown_damaged_and_foreign_tokens(self):
        papers = [source(PHI), source(ELL, identifier="1905.08229")]
        payload, _ = prepare(papers)
        for token in [
            "[[MATH_TOKEN_1_999]]",
            "[[MATH_T0KEN_1_001]]",
            "MATH_TOKEN_1_001",
            payload[1]["abstract"],
            "φ",
            r"\varphi",
        ]:
            with self.subTest(token=token), self.assertRaises(QualityError):
                checked(papers[0], summary="作用素 " + token)

    def test_delimiters_and_failed_extraction(self):
        for latex in [r"\(a_b\)", r"\[a^b\]", "$$a$$", r"$\mathcal{E}\_K^\dagger$"]:
            paper = source(latex)
            payload, _ = prepare([paper])
            self.assertEqual(
                checked(paper, summary="式" + payload[0]["abstract"])["summary"], "式" + latex
            )
        for bad in ["$x", r"\[a\)", r"\begin{align}x\end{align}", "[[MATH_TOKEN_1_001]]"]:
            with self.assertRaises(QualityError):
                prepare([source(bad)])

    def test_result_qualification_and_coefficients(self):
        paper = source(f"{CURVES}; {COEFF} {FIELD}.")
        masked, _ = prepare([paper])
        evidence = masked[0]["abstract"]
        result = checked(paper, results=[claim(evidence)])
        self.assertEqual(result["results"][0]["evidence"], paper["abstract"])
        self.assertEqual(result["results"][0]["unnecessary_assumptions"], ["固有性"])
        for claims in [
            [],
            [claim(evidence) | {"unnecessary_assumptions": []}],
            [claim(CURVES)],
            [claim(evidence + " extras")],
        ]:
            with self.subTest(claims=claims), self.assertRaises(QualityError):
                checked(paper, results=claims)

    def test_prismatic_and_arakelov_terminology(self):
        for paper, term, expected, bad in [
            (
                source(
                    "integral cohomology of formal schemes",
                    "Prisms and Prismatic Cohomology",
                    "1905.08229",
                ),
                "formal scheme",
                "形式スキーム",
                "積分的コホモロジー",
            ),
            (
                source("motivic cohomology", "Arakelov motivic cohomology I", "1012.2523", 4),
                "motivic cohomology",
                "モチーフ的コホモロジー",
                "动机的コホモロジー",
            ),
        ]:
            payload, tables = prepare([paper])
            self.assertEqual(tables[paper["arxiv_id"]], {})
            self.assertEqual(payload[0]["recommended_terms"][term], expected)
            self.assertNotIn("proper morphism", payload[0]["recommended_terms"])
            with self.assertRaisesRegex(QualityError, "terminology"):
                checked(paper, summary=bad)
            self.assertTrue(checked(paper, unknowns=[])["unknowns"])

    def test_completed_legacy_entry_stays_excluded(self):
        old = dict(
            metadata=dict(version=1, categories=["math.AG"]),
            announcements=[dict(type="new")],
            summary_status="complete",
            summary_result={"prompt_version": "abstract-ja-2", "content": {"summary": "既存"}},
        )
        snapshot = json.dumps(old)
        self.assertEqual(exclusion("1", old, 2), "complete")
        self.assertEqual(json.dumps(old), snapshot)

    def test_bad_input_is_recorded_before_reserving(self):
        import tempfile
        from datetime import UTC, datetime
        from pathlib import Path
        from digest_history import paper_path, read, write
        from gemini_summary import CONFIG
        from summarize import plan, SMOKE_MODEL

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = paper_path(root, ID)
            meta = source("Incomplete $x", "Example") | {"categories": ["math.AG"]}
            write(
                path,
                dict(
                    arxiv_id=ID,
                    first_seen_at=datetime.now(UTC).isoformat(),
                    versions={
                        "1": dict(
                            metadata=meta, summary_status="pending", announcements=[{"type": "new"}]
                        )
                    },
                ),
            )
            _, payload, event = plan(
                root,
                json.loads(CONFIG.read_text()),
                "persist",
                {SMOKE_MODEL},
                datetime.now(UTC),
                "offline",
            )
            self.assertIsNone(payload)
            self.assertEqual(event["input_error"], "latex_extraction_failed")
            self.assertEqual(read(path)["versions"]["1"]["summary_failure"], event["input_error"])
            self.assertFalse((root / "gemini-usage").exists())


class UnknownsTests(unittest.TestCase):
    def test_prisms_empty_unknowns_and_only_methods_null(self):
        # 1905.08229v1 の診断に合う縮約例。実際に null だった欄は不明。
        paper = source("We introduce prisms.", "Prisms and Prismatic Cohomology", "1905.08229")
        item = claim(paper["abstract"]) | {"unknowns": [], "assumptions": []}
        content = checked(
            paper, methods=None, assumptions="条件", prior_work="比較", unknowns=[], results=[item]
        )
        self.assertEqual(
            content["unknowns"], ["Abstract に基づく生成結果では、具体的な研究方法は未確認です。"]
        )
        self.assertEqual(content["quality"]["unknowns"], {"model_count": 0, "added": {"methods": 0}})
        self.assertEqual(content["results"][0]["unknowns"], [])
        self.assertEqual(content["results"][0]["assumptions"], [])
        self.assertIsNone(content["methods"])

    def test_multiple_nulls_preserve_model_notes_and_provenance_on_repetition(self):
        from math_quality import complete_unknowns

        existing = [
            "証明の適用範囲は未確認。",
            "Abstract に基づく生成結果では、数学的な仮定は未確認です。",
        ]
        content = checked(source("Example"), unknowns=existing)
        self.assertEqual(content["unknowns"][:2], existing)
        self.assertEqual(len(content["unknowns"]), 4)
        self.assertEqual(
            content["quality"]["unknowns"], {"model_count": 2, "added": {"methods": 2, "prior_work": 3}}
        )
        snapshot = json.loads(json.dumps(content))
        complete_unknowns(content)
        self.assertEqual(content, snapshot)
        for key in ("assumptions", "methods", "prior_work", "conclusions"):
            self.assertIsNone(content[key])

    def test_nonnull_fields_and_empty_lists(self):
        content = checked(
            source("Example"), assumptions="条件", methods="方法", prior_work="比較", unknowns=[]
        )
        self.assertEqual(content["unknowns"], [])
        self.assertEqual(content["quality"]["unknowns"], {"model_count": 0, "added": {}})

    def test_schema_errors_precede_completion(self):
        from gemini_summary import OutputError

        for updates, code in [
            ({}, "missing_field"),
            ({"unknowns": None}, "field_type"),
            ({"unknowns": [3]}, "field_type"),
        ]:
            row = response(ID)
            del row["unknowns"]
            with self.subTest(updates=updates), self.assertRaisesRegex(OutputError, code):
                validate(json.dumps({"papers": [row | updates]}), [source("Example")])
