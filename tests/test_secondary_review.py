"""固定コミットの照合と、模擬モデル・一時台帳を使った評価経路の検証。"""

import json
import os
import sys
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from evaluate_research import run
from secondary_review import CONFIG, candidates, Output, OutputError, packet, validate, batches
from research_screen import PROFILE
from digest_history import write, paper_path, read
from summarize import SMOKE_MODEL
from gemini_summary import CONFIG as GEMINI
from summary_budget import day, events, put


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = json.loads(CONFIG.read_text())
        self.profile = json.loads(PROFILE.read_text())
        self.limits = json.loads(GEMINI.read_text())
        self.env = patch.dict(
            os.environ,
            GEMINI_API_KEY="secret-test-token",
            GEMINI_BILLING_DISABLED="true",
            GEMINI_VERIFIED_FREE_MODELS=SMOKE_MODEL,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        write(self.root / "cursor.json", {})
        for i, cat in enumerate(
            ["math.NT", "math.AG", "math.CO", "math.CT", "math.AT", "math.NT", "math.AG"]
        ):
            identifier = f"2612.0000{i}"
            metadata = dict(
                arxiv_id=identifier,
                version=1,
                title="Motives" if i == 0 else "Other",
                abstract="We study curves." if i != 6 else None,
                categories=[cat],
                primary_category=cat,
            )
            write(
                paper_path(self.root, identifier),
                dict(
                    arxiv_id=identifier,
                    first_seen_at="2026-12-07T00:00:00+00:00",
                    versions={"1": dict(metadata=metadata, announcements=[dict(type="new")])},
                ),
            )
        self.cfg["sample_size"] = 2
        self.cfg["batch_size"] = 5  # 既存の5件一括の検証条件
        self.sender = Mock(side_effect=self.generate)

    def generate(self, model, payload, options, instruction, schema):
        self.assertIs(schema, Output)
        self.assertNotIn("primary_pass", payload)
        results = []
        for p in json.loads(payload)["papers"]:
            results.append(
                dict(
                    arxiv_id=p["arxiv_id"],
                    version=p["version"],
                    direct=40,
                    foundation=20,
                    potential=20,
                    usefulness=15,
                    urgency=5,
                    fields=["数論"],
                    role="main",
                    rationale="直接関連する。",
                    evidence_ids=[1],
                    uncertainty="証明は未検証。",
                    unknowns=[],
                )
            )
        return json.dumps(dict(papers=results)), {"total_token_count": 100}

    def execute(self, mode="evaluate", **kwargs):
        return run(
            mode,
            self.root,
            "abc",
            self.profile,
            self.cfg,
            self.limits,
            self.root,
            lambda fn: fn(self.root),
            self.sender,
            **kwargs,
        )

    def test_plan_union_and_audit(self):
        r, code = self.execute("plan")
        self.assertEqual(code, 0)
        self.assertEqual(r["reasons"]["audit_sample"], 2)
        keys = [p["key"] for p in r["papers"]]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(
            all(p["reasons"] == ["audit_sample"] for p in r["papers"] if "audit_sample" in p["reasons"])
        )
        self.assertEqual(keys, [p["key"] for p in self.execute("plan")[0]["papers"]])
        self.assertEqual(r["status"]["insufficient"], 1)
        self.assertEqual(r["ranks"], {})
        self.sender.assert_not_called()

    def test_cache_reuse_limits_carryover_and_change(self):
        self.cfg["delivery_limit"] = 2
        initial = {p: p.read_bytes() for p in self.root.glob("papers/*/*.json")}
        r, code = self.execute()
        self.assertEqual(code, 0)
        self.assertEqual(r["ranks"], {"S+": 5})
        self.assertEqual((len(r["delivery"]), len(r["carryover"])), (2, 3))
        self.assertTrue(r["promoted"])
        self.assertEqual(self.sender.call_count, 1)
        self.assertEqual(self.execute()[0]["usage"]["requests"], 0)
        self.profile["version"] = "revised"
        self.assertEqual(self.execute()[0]["usage"]["requests"], 1)
        self.assertEqual(initial, {p: p.read_bytes() for p in initial})

    def test_strict_validation(self):
        rows, sources = candidates(self.root, self.profile, self.cfg, "abc", SMOKE_MODEL)
        batch = [p for p in rows if p["key"] in sources][:2]
        text, _ = self.generate("", packet(batch, sources, self.profile), {}, None, Output)
        valid = json.loads(text)["papers"]
        for change in ("id", "version", "duplicate", "missing", "range", "bool", "total", "quote"):
            with self.subTest(change=change):
                values = deepcopy(valid)
                if change == "id":
                    values[0]["arxiv_id"] = "other"
                if change == "version":
                    values[0]["version"] = 2
                if change == "duplicate":
                    values[1] = values[0]
                if change == "missing":
                    values.pop()
                if change == "range":
                    values[0]["urgency"] = 6
                if change == "bool":
                    values[0]["direct"] = True
                if change == "total":
                    values[0]["total"] = 100
                if change == "quote":
                    values[0]["evidence_ids"] = [999]
                text = json.dumps({"papers": values})
                if change in ("id", "version"):
                    with self.assertRaises(OutputError):
                        validate(text, batch, sources, self.cfg)
                else:
                    good, bad = validate(text, batch, sources, self.cfg)
                    self.assertEqual((len(good), len(bad)), (0, 2) if change == "duplicate" else (1, 1))
        valid[0].update(direct=0, foundation=0, potential=0, usefulness=0, urgency=0)
        result = validate(json.dumps({"papers": valid}), batch, sources, self.cfg)[0][batch[0]["key"]]
        self.assertEqual((result["total"], result["rank"]), (0, "C"))

    def test_retry_is_separately_reserved(self):
        def send(*args):
            if self.sender.call_count == 1:
                return "{", {}
            self.assertIn("json_syntax", args[2]["detail"])
            return self.generate(*args)

        self.sender.side_effect = send
        r, code = self.execute(regenerate=True)
        self.assertEqual((code, r["usage"]["requests"]), (0, 2))
        records = events(self.root, day(datetime.now(UTC)))
        second = next(e for e in records.values() if e["retry_of"])
        first = records[second["retry_of"]]
        self.assertEqual(first["reason"], "json_syntax")
        self.assertGreater(second["reserved_input"], first["reserved_input"])

    def test_bad_batch_and_system_stop(self):
        self.cfg["batch_size"] = 2

        def send(*args):
            if self.sender.call_count == 1:
                return "{", {}
            err = RuntimeError("private")
            err.code = 429
            raise err

        self.sender.side_effect = send
        r, code = self.execute()
        self.assertEqual((code, r["usage"]["requests"]), (1, 2))
        self.assertEqual(r["status"]["failed"], 2)
        self.assertFalse(r["ranks"])
        self.assertEqual(read(self.root / "gemini-usage/control.json")["stop"]["reason"], "http_429")
        self.assertEqual(self.execute()[0]["usage"]["requests"], 0)

    def test_shared_quota_and_output_splitting(self):
        now = datetime.now(UTC)
        put(
            self.root,
            day(now),
            "summary",
            dict(
                mode="persist",
                model=SMOKE_MODEL,
                day=str(day(now)),
                timestamp=now.timestamp(),
                reserved_input=500,
            ),
        )
        self.limits["project_limits"]["rpd"] = 1
        self.limits["models"][SMOKE_MODEL]["output_limit"] = self.cfg["output_tokens_per_paper"] * 2
        r, code = self.execute()
        self.assertEqual((code, r["planned_requests"], r["usage"]["requests"]), (1, 3, 0))
        self.sender.assert_not_called()

    @unittest.skipUnless(os.environ.get("REVIEW_FIXED_DATA"), "固定データを指定した検証で実行")
    def test_fixed_snapshot(self):
        rows, _ = candidates(
            Path(os.environ["REVIEW_FIXED_DATA"]),
            self.profile,
            json.loads(CONFIG.read_text()),
            "fixed",
            SMOKE_MODEL,
        )
        union = [r for r in rows if "audit_sample" not in r["reasons"]]
        self.assertEqual(
            (len(rows), len(union), sum(r["primary"]["passed"] for r in union)), (70, 60, 18)
        )
        self.assertEqual(len({r["key"] for r in rows}), 70)
        examples = {r["key"]: r["primary"]["passed"] for r in rows if r["regression_example"]}
        self.assertEqual(len(examples), 9)
        self.assertEqual(sum(examples.values()), 3)

    def test_decoded_secret_is_never_saved(self):
        def send(*args):
            text, tokens = self.generate(*args)
            return text.replace('"unknowns": []', '"unknowns": ["\\u0073ecret-test-token"]'), tokens

        self.sender.side_effect = send
        report, code = self.execute(regenerate=True)
        self.assertEqual((code, report["stop"], self.sender.call_count), (1, "unsafe_response", 1))
        self.assertNotIn("secret-test-token", json.dumps(report))
        for path in self.root.rglob("*.json"):
            self.assertNotIn("secret-test-token", path.read_text())

    def test_finalize_failure_blocks_repeat_and_preserves_reservation(self):
        calls = 0

        def transaction(fn):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("conflict")
            return fn(self.root)

        r, code = run(
            "evaluate",
            self.root,
            "abc",
            self.profile,
            self.cfg,
            self.limits,
            self.root,
            transaction,
            self.sender,
        )
        self.assertEqual(code, 1)
        self.assertEqual(r["status"]["reserved"], 5)
        self.assertEqual(self.execute()[0]["usage"]["requests"], 0)

    def test_daily_cap_is_separate_for_each_jst_window(self):
        path = paper_path(self.root, "2612.00000")
        doc = read(path)
        doc["first_seen_at"] = "2026-12-06T23:59:59+00:00"
        write(path, doc)
        self.cfg["delivery_limit"] = 1
        r, code = self.execute()
        self.assertEqual((code, len(r["delivery"]), len(r["carryover"])), (0, 2, 3))

    def mixed(self, *args):
        text, tokens = self.generate(*args)
        doc = json.loads(text)
        doc["papers"].reverse()
        doc["papers"][0]["rationale"] = "   "
        return json.dumps(doc), tokens

    def test_reordered_partial_and_targeted_manual_retry(self):
        self.sender.side_effect = self.mixed
        r, code = self.execute(maximum=2)
        self.assertEqual((code, r["stop"]), (1, "completed_with_failures"))
        self.assertEqual(r["status"]["evaluated"], 1)
        (bad,) = [x for x in r["papers"] if x["status"] == "failed"]
        self.assertEqual(bad["key"], r["run_ids"][1])
        self.assertIsNone(bad["result"])
        self.assertEqual(
            bad["issues"],
            [
                dict(
                    code="non_japanese_summary",
                    path=["papers", 0, "rationale"],
                    characters=3,
                    japanese_characters=0,
                    whitespace_only=True,
                )
            ],
        )
        first_key = bad["request_id"]
        event = events(self.root, day(datetime.now(UTC)))[first_key]
        self.assertEqual(event["status"], "partial")
        self.assertEqual(event["tokens"], {"total_token_count": 100})
        self.sender.side_effect = self.generate
        report, code = self.execute(retry_failed=r["run_ids"])
        self.assertEqual((code, report["run_ids"]), (0, [bad["key"]]))
        self.assertEqual(
            len(list((self.root / "research-review-attempts" / bad["cache_key"]).glob("*.json"))), 2
        )
        self.assertEqual(events(self.root, day(datetime.now(UTC)))[first_key], event)

    def test_retry_sends_only_failed_and_caps_requests(self):
        def send(*args):
            return self.mixed(*args) if self.sender.call_count == 1 else self.generate(*args)

        self.sender.side_effect = send
        r, code = self.execute(maximum=2, regenerate=True)
        self.assertEqual((code, r["usage"]["requests"], r["usage"]["regenerations"]), (0, 2, 1))
        first, second = r["usage"]["history"]
        self.assertEqual(second["retry_of"], first["request_id"])
        self.assertEqual(list(second["outcomes"]), [r["run_ids"][1]])
        self.assertEqual(len(events(self.root, day(datetime.now(UTC)))), 2)
        self.cfg["max_requests"] = 1
        self.sender.side_effect = self.mixed
        r, code = self.execute(maximum=2, regenerate=True)
        self.assertEqual((code, r["stop"], r["usage"]["requests"]), (1, "実行リクエスト上限", 1))

    def test_per_input_cap_and_commit_reuse(self):
        self.cfg["max_attempts_per_input"] = 1
        self.sender.side_effect = self.mixed
        r, code = self.execute(maximum=2, regenerate=True)
        self.assertEqual((code, r["stop"], r["usage"]["requests"]), (1, "論文別の累積予約上限", 1))
        self.sender.side_effect = self.generate
        changed, _ = run(
            "plan",
            self.root,
            "another-commit",
            self.profile,
            self.cfg,
            self.limits,
            self.root,
            lambda fn: fn(self.root),
            self.sender,
        )
        (good,) = [x for x in changed["papers"] if x["status"] == "evaluated"]
        self.assertEqual(good["evaluation_data_commit"], "abc")
        path = paper_path(self.root, good["arxiv_id"])
        doc = read(path)
        doc["versions"]["1"]["metadata"]["abstract"] += " New input."
        write(path, doc)
        plan, _ = self.execute("plan")
        updated = next(x for x in plan["papers"] if x["key"] == good["key"])
        self.assertNotEqual(updated["cache_key"], good["cache_key"])
        self.assertEqual(updated["status"], "unevaluated")

    def test_wait_and_deadline(self):
        self.cfg["max_seconds"] = 7  # 2秒待った後に予約余裕5秒を確保
        sleeper = Mock()
        with patch("evaluate_research.available_in", side_effect=[2, 0, 0, 0]):
            r, code = self.execute(maximum=1, clock=lambda: 0, sleep=sleeper)
        sleeper.assert_called_once_with(2)
        self.assertEqual((code, r["usage"]["requests"]), (0, 1))
        with patch("evaluate_research.available_in", return_value=6):
            r, code = self.execute(maximum=1, clock=lambda: 0, sleep=sleeper)
        self.assertEqual((code, r["stop"], r["usage"]["requests"]), (1, "短期上限の解除が期限外", 0))
        sleeper.assert_called_once()

    def test_auth_billing_and_partial_save_stop(self):
        for http in (401, 402, 403):
            err = RuntimeError("secret")
            err.code = http
            self.sender.side_effect = err
            r, code = self.execute(regenerate=True)
            self.assertEqual((code, r["usage"]["requests"]), (1, 1))
            self.assertIn(r["stop"], ("authentication", "billing_permission"))
            from summary_recovery import manage

            key = read(self.root / "gemini-usage/control.json")["stop"]["request"]
            manage(self.root, "unlock", key, datetime.now(UTC))

    def test_malformed_envelope_and_duplicate_keys(self):
        rows, sources = candidates(self.root, self.profile, self.cfg, "abc", SMOKE_MODEL)
        for text in ('{"papers":', '{"papers":[],"papers":[]}', '{"papers":[NaN]}'):
            with self.assertRaisesRegex(OutputError, "json_syntax"):
                validate(text, rows, sources, self.cfg)

    def test_segments_preserve_original(self):
        from abstract_segments import segments

        pieces = [
            r"See e.g. Smith et al. and Fig. 3.14 in \cite[Prop. A]{x.y}. " + "\r\n",
            r"Inside $x. Y$ and \[z. W\] the symbols remain. ",
            r"Compare \begin{align}a. B\end{align} and naïve café. ",
            "最後の文。",
            "次の文。",
        ]
        # 英語文の後に日本語が続く位置は保守的に結合してもよい。
        text = "".join(pieces)
        spans = segments(text)
        self.assertEqual(spans, segments(text))
        self.assertEqual("".join(s["text"] for s in spans), text)
        self.assertEqual(spans[0]["text"], pieces[0])
        self.assertEqual(spans[1]["text"], pieces[1])
        self.assertIn(pieces[2], spans[2]["text"])
        self.assertEqual(segments("Short"), [dict(id=1, start=0, end=5, text="Short")])
        self.assertEqual(segments(""), [])
        for i, span in enumerate(spans, 1):
            self.assertEqual(span["id"], i)
            self.assertEqual(span["text"], text[span["start"] : span["end"]])

    def test_evidence_selection_contract_and_diagnostics(self):
        rows, sources = candidates(self.root, self.profile, self.cfg, "abc", SMOKE_MODEL)
        batch = [p for p in rows if p["key"] in sources][:2]
        text, _ = self.generate("", packet(batch, sources, self.profile), {}, None, Output)
        papers = json.loads(text)["papers"][::-1]
        for selection, code in [
            ([2], "unknown_segment_id"),
            ([1, 1], "duplicate_segment_id"),
            ([], "selection_count"),
            ([1, 1, 1, 1], "selection_count"),
            (["1"], "selection_type"),
            ([True], "selection_type"),
            ([1.0], "selection_type"),
            (1, "selection_type"),
        ]:
            with self.subTest(selection=selection):
                papers[0]["evidence_ids"] = selection
                good, bad = validate(json.dumps({"papers": papers}), batch, sources, self.cfg)
                self.assertEqual(list(good), [batch[0]["key"]])
                issue = bad[batch[1]["key"]][0]
                self.assertEqual(issue["code"], code)
                self.assertEqual(issue["path"][:3], ["papers", 0, "evidence_ids"])
                self.assertEqual(issue["available_count"], 1)
                self.assertEqual(
                    issue["selected_count"], len(selection) if isinstance(selection, list) else None
                )
        papers[0].pop("evidence_ids")
        papers[0]["evidence"] = "Old quotation"
        _, bad = validate(json.dumps({"papers": papers}), batch, sources, self.cfg)
        self.assertIn("missing_field", [e["code"] for e in bad[batch[1]["key"]]])

    def test_explicit_legacy_selection_keeps_old_records(self):
        from evaluate_research import path_for

        rows, sources = candidates(self.root, self.profile, self.cfg, "abc", SMOKE_MODEL)
        batch = [p for p in rows if p["key"] in sources][:2]
        old_files = {}
        for i, row in enumerate(batch):
            old = dict(
                row,
                cache_key=str(i) * 64,
                input_hash=row["legacy_input_hash"],
                method_version="secondary-2",
                prompt_version="research-review-ja-2",
                request_id=f"old-{i}",
                status="failed" if i == 0 else "evaluated",
            )
            path = path_for(self.root, old)
            write(path, old)
            old_files[path] = path.read_bytes()
        ids = [r["key"] for r in batch]
        plan, code = self.execute("plan", retry_failed=ids)
        self.assertEqual((code, plan["run_ids"], plan["usage"]["requests"]), (0, ids[:1], 0))
        result, code = self.execute(retry_failed=ids)
        self.assertEqual((code, result["usage"]["requests"]), (0, 1))
        self.assertEqual(self.execute(retry_failed=ids)[0]["usage"]["requests"], 0)
        self.assertEqual({p: p.read_bytes() for p in old_files}, old_files)

    @unittest.skipUnless(os.environ.get("REVIEW_FIXED_DATA"), "固定データを指定した検証で実行")
    def test_fixed_four_source_spans_and_request_budget(self):
        from secondary_review import estimate, digest, SYSTEM
        from abstract_segments import VERSION

        data = Path(os.environ["REVIEW_FIXED_DATA"])
        rows, sources = candidates(data, self.profile, self.cfg, "fixed", SMOKE_MODEL)
        ids = {"2612.06709v1", "2612.06389v1", "2612.07621v1", "2612.07205v1"}
        batch = [r for r in rows if r["key"] in ids]
        self.assertEqual(len(batch), 4)
        payload = packet(batch, sources, self.profile)
        budget = estimate(payload)
        self.assertEqual(
            budget, 512 + len((SYSTEM + payload + json.dumps(Output.model_json_schema())).encode())
        )
        limits = {"input_limit": budget - 1, "output_limit": 4 * self.cfg["output_tokens_per_paper"]}
        groups, oversized = batches(batch, sources, self.profile, self.cfg, limits)
        self.assertGreater(len(groups), 1)
        self.assertFalse(oversized)
        limits.update(input_limit=budget, output_limit=self.cfg["output_tokens_per_paper"])
        self.assertEqual(len(batches(batch, sources, self.profile, self.cfg, limits)[0]), 4)
        generated = json.loads(self.generate("", payload, {}, None, Output)[0])["papers"]
        for r, p, reply in zip(batch, json.loads(payload)["papers"], generated, strict=True):
            self.assertNotIn("abstract", p)
            self.assertEqual(digest(p), r["input_hash"])
            self.assertEqual(r["segment_version"], VERSION)
            spans = p["abstract_segments"]
            source = read(paper_path(data, r["arxiv_id"]))["versions"]["1"]["metadata"]["abstract"]
            self.assertEqual("".join(s["text"] for s in spans), source)
            for s in spans:
                self.assertEqual(s["text"], source[s["start"] : s["end"]])
            reply["evidence_ids"] = [1, len(spans)] if len(spans) >= 3 else [1]
        found, bad = validate(json.dumps({"papers": generated[::-1]}), batch, sources, self.cfg)
        self.assertFalse(bad)
        self.assertTrue(any(len(result["evidence_ids"]) == 2 for result in found.values()))
        for k, result in found.items():
            self.assertEqual(result["review_schema_version"], 2)
            self.assertNotIn("evidence", result)
            self.assertEqual(
                result["evidence_spans"],
                [sources[k]["abstract_segments"][i - 1] for i in result["evidence_ids"]],
            )

    def test_segment_selection_retry_only_resends_invalid_paper(self):
        def send(*args):
            text, tokens = self.generate(*args)
            if self.sender.call_count == 1:
                doc = json.loads(text)
                doc["papers"][1]["evidence_ids"] = [17]
                return json.dumps(doc), tokens
            self.assertEqual(len(json.loads(args[1])["papers"]), 1)
            self.assertIn("unknown_segment_id", args[2]["detail"])
            return text, tokens

        self.sender.side_effect = send
        report, code = self.execute(maximum=2, regenerate=True)
        self.assertEqual(
            (code, report["usage"]["requests"], report["usage"]["regenerations"]), (0, 2, 1)
        )
        first, second = report["usage"]["history"]
        self.assertEqual(list(second["outcomes"]), [report["run_ids"][1]])
        self.assertEqual(second["retry_of"], first["request_id"])
