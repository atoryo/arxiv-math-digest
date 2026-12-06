"""無料枠の予約、生成、結果の確定を分ける手動実行コマンド。"""

import argparse
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from digest_history import paper_path, read, write
from gemini_summary import (
    CONFIG,
    PROMPT_VERSION,
    SYSTEM,
    Output,
    generate,
    select,
    validate,
)
from history_branch import update
from summary_budget import day, events, fits, prior, put

SMOKE_MODEL = "gemini-3.5-flash-lite"
SMOKE = (0, "", "test-fixture", "C", "We count the elements of a finite set of cardinality two.")
# 表示名ではなく Google のモデル資料で識別した候補のみ。料金・契約確認はさらに別途必要。
CANDIDATES = frozenset(
    {
        SMOKE_MODEL,
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.1-flash-lite",
        "gemini-3-flash-preview",
        "gemini-2.5-flash-lite",
    }
)


class Blocked(ValueError):
    pass


def plan(root, cfg, mode, verified, now, key):
    persist = mode == "persist"
    queue = [SMOKE] if mode == "smoke" else select(root, cfg, now, persist)
    if not queue:
        return None
    if mode != "smoke":
        queue = [row for row in queue if verified.intersection(CANDIDATES, cfg["routes"][row[3]])]
        if not queue:
            raise Blocked("要約候補に利用できる確認済み無料モデルがありません")
    grade = queue[0][3]
    size = 1 if mode == "smoke" else cfg["batch_size"]
    if not 1 <= size <= 10:
        raise Blocked("batch_size は1〜10")
    inputs = [{"arxiv_id": i, "version": 1, "abstract": a} for _, _, i, g, a in queue if g == grade][
        :size
    ]
    payload = json.dumps(inputs, ensure_ascii=False)
    history = prior(root, now)
    if any(e.get("reason") == "http_429" and e["day"] == str(day(now)) for e in history):
        raise Blocked("429 受信済み。次の太平洋暦日まで停止")
    routes = [SMOKE_MODEL] if mode == "smoke" else cfg["routes"][grade]
    reasons = []
    for model in routes:
        if model not in CANDIDATES or model not in verified:
            reasons.append("無料利用未確認")
            continue
        options = cfg["models"][model] | cfg["priority_options"].get(grade, {})
        if options["scope"] != "abstract":
            raise Blocked("対応する入力範囲は abstract のみ")
        # トークナイザによる追加 API 呼び出しを避け、UTF-8 長と構造化指定の余裕分で事前検査。
        bound = len((SYSTEM + payload + json.dumps(Output.model_json_schema())).encode()) + 512
        budget = options["input_limit"]
        if bound > budget or options["output_limit"] <= 0:
            raise Blocked("入力または出力設定が上限外")
        if not fits(history, cfg["project_limits"], now, budget):
            raise Blocked("プロジェクト自主上限")
        if not fits([e for e in history if e["model"] == model], cfg["models"][model], now, budget):
            reasons.append("モデル自主上限")
            continue
        event = {
            "day": str(day(now)),
            "timestamp": now.timestamp(),
            "status": "reserved",
            "mode": mode,
            "model": model,
            "switch_reasons": reasons,
            "quality_may_differ": bool(reasons),
            "priority": grade,
            "reserved_input": budget,
            "ids": [p["arxiv_id"] for p in inputs],
            "prompt_version": PROMPT_VERSION,
            "scope": "abstract",
            "options": options,
        }
        put(root, day(now), key, event)
        if persist:
            for p in inputs:
                path = paper_path(root, p["arxiv_id"])
                doc = read(path)
                entry = doc["versions"]["1"]
                entry.update(
                    summary_status="reserved",
                    summary_request=key,
                    summary_attempts=entry.get("summary_attempts", 0) + 1,
                )
                write(path, doc)
        return inputs, payload, event
    raise Blocked("利用可能な確認済み無料モデルがありません")


def finish(root, key, event, summaries, reason, tokens, now):
    when = datetime.fromtimestamp(event["timestamp"], UTC)
    stored = events(root, day(when))[key]
    if stored["status"] != "reserved":
        raise Blocked("確定済みの予約")
    stored.update(
        status="failed" if reason else "success",
        reason=reason,
        tokens=tokens,
        finished_at=now.isoformat(),
    )
    put(root, day(when), key, stored)
    if event["mode"] != "persist":
        return
    for identifier in event["ids"]:
        path = paper_path(root, identifier)
        doc = read(path)
        entry = doc["versions"]["1"]
        if entry.get("summary_request") != key:
            raise Blocked("論文の予約が変更されました")
        entry.update(summary_status="failed" if reason else "complete", summary_failure=reason)
        entry["summary_result"] = {
            "content": summaries.get(identifier),
            "model": event["model"],
            "prompt_version": PROMPT_VERSION,
            "input_scope": "abstract",
            "generated_at": None if reason else now.isoformat(),
            "request_id": key,
            "request_tokens": tokens,
            "tokens_shared": len(event["ids"]) > 1,
        }
        write(path, doc)


def execute(mode, cfg, code, transaction=update, send=generate):
    now = datetime.now(UTC)
    if mode == "plan":

        def inspect(root):
            queue = select(root, cfg, now, False)
            print(f"要約候補 {len(queue)} 件。優先順先頭: {queue[0][2:4] if queue else 'なし'}")

        transaction(code, True, inspect)
        return 0
    verified = set(os.environ.get("GEMINI_VERIFIED_FREE_MODELS", "").split(","))
    if os.environ.get("GEMINI_BILLING_DISABLED") != "true" or not os.environ.get("GEMINI_API_KEY"):
        raise Blocked("未課金設定の確認と API キーが必要")
    key = uuid.uuid4().hex

    def reserve(root):
        # 新しい履歴形式であることを検証。履歴ブランチの初期化は観測処理が担当。
        read(root / "cursor.json")
        return plan(root, cfg, mode, verified, datetime.now(UTC), key)

    planned = transaction(code, False, reserve)
    if not planned:
        print("要約候補 0 件")
        return 0
    inputs, payload, event = planned
    summaries, tokens, reason = {}, {}, None
    now = datetime.now(UTC)
    if (
        not 0 <= now.timestamp() - event["timestamp"] < 30
        or str(day(now + timedelta(seconds=30))) != event["day"]
    ):
        reason = "reservation_expired"
    else:
        try:
            text, tokens = send(event["model"], payload, event["options"])
            try:
                if isinstance(text, str) and os.environ["GEMINI_API_KEY"] in text:
                    raise ValueError("保存できない応答")
                summaries = validate(text, inputs)
            except (ValueError, TypeError):
                reason = "invalid_output"
        except Exception as exc:  # noqa: BLE001 -- SDK の例外詳細には秘密情報が含まれ得る。
            # SDK 例外・モデル出力・キーをログに含めない。失敗時も予約は消さない。
            status = getattr(exc, "code", None)
            reason = f"http_{status}" if type(status) is int and 400 <= status <= 599 else "api_error"
    transaction(
        code, False, lambda root: finish(root, key, event, summaries, reason, tokens, datetime.now(UTC))
    )
    print(f"{mode}: {len(inputs)} 件、{event['model']}、{reason or 'success'}")
    if mode in {"preview", "smoke"} and not reason:
        Path("gemini-preview.json").write_text(
            json.dumps(summaries, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return int(bool(reason))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["plan", "smoke", "preview", "persist"])
    args = parser.parse_args()
    try:
        raise SystemExit(execute(args.mode, json.loads(CONFIG.read_text()), Path.cwd()))
    except Blocked as error:
        raise SystemExit(str(error))
