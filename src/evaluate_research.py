"""固定した観測データを評価し、予約と検証済み結果をデータブランチに確定する。"""

import argparse
import json
import os
import subprocess
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from digest_history import read, write
from gemini_summary import CONFIG as GEMINI, GenerationError, OutputError, generate_structured
from history_branch import git, update
from research_screen import PROFILE
from secondary_review import (
    AXES,
    CONFIG,
    SYSTEM,
    Output,
    batches,
    candidates,
    estimate,
    packet,
    preview,
    rank,
    validate,
)
from summarize import SMOKE_MODEL, Blocked, api_failure, checked_history, finish, require_running
from summary_budget import available_in, day, events, put
from summary_retry import Attempt, FIXES


def path_for(root, row):
    return root / "research-reviews" / row["cache_key"][:2] / (row["cache_key"] + ".json")


def load_history(root, row):
    path = path_for(root, row)
    if not path.exists():
        return {}
    record = read(path)
    if record["status"] == "reserved":
        event = events(root, record["day"])[record["request_id"]]
        if event["status"] == "released_unknown":
            return {}
    return record


def reserve(root, batch, model, budget, limits, key, parent):
    now = datetime.now(UTC)
    require_running(root)
    history = checked_history(root, now)
    for row in batch:
        saved = load_history(root, row)
        if parent:
            if saved.get("request_id") != parent or saved["status"] != "failed":
                raise Blocked("再生成対象が更新されています")
        elif saved.get("status") in ("evaluated", "reserved", "failed"):
            raise Blocked("評価履歴が更新されています")
    for records, cap in (
        (history, limits["project_limits"]),
        ([e for e in history if e["model"] == model], limits["models"][model]),
    ):
        wait = available_in(records, cap, now, budget)
        if wait is None or wait > 0:
            raise Blocked("自主利用上限。次の手動実行で再開してください")
    event = dict(
        day=str(day(now)),
        timestamp=now.timestamp(),
        status="reserved",
        mode="research_review",
        model=model,
        ids=[r["key"] for r in batch],
        reserved_input=budget,
        retry_of=parent,
    )
    put(root, event["day"], key, event)
    for r in batch:
        write(path_for(root, r), dict(status="reserved", request_id=key, day=event["day"]))
    return event


def process(batch, sources, profile, cfg, limits, transaction, send, regenerate, usage):
    model = batch[0]["model"]
    payload = packet(batch, sources, profile)
    detail = ""
    parent = None
    for attempt in range(1 + int(regenerate)):
        budget = estimate(payload, detail)
        if budget > limits["models"][model]["input_limit"]:
            raise Blocked("修正指示を含む入力上限")
        key = uuid.uuid4().hex
        event = transaction(lambda root: reserve(root, batch, model, budget, limits, key, parent))
        for row in batch:
            row.update(status="reserved", request_id=key)
        usage["requests"] += 1
        usage["reserved_input"] += budget
        usage["regenerations"] += int(bool(parent))
        reason = None
        issues = []
        tokens = {}
        results = {}
        stop = None
        now = datetime.now(UTC)
        if (
            not 0 <= now.timestamp() - event["timestamp"] < 30
            or str(day(now + timedelta(seconds=30))) != event["day"]
        ):
            reason = "reservation_expired"
        else:
            try:
                text, tokens = send(
                    model,
                    payload,
                    dict(
                        detail=detail,
                        output_limit=len(batch) * cfg["output_tokens_per_paper"],
                        thinking=None,
                    ),
                    SYSTEM,
                    Output,
                )
                stop = "STOP"
            except GenerationError as error:
                reason, issues, tokens, stop = (
                    str(error),
                    error.issues,
                    error.tokens,
                    error.finish_reason,
                )
            except Exception as error:
                reason = api_failure(error)
            if not reason:
                try:
                    secret = os.environ["GEMINI_API_KEY"]
                    if isinstance(text, str) and secret in text:
                        raise OutputError("unsafe_response")
                    results = validate(text, batch, sources, cfg)
                    if secret in json.dumps(results, ensure_ascii=False):
                        raise OutputError("unsafe_response")
                except OutputError as error:
                    results = {}
                    reason, issues = str(error), error.issues
        usage["tokens"].update({k: v for k, v in tokens.items() if isinstance(v, int)})
        local = reason in FIXES or reason in ("generation_not_stop", "candidate_count")
        status = "evaluated" if not reason else "failed" if local else "system_error"
        timestamp = datetime.now(UTC)
        diagnostic = dict(
            reason=reason, issues=issues, finish_reason=stop, request_id=key, retry_of=parent
        )

        def finalize(root):
            finish(root, key, event, {}, reason, tokens, timestamp, diagnostic)
            for r in batch:
                path = path_for(root, r)
                if read(path)["request_id"] != key:
                    raise Blocked("評価予約の競合")
                record = dict(
                    r,
                    status=status,
                    request_id=key,
                    day=event["day"],
                    reason=reason,
                    evaluated_at=timestamp.isoformat(),
                    result=results.get(r["key"]),
                )
                write(path, record)

        transaction(finalize)
        for r in batch:
            r.update(
                status=status,
                reason=reason,
                request_id=key,
                evaluated_at=timestamp.isoformat(),
                result=results.get(r["key"]),
            )
        if reason and not local:
            raise Blocked(reason)
        if not (regenerate and attempt == 0 and reason in FIXES and stop == "STOP"):
            return
        parent = key
        detail = (
            Attempt([], reason, issues=issues)
            .instruction()
            .replace("要約", "評価")
            .replace("summary を", "選定理由を")
        )


