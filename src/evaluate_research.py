"""固定した観測データを評価し、予約と検証済み結果をデータブランチに確定する。"""

import argparse
import json
import os
import re
import subprocess
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import independent_review as independent
import review_routes
from digest_history import read, write
from gemini_summary import CONFIG as GEMINI
from gemini_summary import GenerationError, OutputError, generate_structured
from history_branch import git, update
from research_screen import PROFILE
from secondary_review import (
    AXES,
    CONFIG,
    batches,
    candidates,
    contract,
    estimate,
    packet,
    preview,
    rank,
    validate,
)
from summarize import (
    SMOKE_MODEL,
    Blocked,
    ShortLimit,
    api_failure,
    checked_history,
    finish,
    require_running,
)
from summary_budget import (ReservationDeferred, available_in, check_start, day, events,
                            expiration, put, unsent_expiration, wait_stop)
from summary_transient import COOLDOWN, RETRY_WINDOW
from summary_retry import FIXES

REVIEW_FIXES = (
    FIXES
    | dict.fromkeys(
        ("selection_count", "selection_type", "unknown_segment_id", "duplicate_segment_id"),
        "当該論文の abstract_segments の id を1〜3個の異なる整数として選ぶ。",
    )
    | {
        "non_japanese_summary": "指定された位置の説明を簡潔な日本語で記す。任意欄に情報がなければnullとする。",
        "duplicate_interest": "各登録関心に対するroleを最大1件にする。",
    }
)


def path_for(root, row):
    return root / "research-reviews" / row["cache_key"][:2] / (row["cache_key"] + ".json")


def load_history(root, row):
    path = path_for(root, row)
    if not path.exists():
        return {}
    record = read(path)
    if record.get("reason") == "reservation_expired" and (
            record.get("status") != "system_error" or record.get("key") != row["key"]
            or record.get("cache_key") != row["cache_key"]):
        # 読み取り時のみ照合不能にする。別の入力の試行記録を参照しない。
        return record | {"status": "system_error", "cache_key": None}
    if record["status"] == "evaluated" and row.get("method_version") == independent.METHOD:
        result = record["result"]
        if (record["key"] != row["key"] or record["cache_key"] != row["cache_key"]
                or result["arxiv_id"] != row["arxiv_id"] or type(result["version"]) is not int
                or result["version"] != row["version"]):
            raise ValueError("評価履歴の帰属が一致しません")
    if record["status"] == "reserved":
        event = events(root, record["day"])[record["request_id"]]
        if event["status"] == "released_unknown":
            return record | {"status": "released_unknown"}
    return record


def locate_legacy_reviews(root, rows, requested):
    """明示指定した論文に限り、旧方式の最新状態を引くキーを一度の走査で特定する。"""
    wanted = {r["key"]: r for r in rows if r["key"] in requested and "legacy_input_hash" in r}
    if not wanted:
        return
    for path in (root / "research-reviews").glob("*/*.json"):
        record = read(path)
        row = wanted.get(record.get("key"))
        if (
            row
            and record.get("method_version") == "secondary-2"
            and record.get("prompt_version") == "research-review-ja-2"
            and record.get("input_hash") == row["legacy_input_hash"]
            and record.get("model") == row["model"]
            and record.get("profile_hash") == row["profile_hash"]
        ):
            row["legacy_key"] = path.stem


def legacy_failure(root, row):
    legacy = load_history(root, dict(row, cache_key=row["legacy_key"]))
    return legacy if legacy.get("status") == "failed" else {}


def verified_expiration(root, saved, event):
    key, identifier = saved.get("request_id"), saved.get("key")
    cache = saved.get("cache_key")
    if not (isinstance(key, str) and re.fullmatch("[0-9a-f]{32}", key)
            and isinstance(cache, str) and re.fullmatch("[0-9a-f]{64}", cache)
            and unsent_expiration(event, key, "research_review", identifier)):
        return False
    outcomes = event["diagnostic"].get("outcomes")
    if not isinstance(outcomes, dict) or set(outcomes) != set(event["ids"]):
        return False
    outcome = outcomes.get(identifier)
    path = root / "research-review-attempts" / cache / (key + ".json")
    return (isinstance(outcome, dict) and event.get("day") == saved.get("day")
            and event.get("model") == saved.get("model")
            and event.get("finished_at") == saved.get("evaluated_at")
            and type(saved.get("attempts")) is int and saved["attempts"] >= 1
            and outcome.get("regenerated") == saved.get("regenerated") == bool(event.get("retry_of"))
            and outcome.get("status") == saved.get("status") == "system_error"
            and outcome.get("reason") == saved.get("reason") == "reservation_expired"
            and outcome.get("issues") == saved.get("issues") == [] and saved.get("result") is None
            and path.exists() and read(path) == saved)


