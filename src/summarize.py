"""無料枠の予約、生成、結果の確定を分ける手動実行コマンド。"""

import argparse
import json
import os
import time
import uuid
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from digest_history import paper_path, read, write
from gemini_summary import (
    CONFIG,
    PROMPT_VERSION,
    INPUT_SCOPE,
    SCHEMA_VERSION,
    GenerationError,
    OutputError,
    classify,
    generate,
    exclusion,
    select,
    validate,
)
import summary_inputs
from history_branch import update
from math_quality import QualityError, prepare
from summary_budget import ReservationDeferred, check_start, expiration, day, events, available_in, prior, put, valid_usage, wait_stop
from summary_transient import DAILY_LIMIT, retry_history
from summary_retry import Attempt, FIXES
from summary_recovery import list_open, manage
from arxiv_sources import verification_paper

SMOKE_MODEL = "gemini-3.5-flash-lite"
SMOKE = dict(
    arxiv_id="test-fixture",
    version=1,
    title="Counting a finite set",
    abstract="We count the elements of a finite set of cardinality two.",
    primary_category="math.CO",
    categories=["math.CO"],
)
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


class DailyLimit(Blocked):
    pass


class ShortLimit(Blocked):
    def __init__(self, delay):
        super().__init__("短期利用上限")
        self.delay = delay


def require_running(root):
    control = root / "gemini-usage" / "control.json"
    if control.exists() and read(control)["stop"]:
        raise Blocked("停止中。reservations でキーを確認してください")


def checked_history(root, now):
    history = prior(root, now)
    if any(e.get("reason") == "reservation_expired" and not valid_usage(e) for e in history):
        raise Blocked("期限切れ予約の利用量を確認できません")
    if any(e.get("reason") == "http_429" and e["day"] == str(day(now)) for e in history):
        raise Blocked("429 受信済み。次の太平洋暦日まで停止")
    return history


def selected_state(root, cfg, target, now=None, history=None):
    """予約トランザクション内でも選出版と固定入力を照合する。"""
    identifier = target["arxiv_id"]
    if (
        type(target["version"]) is not int
        or target["version"] != 1
        or target["key"] != identifier + "v1"
    ):
        raise Blocked("初版の版付きIDと一致しません")
    doc = read(paper_path(root, identifier))
    entry = doc["versions"].get("1")
    if not entry or doc["arxiv_id"] != identifier:
        raise Blocked("選出された論文・版が存在しません")
    item = target["source"]
    live = entry["metadata"]
    if (
        item["arxiv_id"] != identifier
        or type(item["version"]) is not int
        or item["version"] != 1
        or live.get("arxiv_id") != identifier
        or type(live.get("version")) is not int
        or live["version"] != 1
    ):
        raise Blocked("選出時の要約入力と一致しません")
    grade, _ = classify(item, cfg["rules"])
    if any(item[k] != live.get(k) for k in ("abstract", "title")):
        return "source_changed", item, grade
    if summary_inputs.reusable(entry, item, cfg, grade):
        return "reused", item, grade
    # 過去契約や入力を証明できない完了レコードは保存退避してから再生成する。
    checked = entry if entry["summary_status"] != "complete" else dict(entry, summary_status="pending")
    now = now or datetime.now(UTC)
    if history is None:
        history = retry_history(root, now)
    reason = exclusion("1", checked, cfg["max_attempts"], attempts=history[identifier], now=now)
    return reason or "pending", item, grade


def archive_complete(root, entry):
    """入力や契約の異なる旧成果は、新しい試行に移る前に内容別に退避する。"""
    old = entry.get("summary_result")
    if entry["summary_status"] == "complete" and old:
        write(root / "summary-archive" / (summary_inputs.fingerprint(old) + ".json"), old)


