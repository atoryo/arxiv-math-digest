"""再生成の許可リスト。モデルの自由記述を修正指示に組み込まない。"""

import json
from dataclasses import dataclass, field

FIXES = {
    "non_japanese_summary": "summary を研究内容が伝わる日本語の文にする。記号だけにしない。",
    "identity_mismatch": "入力の ID と版を一対一に対応させる。",
    "empty_response": "指定スキーマを満たす完全な JSON を返す。",
    "json_syntax": "JSON を完全な構文で出力する。",
    "missing_field": "指定された必須キーをすべて含める。",
    "extra_field": "指定されたキーのみを使用する。",
    "field_type": "各欄の配列・文字列・null の型を確認する。",
    "schema_validation": "各欄の型と長さの制約を確認する。",
    "literal_mismatch": "指定の列挙値に合わせる。",
    "unknown_math_token": "対象論文の表にある数式識別子だけを使う。",
    "damaged_math_token": "数式識別子を括弧ごと正確にコピーする。",
    "suspect_latex_or_control": "数式識別子を使用し、制御文字を避ける。",
    "suspect_symbol_substitution": "原文の数式を対応する識別子で参照する。",
    "suspect_terminology": "推奨訳と文脈を照合する。",
    "evidence_not_in_abstract": "根拠を保護済み Abstract から連続した原文として引用する。",
    "missing_result_evidence": "各主要結果に原文の根拠を対応付ける。",
    "missing_properness_qualification": "原文で不要と明示された固有性条件を該当結果に記す。",
    "missing_coefficients_result": "係数付きの場合の原文の主張と根拠を対応付ける。",
}


@dataclass
class Attempt:
    ids: list
    reason: str | None = None
    request_id: str | None = None
    inputs: list = field(default_factory=list)
    issues: list = field(default_factory=list)
    retry_allowed: bool = False

    def instruction(self):
        guidance = [
            dict(issue, instruction=FIXES[issue["code"]])
            for issue in self.issues
            if issue["code"] in FIXES
        ]
        return "\n同じ入力資料から要約を再生成する。前回の検証位置と修正指示 " + json.dumps(
            guidance, ensure_ascii=False
        )
