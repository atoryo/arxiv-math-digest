"""過去の生応答を仮定せず、生成から保存までの各失敗を再現する。"""

import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_gemini_summary import response
from digest_history import write
from gemini_summary import CONFIG, SYSTEM, GenerationError, Output, OutputError, generate, validate
from math_quality import QualityError
from summarize import SMOKE_MODEL, execute, plan
from summary_budget import events, day

PRISMS = dict(
    arxiv_id="1905.08229",
    version=1,
    title="Prisms and Prismatic Cohomology",
    abstract="Prismatic cohomology",
    primary_category="math.AG",
    categories=["math.AG"],
)


class DiagnosticsTests(unittest.TestCase):
    def test_prisms_structured_output_errors(self):
        row = response(PRISMS["arxiv_id"])
        for content, code, path in [
            ("", "empty_response", []),
            ("{", "json_syntax", []),
            (
                {k: v for k, v in row.items() if k != "results"},
                "missing_field",
                ["papers", 0, "results"],
            ),
            (row | {"unknowns": None}, "field_type", ["papers", 0, "unknowns"]),
            (row | {"sensitive-extra-key": "secret"}, "extra_field", ["papers", 0, "<field>"]),
            (row | {"summary": ""}, "schema_validation", ["papers", 0, "summary"]),
            (row | {"summary": "English"}, "non_japanese_summary", ["papers", 0, "summary"]),
            (row | {"version": 2}, "identity_mismatch", ["papers", 0, "version"]),
        ]:
            with self.subTest(code=code), self.assertRaises(OutputError) as caught:
                validate(
                    json.dumps({"papers": [content]}) if isinstance(content, dict) else content, [PRISMS]
                )
            self.assertEqual(caught.exception.issues, [{"code": code, "path": path}])

    def test_paper_failure_artifact_contains_only_safe_metadata(self):
        secret = "test-private-material"
        cfg = json.loads(CONFIG.read_text())
        row = response(PRISMS["arxiv_id"]) | {secret: secret}
        with (
            TemporaryDirectory() as temp,
            chdir(temp),
            patch.dict(
                os.environ,
                GEMINI_API_KEY="credential-test",
                GEMINI_BILLING_DISABLED="true",
                GEMINI_VERIFIED_FREE_MODELS=SMOKE_MODEL,
                GEMINI_PAPER_DIAGNOSTICS="true",
            ),
        ):
            root = Path(temp)
            write(root / "cursor.json", {})
            log = StringIO()
            with redirect_stdout(log), patch("summarize.verification_paper", return_value=PRISMS):
                result = execute(
                    "paper",
                    cfg,
                    root,
                    lambda code, dry, fn: fn(root),
                    lambda *args: (json.dumps({"papers": [row]}), {"prompt_token_count": 668}),
                )
            self.assertEqual(result, 1)
            diagnostic = json.loads(Path("gemini-diagnostic.json").read_text())
            self.assertEqual(diagnostic["finish_reason"], "STOP")
            (event,) = events(root, day(datetime.now(UTC))).values()
            self.assertEqual(event["status"], "failed")
            self.assertEqual(event["diagnostic"], diagnostic)
            self.assertEqual(event["tokens"]["prompt_token_count"], 668)
            for value in (secret, "credential-test"):
                self.assertNotIn(value, json.dumps(event) + log.getvalue() + json.dumps(diagnostic))
            self.assertFalse(Path("gemini-preview.json").exists())

    def test_sdk_generation_end(self):
        try:
            from google.genai import types
        except ImportError:
            self.skipTest("要約 SDK は専用ワークフローで検証")
        config = json.loads(CONFIG.read_text())["models"][SMOKE_MODEL]
        with patch.dict(os.environ, GEMINI_API_KEY="test"), patch("google.genai.Client") as factory:
            models = factory.return_value.__enter__.return_value.models
            for candidates, code, finish in [
                ([], "empty_response", None),
                ([types.Candidate(finish_reason="MAX_TOKENS")], "generation_not_stop", "MAX_TOKENS"),
                ([types.Candidate(finish_reason="SAFETY")], "generation_not_stop", "SAFETY"),
            ]:
                models.generate_content.return_value = types.GenerateContentResponse(
                    candidates=candidates,
                    usage_metadata=types.GenerateContentResponseUsageMetadata(
                        candidates_token_count=997
                    ),
                )
                with self.assertRaises(GenerationError) as caught:
                    generate(SMOKE_MODEL, "[]", config)
                self.assertEqual((str(caught.exception), caught.exception.finish_reason), (code, finish))
                self.assertEqual(caught.exception.tokens["candidates_token_count"], 997)

    def test_rigid_reference_budget_and_evidence(self):
        source = PRISMS | dict(
            arxiv_id="1503.02461",
            abstract=r"smooth (not necessarily proper) curves: $\ell=p$ and $\ell\neq p$.",
        )
        cfg = json.loads(CONFIG.read_text())
        with TemporaryDirectory() as tmp:
            inputs, payload, event = plan(
                Path(tmp), cfg, "paper", {SMOKE_MODEL}, datetime.now(UTC), "req", source
            )
        (sent,) = json.loads(payload)
        pairs = list(sent["formula_reference"].items())
        self.assertEqual([latex for _, latex in pairs], [r"$\ell=p$", r"$\ell\neq p$"])
        self.assertNotIn(r"\ell", sent["abstract"])
        self.assertEqual(
            event["reserved_input"],
            len(
                (
                    SYSTEM
                    + event["options"]["detail"]
                    + payload
                    + json.dumps(Output.model_json_schema())
                ).encode()
            )
            + 512,
        )
        result = dict(
            name=None,
            object="曲線",
            assumptions=["滑らか"],
            unnecessary_assumptions=["固有性"],
            methods=[],
            conclusion="比較する。",
            evidence=sent["abstract"],
            unknowns=[],
        )
        row = response(source["arxiv_id"]) | {"results": [result], "summary": "条件は" + pairs[1][0]}

        def check():
            return validate(json.dumps({"papers": [row]}), inputs)[source["arxiv_id"]]

        self.assertEqual(check()["results"][0]["scope"], "abstract")
        self.assertEqual(check()["summary"], r"条件は$\ell\neq p$")
        self.assertEqual(check()["results"][0]["evidence"], source["abstract"])
        result["unnecessary_assumptions"] = []
        with self.assertRaisesRegex(QualityError, "missing_properness") as caught:
            check()
        self.assertEqual(caught.exception.path, ("papers", 0, "results"))
        result["evidence"] = "not an actual excerpt"
        with self.assertRaisesRegex(QualityError, "evidence_not") as caught:
            check()
        self.assertEqual(caught.exception.path, ("papers", 0, "results", 0, "evidence"))

    def test_generation_schema_has_no_scope(self):
        self.assertNotIn('"scope"', json.dumps(Output.model_json_schema()))

    def test_prisms_multiple_results_receive_verified_source_scope(self):
        # 1905.08229v1 の定義・サイト構成・比較に由来する縮約例。
        statements = [
            ("We introduce prisms.", "プリズムを導入する。"),
            (
                "We attach a ringed site to a p-adic formal scheme.",
                "形式スキームに環付きサイトを付随させる。",
            ),
            ("The cohomology specializes to other cohomology theories.", "他の理論への特殊化を与える。"),
        ]
        source = PRISMS | {"abstract": " ".join(text for text, _ in statements)}
        results = [
            dict(
                name=None,
                object=None,
                assumptions=[],
                unnecessary_assumptions=[],
                conclusion=ja,
                methods=[],
                evidence=text,
                unknowns=[],
            )
            for text, ja in statements
        ]
        row = response(source["arxiv_id"]) | {"results": results, "unknowns": []}
        content = validate(json.dumps({"papers": [row]}), [source])[source["arxiv_id"]]
        self.assertEqual(content["prompt_version"], "abstract-ja-7")
        self.assertEqual(content["summary_schema_version"], 2)
        self.assertEqual(len(content["results"]), len(results))
        for stored, generated in zip(content["results"], results, strict=True):
            start, end = stored["evidence_span"]
            self.assertEqual(source["abstract"][start:end], generated["evidence"])
            self.assertEqual(stored, generated | {"scope": "abstract", "evidence_span": [start, end]})

    def test_unsolicited_scope_is_rejected(self):
        from test_math_quality import claim

        result = claim("Prismatic cohomology") | {"scope": "abstract"}
        row = response(PRISMS["arxiv_id"]) | {"results": [result]}
        with self.assertRaisesRegex(OutputError, "extra_field"):
            validate(json.dumps({"papers": [row]}), [PRISMS])