def plan(root, cfg, mode, verified, now, key, paper=None, *, skip=(), retry=None, selection=None, guard=None):
    require_running(root)
    persist = mode == "persist"
    attempts = retry_history(root, now) if persist else None
    if retry:
        (meta,) = retry.inputs
        if selection is not None:
            target = next(t for t in selection["selected"] if t["arxiv_id"] == meta["arxiv_id"])
            status, current, _ = selected_state(root, cfg, target, now, attempts)
            if status != "pending" or current != meta:
                raise Blocked("再生成対象の入力・状態が変更されました")
        if persist:
            entry = read(paper_path(root, meta["arxiv_id"]))["versions"]["1"]
            if entry.get("summary_request") != retry.request_id or entry["summary_status"] != "failed":
                raise Blocked("再生成元の確定状態が変更されました")
            state = attempts[meta["arxiv_id"]]
            if state.blocked(now) or state.at_quality_limit(entry, cfg["max_attempts"]):
                raise Blocked("再生成の累積試行上限")
        grade, _ = classify(meta, cfg["rules"])
        queue = [(0, "", meta["arxiv_id"], grade, meta)]
    elif selection is not None:
        queue = []
        for target in selection["selected"]:
            if target["arxiv_id"] in skip:
                continue
            status, item, grade = selected_state(root, cfg, target, now, attempts)
            if status == "pending":
                queue.append((0, "", item["arxiv_id"], grade, item))
                break
    elif mode in {"smoke", "paper"}:
        meta = SMOKE if mode == "smoke" else paper
        grade, _ = classify(meta, cfg["rules"])
        queue = [(0, "", meta["arxiv_id"], grade, meta)]
    else:
        queue = [r for r in select(root, cfg, now, persist, attempts) if r[2] not in skip]
    if not queue:
        return None
    if mode != "smoke":
        queue = [row for row in queue if verified.intersection(CANDIDATES, cfg["routes"][row[3]])]
        if not queue:
            raise Blocked("要約候補に利用できる確認済み無料モデルがありません")
    grade = queue[0][3]
    size = 1 if selection is not None or mode in {"smoke", "paper"} else cfg["batch_size"]
    if not 1 <= size <= 10:
        raise Blocked("batch_size は1〜10")
    inputs = []
    for _, _, identifier, candidate_grade, metadata in queue:
        if grade != candidate_grade:
            continue
        inputs.append(summary_inputs.source(metadata, cfg) | {"arxiv_id": identifier})
        if len(inputs) == size:
            break
    try:
        protected, _ = prepare(inputs)
    except QualityError as error:
        print("数式の抽出失敗:", error.paper_id, str(error))
        if persist:
            path = paper_path(root, error.paper_id)
            doc = read(path)
            entry = doc["versions"]["1"]
            archive_complete(root, entry)
            entry.update(
                summary_status="failed",
                summary_failure=str(error),
                summary_attempts=entry.get("summary_attempts", 0) + 1,
            )
            write(path, doc)
        return inputs, None, {"input_error": str(error), "ids": [error.paper_id]}
    payload = json.dumps(protected, ensure_ascii=False)
    history = checked_history(root, now)
    routes = [SMOKE_MODEL] if mode == "smoke" else cfg["routes"][grade]
    reasons = []
    delays = []
    for model in routes:
        if model not in CANDIDATES or model not in verified:
            reasons.append(model + ": 無料利用未確認")
            continue
        options = cfg["models"][model] | cfg["priority_options"].get(grade, {})
        base_options = options.copy()
        if retry:
            options["detail"] = options.get("detail", "") + retry.instruction()
        if options["scope"] != INPUT_SCOPE:
            raise Blocked("対応する入力範囲は abstract のみ")
        # トークナイザによる追加 API 呼び出しを避け、UTF-8 長と構造化指定の余裕分で事前検査。
        budget = summary_inputs.estimate(payload, options.get("detail", ""))
        if budget > options["input_limit"] or options["output_limit"] <= 0:
            raise Blocked("入力または出力設定が上限外")
        project_wait = available_in(history, cfg["project_limits"], now, budget)
        if project_wait is None:
            raise DailyLimit("プロジェクトの日次または単発上限")
        model_wait = available_in(
            [e for e in history if e["model"] == model], cfg["models"][model], now, budget
        )
        if model_wait is None:
            reasons.append(model + ": モデル自主上限")
            continue
        if max(project_wait, model_wait):
            delays.append(max(project_wait, model_wait))
            reasons.append(model + ": 短期上限")
            continue
        event = {
            "retry_of": retry.request_id if retry else None,
            "day": str(day(now)),
            "timestamp": now.timestamp(),
            "status": "reserved",
            "mode": mode,
            "model": model,
            "switch_reasons": reasons,
            "selection_reason": "確認済み無料モデル・優先順・利用枠を照合",
            "quality_may_differ": bool(reasons),
            "priority": grade,
            "reserved_input": budget,
            "ids": [p["arxiv_id"] for p in inputs],
            "prompt_version": PROMPT_VERSION,
            "summary_schema_version": SCHEMA_VERSION,
            "scope": INPUT_SCOPE,
            "options": options,
        }
        if selection is not None:
            event["selection_id"] = selection["selection_id"]
        if persist:
            # 複数件バッチの数式IDは位置依存なので、再利用キーは単一論文として正規化する。
            canonical = protected if len(inputs) == 1 else [prepare([p])[0][0] for p in inputs]
            event["input_contract_hashes"] = {
                p["arxiv_id"]: summary_inputs.signature(p, model, base_options) for p in canonical
            }
        if guard:
            guard(now)
        event["reservation_version"] = 2
        retry_allowed = not retry and len(inputs) == 1
        if persist:
            for p in inputs:
                path = paper_path(root, p["arxiv_id"])
                doc = read(path)
                entry = doc["versions"]["1"]
                archive_complete(root, entry)
                entry.update(
                    summary_status="reserved",
                    summary_request=key,
                    summary_attempts=entry.get("summary_attempts", 0) + 1,
                )
                state = attempts[p["arxiv_id"]]
                retry_allowed &= not state.at_quality_limit(entry, cfg["max_attempts"])
                if state.first_failure is not None and state.reservations_today + 1 >= DAILY_LIMIT:
                    retry_allowed = False
                write(path, doc)
        event["retry_allowed"] = retry_allowed
        put(root, day(now), key, event)
        return inputs, payload, event
    if delays:
        raise ShortLimit(min(delays))
    if any("自主上限" in r for r in reasons):
        raise DailyLimit("モデルの日次または単発上限")
    raise Blocked("利用可能な確認済み無料モデルがありません")