def daily_retry_state(saved, cfg, now, root=None):
    reason = saved.get("reason")
    if reason == "reservation_expired":
        date, key = saved.get("day"), saved.get("request_id")
        if not (root is not None and isinstance(date, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date)
                and isinstance(key, str)):
            return "reservation_unverified"
        event = events(root, date).get(key)
        if not verified_expiration(root, saved, event):
            return "reservation_unverified"
    elif reason in ("api_timeout", "transport_error"):
        return "api_unknown"
    elif reason not in ("http_503", "http_504"):
        return "system_error"
    if saved["attempts"] >= cfg["max_attempts_per_input"]:
        return "retry_limit"
    finished = datetime.fromisoformat(saved["evaluated_at"])
    if reason == "reservation_expired":
        finished = max(finished, datetime.fromtimestamp(event["timestamp"], UTC))
    elapsed = now - finished
    if reason == "reservation_expired" and elapsed >= RETRY_WINDOW:
        return "transient_window_expired"
    if elapsed < COOLDOWN:
        return "cooldown"
    return "retry"


def quota_wait(history, limits, model, now, budget, headroom):
    waits = []
    for records, cap in (
        (history, limits["project_limits"]),
        ([e for e in history if e["model"] == model], limits["models"][model]),
    ):
        wait = available_in(records, cap | {"rpd": cap["rpd"] - headroom}, now, budget)
        if wait is None:
            return None
        waits.append(wait)
    return max(waits)


def reserve(root, batch, model, budget, limits, key, parent, cfg, guard=None):
    now = datetime.now(UTC)
    require_running(root)
    history = checked_history(root, now)
    ids = {r["key"] for r in batch}
    for ledger in (root / "gemini-usage").glob("????-??-??.json"):
        if any(
            e["status"] == "reserved" and e["mode"] == "research_review" and ids.intersection(e["ids"])
            for e in read(ledger)["requests"].values()
        ):
            raise Blocked("未確定予約があります。reservations を確認してください")
    attempts = {}
    for row in batch:
        saved = load_history(root, row)
        previous = parent or row.get("manual_from")
        if previous:
            old = saved or legacy_failure(root, row)
            if old.get("request_id") != previous or old.get("status") != "failed":
                raise Blocked("再評価対象の状態が変更されました")
        elif saved.get("status") in ("evaluated", "reserved", "failed"):
            raise Blocked("評価履歴が更新されています")
        if saved.get("reason") in ("transport_error", "api_timeout"):
            raise Blocked("API送信結果不明。履歴を確認してください")
        if saved.get("reason") == "reservation_expired" and daily_retry_state(saved, cfg, now, root) != "retry":
            raise Blocked("期限切れ予約の再試行条件が未成立です")
        attempts[row["key"]] = saved.get("attempts", 0) + 1
        if attempts[row["key"]] > cfg["max_attempts_per_input"]:
            raise Blocked("論文別の累積予約上限")
    headroom = cfg.get("summary_rpd_headroom", 0)
    if type(headroom) is not int or headroom < 0:
        raise Blocked("要約に残す日次枠は非負の整数で指定してください")
    wait = quota_wait(history, limits, model, now, budget, headroom)
    if wait is None:
        raise Blocked("日次または単発利用上限")
    if wait > 0:
        raise ShortLimit(wait)
    if guard:
        guard(now)
    event = dict(
        reservation_version=2,
        day=str(day(now)),
        timestamp=now.timestamp(),
        status="reserved",
        mode="research_review",
        model=model,
        ids=[r["key"] for r in batch],
        reserved_input=budget,
        retry_of=parent,
        manual_from={r["key"]: r["manual_from"] for r in batch if r.get("manual_from")},
    )
    put(root, event["day"], key, event)
    for r in batch:
        write(
            path_for(root, r),
            dict(status="reserved", request_id=key, day=event["day"], attempts=attempts[r["key"]]),
        )
    return event


