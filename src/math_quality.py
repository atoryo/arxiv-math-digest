"""数式を出典ごとに退避し、構造化応答の文字列だけを検査・復元する。"""

import json
import re
from pathlib import Path

GLOSSARY = Path(__file__).resolve().parents[1] / "config/math-glossary.json"
DELIMITERS = {"$": "$", "$$": "$$", r"\(": r"\)", r"\[": r"\]"}
MARK = re.compile(r"\[\[MATH_TOKEN_\d+_\d+\]\]")
DAMAGED = re.compile(r"math[\s_-]*tok|tok[e]?n[\s_-]*\d|\[\[\s*math", re.I)
BAD_TERMS = ("積分的コホモロジー", "动机的コホモロジー", "形式的スキーム", "精製される")


class QualityError(ValueError):
    """例外本文はユーザーデータを含まない固定の診断コード。"""

    def __init__(self, code, path=()):
        super().__init__(code)
        self.path = path


def protect(text, number, formulas, field):
    start = None
    closer = None
    fragments = []
    last = 0
    if DAMAGED.search(text):
        raise QualityError("source_token_collision")
    for match in re.finditer(r"\\(?:[()\[\]$\\])|\$\$?", text):
        symbol = match.group()
        if symbol in (r"\$", "\\\\"):
            continue
        if start is None:
            if symbol not in DELIMITERS:
                raise QualityError("latex_extraction_failed")
            start = match.start()
            closer = DELIMITERS[symbol]
        else:
            if symbol != closer:
                raise QualityError("latex_extraction_failed")
            token = f"[[MATH_TOKEN_{number}_{len(formulas) + 1:03d}]]"
            formulas[token] = {"latex": text[start : match.end()], "field": field, "offset": start}
            fragments.extend((text[last:start], token))
            last = match.end()
            start = None
    if start is not None:
        raise QualityError("latex_extraction_failed")
    fragments.append(text[last:])
    protected = "".join(fragments)
    if re.search(r"\\[A-Za-z]+", protected):
        raise QualityError("unsupported_undelimited_latex")
    return protected


def prepare(inputs):
    glossary = json.loads(GLOSSARY.read_text(encoding="utf-8"))
    protected, tables = [], {}
    for number, source in enumerate(inputs, 1):
        copy = source.copy()
        formulas = {}
        for field in ("title", "abstract"):
            try:
                copy[field] = protect(source.get(field) or "", number, formulas, field)
            except QualityError as error:
                error.paper_id = source["arxiv_id"]
                raise
        prose = copy["title"] + " " + copy["abstract"]
        copy["recommended_terms"] = {
            term: ja
            for term, ja in glossary.items()
            if re.search(r"(?<!\w)" + re.escape(term) + r"s?(?!\w)", prose, re.I)
        }
        copy["formula_reference"] = {token: info["latex"] for token, info in formulas.items()}
        protected.append(copy)
        tables[source["arxiv_id"]] = formulas
    return protected, tables


def restore(content, source, formulas):
    used = set()
    prose = source.get("title", "") + " " + source.get("abstract", "")
    for info in formulas.values():
        prose = prose.replace(info["latex"], "")
    original_greek = set(re.findall(r"[Α-Ωα-ωϕϖϱ]", prose))

    def visit(value, evidence=False, path=()):
        if isinstance(value, dict):
            return {k: visit(v, evidence or k == "evidence", (*path, k)) for k, v in value.items()}
        if isinstance(value, list):
            return [visit(v, evidence, (*path, i)) for i, v in enumerate(value)]
        if not isinstance(value, str):
            return value
        bare = MARK.sub("", value)
        if DAMAGED.search(bare) or "[[" in bare or "]]" in bare:
            raise QualityError("damaged_math_token", path)
        checked = bare.replace("\n", " ") if evidence else bare
        if re.search(r"[\x00-\x1f\x7f]|\\[a-zA-Z]|\$", checked):
            raise QualityError("suspect_latex_or_control", path)
        if formulas and set(re.findall(r"[Α-Ωα-ωϕϖϱ]", bare)) - original_greek:
            raise QualityError("suspect_symbol_substitution", path)
        if not evidence and any(term in bare for term in BAD_TERMS):
            raise QualityError("suspect_terminology", path)

        def substitute(m):
            token = m.group()
            if token not in formulas:
                raise QualityError("unknown_math_token", path)
            if not evidence:
                used.add(token)
            return formulas[token]["latex"]

        return MARK.sub(substitute, value)

    result = visit(content)
    abstract = source.get("abstract", "")
    for i, claim in enumerate(result["results"]):
        if not claim["evidence"].strip() or claim["evidence"] not in abstract:
            raise QualityError("evidence_not_in_abstract", ("results", i, "evidence"))
        start = abstract.index(claim["evidence"])
        claim["evidence_span"] = [start, start + len(claim["evidence"])]
    proper = re.compile(r"not necessarily proper", re.I)
    if proper.search(abstract) and not any(
        proper.search(c["evidence"])
        and any(re.search(r"固有|proper", v, re.I) for v in c["unnecessary_assumptions"])
        for c in result["results"]
    ):
        raise QualityError("missing_properness_qualification", ("results",))
    if re.search(r"with coefficients", abstract, re.I) and not any(
        re.search(r"with coefficients", c["evidence"], re.I)
        and re.search(r"係数|coefficients", str(c["object"]) + str(c["conclusion"]), re.I)
        for c in result["results"]
    ):
        raise QualityError("missing_coefficients_result", ("results",))
    if result["main_results"] and not result["results"]:
        raise QualityError("missing_result_evidence", ("results",))
    result["quality"] = {"formulas": formulas, "unused_in_summary": sorted(formulas.keys() - used)}
    complete_unknowns(result)
    return result


def complete_unknowns(result):
    """検証済みの論文全体の未確認事項に追記し、追加した位置と根拠の欄を残す。"""
    notes = result["unknowns"]
    provenance = result["quality"].setdefault("unknowns", {"model_count": len(notes), "added": {}})
    for field, topic in (
        ("methods", "具体的な研究方法"),
        ("assumptions", "数学的な仮定"),
        ("prior_work", "先行研究との関係"),
    ):
        note = f"Abstract に基づく生成結果では、{topic}は未確認です。"
        if result[field] is None and note not in notes:
            provenance["added"][field] = len(notes)
            notes.append(note)