def finish(root, key, event, summaries, reason, tokens, now, diagnostic=None, *, cause=None):
    when = datetime.fromtimestamp(event["timestamp"], UTC)
    stored = events(root, day(when))[key]
    if stored["status"] != "reserved" or stored != event:
        raise Blocked("確定済みの予約")
    if cause:
        stored["expiration_cause"] = cause
    stored.update(
        request_sent=cause is None,
        status="failed" if reason else "success",
        reason=reason,
        tokens=tokens,
        finished_at=now.isoformat(),
        diagnostic=diagnostic,
    )
    put(root, day(when), key, stored)
    if reason in {"authentication", "billing_permission", "http_429"}:
        path = root / "gemini-usage" / "control.json"
        control = read(path) if path.exists() else {}
        control["stop"] = dict(request=key, reason=reason, stopped_at=now.isoformat())
        write(path, control)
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
            "content_hash": summary_inputs.fingerprint(summaries.get(identifier)),
            "input_contract_hash": event.get("input_contract_hashes", {}).get(identifier),
            "model": event["model"],
            "prompt_version": PROMPT_VERSION,
            "summary_schema_version": SCHEMA_VERSION,
            "input_scope": INPUT_SCOPE,
            "generated_at": None if reason else now.isoformat(),
            "request_id": key,
            "request_tokens": tokens,
            "tokens_shared": len(event["ids"]) > 1,
        }
        write(path, doc)


def api_failure(exc):
    code = getattr(exc, "code", None)
    # 認証・課金の理由コードだけを照合する。例外本文は出力しない。
    details = getattr(exc, "details", {})
    markers = str(details).upper()
    if code == 401 or "API_KEY_INVALID" in markers or "API_KEY_EXPIRED" in markers:
        return "authentication"
    if code in (402, 403) or "BILLING" in markers or "PERMISSION_DENIED" in markers:
        return "billing_permission"
    if code == 429:
        return "http_429"
    if type(code) is int:
        return f"http_{code}" if 400 <= code <= 599 else "api_error"
    if isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower():
        return "api_timeout"
    return "transport_error"