def process(
    batch, sources, profile, cfg, limits, transaction, send, regenerate, usage, deadline, clock, sleep
):
    model = batch[0]["model"]
    _, _, instruction, schema = contract(cfg)
    detail = ""
    parent = None
    for attempt in range(1 + int(regenerate)):
        payload = packet(batch, sources, profile)
        budget = estimate(payload, detail, cfg)
        if budget > limits["models"][model]["input_limit"]:
            raise Blocked("修正指示を含む入力上限")
        if usage["requests"] >= cfg["max_requests"]:
            raise Blocked("実行リクエスト上限")
        key = uuid.uuid4().hex

        def guard(reference=None):
            check_start(datetime.now(UTC), deadline - clock(), reference)

        while True:
            guard()
            try:
                event = transaction(
                    lambda root: reserve(root, batch, model, budget, limits, key, parent, cfg, guard)
                )
                break
            except ShortLimit as limit:
                stop = wait_stop(datetime.now(UTC), deadline - clock(), limit.delay)
                if stop:
                    raise Blocked("短期上限の解除が期限外" if stop == "short_limit_deadline" else stop) from None
                sleep(limit.delay)
        for row in batch:
            row.update(status="reserved", request_id=key)
        usage["requests"] += 1
        usage["reserved_input"] += budget
        usage["regenerations"] += int(bool(parent))
        reason = None
        issues = []
        tokens = {}
        results = {}
        failures = {}
        stop = None
        now = datetime.now(UTC)
        remaining = deadline - clock()
        cause = expiration(event, now, remaining)
        if cause:
            usage["expiration_cause"] = cause
            reason = "reservation_expired"
        else:
            try:
                text, tokens = send(
                    model,
                    payload,
                    dict(
                        detail=detail,
                        timeout_ms=max(1, min(60000, int(remaining * 1000))),
                        output_limit=len(batch) * cfg["output_tokens_per_paper"],
                        thinking=None,
                    ),
                    instruction,
                    schema,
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
                    results, failures = validate(
                        text, batch, sources, cfg, secret=os.environ["GEMINI_API_KEY"]
                    )
                except OutputError as error:
                    reason, issues = str(error), error.issues
        system_failure = (
            reason
            and reason not in REVIEW_FIXES
            and reason not in ("generation_not_stop", "candidate_count")
        )
        timestamp = datetime.now(UTC)
        outcomes = {}
        for r in batch:
            problems = failures.get(r["key"], issues)
            failure = reason or (problems[0]["code"] if problems else None)
            outcomes[r["key"]] = dict(
                status="system_error" if system_failure else "failed" if failure else "evaluated",
                reason=failure,
                issues=problems,
                attributed=r["key"] in failures,
                regenerated=bool(parent),
            )
        request_reason = reason
        if failures:
            request_reason = (
                "partial_validation" if results else next(iter(failures.values()))[0]["code"]
            )
        diagnostic = dict(
            reason=request_reason,
            issues=issues,
            finish_reason=stop,
            request_id=key,
            retry_of=parent,
            outcomes=outcomes,
        )

        def finalize(root):
            finish(root, key, event, {}, request_reason, tokens, timestamp, diagnostic, cause=cause)
            if results and failures:
                record = events(root, event["day"])[key]
                put(root, event["day"], key, record | {"status": "partial"})
            for r in batch:
                path = path_for(root, r)
                reservation = read(path)
                if reservation["request_id"] != key:
                    raise Blocked("評価予約の競合")
                record = (
                    dict(r)
                    | outcomes[r["key"]]
                    | dict(
                        request_id=key,
                        day=event["day"],
                        attempts=reservation["attempts"],
                        evaluated_at=timestamp.isoformat(),
                        result=results.get(r["key"]),
                    )
                )
                record.pop("retry_state", None)
                write(path, record)
                write(root / "research-review-attempts" / r["cache_key"] / (key + ".json"), record)
                if record["status"] == "system_error":
                    r["retry_state"] = daily_retry_state(read(path), cfg, timestamp, root)

        usage["tokens"].update({k: v for k, v in tokens.items() if isinstance(v, int)})
        transaction(finalize)
        usage["history"].append(
            dict(
                request_id=key,
                retry_of=parent,
                reason=request_reason,
                outcomes=outcomes,
                tokens=tokens,
            )
        )
        for r in batch:
            r.update(
                outcomes[r["key"]], evaluated_at=timestamp.isoformat(), result=results.get(r["key"])
            )
        if system_failure:
            raise Blocked(reason)
        batch = [r for r in batch if r["reason"] in REVIEW_FIXES]
        if not batch or attempt or not regenerate or stop != "STOP":
            return
        parent = key
        guidance = [dict(issue, paper=r["key"]) for r in batch for issue in r["issues"]]
        detail = "\n評価を再生成する。前回の検証位置と修正指示 " + json.dumps(
            [
                dict(issue, instruction=REVIEW_FIXES[issue["code"]])
                for issue in guidance
                if issue["code"] in REVIEW_FIXES
            ],
            ensure_ascii=False,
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
    retry_failed=(),
    clock=time.monotonic,
    sleep=time.sleep,
    target_ids=(),
    policy=None,
    daily_retry_at=None,
):
    if not 1 <= maximum <= 500:
        raise ValueError("実行上限は1〜500件")
    if not (
        1 <= cfg["max_seconds"] <= 2400
        and cfg["max_requests"] >= 1
        and cfg["max_attempts_per_input"] >= 1
    ):
        raise ValueError("期限・利用上限が不正です")
    deadline = clock() + cfg["max_seconds"]
    model = SMOKE_MODEL
    new = contract(cfg)[0] == independent.METHOD
    if new:
        cfg = dict(cfg, registered_interests=[f["name"] for f in profile["fields"]])
    rows, sources = candidates(data, profile, cfg, commit, model, set(target_ids))
    if target_ids:
        wanted = set(target_ids)
        if wanted - {r["key"] for r in rows}:
            raise ValueError("指定された版付きIDは対象外です")
        rows = [r for r in rows if r["key"] in wanted]
    requested = set(retry_failed)
    if requested - {r["key"] for r in rows}:
        raise ValueError("指定された版付きIDは対象外です")
    if not new:
        locate_legacy_reviews(lookup, rows, requested)
    todo = []
    primary_changed = []
    for r in rows:
        if r["status"] == "insufficient":
            continue
        saved = load_history(lookup, r)
        previous_key = r.pop("before_primary_key", None)
        if daily_retry_at is not None and not saved and previous_key:
            old = load_history(lookup, dict(r, cache_key=previous_key))
            if old.get("status") == "evaluated":
                primary_changed.append(r["key"])
        if saved.get("status") == "system_error" and (
                daily_retry_at is not None or saved.get("reason") in ("reservation_expired", "api_timeout", "transport_error")):
            # 未送信の根拠と送信結果不明の保留は、手動評価でも同じ条件で扱う。
            r.update(status="system_error", reason=saved.get("reason"),
                     retry_state=daily_retry_state(saved, cfg, daily_retry_at or datetime.now(UTC), lookup))
            if r["retry_state"] != "retry":
                continue
        old_failure = (
            (saved or ({} if new else legacy_failure(lookup, r))) if r["key"] in requested else {}
        )
        if old_failure.get("status") == "failed":
            r["manual_from"] = old_failure["request_id"]
            todo.append(r)
        elif saved.get("status") in ("evaluated", "reserved", "failed"):
            r.update(
                {
                    k: saved.get(k)
                    for k in (
                        "status",
                        "request_id",
                        "result",
                        "reason",
                        "evaluated_at",
                        "issues",
                        "regenerated",
                        "attributed",
                    )
                }
            )
            if r["status"] == "evaluated" and not new:
                r["result"]["rank"] = rank(r["result"]["total"], cfg)
            r["reused"] = True
            r["evaluation_data_commit"] = saved.get("data_commit")
        elif not requested:
            todo.append(r)
    examples = cfg["review_examples"]
    todo.sort(key=lambda r: examples.index(r["key"]) if r["key"] in examples else len(examples))
    groups, oversized = batches(todo, sources, profile, cfg, limits["models"][model])
    for r in oversized:
        r["reason"] = "size_limit"
    upcoming = [r for group in groups for r in group][:maximum]
    selected, _ = batches(upcoming, sources, profile, cfg, limits["models"][model])
    usage = dict(requests=0, regenerations=0, reserved_input=0, tokens=Counter(), history=[])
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
                process(
                    group,
                    sources,
                    profile,
                    cfg,
                    limits,
                    transaction,
                    send,
                    regenerate,
                    usage,
                    deadline,
                    clock,
                    sleep,
                )
        except (Blocked, ReservationDeferred) as exc:
            stop = str(exc)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.CalledProcessError):
            stop = "履歴の予約・保存・読み取りに失敗。台帳を確認してください"
    if stop == "completed" and any(
        r["status"] in ("failed", "system_error", "reserved") for r in rows
    ):
        stop = "completed_with_failures"
    if new:
        summary = review_routes.preview(rows, policy)
        summary["comparison"] = {}
        for row in rows:
            old = {}
            if row.get("comparison_key"):
                old = load_history(lookup, dict(row, cache_key=row["comparison_key"]))
            previous = old.get("result") or {}
            summary["comparison"][row["key"]] = dict(
                old_status=old.get("status", "unevaluated"),
                old_total=previous.get("total"),
                old_rank=previous.get("rank"),
                new_routes=summary["routes"][row["key"]],
            )
        summary["targets"] = sum(bool(r["reasons"]) for r in rows)
        summary["reasons"] = Counter(reason for r in rows for reason in r["reasons"])
        summary["status"] = Counter(r["status"] for r in rows)
    else:
        summary = preview(rows, cfg)
    report = dict(
        **summary,
        data_commit=commit,
        settings=cfg,
        papers=rows,
        stop=stop,
        usage=usage,
        reused_evaluations=sum(r["status"] == "evaluated" and bool(r.get("reused")) for r in rows),
        primary_changed=primary_changed,
        planned_requests=len(groups),
        planned_reserved_input=sum(estimate(packet(g, sources, profile), cfg=cfg) for g in groups),
        run_requests=len(selected),
        run_output_budget=len(upcoming) * cfg["output_tokens_per_paper"],
        run_ids=[r["key"] for r in upcoming],
        retry_failed_requested=sorted(requested),
        retry_failed_ineligible=sorted(requested - {r["key"] for r in todo}),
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
        "run_output_budget",
        "run_ids",
        "retry_failed_ineligible",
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
        if k not in report:
            continue
        lines.append(f"- {k}　{json.dumps(report[k], ensure_ascii=False)}")
    if "routes" in report:
        lines += ["", "| ID | 旧点・ランク | R/I/F/L/Q | 経路判定 |", "|---|---|---|---|"]
        for row in report["papers"]:
            key = row["key"]
            old = report["comparison"][key]
            scores = (
                "/".join(str(row["result"][a]["score"]) for a in independent.AXES)
                if row.get("result")
                else "未評価"
            )
            states = ", ".join(
                f"{k}: {v['state']} {v.get('reason', '')} {v.get('notice', '')}".rstrip()
                for k, v in report["routes"][key].items()
            )
            lines.append(f"| {key} | {old['old_total']} {old['old_rank']} | {scores} | {states} |")
    else:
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
    lines += ["", "| 論文 | 状態 | 理由・位置 | 再生成 |", "|---|---|---|---|"]
    for row in report["papers"]:
        lines.append(
            f"| {row['key']} | {row['status']} | {row.get('reason') or ''} {json.dumps(row.get('issues') or [], ensure_ascii=False)} | {bool(row.get('regenerated'))} |"
        )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["plan", "evaluate"])
    p.add_argument("data", type=Path)
    p.add_argument("history", type=Path)
    p.add_argument("--maximum", type=int, default=5)
    p.add_argument("--regenerate", action="store_true")
    p.add_argument("--retry-failed", default="", help="失敗済みの版付きID（カンマ区切り）")
    p.add_argument("--method", choices=["secondary-3", independent.METHOD], default=independent.METHOD)
    p.add_argument("--ids", default="", help="評価対象の版付きID（カンマ区切り）")
    args = p.parse_args()
    ids = [s.strip() for s in args.retry_failed.split(",")] if args.retry_failed else []
    if "" in ids:
        p.error("retry-failed に空のIDが含まれています")

    def load(path):
        return json.loads(path.read_text(encoding="utf-8"))

    cfg = load(CONFIG)
    if args.method == independent.METHOD:
        cfg.update(
            method_version=args.method,
            legacy_output_budget=cfg["output_tokens_per_paper"],
            output_tokens_per_paper=cfg["independent_output_tokens_per_paper"],
        )
    report, status = run(
        args.mode,
        args.data,
        git(args.data, "rev-parse", "HEAD"),
        load(PROFILE),
        cfg,
        load(GEMINI),
        args.history,
        lambda fn: update(Path.cwd(), False, fn),
        maximum=args.maximum,
        retry_failed=ids,
        target_ids=[s.strip() for s in args.ids.split(",")] if args.ids else (),
        regenerate=args.regenerate,
    )
    Path("secondary-review.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    Path(os.getenv("GITHUB_STEP_SUMMARY", "secondary-review.md")).write_text(markdown(report))
    raise SystemExit(status)