def run(
    mode,
    data,
    commit,
    profile,
    cfg,
    limits,
    lookup,
    transaction,
    send=generate_structured,
    maximum=5,
    regenerate=False,
):
    if not 1 <= maximum <= 500:
        raise ValueError("実行上限は1〜500件")
    model = SMOKE_MODEL
    rows, sources = candidates(data, profile, cfg, commit, model)
    todo = []
    for r in rows:
        if r["status"] == "insufficient":
            continue
        saved = load_history(lookup, r)
        if saved.get("status") in ("evaluated", "reserved", "failed"):
            r.update(
                {k: saved.get(k) for k in ("status", "request_id", "result", "reason", "evaluated_at")}
            )
            if r["status"] == "evaluated":
                r["result"]["rank"] = rank(r["result"]["total"], cfg)
            r["reused"] = True
        else:
            todo.append(r)
    examples = cfg["review_examples"]
    todo.sort(key=lambda r: examples.index(r["key"]) if r["key"] in examples else len(examples))
    groups, oversized = batches(todo, sources, profile, cfg, limits["models"][model])
    for r in oversized:
        r["reason"] = "size_limit"
    upcoming = [r for group in groups for r in group][:maximum]
    selected, _ = batches(upcoming, sources, profile, cfg, limits["models"][model])
    usage = dict(requests=0, regenerations=0, reserved_input=0, tokens=Counter())
    stop = "plan"
    if mode == "evaluate":
        stop = "completed"
        try:
            if (
                os.getenv("GEMINI_BILLING_DISABLED") != "true"
                or not os.getenv("GEMINI_API_KEY")
                or model not in os.getenv("GEMINI_VERIFIED_FREE_MODELS", "").split(",")
            ):
                raise Blocked("無料利用設定を確認してください")
            for group in selected:
                process(group, sources, profile, cfg, limits, transaction, send, regenerate, usage)
        except Blocked as exc:
            stop = str(exc)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.CalledProcessError):
            stop = "履歴の予約・保存・読み取りに失敗。台帳を確認してください"
    report = dict(
        **preview(rows, cfg),
        data_commit=commit,
        settings=cfg,
        papers=rows,
        stop=stop,
        usage=usage,
        planned_requests=len(groups),
        planned_reserved_input=sum(estimate(packet(g, sources, profile)) for g in groups),
        run_requests=len(selected),
        run_ids=[r["key"] for r in upcoming],
    )
    return report, int(
        mode == "evaluate"
        and (
            stop != "completed"
            or any(r["status"] in ("failed", "system_error", "reserved") for r in rows)
        )
    )


def markdown(report):
    lines = ["## 二次評価プレビュー", "", f"データ版 `{report['data_commit']}`", ""]
    for k in (
        "union_before_sample",
        "targets",
        "reasons",
        "planned_requests",
        "planned_reserved_input",
        "run_requests",
        "status",
        "ranks",
        "rescued_for_review",
        "promoted",
        "downgraded",
        "delivery",
        "carryover",
        "undated",
        "stop",
        "usage",
    ):
        lines.append(f"- {k}　{json.dumps(report[k], ensure_ascii=False)}")
    lines += [
        "",
        "| ID | 直接 / 基盤 / 潜在的重要性 / 有用性 / 優先性 | 合計 | ランク |",
        "|---|---|---:|---|",
    ]
    for row in report["papers"]:
        if row["status"] == "evaluated":
            result = row["result"]
            lines.append(
                f"| {row['key']} | {' / '.join(str(result[k]) for k in AXES)} | {result['total']} | {result['rank']} |"
            )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["plan", "evaluate"])
    p.add_argument("data", type=Path)
    p.add_argument("history", type=Path)
    p.add_argument("--maximum", type=int, default=5)
    p.add_argument("--regenerate", action="store_true")
    args = p.parse_args()

    def load(path):
        return json.loads(path.read_text(encoding="utf-8"))

    report, status = run(
        args.mode,
        args.data,
        git(args.data, "rev-parse", "HEAD"),
        load(PROFILE),
        load(CONFIG),
        load(GEMINI),
        args.history,
        lambda fn: update(Path.cwd(), False, fn),
        maximum=args.maximum,
        regenerate=args.regenerate,
    )
    Path("secondary-review.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    Path(os.getenv("GITHUB_STEP_SUMMARY", "secondary-review.md")).write_text(markdown(report))
    raise SystemExit(status)