def execute(
    mode,
    cfg,
    code,
    transaction=update,
    send=generate,
    *,
    selection=None,
    result_report=None,
    max_papers=None,
    max_seconds=None,
    argument="",
    monotonic=time.monotonic,
    sleep=time.sleep,
):
    if selection is not None:
        if mode != "persist":
            raise ValueError("選出済み要約の実行モードが不正です")
        if not selection["selected"]:
            return 0
    now = datetime.now(UTC)
    if mode == "plan":

        def inspect(root):
            queue = select(root, cfg, now, False)
            print(f"要約候補 {len(queue)} 件。優先順先頭: {queue[0][2:4] if queue else 'なし'}")

        transaction(code, True, inspect)
        return 0
    if mode in {"reservations", "recover", "unlock"}:
        if mode == "reservations":
            transaction(code, True, list_open)
        else:
            transaction(code, False, lambda root: manage(root, mode, argument, now))
        return 0
    maximum = cfg.get("max_papers", 1) if max_papers is None else max_papers
    seconds = cfg.get("max_seconds", 300) if max_seconds is None else max_seconds
    if not 1 <= maximum <= 400 or not 1 <= seconds <= 3000:
        raise Blocked("件数は1〜400、秒数は1〜3000")
    deadline = monotonic() + seconds
    paper = verification_paper(argument) if mode == "paper" else None
    remaining = maximum if mode == "persist" else 1
    regenerations = cfg.get("max_regenerations", 0)
    if regenerations not in (0, 1):
        raise Blocked("再生成上限は0または1")
    retry_enabled = regenerations == 1 and mode in {"paper", "persist"}
    seen, failed = set(), set()
    retry = None
    report = dict(
        success=0,
        failed=0,
        regenerations=0,
        reservations=0,
        reserved_input=0,
        reported_tokens={},
        unconfirmed=0,
        stop="time_deferred",
    )
    try:
        while (remaining or retry) and monotonic() < deadline:
            settings = dict(
                cfg,
                batch_size=1
                if retry_enabled or selection is not None
                else min(remaining, cfg["batch_size"]),
            )
            try:
                result = one(
                    mode,
                    settings,
                    code,
                    transaction,
                    send,
                    paper,
                    deadline,
                    monotonic,
                    seen,
                    retry,
                    report,
                    selection=selection,
                )
            except ReservationDeferred as deferred:
                report["stop"] = str(deferred)
                break
            except ShortLimit as limit:
                stop = wait_stop(datetime.now(UTC), deadline - monotonic(), limit.delay)
                if stop:
                    report["stop"] = stop
                    break
                sleep(limit.delay)
                continue
            except DailyLimit:
                report["stop"] = "quota_limit"
                break
            if not result:
                report["stop"] = "no_candidates"
                break
            if not retry:
                remaining -= len(result.ids)
            seen.update(result.ids)
            if result.reason:
                failed.update(result.ids)
                if retry_enabled and result.retry_allowed and not retry and result.reason in FIXES:
                    retry = result
                    continue
                local = result.reason in FIXES or result.reason in {
                    "generation_not_stop",
                    "candidate_count",
                    "source_token_collision",
                    "latex_extraction_failed",
                    "unsupported_undelimited_latex",
                }
                if not local or mode != "persist":
                    report["stop"] = result.reason
                    break
            else:
                failed.difference_update(result.ids)
                report["success"] += len(result.ids)
            retry = None
            if remaining <= 0:
                report["stop"] = "max_papers"
                break
    except KeyboardInterrupt:
        report["stop"] = "interrupted"
        raise
    except Exception:
        report["stop"] = "reservation_or_processing_error"
        raise
    finally:
        report["failed"] = len(failed)
        if result_report is not None:
            result_report.update(report)
        print("実行集計", json.dumps(report, ensure_ascii=False))
    incomplete_stop = selection is not None and report["stop"] not in ("no_candidates", "max_papers")
    return int(bool(failed) or incomplete_stop or (mode == "paper" and report["success"] == 0))


