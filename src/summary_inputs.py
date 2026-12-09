"""要約へ実際に渡す入力と、検証済み結果の照合に使う識別情報。"""

import hashlib
import json

from gemini_summary import INPUT_SCOPE, PROMPT_VERSION, SCHEMA_VERSION, SYSTEM, Output
from math_quality import QualityError, prepare


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def source(meta, cfg):
    item = {
        k: meta.get(k)
        for k in ("arxiv_id", "version", "abstract", "title", "categories", "primary_category")
    }
    if cfg.get("include_authors"):
        item["authors"] = meta.get("authors")
    return item


def estimate(payload, detail):
    return 512 + len((SYSTEM + detail + payload + json.dumps(Output.model_json_schema())).encode())


def signature(protected_paper, model, options):
    # 論文ごとの検証済み結果に対応する生成条件。配信日・規則・予約残高には依存しない。
    return fingerprint(
        [
            protected_paper,
            model,
            SYSTEM,
            PROMPT_VERSION,
            SCHEMA_VERSION,
            INPUT_SCOPE,
            Output.model_json_schema(),
            options.get("detail", ""),
            options["scope"],
            options["output_limit"],
            options.get("thinking"),
        ]
    )


def reusable(entry, item, cfg, grade):
    result = entry.get("summary_result") or {}
    if not isinstance(result, dict):
        return False
    content = result.get("content") or {}
    model = result.get("model")
    if not (
        entry["summary_status"] == "complete"
        and isinstance(content, dict)
        and model in cfg["routes"][grade]
        and model in cfg["models"]
        and result.get("prompt_version") == PROMPT_VERSION
        and result.get("summary_schema_version") == SCHEMA_VERSION
        and result.get("input_scope") == INPUT_SCOPE
        and content.get("arxiv_id") == item["arxiv_id"]
        and type(content.get("version")) is int
        and content["version"] == item["version"]
        and result.get("content_hash") == fingerprint(content)
    ):
        return False
    try:
        protected, _ = prepare([item])
    except QualityError:
        return False
    options = cfg["models"][model] | cfg["priority_options"].get(grade, {})
    return result.get("input_contract_hash") == signature(protected[0], model, options)