def one(
    mode, cfg, code, transaction, send, paper, deadline, monotonic, seen, retry, report, selection=None
):
    verified = set(os.environ.get("GEMINI_VERIFIED_FREE_MODELS", "").split(","))
    if os.environ.get("GEMINI_BILLING_DISABLED") != "true" or not os.environ.get("GEMINI_API_KEY"):
        raise Blocked("未課金設定の確認と API キーが必要")
    key = uuid.uuid4().hex

    def guard(reference=None):
        check_start(datetime.now(UTC), deadline - monotonic(), reference)

    guard()

    def reserve(root):
        # 新しい履歴形式であることを検証。履歴ブランチの初期化は観測処理が担当。
        read(root / "cursor.json")
        return plan(
            root,
            cfg,
            mode,
            verified,
            datetime.now(UTC),
            key,
            paper,
            guard=guard,
            skip=seen,
            retry=retry,
            selection=selection,
        )

    planned = transaction(code, False, reserve)
    if not planned:
        print("要約候補 0 件")
        return None
    inputs, payload, event = planned
    if payload is None:
        return Attempt(event["ids"], event["input_error"])
    report["reservations"] += 1
    report["reserved_input"] += event["reserved_input"]
    report["unconfirmed"] += 1
    summaries, tokens, reason = {}, {}, None
    diagnostic = {"finish_reason": None, "issues": []}
    now = datetime.now(UTC)
    remaining = deadline - monotonic()
    cause = expiration(event, now, remaining)
    if cause:
        report["expiration_cause"] = cause
        reason = "reservation_expired"
    else:
        try:
            if retry:
                report["regenerations"] += 1
            text, tokens = send(
                event["model"],
                payload,
                dict(
                    event["options"],
                    timeout_ms=max(1, min(60000, int(remaining * 1000))),
                ),
            )
            diagnostic["finish_reason"] = "STOP"
            if isinstance(text, str) and os.environ["GEMINI_API_KEY"] in text:
                raise OutputError("unsafe_response")
            checked = validate(text, inputs)
            if os.environ["GEMINI_API_KEY"] in json.dumps(checked, ensure_ascii=False):
                raise OutputError("unsafe_response")
            summaries = checked
        except GenerationError as error:
            reason = str(error)
            tokens = error.tokens
            diagnostic.update(finish_reason=error.finish_reason, issues=error.issues)
        except OutputError as error:
            reason = str(error)
            diagnostic["issues"] = error.issues
            if hasattr(error, "statistics"):
                diagnostic["statistics"] = error.statistics
        except QualityError as error:
            reason = str(error)
            diagnostic["issues"] = [{"code": reason, "path": list(error.path)}]
        except Exception as exc:  # noqa: BLE001 -- SDK の例外詳細には秘密情報が含まれ得る。
            # SDK 例外・モデル出力・キーをログに含めない。失敗時も予約は消さない。
            reason = api_failure(exc)
    diagnostic.update(reason=reason, request_id=key, retry_of=event["retry_of"])
    for name, value in tokens.items():
        if isinstance(value, int):
            report["reported_tokens"][name] = report["reported_tokens"].get(name, 0) + value
    transaction(
        code,
        False,
        lambda root: finish(
            root, key, event, summaries, reason, tokens, datetime.now(UTC), diagnostic, cause=cause
        ),
    )
    report["unconfirmed"] -= 1
    print(f"{mode}: {len(inputs)} 件、{event['model']}、{reason or 'success'}")
    if reason:
        print("生成診断:", json.dumps(diagnostic, ensure_ascii=False))
        if mode == "paper" and os.environ.get("GEMINI_PAPER_DIAGNOSTICS") == "true":
            Path("gemini-diagnostic.json").write_text(
                json.dumps(diagnostic, indent=2), encoding="utf-8"
            )
    if mode in {"preview", "smoke", "paper"} and not reason:
        if mode == "paper":
            summaries = {
                "source": inputs[0],
                "prompt_version": PROMPT_VERSION,
                "summary_schema_version": SCHEMA_VERSION,
                "summary": summaries[inputs[0]["arxiv_id"]],
                "model": event["model"],
                "tokens": tokens,
            }
        Path("gemini-preview.json").write_text(
            json.dumps(summaries, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return Attempt(
        event["ids"],
        reason,
        key,
        inputs,
        diagnostic["issues"],
        event["retry_allowed"] and diagnostic["finish_reason"] == "STOP",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=["plan", "smoke", "preview", "persist", "paper", "reservations", "recover", "unlock"],
    )
    parser.add_argument("--argument", default="")
    parser.add_argument("--max-papers", type=int)
    parser.add_argument("--max-seconds", type=int)
    parser.add_argument("--max-regenerations", type=int, choices=[0, 1])
    args = parser.parse_args()
    cfg = json.loads(CONFIG.read_text())
    if args.max_regenerations is not None:
        cfg["max_regenerations"] = args.max_regenerations
    try:
        raise SystemExit(
            execute(
                args.mode,
                cfg,
                Path.cwd(),
                argument=args.argument,
                max_papers=args.max_papers,
                max_seconds=args.max_seconds,
            )
        )
    except Blocked as error:
        raise SystemExit(str(error))

    except (OSError, subprocess.CalledProcessError):
        raise SystemExit("データの読み書きまたは Git 保存に失敗。予約状況を確認してください") from None
